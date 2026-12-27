"""Send random and broken messages to a local sync server and check that it, and the other members' apps, survive them.

    uv run python tools/fuzz_protocol.py [--messages 100000] [--seed 1] [--processes 4]

Each process starts its own server on localhost with made-up accounts; the fourth keeps the rate limits. An owner, an editor, a viewer and a stranger send
valid messages, valid ones with random damage, and plain junk. Afterwards, and now and then on the way:

* no message made the server log an error (an exception nobody expected),
* only the owner and the editor changed the map, and nobody changed the map of the others,
* what the server keeps in memory is what its database holds,
* a real client replica took every change without an error and shows the server's systems.

It exits with 1 and prints the seed and the messages when one of these fails.
"""
import argparse
import asyncio
import collections
import json
import logging
import multiprocessing
import os
import random
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

SENDERS = ("owner", "editor", "viewer", "stranger")
WINDOW = 200                      # messages each socket sends before it waits for the server
ODD_VALUES = (None, True, False, 0, -1, 1, 2**31, 2**63, -2**63 - 1, 10**400, 1e308, float("nan"), float("inf"), "", " ", "\x00",
              "\ud800", "\u202e", "a" * 5000, "<b>x</b>", "ABC-123\n", [], {}, [[]], [None], {"a": {}}, "0" * 40, "🚀" * 60)
KINDS = ("push", "join", "leave", "presence", "ping", "hello", "", "ops", "bye")


def deep(depth: int, opening: str = "[", closing: str = "]") -> str:
    """Return JSON nested ``depth`` levels."""
    return opening * depth + closing * depth


class Generator:
    """Makes the messages of one sender."""

    def __init__(self, rng: random.Random, map_ids: list[str], systems: list[int], client_id: str, char_id: int) -> None:
        """Mix messages about these maps and systems."""
        self.rng, self.map_ids, self.systems, self.client_id, self.char_id = rng, map_ids, systems, client_id, char_id
        self.counter = 0

    def op(self) -> dict:
        """Return a valid op (it may still be refused, for example for a system that isn't there)."""
        from homebound.sync.hlc import format_hlc
        rng = self.rng
        system, other = rng.sample(self.systems, 2)
        op = {"hlc": format_hlc(int(time.time() * 1000) + rng.randrange(-10_000, 10_000), rng.randrange(100)), "c": self.client_id}
        kind = rng.choice(("system", "system", "system", "connection", "signature", "alias", "ship", "structure", "setting"))
        if kind == "system":
            op |= {"e": kind, "k": system, "f": {"notes": rng.choice(("", "farm", "é" * 20)), "pinned": rng.randrange(2)}}
            if rng.random() < 0.6:
                op |= {"full": True, "placement": rng.choice((
                    {"parent_id": None, "hole_index": None}, {"parent_id": other, "hole_index": rng.randrange(1, 9)}))}
                op["f"] |= {"x": rng.randrange(-900, 900), "y": rng.uniform(-900, 900)}
        elif kind == "connection":
            op |= {"e": kind, "k": sorted((system, other)), "f": {"mass": "fresh", "lifetime": rng.randrange(4)}, "full": True}
        elif kind == "signature":
            op |= {"e": kind, "k": [system, f"ABC-{rng.randrange(100):03}"], "full": True,
                   "f": {"group": "wormhole", "name": "Unstable Wormhole", "hole_index": rng.choice((None, 1, 2, 3))}}
        elif kind == "alias":
            op |= {"e": kind, "k": system, "f": {"name": "Farm"}, "full": True}
        elif kind == "ship":
            op |= {"e": kind, "k": [system, "ABC-123"], "f": {"type_name": "Rifter", "category": "ship"}, "full": True}
        elif kind == "structure":
            op |= {"e": kind, "k": [system, "Astrahus", "Base"], "f": {"note": "x", "source": "dscan"}, "full": True}
        else:
            op |= {"e": kind, "k": "naming_scheme", "f": {"value": None}, "full": True}
        if rng.random() < 0.15:
            op = {key: op[key] for key in ("e", "k", "hlc", "c")} | {"del": True}
        return op

    def message(self) -> dict:
        """Return a valid message."""
        rng, self.counter = self.rng, self.counter + 1
        map_id, kind = rng.choice(self.map_ids), rng.random()
        if kind < 0.75:
            return {"t": "push", "id": self.counter, "map": map_id, "batch_id": f"{self.client_id}-{self.counter}",
                    "ops": [self.op() for _ in range(rng.choice((1, 1, 1, 2, 5)))]}
        if kind < 0.85:
            return {"t": "presence", "map": map_id, "char_id": self.char_id, "system_id": rng.choice((None, *self.systems)),
                    "state": rng.choice(("online", "recent", None))}
        if kind < 0.97:
            return {"t": "ping", "id": self.counter}
        return {"t": rng.choice(("join", "leave")), "id": self.counter, "map": map_id, "last_seq": rng.randrange(50)}

    def damage(self, value: object) -> object:
        """Return the value with something in it replaced, removed, added or renamed."""
        rng = self.rng
        if isinstance(value, dict) and value and rng.random() < 0.85:
            key = rng.choice(list(value))
            changed = dict(value)
            what = rng.random()
            if what < 0.7:
                changed[key] = self.damage(value[key])
            elif what < 0.8:
                del changed[key]
            elif what < 0.9:
                changed[rng.choice(("x", "full", "del", "placement", "id", "🚀", "\ud800"))] = rng.choice(ODD_VALUES)
            else:
                changed[str(rng.choice(ODD_VALUES))[:50]] = changed.pop(key)
            return changed
        if isinstance(value, list) and value and rng.random() < 0.85:
            place = rng.randrange(len(value))
            return [*value[:place], self.damage(value[place]), *value[place + 1:]] if rng.random() < 0.8 else value * 3
        return rng.choice(ODD_VALUES)

    def text(self) -> str:
        """Return the next thing to send, as text.

        The server hangs up on long messages that aren't edits, and what was sent after one is lost: only a few of them.
        """
        text = self.any_text()
        while len(text) > 4096 and not text.startswith('{"t": "push"') and self.rng.random() < 0.97:
            text = self.any_text()
        return text

    def any_text(self) -> str:
        """Return a message, mostly a damaged one, as text."""
        rng = self.rng
        what = rng.random()
        if what < 0.35:
            return json.dumps(self.message())
        if what < 0.95:
            message = self.damage(self.message())
            if rng.random() < 0.2:
                message = self.damage(message)
            return json.dumps(message)
        if what < 0.96:
            return json.dumps({"t": rng.choice(KINDS), "map": rng.choice(ODD_VALUES), "id": rng.choice(ODD_VALUES)})
        if what < 0.965:
            return deep(rng.choice((50, 2_000, 100_000)))
        if what < 0.97:
            return '{"t":"push","ops":' + deep(rng.choice((900, 20_000)), '{"f":', "}").replace(":}", ":1}") + "}"
        text = json.dumps(self.message())
        cut = rng.randrange(len(text))
        return text[:cut] + rng.choice(("", "\x00", '"', "}", "]", "🚀", "\\ud83d")) + text[cut + rng.randrange(3):]


