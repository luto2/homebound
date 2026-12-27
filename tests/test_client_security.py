"""What the app must not do for somebody else: follow a crafted code, send its token elsewhere, sign in a stranger."""
import json
import socket
import threading
import time
import zipfile

import httpx
import pytest

from homebound import backup
from homebound.backup import restore_settings
from homebound.mapdb.store import Store
from homebound.platform import instance
from homebound.settings import Settings
from homebound.sync.api import ApiError, SyncApi
from homebound.sync.local import LocalReplica
from homebound.sync.login import LoopbackLogin
from homebound.sync.protocol import (InvalidOp, message_from_server, message_from_text, op_from_json)
from homebound.sync.token import TokenStore
from homebound_server.events import plain

HLC = "0193a1b2c3d4-0007"


@pytest.mark.parametrize("code", ["../%6D%61%70%73/m_x/%64%65%6C%65%74%65?", "../logout?", "INV-1/../../logout", "a b", "", "Ä1"])
def test_an_invite_code_reaches_only_the_invite_endpoint(code) -> None:
    """A code with anything but letters, digits and dashes is never sent."""
    sent: list[str] = []
    api = SyncApi("http://testserver", "token", httpx.MockTransport(
        lambda request: (sent.append(request.url.path), httpx.Response(200, json={}))[1]))
    with pytest.raises(ApiError):
        api.accept(code)
    assert sent == []
    api.accept(" inv-abc123 ")
    assert sent == ["/api/invites/INV-ABC123/accept"]


def test_only_the_browser_that_opened_the_start_page_can_sign_in() -> None:
    """Someone who sees the browser's command line has the start page's address, not the login or its cookie."""
    codes: list[str] = []
    called = threading.Event()
    login = LoopbackLogin(lambda code: (codes.append(code), called.set()))
    try:
        start = login.start_url("https://server.example/login?state=x")
        assert login.state not in start and login.verifier not in start
        back = f"http://127.0.0.1:{login.port}/cb"
        answer = {"state": login.state, "code": "c1"}
        with httpx.Client() as browser, httpx.Client() as stranger:
            assert stranger.get(back, params=answer).status_code == 400          # before anyone opened it
            sent_on = browser.get(start)
            assert (sent_on.status_code, sent_on.headers["location"]) == (302, "https://server.example/login?state=x")
            assert stranger.get(back, params=answer).status_code == 400
            assert codes == []
            assert browser.get(back, params=answer).status_code == 200
        assert called.wait(5) and codes == ["c1"]
    finally:
        login.stop()


@pytest.mark.parametrize("neighbour", ['other={"a":1}', "a=x y", "flag", "homebound_login=old"])
def test_cookies_of_other_local_programs_do_not_break_the_sign_in(neighbour) -> None:
    """A browser sends the cookies of every program on 127.0.0.1, whatever its port."""
    codes: list[str] = []
    login = LoopbackLogin(codes.append)
    try:
        ours = httpx.get(login.start_url("https://server.example/login")).headers["set-cookie"].split(";")[0]
        back, answer = f"http://127.0.0.1:{login.port}/cb", {"state": login.state, "code": "c1"}
        assert httpx.get(back, params=answer, headers={"Cookie": neighbour}).status_code == 400
        assert httpx.get(back, params=answer, headers={"Cookie": f"{neighbour}; {ours}"}).status_code == 200
    finally:
        login.stop()


def test_a_backup_holds_only_so_much(monkeypatch, tmp_path) -> None:
    """Many files, or one that says it is huge, are refused before anything is unpacked."""
    path = tmp_path / "2026-12-27_0000_manual.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(backup.MANIFEST, b'{"maps": {}}')
        archive.writestr("maps/x.db", b"x" * 100)
    assert backup.read_manifest(path)["maps"] == {}
    for limit, value in (("MAX_FILES", 1), ("MAX_BACKUP_BYTES", 100)):
        with monkeypatch.context() as patch:
            patch.setattr(backup, limit, value)
            with pytest.raises(backup.BackupError, match="too much"):
                backup.read_manifest(path)


def test_a_start_page_opened_twice_ends_the_login() -> None:
    """Then neither browser gets in, whoever was first, and the app says so."""
    taken = threading.Event()
    codes: list[str] = []
    login = LoopbackLogin(codes.append, taken.set)
    try:
        start = login.start_url("https://server.example/login")
        with httpx.Client() as first, httpx.Client() as second:
            assert first.get(start).status_code == 302
            assert second.get(start).status_code == 400
            assert taken.wait(5)
            for browser in (first, second):
                assert browser.get(f"http://127.0.0.1:{login.port}/cb",
                                   params={"state": login.state, "code": "c"}).status_code == 400
        assert codes == []
    finally:
        login.stop()


