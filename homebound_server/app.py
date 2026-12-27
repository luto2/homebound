"""HTTPS API and the sync WebSocket (protocol §1, §10), on Starlette."""
import asyncio
import base64
import hashlib
import html
import inspect
import ipaddress
import re
import logging
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlencode
from weakref import WeakKeyDictionary
from typing import Any

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from homebound.sync.protocol import (CLIENT_ID, MAX_MESSAGE_BYTES, MIN_PROTOCOL, PROTOCOL, message_from_text,
                                     peer_protocol)
from homebound.validation import require_integer, require_type
from homebound.universe.build_static import WORMHOLE_DATA_ROUTE

from .auth import AuthError
from .billing import BillingError
from .frames import EXTENSION, SharedGroup, SharedMessage, encode, next_messages, SharedFrameProtocol
from .hub import Connection, PushGroup, log_security_event
from .maps import MANAGE_ROLES, MapError
from .service import Service

log = logging.getLogger("homebound.server")
INVITE_IN_PATH = re.compile(r"(/invites/)[^/]+")
SOCKETS_PER_ACCOUNT = 5
LOGINS_PER_MINUTE = 10
WRONG_INVITES_PER_MINUTE = 10             # per account
IDLE_SECONDS = 90
HELLO_SECONDS = 10                        # how long a new socket has to say who it is
WAITING_SOCKETS_PER_ADDRESS = 20          # sockets of one IP that haven't said it yet
MAX_BODY_BYTES = 32 * MAX_MESSAGE_BYTES   # a request body: the upload of a whole map
LOOKUPS_PER_MINUTE = 10                    # names and IDs for access lists that EVE is asked for, per account
READS_PER_MINUTE = 600                    # the other requests of a session
CHANGES_PER_MINUTE = 120                  # requests of a session that change something, or export everything
UPLOADS_PER_HOUR = 20                     # new maps per account
UPLOADS_MAX_BYTES = 32 * 1024 * 1024      # bodies of new maps that are arriving, together
MAX_SMALL_BODY_BYTES = 16 * 1024          # any other request body
BODY_SECONDS, SMALL_BODY_SECONDS = 120, 15
MAX_UNSENT = 1000                         # messages waiting for a slow client before its socket is dropped
READ_AHEAD = 200                          # ... and before nothing more is read from it
MAX_HELLO_BYTES = 4096                    # a first message, from someone we don't know yet
TURN_SECONDS = 0.005                      # how long one socket may work before the others get their turn
ALL_HELD_BYTES, MIN_HELD_BYTES = 32 * 1024 * 1024, 320 * 1024     # ... of all sockets; what each may hold even then
MAX_HELD_BYTES = 1024 * 1024              # edits over the limits that wait in the server, per socket
SLOW_BYTES = 64 * 1024                    # a client that reads at least this much in SLOW_SECONDS is only slow
SLOW_SECONDS = 30                         # how long a client may take to read what is waiting
MAX_ECHO = 100                            # characters of an ID from a client that an answer repeats
TRACKED_ADDRESSES = 1000                  # rate limits remembered before the finished ones are dropped
PAGE_STYLE = """body{font:16px system-ui,sans-serif;background:#0f1216;color:#d8dee6;display:grid;place-items:center;
min-height:100vh;margin:0;padding:16px}main{max-width:28rem}code{font-size:1.4rem;background:#1b2128;
padding:.3rem .6rem;border-radius:6px;user-select:all}a,button{color:#7cc4ff}"""
STYLE_HASH = base64.b64encode(hashlib.sha256(PAGE_STYLE.encode()).digest()).decode()
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    "Content-Security-Policy": f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; form-action 'self' http://127.0.0.1:*; "
                               "frame-ancestors 'none'; base-uri 'none'",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
}


def bearer_token(request: Request) -> str:
    """Return the session token of a request, or an empty text."""
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else ""


def security_headers(https: bool) -> dict[str, str]:
    """Return the headers of every answer; ``https``: with the one that makes browsers insist on it."""
    return SECURITY_HEADERS | ({"Strict-Transport-Security": "max-age=31536000; includeSubDomains"} if https else {})


