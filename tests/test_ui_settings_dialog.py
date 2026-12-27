"""Tests for the settings dialog: every page and saving."""
import json
import sys
import zipfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

import homebound.backup as backup_module
import homebound.settings as settings_module
import homebound.ui.settings_dialog as dialog_module
from conftest import HOME, UNIVERSE, pick_system
from homebound.mapdb.store import Store
from homebound.ui.dialogs import RestoreBackupDialog
from homebound.ui.settings_dialog import PAGES, SettingsDialog
from homebound.ui.state import AppState
from ui_helpers import make_state, write_garbage

LOG_NAME = "Local_20261028_165148_{}.txt"


@pytest.fixture
def state(monkeypatch, tmp_path, qt_application) -> AppState:
    """An AppState on a temporary folder."""
    return make_state(monkeypatch, tmp_path)


@pytest.fixture
def kwin(monkeypatch) -> dict[str, object]:
    """Scripted KWin functions; ``kwin["status"]`` and ``kwin["result"]`` can be changed, ``kwin["calls"]`` records."""
    control = {"status": "missing", "result": (True, ""), "calls": []}

    def record(name: str) -> Callable[[], tuple[bool, str]]:
        """Return a fake KWin function that records its name and returns the scripted result."""
        def call() -> tuple[bool, str]:
            """Record the call and return the scripted result."""
            control["calls"].append(name)
            return control["result"]
        return call

    if dialog_module.kwin is None:  # Windows: no KWin page
        return control
    monkeypatch.setattr(dialog_module.kwin, "kwin_available", lambda: True)
    monkeypatch.setattr(dialog_module.kwin, "kwin_script_status", lambda: control["status"])
    for name in ("install_kwin_script", "enable_kwin_script", "remove_kwin_script"):
        monkeypatch.setattr(dialog_module.kwin, name, record(name))
    return control


@pytest.fixture
def dialog(state, kwin) -> SettingsDialog:
    """A settings dialog on the first page."""
    return SettingsDialog(None, state)


def test_constructor_validation(state, kwin) -> None:
    """A non-AppState state or a non-integer page raises TypeError; a page outside PAGES raises ValueError."""
    with pytest.raises(TypeError):
        SettingsDialog(None, object())
    with pytest.raises(TypeError):
        SettingsDialog(None, state, "1")
    with pytest.raises(ValueError):
        SettingsDialog(None, state, len(PAGES))
    with pytest.raises(ValueError):
        SettingsDialog(None, state, -1)


@pytest.mark.parametrize("page", range(len(PAGES)))
def test_opens_on_page(state, kwin, page) -> None:
    """The dialog opens on the page index it is given."""
    assert SettingsDialog(None, state, page).stack.currentIndex() == page


def test_nav_switches_page(dialog) -> None:
    """Selecting a row in the navigation list shows that page."""
    dialog.nav.setCurrentRow(3)
    assert dialog.stack.currentIndex() == 3


def test_footer_shows_version(dialog) -> None:
    """The footer names the version from pyproject.toml."""
    from homebound import app_version
    assert dialog.version_label.text() == f"Homebound {app_version()}" != "Homebound unknown"


def test_app_version_without_metadata(monkeypatch) -> None:
    """Without package metadata the version is "unknown" instead of an error."""
    import homebound
    from importlib.metadata import PackageNotFoundError

    def missing(name: str) -> str:
        """Fail like an uninstalled package."""
        raise PackageNotFoundError(name)

    monkeypatch.setattr("importlib.metadata.version", missing)
    assert homebound.app_version() == "unknown"


def test_cancel_leaves_settings(dialog, state) -> None:
    """Cancel after editing a field leaves the saved home system unchanged."""
    dialog.home.setText("")
    dialog.cancel_button.click()
    assert state.settings.home_system == HOME.name


# ---------------------------------------------------------------- log folder
def test_log_folder_missing(dialog, tmp_path) -> None:
    """A folder that does not exist is marked invalid with a "Folder not found" hint."""
    dialog.log_directory.setText(str(tmp_path / "nope"))
    assert dialog.validate_log_directory() == "invalid"
    assert dialog.log_help.text().startswith("✕ Folder not found")
    assert dialog.log_directory.property("state") == "invalid"


def test_log_folder_empty(dialog, tmp_path) -> None:
    """A folder without Local_*.txt logs counts as empty and shows a warning."""
    (tmp_path / "logs" / "Local_garbage.txt").write_text("x")
    dialog.log_directory.setText(str(tmp_path / "logs"))
    assert dialog.validate_log_directory() == "empty"
    assert "no Local_*.txt" in dialog.log_help.text()
    assert dialog.log_help.property("role") == "help-warn"


