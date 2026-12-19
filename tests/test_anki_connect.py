import base64
import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from wikt2anki import cards, deck
from wikt2anki.cards import CardEntry, Pronunciation
from wikt2anki.chat import commands, tools


def _reply(result=None, error=None, status=200):
    response = Mock(status_code=status)
    response.json.return_value = {"result": result, "error": error}
    response.raise_for_status.side_effect = (
        requests.HTTPError(str(status)) if status >= 400 else None)
    return response


def _apkg_model(tmp_dir, reverse):
    out = Path(tmp_dir, f"ref-{reverse}.apkg")
    cards.write_apkg([("hola", "<p>hello</p>", "https://en.wiktionary.org/wiki/hola", "es")],
                     "Ref", out, reverse=reverse)
    with zipfile.ZipFile(out) as archive:
        archive.extract("collection.anki2", tmp_dir)
    with closing(sqlite3.connect(Path(tmp_dir, "collection.anki2"))) as db:
        models = json.loads(db.execute("SELECT models FROM col").fetchone()[0])
    assert len(models) == 1
    return next(iter(models.values()))


class FakeAnki:
    """In-memory mock for AnkiConnect HTTP POST requests."""

    def __init__(self, *, models=None, existing=None, fail_add=None, fail_find=None,
                 fail_update=None, null_add=None):
        self.models = set(models or ())
        self.existing = dict(existing or {})  # (deck, model, word) -> note_id
        self.fail_add = dict(fail_add or {})
        self.fail_find = dict(fail_find or {})
        self.fail_update = dict(fail_update or {})
        self.null_add = set(null_add or ())
        self.calls = []
        self.multi_sizes = []
        self.stored_media = {}
        self.tagged = []  # (note_id, tags) from addTags
        self.fail_tags = False
        self.next_id = 1000

    def post(self, url, json=None, timeout=None, **kwargs):
        self.calls.append((url, json, timeout))
        action = json["action"]
        params = json["params"]
        if action == "multi":
            actions = params["actions"]
            self.multi_sizes.append(len(actions))
            results = []
            for item in actions:
                self._assert_envelope(item)
                results.append(self._handle(item["action"], item["params"]))
            return _reply(result=results)
        self._assert_envelope(json)
        outcome = self._handle(action, params)
        return _reply(result=outcome["result"], error=outcome["error"])

    @staticmethod
    def _assert_envelope(payload):
        assert set(payload.keys()) == {"action", "version", "params"}, payload
        assert payload["version"] == 6, payload

    def _handle(self, action, params):
        if action == "version":
            return {"result": 6, "error": None}
        if action == "createDeck":
            return {"result": 1, "error": None}
        if action == "modelNames":
            return {"result": sorted(self.models), "error": None}
        if action == "createModel":
            self.models.add(params["modelName"])
            return {"result": {"id": 42}, "error": None}
        if action == "storeMediaFile":
            self.stored_media[params["filename"]] = params["data"]
            return {"result": params["filename"], "error": None}
        if action == "findNotes":
            query = params["query"]
            for word, reason in self.fail_find.items():
                if word in query:
                    return {"result": None, "error": reason}
            for (deck_name, model_name, word), note_id in self.existing.items():
                if self._matches(query, deck_name, model_name, word):
                    return {"result": [note_id], "error": None}
            return {"result": [], "error": None}
        if action == "addTags":
            if self.fail_tags:
                return {"result": None, "error": "tagging failed"}
            self.tagged.append((tuple(params["notes"]), params["tags"]))
            return {"result": None, "error": None}
        if action == "updateNoteFields":
            note_id = params["note"]["id"]
            if note_id in self.fail_update:
                return {"result": None, "error": self.fail_update[note_id]}
            return {"result": None, "error": None}
        if action == "addNote":
            word = params["note"]["fields"]["Word"]
            if word in self.fail_add:
                return {"result": None, "error": self.fail_add[word]}
            if word in self.null_add:
                return {"result": None, "error": None}
            note_id = self.next_id
            self.next_id += 1
            return {"result": note_id, "error": None}
        raise AssertionError(f"Unexpected AnkiConnect action: {action}")

    @staticmethod
    def _matches(query, deck_name, model_name, word):
        from wikt2anki.anki_connect import escape_query
        expected = (f'deck:"{escape_query(deck_name)}" '
                    f'note:"{escape_query(model_name)}" '
                    f'Word:"{escape_query(word)}"')
        return query == expected