class SecurityHeaders:
    """Adds the security headers to every HTTP response, and ``no-store`` where it doesn't say how to cache it."""

    def __init__(self, app: ASGIApp, https: bool) -> None:
        """Wrap ``app``; ``https``: the server is reached over HTTPS, so browsers are told to insist on it."""
        self.app = app
        self.headers = security_headers(https)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one request."""
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(self.headers)
                headers.setdefault("Cache-Control", "no-store")
            await send(message)
        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


class BodyTooLarge(Exception):
    """A request body over its limit."""


def read_message(text: str) -> dict:
    """Return a message of a client, with the IDs that answers repeat made safe.

    Raises:
        ValueError: If it isn't a JSON object.
    """
    message = message_from_text(text)
    if not isinstance(message, dict):
        raise ValueError("not an object")
    for name in ("id", "map", "batch_id"):
        if name in message:
            message[name] = echoed(message[name])
    return message


def seats_of(text: str) -> int:
    """Return a number of seats to get a price for.

    Raises:
        ValueError: If it isn't a number somebody could want.
    """
    if not text.isdecimal() or len(text) > 6:
        raise ValueError("seats must be a whole number up to 999999")
    return int(text)


def echoed(value: object) -> object:
    """Return an ID from a client if it is short enough to send back, else None."""
    if isinstance(value, str):
        return value if len(value) <= MAX_ECHO else None
    return value if isinstance(value, (int, float)) and abs(value) < 2**63 else None


def network_of(request: Request | WebSocket) -> str:
    """Return whom a limit per address counts: the IPv4 address, or the /64 a connection has in IPv6."""
    host = request.client.host if request.client else "?"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return host


@dataclass
class Upload:
    """A body that may hold a whole map, while it arrives."""

    size: int = 0
    dropped: bool = False
    task: asyncio.Task | None = field(default_factory=asyncio.current_task)

    def drop(self) -> None:
        """End it, also when its client sends nothing more; what arrived is let go."""
        self.dropped = True
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()


async def read_body(request: Request, limit: int = MAX_SMALL_BODY_BYTES, seconds: float = SMALL_BODY_SECONDS,
                    received: Callable[[bytes], None] | None = None) -> dict:
    """Read a JSON object from a request, without taking in more than the limit.

    ``received`` is called with every piece, and may end the reading with an exception.

    Raises:
        BodyTooLarge: When it is larger.
        ValueError: If it isn't a JSON object, or didn't arrive in time.
    """
    raw = bytearray()
    try:
        async with asyncio.timeout(seconds):
            async for chunk in request.stream():
                raw += chunk
                if received is not None:
                    received(chunk)
                if len(raw) > limit:
                    raise BodyTooLarge
    except TimeoutError as error:
        raise ValueError("the body took too long") from error
    body = message_from_text(bytes(raw) or b"{}")
    if not isinstance(body, dict):
        raise ValueError("the body must be a JSON object")
    return body


def given(body: dict, name: str, default: Any) -> Any:
    """Return a value of a request, or the default if it is missing or null; it has to be of the default's type."""
    value = body.get(name)
    return default if value is None else require_type(value, type(default), name)