def test_overlay_mode_list_matches_settings() -> None:
    """The overlay modes the settings file accepts are the ones the settings dialog offers."""
    from homebound import settings as settings_module
    from homebound.ui import settings_dialog
    assert settings_module.OVERLAY_MODES == tuple(key for key, *_ in settings_dialog.OVERLAY_MODES)


def test_log_folder_skips_a_bad_name(dialog, tmp_path) -> None:
    """A log whose name has digits that are no date is not counted, and does not break the check."""
    folder = tmp_path / "logs"
    (folder / "Local_20261028_165148_111.txt").write_text("x")
    (folder / "Local_20261399_000000_222.txt").write_text("x")
    dialog.log_directory.setText(str(folder))
    assert dialog.validate_log_directory() == "valid"
    assert dialog.log_help.text() == "✓ 1 Local logs from 1 characters"


def test_log_folder_with_logs(dialog, tmp_path) -> None:
    """A folder of Local logs is valid; the hint counts the logs and the distinct characters."""
    folder = tmp_path / "logs"
    for character in (111, 111, 222):
        (folder / f"Local_20261028_16{character % 100:02d}00_{character}.txt").write_text("x")
    (folder / "Local_20261029_000000_111.txt").write_text("x")
    dialog.log_directory.setText(str(folder))
    assert dialog.validate_log_directory() == "valid"
    assert dialog.log_help.text() == "✓ 3 Local logs from 2 characters"
    assert dialog.log_help.property("role") == "help-ok"
    assert dialog.log_directory.property("state") == "valid"


def test_log_timer_validates_after_typing(dialog, tmp_path) -> None:
    """Typing a path starts the debounce timer; when it fires, the folder is checked and the error shows."""
    dialog.log_directory.setText(str(tmp_path / "nope"))
    assert dialog.log_timer.isActive()
    dialog.log_timer.timeout.emit()
    assert dialog.log_help.property("role") == "help-err"


def test_log_folder_unset(dialog) -> None:
    """An empty field is "unset" (not the working directory), shown as a neutral hint."""
    dialog.log_directory.setText("   ")
    assert dialog.validate_log_directory() == "unset"
    assert dialog.log_help.property("role") == "help" and "No folder set" in dialog.log_help.text()
    assert dialog.log_directory.property("state") == ""


def test_save_blocked_by_missing_log_folder(dialog, state, tmp_path) -> None:
    """A folder that doesn't exist keeps the dialog open on the log page with the reason, and saves nothing."""
    before = state.settings.log_directory
    settings_file = tmp_path / "settings.json"
    file_before = settings_file.read_bytes() if settings_file.exists() else None
    dialog.nav.setCurrentRow(PAGES.index("Overlay"))
    dialog.log_directory.setText(str(tmp_path / "nope"))
    dialog.home.setText("")
    assert dialog.save() is False
    assert dialog.result() != dialog.DialogCode.Accepted
    assert dialog.stack.currentIndex() == PAGES.index("Log folder")
    assert dialog.log_help.property("role") == "help-err" and "can't be saved" in dialog.log_help.text()
    assert state.settings.log_directory == before and state.settings.home_system == HOME.name
    assert (settings_file.read_bytes() if settings_file.exists() else None) == file_before


def test_save_allows_empty_log_folder(dialog, state) -> None:
    """An empty log folder field saves (first start without EVE installed yet)."""
    dialog.log_directory.setText("")
    assert dialog.save() is True
    assert dialog.result() == dialog.DialogCode.Accepted and state.settings.log_directory == ""


def test_browse_sets_folder(dialog, monkeypatch, tmp_path) -> None:
    """Picking a folder in the file dialog puts it into the log folder field and returns it."""
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path))
    assert dialog.browse_log_directory() == str(tmp_path)
    assert dialog.log_directory.text() == str(tmp_path)


def test_browse_cancelled_keeps_folder(dialog, monkeypatch) -> None:
    """Cancelling the file dialog returns "" and keeps the folder that was in the field."""
    before = dialog.log_directory.text()
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: "")
    assert dialog.browse_log_directory() == ""
    assert dialog.log_directory.text() == before


def test_browse_starts_in_home_when_field_empty(dialog, monkeypatch) -> None:
    """With an empty field the file dialog still gets a start folder (the user's home)."""
    seen = []
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: seen.append(arguments) or "")
    dialog.log_directory.setText("")
    dialog.browse_log_directory()
    assert seen[0][2]


def test_autodetect_found(dialog, monkeypatch, tmp_path) -> None:
    """Autodetect fills in the first Chatlogs folder it finds and returns True."""
    monkeypatch.setattr(dialog_module, "detect_log_directories", lambda: [tmp_path])
    assert dialog.autodetect_log_directory() is True
    assert dialog.log_directory.text() == str(tmp_path)


