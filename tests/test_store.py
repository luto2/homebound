"""Map store: rows, validation, lifetime clock, migrations, batches and undo, and map stats."""
import sqlite3
import sys
from typing import NoReturn

import pytest

import homebound.mapdb.store as store_module
from conftest import HOME, UNIVERSE, pick_system
from homebound.mapdb.store import (HOLE_EPOCH, LIFETIME_4H, Connection, KillSummary, Signature, Store, ZkillStats, map_stats,
                                   needs_migration, utc_now_iso)

JITA = UNIVERSE.by_name("Jita").id


@pytest.fixture
def store() -> Store:
    """An empty in-memory map with home on it."""
    store = Store(":memory:")
    store.add_system(HOME.id)
    return store


def test_store_needs_a_path() -> None:
    """The path must be a string or a Path."""
    with pytest.raises(TypeError):
        Store(42)


def test_store_creates_the_folder_of_a_new_file(tmp_path) -> None:
    """A map file in a folder that doesn't exist yet is created with the folder."""
    store = Store(tmp_path / "maps" / "new.db")
    assert (tmp_path / "maps" / "new.db").exists()
    store.close()


def test_systems_add_update_remove(store) -> None:
    """Systems can be added once, changed and removed; children lose their parent."""
    child = store.add_system(JITA, parent_id=HOME.id, hole_index=2, x=10.0)
    assert (child.parent_id, child.hole_index, child.x) == (HOME.id, 2, 10.0)
    assert store.add_system(JITA, x=99.0).x == 10.0          # existing system stays as it is
    assert [system.id for system in store.children(HOME.id)] == [JITA]
    assert store.update_system(JITA, custom_name="Trade") and store.system(JITA).custom_name == "Trade"
    assert store.update_system(JITA) is False
    assert store.remove_system(HOME.id) and store.system(JITA).parent_id is None
    assert store.remove_system(HOME.id) is False
    assert store.system(HOME.id) is None and not store.has_system(HOME.id)
    assert [system.id for system in store.systems()] == [JITA]


def test_system_validation(store) -> None:
    """IDs must be positive integers and column names must exist."""
    for bad in ("J161940", None, 0, True):
        with pytest.raises((TypeError, ValueError)):
            store.system(bad)
    with pytest.raises(ValueError):
        store.add_system(JITA, colour="red")
    with pytest.raises(ValueError):
        store.update_system(HOME.id, id=5)


def test_connections_are_stored_with_sorted_ends(store) -> None:
    """Ends are stored low/high, with each signature staying on its own side."""
    store.add_system(JITA)
    high, low = max(HOME.id, JITA), min(HOME.id, JITA)
    connection = store.add_connection(high, low, signature_a="AAA-111", signature_b="BBB-222")
    assert (connection.system_a, connection.system_b) == (low, high)
    assert connection.signature_on(high) == "AAA-111" and connection.signature_on(low) == "BBB-222"
    assert connection.other_end(low) == high and connection.other_end(high) == low
    assert store.add_connection(low, high).id == connection.id
    assert store.connection_by_id(connection.id) == connection
    assert store.connections_of_system(low) == [connection] and store.connections() == [connection]
    with pytest.raises(ValueError):
        connection.other_end(1)
    with pytest.raises(ValueError):
        connection.signature_on(1)
    assert store.remove_connection(connection.id) and not store.remove_connection(connection.id)


def test_connection_validation(store) -> None:
    """A connection needs two different systems and known columns and states."""
    store.add_system(JITA)
    with pytest.raises(ValueError):
        store.add_connection(JITA, JITA)
    with pytest.raises(ValueError):
        store.add_connection(HOME.id, JITA, colour="red")
    connection = store.add_connection(HOME.id, JITA)
    with pytest.raises(ValueError):
        store.update_connection(connection.id, lifetime=7)
    with pytest.raises(ValueError):
        store.update_connection(connection.id, mass="heavy")
    with pytest.raises(ValueError):
        store.update_connection(connection.id, system_a=1)
    with pytest.raises(TypeError):
        store.connection_by_id("1")


