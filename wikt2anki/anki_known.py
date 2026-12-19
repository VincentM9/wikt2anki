"""Read known words from a running Anki collection and suggest the next frequent words."""

from __future__ import annotations

import contextvars
import html
import json
import os
import re
import shlex
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import anki_connect, cards, ui
from .chat import known
from .dictionary import frequency, offline

BATCH_SIZE = 500
MATURE_INTERVAL_DAYS = 21
BACKGROUND_TIMEOUT = 1.5
DEFAULT_NEXT_COUNT = 20
SETTINGS_FILENAME = "anki_sync.json"

_WIKT2ANKI_MODELS = frozenset((cards.word_model_name(False), cards.word_model_name(True)))
_LANG_CODE_RE = re.compile(r"^[a-z]{2,3}(?:-[a-z]+)?$")
_SOUND_RE = re.compile(r"\[sound:[^\]]*\]", re.IGNORECASE)
_SEPARATOR_RE = re.compile(r"\t|\||;|::|—|–|\s+-\s+|\s+/\s+|:\s+")
_LANG_TAG_RE = re.compile(r"^(.*?)\s*\[([a-z]{2,3}(?:-[a-z]+)?)\]$", re.IGNORECASE)
_BLOCK_BREAK_TAGS = frozenset(("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"))


@dataclass(frozen=True)
class SyncSettings:
    deck: str | None = None
    field: str | None = None
    mature: bool = False

    def has_custom_scope(self) -> bool:
        return bool(self.deck and self.field)

    def to_dict(self) -> dict[str, object]:
        return {"deck": self.deck, "field": self.field, "mature": bool(self.mature)}


@dataclass(frozen=True)
class SyncResult:
    lang: str
    added: int
    matched: int


class _WordTextParser(HTMLParser):
    """Strip HTML tags while preserving line breaks and dropping script/style blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
        elif tag in _BLOCK_BREAK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if tag.lower() in _BLOCK_BREAK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in _BLOCK_BREAK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.parts.append(data)


class _LinkExtractor(HTMLParser):
    """Collect href values from anchor tags in a Source field."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.links.append(value)


def _is_int(value: object) -> bool:
    return type(value) is int


def _is_wiktionary_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return (
        parsed.scheme.lower() in ("http", "https")
        and (host == "wiktionary.org" or host.endswith(".wiktionary.org"))
        and parsed.path.startswith("/wiki/")
    )


def source_matches_language(source_html: str, lang: str) -> bool:
    """Return True only when Source's first link is a Wiktionary URL for `lang`."""
    target_name = offline.LANGUAGE_NAMES.get(lang)
    if not target_name or not isinstance(source_html, str) or not source_html.strip():
        return False
    extractor = _LinkExtractor()
    extractor.feed(source_html)
    extractor.close()
    if extractor.links:
        candidate = extractor.links[0].strip()
    else:
        candidate = html.unescape(source_html).strip()
    if not _is_wiktionary_url(candidate):
        return False
    fragment = unquote(urlsplit(candidate).fragment).replace("_", " ").strip().casefold()
    return fragment == target_name.casefold()


def strip_html_word(value: str, *, lang: str | None = None, strip_lang_tag: bool = False) -> str:
    """Strip HTML, Anki sound tags, extra lines, and gloss separators from a field value."""
    if not isinstance(value, str) or not value:
        return ""
    parser = _WordTextParser()
    parser.feed(value)
    parser.close()
    text = _SOUND_RE.sub("", "".join(parser.parts)).replace("\xa0", " ")
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if not first_line:
        return ""
    word = _SEPARATOR_RE.split(first_line, maxsplit=1)[0].strip()
    if strip_lang_tag and lang:
        match = _LANG_TAG_RE.match(word)
        if match:
            if match.group(2).casefold() != lang.casefold():
                return ""
            word = match.group(1).strip()
    return word


def card_qualifies(card: dict, *, mature: bool = False) -> bool:
    """Return True when a card meets the review/maturity requirement."""
    if not isinstance(card, dict):
        return False
    if mature:
        interval = card.get("interval")
        return _is_int(interval) and interval >= MATURE_INTERVAL_DAYS
    reps = card.get("reps")
    return _is_int(reps) and reps >= 1


def _settings_path(data_dir=None) -> Path:
    return Path(data_dir if data_dir is not None else known.DATA_DIR, SETTINGS_FILENAME)