def _version(text: str) -> tuple[int, ...]:
    """Turn ``"0.4.2"`` into ``(0, 4, 2)`` (junk counts as 0)."""
    parts = []
    for part in str(text).split("."):
        digits = "".join(character for character in part if character.isdecimal())
        parts.append(int(digits or 0))
    return tuple(parts)


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    """A minimal page for the browser side of the login."""
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{html.escape(title)} · Homebound</title>
<style>{PAGE_STYLE}</style></head>
<body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>""", status)


def create_app(service: Service) -> Starlette:
    """Build the web app around a :class:`Service`."""
    login_hits: dict[str, deque] = defaultdict(deque)
    wrong_invites: dict[int, deque] = defaultdict(deque)
    crowded: dict[str, deque] = defaultdict(deque)               # network -> when its refused sockets were logged
    uploads: dict[int, deque] = {}               # account -> when it created its last maps
    held_everywhere: dict[str, int] = {}        # socket -> bytes of its edits that wait
    uploading: dict[int, Upload] = {}           # oldest first
    # EVE's answers to names on access lists; its own threads, so slow ones don't hold up sign-ins and jobs
    lookups = ThreadPoolExecutor(2, thread_name_prefix="lookup")
    asked: dict[int, deque] = defaultdict(deque)                 # account -> its recent lookups at EVE
    reads: dict[str, deque] = defaultdict(deque)                 # session -> its other recent requests
    changes: dict[str, deque] = defaultdict(deque)               # session -> recent requests that change something
    sockets: dict[int, set] = defaultdict(set)
    waiting: dict[str, int] = defaultdict(int)          # IP -> sockets without a hello yet

    def hits_of(table: dict, key: object) -> deque:
        """Return the recent hits of a key; drops those of others that are over when the table gets long."""
        if len(table) > TRACKED_ADDRESSES and key not in table:
            for other in [other for other, hits in table.items() if not recent(hits)]:
                del table[other]
        return table[key]

    def recent(hits: deque) -> int:
        """Forget the hits older than a minute and return how many are left."""
        while hits and time.monotonic() - hits[0] > 60:
            hits.popleft()
        return len(hits)

    def limited(request: Request) -> bool:
        """10 logins / code exchanges per IP per minute."""
        hits = hits_of(login_hits, network_of(request))
        if recent(hits) >= LOGINS_PER_MINUTE:
            note("login_limited", request)
            return True
        hits.append(time.monotonic())
        return False

    def error(code: str, detail: str = "", status: int = 400, **extra) -> JSONResponse:
        """A JSON error response."""
        return JSONResponse({"error": code, "detail": detail or code, **extra}, status)

    def note(event: str, request: Request | WebSocket, account_id: int | None = None, **details) -> None:
        """Log a security event of a request, with the network it came from. Never pass a code or token."""
        log_security_event(event, account_id, INVITE_IN_PATH.sub(r"\1…", request.url.path[:200]),
                           **{"from": network_of(request)}, **details)

    def session(request: Request) -> dict:
        """Return the session of a ``Authorization: Bearer`` request.

        Raises:
            AuthError: For a missing or bad token.
        """
        token = bearer_token(request)
        if not token:
            raise AuthError("unauthorized")
        return service.auth.session(token)

    async def upload(request: Request, account_id: int) -> dict:
        """Read a body that may hold a whole map: one at a time per account, some in an hour.

        All of them together may take ``UPLOADS_MAX_BYTES``. When they need more, the oldest ends: a full server
        can't be kept full by uploads that never finish.
        """
        busy = MapError("rate_limited", "Another map is being uploaded. Please try again in a minute.")
        if account_id in uploading:
            raise busy
        times = uploads.setdefault(account_id, deque(maxlen=UPLOADS_PER_HOUR))
        if len(times) == UPLOADS_PER_HOUR and time.monotonic() - times[0] < 3600:
            raise MapError("rate_limited", "Too many new maps. Please try again in an hour.")
        times.append(time.monotonic())
        mine = uploading[account_id] = Upload()

        def received(chunk: bytes) -> None:
            if mine.dropped:
                raise busy
            mine.size += len(chunk)
            while sum(each.size for each in uploading.values()) > UPLOADS_MAX_BYTES:
                oldest = next(iter(uploading))
                uploading.pop(oldest).drop()
                if oldest == account_id:
                    raise busy
        try:
            return await read_body(request, MAX_BODY_BYTES, BODY_SECONDS, received)
        except asyncio.CancelledError:
            if not mine.dropped:
                raise
            if mine.task is not None:
                mine.task.uncancel()
            raise busy from None
        finally:
            if uploading.get(account_id) is mine:
                del uploading[account_id]

    def api(handler, whole_map: bool = False):
        """Wrap an API handler: session check and error mapping; ``whole_map``: its body may be a map."""
        async def endpoint(request: Request) -> Response:
            account_id = None
            try:
                current = session(request)
                account_id = current["account_id"]
                body = {}
                if request.method != "GET" or request.url.path == "/api/account/export":
                    hits, limit = hits_of(changes, current["token_hash"]), CHANGES_PER_MINUTE     # by session: a stolen
                else:                                                             # one can't hold up its owner
                    hits, limit = hits_of(reads, current["token_hash"]), READS_PER_MINUTE
                if recent(hits) >= limit:
                    raise MapError("rate_limited", "Too many requests. Please wait a minute and try again.")
                hits.append(time.monotonic())
                if request.method in ("POST", "PATCH", "PUT"):
                    body = await (upload(request, account_id) if whole_map else read_body(request))
                    current = session(request)               # it may have ended while the body arrived
                result = handler(request, current, body)
                if inspect.isawaitable(result):
                    result = await result
                note("allowed", request, account_id, method=request.method)
                return result if isinstance(result, Response) else JSONResponse(result)
            except AuthError as problem:
                note("refused", request, account_id, code=problem.code, method=request.method)
                status = {"unauthorized": 401, "relogin_due": 401, "invalid": 400}.get(problem.code, 403)
                return error(problem.code, str(problem), status)
            except (MapError, BillingError) as problem:
                note("refused", request, account_id, code=problem.code, method=request.method)
                status = {"not_member": 403, "forbidden": 403, "map_deleted": 404, "unavailable": 503,
                          "rate_limited": 429}.get(problem.code, 400)
                return error(problem.code, problem.detail, status)
            except BodyTooLarge:
                note("refused", request, account_id, code="too_large", method=request.method)
                return error("too_large", status=413)
            except (ValueError, KeyError, TypeError, OverflowError) as problem:
                note("refused", request, account_id, code="invalid", method=request.method)
                log.info("bad request to %s: %.200r", request.url.path[:200], problem)     # the text is for us, not the client
                return error("invalid", "The request isn't valid.")
        return endpoint

    # ------------------------------------------------------------ login (browser side)
    async def login(request: Request) -> Response:
        if request.method != "GET":              # a link preview must not use up the link
            return Response(status_code=405)
        if limited(request):
            return page("Too many logins", "<p>Please wait a minute and try again.</p>", 429)
        query = request.query_params
        try:
            if query.get("port") and (not query["port"].isdecimal() or len(query["port"]) > 5):
                raise AuthError("invalid", "bad port")
            port = int(query["port"]) if query.get("port") else None
            state = service.auth.start_login(port, query.get("state", ""), query.get("link"))
        except (AuthError, ValueError) as problem:
            note("sign_in_refused", request, code=getattr(problem, "code", "invalid"))
            return page("Can't sign in", f"<p>{html.escape(str(problem))}</p>", 400)
        return RedirectResponse(service.eve.authorize_url(state), 302)

    async def dev_sso(request: Request) -> Response:
        if not service.config.dev:
            return Response(status_code=404)
        state = request.query_params.get("state", "")
        if "char_id" in request.query_params:
            code = f"fake:{int(request.query_params['char_id'])}:{request.query_params.get('name', 'Dev Pilot')}"
            return RedirectResponse("/sso/callback?" + urlencode({"code": code, "state": state}), 302)
        return page("Dev login", f"""<form><input type="hidden" name="state" value="{html.escape(state)}">
