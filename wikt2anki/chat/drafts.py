"""Local, transactional chat drafts. Only deck data is stored."""

import json
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from ..cards import CardEntry, Cloze, Pronunciation, SubtitleCue


class Draft:
    def __init__(self, folder):
        self.path = Path(folder, "drafts.sqlite3")
        self.id = uuid.uuid4().hex
        self.revision = 0
        self.needs_snapshot = False

    def latest(self, draft_id=None):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='drafts'").fetchone():
                return None
            if draft_id:
                return db.execute("SELECT id FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return db.execute("SELECT id FROM drafts ORDER BY updated DESC LIMIT 1").fetchone()

    def restore(self, draft_id):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN")
            revision, version, lang, guid_lang, dirty = db.execute(
                "SELECT revision, version, lang, guid_lang, dirty FROM drafts WHERE id=?",
                (draft_id,)).fetchone()
            if version != 1:
                raise ValueError(f"unsupported draft version {version}")
            if (type(revision) is not int or not 1 <= revision < 2**63 - 1
                    or dirty not in (0, 1) or not all(isinstance(v, str) and v.strip()
                                                    for v in (draft_id, lang, guid_lang))):
                raise ValueError("invalid draft metadata")
            cards = {}
            for word, code, payload in db.execute(
                    "SELECT word, lang, payload FROM cards WHERE draft=? ORDER BY rowid", (draft_id,)):
                if not all(isinstance(v, str) and v.strip() for v in (word, code)):
                    raise ValueError("invalid card key in draft")
                data = json.loads(payload)
                defs = data["definitions"]
                if not isinstance(defs, list) or not defs or not all(
                        isinstance(s, list) and len(s) == 3 and isinstance(s[0], str)
                        and isinstance(s[1], str) and isinstance(s[2], list)
                        and all(isinstance(e, str) for e in s[2]) for s in defs):
                    raise ValueError("invalid definitions in draft")
                selected = data["selected"]
                if not isinstance(selected, list) or not all(
                        type(i) is int and 1 <= i <= len(defs) for i in selected):
                    raise ValueError("invalid meaning selection in draft")
                if not isinstance(data["source"], str):
                    raise ValueError("invalid source in draft")
                context = SubtitleCue(**data["context"]) if data.get("context") else None
                if context and not all(isinstance(v, str) for v in vars(context).values()):
                    raise ValueError("invalid subtitle context in draft")
                clozes = tuple(Cloze(**c) for c in data.get("clozes", []))
                sound = Pronunciation(**data["pronunciation"]) if data.get("pronunciation") else None
                cards[word, code] = CardEntry([tuple(s) for s in defs], data["source"],
                                             tuple(selected), context, clozes, sound)
        self.id, self.revision = draft_id, revision
        return cards, lang, guid_lang, bool(dirty)

    def save(self, cards, changed, lang, guid_lang, dirty):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS drafts "
                       "(id TEXT PRIMARY KEY, revision INTEGER, version INTEGER, updated INTEGER, "
                       "lang TEXT, guid_lang TEXT, dirty INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS cards "
                       "(draft TEXT, word TEXT, lang TEXT, payload TEXT, PRIMARY KEY(draft, word, lang))")
            current = db.execute("SELECT revision FROM drafts WHERE id=?", (self.id,)).fetchone()
            draft_id, revision = self.id, self.revision + 1
            if current and current[0] != self.revision:
                # Another session resumed the same draft. Save this session independently.
                draft_id, revision = uuid.uuid4().hex, 1
            db.execute("INSERT OR REPLACE INTO drafts VALUES (?, ?, 1, ?, ?, ?, ?)",
                       (draft_id, revision, time.time_ns(), lang, guid_lang, dirty))
            if self.needs_snapshot or not current or draft_id != self.id:
                db.execute("DELETE FROM cards WHERE draft=?", (draft_id,))
                changed = cards.keys()
            for word, code in changed:
                entry = cards.get((word, code))
                if entry is None:
                    db.execute("DELETE FROM cards WHERE draft=? AND word=? AND lang=?",
                               (draft_id, word, code))
                else:
                    db.execute("INSERT INTO cards VALUES (?, ?, ?, ?) ON CONFLICT(draft, word, lang) "
                               "DO UPDATE SET payload=excluded.payload",
                               (draft_id, word, code, json.dumps(asdict(entry), ensure_ascii=False)))
        self.id, self.revision, self.needs_snapshot = draft_id, revision, False
