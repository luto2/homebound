"""Cloud sync in the app: SyncManager with the in-process server, and the Cloud menu (offscreen)."""
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLineEdit

from conftest import HOME, pick_system
from homebound.sync.api import ApiError
from homebound.sync.protocol import PROTOCOL, proof_state
from homebound.sync.token import TokenStore
from homebound.ui import cloud as cloud_module
from homebound.ui.cloud import CloudMenu, InviteDialog, SignInDialog, isk
from homebound.ui.sync_manager import SyncManager
from server_helpers import Harness
from ui_helpers import make_state

C5 = pick_system("C5", exclude=(HOME.id,)).id


class FakeWorker:
    """The socket thread, but over the in-process server's TestClient."""

    harness: Harness = None

    def __init__(self, server, hello, on_message, on_state) -> None:
        self.hello, self.on_message, self.on_state = hello, on_message, on_state
        self.socket = None

    def start(self) -> None:
        self.context = self.harness.client.websocket_connect("/ws")
        self.socket = self.context.__enter__()
        self.socket.send_json(self.hello())
        self.on_state("connected")

        def read() -> None:
            try:
                while True:
                    self.on_message(self.socket.receive_json())
            except Exception:   # noqa: BLE001
                pass
        threading.Thread(target=read, daemon=True).start()

    def send(self, message) -> bool:
        if self.socket is None:
            return False
        self.socket.send_json(message)
        return True

    def stop(self) -> None:
        socket, self.socket = self.socket, None
        if socket is not None:
            socket.close()
            self.context.__exit__(None, None, None)

    def reconnect_now(self) -> None:
        pass


def spin(condition, seconds: float = 5.0) -> bool:
    """Process Qt events until ``condition()`` is true."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def sign_in(harness: Harness, sync: SyncManager, char_id: int, name: str, verifier: str = "secret") -> None:
    """Run the browser half of the login against the harness, then finish it in the app with a secret behind the state."""
    app_state = proof_state("secret")
    url = urlparse(sync.begin_login(5000, app_state))
    to_eve = harness.client.get(url.path + "?" + url.query, follow_redirects=False)
    state = parse_qs(urlparse(to_eve.headers["location"]).query)["state"][0]
    back = harness.client.get("/dev/sso", params={"state": state, "char_id": char_id, "name": name},
                              follow_redirects=False)
    to_app = harness.client.get(back.headers["location"], follow_redirects=False)
    code = parse_qs(urlparse(to_app.headers["location"]).query)["code"][0]
    sync.finish_login(code, app_state, verifier)


def make_sync(state, harness: Harness, tmp_path, name: str) -> SyncManager:
    """A SyncManager talking to the harness."""
    FakeWorker.harness = harness
    sync = SyncManager(state, TokenStore(tmp_path / f"tokens-{name}", use_keyring=False), worker_class=FakeWorker)
    sync.api.http = harness.client
    return sync


@pytest.fixture
def cloud(monkeypatch, tmp_path, qt_application):
    """Kira's app made its map a cloud map; Bob's app joined with an invite."""
    harness = Harness()
    kira_state = make_state(monkeypatch, tmp_path)
    kira = make_sync(kira_state, harness, tmp_path, "kira")
    statuses = []
    kira_state.status.connect(lambda source, level, text: statuses.append(text) if source == "sync" else None)
    sign_in(harness, kira, 91000001, "Kira")
    harness.credit(kira.api.token, 1e9)
    kira_state.store.add_system(C5, parent_id=HOME.id, hole_index=1)
    kira_state.store.add_connection(HOME.id, C5)
    result = kira.make_cloud_map()
    assert result["billing"] == "paid"
    assert spin(lambda: kira.active_info() is not None and kira.active_info().joined)
    code = kira.api.invite(kira.active_map_id, "editor")["code"]
    (tmp_path / "bob").mkdir()
    bob_state = make_state(monkeypatch, tmp_path / "bob")     # Bob's own data folder (Kira's map stays open)
    bob = make_sync(bob_state, harness, tmp_path, "bob")
    sign_in(harness, bob, 91000002, "Bob")
    yield harness, kira, bob, code, statuses
    kira.stop()
    bob.stop()
    kira_state.store.close()
    bob_state.store.close()


def test_a_sign_in_needs_the_secret_of_the_app_that_began_it(monkeypatch, tmp_path, qt_application) -> None:
    """All the way through the app and the server; ``cloud`` shows the same with the right one."""
    harness = Harness()
    state = make_state(monkeypatch, tmp_path)
    sync = make_sync(state, harness, tmp_path, "kira")
    for wrong in ("", "guess"):
        with pytest.raises(ApiError) as refused:
            sign_in(harness, sync, 91000001, "Kira", verifier=wrong)
        assert refused.value.code == "unauthorized" and sync.api.token is None
    sync.stop()
    state.store.close()


def test_making_a_cloud_map_goes_live(cloud) -> None:
    """The map is linked, marked in the settings and the status line says live."""
    harness, kira, bob, code, statuses = cloud
    assert kira.state.settings.maps[kira.state.settings.active_map]["cloud"] == kira.active_map_id
    assert kira.state.store.layout_local
    assert any(text.startswith("Cloud: live") for text in statuses)


def test_joining_adds_a_map_that_fills_in_the_background(cloud) -> None:
    """Bob's join makes a new map entry; its file fills although it isn't the open map."""
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    assert bob.state.settings.maps[name]["cloud"] == kira.active_map_id
    from homebound.mapdb.store import Store
    assert spin(lambda: Store(bob.state.settings.map_path(name)).has_system(C5))
    assert bob.state.switch_map(name)
    assert bob.state.store.has_system(C5) and bob.state.store.layout_local
    # Bob's edit on the open map reaches Kira's open map
    bob.state.store.update_system(C5, notes="from bob")
    assert spin(lambda: kira.state.store.system(C5).notes == "from bob")


def test_names_and_remembered_names_reach_the_other_app(cloud) -> None:
    """The uploaded map carries its stored names; a later alias and rename follow (the current protocol on both)."""
    harness, kira, bob, code, statuses = cloud
    label = kira.state.store.system(C5).label
    assert label and kira.engine.server_protocol == PROTOCOL
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.state.store.has_system(C5))
    assert bob.state.store.system(C5).label == label
    kira.state.store.set_alias(C5, "Staging")
    kira.state.store.update_system(C5, label="Farm")
    assert spin(lambda: bob.state.store.alias(C5) == "Staging" and bob.state.store.system(C5).label == "Farm")


def test_remote_home_change_updates_the_settings(cloud) -> None:
    """The owner moves home: the other member's settings follow."""
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.state.store.has_system(C5))
    kira.state.settings.home_system = pick_system("C5", exclude=(HOME.id, C5)).name
    kira.state.apply_settings()
    assert spin(lambda: bob.state.settings.home_system == kira.state.settings.home_system)


