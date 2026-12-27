"""The server's shortcuts give the same result as the long way round.

Pushes that are saved together, frames that are encoded once and cached roles are compared with the plain version of
the same thing, mostly on random input. The client's shortcuts are in ``test_fast_paths.py``.
"""
import asyncio
import json
import random
import sqlite3
import threading

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from conftest import HOME, UNIVERSE
from homebound.sync.client import SocketWorker
from homebound.sync.hlc import format_hlc
from homebound.sync.protocol import MAX_BATCH_OPS, MIN_PROTOCOL, PROTOCOL
from homebound_server import hub as hub_module
from homebound_server.__main__ import UVICORN_OPTIONS
from homebound_server.app import create_app
from homebound_server.db import iso, utc_now
from homebound_server.frames import SharedGroup, SharedMessage
from homebound_server.hub import BURST, Connection, PushGroup, TokenBucket
from server_helpers import Harness, free_port, run_app, setup_map, system_op
from test_fast_paths import SYSTEMS


# ---------------------------------------------------------------- the server

def random_pushes(rng: random.Random, map_id: str, count: int) -> list[tuple[int, dict]]:
    """Pushes of two members: good ones, conflicts, resends and nonsense."""
    pushes: list[tuple[int, dict]] = []
    for index in range(count):
        sender = rng.randrange(2)
        client = "ab"[sender] * 8
        if pushes and rng.random() < 0.1:
            pushes.append(rng.choice(pushes))
            continue
        system_id = rng.choice(SYSTEMS[1:])
        op = system_op(system_id, 1000 + index, client, parent=rng.choice([HOME.id, *SYSTEMS[1:]]), hole=rng.randrange(1, 9),
                       notes=str(index))
        if rng.random() < 0.15:
            op = {"e": "system", "k": system_id, "hlc": format_hlc(1000 + index, 0), "c": client, "del": True}
        ops: object = [op] if rng.random() < 0.9 else rng.choice([[], "x", [{"e": "moon"}]])
        pushes.append((sender, {"t": "push", "id": index, "map": map_id if rng.random() < 0.95 else "m_none",
                                "batch_id": f"batch-{index}", "ops": ops}))
    return pushes


class Members:
    """A map with two members' sockets and a watcher of each protocol version, without a web server."""

    def __init__(self) -> None:
        """Make the map and join everyone."""
        self.harness = Harness()
        self.map_id, kira, bob = setup_map(self.harness)
        accounts = [self.harness.service.auth.session(token)["account_id"] for token in (kira, bob)]
        self.got: list[list[dict]] = []
        self.sockets = [self.socket(accounts[0], "a" * 8, PROTOCOL), self.socket(accounts[1], "b" * 8, PROTOCOL)]
        self.sockets += [self.socket(accounts[1], "c" * 8, version) for version in range(MIN_PROTOCOL, PROTOCOL + 1)]

    def socket(self, account_id: int, client_id: str, protocol: int) -> Connection:
        """Join with a socket that keeps what it gets."""
        got: list[dict] = []

        def deliver(message) -> None:
            messages = message.messages if isinstance(message, SharedGroup) else [message]
            got.extend(json.loads(json.dumps(each)) for each in messages)
        connection = Connection(account_id, client_id, deliver, protocol=protocol)
        connection.batches.allow = lambda: True              # no rate limit here
        self.harness.service.hub.join(connection, self.map_id, 0)
        got.clear()
        self.got.append(got)
        return connection

    def saved(self) -> list:
        """What the server's database holds of the map, without the times it was received."""
        db = self.harness.service.db
        return [[tuple(row) for row in db.all(query)] for query in (
            "SELECT kind, key, state FROM entities ORDER BY kind, key", "SELECT seq, batch_id, payload FROM ops WHERE seq > 1 ORDER BY seq",
            "SELECT batch_id, seq FROM seen_batches WHERE seq > 1 ORDER BY batch_id")] + [db.value("SELECT seq FROM maps")]


@pytest.fixture
def one_moment(monkeypatch):
    """Stop the server's clock, so two runs stamp the same times."""
    now = utc_now()
    monkeypatch.setattr(hub_module, "utc_now", lambda: now)


@pytest.mark.parametrize("seed", range(8))
def test_pushes_saved_together_are_like_pushes_one_by_one(one_moment, seed) -> None:
    """Groups give the same answers, broadcasts, order and database as single pushes, for every protocol version."""
    together, single = Members(), Members()
    pushes = random_pushes(random.Random(seed), "", 60)
    rng = random.Random(seed + 100)
    for members in (together, single):
        waiting = [(members.sockets[sender], message | ({"map": members.map_id} if message["map"] == "" else {}))
                   for sender, message in pushes]
        hub = members.harness.service.hub
        while waiting:
            size = rng.randrange(1, 12) if members is together else 1
            assert hub.push_all(waiting[:size]) == []
            waiting = waiting[size:]
    names = {together.map_id: "map", single.map_id: "map"}

    def renamed(got: list[list[dict]]) -> list[list[dict]]:
        return [[message | {"map": names.get(message["map"], message["map"])} for message in each] for each in got]
    assert renamed(together.got) == renamed(single.got) and any(together.got)
    assert together.saved() == single.saved()
    hub = together.harness.service.hub
    kept = hub.states.pop(together.map_id)
    assert hub.state(together.map_id).entities == kept.entities                # memory is what the database has


