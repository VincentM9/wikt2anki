"""Framework-free unit and property tests for wikt2anki.gui.model."""

import contextvars
import html
import random
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from wikt2anki import ui
from wikt2anki.cards import CARD_CSS, CUSTOM_CARD_SOURCE, CardEntry
from wikt2anki.chat import drafts, tools
from wikt2anki.gui.model import GuiFrontend, GuiModel, SessionGuard, build_card_preview_html


def _entry(word, pos="noun", gloss=None, examples=(), source=None, selected=()):
    return CardEntry(
        definitions=[(pos, gloss or f"meaning of {word}", list(examples))],
        source=source or f"https://en.wiktionary.org/wiki/{word}",
        selected=selected,
    )


class SessionGuardTests(unittest.TestCase):
    def test_single_client_acquisition_and_release(self):
        guard = SessionGuard()
        self.assertTrue(guard.try_acquire("c1"))
        self.assertTrue(guard.try_acquire("c1"))  # idempotent for owner
        self.assertFalse(guard.try_acquire("c2"))
        self.assertTrue(guard.is_held_by_other("c2"))
        self.assertFalse(guard.is_held_by_other("c1"))
        guard.release("c2")  # non-owner cannot release
        self.assertFalse(guard.try_acquire("c2"))
        guard.release("c1")
        self.assertTrue(guard.try_acquire("c2"))

    def test_claim_newest_wins_and_displaces_previous(self):
        guard = SessionGuard()
        displaced = []
        observed_owner_during_cb = []

        def on_displaced(label):
            def _cb():
                displaced.append(label)
                # Callback must run outside the lock so guard.owner is readable.
                observed_owner_during_cb.append(guard.owner)
            return _cb

        self.assertIsNone(guard.claim("c1", on_displaced=on_displaced("c1")))
        self.assertEqual(guard.owner, "c1")
        self.assertTrue(guard.is_owner("c1"))

        # Re-claiming by the same client must not displace itself.
        self.assertIsNone(guard.claim("c1", on_displaced=on_displaced("c1-again")))
        self.assertEqual(displaced, [])

        # A newer client takes over and displaces c1 (calling c1's latest callback).
        self.assertEqual(guard.claim("c2", on_displaced=on_displaced("c2")), "c1")
        self.assertEqual(guard.owner, "c2")
        self.assertFalse(guard.is_owner("c1"))
        self.assertTrue(guard.is_owner("c2"))
        self.assertEqual(displaced, ["c1-again"])
        self.assertEqual(observed_owner_during_cb, ["c2"])

        # Releasing the displaced client must not clear the new owner.
        guard.release("c1")
        self.assertEqual(guard.owner, "c2")

        # Releasing the current owner frees the guard without firing its displaced callback.
        guard.release("c2")
        self.assertIsNone(guard.owner)
        self.assertEqual(displaced, ["c1-again"])

    def test_property_claim_and_release_sequence(self):
        rng = random.Random(20261219)
        guard = SessionGuard()
        expected_owner = None
        displaced_events = []
        clients = ["c1", "c2", "c3", "c4"]

        for step in range(80):
            cid = rng.choice(clients)
            action = rng.choice(["claim", "release"])
            if action == "claim":
                def make_cb(target):
                    return lambda: displaced_events.append(target)

                prev = guard.claim(cid, on_displaced=make_cb(cid))
                if expected_owner is not None and expected_owner != cid:
                    self.assertEqual(prev, expected_owner)
                    self.assertEqual(displaced_events[-1], expected_owner)
                else:
                    self.assertIsNone(prev)
                expected_owner = cid
            else:
                guard.release(cid)
                if expected_owner == cid:
                    expected_owner = None

            with self.subTest(step=step, action=action, cid=cid):
                self.assertEqual(guard.owner, expected_owner)
                for other in clients:
                    self.assertEqual(guard.is_owner(other), other == expected_owner)


