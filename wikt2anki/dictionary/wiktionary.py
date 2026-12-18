"""Look up definitions on Wiktionary's REST API (online)."""

import html
import math
import re
import sys
import time
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests

API = "https://{wiki}.wiktionary.org/api/rest_v1/page/definition/{word}"
# Wikimedia asks for a descriptive User-Agent; requests without one may be blocked.
HEADERS = {"User-Agent": "wikt2anki/1.0 (personal flashcard script)"}


def strip_html(text):
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _retry_delay(value):
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return min(int((value.lstrip("0") or "0")[:3]), 60)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo:
            return max(0, min(60, math.ceil(date.timestamp() - time.time())))
    except (ValueError, OverflowError, OSError, TypeError):
        pass
    return 5


def _expect(value, kind):
    if not isinstance(value, kind):
        raise requests.RequestException("Malformed Wiktionary response")
    return value


def fetch_definitions(word, lang="en", wiki="en", max_defs=3, examples=True, session=None):
    """Return a list of (part_of_speech, definition, [examples]) for `word` in `lang`."""
    if max_defs <= 0:
        return []
    session = session or requests.Session()
    url = API.format(wiki=wiki, word=quote(word.replace(" ", "_"), safe=""))
    resp = session.get(url, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        # Rate-limited: wait as asked (Retry-After may be seconds or an HTTP date) and retry once.
        retry_after = resp.headers.get("Retry-After", "")
        wait = _retry_delay(retry_after)
        print(f"  rate-limited, retrying in {wait}s", file=sys.stderr)
        time.sleep(wait)
        resp = session.get(url, headers=HEADERS, timeout=15)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    try:
        data = _expect(resp.json(), dict)
    except ValueError as exc:
        raise requests.RequestException("Invalid Wiktionary JSON") from exc

    results = []
    for entry in _expect(data.get(lang, []), list):
        _expect(entry, dict)
        if entry.get("language") == "Translingual":
            continue  # ISO codes, chemical symbols, etc. listed alongside the real entries
        pos = _expect(entry.get("partOfSpeech", ""), str)
        for d in _expect(entry.get("definitions"), list):
            _expect(d, dict)
            # Sub-senses are nested inside their parent and also listed separately; keep only the parent's own text.
            raw = re.sub(r"<(ol|ul)\b.*", "", _expect(d.get("definition"), str), flags=re.S)
            definition = strip_html(raw)
            if not definition:
                continue
            exs = [strip_html(_expect(e, str)) for e in _expect(d.get("examples", []), list)] \
                if examples else []
            results.append((pos, definition, [e for e in exs if e][:2]))
            if len(results) >= max_defs:
                return results
    return results
