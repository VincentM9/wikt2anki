"""Word frequencies (wordfreq), and the chat tools that use them."""

import tempfile
import threading
import unittest
from unittest.mock import patch

from wikt2anki.chat import known, tools
from wikt2anki.dictionary import frequency, wiktionary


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


class FrequencyTests(unittest.TestCase):

    def test_frequency_cursor_is_independent_of_growing_deck(self):
        for size in (1, 2, 3):
            with self.subTest(size=size), patch("wordfreq.iter_wordlist", return_value=list("abcde")), \
                    patch.object(tools, "cards", {}), patch.object(tools, "vocabulary", return_value={"b": "B"}), \
                    patch.object(tools, "draft", None), patch.object(tools, "unsaved", False), \
                    patch.object(tools, "last_lang", "en"), patch.object(tools, "offline_db", None), \
                    patch.object(tools, "fetch_definitions", return_value=[("Noun", "meaning", [])]), \
                    patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print"):
                start = 0
                for _ in range(5):
                    result = str(tools.add_common_words.call({"start": start, "count": size}))
                    if "start=" not in result:
                        break
                    start = int(result.split("start=")[1].split()[0])
                self.assertEqual(list(tools.cards), [(w, "en") for w in "acde"])
                self.assertTrue(frequency.common_words("en", 2, 1, skip=lambda w: w == "a").endswith("b, c"))

    def test_word_frequency(self):
        result = tools.word_frequency.call({"words": ["perro", "ornitorrinco", "xqzz", " "],
                                            "lang": "es"})
        lines = result.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r"^perro: [45]\.\d \((very )?common\)$")
        self.assertIn("rare", lines[1])
        self.assertEqual(lines[2], "xqzz: 0.0 (not in the frequency list)")

    def test_common_words(self):
        first = frequency.common_words("en", count=5)
        self.assertTrue(first.startswith("Words 1-5 by frequency: the, "))
        later = frequency.common_words("es", count=500, start=100)
        self.assertIn("Words 101-300", later)  # at most 200 at a time
        self.assertFalse(any(c.isdigit() for c in later.split(": ", 1)[1]))
        self.assertRegex(frequency.common_words("en", 1, start=50000),
                         r"^Words 50001-50001 by frequency: \S+")

    def test_common_words_tool_without_known_words_skips_nothing(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(known, "DATA_DIR", folder):
            result = tools.common_words.call({"lang": "en", "count": 5})
        self.assertTrue(result.startswith("Words 1-5 by frequency: the, "), result)

    def test_unsupported_language_and_missing_package(self):
        self.assertIn("No word-frequency list for 'xx'", frequency.common_words("xx"))
        with patch.dict("sys.modules", {"wordfreq": None}):
            self.assertIn("isn't installed", frequency.word_frequency(["a"]))

    def test_frequency_labels(self):
        self.assertEqual([frequency.frequency_label(z) for z in (7, 5.5, 4, 3.2, 1, 0)],
                         ["extremely common", "very common", "common", "uncommon", "rare",
                          "not in the frequency list"])


class FrequencyEdgeTests(unittest.TestCase):

    def test_words_that_cant_be_checked_and_ranks_past_the_end(self):
        import wordfreq
        with patch.object(wordfreq, "zipf_frequency", side_effect=ImportError("No module MeCab")):
            self.assertEqual(frequency.word_frequency(["猫"], "ja"),
                             "猫: unknown (ImportError: No module MeCab)")
        self.assertEqual(frequency.word_frequency([" ", ""], "en"), "No words given.")
        with patch.object(wordfreq, "iter_wordlist", return_value=["the", "2021", "of"]):
            self.assertEqual(frequency.common_words("en", 5, start=1),
                             "Words 2-2 by frequency: of")
            self.assertEqual(frequency.common_words("en", 5, start=10),
                             "The 'en' list has only 2 words.")


if __name__ == "__main__":
    unittest.main()