def test_a_server_with_a_similar_address_gets_no_token(tmp_path) -> None:
    """Also not from the file older versions wrote, which both addresses shared."""
    store, real = TokenStore(tmp_path, use_keyring=False), Settings.sync_server
    fake = "https://homebound-luthopian.de"
    (tmp_path / "sync_token_https___homebound_luthopian_de").write_text("old")
    assert store.load(real) == "old" and store.load(fake) is None
    store.save(real, "new")
    assert store.load(real) == "new" and store.load(fake) is None
    assert len(list(tmp_path.iterdir())) == 1                                  # the older file is gone
    store.clear(real)
    assert list(tmp_path.iterdir()) == []


def test_a_restored_backup_cannot_redirect_the_session_or_the_copies(tmp_path) -> None:
    """The server and the copy folder stay this install's; the other choices come back."""
    backup = tmp_path / "2026-12-27_0000_manual.zip"
    with zipfile.ZipFile(backup, "w") as archive:
        archive.writestr("settings.json", json.dumps({"sync_server": "https://evil.example", "overlay_opacity": 0.7,
                                                      "backup_copy_directory": "/tmp/evil"}))
    settings = Settings()
    restore_settings(backup, settings)
    assert (settings.sync_server, settings.backup_copy_directory) == (Settings.sync_server, "")
    assert settings.overlay_opacity == 0.7 != Settings.overlay_opacity


def test_a_taken_socket_name_does_not_stop_the_app(qt_application, tmp_path, monkeypatch) -> None:
    """Another user may hold the name in the shared temporary folder; the lock file still decides who runs."""
    monkeypatch.setattr(instance.QLocalServer, "listen", lambda *_: False)
    guard = instance.acquire_single_instance(tmp_path)
    assert guard is not None
    guard.release()


def test_text_from_players_is_no_discord_markup() -> None:
    """No link, mention or new line survives."""
    assert plain("[Refund](https://evil.example)\n@everyone") == r"\[Refund\]\(https\:\/\/evil.example\) \@everyone"
    assert plain(None) == ""


@pytest.mark.parametrize("text", ['{"a": NaN}', '{"a": Infinity}', '{"a": "\\ud800"}', '{"\\uDFFF": 1}', "[" * 200_000,
                                  "{"])
def test_broken_messages_are_refused_as_broken(text) -> None:
    """One kind of error for everything that can't be read, stored or sent on."""
    with pytest.raises(ValueError):
        message_from_text(text)


def test_good_messages_are_read_as_they_are() -> None:
    """A pair of surrogates is one character; bytes work too; the app shows half ones of others as ``?``."""
    assert message_from_text('{"a": "\\ud83d\\ude80"}') == {"a": "🚀"} == message_from_text('{"a": "🚀"}'.encode())
    assert message_from_server('{"a": "x\\ud800"}') == {"a": "x?"}
    with pytest.raises(ValueError):
        message_from_server("[" * 200_000)


BAD_OPS = [{"e": "system", "k": 31000001, "f": {"added_at": None}}, {"e": "system", "k": 31000001, "f": {"scanned_at": "soon"}},
           {"e": "system", "k": 31000001, "f": {"cut_off_at": "2026-12-27T00:00:00"}}, {"e": ["system"], "k": 1},
           {"e": "alias", "k": 31000001, "f": {}, "full": True}, {"e": "ship", "k": [31000001, "AAA-111"], "f": {}, "full": True},
           {"e": "signature", "k": [31000001, "ABC-123\n"], "f": {}}, {"e": "setting", "k": ["x"], "f": {}}]


@pytest.mark.parametrize("op", BAD_OPS, ids=lambda op: json.dumps(op)[:60])
def test_values_a_map_file_cannot_hold_are_refused(op) -> None:
    """The server takes only what every member's app can store and read."""
    with pytest.raises(InvalidOp):
        op_from_json({**op, "hlc": HLC, "c": "a" * 8})