def load_settings(data_dir=None) -> dict[str, SyncSettings]:
    """Load per-language Anki sync settings from data/anki_sync.json."""
    path = _settings_path(data_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, SyncSettings] = {}
    for lang, item in raw.items():
        if not isinstance(lang, str) or not _LANG_CODE_RE.fullmatch(lang) or not isinstance(item, dict):
            continue
        deck = item.get("deck")
        field = item.get("field")
        mature = item.get("mature", False)
        if deck is not None and (not isinstance(deck, str) or not deck.strip()):
            continue
        if field is not None and (not isinstance(field, str) or not field.strip()):
            continue
        if (deck is None) != (field is None) or not isinstance(mature, bool):
            continue
        result[lang] = SyncSettings(deck=deck, field=field, mature=mature)
    return result


def save_settings(lang: str, settings: SyncSettings, data_dir=None) -> None:
    """Atomically persist Anki sync settings for `lang`."""
    path = _settings_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {code: cfg.to_dict() for code, cfg in load_settings(data_dir).items()}
    data[lang] = settings.to_dict()
    encoded = json.dumps(data, indent=2, ensure_ascii=False)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp, SETTINGS_FILENAME)
        staged.write_text(encoded, encoding="utf-8")
        os.replace(staged, path)


def _invoke(action: str, params=None, *, url=None, timeout=None):
    kwargs = {}
    if url is not None:
        kwargs["url"] = url
    if timeout is not None:
        kwargs["timeout"] = timeout
    return anki_connect.invoke(action, params, **kwargs)


def _unique_note_ids(raw_ids) -> list[int]:
    if not isinstance(raw_ids, list) or not all(_is_int(nid) for nid in raw_ids):
        raise anki_connect.AnkiConnectError("Malformed findNotes response from AnkiConnect.")
    return list(dict.fromkeys(raw_ids))


def _note_query(settings: SyncSettings) -> str:
    if settings.has_custom_scope():
        return f'deck:"{anki_connect.escape_query(settings.deck)}"'
    normal = anki_connect.escape_query(cards.word_model_name(False))
    reversed_name = anki_connect.escape_query(cards.word_model_name(True))
    return f'(note:"{normal}" OR note:"{reversed_name}")'


def _extract_scoped_word(note: dict, lang: str, settings: SyncSettings) -> str:
    if not isinstance(note, dict) or not note:
        return ""
    fields = note.get("fields")
    if not isinstance(fields, dict):
        return ""
    if settings.has_custom_scope():
        entry = fields.get(settings.field)
        if not isinstance(entry, dict):
            return ""
        return strip_html_word(entry.get("value", ""), lang=lang, strip_lang_tag=True)
    if note.get("modelName") not in _WIKT2ANKI_MODELS:
        return ""
    source_entry = fields.get("Source")
    word_entry = fields.get("Word")
    if not isinstance(source_entry, dict) or not isinstance(word_entry, dict):
        return ""
    tags = note.get("tags")
    tagged = isinstance(tags, list) and cards.language_tag(lang) in tags
    if not tagged and not source_matches_language(source_entry.get("value", ""), lang):
        return ""
    return strip_html_word(word_entry.get("value", ""), lang=lang, strip_lang_tag=True)


def collect_known_from_anki(
    lang: str,
    settings: SyncSettings | None = None,
    *,
    url=None,
    timeout=None,
) -> list[str]:
    """Collect qualifying words for `lang` from AnkiConnect in bounded 500-id batches."""
    lang = (lang or "").strip().lower()
    if not _LANG_CODE_RE.fullmatch(lang):
        raise ValueError(f"Invalid language code: {lang!r}")
    cfg = settings if settings is not None else SyncSettings()
    if (cfg.deck is None) != (cfg.field is None):
        raise ValueError('Specify both deck "NAME" and field NAME together.')
    if not cfg.has_custom_scope() and lang not in offline.LANGUAGE_NAMES:
        raise ValueError(
            f"Unknown Wiktionary section name for '{lang}'. "
            'Specify deck "NAME" field NAME to sync this language.'
        )

    note_ids = _unique_note_ids(
        _invoke("findNotes", {"query": _note_query(cfg)}, url=url, timeout=timeout)
    )
    found: dict[str, str] = {}
    for start in range(0, len(note_ids), BATCH_SIZE):
        batch = note_ids[start:start + BATCH_SIZE]
        notes_info = _invoke("notesInfo", {"notes": batch}, url=url, timeout=timeout)
        if not isinstance(notes_info, list):
            raise anki_connect.AnkiConnectError("Malformed notesInfo response from AnkiConnect.")

        candidates: dict[int, tuple[str, str]] = {}
        card_to_note: dict[int, int] = {}
        card_ids: list[int] = []
        for note in notes_info:
            word = _extract_scoped_word(note, lang, cfg)
            if not word:
                continue
            note_id = note.get("noteId")
            note_cards = note.get("cards")
            if not _is_int(note_id) or not isinstance(note_cards, list):
                continue
            key = known.normalized(word)
            if not key or key in found:
                continue
            candidates[note_id] = (key, word)
            for cid in note_cards:
                if _is_int(cid) and cid not in card_to_note:
                    card_to_note[cid] = note_id
                    card_ids.append(cid)

        qualifying: set[int] = set()
        for cstart in range(0, len(card_ids), BATCH_SIZE):
            cbatch = card_ids[cstart:cstart + BATCH_SIZE]
            cards_info = _invoke("cardsInfo", {"cards": cbatch}, url=url, timeout=timeout)
            if not isinstance(cards_info, list):
                raise anki_connect.AnkiConnectError("Malformed cardsInfo response from AnkiConnect.")
            for card in cards_info:
                if not card_qualifies(card, mature=cfg.mature):
                    continue
                nid = card_to_note.get(card.get("cardId"))
                if nid is None:
                    raw_nid = card.get("note")
                    nid = raw_nid if _is_int(raw_nid) else None
                if nid is not None:
                    qualifying.add(nid)

        for nid in qualifying:
            pair = candidates.get(nid)
            if pair is not None:
                found.setdefault(pair[0], pair[1])
    return list(found.values())