def test_add_connection_checks_lifetime_and_mass(store) -> None:
    """A new connection gets the same lifetime and mass checks as an update; a null mass is refused."""
    store.add_system(JITA)
    with pytest.raises(ValueError):
        store.add_connection(HOME.id, JITA, lifetime=9)
    with pytest.raises(ValueError):
        store.add_connection(HOME.id, JITA, mass="bogus")
    with pytest.raises(ValueError):
        store.add_connection(HOME.id, JITA, mass=None)
    assert store.connection(HOME.id, JITA) is None


def test_null_mass_is_refused_on_update_connection(store) -> None:
    """A connection's mass can't be cleared to NULL; the row keeps its value. A signature's can (it may have none)."""
    store.add_system(JITA)
    connection = store.add_connection(HOME.id, JITA, mass="fresh")
    with pytest.raises(ValueError):
        store.update_connection(connection.id, mass=None)
    assert store.connection_by_id(connection.id).mass == "fresh"
    store.upsert_signature(Signature(HOME.id, "ABC-123", group="wormhole", kind="sig", mass="fresh"))
    assert store.update_signature(HOME.id, "ABC-123", mass=None) is True


def test_lifetime_clock_only_restarts_on_a_change(store) -> None:
    """Saving the same lifetime keeps the clock; stable clears it."""
    store.add_system(JITA)
    connection = store.add_connection(HOME.id, JITA)
    store.update_connection(connection.id, lifetime=LIFETIME_4H, lifetime_set_at="2026-10-30T12:00:00+00:00")
    store.update_connection(connection.id, lifetime=LIFETIME_4H)
    assert store.connection_by_id(connection.id).lifetime_set_at == "2026-10-30T12:00:00+00:00"
    store.update_connection(connection.id, lifetime=0)
    assert store.connection_by_id(connection.id).lifetime_set_at is None


def test_set_connection_signature(store) -> None:
    """The signature goes to the side it is in; a missing connection reports False."""
    store.add_system(JITA)
    connection = store.add_connection(HOME.id, JITA)
    assert store.set_connection_signature(connection.id, JITA, "ABC-123")
    assert store.connection_by_id(connection.id).signature_on(JITA) == "ABC-123"
    assert store.set_connection_signature(connection.id, JITA, None)
    assert store.connection_by_id(connection.id).signature_on(JITA) is None
    assert store.set_connection_signature(999, JITA, "ABC-123") is False
    with pytest.raises(ValueError):
        store.set_connection_signature(connection.id, 30000001, "ABC-123")


def test_signatures_upsert_update_delete(store) -> None:
    """Signatures keep their creation time on upsert, and lifetime works as on connections."""
    stored = store.upsert_signature(Signature(HOME.id, "ABC-123", "wormhole", name="Unstable Wormhole"))
    created = stored.created_at
    again = store.upsert_signature(Signature(HOME.id, "ABC-123", "wormhole", type="H296", created_at=""))
    assert again.type == "H296" and again.created_at == created
    assert store.update_signature(HOME.id, "ABC-123", lifetime=LIFETIME_4H)
    assert store.signature(HOME.id, "ABC-123").lifetime_set_at
    assert store.update_signature(HOME.id, "ABC-123", lifetime=0)
    assert store.signature(HOME.id, "ABC-123").lifetime_set_at is None
    store.upsert_signature(Signature(HOME.id, "DEF-456"))
    assert [signature.signature_id for signature in store.signatures(HOME.id)] == ["ABC-123", "DEF-456"]
    assert store.delete_signatures(HOME.id, ["ABC-123", "NOP-000"]) == 1
    assert store.signature(HOME.id, "ABC-123") is None


def test_signature_validation(store) -> None:
    """Signatures need an ID, known columns and a valid state."""
    with pytest.raises(TypeError):
        store.upsert_signature({"signature_id": "ABC-123"})
    with pytest.raises(ValueError):
        store.upsert_signature(Signature(HOME.id, ""))
    with pytest.raises(ValueError):
        store.upsert_signature(Signature(HOME.id, "ABC-123", mass="heavy"))
    with pytest.raises(ValueError):
        store.update_signature(HOME.id, "ABC-123", colour="red")
    with pytest.raises(TypeError):
        store.delete_signatures(HOME.id, "ABC-123")
    with pytest.raises(TypeError):
        store.delete_signatures(HOME.id, [123])