class Problems(logging.Handler):
    """Keeps everything the server logs as an error."""

    def __init__(self) -> None:
        """Start without any."""
        super().__init__(logging.ERROR)
        self.found: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Keep one."""
        error = record.exc_info[1] if record.exc_info else None
        self.found.append(f"{record.getMessage()[:200]} {error!r}"[:600])


def check(harness, map_id: str, others_map: str, before: list, accounts: dict[str, int]) -> list[str]:
    """Return what is wrong with the server after some messages."""
    from homebound.mapdb.store import Store
    from homebound.sync.local import LocalReplica
    from homebound.sync.protocol import key_to_json
    hub, db, problems = harness.service.hub, harness.service.db, []
    with db.lock:
        kept = hub.state(map_id)
        in_memory = {key: state.to_json() for key, state in kept.entities.items()}
        hub.states.pop(map_id)
        stored = {key: state.to_json() for key, state in hub.state(map_id).entities.items()}
        writers = {row["account_id"] for row in db.all("SELECT DISTINCT account_id FROM ops WHERE map_id=?", (map_id,))}
        others = rows_of(harness, others_map)
        entities = [{"e": entity, "k": key_to_json(entity, key), **state} for (entity, key), state in stored.items()]
    if in_memory != stored:
        problems.append("the server's memory differs from its database")
    if writers - {accounts["owner"], accounts["editor"]}:
        problems.append("someone without the right to edit changed the map")
    if others != before:
        problems.append("a map changed whose members sent nothing")
    store = Store(":memory:")
    replica = LocalReplica(store)
    replica.link(map_id, "fuzzed")
    try:
        replica.apply_snapshot(entities, 1)
        if {each.id for each in store.systems()} != set(hub.state(map_id).live_systems()):
            problems.append("the client's map has other systems than the server's")
    except Exception as error:   # noqa: BLE001 - whatever it is, a member's app would have hit it
        problems.append(f"a client can't take the map: {error!r}")
    store.close()
    return problems


def rows_of(harness, map_id: str) -> list:
    """Return everything the database holds of a map."""
    return [tuple(row) for row in harness.service.db.all("SELECT kind, key, state FROM entities WHERE map_id=? ORDER BY kind, key",
                                                         (map_id,))]


async def send_all(url: str, name: str, token: str, generator: Generator, count: int, log: list[str],
                   answers: collections.Counter) -> None:
    """Send ``count`` messages as one member and read all answers; a socket the server closes is opened again."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import ConnectionClosed
    sent = 0
    while sent < count:
        # no limit on what waits here: with a full queue this client stops reading, and closing takes it 10 s
        async with connect(url, max_size=None, compression=None, max_queue=None) as link:
            await link.send(json.dumps({"t": "hello", "token": token, "client_id": generator.client_id,
                                        "protocol": generator.rng.choice((1, 2, 3)), "app": "9.0.0"}))
            if generator.rng.random() < 0.9:
                for map_id in generator.map_ids:
                    await link.send(json.dumps({"t": "join", "map": map_id, "last_seq": 0}))
            try:
                while sent < count:
                    for _ in range(min(WINDOW, count - sent)):
                        text = generator.text()
                        sent += 1
                        log.append(f"{name}: {text[:2000]}")
                        await link.send(text)
                    del log[:-4 * WINDOW]
                    marker = f"done-{sent}"
                    await link.send(json.dumps({"t": "ping", "id": marker}))
                    while True:
                        answer = json.loads(await asyncio.wait_for(link.recv(), 60))
                        answers[" ".join(filter(None, (name, answer.get("t"), answer.get("code"))))] += 1
                        if answer.get("t") == "pong" and answer.get("re") == marker:
                            break
            except ConnectionClosed:
                answers[f"{name} closed"] += 1


