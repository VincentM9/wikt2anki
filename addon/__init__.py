"""Anki add-on entry point: adds Tools > 'Wiktionary cards…'."""

from aqt import mw
from aqt.qt import QAction, qconnect

from . import dialog


def _open_wiktionary_cards():
    dialog.open_dialog()


def _register_menu():
    if mw is None or getattr(mw, "form", None) is None:
        return
    action = QAction("Wiktionary cards…", mw)
    qconnect(action.triggered, _open_wiktionary_cards)
    mw.form.menuTools.addAction(action)


_register_menu()
