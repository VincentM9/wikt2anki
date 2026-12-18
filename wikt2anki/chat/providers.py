"""The AI providers: their clients, API keys, and the loop that runs the AI's tool calls.

Claude uses Anthropic's own API; everything else (OpenAI, Gemini, OpenRouter and local
servers) uses the OpenAI Chat Completions format.
"""

import getpass
import json
import re
import sys
from contextlib import closing

import anthropic

from . import local, tools, transcript
from .compaction import ContextBudget, SyntheticPrompt, is_context_error

# provider: (API key variable, default model)
PROVIDERS = {
    "claude": ("ANTHROPIC_API_KEY", "claude-opus-5-5"),
    "openai": ("OPENAI_API_KEY", "gpt-5"),
    "gemini": ("GEMINI_API_KEY", "gemini-3.5-flash"),
    # openrouter/free routes each request to one of OpenRouter's free models.
    "openrouter": ("OPENROUTER_API_KEY", "openrouter/free"),
    # No key or fixed model: whatever servers and models are on this computer (local.py).
    "local": (None, None),
}
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

auto_continue = False
MAX_AUTO_CONTINUES = 25
MAX_TOOL_CALLS = 100
MAX_MODEL_REPLIES = 128
CONTINUE_NUDGE = ("Automated reminder, not user approval. Continue only the remaining requested "
                  "word collection. Stop for clarification or before removing, saving or overwriting anything.")
# Match the entire reply: a safe-looking last question can follow a destructive proposal.
_CONTINUE_PROMPT = re.compile(
    r"(?:added (?:batch \d+|\d+ (?:words|cards))\.\s+)?"
    r"(?:ready for the next batch|should i proceed with the next batch|"
    r"(?:do you want|want|would you like) me to (?:continue|add more)|shall i continue)\?",
    re.I,
)
_COLLECTION_TOOLS = {"list_words", "lookup_words", "create_cards", "word_frequency",
                     "common_words", "add_common_words", "add_words_from_text"}


class _TurnLimit:
    """Shared across runner restarts, context recovery and automatic continuations."""

    def __init__(self):
        self.calls = self.replies = 0

    def check(self, calls):
        self.calls += calls
        self.replies += 1
        if self.calls > MAX_TOOL_CALLS or self.replies > MAX_MODEL_REPLIES:
            raise RuntimeError("Per-turn tool or reply limit reached. Review progress before continuing.")


def needs_continuation(text):
    """Only recognize unambiguous pauses, never generic requests for approval."""
    return bool(text and _CONTINUE_PROMPT.fullmatch(text.strip()))


