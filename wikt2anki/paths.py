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
    # Serialize first-time migrations, including the check before publishing.
    # A second connection reads the committed snapshot while the first holds the write lock.
    uri = old_db.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=60)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        if os.path.exists(DEFAULT_DB):
            return
        with tempfile.TemporaryDirectory(dir=DATA_DIR) as stage:
            snapshot = Path(stage, "wiktionary.db")
            with closing(sqlite3.connect(uri, uri=True)) as source, \
                    closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
            protected = Path(input_file).resolve() if input_file else None
            for dump in old_db.parent.glob("kaikki.org-dictionary-*.jsonl*"):
                dest = Path(DATA_DIR, dump.name)
                if dump.name.endswith((".jsonl", ".jsonl.gz")) and dump.resolve() != protected \
                        and not dest.exists():
                    shutil.move(str(dump), str(dest))
            os.replace(snapshot, DEFAULT_DB)
    print(f"Copied the legacy dictionary to {DEFAULT_DB}. The original is at {old_db}.",
          file=sys.stderr)
