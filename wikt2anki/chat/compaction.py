"""Bound the model-facing history while keeping complete tool exchanges together."""

import json
import re
import tempfile
from pathlib import Path

from . import context_window, tools, transcript

COMPACT_PERCENT = 83
RECAP = ("Conversation checkpoint. Use the earlier requests and completed tool results below "
         "to continue. Tools listed as completed may belong to the current request. "
         "Use their results and avoid repeating completed actions.")
_LIMIT = re.compile(
    r"context[_ ](?:length|window)[_ ]exceeded|maximum context length|prompt[_ ](?:is )?too[_ ]long|"
    r"(?:exceed|overflow|too (?:long|large)).{0,80}context (?:length|window|size)|"
    r"context (?:length|window|size).{0,80}(?:exceed|too (?:small|short)|overflow)|"
    r"input (?:token count|tokens|length).{0,80}exceeds|too many tokens in (?:the )?(?:input|prompt)",
    re.I | re.S)


class SyntheticPrompt(dict):
    """A provider-compatible message that never starts a real user turn."""


class ContextTooLarge(Exception):
    pass


def parse_threshold(value):
    value = value.strip().lower()
    if value == "default":
        return COMPACT_PERCENT
    if value == "off":
        return None
    if re.fullmatch(r"[0-9]{1,3}%?", value):
        percent = int(value.rstrip("%"))
        if 1 <= percent <= 100:
            return percent
    raise ValueError("Use /autocompact with a whole percentage from 1 to 100, off, or default.")


def load_threshold(data_dir):
    path = Path(data_dir) / "autocompact.txt"
    try:
        return parse_threshold(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        print(f"Couldn't read {path}. Using {COMPACT_PERCENT}% for this chat. {e}")
    return COMPACT_PERCENT


def configure_threshold(budget, value, data_dir):
    if value:
        try:
            budget.percent = parse_threshold(value)
        except ValueError as e:
            print(e)
            return
        folder = Path(data_dir)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=folder) as staging:
                staged = Path(staging) / "autocompact.txt"
                staged.write_text("off\n" if budget.percent is None else f"{budget.percent}\n",
                                  encoding="utf-8")
                staged.chmod(0o600)
                staged.replace(folder / "autocompact.txt")
        except OSError as e:
            print(f"Couldn't save the setting for future chats. {e}")
    if budget.percent is None:
        print("Auto-compaction is off. Chat still retries if the provider rejects an oversized request.")
    else:
        print(f"Auto-compaction triggers at {budget.percent}% of the context window.")


def is_context_error(exc):
    status = getattr(exc, "status_code", None)
    return status == 413 or (status in (400, 422, 500)
                             and bool(_LIMIT.search(f"{getattr(exc, 'code', '')} {exc}")))


def size(value):
    def serialize(block):
        if hasattr(block, "model_dump"):
            return block.model_dump(exclude_none=True)
        return vars(block)
    return len(json.dumps(value, ensure_ascii=False, default=serialize).encode("utf-8"))


