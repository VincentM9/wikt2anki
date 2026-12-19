"""Where wikt2anki keeps its files, relative to the project folder (not the current folder).

    .env                  API keys (see chat/auth.py)
    data/wiktionary.db    the offline dictionary (see dictionary/offline.py)

Set WIKT2ANKI_DATA to keep the data folder somewhere else.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("WIKT2ANKI_DATA") or os.path.join(ROOT, "data")
DEFAULT_DB = os.path.join(DATA_DIR, "wiktionary.db")
ENV_FILE = os.path.join(ROOT, ".env")


def _publish_file(source, dest):
    """Publish source at dest without overwriting it. Return False if dest exists."""
    try:
        os.link(source, dest)
        return True
    except FileExistsError:
        return False
    except OSError:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        with open(source, "rb") as src:
            try:
                fd = os.open(dest, flags, 0o666)
            except FileExistsError:
                return False
            try:
                with os.fdopen(fd, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            except BaseException:
                try:
                    os.unlink(dest)
                except OSError:
                    pass
                raise
        return True


def prepare_default_db(db_path, input_file=None):
    """Seed the default database from a legacy installation on first use."""
    if not db_path or Path(db_path).resolve() != Path(DEFAULT_DB).resolve():
        return
    old_db = Path(ROOT, "wiktionary.db")
    if os.path.exists(DEFAULT_DB) or not old_db.is_file():
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    # SQLite's backup API reads a committed snapshot, including WAL entries.
    # Publish complete files without replacing a concurrent build or migration.
    uri = old_db.resolve().as_uri() + "?mode=rw"
    with tempfile.TemporaryDirectory(dir=DATA_DIR) as stage:
        snapshot = Path(stage, "wiktionary.db")
        with closing(sqlite3.connect(uri, uri=True, timeout=60)) as source, \
                closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
        if not _publish_file(snapshot, DEFAULT_DB):
            return
        protected = Path(input_file).resolve() if input_file else None
        for dump in old_db.parent.glob("kaikki.org-dictionary-*.jsonl*"):
            dest = Path(DATA_DIR, dump.name)
            if (not dump.name.endswith((".jsonl", ".jsonl.gz")) or dump.is_symlink()
                    or not dump.is_file() or dump.resolve() == protected or dest.exists()):
                continue
            staged = Path(stage, dump.name)
            try:
                shutil.copy2(dump, staged)
                _publish_file(staged, dest)
            except OSError as error:
                print(f"Couldn't copy {dump}: {error}", file=sys.stderr)
    print(f"Copied the legacy dictionary to {DEFAULT_DB}. The original is at {old_db}.",
          file=sys.stderr)
