"""Python 3.9-compatible card HTML, model metadata, and note GUID helpers.

Static data (CSS, field names, templates, language names, base91 table) comes from
`cards_data.py`, generated from wikt2anki by `python run.py addon`.
"""

import hashlib
import html
import json
from urllib.parse import urlsplit

from .cards_data import (
    BASE91_TABLE,
    CARD_CSS,
    CUSTOM_CARD_SOURCE,
    LANGUAGE_NAMES,
    SETUP_DECK,
    SETUP_PACKAGES,
    WORD_FIELDS,
    WORD_MODEL_NAME_NORMAL,
    WORD_MODEL_NAME_REVERSE,
    WORD_TEMPLATES_NORMAL,
    WORD_TEMPLATES_REVERSE,
)


def _is_http_url(url):
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def _format_link(url, label=None):
    if not _is_http_url(url):
        return html.escape(url)
    href = html.escape(url, quote=True)
    text = html.escape(label if label is not None else url)
    return '<a href="{0}">{1}</a>'.format(href, text)


def format_source(source):
    """Format a card's Source field: link http(s) URLs (labelling Wiktionary pages)."""
    if source == CUSTOM_CARD_SOURCE or not _is_http_url(source):
        return html.escape(source)
    host = (urlsplit(source).hostname or "").lower()
    is_wiktionary = host == "wiktionary.org" or host.endswith(".wiktionary.org")
    return _format_link(source, "Wiktionary" if is_wiktionary else None)


def format_back(defs):
    """Render definitions as semantic HTML for the back of the card."""
    parts = []
    last_pos = None
    for pos, definition, exs in defs:
        if pos != last_pos:
            if last_pos is not None:
                parts.append("</ol>")
            if pos:
                parts.append("<h3 class='pos'>{0}</h3>".format(html.escape(pos)))
            parts.append("<ol>")
            last_pos = pos
        item = html.escape(definition)
        for example in exs:
            item += "<blockquote class='example'>“{0}”</blockquote>".format(html.escape(example))
        parts.append("<li>{0}</li>".format(item))
    if last_pos is not None:
        parts.append("</ol>")
    return "".join(parts)


def word_model_name(reverse=False):
    return WORD_MODEL_NAME_REVERSE if reverse else WORD_MODEL_NAME_NORMAL


def word_model_templates(reverse=False):
    source = WORD_TEMPLATES_REVERSE if reverse else WORD_TEMPLATES_NORMAL
    return [dict(item) for item in source]


def _fronts(cards, default_lang="en"):
    rows = list(cards)
    languages = {}
    for row in rows:
        word = row[0]
        lang = row[3] if len(row) > 3 else default_lang
        languages.setdefault(word, set()).add(lang)
    for row in rows:
        word, back, source = row[0], row[1], row[2]
        lang = row[3] if len(row) > 3 else default_lang
        front = "{0} [{1}]".format(word, lang) if len(languages[word]) > 1 else word
        yield word, back, source, lang, html.escape(front)


def guid_for(*values):
    """Same algorithm as genanki.guid_for so notes match .apkg imports."""
    hash_str = "__".join(str(val) for val in values)
    hash_bytes = hashlib.sha256(hash_str.encode("utf-8")).digest()[:8]
    hash_int = 0
    for byte in hash_bytes:
        hash_int = (hash_int << 8) + byte
    reversed_chars = []
    base = len(BASE91_TABLE)
    while hash_int > 0:
        reversed_chars.append(BASE91_TABLE[hash_int % base])
        hash_int //= base
    return "".join(reversed(reversed_chars))


def note_guid(deck_name, word, lang, legacy_guid_lang="en"):
    """Same GUID rule as wikt2anki.cards.write_apkg."""
    parts = (deck_name, word) if lang == legacy_guid_lang else (deck_name, word, lang)
    if any("__" in part or part.startswith("_") or part.endswith("_") for part in parts):
        return guid_for(json.dumps(parts).encode("utf-8").hex())
    return guid_for(*parts)
