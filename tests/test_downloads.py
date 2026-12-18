import gzip
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from rich.console import Console

from wikt2anki.dictionary import downloads, offline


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
            raise downloads.requests.HTTPError(str(self.status_code))

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeKaikki:
    """Stands in for downloads.http: one file per language name, with a Last-Modified date."""

    def __init__(self):
        self.files = {}  # name -> (bytes, date)
        self.downloads = []

    def publish(self, name, body, date):
        self.files[downloads.kaikki_url(name)] = (body, date)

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
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        self.kaikki = FakeKaikki()
        self.output = io.StringIO()
        for target, value in [("http", self.kaikki),
                              ("console", Console(file=self.output, width=200))]:
            patcher = patch.object(downloads, target, value)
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
        downloads.console.file = self.output
        return text

    def test_resolve_codes_and_names(self):
        with patch.object(downloads, "kaikki_languages", return_value=["Galician", "Old English"]):
            self.assertEqual(downloads.resolve("es", self.db), ("es", "Spanish"))
            self.assertEqual(downloads.resolve("SPANISH", self.db), ("es", "Spanish"))
            self.assertEqual(downloads.resolve("old english", self.db), (None, "Old English"))
            with self.assertRaisesRegex(LookupError, "Unknown language 'Klingon'"):
                downloads.resolve("Klingon", self.db)

    def test_kaikki_url(self):
        self.assertEqual(downloads.kaikki_url("Old English"),
                         "https://kaikki.org/dictionary/Old%20English/"
                         "kaikki.org-dictionary-OldEnglish.jsonl.gz")

    def test_download_install_never_twice_and_update_when_newer(self):
        old = datetime(2026, 10, 30, tzinfo=timezone.utc)
        self.kaikki.publish("Spanish", kaikki_file(self.root / "src.gz"), old)

        downloads.download_languages(["es"], self.db)
        self.assertIn("✓ Spanish (es) installed: 2 entries", self.said())
        self.assertEqual(offline.fetch_definitions("hola", "es", db_path=self.db)[0][1],
                         "hola in English")
        self.assertFalse(list(self.root.glob("kaikki*")))  # the download was cleaned up
        info = downloads.installed(self.db)["es"]
        self.assertEqual(info["entries"], 2)
        self.assertEqual(datetime.fromisoformat(info["remote_modified"]), old)

        downloads.download_languages(["Spanish"], self.db)  # already there: no second download
        self.assertIn("already installed and up to date", self.said())
        self.assertEqual(len(self.kaikki.downloads), 1)

        downloads.update_languages([], self.db)
        self.assertIn("Spanish (es) is up to date", self.said())
        self.assertEqual(len(self.kaikki.downloads), 1)

        new = old + timedelta(days=7)
        self.kaikki.publish("Spanish", kaikki_file(self.root / "src.gz", words=("hola", "gato",
                                                                               "casa")), new)
        self.assertEqual(downloads.check(self.db)[0][4], "outdated")
        downloads.download_languages(["es"], self.db)  # /download points to /update instead
        self.assertIn("Run /update es", self.said())
        self.assertEqual(len(self.kaikki.downloads), 1)

        downloads.update_languages(["es"], self.db)
        self.assertIn("✓ Spanish (es) installed: 3 entries", self.said())
        self.assertEqual(datetime.fromisoformat(downloads.installed(self.db)["es"]["remote_modified"]),
                         new)
        self.assertEqual(offline.fetch_definitions("perro", "es", db_path=self.db), [])

    def test_name_only_language_reads_its_code_from_the_file(self):
        self.kaikki.publish("Galician", kaikki_file(self.root / "src.gz", lang="gl"),
                            datetime(2026, 10, 30, tzinfo=timezone.utc))
        with patch.object(downloads, "kaikki_languages", return_value=["Galician"]):
            downloads.download_languages(["galician"], self.db)
        self.assertIn("✓ Galician (gl) installed", self.said())
        self.assertEqual(downloads.resolve("gl", self.db), ("gl", "Galician"))

    def test_same_size_does_not_prove_freshness(self):
        body = kaikki_file(self.root / "kaikki.org-dictionary-French.jsonl.gz", lang="fr")
        offline.build(str(self.root / "kaikki.org-dictionary-French.jsonl.gz"), self.db, ["fr"],
                      progress=lambda *a: None)
        self.assertIsNone(downloads.installed(self.db)["fr"]["remote_modified"])
        self.kaikki.publish("French", body, datetime(2026, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(downloads.check(self.db)[0][4], "unknown")
        self.assertIsNone(downloads.installed(self.db)["fr"]["remote_modified"])
        self.assertEqual(self.kaikki.downloads, [])

    def test_unknown_date_is_updated(self):
        kaikki_file(self.root / "old.gz", lang="fr")
        offline.build(str(self.root / "old.gz"), self.db, ["fr"], progress=lambda *a: None)
        self.kaikki.publish("French", kaikki_file(self.root / "src.gz", lang="fr",
                                                  words=("chat", "chien", "maison")),
                            datetime(2026, 10, 30, tzinfo=timezone.utc))
        downloads.update_languages(["fr"], self.db)
        self.assertIn("French (fr) installed: 3 entries", self.said())

    def test_failed_download_keeps_old_data(self):
        self.kaikki.publish("Spanish", kaikki_file(self.root / "src.gz"),
                            datetime(2026, 10, 30, tzinfo=timezone.utc))
        downloads.download_languages(["es"], self.db)
        self.kaikki.publish("Spanish", b"not gzip", datetime(2026, 11, 6, tzinfo=timezone.utc))
        downloads.update_languages(["es"], self.db)
        self.assertIn("It keeps its old data", self.said())
        self.assertEqual(len(offline.fetch_definitions("hola", "es", db_path=self.db)), 1)
        self.assertFalse(list(self.root.glob("kaikki*")))

    def test_install_rollback_and_private_staging(self):
        archive = self.root / "kaikki.org-dictionary-Spanish.jsonl.gz"
        archive.write_bytes(b"mine")
        src = self.root / "src.gz"
        self.kaikki.publish("Spanish", kaikki_file(src), datetime.now(timezone.utc))
        downloads.install("es", "Spanish", self.db)
        self.kaikki.publish("Spanish", kaikki_file(src, words=("nuevo",)), datetime.now(timezone.utc))
        with patch.object(downloads, "record", side_effect=OSError("full")), self.assertRaises(OSError):
            downloads.install("es", "Spanish", self.db)
        self.assertTrue(offline.fetch_definitions("hola", "es", db_path=self.db))
        self.assertEqual(archive.read_bytes(), b"mine")
        offline.build(str(src), self.db, ["es"], progress=lambda *a: None)
        self.assertIsNone(downloads.installed(self.db)["es"]["remote_modified"])

    def test_manual_rebuild_invalidates_metadata(self):
        src = self.root / "src.gz"
        self.kaikki.publish("Spanish", kaikki_file(src), datetime.now(timezone.utc))
        downloads.install("es", "Spanish", self.db)
        offline.build(str(src), self.db, progress=lambda *a: None)
        self.assertIsNone(downloads.installed(self.db)["es"]["remote_modified"])

    def test_update_only_checks_requested_language_once(self):
        for code, name in [("es", "Spanish"), ("fr", "French")]:
            self.kaikki.publish(name, kaikki_file(self.root / "src.gz", code), datetime.now(timezone.utc))
            downloads.install(code, name, self.db)
        with patch.object(downloads, "remote_info", wraps=downloads.remote_info) as head:
            downloads.update_languages(["fr", "French"], self.db)
            head.assert_called_once_with("French")
        with patch.object(downloads, "remote_info", return_value={"modified": None, "size": 1}):
            self.assertEqual(downloads.check(self.db)[0][4], "unknown")

    def test_short_download_not_published(self):
        self.kaikki.files["url"] = (b"short", None)
        with self.assertRaises(ValueError):
            downloads.download("url", str(self.root / "file"), 10)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_download_preserves_unrelated_part_file(self):
        part = self.root / "file.part"
        part.write_bytes(b"mine")
        self.kaikki.files["url"] = (b"new", None)
        downloads.download("url", str(self.root / "file"), 3)
        self.assertEqual(part.read_bytes(), b"mine")

    def test_bad_headers_do_not_abort_batch(self):
        with patch.object(self.kaikki, "head", return_value=FakeReply(headers={
                "Last-Modified": "not a date", "Content-Length": "bad"})):
            info = downloads.remote_info("Spanish")
            self.assertIsNone(info["modified"])
            self.assertEqual(info["size"], 0)

    def test_when(self):
        self.assertEqual(downloads.when(None), "unknown")
        today = datetime.now(timezone.utc).isoformat()
        self.assertTrue(downloads.when(today).endswith("(today)"))


class MoreUpdatesTests(unittest.TestCase):

    def setUp(self):
        self.output = io.StringIO()
        patcher = patch.object(downloads, "console", Console(file=self.output, width=200))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_show_languages_table_and_empty(self):
        downloads.show_languages(os.path.join(tempfile.gettempdir(), "no-such.db"))
        self.assertIn("No languages downloaded yet", self.output.getvalue())
        info = {"name": "Spanish", "entries": 813999, "remote_modified": "2026-10-30T00:00:00+00:00"}
        rows = [("es", "Spanish", info, {"modified": "2026-11-06T00:00:00+00:00"}, "outdated", None),
                ("fr", "French", dict(info, name="French"), None, "error", "timed out")]
        with patch.object(downloads, "installed", return_value={"es": info}), \
                patch.object(downloads, "check", return_value=rows):
            downloads.show_languages("x.db")
        text = self.output.getvalue()
        for expected in ("Spanish (es)", "813,999", "30 Oct 2026", "06 Nov 2026",
                         "↑ update available", "couldn't check", "Run /update"):
            self.assertIn(expected, text)

    def test_remote_info_missing_file(self):
        with patch.object(downloads.http, "head", return_value=NS(status_code=404)):
            with self.assertRaisesRegex(LookupError, "no download for Klingon"):
                downloads.remote_info("Klingon")

    def test_kaikki_languages_parses_index(self):
        page = NS(text='<a href="Spanish/index.html">x</a><a href="Old%20English/index.html">'
                       '<a href="All%20languages%20combined/index.html"><a href="other.html">',
                  raise_for_status=lambda: None)
        with patch.object(downloads, "_kaikki_names", []), \
                patch.object(downloads.http, "get", return_value=page):
            self.assertEqual(downloads.kaikki_languages(), ["Old English", "Spanish"])

    def test_download_and_update_with_nothing_installed(self):
        with patch.object(downloads, "installed", return_value={}):
            downloads.update_languages([], "x.db")
        self.assertIn("No languages downloaded yet", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