def test_presence_is_shown_on_the_other_side(cloud) -> None:
    """Kira shares her character; Bob sees it in the system on his map."""
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.active_info() is not None and bob.active_info().joined)
    kira.state.store.set_character(91000001, "Kira", C5, "2026-11-08T00:00:00+00:00")
    kira.state.character_rows = lambda: [(91000001, "Kira", C5, "online", 1)]
    kira.set_sharing(kira.active_map_id, 91000001, True)
    assert spin(lambda: any(name == "Kira" for _, name, _ in bob.state.characters_in(C5)))
    kira.set_sharing(kira.active_map_id, 91000001, False)
    assert spin(lambda: not bob.state.characters_in(C5))


def test_location_is_shared_only_while_the_client_is_open(cloud) -> None:
    """A closed client ends sharing at once when windows can be listed; without a list a fresh log is enough.

    Whether the client window is open (the presence state) is sent by default; the user can turn it off.
    """
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.active_info() is not None and bob.active_info().joined)
    rows = {"presence": "recent"}
    kira.state.character_rows = lambda: [(91000001, "Kira", C5, rows["presence"], 1)]
    kira.state.open_characters = None                          # no window list here: the log decides
    kira.set_sharing(kira.active_map_id, 91000001, True)
    assert spin(lambda: 91000001 in bob.engine.info(bob.active_map_id).presence)
    entry = bob.engine.info(bob.active_map_id).presence[91000001]
    assert entry.get("state") == "recent"                      # the state is shared by default
    kira.state.open_characters = set()                         # windows are listed and no client is open
    kira.update_presence()
    assert spin(lambda: 91000001 not in bob.engine.info(bob.active_map_id).presence)
    assert kira.state.settings.sync_presence_state is True
    kira.set_share_state(False)
    rows["presence"] = "online"
    kira.state.open_characters = {"Kira"}
    kira.update_presence()
    assert spin(lambda: 91000001 in bob.engine.info(bob.active_map_id).presence
                and bob.engine.info(bob.active_map_id).presence[91000001].get("state") is None)
    assert kira.state.settings.sync_presence_state is False
    kira.set_share_state(True)
    assert spin(lambda: bob.engine.info(bob.active_map_id).presence.get(91000001, {}).get("state") == "online")
    assert kira.state.settings.sync_presence_state is True