def test_autodetect_nothing_found(dialog, monkeypatch) -> None:
    """Autodetect without a Chatlogs folder returns False and shows an error hint."""
    monkeypatch.setattr(dialog_module, "detect_log_directories", lambda: [])
    assert dialog.autodetect_log_directory() is False
    assert dialog.log_help.text().startswith("✕ No Chatlogs folder")
    assert dialog.log_help.property("role") == "help-err"


def test_buttons_trigger_browse_and_autodetect(dialog, monkeypatch, tmp_path) -> None:
    """The Browse and Autodetect buttons run their actions."""
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path))
    dialog.browse_button.click()
    assert dialog.log_directory.text() == str(tmp_path)
    monkeypatch.setattr(dialog_module, "detect_log_directories", lambda: [])
    dialog.autodetect_button.click()
    assert "No Chatlogs" in dialog.log_help.text()


# ---------------------------------------------------------------- home system
def test_home_known(dialog) -> None:
    """A known home system is accepted; the hint shows its name and class."""
    dialog.home.setText(HOME.name)
    assert dialog.validate_home() is True
    text = dialog.home_help.text()
    assert text.startswith(f"✓ {HOME.name} · {HOME.system_class}")
    assert dialog.home_help.property("role") == "help-ok"


def test_home_unknown(dialog) -> None:
    """A name the universe doesn't know is rejected with "Unknown system"."""
    dialog.home.setText("Nowhereville")
    assert dialog.validate_home() is False
    assert dialog.home_help.text() == "✕ Unknown system"
    assert dialog.home_help.property("role") == "help-err"


def test_home_empty(dialog) -> None:
    """An empty home field is not valid and shows the neutral "No home set" hint."""
    dialog.home.setText("")
    assert dialog.validate_home() is False
    assert dialog.home_help.text().startswith("No home set")
    assert dialog.home_help.property("role") == "help"


def test_home_system_without_statics(dialog) -> None:
    """A home system without statics says "no statics" at the end of its hint."""
    system = next(candidate for candidate in UNIVERSE.all_systems() if not UNIVERSE.static_types(candidate.id))
    dialog.home.setText(system.name)
    dialog.validate_home()
    assert dialog.home_help.text().endswith("no statics")


def test_home_completer(dialog) -> None:
    """The home field completes system names case-insensitively from a lowercase prefix."""
    completer = dialog.home.completer()
    assert completer.caseSensitivity() == Qt.CaseSensitivity.CaseInsensitive
    completer.setCompletionPrefix(HOME.name[:6].lower())
    assert completer.completionCount() >= 1
    assert HOME.name in [completer.completionModel().index(row, 0).data() for row in range(completer.completionCount())]


# ---------------------------------------------------------------- naming scheme
def test_scheme_cards_and_previews(dialog) -> None:
    """There is one card per naming scheme with its "Home → …" preview, and numeric is checked by default."""
    from homebound.mapping.naming import SCHEMES
    assert set(dialog.scheme_cards) == set(SCHEMES)
    for key, card in dialog.scheme_cards.items():
        assert card.preview_label.text() == SettingsDialog.scheme_preview(key)
        assert card.preview_label.text().startswith("Home → ")
    assert dialog.scheme_cards["numeric"].radio.isChecked()


def test_scheme_preview_validation() -> None:
    """scheme_preview raises TypeError for a non-string key and ValueError for a blank one."""
    with pytest.raises(TypeError):
        SettingsDialog.scheme_preview(3)
    with pytest.raises(ValueError):
        SettingsDialog.scheme_preview(" ")


def test_scheme_preview_differs_between_schemes() -> None:
    """Every naming scheme has its own preview text."""
    previews = {SettingsDialog.scheme_preview(key) for key in dialog_module.SCHEMES}
    assert len(previews) == len(dialog_module.SCHEMES)


def test_card_click_selects_and_marks(dialog) -> None:
    """Clicking a scheme card checks its radio and moves the selected mark away from numeric."""
    key = next(key for key in dialog.scheme_cards if key != "numeric")
    card = dialog.scheme_cards[key]
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    assert card.radio.isChecked()
    assert card.property("selected") == "true"
    assert dialog.scheme_cards["numeric"].property("selected") == "false"


def test_saved_unknown_scheme_falls_back_to_numeric(monkeypatch, tmp_path, kwin, qt_application) -> None:
    """A saved scheme that no longer exists opens with the numeric card checked."""
    state = make_state(monkeypatch, tmp_path, naming_scheme="gone")
    assert SettingsDialog(None, state).scheme_cards["numeric"].radio.isChecked()


