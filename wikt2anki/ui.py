"""Pluggable frontend for runtime prompts and thread-scoped output capture.

The default ``TerminalFrontend`` reproduces the CLI prompts verbatim and looks up
``builtins.input`` and ``builtins.print`` at call time so tests patching those
builtins keep working.

Active frontends and output sinks are stored in ``contextvars.ContextVar`` so
concurrent threads and tasks stay isolated. Callers that spawn a new thread and
want it to inherit the active frontend or output sink must copy the context via
``contextvars.copy_context().run(...)``.
"""

from __future__ import annotations

import builtins
from contextlib import contextmanager
from contextvars import ContextVar
import sys
import threading
from typing import Callable


def _choose_many_loop(
    prompt: str,
    options: list[str],
    page_size: int,
    read_line: Callable[[str], str | None],
) -> list[int] | None:
    if not options:
        return None
    step = max(1, page_size)
    for start in range(0, len(options), step):
        page = options[start:start + step]
        for number, label in enumerate(page, 1):
            builtins.print(f"{number}. {label}")
        while True:
            raw = read_line(prompt)
            if raw is None:
                return None
            answer = raw.strip()
            if not answer:
                return None
            if answer.lower() == "n":
                break
            wanted = {n.strip() for n in answer.split(",")}
            if not wanted <= {str(n) for n in range(1, len(page) + 1)}:
                builtins.print("Choose numbers shown on this page.")
                continue
            return [start + number - 1 for number in range(1, len(page) + 1) if str(number) in wanted]
    builtins.print("End of the candidate list.")
    return None


class TerminalFrontend:
    """Default interactive terminal frontend matching existing CLI behavior."""

    def ask(self, prompt: str, default: str | None = None) -> str | None:
        try:
            answer = builtins.input(prompt).strip()
        except (KeyboardInterrupt, EOFError):
            return None
        if not answer and default is not None:
            return default
        return answer

    def choose(self, prompt: str, options: list[str]) -> int | None:
        for i, option in enumerate(options, 1):
            builtins.print(f"  {i}. {option}")
        try:
            answer = builtins.input(prompt).strip()
        except (KeyboardInterrupt, EOFError):
            return None
        for i in range(len(options)):
            if answer == str(i + 1):
                return i
        return None

    def confirm(self, prompt: str, default: bool = False) -> bool:
        try:
            answer = builtins.input(prompt).strip().lower()
        except (KeyboardInterrupt, EOFError):
            return False
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        return False

    def choose_many(self, prompt: str, options: list[str], page_size: int = 15) -> list[int] | None:
        def _read(text: str) -> str | None:
            try:
                return builtins.input(text)
            except (EOFError, KeyboardInterrupt):
                return None

        return _choose_many_loop(prompt, options, page_size, _read)


_DEFAULT_FRONTEND = TerminalFrontend()
_frontend: ContextVar[object] = ContextVar("wikt2anki_ui_frontend", default=_DEFAULT_FRONTEND)
_output_sink: ContextVar[Callable[[str], object] | None] = ContextVar(
    "wikt2anki_ui_output_sink", default=None
)


def get_frontend():
    """Return the UI frontend active in the current context."""
    return _frontend.get()


def is_terminal() -> bool:
    """Return True when the active frontend is the default terminal frontend."""
    return isinstance(_frontend.get(), TerminalFrontend)


def can_prompt() -> bool:
    """Return True when the active frontend can answer an interactive prompt."""
    active = _frontend.get()
    if isinstance(active, TerminalFrontend):
        return bool(sys.stdin.isatty())
    handler = getattr(active, "can_prompt", None)
    if handler is not None:
        return bool(handler())
    return True


def set_frontend(obj):
    """Install a UI frontend for the current context and return the reset token."""
    return _frontend.set(obj)


def reset_frontend(token) -> None:
    """Restore the previous UI frontend using a token from ``set_frontend``."""
    _frontend.reset(token)


