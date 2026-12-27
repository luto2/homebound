"""The shortcuts that make Homebound fast give the same result as the long way round.

Each shortcut (cached reads, the map scene that redraws only changes) is compared with the plain version of the same thing, mostly on random input. The server's are in ``test_fast_server.py``.
"""
import random
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QGraphicsSceneHoverEvent

from conftest import HOME, UNIVERSE
from homebound.logs import watcher as watcher_module
from homebound.logs.watcher import LogScanner, LogWatcher
from homebound.mapdb.store import Signature, Store
from homebound.sync.merge import MapState, Overlay
from homebound.ui.map_scene import MapScene
from homebound.ui.map_window import MapWindow
from test_logs import HEADER, line, write_log
from test_sync_merge import random_ops
from ui_helpers import FakeFocus, make_state

SYSTEMS = [HOME.id, *[system.id for system in UNIVERSE.all_systems() if system.wormhole_space and system.id != HOME.id][:9]]


def random_edit(rng: random.Random, store: Store) -> None:
    """Make one random edit, as the app would."""
    system_id = rng.choice(SYSTEMS)
    known = [system.id for system in store.systems()]
    kind = rng.randrange(9)
    if kind <= 2 or not known:
        if not store.has_system(system_id):
            parent = rng.choice(known) if known and rng.random() < 0.8 else None
            place = SYSTEMS.index(system_id)                     # apart: which of two overlapping ones is on top is open
            store.add_system(system_id, x=place % 4 * 280, y=place // 4 * 220, parent_id=parent,
                             hole_index=max([child.hole_index or 0 for child in store.children(parent)], default=0) + 1
                             if parent else None)
            if parent:
                store.add_connection(parent, system_id, wormhole_type=rng.choice([None, "K162", "H296"]))
    elif kind == 3 and system_id != HOME.id and store.has_system(system_id):
        store.remove_system(system_id)
    elif kind == 4:
        store.update_system(rng.choice(known), **rng.choice([
            {"notes": rng.choice("abc")}, {"custom_name": rng.choice([None, "Farm", "Exit"])}, {"pinned": rng.randrange(2)}]))
    elif kind == 5 and store.connections():
        store.update_connection(rng.choice(store.connections()).id, mass=rng.choice(["fresh", "reduced", "critical"]))
    elif kind == 6:
        store.upsert_signature(Signature(rng.choice(known), rng.choice(["ABC-123", "XYZ-999"]), "data",
                                         name=rng.choice("xyz")))
    elif kind == 7 and store.connections() and rng.random() < 0.4:
        store.remove_connection(rng.choice(store.connections()).id)
    elif kind == 8:
        with store.batch():
            random_edit(rng, store)
            random_edit(rng, store)


def read_all(store: Store) -> dict:
    """Everything the cached reads return."""
    systems = store.systems()
    ids = [*SYSTEMS, 1]
    return {"systems": systems, "connections": store.connections(),
            "one": [store.system(each) for each in ids], "has": [store.has_system(each) for each in ids],
            "children": [store.children(each) for each in ids],
            "of": [store.connections_of_system(each) for each in ids],
            "pairs": [store.connection(a, b) for a in SYSTEMS for b in SYSTEMS if a != b],
            "by id": [store.connection_by_id(each.id) for each in store.connections()],
            "signatures": [store.signatures(each) for each in ids]}


# ---------------------------------------------------------------- the client's map file

@pytest.mark.parametrize("seed", range(12))
def test_cached_reads_are_what_the_file_holds(tmp_path, seed) -> None:
    """After every edit, undo, failed batch and write by another connection, reads equal those of a fresh Store."""
    rng = random.Random(seed)
    path = tmp_path / "map.sqlite"
    with Store(path) as store:
        for step in range(40):
            if rng.random() < 0.1:
                with pytest.raises(RuntimeError), store.batch():
                    random_edit(rng, store)
                    read_all(store)
                    raise RuntimeError
            elif rng.random() < 0.15:
                with store.batch() as action:
                    random_edit(rng, store)
                read_all(store)
                store.undo(action)
            else:
                random_edit(rng, store)
            with Store(path) as fresh:
                assert read_all(store) == read_all(fresh), step