<p><label>Character ID <input name="char_id" value="90000001"></label></p>
<p><label>Name <input name="name" value="Dev Pilot"></label></p><button>Sign in</button></form>""")

    async def link_wallet(request: Request) -> Response:
        if request.method != "GET":
            return Response(status_code=405)
        if limited(request):
            return page("Too many logins", "<p>Please wait a minute and try again.</p>", 429)
        try:
            return RedirectResponse(service.start_receiver_link(request.query_params.get("key", "")), 302)
        except AuthError as problem:
            note("receiver_refused", request, code=problem.code)
            return page("Can't link the receiving character", f"<p>{html.escape(str(problem))}</p>", 403)

    async def receiver_callback(request: Request) -> Response:
        query = request.query_params
        try:
            name = await asyncio.to_thread(service.finish_receiver_link, query.get("state", ""), query.get("code", ""))
        except AuthError as problem:
            note("receiver_refused", request, code=problem.code)
            return page("Can't link the receiving character", f"<p>{html.escape(str(problem))}</p>", 403)
        except Exception as problem:   # noqa: BLE001 - EVE SSO answered badly
            log.warning("receiver link failed: %s", problem)
            return page("Can't link the receiving character", "<p>EVE's login didn't answer as expected.</p>", 502)
        note("receiver_linked", request)
        return page("Receiving character linked", f"<p>{html.escape(name)} is now the receiving character. "
                                                  "The server reads its wallet and mail and sends payment receipts.</p>")

    async def sso_callback(request: Request) -> Response:
        if request.method != "GET":
            return Response(status_code=405)
        query = request.query_params
        if service.is_receiver_state(query.get("state", "")):
            return await receiver_callback(request)
        try:
            port, client_state, code = await asyncio.to_thread(service.finish_sso, query.get("state", ""),
                                                               query.get("code", ""))
        except AuthError as problem:
            note("sign_in_refused", request, code=problem.code)
            return page("Can't sign in", f"<p>{html.escape(str(problem))}</p>", 400)
        except Exception as problem:   # noqa: BLE001 - EVE SSO answered badly
            log.warning("SSO callback failed: %s", problem)
            note("sign_in_refused", request, code="sso_failed")
            return page("Can't sign in", "<p>EVE's login didn't answer as expected. Please try again.</p>", 502)
        note("signed_in_at_eve", request)
        if port is None:
            return page("Signed in", f"<p>Paste this code into Homebound:</p><p><code>{html.escape(code)}</code></p>"
                                     "<p>It works once, for 60 seconds. It is only for your own Homebound: "
                                     "never send it to anyone.</p>")
        return RedirectResponse(f"http://127.0.0.1:{port}/cb?" + urlencode({"code": code, "state": client_state}), 302)

    async def exchange(request: Request) -> Response:
        if limited(request):
            return error("rate_limited", status=429, retry_after=60)
        try:
            body = await read_body(request)
            try:
                account_id = session(request)["account_id"]      # linking an alt: the app is signed in already
                app_token = bearer_token(request)
            except AuthError:
                account_id = app_token = None
            token = service.exchange_code(given(body, "code", ""), given(body, "state", ""), given(body, "device", ""),
                                          account_id, app_token, given(body, "verifier", ""))
            note("signed_in", request, service.auth.session(token)["account_id"], linked=account_id is not None)
        except AuthError as problem:
            note("sign_in_refused", request, code=problem.code)
            return error(problem.code, str(problem), 403 if problem.code == "forbidden" else 401)
        except BodyTooLarge:
            note("sign_in_refused", request, code="too_large")
            return error("too_large", status=413)
        except (ValueError, TypeError):
            note("sign_in_refused", request, code="invalid")
            return error("invalid")
        return JSONResponse({"token": token})

    # ------------------------------------------------------------ API
    def logout(request, current, body):
        service.auth.revoke(current["account_id"], token=bearer_token(request))
        note("signed_out", request, current["account_id"])
        return {"ok": True}

    def sessions_list(request, current, body):
        return {"sessions": service.auth.sessions(current["account_id"]), "current": current["token_hash"][:16]}

    def session_delete(request, current, body):
        revoked = service.auth.revoke(current["account_id"], session_id=request.path_params["session"])
        note("device_signed_out", request, current["account_id"], revoked=revoked)
        return {"revoked": revoked}

    async def defer(request: Request) -> Response:
        # works exactly when the session check says relogin_due, so it can't go through api()
        try:
            until = service.auth.defer(bearer_token(request))
            note("login_deferred", request, service.auth.account_of(bearer_token(request)))
            return JSONResponse({"until": until})
        except AuthError as problem:
            note("refused", request, service.auth.account_of(bearer_token(request)), code=problem.code, method=request.method)
            return error(problem.code, str(problem), 401 if problem.code == "unauthorized" else 403)

    def account_get(request, current, body):
        return service.account(current["account_id"])

    def account_delete(request, current, body):
        if body.get("confirm") != "DELETE":
            raise MapError("invalid", 'Send {"confirm": "DELETE"} to delete the account.')
        service.delete_account(current["account_id"])
        note("account_deleted", request, current["account_id"])
        return {"ok": True}

    def account_export(request, current, body):
        async def parts():
            for part in service.export_parts(current["account_id"]):
                yield part
                await asyncio.sleep(0)
        return StreamingResponse(parts(), media_type="application/json")

    def link_character(request, current, body):
        code = service.auth.create_link_code(current["account_id"])
        return {"link_code": code, "url": f"{service.config.base_url}/login?" + urlencode({"link": code})}

    def unlink_character(request, current, body):
        service.auth.unlink(current["account_id"], int(request.path_params["char_id"]))
        note("character_removed", request, current["account_id"])           # signs every device out
        return {"ok": True}

    def maps_create(request, current, body):
        client_id = require_type(body.get("client_id", ""), str, "client_id")
        if not CLIENT_ID.fullmatch(client_id):
            raise MapError("invalid", "bad client_id")
        return service.create_map(current["account_id"], client_id, require_type(body.get("name", ""), str, "name"),
                                  require_integer(body.get("char_id"), "char_id", optional=True),
                                  given(body, "corp", False), given(body, "ops", []))

    def invites_for(map_id: str, role: str | None) -> list[dict]:
        """Return the open invites a role may see: a manager none that make managers, which only the owner may do."""
        return [invite for invite in service.maps.invites(map_id)
                if role == "owner" or (role == "manager" and invite["role"] != "manager")]

    def map_get(request, current, body):
        map_id = request.path_params["map_id"]
        service.maps.require_role(map_id, current["account_id"], ("owner", "manager", "editor", "viewer"))
        the_map = service.maps.map(map_id)
        return {"map": {key: the_map[key] for key in ("id", "name", "created_at", "seq", "corp_join", "seat_limit")},
                "access": service.access.entries(map_id), "restricted": service.access.is_restricted(map_id),
                "members": service.maps.members(map_id), "role": service.maps.role(map_id, current["account_id"]),
                "status": service.billing.status(map_id, current["account_id"]),
                "invites": invites_for(map_id, service.maps.role(map_id, current["account_id"]))}

    def map_delete(request, current, body):
        map_id = request.path_params["map_id"]
        service.maps.delete(map_id, by=current["account_id"])
        return {"ok": True}

    def invites_create(request, current, body):
        return service.maps.create_invite(request.path_params["map_id"], current["account_id"],
                                          require_type(body.get("role", "editor"), str, "role"), require_integer(body.get("hours", 72), "hours"),
                                          require_integer(body.get("uses", 1), "uses"))

    def invite_delete(request, current, body):
        return {"ok": service.maps.revoke_invite(request.path_params["map_id"], current["account_id"],
                                                 request.path_params["code"])}

    def invite_accept(request, current, body):
        wrong = hits_of(wrong_invites, current["account_id"])
        if recent(wrong) >= WRONG_INVITES_PER_MINUTE:
            raise MapError("rate_limited", "Too many wrong invite codes. Please wait a minute and try again.")
        try:
            return service.accept_invite(request.path_params["code"], current["account_id"])
        except MapError as problem:
            if problem.code == "invalid":
                note("refused", request, current["account_id"], code="wrong_invite")
                wrong.append(time.monotonic())
            raise

    def member_patch(request, current, body):
        service.maps.set_role(request.path_params["map_id"], current["account_id"],
                              int(request.path_params["account"]), require_type(body.get("role", ""), str, "role"))
        return {"ok": True}

    def member_delete(request, current, body):
        service.maps.remove_member(request.path_params["map_id"], current["account_id"],
                                   int(request.path_params["account"]))
        return {"ok": True}

    def corp_settings(request, current, body):
        service.corps.set_join(request.path_params["map_id"], current["account_id"],
                               given(body, "corp_join", False),
                               require_integer(body.get("seat_limit"), "seat_limit", optional=True))
        return {"ok": True}

    async def access_add(request, current, body):
        map_id, kind = request.path_params["map_id"], require_type(body.get("kind", ""), str, "kind")
        service.maps.require_role(map_id, current["account_id"], MANAGE_ROLES)
        hits = hits_of(asked, current["account_id"])
        if recent(hits) >= LOOKUPS_PER_MINUTE:
            raise MapError("rate_limited", "Too many names. Please wait a minute and try again.")
        hits.append(time.monotonic())
        # EVE may take seconds to answer, and everyone else's edits must not wait for that
        subject_id, name = await asyncio.get_running_loop().run_in_executor(
            lookups, service.find_subject, kind, require_type(body.get("value", ""), str, "value"))
        session(request)                                     # it may have ended while EVE was asked
        return service.add_access(map_id, current["account_id"], kind, subject_id, name)

    def access_delete(request, current, body):
        removed = service.access.remove(request.path_params["map_id"], current["account_id"],
                                        request.path_params["kind"], int(request.path_params["subject"]))
        return {"removed": len(removed)}

    def corp_join(request, current, body):
        return {"role": service.corps.join(request.path_params["map_id"], current["account_id"])}

    def billing_quote(request, current, body):
        query = request.query_params
        payer_id = service.maps.payer_for_account(current["account_id"])
        if query.get("map"):
            map_id = query["map"]
            service.maps.require_role(map_id, current["account_id"], MANAGE_ROLES)
            payer_id = service.db.value("SELECT payer_id FROM maps WHERE id=?", (map_id,))
            quote = service.billing.quote(payer_id, extra_seats={map_id: seats_of(query.get("seats", "1"))})
            if payer_id == service.maps.payer_for_account(current["account_id"]):
                return quote
            before = service.billing.quote(payer_id)["prices"]       # the payer's other maps are the payer's business
            return {"before": before.get(map_id, 0), "after": quote["prices"].get(map_id, 0),
                    "prices": {map_id: quote["prices"].get(map_id, 0)}}
        return service.billing.quote(payer_id, new_map_seats=seats_of(query["new_map_seats"]) if query.get("new_map_seats")
                                     else None)

    async def wormhole_data(request: Request) -> Response:
        # public: the clients' first-start build downloads it before anyone signs in
        path = service.config.wormhole_data_path
        if not path.is_file():
            return JSONResponse({"error": "not_built", "detail": "The wormhole data isn't built yet."}, 503,
                                headers={"Retry-After": "600"})
        return FileResponse(path, media_type="application/json", headers={"Cache-Control": "public, max-age=3600"})

    async def health(request: Request) -> Response:
        try:
            return JSONResponse(service.health())
        except Exception:   # noqa: BLE001
            log.exception("health check failed")
            return JSONResponse({"ok": False, "detail": "The database doesn't answer."}, 503)

    # ------------------------------------------------------------ WebSocket
    push_groups: WeakKeyDictionary[asyncio.AbstractEventLoop, PushGroup] = WeakKeyDictionary()   # one but in tests

    async def websocket(socket: WebSocket) -> None:
        if (origin := socket.headers.get("origin")) and origin != service.config.base_url.rstrip("/"):
            note("refused", socket, code="origin")
            await socket.close()            # a web page of someone else; the app sends no origin
            return
        address = network_of(socket)
        if waiting[address] >= WAITING_SOCKETS_PER_ADDRESS:
            if not recent(hits := hits_of(crowded, address)):
                hits.append(time.monotonic())           # once a minute, so nobody can fill the log
                note("refused", socket, code="rate_limited")
            await socket.close()            # refused before it is accepted
            return
        waiting[address] += 1
        try:
            await serve_socket(socket, address)
        finally:
            waiting[address] -= 1           # serve_socket gives its place back at hello, and takes it again at the end
            if not waiting[address]:
                del waiting[address]

    async def serve_socket(socket: WebSocket, address: str) -> None:
        """Talk to one socket until it closes."""
        await socket.accept()
        hello_until = time.monotonic() + HELLO_SECONDS
        outbox: asyncio.Queue = asyncio.Queue()
        loop, thread = asyncio.get_running_loop(), threading.get_ident()
        connection: Connection | None = None

        protocol = socket.scope.get("extensions", {}).get(EXTENSION, {}).get("protocol")
        drained = asyncio.Event()           # set while nothing waits for the client
        drained.set()
        unsent = 0                          # how much is in the outbox or being written by writer()

        from_threads: deque[dict | SharedGroup | None] = deque()       # put by other threads, not yet by this one

        def put(message: dict | SharedGroup | None) -> None:
            put_from_threads()                          # what another thread sent first goes first
            put_next(message)

        def put_from_threads() -> None:
            while from_threads:
                put_next(from_threads.popleft())

        def put_next(message: dict | SharedGroup | None) -> None:
            nonlocal unsent
            if unsent == 0 and message is not None and protocol is not None and protocol.has_room:
                protocol.write_now(message)              # nothing is waiting, so this one needn't either
                return
            if unsent >= MAX_UNSENT and protocol is not None:      # it gets the whole map when it is back
                protocol.abort()
                return
            unsent += 1
            outbox.put_nowait(message)
            if message is not None:
                drained.clear()

        def deliver(message: dict | SharedGroup | None) -> None:
            if threading.get_ident() == thread:
                put(message)
            else:         # the hub was called from another thread (a job, an API request)
                from_threads.append(message)
                loop.call_soon_threadsafe(put_from_threads)

        async def send(messages: list) -> None:
            if protocol is not None:
                await protocol.send_messages(messages)
                return
            for each in messages:      # another server than ours (the tests' client)
                for message in each.messages if isinstance(each, SharedGroup) else [each]:
                    await socket.send_text(message.text if isinstance(message, SharedMessage) else encode(message))

        async def writer() -> None:
            nonlocal unsent
            while True:
                messages = await next_messages(outbox)
                taken = len(messages)
                closing = None in messages
                if closing:
                    messages = messages[:messages.index(None)]
                if messages:
                    await send(messages)
                unsent -= taken
                if not unsent:
                    drained.set()
                if closing:
                    await socket.close()
                    return

        async def client_reads() -> bool:
            """Wait until the client has read what is waiting for it; False: it takes too long.

            A slow line may take minutes for a big map, as long as it keeps moving.
            """
            unread = protocol.unread if protocol else 0
            while True:
                try:
                    await asyncio.wait_for(drained.wait(), SLOW_SECONDS if connection else hello_until - time.monotonic())
                    return True
                except TimeoutError:
                    before, unread = unread, protocol.unread if protocol else 0
                    if connection is None or before - unread < SLOW_BYTES:
                        return False

        pushes = push_groups.setdefault(loop, PushGroup(service.hub))
        held: deque[bytes] = deque()          # edits over the limits, in order; the client may ask other things meanwhile
        held_ids: set[tuple] = set()
        held_bytes = 0
        too_many = False                    # more came than may wait: the rest is for the next connection

        async def run_held(link: Connection) -> None:
            nonlocal held_bytes
            while held and not link.closed:
                delay = service.hub.push_delay(link, len(held[0]))
                if delay:
                    await asyncio.sleep(delay)
                    continue
                text = held.popleft()
                held_bytes -= len(text)
                held_everywhere[link.id] = held_bytes
                message = read_message(text.decode())
                held_ids.discard((message.get("map"), message.get("batch_id")))
                pushes.add(link, message)
                await asyncio.sleep(0)
            if too_many and not link.closed:            # what was held is saved: the app sends the rest when it is back
                pushes.run()
                link.closed = True
                link.deliver(None)

        noted: set[str] = set()

        def note_bad(code: str) -> None:
            """Log a message that no app sends, once per socket and kind."""
            if code not in noted:
                noted.add(code)
                note("refused", socket, connection.account_id if connection else None, code=code)

        held_task: asyncio.Task | None = None
        writer_task = asyncio.create_task(writer())
        turn = time.monotonic()
        try:
            while True:
                if unsent >= (READ_AHEAD if connection else 1) and not await client_reads():
                    break
                try:
                    text = await asyncio.wait_for(
                        socket.receive_text(), IDLE_SECONDS if connection else hello_until - time.monotonic())
                except (TimeoutError, KeyError):         # KeyError: a binary message, which no app sends
                    break
                if connection is not None and connection.closed:
                    break
                if time.monotonic() - turn > TURN_SECONDS:      # what waits in the queue comes without a pause
                    await asyncio.sleep(0)
                    turn = time.monotonic()
                if connection is None and len(text) > MAX_HELLO_BYTES:
                    put({"t": "error", "code": "unauthorized"})
                    break
                if len(text.encode()) > MAX_MESSAGE_BYTES:
                    note_bad("too_large")
                    put({"t": "error", "code": "too_large"})
                    continue
                try:
                    message = read_message(text)
                except ValueError:
                    note_bad("invalid")
                    put({"t": "error", "code": "invalid"})
                    if connection is None or len(text) > MAX_HELLO_BYTES:       # reading it cost more than sending it
                        break
                    continue
                kind, request_id = message.get("t"), message.get("id")
                if connection is None:
                    if kind != "hello":
                        put({"t": "error", "re": request_id, "code": "unauthorized"})
                        break
                    if type(message.get("protocol")) is not int or message["protocol"] < MIN_PROTOCOL \
                            or not isinstance(message.get("app", "0"), str) \
                            or _version(message.get("app", "0")) < _version(service.config.min_app):
                        put({"t": "error", "re": request_id, "code": "upgrade_required",
                                           "min_app": service.config.min_app})
                        break
                    try:
                        current = service.auth.session(str(message.get("token", "")))
                    except AuthError as problem:
                        note("refused", socket, code=problem.code)
                        put({"t": "error", "re": request_id, "code": problem.code})
                        break
                    client_id = message.get("client_id")
                    if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
                        note("refused", socket, current["account_id"], code="invalid")
                        put({"t": "error", "re": request_id, "code": "invalid", "detail": "bad client_id"})
                        break
                    if len(sockets[current["account_id"]]) >= SOCKETS_PER_ACCOUNT:
                        note("refused", socket, current["account_id"], code="rate_limited")
                        put({"t": "error", "re": request_id, "code": "rate_limited",
                                           "detail": "too many sockets"})
                        break
                    connection = Connection(current["account_id"], client_id, deliver,
                                            web=bool(message.get("web")), protocol=peer_protocol(message["protocol"]),
                                            session_hash=current["token_hash"])
                    service.hub.connected(connection)
                    note("connected", socket, connection.account_id)
                    waiting[address] -= 1
                    sockets[current["account_id"]].add(connection.id)
                    put({"t": "welcome", "re": request_id, "account_id": current["account_id"],
                                       "protocol": PROTOCOL,
                                       "characters": service.auth.characters(current["account_id"]),
                                       "server_time": int(time.time() * 1000)})
                    continue
                if kind == "push":
                    if not held and not too_many and not service.hub.push_delay(connection, len(text)):
                        pushes.add(connection, message)
                        continue
                    edit = message.get("map"), message.get("batch_id")
                    if edit in held_ids:                        # sent again after a join: one answer is enough
                        continue
                    raw = text.encode()                         # a text with one emoji takes four times that
                    if too_many or held_bytes + len(raw) > (
                            MAX_HELD_BYTES if sum(held_everywhere.values()) < ALL_HELD_BYTES else MIN_HELD_BYTES):
                        too_many = True                         # not even the ones that would fit: they may need this one
                        continue
                    held_ids.add(edit)
                    held.append(raw)
                    held_bytes += len(raw)
                    held_everywhere[connection.id] = held_bytes
                    if held_task is None or held_task.done():
                        held_task = asyncio.create_task(run_held(connection))
                    continue
                if len(text) > MAX_HELLO_BYTES:                 # only edits are long
                    note_bad("invalid")
                    put({"t": "error", "re": request_id, "code": "invalid"})
                    break
                pushes.run()                 # the answers keep the order of the messages
                if kind == "ping":
                    put({"t": "pong", "re": request_id, "server_time": int(time.time() * 1000)})
                elif kind == "join":
                    if unsent and not await client_reads():     # one whole map at a time
                        break
                    await SharedFrameProtocol.wait_for_memory()
                    service.hub.join(connection, message.get("map"), message.get("last_seq") or 0, request_id)
                elif kind == "leave":
                    service.hub.leave(connection, message.get("map"))
                elif kind == "presence":
                    service.hub.report_presence(connection, message)
        except WebSocketDisconnect:
            pass
        finally:
            if held_task is not None:
                held_task.cancel()          # the app still has these edits, and sends them again
            if connection is not None:
                held_everywhere.pop(connection.id, None)
                pushes.run()
                waiting[address] += 1
                service.hub.disconnect(connection)
                sockets[connection.account_id].discard(connection.id)
            put(None)
            try:
                await asyncio.wait_for(writer_task, HELLO_SECONDS)
            except TimeoutError:
                if protocol is not None:        # it reads nothing: let go of what is waiting
                    protocol.abort()
            except Exception:   # noqa: BLE001 - the socket is gone
                pass
            try:
                await socket.close()
            except Exception:   # noqa: BLE001
                pass

    routes = [
        Route("/login", login), Route("/dev/sso", dev_sso), Route("/sso/callback", sso_callback),
        Route("/admin/link-wallet", link_wallet),
        Route("/api/login/exchange", exchange, methods=["POST"]),
        Route("/api/logout", api(logout), methods=["POST"]),
        Route("/api/sessions", api(sessions_list)),
        Route("/api/sessions/current/defer", defer, methods=["POST"]),
        Route("/api/sessions/{session}", api(session_delete), methods=["DELETE"]),
        Route("/api/account", api(account_get)),
        Route("/api/account/delete", api(account_delete), methods=["POST"]),
        Route("/api/account/export", api(account_export)),
        Route("/api/account/characters", api(link_character), methods=["POST"]),
        Route("/api/account/characters/{char_id:int}", api(unlink_character), methods=["DELETE"]),
        Route("/api/maps", api(maps_create, whole_map=True), methods=["POST"]),
        Route("/api/maps/{map_id}", api(map_get)),
        Route("/api/maps/{map_id}/delete", api(map_delete), methods=["POST"]),
        Route("/api/maps/{map_id}/invites", api(invites_create), methods=["POST"]),
        Route("/api/maps/{map_id}/invites/{code}", api(invite_delete), methods=["DELETE"]),
        Route("/api/maps/{map_id}/members/{account:int}", api(member_patch), methods=["PATCH"]),
        Route("/api/maps/{map_id}/members/{account:int}", api(member_delete), methods=["DELETE"]),
        Route("/api/maps/{map_id}/corp", api(corp_settings), methods=["POST"]),
        Route("/api/maps/{map_id}/corp-join", api(corp_join), methods=["POST"]),
        Route("/api/maps/{map_id}/access", api(access_add), methods=["POST"]),
        Route("/api/maps/{map_id}/access/{kind}/{subject:int}", api(access_delete), methods=["DELETE"]),
        Route("/api/invites/{code}/accept", api(invite_accept), methods=["POST"]),
        Route("/api/billing/quote", api(billing_quote)),
        Route("/api/health", health),
        Route(WORMHOLE_DATA_ROUTE, wormhole_data),
        WebSocketRoute("/ws", websocket),
    ]
    https = service.config.base_url.startswith("https://")

    async def failed(request: Request, problem: Exception) -> Response:
        """Answer after an error nobody expected; Starlette logs it. It is outside the middleware, so with the headers."""
        return JSONResponse({"error": "internal"}, 500, headers=security_headers(https) | {"Cache-Control": "no-store"})
    app = Starlette(routes=routes, exception_handlers={Exception: failed}, middleware=[
        Middleware(SecurityHeaders, https=https)])
    app.router.redirect_slashes = False       # it would build the address from the Host header
    app.state.service = service
    return app