def test_characters_remember_the_previous_system(store) -> None:
    """Setting a location returns where the character was."""
    assert store.set_character(7, "Pilot", HOME.id, utc_now_iso()) is None
    assert store.set_character(7, "Pilot", JITA, utc_now_iso()) == HOME.id
    row = store.characters()[0]
    assert (row["system_id"], row["previous_system_id"]) == (JITA, HOME.id)
    assert store.set_character(7, "Pilot", None, utc_now_iso()) == JITA
    with pytest.raises(ValueError):
        store.set_character(7, "", JITA, utc_now_iso())


def test_delete_character(store) -> None:
    """A deleted character is gone from the map; deleting it again finds nothing."""
    store.set_character(7, "Pilot", HOME.id, utc_now_iso())
    store.set_character(8, "Other", JITA, utc_now_iso())
    assert store.delete_character(7)
    assert [row["id"] for row in store.characters()] == [8]
    assert not store.delete_character(7)
    with pytest.raises(ValueError):
        store.delete_character(0)


def test_zkill_stats_round_trip(store) -> None:
    """Stats are stored per system and replaced on the next fetch."""
    stats = ZkillStats(HOME.id, 1, 5, 0, None, utc_now_iso())
    assert store.set_zkill_stats(stats) == stats
    assert store.zkill_stats(HOME.id) == stats
    assert store.zkill_stats(JITA) is None
    with pytest.raises(TypeError):
        store.set_zkill_stats({"system_id": HOME.id})


def test_replace_zkill_kills_drops_older_rows_of_that_system_only(store) -> None:
    """A fetch replaces the kill list of one system; other systems keep theirs; rows come back newest first."""
    first = KillSummary(HOME.id, 1, "2026-10-30T10:00:00+00:00", 587, 2, 11978, 1.5e6, 0, 1)
    second = KillSummary(HOME.id, 2, "2026-10-30T11:00:00+00:00", None, 0, None, 0.0, 1, 0)
    other = KillSummary(JITA, 3, "2026-10-30T09:00:00+00:00", 670, 1, 587, 10.0, 0, 0)
    store.replace_zkill_kills(HOME.id, [first, second])
    store.replace_zkill_kills(JITA, [other])
    assert store.zkill_kills(HOME.id) == [second, first]
    store.replace_zkill_kills(HOME.id, [first])
    assert store.zkill_kills(HOME.id) == [first] and store.zkill_kills(JITA) == [other]
    store.replace_zkill_kills(HOME.id, [])
    assert store.zkill_kills(HOME.id) == []
    with pytest.raises(ValueError):
        store.replace_zkill_kills(HOME.id, [other])                  # a row of another system
    with pytest.raises(TypeError):
        store.replace_zkill_kills(HOME.id, ["x"])


def test_key_values(store) -> None:
    """Per-map settings default when missing; keys must not be blank."""
    assert store.get_value("signature_sort", "x") == "x"
    assert store.put_value("signature_sort", "[1, false]") == "[1, false]"
    assert store.get_value("signature_sort") == "[1, false]"
    with pytest.raises(ValueError):
        store.put_value(" ", "x")
    with pytest.raises(TypeError):
        store.put_value("key", 5)


def test_remove_unlinked_systems(store) -> None:
    """Only a mapped system that is not kept, not pinned and has no connection left is removed."""
    free, kept, pinned, linked = (pick_system("C5", exclude=(HOME.id,)), pick_system("C3"), pick_system("C4"),
                                  pick_system("C2"))
    for system in (free, kept, pinned, linked):
        store.add_system(system.id)
    store.update_system(pinned.id, pinned=1)
    store.add_connection(HOME.id, linked.id)
    missing = max(system.id for system in (free, kept, pinned, linked)) + 1
    removed = store.remove_unlinked_systems([free.id, kept.id, pinned.id, linked.id, missing], keep={kept.id})
    assert removed == [free.id]
    assert [store.has_system(system.id) for system in (free, kept, pinned, linked)] == [False, True, True, True]
    assert store.remove_unlinked_systems([], keep=set()) == []
    with pytest.raises(TypeError):
        store.remove_unlinked_systems(free.id, keep=set())


