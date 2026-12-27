"""Regressions of the OWASP review of 2026-12-22: each test is an attack that worked before."""
import asyncio
import json
import logging
import time
from pathlib import Path

import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

import homebound_server.app as app_module
from conftest import HOME
from homebound.sync.hlc import format_hlc
from homebound.sync.protocol import MAX_MESSAGE_BYTES
from homebound_server.__main__ import HideQuery, set_up_logging
from server_helpers import Harness, Socket, setup_map, system_op

A, B = "aaaaaaaa", "bbbbbbbb"
KIRA, BOB, ALT = 91000001, 91000002, 91000003


@pytest.fixture
def harness() -> Harness:
    """A fresh server."""
    return Harness()


def character_ids(harness: Harness, token: str) -> list[int]:
    """The characters on the account behind a token."""
    return [character["char_id"] for character in harness.api("GET", "/api/account", token).json()["characters"]]


def test_a_link_url_sent_to_someone_else_links_nothing(harness) -> None:
    """The victim logs in through the attacker's link URL: their character stays off the attacker's account."""
    attacker, other = harness.login(KIRA, "Kira"), harness.login(BOB, "Bob")
    link = harness.api("POST", "/api/account/characters", attacker).json()["link_code"]
    code = harness.login_code(ALT, "Victim", link)
    assert character_ids(harness, attacker) == [KIRA]              # the callback alone changed nothing
    assert harness.exchange(code).status_code == 401              # without a session (the victim's app)
    link = harness.api("POST", "/api/account/characters", attacker).json()["link_code"]
    assert harness.exchange(harness.login_code(ALT, "Victim", link), other).status_code == 401      # another account's
    victim = harness.login(ALT, "Victim")
    assert character_ids(harness, victim) == [ALT] and character_ids(harness, attacker) == [KIRA]


def test_linking_an_alt_works_from_the_app_that_started_it(harness) -> None:
    """The app's own session claims the alt, once."""
    token = harness.login(KIRA, "Kira")
    link = harness.api("POST", "/api/account/characters", token).json()["link_code"]
    code = harness.login_code(ALT, "Alt", link)
    assert harness.exchange(code, token).status_code == 200
    assert character_ids(harness, token) == [KIRA, ALT]
    assert harness.exchange(code, token).status_code == 401


def test_a_login_code_needs_its_state(harness) -> None:
    """Leaving the state out doesn't skip the check."""
    assert harness.exchange(harness.login_code(KIRA, "Kira"), state="").status_code == 401


@pytest.mark.parametrize("end", ["logout", "suspend"])
def test_an_open_socket_ends_with_its_session(harness, end) -> None:
    """Signing out closes the socket at once; the admin CLI's suspend with the next job run."""
    map_id, _, bob = setup_map(harness)
    socket = Socket(harness, bob, B)
    socket.join(map_id)
    if end == "logout":
        harness.api("POST", "/api/logout", bob)
    else:
        harness.service.db.execute("UPDATE accounts SET suspended_at='2026-12-22T00:00:00Z'")
        assert harness.service.close_ended_sessions() == 1
    assert socket.until("bye")["reason"] == "session_revoked"
    with pytest.raises(WebSocketDisconnect):
        socket.push(map_id, [system_op(HOME.id, 5, B, full=False, notes="after")])
    assert harness.service.hub.connections == {} and not harness.service.hub.subscribers.get(map_id)


def test_a_socket_whose_session_works_stays_open(harness) -> None:
    """Another device signing out doesn't touch this one."""
    map_id, kira, bob = setup_map(harness)
    socket = Socket(harness, bob, B)
    socket.join(map_id)
    harness.api("POST", "/api/logout", kira)
    assert socket.push(map_id, [system_op(HOME.id, 5, B, full=False, notes="still")])["t"] == "ack"
    socket.close()


def test_an_op_from_the_far_future_is_refused(harness) -> None:
    """Such a stamp would win every later merge, so nobody could change the system again."""
    map_id, kira, bob = setup_map(harness)
    socket = Socket(harness, bob, B)
    socket.join(map_id)
    now = int(time.time() * 1000)
    future = {"e": "system", "k": HOME.id, "del": True, "hlc": "ffffffffffff-ffff", "c": B}
    assert socket.push(map_id, [future])["code"] == "clock_ahead"
    assert socket.push(map_id, [system_op(HOME.id, now + 3600_000, B, full=False, notes="wrong zone")])["t"] == "ack"
    socket.close()
    made = harness.api("POST", "/api/maps", kira, json={"name": "Two", "client_id": A, "ops": [
        system_op(HOME.id, 1, A) | {"hlc": format_hlc(now + 48 * 3600_000, 0)}]})
    assert made.status_code == 400 and made.json()["error"] == "clock_ahead"