# ---------------------------------------------------------------- signatures
def test_rescan_due_spin_box(monkeypatch, tmp_path, kwin, qt_application) -> None:
    """The rescan spin box shows the saved hours, in the range the settings clamp to."""
    state = make_state(monkeypatch, tmp_path, rescan_due_hours=12)
    dialog = SettingsDialog(None, state, PAGES.index("Signatures"))
    assert dialog.rescan_due.value() == 12
    assert dialog.rescan_due.suffix() == " h"
    assert (dialog.rescan_due.minimum(), dialog.rescan_due.maximum()) == dialog_module.RESCAN_RANGE
    assert dialog_module.RESCAN_RANGE == settings_module.RESCAN_DUE_HOURS_RANGE == (1, 72)


# ---------------------------------------------------------------- overlay
def test_overlay_defaults(dialog) -> None:
    """The overlay page starts in follow mode, with no pinned character and the saved opacity as a percentage."""
    assert dialog.mode_cards["follow"].radio.isChecked()
    assert dialog.pinned.currentData() is None
    assert dialog.opacity.value() == round(dialog.state.settings.overlay_opacity * 100)
    assert dialog.focus_radius.currentData() == 2 and dialog.max_rows.value() == 15
    assert (dialog.max_rows.minimum(), dialog.max_rows.maximum()) == settings_module.OVERLAY_MAX_ROWS_RANGE
    assert dialog.opacity_label.text() == f"{dialog.opacity.value()}%"


def test_opacity_label_follows_slider(dialog) -> None:
    """Moving the opacity slider updates the percentage label."""
    dialog.opacity.setValue(70)
    assert dialog.opacity_label.text() == "70%"


def test_opacity_roundtrip_has_no_float_error(monkeypatch, tmp_path, kwin, qt_application) -> None:
    """A saved opacity of 0.57 shows as 57 on the slider, not 56."""
    state = make_state(monkeypatch, tmp_path, overlay_opacity=0.57)
    assert SettingsDialog(None, state).opacity.value() == 57


def test_pinned_character_from_rows(monkeypatch, tmp_path, kwin, qt_application) -> None:
    """The pinned-character list has one entry per character (the ID when the name is blank) and selects the saved one."""
    state = make_state(monkeypatch, tmp_path)
    monkeypatch.setattr(state, "character_rows", lambda: [(7, "Alice", None, "online", 0), (8, "", None, "offline", 0)])
    state.settings.overlay_pinned_character = 8
    dialog = SettingsDialog(None, state)
    assert dialog.pinned.itemText(1) == "Alice"
    assert dialog.pinned.itemText(2) == "8"
    assert dialog.pinned.currentData() == 8


def test_overlay_ranges(dialog) -> None:
    """The text size, radius and opacity controls use the ranges defined in the module."""
    assert (dialog.text_size.minimum(), dialog.text_size.maximum()) == dialog_module.TEXT_SIZE_RANGE
    assert (dialog.radius.minimum(), dialog.radius.maximum()) == dialog_module.RADIUS_RANGE
    assert (dialog.opacity.minimum(), dialog.opacity.maximum()) == dialog_module.OPACITY_RANGE


def test_overlay_ranges_match_settings() -> None:
    """The spin boxes and the slider use the ranges the settings clamp loaded values to."""
    assert dialog_module.TEXT_SIZE_RANGE == settings_module.OVERLAY_TEXT_SIZE_RANGE
    assert dialog_module.RADIUS_RANGE == settings_module.KNOWN_SPACE_RADIUS_RANGE
    assert dialog_module.OPACITY_RANGE == (55, 92)


# ---------------------------------------------------------------- zKill
def test_zkill_checkbox_reflects_setting(monkeypatch, tmp_path, kwin, qt_application) -> None:
    """The zKill checkbox starts checked only when zKill is enabled in the settings."""
    state = make_state(monkeypatch, tmp_path)
    assert not SettingsDialog(None, state).zkill.isChecked()
    state.settings.zkill_enabled = True
    assert SettingsDialog(None, state).zkill.isChecked()


# ---------------------------------------------------------------- KWin
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the KWin page exists only on Linux")


@linux_only
def test_kwin_page_hidden_without_kpackagetool(state, kwin, monkeypatch) -> None:
    """Without kpackagetool6 the KWin page is left out of the navigation and holds only a note."""
    monkeypatch.setattr(dialog_module.kwin, "kwin_available", lambda: False)
    dialog = SettingsDialog(None, state)
    assert dialog.kwin_shown is False and not hasattr(dialog, "kwin_banner")
    assert dialog.nav.item(PAGES.index("KWin focus script")).isHidden()