class UrlAndClientTests(unittest.TestCase):

    def test_request_envelope_and_timeout(self):
        from wikt2anki import anki_connect

        anki = FakeAnki()
        with patch.dict(os.environ, {}, clear=False), \
                patch("requests.post", side_effect=anki.post) as post:
            os.environ.pop("ANKICONNECT_URL", None)
            result = anki_connect.invoke("version")
        self.assertEqual(result, 6)
        post.assert_called_once()
        url, body, timeout = anki.calls[0]
        self.assertEqual(url, "http://127.0.0.1:8765")
        self.assertEqual(body, {"action": "version", "version": 6, "params": {}})
        self.assertEqual(timeout, 10)

    def test_allowed_local_hosts(self):
        from wikt2anki import anki_connect

        for allowed in (
            "http://127.0.0.1:8765",
            "http://localhost:8765",
            "http://[::1]:8765",
            "http://127.0.0.1:9999/",
        ):
            with self.subTest(url=allowed), \
                    patch.dict(os.environ, {"ANKICONNECT_URL": allowed}), \
                    patch("requests.post", return_value=_reply(result=6)) as post:
                self.assertEqual(anki_connect.invoke("version"), 6)
                self.assertEqual(post.call_args.args[0], allowed)

    def test_non_local_urls_are_rejected_without_network_call(self):
        from wikt2anki import anki_connect

        for bad in (
            "http://example.com:8765",
            "https://127.0.0.1:8765",
            "http://127.0.0.2:8765",
            "http://0.0.0.0:8765",
            "http://localhost.evil.com:8765",
            "http://127.0.0.1.evil.com:8765",
            "http://127.0.0.1@evil.com:8765",
            "http://user:pass@127.0.0.1:8765",
            "ftp://127.0.0.1:8765",
            "http://[::2]:8765",
            "http://127.0.0.1:8765?x=1",
            "http://127.0.0.1:8765#frag",
            "not-a-url",
        ):
            with self.subTest(url=bad), \
                    patch.dict(os.environ, {"ANKICONNECT_URL": bad}), \
                    patch("requests.post") as post:
                with self.assertRaises(anki_connect.AnkiConnectError):
                    anki_connect.invoke("version")
                post.assert_not_called()

    def test_connection_refused_has_clear_message(self):
        from wikt2anki import anki_connect

        with patch("requests.post", side_effect=requests.ConnectionError("refused")):
            with self.assertRaises(anki_connect.AnkiConnectError) as ctx:
                anki_connect.invoke("version")
        self.assertIn("Start Anki and install the AnkiConnect add-on (code 2055492159)",
                      str(ctx.exception))

    def test_error_field_and_malformed_replies(self):
        from wikt2anki import anki_connect

        with patch("requests.post", return_value=_reply(error="deck not found")):
            with self.assertRaises(anki_connect.AnkiConnectError) as ctx:
                anki_connect.invoke("version")
        self.assertIn("deck not found", str(ctx.exception))

        bad_json = Mock(status_code=200)
        bad_json.raise_for_status.return_value = None
        bad_json.json.side_effect = ValueError("no json")

        non_dict = Mock(status_code=200)
        non_dict.raise_for_status.return_value = None
        non_dict.json.return_value = ["oops"]

        missing_error = Mock(status_code=200)
        missing_error.raise_for_status.return_value = None
        missing_error.json.return_value = {"result": 6}

        missing_result = Mock(status_code=200)
        missing_result.raise_for_status.return_value = None
        missing_result.json.return_value = {"error": None}

        for label, resp in (
            ("invalid json", bad_json),
            ("non-dict", non_dict),
            ("missing error", missing_error),
            ("missing result", missing_result),
        ):
            with self.subTest(case=label), patch("requests.post", return_value=resp):
                with self.assertRaises(anki_connect.AnkiConnectError):
                    anki_connect.invoke("version")