def test_leaving_keeps_a_local_map(cloud) -> None:
    """Leaving unlinks the copy; it keeps its systems and isn't a cloud map any more."""
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.state.store.has_system(C5))
    notices = []
    bob.notice.connect(lambda level, text: notices.append(text))
    bob.leave(bob.active_map_id)
    assert "cloud" not in bob.state.settings.maps[name] and bob.state.store.has_system(C5)
    assert not bob.state.store.layout_local and "local map now" in notices[0]


def test_signing_out_stops_syncing(cloud) -> None:
    """After sign-out the token is gone and the status says so; local edits keep working."""
    harness, kira, bob, code, statuses = cloud
    kira.sign_out()
    assert not kira.signed_in and kira.status_text() == ("warn", "Cloud: signed out")
    kira.state.store.update_system(C5, notes="offline edit")
    assert kira.replica.outbox()        # waits for the next sign-in


def test_cloud_menu_offers_what_fits(cloud) -> None:
    """Signed out: sign in; on a cloud map: invite, members, layout, location sharing."""
    harness, kira, bob, code, statuses = cloud
    from PySide6.QtWidgets import QMainWindow
    window = QMainWindow()
    menu = CloudMenu(window, kira, lambda kind, text: None)
    texts = [action.text() for action in menu.fill().actions()]
    assert "Invite …" in texts and "Members …" in texts and "Reset to shared layout" in texts and "Kira" in texts
    share_state = next(action for action in menu.fill().actions() if action.text() == "Also share whether the game is open")
    assert share_state.isCheckable() and share_state.isChecked()          # on by default
    share_state.trigger()
    assert kira.state.settings.sync_presence_state is False
    menu_b = CloudMenu(window, bob, lambda kind, text: None)
    assert "Make cloud map …" in [action.text() for action in menu_b.fill().actions()]
    bob.sign_out()
    assert "Sign in with EVE Online …" in [action.text() for action in menu_b.fill().actions()]
    dialog = InviteDialog(window, kira, kira.active_map_id, "owner")
    dialog._make()
    assert dialog.code.text().startswith("INV-")


def test_members_dialog_edits_the_access_list(cloud) -> None:
    """The owner adds a character by name, sees it listed, and the invite stops working for others."""
    harness, kira, bob, code, statuses = cloud
    from PySide6.QtWidgets import QLabel, QMainWindow
    from homebound.ui.cloud import MembersDialog
    harness.eve.known_names[91000009] = "Trusted Pilot"
    window = QMainWindow()
    dialog = MembersDialog(window, kira, kira.active_map_id)
    texts = lambda: [label.text() for label in dialog.extra.findChildren(QLabel)]
    assert any(text.startswith("Anyone with an invite code") for text in texts())
    dialog.access_kind.setCurrentIndex(dialog.access_kind.findData("char"))
    dialog.access_name.setText("Trusted Pilot")
    dialog._add_access()
    assert spin(lambda: "Character: Trusted Pilot" in texts())
    with pytest.raises(ApiError) as refused:          # Bob isn't listed: the code he was sent is useless
        bob.api.accept(code)
    assert refused.value.code == "forbidden"
    dialog._remove_access({"kind": "char", "id": 91000009})
    assert spin(lambda: any(text.startswith("Anyone with an invite code") for text in texts()))
    assert bob.api.accept(code)["role"] == "editor"


def test_account_dialog_marks_a_character_that_must_log_in(cloud, monkeypatch) -> None:
    """Only the character the server flagged says so."""
    from PySide6.QtWidgets import QLabel
    from homebound.ui.cloud import AccountDialog
    _, kira, *_ = cloud
    account = kira.api.account() | {"characters": [{"char_id": 91000001, "name": "Kira", "needs_login": False},
                                                   {"char_id": 91000003, "name": "Alt", "needs_login": True}]}
    monkeypatch.setattr(kira.api, "account", lambda: account)
    dialog = AccountDialog(None, kira)
    texts = [label.text() for label in dialog.content.findChildren(QLabel)]
    assert "Kira" in texts and "Alt · log in with it again" in texts
    dialog.close()
    dialog.deleteLater()