def test_presence_is_limited_but_stopping_always_works(harness) -> None:
    """Reports past the burst aren't sent on; the one that stops sharing is."""
    map_id, kira, bob = setup_map(harness)
    watcher, sender = Socket(harness, kira, A), Socket(harness, bob, B)
    watcher.join(map_id)
    sender.join(map_id)
    states = ("online", "recent")
    for index in range(200):
        sender.send({"t": "presence", "map": map_id, "char_id": BOB, "system_id": HOME.id, "state": states[index % 2]})
    sender.send({"t": "presence", "map": map_id, "char_id": BOB, "system_id": None})
    seen = 0
    while watcher.until("presence", limit=300)["system_id"] is not None:
        seen += 1
    assert 1 <= seen < 100
    watcher.close()
    sender.close()


def test_a_socket_without_a_hello_is_closed(harness, monkeypatch) -> None:
    """It has a few seconds to say who it is, and one address can't hold many of them."""
    monkeypatch.setattr(app_module, "HELLO_SECONDS", 0.2)
    start = time.monotonic()
    with harness.client.websocket_connect("/ws") as socket:
        with pytest.raises(WebSocketDisconnect):
            socket.receive_json()
    assert time.monotonic() - start < 10                            # the hello deadline, not the 90 s of silence
    monkeypatch.setattr(app_module, "WAITING_SOCKETS_PER_ADDRESS", 0)
    with pytest.raises(WebSocketDisconnect):
        with harness.client.websocket_connect("/ws"):
            pass


def test_a_huge_body_is_refused(harness) -> None:
    """Also on the exchange, which needs no session."""
    body = b" " * (app_module.MAX_BODY_BYTES + 1)
    assert harness.client.post("/api/login/exchange", content=body).status_code == 413
    assert app_module.MAX_BODY_BYTES > MAX_MESSAGE_BYTES


def test_a_sold_character_gives_the_seller_nothing(harness) -> None:
    """Logging in with another character keeps the account, but the flagged one stops counting."""
    harness.eve.corps[KIRA], harness.eve.corps[ALT] = 98000001, 98000002
    token = harness.login(KIRA, "Kira")
    link = harness.api("POST", "/api/account/characters", token).json()["link_code"]
    token = harness.login(ALT, "Alt", link=link, token=token)
    account_id = harness.api("GET", "/api/account", token).json()["account_id"]
    harness.eve.corps[ALT] = 1000044                                # sold: through an NPC corp ...
    assert harness.service.poll_affiliations()["flagged"] == [ALT]
    harness.eve.corps[ALT] = 98000777                               # ... into the buyer's
    token = harness.login(KIRA, "Kira")
    harness.service.poll_affiliations()
    assert not harness.service.corps.account_in_corp(account_id, 98000777)
    assert harness.service.corps.account_in_corp(account_id, 98000001)
    needs = {character["char_id"]: character["needs_login"]
             for character in harness.api("GET", "/api/account", token).json()["characters"]}
    assert needs == {KIRA: False, ALT: True}
    harness.login(ALT, "Alt")                                       # not sold after all: its own login brings it back
    assert harness.service.corps.account_in_corp(account_id, 98000777)


def test_a_login_that_overlaps_the_corp_check_does_not_hide_a_sale(harness) -> None:
    """The alt's login code from before the check is traded after it: the sold character still gives nothing."""
    harness.eve.corps[KIRA], harness.eve.corps[ALT] = 98000001, 98000002
    token = harness.login(KIRA, "Kira")
    link = harness.api("POST", "/api/account/characters", token).json()["link_code"]
    token = harness.login(ALT, "Alt", link=link, token=token)
    account_id = harness.api("GET", "/api/account", token).json()["account_id"]
    harness.eve.corps[ALT] = 1000044
    code = harness.login_code(KIRA, "Kira")
    assert harness.service.poll_affiliations()["flagged"] == [ALT]
    token = harness.exchange(code).json()["token"]
    harness.eve.corps[ALT] = 98000777                               # the buyer's
    harness.service.poll_affiliations()
    assert harness.api("GET", "/api/account", token).status_code == 200
    assert not harness.service.corps.account_in_corp(account_id, 98000777)
    harness.login(ALT, "Alt")
    assert harness.service.corps.account_in_corp(account_id, 98000777)


def test_a_huge_path_does_not_fill_the_log() -> None:
    """The access line is cut."""
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/" + "x" * 60_000, "1.1", 404), None)
    assert HideQuery().filter(record) and len(record.getMessage()) < 300