def test_kwin_page_hidden_on_windows(state, monkeypatch) -> None:
    """On Windows (no KWin module) the page is hidden."""
    monkeypatch.setattr(dialog_module, "kwin", None)
    dialog = SettingsDialog(None, state)
    assert dialog.kwin_shown is False and dialog.nav.item(PAGES.index("KWin focus script")).isHidden()


@linux_only
@pytest.mark.parametrize("status, button, remove_visible, banner", [
    ("active", "Reinstall", True, "success"),
    ("inactive", "Enable", True, "warning"),
    ("missing", "Install", False, "danger"),
    ("unavailable", "Install", False, "warning"),
])
def test_kwin_states(state, kwin, status, button, remove_visible, banner) -> None:
    """Each KWin script status sets the action button text, the Remove button and the banner style."""
    kwin["status"] = status
    dialog = SettingsDialog(None, state, PAGES.index("KWin focus script"))
    dialog.show()
    assert dialog.kwin_status == status
    assert dialog.kwin_button.text() == button
    assert dialog.kwin_remove_button.isVisible() is remove_visible
    assert dialog.kwin_banner.property("banner") == banner


@linux_only
def test_kwin_install_button(state, kwin) -> None:
    """The action button installs a missing script; refresh_kwin then reads the new status."""
    dialog = SettingsDialog(None, state)
    dialog.kwin_button.click()
    assert kwin["calls"] == ["install_kwin_script"]
    kwin["status"] = "active"
    assert dialog.refresh_kwin() == "active"


@linux_only
def test_kwin_inactive_enables(state, kwin) -> None:
    """With an installed but inactive script, the action enables it."""
    kwin["status"] = "inactive"
    dialog = SettingsDialog(None, state)
    assert dialog.run_kwin_action() is True
    assert kwin["calls"] == ["enable_kwin_script"]


@linux_only
def test_kwin_failure_message_shown(state, kwin) -> None:
    """A failed KWin action returns False and shows its error message."""
    dialog = SettingsDialog(None, state)
    kwin["result"] = (False, "boom")
    assert dialog.run_kwin_action() is False
    assert "boom" in dialog.kwin_text.text()


@linux_only
def test_kwin_remove(state, kwin) -> None:
    """The Remove button removes the script; a failed removal returns False and shows the error."""
    kwin["status"] = "active"
    dialog = SettingsDialog(None, state)
    dialog.kwin_remove_button.click()
    assert kwin["calls"] == ["remove_kwin_script"]
    kwin["result"] = (False, "denied")
    assert dialog.remove_kwin() is False
    assert "denied" in dialog.kwin_text.text()


# ---------------------------------------------------------------- saving
def test_save_writes_settings(dialog, state, tmp_path) -> None:
    """Save stores every edited field (trimmed folder, proper home name), emits settingsChanged and writes the file."""
    other = pick_system("C3")
    folder = tmp_path / "other"
    folder.mkdir()
    key = next(key for key in dialog.scheme_cards if key != "numeric")
    dialog.log_directory.setText(f"  {folder}  ")
    dialog.home.setText(other.name.lower())
    dialog.scheme_cards[key].radio.setChecked(True)
    dialog.auto_name.setChecked(not state.settings.auto_name_when_certain)
    dialog.renumber_return.setChecked(True)
    dialog.copy_bookmark.setChecked(True)
    dialog.mode_cards["pinned_always"].radio.setChecked(True)
    dialog.opacity.setValue(80)
    dialog.text_size.setValue(13)
    dialog.radius.setValue(4)
    dialog.focus_radius.setCurrentIndex(dialog.focus_radius.findData(1))
    dialog.max_rows.setValue(9)
    dialog.rescan_due.setValue(6)
    dialog.zkill.setChecked(True)
    applied = []
    state.settingsChanged.connect(lambda: applied.append(True))
    dialog.save_button.click()
    assert dialog.result() == dialog.DialogCode.Accepted
    settings = state.settings
    assert settings.log_directory == str(folder)
    assert settings.home_system == other.name
    assert settings.naming_scheme == key
    assert settings.renumber_after_return is True and state.tracker.renumber_after_return is True
    assert settings.overlay_mode == "pinned_always"
    assert settings.overlay_opacity == 0.8
    assert settings.overlay_text_size == 13
    assert settings.known_space_radius == 4
    assert settings.overlay_focus_radius == 1 and settings.overlay_max_rows == 9
    assert settings.rescan_due_hours == 6 and settings.copy_bookmark_on_change is True
    assert settings.zkill_enabled is True
    assert applied
    assert state.zkill.enabled is True
    saved = json.loads((tmp_path / "settings.json").read_text())
    assert saved["overlay_text_size"] == 13 and saved["naming_scheme"] == key
    assert saved["rescan_due_hours"] == 6


