"""Read a web page as plain text: Jina Reader first, then Exa if Jina fails.

Adapted from Agent Reach (agent_reach/channels/web.py), MIT License, see LICENSE-agent-reach.
"""

import re

from .common import WebError, fetch
from .exa import exa_call, parse_results
from .urls import public_url

JINA = "https://r.jina.ai/"
_SCAN_BYTES = 4096


def is_antibot_page(text):
    """True for clear Jina CAPTCHA or Cloudflare challenge pages instead of the content."""
    sample = text[:_SCAN_BYTES].casefold()
    jina_captcha = "warning:" in sample and "requiring captcha" in sample
    challenge = any(marker in sample for marker in (
        "title: just a moment...", "## performing security verification",
        "title: attention required! | cloudflare"))
    cloudflare = "title: attention required! | cloudflare" in sample and (
        "ray id" in sample or "/cdn-cgi/challenge-platform/" in sample)
    return (jina_captcha and challenge) or cloudflare


def read_jina(url, timeout=30):
    body = fetch(JINA + url, timeout=timeout, headers={"Accept": "text/plain"})
    if is_antibot_page(body):
        raise WebError("unavailable", "the site showed an anti-bot check instead of the page")
    # Jina returns the site's error page as content, with a warning in its header.
    header = body.split("Markdown Content:", 1)[0]
    error = re.search(r"^Warning: Target URL returned error (\d+)(.*)$", header, re.M)
    if error and int(error.group(1)) >= 400:
        raise WebError("unavailable", f"the site returned error {error.group(1)}"
                       f"{error.group(2).rstrip()}")
    if re.search(r"^Warning:.*\btruncated\b", header, re.M | re.I):
        raise WebError("unavailable", "Jina returned truncated content")
    title = re.search(r"^Title:[ \t]*(.*)$", header, re.M)
    content = body.split("Markdown Content:", 1)[1] if "Markdown Content:" in body else body
    if not content.strip():
        raise WebError("unavailable", "Jina returned no content")
    return {"title": title.group(1).strip() if title else None, "url": url,
            "text": content.strip()}


def read_exa(url, timeout=30, *, max_characters=20000):
    text = exa_call("web_fetch_exa", {"urls": [url], "maxCharacters": max_characters}, timeout)
    results = parse_results(text, single_page=True)
    if results:
        page = results[0]
        if not page["text"]:
            raise WebError("unavailable", "Exa returned no content")
        return {"title": page["title"], "url": page["url"] or url, "text": page["text"]}
    if not text.strip():
        raise WebError("unavailable", "Exa returned no content")
    return {"title": None, "url": url, "text": text.strip()}


def read_page(url, timeout=30, *, max_characters=20000):
    """Read a public web page. Returns a dict with title, url and text (Markdown)."""
    try:
        url = public_url(url)
    except ValueError as e:
        raise WebError("bad_input", str(e)) from None
    try:
        page = read_jina(url, timeout)
    except WebError as first:
        try:
            page = read_exa(url, timeout, max_characters=max_characters)
        except WebError as second:
            raise WebError(second.kind, f"Jina Reader: {first}; Exa: {second}") from None
    return {**page, "text": page["text"][:max_characters]}
