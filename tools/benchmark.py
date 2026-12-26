#!/usr/bin/env python3
"""Measure how fast and how lean Homebound is: jump latency through a real server, idle CPU, server load, import time.

Everything runs on this computer, in temporary folders, against a server started here in dev mode; nothing
touches the live server or the user's own maps. Each process is a real one:

* ``latency``: a jump is written into a chat log. One app (window, log watcher, sync) maps it and sends it to
  the server; a second app shows it. Measured from the write to the end of the second map's paint that has
  the new system. Extra members are connected and get every change too.
* ``idle``: the CPU time of the first app while nothing happens, connected, with the old chat logs around.
* ``server``: pushes per second with every member connected, and the server's CPU time for each push. The
  server's rate limit is lifted for this (only in the benchmark's own server).
* ``imports``: how long importing the main window and the server takes in a fresh interpreter.

Usage:
    uv run python tools/benchmark.py [--only latency,idle,server,imports] [--json FILE]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import random
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
HOME_NAME = "J161940"
JUMPER, WATCHER = 91000001, 91000002      # the characters of the two apps
FIRST_MEMBER = 92000000
SIGNATURES_PER_SYSTEM = 4
PARTS = ("latency", "idle", "server", "imports")


def say(message: str) -> None:
    """Progress on stderr (stdout has the result)."""
    print(f"[benchmark] {message}", file=sys.stderr, flush=True)


def emit(**values) -> None:
    """Report to the driving process: one JSON line."""
    print(json.dumps(values), flush=True)


def chain_systems(universe, count: int) -> list[int]:
    """Return ``count`` wormhole systems, home first, always the same ones."""
    home = universe.by_name(HOME_NAME).id
    others = [system.id for system in universe.all_systems() if system.wormhole_space and system.id != home]
    random.Random(7).shuffle(others)
    return [home, *others[:count - 1]]


# ---------------------------------------------------------------- the server process
def build_map_ops(size: int) -> list[dict]:
    """Return the upload of a map with ``size`` systems: a tree, three holes per system, with signatures."""
    from homebound.mapdb.store import Signature, Store
    from homebound.sync.hlc import HybridClock
    from homebound.sync.local import LocalReplica
    from homebound.universe.db import load_universe
    systems = chain_systems(load_universe(), size)
    columns = 24
    with Store(":memory:") as store:
        with store.batch():
            store.set_map_setting("home_system", HOME_NAME)
            store.set_map_setting("naming_scheme", "numeric")
            for index, system_id in enumerate(systems):
                place = {"x": index % columns * 240.0, "y": index // columns * 120.0, "label": str(index)}
                if index:
                    place |= {"parent_id": systems[(index - 1) // 3], "hole_index": (index - 1) % 3 + 1}
                store.add_system(system_id, **place)
                if index:
                    store.add_connection(systems[(index - 1) // 3], system_id)
                for number in range(SIGNATURES_PER_SYSTEM):
                    store.upsert_signature(Signature(system_id, f"ABC-{number:03}", group="gas", name="Barren Reservoir"))
        return LocalReplica(store).snapshot_ops(HybridClock(), "aaaaaaaaaaaaaaaa")


def server_role(options: argparse.Namespace) -> None:
    """Run the sync server with one map and its members; reports the tokens, then CPU times on request."""
    import uvicorn

    from homebound.sync.protocol import op_from_json
    from homebound_server import hub
    from homebound_server.app import create_app
    from homebound_server.config import Config
    from homebound_server.esi import FakeEve, SsoCharacter
    from homebound_server.service import Service

    service = Service(Config(database=Path(options.folder) / "server.sqlite", dev=True, receiver_char_id=95000001),
                      eve=FakeEve())
    tokens: dict[int, str] = {}
    accounts: dict[int, int] = {}
    for char_id in [JUMPER, WATCHER, *(FIRST_MEMBER + number for number in range(options.members - 2))]:
        accounts[char_id] = service.auth.attach_character(SsoCharacter(char_id, f"Pilot {char_id}", "owner"), None, None)
        tokens[char_id] = service.auth.create_session(accounts[char_id], "benchmark")
    owner = accounts[JUMPER]
    service.billing.credit(service.maps.payer_for_account(owner), 1e12)
    map_id = service.create_map(owner, "aaaaaaaaaaaaaaaa", "Benchmark", None, False, None)["map_id"]
    upload = [op_from_json(op) for op in build_map_ops(options.systems)]
    for start in range(0, len(upload), 500):      # the API takes 500 ops at once
        service.hub.apply(map_id, upload[start:start + 500], f"upload-{start}", owner)
    code = service.maps.create_invite(map_id, owner, "editor", uses=100)["code"]
    for char_id, account_id in accounts.items():
        if account_id != owner:
            service.accept_invite(code, account_id)
    if options.unlimited:
        hub.TokenBucket.allow = lambda bucket: True      # this measures the server, not its rate limit

    def answer() -> None:
        for _ in sys.stdin:
            emit(cpu=time.process_time())
    threading.Thread(target=answer, daemon=True).start()
    app = create_app(service)

    async def announce() -> None:
        while True:
            try:
                (await asyncio.open_connection("127.0.0.1", options.port))[1].close()
                break
            except OSError:
                await asyncio.sleep(0.05)
        emit(map=map_id, tokens=tokens)

    import contextlib

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(announce())
        yield
        task.cancel()
    app.router.lifespan_context = lifespan
    from homebound_server import __main__ as server_main
    # the options the real server runs with, whatever this version of it uses
    uvicorn.run(app, host="127.0.0.1", port=options.port, log_level="warning",
                **getattr(server_main, "UVICORN_OPTIONS", {"proxy_headers": True, "forwarded_allow_ips": "127.0.0.1",
                                                           "ws_max_size": 2 * server_main.MAX_MESSAGE_BYTES}))


# ---------------------------------------------------------------- the app process
class FixedToken:
    """A token store with one token (never the user's keyring)."""

    def __init__(self, token: str) -> None:
        """Keep the token."""
        self.token = token

    def load(self, server: str) -> str:
        """Return the token."""
        return self.token

    def save(self, server: str, token: str) -> None:
        """Nothing to keep."""

    def clear(self, server: str) -> None:
        """Nothing to forget."""


def app_role(options: argparse.Namespace) -> None:
    """Run the app's window, log watcher and sync; reports when a new system has been painted."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from homebound.settings import Settings
    from homebound.theme.qss import apply_theme
    from homebound.sync import client as client_module
    from homebound.ui import map_scene
    from homebound.ui.map_window import MapWindow
    from homebound.ui.state import AppState
    from homebound.ui.sync_manager import SyncManager
    from homebound.universe.db import load_universe
    sys.path.insert(0, str(REPO / "tests"))
    from ui_helpers import FakeFocus

    # versions up to 1.0.8 can't load a map this big (its snapshot is over their 1 MB): lifted, so they can be compared
    for limit in ("MAX_MESSAGE_BYTES", "MAX_SNAPSHOT_BYTES"):         # the second one is newer than 1.0.8
        if hasattr(client_module, limit):
            setattr(client_module, limit, max(getattr(client_module, limit), 8 * 1024 * 1024))
    application = QApplication([])
    application.setQuitOnLastWindowClosed(False)
    apply_theme(application)
    folder = Path(options.folder)
    settings = Settings(log_directory=str(folder / "logs"), home_system=HOME_NAME, zkill_enabled=False,
                        eve_scout_enabled=False, sync_server=f"http://127.0.0.1:{options.port}",
                        focus_on_wormhole_jump=False)
    settings._ensure_maps()
    settings.maps[settings.active_map]["cloud"] = options.map
    painted: set[int] = set()
    ready = False
    original_paint = map_scene.MapView.paintEvent

    def paint_and_report(view, event) -> None:
        original_paint(view, event)
        now = time.monotonic()
        new = set(view.scene().nodes) - painted
        painted.update(new)
        if ready and new:
            emit(painted=sorted(new), at=now)
    map_scene.MapView.paintEvent = paint_and_report

    state = AppState(load_universe(), settings)
    sync = SyncManager(state, tokens=FixedToken(options.token))
    window = MapWindow(state, FakeFocus(), sync)
    state.namingRequested.disconnect(window.queue_naming)     # nobody is here to answer the dialog
    state.start()
    sync.start()
    window.show()
    # A system outside the visible part of the map needs no repaint. Ask for one pixel, so every jump ends with a
    # paint; what else that paint draws is up to the app.
    state.mapChanged.connect(lambda: window.view.viewport().update(0, 0, 1, 1))

    def check_ready() -> None:
        nonlocal ready
        if len(window.scene.nodes) >= options.systems and not ready:
            window.fit_chain()
            application.processEvents()
            ready = True
            emit(ready=True)
            waiting.stop()
    waiting = QTimer(interval=100, timeout=check_ready)
    waiting.start()

    def commands() -> None:
        for _ in sys.stdin:
            emit(cpu=time.process_time())
        os._exit(0)
    threading.Thread(target=commands, daemon=True).start()
    application.exec()


# ---------------------------------------------------------------- the other members
def members_role(options: argparse.Namespace) -> None:
    """Connect many members at once; with ``--pushers`` some of them edit as fast as the server answers."""
    from websockets.asyncio.client import connect

    from homebound.sync.hlc import HybridClock
    from homebound.sync.protocol import PROTOCOL
    from homebound.universe.db import load_universe
    tokens = json.loads(options.token)
    systems = chain_systems(load_universe(), options.systems)
    received = pushed = 0
    pushing = False
    connected = asyncio.Event()
    joined = 0
    greeting = asyncio.Semaphore(4)      # the server refuses an address with 20 sockets that haven't said hello

    async def member(index: int, token: str) -> None:
        nonlocal received, pushed, joined
        client_id = f"{options.first + index:016x}"      # unique, or the server takes it for a resend
        clock, number = HybridClock(), 0
        await greeting.acquire()
        async with connect(f"ws://127.0.0.1:{options.port}/ws", max_size=None) as link:
            await link.send(json.dumps({"t": "hello", "id": 1, "token": token, "protocol": PROTOCOL, "app": "9.0.0",
                                        "client_id": client_id}))
            await link.send(json.dumps({"t": "join", "id": 2, "map": options.map, "last_seq": 0}))

            async def push() -> None:
                nonlocal number
                number += 1
                key = [systems[((options.first + index) * 41 + number) % len(systems)], f"ABC-{number % SIGNATURES_PER_SYSTEM:03}"]
                await link.send(json.dumps({"t": "push", "id": number, "map": options.map,
                                            "batch_id": f"{client_id}-{number}",
                                            "ops": [{"e": "signature", "k": key, "f": {"name": f"Edit {number}"},
                                                     "hlc": clock.tick(), "c": client_id}]}))
            started = False
            greeted = False
            while True:
                try:
                    text = await asyncio.wait_for(link.recv(), 1.0 if pushing or index < options.pushers else 20)
                except TimeoutError:
                    text = ""
                if not text:
                    await link.send('{"t": "ping"}')
                elif not greeted and '"presence_all"' in text[:40]:
                    greeted = True
                    greeting.release()
                    joined += 1
                    if joined == len(tokens):
                        connected.set()
                elif text.startswith(('{"t": "ops"', '{"t":"ops"')):
                    received += 1
                elif text.startswith(('{"t": "ack"', '{"t":"ack"')):
                    pushed += 1
                    if pushing:
                        await push()
                elif text.startswith(('{"t": "reject"', '{"t":"reject"')):
                    raise SystemExit(f"rejected: {text[:300]}")
                if pushing and not started and index < options.pushers:
                    started = True
                    for _ in range(options.window):
                        await push()

    async def run() -> None:
        nonlocal pushing
        tasks = [asyncio.create_task(member(index, token)) for index, token in enumerate(tokens)]
        ready = asyncio.create_task(connected.wait())
        await asyncio.wait([ready, *tasks], return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            if task.done():
                task.result()
        emit(ready=True)
        loop = asyncio.get_running_loop()
        while line := await loop.run_in_executor(None, sys.stdin.readline):
            pushing = pushing or line.strip() == "push"
            emit(received=received, pushed=pushed, at=time.monotonic(), cpu=time.process_time())
        os._exit(0)
    asyncio.run(run())


# ---------------------------------------------------------------- driving them
class Role:
    """One process of the benchmark, spoken to over JSON lines."""

    def __init__(self, name: str, folder: Path, **options) -> None:
        """Start ``tools/benchmark.py role <name>`` with its data in ``folder``."""
        folder.mkdir(parents=True, exist_ok=True)
        environment = os.environ | {"HOMEBOUND_HOME": str(folder), "QT_QPA_PLATFORM": "offscreen"}
        arguments = [f"--{key}={value}" for key, value in options.items() if value is not None]
        self.name = name
        self.process = subprocess.Popen([sys.executable, __file__, "role", name, f"--folder={folder}", *arguments],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=environment)
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self.process.stdout:
            if line.startswith("{"):
                self.lines.put(json.loads(line))
        self.lines.put(None)

    def wait(self, key: str, timeout: float = 25) -> dict:
        """Return the next report with ``key`` (others are dropped)."""
        until = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, until - time.monotonic()))
            except queue.Empty:
                raise SystemExit(f"{self.name}: no {key!r} within {timeout:.0f} s") from None
            if line is None:
                raise SystemExit(f"{self.name} ended (exit code {self.process.wait()})")
            if key in line:
                return line

    def ask(self, text: str, key: str) -> dict:
        """Send a line and return the answer."""
        self.process.stdin.write(text + "\n")
        self.process.stdin.flush()
        return self.wait(key)

    def stop(self) -> None:
        """End the process."""
        self.process.kill()
        self.process.wait()


def free_port() -> int:
    """Return a port nobody listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def write_logs(folder: Path, old: int) -> Path:
    """Write ``old`` finished chat logs and the jumper's current one; return the current one."""
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)

    def write(character_id: int, started: datetime) -> Path:
        path = folder / f"Local_{started:%Y%m%d_%H%M%S}_{character_id}.txt"
        text = (f"\n\n      Channel ID:      local\n      Channel Name:    Local\n      Listener:        Pilot {character_id}\n"
                f"      Session started: {started:%Y.%m.%d %H:%M:%S}\n\n"
                f"[ {started:%Y.%m.%d %H:%M:%S} ] EVE System > Channel changed to Local : {HOME_NAME}\n")
        path.write_bytes(b"\xff\xfe" + text.encode("utf-16-le"))
        return path
    for number in range(old):
        write(JUMPER + number % 5 * 10, now - timedelta(hours=2 + number))
    return write(JUMPER, now - timedelta(minutes=1))


