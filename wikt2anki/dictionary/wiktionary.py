"""Look up definitions on Wiktionary's REST API (online)."""

import html
import re
import sys
import time
from urllib.parse import quote

import requests

API = "https://{wiki}.wiktionary.org/api/rest_v1/page/definition/{word}"
# Wikimedia asks for a descriptive User-Agent; requests without one may be blocked.
HEADERS = {"User-Agent": "wikt2anki/1.0 (personal flashcard script)"}


def strip_html(text):
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def fetch_definitions(word, lang="en", wiki="en", max_defs=3, examples=True, session=None):
    """Return a list of (part_of_speech, definition, [examples]) for `word` in `lang`."""
    session = session or requests.Session()
    url = API.format(wiki=wiki, word=quote(word.replace(" ", "_"), safe=""))
    resp = session.get(url, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        # Rate-limited: wait as asked (Retry-After may be seconds or an HTTP date) and retry once.
        retry_after = resp.headers.get("Retry-After", "")
        wait = min(int(retry_after), 60) if retry_after.isdigit() else 5
        print(f"  rate-limited, retrying in {wait}s", file=sys.stderr)
        time.sleep(wait)
        resp = session.get(url, headers=HEADERS, timeout=15)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    data = resp.json()

    results = []
    for entry in data.get(lang, []):
        if entry.get("language") == "Translingual":
            continue  # ISO codes, chemical symbols, etc. listed alongside the real entries
        pos = entry.get("partOfSpeech", "")
        for d in entry.get("definitions", []):
            # Sub-senses are nested inside their parent and also listed separately; keep only the parent's own text.
            raw = re.sub(r"<(ol|ul)\b.*", "", d.get("definition", ""), flags=re.S)
            definition = strip_html(raw)
            if not definition:
                continue
            exs = [strip_html(e) for e in d.get("examples", [])] if examples else []
            results.append((pos, definition, [e for e in exs if e][:2]))
            if len(results) >= max_defs:
                return results
    return results
