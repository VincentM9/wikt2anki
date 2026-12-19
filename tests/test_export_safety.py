import csv
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import genanki

from wikt2anki import cards


class ExportSafety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "out.tsv"
        self.rows = [("chat", "cat", "source", "fr"), ("chat", "talk", "source", "en")]

    def test_tsv_replaces_link_without_touching_target(self):
        target = self.root / "private"
        target.write_text("original")
        self.out.symlink_to(target)
        cards.write_tsv(self.rows, self.out)
        self.assertEqual(target.read_text(), "original")
        self.assertFalse(self.out.is_symlink())

    def test_failed_tsv_preserves_existing_file(self):
        self.out.write_text("original")
        with self.assertRaises(UnicodeError):
            cards.write_tsv(self.rows + [("bad", "\ud800", "src")], self.out)
        self.assertEqual(self.out.read_text(), "original")
        self.assertEqual(list(self.root.iterdir()), [self.out])
    def notes(self, rows):
        path = self.root / "out.apkg"
        cards.write_apkg(rows, "Mixed", path)
        with zipfile.ZipFile(path) as archive:
            db = archive.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT guid, flds FROM notes").fetchall()

    def test_package_cleans_private_database_even_on_failure(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        with patch.object(tempfile, "tempdir", str(scratch)):
            self.notes(self.rows)
            with patch.object(genanki.Package, "write_to_db", side_effect=OSError):
                with self.assertRaises(OSError):
                    self.notes(self.rows)
            self.assertEqual(list(scratch.iterdir()), [])
    def test_delimiters_cannot_merge_notes(self):
        for lang in ("fr", "es", "de"):
            with self.subTest(lang=lang):
                rows = [("x__" + lang, "a", "src", "en"), ("x", "b", "src", lang)]
                ids = {guid for guid, _ in self.notes(rows)}
                self.assertEqual(len(ids), 2)
                self.assertIn(genanki.guid_for("Mixed", "x", lang), ids)

    def test_ambiguous_fronts_only_are_labelled(self):
        rows = self.rows + [("dog", "hound", "src", "en")]
        cards.write_tsv(iter(rows), self.out)
        with self.out.open() as stream:
            next(stream)
            next(stream)
            fronts = [row[0] for row in csv.reader(stream, delimiter="\t")]
        self.assertEqual(fronts, ["chat [fr]", "chat [en]", "dog"])
        self.assertCountEqual([fields.split("\x1f")[0] for _, fields in self.notes(iter(rows))], fronts)