def test_a_failing_push_takes_nobody_down(monkeypatch) -> None:
    """If one push of a group breaks, nothing half-done stays, and the other sockets' are saved and answered."""
    members = Members()
    hub = members.harness.service.hub
    real = hub._apply

    def breaking(map_id, ops, *rest, **options):
        result = real(map_id, ops, *rest, **options)
        if ops[0].fields.get("notes") == "boom":
            raise RuntimeError("boom")
        return result
    monkeypatch.setattr(hub, "_apply", breaking)
    pushes = [(members.sockets[index % 2], {"t": "push", "id": index, "map": members.map_id, "batch_id": f"b{index}", "ops": [
        system_op(SYSTEMS[index + 1], 1000 + index, "ab"[index % 2] * 8, notes="boom" if index == 2 else "fine")]})
        for index in range(5)]
    failed = hub.push_all(pushes)
    assert [(connection, str(error)) for connection, error in failed] == [(members.sockets[0], "boom")]
    assert [message["re"] for got in members.got[:2] for message in got if message["t"] == "ack"] == [0, 1, 3]
    assert [message["batch_id"] for message in members.got[-1]] == ["b0", "b1", "b3"]      # b4 may need b2: its socket is ended
    kept = hub.states.pop(members.map_id)
    assert ("system", SYSTEMS[3]) not in kept.entities and hub.state(members.map_id).entities == kept.entities


def test_a_changed_role_or_payment_counts_at_once() -> None:
    """Roles and billing states are looked up once per second at most, but never used after a write."""
    members = Members()
    service, bob = members.harness.service, members.sockets[1]

    def push(number: int) -> str:
        service.hub.push(bob, {"t": "push", "id": number, "map": members.map_id, "batch_id": f"p{number}", "ops": [
            system_op(HOME.id, 1000 + number, "b" * 8, full=False, notes=str(number))]})
        answer = members.got[1][-1]
        return answer.get("code", answer["t"])
    assert push(1) == "ack"
    service.db.execute("UPDATE members SET role='viewer' WHERE account_id=?", (bob.account_id,))
    assert push(2) == "read_only"
    service.db.execute("UPDATE members SET role='editor' WHERE account_id=?", (bob.account_id,))
    assert push(3) == "ack"
    long_ago = iso(utc_now().replace(year=2020))
    service.db.execute("UPDATE billing SET balance_isk=0, trial_until=NULL, paid_until=?, billed_until=?", (long_ago, long_ago))
    assert push(4) == "read_only"
    service.db.execute("DELETE FROM members WHERE account_id=?", (bob.account_id,))
    assert push(5) == "not_member"


def test_a_write_by_the_admin_command_counts_at_once(tmp_path) -> None:
    """``hb-admin`` is another process with its own connection to the database file."""
    from homebound_server.db import Database
    ours, theirs = Database(tmp_path / "server.sqlite"), Database(tmp_path / "server.sqlite")
    before = ours.version
    assert ours.version == before
    theirs.execute("INSERT INTO meta (key, value) VALUES ('a', 'b')")
    assert ours.version != before
    before = ours.version
    ours.execute_quietly("UPDATE meta SET value='c'")
    assert ours.version == before
    ours.execute("UPDATE meta SET value='d'")
    assert ours.version != before


def test_a_map_over_the_batch_limit_can_be_uploaded() -> None:
    """The limit of ops per push isn't the limit of a whole map."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    harness.credit(kira, 1e9)
    count = MAX_BATCH_OPS + 100
    systems = [system.id for system in UNIVERSE.all_systems()][:count]
    map_id = harness.make_map(kira, [system_op(each, 1, "a" * 8) for each in systems])
    assert len(harness.service.hub.state(map_id).live_systems()) == count


# ---------------------------------------------------------------- frames, over a real socket

@pytest.fixture
def server(tmp_path):
    """The app on a real port with the server's own uvicorn options; yields (harness, URL)."""
    harness = Harness(tmp_path)
    port = free_port()
    with run_app(create_app(harness.service), port, **UVICORN_OPTIONS):
        yield harness, f"ws://127.0.0.1:{port}/ws"