def run_turn_claude(client, model, messages, tool_list=None, system=None, budget=None):
    """Send the conversation to Claude and run tools until it replies. Appends to `messages`.

    `tool_list` and `system` default to all the tools and their system prompt."""
    # Other Claude models can have smaller output limits and different effort support.
    options = {}
    if model == PROVIDERS["claude"][1]:
        options = {"output_config": {"effort": "medium"},
                   "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    tool_list, system = tools.TOOLS if tool_list is None else tool_list, system or tools.SYSTEM
    budget = budget or ContextBudget(client, system, tool_list)
    budget.compact(messages)
    limit = _TurnLimit()
    nudges = 0
    tools_this_round = False
    while True:
        runner = client.beta.messages.tool_runner(
            model=model, max_tokens=16000 if options else 4096, system=system,
            tools=[t for t in tool_list if not nudges or t.name in _COLLECTION_TOOLS],
            messages=messages, **options)
        with closing(runner):
            try:
                finished, ran_tools, stop_reason, last_text = _claude_batch(runner, messages, budget, limit)
            except anthropic.APIStatusError as exc:
                if not is_context_error(exc):
                    raise
                budget.recover(messages, exc)
                continue
        tools_this_round = tools_this_round or ran_tools
        if not finished:
            continue
        if (auto_continue and nudges < MAX_AUTO_CONTINUES and stop_reason == "end_turn"
                and (tools_this_round or nudges == 0) and needs_continuation(last_text)):
            nudges += 1
            tools_this_round = False
            print("\n  (continuing automatically…)")
            transcript.record("auto_continue", step=nudges, text=CONTINUE_NUDGE)
            messages.append(SyntheticPrompt(role="user", content=CONTINUE_NUDGE))
            budget.compact(messages)
            continue
        return


def _claude_batch(runner, messages, budget, limit):
    """Use the SDK runner until the reply finishes or it needs a shorter history."""
    ran_tools = False
    stop_reason = None
    last_text = ""
    for message in runner:
        limit.check(sum(block.type == "tool_use" for block in message.content))
        if message.stop_reason == "model_context_window_exceeded":
            budget.recover(messages)
            return False, ran_tools, stop_reason, last_text
        budget.retries = 0
        # The runner keeps its own copy of the history, so mirror it for the next turn.
        messages.append({"role": "assistant", "content": message.content})
        usage = getattr(message, "usage", None)
        input_tokens = sum(getattr(usage, field, 0) or 0 for field in
                           ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        budget.observe(messages[-1], input_tokens, getattr(usage, "output_tokens", None))
        stop_reason = message.stop_reason
        transcript.record("model_reply", stop_reason=stop_reason,
                          input_tokens=getattr(usage, "input_tokens", None),
                          output_tokens=getattr(usage, "output_tokens", None))
        texts = []
        for block in message.content:
            if block.type == "text" and block.text.strip():
                transcript.record("assistant", text=block.text)
                print(f"\nai> {block.text.strip()}")
                texts.append(block.text)
            elif block.type == "tool_use":
                transcript.record("tool_call", id=block.id, name=block.name, arguments=block.input)
        last_text = "\n".join(texts)
        if stop_reason == "refusal":
            print("\nai> (declined to answer this request)")
        tool_response = runner.generate_tool_call_response()  # cached, so tools run once
        if tool_response is not None:
            ran_tools = True
            messages.append(tool_response)
            for result in tool_response["content"]:
                if isinstance(result, dict) and result.get("type") == "tool_result":
                    transcript.record("tool_result", id=result["tool_use_id"],
                                      content=result.get("content"), error=result.get("is_error", False),
                                      deck_words=len(tools.cards))
            if budget.compact(messages):
                return False, ran_tools, stop_reason, last_text  # Restart from completed results; the old runner owns its own history.
    return True, ran_tools, stop_reason, last_text


def run_turn_openai(client, model, messages, tool_list=None, system=None, budget=None):
    """Same as run_turn_claude, for the Chat Completions API that OpenAI, Gemini,
    OpenRouter and the local servers share."""
    tool_list = tools.TOOLS if tool_list is None else tool_list
    import openai
    system = system or tools.SYSTEM
    budget = budget or ContextBudget(client, system, tool_list)
    by_name = {t.name: t for t in tool_list}
    limit = _TurnLimit()
    nudges = 0
    tools_this_round = False
    while True:
        budget.compact(messages)
        try:
            resp = client.chat.completions.create(
                model=model, messages=[{"role": "system", "content": system}, *messages],
                tools=[schema for schema in budget.chat_tools
                       if schema["function"]["name"] in by_name
                       and (not nudges or schema["function"]["name"] in _COLLECTION_TOOLS)])
        except openai.APIStatusError as exc:
            if not is_context_error(exc):
                raise
            budget.recover(messages, exc)
            continue
        budget.retries = 0
        msg = resp.choices[0].message
        limit.check(len(msg.tool_calls or ()))
        # Keep the whole message: Gemini attaches thought signatures it needs back next time.
        messages.append(msg.model_dump(exclude_none=True))
        usage = getattr(resp, "usage", None)
        budget.observe(messages[-1], getattr(usage, "prompt_tokens", None),
                       getattr(usage, "completion_tokens", None))
        finish_reason = resp.choices[0].finish_reason
        transcript.record("model_reply", stop_reason=finish_reason,
                          input_tokens=getattr(usage, "prompt_tokens", None),
                          output_tokens=getattr(usage, "completion_tokens", None))
        if msg.content and msg.content.strip():
            transcript.record("assistant", text=msg.content)
            print(f"\nai> {msg.content.strip()}")
        if not msg.tool_calls:
            if (auto_continue and nudges < MAX_AUTO_CONTINUES and finish_reason == "stop"
                    and (tools_this_round or nudges == 0) and needs_continuation(msg.content)):
                nudges += 1
                tools_this_round = False
                print("\n  (continuing automatically…)")
                transcript.record("auto_continue", step=nudges, text=CONTINUE_NUDGE)
                messages.append(SyntheticPrompt(role="user", content=CONTINUE_NUDGE))
                continue
            return
        tools_this_round = True
        for call in msg.tool_calls:
            transcript.record("tool_call", id=call.id, name=call.function.name,
                              arguments=call.function.arguments)
            try:
                if nudges and call.function.name not in _COLLECTION_TOOLS:
                    raise ValueError("Tool unavailable during automatic continuation.")
                result = by_name[call.function.name].call(json.loads(call.function.arguments or "{}"))
            except Exception as e:  # report bad tool calls back to the model instead of crashing
                result = f"Error: {e}"
            transcript.record("tool_result", id=call.id, content=result, deck_words=len(tools.cards))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})