def test_a_write_by_another_connection_is_seen(tmp_path) -> None:
    """The zKill and backup threads have their own connection to the same file."""
    path = tmp_path / "map.sqlite"
    with Store(path) as store, Store(path) as other:
        store.add_system(HOME.id)
        assert read_all(store)["has"][0] and read_all(other)["has"][0]
        other.update_system(HOME.id, notes="from the other one")
        other.add_system(SYSTEMS[1])
        assert store.system(HOME.id).notes == "from the other one" and store.has_system(SYSTEMS[1])
        assert read_all(store) == read_all(other)


# ---------------------------------------------------------------- the map scene

def picture(scene: MapScene) -> QImage:
    """Paint the part of a scene the random maps are in."""
    image = QImage(1200, 800, QImage.Format.Format_ARGB32)
    image.fill(0)
    painter = QPainter(image)
    scene.render(painter, QRectF(0, 0, 1200, 800), QRectF(-60, -60, 1200, 800))
    painter.end()
    return image


@pytest.mark.parametrize("seed", range(6))
def test_a_scene_that_followed_every_change_looks_like_a_new_one(monkeypatch, tmp_path, qt_application, seed) -> None:
    """Redrawing only what changed ends in the same picture and tooltips as drawing the map from nothing."""
    rng = random.Random(seed)
    state = make_state(monkeypatch, tmp_path)
    state.store.add_system(HOME.id, x=0, y=0)
    scene = MapScene(state)
    for step in range(25):
        random_edit(rng, state.store)
        if rng.random() < 0.2:
            state.store.set_map_setting("naming_scheme", rng.choice(["numeric", "letter_numeric"]))
        state.mapChanged.emit()
        fresh = MapScene(state)
        assert set(scene.nodes) == set(fresh.nodes) and set(scene.edges) == set(fresh.edges), step
        for system_id, node in scene.nodes.items():
            assert (node.pos(), node.toolTip()) == (fresh.nodes[system_id].pos(), fresh.nodes[system_id].toolTip()), step
        assert picture(scene) == picture(fresh), step


# ---------------------------------------------------------------- the log watcher

def test_a_jump_is_seen_without_the_timer(tmp_path, qt_application) -> None:
    """Writing to a watched log is enough; the timer is only the fallback."""
    path = tmp_path / "Local_20261028_165148_7.txt"
    write_log(path, HEADER + line("2026.10.28 16:51:53", "Channel changed to Local : J161940"))
    watcher = LogWatcher(str(tmp_path), interval_ms=3_600_000)
    watcher.start()
    seen: list[str] = []
    watcher.systemChanged.connect(lambda change: seen.append(change.system))
    with open(path, "ab") as log:
        log.write(line("2026.10.28 17:00:00", "Channel changed to Local : Jita").encode("utf-16-le"))
    until = time.monotonic() + 5
    while not seen and time.monotonic() < until:
        qt_application.processEvents()
        time.sleep(0.005)
    watcher.stop()
    assert seen == ["Jita"] and not watcher.files.files() and not watcher.files.directories()


# ---------------------------------------------------------------- merging

@pytest.mark.parametrize("seed", range(30))
def test_an_overlay_is_a_copy_with_the_changes(seed) -> None:
    """Trying a batch on an overlay gives what applying it to a full copy gives, and leaves the state alone."""
    rng = random.Random(seed)
    ops = random_ops(rng, 60)
    state = MapState()
    state.apply_batch(ops[:40])
    before = dict(state.entities)
    copy, overlay = MapState(state.entities), state.overlay()
    assert isinstance(overlay, Overlay)
    assert overlay.apply_batch(ops[40:]) == copy.apply_batch(ops[40:])
    assert overlay.visible() == copy.visible() and overlay.live_systems() == copy.live_systems()
    assert sorted(overlay.all_systems(), key=lambda item: item[0]) == sorted(copy.all_systems(), key=lambda item: item[0])
    for system_id in {key for kind, key in copy.entities if kind == "system"} | {1}:
        assert overlay.signatures_of(system_id) == copy.signatures_of(system_id)
        assert overlay.live("system", system_id) == copy.live("system", system_id)
    assert state.entities == before


# ---------------------------------------------------------------- found by the review of 2026-12-26

