"""Nobody can fill the server's memory or stop it for the others, signed in or not."""
import asyncio
import base64
import http.client
import json
import os
import socket
import struct
import time
import zlib

import httpx
import pytest
from starlette.websockets import WebSocketDisconnect
from websockets.frames import Frame, Opcode
from websockets.protocol import State

from conftest import HOME, pick_system
from homebound.mapdb.store import Store
from homebound.sync.hlc import format_hlc
from homebound.sync.merge import EntityState, MapState
from homebound.validation import is_time
from homebound_server import app as app_module, esi as esi_module, frames as frames_module, hub as hub_module
from homebound_server.__main__ import UVICORN_OPTIONS
from homebound_server.app import create_app, network_of
from homebound_server.frames import SharedFrameProtocol
from homebound_server.maps import MapError
from server_helpers import Harness, Socket, free_port, run_app, setup_map, system_op


class RawSocket:
    """A WebSocket client that never reads after the handshake."""

    def __init__(self, port: int) -> None:
        """Shake hands, with compression."""
        self.link = socket.create_connection(("127.0.0.1", port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.link.sendall((f"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                           "Sec-WebSocket-Extensions: permessage-deflate; client_no_context_takeover\r\n\r\n").encode())
        assert b" 101 " in self.link.recv(4096)

    @staticmethod
    def packed(message: dict | list) -> bytes:
        """Return a compressed text frame."""
        packer = zlib.compressobj(9, wbits=-12)
        data = (packer.compress(json.dumps(message).encode()) + packer.flush(zlib.Z_SYNC_FLUSH))[:-4]
        size = bytes([0x80 | len(data)]) if len(data) < 126 else b"\xfe" + struct.pack(">H", len(data))
        return b"\xc1" + size + b"\0\0\0\0" + data


def test_compressed_messages_are_unpacked_one_piece_at_a_time(monkeypatch) -> None:
    """A thousand messages of 250 kB in 300 kB of traffic: the server never holds more than a few of them."""
    waiting: list[int] = []
    unpack = SharedFrameProtocol.unpack

    def watched(protocol) -> None:
        unpack(protocol)
        waiting.append(protocol.queue.qsize())
    monkeypatch.setattr(SharedFrameProtocol, "unpack", watched)
    port = free_port()
    harness = Harness()
    hello = {"t": "hello", "token": harness.login(91000001, "Kira"), "client_id": "a" * 8, "protocol": 3, "app": "9.0.0"}
    with run_app(create_app(harness.service), port, **UVICORN_OPTIONS):
        raw = RawSocket(port)
        raw.link.sendall(RawSocket.packed(hello) + RawSocket.packed({"t": "push", "id": "A" * 250_000}) * 1000)
        time.sleep(0.5)
        raw.link.close()
    assert len(waiting) > 20 and max(waiting) < 40


def test_an_answer_does_not_repeat_a_long_id() -> None:
    """Else a client could make the server hold what it sends."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)
    link.send({"t": "ping", "id": "x" * 101})
    assert link.until("pong", limit=100)["re"] is None
    link.send({"t": "push", "id": 7, "map": map_id, "batch_id": "b" * 101, "ops": []})
    answer = link.until("reject")
    assert (answer["re"], answer["batch_id"], answer["code"]) == (7, None, "invalid")
    link.send({"t": "push", "id": 8, "map": map_id, "batch_id": "b", "ops": [{"e": "y" * 9000}]})
    assert len(link.until("reject")["detail"]) == hub_module.MAX_DETAIL
    link.close()


def test_request_bodies_are_small_and_in_time(monkeypatch) -> None:
    """Only the upload of a map may be large; one that never ends is given up."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    big = {"code": "x" * app_module.MAX_SMALL_BODY_BYTES}
    assert harness.client.post("/api/login/exchange", json=big).status_code == 413
    assert harness.api("POST", "/api/account/delete", kira, json=big).status_code == 413
    assert harness.api("POST", "/api/maps", kira, json=big | {"client_id": "a" * 8, "name": ""}).status_code == 400

    class Slow:
        async def stream(self):
            yield b"{"
            await asyncio.sleep(5)
    started = time.monotonic()
    with pytest.raises(ValueError, match="too long"):
        asyncio.run(app_module.read_body(Slow(), seconds=0.05))
    assert time.monotonic() - started < 2


def test_a_login_limit_counts_a_whole_ipv6_network() -> None:
    """An IPv6 customer has 2^64 addresses."""
    def of(host: str) -> str:
        return network_of(type("Request", (), {"client": type("Client", (), {"host": host})})())
    assert of("2001:db8::1") == of("2001:db8::ffff:1") != of("2001:db8:0:1::1")
    assert of("192.0.2.1") == of("::ffff:192.0.2.1") != of("192.0.2.2")
    assert of("testclient") == "testclient"


def test_a_full_map_takes_no_more_text(monkeypatch) -> None:
    """A map has a size its members' apps can still load; what was replaced doesn't count."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)

    def note(number: int, text: str) -> dict:
        return link.push(map_id, [system_op(HOME.id, number, "a" * 8, full=False, custom_name=None, pinned=0, notes=text)])
    monkeypatch.setattr(hub_module, "MAX_MAP_BYTES", 6000)
    for number in range(8):
        assert note(5000 + number, str(number) * 3000)["t"] == "ack"
    harness.service.hub.sizes.clear()
    monkeypatch.setattr(hub_module, "MAX_MAP_BYTES", 2000)
    assert note(6000, "x" * 3001)["code"] == "too_large"
    delete = {key: value for key, value in system_op(HOME.id, 6001, "a" * 8).items() if key in ("e", "k", "hlc", "c")}
    assert link.push(map_id, [delete | {"del": True}])["t"] == "ack"
    link.close()


def test_a_web_page_cannot_open_the_socket() -> None:
    """A browser sends where the page is from; the app sends nothing."""
    harness = Harness()
    with pytest.raises(Exception):     # noqa: B017 - the test client's own kind of refusal
        with harness.client.websocket_connect("/ws", headers={"origin": "https://evil.example"}):
            pass
    with harness.client.websocket_connect("/ws") as link:
        link.send_json({"t": "ping", "id": 1})
        assert link.receive_json()["code"] == "unauthorized"


@pytest.mark.parametrize("unreadable", ["2026-01-01T00:00:00", "2026-02-30T00:00:00+00:00", "soon", 5])
def test_a_map_file_with_unreadable_times_opens(tmp_path, unreadable) -> None:
    """The bad ones are emptied, or set to now where a time is needed; good ones stay."""
    path = tmp_path / "map.db"
    store = Store(path)
    store.add_system(HOME.id)
    store.database.execute("UPDATE systems SET added_at='x', scanned_at=?, cut_off_at='2026-01-01T00:00:00+00:00'",
                           (unreadable,))
    store.database.commit()
    store.close()
    store = Store(path)
    system = store.system(HOME.id)
    assert system.added_at.startswith("20") and system.scanned_at is None and system.cut_off_at == "2026-01-01T00:00:00+00:00"
    store.close()


def test_deleting_makes_room_on_a_full_map(monkeypatch) -> None:
    """The long texts of deleted entries go, a shorter note is always taken, and a revived system is complete."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)
    other = pick_system("C2").id

    def note(system_id: int, number: int, text: str, full: bool = False) -> dict:
        values = {} if full else {"custom_name": None, "pinned": 0}
        return link.push(map_id, [system_op(system_id, number, "a" * 8, full=full, **values, notes=text)])
    assert note(other, 5000, "x" * 3000, full=True)["t"] == note(HOME.id, 5001, "y" * 3000)["t"] == "ack"
    monkeypatch.setattr(hub_module, "MAX_MAP_BYTES", 5000)
    harness.service.hub.sizes.clear()
    assert note(HOME.id, 5002, "y" * 3500)["code"] == "too_large"
    old = [system_op(HOME.id, 1, "a" * 8, full=False, custom_name=None, pinned=0, notes="")] * 3
    grow = system_op(other, 5003, "a" * 8, full=False, custom_name=None, pinned=0, notes="x" * 3500)
    assert link.push(map_id, [*old, grow])["code"] == "too_large"        # old edits free nothing
    assert note(HOME.id, 5004, "y" * 2900)["t"] == "ack"
    delete = {key: value for key, value in system_op(other, 5005, "a" * 8).items() if key in ("e", "k", "hlc", "c")}
    assert link.push(map_id, [delete | {"del": True}])["t"] == "ack"
    assert harness.service.hub.size(map_id) < 5000
    assert note(other, 5006, "back", full=True)["t"] == "ack"
    assert harness.service.hub.state(map_id).get("system", other).fields["notes"] == "back"
    link.close()


def test_a_flood_before_the_hello_holds_up_nobody() -> None:
    """A stranger's messages are small and end at the first wrong one, so the server still answers others at once."""
    port, frame = free_port(), RawSocket.packed([[]] * 60_000)
    with run_app(create_app(Harness().service), port, **UVICORN_OPTIONS):
        raw = RawSocket(port)
        raw.link.sendall(frame * 900)
        started = time.monotonic()
        assert httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=10).status_code == 200
        assert time.monotonic() - started < 0.5
        raw.link.close()


def test_the_client_s_close_is_read_although_the_server_closed_first() -> None:
    """It can wait behind other messages; the connection must not stay open until a timeout."""
    port = free_port()
    with run_app(create_app(Harness().service), port, **UVICORN_OPTIONS):
        raw = RawSocket(port)
        hello = json.dumps({"t": "hello", "token": "wrong", "client_id": "a" * 8, "protocol": 3}).encode()
        ping = json.dumps({"t": "ping", "id": "x" * 90}).encode()
        raw.link.sendall(Frame(Opcode.TEXT, hello).serialize(mask=True) + Frame(Opcode.TEXT, ping).serialize(mask=True) * 400
                         + Frame(Opcode.CLOSE, b"\x03\xe8").serialize(mask=True))
        raw.link.settimeout(3)
        while raw.link.recv(65536):
            pass
        raw.link.close()


def test_a_ping_during_a_big_download_is_answered_after_it() -> None:
    """The app pings every 20 s, also while its line is busy with a map; only the newest ping counts."""
    class Transport:
        def __init__(self) -> None:
            self.written: list[bytes] = []

        def write(self, data: bytes) -> None:
            self.written.append(data)

    class Conn:
        state = State.OPEN
        pongs = iter((b"one", b"two", b"three"))

        def data_to_send(self) -> list[bytes]:
            return [next(self.pongs)]
    protocol = SharedFrameProtocol.__new__(SharedFrameProtocol)
    protocol.transport, protocol.conn, protocol.writable = Transport(), Conn(), asyncio.Event()     # type: ignore[assignment]
    protocol.disconnected = protocol.close_sent = False
    protocol.handle_ping()
    protocol.handle_ping()
    assert protocol.transport.written == []
    protocol.resume_writing()
    assert protocol.transport.written == [b"two"]
    protocol.handle_ping()
    assert protocol.transport.written == [b"two", b"three"]


def test_times_stay_within_this_century(tmp_path) -> None:
    """Hours are added to them: with one at the end of the calendar the map couldn't be opened."""
    good = ("2026-12-27T10:00:00+00:00", "2026-12-27T10:00:00.123456+02:00", "2026-12-27T10:00:00Z")
    bad = ("9999-12-31T23:59:59+00:00", "0001-01-01T00:00:00+14:00", "20261227T100000+0000", "2026-13-01T00:00:00+00:00",
           "2026-12-27T10:00:00", "2026-12-27")
    assert [is_time(text) for text in good + bad] == [True] * 3 + [False] * 6
    path = tmp_path / "map.db"
    with Store(path) as store:
        store.add_system(HOME.id)
        store.database.execute("UPDATE systems SET added_at=?, scanned_at=?", (bad[0], bad[0]))
        store.database.commit()
    with Store(path) as store:
        assert tuple(store.database.execute("SELECT added_at < '2100', scanned_at FROM systems").fetchone()) == (1, None)


def test_hole_numbers_stay_in_range() -> None:
    """After the last number a taken one is replaced by a free one, not by one the apps refuse."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)

    def signature(name: str, number: int, hole: int) -> dict:
        fields = {"kind": "sig", "hole_index": hole}
        return {"e": "signature", "k": [HOME.id, name], "f": fields, "full": True, "hlc": system_op(HOME.id, number, "a" * 8)["hlc"],
                "c": "a" * 8}
    answers = [link.push(map_id, [signature(name, 5000 + index, 1000)]) for index, name in enumerate(("AAA-111", "BBB-222"))]
    assert [answer["t"] for answer in answers] == ["ack", "ack"], answers
    fields = harness.service.hub.state(map_id).get("signature", (HOME.id, "BBB-222")).fields
    assert fields["hole_index"] == 1
    link.close()


def test_values_must_have_their_exact_type() -> None:
    """The text "false" isn't false, and a number isn't a text."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    for body in ({"role": "viewer", "hours": "72"}, {"role": "viewer", "uses": 1.5}, {"role": "viewer", "uses": True}):
        assert harness.api("POST", f"/api/maps/{map_id}/invites", kira, json=body).status_code == 400


def test_a_session_can_change_only_so_much_a_minute(monkeypatch) -> None:
    """Reading goes on, and the owner can still sign out a stolen session that uses up its share."""
    monkeypatch.setattr(app_module, "CHANGES_PER_MINUTE", 3)
    harness = Harness()
    kira, bob = harness.login(91000001, "Kira"), harness.login(91000002, "Bob")
    codes = [harness.api("POST", "/api/invites/INV-NOTHING/accept", kira).status_code for _ in range(4)]
    assert codes[3] == 429 and 429 not in codes[:3]
    assert harness.api("GET", "/api/account", kira).status_code == 200
    assert harness.api("POST", "/api/invites/INV-NOTHING/accept", bob).status_code != 429
    assert harness.api("GET", "/api/account/export", kira).status_code == 429
    other = harness.login(91000001, "Kira")
    listed = harness.api("GET", "/api/sessions", other).json()
    stolen = next(each["id"] for each in listed["sessions"] if each["id"] != listed["current"])
    assert harness.api("DELETE", f"/api/sessions/{stolen}", other).status_code == 200
    assert harness.api("GET", "/api/account", kira).status_code == 401


def test_an_account_can_have_only_so_many_names_looked_up_a_minute(monkeypatch) -> None:
    """Also with a second session: each lookup is a request to EVE, which counts errors for the whole server."""
    monkeypatch.setattr(app_module, "LOOKUPS_PER_MINUTE", 3)
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    again, path = harness.login(91000001, "Kira"), f"/api/maps/{map_id}/access"
    codes = [harness.api("POST", path, token, json={"kind": "char", "value": str(91000001 + number)}).status_code
             for number, token in enumerate((kira, again, kira, again))]
    assert codes == [200, 200, 200, 429]


def test_players_cannot_use_up_the_errors_eve_allows(monkeypatch) -> None:
    """EVE answers nobody at an address after 100 errors a minute; the jobs need the rest."""
    left, clock = iter([80, 60, 59]), [1000.0]
    monkeypatch.setattr(esi_module.time, "monotonic", lambda: clock[0])
    eve = esi_module.Eve("id", "secret", "https://sync.example/sso/callback")

    def answer(request: httpx.Request) -> httpx.Response:
        remaining = next(left, None)
        if remaining is None:
            return httpx.Response(420)
        return httpx.Response(404, headers={"X-ESI-Error-Limit-Remain": str(remaining), "X-ESI-Error-Limit-Reset": "30"})
    eve.http = httpx.Client(transport=httpx.MockTransport(answer), event_hooks=eve.http.event_hooks)
    harness = Harness()
    harness.service.eve = eve
    codes = []
    for _ in range(3):
        with pytest.raises(MapError) as refused:
            harness.service.find_subject("char", "5")
        codes.append((refused.value.code, "busy" in refused.value.detail))
    assert codes == [("unavailable", False), ("unavailable", False), ("unavailable", True)]
    clock[0] += 31                                                  # the allowance starts anew
    assert eve.players_may_ask()
    next(left)
    with pytest.raises(httpx.HTTPStatusError):
        eve.names([5])                                              # 420: nothing at all for a minute
    clock[0] += 59
    assert not eve.players_may_ask()
    clock[0] += 2
    assert eve.players_may_ask()


def test_a_session_can_read_only_so_much_a_minute(monkeypatch) -> None:
    """Changes have their own share."""
    monkeypatch.setattr(app_module, "READS_PER_MINUTE", 3)
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    assert [harness.api("GET", "/api/account", kira).status_code for _ in range(4)] == [200, 200, 200, 429]
    assert harness.api("POST", "/api/invites/INV-NOTHING/accept", kira).status_code != 429


def test_an_unexpected_error_says_nothing_and_has_the_headers(monkeypatch) -> None:
    """The details are in the server's log."""
    from starlette.testclient import TestClient
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    monkeypatch.setattr(harness.service.auth, "characters", lambda account_id: 1 / 0)
    answer = TestClient(create_app(harness.service), raise_server_exceptions=False).get("/api/account", headers={"authorization": f"Bearer {kira}"})
    assert (answer.status_code, answer.json()) == (500, {"error": "internal"})
    assert answer.headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in answer.headers["content-security-policy"]


def test_kept_edits_have_a_largest_size(monkeypatch) -> None:
    """Writing the same note again and again leaves the map small, so the edits behind it are counted too."""
    monkeypatch.setattr(hub_module, "TAIL_MAX_BYTES", 20_000)
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)
    for number in range(20):
        op = system_op(HOME.id, 5000 + number, "a" * 8, full=False, custom_name=None, pinned=0, notes=str(number % 10) * 3000)
        assert link.push(map_id, [op])["t"] == "ack"
        kept = harness.service.db.one("SELECT sum(length(payload)) AS bytes, max(seq) AS top FROM ops WHERE map_id=?", (map_id,))
        assert kept["bytes"] <= 20_000 and kept["top"] == harness.service.hub.seq(map_id)
    link.send({"t": "join", "map": map_id, "last_seq": 1})          # what it missed is gone: it gets the whole map
    assert link.until("snapshot")["seq"] == harness.service.hub.seq(map_id)
    link.close()


def test_a_session_can_write_only_so_much(monkeypatch) -> None:
    """Over all its sockets; others go on, also the same player elsewhere, and it can go on later."""
    monkeypatch.setattr(hub_module, "WRITE_BURST", 5000)
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    now = [time.monotonic() + 10]
    monkeypatch.setattr(hub_module.time, "monotonic", lambda: now[0])
    elsewhere = harness.login(91000001, "Kira")
    links = [Socket(harness, token, client * 8, protocol=3)
             for token, client in ((kira, "a"), (kira, "c"), (bob, "b"), (elsewhere, "d"))]

    def write(link: Socket, client: str, number: int) -> dict:
        return link.push(map_id, [system_op(HOME.id, number, client * 8, full=False, custom_name=None, pinned=0, notes="x" * 3900)])
    hub = harness.service.hub
    first, second, *others = hub.connections.values()
    assert write(links[0], "a", 5000)["t"] == write(links[0], "a", 5001)["t"] == "ack"
    assert 0 < hub.push_delay(first, 1) < 1 and 0 < hub.push_delay(second, 1) < 1
    assert [hub.push_delay(each, 1) for each in others] == [0.0, 0.0]
    assert write(links[2], "b", 5003)["t"] == write(links[3], "d", 5005)["t"] == "ack"
    now[0] += 60
    assert write(links[1], "c", 5004)["t"] == "ack"
    for link in links:
        link.close()


def test_edits_over_the_limit_wait_in_order(monkeypatch) -> None:
    """After a long time offline: refusing one would lose the later ones that need it. Pings are answered meanwhile."""
    monkeypatch.setattr(hub_module, "SUSTAINED", 50.0)
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)
    count = int(hub_module.BURST) + 15
    pushes = [{"t": "push", "id": number, "map": map_id, "batch_id": f"b{number}", "ops": [
        system_op(HOME.id, 5000 + number, "a" * 8, full=False, custom_name=None, pinned=0, notes=str(number))]}
        for number in range(count)]
    for push in [*pushes, pushes[-1]]:              # the last one twice, as after a join
        link.send(push)
    link.send({"t": "ping", "id": "p"})
    answers = []
    while len(answers) < count + 1:
        message = link.ws.receive_json()
        if message["t"] in ("ack", "reject", "pong"):
            answers.append(message)
    acks = [message["batch_id"] for message in answers if message["t"] == "ack"]
    assert acks == [push["batch_id"] for push in pushes]
    assert answers[-1]["t"] == "ack"                # the pong didn't wait for them
    link.close()


def test_a_socket_that_ends_drops_the_edits_that_wait(monkeypatch) -> None:
    """The app sends them again; nothing goes on in the background."""
    monkeypatch.setattr(hub_module, "SUSTAINED", 2.0)       # the first one that waits would run after half a second
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    before, burst = harness.service.hub.seq(map_id), int(hub_module.BURST)
    with harness.client:                                    # one event loop, which goes on after the socket
        link = Socket(harness, kira, "a" * 8, protocol=3)
        for number in range(burst + 5):
            link.send({"t": "push", "id": number, "map": map_id, "batch_id": f"b{number}", "ops": [
                system_op(HOME.id, 5000 + number, "a" * 8, full=False, custom_name=None, pinned=0, notes=str(number))]})
        link.send({"t": "ping", "id": "p"})
        link.until("pong", limit=100)
        link.close()
        time.sleep(0.8)
        assert harness.service.hub.seq(map_id) == before + burst


def test_more_edits_than_may_wait_come_with_the_next_connection(monkeypatch) -> None:
    """The server never stops reading (that would end the keepalive), saves what it holds and ends the socket."""
    monkeypatch.setattr(hub_module, "SUSTAINED", 50.0)
    monkeypatch.setattr(app_module, "MAX_HELD_BYTES", 3000)
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    count = int(hub_module.BURST) + 60
    waiting = [{"t": "push", "id": number, "map": map_id, "batch_id": f"b{number}", "ops": [
        system_op(HOME.id, 5000 + number, "a" * 8, full=False, custom_name=None, pinned=0, notes=str(number))]}
        for number in range(count)]
    connections = 0
    while waiting:
        connections += 1
        link, acked = Socket(harness, kira, "a" * 8, protocol=3), []
        for push in waiting:
            link.send(push)
        with pytest.raises(WebSocketDisconnect):
            while len(acked) < len(waiting):
                message = link.ws.receive_json()
                assert message["t"] == "ack"
                acked.append(message["batch_id"])
            raise WebSocketDisconnect
        assert acked and acked == [push["batch_id"] for push in waiting[:len(acked)]]       # none left out
        waiting = waiting[len(acked):]
        link.close()
    assert connections > 1
    assert harness.service.hub.state(map_id).get("system", HOME.id).fields["notes"] == str(count - 1)


def test_slow_readers_share_one_limit(monkeypatch) -> None:
    """The one that has been slow for longest is dropped; who only just started may go on."""
    class Slow:
        """A client that leaves 100 bytes unread."""

        unread, aborted = 100, False

        def abort(self) -> None:
            """Note that it was dropped."""
            self.aborted = True
    old, older, fresh = Slow(), Slow(), Slow()
    now = time.monotonic()
    monkeypatch.setattr(frames_module, "UNREAD_MAX_BYTES", 200)
    monkeypatch.setattr(SharedFrameProtocol, "behind", {older: now - 50, old: now - 40, fresh: now})
    asyncio.run(SharedFrameProtocol.wait_for_memory())
    assert (older.aborted, old.aborted, fresh.aborted) == (True, False, False)
    monkeypatch.setattr(frames_module, "UNREAD_MAX_BYTES", 50)

    async def waits() -> None:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(SharedFrameProtocol.wait_for_memory(), 0.3)
    asyncio.run(waits())
    assert old.aborted and not fresh.aborted


def test_the_memory_of_a_map_counts_as_python_stores_it() -> None:
    """One emoji makes a whole note take four bytes for each character."""
    def weight(notes: str) -> int:
        return hub_module.memory_of(MapState({("system", 1): EntityState({"notes": notes})})) - hub_module.ENTITY_BYTES
    assert 4000 <= weight("x" * 4000) < 4100 and weight("x" * 3999 + "\U0001f600") >= 16_000


def test_maps_nobody_uses_leave_the_memory(monkeypatch) -> None:
    """They come back from the database as they were."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    harness.credit(kira, 1e9)
    maps = [harness.make_map(kira, [system_op(HOME.id, 1, "a" * 8, notes=str(number))]) for number in range(3)]
    hub = harness.service.hub
    monkeypatch.setattr(hub_module, "STATES_MAX_BYTES", 2 * hub_module.memory_of(hub.state(maps[0])) + 100)
    hub.states.clear()
    first = hub.state(maps[0])
    hub.state(maps[1])
    assert hub.state(maps[0]) is first
    hub.state(maps[2])
    assert list(hub.states) == [maps[0], maps[2]]                # the second was used least recently
    assert hub.state(maps[1]).get("system", HOME.id).fields["notes"] == "1"


def test_uploads_that_never_finish_block_nobody(monkeypatch) -> None:
    """When all uploads together are too big, the oldest ends."""
    monkeypatch.setattr(app_module, "UPLOADS_MAX_BYTES", 5000)
    harness = Harness()
    holders = [harness.login(91000020 + number, f"Holder {number}") for number in range(3)]
    kira = harness.login(91000001, "Kira")
    port = free_port()
    with run_app(harness.client.app, port):
        def start(token: str) -> http.client.HTTPConnection:
            """Send 1,500 of 9,000 bytes."""
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            connection.putrequest("POST", "/api/maps")
            connection.putheader("Authorization", f"Bearer {token}")
            connection.putheader("Content-Length", "9000")
            connection.endheaders()
            connection.send(b'{"name": "' + b"x" * 1490)
            return connection
        waiting = [start(token) for token in holders]
        time.sleep(0.2)
        whole = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        body = json.dumps({"name": "Mine", "client_id": "a" * 8, "ops": [], "padding": "x" * 1500})
        whole.request("POST", "/api/maps", body, {"Authorization": f"Bearer {kira}"})
        assert whole.getresponse().status == 200
        assert waiting[0].getresponse().status == 429           # the oldest had to go
        for connection in [*waiting, whole]:
            connection.close()


def test_new_maps_are_limited(monkeypatch) -> None:
    """Each may carry 8 MB."""
    monkeypatch.setattr(app_module, "UPLOADS_PER_HOUR", 2)
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    codes = [harness.api("POST", "/api/maps", kira, json={"client_id": "bad", "name": "X"}).status_code for _ in range(3)]
    assert codes == [400, 400, 429]


def test_an_export_comes_in_small_pieces() -> None:
    """Together they are the whole account."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    harness.api("POST", f"/api/maps/{map_id}/invites", kira, json={"role": "viewer"})
    parts = list(harness.service.export_parts(1))
    export = harness.api("GET", "/api/account/export", kira).json()
    assert json.loads("".join(parts)) == export == harness.service.export(1)
    entities = export["owned_maps"][0]["entities"]
    assert export["owned_maps"][0]["id"] == map_id and len(entities) == len(harness.service.hub.state(map_id).entities) > 0
    assert len(parts) >= 5


def test_yes_and_no_in_an_edit_are_booleans() -> None:
    """The text "false" must not delete anything."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = Socket(harness, kira, "a" * 8, protocol=3)
    delete = {key: value for key, value in system_op(HOME.id, 5000, "a" * 8).items() if key in ("e", "k", "hlc", "c")}
    assert link.push(map_id, [delete | {"del": "false"}])["code"] == "invalid"
    assert harness.service.hub.state(map_id).live("system", HOME.id)
    link.close()


def test_jobs_go_on_after_a_round_that_failed(monkeypatch) -> None:
    """Even reporting a failure can fail, when the database is locked."""
    from homebound_server import jobs
    rounds: list[int] = []

    async def tick(self, now) -> None:
        rounds.append(1)
        raise OSError("locked")

    async def sleep(seconds: float) -> None:
        if len(rounds) == 3:
            raise asyncio.CancelledError
    monkeypatch.setattr(jobs.Jobs, "tick", tick)
    monkeypatch.setattr(jobs.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(jobs.run_jobs(Harness().service))
    assert len(rounds) == 3


def test_a_refused_edit_stays_refused_when_it_comes_again() -> None:
    """The app may resend it before it has read the answer, and forgets it then: taking it now would leave it out there."""
    harness = Harness()
    map_id, kira, bob = setup_map(harness)
    kiras, bobs = Socket(harness, kira, "a" * 8, protocol=3), Socket(harness, bob, "b" * 8, protocol=3)
    child, other = (pick_system(name, exclude=(HOME.id,)).id for name in ("C3", "C5"))
    assert kiras.push(map_id, [system_op(child, 5000, "a" * 8, parent=HOME.id, hole=1)])["t"] == "ack"
    late = [system_op(other, 5001, "b" * 8, parent=HOME.id, hole=1)]
    first = bobs.push(map_id, late, batch_id="late")
    assert (first["t"], first["code"]) == ("reject", "conflict")
    assert kiras.push(map_id, [{"e": "system", "k": child, "del": True, "hlc": format_hlc(6000, 0), "c": "a" * 8}])["t"] == "ack"
    again = bobs.push(map_id, late, batch_id="late")
    assert (again["t"], again["code"]) == ("reject", "conflict")
    assert bobs.push(map_id, late, batch_id="a new try")["t"] == "ack"
    for link in (kiras, bobs):
        link.close()


def test_remembered_refusals_take_little_memory() -> None:
    """However long the names and values are that the client sends."""
    harness = Harness()
    map_id, kira, _ = setup_map(harness)
    link = hub_module.Connection(1, "a" * 8, lambda message: None)
    harness.service.hub.connected(link)
    for number in range(hub_module.MAX_REFUSED + 200):
        batch_id = f"{number:04d}" + "😀" * 60
        harness.service.hub.push(link, {"t": "push", "map": map_id, "batch_id": batch_id, "ops": [
            {"e": "😀" * 400, "k": 1, "f": {}, "hlc": format_hlc(1, 0), "c": "a" * 8}]})
    assert len(link.refused) == hub_module.MAX_REFUSED
    assert len(repr(link.refused).encode()) < 150 * hub_module.MAX_REFUSED


def test_a_group_that_fails_keeps_the_refusals_from_before(monkeypatch) -> None:
    """Their answers went out already."""
    harness = Harness()
    map_id, kira, bob = setup_map(harness, role="viewer")
    hub, db = harness.service.hub, harness.service.db
    links = [hub_module.Connection(number, letter * 8, lambda message: None) for number, letter in ((1, "a"), (2, "b"))]
    for link in links:
        hub.connected(link)
    late = {"t": "push", "map": map_id, "batch_id": "late", "ops": [system_op(HOME.id, 5000, "b" * 8, full=False, notes="late")]}
    hub.push_all([(links[1], late)])
    db.execute("UPDATE members SET role='editor' WHERE account_id=2")
    push = hub._push

    def fail_for_kira(connection, message, outgoing):
        if connection is links[0]:
            raise RuntimeError("broken")
        push(connection, message, outgoing)
    monkeypatch.setattr(hub, "_push", fail_for_kira)
    assert len(hub.push_all([(links[1], late), (links[0], late)])) == 1
    assert db.value("SELECT count(*) FROM seen_batches WHERE batch_id='late'") == 0
