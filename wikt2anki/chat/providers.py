"""The AI providers: their clients, API keys, and the loop that runs the AI's tool calls.

Claude uses Anthropic's own API; everything else (OpenAI, Gemini, OpenRouter and local
servers) uses the OpenAI Chat Completions format.
"""

import getpass
import json
import sys
from contextlib import closing

import anthropic

from . import local, tools, transcript
from .compaction import ContextBudget, is_context_error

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


def run_turn_claude(client, model, messages, tool_list=None, system=None, budget=None):
    """Send the conversation to Claude and run tools until it replies. Appends to `messages`.

    `tool_list` and `system` default to all the tools and their system prompt."""
    # Other Claude models can have smaller output limits and different effort support.
    options = {}
    if model == PROVIDERS["claude"][1]:
        options = {"output_config": {"effort": "medium"},
                   "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    tool_list, system = tool_list or tools.TOOLS, system or tools.SYSTEM
    budget = budget or ContextBudget(client, system, tool_list)
    budget.compact(messages)
    while True:
        runner = client.beta.messages.tool_runner(
            model=model, max_tokens=16000 if options else 4096, system=system,
            tools=tool_list, messages=messages, **options)
        with closing(runner):
            try:
                if _claude_batch(runner, messages, budget):
                    return
            except anthropic.APIStatusError as exc:
                if not is_context_error(exc):
                    raise
                budget.recover(messages, exc)


def _claude_batch(runner, messages, budget):
    """Use the SDK runner until the reply finishes or it needs a shorter history."""
    for message in runner:
        if message.stop_reason == "model_context_window_exceeded":
            budget.recover(messages)
            return False
        budget.retries = 0
        # The runner keeps its own copy of the history, so mirror it for the next turn.
        messages.append({"role": "assistant", "content": message.content})
        usage = getattr(message, "usage", None)
        if usage:
            input_tokens = sum(getattr(usage, field, 0) or 0 for field in
                               ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            budget.observe(messages[-1], input_tokens, getattr(usage, "output_tokens", None))
        transcript.record("model_reply", stop_reason=message.stop_reason,
                          input_tokens=getattr(usage, "input_tokens", None),
                          output_tokens=getattr(usage, "output_tokens", None))
        for block in message.content:
            if block.type == "text" and block.text.strip():
                transcript.record("assistant", text=block.text)
                print(f"\nai> {block.text.strip()}")
            elif block.type == "tool_use":
                transcript.record("tool_call", id=block.id, name=block.name, arguments=block.input)
        if message.stop_reason == "refusal":
            print("\nai> (declined to answer this request)")
        tool_response = runner.generate_tool_call_response()  # cached, so tools run once
        if tool_response is not None:
            messages.append(tool_response)
            for result in tool_response["content"]:
                if isinstance(result, dict) and result.get("type") == "tool_result":
                    transcript.record("tool_result", id=result["tool_use_id"],
                                      content=result.get("content"), error=result.get("is_error", False),
                                      deck_words=len(tools.cards))
            if budget.compact(messages):
                return False  # Restart from completed results; the old runner owns its own history.
    return True


def run_turn_openai(client, model, messages, tool_list=None, system=None, budget=None):
    """Same as run_turn_claude, for the Chat Completions API that OpenAI, Gemini,
    OpenRouter and the local servers share."""
    tool_list = tool_list or tools.TOOLS
    import openai
    system = system or tools.SYSTEM
    budget = budget or ContextBudget(client, system, tool_list)
    by_name = {t.name: t for t in tool_list}
    while True:
        budget.compact(messages)
        try:
            resp = client.chat.completions.create(
                model=model, messages=[{"role": "system", "content": system}, *messages],
                tools=budget.chat_tools)
        except openai.APIStatusError as exc:
            if not is_context_error(exc):
                raise
            budget.recover(messages, exc)
            continue
        budget.retries = 0
        msg = resp.choices[0].message
        # Keep the whole message: Gemini attaches thought signatures it needs back next time.
        messages.append(msg.model_dump(exclude_none=True))
        usage = getattr(resp, "usage", None)
        budget.observe(messages[-1], getattr(usage, "prompt_tokens", None),
                       getattr(usage, "completion_tokens", None))
        transcript.record("model_reply", stop_reason=resp.choices[0].finish_reason,
                          input_tokens=getattr(usage, "prompt_tokens", None),
                          output_tokens=getattr(usage, "completion_tokens", None))
        if msg.content and msg.content.strip():
            transcript.record("assistant", text=msg.content)
            print(f"\nai> {msg.content.strip()}")
        if not msg.tool_calls:
            return
        for call in msg.tool_calls:
            transcript.record("tool_call", id=call.id, name=call.function.name,
                              arguments=call.function.arguments)
            try:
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
    """Return why the key doesn't work, or None if it does. These checks are free."""
    try:
        if str(client.base_url).startswith(OPENROUTER_BASE_URL):
            client.get("/key", cast_to=object)  # OpenRouter lists models even for bad keys
        else:
            client.models.list()
    except api.APIStatusError as e:
        detail = str(e.message)
        if client.api_key:
            detail = detail.replace(client.api_key, "[REDACTED]")
        return f"API check failed (HTTP {e.status_code}): {detail}"
    except api.APIConnectionError:
        if client.api_key == "local":
            sys.exit(local.server_down(str(client.base_url)))
        sys.exit("Couldn't reach the API. Check your internet connection.")
    return None


def openrouter_free_requests(client):
    """Today's free-model requests left on an OpenRouter key, as "N of M", or None."""
    try:
        counts = client.get("/key", cast_to=object)["data"]["free_model_daily_requests"]
        return f"{counts['remaining']} of {counts['limit']}"
    except Exception:  # only informational, so never fail the session over it
        return None
