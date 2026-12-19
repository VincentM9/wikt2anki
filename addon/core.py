"""Pure Python 3.9-compatible logic for the wikt2anki Anki add-on.

No `aqt` or `anki` imports here so unit tests can exercise validation, lookup,
note-GUID matching, and update-instead-of-duplicate behavior directly.
"""

from contextlib import closing
import os
from dataclasses import dataclass, field
import re
from urllib.parse import quote

from . import cards_compat, wiktionary

DEFAULT_DECK = "Wiktionary Vocabulary"
DEFAULT_MAX_DEFS = 3
MIN_MAX_DEFS = 1
MAX_MAX_DEFS = 10
DEFAULT_WIKI = "en"
_LANG_CODE_RE = re.compile(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]+)*")


@dataclass(frozen=True)
class AddonRequest:
    lang: str
    words: list
    deck: str
    max_defs: int = DEFAULT_MAX_DEFS
    include_examples: bool = True
    reverse: bool = False


@dataclass
class LookupOutcome:
    cards: list = field(default_factory=list)
    not_found: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    cancelled: bool = False


@dataclass
class ApplyResult:
    added: int = 0
    updated: int = 0


def resolve_language(value):
    """Turn a language code (e.g. 'es', 'zh-cn') or English name (e.g. 'Spanish') into a code."""
    text = (value or "").strip()
    if not text:
        raise ValueError("Enter a word language (code such as es or name such as Spanish).")
    key = text.lower()
    if key in cards_compat.LANGUAGE_NAMES:
        return key
    for code, name in cards_compat.LANGUAGE_NAMES.items():
        if name.lower() == key:
            return code
    if _LANG_CODE_RE.fullmatch(text):
        return key
    raise ValueError(
        "Unknown language '{0}'. Use a code such as es or a name such as Spanish.".format(text)
    )


def parse_words(text):
    """Parse multi-line word input, skipping blanks and `#` comments, preserving case."""
    seen = set()
    result = []
    for line in (text or "").splitlines():
        word = line.strip()
        if not word or word.startswith("#") or word in seen:
            continue
        seen.add(word)
        result.append(word)
    return result


def validate_options(lang, words_text, deck, max_defs=DEFAULT_MAX_DEFS,
                     include_examples=True, reverse=False):
    """Validate dialog inputs and return an AddonRequest."""
    lang_code = resolve_language(lang)
    words = parse_words(words_text)
    if not words:
        raise ValueError("Enter at least one word (one per line).")
    deck_name = (deck or "").strip()
    if not deck_name:
        raise ValueError("Enter or choose a deck name.")
    if isinstance(max_defs, bool) or not isinstance(max_defs, int):
        raise ValueError("Definitions per word must be a whole number.")
    if not MIN_MAX_DEFS <= max_defs <= MAX_MAX_DEFS:
        raise ValueError(
            "Definitions per word must be between {0} and {1}.".format(MIN_MAX_DEFS, MAX_MAX_DEFS)
        )
    return AddonRequest(
        lang=lang_code,
        words=words,
        deck=deck_name,
        max_defs=max_defs,
        include_examples=bool(include_examples),
        reverse=bool(reverse),
    )


def lookup_words(request, on_progress=None, cancel_event=None, wiki=DEFAULT_WIKI):
    """Fetch Wiktionary definitions for `request.words` using vendored `wiktionary.py`.

    Safe to call from a background thread; touches no Anki collection objects.
    """
    outcome = LookupOutcome()
    total = len(request.words)
    if total == 0:
        return outcome
    if cancel_event is not None and cancel_event.is_set():
        outcome.cancelled = True
        return outcome

    results = wiktionary.fetch_many(
        request.words,
        lambda word, session: wiktionary.fetch_definitions(
            word,
            lang=request.lang,
            wiki=wiki,
            max_defs=request.max_defs,
            examples=request.include_examples,
            session=session,
        ),
    )
    with closing(results):
        for index, (word, defs, error) in enumerate(results, 1):
            if cancel_event is not None and cancel_event.is_set():
                outcome.cancelled = True
                return outcome
            if on_progress is not None:
                on_progress(index, total, word)
            if error is not None:
                outcome.errors.append((word, str(error)))
            elif defs:
                source = "https://{0}.wiktionary.org/wiki/{1}".format(
                    wiki, quote(word.replace(" ", "_"))
                )
                outcome.cards.append(
                    (word, cards_compat.format_back(defs), source, request.lang)
                )
            else:
                outcome.not_found.append(word)
    return outcome


_HERE = os.path.dirname(os.path.abspath(__file__))


