"""The offline dictionary: Wiktionary entries from kaikki.org (wiktextract) in SQLite.

downloads.py fetches a language's file from kaikki.org and calls build(); lookups then
work without internet. See cli.py for the `dictionary` command.
"""

import gzip
import io
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing

from ..paths import DEFAULT_DB
from . import editions

MAX_EXAMPLES = 2
MAX_LEMMAS = 2

# wiktextract's part-of-speech codes, spelled the way Wiktionary's own headings are.
POS_NAMES = {
    "adj": "Adjective", "adv": "Adverb", "prep": "Preposition", "postp": "Postposition",
    "pron": "Pronoun", "conj": "Conjunction", "intj": "Interjection", "num": "Numeral",
    "det": "Determiner", "name": "Proper noun", "abbrev": "Abbreviation",
    "prep_phrase": "Prepositional phrase", "adj_noun": "Adjective",
}


def pos_name(pos):
    return POS_NAMES.get(pos, pos.replace("_", " ").capitalize())


def compact_senses(senses):
    """Reduce wiktextract senses to [[gloss, [examples]], ...] (plus [lemmas] for form_of senses)."""
    out = []
    for s in senses:
        glosses = s.get("glosses")
        if not glosses or "no-gloss" in s.get("tags", []):
            continue
        # Sub-senses repeat their parent's gloss first; the last one is this sense's own text.
        gloss = glosses[-1]
        # Prefer short made-up examples over long literary quotations.
        exs = sorted(s.get("examples", []), key=lambda e: e.get("type") == "quotation")
        texts = []
        for e in exs:
            text = (e.get("text") or "").strip()
            if not text or len(text) > 300:
                continue
            translation = (e.get("translation") or e.get("english") or "").strip()
            texts.append(f"{text} — {translation}" if translation else text)
            if len(texts) == MAX_EXAMPLES:
                break
        form_of = []
        for item in s.get("form_of") or ():
            if isinstance(item, dict):
                lemma = item.get("word")
                if isinstance(lemma, str):
                    lemma = lemma.strip()
                    if lemma and lemma not in form_of:
                        form_of.append(lemma)
        out.append([gloss, texts, form_of] if form_of else [gloss, texts])
    return out


def valid_code(code):
    return isinstance(code, str) and bool(re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]+)*", code))


def has_column(db, table, column):
    return any(row[1] == column for row in db.execute(f"PRAGMA table_info({table})"))


def ensure_entries_schema(db):
    """Create or migrate the `entries` table to include `def_lang` (defaulting old rows to 'en')."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
        db.execute("CREATE TABLE entries "
                   "(word TEXT, word_lower TEXT, lang_code TEXT, "
                   "def_lang TEXT NOT NULL DEFAULT 'en', pos TEXT, senses TEXT)")
    elif not has_column(db, "entries", "def_lang"):
        db.execute("ALTER TABLE entries ADD COLUMN def_lang TEXT NOT NULL DEFAULT 'en'")


def ensure_dumps_schema(db):
    """Create or migrate the `dumps` table to key rows by (lang_code, def_lang)."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dumps'").fetchone():
        db.execute("CREATE TABLE dumps (lang_code TEXT, def_lang TEXT NOT NULL DEFAULT 'en', "
                   "name TEXT, url TEXT, remote_modified TEXT, size INTEGER, "
                   "installed_at TEXT, entries INTEGER, PRIMARY KEY (lang_code, def_lang))")
    elif not has_column(db, "dumps", "def_lang"):
        db.execute("CREATE TABLE dumps_new (lang_code TEXT, def_lang TEXT NOT NULL DEFAULT 'en', "
                   "name TEXT, url TEXT, remote_modified TEXT, size INTEGER, "
                   "installed_at TEXT, entries INTEGER, PRIMARY KEY (lang_code, def_lang))")
        db.execute("INSERT OR REPLACE INTO dumps_new "
                   "(lang_code, def_lang, name, url, remote_modified, size, installed_at, entries) "
                   "SELECT lang_code, 'en', name, url, remote_modified, size, installed_at, entries "
                   "FROM dumps")
        db.execute("DROP TABLE dumps")
        db.execute("ALTER TABLE dumps_new RENAME TO dumps")


_languages = {}  # (db_path, def_lang) -> (connection, data version, local changes, codes)


def build(dump_path, db_path=DEFAULT_DB, langs=None, progress=None, *, on_built=None,
          def_lang="en"):
    """Read a wiktextract .jsonl(.gz) file and store the entries for `langs` (all if None).

    `progress(fraction_read, entries_kept)` is called regularly if given; otherwise
    progress is printed.
    """
    def_lang = editions.normalize_def_lang(def_lang)
    if not valid_code(def_lang):
        raise ValueError(f"Invalid definition language code: {def_lang!r}")
    if langs is not None:
        langs = tuple(langs)
        if not langs or not all(map(valid_code, langs)):
            raise ValueError("Invalid language code selection")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        result = _build(db, os.fspath(dump_path), langs, progress, def_lang=def_lang)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dumps'").fetchone():
            ensure_dumps_schema(db)
            if langs:
                db.executemany("DELETE FROM dumps WHERE lang_code = ? AND def_lang = ?",
                               [(code, def_lang) for code in langs])
            else:
                db.execute("DELETE FROM dumps WHERE def_lang = ?", (def_lang,))
        if on_built:
            on_built(db, result[0])
        return result


