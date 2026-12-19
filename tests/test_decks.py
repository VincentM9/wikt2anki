import csv
import gzip
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import anthropic
import genanki

from wikt2anki import cards
from wikt2anki.chat import app, commands, known, providers, tools
from wikt2anki.dictionary import offline, wiktionary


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


def entry(lang, gloss):
    return {"word": "chat", "lang_code": lang, "pos": "noun", "senses": [{"glosses": [gloss]}]}


class OfflineDB:
    """Mixin: a small offline database with an English and a French entry for "chat"."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        data_dir = patch.object(known, "DATA_DIR", self.root)
        data_dir.start()
        self.addCleanup(data_dir.stop)
        self.db = str(self.root / "words.db")
        self.dump = str(self.root / "words.jsonl.gz")
        self.addCleanup(self.close_lookup)
        self.build([entry("en", "conversation"), entry("fr", "cat")])

    def close_lookup(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def build(self, entries, langs=None):
        with gzip.open(self.dump, "wt", encoding="utf-8") as dump:
            for value in entries:
                dump.write(json.dumps(value, separators=(",", ":")) + "\n")
        return offline.build(self.dump, self.db, langs)

    def gloss(self, lang):
        return offline.fetch_definitions("Chat", lang, db_path=self.db)[0][1]


class DeckTests(OfflineDB, unittest.TestCase):

    def test_compact_filtered_rebuild_and_retry(self):
        updated = [entry("fr", "feline"), entry("en", "ignore")]
        for _ in range(2):
            kept, counts = self.build(updated, ["fr"])
            self.assertEqual(kept, 1)
            self.assertEqual(dict(counts), {"fr": 1, "en": 1})
            self.assertEqual(self.gloss("fr"), "feline")
            self.assertEqual(self.gloss("en"), "conversation")

    def test_missing_language_rolls_back_entire_rebuild(self):
        with self.assertRaisesRegex(ValueError, "fr"):
            self.build([entry("en", "changed")], ["en", "fr"])
        self.assertEqual(self.gloss("fr"), "cat")
        self.assertEqual(self.gloss("en"), "conversation")

    def test_bad_json_after_batch_insert_rolls_back(self):
        with gzip.open(self.dump, "wt") as dump:
            dump.write((json.dumps(entry("fr", "changed")) + "\n") * 10001)
            dump.write("{")
        with self.assertRaises(json.JSONDecodeError):
            offline.build(self.dump, self.db)
        self.assertEqual(self.gloss("fr"), "cat")
        self.assertEqual(self.gloss("en"), "conversation")

    def test_tsv_round_trip(self):
        path = self.root / "deck.tsv"
        fronts = ["<x>", 'say "hello"', "uno\tdos", "viajé"]
        answers = ["one\ntwo", "one\r\ntwo", '<ol><li>one\t"two"</li></ol>', "雪"]
        rows = [(front, answer, "source", "es") for front in fronts for answer in answers]
        cards.write_tsv(rows, path)
        with path.open(newline="", encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "#separator:tab")
            self.assertEqual(f.readline().strip(), "#html:true")
            exported = list(csv.reader(f, delimiter="\t"))
        escaped = ["&lt;x&gt;", "say &quot;hello&quot;", "uno\tdos", "viajé"]
        self.assertEqual(exported, [[front, answer, "source"] for front in escaped for answer in answers])

    def test_multilingual_chat_export_and_removal(self):
        with patch.object(tools, "cards", {}), patch.object(tools, "offline_db", self.db), \
                patch.object(tools, "unsaved", False), patch.object(tools, "legacy_guid_lang", "fr"):
            for lang in ("fr", "en", "fr"):
                tools.lookup_words.call({"words": ["chat"], "lang": lang})
            self.assertEqual(tools.list_words.call({}), "2 word(s): chat (fr), chat (en)")
            self.assertIn("Specify a language", tools.remove_words.call({"words": ["chat"]}))
            previous = os.getcwd()
            self.addCleanup(os.chdir, previous)
            os.chdir(self.root)
            tools.save_deck.call({"deck_name": "Mixed", "filename": "mixed.apkg", "reverse": True})
            with zipfile.ZipFile("mixed.apkg") as package:
                package.extract("collection.anki2", self.root)
            db = sqlite3.connect(self.root / "collection.anki2")
            self.addCleanup(db.close)
            notes = dict(db.execute("SELECT guid, flds FROM notes"))
            self.assertEqual(len(notes), 2)
            self.assertIn("cat", notes[genanki.guid_for("Mixed", "chat")])
            self.assertIn("conversation", notes[genanki.guid_for("Mixed", "chat", "en")])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 4)
            self.assertFalse(tools.unsaved)
            tools.remove_words.call({"words": ["chat"], "lang": "fr"})
            self.assertEqual(tools.list_words.call({}), "1 word(s): chat (en)")
            tools.remove_words.call({"words": ["chat"]})
            self.assertTrue(tools.unsaved)
            self.assertEqual(tools.list_words.call({}), "The deck is empty.")


class ChatLoopTests(unittest.TestCase):
    """app.main() survives failed turns and tells the AI about deck changes it missed."""

    def run_chat(self, inputs, turns):
        """Run main() with scripted user input; `turns` are fake run_turn functions, one per message."""
        seen = []  # copies of the history each turn was sent
        turns = iter(turns)

        def run_turn(client, model, messages, *tool_settings):
            seen.append([dict(m) for m in messages])
            next(turns)(messages)

        env = {"ANTHROPIC_API_KEY": "sk-ant-test"}
        with patch.object(tools, "cards", {}), patch.object(tools, "unsaved", False), \
                tempfile.TemporaryDirectory() as data_dir, patch.object(app, "DATA_DIR", data_dir), \
                patch.dict(os.environ, env, clear=True), \
                patch("sys.argv", ["chat", "--no-menu", "--no-draft", "--no-log"]), \
                patch.object(app.auth, "ENV_FILE", os.devnull), \
                patch("builtins.input", side_effect=[*inputs, EOFError]), \
                patch.object(app, "make_client", return_value=(anthropic, None, run_turn)), \
                patch.object(app, "check_key", return_value=None), \
                patch("builtins.print"):
            app.main()
            return seen, dict(tools.cards)

    @staticmethod
    def add_card_then(exc):
        def turn(messages):
            tools.cards["chat", "fr"] = cards.CardEntry([("Noun", "cat", [])], "src")
            messages.append({"role": "assistant", "content": "partial"})
            raise exc
        return turn

    @staticmethod
    def reply(messages):
        messages.append({"role": "assistant", "content": "ok"})

    def test_unexpected_error_keeps_session_and_cards(self):
        seen, cards = self.run_chat(
            ["add chat", "next", "again"],
            [self.add_card_then(RuntimeError("disk full")), self.reply, self.reply])
        self.assertEqual(len(seen), 3)  # the session went on after the error
        self.assertIn(("chat", "fr"), cards)
        # The failed turn was dropped, and the next message reports the deck to the AI.
        self.assertEqual(len(seen[1]), 1)
        self.assertIn("interrupted", seen[1][0]["content"])
        self.assertIn("chat (fr)", seen[1][0]["content"])
        self.assertTrue(seen[1][0]["content"].endswith("next"))
        # The note is sent only once.
        self.assertEqual(seen[2][-1]["content"], "again")

    def test_keyboard_interrupt_mid_turn_reports_deck(self):
        seen, cards = self.run_chat(
            ["add chat", "next"], [self.add_card_then(KeyboardInterrupt()), self.reply])
        self.assertIn(("chat", "fr"), cards)
        self.assertIn("chat (fr)", seen[1][0]["content"])

    def test_failed_turn_without_deck_changes_adds_no_note(self):
        def fail(messages):
            raise RuntimeError("boom")
        seen, _ = self.run_chat(["hi", "next"], [fail, self.reply])
        self.assertEqual(seen[1], [{"role": "user", "content": "next"}])

    def test_note_survives_two_failures_in_a_row(self):
        def fail(messages):
            raise RuntimeError("boom")
        seen, _ = self.run_chat(
            ["add chat", "retry", "next"],
            [self.add_card_then(RuntimeError("x")), fail, self.reply])
        self.assertIn("chat (fr)", seen[2][0]["content"])
        self.assertTrue(seen[2][0]["content"].endswith("next"))

    def test_rejected_key_allows_local_save_and_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = os.getcwd()
            try:
                os.chdir(directory)
                Path("blocked.tsv").mkdir()
                error = anthropic.AuthenticationError("Rejected", response=Mock(status_code=401), body=None)
                seen, _ = self.run_chat(
                    ["add chat", "/save blocked.tsv", "/save rescued deck.tsv", "quit"],
                    [self.add_card_then(error)])
                self.assertEqual(len(seen), 1)
                self.assertIn("<li>cat</li>", Path("rescued deck.tsv").read_text())
            finally:
                os.chdir(previous)

    def test_completed_save_survives_dropped_turn(self):
        def add(messages):
            tools.cards["chat", "fr"] = cards.CardEntry([("Noun", "cat", [])], "src")
            self.reply(messages)

        def save_then_fail(messages):
            tools.save_deck.call({"filename": "saved.tsv"})
            raise RuntimeError("connection lost")

        with patch.object(tools, "write_tsv") as writer:
            seen, _ = self.run_chat(["add", "save", "where?", "again"],
                                    [add, save_then_fail, self.reply, self.reply])
        writer.assert_called_once()
        self.assertIn(os.path.abspath("saved.tsv"), seen[2][-1]["content"])
        self.assertEqual(seen[3][-1]["content"], "again")

    def test_recovery_message_is_bounded_for_large_deck_and_long_words(self):
        def bulk_add(messages):
            for i in range(5000):
                tools.cards[str(i) + "x" * 500, "en"] = cards.CardEntry([("Noun", "definition", [])], "src")
            raise KeyboardInterrupt()

        seen, _ = self.run_chat(["add", "continue"], [bulk_add, self.reply])
        content = seen[1][-1]["content"]
        self.assertIn("5000 word(s)", content)
        self.assertLess(len(content), 400)


class OpenRouterTests(unittest.TestCase):

    def test_free_models_need_zero_price_and_tools(self):
        models = [
            {"id": "a:free", "pricing": {"prompt": "0", "completion": "0"},
             "supported_parameters": ["tools", "temperature"]},
            {"id": "no-tools:free", "pricing": {"prompt": "0", "completion": "0"},
             "supported_parameters": ["temperature"]},
            {"id": "paid", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
             "supported_parameters": ["tools"]},
            {"id": "odd-price", "pricing": {"prompt": "-1", "completion": "0"}, "supported_parameters": ["tools"]},
            {"id": "bad-price", "pricing": {"prompt": "n/a", "completion": "0"}, "supported_parameters": ["tools"]},
            {"id": "missing-fields"},
            {"id": "openrouter/free", "pricing": {"prompt": "0", "completion": "0"},
             "supported_parameters": ["tools"]},
        ]
        from wikt2anki.chat.models import openrouter_models
        client = Mock()
        client.get.side_effect = [{"data": {"is_free_tier": True}}, {"data": models}]
        self.assertEqual([value for _, value in openrouter_models(client)],
                         ["a:free", "openrouter/free"])

    def test_free_requests_left(self):
        client = Mock()
        client.get.return_value = {"data": {"free_model_daily_requests":
                                            {"used": 8, "limit": 50, "remaining": 42}}}
        self.assertEqual(providers.openrouter_free_requests(client), "42 of 50")
        client.get.return_value = {"data": {}}  # field missing: show nothing, don't fail
        self.assertIsNone(providers.openrouter_free_requests(client))
        client.get.side_effect = RuntimeError("offline")
        self.assertIsNone(providers.openrouter_free_requests(client))


class ChatUsabilityTests(OfflineDB, unittest.TestCase):
    """Missing offline languages, compact tool results and the /commands."""

    def online(self, word, lang, max_defs=3, session=None):
        return [("Interjection", f"{word} in English", []), ("Noun", "another sense", [])]

    def test_language_missing_offline_is_looked_up_online(self):
        with patch.object(tools, "cards", {}), patch.object(tools, "offline_db", self.db), \
                patch.object(tools, "fetch_definitions", side_effect=self.online) as online, \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print"):
            result = tools.lookup_words.call({"words": ["hola"], "lang": "es"})
            self.assertIn("'es' isn't in the offline database (it has: en, fr)", result)
            self.assertIn("hola: added. (Interjection) hola in English (+1 more)", result)
            self.assertIn(("hola", "es"), tools.cards)
            online.assert_called_once()
            # Languages that are in the database still use it, without going online.
            tools.lookup_words.call({"words": ["chat"], "lang": "fr"})
            online.assert_called_once()
            self.assertIn(("chat", "fr"), tools.cards)

    def test_brief_shortens_long_definitions(self):
        text = tools.brief([("Noun", "x" * 200, []), ("Verb", "y", [])])
        self.assertLessEqual(len(text), 90 + len(" (+1 more)"))
        self.assertTrue(text.endswith("… (+1 more)"))
        self.assertEqual(tools.brief([("Noun", "cat", [])]), "(Noun) cat")

    def test_split_command_words(self):
        self.assertEqual(commands.split_command_words("es: hola, buenos días"),
                         ("es", ["hola", "buenos días"]))
        self.assertEqual(commands.split_command_words("hola gracias hola"), (None, ["hola", "gracias"]))
        words = self.root / "list.txt"
        words.write_text("# greetings\nhola\n\ngracias\n", encoding="utf-8")
        self.assertEqual(commands.split_command_words(f"fr: {words}"), ("fr", [str(words)]))
        self.assertEqual(commands.split_command_words(f"fr: {words}", allow_file=True),
                         ("fr", ["hola", "gracias"]))

    def test_commands_change_deck_without_ai_and_ai_is_told(self):
        seen = []

        def run_turn(client, model, messages, *tool_settings):
            seen.append([dict(m) for m in messages])
            messages.append({"role": "assistant", "content": "ok"})

        inputs = ["/add es: hola, gracias", "/remove gracias", "/list", "/nope", "what now?",
                  "and now?"]
        env = {"ANTHROPIC_API_KEY": "sk-ant-test"}
        with patch.object(tools, "cards", {}), patch.object(tools, "unsaved", False), \
                patch.object(tools, "offline_db", None), patch.object(tools, "last_lang", "en"), \
                patch.object(app, "DATA_DIR", self.root), \
                patch.dict(os.environ, env, clear=True), \
                patch("sys.argv", ["chat", "--no-menu", "--no-draft", "--no-log"]), \
                patch.object(app.auth, "ENV_FILE", os.devnull), \
                patch("builtins.input", side_effect=[*inputs, EOFError]), \
                patch.object(app, "make_client", return_value=(anthropic, None, run_turn)), \
                patch.object(app, "check_key", return_value=None), \
                patch.object(tools, "fetch_definitions", side_effect=self.online), \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print") as printed:
            app.main()
            self.assertEqual(list(tools.cards), [("hola", "es")])
        output = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("Added 2 of 2 word(s)", output)
        self.assertIn("1 word(s): hola (es)", output)
        self.assertIn("Unknown command /nope", output)
        self.assertEqual(len(seen), 2)  # only the two plain messages went to the AI
        self.assertIn("changed the deck with commands", seen[0][0]["content"])
        self.assertIn("hola (es)", seen[0][0]["content"])
        self.assertEqual(seen[1][-1]["content"], "and now?")  # the note is sent only once
