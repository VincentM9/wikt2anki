import csv
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import genanki

from wikt2anki.chat import commands, tools
from wikt2anki.dictionary import wiktionary


def _fast_fetch_many(*args, **kwargs):
    lock = threading.Lock()
    now = 0.0

    def clock():
        with lock:
            return now

    def sleep(seconds):
        nonlocal now
        with lock:
            now += seconds

    return wiktionary.fetch_many(*args, _clock=clock, _sleep=sleep, **kwargs)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        for name, value in [("cards", {}), ("unsaved", False), ("offline_db", None),
                            ("last_lang", "en"), ("legacy_guid_lang", "en")]:
            patcher = patch.object(tools, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.output = io.StringIO()
        capture = redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def test_choose_export_and_restore(self):
        definitions = [("Noun", "bank", ["A bank example."]),
                       ("Noun", "bench", ["A bench example."])]
        with patch.object(tools, "fetch_definitions", return_value=definitions) as fetch, \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many):
            commands.run_command("/add es: banco")
            commands.run_command("/preview")
            self.assertIn("Front: banco (es)\nBack:\n  1. (Noun) bank", self.output.getvalue())
            self.assertTrue(commands.run_command("/keep es: banco 2"))
            self.output.truncate(0)
            self.output.seek(0)
            self.assertFalse(commands.run_command("/preview banco"))
            back, excluded = self.output.getvalue().split("Excluded meanings:")
            self.assertIn("2. (Noun) bench", back)
            self.assertIn("A bench example.", back)
            self.assertNotIn("bank", back)
            self.assertIn("1. (Noun) bank", excluded)
            commands.run_command("/add es: banco")
            fetch.assert_called_once()

        with tempfile.TemporaryDirectory() as directory:
            old_cwd = os.getcwd()
            try:
                os.chdir(directory)
                commands.run_command("/save chosen.tsv")
                with open("chosen.tsv", encoding="utf-8", newline="") as f:
                    next(f)
                    next(f)
                    word, html, source = next(csv.reader(f, delimiter="\t"))
                self.assertEqual(word, "banco")
                self.assertIn("A bench example.", html)
                self.assertNotIn("bank", html)
                commands.run_command("/save --reverse chosen.apkg")
                with ZipFile("chosen.apkg") as archive:
                    archive.extract("collection.anki2")
                with closing(sqlite3.connect("collection.anki2")) as database:
                    guid, fields = database.execute("SELECT guid, flds FROM notes").fetchone()
                    model, = json.loads(database.execute("SELECT models FROM col").fetchone()[0]).values()
                    self.assertIn("reverse-question", model["tmpls"][1]["qfmt"])
                    self.assertIn(".reverse-question .example { display: none; }", model["css"])
                    self.assertIn("{{Definition}}", model["tmpls"][1]["afmt"])
                    self.assertIn("class='example'", html)
                    self.assertEqual(database.execute("SELECT count(*) FROM cards").fetchone()[0], 2)
                self.assertEqual(guid, genanki.guid_for("Wiktionary Vocabulary", "banco", "es"))
                self.assertEqual(fields.split("\x1f"), [word, html, source])
                self.output.truncate(0)
                self.output.seek(0)
                commands.run_command("/preview --reverse es: banco")
                question, answer = self.output.getvalue().split("Back:")
                self.assertIn("bench", question)
                self.assertNotIn("A bench example.", question)
                self.assertIn("A bench example.", answer)
                self.assertFalse(tools.unsaved)
                self.assertTrue(commands.run_command("/keep banco all"))
                self.assertTrue(tools.unsaved)
                commands.run_command("/save all.tsv")
                self.assertIn("A bank example.", Path("all.tsv").read_text(encoding="utf-8"))
            finally:
                os.chdir(old_cwd)

    def test_invalid_selections_and_ambiguous_words(self):
        commands.run_command("/preview")
        self.assertIn("empty", self.output.getvalue())
        entry = tools.CardEntry([("Noun", str(i), []) for i in range(3)], "src")
        tools.cards.update({("a phrase", "en"): entry, ("a phrase", "fr"): entry})
        for command in ("/preview a phrase", "/keep a phrase 1", "/keep en: a phrase 1,4",
                        "/keep en: a phrase 0", "/keep missing 2", "/keep"):
            self.assertFalse(commands.run_command(command))
        self.assertFalse(tools.unsaved)
        self.assertIn("Specify a language", self.output.getvalue())
        self.assertTrue(commands.run_command("/keep fr: a phrase 3, 1"))
        self.assertEqual(tools.cards["a phrase", "fr"].selected, (1, 3))
        self.assertEqual(tools.cards["a phrase", "en"], entry)