def clip(text, limit):
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    half = max(0, (limit - 5) // 2)
    if not half:
        return ""
    return data[:half].decode("utf-8", "ignore") + " … " + data[-half:].decode("utf-8", "ignore")


def excerpts(message):
    role, content = message["role"], message.get("content")
    if isinstance(content, str):
        yield f"{role}: {clip(' '.join(content.split()), 550)}"
    for call in message.get("tool_calls") or []:
        yield f"called {call['function']['name']}: {clip(str(call['function']['arguments']), 220)}"
    if isinstance(content, list):
        for block in content:
            get = block.get if isinstance(block, dict) else lambda k: getattr(block, k, None)
            kind = get("type")
            if kind == "text":
                yield f"{role}: {clip(' '.join(get('text').split()), 550)}"
            elif kind == "tool_use":
                yield f"called {get('name')}: {clip(str(get('input')), 220)}"
            elif kind == "tool_result":
                yield f"tool: {clip(str(get('content')), 550)}"


def shorter_results(exchange, limit):
    """Keep call IDs, signatures and result blocks intact while abbreviating text payloads."""
    shortened = []
    for message in exchange:
        content = message.get("content")
        if message["role"] == "tool" and isinstance(content, str):
            message = {**message, "content": clip(content, limit)}
        elif message["role"] == "user" and isinstance(content, list):
            blocks = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    value = block.get("content")
                    if isinstance(value, str):
                        block = {**block, "content": clip(value, limit)}
                blocks.append(block)
            message = {**message, "content": blocks}
        shortened.append(message)
    return shortened


def recap(previous, removed, budget):
    lines = [line for line in previous.splitlines() if not line.startswith("[Deck status:")]
    for message in removed:
        lines.extend(excerpts(message))
    goals = [line for line in lines if line.startswith("user:")]
    actions = [line for line in lines if not line.startswith("user:")]
    # Carry both the opening goal and recent corrections across successive checkpoints.
    goals_text = "\n".join(dict.fromkeys(goals[:1] + goals[-4:]))
    work_text = "\n".join(actions[-8:])
    note = tools.recovery_note()
    available = max(100, budget - len(note.encode("utf-8")) - 2)
    goals_text = clip(goals_text, available // 2 if work_text else available)
    work_text = clip(work_text, available - len(goals_text.encode("utf-8")))
    return "\n".join(filter(None, (goals_text, work_text, note)))


def _retry_delay(failures):
    """Retry after one reply for lazy loads; back off unsupported endpoints."""
    return 2 ** min(4, max(0, failures - 2))


class ContextBudget:
    def __init__(self, client, system, tool_list, *, provider=None, model=None, window=None):
        self.client, self.provider, self.model = client, provider, model
        self.system = system
        self.schemas = [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
                        for t in tool_list]
        self.chat_tools = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"]
        }} for t in self.schemas]
        self.window = window
        self.percent = COMPACT_PERCENT
        self.lookup_pending = window is None and provider is not None
        self.lookup_attempts = 0
        self.replies_until_lookup = 0
        self.default_counter = {"claude": "claude", "local": "chat"}.get(provider or "")
        self.counter = self.default_counter
        self.counter_failures = self.replies_until_count = 0
        self.reset_usage()

    def reset_usage(self):
        self.last_reply = None
        self.used_tokens = None
        self.retries = 0

    def observe(self, reply, input_tokens, output_tokens):
        """Remember measured usage only while this reply belongs to the live conversation."""
        self.last_reply = reply
        self.used_tokens = None
        if context_window.positive(input_tokens):
            self.used_tokens = input_tokens + (context_window.positive(output_tokens) or 0)
        if self.replies_until_count:
            self.replies_until_count -= 1
            if not self.replies_until_count:
                self.counter = self.default_counter
        if not self.window and self.replies_until_lookup:
            self.replies_until_lookup -= 1
            self.lookup_pending = self.replies_until_lookup == 0

    def token_count(self, messages):
        if self.counter:
            api = self.client.with_options(timeout=5, max_retries=0)
            if self.counter == "chat":
                body = {"model": self.model, "messages": [{"role": "system", "content": self.system}, *messages],
                        "tools": self.chat_tools}
                try:
                    result = api.post("/chat/completions/input_tokens", body=body, cast_to=object)
                    if context_window.positive(result.get("input_tokens")):
                        self.counter_failures = 0
                        return result["input_tokens"], "counted"
                except context_window.METADATA_ERRORS:
                    pass
                self.counter = "local_messages"
            try:
                if self.counter == "claude":
                    count = api.beta.messages.count_tokens(model=self.model, system=self.system,
                                                           messages=messages, tools=self.schemas).input_tokens
                else:
                    body = {"model": self.model, "system": self.system, "tools": self.schemas,
                            "messages": context_window.anthropic_messages(messages)}
                    count = api.post("/messages/count_tokens", body=body, cast_to=object).get("input_tokens")
                if context_window.positive(count):
                    self.counter_failures = 0
                    return count, "counted"
            except context_window.METADATA_ERRORS:
                pass
            self.counter = None
            self.counter_failures += 1
            self.replies_until_count = _retry_delay(self.counter_failures)
        latest = next((msg for msg in reversed(messages) if msg["role"] == "assistant"), None)
        if self.used_tokens and latest is self.last_reply:
            return self.used_tokens, "reported"
        return None, None

    def compact(self, messages, *, rejected=False):
        if not rejected and self.percent is None:
            return False
        if self.lookup_pending and not rejected and not self.window:
            self.window = context_window.window_tokens(self.client, self.provider, self.model)
            self.lookup_pending = False
            if not self.window:
                self.lookup_attempts += 1
                self.replies_until_lookup = _retry_delay(self.lookup_attempts)
        count = method = None
        if not rejected:
            if not self.window:
                return False
            count, method = self.token_count(messages)
            if count is None or count * 100 < self.window * self.percent:
                return False
        sizes = [size(m) for m in messages]
        before = sum(sizes)
        target = max(256, before * 3 // (8 if rejected else 4))
        start, previous = 0, ""
        if (len(messages) >= 3 and messages[0] == {"role": "user", "content": RECAP}
                and messages[1]["role"] == "assistant" and isinstance(messages[1]["content"], str)):
            start, previous = 2, messages[1]["content"]
        users = [i for i in range(start, len(messages))
                 if messages[i]["role"] == "user" and isinstance(messages[i]["content"], str)
                 and not isinstance(messages[i], SyntheticPrompt)]
        if not users:
            return False
        latest = users[-1]
        # Retain a suffix of complete user turns. The current request always survives verbatim.
        cut = latest
        keep_size = sum(sizes[latest:])
        tail_budget = target * 2 // 3
        for index in reversed(users[:-1]):
            extra = sum(sizes[index:cut])
            if keep_size + extra > tail_budget:
                break
            keep_size += extra
            cut = index
        removed = messages[start:cut]
        tail = messages[cut:]
        if keep_size > tail_budget and cut == latest:
            # Drop whole assistant calls with ALL their results, never an orphan tool response.
            end = latest + 1
            shortened = None
            while end < len(messages) and keep_size > tail_budget:
                next_end = end + 1
                while next_end < len(messages) and messages[next_end]["role"] != "assistant":
                    next_end += 1
                if next_end == len(messages):
                    exchange = shorter_results(messages[end:next_end], max(100, tail_budget // 8))
                    shortened_size = sizes[latest] + sum(size(m) for m in exchange)
                    if shortened_size < keep_size and shortened_size <= target:
                        shortened = exchange
                        keep_size = shortened_size
                        break
                removed.extend(messages[end:next_end])
                keep_size -= sum(sizes[end:next_end])
                end = next_end
            tail = [messages[latest], *(shortened or messages[end:])]
        compacted = tail
        if removed or previous:
            summary = recap(previous, removed, min(4000, max(180, target - keep_size - 150)))
            compacted = [{"role": "user", "content": RECAP},
                         {"role": "assistant", "content": summary}, *tail]
        after = sum(size(m) for m in compacted)
        if after >= before:
            return False
        messages[:] = compacted
        self.last_reply = self.used_tokens = None
        transcript.record("context_compacted", before_bytes=before, after_bytes=after,
                          input_tokens=count, context_window=self.window, token_count_method=method,
                          threshold_percent=self.percent,
                          reason="provider_limit" if rejected else "context_threshold")
        detail = "provider limit" if rejected else f"{count:,}/{self.window:,} tokens, {method}"
        print(f"  Compacted model context ({detail}).")
        return True

    def recover(self, messages, error=None):
        if not self.window and error is not None:
            # Some backends first disclose the configured capacity in their rejection.
            match = re.search(r"(?:maximum context length is |in the context \()(\d[\d,]*)",
                              str(error), re.I)
            if match:
                self.window = context_window.positive(int(match[1].replace(",", "")))
        if self.retries >= 4 or not self.compact(messages, rejected=True):
            raise ContextTooLarge("The model's context window is too small for this request. "
                                  "Split your message or choose a model with a larger window. "
                                  "Your collected cards are still available.")
        self.retries += 1