def test_remove_unlinked_systems_detaches_children_it_orphans(store) -> None:
    """A removed system's children lose their parent (as ``clear_broken_parents`` does after it)."""
    c5, c3 = pick_system("C5", exclude=(HOME.id,)), pick_system("C3")
    store.add_system(c5.id, parent_id=HOME.id, hole_index=1)
    store.add_system(c3.id, parent_id=c5.id, hole_index=2)
    assert store.remove_unlinked_systems([c5.id], keep=set()) == [c5.id]
    assert store.system(c3.id).parent_id is None


def test_clear_broken_parents(store) -> None:
    """Only systems whose parent connection is gone are detached."""
    c5, c3 = pick_system("C5", exclude=(HOME.id,)), pick_system("C3")
    store.add_system(c5.id, parent_id=HOME.id, hole_index=1)
    store.add_system(c3.id, parent_id=c5.id, hole_index=2)
    store.add_connection(HOME.id, c5.id)
    removed = store.add_connection(c5.id, c3.id)
    assert store.clear_broken_parents() == 0
    store.remove_connection(removed.id)
    assert store.clear_broken_parents() == 1
    assert (store.system(c3.id).parent_id, store.system(c3.id).hole_index) == (None, 2)   # kept for when it comes back
    assert store.system(c5.id).parent_id == HOME.id


def test_undo_reverses_a_removal_and_keeps_later_edits(store) -> None:
    """Undo puts back removed systems, connections and sigs, and leaves what was added since."""
    c5, c3 = pick_system("C5", exclude=(HOME.id,)), pick_system("C3")
    store.add_system(c5.id, parent_id=HOME.id, hole_index=1)
    store.add_system(c3.id, parent_id=c5.id, hole_index=2)
    store.add_connection(HOME.id, c5.id)
    store.add_connection(c5.id, c3.id)
    store.upsert_signature(Signature(c5.id, "ABC-123"))
    with store.batch() as action:
        store.remove_system(c5.id)       # removes both connections and the sig, orphans c3
    assert store.connections() == [] and store.system(c3.id).parent_id is None
    assert {change.entity for change in action.changes if change.deleted} == {"system", "connection", "signature"}
    store.add_system(JITA)
    assert store.undo(action)
    assert store.has_system(c5.id) and store.has_system(JITA)
    assert store.system(c3.id).parent_id == c5.id
    assert len(store.connections()) == 2 and store.signature(c5.id, "ABC-123")
    with pytest.raises(TypeError):
        store.undo([])


def test_undo_leaves_fields_changed_since_alone(store) -> None:
    """A field edited after the action keeps the newer value; the others go back."""
    store.add_system(JITA, notes="old", custom_name="A")
    with store.batch() as action:
        store.update_system(JITA, notes="new", custom_name="B")
    store.update_system(JITA, notes="newer")
    store.undo(action)
    assert (store.system(JITA).notes, store.system(JITA).custom_name) == ("newer", "A")


def test_undo_of_an_add_removes_it_only_if_still_there(store) -> None:
    """Undoing an add removes the entity; one removed since stays removed."""
    with store.batch() as action:
        store.add_system(JITA)
        store.add_connection(HOME.id, JITA)
    store.undo(action)
    assert not store.has_system(JITA) and store.connections() == []
    assert not store.undo(action)        # nothing left to reverse


def test_a_batch_is_one_action_and_rolls_back_on_error(store) -> None:
    """Writes in a batch reach the listeners once; an error undoes them all and reports nothing."""
    seen = []
    store.listeners.append(seen.append)
    revision = store.revision
    with store.batch():
        store.add_system(JITA)
        store.update_system(JITA, notes="x")
        store.add_connection(HOME.id, JITA)
    assert len(seen) == 1 and [change.entity for change in seen[0].changes] == ["system", "connection"]
    assert seen[0].changes[0].created and store.revision == revision + 1
    with pytest.raises(RuntimeError):
        with store.batch():
            store.update_system(JITA, notes="lost")
            raise RuntimeError
    assert store.system(JITA).notes == "x" and len(seen) == 1
    store.update_system(JITA, notes="x")       # no real change: no action
    assert len(seen) == 1
    with pytest.raises(ValueError):
        with store.batch(origin="elsewhere"):
            pass