@contextmanager
def frontend(obj):
    """Temporarily install a UI frontend for the current context.

    Callers spawning a new thread must copy the context with
    ``contextvars.copy_context().run(...)`` for the worker to inherit it.
    """
    token = _frontend.set(obj)
    try:
        yield obj
    finally:
        _frontend.reset(token)


def ask(prompt: str, default: str | None = None) -> str | None:
    """Prompt for free-form text, returning None when cancelled."""
    return _frontend.get().ask(prompt, default=default)


def choose(prompt: str, options: list[str]) -> int | None:
    """Prompt for a single option index (0-based), returning None when cancelled."""
    return _frontend.get().choose(prompt, options)


def confirm(prompt: str, default: bool = False) -> bool:
    """Prompt for a yes/no confirmation."""
    return _frontend.get().confirm(prompt, default=default)


def choose_many(prompt: str, options: list[str], page_size: int = 15) -> list[int] | None:
    """Prompt for multiple option indices (0-based), returning None when cancelled.

    Frontends may implement ``choose_many(prompt, options, page_size)`` directly;
    otherwise a paginated fallback loop calls the active frontend's ``ask()``.
    """
    active = _frontend.get()
    handler = getattr(active, "choose_many", None)
    if handler is not None:
        return handler(prompt, options, page_size)
    return _choose_many_loop(prompt, options, page_size, lambda text: active.ask(text))


@contextmanager
def capture_output(sink: Callable[[str], object] | None):
    """Route ``OutputRouter`` writes in the current context to ``sink``.

    Passing ``None`` temporarily sends writes back to the wrapped original stream.
    """
    token = _output_sink.set(sink)
    try:
        yield sink
    finally:
        _output_sink.reset(token)


class OutputRouter:
    """Thread-safe stream wrapper that routes writes to a per-context sink.

    When no sink is registered for the current context, writes fall back to the
    wrapped original stream. Not installed by default; call ``install()`` once on
    ``sys.stdout`` / ``sys.stderr`` and ``uninstall()`` to restore them.
    """

    def __init__(self, original, *, _sink_var: ContextVar | None = None):
        self._original = original
        self._sink_var = _sink_var if _sink_var is not None else _output_sink
        self._lock = threading.RLock()
        self._installed_attr: str | None = None

    @property
    def original(self):
        return self._original

    @property
    def encoding(self) -> str:
        return getattr(self._original, "encoding", None) or "utf-8"

    @property
    def errors(self):
        return getattr(self._original, "errors", None)

    @property
    def closed(self) -> bool:
        return bool(getattr(self._original, "closed", False))

    def isatty(self) -> bool:
        if self._sink_var.get() is not None:
            return False
        return bool(self._original.isatty()) if hasattr(self._original, "isatty") else False

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        sink = self._sink_var.get()
        if sink is not None:
            sink(text)
            return len(text)
        with self._lock:
            return self._original.write(text)

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        if self._sink_var.get() is not None:
            return
        with self._lock:
            if hasattr(self._original, "flush"):
                self._original.flush()

    def __getattr__(self, name: str):
        return getattr(self._original, name)

    @classmethod
    def install(cls, stream_name: str = "stdout") -> OutputRouter:
        """Wrap ``sys.<stream_name>`` with an ``OutputRouter`` and return it."""
        if stream_name not in ("stdout", "stderr"):
            raise ValueError(f"Unsupported stream: {stream_name!r}")
        current = getattr(sys, stream_name)
        if isinstance(current, cls) and current._installed_attr == stream_name:
            return current
        router = cls(current)
        router._installed_attr = stream_name
        setattr(sys, stream_name, router)
        return router

    def uninstall(self) -> None:
        """Restore the original stream on ``sys`` if this router is installed."""
        attr = self._installed_attr
        if attr:
            if getattr(sys, attr, None) is self:
                setattr(sys, attr, self._original)
            self._installed_attr = None
            return
        for name in ("stdout", "stderr"):
            if getattr(sys, name, None) is self:
                setattr(sys, name, self._original)
