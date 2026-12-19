import threading
import unittest
from unittest.mock import Mock, patch

from wikt2anki.chat import tools
from wikt2anki.dictionary import wiktionary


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
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print"):
            result = tools.collect_words(["old"] + [str(i) for i in range(30)], "en", include_known=True)
        self.assertIn("Added 30 word(s).", result)
        self.assertIn("Updated 1", result)

    def test_identical_refresh_keeps_a_saved_deck_clean(self):
        defs = [("Noun", "cat", [])]
        tools.cards["chat", "fr"] = tools.CardEntry(defs, "https://en.wiktionary.org/wiki/chat")
        with patch.object(tools, "fetch_definitions", return_value=defs), \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print"):
            tools.collect_words(["chat"], "fr", include_known=True)
        self.assertFalse(tools.unsaved)
        self.draft.save.assert_not_called()

    def test_repeated_words_and_errors_only_wait_between_real_requests(self):
        import heapq
        import threading
        cond = threading.Condition()
        now = 0.0
        starts = []
        heap = []
        woken = 0

        def fake_monotonic():
            with cond:
                return now

        def fake_sleep(seconds):
            nonlocal now, woken
            with cond:
                target = now + seconds
                token = (target, threading.get_ident())
                heapq.heappush(heap, token)
                cond.notify_all()
                while not (heap[0] == token and len(starts) >= woken + 1):
                    if not cond.wait(timeout=1):
                        break
                if heap and heap[0] == token:
                    heapq.heappop(heap)
                if target > now:
                    now = target
                woken += 1
                cond.notify_all()

        def fetch(word, *args, **kwargs):
            with cond:
                starts.append((word, now))
                cond.notify_all()
            if word == "bad":
                raise tools.requests.Timeout()
            return [("Noun", word, [])]

        def fetch_many(*args, **kwargs):
            return wiktionary.fetch_many(*args, _clock=fake_monotonic, _sleep=fake_sleep, **kwargs)

        tools.cards["keep", "en"] = tools.CardEntry([], tools.CUSTOM_CARD_SOURCE)
        with patch.object(tools, "fetch_definitions", side_effect=fetch), \
                patch.object(tools, "fetch_many", side_effect=fetch_many), patch("builtins.print"):
            tools.collect_words(["keep", "bad", "ok", " ok ", "Last", "last"], "en", include_known=True)
        fetched = [word for word, _ in starts]
        self.assertEqual(sorted(fetched), ["Last", "bad", "last", "ok"])
        self.assertEqual(len(fetched), 4)
        times = sorted(t for _, t in starts)
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, 0.25)

    def test_text_skips_normalized_deck_matches(self):
        tools.cards["Straße", "de"] = tools.CardEntry([], "")
        with patch.object(tools, "collect_words", return_value="") as collect:
            tools.add_words_from_text.call({"text": "STRASSE Café", "lang": "de", "include_known": True})
        self.assertEqual(collect.call_args.args[0], ["Café"])

    def test_prompt(self):
        self.assertIn("/continue", tools.SYSTEM)
        self.assertIn("/add-file filename.txt", tools.SYSTEM)
