import unittest
from unittest.mock import Mock, patch

from wikt2anki.chat import tools


class ToolSafetyTests(unittest.TestCase):
    def setUp(self):
        self.draft = Mock(needs_snapshot=False)
        state = patch.multiple(tools, cards={}, draft=self.draft, unsaved=False,
                               offline_db=None, last_lang="en", recent_saves=[])
        state.start()
        self.addCleanup(state.stop)

    def test_interruption_requires_snapshot_and_propagates(self):
        self.draft.save.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            tools.checkpoint()
        self.assertTrue(self.draft.needs_snapshot)

    def test_invalid_custom_batch_is_atomic(self):
        for invalid in (None, {}, {"front": "x", "back": 1}, {"front": " ", "back": "a"}):
            with self.subTest(invalid=invalid):
                result = tools.create_cards.call({"entries": [{"front": "a", "back": "b"}, invalid]})
                self.assertIn("Card 2", result)
                self.assertFalse(tools.cards)
                self.assertFalse(tools.unsaved)
                self.draft.save.assert_not_called()

    def test_unlimited_page_respects_start(self):
        tools.cards.update({(w, "en"): tools.CardEntry([], "") for w in "abc"})
        self.assertEqual(tools.list_words.call({"start": 1, "limit": 0}), "Words 2-3 of 3: b (en), c (en).")

    def test_reverse_tsv_does_not_save(self):
        tools.cards["a", "en"] = tools.CardEntry([], "")
        tools.unsaved = True
        with patch.object(tools, "write_tsv") as write:
            result = tools.save_deck.call({"filename": "a.tsv", "reverse": True})
            write.assert_not_called()
        self.assertIn("Not saved", result)
        self.assertTrue(tools.unsaved)

    def test_refresh_is_not_an_addition(self):
        tools.cards["old", "en"] = tools.CardEntry([], "")
        with patch.object(tools, "fetch_definitions", return_value=[("Noun", "meaning", [])]), \
                patch("time.sleep"), patch("builtins.print"):
            result = tools.collect_words(["old"] + [str(i) for i in range(30)], "en", include_known=True)
        self.assertIn("Added 30 word(s).", result)
        self.assertIn("Updated 1", result)

    def test_identical_refresh_keeps_a_saved_deck_clean(self):
        defs = [("Noun", "cat", [])]
        tools.cards["chat", "fr"] = tools.CardEntry(defs, "https://en.wiktionary.org/wiki/chat")
        with patch.object(tools, "fetch_definitions", return_value=defs), \
                patch("time.sleep"), patch("builtins.print"):
            tools.collect_words(["chat"], "fr", include_known=True)
        self.assertFalse(tools.unsaved)
        self.draft.save.assert_not_called()

    def test_repeated_words_and_errors_only_wait_between_real_requests(self):
        events = []
        def fetch(word, *args, **kwargs):
            events.append(word)
            if word == "bad":
                raise tools.requests.Timeout()
            return [("Noun", word, [])]

        tools.cards["keep", "en"] = tools.CardEntry([], tools.CUSTOM_CARD_SOURCE)
        with patch.object(tools, "fetch_definitions", side_effect=fetch), \
                patch("time.sleep", side_effect=events.append), patch("builtins.print"):
            tools.collect_words(["keep", "bad", "ok", " ok ", "Last", "last"], "en", include_known=True)
        self.assertEqual(events, ["bad", 0.5, "ok", 0.5, "Last", 0.5, "last"])

    def test_text_skips_normalized_deck_matches(self):
        tools.cards["Straße", "de"] = tools.CardEntry([], "")
        with patch.object(tools, "collect_words", return_value="") as collect:
            tools.add_words_from_text.call({"text": "STRASSE Café", "lang": "de", "include_known": True})
        self.assertEqual(collect.call_args.args[0], ["Café"])

    def test_prompt(self):
        self.assertIn("/continue", tools.SYSTEM)
        self.assertIn("/add-file filename.txt", tools.SYSTEM)