def test_one_unreadable_entry_does_not_cost_the_map() -> None:
    """What an older server let through is left out; everything else on the map shows."""
    clock = {"f": {}, "clocks": {}, "alive": HLC + ":aaaaaaaa", "dead": ""}
    store = Store(":memory:")
    replica = LocalReplica(store)
    replica.link("m_1", "server")
    replica.apply_snapshot([
        {"e": "system", "k": 31000001, **clock, "f": {"added_at": None, "scanned_at": "soon", "notes": "farm"}},
        {"e": "alias", "k": 31000002, **clock}, {"e": "ship", "k": [31000001, "AAA-111"], **clock},
        {"e": "signature", "k": [31000001, "ABC-123\n"], **clock}, {"e": "system", "k": 31000003, **clock}], 5)
    assert {system.id for system in store.systems()} == {31000001, 31000003}
    assert store.system(31000001).notes == "farm" and store.system(31000001).scanned_at is None
    replica.apply_ops([{**BAD_OPS[1], "hlc": HLC, "c": "b" * 8},
                       {"e": "system", "k": 31000003, "f": {"notes": "later"}, "hlc": "0193a1b2c3d5-0000", "c": "b" * 8}], 6)
    assert store.system(31000003).notes == "later" and replica.last_seq == 6
    store.close()


def test_one_unreadable_queued_edit_does_not_cost_the_map() -> None:
    """An older app queued it: the map still loads, with the edit that waits after it."""
    store = Store(":memory:")
    replica = LocalReplica(store)
    replica.link("m_1", "server")
    queued = [{**BAD_OPS[1], "hlc": HLC, "c": "a" * 8},
              {"e": "system", "k": 31000003, "f": {"notes": "mine"}, "hlc": "0193a1b2c3d5-0000", "c": "a" * 8}]
    replica.database.execute("INSERT INTO sync_outbox (batch_id, payload, created_at) VALUES ('b1', ?, ?)",
                             (json.dumps(queued), "2026-12-27T12:00:00+00:00"))
    clock = {"f": {}, "clocks": {}, "alive": HLC + ":aaaaaaaa", "dead": ""}
    replica.apply_snapshot([{"e": "system", "k": key, **clock} for key in (31000001, 31000003)], 5)
    assert store.system(31000003).notes == "mine" and store.system(31000001).scanned_at is None
    assert replica.last_seq == 5
    store.close()


def test_an_unreadable_time_does_not_stop_the_servers_cleanup() -> None:
    """One map's bad time counts as old there and leaves the other maps alone."""
    from datetime import datetime, timezone

    from homebound_server.prune import _older
    limit = datetime(2026, 12, 27, tzinfo=timezone.utc)
    assert _older("soon", limit) and _older("2026-01-01T00:00:00", limit) and not _older("2026-12-28T00:00:00", limit)


def test_a_backup_that_unpacks_to_too_much_is_refused(tmp_path, monkeypatch) -> None:
    """A small zip can hold gigabytes."""
    path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(backup.MANIFEST, b'{"maps": {}}' + b" " * 5_000_000)
    assert path.stat().st_size < 10_000
    with pytest.raises(backup.BackupError, match="too large"):
        backup.read_manifest(path)
    path.write_bytes(path.read_bytes().replace((5_000_012).to_bytes(4, "little"), (10).to_bytes(4, "little")))   # it lies
    with pytest.raises(backup.BackupError):
        backup.read_manifest(path)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_BZIP2) as archive:
        archive.writestr(backup.MANIFEST, b'{"maps": {}}')
    with pytest.raises(backup.BackupError, match="doesn't use"):
        backup.read_manifest(path)


def test_a_check_does_not_unpack_what_homebound_never_packs(tmp_path) -> None:
    """The Backups page tests every file in a backup; other compressions unpack without a limit."""
    path = tmp_path / "2026-12-27_0000_manual.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(backup.MANIFEST, b'{"maps": {}}')
        archive.writestr("maps/x.db", b"x", compress_type=zipfile.ZIP_BZIP2)
    [listed] = backup.list_backups(tmp_path, check=True)
    assert not listed.readable and "doesn't use" in listed.damaged


def test_a_silent_connection_does_not_hold_up_the_sign_in() -> None:
    """Another program on this computer connects and says nothing: the browser still gets in, and closing works."""
    listener = LoopbackLogin(lambda code: None)
    with socket.create_connection(("127.0.0.1", listener.port)):
        time.sleep(0.05)
        assert httpx.get(f"http://127.0.0.1:{listener.port}/cb?state=wrong", timeout=2).status_code == 400
        started = time.monotonic()
        listener.stop()
        assert time.monotonic() - started < 2


def test_the_sign_in_page_has_the_security_headers() -> None:
    """Also when it refuses."""
    listener = LoopbackLogin(lambda code: None)
    try:
        answer = httpx.get(f"http://127.0.0.1:{listener.port}/cb?state=wrong")
        assert answer.status_code == 400 and answer.headers["content-type"].startswith("text/plain")
        assert "frame-ancestors 'none'" in answer.headers["content-security-policy"]
    finally:
        listener.stop()