def test_save_clears_home_when_field_empty(dialog, state) -> None:
    """Saving with an empty home field clears the home system."""
    dialog.home.setText("")
    dialog.save()
    assert state.settings.home_system == ""


def test_save_keeps_home_when_text_unknown(dialog, state) -> None:
    """Saving with an unknown home name keeps the previous home system."""
    dialog.home.setText("Nowhereville")
    dialog.save()
    assert state.settings.home_system == HOME.name


def test_save_does_not_share_state_with_dialog(dialog, state) -> None:
    """After saving, the dialog's edited copy and its map list are separate objects from the live settings."""
    dialog.save()
    assert dialog.edited is not state.settings
    assert dialog.edited.maps is not state.settings.maps


# ---------------------------------------------------------------- backups
def test_backups_page_lists_and_backs_up(dialog, state, tmp_path) -> None:
    """Back up now adds a row; Restore … is enabled only with a backup selected."""
    assert dialog.refresh_backups() == 0 and not dialog.restore_button.isEnabled()
    assert dialog.restore_selected_backup() is False
    Store(state.settings.map_path()).close()
    assert dialog.backup_now() is True
    assert dialog.backup_list.topLevelItemCount() == 1 and dialog.restore_button.isEnabled()
    assert dialog.backup_list.topLevelItem(0).text(1) == "by hand"
    state.settings.map_path().write_text("broken")       # a damaged map is left out, the backup still counts
    assert dialog.backup_now() is True and dialog.backup_list.topLevelItemCount() == 2
    assert "damaged map “Main” was left out" in dialog.backup_help.text()
    assert dialog.backup_help.property("role") == "help-warn"
    newest = state.last_backup_skipped
    assert list(newest) == ["Main"]
    skipped_item = next(dialog.backup_list.topLevelItem(row) for row in range(2) if dialog.backups[row].skipped)
    dialog.backup_list.setCurrentItem(next(item for item in map(dialog.backup_list.topLevelItem, range(2)) if item is not skipped_item))
    assert dialog.backup_help.text().startswith("▲ Backed up")                # selecting a fine backup says nothing new
    dialog.backup_list.setCurrentItem(skipped_item)
    assert "Left out of this backup because the map file was damaged: Main" in dialog.backup_help.text()
    assert "damaged map file" in skipped_item.toolTip(2) or "damaged" in skipped_item.toolTip(2)
    state.backup = lambda *arguments, **keywords: None
    state.last_backup_error = "disk full"
    assert dialog.backup_now() is False and "disk full" in dialog.backup_help.text()


def test_backups_page_restores_as_new_map(dialog, state, modal) -> None:
    """Restore … with "as new map" adds the map, and Save afterwards keeps it."""
    dialog.backup_now()

    def answer(restore: RestoreBackupDialog) -> int:
        """Pick "as new map" and accept."""
        assert not restore.restore_button.isEnabled()   # nothing preselected
        restore.as_new.setChecked(True)
        assert restore.restore_button.isEnabled()
        return 1

    modal.handler = answer
    assert dialog.restore_selected_backup() is True
    new_name = next(name for name in state.settings.maps if name != "Main")
    assert new_name in dialog.backup_help.text()
    dialog.save()
    assert new_name in state.settings.maps


def test_backups_page_replace_open_map_updates_home(dialog, state, modal) -> None:
    """Replacing the open map brings its home back, and Save afterwards keeps it."""
    dialog.backup_now()
    state.settings.home_system = ""
    dialog.home.setText("")
    modal.handler = lambda restore: (restore.replace.setChecked(True), 1)[1]
    assert dialog.restore_selected_backup() is True
    assert dialog.home.text() == HOME.name
    dialog.save()
    assert state.settings.home_system == HOME.name


def test_backups_page_restore_cancel_and_failure(dialog, state, modal, monkeypatch) -> None:
    """Cancelling restores nothing; a failing restore says so and keeps the dialog open."""
    dialog.backup_now()
    assert dialog.restore_selected_backup() is False

    def failing(*arguments: object) -> NoReturn:
        """Fail like a damaged backup."""
        raise backup_module.BackupError("damaged")

    monkeypatch.setattr(state, "restore_backup", failing)
    modal.handler = lambda restore: (restore.replace.setChecked(True), 1)[1]
    assert dialog.restore_selected_backup() is False and "damaged" in dialog.backup_help.text()


