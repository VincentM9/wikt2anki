"""Standalone NiceGUI desktop GUI for wikt2anki, styled per GNOME 2 HIG 2.32.

Launch with:
    python run.py gui              # native desktop window (falls back to browser)
    python run.py gui --browser    # always open in the default browser
"""

from __future__ import annotations

import argparse
import collections
import contextvars
import datetime
import importlib
import os
import queue
import socket
import sys
import threading
import webbrowser
from typing import Callable

from nicegui import app, ui

from .. import paths, ui as wikt_ui
from ..chat import providers, tools
from .model import GuiModel, PromptRequest, SessionGuard
from .theme import GNOME2_CSS

_DEFAULT_GUARD = SessionGuard()

_HELP_TEXT = """\
Commands (instant, no AI required):
  /add es: hola, gracias    Look up words and add them to the deck
  /card es: front | back    Add a custom card
  /remove hola              Remove words from the deck
  /list                     Show all words in the deck
  /undo, /redo              Undo or redo the last edit
  /preview [--reverse]      Preview a card in the transcript
  /keep WORD 1,2            Keep specific meanings (or "all")
  /save deck.apkg           Save as an Anki package (.apkg or .tsv)
  /send [DECK]              Send cards to Anki via AnkiConnect
  /help                     Show the full CLI command list

Keyboard shortcuts:
  Ctrl+N          New deck
  Ctrl+O          Open saved draft
  Ctrl+S          Save deck as .apkg
  Shift+Ctrl+S    Save As .apkg
  Ctrl+M          Send to Anki
  Ctrl+Q          Quit
  Ctrl+Z          Undo
  Shift+Ctrl+Z    Redo
  Delete          Remove selected word (outside text fields)
  F1              Help contents
  Escape          Close the active dialog

Note on access keys:
  Web views do not expose native GTK underline-mnemonic activation
  (Alt+letter) reliably across browsers and Qt WebEngine, so Ctrl
  shortcuts provide primary keyboard access.
"""


def find_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def check_native_available() -> str | None:
    """Return a reason string if native desktop window mode cannot start, else None."""
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return "No graphical display found (DISPLAY and WAYLAND_DISPLAY are unset)."
    try:
        importlib.import_module("webview")
    except Exception as exc:
        return f"pywebview could not be imported ({exc})."
    if sys.platform.startswith("linux"):
        try:
            importlib.import_module("qtpy")
            importlib.import_module("PyQt6.QtWebEngineWidgets")
        except Exception as exc:
            return f"Qt WebEngine backend is unavailable ({exc})."
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Open the wikt2anki desktop GUI.")
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Open in the default web browser instead of a native desktop window.",
    )
    parser.add_argument(
        "--offline",
        nargs="?",
        const=paths.DEFAULT_DB,
        metavar="DB",
        help="Use the offline dictionary database (default: data/wiktionary.db).",
    )
    parser.add_argument(
        "--no-web",
        action="store_true",
        help="Disable AI web search and web page reading tools.",
    )
    parser.add_argument(
        "--no-draft",
        action="store_true",
        help="Disable automatic draft saving and resume prompts.",
    )
    parser.add_argument(
        "--no-log",
        action="store_true",
        help="Disable the local session transcript.",
    )
    parser.add_argument(
        "--legacy-guid-lang",
        default="en",
        help="Language that keeps pre-multilingual note IDs (default: en).",
    )
    return parser.parse_args(argv)


def _g2_button(label: str, on_click=None, *, default: bool = False, extra_classes: str = ""):
    cls = "g2-btn-default" if default else "g2-btn"
    if extra_classes:
        cls = f"{cls} {extra_classes}"
    btn = ui.button(label, on_click=on_click, color=None)
    btn.props("unelevated no-caps :ripple=false")
    btn.classes(cls)
    return btn


def _menu_item(label: str, shortcut: str, on_click, *, checkable: bool = False):
    item = ui.menu_item(on_click=on_click)
    check_lbl = None
    with item:
        with ui.element("div").classes("g2-menu-row"):
            with ui.element("div").classes("g2-menu-left"):
                if checkable:
                    check_lbl = ui.label("").classes("g2-menu-check")
                ui.label(label)
            if shortcut:
                ui.label(shortcut).classes("g2-menu-shortcut")
    return item, check_lbl


def _toolbar_button(
    icon_name: str,
    label: str,
    tooltip: str,
    on_click,
    *,
    icon_color: str = "#4B6983",
):
    btn = ui.button(on_click=on_click, color=None)
    btn.props("flat no-caps :ripple=false stack")
    btn.classes("g2-tb-btn")
    with btn:
        with ui.column().classes("items-center no-wrap").style("gap: 2px;"):
            ui.icon(icon_name).classes("g2-tb-icon").style(f"color: {icon_color};")
            ui.label(label).classes("g2-tb-label").style("font-size: 12px; line-height: 1.15;")
    if tooltip:
        btn.tooltip(tooltip)
    return btn