def _build(db, dump_path, langs, progress=None, *, def_lang="en"):
    ensure_entries_schema(db)
    if langs:
        db.executemany("DELETE FROM entries WHERE lang_code = ? AND def_lang = ?",
                       [(l, def_lang) for l in langs])
    else:
        db.execute("DELETE FROM entries WHERE def_lang = ?", (def_lang,))
    # Indexes are much faster to create once at the end than to update on every insert.
    db.execute("DROP INDEX IF EXISTS by_word")
    db.execute("DROP INDEX IF EXISTS by_word_lower")
    raw = open(dump_path, "rb")
    f = gzip.open(raw, "rt", encoding="utf-8") if dump_path.endswith(".gz") else \
        io.TextIOWrapper(raw, encoding="utf-8")
    total = os.path.getsize(dump_path)
    start = last = time.time()
    lines = kept = skipped_lang = 0
    rows = []
    included = set()
    with raw, f:
        for line in f:
            lines += 1
            if progress and lines % 2000 == 0:
                progress(raw.tell() / total, kept)
            elif not progress and time.time() - last > 5:
                last = time.time()
                print(f"\r  {raw.tell() / total:6.1%} read, {kept:,} entries kept, "
                      f"{last - start:.0f}s", end="", flush=True)
            d = json.loads(line)
            if not isinstance(d, dict):
                raise ValueError(f"Invalid entry on line {lines}")
            if "word" not in d or "senses" not in d:
                continue  # redirects and other non-entry pages
            if not valid_code(d.get("lang_code")):
                if langs is None:
                    skipped_lang += 1
                continue
            if langs and d["lang_code"] not in langs:
                continue
            try:
                senses = compact_senses(d["senses"])
                if not isinstance(d["word"], str) or not isinstance(d.get("pos", ""), str):
                    raise ValueError(f"Invalid word or part of speech on line {lines}")
            except (AttributeError, TypeError, KeyError) as exc:
                raise ValueError(f"Invalid senses on line {lines}") from exc
            if not senses:
                continue
            word = d["word"]
            label = editions.edition_pos_name(d, pos_name)
            rows.append((word, word.lower(), d.get("lang_code"), def_lang, label,
                         json.dumps(senses, ensure_ascii=False)))
            kept += 1
            included.add(d.get("lang_code"))
            if len(rows) >= 10000:
                db.executemany(
                    "INSERT INTO entries (word, word_lower, lang_code, def_lang, pos, senses) "
                    "VALUES (?, ?, ?, ?, ?, ?)", rows)
                rows.clear()
    if not kept or (langs and set(langs) - included):
        missing = ", ".join(sorted(set(langs or ()) - included)) or "any language"
        raise ValueError(f"No usable entries for {missing}; database not updated.")
    db.executemany(
        "INSERT INTO entries (word, word_lower, lang_code, def_lang, pos, senses) "
        "VALUES (?, ?, ?, ?, ?, ?)", rows)
    if progress:
        progress(1.0, kept)
    else:
        print(f"\r  100.0% read, {kept:,} entries kept, {time.time() - start:.0f}s. "
              "Indexing...", flush=True)
    db.execute("CREATE INDEX by_word ON entries (lang_code, def_lang, word)")
    db.execute("CREATE INDEX by_word_lower ON entries (lang_code, def_lang, word_lower)")
    if skipped_lang:
        noun = "entry" if skipped_lang == 1 else "entries"
        print(f"Skipped {skipped_lang:,} {noun} with an invalid language code.",
              file=sys.stderr)
    counts = db.execute("SELECT lang_code, COUNT(*) FROM entries WHERE def_lang = ? "
                        "GROUP BY lang_code ORDER BY COUNT(*) DESC LIMIT 10", (def_lang,)).fetchall()
    return kept, counts


_connections = {}


class _Connection(sqlite3.Connection):
    identity: tuple[int, int] | None = None


def connect(db_path=DEFAULT_DB):
    try:
        stat = os.stat(db_path)
    except FileNotFoundError:
        raise FileNotFoundError(
            f"{db_path} not found. Download a language first: python run.py dictionary download es") from None
    identity = stat.st_dev, stat.st_ino
    db = _connections.get(db_path)
    if db is None or db.identity != identity:
        # A replaced file needs a new connection; don't close one another thread may still use.
        db = sqlite3.connect(db_path, check_same_thread=False, factory=_Connection)
        db.identity = identity
        _connections[db_path] = db
        for key in [k for k in _languages if k == db_path or (isinstance(k, tuple) and k[0] == db_path)]:
            _languages.pop(key, None)
    return db


