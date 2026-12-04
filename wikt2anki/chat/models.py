"""Discover models for the authenticated chat client and check Gemini project access."""

import re

import requests

from .providers import GEMINI_BASE_URL, PROVIDERS


def gemini_models(client):
    url = GEMINI_BASE_URL.removesuffix("openai/") + "models"
    params = {"pageSize": 1000}
    models = []
    while True:
        response = requests.get(url, headers={"x-goog-api-key": client.api_key},
                                params=params, timeout=20, allow_redirects=False)
        response.raise_for_status()
        page = response.json()
        for entry in page.get("models", []):
            model = entry["name"].removeprefix("models/")
            if ("generateContent" in entry.get("supportedGenerationMethods", [])
                    and not any(word in model for word in ("-image", "-tts", "-audio",
                                                           "-robotics", "-computer-use"))):
                models.append(model)
        if not page.get("nextPageToken"):
            return models
        params = {**params, "pageToken": page["nextPageToken"]}


def openai_chat_model(model):
    # OpenAI's model records expose IDs but omit endpoint and tool capabilities.
    base = model.split(":")[1] if model.startswith("ft:") else model
    return (base.startswith(("gpt-", "chatgpt-", "o1", "o3", "o4"))
            and not any(part in base for part in ("-instruct", "-realtime", "-audio", "-tts",
                                                  "-transcribe", "-image", "-codex", "-pro",
                                                  "-deep-research", "-search", "-diarize"))
            and not base.startswith(("o1-mini", "o1-preview")))


def openrouter_models(client):
    key = client.get("/key", cast_to=object)["data"]
    remaining = key.get("limit_remaining")
    free_only = key.get("is_free_tier") is not False or (remaining is not None and remaining <= 0)
    catalog = client.get("/models/user", cast_to=object)["data"]
    choices = []
    for model in catalog:
        if "tools" not in model.get("supported_parameters", []):
            continue
        endpoints = model.get("endpoints")
        if endpoints is not None and "/api/v1/chat/completions" not in endpoints:
            continue
        architecture = model.get("architecture") or {}
        if any("text" not in architecture.get(field, ["text"])
               for field in ("input_modalities", "output_modalities")):
            continue
        pricing = model.get("pricing") or {}
        try:
            free = all(float(price) == 0 for price in
                       (pricing["prompt"], pricing["completion"], pricing.get("request", 0),
                        pricing.get("internal_reasoning", 0)))
        except (ValueError, TypeError, KeyError):
            free = False
        if free or not free_only:
            name = model["id"]
            choices.append((f"{name}  ({'free' if free else 'paid'})", name))
    return choices


def cloud_model_choices(api, client, provider):
    """Return menu labels and IDs, or a readable error for the setup menu."""
    try:
        if provider == "openrouter":
            choices = openrouter_models(client)
        elif provider == "gemini":
            choices = [(model, model) for model in gemini_models(client)]
        elif provider == "openai":
            choices = [(m.id, m.id) for m in client.models.list() if openai_chat_model(m.id)]
        else:
            choices = [(m.id, m.id) for m in client.models.list()
                       if getattr(m, "lifecycle", None) != "retired"]
    except (api.APIError, requests.RequestException, ValueError, KeyError, TypeError):
        return (f"Couldn't load the {provider} model list. "
                "Check the connection and the key's model-list permissions.")
    preferred = PROVIDERS[provider][1]
    return sorted(set(choices), key=lambda item: (item[1] != preferred, item[0])) or (
        f"{provider} lists no compatible chat models for this key.")


def check_gemini_model(api, client, model):
    """Return (message, exclude for this session) after one small tool-enabled request."""
    try:
        client.with_options(max_retries=0).chat.completions.create(
            model=model, messages=[{"role": "user", "content": "Reply OK."}], max_tokens=1,
            tools=[{"type": "function", "function": {
                "name": "ping", "description": "Echo a short message.",
                "parameters": {"type": "object", "properties": {"message": {"type": "string"}}},
            }}])
    except api.APIStatusError as exc:
        detail = str(exc.message).lower()
        if exc.status_code in (403, 404):
            return f"Gemini denied this key access to {model}.", True
        if exc.status_code == 429:
            body = exc.body if isinstance(exc.body, dict) else {}
            error = body.get("error", body)
            details = error.get("details", []) if isinstance(error, dict) else []
            zero_quota = any(str(v.get("quotaValue")) == "0"
                             for item in details if isinstance(item, dict)
                             for v in item.get("violations", []) if isinstance(v, dict))
            if zero_quota or re.search(r"\blimit:\s*0\b", detail):
                return f"This Gemini project has zero quota for {model}.", True
            return (f"Gemini rate-limited the check for {model}. "
                    "Retry later or choose another model."), False
        if exc.status_code == 400 and ("free tier" in detail or "enable billing" in detail):
            return f"Gemini requires billing for this project to use {model}.", True
        if exc.status_code == 400 and any(word in detail for word in ("tool", "function calling")):
            return f"{model} rejected the tools required for deck chat.", True
        return f"Gemini couldn't verify {model} (HTTP {exc.status_code}).", False
    except api.APIConnectionError:
        return "Couldn't reach Gemini to check model access.", False
    return None, False
