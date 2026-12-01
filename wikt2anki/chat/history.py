"""Read a user-selected transcript as historical context for a chat provider."""

import json
import re
from pathlib import Path

from anthropic import beta_tool

PAGE = 6000
_CONTINUE = re.compile(
    r"(?:(?:can|could|would) you\s+)?(?:please\s+)?"
    r"(?:continue|resume|pick up|read|recall|summarize)\s+(?:from\s+)?"
    r"(?:(?:my|our|the)\s+)?(?:last|previous)\s+(?:chat(?: log)?|conversation|session)"
    r"(?:[.!?]|(?:[,:]\s+| and ).+)?",
    re.I)


def wants_latest(text):
    return bool(_CONTINUE.fullmatch(text))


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
    return text.lower() in ("quit", "exit", "/log", "/history")


def first_prompt(path):
    for row in events(path):
        text = row.get("text")
        if row.get("event") == "user" and isinstance(text, str) and text.strip():
            if not is_navigation(text):
                return " ".join(text.split())[:90]
    return None


def load(path):
    """Take one snapshot. The model can page through only this snapshot."""
    lines, dialogue = [], []
    for row in events(path):
        event = row.get("event")
        if event in ("user", "assistant"):
            text = row.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            line = f"{event}: {text}"
            if not is_navigation(text):
                dialogue.append(line)
        elif event == "history_context" and isinstance(row.get("text"), str):
            line = f"Previously attached conversation: {row['text']}"
            dialogue.append(line)
        elif event in ("tool_call", "tool_result", "command_output", "error", "interrupted",
                       "session_start", "session_end"):
            line = json.dumps(row, ensure_ascii=False)
        else:
            continue
        lines.append(line)
    if not dialogue:
        raise ValueError("This log has no conversation to continue.")
    archive = "\n".join(lines)
    excerpt = "\n".join(dialogue)
    if len(excerpt) > PAGE:
        excerpt = excerpt[:2000] + "\n[… earlier messages omitted …]\n" + excerpt[-4000:]

    @beta_tool
    def read_chat_log(start: int = 0) -> str:
        """Read a page of the previous chat the user selected, including its tool results.

        Args:
            start: Character offset. Start at zero and use the next offset in the result.
        """
        offset = max(0, start)
        end = offset + PAGE
        more = f"Next offset: {end}." if end < len(archive) else "End of log."
        return f"Historical transcript from {path.name}. {more}\n{archive[offset:end]}"

    return excerpt, read_chat_log
