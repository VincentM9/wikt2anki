"""Language-specific known vocabulary shared by local chat sessions."""

import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from ..paths import DATA_DIR

def _script(char):
    # Approximate boundaries in unspaced Japanese without a morphological dictionary.
    if "ぁ" <= char <= "ゖ":
        return "hiragana"
    if "ァ" <= char <= "ヺ" or char == "ー":
        return "katakana"
    if "㐀" <= char <= "鿿" or char == "々":
        return "han"
    return "other"


def tokens(text):
    word = []
    script = None
    for i, char in enumerate(text):
        if char.isalpha():
            current = _script(char)
            if word and current != script:
                yield "".join(word)
                word.clear()
            script = current
            word.append(char)
        elif word and unicodedata.category(char).startswith("M"):
            word.append(char)
        elif word and char in "'’-" and i + 1 < len(text) and text[i + 1].isalpha():
            word.append(char)
        elif word:
            yield "".join(word)
            word.clear()
    if word:
        yield "".join(word)


def normalized(word):
    return unicodedata.normalize("NFC", word.strip().casefold())


def extract_words(text):
    """Deduplicate by normalized form, retaining the first original spelling."""
    unique = {}
    for word in tokens(text):
        unique.setdefault(normalized(word), word)
    return list(unique.values())


def vocabulary(lang, words=(), *, remove=False):
    path = Path(DATA_DIR, "known.sqlite3")
    if not words and not path.exists():
        return {}
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS known "
                   "(lang TEXT, normalized TEXT, word TEXT, PRIMARY KEY(lang, normalized))")
        if remove:
            db.executemany("DELETE FROM known WHERE lang=? AND normalized=?",
                           [(lang, normalized(word)) for word in words])
        elif words:
            db.executemany("INSERT OR IGNORE INTO known VALUES (?, ?, ?)",
                           [(lang, normalized(word), word) for word in words])
        return dict(db.execute("SELECT normalized, word FROM known WHERE lang=? ORDER BY normalized",
                               (lang,)))


def known_words(lang):
    """Return the set of normalized known words for `lang`."""
    return set(vocabulary(lang))