def _alert_dialog(
    kind: str,
    primary: str,
    secondary: str,
    buttons: list[tuple[str, Callable[[], object], bool]],
    *,
    close_on_escape: bool = True,
    auto_open: bool = True,
):
    """Build a GNOME 2 HIG alert (no title, icon left, selectable text, 12/24/6px spacing)."""
    icon_map = {
        "info": ("info", "#4B6983"),
        "warning": ("warning", "#D1940C"),
        "error": ("error", "#DF421E"),
        "question": ("help", "#4B6983"),
    }
    icon_name, icon_color = icon_map.get(kind, icon_map["info"])
    dlg = ui.dialog().props(f"persistent={str(not close_on_escape).lower()}")
    with dlg, ui.card().tight().classes("g2-dialog-card"):
        with ui.element("div").classes("g2-alert-row"):
            ui.icon(icon_name).style(f"font-size: 36px; color: {icon_color}; flex-shrink: 0;")
            with ui.element("div").classes("g2-alert-text"):
                ui.label(primary).classes("g2-alert-primary")
                if secondary:
                    ui.label(secondary).classes("g2-alert-secondary")
        with ui.element("div").classes("g2-alert-buttons"):
            for text, callback, is_default in buttons:
                def _wrap(cb=callback):
                    dlg.close()
                    cb()

                _g2_button(text, _wrap, default=is_default)
    if auto_open:
        dlg.open()
    return dlg


def _format_timestamp(ns: int) -> str:
    if not ns:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(ns / 1_000_000_000)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


def _build_displaced_dialog() -> ui.dialog:
    """Build the persistent alert shown when a newer window takes over the session."""
    return _alert_dialog(
        "warning",
        "wikt2anki was opened in another window",
        "Only one window can edit the active deck at a time. This window has stopped receiving updates. "
        "Reload this page to take over here.",
        [("Reload", lambda: ui.run_javascript("location.reload()"), True)],
        close_on_escape=False,
        auto_open=False,
    )


