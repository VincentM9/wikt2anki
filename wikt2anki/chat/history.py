"""Read a user-selected transcript as historical context for a chat provider."""

import json
import re
import sys
from pathlib import Path

from anthropic import beta_tool

from . import transcript

PAGE = 6000
# These shortcuts attach context up front, including for models that hesitate to call tools.
_HISTORY = re.compile(r"\b(?:chat[ -]+logs?|(?:last|previous|earlier|prior|past|saved)"
                      r"\s+(?:chat|conversation|session)s?)\b", re.I)
_ACTION = re.compile(r"^\s*(?:(?:okay|ok|please)[, ]+)*(?:(?:can|could|would) you (?:please )?)?"
                     r"(?:continue|resume|read|recall|summarize|check|look|use|pick up|"
                     r"remember|review|search|find)\b", re.I)
_NEGATED = re.compile(r"\b(?:don['’]t|do not|never|without)\s+(?:\w+\s+){0,2}"
                      r"(?:read|load|open|use|check|consult|look|access|search|continue|resume)\b", re.I)


def wants_latest(text):
    return bool(not text.startswith("/") and _HISTORY.search(text) and _ACTION.search(text)
                and not _NEGATED.search(text))


def logs(data_dir, current):
    folder = (Path(data_dir) / "chat-logs").resolve()
    current = current.resolve() if current else None
    return sorted((p for p in folder.glob("chat-*.jsonl")
                   if p != current and not p.is_symlink() and p.is_file()),
                  key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


def events(path):
    with path.open("rb") as file:
        for line in file:
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue  # A session can end in the middle of a write.
            if isinstance(row, dict):
                yield row


def is_navigation(text):
    text = text.lower()
    return (text in ("quit", "exit", "/log", "/history")
            or text.partition(" ")[0] in ("/auto", "/autocompact", "/clear"))


def first_prompt(path, *, work=False):
    for row in events(path):
        text = row.get("text")
        if row.get("event") == "user" and isinstance(text, str) and text.strip():
            if is_navigation(text):
                continue
            if work and (text.startswith("/continue") or text.endswith(".jsonl")
                         or (wants_latest(text) and " and " not in text.lower())):
                continue
            return " ".join(text.split())[:160]
    return None


def load(path):
    """Take one snapshot. The model can page through only this snapshot."""
    lines, dialogue, requests = [], [], []
    for row in events(path):
        event = row.get("event")
        if event in ("user", "assistant"):
            text = row.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            line = f"{event}: {text}"
            if not is_navigation(text):
                dialogue.append(line)
                if event == "user" and not text.startswith("/"):
                    requests.append(line)
        elif event == "history_context" and isinstance(row.get("text"), str):
            line = f"Previously attached conversation: {row['text']}"
            dialogue.append(line)
        elif event in ("tool_call", "tool_result", "command_output", "error", "interrupted",
                       "session_start", "session_end", "context_compacted", "model_reply", "command_done"):
            line = json.dumps(row, ensure_ascii=False)
        else:
            continue
        lines.append(line)
    if not dialogue:
        raise ValueError("This log has no conversation to continue.")
    archive = "\n".join(lines)
    excerpt = "\n".join(dialogue)
    if len(excerpt) > PAGE:
        goals = "\n".join(requests)
        if len(goals) > 3000:
            goals = goals[:1200] + "\n…\n" + goals[-1800:]
        excerpt = ("Recorded user requests:\n" + goals + "\n[… see read_chat_log for details …]\n"
                   + excerpt[-(PAGE - len(goals) - 100):])

    return excerpt, archive


class ChatHistory:
    """Per-chat readers. Discover files only when the user requests history."""
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.reset()

        @beta_tool
        def list_chat_logs(start: int = 0) -> str:
            """List prior conversations when the user asks to recover earlier work or intent.

            Args:
                start: Index of the first chat to list. Start at zero.
            """
            if not self.can_browse():
                return "Ask the user to select a conversation using /continue or /history."
            return self.listing(start)

        @beta_tool
        def read_chat_log(start: int = 0, filename: str = "") -> str:
            """Read the selected previous chat, or an earlier file returned by list_chat_logs.

            Args:
                start: Character offset. Start at zero and use the next offset in the result.
                filename: Optional exact log filename. Omit to read the selected or latest chat.
            """
            if not self.selected or (filename and filename != self.selected.name):
                if not self.can_browse():
                    return "Ask the user to select a conversation using /continue or /history."
                self.select(filename)
            offset = max(0, start)
            end = offset + PAGE
            more = f"Next offset: {end}." if end < len(self.archive) else "End of log."
            return f"Historical transcript from {self.selected.name}. {more}\n{self.archive[offset:end]}"

        self.tools = [list_chat_logs, read_chat_log]

    def reset(self):
        self.selected = None
        self.archive = ""
        self.allow_browsing = False

    def can_browse(self):
        if self.allow_browsing:
            return True
        # An unfamiliar phrasing can reach the model before the local shortcut recognizes it.
        # Confirm access before releasing an unselected transcript to the provider.
        if sys.stdin.isatty() and sys.stdout.isatty():
            try:
                answer = input("Allow the model to read earlier chat logs this session? [y/N] ")
                self.allow_browsing = answer.strip().lower() in ("y", "yes")
            except (KeyboardInterrupt, EOFError):
                pass
        return self.allow_browsing

    def available(self):
        return logs(self.data_dir, transcript.current_path())

    def listing(self, start=None):
        paths = self.available()
        more = ""
        if start is not None:
            start = max(0, start)
            end = start + 20
            if end < len(paths):
                more = f"\nNext index: {end}."
            paths = paths[start:end]
        lines = [f"{p.name}  {first_prompt(p) or '(no conversation)'}" for p in paths]
        return "\n".join(lines) + more if lines else "No previous chat logs found."

    def select(self, filename, *, resume_work=False):
        available = self.available()
        if not available:
            raise ValueError("No previous chat logs found.")
        if filename in ("", "latest"):
            path = None
            if resume_work:
                path = next((p for p in available if first_prompt(p, work=True)), None)
            if path is None:
                path = next((p for p in available if first_prompt(p)), None)
            if path is None:
                raise ValueError("No previous conversation found in the saved logs.")
        else:
            path = next((p for p in available if p.name == filename), None)
            if path is None:
                raise ValueError("Unknown chat log. Type /history to see the available filenames.")
        excerpt, archive = load(path)
        self.selected, self.archive = path, archive
        return excerpt