def test_map_settings_are_stored_in_the_map(store) -> None:
    """Home and scheme live in the map file and are actions like any other change."""
    assert store.map_setting("home_system") is None
    with store.batch() as action:
        assert store.set_map_setting("home_system", "J161940")
    assert store.map_setting("home_system") == "J161940" and action.changes[0].entity == "setting"
    assert store.set_map_setting("home_system", "J161940") is False
    with pytest.raises(ValueError):
        store.set_map_setting("colour", "red")


def test_layout_override_moves_a_node_only_locally(store) -> None:
    """On a cloud map, dragging writes a local override; the shared position is kept and can come back."""
    store.add_system(JITA, x=1.0, y=2.0)
    store.layout_local = True
    seen = []
    store.listeners.append(seen.append)
    store.update_system(JITA, x=50.0)
    assert (store.system(JITA).x, store.system(JITA).y) == (50.0, 2.0) and seen == []
    assert store.reset_layout() == 1 and store.system(JITA).x == 1.0


def test_old_map_files_are_migrated(tmp_path) -> None:
    """A map file with the old abbreviated names gets the new ones, keeping its rows."""
    path = tmp_path / "old.db"
    database = sqlite3.connect(path)
    database.executescript("""
        CREATE TABLE systems (id INTEGER PRIMARY KEY, parent_id INTEGER, hole_index INTEGER, level_index INTEGER,
            custom_name TEXT, x REAL, y REAL, owner_ticker TEXT, owner_slot INTEGER, owner_note TEXT,
            notes TEXT DEFAULT '', added_at TEXT NOT NULL, scanned_at TEXT, pinned INTEGER DEFAULT 0);
        CREATE TABLE connections (id INTEGER PRIMARY KEY AUTOINCREMENT, a INTEGER, b INTEGER, sig_a TEXT,
            sig_b TEXT, wh_type TEXT, mass TEXT DEFAULT 'fresh', eol INTEGER DEFAULT 0, eol_at TEXT,
            frig INTEGER DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (a, b));
        CREATE TABLE signatures (system_id INTEGER NOT NULL, sig_id TEXT NOT NULL, grp TEXT, type TEXT,
            name TEXT, scan_pct REAL, hole_index INTEGER, state TEXT DEFAULT '', created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, PRIMARY KEY (system_id, sig_id));
        CREATE TABLE characters (id INTEGER PRIMARY KEY, name TEXT, system_id INTEGER, prev_system_id INTEGER,
            seen_at TEXT);
        CREATE TABLE zkill (system_id INTEGER PRIMARY KEY, kills_1h INTEGER, kills_24h INTEGER, pods_1h INTEGER,
            last_kill_at TEXT, fetched_at TEXT NOT NULL);
        CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO systems (id, added_at) VALUES (1, 't'), (2, 't');
        INSERT INTO connections (a, b, sig_a, wh_type, eol, frig, created_at, updated_at)
            VALUES (1, 2, 'ABC-123', 'H296', 1, 1, 't', 't');
        INSERT INTO signatures VALUES (1, 'ABC-123', 'wormhole', NULL, NULL, 100, NULL, '', 't', 't');
        INSERT INTO kv VALUES ('sig_sort', '[2, true]');
    """)
    database.commit()
    database.close()
    store = Store(path)
    signature = store.signature(1, "ABC-123")
    assert (signature.group, signature.scan_percent, signature.kind, signature.lifetime) == ("wormhole", 100, "sig", 0)
    connection = store.connection(1, 2)
    assert (connection.signature_a, connection.wormhole_type, connection.lifetime, connection.frigate_only,
            connection.confirmed) == ("ABC-123", "H296", 1, 1, 1)
    assert store.get_value("signature_sort") == "[2, true]"
    assert store.system(1).confirmed == 1
    assert (store.system(1).label, store.system(1).static, store.system(1).next_hole) == (None, 0, 0)
    assert store.get_value("legacy_names") == "1"     # its names are frozen when the app opens it
    assert store._migrate() == 0          # a second run has nothing left to do
    store.close()


