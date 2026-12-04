"""Language-specific known vocabulary shared by local chat sessions."""

import re
import sqlite3
import unicodedata
from contextlib import closing
from pathlib import Path

from ..paths import DATA_DIR

WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", re.UNICODE)


def normalized(word):
    return unicodedata.normalize("NFC", word.strip().casefold())


def extract_words(text):
    """Return unique lowercase words from `text`, preserving first-seen order."""
    return list(dict.fromkeys(WORD.findall(unicodedata.normalize("NFC", text).casefold())))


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
