"""A local diagnostic transcript for one chat session."""

import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

_active = ContextVar("chat_transcript", default=None)
_key_pattern = re.compile(r"(?:sk-[\w-]{12,}|AIza[\w-]{20,}|AQ\.[\w.-]{20,})")


class Transcript:
    def __init__(self, folder, secrets):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
        fd, name = tempfile.mkstemp(prefix=f"chat-{stamp}-", suffix=".jsonl", dir=folder)
        self.path = Path(name)
        self.file = os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace")
        self.secrets = [s for s in secrets
                        if isinstance(s, str) and s and s != "local"]
        self.failed = False
        self.stderr = sys.stderr

    def redact(self, value):
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            return _key_pattern.sub("[REDACTED]", value)
        if isinstance(value, dict):
            return {self.redact(k): self.redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        return value

    def record(self, event, fields):
        if self.failed:
            return
        try:
            row = {"time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                   "event": event, **{k: self.redact(v) for k, v in fields.items()}}
            line = json.dumps(row, ensure_ascii=False)
            self.file.write(line + "\n")
            self.file.flush()
        except (OSError, ValueError, TypeError, RecursionError, OverflowError) as e:
            self.failed = True
            print(f"Chat logging stopped: {e}", file=self.stderr)


def record(event, **fields):
    log = _active.get()
    if log is not None:
        log.record(event, fields)


def error(exc):
    record("error", kind=type(exc).__name__, status=getattr(exc, "status_code", None),
           message=str(exc))


def current_path():
    log = _active.get()
    return log.path if log else None


def clear():
    log = _active.get()
    if log is not None:
        log.file.truncate(0)
        log.file.seek(0)
        log.failed = False


def location():
    log = _active.get()
    if log is None:
        return "Chat logging is off for this session."
    return f"{'Partial chat log' if log.failed else 'Chat log'}: {log.path}"


@contextmanager
def session(data_dir, enabled, secrets):
    log = None
    if enabled:
        try:
            log = Transcript(Path(data_dir) / "chat-logs", secrets)
        except OSError as e:
            print(f"Couldn't create a chat log: {e}", file=sys.stderr)
    token = _active.set(log)
    try:
        if log:
            print(location())
        yield
    finally:
        _active.reset(token)
        if log:
            try:
                log.file.close()
            except OSError as e:
                print(f"Couldn't close the chat log: {e}", file=sys.stderr)


class _CommandOutput:
    """Forward command output immediately and record complete lines in the transcript."""
    def __init__(self, stream, channel):
        self.stream = stream
        self.channel = channel
        self.pending = ""

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, text):
        written = self.stream.write(text)
        lines = (self.pending + text).split("\n")
        self.pending = lines.pop()
        for line in lines:
            if line:
                record("command_output", stream=self.channel, text=line)
        return written

    def finish(self):
        if self.pending:
            record("command_output", stream=self.channel, text=self.pending)


@contextmanager
def command_output():
    if _active.get() is None:
        yield
        return
    out = _CommandOutput(sys.stdout, "stdout")
    err = _CommandOutput(sys.stderr, "stderr")
    try:
        with redirect_stdout(out), redirect_stderr(err):
            yield
    finally:
        out.finish()
        err.finish()
