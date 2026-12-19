"""Framework-free view-model and concurrency helpers for the wikt2anki GUI.

No NiceGUI or Qt imports live here so the entire state machine, command runner,
card preview HTML builder, single-client guard, and runtime prompt bridge can
be tested directly with ``unittest``.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, closing
import contextvars
from dataclasses import dataclass, field
import html
import os
from pathlib import Path
import sqlite3
import threading
import uuid
from typing import Callable

from .. import paths, ui
from ..cards import CARD_CSS, CardEntry, format_source, word_model_templates
from ..chat import app as chat_app, auth, history, local, models as chat_models, providers, tools, transcript
from ..chat.commands import run_command, send_to_anki as _send_to_anki
from ..chat.compaction import ContextBudget, ContextTooLarge, configure_threshold, load_threshold
from ..chat.drafts import Draft
from ..chat.edits import EditHistory


DEFAULT_DECK_NAME = "Unsaved Deck"
APP_NAME = "wikt2anki"


class SessionGuard:
    """Ensure only one GUI client owns the module-level deck state at a time."""

    def __init__(self):
        self._lock = threading.Lock()
        self._owner: str | None = None
        self._displace_callbacks: dict[str, Callable[[], object]] = {}

    def try_acquire(self, client_id: str) -> bool:
        with self._lock:
            if self._owner is None or self._owner == client_id:
                self._owner = client_id
                return True
            return False

    def claim(
        self,
        client_id: str,
        on_displaced: Callable[[], object] | None = None,
    ) -> str | None:
        """Claim ownership for ``client_id``; newest window wins and displaces the previous owner.

        Returns the displaced client ID, or ``None`` if no other client owned the session.
        The previous owner's callback runs outside the lock so it may safely inspect the guard.
        """
        with self._lock:
            prev = self._owner
            if prev is not None and prev != client_id:
                prev_cb = self._displace_callbacks.pop(prev, None)
            else:
                prev = None
                prev_cb = None
            self._owner = client_id
            if on_displaced is not None:
                self._displace_callbacks[client_id] = on_displaced
            else:
                self._displace_callbacks.pop(client_id, None)
        if prev_cb is not None:
            prev_cb()
        return prev

    def release(self, client_id: str) -> None:
        with self._lock:
            self._displace_callbacks.pop(client_id, None)
            if self._owner == client_id:
                self._owner = None

    def is_owner(self, client_id: str) -> bool:
        with self._lock:
            return self._owner == client_id

    def is_held_by_other(self, client_id: str) -> bool:
        with self._lock:
            return self._owner is not None and self._owner != client_id

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner


@dataclass
class PromptRequest:
    """A runtime prompt sent from a worker thread to the GUI."""

    id: str
    kind: str  # "ask" | "choose" | "confirm" | "choose_many"
    prompt: str
    default: str | bool | None = None
    options: list[str] = field(default_factory=list)
    page_size: int = 15
    _event: threading.Event = field(default_factory=threading.Event, repr=False)
    _answered: bool = field(default=False, repr=False)
    _value: object = field(default=None, repr=False)
    _cancelled: bool = field(default=False, repr=False)


class GuiFrontend:
    """``wikt2anki.ui`` frontend that pauses worker threads until the GUI answers."""

    def __init__(self, on_request: Callable[[PromptRequest], object] | None = None):
        self.on_request = on_request
        self._lock = threading.Lock()
        self._pending: dict[str, PromptRequest] = {}
        self._has_pending = threading.Event()

    def _enqueue(self, request: PromptRequest) -> PromptRequest:
        with self._lock:
            self._pending[request.id] = request
            self._has_pending.set()
        if self.on_request is not None:
            self.on_request(request)
        request._event.wait()
        with self._lock:
            self._pending.pop(request.id, None)
            if not self._pending:
                self._has_pending.clear()
        return request

    def pending_requests(self) -> list[PromptRequest]:
        with self._lock:
            return list(self._pending.values())

    def wait_for_pending(self, timeout: float | None = None) -> bool:
        return self._has_pending.wait(timeout=timeout)

    def resolve(self, request_id: str, value: object) -> bool:
        with self._lock:
            req = self._pending.get(request_id)
            if req is None or req._answered:
                return False
            req._value = value
            req._answered = True
            req._event.set()
            return True

    def cancel(self, request_id: str) -> bool:
        with self._lock:
            req = self._pending.get(request_id)
            if req is None or req._answered:
                return False
            req._cancelled = True
            req._answered = True
            req._event.set()
            return True

    def cancel_all(self) -> None:
        with self._lock:
            reqs = list(self._pending.values())
            for req in reqs:
                if not req._answered:
                    req._cancelled = True
                    req._answered = True
                    req._event.set()
            self._pending.clear()
            self._has_pending.clear()

    def ask(self, prompt: str, default: str | None = None) -> str | None:
        req = PromptRequest(id=uuid.uuid4().hex, kind="ask", prompt=prompt, default=default)
        self._enqueue(req)
        if req._cancelled or req._value is None:
            return None
        text = str(req._value).strip()
        if not text and default is not None:
            return default
        return text

    def choose(self, prompt: str, options: list[str]) -> int | None:
        req = PromptRequest(id=uuid.uuid4().hex, kind="choose", prompt=prompt, options=list(options))
        self._enqueue(req)
        if req._cancelled or req._value is None:
            return None
        idx = int(req._value)
        return idx if 0 <= idx < len(options) else None

    def confirm(self, prompt: str, default: bool = False) -> bool:
        req = PromptRequest(id=uuid.uuid4().hex, kind="confirm", prompt=prompt, default=bool(default))
        self._enqueue(req)
        if req._cancelled or req._value is None:
            return False
        return bool(req._value)

    def choose_many(self, prompt: str, options: list[str], page_size: int = 15) -> list[int] | None:
        req = PromptRequest(
            id=uuid.uuid4().hex,
            kind="choose_many",
            prompt=prompt,
            options=list(options),
            page_size=max(1, page_size),
        )
        self._enqueue(req)
        if req._cancelled or req._value is None:
            return None
        picked = [int(i) for i in req._value if 0 <= int(i) < len(options)]
        return picked or None


@dataclass(frozen=True)
class ChatMessage:
    role: str  # "user" | "assistant" | "output" | "error" | "info"
    text: str


def _render_template(template: str, fields: dict[str, str], front_side: str = "") -> str:
    rendered = template.replace("{{FrontSide}}", front_side)
    source = fields.get("Source", "")
    if source:
        rendered = rendered.replace("{{#Source}}", "").replace("{{/Source}}", "")
    else:
        import re
        rendered = re.sub(r"\{\{#Source\}\}.*?\{\{/Source\}\}", "", rendered, flags=re.S)
    for name, value in fields.items():
        rendered = rendered.replace("{{" + name + "}}", value)
    return rendered


def build_card_preview_html(
    key: tuple[str, str] | None,
    entry: CardEntry | None,
    *,
    reverse: bool = False,
) -> str:
    """Build a standalone HTML document for a sandboxed ``<iframe srcdoc>``."""
    if key is None or entry is None:
        body = (
            "<div class='card' style='color:#57606a;font-size:14px;text-align:center;"
            "padding:2rem 1rem;'>No card selected.</div>"
        )
    else:
        word, lang = key
        front = html.escape(word)
        definition_html = entry.back_html()
        source_html = format_source(entry.source)
        if entry.pronunciation:
            source_html += entry.pronunciation.answer_html()
        fields = {
            "Word": front,
            "Definition": definition_html,
            "Source": source_html,
        }
        templates = word_model_templates(reverse=reverse)
        chosen = templates[1] if reverse else templates[0]
        front_html = _render_template(chosen["qfmt"], fields)
        back_html = _render_template(chosen["afmt"], fields, front_side=front_html)
        direction_label = "Definition → Word" if reverse else "Word → Definition"
        meta = (
            f"<div class='meta' style='margin-bottom:0.5rem;display:flex;"
            f"justify-content:space-between;'>"
            f"<span>{html.escape(direction_label)}</span>"
            f"<span>{html.escape(lang)}</span></div>"
        )
        cloze_note = ""
        if entry.clozes:
            items = "".join(f"<li>{html.escape(c.question())}</li>" for c in entry.clozes)
            cloze_note = (
                "<div class='source'><strong>Cloze cards</strong>"
                f"<ol>{items}</ol></div>"
            )
        body = (
            f"<div class='card'>{meta}"
            f"<div class='meta' style='text-transform:uppercase;letter-spacing:0.06em;"
            f"margin-bottom:0.25rem;'>Front</div>"
            f"<div style='padding:0.5rem 0.75rem;border:1px solid #d0d7de;"
            f"background:#fafbfc;margin-bottom:0.9rem;'>{front_html}</div>"
            f"<div class='meta' style='text-transform:uppercase;letter-spacing:0.06em;"
            f"margin-bottom:0.25rem;'>Back</div>"
            f"<div style='padding:0.5rem 0.75rem;border:1px solid #d0d7de;'>"
            f"{back_html}{cloze_note}</div>"
            f"</div>"
        )

    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>"
        "html,body{margin:0;padding:8px;background:#ffffff;color:#1f2328;}"
        f"{CARD_CSS}"
        ".card{max-width:none;padding:0.75rem 1rem;}"
        "</style></head><body>"
        f"{body}</body></html>"
    )


def list_saved_drafts(data_dir: str | Path) -> list[tuple[str, int, int, str]]:
    """Return ``[(draft_id, card_count, updated_ns, lang), ...]`` newest first."""
    db_path = Path(data_dir, "drafts.sqlite3")
    if not db_path.is_file():
        return []
    try:
        # `with connect()` only commits; close too, or Windows keeps the file locked.
        with closing(sqlite3.connect(db_path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='drafts'").fetchone():
                return []
            rows = db.execute(
                "SELECT d.id, COUNT(c.word), d.updated, d.lang "
                "FROM drafts d LEFT JOIN cards c ON c.draft = d.id "
                "GROUP BY d.id ORDER BY d.updated DESC LIMIT 25"
            ).fetchall()
            return [(r[0], int(r[1]), int(r[2] or 0), str(r[3] or "en")) for r in rows]
    except (OSError, sqlite3.Error):
        return []


class GuiModel:
    """Framework-free controller/view-model for the wikt2anki desktop GUI."""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        env_file: str | Path | None = None,
        offline_db: str | None = None,
        no_web: bool = False,
        no_draft: bool = False,
        no_log: bool = False,
        legacy_guid_lang: str | None = None,
        on_change: Callable[[], object] | None = None,
        on_prompt: Callable[[PromptRequest], object] | None = None,
    ):
        self.data_dir = Path(data_dir) if data_dir is not None else Path(paths.DATA_DIR)
        self.env_file = Path(env_file) if env_file is not None else Path(paths.ENV_FILE)
        self.no_web = bool(no_web)
        self.no_draft = bool(no_draft)
        self.no_log = bool(no_log)
        self.legacy_guid_lang = legacy_guid_lang or "en"
        self.on_change = on_change

        self.deck_name: str = DEFAULT_DECK_NAME
        self.saved_path: str | None = None
        self.selected_key: tuple[str, str] | None = None
        self.reverse_preview: bool = False
        self.show_toolbar: bool = True
        self.show_statusbar: bool = True
        self.busy: bool = False
        self.busy_label: str = ""

        self.edits = EditHistory()
        self.messages: list[ChatMessage] = []
        self.ai_messages: list[dict] = []
        self.previous_chats = history.ChatHistory(str(self.data_dir))
        self.tool_list, self.system_prompt = chat_app.build_tools(self.no_web)
        self.active_tools = [*self.tool_list, *self.previous_chats.tools]
        self.frontend = GuiFrontend(on_request=on_prompt)

        self.provider: str = "commands"
        self.model_name: str | None = None
        self.base_url: str | None = None
        self.api = None
        self.client = None
        self.run_turn = None
        self.budget: ContextBudget | None = None
        self.pending_context: str | None = None
        self.interrupted_changes: bool = False
        self.changed_by_user: bool = False

        self.offline_db_path: str = offline_db or paths.DEFAULT_DB
        tools.offline_db = offline_db
        self._session_stack: ExitStack | None = None
        self._session_ctx: contextvars.Context | None = None
        self._lock = threading.RLock()
        self._cancel_requested = threading.Event()
        self._from_dotenv = auth.load_env(str(self.env_file))

    @property
    def ai_configured(self) -> bool:
        return self.run_turn is not None

    @property
    def offline_mode(self) -> bool:
        return bool(tools.offline_db)

    def _notify(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def _append_message(self, role: str, text: str) -> None:
        cleaned = text.rstrip("\n")
        if not cleaned.strip():
            return
        with self._lock:
            self.messages.append(ChatMessage(role=role, text=cleaned))
        self._notify()

    def _sync_selection(self) -> None:
        if self.selected_key is not None and self.selected_key not in tools.cards:
            self.selected_key = None

    def window_title(self) -> str:
        prefix = "*" if tools.unsaved else ""
        name = self.deck_name or DEFAULT_DECK_NAME
        return f"{prefix}{name} - {APP_NAME}"

    def status_parts(self) -> dict[str, str]:
        count = len(tools.cards)
        cards_label = f"{count} card" if count == 1 else f"{count} cards"
        if self.ai_configured:
            if self.provider == "local" and self.base_url:
                server = local.server_for(self.base_url).name
                label = "local" if server == "Custom" else server
            else:
                label = self.provider
            ai_label = f"{label}: {self.model_name}" if self.model_name else label
        else:
            ai_label = "Commands only"
        return {
            "cards": cards_label,
            "unsaved": "Unsaved" if tools.unsaved else "",
            "dictionary": "Offline" if self.offline_mode else "Online",
            "ai": ai_label,
            "activity": self.busy_label if self.busy else "",
        }

    def status_text(self) -> str:
        parts = self.status_parts()
        ordered = [parts["cards"], parts["unsaved"], parts["dictionary"], parts["ai"], parts["activity"]]
        return " | ".join(p for p in ordered if p)

    def deck_rows(self) -> list[dict]:
        rows = []
        for (word, lang), entry in tools.cards.items():
            included = entry.included_definitions()
            rows.append({
                "id": f"{lang}\x00{word}",
                "key": (word, lang),
                "word": word,
                "lang": lang,
                "meanings": str(len(included)),
            })
        return rows

    def select_key(self, key: tuple[str, str] | None) -> None:
        if key is not None and key not in tools.cards:
            self.selected_key = None
        else:
            self.selected_key = key
        self._notify()

    def preview_html(self, key: tuple[str, str] | None = None, reverse: bool | None = None) -> str:
        target_key = self.selected_key if key is None else key
        entry = tools.cards.get(target_key) if target_key is not None else None
        use_reverse = self.reverse_preview if reverse is None else reverse
        return build_card_preview_html(target_key, entry, reverse=use_reverse)

    def can_undo(self) -> bool:
        return bool(self.edits.past)

    def can_redo(self) -> bool:
        return bool(self.edits.future)

    def set_toolbar_visible(self, visible: bool) -> None:
        self.show_toolbar = bool(visible)
        self._notify()

    def set_statusbar_visible(self, visible: bool) -> None:
        self.show_statusbar = bool(visible)
        self._notify()

    def set_reverse_preview(self, reverse: bool) -> None:
        self.reverse_preview = bool(reverse)
        self._notify()

    def set_dictionary_mode(self, offline: bool, db_path: str | None = None) -> str | None:
        if offline:
            chosen = db_path or self.offline_db_path or paths.DEFAULT_DB
            if not os.path.exists(chosen):
                return (
                    f"Offline database not found at {chosen}. "
                    "Download a language first with: python run.py dictionary download es"
                )
            self.offline_db_path = chosen
            tools.offline_db = chosen
        else:
            tools.offline_db = None
        self._notify()
        return None

    def start_session(self) -> None:
        with self._lock:
            if self._session_stack is not None:
                return
            ctx = contextvars.copy_context()
            stack = ExitStack()
            self._session_stack = stack
            self._session_ctx = ctx
        args = argparse.Namespace(
            no_draft=self.no_draft,
            resume=None,
            legacy_guid_lang=self.legacy_guid_lang,
            no_log=self.no_log,
        )

        def _enter() -> None:
            prev_data_dir = chat_app.DATA_DIR
            chat_app.DATA_DIR = str(self.data_dir)
            try:
                with ui.capture_output(lambda _text: None):
                    stack.enter_context(chat_app.session(args, self.client, interactive=False))
            finally:
                chat_app.DATA_DIR = prev_data_dir
            self.previous_chats = history.ChatHistory(str(self.data_dir))
            self.active_tools = [*self.tool_list, *self.previous_chats.tools]
            tools.recent_saves.clear()
            tools.last_export = None if tools.unsaved else tools.cards.copy()
            self.changed_by_user = bool(tools.cards)
            transcript.record(
                "session_start",
                provider=self.provider,
                model=self.model_name,
                offline=self.offline_mode,
                web=any(t in tools.WEB_TOOLS for t in self.tool_list),
                deck_words=len(tools.cards),
                frontend="gui",
            )

        try:
            ctx.run(_enter)
        except Exception:
            with self._lock:
                self._session_stack = None
                self._session_ctx = None
            raise
        self._notify()

    def copy_session_context(self) -> contextvars.Context:
        """Return a fresh copy of the active session context (including transcript)."""
        with self._lock:
            ctx = self._session_ctx
        if ctx is not None:
            return ctx.run(contextvars.copy_context)
        return contextvars.copy_context()

    def end_session(self) -> None:
        self.frontend.cancel_all()
        with self._lock:
            stack, self._session_stack = self._session_stack, None
            ctx, self._session_ctx = self._session_ctx, None
        if stack is not None:
            if ctx is not None:
                ctx.run(stack.close)
            else:
                stack.close()

    def latest_draft(self) -> tuple[str, int] | None:
        if self.no_draft or tools.draft is None:
            return None
        latest = tools.draft.latest()
        if not latest:
            return None
        draft_id = latest[0]
        rows = list_saved_drafts(self.data_dir)
        count = next((r[1] for r in rows if r[0] == draft_id), 0)
        return draft_id, count

    def saved_drafts(self) -> list[tuple[str, int, int, str]]:
        return list_saved_drafts(self.data_dir)

    def resume_draft(self, draft_id: str) -> bool:
        draft = tools.draft or Draft(str(self.data_dir))
        try:
            count = chat_app.restore_draft(draft, draft_id, self.legacy_guid_lang)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            self._append_message("error", f"Couldn't read the draft: {exc}")
            return False
        tools.draft = draft
        tools.last_export = None if tools.unsaved else tools.cards.copy()
        self.changed_by_user = bool(tools.cards)
        self.edits = EditHistory()
        self._sync_selection()
        if self.selected_key is None and tools.cards:
            self.selected_key = next(iter(tools.cards))
        self._append_message("info", f"Resumed {count} word(s) from saved draft.")
        self._notify()
        return True

    def new_deck(self) -> None:
        tools.cards.clear()
        tools.last_lang = "en"
        tools.unsaved = False
        tools.last_export = None
        tools.recent_saves.clear()
        self.deck_name = DEFAULT_DECK_NAME
        self.saved_path = None
        self.selected_key = None
        self.edits = EditHistory()
        self.ai_messages.clear()
        self.pending_context = None
        self.interrupted_changes = False
        self.changed_by_user = False
        if self.budget is not None:
            self.budget.reset_usage()
        with self._lock:
            self.messages.clear()
        self._append_message("info", "Started a new deck.")
        self._notify()

    def _run_captured(self, fn: Callable[[], object]) -> str:
        chunks: list[str] = []

        def sink(text: str) -> None:
            chunks.append(text)

        with ui.frontend(self.frontend), ui.capture_output(sink):
            fn()
        return "".join(chunks)

    def _emit_captured(self, text: str, default_role: str = "output") -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        lines = []
        for raw_line in cleaned.splitlines():
            line = raw_line.rstrip()
            if line.startswith("ai> "):
                if lines:
                    self._append_message(default_role, "\n".join(lines))
                    lines = []
                self._append_message("assistant", line[4:])
            else:
                lines.append(line)
        if lines:
            self._append_message(default_role, "\n".join(lines))

    def _set_busy(self, busy: bool, label: str = "") -> None:
        self.busy = busy
        self.busy_label = label if busy else ""
        self._notify()

    def request_cancel(self) -> None:
        self._cancel_requested.set()
        self.frontend.cancel_all()

    def undo(self) -> bool:
        out = self._run_captured(lambda: self.edits.apply("/undo"))
        changed = out.startswith("Undid")
        self.changed_by_user = self.changed_by_user or changed
        self._sync_selection()
        self._emit_captured(out, "info")
        self._notify()
        return changed

    def redo(self) -> bool:
        out = self._run_captured(lambda: self.edits.apply("/redo"))
        changed = out.startswith("Redid")
        self.changed_by_user = self.changed_by_user or changed
        self._sync_selection()
        self._emit_captured(out, "info")
        self._notify()
        return changed

    def remove_selected(self) -> bool:
        if self.selected_key is None or self.selected_key not in tools.cards:
            return False
        word, lang = self.selected_key
        before = tools.cards.copy()
        self._set_busy(True, f"Removing {word}…")
        try:
            out = self._run_captured(lambda: print(tools.remove_words.call({"words": [word], "lang": lang})))
            changed = self.edits.record(before)
            self.changed_by_user = self.changed_by_user or changed
            self._sync_selection()
            self._emit_captured(out, "output")
            return changed
        finally:
            self._set_busy(False)

    def add_words(self, words_text: str, lang: str = "") -> None:
        cleaned = words_text.strip()
        if not cleaned:
            return
        prefix = f"{lang.strip()}: " if lang.strip() else ""
        self.handle_input(f"/add {prefix}{cleaned}")

    def save_apkg(self, filename: str, deck_name: str | None = None, reverse: bool = False) -> str:
        target_name = (deck_name or "").strip() or (
            "Wiktionary Vocabulary" if self.deck_name == DEFAULT_DECK_NAME else self.deck_name
        )
        out_file = filename.strip()
        if not out_file.endswith(".apkg"):
            out_file += ".apkg"
        self._set_busy(True, f"Saving {out_file}…")
        try:
            out = self._run_captured(
                lambda: print(tools.save_deck.call({
                    "deck_name": target_name,
                    "filename": out_file,
                    "reverse": bool(reverse),
                }))
            )
            if "Saved " in out and not tools.unsaved:
                self.deck_name = target_name
                self.saved_path = os.path.abspath(os.path.basename(out_file))
            self._emit_captured(out, "output")
            return out
        except Exception as exc:
            msg = f"Save failed: {exc}. Your deck is still in memory."
            self._append_message("error", msg)
            return msg
        finally:
            self._set_busy(False)

    def export_tsv(self, filename: str) -> str:
        out_file = filename.strip()
        if not out_file.endswith(".tsv"):
            out_file += ".tsv"
        self._set_busy(True, f"Exporting {out_file}…")
        try:
            out = self._run_captured(
                lambda: print(tools.save_deck.call({
                    "filename": out_file,
                    "reverse": False,
                }))
            )
            self._emit_captured(out, "output")
            return out
        except Exception as exc:
            msg = f"Export failed: {exc}. Your deck is still in memory."
            self._append_message("error", msg)
            return msg
        finally:
            self._set_busy(False)

    def send_to_anki(self, deck_name: str | None = None, reverse: bool = False) -> str:
        target_name = (deck_name or "").strip() or (
            "Wiktionary Vocabulary" if self.deck_name == DEFAULT_DECK_NAME else self.deck_name
        )
        arg = f"--reverse {target_name}" if reverse else target_name
        self._set_busy(True, f"Sending to Anki ({target_name})…")
        try:
            out = self._run_captured(lambda: _send_to_anki(arg))
            self._emit_captured(out, "output")
            return out
        except Exception as exc:
            msg = f"Send failed: {exc}. Your deck is still in memory."
            self._append_message("error", msg)
            return msg
        finally:
            self._set_busy(False)

    def handle_input(self, raw_text: str) -> None:
        text = raw_text.strip()
        if not text:
            return
        self._cancel_requested.clear()
        self._append_message("user", text)
        transcript.record("user", text=text, deck_words=len(tools.cards))
        command, _, selector = text.partition(" ")
        commands_only = not self.ai_configured

        if commands_only and (not text.startswith("/") or command in ("/continue", "/auto", "/autocompact")):
            self._append_message(
                "info",
                "Commands only. Type /help for commands or configure an AI provider in Edit → Preferences.",
            )
            return

        if command == "/autocompact":
            out = self._run_captured(lambda: configure_threshold(self.budget, selector.strip(), str(self.data_dir)))
            self._emit_captured(out, "info")
            return

        if command == "/clear":
            if selector:
                self._append_message("info", "Use /clear by itself to erase this chat.")
                return
            self.ai_messages.clear()
            self.previous_chats.reset()
            if self.budget is not None:
                self.budget.reset_usage()
            self.pending_context = None
            self.interrupted_changes = False
            self.changed_by_user = bool(tools.cards)
            tools.recent_saves.clear()
            with self._lock:
                self.messages.clear()
            try:
                transcript.clear()
            except OSError as exc:
                self._append_message(
                    "error",
                    f"Cleared model context, but couldn't erase this chat's saved history. {exc}",
                )
            else:
                transcript.record(
                    "session_start",
                    provider=self.provider,
                    model=self.model_name,
                    offline=self.offline_mode,
                    web=any(t in tools.WEB_TOOLS for t in self.tool_list),
                    deck_words=len(tools.cards),
                    frontend="gui",
                )
                self._append_message("info", "Cleared this chat's context and history. Your deck is still available.")
            return

        if command in ("/history", "/continue"):
            try:
                if command == "/history":
                    self._append_message("output", self.previous_chats.listing())
                    return
                excerpt = self.previous_chats.select(selector.strip())
            except (OSError, ValueError) as exc:
                self._append_message("error", f"Couldn't read the previous chat: {exc}")
                return
            source = self.previous_chats.selected.name
            self._append_message("info", f"Continuing from {source}.")
            self.pending_context = f"Previous conversation ({source}):\n{excerpt}"
            transcript.record("history_context", source=source, text=excerpt)
            text = "Summarize where we left off and identify the next step."

        if text.startswith("/"):
            moving = command in ("/undo", "/redo")
            cards_before = None if moving else tools.cards.copy()
            self._set_busy(True, f"Running {command}…")
            try:
                def _exec():
                    with transcript.command_output():
                        if moving:
                            if selector:
                                print(f"Usage: {command}")
                            else:
                                self.changed_by_user = self.edits.apply(command) or self.changed_by_user
                        else:
                            run_command(text, commands_only=commands_only)

                out = self._run_captured(_exec)
                self._emit_captured(out, "output")
            except (Exception, KeyboardInterrupt) as exc:
                transcript.error(exc)
                self._append_message(
                    "error",
                    f"Command failed: {str(exc) or type(exc).__name__}. Your deck is still in memory.",
                )
            else:
                transcript.record("command_done", deck_words=len(tools.cards))
            finally:
                if not moving and cards_before is not None:
                    self.changed_by_user = self.edits.record(cards_before) or self.changed_by_user
                self._sync_selection()
                self._set_busy(False)
            return

        # Plain-text AI turn
        cards_before = dict(tools.cards)
        content = text
        if self.interrupted_changes or tools.recent_saves or self.changed_by_user:
            prefix = "Previous turn interrupted. " if self.interrupted_changes else ""
            if self.changed_by_user:
                prefix += "The user changed the deck with commands. "
            content = f"{prefix}{tools.recovery_note()}\n\n{text}"
        if self.pending_context:
            content = f"{self.pending_context}\n\nCurrent session: {tools.recovery_note()}\n\n{text}"
        turn_messages = [*self.ai_messages, {"role": "user", "content": content}]
        self._set_busy(True, "Waiting for AI reply…")
        edited = False
        try:
            if self.budget is not None:
                self.budget.retries = 0
            out = self._run_captured(
                lambda: self.run_turn(
                    self.client, self.model_name, turn_messages, self.active_tools, self.system_prompt, self.budget
                )
            )
            self._emit_captured(out, "assistant")
        except ContextTooLarge as exc:
            transcript.error(exc)
            self._append_message("error", str(exc))
        except KeyboardInterrupt:
            transcript.record("interrupted", deck_words=len(tools.cards))
            self._append_message("info", "(interrupted)")
        except Exception as exc:
            transcript.error(exc)
            self._append_message("error", self._format_provider_error(exc))
        else:
            self.ai_messages = turn_messages
            self.pending_context = None
            self.interrupted_changes = self.changed_by_user = False
            tools.recent_saves.clear()
            return
        finally:
            edited = self.edits.record(cards_before)
            self._sync_selection()
            self._set_busy(False)
        self.interrupted_changes = self.interrupted_changes or edited or bool(tools.recent_saves)

    def _format_provider_error(self, exc: Exception) -> str:
        if self.api is not None:
            if isinstance(exc, self.api.AuthenticationError):
                return "Your API key was rejected. Open Edit → Preferences to update it."
            if isinstance(exc, self.api.RateLimitError):
                extra = (
                    " Free OpenRouter models have per-minute and daily limits."
                    if self.provider == "openrouter"
                    else ""
                )
                return f"Rate-limited by the API. Wait a moment and try again.{extra}"
            if isinstance(exc, self.api.NotFoundError):
                return f"Model or endpoint not found ({getattr(exc, 'message', exc)}). Try a different model."
            if isinstance(exc, self.api.APIStatusError):
                return f"API error ({getattr(exc, 'status_code', '?')}): {getattr(exc, 'message', exc)}"
            if isinstance(exc, self.api.APIConnectionError):
                if self.provider == "local" and self.client is not None:
                    return local.server_down(str(self.client.base_url))
                return "Couldn't reach the API. Check your internet connection."
        return f"Unexpected error: {type(exc).__name__}: {exc}"

    def saved_key_for(self, provider: str) -> str:
        env_var = providers.PROVIDERS.get(provider, (None, None))[0]
        return os.environ.get(env_var, "") if env_var else ""

    def list_models_for(self, provider: str, api_key: str | None = None, base_url: str | None = None):
        """Return list of (label, value) pairs, or an error string."""
        if provider == "local":
            found = local.discover([base_url] if base_url else [])
            choices = []
            for server in found:
                if server.running and server.models:
                    for model_id, loaded in server.models:
                        suffix = " (loaded)" if loaded else ""
                        choices.append((f"{server.server.name}: {model_id}{suffix}", f"{server.server.url}||{model_id}"))
            return choices or local.not_running(found)
        env_var = providers.PROVIDERS[provider][0]
        key = (api_key or "").strip() or os.environ.get(env_var, "")
        if not key:
            return f"Enter a {provider} API key first."
        api, client, _ = providers.make_client(provider, key)
        return chat_models.cloud_model_choices(api, client, provider)

    def configure_ai(
        self,
        provider: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        save_key: bool = True,
    ) -> str | None:
        """Connect and validate an AI provider. Returns an error string or None on success."""
        if provider == "commands":
            self.provider = "commands"
            self.model_name = None
            self.base_url = None
            self.api = self.client = self.run_turn = self.budget = None
            self._notify()
            return None

        if provider not in providers.PROVIDERS:
            return f"Unknown provider: {provider}"

        if provider == "local":
            if model and "||" in model:
                base_url, model = model.split("||", 1)
            resolved_url = (base_url or "").strip()
            resolved_model = (model or "").strip()
            if not resolved_url:
                found = local.discover()
                choice = local.pick(found, resolved_model or None)
                if not choice:
                    return local.not_running(found)
                resolved_url, resolved_model = choice
            elif not resolved_model:
                try:
                    available = local.list_models(resolved_url)
                except Exception:
                    return local.server_down(resolved_url)
                if not available:
                    return f"The server at {resolved_url} has no models. Download one first."
                resolved_model = available[0][0]
            api, client, run_turn = providers.make_client("local", None, resolved_url)
            try:
                problem = providers.check_key(api, client)
            except RuntimeError as exc:
                return str(exc)
            if problem is not None:
                return problem
            self.base_url = resolved_url
            key_to_save = None
        else:
            env_var, default_model = providers.PROVIDERS[provider]
            key = (api_key or "").strip() or os.environ.get(env_var, "")
            if not key:
                return f"Please enter a {provider} API key."
            api, client, run_turn = providers.make_client(provider, key)
            try:
                problem = providers.check_key(api, client)
            except RuntimeError as exc:
                return str(exc)
            if problem is not None:
                return problem
            resolved_model = (model or "").strip() or default_model
            self.base_url = None
            key_to_save = (env_var, key) if save_key and api_key and api_key.strip() else None

        if key_to_save is not None:
            env_var, key = key_to_save
            auth.save_env(env_var, key, str(self.env_file))
            os.environ[env_var] = key

        self.api = api
        self.client = client
        self.run_turn = run_turn
        self.provider = provider
        self.model_name = resolved_model
        self.budget = ContextBudget(client, self.system_prompt, self.active_tools, provider=provider, model=resolved_model)
        self.budget.percent = load_threshold(str(self.data_dir))
        self._append_message("info", f"Connected to {provider} ({resolved_model}).")
        self._notify()
        return None