def _import_setup_note_type(col, reverse, setup_dir):
    """Create the note type by importing the bundled setup .apkg, so it gets the same id
    as the app's exports (see addon_build._setup_package), then drop the setup deck.
    Returns False when this Anki can't import packages this way."""
    path = os.path.join(setup_dir, cards_compat.SETUP_PACKAGES[bool(reverse)])
    if not os.path.isfile(path) or not hasattr(col, "import_anki_package"):
        return False
    try:
        from anki.collection import ImportAnkiPackageOptions, ImportAnkiPackageRequest
    except ImportError:
        return False
    col.import_anki_package(ImportAnkiPackageRequest(
        package_path=path,
        options=ImportAnkiPackageOptions(merge_notetypes=False, with_scheduling=False,
                                         with_deck_configs=False),
    ))
    deck_id = col.decks.id_for_name(cards_compat.SETUP_DECK)
    if deck_id:
        note_ids = col.find_notes('deck:"{0}"'.format(cards_compat.SETUP_DECK))
        if note_ids:
            col.remove_notes(note_ids)
        col.decks.remove([deck_id])
    return True


def ensure_note_type(col, reverse=False, setup_dir=_HERE):
    """Reuse an existing note type by name, or create it with wikt2anki's schema."""
    model_name = cards_compat.word_model_name(reverse)
    model = col.models.by_name(model_name)
    if model is None and setup_dir and _import_setup_note_type(col, reverse, setup_dir):
        model = col.models.by_name(model_name)
    if model is not None:
        existing_fields = {f["name"] for f in model.get("flds", ())}
        missing = [name for name in cards_compat.WORD_FIELDS if name not in existing_fields]
        if missing:
            raise ValueError(
                "Existing note type '{0}' is missing required field(s): {1}.".format(
                    model_name, ", ".join(missing)
                )
            )
        return model

    model = col.models.new(model_name)
    for field_name in cards_compat.WORD_FIELDS:
        col.models.add_field(model, col.models.new_field(field_name))
    for template in cards_compat.word_model_templates(reverse):
        card_tmpl = col.models.new_template(template["name"])
        card_tmpl["qfmt"] = template["qfmt"]
        card_tmpl["afmt"] = template["afmt"]
        col.models.add_template(model, card_tmpl)
    model["css"] = cards_compat.CARD_CSS
    col.models.add(model)
    return model


def _add_language_tag(note, lang):
    """Tag the note wikt2anki::<lang>, like the app's .apkg export, so the app's
    /known sync can tell which language the note is in."""
    tag = "wikt2anki::" + lang
    tags = list(getattr(note, "tags", None) or [])
    if tag not in tags:
        tags.append(tag)
        note.tags = tags


def apply_cards_to_collection(col, card_rows, deck_name, reverse=False, legacy_guid_lang="en"):
    """Add or update notes directly in an Anki collection using matching .apkg GUIDs.

    Must run on Anki's main thread.
    """
    rows = list(cards_compat._fronts(card_rows, legacy_guid_lang))
    if not rows:
        return ApplyResult()

    model = ensure_note_type(col, reverse=reverse)
    deck_id = col.decks.id(deck_name)
    result = ApplyResult()

    for word, back, source, lang, front in rows:
        guid = cards_compat.note_guid(deck_name, word, lang, legacy_guid_lang)
        source_html = cards_compat.format_source(source)
        field_values = (front, back, source_html)

        note_id = col.db.scalar("select id from notes where guid = ?", guid)
        if note_id is not None:
            note = col.get_note(note_id)
            for field_name, value in zip(cards_compat.WORD_FIELDS, field_values):
                note[field_name] = value
            _add_language_tag(note, lang)
            col.update_note(note)
            result.updated += 1
        else:
            note = col.new_note(model)
            note.guid = guid
            for field_name, value in zip(cards_compat.WORD_FIELDS, field_values):
                note[field_name] = value
            _add_language_tag(note, lang)
            col.add_note(note, deck_id)
            result.added += 1

    return result


def format_summary(deck, added, updated, not_found, errors=(), cancelled=False):
    """Build a human-readable summary message after lookups finish."""
    if cancelled:
        return "Cancelled. No cards were added or updated."
    lines = [
        "Deck: {0}".format(deck),
        "Added: {0}".format(added),
        "Updated: {0}".format(updated),
        "Not found: {0}".format(len(not_found)),
    ]
    if not_found:
        lines.append("  " + ", ".join(not_found))
    if errors:
        lines.append("Errors: {0}".format(len(errors)))
        for word, reason in errors:
            lines.append("  {0}: {1}".format(word, reason))
    return "\n".join(lines)