def test_next_hole_only_goes_up(store) -> None:
    """Every hole number put into a system raises its counter; deleting or undoing doesn't lower it."""
    store.upsert_signature(Signature(HOME.id, "ABC-123", "wormhole", hole_index=3))
    assert store.system(HOME.id).next_hole == 3
    with store.batch() as action:
        store.add_system(JITA, parent_id=HOME.id, hole_index=5)
    assert store.system(HOME.id).next_hole == 5
    store.undo(action)
    store.delete_signatures(HOME.id, ["ABC-123"])
    assert store.system(HOME.id).next_hole == 5
    store.add_system(JITA, hole_index=7)                 # no parent: no hole of anyone
    store.update_signature(HOME.id, "ABC-123", hole_index=1)   # gone: nothing written
    assert store.system(HOME.id).next_hole == 5
    assert (store.system(HOME.id).hole_mark, store.system(HOME.id).hole_counter) == (5, 5)


def test_the_hole_counter_restarts_in_a_new_epoch(store) -> None:
    """set_hole_counter moves hole_mark to the next epoch (a higher value); a raise, undo too, stays in it."""
    store.upsert_signature(Signature(HOME.id, "ABC-123", "wormhole", hole_index=4))
    store.set_hole_counter(HOME.id, 0)
    assert (store.system(HOME.id).hole_mark, store.system(HOME.id).hole_counter) == (HOLE_EPOCH, 0)
    with store.batch() as action:
        store.update_signature(HOME.id, "ABC-123", hole_index=2)
    assert store.system(HOME.id).hole_mark == HOLE_EPOCH + 2
    store.undo(action)                                   # 4 is back, so the counter covers it again
    assert (store.system(HOME.id).hole_mark, store.system(HOME.id).next_hole) == (HOLE_EPOCH + 4, 4)
    with pytest.raises(ValueError):
        store.set_hole_counter(HOME.id, HOLE_EPOCH)


def test_an_old_map_gets_its_hole_mark_from_next_hole(tmp_path) -> None:
    """A map file from before hole_mark starts in epoch 0 at the counter it had."""
    path = tmp_path / "old.db"
    store = Store(path)
    store.add_system(HOME.id)
    store.database.execute("UPDATE systems SET next_hole = 5")
    store.database.execute("ALTER TABLE systems DROP COLUMN hole_mark")
    store.database.commit()
    store.close()
    store = Store(path)
    assert (store.system(HOME.id).hole_mark, store.system(HOME.id).hole_counter) == (5, 5)
    store.close()


def test_undoing_a_removal_whose_parent_is_gone_keeps_the_number(store) -> None:
    """The system comes back unplaced, but with its hole number and label for when it is linked again."""
    c5 = pick_system("C5", exclude=(HOME.id,))
    store.add_system(c5.id, parent_id=HOME.id, hole_index=1)
    store.add_system(JITA, parent_id=c5.id, hole_index=3, label="13")
    with store.batch() as removal:
        store.remove_system(JITA)
    store.remove_system(c5.id)
    store.undo(removal)
    back = store.system(JITA)
    assert (back.parent_id, back.hole_index, back.label) == (None, 3, "13")


@pytest.mark.parametrize("name", ["data#1", pytest.param("what?x", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="no ? in Windows names")), "a%20b", "e%23f"])
def test_map_stats_on_an_awkward_data_path(tmp_path, name) -> None:
    """A ``#``, ``?`` or ``%`` in the folder name still counts that map's rows."""
    path = tmp_path / name / "map.db"
    path.parent.mkdir()
    with Store(path) as file_store:
        file_store.add_system(HOME.id)
    assert map_stats(path)["systems"] == 1
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [name]


def test_needs_migration_and_map_stats_on_an_unreadable_file(tmp_path, monkeypatch) -> None:
    """A file SQLite can't open gives False and zero counts instead of raising."""
    path = tmp_path / "map.db"
    with Store(path) as file_store:
        file_store.add_system(HOME.id)

    def refuse(*arguments: object, **keywords: object) -> NoReturn:
        """Fail like a file without read permission."""
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(store_module.sqlite3, "connect", refuse)
    assert not needs_migration(path)
    assert map_stats(path) == {"systems": 0, "signatures": 0, "last": None}


