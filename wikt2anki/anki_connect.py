"""Send cards directly to a running Anki desktop through the AnkiConnect add-on (2055492159).

Only local loopback HTTP addresses are allowed (127.0.0.1, localhost, [::1]).
"""

import base64
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .dictionary import editions
from .cards import (
    CARD_CSS,
    MINE_MEDIA_RE,
    WORD_FIELDS,
    _fronts,
    language_tag,
    format_source,
    word_model_name,
    word_model_templates,
)

DEFAULT_URL = "http://127.0.0.1:8765"
API_VERSION = 6
TIMEOUT = 10
BATCH_SIZE = 50
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "::1")
NOT_RUNNING_MESSAGE = "Start Anki and install the AnkiConnect add-on (code 2055492159)"


class AnkiConnectError(RuntimeError):
    """Raised when AnkiConnect cannot be reached or returns an error or malformed reply."""


@dataclass
class SendResult:
    added: int = 0
    updated: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)


def resolve_url(url=None):
    """Return a validated loopback AnkiConnect URL."""
    target = url if url is not None else (os.environ.get("ANKICONNECT_URL") or DEFAULT_URL)
    if not isinstance(target, str) or not target or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in target
    ):
        raise AnkiConnectError(f"Invalid ANKICONNECT_URL: {target!r}")
    try:
        parsed = urlsplit(target)
        _ = parsed.port  # raises ValueError on invalid port
    except ValueError as exc:
        raise AnkiConnectError(f"Invalid ANKICONNECT_URL: {target!r}") from exc
    host = (parsed.hostname or "").lower()
    if (parsed.scheme.lower() != "http"
            or host not in ALLOWED_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment):
        raise AnkiConnectError(
            "ANKICONNECT_URL must use http://127.0.0.1, http://localhost, or http://[::1]."
        )
    return target


def invoke(action, params=None, *, url=None, timeout=None):
    """Send a single AnkiConnect v6 action and return its result field."""
    target = resolve_url(url)
    payload = {
        "action": action,
        "version": API_VERSION,
        "params": {} if params is None else params,
    }
    try:
        response = requests.post(target, json=payload, timeout=TIMEOUT if timeout is None else timeout)
    except requests.ConnectionError as exc:
        raise AnkiConnectError(NOT_RUNNING_MESSAGE) from exc
    except requests.Timeout as exc:
        raise AnkiConnectError("Timed out waiting for AnkiConnect.") from exc
    except requests.RequestException as exc:
        raise AnkiConnectError(f"AnkiConnect request failed: {exc}") from exc

    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        raise AnkiConnectError(f"AnkiConnect returned HTTP {response.status_code}.") from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise AnkiConnectError("Malformed JSON response from AnkiConnect.") from exc

    if not isinstance(data, dict) or "error" not in data or "result" not in data:
        raise AnkiConnectError("Malformed response from AnkiConnect.")
    if data["error"] is not None:
        raise AnkiConnectError(str(data["error"]))
    return data["result"]


def check_connection(*, url=None, timeout=None):
    """Verify AnkiConnect is reachable and responding cleanly."""
    return invoke("version", url=url, timeout=timeout)


def escape_query(value):
    """Escape a value for use inside double quotes in an Anki findNotes query."""
    return (value
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("*", "\\*")
            .replace("_", "\\_")
            .replace(":", "\\:"))


def _note_query(deck_name, model_name, word, def_lang="en"):
    query = (f'deck:"{escape_query(deck_name)}" '
             f'note:"{escape_query(model_name)}" '
             f'Word:"{escape_query(word)}"')
    if def_lang and def_lang != "en":
        query += f' Source:"{escape_query(def_lang)}.wiktionary.org"'
    return query


def _invoke_multi(actions, *, url=None):
    """Execute AnkiConnect actions in `multi` chunks of at most BATCH_SIZE."""
    if not actions:
        return []
    replies = []
    for start in range(0, len(actions), BATCH_SIZE):
        chunk = [
            {
                "action": item["action"],
                "version": API_VERSION,
                "params": item.get("params", {}),
            }
            for item in actions[start:start + BATCH_SIZE]
        ]
        result = invoke("multi", {"actions": chunk}, url=url)
        if not isinstance(result, list) or len(result) != len(chunk):
            raise AnkiConnectError("Malformed multi response from AnkiConnect.")
        for entry in result:
            if not isinstance(entry, dict) or "error" not in entry or "result" not in entry:
                raise AnkiConnectError("Malformed multi item response from AnkiConnect.")
            replies.append(entry)
    return replies