def test_cloud_dialogs_show_names_from_the_server_as_text(cloud, monkeypatch) -> None:
    """Member, access list, character and device names and the server's errors never become HTML."""
    from PySide6.QtWidgets import QLabel
    from homebound.ui.cloud import AccountDialog, MembersDialog, show_error
    _, kira, *_ = cloud
    image = "<img src=x>"
    map_id = kira.active_map_id
    details = kira.api.map(map_id)
    details["members"][0]["names"] = [image]
    details["access"] = [{"kind": "char", "id": 1, "name": image}]
    account = kira.api.account() | {"characters": [{"char_id": 91000001, "name": image}]}
    devices = {"current": "a", "sessions": [{"id": "b", "device": image, "last_used_at": "2026-12-01T00:00:00Z"}]}
    monkeypatch.setattr(kira.api, "map", lambda _map_id: details)
    monkeypatch.setattr(kira.api, "account", lambda: account)
    monkeypatch.setattr(kira.api, "sessions", lambda: devices)
    for dialog, count in ((MembersDialog(None, kira, map_id), 2), (AccountDialog(None, kira), 2)):
        show_error(dialog.error, ApiError("invalid", image, 400))
        shown = [label for label in dialog.findChildren(QLabel) if image in label.text()]
        assert len(shown) == count + 1                              # the names, and the error line
        assert all(label.textFormat() == Qt.TextFormat.PlainText for label in shown)
        dialog.close()
        dialog.deleteLater()


def test_isk_formatting() -> None:
    """ISK reads like in EVE."""
    assert (isk(125e6), isk(1.5e9), isk(2e9), isk(12345)) == ("125M ISK", "1.50B ISK", "2B ISK", "12,345 ISK")


def test_each_process_signs_with_its_own_connection_id(monkeypatch, tmp_path, qt_application) -> None:
    """Two SyncManagers on one install (two instances with --allow-second-instance) get different IDs in the hello and
    on their ops; the install's own sync_client_id stays in the settings."""
    harness = Harness()
    state = make_state(monkeypatch, tmp_path)
    first = make_sync(state, harness, tmp_path, "one")
    second = make_sync(state, harness, tmp_path, "two")
    assert first.engine.client_id != second.engine.client_id
    assert first.engine.hello("token")["client_id"] == first.connection_id
    assert first.connection_id != state.settings.sync_client_id
    assert state.settings.sync_client_id


def test_only_the_owner_and_managers_change_a_cloud_maps_scheme(cloud) -> None:
    """An editor's scheme controls are off with a reason; promoted to manager, they come back."""
    from homebound.ui.settings_dialog import SettingsDialog
    from homebound.ui.sync_manager import SCHEME_LOCKED
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.active_info() is not None and bob.active_info().role == "editor")
    assert kira.scheme_lock() == "" and bob.scheme_lock() == SCHEME_LOCKED
    assert bob.state.scheme_lock() == SCHEME_LOCKED          # what the toolbar and the settings dialog ask
    dialog = SettingsDialog(None, bob.state)
    assert all(not card.isEnabled() and card.toolTip() == SCHEME_LOCKED for card in dialog.scheme_cards.values())
    assert all(card.isEnabled() for card in SettingsDialog(None, kira.state).scheme_cards.values())
    bob_id = harness.api("GET", "/api/account", bob.api.token).json()["account_id"]
    harness.api("PATCH", f"/api/maps/{bob.active_map_id}/members/{bob_id}", kira.api.token, json={"role": "manager"})
    assert spin(lambda: bob.scheme_lock() == "")
    local = next(entry for entry in bob.state.settings.maps if entry != name)
    bob.state.switch_map(local)
    assert bob.active_info() is None and bob.scheme_lock() == ""      # a local map is never locked


def test_an_editors_scheme_change_is_refused_and_put_back(cloud) -> None:
    """Should an editor's install send a scheme change anyway, the server refuses it and the map keeps its scheme."""
    harness, kira, bob, code, statuses = cloud
    name = bob.join_with_code(code)
    bob.state.switch_map(name)
    assert spin(lambda: bob.active_info() is not None and bob.active_info().joined)
    notices = []
    bob.notice.connect(lambda level, text: notices.append(text))
    bob.state.store.set_map_setting("naming_scheme", "a2a")
    assert spin(lambda: bool(notices) and bob.state.store.map_setting("naming_scheme") == "numeric")
    assert "role doesn't allow" in notices[0] and kira.state.store.map_setting("naming_scheme") == "numeric"


