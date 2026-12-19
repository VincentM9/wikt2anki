"""Integration tests for wikt2anki.gui.app (skipped if nicegui is unavailable)."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from nicegui import core
    from nicegui.client import Client
    from nicegui.page import page
    HAS_NICEGUI = True
except ImportError:
    HAS_NICEGUI = False

from wikt2anki.chat import tools


def _ensure_nicegui_config():
    core.app.config.add_run_config(
        reload=False,
        title="Test",
        viewport="",
        favicon=None,
        dark=False,
        language=None,
        binding_refresh_interval=0.1,
        reconnect_timeout=3.0,
        message_history_length=1000,
        tailwind=True,
        unocss=None,
        prod_js=True,
        show_welcome_message=False,
        markdown=False,
    )


def _element_texts(client) -> list[str]:
    return [str(getattr(el, "text", "")) for el in client.elements.values() if getattr(el, "text", None)]


@unittest.skipUnless(HAS_NICEGUI, "nicegui is not installed")
class GuiAppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        tools.cards.clear()
        tools.unsaved = False
        tools.last_export = None
        tools.recent_saves.clear()
        tools.offline_db = None
        tools.draft = None
        _ensure_nicegui_config()

    def tearDown(self):
        tools.cards.clear()
        tools.unsaved = False
        tools.last_export = None
        tools.recent_saves.clear()
        tools.offline_db = None
        tools.draft = None

    def test_page_builds_sandboxes_preview_and_guards_single_client(self):
        from wikt2anki.gui.app import create_root_page
        from wikt2anki.gui.model import GuiModel, SessionGuard

        guard = SessionGuard()

        def factory():
            return GuiModel(
                data_dir=self.data_dir,
                env_file=self.data_dir / ".env",
                no_log=True,
                no_draft=True,
            )

        root = create_root_page(factory, guard)

        c1 = Client(page("/gui-test-1"))
        try:
            with c1:
                root()
            texts = _element_texts(c1)
            for label in ("Deck", "Edit", "View", "Help", "Card Preview", "Conversation", "Commands only"):
                self.assertIn(label, texts)
            # Rendering without a websocket must not claim the session (see the newest-wins test).
            self.assertIsNone(guard.owner)
            self.assertEqual(c1.title, "Unsaved Deck - wikt2anki")

            # Preview iframe must be sandboxed and carry CARD_CSS inside srcdoc, never page CSS.
            iframes = [el for el in c1.elements.values() if el.tag == "iframe"]
            self.assertEqual(len(iframes), 1)
            self.assertEqual(iframes[0].props.get("sandbox"), "")
            self.assertIn(".definitions ol, ol", iframes[0].props.get("srcdoc", ""))
            self.assertNotIn(".definitions ol, ol", c1._head_html)

            # A second render without a socket also gets the full window, not the blocked page.
            c2 = Client(page("/gui-test-2"))
            try:
                with c2:
                    root()
                texts2 = _element_texts(c2)
                self.assertIn("Card Preview", texts2)
                self.assertFalse(any("already open in another window" in t for t in texts2))
                self.assertIsNone(guard.owner)
            finally:
                c2.delete()
        finally:
            c1.delete()

        # Deleting rendered windows leaves the session unclaimed for the next one.
        self.assertIsNone(guard.owner)
        c3 = Client(page("/gui-test-3"))
        try:
            with c3:
                root()
            self.assertIsNone(guard.owner)
            self.assertIn("Card Preview", _element_texts(c3))
        finally:
            c3.delete()
        self.assertIsNone(guard.owner)

    def test_native_unavailable_on_headless_linux(self):
        from wikt2anki.gui.app import check_native_available
        with patch("sys.platform", "linux"), patch.dict("os.environ", {}, clear=True):
            reason = check_native_available()
        self.assertIsNotNone(reason)
        self.assertIn("DISPLAY", reason)

    def _make_root(self, guard):
        from wikt2anki.gui.app import create_root_page
        from wikt2anki.gui.model import GuiModel

        def factory():
            return GuiModel(
                data_dir=self.data_dir,
                env_file=self.data_dir / ".env",
                no_log=True,
                no_draft=True,
            )

        return create_root_page(factory, guard)

    def _fire_connect(self, client):
        for handler in list(client.connect_handlers):
            handler()

    def _fire_disconnect(self, client):
        for handler in list(client.disconnect_handlers):
            handler()

    def test_render_without_socket_does_not_claim_or_block(self):
        from wikt2anki.gui.model import SessionGuard

        guard = SessionGuard()
        root = self._make_root(guard)

        # Simulate plain HTTP GETs (curl, prefetch, closed tab) without any websocket.
        c1 = Client(page("/gui-nosock-1"))
        c2 = Client(page("/gui-nosock-2"))
        try:
            with c1:
                root()
            self.assertIsNone(guard.owner)
            self.assertIn("Card Preview", _element_texts(c1))
            self.assertFalse(any("already open in another window" in t for t in _element_texts(c1)))

            with c2:
                root()
            self.assertIsNone(guard.owner)
            self.assertIn("Card Preview", _element_texts(c2))
            self.assertFalse(any("already open in another window" in t for t in _element_texts(c2)))
        finally:
            c2.delete()
            c1.delete()

    def test_reload_works_newest_wins_and_disconnect_releases(self):
        from nicegui import ui
        from wikt2anki.gui.model import SessionGuard

        guard = SessionGuard()
        root = self._make_root(guard)

        c1 = Client(page("/gui-sock-1"))
        c2 = Client(page("/gui-sock-2"))
        c3 = Client(page("/gui-sock-3"))
        try:
            with c1:
                root()
            self.assertIsNone(guard.owner)
            self._fire_connect(c1)
            self.assertEqual(guard.owner, c1.id)
            c1_timers = [el for el in c1.elements.values() if isinstance(el, ui.timer)]
            self.assertTrue(c1_timers and all(t.active for t in c1_timers))

            # Rendering a reload/second tab BEFORE its socket connects must not disturb c1.
            with c2:
                root()
            self.assertEqual(guard.owner, c1.id)
            self.assertIn("Card Preview", _element_texts(c2))

            # Connecting c2 makes the newest window win and displaces c1.
            self._fire_connect(c2)
            self.assertEqual(guard.owner, c2.id)
            self.assertTrue(all(not t.active for t in c1_timers))
            c1_dialogs = [el for el in c1.elements.values() if isinstance(el, ui.dialog)]
            self.assertTrue(any(d.value for d in c1_dialogs))
            self.assertTrue(any("opened in another window" in t for t in _element_texts(c1)))

            # Disconnecting c1 (the displaced window) must not release c2.
            self._fire_disconnect(c1)
            self.assertEqual(guard.owner, c2.id)

            # Disconnecting c2 releases the session so c3 can connect cleanly.
            self._fire_disconnect(c2)
            self.assertIsNone(guard.owner)

            with c3:
                root()
            self._fire_connect(c3)
            self.assertEqual(guard.owner, c3.id)
            c3_timers = [el for el in c3.elements.values() if isinstance(el, ui.timer)]
            self.assertTrue(c3_timers and all(t.active for t in c3_timers))
        finally:
            c3.delete()
            c2.delete()
            c1.delete()
        self.assertIsNone(guard.owner)

    def test_theme_and_buttons_avoid_quasar_blue_and_overflow(self):
        from wikt2anki.gui.model import SessionGuard
        from wikt2anki.gui.theme import GNOME2_CSS

        # NiceGUI's .nicegui-content and .nicegui-card defaults must be reset.
        self.assertIn(".nicegui-content", GNOME2_CSS)
        self.assertIn(".nicegui-card", GNOME2_CSS)
        self.assertIn("align-items: stretch", GNOME2_CSS)

        guard = SessionGuard()
        root = self._make_root(guard)
        c = Client(page("/gui-style-check"))
        try:
            with c:
                root()
            buttons = [el for el in c.elements.values() if el.tag == "q-btn"]
            self.assertTrue(buttons)
            for btn in buttons:
                self.assertNotEqual(btn.props.get("color"), "primary", f"Quasar primary color on {btn.props}")
        finally:
            c.delete()


if __name__ == "__main__":
    unittest.main()