def test_the_deploy_script_checks_the_very_tag_it_deploys() -> None:
    """``verify-tag tags/v1`` would look at the tag ``v1``: the full name can't be read in two ways."""
    script = (Path(__file__).parent.parent / "packaging" / "server" / "hb-deploy").read_text(encoding="utf-8")
    assert 'verify-tag "refs/tags/$tag"' in script


def test_invite_codes_are_long_and_cannot_be_tried_out(harness) -> None:
    """60 bits, and ten wrong ones a minute."""
    map_id, kira, bob = setup_map(harness)
    code = harness.api("POST", f"/api/maps/{map_id}/invites", kira, json={"role": "editor"}).json()["code"]
    assert len(code) == len("INV-") + 12
    answers = [harness.api("POST", f"/api/invites/INV-{index:06d}/accept", bob).status_code for index in range(12)]
    assert answers == [400] * 10 + [429] * 2
    assert harness.api("POST", f"/api/invites/{code}/accept", kira).status_code != 429     # per account


def test_secrets_in_urls_stay_out_of_the_log(harness, caplog, monkeypatch) -> None:
    """The webhook's token and the query strings of the login routes."""
    class Refuses:
        def post(self, url, json):
            return httpx.Response(404, request=httpx.Request("POST", url))

    harness.service.events.webhook = "https://discord.example/webhooks/1/SECRET"
    harness.service.events.server_problem("disk 81%")
    harness.service.events.flush(Refuses())
    assert "404" in caplog.text and "SECRET" not in caplog.text
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", "/sso/callback?code=SECRET", "1.1", 200), None)
    assert HideQuery().filter(record) and record.getMessage() == '1.2.3.4:5 - "GET /sso/callback HTTP/1.1" 200'
    client_log, access_log = logging.getLogger("httpx"), logging.getLogger("uvicorn.access")
    caplog.set_level(logging.INFO)                                  # the root logger, as on the server
    monkeypatch.setattr(access_log, "filters", [])
    level = client_log.level
    client_log.setLevel(logging.NOTSET)
    try:
        assert client_log.isEnabledFor(logging.INFO)
        set_up_logging()
        assert not client_log.isEnabledFor(logging.INFO)
        assert [type(added) for added in access_log.filters] == [HideQuery]
    finally:
        client_log.setLevel(level)


def test_a_made_up_callback_does_not_ask_eve(harness) -> None:
    """The state is checked first."""
    asked = []
    harness.service.eve.login = lambda code: asked.append(code)
    assert harness.client.get("/sso/callback", params={"code": "x", "state": "nope"}).status_code == 400
    assert asked == []


def test_only_the_managers_see_the_payer(harness) -> None:
    """A viewer gets the map's state, not the balance and code of whoever pays."""
    map_id, kira, bob = setup_map(harness, role="viewer")
    status = harness.api("GET", f"/api/maps/{map_id}", bob).json()["status"]
    assert "balance" not in status and "payer_code" not in status and status["state"] == "active"
    assert harness.api("GET", f"/api/maps/{map_id}", kira).json()["status"]["balance"] > 0
    socket = Socket(harness, bob, B)
    socket.send({"t": "join", "id": 2, "map": map_id, "last_seq": 0})
    assert "payer_code" not in socket.until("status")
    socket.close()


def test_responses_carry_the_security_headers(harness) -> None:
    """On pages, the API and errors; HSTS only when the server is behind HTTPS."""
    for path in ("/login", "/api/health", "/api/account"):
        headers = harness.client.get(path).headers
        assert headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in headers["content-security-policy"]
        assert headers["cache-control"] == "no-store" and "strict-transport-security" not in headers
    sent: list = []

    async def run() -> None:
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"cache-control", b"max-age=60")]})

        async def send(message):
            sent.append(message)
        await app_module.SecurityHeaders(app, https=True)({"type": "http"}, None, send)
    asyncio.run(run())
    headers = dict(sent[0]["headers"])
    assert headers[b"strict-transport-security"] and headers[b"cache-control"] == b"max-age=60"


def test_errors_do_not_show_their_insides(harness) -> None:
    """Neither a bad body nor a broken database."""
    token = harness.login(KIRA, "Kira")
    bad = harness.api("POST", "/api/maps", token, content=b"{")
    assert bad.status_code == 400 and "char" not in json.dumps(bad.json())
    harness.service.db.one = harness.service.db.value = lambda *_: 1 / 0
    health = harness.client.get("/api/health")
    assert health.status_code == 503 and "division" not in health.text
