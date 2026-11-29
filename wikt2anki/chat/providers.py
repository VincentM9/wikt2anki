"""The AI providers: their clients, API keys, and the loop that runs the AI's tool calls.

Claude uses Anthropic's own API; everything else (OpenAI, Gemini, OpenRouter and local
servers) uses the OpenAI Chat Completions format.
"""

import getpass
import json
import sys

import anthropic

from . import local, tools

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


def run_turn_claude(client, model, messages, tool_list=None, system=None):
    """Send the conversation to Claude and run tools until it replies. Appends to `messages`.

    `tool_list` and `system` default to all the tools and their system prompt."""
    runner = client.beta.messages.tool_runner(
        model=model,
        max_tokens=16000,
        system=system or tools.SYSTEM,
        tools=tool_list or tools.TOOLS,
        messages=messages,
        output_config={"effort": "medium"},
        # If a request is declined by a safety classifier, retry it on a fallback model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    for message in runner:
        # The runner keeps its own copy of the history, so mirror it for the next turn.
        messages.append({"role": "assistant", "content": message.content})
        for block in message.content:
            if block.type == "text" and block.text.strip():
                print(f"\nai> {block.text.strip()}")
        if message.stop_reason == "refusal":
            print("\nai> (declined to answer this request)")
        tool_response = runner.generate_tool_call_response()  # cached, so tools run once
        if tool_response is not None:
            messages.append(tool_response)


def run_turn_openai(client, model, messages, tool_list=None, system=None):
    """Same as run_turn_claude, for the Chat Completions API that OpenAI, Gemini,
    OpenRouter and the local servers share."""
    tool_list = tool_list or tools.TOOLS
    schemas = [{"type": "function",
                "function": {"name": t.name, "description": t.description,
                             "parameters": t.input_schema}}
               for t in tool_list]
    by_name = {t.name: t for t in tool_list}
    while True:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system or tools.SYSTEM}, *messages],
            tools=schemas,
        )
        msg = resp.choices[0].message
        # Keep the whole message: Gemini attaches thought signatures it needs back next time.
        messages.append(msg.model_dump(exclude_none=True))
        if msg.content and msg.content.strip():
            print(f"\nai> {msg.content.strip()}")
        if not msg.tool_calls:
            return
        for call in msg.tool_calls:
            try:
                result = by_name[call.function.name].call(json.loads(call.function.arguments or "{}"))
            except Exception as e:  # report bad tool calls back to the model instead of crashing
                result = f"Error: {e}"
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


def openrouter_free_models(models):
    """IDs of the free models that can call tools, from OpenRouter's /models list."""
    def is_free(model):
        pricing = model.get("pricing") or {}
        try:
            return all(float(pricing.get(k) or 0) == 0 for k in ("prompt", "completion"))
        except (TypeError, ValueError):
            return False
    return [m["id"] for m in models
            if is_free(m) and "tools" in (m.get("supported_parameters") or [])
            and m["id"] != PROVIDERS["openrouter"][1]]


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
