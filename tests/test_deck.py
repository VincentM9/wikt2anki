import os
from contextlib import closing
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from wikt2anki import cards, deck
from wikt2anki.dictionary import wiktionary

# Shaped like en.wiktionary.org/api/rest_v1/page/definition/<word> responses.
WIKTIONARY = {
    "es": [
        {"partOfSpeech": "Noun", "language": "Spanish", "definitions": [
            {"definition": "<a href='/wiki/dog'>dog</a> &amp; hound<ol><li>a nested sub-sense</li></ol>",
             "examples": ["<i>El perro</i> ladra.", "", "Tengo un perro.", "Third example"]},
            {"definition": "<span></span>"},  # empty after stripping HTML: skipped
            {"definition": "(colloquial) lazy person"},
        ]},
        {"partOfSpeech": "Symbol", "language": "Translingual", "definitions": [
            {"definition": "ISO code"}]},
        {"partOfSpeech": "Verb", "language": "Spanish", "definitions": [
            {"definition": "to loaf around"}]},
    ],
    "en": [{"partOfSpeech": "Noun", "language": "English", "definitions": [
        {"definition": "an English sense"}]}],
}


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


def reply(status=200, data=None, headers=None):
    response = Mock(status_code=status, headers=headers or {})
    response.json.return_value = data if data is not None else WIKTIONARY
    response.raise_for_status.side_effect = (
        requests.HTTPError(str(status)) if status >= 400 else None)
    return response


class FetchDefinitionsTests(unittest.TestCase):

    def fetch(self, *replies, **kwargs):
        session = Mock()
        session.get.side_effect = list(replies)
        with patch("builtins.print"), patch("time.sleep") as sleep:
            result = wiktionary.fetch_definitions("perro", session=session, **kwargs)
        return result, session, sleep

    def test_parses_entries_for_the_language(self):
        defs, session, _ = self.fetch(reply(), lang="es", max_defs=10)
        self.assertEqual(defs, [
            ("Noun", "dog & hound", ["El perro ladra.", "Tengo un perro."]),
            ("Noun", "(colloquial) lazy person", []),
            ("Verb", "to loaf around", []),  # Translingual entries are skipped
        ])
        self.assertIn("/page/definition/perro", session.get.call_args.args[0])

    def test_max_defs_and_no_examples(self):
        defs, _, _ = self.fetch(reply(), lang="es", max_defs=1, examples=False)
        self.assertEqual(defs, [("Noun", "dog & hound", [])])

    def test_missing_language_and_missing_page(self):
        self.assertEqual(self.fetch(reply(), lang="fr")[0], [])
        self.assertEqual(self.fetch(reply(404))[0], [])

    def test_rate_limit_waits_and_retries_once(self):
        defs, session, sleep = self.fetch(reply(429, headers={"Retry-After": "2"}), reply(),
                                          lang="en")
        self.assertEqual(defs, [("Noun", "an English sense", [])])
        sleep.assert_called_once_with(2)
        self.assertEqual(session.get.call_count, 2)
        # A huge or non-numeric Retry-After is capped / replaced by a short default.
        _, _, sleep = self.fetch(reply(429, headers={"Retry-After": "9999"}), reply())
        sleep.assert_called_once_with(60)
        _, _, sleep = self.fetch(reply(429, headers={"Retry-After": "Wed, 21 Oct"}), reply())
        sleep.assert_called_once_with(5)

    def test_server_error_raises(self):
        with self.assertRaises(requests.HTTPError):
            self.fetch(reply(500))

    def test_spaces_and_special_characters_are_encoded(self):
        session = Mock()
        session.get.return_value = reply(404)
        wiktionary.fetch_definitions("red herring/x", session=session)
        self.assertIn("red_herring%2Fx", session.get.call_args.args[0])


class FormatTests(unittest.TestCase):

    def test_format_back_groups_by_part_of_speech_and_escapes(self):
        back = cards.format_back([("Noun", "a <b> & c", ["“quoted”"]), ("Noun", "two", []),
                                      ("Verb", "three", [])])
        self.assertEqual(back.count("<ol>"), 2)
        self.assertIn("a &lt;b&gt; &amp; c", back)
        self.assertTrue(back.endswith("</ol>"))

    def test_strip_html(self):
        self.assertEqual(wiktionary.strip_html(" <i>caf&eacute;</i> "), "café")


class CommandLineTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def run_main(self, *argv, defs=None):
        found = defs or {"hola": [("Interjection", "hello", ["¡Hola!"])],
                         "perro": [("Noun", "dog", [])]}

        def fake_fetch(word, lang, wiki, max_defs, examples, session):
            if word == "broken":
                raise requests.ConnectionError("offline")
            return found.get(word, [])

        with patch("sys.argv", ["run.py deck", *argv]), \
                patch.object(deck, "fetch_definitions", side_effect=fake_fetch) as fetch, \
                patch.object(deck, "fetch_many", side_effect=_fast_fetch_many), patch("builtins.print") as printed:
            deck.main()
        return fetch, "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)

    def test_words_from_args_and_file_make_an_apkg(self):
        Path("words.txt").write_text("# comment\nperro\n\nhola\nnope\n", encoding="utf-8")
        fetch, output = self.run_main("hola", "-f", "words.txt", "--lang", "es", "-o", "out.apkg",
                                      "--deck", "Spanish")
        self.assertEqual(sorted(c.args[0] for c in fetch.call_args_list), ["hola", "nope", "perro"])
        self.assertIn("Wrote 2 cards to out.apkg (deck 'Spanish')", output)
        self.assertIn("Not found: nope", output)
        with zipfile.ZipFile("out.apkg") as package:
            package.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(self.root / "collection.anki2")) as db:
            rows = db.execute("SELECT flds FROM notes ORDER BY id").fetchall()
            self.assertEqual([row[0].split("\x1f")[0] for row in rows], ["hola", "perro"])

    def test_tsv_output_and_errors_are_reported(self):
        _, output = self.run_main("hola", "broken", "--tsv", "out.tsv")
        self.assertIn("Wrote 1 cards to out.tsv", output)
        self.assertIn("Not found: broken", output)
        self.assertIn("hello", Path("out.tsv").read_text(encoding="utf-8"))

    def test_exports_never_overwrite_input_files(self):
        for option in ("--out", "--tsv"):
            for source in ("--file", "--offline"):
                with self.subTest(option=option, source=source), patch("sys.stderr"), \
                        patch.object(deck.offline, "fetch_definitions", return_value=[("Noun", "dog", [])]):
                    path = Path("input")
                    path.write_text("perro\n", encoding="utf-8")
                    with self.assertRaises(SystemExit) as error:
                        self.run_main("hola", source, str(path), option, str(path.absolute()))
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(path.read_text(encoding="utf-8"), "perro\n")

    def test_clean_word_lists_and_arguments_before_deduplication(self):
        Path("words.txt").write_text("\ufeffperro\n  # ignore\n hola \nperro\n", encoding="utf-8")
        fetch, _ = self.run_main("  hola ", " ", "-f", "words.txt", "--tsv", "out.tsv")
        self.assertEqual(sorted(c.args[0] for c in fetch.call_args_list), ["hola", "perro"])
        import csv
        with open("out.tsv", encoding="utf-8", newline="") as f:
            next(f)
            next(f)
            rows = list(csv.reader(f, delimiter="\t"))
        self.assertEqual([row[0] for row in rows], ["hola", "perro"])

    def test_request_delay_is_between_attempts_even_after_errors(self):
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

        def lookup(word, *args):
            with cond:
                starts.append((word, now))
                cond.notify_all()
            if word == "bad":
                raise requests.Timeout()
            return [("Noun", "a meaning", [])]

        def fetch_many(*args, **kwargs):
            return wiktionary.fetch_many(*args, _clock=fake_monotonic, _sleep=fake_sleep, **kwargs)

        with patch("sys.argv", ["deck", "bad", "ok", "last", "--delay", "1", "--tsv", "out.tsv"]), \
                patch.object(deck, "fetch_definitions", side_effect=lookup), \
                patch.object(deck, "fetch_many", side_effect=fetch_many), patch("builtins.print"):
            deck.main()
        self.assertEqual(sorted(word for word, _ in starts), ["bad", "last", "ok"])
        times = sorted(t for _, t in starts)
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, 1.0)

    def test_nothing_found_exits(self):
        with self.assertRaises(SystemExit) as stop:
            self.run_main("nope")
        self.assertEqual(stop.exception.code, "No cards made.")

    def test_reverse_counts_both_directions(self):
        _, output = self.run_main("hola", "--reverse")
        self.assertIn("Wrote 2 cards", output)

    def test_invalid_options_and_paths_exit_cleanly(self):
        for options in (("--reverse", "--tsv", "out.tsv"), ("-o", "out.apkg", "--tsv", "out.tsv"),
                        ("-n", "0"), ("-n", "-1"),
                        ("--delay", "nan"), ("--delay", "-1"), ("-f", "missing.txt"),
                        ("--tsv", "missing/out.tsv"), ("--out", "missing/out.apkg")):
            with self.subTest(options=options), patch("sys.stderr"), self.assertRaises(SystemExit):
                self.run_main("hola", *options)

    def test_usage_errors(self):
        with patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                self.run_main()  # no words
            with self.assertRaises(SystemExit):
                self.run_main("hola", "--offline", "missing.db")

    def test_keyboard_interrupt_exits_130_without_writing_file(self):
        import io
        for args, target in (
            (("deck", "hola", "perro", "-o", "out.apkg"), Path("out.apkg")),
            (("deck", "hola", "perro", "--tsv", "out.tsv"), Path("out.tsv")),
        ):
            with self.subTest(target=target.name):
                stderr = io.StringIO()
                calls = []

                def fake_fetch(word, lang, wiki, max_defs, examples, session):
                    calls.append(word)
                    if len(calls) == 2:
                        raise KeyboardInterrupt
                    return [("Interjection", "hello", [])]

                with patch("sys.argv", list(args)), \
                        patch("sys.stdout", io.StringIO()), \
                        patch("sys.stderr", stderr), \
                        patch.object(deck, "fetch_many", side_effect=_fast_fetch_many), \
                        patch.object(deck, "fetch_definitions", side_effect=fake_fetch):
                    with self.assertRaises(SystemExit) as stop:
                        deck.main()

                self.assertEqual(stop.exception.code, 130)
                self.assertIn("Stopped. No file was written.", stderr.getvalue())
                self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