def send_cards(cards, deck_name, reverse=False, legacy_guid_lang="en", *,
               pronunciations=None, media_dir=None, context_media=None,
               context_media_dir=None, url=None):
    """Send cards to Anki via AnkiConnect, updating existing notes matched by Word.

    Creates the deck and note type if missing without modifying existing note types.
    Notes created via AnkiConnect receive Anki-generated GUIDs rather than .apkg GUIDs.
    """
    target = resolve_url(url)
    rows = list(_fronts(cards, legacy_guid_lang))
    if not rows:
        return SendResult()

    invoke("createDeck", {"deck": deck_name}, url=target)

    model_name = word_model_name(reverse)
    models = invoke("modelNames", url=target)
    if not isinstance(models, list) or not all(isinstance(name, str) for name in models):
        raise AnkiConnectError("Malformed modelNames response from AnkiConnect.")
    if model_name not in models:
        card_templates = [
            {"Name": t["name"], "Front": t["qfmt"], "Back": t["afmt"]}
            for t in word_model_templates(reverse)
        ]
        invoke("createModel", {
            "modelName": model_name,
            "inOrderFields": list(WORD_FIELDS),
            "css": CARD_CSS,
            "isCloze": False,
            "cardTemplates": card_templates,
        }, url=target)

    prepared = []
    tags = []
    media_files = {}
    for raw, (word, back, source, lang, front) in zip(cards, rows):
        source_html = format_source(source)
        def_lang = raw[4] if len(raw) >= 5 and raw[4] else editions.source_def_lang(source)
        pronunciation = (pronunciations or {}).get((word, lang))
        if pronunciation:
            source_html += pronunciation.answer_html()
            if pronunciation.media and media_dir is not None:
                media_path = Path(media_dir, pronunciation.media)
                if media_path.is_file():
                    media_files[pronunciation.media] = media_path
        prepared.append((front, back, source_html, def_lang))
        tags.append(language_tag(lang))

    if context_media and context_media_dir is not None:
        for name in context_media:
            if isinstance(name, str) and MINE_MEDIA_RE.fullmatch(name):
                clip_path = Path(context_media_dir, name)
                if clip_path.is_file():
                    media_files[name] = clip_path

    if media_files:
        media_names = list(media_files)
        media_actions = [
            {
                "action": "storeMediaFile",
                "params": {
                    "filename": name,
                    "data": base64.b64encode(media_files[name].read_bytes()).decode("ascii"),
                },
            }
            for name in media_names
        ]
        media_replies = _invoke_multi(media_actions, url=target)
        for name, reply in zip(media_names, media_replies):
            if reply["error"] is not None:
                raise AnkiConnectError(f"Failed to upload media '{name}': {reply['error']}")

    find_actions = [
        {"action": "findNotes", "params": {"query": _note_query(deck_name, model_name, front, def_lang)}}
        for front, _, _, def_lang in prepared
    ]
    find_replies = _invoke_multi(find_actions, url=target)

    added = 0
    updated = 0
    failed = []
    write_ops = []
    for (front, back, source_html, _), tag, reply in zip(prepared, tags, find_replies):
        if reply["error"] is not None:
            failed.append((front, str(reply["error"])))
            continue
        note_ids = reply["result"]
        if not isinstance(note_ids, list) or not all(type(nid) is int for nid in note_ids):
            failed.append((front, "malformed findNotes result"))
            continue
        if note_ids:
            # Tag notes made before wikt2anki tagged its notes, so /known sync can tell
            # their language. Same multi batch; a failure here doesn't fail the card.
            write_ops.append(("tag", front, {
                "action": "addTags", "params": {"notes": [note_ids[0]], "tags": tag},
            }))
            write_ops.append(("updated", front, {
                "action": "updateNoteFields",
                "params": {
                    "note": {
                        "id": note_ids[0],
                        "fields": {
                            "Definition": back,
                            "Source": source_html,
                        },
                    }
                },
            }))
        else:
            write_ops.append(("added", front, {
                "action": "addNote",
                "params": {
                    "note": {
                        "deckName": deck_name,
                        "modelName": model_name,
                        "fields": {
                            "Word": front,
                            "Definition": back,
                            "Source": source_html,
                        },
                        "tags": [tag],
                    }
                },
            }))

    write_replies = _invoke_multi([op[2] for op in write_ops], url=target)

    for (kind, front, _), reply in zip(write_ops, write_replies):
        if kind == "tag":
            continue
        if reply["error"] is not None:
            failed.append((front, str(reply["error"])))
        elif kind == "added":
            if reply["result"] is None:
                failed.append((front, "note was not created"))
            else:
                added += 1
        else:
            updated += 1

    return SendResult(added=added, updated=updated, failed=failed)


def format_result(result, deck_name):
    """Format a SendResult for CLI and chat output."""
    parts = [f"{result.added} added", f"{result.updated} updated"]
    if result.failed:
        parts.append(f"{len(result.failed)} failed")
    lines = [f"Sent to Anki deck '{deck_name}': {', '.join(parts)}."]
    for word, reason in result.failed:
        lines.append(f"  Failed '{word}': {reason}")
    return "\n".join(lines)