@pytest.mark.parametrize("key", [Qt.Key.Key_1, Qt.Key.Key_Backspace, Qt.Key.Key_Down])
def test_typing_goes_on_while_the_map_changes(monkeypatch, tmp_path, qt_application, key) -> None:
    """A write to the map while the find field's list is open once replaced the completer that handled the key: a crash."""
    state = make_state(monkeypatch, tmp_path)
    window = MapWindow(state, FakeFocus())
    try:
        window.show()
        for index, system_id in enumerate(SYSTEMS[1:4]):
            state.store.add_system(system_id, x=100 * index, y=200)
        state.mapChanged.emit()
        window.activateWindow()
        window.find_field.setFocus()
        window._refresh_find()
        QTest.keyClicks(window.find_field, "J")
        completer = window.find_field.completer()
        assert completer.popup().isVisible()
        state.store.add_system(SYSTEMS[5], x=0, y=400)
        state.mapChanged.emit()
        QTest.keyClick(completer.popup(), key)
        qt_application.processEvents()
        assert window.find_field.completer() is completer
        completer.popup().hide()
        window._refresh_find()
        assert {each.id: each.name for each in UNIVERSE.all_systems()}[SYSTEMS[5]] in window.find_names.stringList()
    finally:
        window.close()
        window.deleteLater()


def test_a_rollback_changes_the_version(tmp_path) -> None:
    """Whoever keeps something for a version of the store must look again after a rollback."""
    store = Store(tmp_path / "map.sqlite")
    before = store.version
    with pytest.raises(KeyError), store.batch():
        store.add_system(SYSTEMS[1])
        inside = store.version
        raise KeyError
    assert store.version not in (before, inside) and store.system(SYSTEMS[1]) is None
    store.close()


def test_a_node_tooltip_is_current_when_the_mouse_enters(monkeypatch, tmp_path, qt_application) -> None:
    """A new rescan threshold shows up on a node that nothing else changed."""
    state = make_state(monkeypatch, tmp_path)
    scene = MapScene(state)
    state.store.add_system(SYSTEMS[1])
    state.store.update_system(SYSTEMS[1], scanned_at=(datetime.now(timezone.utc) - timedelta(hours=100)).isoformat())
    state.mapChanged.emit()
    state.settings.rescan_due_hours = 48
    state.apply_settings()
    node = scene.nodes[SYSTEMS[1]]
    node.hoverEnterEvent(QGraphicsSceneHoverEvent(QEvent.Type.GraphicsSceneHoverEnter))
    assert "threshold 48h" in node.toolTip()


def test_a_log_is_read_even_if_its_size_looks_old(monkeypatch, tmp_path) -> None:
    """A network folder can report a stale size, so a log is opened now and then whatever the size says."""
    path = tmp_path / "Local_20261028_165148_7.txt"
    write_log(path, HEADER + line("2026.10.28 16:51:53", "Channel changed to Local : J161940"))
    scanner = LogScanner(tmp_path)
    scanner.poll()
    path.write_bytes(path.read_bytes() + line("2026.10.28 17:00:00", "Channel changed to Local : Jita").encode("utf-16-le"))
    state = next(iter(scanner.characters.values()))
    real = watcher_module.os.stat

    def stale(target, *rest, **options):
        found = real(target, *rest, **options)
        if str(target) != str(path):
            return found
        return SimpleNamespace(st_size=state.offset, st_mtime=found.st_mtime, st_mtime_ns=found.st_mtime_ns)
    monkeypatch.setattr(watcher_module.os, "stat", stale)
    monkeypatch.setattr(watcher_module, "SIZE_IS_CURRENT", True)        # as on Linux
    monkeypatch.setattr(watcher_module, "REOPEN_SECONDS", 3600.0)
    assert scanner.poll().changes == []
    monkeypatch.setattr(watcher_module, "REOPEN_SECONDS", 0.0)
    assert [change.system for change in scanner.poll().changes] == ["Jita"]
    path.write_bytes(path.read_bytes() + line("2026.10.28 17:01:00", "Channel changed to Local : Amarr").encode("utf-16-le"))
    monkeypatch.setattr(watcher_module, "REOPEN_SECONDS", 3600.0)
    monkeypatch.setattr(watcher_module, "SIZE_IS_CURRENT", False)       # as on Windows: every poll opens it
    assert [change.system for change in scanner.poll().changes] == ["Amarr"]
