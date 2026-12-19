import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from zipfile import ZipFile

import requests

from wikt2anki.chat import commands, known, tools
from wikt2anki.chat.drafts import Draft
from wikt2anki.dictionary import pronunciation, wiktionary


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


class StudyFeaturesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cwd = os.getcwd()
        os.chdir(temp.name)
        self.addCleanup(os.chdir, cwd)
        for module, name, value in [(known, "DATA_DIR", temp.name), (tools, "DATA_DIR", temp.name),
                                    (tools, "draft", Draft(temp.name)), (tools, "cards", {}),
                                    (tools, "offline_db", None), (tools, "unsaved", False),
                                    (tools, "last_lang", "en"), (tools, "legacy_guid_lang", "en")]:
            p = patch.object(module, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_tokens_keep_first_spelling_and_marks(self):
        self.assertEqual(known.extract_words("Straße STRASSE İpek नमस्ते 猫が好き"),
                         ["Straße", "İpek", "नमस्ते", "猫", "が", "好", "き"])

    def test_overlapping_cloze(self):
        key = ("ana", "en")
        tools.cards[key] = tools.CardEntry([("Noun", "fruit", ["banana"])], "")
        with patch("builtins.input", side_effect=["1", "", "2"]):
            self.assertTrue(commands.run_command("/cloze en: ana"))
        self.assertEqual(tools.cards[key].clozes[0].start, 3)

    def test_subtitles_known_words_cloze_and_resume(self):
        self.root.joinpath("test.srt").write_bytes(
            "1\r\n00:00:02,500 --> 00:00:04,000\r\n<i>Pan</i> y café, café.\r\n"
            "\r\nmalformed cue\r\n\r\n2\r\n00:00:06,000 --> 00:00:08,000\r\nPan.".encode("utf-8-sig"))
        with patch("builtins.print") as printed, \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), \
                patch.object(tools, "fetch_definitions", return_value=[("Noun", "coffee", [])]) as lookup:
            commands.run_command("/known es: PAN, pan")
            self.assertEqual(known.vocabulary("es"), {"pan": "PAN"})
            self.assertFalse(known.vocabulary("en"))
            tools.lookup_words.call({"lang": "es", "words": ["Pan"]})
            with patch("wordfreq.iter_wordlist", return_value=iter(["pan", "café"])):
                self.assertTrue(tools.common_words.call({"lang": "es", "count": 1}).endswith("café"))
            with patch("builtins.input", return_value=""):
                self.assertFalse(commands.run_command("/mine es: test.srt"))
            lookup.assert_not_called()
            with patch("builtins.input", return_value=""):
                commands.run_command("/mine en: test.srt")
            self.assertIn("1. Pan (×2)", str(printed.call_args_list))
            with patch("builtins.input", return_value="1"):
                self.assertTrue(commands.run_command("/mine es: test.srt"))
            out = str(printed.call_args_list)
            self.assertIn("Skipped 1 known", out)
            self.assertIn("malformed", out)
            self.assertEqual(list(tools.cards), [("café", "es")])
            with patch("builtins.input", side_effect=["1", "café", "2"]):
                self.assertTrue(commands.run_command("/cloze es: café"))
            self.assertIn(".apkg", tools.save_deck.call({"filename": "vocab.tsv"}))
            self.assertTrue(tools.unsaved)
            restored, _, _, _ = Draft(self.root).restore(tools.draft.id)
            self.assertEqual(restored, tools.cards)
            entry = restored["café", "es"]
            self.assertEqual(entry.clozes[0].question(), "Pan y café, […].")
            self.assertIn("00:00:02,500", entry.back_html())
            commands.run_command("/save first.apkg")
            commands.run_command("/save second.apkg")
            guids = []
            for name in ("first", "second"):
                with ZipFile(name + ".apkg") as package:
                    db_path = package.extract("collection.anki2", name)
                with closing(sqlite3.connect(db_path)) as db:
                    notes = db.execute("SELECT guid, flds FROM notes ORDER BY guid").fetchall()
                    self.assertEqual(len(notes), 2)
                    self.assertIn("Pan y café, {{c1::café}}.", str(notes))
                    self.assertIn("test.srt", str(notes))
                    guids.append([guid for guid, _ in notes])
            self.assertEqual(*guids)
            commands.run_command("/add es: pan")
            self.assertIn(("pan", "es"), tools.cards)
            commands.run_command("/unlearn es: pAn")
            self.assertFalse(known.vocabulary("es"))

    def test_cached_pronunciation_and_packaged_media(self):
        word = "casa"
        audio = b"OggS fixture"
        record = {"lang_code": "es", "word": word, "sounds": [
            {"ipa": "/kasa/", "tags": ["Spain"]},
            {"ipa": "[kasa]", "audio": "Es-casa.ogg", "raw_tags": ["Mexico"]}]}
        file_info = {"url": "https://upload.wikimedia.org/sample.ogg", "size": len(audio),
                     "mime": "application/ogg", "descriptionurl": "https://commons.wikimedia.org/wiki/File:Es-casa.ogg",
                     "extmetadata": {"Artist": {"value": "<i>Speaker</i>"},
                                     "LicenseShortName": {"value": "CC BY 4.0"}}}
        media = MagicMock(status_code=200)
        media.__enter__.return_value = media
        media.iter_content.return_value = [audio]
        replies = [Mock(content=json.dumps(record).encode(), status_code=200), Mock(), media]
        replies[1].json.return_value = {"query": {"pages": [{"imageinfo": [file_info]}]}}
        key = word, "es"
        tools.cards[key] = tools.CardEntry([("Noun", "house", [])], "wiktionary")
        with patch.object(pronunciation.requests, "get", side_effect=replies) as get, \
                patch("builtins.input", return_value="2"), patch("builtins.print"):
            self.assertTrue(commands.run_command("/pronounce es: casa"))
            self.assertFalse(commands.run_command("/pronounce es: casa"))
            self.assertEqual(get.call_count, 3)
            tools.cards["casas", "es"] = tools.cards[key]
            commands.run_command("/save --reverse sound.apkg")
        filename = f"wikt-{hashlib.sha256(audio).hexdigest()}.ogg"
        with ZipFile("sound.apkg") as pack:
            self.assertEqual(json.loads(pack.read("media")), {"0": filename})
            self.assertEqual(pack.read("0"), audio)
            db_file = pack.extract("collection.anki2")
        with closing(sqlite3.connect(db_file)) as db:
            for definition, attribution in [fields.split("\x1f")[1:] for fields, in
                                            db.execute("SELECT flds FROM notes")]:
                self.assertNotIn("[sound:", definition)
                self.assertIn(f"[sound:{filename}]", attribution)
                self.assertIn("CC BY 4.0", attribution)
                self.assertIn("Speaker", attribution)
        self.assertEqual(Draft(self.root).restore(tools.draft.id)[0][key].pronunciation,
                         tools.cards[key].pronunciation)

    def test_ipa_survives_unavailable_audio(self):
        opt = dict(ipa="ipa", region="region", audio="missing", source="source")
        with patch.object(pronunciation, "recording", side_effect=requests.ConnectionError("down")), \
                patch("builtins.print"):
            self.assertEqual(pronunciation.resolve(opt, self.root).ipa, "ipa")
            self.assertFalse(pronunciation.resolve(dict(opt, audio=""), self.root).media)
