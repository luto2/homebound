"""Small Qt widgets and label helpers shared by the dialogs and the settings."""
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtGui import Qt as GuiQt
from PySide6.QtWidgets import QButtonGroup, QFrame, QLabel, QRadioButton

from ..theme.qss import repolish
from ..validation import require_type


def caption(text: str) -> QLabel:
    """Return a small upper-case field caption label."""
    require_type(text, str, "text")
    label = QLabel(text.upper())
    label.setProperty("role", "caption")
    return label


class Html(str):
    """Rich text whose variable parts went through ``html.escape``; any other string is shown as it is."""


def plain_label(text: str = "") -> QLabel:
    """Return a label that shows its text as it is, now and after ``setText``.

    A QLabel takes a text with tags in it for HTML, and an ``<img>`` in a name from another member would load
    a file or a network share. Use this for every text that can come from the server, a log or a paste.
    """
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    return label


def plain_tooltip(text: str) -> str:
    """Return a tooltip text that Qt shows as it is, even with tags in it (see :func:`plain_label`)."""
    require_type(text, str, "text")
    if not GuiQt.mightBeRichText(text):
        return text
    return f"<qt>{escape(text, quote=False)}</qt>".replace("\n", "<br>")


def isk(amount: float | int | None) -> str:
    """Format ISK the way EVE players read it: 125M, 1.5B."""
    amount = float(amount or 0)
    if amount >= 1e9:
        return f"{amount / 1e9:.2f}B ISK".replace(".00B", "B")
    if amount >= 1e6:
        return f"{amount / 1e6:.0f}M ISK"
    return f"{amount:,.0f} ISK"


def help_label(text: str = "", role: str = "help", selectable: bool = False) -> QLabel:
    """Return a word-wrapped help label with a theme role (``help``, ``help-ok``, ``help-warn``, ``help-err``).

    ``selectable``: the text can be selected with the mouse (for codes to copy).
    """
    label = plain_label(text)
    label.setProperty("role", role)
    label.setWordWrap(True)
    if selectable:
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


class RadioCard(QFrame):
    """A card that picks its radio button when clicked anywhere and shows the ``selected`` style while checked.

    Subclasses build their own layout and add ``self.radio`` to it.
    """

    def __init__(self, text: str = "", group: QButtonGroup | None = None) -> None:
        """Create the card and its radio button.

        Args:
            text: The radio button text.
            group: Button group that makes the cards of one page exclusive.
        """
        super().__init__()
        self.setProperty("card", "true")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.radio = QRadioButton(text)
        if group:
            group.addButton(self.radio)
        self.radio.toggled.connect(self._sync_selected)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        """Check the radio button when the card is clicked."""
        self.radio.setChecked(True)

    def _sync_selected(self, selected: bool) -> None:
        """Mark the card as selected or not for the stylesheet."""
        self.setProperty("selected", "true" if selected else "false")
        repolish(self)
