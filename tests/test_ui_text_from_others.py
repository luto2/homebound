"""Text that other members of a cloud map can set is shown as text everywhere: an <img> in it must not load anything.

On Windows, loading ``//host/share`` tells that host who the player is. Every field is filled here, so a new place
that forgets :func:`homebound.ui.widgets.plain_label` or an ``escape`` fails without a test of its own.
"""
from collections.abc import Iterator

from PySide6.QtCore import QAbstractItemModel, QAbstractListModel, QAbstractTableModel, QModelIndex, Qt
from PySide6.QtWidgets import QAbstractItemView, QApplication, QGraphicsView, QLabel, QWidget

from conftest import HOME, pick_system
from homebound.mapdb.store import Ship, Signature, Structure
from homebound.mapping.naming import guess_static
from homebound.mapping.tracker import NamingRequest
from homebound.ui.dialogs import AddSystemDialog, ConnectionDialog, NamingDialog, RenameSystemsDialog, SignatureDialog
from homebound.ui.scan_lists import StructureDialog

IMAGE = "<img src='//host/share'>"
SHORT = "<img src=//a/b>"              # for fields of up to 20 characters
C5 = pick_system("C5", exclude=(HOME.id,)).id


def all_indexes(model: QAbstractItemModel, parent: QModelIndex) -> Iterator[QModelIndex]:
    """Return every cell of a model."""
    for row in range(model.rowCount(parent)):
        for column in range(1 if isinstance(model, QAbstractListModel) else model.columnCount(parent)):
            index = model.index(row, column, parent)
            yield index
            if column == 0 and not isinstance(model, (QAbstractListModel, QAbstractTableModel)) and model.hasChildren(index):
                yield from all_indexes(model, index)


def formatted_texts(root: QWidget) -> Iterator[tuple[str, str]]:
    """Return ``(where, text)`` for everything below a widget that Qt may read as HTML."""
    for widget in [root, *root.findChildren(QWidget)]:
        name = type(widget).__name__
        yield f"tooltip of {name}", widget.toolTip()
        if isinstance(widget, QLabel) and widget.textFormat() != Qt.TextFormat.PlainText:
            yield f"text of {name} in {type(widget.parent()).__name__}", widget.text()
        for action in widget.actions():
            yield f"action of {name}", action.toolTip()
        if isinstance(widget, QAbstractItemView) and widget.model() is not None:
            for index in all_indexes(widget.model(), QModelIndex()):
                yield f"cell tooltip in {name}", str(index.data(Qt.ItemDataRole.ToolTipRole) or "")
        if isinstance(widget, QGraphicsView) and widget.scene() is not None:
            for item in widget.scene().items():
                yield f"tooltip of {type(item).__name__}", item.toolTip()


def images(root: QWidget) -> list[tuple[str, str]]:
    """Return where Qt would load an image that came in with a text."""
    return [(where, text) for where, text in formatted_texts(root) if "<img" in text]


def fill(store) -> None:
    """Put a tag into every free text of a map with two systems, as an editor's app could."""
    with store.batch(origin="remote"):
        store.add_system(C5, parent_id=HOME.id, hole_index=1)
        connection_id = store.add_connection(HOME.id, C5).id
        for system_id in (HOME.id, C5):
            store.update_system(system_id, custom_name=IMAGE, label=IMAGE, owner_ticker=IMAGE, owner_note=IMAGE, notes=IMAGE)
            store.set_alias(system_id, IMAGE)
            store.upsert_signature(Signature(system_id, "ABC-123", group="Wormhole", type=IMAGE, name=IMAGE, hole_index=1,
                                             destination=SHORT))
            store.upsert_signature(Signature(system_id, "DEF-456", group="Data Site", type=IMAGE, name=IMAGE))
            store.replace_ships(system_id, [Ship(system_id, "GHI-789", IMAGE, group_name=IMAGE, name=IMAGE, distance=SHORT)])
            store.upsert_structure(Structure(system_id, IMAGE, IMAGE, group_name=IMAGE, owner_ticker=IMAGE, note=IMAGE))
        store.update_connection(connection_id, signature_a="ABC-123")


def test_the_window_shows_tags_as_text(window) -> None:
    """The map, the panels, the lists and their tooltips, with each system selected."""
    state = window.state
    fill(state.store)
    for system_id in (HOME.id, C5):
        state.select(system_id)
        window.scene.rebuild()
        QApplication.processEvents()
        texts = list(formatted_texts(window))
        assert any("&lt;img" in text for _, text in texts)             # the fields did reach the window
        assert images(window) == []


def test_the_dialogs_show_tags_as_text(window) -> None:
    """Those that name systems, sigs and structures."""
    state = window.state
    fill(state.store)
    state.select(C5)
    connection = state.store.connection(HOME.id, C5)
    signature, structure = state.store.signature(HOME.id, "ABC-123"), state.store.structures(C5)[0]
    guess = guess_static(state.store, state.universe, HOME.id, C5)
    request = NamingRequest(HOME.id, C5, connection.id, guess, ["ABC-123"], IMAGE)
    dialogs = [NamingDialog(window, state, request), ConnectionDialog(window, state, connection), SignatureDialog(window, state, signature),
               AddSystemDialog(window, state, C5), RenameSystemsDialog(window, IMAGE, IMAGE, [(IMAGE, IMAGE)]),
               StructureDialog(window, state, structure, editing=True)]
    for dialog in dialogs:
        assert images(dialog) == [], type(dialog).__name__
