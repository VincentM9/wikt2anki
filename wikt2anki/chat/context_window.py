"""Read the selected model's input capacity and, where supported, count its next prompt."""

import json
import re
from urllib.parse import quote

import anthropic
import openai

METADATA_ERRORS = (anthropic.APIError, openai.APIError, KeyError, ValueError, TypeError, AttributeError)


def positive(value):
    return value if type(value) is int and value > 0 else None


def window_tokens(client, provider, model):
    """Prefer loaded runtime limits to a model's training maximum."""
    try:
        api = client.with_options(max_retries=0, timeout=4)
        if provider == "claude":
            return positive(api.models.retrieve(model).max_input_tokens)
        if provider == "gemini":
            url = "https://generativelanguage.googleapis.com/v1beta/models/" + quote(model, safe="")
            row = api.get(url, cast_to=object, options={"headers": {"x-goog-api-key": client.api_key}})
            return positive(row.get("inputTokenLimit"))
        if provider == "openrouter":
            rows = api.get("/models/user", cast_to=object)["data"]
            return next((positive(m.get("context_length")) for m in rows if m["id"] == model), None)
        if provider == "openai":
            row = api.models.retrieve(model)
            reported = positive(getattr(row, "context_window", None))
            if reported:
                return reported
            # Published windows for these API model families and their dated snapshots.
            base = model.split(":")[1] if model.startswith("ft:") else model
            base = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", base)
            if base in ("gpt-5", "gpt-5-mini", "gpt-5-nano"):
                return 400000
            if base in ("gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano"):
                return 1047576
            if base in ("gpt-4o", "gpt-4o-mini"):
                return 128000
            return None
        root = str(client.base_url).rstrip("/").removesuffix("/v1")
        try:
            rows = api.get("/models", cast_to=object)["data"]
        except METADATA_ERRORS:
            rows = []  # Native endpoints can still report a loaded instance.
        for row in rows:
            if row["id"] == model:
                window = positive((row.get("meta") or {}).get("n_ctx")) or positive(row.get("max_model_len"))
                if window:
                    return window
        # Some single-model llama.cpp servers expose the loaded slot size only via /props.
        if len(rows) == 1 and rows[0]["id"] == model:
            try:
                props = api.get(root + "/props", cast_to=object)
                window = positive(props.get("default_generation_settings", {}).get("n_ctx"))
                if window:
                    return window
            except METADATA_ERRORS:
                pass
        # Ollama and LM Studio advertise the configured window on loaded instances.
        for path in ("/api/ps", "/api/v1/models"):
            try:
                rows = api.get(root + path, cast_to=object)["models"]
                for row in rows:
                    if row.get("name", "").removesuffix(":latest") == model.removesuffix(":latest"):
                        if positive(row.get("context_length")):
                            return row["context_length"]
                    for instance in row.get("loaded_instances", []):
                        if model in (row.get("key"), instance.get("id")):
                            return positive(instance.get("config", {}).get("context_length"))
            except METADATA_ERRORS:
                continue
    except METADATA_ERRORS:
        pass
    return None


def anthropic_messages(messages):
    """Translate chat-completion tool exchanges for local /messages/count_tokens."""
    converted = []
    for msg in messages:
        role, content = msg["role"], msg.get("content")
        if role == "tool":
            block = {"type": "tool_result", "tool_use_id": msg["tool_call_id"], "content": content}
            if converted and converted[-1]["role"] == "user" and isinstance(converted[-1]["content"], list):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
        elif msg.get("tool_calls"):
            blocks = [{"type": "text", "text": content}] if content else []
            for call in msg["tool_calls"]:
                function = call["function"]
                blocks.append({"type": "tool_use", "id": call["id"], "name": function["name"],
                               "input": json.loads(function["arguments"])})
            converted.append({"role": role, "content": blocks})
        else:
            converted.append({"role": role, "content": content})
    return converted