def make_client(provider, key, base_url=None):
    if provider == "claude":
        return anthropic, anthropic.Anthropic(api_key=key), run_turn_claude
    import openai
    if provider == "local":
        # Local servers ignore the key, but the client requires one. Models running on a
        # CPU or NPU can be slow, so allow more time per request.
        client = openai.OpenAI(api_key="local", base_url=base_url or local.OLLAMA.url,
                               timeout=600)
        return openai, client, run_turn_openai
    base_url = {"gemini": GEMINI_BASE_URL, "openrouter": OPENROUTER_BASE_URL}.get(provider)
    # OpenRouter shows the app name on its activity page.
    headers = {"X-Title": "wikt2anki"} if provider == "openrouter" else None
    client = openai.OpenAI(api_key=key, base_url=base_url, timeout=120, default_headers=headers)
    return openai, client, run_turn_openai


def guess_provider(key):
    """Work out which provider an API key belongs to from its prefix, or None."""
    if key.startswith("sk-ant-"):
        return "claude"
    if key.startswith("sk-or-"):
        return "openrouter"
    if key.startswith("sk-"):
        return "openai"
    if key.startswith(("AIza", "AQ.")):
        return "gemini"
    return None


KEY_PAGES = {"claude": "console.anthropic.com", "openai": "platform.openai.com/api-keys",
             "gemini": "aistudio.google.com/apikey", "openrouter": "openrouter.ai/keys, free"}
NAMES = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini", "openrouter": "OpenRouter"}


def ask_for_key(provider=None):
    if provider:
        prompt = f"Paste your {NAMES[provider]} API key (get one at {KEY_PAGES[provider]}): "
    else:
        prompt = "Paste your API key (Claude, OpenAI, Gemini or OpenRouter): "
    try:
        # getpass hides the key as you paste it, but needs a real terminal.
        key = getpass.getpass(prompt) if sys.stdin.isatty() else input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(1)
    return key.strip()


def ask_for_provider():
    while True:
        try:
            answer = input("Which provider is this key for? (claude/openai/gemini/openrouter): ")
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if answer.strip().lower() in ("claude", "openai", "gemini", "openrouter"):
            return answer.strip().lower()


def check_key(api, client):
    """Return a credential rejection or None. Raise RuntimeError for other failures."""
    try:
        if str(client.base_url).startswith(OPENROUTER_BASE_URL):
            client.get("/key", cast_to=object)  # OpenRouter lists models even for bad keys
        else:
            client.models.list()
    except api.APIStatusError as e:
        detail = str(e.message)
        if client.api_key:
            detail = detail.replace(client.api_key, "[REDACTED]")
        problem = f"API check failed (HTTP {e.status_code}): {detail}"
        if e.status_code in (401, 403) or (
            e.status_code == 400
            and any(term in detail.lower() for term in ("api key", "api_key", "apikey"))
        ):
            return problem
        raise RuntimeError(problem) from None
    except api.APIConnectionError:
        if client.api_key == "local":
            raise RuntimeError(local.server_down(str(client.base_url))) from None
        raise RuntimeError("Couldn't reach the API. Check your internet connection.") from None
    return None


def openrouter_free_requests(client):
    """Today's free-model requests left on an OpenRouter key, as "N of M", or None."""
    try:
        counts = client.get("/key", cast_to=object)["data"]["free_model_daily_requests"]
        return f"{counts['remaining']} of {counts['limit']}"
    except Exception:  # only informational, so never fail the session over it
        return None