def sync_language(
    lang: str,
    settings: SyncSettings | None = None,
    *,
    data_dir=None,
    url=None,
    timeout=None,
    save: bool = False,
) -> SyncResult:
    """Sync qualifying Anki words for `lang` into the local known-word SQLite list."""
    cfg = settings if settings is not None else load_settings(data_dir).get(lang, SyncSettings())
    words = collect_known_from_anki(lang, cfg, url=url, timeout=timeout)
    existing = known.known_words(lang)
    new_words = [word for word in words if known.normalized(word) not in existing]
    if new_words:
        known.vocabulary(lang, new_words)
    if save:
        save_settings(lang, cfg, data_dir=data_dir)
    return SyncResult(lang=lang, added=len(new_words), matched=len(words))


def parse_sync_args(arg: str) -> tuple[str, SyncSettings | None]:
    """Parse `LANG: [deck "NAME"] [field NAME] [mature|reviewed]`.

    Returns `(lang, settings)` where `settings` is None when no options were supplied.
    """
    text = (arg or "").strip()
    if not text:
        raise ValueError('Usage: /known sync LANG: [deck "NAME"] [field NAME] [mature|reviewed]')
    match = re.match(r"^([a-zA-Z]{2,3}(?:-[a-zA-Z]+)?)(?::\s*|\s+|$)(.*)$", text, re.S)
    if not match:
        raise ValueError('Usage: /known sync LANG: [deck "NAME"] [field NAME] [mature|reviewed]')
    lang, rest = match.group(1).lower(), match.group(2).strip()
    if not rest:
        return lang, None
    try:
        tokens = shlex.split(rest)
    except ValueError as exc:
        raise ValueError(f"Couldn't parse sync options: {exc}") from exc

    deck = None
    field = None
    mature = False
    i = 0
    while i < len(tokens):
        tok = tokens[i].lower()
        if tok == "deck":
            if i + 1 >= len(tokens) or not tokens[i + 1].strip():
                raise ValueError('Expected a deck name after "deck".')
            deck = tokens[i + 1]
            i += 2
        elif tok == "field":
            if i + 1 >= len(tokens) or not tokens[i + 1].strip():
                raise ValueError('Expected a field name after "field".')
            field = tokens[i + 1]
            i += 2
        elif tok == "mature":
            mature = True
            i += 1
        elif tok == "reviewed":  # the default: undoes a saved "mature"
            mature = False
            i += 1
        else:
            raise ValueError(
                f"Unknown sync option {tokens[i]!r}. "
                'Usage: /known sync LANG: [deck "NAME"] [field NAME] [mature|reviewed]'
            )
    if (deck is None) != (field is None):
        raise ValueError(
            'Specify both deck "NAME" and field NAME together (or neither to sync wikt2anki note types).'
        )
    return lang, SyncSettings(deck=deck, field=field, mature=mature)


