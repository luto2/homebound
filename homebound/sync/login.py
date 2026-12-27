"""The desktop half of the SSO login: a one-shot loopback listener on 127.0.0.1 (plan §6)."""
import base64
import hashlib
import secrets
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .protocol import proof_state

DONE_STYLE = (b"body{font:16px system-ui;background:#0f1216;color:#d8dee6;display:grid;place-items:center;"
              b"height:100vh;margin:0}")
DONE_PAGE = (b"<!doctype html><meta charset='utf-8'><title>Homebound</title>"
             b"<style>" + DONE_STYLE + b"</style><body><p>Signed in. You can close this tab and go back to Homebound.</p>")


START_PATH, COOKIE = "/start", "homebound_login"


STYLE_HASH = base64.b64encode(hashlib.sha256(DONE_STYLE).digest()).decode()
PAGE_HEADERS = {"Content-Security-Policy": f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; frame-ancestors 'none'; "
                                           "base-uri 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                "Cross-Origin-Opener-Policy": "same-origin", "Cache-Control": "no-store"}


class LoopbackLogin:
    """Waits for the browser to come back with the one-time code.

    ``on_code(code)`` is called from the listener thread with the code once the state matched.

    Other users of the computer can see the address a browser is started with, so that is only a page here
    (:meth:`start_url`). It sends the first browser that opens it on to the login and gives it a cookie, and only
    the browser with the cookie can come back. A second one means somebody else has the address: the login ends.
    """

    def __init__(self, on_code: Callable[[str], object], on_taken: Callable[[], object] = lambda: None) -> None:
        """Pick a random secret and a free port and start listening; ``on_taken()``: the start page was opened twice."""
        self.verifier = secrets.token_urlsafe(32)
        self.state = proof_state(self.verifier)
        self.on_code, self.on_taken = on_code, on_taken
        self.target: str | None = None           # where the start page leads
        self.cookie: str | None = None           # what the browser that opened it got
        self.taken = False
        self.lock = threading.Lock()
        login = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5                  # seconds for a connection that says nothing

            def start(self) -> None:
                """Send the first browser on; end the login for a second one."""
                with login.lock:
                    first, login.taken = login.cookie is None, login.taken or login.cookie is not None
                    if first:
                        login.cookie = secrets.token_urlsafe(32)
                if first:
                    self.send_response(302)
                    self.send_header("Location", login.target or "")
                    self.send_header("Set-Cookie", f"{COOKIE}={login.cookie}; Path=/; HttpOnly; SameSite=Lax")
                    self.end_headers()
                    return
                self.refuse(b"This sign-in link was opened twice. Please start again in Homebound.")
                login.on_taken()

            def refuse(self, text: bytes) -> None:
                """Answer with an error."""
                self.send_response(400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(text)

            def end_headers(self) -> None:
                """Send the security headers with every answer."""
                for name, value in PAGE_HEADERS.items():
                    self.send_header(name, value)
                super().end_headers()

            def is_our_browser(self) -> bool:
                """Return whether this browser opened the start page, and nobody else did."""
                if login.target is None:
                    return True
                if login.taken or not login.cookie:
                    return False
                ours = f"{COOKIE}={login.cookie}".encode()
                # by hand: http.cookies gives up at the odd cookies that other programs on this computer may set
                return any(secrets.compare_digest(part.strip().encode(), ours)
                           for part in self.headers.get("Cookie", "").split(";"))

            def do_GET(self) -> None:   # noqa: N802 - http.server's name
                url = urlparse(self.path)
                query = parse_qs(url.query)
                if url.path == START_PATH and login.target is not None:
                    self.start()
                    return
                if not self.is_our_browser():
                    self.refuse(b"This browser didn't start this sign-in. Please start again in Homebound.")
                    return
                if url.path != "/cb" or not secrets.compare_digest(query.get("state", [""])[0].encode(), login.state.encode()) or not query.get("code"):
                    self.refuse(b"This sign-in link doesn't belong to this Homebound window.")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(DONE_PAGE)
                threading.Thread(target=login.stop, daemon=True).start()
                login.on_code(query["code"][0])

            def log_message(self, *args) -> None:
                pass

        try:
            # a thread per connection: a silent one must hold up neither the browser nor stop()
            self.server: HTTPServer | None = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError:
            self.server = None            # no loopback: the user pastes the code instead
        self.port = self.server.server_address[1] if self.server else None
        if self.server:
            threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def start_url(self, target: str) -> str:
        """Return the address to open in the browser for a login at ``target``."""
        if self.port is None:
            return target
        self.target = target
        return f"http://127.0.0.1:{self.port}{START_PATH}"

    def stop(self) -> None:
        """Stop listening."""
        if self.server is not None:
            server, self.server = self.server, None
            server.shutdown()
            server.server_close()