def test_a_system_behind_a_renumbered_sig_follows_its_number(cloud) -> None:
    """The server gave our sig another number: the system we mapped through it moves to that hole, and we are told."""
    from homebound.mapdb.store import Signature
    harness, kira, bob, code, statuses = cloud
    store = kira.state.store
    c3 = pick_system("C3").id
    with store.batch():
        store.upsert_signature(Signature(C5, "AAA-100", "wormhole", hole_index=1))
        store.add_system(c3, parent_id=C5, hole_index=1, label="11")
        store.add_connection(C5, c3)
        store.set_connection_signature(store.connection(C5, c3).id, C5, "AAA-100")
        store.add_system(pick_system("C2").id, parent_id=c3, hole_index=1, label="111")
    notices = []
    kira.notice.connect(lambda level, text: notices.append(text))
    store.update_signature(C5, "AAA-100", hole_index=2)          # what the ack brought (a remote write in the app)
    assert kira._renumbered(kira.active_map_id, [(C5, "AAA-100", 1, 2)]) == 1
    assert (store.system(c3).hole_index, store.system(c3).label) == (2, "12")
    assert store.system(pick_system("C2").id).label == "111"     # its children keep their names
    assert "AAA-100 is hole 2 now (1-2)" in notices[0]
    assert kira._renumbered("someone-else", [(C5, "BBB-200", 1, 3)]) == 0   # another map: only the warning
    assert "BBB-200 is hole 3 now:" in notices[1]



def test_new_cloud_maps_have_nothing_to_backfill(cloud) -> None:
    """An uploaded map and a fresh copy from an invite are marked done; a switch to a map with a pending backfill sends it."""
    from homebound.mapdb.store import NAMES_BACKFILL_KEY, Store
    harness, kira, bob, code, statuses = cloud
    assert kira.state.store.get_value(NAMES_BACKFILL_KEY) == "done"
    name = bob.join_with_code(code)
    store = Store(bob.state.settings.map_path(name))
    assert store.get_value(NAMES_BACKFILL_KEY) == "done"
    store.close()
    bob.state.switch_map(name)
    assert spin(lambda: bob.active_info() is not None and bob.active_info().joined and bob.state.store.has_system(C5))
    with bob.state.store.batch(origin="remote"):
        bob.state.store.update_system(HOME.id, label="Mine")
    bob.state.store.put_value(NAMES_BACKFILL_KEY, "pending")
    local = next(entry for entry in bob.state.settings.maps if entry != name)
    bob.state.switch_map(local)
    bob.state.switch_map(name)                               # the app upgraded the file on the way in
    assert spin(lambda: kira.state.store.system(HOME.id).label == "Mine")


def test_the_sign_in_dialog_keeps_its_proof_and_opens_only_its_own_page(qt_application, monkeypatch) -> None:
    """The browser is started with an address of this computer; the link to copy shows a code instead."""
    class Sync:
        """Records what the dialog asks for."""

        finished: list = []

        def begin_login(self, port, state, link=None) -> str:
            return f"https://sync.example/login?port={port}&state={state}"

        def finish_login(self, *arguments) -> None:
            self.finished.append(arguments)

    opened: list[str] = []
    monkeypatch.setattr(cloud_module.webbrowser, "open", opened.append)
    dialog = SignInDialog(None, Sync())
    try:
        assert opened == [f"http://127.0.0.1:{dialog.listener.port}/start"]
        assert dialog.listener.target == f"https://sync.example/login?port={dialog.listener.port}&state={dialog.listener.state}"
        links = [field.text() for field in dialog.findChildren(QLineEdit) if field.isReadOnly()]
        assert links == [f"https://sync.example/login?port=None&state={dialog.listener.state}"]
        dialog.bridge.taken.emit()
        assert "opened twice" in dialog.error.text()
        dialog.code_field.setText(" the-code ")
        dialog._finish(dialog.code_field.text().strip())
        assert Sync.finished == [("the-code", dialog.listener.state, dialog.listener.verifier)]
        assert dialog.result() == SignInDialog.DialogCode.Accepted
    finally:
        dialog.done(0)
        dialog.deleteLater()