LANGUAGE_NAMES = {
    "ar": "Arabic", "de": "German", "el": "Greek", "en": "English", "es": "Spanish",
    "fi": "Finnish", "fr": "French", "he": "Hebrew", "hi": "Hindi", "it": "Italian",
    "ja": "Japanese", "ko": "Korean", "la": "Latin", "nl": "Dutch", "pl": "Polish",
    "pt": "Portuguese", "ru": "Russian", "sv": "Swedish", "tr": "Turkish", "uk": "Ukrainian",
    "vi": "Vietnamese", "zh": "Chinese",
}


def language_name(code):
    return LANGUAGE_NAMES.get(code, code)


def languages(db_path=DEFAULT_DB, def_lang=None):
    """Language codes in the database, e.g. ["en", "fr"]. Cached per database and edition."""
    db = connect(db_path)
    def_key = editions.normalize_def_lang(def_lang) if def_lang is not None else None
    cache_key = (db_path, def_key)
    version = db.execute("PRAGMA data_version").fetchone()[0]
    key = (db, version, db.total_changes)
    cached = _languages.get(cache_key)
    if not cached or cached[:3] != key or db.in_transaction:
        has_def = has_column(db, "entries", "def_lang")
        if def_key is None:
            rows = db.execute("SELECT DISTINCT lang_code FROM entries").fetchall()
        elif has_def:
            rows = db.execute("SELECT DISTINCT lang_code FROM entries WHERE def_lang = ?",
                              (def_key,)).fetchall()
        elif def_key == "en":
            rows = db.execute("SELECT DISTINCT lang_code FROM entries").fetchall()
        else:
            rows = []
        codes = sorted(code for (code,) in rows if valid_code(code))
        if not db.in_transaction:
            _languages[cache_key] = (*key, codes)
        return codes.copy()
    return cached[3].copy()


def language_pairs(db_path=DEFAULT_DB):
    """Sorted (word_lang, def_lang) pairs present in the database."""
    db = connect(db_path)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entries'").fetchone():
        return []
    if has_column(db, "entries", "def_lang"):
        rows = db.execute("SELECT DISTINCT lang_code, def_lang FROM entries").fetchall()
    else:
        rows = [(c, "en") for (c,) in db.execute("SELECT DISTINCT lang_code FROM entries").fetchall()]
    return sorted((code, dl) for code, dl in rows if valid_code(code) and valid_code(dl))


def fetch_definitions(word, lang="en", max_defs=3, examples=True, db_path=DEFAULT_DB,
                      follow_forms=True, def_lang="en"):
    """Offline twin of wiktionary.fetch_definitions: [(part_of_speech, definition, [examples])]."""
    if max_defs <= 0:
        return []
    def_lang = editions.normalize_def_lang(def_lang)
    db = connect(db_path)
    has_def = has_column(db, "entries", "def_lang")
    if not has_def and def_lang != "en":
        return []
    if has_def:
        rows = db.execute(
            "SELECT pos, senses FROM entries WHERE lang_code = ? AND def_lang = ? AND word = ? "
            "ORDER BY rowid", (lang, def_lang, word)).fetchall()
        if not rows:  # fall back to a different capitalisation, e.g. "haus" -> "Haus"
            rows = db.execute(
                "SELECT pos, senses FROM entries WHERE lang_code = ? AND def_lang = ? "
                "AND word_lower = ? ORDER BY rowid", (lang, def_lang, word.lower())).fetchall()
    else:
        rows = db.execute("SELECT pos, senses FROM entries WHERE lang_code = ? AND word = ? "
                          "ORDER BY rowid", (lang, word)).fetchall()
        if not rows:
            rows = db.execute("SELECT pos, senses FROM entries WHERE lang_code = ? AND word_lower = ? "
                              "ORDER BY rowid", (lang, word.lower())).fetchall()
    results, seen = [], set()
    lemmas = []
    seen_lemmas = {word.casefold()}
    all_form_of = True
    for pos, senses in rows:
        for sense in json.loads(senses):
            gloss, exs = sense[0], sense[1]
            form_of = sense[2] if len(sense) > 2 else ()
            if (pos, gloss) in seen:
                continue  # e.g. transitive and intransitive senses that share one gloss
            seen.add((pos, gloss))
            results.append((pos, gloss, exs if examples else []))
            if form_of:
                for lemma in form_of:
                    key = lemma.casefold()
                    if key not in seen_lemmas:
                        seen_lemmas.add(key)
                        lemmas.append(lemma)
            else:
                all_form_of = False
            if len(results) >= max_defs:
                break
        if len(results) >= max_defs:
            break
    if follow_forms and results and all_form_of and lemmas:
        for lemma in lemmas[:MAX_LEMMAS]:
            for pos, gloss, exs in fetch_definitions(
                lemma, lang, max_defs, examples, db_path, follow_forms=False, def_lang=def_lang
            ):
                label = f"{pos} — {lemma}" if pos else lemma
                results.append((label, gloss, exs))
    return results