def test_every_kind_of_socket_reads_the_shared_frames(server) -> None:
    """With and without compression, in every protocol version, all messages arrive once and in order."""
    harness, url = server
    map_id, kira, bob = setup_map(harness)
    links = [connect(url, compression=compression, max_size=None) for compression in ("deflate", None) for _ in range(3)]
    for index, link in enumerate(links):
        link.send(json.dumps({"t": "hello", "token": kira if index % 2 else bob, "client_id": str(index) * 8,
                              "protocol": MIN_PROTOCOL + index % (PROTOCOL - MIN_PROTOCOL + 1), "app": "1.0.0"}))
        assert json.loads(link.recv(timeout=5))["t"] == "welcome"
        link.send(json.dumps({"t": "join", "map": map_id, "last_seq": 0}))
        while json.loads(link.recv(timeout=5))["t"] != "presence_all":
            pass
    count = 15
    for number in range(count):
        for index, link in enumerate(links[:4]):                         # at once, so the server groups them
            link.send(json.dumps({"t": "push", "id": number, "map": map_id, "batch_id": f"{index}-{number}", "ops": [
                system_op(HOME.id, 1000 + number, str(index) * 8, full=False, notes=f"{index} {number} é" + "x" * 300)]}))
    start = harness.service.hub.seq(map_id)
    for index, link in enumerate(links):
        seqs = []
        while len(seqs) < 4 * count:
            message = json.loads(link.recv(timeout=5))
            assert message["t"] in ("ack", "ops"), message
            assert (message["t"] == "ack") == message["batch_id"].startswith(f"{index}-")
            seqs.append(message["seq"])
        assert seqs == list(range(seqs[0], seqs[0] + 4 * count)) and seqs[-1] >= start
        link.close()


def test_a_removed_member_is_told_and_a_revoked_socket_closed(server) -> None:
    """Messages from another thread (an API request) arrive, and closing still works."""
    harness, url = server
    map_id, kira, bob = setup_map(harness)
    with connect(url) as link:
        link.send(json.dumps({"t": "hello", "token": bob, "client_id": "b" * 8, "protocol": PROTOCOL, "app": "1.0.0"}))
        link.send(json.dumps({"t": "join", "map": map_id, "last_seq": 0}))
        while json.loads(link.recv(timeout=5))["t"] != "presence_all":
            pass
        account = harness.api("GET", "/api/account", bob).json()["account_id"]
        harness.api("DELETE", f"/api/maps/{map_id}/members/{account}", kira)
        while (message := json.loads(link.recv(timeout=5))).get("code") != "not_member":
            assert message["t"] in ("members", "status")
        harness.api("POST", "/api/logout", bob)
        harness.service.hub.close_ended(harness.service.auth.session_problem)
        with pytest.raises(ConnectionClosed):
            while True:
                link.recv(timeout=5)


def test_the_client_takes_a_snapshot_of_a_big_map(server) -> None:
    """A map of several megabytes loads (up to 1.0.8 the client hung up at 1 MB)."""
    harness, url = server
    map_id, kira, _ = setup_map(harness)
    systems = [system.id for system in UNIVERSE.all_systems()][:700]
    from homebound.sync.protocol import op_from_json
    for start in range(0, len(systems), 100):
        harness.service.hub.apply(map_id, [op_from_json(system_op(each, 5, "a" * 8, notes="n" * 3000))
                                           for each in systems[start:start + 100]], f"seed-{start}", None)
    got: list[dict] = []
    arrived = threading.Event()

    def on_message(message: dict) -> None:
        got.append(message)
        if message["t"] == "welcome":
            worker.send({"t": "join", "map": map_id, "last_seq": 0})
        if message["t"] == "snapshot":
            arrived.set()
    worker = SocketWorker(url.removesuffix("/ws").replace("ws://", "http://"), lambda: {
        "t": "hello", "token": kira, "client_id": "a" * 8, "protocol": PROTOCOL, "app": "1.0.0"}, on_message, lambda _: None)
    worker.start()
    try:
        assert arrived.wait(20)
    finally:
        worker.stop()
    snapshot = next(message for message in got if message["t"] == "snapshot")
    assert len(json.dumps(snapshot)) > 2_000_000 and len(snapshot["entities"]) >= len(systems)


def test_a_group_is_encoded_once() -> None:
    """The point of a shared message: the second socket gets the bytes of the first."""
    class Protocol:
        shared_window = 12
        frames = 0

        def frame(self, text: str) -> bytes:
            self.frames += 1
            return text.encode()

        def frame_of(self, message) -> bytes:
            return message.frame(self)
    protocol = Protocol()
    group = SharedGroup([SharedMessage({"a": 1}), SharedMessage({"b": 2})])
    assert group.frame(protocol) is group.frame(protocol) and protocol.frames == 2
    assert group.frame(protocol) == b'{"a":1}{"b":2}'


# ---------------------------------------------------------------- found by the review of 2026-12-26

