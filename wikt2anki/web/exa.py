"""Web search through Exa's free hosted MCP server, which needs no API key.

Adapted from Agent Reach (agent_reach/channels/web.py), MIT License, see LICENSE-agent-reach.
"""

import json
import re

from .common import WebError, fetch

EXA_MCP = "https://mcp.exa.ai/mcp"
_HEADER = re.compile(r"^(Title|URL|Published|Author):\s*(.*)$")
_LIMIT = re.compile(
    r"\b429\b|rate[ _-]?limit|too many requests|\bquota\b|"
    r"(?:usage|request|daily|monthly|free)[ _-]+limit|"
    r"(?:credit|credits|balance).{0,40}(?:exhaust|deplet|insufficient|exceed|reach)|"
    r"(?:out of|insufficient|exhausted).{0,20}credits?",
    re.IGNORECASE,
)


def _exa_error(text, code=None):
    if code in (-32602, "-32602"):
        return WebError("bad_input", f"Exa rejected the request: {text[:300]}")
    if code in (429, "429") or _LIMIT.search(text):
        return WebError("rate_limited", f"Exa: {text[:300]}",
                        "Exa's free search limit was reached; wait before trying again")
    return WebError("unavailable", f"Exa: {text[:300]}")


def exa_call(tool, arguments, timeout=30):
    """Call one tool on Exa's hosted MCP server and return its text."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": arguments}})
    raw = fetch(EXA_MCP, timeout=timeout, data=body.encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Accept": "application/json, text/event-stream"})
    # The reply is either plain JSON or server-sent events whose last "data:" line is it.
    payloads = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
    try:
        message = json.loads(payloads[-1] if payloads else raw)
    except (ValueError, RecursionError):
        raise WebError("unavailable", "Exa sent a reply that isn't JSON") from None
    malformed = WebError("unavailable", "Exa sent a malformed reply")
    if not isinstance(message, dict):
        raise malformed
    if "error" in message:
        error = message["error"]
        if not isinstance(error, dict):
            raise malformed
        raise _exa_error(str(error.get("message", error)), error.get("code"))
    result = message.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        raise malformed
    parts = []
    for item in result["content"]:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise malformed
        if item["type"] == "text":
            if not isinstance(item.get("text"), str):
                raise malformed
            parts.append(item["text"])
    if not parts or not isinstance(result.get("isError", False), bool):
        raise malformed
    text = "\n".join(parts)
    if result.get("isError"):
        raise _exa_error(text)
    return text


def parse_results(text, *, single_page=False):
    """Split Exa's "Title: / URL: / Published: / Author:" blocks into dicts with those
    keys (lowercase, None when missing) plus "text"."""
    results = []
    blocks = [text] if single_page else re.split(r"\n(?=Title: )", "\n" + text.strip())
    for block in blocks:
        block = block.strip()
        if not block.startswith("Title:"):
            continue
        fields, lines = {}, block.splitlines()
        i = 0
        while i < len(lines) and (match := _HEADER.match(lines[i])):
            value = match.group(2).strip()
            fields[match.group(1).lower()] = None if value in ("", "N/A") else value
            i += 1
        body = [line for line in lines[i:] if line.strip() not in ("Highlights:", "Text:")]
        results.append({"title": fields.get("title"), "url": fields.get("url"),
                        "published": fields.get("published"), "author": fields.get("author"),
                        "text": "\n".join(body).strip()})
    return results


def search(query, limit=5, timeout=30):
    """Search the web. Returns up to `limit` dicts with title, url, published and text."""
    query = (query or "").strip()
    if not query:
        raise WebError("bad_input", "the search query is empty")
    limit = max(1, min(int(limit), 10))
    text = exa_call("web_search_exa", {"query": query, "objective": query,
                                       "numResults": limit}, timeout)
    if not text.strip() or text.strip().startswith("No search results found."):
        return []
    results = parse_results(text)
    if not results:
        # Don't report a reply we couldn't read as "no results".
        raise WebError("unavailable", "Exa's reply had no results in a recognizable format")
    return results[:limit]