def run_sync_command(arg: str) -> bool:
    """Handle `/known sync ...`. Returns False (never modifies the active deck)."""
    try:
        lang, parsed = parse_sync_args(arg)
        settings = parsed if parsed is not None else load_settings().get(lang, SyncSettings())
        result = sync_language(lang, settings, save=True)
    except (ValueError, anki_connect.AnkiConnectError, sqlite3.Error, OSError) as exc:
        print(f"Sync failed: {exc}")
        return False
    mode = "mature only" if settings.mature else "reviewed"
    scope = (
        f'deck "{settings.deck}", field {settings.field}'
        if settings.has_custom_scope()
        else "wikt2anki note types"
    )
    print(
        f"Synced {lang} from Anki ({scope}, {mode}): "
        f"{result.added} new, {result.matched} qualifying word(s)."
    )
    if result.matched == 0 and not settings.has_custom_scope():
        print(
            "Tip: default sync only counts wikt2anki note types with a Wiktionary language section. "
            f'To sync another deck, run: /known sync {lang}: deck "NAME" field NAME'
        )
    return False


def start_background_refresh(
    *,
    data_dir=None,
    timeout: float = BACKGROUND_TIMEOUT,
    url=None,
) -> threading.Thread | None:
    """Refresh saved Anki sync languages in a daemon thread without blocking chat startup."""
    configs = load_settings(data_dir)
    if not configs:
        return None
    ctx = contextvars.copy_context()

    def _worker() -> None:
        try:
            _invoke("version", url=url, timeout=timeout)
        except Exception:
            return
        added_parts: list[str] = []
        for lang, cfg in configs.items():
            try:
                result = sync_language(lang, cfg, data_dir=data_dir, url=url, timeout=timeout)
            except Exception:
                continue
            if result.added > 0:
                added_parts.append(f"{result.added} new {lang} word(s)")
        if added_parts:
            print(f"Synced from Anki: {', '.join(added_parts)}.")

    thread = threading.Thread(
        target=lambda: ctx.run(_worker),
        name="anki-known-refresh",
        daemon=True,
    )
    thread.start()
    return thread


def next_words(
    lang: str,
    count: int = DEFAULT_NEXT_COUNT,
    *,
    deck=None,
    known_set=None,
) -> tuple[list[str], str | None]:
    """Return `(words, error)` for the `count` most frequent unknown words not in the deck."""
    lang = (lang or "").strip().lower()
    if not _LANG_CODE_RE.fullmatch(lang):
        return [], "Usage: /next LANG: [N]  (default 20)"
    if isinstance(count, bool):
        return [], "Count must be a positive integer."
    try:
        n = int(count)
    except (TypeError, ValueError):
        return [], "Count must be a positive integer."
    if n < 1:
        return [], "Count must be a positive integer."
    n = min(n, 200)

    excluded = set(deck) if deck is not None else set()
    excluded.update(known_set if known_set is not None else known.known_words(lang))
    seen: set[str] = set()

    def should_skip(word: str) -> bool:
        key = known.normalized(word)
        if key in excluded or key in seen:
            return True
        seen.add(key)
        return False

    chosen, _, problem = frequency.common_word_list(lang, n, 0, skip=should_skip, max_count=200)
    return chosen, problem


def parse_next_args(arg: str) -> tuple[str, int]:
    """Parse `LANG: [N]` (also accepts `LANG [N]`)."""
    text = (arg or "").strip()
    if not text:
        raise ValueError("Usage: /next LANG: [N]  (default 20)")
    match = re.match(r"^([a-zA-Z]{2,3}(?:-[a-zA-Z]+)?)(?::\s*|\s+|$)(.*)$", text, re.S)
    if not match:
        raise ValueError("Usage: /next LANG: [N]  (default 20)")
    lang, rest = match.group(1).lower(), match.group(2).strip()
    if not rest:
        return lang, DEFAULT_NEXT_COUNT
    if not rest.isascii() or not rest.isdigit():
        raise ValueError("Usage: /next LANG: [N]  (N must be a positive integer, default 20)")
    count = int(rest)
    if count < 1:
        raise ValueError("Usage: /next LANG: [N]  (N must be a positive integer, default 20)")
    return lang, count


def run_next_command(arg: str) -> bool:
    """Handle `/next LANG: [N]`, showing the words and offering to add them."""
    from .chat import tools

    try:
        lang, count = parse_next_args(arg)
    except ValueError as exc:
        print(exc)
        return False
    words, problem = next_words(lang, count, deck=tools.deck_words(lang))
    if problem:
        print(problem)
        return False
    if not words:
        print(f"No new frequent words found for {lang}.")
        return False
    print(f"Next {len(words)} word(s) for {lang}:")
    for i, word in enumerate(words, 1):
        print(f"  {i}. {word}")
    if not ui.confirm(f"Add these {len(words)} word(s) to the deck? [y/N] ", default=False):
        return False
    before = dict(tools.cards)
    try:
        print(tools.collect_words(words, lang))
    except KeyboardInterrupt:
        print(f"\n(stopped, {len(tools.cards) - len(before)} word(s) added so far)")
    return tools.cards != before
