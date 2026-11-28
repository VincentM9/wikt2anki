import csv
import gzip
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import genanki

import chat
import make_deck
import offline


def entry(lang, gloss):
    return {"word": "chat", "lang_code": lang, "pos": "noun", "senses": [{"glosses": [gloss]}]}


class DeckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "words.db")
        self.dump = str(self.root / "words.jsonl.gz")
        self.addCleanup(self.close_lookup)
        self.build([entry("en", "conversation"), entry("fr", "cat")])

    def close_lookup(self):
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def build(self, entries, langs=None):
        with gzip.open(self.dump, "wt", encoding="utf-8") as dump:
            for value in entries:
                dump.write(json.dumps(value, separators=(",", ":")) + "\n")
        return offline.build(self.dump, self.db, langs)

    def gloss(self, lang):
        return offline.fetch_definitions("Chat", lang, db_path=self.db)[0][1]

    def test_compact_filtered_rebuild_and_retry(self):
        updated = [entry("fr", "feline"), entry("en", "ignore")]
        for _ in range(2):
            kept, counts = self.build(updated, ["fr"])
            self.assertEqual(kept, 1)
            self.assertEqual(dict(counts), {"fr": 1, "en": 1})
            self.assertEqual(self.gloss("fr"), "feline")
            self.assertEqual(self.gloss("en"), "conversation")

    def test_missing_language_rolls_back_entire_rebuild(self):
        with self.assertRaisesRegex(ValueError, "fr"):
            self.build([entry("en", "changed")], ["en", "fr"])
        self.assertEqual(self.gloss("fr"), "cat")
        self.assertEqual(self.gloss("en"), "conversation")

    def test_bad_json_after_batch_insert_rolls_back(self):
        with gzip.open(self.dump, "wt") as dump:
            dump.write((json.dumps(entry("fr", "changed")) + "\n") * 10001)
            dump.write("{")
        with self.assertRaises(json.JSONDecodeError):
            offline.build(self.dump, self.db)
        self.assertEqual(self.gloss("fr"), "cat")
        self.assertEqual(self.gloss("en"), "conversation")

    def test_tsv_round_trip(self):
        path = self.root / "deck.tsv"
        back = '<ol><li>one\r\ntwo\t"quoted"</li></ol>'
        make_deck.write_tsv([("<x>", back, "source", "fr")], path)
        with path.open(newline="", encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "#separator:tab")
            self.assertEqual(f.readline().strip(), "#html:true")
            self.assertEqual(list(csv.reader(f, delimiter="\t")), [["&lt;x&gt;", back, "source"]])

    def test_multilingual_chat_export_and_removal(self):
        with patch.object(chat, "cards", {}), patch.object(chat, "offline_db", self.db), \
                patch.object(chat, "unsaved", False), patch.object(chat, "legacy_guid_lang", "fr"):
            for lang in ("fr", "en", "fr"):
                chat.lookup_words.call({"words": ["chat"], "lang": lang})
            self.assertEqual(chat.list_words.call({}), "2 word(s): chat (fr), chat (en)")
            self.assertIn("Specify a language", chat.remove_words.call({"words": ["chat"]}))
            previous = os.getcwd()
            self.addCleanup(os.chdir, previous)
            os.chdir(self.root)
            chat.save_deck.call({"deck_name": "Mixed", "filename": "mixed.apkg", "reverse": True})
            with zipfile.ZipFile("mixed.apkg") as package:
                package.extract("collection.anki2", self.root)
            db = sqlite3.connect(self.root / "collection.anki2")
            self.addCleanup(db.close)
            notes = dict(db.execute("SELECT guid, flds FROM notes"))
            self.assertEqual(len(notes), 2)
            self.assertIn("cat", notes[genanki.guid_for("Mixed", "chat")])
            self.assertIn("conversation", notes[genanki.guid_for("Mixed", "chat", "en")])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 4)
            self.assertFalse(chat.unsaved)
            chat.remove_words.call({"words": ["chat"], "lang": "fr"})
            self.assertEqual(chat.list_words.call({}), "1 word(s): chat (en)")
            chat.remove_words.call({"words": ["chat"]})
            self.assertTrue(chat.unsaved)
            self.assertEqual(chat.list_words.call({}), "The deck is empty.")
