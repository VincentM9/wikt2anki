"""The commands run as real processes, the way users run them, so that paths, imports and
the data folder are checked on every system CI uses (Linux, macOS and Windows)."""

import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"


def env(**extra):
    variables = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", **extra)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        variables.pop(name, None)
    return variables


class CommandTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)  # never the project folder

    def wikt2anki(self, *args, text=None, **extra_env):
        """python -m wikt2anki ARGS, from a folder outside the project."""
        result = subprocess.run([sys.executable, "-m", "wikt2anki", *args],
                                cwd=self.folder, env=env(PYTHONPATH=str(ROOT), **extra_env),
                                input=text, capture_output=True, encoding="utf-8", timeout=120)
        return result.returncode, result.stdout + result.stderr

    def test_only_file_commands_read_word_lists(self):
        from unittest.mock import patch
        from wikt2anki.chat import commands, tools

        path = self.folder / "words"
        path.write_text("\ufeff# comment\nhola\n  # another\nbuenos días\nhola\n", encoding="utf-8")
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.folder)
        for command, tool in [("/add", tools.lookup_words), ("/remove", tools.remove_words)]:
            with self.subTest(command=command), patch.object(tool, "call", return_value="") as call, \
                    patch("builtins.print"):
                commands.run_command(command + " es: words")
                self.assertEqual(call.call_args.args[0]["words"], ["words"])
                commands.run_command(command + "-file es: words")
                self.assertEqual(call.call_args.args[0]["words"], ["hola", "buenos días"])
                self.assertEqual(call.call_args.args[0]["lang"], "es")
                commands.run_command(command + "-file absent")
                self.assertEqual(call.call_count, 2)

    def test_every_command_and_old_name_starts(self):
        for command, usage in [("chat", "usage: run.py chat"), ("deck", "usage: run.py deck"),
                               ("dictionary", "usage: run.py dictionary"),
                               ("chat.py", "usage: run.py chat"),
                               ("make_deck.py", "usage: run.py deck"),
                               ("offline.py", "usage: run.py dictionary")]:
            with self.subTest(command=command):
                code, output = self.wikt2anki(command, "--help")
                self.assertEqual(code, 0, output)
                self.assertIn(usage, output)
        code, output = self.wikt2anki()
        self.assertEqual(code, 0)
        self.assertIn("chat         chat with an AI", output)
        code, output = self.wikt2anki("nope")
        self.assertEqual(code, 2)

    def test_commands_only_build_resume_and_export_without_a_provider(self):
        data = self.folder / "data"
        args = ("chat", "--commands-only", "--no-log")
        code, output = self.wikt2anki(*args, WIKT2ANKI_DATA=str(data), text=(
            "hello\n/continue\n/card es: Buenos días | Good morning\n"
            "/card es: Buenos días | Duplicate\n/card A < B | Yes | sometimes\nquit\n"))
        self.assertEqual(code, 0, output)
        self.assertIn("Commands only", output)
        self.assertIn("already exists", output)
        self.assertIn("--resume", output)
        code, output = self.wikt2anki(*args, "--resume", WIKT2ANKI_DATA=str(data),
                                      text="/preview es: Buenos días\n/save cards.tsv\nquit\n")
        self.assertEqual(code, 0, output)
        self.assertIn("Resumed 2 word(s)", output)
        self.assertIn("Good morning", output)
        tsv = (self.folder / "cards.tsv").read_text(encoding="utf-8")
        self.assertIn("A &lt; B", tsv)
        self.assertIn("Yes | sometimes", tsv)
        self.assertNotIn("Duplicate", tsv)
        self.assertFalse((data / "chat-logs").exists())

    def test_offline_deck_uses_the_data_folder(self):
        """Build a dictionary into WIKT2ANKI_DATA, look a word up and make a deck from it."""
        data = self.folder / "my data"  # a space in the path, as on many Windows machines
        dump = self.folder / "dump.jsonl.gz"
        with gzip.open(dump, "wt", encoding="utf-8") as f:
            f.write(json.dumps({"word": "pomme", "lang_code": "fr", "pos": "noun",
                                "senses": [{"glosses": ["apple"]}]}) + "\n")
        db = data / "wiktionary.db"
        code, output = self.wikt2anki("dictionary", "build", str(dump), "--lang", "fr",
                                      "--db", str(db))
        self.assertEqual(code, 0, output)
        self.assertTrue(db.exists())  # the data folder was created
        code, output = self.wikt2anki("dictionary", "lookup", "pomme", "--lang", "fr",
                                      "--db", str(db))
        self.assertIn("Noun: apple", output)
        # --offline with no path uses data/wiktionary.db, here moved with WIKT2ANKI_DATA.
        code, output = self.wikt2anki("deck", "pomme", "--lang", "fr", "--offline",
                                      "-o", "fruit.apkg", WIKT2ANKI_DATA=str(data))
        self.assertEqual(code, 0, output)
        self.assertIn("Wrote 1 cards to fruit.apkg", output)
        with zipfile.ZipFile(self.folder / "fruit.apkg") as package:
            self.assertIn("collection.anki2", package.namelist())
        code, output = self.wikt2anki("deck", "pomme", "--offline",
                                      WIKT2ANKI_DATA=str(self.folder / "empty"))
        self.assertNotEqual(code, 0)
        self.assertIn("python run.py dictionary download es", output)

    @unittest.skipUnless((VENV / ("Scripts" if os.name == "nt" else "bin")).is_dir(),
                         "needs the .venv that run.py creates")
    def test_run_py_from_another_folder(self):
        result = subprocess.run([sys.executable, str(ROOT / "run.py"), "deck", "--help"],
                                cwd=self.folder, env=env(), capture_output=True,
                                encoding="utf-8", timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("usage: run.py deck", result.stdout)


if __name__ == "__main__":
    unittest.main()