def run(seed: int, count: int, limits: bool = False) -> tuple[int, list[str], list[str], collections.Counter]:
    """Fuzz one server, without its rate limits unless ``limits``: they would hold most edits back. Returns the seed, what went wrong,
    the last messages sent and how the server answered.
    """
    from conftest import HOME, UNIVERSE
    from homebound_server.__main__ import UVICORN_OPTIONS
    from homebound_server.app import create_app
    from homebound_server.hub import TokenBucket
    from server_helpers import Harness, free_port, run_app, setup_map, system_op
    if not limits:
        TokenBucket.delay = lambda bucket: 0.0                         # type: ignore[method-assign]
    logging.disable(logging.NOTSET)
    errors = Problems()
    loggers = [logging.getLogger(name) for name in ("", "uvicorn.error")]      # uvicorn keeps its lines to itself
    for logger in loggers:
        logger.addHandler(errors)
    harness = Harness()
    map_id, owner, editor = setup_map(harness)
    viewer, stranger, other = (harness.login(91000010 + number, name) for number, name in enumerate(("Vic", "Sid", "Oda")))
    code = harness.api("POST", f"/api/maps/{map_id}/invites", owner, json={"role": "viewer"}).json()["code"]
    harness.api("POST", f"/api/invites/{code}/accept", viewer)
    harness.credit(other, 1e9)
    others_map = harness.make_map(other, [system_op(HOME.id, 1, "a" * 8, notes="private")])
    before = rows_of(harness, others_map)
    systems = [HOME.id, *[each.id for each in UNIVERSE.all_systems() if each.wormhole_space and each.id != HOME.id][:12]]
    tokens = dict(zip(SENDERS, (owner, editor, viewer, stranger), strict=True))
    accounts = {name: harness.api("GET", "/api/account", token).json()["account_id"] for name, token in tokens.items()}
    characters = dict(zip(SENDERS, (91000001, 91000002, 91000010, 91000011), strict=True))
    generators = {name: Generator(random.Random(seed * 10 + index), [map_id, others_map], systems, str(index + 1) * 8,
                                  characters[name]) for index, name in enumerate(SENDERS)}
    log: list[str] = []
    answers: collections.Counter = collections.Counter()
    problems: list[str] = []
    port, rounds = free_port(), max(1, count // 20_000)

    async def one_round(share: int) -> None:
        await asyncio.gather(*[send_all(f"ws://127.0.0.1:{port}/ws", name, tokens[name], generators[name], share, log, answers)
                               for name in SENDERS])
    with run_app(create_app(harness.service), port, **UVICORN_OPTIONS):
        for _ in range(rounds):
            asyncio.run(one_round(max(1, count // rounds // len(SENDERS))))
            problems = check(harness, map_id, others_map, before, accounts) + sorted(set(errors.found))
            if problems:
                break
        errors_after = sorted(set(errors.found))
    told = [kind for kind in answers if kind.startswith("stranger ") and kind.split()[1] in
            ("ops", "ops_since", "snapshot", "members", "presence", "presence_all", "status")]
    if told:
        problems = [*problems, f"the stranger was told about the map: {told}"]
    for logger in loggers:
        logger.removeHandler(errors)
    return seed, problems or errors_after, log, answers


def main() -> int:
    """Run the fuzzer in several processes."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--messages", type=int, default=100_000, help="in all")
    parser.add_argument("--seed", type=int, default=1, help="the first process's seed; the others count up")
    parser.add_argument("--processes", type=int, default=4)
    options = parser.parse_args()
    started, failed = time.monotonic(), 0
    answers: collections.Counter = collections.Counter()
    with multiprocessing.get_context("spawn").Pool(options.processes) as pool:
        jobs = [(options.seed + number, options.messages // options.processes, number == 3) for number in range(options.processes)]
        for seed, problems, log, counted in pool.starmap(run, jobs):
            answers += counted
            if problems:
                failed += 1
                print(f"seed {seed}:", *problems[:20], sep="\n  ")
                Path(f"fuzz-{seed}.log").write_text("\n".join(log), "utf-8", "backslashreplace")
                print(f"  the last messages are in fuzz-{seed}.log")
    print("answers:", ", ".join(f"{kind} {count}" for kind, count in answers.most_common()))
    print(f"{options.messages} messages in {time.monotonic() - started:.0f} s, {failed} of {options.processes} runs failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
