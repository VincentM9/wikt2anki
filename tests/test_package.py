"""The package's entry point (python -m wikt2anki) and moving data from older versions."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wikt2anki import __main__ as entry
from wikt2anki import paths


class EntryPointTests(unittest.TestCase):

    def test_commands_and_old_script_names(self):
        for argv, module in [(["chat", "--no-menu"], "wikt2anki.chat.app"),
                             (["make_deck.py", "hola"], "wikt2anki.deck"),
                             (["dictionary", "languages"], "wikt2anki.dictionary.cli")]:
            with self.subTest(argv=argv), patch("sys.argv", ["x", *argv]), \
                    patch.object(paths, "move_old_data") as move, \
                    patch.object(entry.importlib, "import_module") as load:
                self.assertEqual(entry.main(argv), 0)
                load.assert_called_once_with(module)
                load.return_value.main.assert_called_once()
                move.assert_called_once()
                self.assertEqual(sys.argv, [f"run.py {argv[0].replace('make_deck.py', 'deck')}",
                                            *argv[1:]])

    def test_help_and_unknown_commands(self):
        with patch("sys.stderr"):
            self.assertEqual(entry.main([]), 0)
            self.assertEqual(entry.main(["--help"]), 0)
            self.assertEqual(entry.main(["nope"]), 2)


class MoveOldDataTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name, value in [("ROOT", str(self.root)), ("DATA_DIR", str(self.root / "data")),
                            ("DEFAULT_DB", str(self.root / "data" / "wiktionary.db"))]:
            patcher = patch.object(paths, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_database_and_downloads_move_into_data(self):
        for name in ("wiktionary.db", "kaikki.org-dictionary-French.jsonl.gz", "notes.txt"):
            (self.root / name).write_text(name)
        with patch("sys.stderr"):
            paths.move_old_data()
        self.assertEqual(sorted(os.listdir(self.root / "data")),
                         ["kaikki.org-dictionary-French.jsonl.gz", "wiktionary.db"])
        self.assertTrue((self.root / "notes.txt").exists())

    def test_nothing_happens_without_an_old_database_or_with_a_new_one(self):
        paths.move_old_data()
        self.assertFalse((self.root / "data").exists())
        (self.root / "data").mkdir()
        (self.root / "data" / "wiktionary.db").write_text("new")
        (self.root / "wiktionary.db").write_text("old")
        paths.move_old_data()
        self.assertEqual((self.root / "data" / "wiktionary.db").read_text(), "new")


if __name__ == "__main__":
    unittest.main()
