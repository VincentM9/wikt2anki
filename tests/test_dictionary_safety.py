import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from wikt2anki.dictionary import downloads, offline, pronunciation, wiktionary


class DictionarySafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "words.db")
        self.addCleanup(self.close)

    def close(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn:
            conn.close()

    def build(self, lang, db=None):
        dump = self.root / "words.jsonl"
        dump.write_text(json.dumps(dict(lang_code=lang, word="a", senses=[{"glosses": ["one"]}])))
        offline.build(str(dump), db or self.db, progress=lambda *args: None)

    def test_invalid_codes_never_replace_data(self):
        self.build("es")
        for code in (None, "", "  ", "bad code", 42, []):
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    self.build(code)
                self.assertEqual(offline.languages(self.db), ["es"])

    def _write_dump(self, entries):
        dump = self.root / "words.jsonl"
        dump.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        return str(dump)

    def _raw_lang_codes(self):
        with sqlite3.connect(self.db) as db:
            return sorted((row[0] for row in db.execute("SELECT DISTINCT lang_code FROM entries")),
                          key=str)

    def test_invalid_codes_skipped_when_building_all_languages(self):
        invalid_codes = (None, "", "  ", "bad code", 42, [])
        entries = [
            {"lang_code": "es", "word": "hola", "senses": [{"glosses": ["hello"]}]},
            {"title": "redirect without word or senses"},
            *({"lang_code": code, "word": "x", "senses": [{"glosses": ["bad"]}]}
              for code in invalid_codes),
            {"lang_code": "fr", "word": "salut", "senses": [{"glosses": ["hi"]}]},
        ]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            kept, _ = offline.build(self._write_dump(entries), self.db,
                                    progress=lambda *args: None)
        self.assertEqual(kept, 2)
        self.assertEqual(offline.languages(self.db), ["es", "fr"])
        self.assertEqual(self._raw_lang_codes(), ["es", "fr"])
        lines = stderr.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(f"Skipped {len(invalid_codes)} entries", lines[0])
        self.assertIn("invalid language code", lines[0])

    def test_invalid_codes_silently_skipped_with_lang_filter(self):
        entries = [
            {"lang_code": "bad code", "word": "x", "senses": [{"glosses": ["bad"]}]},
            {"lang_code": "es", "word": "hola", "senses": [{"glosses": ["hello"]}]},
            {"lang_code": "fr", "word": "salut", "senses": [{"glosses": ["hi"]}]},
        ]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            kept, _ = offline.build(self._write_dump(entries), self.db, langs=["es"],
                                    progress=lambda *args: None)
        self.assertEqual(kept, 1)
        self.assertEqual(self._raw_lang_codes(), ["es"])
        self.assertEqual(stderr.getvalue(), "")

    def test_invalid_code_skip_counts_preserve_valid_entries(self):
        cases = [
            (1, ["bad code", "es"]),
            (2, ["es", None, "fr", "bad!"]),
            (5, ["", "  ", "es", 42, [], "x", "fr"]),
        ]
        for expected_skipped, codes in cases:
            with self.subTest(expected_skipped=expected_skipped, codes=codes):
                entries = [
                    {"lang_code": code, "word": f"w{i}", "senses": [{"glosses": ["g"]}]}
                    for i, code in enumerate(codes)
                ]
                expected_valid = sorted(c for c in codes if c in ("es", "fr"))
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    kept, _ = offline.build(self._write_dump(entries), self.db,
                                            progress=lambda *args: None)
                self.assertEqual(kept, len(expected_valid))
                self.assertEqual(self._raw_lang_codes(), expected_valid)
                lines = stderr.getvalue().splitlines()
                self.assertEqual(len(lines), 1)
                self.assertIn(f"Skipped {expected_skipped} ", lines[0])
                self.assertIn("invalid language code", lines[0])

    def test_malformed_entries_still_raise_without_lang_filter(self):
        self.build("es")
        valid = {"lang_code": "fr", "word": "salut", "senses": [{"glosses": ["hi"]}]}
        malformed_cases = [
            ["not", "a", "dict"],
            "not a dict",
            42,
            {"lang_code": "fr", "word": "a", "senses": "bad"},
            {"lang_code": "fr", "word": "a", "senses": [None]},
            {"lang_code": "fr", "word": 123, "senses": [{"glosses": ["one"]}]},
            {"lang_code": "fr", "word": "a", "pos": 123, "senses": [{"glosses": ["one"]}]},
        ]
        for bad in malformed_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    offline.build(self._write_dump([valid, bad]), self.db,
                                  progress=lambda *args: None)
                self.assertEqual(self._raw_lang_codes(), ["es"])

    def test_cache_tracks_external_writes_and_replacement(self):
        self.build("es")
        offline.languages(self.db).clear()
        self.assertEqual(offline.languages(self.db), ["es"])
        db = sqlite3.connect(self.db)
        with db:
            db.execute("UPDATE entries SET lang_code = 'fr'")
            db.execute("INSERT INTO entries (lang_code) VALUES (NULL)")
        db.close()
        self.assertEqual(offline.languages(self.db), ["fr"])
        self.assertEqual(list(downloads.installed(self.db)), ["fr"])
        if os.name != "nt":
            other = self.root / "new.db"
            self.build("en", other)
            os.replace(other, self.db)
            self.assertEqual(offline.languages(self.db), ["en"])

    def test_nonpositive_limits_do_no_io(self):
        for n in (-1, 0):
            with self.subTest(n=n):
                self.assertEqual(offline.fetch_definitions("a", max_defs=n, db_path=self.db), [])
                session = Mock()
                self.assertEqual(wiktionary.fetch_definitions("a", max_defs=n, session=session), [])
                session.get.assert_not_called()

    def test_retry_after_http_date(self):
        session = Mock()
        session.get.side_effect = [Mock(status_code=429, headers={
            "Retry-After": "Thu, 01 Jan 1970 00:00:40 GMT"}), Mock(status_code=404)]
        with patch("time.time", return_value=10), patch("time.sleep") as sleep:
            wiktionary.fetch_definitions("a", session=session)
            sleep.assert_called_once_with(30)

    def test_malformed_responses_are_request_errors(self):
        for data in ([], {"en": {}}, {"en": [None]}, {"en": [{"definitions": "bad"}]},
                     {"en": [{"definitions": [{"definition": "x", "examples": "bad"}]}]}):
            with self.subTest(data=data), self.assertRaises(requests.RequestException):
                session = Mock()
                session.get.return_value.json.return_value = data
                wiktionary.fetch_definitions("a", session=session)

    def test_bad_cache_refetched_and_corrupt_recording_not_reused(self):
        key = hashlib.sha256(b"a").hexdigest()
        cached = self.root / f"es-{key}.json"
        cached.write_text("{}")
        with patch.object(pronunciation.requests, "get", return_value=Mock(status_code=404)):
            self.assertEqual(pronunciation.variants("a", self.root), [])
        info = dict(media=f"wikt-{key}.ogg", recording="file", artist="a", license="cc")
        (self.root / f"recording-{key}.json").write_text(json.dumps(info))
        (self.root / info["media"]).write_bytes(b"OggS modified")
        option = dict(ipa="ipa", audio="a", region="", source="source")
        with patch.object(pronunciation.requests, "get", side_effect=requests.Timeout()):
            self.assertFalse(pronunciation.resolve(option, self.root).media)

    def test_malformed_pronunciation_payloads(self):
        with patch.object(pronunciation.requests, "get") as get:
            get.return_value.content = b'{"lang_code":"es","word":"a","sounds":[null]}'
            with self.assertRaises(ValueError):
                pronunciation.variants("a", self.root)
            get.return_value.json.return_value = {"query": None}
            option = dict(ipa="ipa", audio="a", region="", source="source")
            self.assertFalse(pronunciation.resolve(option, self.root).media)

    def test_html_is_not_audio(self):
        from unittest.mock import MagicMock
        audio = MagicMock(status_code=200)
        audio.__enter__.return_value = audio
        audio.iter_content.return_value = [b"<html>"]
        item = dict(url="https://upload.wikimedia.org/audio", size=6, mime="audio/ogg",
                    descriptionurl="https://commons.wikimedia.org/wiki/File:test.ogg",
                    extmetadata={"Artist": {"value": "a"}, "LicenseShortName": {"value": "cc"}})
        reply = Mock()
        reply.json.return_value = {"query": {"pages": [{"imageinfo": [item]}]}}
        with patch.object(pronunciation.requests, "get", side_effect=[reply, audio]), \
                self.assertRaises(ValueError):
            pronunciation.recording("a", self.root)
        self.assertEqual(list(self.root.iterdir()), [])
