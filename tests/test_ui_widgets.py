"""Shared widgets: caption helper and the radio card base."""
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QButtonGroup, QLabel

from homebound.ui.dialogs import BaseDialog
from homebound.ui.widgets import Html, RadioCard, caption, help_label, plain_label, plain_tooltip


def test_caption_and_help_label(qt_application) -> None:
    """Captions are upper case with the caption role; help labels wrap and can be made selectable."""
    label = caption("abc")
    assert label.text() == "ABC" and label.property("role") == "caption"
    assert help_label("x", "help-ok").wordWrap() and help_label().property("role") == "help"
    selectable = Qt.TextInteractionFlag.TextSelectableByMouse
    assert help_label("HB-7Q2K", selectable=True).textInteractionFlags() & selectable
    assert not help_label("x").textInteractionFlags() & selectable


def test_radio_card_click_checks_and_marks_selected(qt_application) -> None:
    """Clicking a card checks its radio, unchecks the group's other one and sets the selected property."""
    group = QButtonGroup()
    first, second = RadioCard("one", group), RadioCard("two", group)
    first.radio.setChecked(True)
    assert first.property("selected") == "true"
    QTest.mouseClick(second, Qt.MouseButton.LeftButton)
    assert second.radio.isChecked() and second.property("selected") == "true"
    assert first.property("selected") == "false"


def test_text_from_others_is_never_html(qt_application) -> None:
    """Labels, tooltips and dialog subtitles show tags as they are; only an Html subtitle is rich."""
    image = "<img src='//host/share'>"
    for label in (plain_label(image), help_label(image)):
        assert label.textFormat() == Qt.TextFormat.PlainText and label.text() == image
    assert plain_tooltip("a < b\nc") == "a < b\nc"                       # nothing Qt would take for HTML: unchanged
    assert plain_tooltip(f"{image}\nx") == "<qt>&lt;img src='//host/share'&gt;<br>x</qt>"
    for subtitle, wanted in ((image, Qt.TextFormat.PlainText), (Html("<b>x</b>"), Qt.TextFormat.AutoText)):
        dialog = BaseDialog(None, image, subtitle)
        formats = {label.text(): label.textFormat() for label in dialog.findChildren(QLabel)}
        assert formats[str(subtitle)] == wanted
        dialog.close()
        dialog.deleteLater()
