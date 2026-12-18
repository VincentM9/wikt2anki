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
        try:
            os.link(snapshot, DEFAULT_DB)
        except FileExistsError:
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
                os.link(staged, dest)
            except FileExistsError:
                continue
            except OSError as error:
                print(f"Couldn't copy {dump}: {error}", file=sys.stderr)
    print(f"Copied the legacy dictionary to {DEFAULT_DB}. The original is at {old_db}.",
          file=sys.stderr)
