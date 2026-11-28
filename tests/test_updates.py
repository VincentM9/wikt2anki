import gzip
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

import offline
import updates


def kaikki_file(path, lang="es", words=("hola", "perro")):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for word in words:
            f.write(json.dumps({"word": word, "lang_code": lang, "pos": "noun",
                                "senses": [{"glosses": [f"{word} in English"]}]}) + "\n")
    return Path(path).read_bytes()


class FakeReply:
    def __init__(self, status=200, headers=None, body=b""):
        self.status_code, self.headers, self.body = status, headers or {}, body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise updates.requests.HTTPError(str(self.status_code))

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeKaikki:
    """Stands in for updates.http: one file per language name, with a Last-Modified date."""

    def __init__(self):
        self.files = {}  # name -> (bytes, date)
        self.downloads = []

    def publish(self, name, body, date):
        self.files[updates.kaikki_url(name)] = (body, date)

    def head(self, url, **kwargs):
        if url not in self.files:
            return FakeReply(404)
        body, date = self.files[url]
        return FakeReply(headers={"Content-Length": str(len(body)),
                                  "Last-Modified": date.strftime("%a, %d %b %Y %H:%M:%S GMT")})

    def get(self, url, **kwargs):
        self.downloads.append(url)
        return FakeReply(body=self.files[url][0])


class LanguageDataTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "wiktionary.db")
        previous = os.getcwd()
        os.chdir(self.root)  # downloads go to the current folder
        self.addCleanup(os.chdir, previous)
        self.kaikki = FakeKaikki()
        self.output = io.StringIO()
        for target, value in [("http", self.kaikki),
                              ("console", Console(file=self.output, width=200))]:
            patcher = patch.object(updates, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.close_db)

    def close_db(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()  # Windows can't delete the temporary folder while it's open

    def said(self):
        text, self.output = self.output.getvalue(), io.StringIO()
        updates.console.file = self.output
        return text

    def test_resolve_codes_and_names(self):
        with patch.object(updates, "kaikki_languages", return_value=["Galician", "Old English"]):
            self.assertEqual(updates.resolve("es", self.db), ("es", "Spanish"))
            self.assertEqual(updates.resolve("SPANISH", self.db), ("es", "Spanish"))
            self.assertEqual(updates.resolve("old english", self.db), (None, "Old English"))
            with self.assertRaisesRegex(LookupError, "Unknown language 'Klingon'"):
                updates.resolve("Klingon", self.db)

    def test_kaikki_url(self):
        self.assertEqual(updates.kaikki_url("Old English"),
                         "https://kaikki.org/dictionary/Old%20English/"
                         "kaikki.org-dictionary-OldEnglish.jsonl.gz")

    def test_download_install_never_twice_and_update_when_newer(self):
        old = datetime(2026, 10, 30, tzinfo=timezone.utc)
        self.kaikki.publish("Spanish", kaikki_file(self.root / "src.gz"), old)

        updates.download_languages(["es"], self.db)
        self.assertIn("✓ Spanish (es) installed: 2 entries", self.said())
        self.assertEqual(offline.fetch_definitions("hola", "es", db_path=self.db)[0][1],
                         "hola in English")
        self.assertFalse(list(self.root.glob("kaikki*")))  # the download was cleaned up
        info = updates.installed(self.db)["es"]
        self.assertEqual(info["entries"], 2)
        self.assertEqual(datetime.fromisoformat(info["remote_modified"]), old)

        updates.download_languages(["Spanish"], self.db)  # already there: no second download
        self.assertIn("already installed and up to date", self.said())
        self.assertEqual(len(self.kaikki.downloads), 1)

        updates.update_languages([], self.db)
        self.assertIn("Spanish (es) is up to date", self.said())
        self.assertEqual(len(self.kaikki.downloads), 1)

        new = old + timedelta(days=7)
        self.kaikki.publish("Spanish", kaikki_file(self.root / "src.gz", words=("hola", "gato",
                                                                               "casa")), new)
        self.assertEqual(updates.check(self.db)[0][4], "outdated")
        updates.download_languages(["es"], self.db)  # /download points to /update instead
        self.assertIn("Run /update es", self.said())
        self.assertEqual(len(self.kaikki.downloads), 1)

        updates.update_languages(["es"], self.db)
        self.assertIn("✓ Spanish (es) installed: 3 entries", self.said())
        self.assertEqual(datetime.fromisoformat(updates.installed(self.db)["es"]["remote_modified"]),
                         new)
        self.assertEqual(offline.fetch_definitions("perro", "es", db_path=self.db), [])

    def test_name_only_language_reads_its_code_from_the_file(self):
        self.kaikki.publish("Galician", kaikki_file(self.root / "src.gz", lang="gl"),
                            datetime(2026, 10, 30, tzinfo=timezone.utc))
        with patch.object(updates, "kaikki_languages", return_value=["Galician"]):
            updates.download_languages(["galician"], self.db)
        self.assertIn("✓ Galician (gl) installed", self.said())
        self.assertEqual(updates.resolve("gl", self.db), ("gl", "Galician"))

    def test_existing_file_with_same_size_is_adopted_instead_of_downloaded(self):
        body = kaikki_file(self.root / "kaikki.org-dictionary-French.jsonl.gz", lang="fr")
        offline.build(str(self.root / "kaikki.org-dictionary-French.jsonl.gz"), self.db, ["fr"],
                      progress=lambda *a: None)
        self.assertIsNone(updates.installed(self.db)["fr"]["remote_modified"])
        self.kaikki.publish("French", body, datetime(2026, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(updates.check(self.db)[0][4], "current")
        self.assertIsNotNone(updates.installed(self.db)["fr"]["remote_modified"])
        self.assertEqual(self.kaikki.downloads, [])

    def test_unknown_date_is_updated(self):
        kaikki_file(self.root / "old.gz", lang="fr")
        offline.build(str(self.root / "old.gz"), self.db, ["fr"], progress=lambda *a: None)
        self.kaikki.publish("French", kaikki_file(self.root / "src.gz", lang="fr",
                                                  words=("chat", "chien", "maison")),
                            datetime(2026, 10, 30, tzinfo=timezone.utc))
        updates.update_languages(["fr"], self.db)
        self.assertIn("French (fr) installed: 3 entries", self.said())

    def test_failed_download_keeps_old_data(self):
        self.kaikki.publish("Spanish", kaikki_file(self.root / "src.gz"),
                            datetime(2026, 10, 30, tzinfo=timezone.utc))
        updates.download_languages(["es"], self.db)
        self.kaikki.publish("Spanish", b"not gzip", datetime(2026, 11, 6, tzinfo=timezone.utc))
        updates.update_languages(["es"], self.db)
        self.assertIn("It keeps its old data", self.said())
        self.assertEqual(len(offline.fetch_definitions("hola", "es", db_path=self.db)), 1)
        self.assertFalse(list(self.root.glob("kaikki*")))

    def test_when(self):
        self.assertEqual(updates.when(None), "unknown")
        today = datetime.now(timezone.utc).isoformat()
        self.assertTrue(updates.when(today).endswith("(today)"))


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.com",
                           "-c", "init.defaultBranch=main", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout


class AppUpdateTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        git(root, "init", "--bare", "-q", "origin.git")
        git(root, "clone", "-q", "origin.git", "app")
        self.app = root / "app"
        (self.app / "chat.py").write_text("v1\n")
        git(self.app, "add", ".")
        git(self.app, "commit", "-q", "-m", "v1")
        git(self.app, "push", "-q", "-u", "origin", "HEAD")
        git(root, "clone", "-q", "origin.git", "other")
        self.other = root / "other"
        self.output = io.StringIO()
        for target, value in [("APP_DIR", str(self.app)),
                              ("console", Console(file=self.output, width=200))]:
            patcher = patch.object(updates, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def publish_v2(self):
        (self.other / "chat.py").write_text("v2\n")
        git(self.other, "commit", "-q", "-am", "Release v2")
        git(self.other, "push", "-q")

    def test_up_to_date(self):
        self.assertFalse(updates.update_app())
        self.assertIn("up to date", self.output.getvalue())

    def test_fast_forward_update(self):
        self.publish_v2()
        self.assertTrue(updates.update_app())
        self.assertEqual((self.app / "chat.py").read_text(), "v2\n")
        self.assertIn("Release v2", self.output.getvalue())

    def test_local_edits_are_never_overwritten(self):
        self.publish_v2()
        (self.app / "chat.py").write_text("my edit\n")
        self.assertFalse(updates.update_app())
        self.assertEqual((self.app / "chat.py").read_text(), "my edit\n")
        self.assertIn("You've edited these files", self.output.getvalue())

    def test_not_a_git_copy(self):
        with patch.object(updates, "APP_DIR", tempfile.gettempdir()):
            self.assertFalse(updates.update_app())
        self.assertIn("wasn't installed with git", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