class SendCardsTests(unittest.TestCase):

    def test_create_model_matches_write_apkg_and_skips_when_present(self):
        from wikt2anki import anki_connect

        for reverse in (False, True):
            with self.subTest(reverse=reverse), tempfile.TemporaryDirectory() as tmp:
                expected = _apkg_model(tmp, reverse)
                anki = FakeAnki(models=[])
                rows = [("hola", "<ol><li>hello</li></ol>",
                         "https://en.wiktionary.org/wiki/hola", "es")]
                with patch("requests.post", side_effect=anki.post):
                    result = anki_connect.send_cards(rows, "Spanish", reverse=reverse)
                self.assertEqual(result.added, 1)
                self.assertEqual(result.updated, 0)
                self.assertEqual(result.failed, [])

                create_calls = [body["params"] for _, body, _ in anki.calls
                                if body["action"] == "createModel"]
                self.assertEqual(len(create_calls), 1)
                params = create_calls[0]
                self.assertEqual(params["modelName"], expected["name"])
                self.assertEqual(params["inOrderFields"], [f["name"] for f in expected["flds"]])
                self.assertEqual(params["css"], expected["css"])
                self.assertFalse(params["isCloze"])
                self.assertEqual(
                    params["cardTemplates"],
                    [{"Name": t["name"], "Front": t["qfmt"], "Back": t["afmt"]}
                     for t in expected["tmpls"]],
                )

                # Calling again when the model already exists must NOT call createModel.
                anki.calls.clear()
                with patch("requests.post", side_effect=anki.post):
                    anki_connect.send_cards(rows, "Spanish", reverse=reverse)
                self.assertFalse(any(body["action"] == "createModel" for _, body, _ in anki.calls))

    def test_update_vs_add_and_failure_reporting(self):
        from wikt2anki import anki_connect

        anki = FakeAnki(
            models=["Wiktionary Word"],
            existing={("Spanish", "Wiktionary Word", "hola"): 55},
            fail_add={"malo": "cannot create note because it is a duplicate"},
            fail_find={"roto": "invalid query"},
        )
        rows = [
            ("hola", "<p>hi updated</p>", "https://en.wiktionary.org/wiki/hola", "es"),
            ("perro", "<p>dog</p>", "https://en.wiktionary.org/wiki/perro", "es"),
            ("malo", "<p>bad</p>", "https://en.wiktionary.org/wiki/malo", "es"),
            ("roto", "<p>broken</p>", "https://en.wiktionary.org/wiki/roto", "es"),
        ]
        with patch("requests.post", side_effect=anki.post):
            result = anki_connect.send_cards(rows, "Spanish")

        self.assertEqual(result.added, 1)
        self.assertEqual(result.updated, 1)
        self.assertEqual(result.failed, [
            ("roto", "invalid query"),
            ("malo", "cannot create note because it is a duplicate"),
        ])

        write_actions = [
            item
            for _, body, _ in anki.calls if body["action"] == "multi"
            for item in body["params"]["actions"]
            if item["action"] in ("updateNoteFields", "addNote")
        ]
        by_action = {item["action"]: item["params"]["note"] for item in write_actions if item["action"] == "updateNoteFields"}
        self.assertEqual(by_action["updateNoteFields"], {
            "id": 55,
            "fields": {
                "Definition": "<p>hi updated</p>",
                "Source": '<a href="https://en.wiktionary.org/wiki/hola">Wiktionary</a>',
            },
        })
        added_notes = [item["params"]["note"] for item in write_actions
                       if item["action"] == "addNote" and item["params"]["note"]["fields"]["Word"] == "perro"]
        self.assertEqual(added_notes, [{
            "deckName": "Spanish",
            "modelName": "Wiktionary Word",
            "fields": {
                "Word": "perro",
                "Definition": "<p>dog</p>",
                "Source": '<a href="https://en.wiktionary.org/wiki/perro">Wiktionary</a>',
            },
            # Lets /known sync tell the note's language.
            "tags": ["wikt2anki::es"],
        }])

    def test_multi_batching_boundaries_property(self):
        from wikt2anki import anki_connect

        for count in (0, 1, 50, 51):
            with self.subTest(count=count):
                anki = FakeAnki(models=["Wiktionary Word"])
                rows = [(f"w{i}", f"<p>def {i}</p>", "Custom card", "en") for i in range(count)]
                with patch("requests.post", side_effect=anki.post):
                    result = anki_connect.send_cards(rows, "Batch Deck")

                expected_chunks = (count + 49) // 50
                self.assertEqual(result.added, count)
                self.assertEqual(result.updated, 0)
                self.assertEqual(result.failed, [])
                # One pass of findNotes chunks, one pass of addNote/updateNoteFields chunks.
                self.assertEqual(len(anki.multi_sizes), expected_chunks * 2)
                for size in anki.multi_sizes:
                    self.assertGreaterEqual(size, 1)
                    self.assertLessEqual(size, 50)

                seen_added = [
                    item["params"]["note"]["fields"]["Word"]
                    for _, body, _ in anki.calls if body["action"] == "multi"
                    for item in body["params"]["actions"]
                    if item["action"] == "addNote"
                ]
                self.assertEqual(seen_added, [f"w{i}" for i in range(count)])

    def test_existing_notes_get_the_language_tag_in_the_same_batch(self):
        # Notes sent before wikt2anki tagged its notes get wikt2anki::<lang> on the next
        # send, so /known sync can find them; a tagging error never fails the card.
        from wikt2anki import anki_connect
        model = "Wiktionary Word"
        for lang, fail_tags in (("es", False), ("fr", False), ("es", True)):
            with self.subTest(lang=lang, fail_tags=fail_tags):
                anki = FakeAnki(models=[model], existing={("Deck", model, "casa"): 77})
                anki.fail_tags = fail_tags
                rows = [("casa", "<p>house</p>", "https://en.wiktionary.org/wiki/casa", lang),
                        ("perro", "<p>dog</p>", "https://en.wiktionary.org/wiki/perro", lang)]
                with patch("requests.post", side_effect=anki.post):
                    result = anki_connect.send_cards(rows, "Deck", legacy_guid_lang=lang)
                self.assertEqual((result.added, result.updated, result.failed), (1, 1, []))
                if not fail_tags:
                    self.assertEqual(anki.tagged, [((77,), f"wikt2anki::{lang}")])
                writes = [body for _, body, _ in anki.calls if body["action"] == "multi"
                          and any(a["action"] == "updateNoteFields" for a in body["params"]["actions"])]
                self.assertEqual(len(writes), 1)
                self.assertIn("addTags", [a["action"] for a in writes[0]["params"]["actions"]])

    def test_query_escaping_special_characters(self):
        from wikt2anki import anki_connect

        special_words = [
            'say "hi"',
            "a:b",
            "wild*card",
            "two words",
            'mix "q": *and* spaces_here\\end',
        ]
        for word in special_words:
            with self.subTest(word=word):
                escaped = anki_connect.escape_query(word)
                self.assertNotIn('""', escaped)
                deck_name = 'Deck "1": *test*'
                model_name = "Wiktionary Word"
                anki = FakeAnki(
                    models=[model_name],
                    existing={(deck_name, model_name, word): 77},
                )
                rows = [(word, "<p>meaning</p>", "Custom card", "en")]
                with patch("requests.post", side_effect=anki.post):
                    result = anki_connect.send_cards(rows, deck_name)
                # HTML-escaped word differs only for quotes/ampersands/angles; check the raw findNotes query.
                queries = [
                    item["params"]["query"]
                    for _, body, _ in anki.calls if body["action"] == "multi"
                    for item in body["params"]["actions"]
                    if item["action"] == "findNotes"
                ]
                self.assertEqual(len(queries), 1)
                query = queries[0]
                self.assertIn(f'deck:"{anki_connect.escape_query(deck_name)}"', query)
                self.assertIn(f'note:"{model_name}"', query)
                self.assertIn(r'\"', anki_connect.escape_query('a"b'))
                self.assertIn(r'\:', anki_connect.escape_query("a:b"))
                self.assertIn(r'\*', anki_connect.escape_query("a*b"))
                self.assertIn(r'\_', anki_connect.escape_query("a_b"))
                self.assertIn(r'\\', anki_connect.escape_query(r"a\b"))
                if '"' not in word:
                    self.assertEqual(result.updated, 1)

    def test_pronunciation_audio_uploaded_before_add(self):
        from wikt2anki import anki_connect

        media_name = "wikt-" + "a" * 64 + ".ogg"
        audio_bytes = b"OggS-fake-audio-data"
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, media_name).write_bytes(audio_bytes)
            sound = Pronunciation(
                ipa="/ˈka.sa/",
                region="Spain",
                source="https://en.wiktionary.org/wiki/casa",
                media=media_name,
            )
            anki = FakeAnki(models=["Wiktionary Word"])
            rows = [("casa", "<p>house</p>", "https://en.wiktionary.org/wiki/casa", "es")]
            with patch("requests.post", side_effect=anki.post):
                result = anki_connect.send_cards(
                    rows, "Spanish", pronunciations={("casa", "es"): sound}, media_dir=tmp)

        self.assertEqual(result.added, 1)
        self.assertEqual(anki.stored_media[media_name],
                         base64.b64encode(audio_bytes).decode("ascii"))
        flat_actions = []
        for _, body, _ in anki.calls:
            if body["action"] == "multi":
                flat_actions.extend(item["action"] for item in body["params"]["actions"])
            else:
                flat_actions.append(body["action"])
        self.assertLess(flat_actions.index("storeMediaFile"), flat_actions.index("addNote"))


class DeckAnkiCliTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def test_deck_anki_checks_reachability_before_lookups(self):
        from wikt2anki import anki_connect

        stderr = io.StringIO()
        with patch("sys.argv", ["run.py deck", "hola", "--anki"]), \
                patch("sys.stderr", stderr), \
                patch("requests.post", side_effect=requests.ConnectionError("refused")), \
                patch.object(deck, "fetch_many") as fetch_many, \
                patch.object(deck, "fetch_definitions") as fetch_defs, \
                patch.object(deck.offline, "fetch_definitions") as offline_fetch:
            with self.assertRaises(SystemExit) as stop:
                deck.main()

        self.assertNotEqual(stop.exception.code, 0)
        self.assertIn("Start Anki and install the AnkiConnect add-on (code 2055492159)",
                      str(stop.exception.code))
        fetch_many.assert_not_called()
        fetch_defs.assert_not_called()
        offline_fetch.assert_not_called()
        self.assertFalse(Path("wiktionary.apkg").exists())

    def test_deck_anki_sends_without_writing_file_and_is_exclusive(self):
        anki = FakeAnki(models=["Wiktionary Word"])
        stdout = io.StringIO()
        with patch("sys.argv", ["run.py deck", "hola", "--anki", "--deck", "My Deck"]), \
                patch("sys.stdout", stdout), \
                patch("requests.post", side_effect=anki.post), \
                patch.object(deck, "fetch_definitions", return_value=[("Interjection", "hello", [])]):
            deck.main()

        self.assertIn("1 added", stdout.getvalue())
        self.assertFalse(Path("wiktionary.apkg").exists())

        for extra in (("-o", "out.apkg"), ("--tsv", "out.tsv")):
            with self.subTest(extra=extra), patch("sys.stderr"), \
                    patch("sys.argv", ["run.py deck", "hola", "--anki", *extra]):
                with self.assertRaises(SystemExit) as stop:
                    deck.main()
                self.assertEqual(stop.exception.code, 2)


