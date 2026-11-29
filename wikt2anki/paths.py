"""Where wikt2anki keeps its files, relative to the project folder (not the current folder).

    .env                  API keys (see chat/auth.py)
    data/wiktionary.db    the offline dictionary (see dictionary/offline.py)

Set WIKT2ANKI_DATA to keep the data folder somewhere else.
"""

import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("WIKT2ANKI_DATA") or os.path.join(ROOT, "data")
DEFAULT_DB = os.path.join(DATA_DIR, "wiktionary.db")
ENV_FILE = os.path.join(ROOT, ".env")


def move_old_data():
    """Older versions kept wiktionary.db and kaikki downloads in the project folder itself.
    Move them into data/ so they keep working."""
    old_db = os.path.join(ROOT, "wiktionary.db")
    if not os.path.exists(old_db) or os.path.exists(DEFAULT_DB):
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    for name in os.listdir(ROOT):
        if name == "wiktionary.db" or (name.startswith("kaikki.org-dictionary-")
                                       and name.endswith((".jsonl", ".jsonl.gz"))):
            shutil.move(os.path.join(ROOT, name), os.path.join(DATA_DIR, name))
    print(f"Moved wiktionary.db (and any kaikki.org downloads) into {DATA_DIR}.",
          file=sys.stderr)