def test_failed_store_open_closes_the_connection(tmp_path) -> None:
    """A Store whose migration fails closes its connection, so the file isn't held open (Windows can't rename it)."""
    kept = []

    class FailingStore(Store):
        """Fails in the first read, as a damaged file does."""

        def _migrate(self) -> int:
            """Keep self for the test, then fail."""
            kept.append(self)
            raise sqlite3.DatabaseError("file is not a database")

    with pytest.raises(sqlite3.DatabaseError):
        FailingStore(tmp_path / "map.db")
    with pytest.raises(sqlite3.ProgrammingError):
        kept[0].database.execute("SELECT 1")


def test_map_stats(tmp_path, store) -> None:
    """Stats count rows of a map file without opening it as a store; missing files give zeros."""
    assert map_stats(tmp_path / "missing.db") == {"systems": 0, "signatures": 0, "last": None}
    path = tmp_path / "map.db"
    file_store = Store(path)
    file_store.add_system(HOME.id)
    file_store.upsert_signature(Signature(HOME.id, "ABC-123"))
    file_store.close()
    stats = map_stats(path)
    assert stats["systems"] == 1 and stats["signatures"] == 1 and stats["last"]
    (tmp_path / "broken.db").write_text("not a database")
    assert map_stats(tmp_path / "broken.db")["systems"] == 0
    with pytest.raises(TypeError):
        map_stats(None)


def test_connection_dataclass_defaults() -> None:
    """A bare connection is fresh, stable and confirmed."""
    connection = Connection(1, 2, 3)
    assert (connection.mass, connection.lifetime, connection.confirmed) == ("fresh", 0, 1)


def test_store_is_a_context_manager(tmp_path) -> None:
    """Leaving the ``with`` block closes the connection."""
    with Store(tmp_path / "map.db") as opened:
        opened.add_system(HOME.id)
    with pytest.raises(sqlite3.ProgrammingError):
        opened.system(HOME.id)


# ---------------------------------------------------------------- aliases
def test_alias_set_read_replace_delete(store) -> None:
    """An alias belongs to a system ID, can be replaced, and is deleted by itself."""
    assert store.alias(JITA) is None and store.aliases() == []
    store.set_alias(JITA, "Staging")
    store.set_alias(HOME.id, "Farm")
    assert store.alias(JITA) == "Staging"
    store.set_alias(JITA, "Hostile static")
    assert [(alias.system_id, alias.name) for alias in sorted(store.aliases(), key=lambda a: a.system_id)] == sorted(
        [(JITA, "Hostile static"), (HOME.id, "Farm")])
    assert all(alias.set_at for alias in store.aliases())
    assert store.delete_alias(JITA) and not store.delete_alias(JITA)
    assert store.alias(JITA) is None and store.alias(HOME.id) == "Farm"


def test_alias_validation(store) -> None:
    """Alias arguments are checked."""
    with pytest.raises(ValueError):
        store.set_alias(0, "x")
    with pytest.raises(ValueError):
        store.set_alias(JITA, "")
    with pytest.raises(TypeError):
        store.set_alias(JITA, 5)
    with pytest.raises(ValueError):
        store.alias(0)
    with pytest.raises(ValueError):
        store.delete_alias(-1)


def test_alias_survives_remove_system_and_comes_back_as_custom_name(store) -> None:
    """Taking a system off the map keeps its alias; adding it again names it, unless a name is given."""
    store.add_system(JITA, parent_id=HOME.id, hole_index=1)
    store.set_alias(JITA, "Staging")
    store.remove_system(JITA)
    assert store.alias(JITA) == "Staging" and not store.has_system(JITA)
    assert store.add_system(JITA).custom_name == "Staging"
    store.remove_system(JITA)
    assert store.add_system(JITA, custom_name="Other").custom_name == "Other"
    assert store.alias(JITA) == "Staging"      # adding with another name doesn't touch the alias
    assert store.add_system(HOME.id).custom_name is None      # no alias, no name