def percentile(values: list[float], share: float) -> float:
    """Return the value that ``share`` of the values don't exceed."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(share * len(ordered) + 0.4999) - 1))]


def app_benchmarks(options: argparse.Namespace, folder: Path, parts: list[str]) -> dict:
    """Run ``latency`` and ``idle`` with two apps and the other members."""
    from homebound.universe.db import load_universe
    universe = load_universe()
    targets = [universe.by_id(system_id).name for system_id in
               chain_systems(universe, options.systems + options.jumps)[options.systems:]]
    ids = {universe.by_name(name).id: name for name in targets}
    port, roles, result = free_port(), [], {}
    try:
        server = Role("server", folder / "server", port=port, systems=options.systems, members=options.members)
        roles.append(server)
        hello = server.wait("map")
        tokens = hello["tokens"]
        current = write_logs(folder / "jumper" / "logs", options.logs)
        (folder / "watcher" / "logs").mkdir(parents=True)
        shared = {"port": port, "systems": options.systems, "map": hello["map"]}
        others = [token for char_id, token in tokens.items() if int(char_id) >= FIRST_MEMBER]
        roles.append(members := Role("members", folder / "members", token=json.dumps(others), **shared))
        roles.append(jumper := Role("app", folder / "jumper", token=tokens[str(JUMPER)], **shared))
        roles.append(watcher := Role("app", folder / "watcher", token=tokens[str(WATCHER)], **shared))
        for role in (members, jumper, watcher):
            role.wait("ready")
        time.sleep(3)
        if "idle" in parts:
            say(f"idle: {options.idle_seconds} s")
            before, started = jumper.ask("cpu", "cpu")["cpu"], time.monotonic()
            time.sleep(options.idle_seconds)
            used = jumper.ask("cpu", "cpu")["cpu"] - before
            result["idle_cpu_ms_per_s"] = round(used / (time.monotonic() - started) * 1000, 2)
        if "latency" in parts:
            say(f"latency: {options.jumps} jumps")
            waits = random.Random(3)
            latencies = []
            for system_id, name in ids.items():
                time.sleep(waits.uniform(0.3, 1.3))     # at any point of the poll interval
                stamp = datetime.now(timezone.utc)
                line = f"[ {stamp:%Y.%m.%d %H:%M:%S} ] EVE System > Channel changed to Local : {name}\n".encode("utf-16-le")
                written = time.monotonic()
                with open(current, "ab") as log:
                    log.write(line)
                while system_id not in (seen := watcher.wait("painted", 30))["painted"]:
                    pass
                latencies.append((seen["at"] - written) * 1000)
            result["latency_ms"] = {"p50": round(statistics.median(latencies), 1),
                                    "p95": round(percentile(latencies, 0.95), 1), "max": round(max(latencies), 1)}
    finally:
        for role in roles:
            role.stop()
    return result


def server_benchmark(options: argparse.Namespace, folder: Path) -> dict:
    """Run ``server``: how many pushes it takes per second with every member connected."""
    port, roles = free_port(), []
    try:
        server = Role("server", folder / "server", port=port, systems=options.systems, members=options.members,
                      unlimited=1)
        roles.append(server)
        hello = server.wait("map")
        tokens = [token for char_id, token in hello["tokens"].items() if int(char_id) >= FIRST_MEMBER]
        groups = [tokens[start::4] for start in range(4)]        # four processes, so the clients aren't the limit
        for number, group in enumerate(groups):
            roles.append(Role("members", folder / f"members{number}", token=json.dumps(group), port=port, map=hello["map"],
                              systems=options.systems, pushers=options.pushers // 4, first=number * 1000, window=options.window))
        clients = roles[1:]
        for role in clients:
            role.wait("ready")
        say(f"server: {options.pushers} members edit for {options.push_seconds} s")
        for role in clients:
            role.ask("push", "pushed")
        time.sleep(2)
        cpu, before = server.ask("cpu", "cpu")["cpu"], [role.ask("count", "pushed") for role in clients]
        time.sleep(options.push_seconds)
        cpu, after = server.ask("cpu", "cpu")["cpu"] - cpu, [role.ask("count", "pushed") for role in clients]
        seconds = after[0]["at"] - before[0]["at"]
        pushes = sum(new["pushed"] - old["pushed"] for new, old in zip(after, before, strict=True))
        delivered = sum(new["received"] - old["received"] for new, old in zip(after, before, strict=True))
        busiest = max(new["cpu"] - old["cpu"] for new, old in zip(after, before, strict=True)) / seconds
        complete = delivered / (len(tokens) - 1)      # a push counts once every other member has it
        return {"server_pushes_per_s": round(complete / seconds, 1), "server_cpu_ms_per_push": round(cpu / complete * 1000, 3),
                "server_cpu_share": round(cpu / seconds, 2), "server_acks_per_s": round(pushes / seconds, 1),
                "busiest_client_cpu_share": round(busiest, 2)}
    finally:
        for role in roles:
            role.stop()


def import_benchmark() -> dict:
    """Time importing the main window and the server in fresh interpreters (median of 9, warm disk cache)."""
    result = {}
    for name, module in (("import_window_ms", "homebound.ui.map_window"), ("import_server_ms", "homebound_server.app")):
        code = f"import time; start = time.perf_counter(); import {module}; print((time.perf_counter() - start) * 1000)"
        times = [float(subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=REPO,
                                      env=os.environ | {"QT_QPA_PLATFORM": "offscreen"}).stdout) for _ in range(9)]
        result[name] = round(statistics.median(times), 1)
    return result


def main() -> int:
    """Run the benchmark, or one of its processes (``role``)."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("--only", default=",".join(PARTS), help=f"what to measure, from {', '.join(PARTS)}")
    parser.add_argument("--json", help="also write the result to this file")
    parser.add_argument("--systems", type=int, default=500, help="systems on the map")
    parser.add_argument("--members", type=int, default=50, help="connected members")
    parser.add_argument("--logs", type=int, default=5000, help="old chat logs in the folder")
    parser.add_argument("--jumps", type=int, default=40)
    parser.add_argument("--idle-seconds", type=int, default=15)
    parser.add_argument("--push-seconds", type=int, default=8)
    parser.add_argument("--pushers", type=int, default=16, help="members that edit at once (server)")
    parser.add_argument("--window", type=int, default=4, help="pushes each of them has under way")
    for name in ("folder", "token", "map"):
        parser.add_argument(f"--{name}", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--first", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--unlimited", type=int, default=0, help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.mode[:1] == ["role"]:
        {"server": server_role, "app": app_role, "members": members_role}[options.mode[1]](options)
        return 0
    parts = options.only.split(",")
    if unknown := set(parts) - set(PARTS):
        parser.error(f"unknown part: {', '.join(unknown)}")
    folder = Path(tempfile.mkdtemp(prefix="homebound-benchmark-"))
    result: dict = {}
    try:
        if "imports" in parts:
            result |= import_benchmark()
        if "server" in parts:
            result |= server_benchmark(options, folder / "load")
        if {"latency", "idle"} & set(parts):
            result |= app_benchmarks(options, folder / "apps", parts)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print(json.dumps(result, indent=2))
    if options.json:
        Path(options.json).write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