class ChatSendCommandTests(unittest.TestCase):

    def setUp(self):
        self.old_cards = dict(tools.cards)
        self.old_unsaved = tools.unsaved
        self.old_last_export = tools.last_export
        self.old_legacy = tools.legacy_guid_lang
        tools.cards.clear()
        tools.cards[("hola", "es")] = CardEntry(
            [("Interjection", "hello", [])], "https://en.wiktionary.org/wiki/hola")
        tools.cards[("perro", "es")] = CardEntry(
            [("Noun", "dog", [])], "https://en.wiktionary.org/wiki/perro")
        tools.unsaved = True
        tools.last_export = None
        tools.legacy_guid_lang = "en"

    def tearDown(self):
        tools.cards.clear()
        tools.cards.update(self.old_cards)
        tools.unsaved = self.old_unsaved
        tools.last_export = self.old_last_export
        tools.legacy_guid_lang = self.old_legacy

    def test_help_lists_send_in_commands_only(self):
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            commands.run_command("/help", commands_only=True)
        self.assertIn("/send", stdout.getvalue())

    def test_send_marks_saved_only_on_full_success(self):
        # Full success -> unsaved = False, last_export snapshot set
        anki_ok = FakeAnki()
        stdout = io.StringIO()
        with patch("sys.stdout", stdout), patch("requests.post", side_effect=anki_ok.post):
            changed = commands.run_command("/send", commands_only=True)
        self.assertFalse(changed)
        self.assertFalse(tools.unsaved)
        self.assertEqual(tools.last_export, tools.cards)
        create_deck = [b["params"]["deck"] for _, b, _ in anki_ok.calls if b["action"] == "createDeck"]
        self.assertEqual(create_deck, ["Wiktionary Vocabulary"])

        # Partial failure -> unsaved stays True and last_export is NOT overwritten
        tools.unsaved = True
        tools.last_export = None
        anki_partial = FakeAnki(fail_add={"perro": "duplicate"})
        stdout = io.StringIO()
        with patch("sys.stdout", stdout), patch("requests.post", side_effect=anki_partial.post):
            commands.run_command("/send Custom Deck", commands_only=True)
        self.assertTrue(tools.unsaved)
        self.assertIsNone(tools.last_export)
        self.assertIn("1 failed", stdout.getvalue())
        self.assertIn("duplicate", stdout.getvalue())

        # Connection failure -> unsaved stays True
        stdout = io.StringIO()
        with patch("sys.stdout", stdout), \
                patch("requests.post", side_effect=requests.ConnectionError("refused")):
            commands.run_command("/send --reverse My Rev Deck", commands_only=True)
        self.assertTrue(tools.unsaved)
        self.assertIsNone(tools.last_export)
        self.assertIn("2055492159", stdout.getvalue())

    def test_send_reverse_selects_reversed_model(self):
        anki = FakeAnki()
        stdout = io.StringIO()
        with patch("sys.stdout", stdout), patch("requests.post", side_effect=anki.post):
            commands.run_command("/send --reverse Spanish Rev", commands_only=True)
        self.assertFalse(tools.unsaved)
        create_deck = [b["params"]["deck"] for _, b, _ in anki.calls if b["action"] == "createDeck"]
        create_model = [b["params"]["modelName"] for _, b, _ in anki.calls if b["action"] == "createModel"]
        self.assertEqual(create_deck, ["Spanish Rev"])
        self.assertEqual(create_model, ["Wiktionary Word (and reversed)"])


if __name__ == "__main__":
    unittest.main()
