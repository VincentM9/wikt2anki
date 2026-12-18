"""The `dictionary` command: build, lookup, and the download commands."""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wikt2anki import app_update
from wikt2anki.dictionary import cli, downloads, offline


class OfflineCommandLineTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "words.db")
        self.dump = str(self.root / "dump.jsonl.gz")
        with gzip.open(self.dump, "wt", encoding="utf-8") as f:
            f.write(json.dumps({"word": "pomme", "lang_code": "fr", "pos": "noun", "senses": [
                {"glosses": ["apple"], "examples": [{"text": "une pomme", "english": "an apple"}]},
                {"glosses": ["apple"]},  # duplicate gloss: kept once
                {"tags": ["form-of"], "glosses": ["plural of pomme"]}]}) + "\n")
            f.write(json.dumps({"title": "redirect page"}) + "\n")
        self.addCleanup(self.close)

    def close(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn:
            conn.close()

    def main(self, *argv):
        with patch("sys.argv", ["run.py dictionary", *argv]), \
                patch("builtins.print") as printed:
            cli.main()
        return "\n".join(" ".join(map(str, c.args)) for c in printed.call_args_list)

    def test_build_and_lookup(self):
        output = self.main("build", self.dump, "--lang", "fr", "--db", self.db)
        self.assertIn("Saved 1 entries", output)
        output = self.main("lookup", "pomme", "--lang", "fr", "--db", self.db)
        self.assertIn("apple", output)
        self.assertEqual(offline.languages(self.db), ["fr"])

    def test_lookup_errors(self):
        with self.assertRaisesRegex(SystemExit, "not found"):
            self.main("lookup", "pomme", "--db", str(self.root / "missing.db"))
        self.main("build", self.dump, "--lang", "fr", "--db", self.db)
        with self.assertRaisesRegex(SystemExit, "No 'fr' entry for 'poire'"):
            self.main("lookup", "poire", "--lang", "fr", "--db", self.db)

    def test_build_with_missing_language_fails(self):
        with patch("sys.stderr"), self.assertRaisesRegex(SystemExit, "No usable entries"):
            self.main("build", self.dump, "--lang", "de", "--db", self.db)

    def test_data_subcommands_call_downloads(self):
        with patch.object(downloads, "show_languages") as show, \
                patch.object(downloads, "download_languages") as download, \
                patch.object(downloads, "update_languages") as update, \
                patch.object(app_update, "update_app") as app:
            self.main("languages", "--db", self.db)
            self.main("download", "es", "Galician", "--db", self.db)
            self.main("update", "--db", self.db)
            self.main("update", "app")
        show.assert_called_once_with(self.db)
        download.assert_called_once_with(["es", "Galician"], self.db)
        update.assert_called_once_with([], self.db)
        app.assert_called_once()

    def test_command_failures_exit_nonzero(self):
        with patch.object(downloads, "resolve", side_effect=LookupError("bad language")), \
                patch.object(downloads.console, "print"), patch("sys.stderr"):
            for args in [("download", "bad"), ("update", "fr"), ("build", "missing"),
                         ("lookup", "pomme", "-n", "0")]:
                with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                    self.main(*args, "--db", self.db)
                self.assertTrue(error.exception.code)

    def test_truncated_dump(self):
        Path(self.dump).write_bytes(Path(self.dump).read_bytes()[:-4])
        with self.assertRaises(SystemExit):
            self.main("build", self.dump, "--lang", "fr", "--db", self.db)

    def test_language_names(self):
        self.assertEqual(offline.language_name("es"), "Spanish")
        self.assertEqual(offline.language_name("tlh"), "tlh")


if __name__ == "__main__":
    unittest.main()