class GuiFrontendTests(unittest.TestCase):
    def test_ask_choose_confirm_choose_many_resolve_and_cancel(self):
        received = []
        fe = GuiFrontend(on_request=received.append)

        def call_in_worker(fn, *args, **kwargs):
            box = {}

            def run():
                with ui.frontend(fe):
                    box["value"] = fn(*args, **kwargs)

            t = threading.Thread(target=run)
            t.start()
            return t, box

        # ask -> resolved
        t, box = call_in_worker(ui.ask, "Enter word:", default="hola")
        self.assertTrue(fe.wait_for_pending(timeout=2))
        req = received.pop()
        self.assertEqual(req.kind, "ask")
        self.assertEqual(req.default, "hola")
        fe.resolve(req.id, "gracias")
        t.join(timeout=2)
        self.assertEqual(box["value"], "gracias")

        # ask -> cancelled returns None
        t, box = call_in_worker(ui.ask, "Enter word:", default="hola")
        self.assertTrue(fe.wait_for_pending(timeout=2))
        req = received.pop()
        fe.cancel(req.id)
        t.join(timeout=2)
        self.assertIsNone(box["value"])

        # choose -> resolved index
        t, box = call_in_worker(ui.choose, "Pick one:", ["a", "b", "c"])
        self.assertTrue(fe.wait_for_pending(timeout=2))
        req = received.pop()
        self.assertEqual(req.kind, "choose")
        self.assertEqual(req.options, ["a", "b", "c"])
        fe.resolve(req.id, 1)
        t.join(timeout=2)
        self.assertEqual(box["value"], 1)

        # confirm -> resolved bool / cancel returns False
        t, box = call_in_worker(ui.confirm, "Delete?", default=False)
        self.assertTrue(fe.wait_for_pending(timeout=2))
        req = received.pop()
        self.assertEqual(req.kind, "confirm")
        fe.resolve(req.id, True)
        t.join(timeout=2)
        self.assertIs(box["value"], True)

        t, box = call_in_worker(ui.confirm, "Delete?", default=True)
        self.assertTrue(fe.wait_for_pending(timeout=2))
        req = received.pop()
        fe.cancel(req.id)
        t.join(timeout=2)
        self.assertIs(box["value"], False)

        # choose_many -> resolved list
        t, box = call_in_worker(ui.choose_many, "Pick many:", ["x", "y", "z"], page_size=10)
        self.assertTrue(fe.wait_for_pending(timeout=2))
        req = received.pop()
        self.assertEqual(req.kind, "choose_many")
        fe.resolve(req.id, [0, 2])
        t.join(timeout=2)
        self.assertEqual(box["value"], [0, 2])

    def test_cancel_all_unblocks_waiting_worker(self):
        received = []
        fe = GuiFrontend(on_request=received.append)
        box = {}

        def run():
            with ui.frontend(fe):
                box["value"] = ui.ask("Prompt:")

        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(fe.wait_for_pending(timeout=2))
        fe.cancel_all()
        t.join(timeout=2)
        self.assertFalse(t.is_alive())
        self.assertIsNone(box["value"])


class GuiModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        tools.cards.clear()
        tools.last_lang = "en"
        tools.legacy_guid_lang = "en"
        tools.unsaved = False
        tools.last_export = None
        tools.recent_saves.clear()
        tools.offline_db = None
        tools.draft = None
        self.env_file = self.data_dir / ".env"
        self.model = GuiModel(data_dir=self.data_dir, env_file=self.env_file, no_log=True)

    def tearDown(self):
        self.model.end_session()
        tools.cards.clear()
        tools.unsaved = False
        tools.last_export = None
        tools.recent_saves.clear()
        tools.offline_db = None
        tools.draft = None

    def test_title_and_status_reflect_state(self):
        self.assertEqual(self.model.window_title(), "Unsaved Deck - wikt2anki")
        status = self.model.status_parts()
        self.assertEqual(status["cards"], "0 cards")
        self.assertEqual(status["unsaved"], "")  # HIG: leave blank when clean
        self.assertEqual(status["dictionary"], "Online")
        self.assertEqual(status["ai"], "Commands only")

        tools.cards[("hola", "es")] = _entry("hola", gloss="hello")
        tools.unsaved = True
        self.assertEqual(self.model.window_title(), "*Unsaved Deck - wikt2anki")
        self.assertEqual(self.model.status_parts()["cards"], "1 card")
        self.assertEqual(self.model.status_parts()["unsaved"], "Unsaved")

        self.model.deck_name = "Spanish Basics"
        self.assertEqual(self.model.window_title(), "*Spanish Basics - wikt2anki")
        tools.unsaved = False
        self.assertEqual(self.model.window_title(), "Spanish Basics - wikt2anki")

    def test_deck_rows_selection_and_preview_html(self):
        tools.cards[("hola", "es")] = _entry("hola", pos="intj", gloss="hello", examples=["¡Hola!"])
        tools.cards[("casa", "es")] = _entry("casa", pos="noun", gloss="house")
        rows = self.model.deck_rows()
        self.assertEqual([r["word"] for r in rows], ["hola", "casa"])
        self.assertEqual([r["lang"] for r in rows], ["es", "es"])
        self.assertEqual(rows[0]["meanings"], "1")

        self.assertIsNone(self.model.selected_key)
        self.assertIn("No card selected", self.model.preview_html())

        self.model.select_key(("hola", "es"))
        front_doc = self.model.preview_html(reverse=False)
        self.assertIn(CARD_CSS.strip()[:40], front_doc)
        self.assertIn("hola", front_doc)
        self.assertIn("hello", front_doc)
        self.assertIn("¡Hola!", front_doc)
        self.assertIn("Wiktionary", front_doc)

        rev_doc = self.model.preview_html(reverse=True)
        self.assertIn("reverse-question", rev_doc)
        self.assertIn("hello", rev_doc)

        # Escapes HTML safely for custom cards.
        tools.cards[("<tag>", "en")] = CardEntry(
            [("Answer", "<script>alert(1)</script>", [])], CUSTOM_CARD_SOURCE
        )
        custom_doc = build_card_preview_html(("<tag>", "en"), tools.cards[("<tag>", "en")])
        self.assertNotIn("<script>alert(1)</script>", custom_doc)
        self.assertIn(html.escape("<script>alert(1)</script>"), custom_doc)

    def test_commands_capture_output_and_undo_redo(self):
        router_out = ui.OutputRouter.install("stdout")
        router_err = ui.OutputRouter.install("stderr")
        try:
            self.assertFalse(self.model.can_undo())
            self.assertFalse(self.model.can_redo())

            self.model.handle_input("/card es: buenos días | good morning")
            self.assertIn(("buenos días", "es"), tools.cards)
            self.assertTrue(self.model.can_undo())
            self.assertFalse(self.model.can_redo())
            self.assertTrue(any("Added 1 custom card" in m.text for m in self.model.messages))

            # Plain text in commands-only mode reports guidance.
            self.model.handle_input("give me 10 french words")
            self.assertTrue(any("Commands only" in m.text for m in self.model.messages))

            self.model.select_key(("buenos días", "es"))
            self.model.undo()
            self.assertEqual(len(tools.cards), 0)
            self.assertIsNone(self.model.selected_key)
            self.assertFalse(self.model.can_undo())
            self.assertTrue(self.model.can_redo())

            self.model.redo()
            self.assertIn(("buenos días", "es"), tools.cards)
            self.assertTrue(self.model.can_undo())

            self.model.select_key(("buenos días", "es"))
            self.model.remove_selected()
            self.assertEqual(len(tools.cards), 0)
            self.assertTrue(self.model.can_undo())

            self.model.undo()
            self.assertIn(("buenos días", "es"), tools.cards)
        finally:
            router_out.uninstall()
            router_err.uninstall()

    def test_save_and_export_in_temp_dir(self):
        import os
        router_out = ui.OutputRouter.install("stdout")
        router_err = ui.OutputRouter.install("stderr")
        try:
            self.model.handle_input("/card es: gracias | thank you")
            out_tsv = self.data_dir / "deck.tsv"
            out_apkg = self.data_dir / "deck.apkg"
            orig_cwd = os.getcwd()
            os.chdir(self.data_dir)
            try:
                self.model.export_tsv(out_tsv.name)
                self.assertTrue(out_tsv.is_file())
                self.assertFalse(tools.unsaved)
                self.model.handle_input("/card es: agua | water")
                self.assertTrue(tools.unsaved)
                self.model.save_apkg(out_apkg.name, deck_name="My Deck", reverse=True)
                self.assertTrue(out_apkg.is_file())
                self.assertFalse(tools.unsaved)
                self.assertEqual(self.model.deck_name, "My Deck")
            finally:
                os.chdir(orig_cwd)
        finally:
            router_out.uninstall()
            router_err.uninstall()

    def test_draft_offer_and_resume(self):
        # Create a saved draft
        d = drafts.Draft(self.data_dir)
        entry = _entry("libro", gloss="book")
        d.save({("libro", "es"): entry}, [("libro", "es")], "es", "en", True)

        self.model.start_session()
        latest = self.model.latest_draft()
        self.assertIsNotNone(latest)
        self.assertEqual(latest[0], d.id)
        self.assertTrue(self.model.resume_draft(latest[0]))
        self.assertIn(("libro", "es"), tools.cards)
        self.assertTrue(tools.unsaved)
        self.assertEqual(self.model.deck_rows()[0]["word"], "libro")

    def test_preferences_configure_ai_and_save_key(self):
        fake_client = NS(api_key="sk-ant-test-key-123456", models=NS(list=lambda: []))
        fake_api = NS(
            AuthenticationError=RuntimeError,
            RateLimitError=RuntimeError,
            NotFoundError=RuntimeError,
            APIStatusError=RuntimeError,
            APIConnectionError=RuntimeError,
        )
        fake_turn = lambda *a, **k: print("ai> Hello from mock!")
        with patch("wikt2anki.gui.model.providers.make_client",
                   return_value=(fake_api, fake_client, fake_turn)), \
                patch("wikt2anki.gui.model.providers.check_key", return_value=None):
            err = self.model.configure_ai("claude", model="claude-test", api_key="sk-ant-test-key-123456")
        self.assertIsNone(err)
        self.assertTrue(self.model.ai_configured)
        self.assertIn("claude-test", self.model.status_parts()["ai"])
        self.assertIn("ANTHROPIC_API_KEY=sk-ant-test-key-123456", self.env_file.read_text())

        router_out = ui.OutputRouter.install("stdout")
        try:
            self.model.handle_input("hello ai")
        finally:
            router_out.uninstall()
        self.assertTrue(any("Hello from mock!" in m.text for m in self.model.messages))

    def test_property_random_edit_sequences_preserve_order_and_invariants(self):
        rng = random.Random(20261218)
        router_out = ui.OutputRouter.install("stdout")
        router_err = ui.OutputRouter.install("stderr")
        try:
            vocab = [
                ("es", "uno"), ("es", "dos"), ("es", "tres"), ("fr", "bonjour"),
                ("de", "Haus"), ("es", "casa"), ("fr", "merci"), ("en", "book"),
            ]
            for step in range(80):
                action = rng.choice(["add", "remove", "undo", "redo", "select"])
                if action == "add":
                    lang, word = rng.choice(vocab)
                    self.model.handle_input(f"/card {lang}: {word} | def-{word}-{step}")
                elif action == "remove":
                    if tools.cards:
                        key = rng.choice(list(tools.cards))
                        self.model.select_key(key)
                        self.model.remove_selected()
                    else:
                        self.model.remove_selected()
                elif action == "undo":
                    self.model.undo()
                elif action == "redo":
                    self.model.redo()
                elif action == "select" and tools.cards:
                    self.model.select_key(rng.choice(list(tools.cards)))

                with self.subTest(step=step, action=action):
                    rows = self.model.deck_rows()
                    self.assertEqual([r["key"] for r in rows], list(tools.cards.keys()))
                    expected_count = f"{len(tools.cards)} card" + ("" if len(tools.cards) == 1 else "s")
                    self.assertEqual(self.model.status_parts()["cards"], expected_count)
                    title = self.model.window_title()
                    self.assertEqual(title.startswith("*"), bool(tools.unsaved))
                    self.assertTrue(title.endswith(" - wikt2anki"))
                    if self.model.selected_key is not None:
                        self.assertIn(self.model.selected_key, tools.cards)
        finally:
            router_out.uninstall()
            router_err.uninstall()

    def test_contextvars_captured_on_worker_thread(self):
        router_out = ui.OutputRouter.install("stdout")
        try:
            ctx = contextvars.copy_context()
            fe = self.model.frontend
            seen = []
            fe.on_request = lambda req: (seen.append(req), fe.resolve(req.id, "from-dialog"))

            def worker():
                with ui.frontend(fe), ui.capture_output(lambda chunk: seen.append(chunk)):
                    print("hello-worker")
                    ans = ui.ask("Q?")
                    seen.append(f"ANS={ans}")

            t = threading.Thread(target=ctx.run, args=(worker,))
            t.start()
            t.join(timeout=2)
            self.assertIn("hello-worker", seen)
            self.assertIn("ANS=from-dialog", seen)
        finally:
            router_out.uninstall()

    def test_new_deck_resets_state_and_selection(self):
        router_out = ui.OutputRouter.install("stdout")
        try:
            self.model.handle_input("/card es: sol | sun")
            self.model.select_key(("sol", "es"))
            self.model.deck_name = "Solar"
            self.model.new_deck()
            self.assertEqual(len(tools.cards), 0)
            self.assertFalse(tools.unsaved)
            self.assertEqual(self.model.deck_name, "Unsaved Deck")
            self.assertIsNone(self.model.selected_key)
            self.assertFalse(self.model.can_undo())
            self.assertFalse(self.model.can_redo())
        finally:
            router_out.uninstall()

    def test_end_session_from_different_thread_closes_cleanly(self):
        self.model.start_session()
        errors = []

        def closer():
            try:
                self.model.end_session()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=closer)
        t.start()
        t.join(timeout=2)
        self.assertEqual(errors, [])
        self.assertIsNone(tools.draft)
        self.assertIsNone(tools.last_export)