def broken_backup(path, member: str, maps: dict | None = None) -> None:
    """Write a backup zip whose ``member`` has a broken deflate stream (reading it raises ``zlib.error``)."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps({"reason": "manual", "maps": maps or {}}))
        if member != "manifest.json":
            archive.writestr(member, "x" * 100)
    with zipfile.ZipFile(path) as archive:
        offset = archive.getinfo(member).header_offset
    data = bytearray(path.read_bytes())
    data[offset + 30 + int.from_bytes(data[offset + 26:offset + 28], "little")
         + int.from_bytes(data[offset + 28:offset + 30], "little")] = 0xff
    path.write_bytes(bytes(data))


def test_backups_page_with_damaged_backups(dialog, state, modal) -> None:
    """A damaged backup doesn't hide the good ones, and one that fails mid-way says nothing was restored."""
    dialog.backup_now()
    folder = backup_module.backups_directory()
    broken_backup(folder / "2026-11-01_1200_manual.zip", "manifest.json")
    broken_backup(folder / "2026-11-02_1200_manual.zip", "map.db",
                  {"Main": {"file": "map.db"}, "Bad": "not an entry"})
    assert dialog.refresh_backups() == 3       # the unreadable one is listed too, marked damaged
    unreadable = next(info for info in dialog.backups if info.path.name.startswith("2026-11-01"))
    row = dialog.backups.index(unreadable)
    item = dialog.backup_list.topLevelItem(row)
    assert unreadable.readable is False and item.text(2).startswith("▲ damaged") and "not a readable backup" in item.toolTip(2)
    dialog.backup_list.setCurrentItem(item)
    assert not dialog.restore_button.isEnabled() and dialog.restore_selected_backup() is False
    assert "can't be restored" in dialog.backup_help.text() and dialog.backup_help.property("role") == "help-warn"
    good = next(info for info in dialog.backups if info.reason == "manual" and not info.damaged)
    dialog.backup_list.setCurrentItem(dialog.backup_list.topLevelItem(dialog.backups.index(good)))
    assert dialog.restore_button.isEnabled() and not dialog.backup_list.topLevelItem(dialog.backups.index(good)).text(2).startswith("▲")
    damaged = next(info for info in dialog.backups if info.path.name.startswith("2026-11-02"))
    assert list(damaged.maps) == ["Main"] and "'Bad'" in damaged.damaged   # the bad entry is left out, the rest can be restored
    dialog.backup_list.setCurrentItem(dialog.backup_list.topLevelItem(dialog.backups.index(damaged)))
    modal.handler = lambda restore: (restore.as_new.setChecked(True), 1)[1]
    maps_before = dict(state.settings.maps)
    assert dialog.restore_selected_backup() is False
    assert "Nothing restored" in dialog.backup_help.text() and "damaged" in dialog.backup_help.text()
    assert state.settings.maps == maps_before


def test_backups_page_shows_the_recovered_map(monkeypatch, tmp_path, kwin, qt_application) -> None:
    """After a damaged map was set aside, the Backups page says which file was kept and to use Replace."""
    write_garbage(tmp_path / "map.db")
    recovered = make_state(monkeypatch, tmp_path)
    page = SettingsDialog(None, recovered, PAGES.index("Backups"))
    assert page.backup_help.text().endswith(recovered.damaged_warning) and "map.db.damaged" in page.backup_help.text()
    assert page.backup_help.property("role") == "help-warn"
    recovered.stop()


def test_backups_page_restoring_settings_closes(dialog, state, modal) -> None:
    """Restoring settings closes the dialog, since its fields are stale."""
    dialog.backup_now()
    modal.handler = lambda restore: ([box.setChecked(False) for box in restore.map_boxes.values()],
                                     restore.with_settings.setChecked(True), 1)[2]
    assert dialog.restore_selected_backup() is True
    assert dialog.result() == 0


def test_backups_page_copy_folder(dialog, state, tmp_path, monkeypatch) -> None:
    """The extra folder field says whether the folder exists, and Save stores it."""
    assert dialog.validate_backup_copy() == "off"
    dialog.backup_copy.setText(str(tmp_path / "missing"))
    assert dialog.validate_backup_copy() == "missing"
    dialog.backup_copy.setText(str(tmp_path))
    assert dialog.validate_backup_copy() == "valid"
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *arguments: str(tmp_path / "logs"))
    assert dialog.browse_backup_copy() == str(tmp_path / "logs")
    dialog.save()
    assert state.settings.backup_copy_directory == str(tmp_path / "logs")


def test_backups_page_open_folder(dialog, monkeypatch) -> None:
    """Open folder creates the backups folder and asks the desktop to show it."""
    opened = []
    monkeypatch.setattr(dialog_module.QDesktopServices, "openUrl", lambda url: opened.append(url) or True)
    assert dialog.open_backup_folder() is True
    assert backup_module.backups_directory().is_dir() and opened[0].toLocalFile().endswith("backups")