def a_push(members: Members, place: int, number: int, notes: str = "x") -> tuple[Connection, dict]:
    """A push of one of the two members' sockets that adds a system."""
    return members.sockets[place], {"t": "push", "id": number, "map": members.map_id, "batch_id": f"b{number}", "ops": [
        system_op(SYSTEMS[1 + number % 9], 1000 + number, "ab"[place] * 8, notes=notes)]}


def test_a_group_that_runs_again_counts_once_for_the_rate_limit(monkeypatch) -> None:
    """Someone else's failing push must not use up a member's burst."""
    members = Members()
    hub, real = members.harness.service.hub, members.harness.service.hub._apply

    def breaking(map_id, ops, *rest, **options):
        if ops[0].fields.get("notes") == "boom":
            raise RuntimeError("boom")
        return real(map_id, ops, *rest, **options)
    monkeypatch.setattr(hub, "_apply", breaking)
    members.sockets[0].batches = TokenBucket(BURST)
    hub.push_all([a_push(members, 0, number) for number in range(int(BURST))] + [a_push(members, 1, 100, "boom")])
    assert [message["t"] for message in members.got[0]] == ["ack"] * int(BURST)


def test_a_locked_database_ends_the_sockets_of_the_group(monkeypatch) -> None:
    """Running the pushes one by one could save the second without the first it needs."""
    members = Members()
    hub, tries = members.harness.service.hub, []

    def locked(*_, **__):
        tries.append(1)
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(hub, "_apply", locked)
    failed = hub.push_all([a_push(members, 0, 0), a_push(members, 0, 1), a_push(members, 1, 2)])
    assert [connection for connection, _ in failed] == members.sockets[:2] and len(tries) == 1
    assert all(connection.closed for connection in members.sockets[:2]) and members.got[0] == members.got[1] == []


def test_a_push_of_an_ended_socket_is_not_run() -> None:
    """A session that ends while its push waits for the group changes nothing any more."""
    members = Members()

    async def run() -> None:
        group = PushGroup(members.harness.service.hub)
        group.add(*a_push(members, 0, 0))
        members.sockets[0].closed = True
        await asyncio.sleep(0.01)
    asyncio.run(run())
    assert ("system", SYSTEMS[1]) not in members.harness.service.hub.state(members.map_id).entities


def test_a_commit_that_fails_leaves_no_transaction_open(tmp_path) -> None:
    """Or the next one would take it for its own and never be saved."""
    db = Harness(tmp_path).service.db
    db.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    db.execute("CREATE TABLE child (parent INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError), db.transaction():
        db.execute("INSERT INTO child VALUES (1)")                # checked at COMMIT
    assert not db.connection.in_transaction and db.value("SELECT count(*) FROM child") == 0


def test_an_upload_is_saved_whole_or_not_at_all(monkeypatch) -> None:
    """A big map is stored in several batches, in one transaction."""
    harness = Harness()
    kira = harness.login(91000001, "Kira")
    harness.credit(kira, 1e9)
    hub, real, calls = harness.service.hub, harness.service.hub.apply, []

    def second_fails(*arguments, **options):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk full")
        return real(*arguments, **options)
    monkeypatch.setattr(hub, "apply", second_fails)
    systems = [system.id for system in UNIVERSE.all_systems()][:MAX_BATCH_OPS + 100]
    with pytest.raises(sqlite3.OperationalError):
        harness.make_map(kira, [system_op(each, 1, "a" * 8) for each in systems])
    assert len(calls) == 2 and harness.service.db.value("SELECT count(*) FROM entities") == 0 and not hub.states


def test_a_message_from_another_thread_keeps_its_place(server) -> None:
    """What a job sends first arrives before what the event loop sends right after it."""
    harness, url = server
    map_id, _, bob = setup_map(harness)
    hub = harness.service.hub
    with connect(url) as link:
        link.send(json.dumps({"t": "hello", "token": bob, "client_id": "b" * 8, "protocol": PROTOCOL, "app": "1.0.0"}))
        link.send(json.dumps({"t": "join", "map": map_id, "last_seq": 0}))
        while json.loads(link.recv(timeout=5))["t"] != "presence_all":
            pass
        real = hub.report_presence

        def on_the_loop(*arguments) -> None:
            job = threading.Thread(target=hub.broadcast, args=(map_id, {"t": "members", "map": map_id, "members": ["old"]}))
            job.start()
            job.join()
            hub.broadcast(map_id, {"t": "members", "map": map_id, "members": ["new"]})
        hub.report_presence = on_the_loop
        try:
            link.send(json.dumps({"t": "presence", "map": map_id}))
            assert [json.loads(link.recv(timeout=5))["members"] for _ in range(2)] == [["old"], ["new"]]
        finally:
            hub.report_presence = real
