import csv
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openai

from wikt2anki.chat import app, commands, tools
from wikt2anki.chat.drafts import Draft
from wikt2anki.dictionary import wiktionary
from wikt2anki.dictionary.wiktionary import strip_html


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


class DraftTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = directory.name
        self.draft = Draft(self.folder)
        for name, value in [("draft", self.draft), ("cards", {}), ("unsaved", False),
                            ("last_export", None), ("recent_saves", []),
                            ("legacy_guid_lang", "es"), ("last_lang", "en"), ("offline_db", None)]:
            p = patch.object(tools, name, value)
            p.start()
            self.addCleanup(p.stop)

    def chat(self, inputs, turn=None):
        with patch.object(app, "DATA_DIR", self.folder), patch("builtins.print") as printed, \
                patch("builtins.input", side_effect=[*inputs, "quit"]):
            app.chat(openai, None, turn, "local", "test", [], "")
        return "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)

    def test_undo_redo_preserve_order_and_saved_state_across_draft_restore(self):
        for steps, expected, dirty in [
                (["/undo"], ["a", "b", "c"], False),
                (["/undo", "/list", "/redo"], ["b"], True),
                (["/undo", "/undo", "/redo"], ["a", "b", "c"], False),
                (["/undo", "/remove b", "/redo"], ["a", "c"], True)]:
            with self.subTest(steps=steps), patch.object(tools, "write_tsv"):
                tools.draft = Draft(self.folder)
                tools.cards.clear()
                tools.unsaved = False
                with patch.object(tools, "fetch_definitions", return_value=[("Noun", "letter", [])]), \
                        patch.object(tools, "fetch_many", side_effect=_fast_fetch_many):
                    self.chat(["/add en: a b c", "/save test.tsv", "/remove a c", *steps])
                restored, _, _, unsaved = Draft(self.folder).restore(tools.draft.id)
                self.assertEqual(list(restored), [(w, "en") for w in expected])
                self.assertEqual(list(restored.items()), list(tools.cards.items()))
                self.assertEqual((unsaved, tools.unsaved), (dirty, dirty))

    def test_undo_groups_all_tools_in_a_failed_turn_and_informs_next_turn(self):
        seen = []
        def turn(client, model, messages, *args):
            seen.append(messages[-1]["content"])
            if len(seen) == 1:
                tools.create_cards.call({"entries": [{"front": "a", "back": "b"}]})
                tools.create_cards.call({"entries": [{"front": "c", "back": "d"}]})
                raise KeyboardInterrupt

        self.chat(["start", "/undo", "check", "/redo", "again"], turn)
        self.assertIn("Current deck: 0 word(s)", seen[1])
        self.assertIn("Current deck: 2 word(s)", seen[2])
        self.assertEqual(list(tools.cards), [("a", "en"), ("c", "en")])

    def test_undo_compares_with_the_export_even_when_a_turn_kept_editing(self):
        def turn(*args):
            tools.create_cards.call({"entries": [{"front": "second", "back": "2"}]})
            tools.save_deck.call({"filename": "saved.tsv"})
            tools.create_cards.call({"entries": [{"front": "third", "back": "3"}]})

        with patch.object(tools, "write_tsv"):
            self.chat(["/card first | 1", "/save saved.tsv", "add more", "/undo"], turn)
        self.assertEqual(list(tools.cards), [("first", "en")])
        self.assertTrue(tools.unsaved)
        self.assertTrue(Draft(self.folder).restore(tools.draft.id)[3])

    def test_history_is_session_local_and_bad_commands_do_not_consume_it(self):
        output = self.chat(["/card fr: salut | hi", "/card invalid", "/card a | ",
                            "/undo extra", "/undo", "/undo", "/redo"])
        self.assertIn("Usage: /card", output)
        self.assertIn("Nothing to undo", output)
        self.assertEqual(list(tools.cards), [("salut", "fr")])
        self.assertIn("Nothing to undo", self.chat(["/undo"]))
        self.assertEqual(list(tools.cards), [("salut", "fr")])

    def test_history_limit_applies_to_edits_only_without_drafts(self):
        tools.draft = None
        commands = [text for i in range(21) for text in (f"/card Q{i} | answer", "/preview")]
        output = self.chat(commands + ["/undo"] * 21)
        self.assertEqual(list(tools.cards), [("Q0", "en")])
        self.assertEqual(output.count("Nothing to undo"), 1)
        self.assertFalse(self.draft.path.exists())

    def test_interrupt_resume_edit_export_and_remove(self):
        defs = [("Noun", "bank", []), ("Noun", "bench", ["a bench"])]

        def lookup(word, *args, **kwargs):
            if word == "cama":
                raise KeyboardInterrupt
            return defs

        with patch.object(tools, "fetch_definitions", side_effect=lookup), \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print"):
            commands.run_command("/add es: banco, cama")
            commands.run_command("/keep banco 2")
            tools.cards.clear()
            args = SimpleNamespace(no_draft=False, resume="", legacy_guid_lang=None)
            with patch.object(app, "DATA_DIR", self.folder), patch("builtins.input") as prompt:
                tools.draft = app.start_draft(args, False)
            prompt.assert_not_called()
            self.assertEqual(tools.cards["banco", "es"].included_definitions(), [defs[1]])
            self.assertEqual((tools.last_lang, tools.legacy_guid_lang, tools.unsaved), ("es", "es", True))
            with patch.object(tools, "write_tsv"):
                commands.run_command("/save selected.tsv")
            self.assertFalse(self.draft.restore(tools.draft.id)[3])
            commands.run_command("/remove banco")
            self.assertEqual(self.draft.restore(tools.draft.id)[0], {})

    def test_large_custom_deck_survives_retried_batches_and_resume(self):
        # Keep each requested inflection as a separate card even across a batch retry.
        fronts = ["viajar", "viajé", "viajaste", "viajando"] + [f"Pregunta {i}" for i in range(2102)]
        entries = [{"front": front, "back": f"Respuesta {i}"} for i, front in enumerate(fronts)]
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.folder)
        with patch("builtins.print"):
            for offset in range(0, len(entries), 50):
                batch = {"entries": entries[offset:offset + 50], "lang": "es"}
                tools.create_cards.call(batch)
                tools.create_cards.call(batch)
            tools.cards.clear()
            restored, _, _, dirty = Draft(self.folder).restore(self.draft.id)
            self.assertTrue(dirty)
            tools.cards.update(restored)
            tools.save_deck.call({"filename": "deck.tsv"})
        self.assertEqual(list(restored), [(front, "es") for front in fronts])
        with open("deck.tsv", encoding="utf-8", newline="") as exported:
            next(exported)  # separator directive
            next(exported)  # HTML directive
            rows = list(csv.reader(exported, delimiter="\t"))
        self.assertEqual([row[0] for row in rows], fronts)
        self.assertEqual([strip_html(row[1]) for row in rows], [entry["back"] for entry in entries])

    def test_two_resumes_fork_and_invalid_drafts_remain_on_disk(self):
        entry = tools.CardEntry([("Noun", "cat", [])], "src")
        cards = {("chat", "fr"): entry}
        self.draft.save(cards, cards, "fr", "en", True)
        another = Draft(self.folder)
        another.restore(self.draft.id)
        self.draft.save({}, cards, "fr", "en", True)
        another.save(cards, (), "fr", "en", False)
        self.assertNotEqual(self.draft.id, another.id)
        self.assertEqual(self.draft.restore(self.draft.id)[0], {})
        self.assertEqual(another.restore(another.id)[0], cards)
        with closing(sqlite3.connect(another.path)) as db, db:
            db.execute("UPDATE drafts SET version=99 WHERE id=?", (another.id,))
        with self.assertRaisesRegex(ValueError, "unsupported draft version"):
            another.restore(another.id)
        self.assertTrue(another.path.exists())

    def test_failed_checkpoint_is_retried_as_a_full_snapshot(self):
        entry = tools.CardEntry([("Noun", "cat", [])], "src")
        tools.cards["cat", "en"] = entry
        tools.checkpoint(tools.cards)
        tools.cards["chat", "fr"] = entry
        with patch.object(self.draft, "save", side_effect=sqlite3.OperationalError("disk full")), \
                patch("sys.stderr"):
            tools.checkpoint([("chat", "fr")])
        tools.checkpoint()
        self.assertEqual(self.draft.restore(self.draft.id)[0], tools.cards)

    def test_offline_batches_restore_every_completed_word_even_on_interrupt(self):
        tools.offline_db = "test.db"
        words = [f"word{i}" for i in range(205)]
        for stop in (1, 99, 100, 101, 204, 205):
            def lookup(word, *args, **kwargs):
                if word == f"word{stop}":
                    raise KeyboardInterrupt
                return [("Noun", word, [])]

            tools.cards.clear()
            tools.draft = Draft(self.folder)
            with self.subTest(stop=stop), patch.object(tools.offline, "languages", return_value=["en"]), \
                    patch.object(tools.offline, "fetch_definitions", side_effect=lookup), \
                    patch("builtins.print"):
                commands.run_command("/add " + ", ".join(words))
                restored, _, _, dirty = Draft(self.folder).restore(tools.draft.id)
                self.assertTrue(dirty)
                self.assertEqual(list(restored), [(w, "en") for w in words[:stop]])
                self.assertEqual(restored, tools.cards)
                self.assertLessEqual(tools.draft.revision, (stop + 99) // 100)

    def test_corrupt_metadata_is_rejected_before_resuming(self):
        entry = tools.CardEntry([("Noun", "cat", [])], "src")
        cards = {("chat", "fr"): entry}
        self.draft.save(cards, cards, "fr", "en", True)
        for table, column, value in [("drafts", "revision", "broken"), ("drafts", "lang", None),
                                     ("drafts", "dirty", 8), ("cards", "word", None),
                                     ("cards", "lang", b"invalid")]:
            with self.subTest(column=column), closing(sqlite3.connect(self.draft.path)) as db:
                original = db.execute(f"SELECT {column} FROM {table}").fetchone()[0]
                db.execute(f"UPDATE {table} SET {column}=?", (value,))
                db.commit()
                try:
                    with self.assertRaises(ValueError):
                        Draft(self.folder).restore(self.draft.id)
                finally:
                    db.execute(f"UPDATE {table} SET {column}=?", (original,))
                    db.commit()