def test_routes_page_saves_and_resets(dialog, state) -> None:
    """The Routes page shows the route settings, saves the edited ones and resets the destinations to the hubs."""
    assert dialog.eve_scout.isChecked() and dialog.route_preference.currentData() == "shortest"
    assert dialog.route_destinations_label.text() == "Jita, Amarr, Dodixie, Rens, Hek"
    dialog.edited.route_destinations = ["J161940"]
    assert dialog.reset_route_destinations() == ["Jita", "Amarr", "Dodixie", "Rens", "Hek"]
    dialog.eve_scout.setChecked(False)
    dialog.route_preference.setCurrentIndex(dialog.route_preference.findData("less_secure"))
    dialog.route_ship_size.setCurrentIndex(dialog.route_ship_size.findData("XL"))
    dialog.route_eol.setChecked(False)
    dialog.route_critical.setChecked(True)
    state.settings.route_destinations = ["Perimeter"]
    assert dialog.save() is True
    settings = state.settings
    assert (settings.eve_scout_enabled, settings.route_preference, settings.route_ship_size, settings.route_use_eol,
            settings.route_use_mass_critical) == (False, "less_secure", "XL", False, True)
    assert settings.route_destinations[0] == "Jita" and not state.eve_scout.enabled


def test_remembered_names_table_lists_and_deletes(state, kwin, modal) -> None:
    """The naming page lists the map's remembered names; deleting one needs the name typed, system on the map or not."""
    jita = UNIVERSE.by_name("Jita")
    state.store.set_alias(jita.id, "Staging")
    dialog = SettingsDialog(None, state)
    assert dialog.alias_table.rowCount() == 1
    assert dialog.alias_table.item(0, 0).text() == jita.name and dialog.alias_table.item(0, 1).text() == "Staging"
    assert not state.store.has_system(jita.id)
    modal.handler = lambda prompt: (prompt.field.setText("Staging"), prompt.validate_now(), 1)[2]
    dialog.alias_table.cellWidget(0, 2).click()
    assert state.store.alias(jita.id) is None and dialog.alias_table.rowCount() == 0
    assert dialog.alias_empty.isVisibleTo(dialog.stack.widget(2)) and not dialog.alias_table.isVisibleTo(dialog.stack.widget(2))


def test_deleting_a_remembered_name_clears_it_on_the_map(state, kwin, modal) -> None:
    """With the system on the map the custom name goes too; a wrong or cancelled confirmation changes nothing."""
    from homebound.mapping.naming import rename_system
    child = pick_system("C5", exclude={HOME.id})
    state.store.add_system(child.id, parent_id=HOME.id, hole_index=1)
    rename_system(state.store, child.id, "Staging")
    changed = []
    state.mapChanged.connect(lambda: changed.append(1))
    dialog = SettingsDialog(None, state)
    prompts = []

    def type_name(text: str):
        """Return a handler that types ``text`` into the confirm prompt and accepts it only when it validates."""
        def handler(prompt):
            prompts.append(prompt)
            prompt.field.setText(text)
            prompt.validate_now()
            return 1 if prompt.valid else 0
        return handler

    modal.handler = type_name("staging")                       # not exactly the name: the button stays disabled
    assert dialog.delete_alias(child.id) is False
    assert (state.store.system(child.id).custom_name, state.store.alias(child.id)) == ("Staging", "Staging")
    assert not prompts[0].valid and not prompts[0].primary_button.isEnabled()
    modal.handler = lambda prompt: 0                            # cancelled
    assert dialog.delete_alias(child.id) is False and state.store.alias(child.id) == "Staging"
    modal.handler = type_name("Staging")
    assert dialog.delete_alias(child.id) is True
    assert (state.store.system(child.id).custom_name, state.store.alias(child.id)) == (None, None) and changed
    assert dialog.delete_alias(child.id) is False               # nothing left to delete
    with pytest.raises(ValueError):
        dialog.delete_alias(0)

def test_a_backup_cannot_put_markup_into_the_list(dialog, monkeypatch) -> None:
    """Qt would load the picture in a tooltip, for example from a network share."""
    picture = '<img src="file://///attacker.example/share/x.png">'
    infos = [backup_module.BackupInfo(Path(f"{number}.zip"), datetime.now(timezone.utc), "manual", {picture: {}}, damaged=damaged,
                               skipped={picture: "broken"}) for number, damaged in enumerate(("", picture))]
    monkeypatch.setattr(dialog_module.backup, "list_backups", lambda check=False: infos)
    assert dialog.refresh_backups() == 2
    for row in range(2):
        shown = dialog.backup_list.topLevelItem(row).toolTip(2)
        assert "attacker.example" in shown and "<img" not in shown