def test_alias_does_not_touch_the_stored_label(store) -> None:
    """The alias fills the custom name only; the scheme label stored at attach stays as given."""
    store.set_alias(JITA, "Staging")
    system = store.add_system(JITA, parent_id=HOME.id, hole_index=1, label="1")
    assert (system.custom_name, system.label) == ("Staging", "1")


def test_alias_is_an_undoable_synced_entity(store) -> None:
    """A batch records an alias change, undo puts the old alias back, and it is a synced entity (protocol 2)."""
    with store.batch() as action:
        store.set_alias(JITA, "Staging")
    assert [(change.entity, change.key, change.created) for change in action.changes] == [("alias", JITA, True)]
    with store.batch() as replace:
        store.set_alias(JITA, "Hostile")
    store.undo(replace)
    assert store.alias(JITA) == "Staging"
    store.undo(action)
    assert store.alias(JITA) is None
    with store.batch() as deleting:
        store.set_alias(JITA, "Staging")
    with store.batch() as forgetting:
        store.delete_alias(JITA)
    store.undo(forgetting)
    assert store.alias(JITA) == "Staging"
    assert "alias" in store_module.ENTITIES and store_module.ENTITY_TABLES["alias"] == "aliases"
    assert "alias" not in store_module.LOCAL_ENTITIES


def test_aliases_are_sent_to_a_server_that_knows_them(store) -> None:
    """An alias change is one op; the version gate keeps it from a protocol 1 server."""
    from homebound.sync.protocol import ops_for_peer, ops_from_action
    with store.batch() as action:
        store.set_alias(JITA, "Staging")
    with store.batch() as forgetting:
        store.delete_alias(JITA)
    ops = [op.to_json() for op in ops_from_action(action.synced(), "0193a1b2c3d4-0000", "aaaaaaaa")]
    assert [(op["e"], op["k"], op["f"]["name"], op["full"]) for op in ops] == [("alias", JITA, "Staging", True)]
    assert ops_for_peer(ops, 1) == []
    deleted = ops_from_action(forgetting.synced(), "0193a1b2c3d4-0001", "aaaaaaaa")
    assert [(op.entity, op.key, op.delete) for op in deleted] == [("alias", JITA, True)]


def test_aliases_are_kept_in_the_file_and_old_files_get_the_empty_table(tmp_path) -> None:
    """A map file written before aliases opens with an empty table; aliases survive closing and a backup copy."""
    path = tmp_path / "old.db"
    Store(path).close()
    database = sqlite3.connect(path)
    database.execute("DROP TABLE aliases")      # what a file from before aliases looks like
    database.commit()
    database.close()
    assert not needs_migration(path)            # a new table is made empty on open, nothing to back up
    store = Store(path)
    assert store.aliases() == []
    store.set_alias(JITA, "Staging")
    store.close()
    copy = tmp_path / "copy.db"
    copy.write_bytes(path.read_bytes())
    with Store(copy) as reopened:
        assert reopened.alias(JITA) == "Staging"



def test_a_detached_system_remembers_its_parent(store) -> None:
    """Losing the parent (a removed connection or parent, any write) keeps it in detached_from; a new parent clears it."""
    c5, c3 = pick_system("C5", exclude={HOME.id}).id, pick_system("C3").id
    store.add_system(HOME.id)
    store.add_system(c5, parent_id=HOME.id, hole_index=1)
    store.add_system(c3, parent_id=c5, hole_index=1)
    store.add_connection(HOME.id, c5)
    assert store.system(c5).detached_from is None
    with store.batch() as action:
        store.remove_system(c5)
    assert (store.system(c3).parent_id, store.system(c3).hole_index, store.system(c3).detached_from) == (None, 1, c5)
    store.undo(action)
    assert (store.system(c3).parent_id, store.system(c3).detached_from) == (c5, None)
    store.clear_broken_parents()                         # c5 to c3 never had a connection
    assert store.system(c3).detached_from == c5
    store.update_system(c3, parent_id=HOME.id, hole_index=2)
    assert store.system(c3).detached_from is None
    store.update_system(c3, notes="x")
    assert store.system(c3).detached_from is None