if __name__ == "__main__":
    unittest.main()


class SqliteConnectionTests(unittest.TestCase):
    def test_list_saved_drafts_closes_its_connection(self):
        import sqlite3
        from wikt2anki.gui import model

        opened = []
        real_connect = sqlite3.connect

        def tracking_connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            opened.append(connection)
            return connection

        with tempfile.TemporaryDirectory() as folder:
            draft = drafts.Draft(folder)
            draft.save({("hola", "es"): _entry("hola")}, [("hola", "es")], "es", "en", True)
            with patch.object(model.sqlite3, "connect", tracking_connect):
                rows = model.list_saved_drafts(folder)
            self.assertEqual(len(rows), 1)
            self.assertEqual(len(opened), 1)
            with self.assertRaises(sqlite3.ProgrammingError):  # closed connections reject queries
                opened[0].execute("SELECT 1")

    def test_no_sqlite_connection_is_left_open_by_a_with_block(self):
        # `with sqlite3.connect(...)` commits but doesn't close, which locks files on Windows.
        import re
        root = Path(__file__).resolve().parent.parent
        pattern = re.compile(r"with\s+sqlite3\.connect\(")
        offenders = [
            f"{path.relative_to(root)}:{number}"
            for folder in ("wikt2anki", "tests")
            for path in sorted((root / folder).rglob("*.py"))
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if pattern.search(line) and not line.lstrip().startswith("#")
        ]
        self.assertEqual(offenders, [])
