import sqlite3
import tempfile
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from wikt2anki.chat import app, commands, tools
from wikt2anki.chat.drafts import Draft


class DraftTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = directory.name
        self.draft = Draft(self.folder)
        for name, value in [("draft", self.draft), ("cards", {}), ("unsaved", False),
                            ("legacy_guid_lang", "es"), ("last_lang", "en"), ("offline_db", None)]:
            p = patch.object(tools, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_interrupt_resume_edit_export_and_remove(self):
        defs = [("Noun", "bank", []), ("Noun", "bench", ["a bench"])]
        with patch.object(tools, "fetch_definitions", side_effect=[defs, KeyboardInterrupt]), \
                patch("time.sleep"), patch("builtins.print"):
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