def create_root_page(
    model_factory: Callable[[], GuiModel],
    guard: SessionGuard | None = None,
    *,
    shutdown_cb: Callable[[], object] | None = None,
):
    """Create the NiceGUI root page function wired to ``model_factory`` and ``guard``."""
    session_guard = guard if guard is not None else _DEFAULT_GUARD

    def root_page() -> None:
        client = ui.context.client
        client_id = client.id

        # Always render the full shell on HTTP GET without claiming the session.
        # Ownership is claimed only once the client's WebSocket connects.
        ui.add_css(GNOME2_CSS)

        dirty_flag = threading.Event()
        prompt_queue: queue.Queue[PromptRequest] = queue.Queue()
        active_prompt_dialog: list[ui.dialog | None] = [None]
        active_dialogs: collections.deque[ui.dialog] = collections.deque()

        def on_model_change() -> None:
            dirty_flag.set()

        def on_prompt(req: PromptRequest) -> None:
            prompt_queue.put(req)

        model = model_factory()
        model.on_change = on_model_change
        model.frontend.on_request = on_prompt

        connected = False
        displaced = False
        deleted = False
        draft_offered = False
        sync_timer_ref: list[ui.timer | None] = [None]

        def handle_displaced() -> None:
            nonlocal displaced, connected
            if displaced:
                return
            displaced = True
            connected = False
            timer = sync_timer_ref[0]
            if timer is not None:
                timer.deactivate()
            model.end_session()
            if not deleted:
                displaced_dlg.open()

        def on_connect() -> None:
            nonlocal connected, draft_offered
            if displaced or deleted:
                return
            connected = True
            session_guard.claim(client_id, on_displaced=handle_displaced)
            model.start_session()
            last_title[0] = ""
            last_rows_sig[0] = None
            last_preview_sig[0] = None
            last_msg_count[0] = -1
            with client:
                sync_ui()
                timer = sync_timer_ref[0]
                if timer is not None:
                    timer.activate()
                if not draft_offered:
                    draft_offered = True
                    latest = model.latest_draft()
                    if latest is not None and not tools.cards:
                        draft_id, count = latest
                        _alert_dialog(
                            "question",
                            f"Resume the previous deck ({count} card{'s' if count != 1 else ''})?",
                            "A saved draft from an earlier session was found on this computer.",
                            [
                                ("Start Fresh", lambda: None, False),
                                ("Resume", lambda: (model.resume_draft(draft_id), dirty_flag.set()), True),
                            ],
                        )

        def cleanup() -> None:
            nonlocal connected
            connected = False
            timer = sync_timer_ref[0]
            if timer is not None:
                timer.deactivate()
            model.end_session()
            session_guard.release(client_id)

        def on_delete() -> None:
            nonlocal deleted
            deleted = True
            cleanup()

        client.on_connect(on_connect)
        client.on_disconnect(cleanup)
        client.on_delete(on_delete)

        ui.page_title(model.window_title())

        # Worker-thread runner that copies contextvars so OutputRouter + ui.frontend + transcript stay isolated.
        def run_in_worker(fn: Callable[[], object]) -> None:
            ctx = model.copy_session_context()

            def _target():
                try:
                    ctx.run(fn)
                except Exception as exc:
                    model._append_message("error", f"Unexpected error: {exc}")
                finally:
                    dirty_flag.set()

            thread = threading.Thread(target=_target, daemon=True)
            thread.start()

        # State snapshots to avoid redundant DOM rebuilds
        last_title = [""]
        last_rows_sig = [None]
        last_preview_sig = [None]
        last_msg_count = [-1]
        last_busy = [False]

        # ── UI Shell ──────────────────────────────────────────────────────────
        displaced_dlg = _build_displaced_dialog()
        with ui.element("div").classes("g2-shell"):
            # Menu bar
            with ui.element("div").classes("g2-menubar"):
                with ui.button("Deck", color=None).props("flat no-caps :ripple=false").classes("g2-menu-btn"):
                    with ui.menu().classes("g2-menu-popup"):
                        mi_new, _ = _menu_item("New", "Ctrl+N", lambda: action_new())
                        mi_open, _ = _menu_item("Open Draft...", "Ctrl+O", lambda: open_draft_dialog())
                        ui.separator().classes("g2-menu-sep")
                        mi_save_as, _ = _menu_item("Save As .apkg...", "Shift+Ctrl+S", lambda: open_save_dialog())
                        mi_export_tsv, _ = _menu_item("Export TSV...", "", lambda: open_export_tsv_dialog())
                        ui.separator().classes("g2-menu-sep")
                        mi_send, _ = _menu_item("Send to Anki...", "Ctrl+M", lambda: open_send_dialog())
                        ui.separator().classes("g2-menu-sep")
                        _menu_item("Quit", "Ctrl+Q", lambda: action_quit())

                with ui.button("Edit", color=None).props("flat no-caps :ripple=false").classes("g2-menu-btn"):
                    with ui.menu().classes("g2-menu-popup"):
                        mi_undo, _ = _menu_item("Undo", "Ctrl+Z", lambda: run_in_worker(model.undo))
                        mi_redo, _ = _menu_item("Redo", "Shift+Ctrl+Z", lambda: run_in_worker(model.redo))
                        ui.separator().classes("g2-menu-sep")
                        mi_remove, _ = _menu_item("Remove Word", "Delete", lambda: action_remove())
                        ui.separator().classes("g2-menu-sep")
                        _menu_item("Add Words...", "", lambda: open_add_words_dialog())
                        ui.separator().classes("g2-menu-sep")
                        _menu_item("Preferences", "", lambda: open_preferences_dialog())

                with ui.button("View", color=None).props("flat no-caps :ripple=false").classes("g2-menu-btn"):
                    with ui.menu().classes("g2-menu-popup"):
                        _, chk_toolbar = _menu_item(
                            "Toolbar", "", lambda: model.set_toolbar_visible(not model.show_toolbar), checkable=True
                        )
                        _, chk_statusbar = _menu_item(
                            "Statusbar", "", lambda: model.set_statusbar_visible(not model.show_statusbar), checkable=True
                        )
                        ui.separator().classes("g2-menu-sep")
                        _, chk_reverse = _menu_item(
                            "Reverse Card", "", lambda: model.set_reverse_preview(not model.reverse_preview), checkable=True
                        )

                with ui.button("Help", color=None).props("flat no-caps :ripple=false").classes("g2-menu-btn"):
                    with ui.menu().classes("g2-menu-popup"):
                        _menu_item("Contents", "F1", lambda: open_help_dialog())
                        _menu_item("About", "", lambda: open_about_dialog())

            # Toolbar
            toolbar = ui.element("div").classes("g2-toolbar")
            with toolbar:
                tb_add = _toolbar_button(
                    "add_circle_outline", "Add Words", "Look up and add words to the deck",
                    lambda: open_add_words_dialog(), icon_color="#267726",
                )
                tb_remove = _toolbar_button(
                    "delete_outline", "Remove", "Remove the selected word from the deck",
                    lambda: action_remove(), icon_color="#990000",
                )
                ui.element("div").classes("g2-tb-sep")
                tb_undo = _toolbar_button(
                    "undo", "Undo", "Undo the last deck edit",
                    lambda: run_in_worker(model.undo), icon_color="#4B6983",
                )
                tb_redo = _toolbar_button(
                    "redo", "Redo", "Redo the previously undone deck edit",
                    lambda: run_in_worker(model.redo), icon_color="#4B6983",
                )
                ui.element("div").classes("g2-tb-sep")
                tb_save = _toolbar_button(
                    "save", "Save", "Save the deck as an Anki .apkg package",
                    lambda: open_save_dialog(), icon_color="#314E6C",
                )
                tb_send = _toolbar_button(
                    "send", "Send to Anki", "Send the current deck to Anki via AnkiConnect",
                    lambda: open_send_dialog(), icon_color="#4B6983",
                )

            # Main workspace
            with ui.element("div").classes("g2-workspace"):
                # Left pane: Deck list
                with ui.element("div").classes("g2-pane-left"):
                    ui.label("Deck").classes("g2-section-label")
                    with ui.element("div").classes("g2-well g2-deck-well"):
                        deck_table = ui.element("table").classes("g2-deck-table")
                        with deck_table:
                            with ui.element("thead"), ui.element("tr"):
                                with ui.element("th"):
                                    ui.label("Word")
                                with ui.element("th"):
                                    ui.label("Language")
                                with ui.element("th"):
                                    ui.label("Meanings")
                            deck_tbody = ui.element("tbody")

                # Right pane: Preview top + Conversation bottom
                with ui.element("div").classes("g2-pane-right"):
                    with ui.element("div").classes("g2-preview-section"):
                        preview_header = ui.label("Card Preview").classes("g2-section-label")
                        with ui.element("div").classes("g2-well g2-preview-well"):
                            preview_frame = ui.element("iframe").classes("g2-preview-frame")
                            preview_frame.props["sandbox"] = ""
                            preview_frame.props["srcdoc"] = model.preview_html()

                    with ui.element("div").classes("g2-chat-section"):
                        ui.label("Conversation").classes("g2-section-label")
                        messages_box = ui.element("div").classes("g2-well g2-messages")
                        with ui.element("div").classes("g2-entry-row"):
                            ui.label("Message:").style("white-space: nowrap; flex: 0 0 auto;")
                            prompt_input = ui.input(
                                placeholder="Type a /command or message..."
                            ).classes("g2-input g2-entry-input")
                            prompt_input.props("outlined dense borderless")

                            def _send_input():
                                text = prompt_input.value or ""
                                if not text.strip() or model.busy:
                                    return
                                prompt_input.value = ""
                                run_in_worker(lambda: model.handle_input(text))

                            prompt_input.on("keydown.enter", lambda _e: _send_input())
                            send_btn = _g2_button("Send", _send_input, default=True)
                            stop_btn = _g2_button("Stop", lambda: model.request_cancel())
                            stop_btn.set_visibility(False)

            # Statusbar
            statusbar = ui.element("div").classes("g2-statusbar")
            with statusbar:
                st_cards = ui.label("0 cards").classes("g2-status-panel")
                st_unsaved = ui.label("").classes("g2-status-panel")
                st_dict = ui.label("Online").classes("g2-status-panel")
                st_ai = ui.label("Commands only").classes("g2-status-panel")
                st_activity = ui.label("").classes("g2-status-panel g2-status-activity")

        # ── Dialogs & Alerts ──────────────────────────────────────────────────
        def open_add_words_dialog():
            dlg = ui.dialog()
            active_dialogs.append(dlg)
            with dlg, ui.card().tight().classes("g2-dialog-card"):
                ui.label("Add Words").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body"):
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Words:").classes("g2-form-label")
                        words_in = ui.input(placeholder="hola, gracias, casa").classes("g2-input")
                        words_in.props("outlined dense borderless autofocus")
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Language:").classes("g2-form-label")
                        lang_in = ui.input(value=tools.last_lang).classes("g2-input")
                        lang_in.props("outlined dense borderless")

                def _submit():
                    words = words_in.value or ""
                    lang = lang_in.value or ""
                    dlg.close()
                    if words.strip():
                        run_in_worker(lambda: model.add_words(words, lang))

                words_in.on("keydown.enter", lambda _e: _submit())
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Cancel", dlg.close)
                    _g2_button("Add", _submit, default=True)
            dlg.open()

        def open_draft_dialog():
            drafts = model.saved_drafts()
            if not drafts:
                _alert_dialog(
                    "info",
                    "No saved drafts were found",
                    "Add words to start building a deck. Drafts are saved automatically.",
                    [("OK", lambda: None, True)],
                )
                return
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card"):
                ui.label("Open Draft").classes("g2-dialog-titlebar")
                options = {
                    did: f"{count} card(s) · {lang} · {_format_timestamp(updated)} ({did[:8]})"
                    for did, count, updated, lang in drafts
                }
                with ui.element("div").classes("g2-dialog-body"):
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Draft:").classes("g2-form-label")
                        sel = ui.select(options=options, value=drafts[0][0]).classes("g2-input")
                        sel.props("outlined dense borderless")

                def _open():
                    chosen = sel.value
                    dlg.close()
                    if chosen:
                        model.resume_draft(chosen)
                        dirty_flag.set()

                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Cancel", dlg.close)
                    _g2_button("Open", _open, default=True)
            dlg.open()

        def open_save_dialog(on_saved: Callable[[], object] | None = None):
            default_name = (
                "Wiktionary Vocabulary"
                if model.deck_name == "Unsaved Deck"
                else model.deck_name
            )
            default_file = (
                default_name.lower().replace(" ", "_") + ".apkg"
            )
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card"):
                ui.label("Save As .apkg").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body"):
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Deck name:").classes("g2-form-label")
                        name_in = ui.input(value=default_name).classes("g2-input")
                        name_in.props("outlined dense borderless autofocus")
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Filename:").classes("g2-form-label")
                        file_in = ui.input(value=default_file).classes("g2-input")
                        file_in.props("outlined dense borderless")
                    rev_cb = ui.checkbox("Include reverse cards (definition → word)")

                def _save():
                    dname = name_in.value or ""
                    fname = file_in.value or ""
                    rev = bool(rev_cb.value)
                    dlg.close()

                    def _do():
                        model.save_apkg(fname, deck_name=dname, reverse=rev)
                        if on_saved and not tools.unsaved:
                            on_saved()

                    run_in_worker(_do)

                file_in.on("keydown.enter", lambda _e: _save())
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Cancel", dlg.close)
                    _g2_button("Save", _save, default=True)
            dlg.open()

        def open_export_tsv_dialog():
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card"):
                ui.label("Export TSV").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body"):
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Filename:").classes("g2-form-label")
                        file_in = ui.input(value="wiktionary.tsv").classes("g2-input")
                        file_in.props("outlined dense borderless autofocus")

                def _export():
                    fname = file_in.value or ""
                    dlg.close()
                    run_in_worker(lambda: model.export_tsv(fname))

                file_in.on("keydown.enter", lambda _e: _export())
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Cancel", dlg.close)
                    _g2_button("Export", _export, default=True)
            dlg.open()

        def open_send_dialog():
            default_name = (
                "Wiktionary Vocabulary"
                if model.deck_name == "Unsaved Deck"
                else model.deck_name
            )
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card"):
                ui.label("Send to Anki").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body"):
                    with ui.element("div").classes("g2-form-row"):
                        ui.label("Deck name:").classes("g2-form-label")
                        name_in = ui.input(value=default_name).classes("g2-input")
                        name_in.props("outlined dense borderless autofocus")
                    rev_cb = ui.checkbox("Include reverse cards (definition → word)")

                def _send():
                    dname = name_in.value or ""
                    rev = bool(rev_cb.value)
                    dlg.close()
                    run_in_worker(lambda: model.send_to_anki(deck_name=dname, reverse=rev))

                name_in.on("keydown.enter", lambda _e: _send())
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Cancel", dlg.close)
                    _g2_button("Send", _send, default=True)
            dlg.open()

        def open_preferences_dialog():
            """HIG Preferences: instant-apply Dictionary group + explicit-apply AI credentials + Close."""
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card").style("min-width: 480px;"):
                ui.label("wikt2anki Preferences").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body").style("gap: 18px;"):
                    # Group 1: Dictionary (instant apply)
                    with ui.element("div"):
                        ui.label("Dictionary").classes("g2-group-header")
                        with ui.element("div").classes("g2-group-indent"):
                            dict_status = ui.label("").style("font-size: 12px; color: #565248;")
                            dict_status.set_visibility(False)

                            def _on_dict_change(e):
                                err = model.set_dictionary_mode(offline=(e.value == "offline"))
                                if err:
                                    dict_status.text = err
                                    dict_status.style("color: #990000;")
                                    dict_status.set_visibility(True)
                                    dict_radio.value = "online"
                                else:
                                    dict_status.text = (
                                        f"Using offline database: {model.offline_db_path}"
                                        if model.offline_mode
                                        else "Using online Wiktionary."
                                    )
                                    dict_status.style("color: #565248;")
                                    dict_status.set_visibility(True)

                            dict_radio = ui.radio(
                                {"online": "Online Wiktionary", "offline": "Offline dictionary"},
                                value="offline" if model.offline_mode else "online",
                                on_change=_on_dict_change,
                            )

                    # Group 2: AI Provider (explicit Apply per HIG atomic-settings rule)
                    with ui.element("div"):
                        ui.label("AI Provider").classes("g2-group-header")
                        with ui.element("div").classes("g2-group-indent").style("gap: 6px;"):
                            provider_options = {
                                "commands": "Commands only (no AI)",
                                "claude": "Claude (Anthropic)",
                                "openai": "OpenAI",
                                "gemini": "Gemini (Google)",
                                "openrouter": "OpenRouter",
                                "local": "Local server (Ollama / LM Studio / llama.cpp)",
                            }
                            with ui.element("div").classes("g2-form-row"):
                                ui.label("Provider:").classes("g2-form-label")
                                prov_sel = ui.select(
                                    options=provider_options,
                                    value=model.provider if model.provider in provider_options else "commands",
                                ).classes("g2-input")
                                prov_sel.props("outlined dense borderless")

                            with ui.element("div").classes("g2-form-row"):
                                ui.label("Model:").classes("g2-form-label")
                                model_in = ui.input(
                                    value=model.model_name or "",
                                    placeholder="Default model for provider",
                                ).classes("g2-input")
                                model_in.props("outlined dense borderless")

                            key_row = ui.element("div").classes("g2-form-row")
                            with key_row:
                                ui.label("API key:").classes("g2-form-label")
                                key_in = ui.input(
                                    value="",
                                    placeholder="Leave blank to keep saved key",
                                    password=True,
                                    password_toggle_button=True,
                                ).classes("g2-input")
                                key_in.props("outlined dense borderless")

                            url_row = ui.element("div").classes("g2-form-row")
                            with url_row:
                                ui.label("Server URL:").classes("g2-form-label")
                                url_in = ui.input(
                                    value=model.base_url or "",
                                    placeholder="Auto-discover local server",
                                ).classes("g2-input")
                                url_in.props("outlined dense borderless")

                            ai_feedback = ui.label("").style("font-size: 12px; color: #565248;")
                            ai_feedback.set_visibility(False)

                            def _refresh_fields():
                                pv = prov_sel.value
                                key_row.set_visibility(pv not in ("commands", "local"))
                                url_row.set_visibility(pv == "local")
                                if pv in providers.PROVIDERS and not (model_in.value or "").strip():
                                    default_m = providers.PROVIDERS[pv][1] or ""
                                    model_in.value = default_m
                                if pv not in ("commands", "local"):
                                    saved = model.saved_key_for(pv)
                                    ai_feedback.text = (
                                        "A key is already configured in the environment or .env."
                                        if saved
                                        else "No API key saved for this provider yet."
                                    )
                                    ai_feedback.style("color: #565248;")
                                    ai_feedback.set_visibility(True)
                                else:
                                    ai_feedback.text = ""
                                    ai_feedback.set_visibility(False)

                            prov_sel.on_value_change(lambda _e: _refresh_fields())
                            _refresh_fields()

                            def _list_models():
                                pv = prov_sel.value
                                if pv == "commands":
                                    return
                                ai_feedback.text = "Loading models…"
                                ai_feedback.style("color: #565248;")
                                ai_feedback.set_visibility(True)
                                raw_key = key_in.value or ""
                                raw_url = url_in.value or ""

                                def _fetch():
                                    result = model.list_models_for(pv, api_key=raw_key, base_url=raw_url)
                                    if isinstance(result, str):
                                        ai_feedback.text = result
                                        ai_feedback.style("color: #990000;")
                                    elif result:
                                        model_in.value = result[0][1]
                                        sample = ", ".join(r[1] for r in result[:5])
                                        ai_feedback.text = f"Found {len(result)} model(s): {sample}"
                                        ai_feedback.style("color: #267726;")

                                run_in_worker(_fetch)

                            def _apply_ai():
                                pv = prov_sel.value
                                mv = model_in.value or ""
                                kv = key_in.value or ""
                                uv = url_in.value or ""
                                ai_feedback.text = "Checking connection…"
                                ai_feedback.style("color: #565248;")
                                ai_feedback.set_visibility(True)

                                def _connect():
                                    err = model.configure_ai(
                                        pv,
                                        model=mv or None,
                                        api_key=kv or None,
                                        base_url=uv or None,
                                        save_key=True,
                                    )
                                    if err:
                                        ai_feedback.text = err
                                        ai_feedback.style("color: #990000;")
                                    else:
                                        key_in.value = ""
                                        ai_feedback.text = (
                                            "Using commands only."
                                            if pv == "commands"
                                            else f"Connected to {pv} ({model.model_name})."
                                        )
                                        ai_feedback.style("color: #267726;")
                                    dirty_flag.set()

                                run_in_worker(_connect)

                            with ui.element("div").style("display: flex; justify-content: flex-end; gap: 6px; margin-top: 6px; width: 100%;"):
                                _g2_button("List Models", _list_models)
                                _g2_button("Apply", _apply_ai)

                # HIG: Close button bottom-right, NOT default in instant-apply Preferences.
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Close", dlg.close, default=False)
            dlg.open()

        def open_help_dialog():
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card").style("min-width: 500px;"):
                ui.label("wikt2anki Help").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body"):
                    ui.label(_HELP_TEXT).style(
                        "white-space: pre-wrap; font-family: Monospace, monospace; "
                        "font-size: 12px; user-select: text;"
                    )
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Close", dlg.close, default=True)
            dlg.open()

        def open_about_dialog():
            dlg = ui.dialog()
            with dlg, ui.card().tight().classes("g2-dialog-card"):
                ui.label("About wikt2anki").classes("g2-dialog-titlebar")
                with ui.element("div").classes("g2-dialog-body").style("align-items: center; text-align: center; padding: 18px 12px 12px 12px;"):
                    ui.icon("style").style("font-size: 48px; color: #4B6983;")
                    ui.label("wikt2anki").style("font-size: 18px; font-weight: 700;")
                    ui.label("Build Anki flashcard decks from Wiktionary definitions.").style("font-size: 13px;")
                    ui.label("Desktop interface styled after the GNOME 2 Human Interface Guidelines (2.32).").style(
                        "font-size: 12px; color: #565248;"
                    )
                with ui.element("div").classes("g2-dialog-buttons"):
                    _g2_button("Close", dlg.close, default=True)
            dlg.open()

        def show_prompt_dialog(req: PromptRequest):
            dlg = ui.dialog().props("persistent")
            active_prompt_dialog[0] = dlg

            def _finish(val):
                active_prompt_dialog[0] = None
                dlg.close()
                model.frontend.resolve(req.id, val)

            def _cancel():
                active_prompt_dialog[0] = None
                dlg.close()
                model.frontend.cancel(req.id)

            with dlg, ui.card().tight().classes("g2-dialog-card"):
                if req.kind == "confirm":
                    with ui.element("div").classes("g2-alert-row"):
                        ui.icon("help").style("font-size: 36px; color: #4B6983; flex-shrink: 0;")
                        with ui.element("div").classes("g2-alert-text"):
                            ui.label(req.prompt.rstrip(".")).classes("g2-alert-primary")
                    with ui.element("div").classes("g2-alert-buttons"):
                        _g2_button("Cancel", lambda: _finish(False))
                        _g2_button("OK", lambda: _finish(True), default=True)
                elif req.kind == "ask":
                    ui.label("Input Required").classes("g2-dialog-titlebar")
                    with ui.element("div").classes("g2-dialog-body"):
                        ui.label(req.prompt)
                        entry = ui.input(value=str(req.default or "")).classes("g2-input")
                        entry.props("outlined dense borderless autofocus")
                        entry.on("keydown.enter", lambda _e: _finish(entry.value))
                    with ui.element("div").classes("g2-dialog-buttons"):
                        _g2_button("Cancel", _cancel)
                        _g2_button("OK", lambda: _finish(entry.value), default=True)
                elif req.kind == "choose":
                    ui.label("Choose an Option").classes("g2-dialog-titlebar")
                    with ui.element("div").classes("g2-dialog-body"):
                        ui.label(req.prompt)
                        opts = {i: text for i, text in enumerate(req.options)}
                        radio = ui.radio(opts, value=0 if req.options else None)
                    with ui.element("div").classes("g2-dialog-buttons"):
                        _g2_button("Cancel", _cancel)
                        _g2_button("Choose", lambda: _finish(radio.value), default=True)
                elif req.kind == "choose_many":
                    ui.label("Select Items").classes("g2-dialog-titlebar")
                    checks: list[tuple[int, ui.checkbox]] = []
                    with ui.element("div").classes("g2-dialog-body"):
                        ui.label(req.prompt)
                        with ui.element("div").classes("g2-well").style("max-height: 280px; overflow-y: auto; padding: 6px;"):
                            for i, text in enumerate(req.options):
                                cb = ui.checkbox(text)
                                checks.append((i, cb))
                    with ui.element("div").classes("g2-dialog-buttons"):
                        _g2_button("Cancel", _cancel)
                        _g2_button(
                            "Select",
                            lambda: _finish([i for i, cb in checks if cb.value]),
                            default=True,
                        )
            dlg.open()

        # ── Actions ───────────────────────────────────────────────────────────
        def action_remove():
            if model.selected_key is not None:
                run_in_worker(model.remove_selected)

        def action_new():
            if tools.unsaved:
                _alert_dialog(
                    "warning",
                    f"Save changes to deck {model.deck_name} before starting a new deck?",
                    "If you discard without saving, your recent changes will be lost.",
                    [
                        ("Discard", lambda: model.new_deck(), False),
                        ("Cancel", lambda: None, False),
                        ("Save", lambda: open_save_dialog(on_saved=model.new_deck), True),
                    ],
                )
            else:
                model.new_deck()

        def _finish_quit():
            cleanup()
            if shutdown_cb is not None:
                shutdown_cb()
            else:
                app.shutdown()

        def action_quit():
            if tools.unsaved:
                _alert_dialog(
                    "warning",
                    f"Save changes to deck {model.deck_name} before closing?",
                    "If you close without saving, your recent changes will be lost.",
                    [
                        ("Close without Saving", _finish_quit, False),
                        ("Cancel", lambda: None, False),
                        ("Save", lambda: open_save_dialog(on_saved=_finish_quit), True),
                    ],
                )
            else:
                _finish_quit()

        # ── Keyboard shortcuts (HIG standard bindings) ────────────────────────
        def on_key(e):
            if not e.action.keydown:
                return
            name = str(e.key)
            ctrl = e.modifiers.ctrl or e.modifiers.meta
            shift = e.modifiers.shift
            if ctrl and not shift and name.lower() == "n":
                action_new()
            elif ctrl and not shift and name.lower() == "o":
                open_draft_dialog()
            elif ctrl and not shift and name.lower() == "s":
                open_save_dialog()
            elif ctrl and shift and name.lower() == "s":
                open_save_dialog()
            elif ctrl and not shift and name.lower() == "m":
                open_send_dialog()
            elif ctrl and not shift and name.lower() == "q":
                action_quit()
            elif ctrl and not shift and name.lower() == "z":
                if model.can_undo():
                    run_in_worker(model.undo)
            elif ctrl and shift and name.lower() == "z":
                if model.can_redo():
                    run_in_worker(model.redo)
            elif name == "Delete" and not ctrl and not shift:
                action_remove()
            elif name == "F1":
                open_help_dialog()
            elif name == "Escape" and model.busy:
                model.request_cancel()

        ui.keyboard(on_key=on_key, ignore=("input", "select", "textarea"))

        # ── Periodic UI Sync (safe on NiceGUI event loop) ─────────────────────
        def sync_ui():
            if displaced or not connected or not session_guard.is_owner(client_id):
                return
            dirty_flag.clear()
            title = model.window_title()
            if title != last_title[0]:
                last_title[0] = title
                ui.page_title(title)

            # Menu & toolbar sensitivity / visibility
            has_cards = bool(tools.cards)
            has_sel = model.selected_key is not None and model.selected_key in tools.cards
            mi_undo.set_enabled(model.can_undo())
            mi_redo.set_enabled(model.can_redo())
            mi_remove.set_enabled(has_sel)
            mi_save_as.set_enabled(has_cards)
            mi_export_tsv.set_enabled(has_cards)
            mi_send.set_enabled(has_cards)
            tb_undo.set_enabled(model.can_undo())
            tb_redo.set_enabled(model.can_redo())
            tb_remove.set_enabled(has_sel)
            tb_save.set_enabled(has_cards)
            tb_send.set_enabled(has_cards)
            tb_add.set_enabled(not model.busy)

            if chk_toolbar is not None:
                chk_toolbar.text = "✓" if model.show_toolbar else ""
            if chk_statusbar is not None:
                chk_statusbar.text = "✓" if model.show_statusbar else ""
            if chk_reverse is not None:
                chk_reverse.text = "✓" if model.reverse_preview else ""
            toolbar.set_visibility(model.show_toolbar)
            statusbar.set_visibility(model.show_statusbar)

            # Busy cursor & controls
            if model.busy != last_busy[0]:
                last_busy[0] = model.busy
                send_btn.set_enabled(not model.busy)
                stop_btn.set_visibility(model.busy)
                if client.has_socket_connection:
                    js = (
                        "document.body.classList.add('g2-busy')"
                        if model.busy
                        else "document.body.classList.remove('g2-busy')"
                    )
                    ui.run_javascript(js)

            # Deck table
            rows = model.deck_rows()
            rows_sig = (tuple((r["word"], r["lang"], r["meanings"]) for r in rows), model.selected_key)
            if rows_sig != last_rows_sig[0]:
                last_rows_sig[0] = rows_sig
                deck_tbody.clear()
                with deck_tbody:
                    for row in rows:
                        tr = ui.element("tr")
                        if row["key"] == model.selected_key:
                            tr.classes("g2-selected")
                        tr.on("click", lambda _e, k=row["key"]: model.select_key(k))
                        with tr:
                            with ui.element("td"):
                                ui.label(row["word"])
                            with ui.element("td"):
                                ui.label(row["lang"])
                            with ui.element("td"):
                                ui.label(row["meanings"])

            # Preview iframe
            sel_entry = tools.cards.get(model.selected_key) if model.selected_key else None
            preview_sig = (model.selected_key, sel_entry, model.reverse_preview)
            if preview_sig != last_preview_sig[0]:
                last_preview_sig[0] = preview_sig
                if model.selected_key is not None:
                    direction = "Definition → Word" if model.reverse_preview else "Word → Definition"
                    preview_header.text = f"Card Preview — {model.selected_key[0]} ({direction})"
                else:
                    preview_header.text = "Card Preview"
                preview_frame.props["srcdoc"] = model.preview_html()
                preview_frame.update()

            # Conversation transcript
            if len(model.messages) != last_msg_count[0]:
                last_msg_count[0] = len(model.messages)
                messages_box.clear()
                with messages_box:
                    for msg in model.messages:
                        ui.label(msg.text).classes(f"g2-msg g2-msg-{msg.role}")
                if model.messages and client.has_socket_connection:
                    ui.run_javascript(
                        "const el = document.querySelector('.g2-messages'); if (el) el.scrollTop = el.scrollHeight;"
                    )

            # Statusbar
            parts = model.status_parts()
            st_cards.text = parts["cards"]
            st_unsaved.text = parts["unsaved"]
            st_unsaved.set_visibility(bool(parts["unsaved"]))
            st_dict.text = parts["dictionary"]
            st_ai.text = parts["ai"]
            st_activity.text = parts["activity"]
            st_activity.set_visibility(bool(parts["activity"]))

            # Drain any pending runtime prompt dialogs from worker threads
            if active_prompt_dialog[0] is None:
                try:
                    req = prompt_queue.get_nowait()
                except queue.Empty:
                    pass
                else:
                    show_prompt_dialog(req)

        sync_timer_ref[0] = ui.timer(0.1, sync_ui, active=False)

    return root_page


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.offline and not os.path.exists(args.offline):
        print(
            f"Offline database not found at {args.offline}. "
            "Download a language first: python run.py dictionary download es",
            file=sys.stderr,
        )
        sys.exit(2)

    router_out = wikt_ui.OutputRouter.install("stdout")
    router_err = wikt_ui.OutputRouter.install("stderr")
    app.on_shutdown(lambda: (router_out.uninstall(), router_err.uninstall()))

    def make_model() -> GuiModel:
        return GuiModel(
            offline_db=args.offline,
            no_web=args.no_web,
            no_draft=args.no_draft,
            no_log=args.no_log,
            legacy_guid_lang=args.legacy_guid_lang,
        )

    host = "127.0.0.1"
    port = find_free_port(host)
    title = "Unsaved Deck - wikt2anki"
    root = create_root_page(make_model, _DEFAULT_GUARD)

    want_native = not args.browser
    if want_native:
        reason = check_native_available()
        if reason is not None:
            print(f"Native window unavailable: {reason} Falling back to browser mode.", file=sys.stderr)
            want_native = False

    if want_native:
        try:
            ui.run(
                root,
                native=True,
                reload=False,
                host=host,
                port=port,
                title=title,
                window_size=(1100, 700),
                show=False,
            )
            return
        except Exception as exc:
            print(
                f"Native window failed to start ({exc}). Falling back to browser mode.",
                file=sys.stderr,
            )

    url = f"http://{host}:{port}"
    print(f"Opening wikt2anki GUI in browser at {url}", file=sys.stderr)
    app.on_startup(lambda: webbrowser.open(url))
    ui.run(
        root,
        native=False,
        reload=False,
        host=host,
        port=port,
        title=title,
        show=False,
    )


if __name__ == "__main__":
    main()
