"""Tests for AnkiConnect known-word sync, background refresh, /next, and suggest_next_words."""

import json
import os
import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from wikt2anki import anki_connect, cards
from wikt2anki.chat import app, commands, known, subtitles, tools


class _FakeAnkiServer:
    """In-memory AnkiConnect invoke() stub recording every batch call."""

    def __init__(self, notes=None, card_map=None, *, fail=None, delay=0.0):
        # notes: list of note dicts with noteId, modelName, fields, cards
        self.notes = {}
        self.note_order = []
        for note in notes or ():
            nid = note["noteId"]
            self.notes[nid] = note
            self.note_order.append(nid)
        self.card_map = dict(card_map or {})
        self.fail = fail
        self.delay = delay
        self.calls = []
        self.notes_batches = []
        self.cards_batches = []
        self.lock = threading.Lock()

    def invoke(self, action, params=None, *, url=None, timeout=None):
        with self.lock:
            self.calls.append((action, params, url, timeout))
        if self.delay:
            time.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        params = params or {}
        if action == "version":
            return 6
        if action == "findNotes":
            return list(self.note_order)
        if action == "notesInfo":
            ids = list(params.get("notes", ()))
            with self.lock:
                self.notes_batches.append(ids)
            return [self.notes.get(nid, {}) for nid in ids]
        if action == "cardsInfo":
            ids = list(params.get("cards", ()))
            with self.lock:
                self.cards_batches.append(ids)
            return [self.card_map.get(cid, {}) for cid in ids]
        raise AssertionError(f"Unexpected action: {action}")


def _wikt_note(note_id, word, source, *, reverse=False, card_ids=None):
    cids = list(card_ids if card_ids is not None else [note_id * 10])
    return {
        "noteId": note_id,
        "modelName": cards.word_model_name(reverse),
        "fields": {
            "Word": {"value": word},
            "Definition": {"value": "<p>def</p>"},
            "Source": {"value": source},
        },
        "cards": cids,
    }


def _card(card_id, note_id, *, reps=1, interval=10):
    return {
        "cardId": card_id,
        "note": note_id,
        "reps": reps,
        "interval": interval,
    }


class AnkiKnownTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for module, attr, value in [
            (known, "DATA_DIR", temp.name),
            (tools, "DATA_DIR", temp.name),
            (tools, "cards", {}),
            (tools, "unsaved", False),
            (tools, "offline_db", None),
            (tools, "draft", None),
            (tools, "last_lang", "es"),
        ]:
            patcher = patch.object(module, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_batching_fetches_every_note_id_once_property(self):
        from wikt2anki import anki_known

        for size in (0, 1, 499, 500, 501, 1000, 1234):
            with self.subTest(size=size):
                notes = [
                    _wikt_note(
                        nid,
                        f"palabra{nid}",
                        f'<a href="https://en.wiktionary.org/wiki/palabra{nid}#Spanish">Wiktionary</a>',
                        card_ids=[nid * 10],
                    )
                    for nid in range(1, size + 1)
                ]
                card_map = {nid * 10: _card(nid * 10, nid, reps=2, interval=5) for nid in range(1, size + 1)}
                server = _FakeAnkiServer(notes, card_map)
                # Inject a duplicate note ID when non-empty to ensure deduplication.
                if size >= 2:
                    server.note_order.append(server.note_order[0])
                with patch.object(anki_connect, "invoke", side_effect=server.invoke):
                    words = anki_known.collect_known_from_anki("es")

                fetched_notes = [nid for batch in server.notes_batches for nid in batch]
                expected_ids = list(range(1, size + 1))
                self.assertEqual(fetched_notes, expected_ids)
                self.assertTrue(all(len(batch) <= 500 for batch in server.notes_batches))
                self.assertTrue(all(len(batch) <= 500 for batch in server.cards_batches))
                self.assertEqual(len(words), size)
                expected_batches = (size + 499) // 500 if size else 0
                self.assertEqual(len(server.notes_batches), expected_batches)

    def test_strict_language_scoping_blocks_other_languages_and_models(self):
        from wikt2anki import anki_known

        notes = [
            _wikt_note(1, "hola", '<a href="https://en.wiktionary.org/wiki/hola#Spanish">Wiktionary</a>'),
            _wikt_note(2, "perro", '<a href="https://en.wiktionary.org/wiki/perro#Spanish">Wiktionary</a>', reverse=True),
            _wikt_note(3, "bonjour", '<a href="https://en.wiktionary.org/wiki/bonjour#French">Wiktionary</a>'),
            _wikt_note(4, "hello", '<a href="https://en.wiktionary.org/wiki/hello#English">Wiktionary</a>'),
            _wikt_note(5, "mystery", '<a href="https://en.wiktionary.org/wiki/mystery">Wiktionary</a>'),
            _wikt_note(6, "spoof", '<a href="https://en.wiktionary.org.evil.com/wiki/spoof#Spanish">Wiktionary</a>'),
            _wikt_note(7, "custom", "Custom card"),
            _wikt_note(8, "chat [es]", '<a href="https://en.wiktionary.org/wiki/chat#Spanish">Wiktionary</a>'),
            _wikt_note(9, "chat [fr]", '<a href="https://en.wiktionary.org/wiki/chat#Spanish">Wiktionary</a>'),
            _wikt_note(10, "gato", '<a href="https://en.wiktionary.org/wiki/gato#Spanish">Wiktionary</a>'
                       '<div class="pronunciation"><a href="https://commons.wikimedia.org/wiki/File:Es-gato.ogg">Rec</a></div>'),
            _wikt_note(11, "wronglink", '<a href="https://commons.wikimedia.org/wiki/File:x.ogg">Rec</a>'
                       '<a href="https://en.wiktionary.org/wiki/wronglink#French">Wiktionary</a>'),
            _wikt_note(12, "rawurl", "https://en.wiktionary.org/wiki/rawurl#Spanish"),
            {
                "noteId": 13,
                "modelName": "Basic",
                "fields": {
                    "Word": {"value": "basicword"},
                    "Source": {"value": '<a href="https://en.wiktionary.org/wiki/basicword#Spanish">Wiktionary</a>'},
                },
                "cards": [130],
            },
        ]
        card_map = {n["cards"][0]: _card(n["cards"][0], n["noteId"], reps=3, interval=30) for n in notes}
        server = _FakeAnkiServer(notes, card_map)
        with patch.object(anki_connect, "invoke", side_effect=server.invoke):
            words = anki_known.collect_known_from_anki("es")

        self.assertEqual(
            {known.normalized(w) for w in words},
            {"hola", "perro", "chat", "gato", "rawurl"},
        )
        # Only scoped notes should have their cardsInfo queried.
        queried_cids = {cid for batch in server.cards_batches for cid in batch}
        self.assertEqual(queried_cids, {10, 20, 80, 100, 120})

        # Unsupported default Wiktionary section language fails loudly instead of silently returning all.
        with self.assertRaises(ValueError):
            with patch.object(anki_connect, "invoke", side_effect=server.invoke):
                anki_known.collect_known_from_anki("ca")

    def test_custom_deck_and_field_scoping(self):
        from wikt2anki import anki_known

        notes = [
            {
                "noteId": 1,
                "modelName": "My Custom Spanish Model",
                "fields": {"Front": {"value": "<b>mesa</b><br>table"}, "Back": {"value": "table"}},
                "cards": [10],
            },
            {
                "noteId": 2,
                "modelName": "Other Model",
                "fields": {"Expression": {"value": "silla"}},
                "cards": [20],
            },
        ]
        card_map = {
            10: _card(10, 1, reps=2, interval=5),
            20: _card(20, 2, reps=2, interval=5),
        }
        server = _FakeAnkiServer(notes, card_map)
        settings = anki_known.SyncSettings(deck='Spanish "Core"', field="Front", mature=False)
        with patch.object(anki_connect, "invoke", side_effect=server.invoke):
            words = anki_known.collect_known_from_anki("es", settings)

        self.assertEqual(words, ["mesa"])
        find_action, find_params, _, _ = server.calls[0]
        self.assertEqual(find_action, "findNotes")
        self.assertEqual(find_params["query"], r'deck:"Spanish \"Core\""')

        # Must require both deck and field when custom scoping.
        with self.assertRaises(ValueError):
            anki_known.parse_sync_args('es: deck "Spanish"')
        with self.assertRaises(ValueError):
            anki_known.parse_sync_args("es: field Front")

    def test_interval_and_mature_rules(self):
        from wikt2anki import anki_known

        notes = [
            _wikt_note(1, "unseen", "https://en.wiktionary.org/wiki/unseen#Spanish"),
            _wikt_note(2, "learning", "https://en.wiktionary.org/wiki/learning#Spanish"),
            _wikt_note(3, "young", "https://en.wiktionary.org/wiki/young#Spanish"),
            _wikt_note(4, "edge", "https://en.wiktionary.org/wiki/edge#Spanish"),
            _wikt_note(5, "matureword", "https://en.wiktionary.org/wiki/matureword#Spanish"),
            _wikt_note(6, "rescheduled", "https://en.wiktionary.org/wiki/rescheduled#Spanish"),
            _wikt_note(7, "multicard", "https://en.wiktionary.org/wiki/multicard#Spanish", card_ids=[70, 71]),
        ]
        card_map = {
            10: _card(10, 1, reps=0, interval=0),
            20: _card(20, 2, reps=1, interval=0),
            30: _card(30, 3, reps=5, interval=20),
            40: _card(40, 4, reps=3, interval=21),
            50: _card(50, 5, reps=10, interval=90),
            60: _card(60, 6, reps=0, interval=25),
            70: _card(70, 7, reps=0, interval=0),
            71: _card(71, 7, reps=4, interval=30),
        }
        server = _FakeAnkiServer(notes, card_map)
        with patch.object(anki_connect, "invoke", side_effect=server.invoke):
            reviewed = anki_known.collect_known_from_anki("es", anki_known.SyncSettings(mature=False))
            mature = anki_known.collect_known_from_anki("es", anki_known.SyncSettings(mature=True))

        self.assertEqual(set(reviewed), {"learning", "young", "edge", "matureword", "multicard"})
        self.assertEqual(set(mature), {"edge", "matureword", "rescheduled", "multicard"})

    def test_html_stripping_and_word_extraction_property(self):
        from wikt2anki import anki_known

        cases = [
            ("<b>hola</b>", "hola"),
            ("<div>gato</div><div>cat</div>", "gato"),
            ("caf&eacute;<br><i>coffee</i>", "café"),
            ("<script>alert(1)</script>perro", "perro"),
            ("casa &nbsp;[sound:es-casa.ogg]", "casa"),
            ("mesa | table", "mesa"),
            ("silla — chair", "silla"),
            ("libro – book", "libro"),
            ("agua - water", "agua"),
            ("coche / car", "coche"),
            ("sol; sun", "sol"),
            ("luna: moon", "luna"),
            ("peut-être", "peut-être"),
            ("buenos días\nhello", "buenos días"),
            ("   \n  <br>  árbol  ", "árbol"),
            ("<img src=x onerror=y>flor", "flor"),
            ("", ""),
            ("<br><hr>", ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(anki_known.strip_html_word(raw), expected)

        # Normalization consistency property across randomized combining forms / casing.
        rng = random.Random(42)
        base_words = ["Café", "Niño", "Árbol", "Peut-Être"]
        for _ in range(20):
            w = rng.choice(base_words)
            tag = rng.choice(["b", "i", "span"])
            sep = rng.choice([" | ", " — ", "\n", "<br>"])
            raw = f"<{tag}>{w}</{tag}>{sep}gloss"
            self.assertEqual(
                known.normalized(anki_known.strip_html_word(raw)),
                known.normalized(w),
            )

    def test_sync_command_imports_and_remembers_settings(self):
        notes = [
            {
                "noteId": 1,
                "modelName": "Custom",
                "fields": {"Word": {"value": "<b>CASA</b><br>house"}},
                "cards": [10],
            },
            {
                "noteId": 2,
                "modelName": "Custom",
                "fields": {"Word": {"value": "perro | dog"}},
                "cards": [20],
            },
        ]
        card_map = {
            10: _card(10, 1, reps=3, interval=25),
            20: _card(20, 2, reps=2, interval=5),
        }
        server = _FakeAnkiServer(notes, card_map)
        with patch.object(anki_connect, "invoke", side_effect=server.invoke), \
                patch("builtins.print") as printed:
            commands.run_command('/known sync es: deck "My Spanish" field Word mature')

        self.assertEqual(known.known_words("es"), {"casa"})
        saved = json.loads((self.root / "anki_sync.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["es"], {"deck": "My Spanish", "field": "Word", "mature": True})
        out = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("1 new", out)

        # Re-running `/known sync es:` alone reuses saved settings.
        card_map[20] = _card(20, 2, reps=5, interval=30)
        server2 = _FakeAnkiServer(notes, card_map)
        with patch.object(anki_connect, "invoke", side_effect=server2.invoke), \
                patch("builtins.print") as printed2:
            commands.run_command("/known sync es:")
        self.assertEqual(known.known_words("es"), {"casa", "perro"})
        out2 = "\n".join(str(c.args[0]) for c in printed2.call_args_list if c.args)
        self.assertIn("1 new", out2)

    def test_known_words_helper_and_filters(self):
        known.vocabulary("es", ["Pan", "CASA"])
        self.assertEqual(known.known_words("es"), {"pan", "casa"})
        self.assertEqual(known.known_words("fr"), set())

        # collect_words uses known_words and skips synced/known words.
        with patch.object(tools, "fetch_definitions", return_value=[("Noun", "dog", [])]) as fetch, \
                patch.object(tools, "fetch_many", side_effect=lambda ws, fn: ((w, fn(w, None), None) for w in ws)), \
                patch("builtins.print"):
            res = tools.collect_words(["pan", "perro"], "es")
        self.assertIn("Skipped 1 known word(s).", res)
        self.assertEqual(list(tools.cards), [("perro", "es")])
        fetch.assert_called_once()

        # subtitles.mine uses known_words.
        srt = self.root / "ep.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\ncasa gato\n", encoding="utf-8")
        with patch("builtins.input", return_value=""), patch("builtins.print") as printed:
            subtitles.mine("es", str(srt))
        out = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("Skipped 1 known word(s).", out)
        self.assertIn("gato", out)

    def test_background_refresh_does_not_hang_when_anki_down_or_slow(self):
        from wikt2anki import anki_known

        anki_known.save_settings("es", anki_known.SyncSettings())

        # Failing invoke: finishes quietly without printing or raising.
        server_down = _FakeAnkiServer(fail=anki_connect.AnkiConnectError("connection refused"))
        with patch.object(anki_connect, "invoke", side_effect=server_down.invoke), \
                patch("builtins.print") as printed:
            start = time.monotonic()
            thread = anki_known.start_background_refresh()
            self.assertIsNotNone(thread)
            thread.join(timeout=2.0)
            elapsed = time.monotonic() - start
        self.assertFalse(thread.is_alive())
        self.assertLess(elapsed, 2.0)
        printed.assert_not_called()

        # Slow invoke: start_background_refresh returns immediately (no blocking).
        server_slow = _FakeAnkiServer(delay=3.0)
        with patch.object(anki_connect, "invoke", side_effect=server_slow.invoke), \
                patch("builtins.print"):
            start = time.monotonic()
            thread = anki_known.start_background_refresh(timeout=0.5)
            return_elapsed = time.monotonic() - start
        self.assertLess(return_elapsed, 0.5)
        self.assertIsNotNone(thread)
        self.assertTrue(thread.daemon)
        # Ensure short timeout was passed to invoke.
        time.sleep(0.05)
        self.assertTrue(any(call[3] == 0.5 for call in server_slow.calls))

    def test_background_refresh_prints_one_line_only_when_new_words_added(self):
        from wikt2anki import anki_known

        anki_known.save_settings("es", anki_known.SyncSettings())
        notes = [
            _wikt_note(1, "hola", "https://en.wiktionary.org/wiki/hola#Spanish"),
            _wikt_note(2, "adiós", "https://en.wiktionary.org/wiki/adi%C3%B3s#Spanish"),
        ]
        card_map = {
            10: _card(10, 1, reps=2, interval=5),
            20: _card(20, 2, reps=2, interval=5),
        }
        server = _FakeAnkiServer(notes, card_map)
        with patch.object(anki_connect, "invoke", side_effect=server.invoke), \
                patch("builtins.print") as printed:
            thread = anki_known.start_background_refresh()
            thread.join(timeout=2.0)
        self.assertEqual(printed.call_count, 1)
        self.assertIn("2", printed.call_args.args[0])
        self.assertEqual(known.known_words("es"), {"hola", "adiós"})

        # Second refresh adds 0 new words -> prints nothing.
        server2 = _FakeAnkiServer(notes, card_map)
        with patch.object(anki_connect, "invoke", side_effect=server2.invoke), \
                patch("builtins.print") as printed2:
            thread2 = anki_known.start_background_refresh()
            thread2.join(timeout=2.0)
        printed2.assert_not_called()

    def test_chat_start_triggers_background_refresh_without_settings_is_noop(self):
        with patch.object(anki_connect, "invoke") as invoke, \
                patch("builtins.input", return_value="quit"), \
                patch("builtins.print"):
            app.chat()
        invoke.assert_not_called()

    def test_next_command_and_suggest_next_words_tool(self):
        from wikt2anki import anki_known

        known.vocabulary("es", ["de", "la"])
        tools.cards["el", "es"] = cards.CardEntry([("Article", "the", [])], "src")
        wordlist = ["de", "la", "el", "que", "y", "en", "a", "los", "se", "del"]

        with patch("wordfreq.available_languages", return_value=["es"]), \
                patch("wordfreq.iter_wordlist", side_effect=lambda lang: iter(wordlist)):
            tool_out = tools.suggest_next_words.call({"language": "es", "count": 4})
            direct_words, problem = anki_known.next_words("es", 4, deck=tools.deck_words("es"))
            self.assertIsNone(problem)
            self.assertEqual(direct_words, ["que", "y", "en", "a"])
            self.assertEqual(
                tool_out,
                "Next 4 frequent word(s) for 'es': que, y, en, a",
            )

            # User declines adding.
            with patch("builtins.input", return_value="n"), patch("builtins.print") as printed:
                changed = commands.run_command("/next es: 3")
            self.assertFalse(changed)
            out = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
            self.assertIn("que", out)
            self.assertIn("y", out)
            self.assertIn("en", out)
            self.assertNotIn("de", out.split("Next")[1])

            # User confirms adding.
            with patch("builtins.input", return_value="y"), \
                    patch.object(tools, "fetch_definitions", side_effect=lambda w, *a, **kw: [("Word", w, [])]), \
                    patch.object(tools, "fetch_many", side_effect=lambda ws, fn: ((w, fn(w, None), None) for w in ws)), \
                    patch("builtins.print"):
                changed = commands.run_command("/next es: 2")
            self.assertTrue(changed)
            self.assertIn(("que", "es"), tools.cards)
            self.assertIn(("y", "es"), tools.cards)

    def test_next_default_count_and_invalid_args(self):
        wordlist = [f"palabra{chr(97 + i)}" for i in range(26)]
        with patch("wordfreq.available_languages", return_value=["es"]), \
                patch("wordfreq.iter_wordlist", side_effect=lambda lang: iter(wordlist)), \
                patch("builtins.input", return_value="n"), \
                patch("builtins.print") as printed:
            commands.run_command("/next es:")
        out = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("Next 20 word(s) for es:", out)

        with patch("builtins.print") as printed:
            self.assertFalse(commands.run_command("/next"))
            self.assertFalse(commands.run_command("/next es: 0"))
            self.assertFalse(commands.run_command("/next es: nope"))
        err_out = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("Usage: /next", err_out)

    def test_corrupt_settings_and_failed_sync_preserve_saved_settings(self):
        from wikt2anki import anki_known

        settings_path = self.root / "anki_sync.json"
        settings_path.write_text("{not json", encoding="utf-8")
        self.assertEqual(anki_known.load_settings(), {})

        good = anki_known.SyncSettings(deck="Good", field="Front", mature=True)
        anki_known.save_settings("es", good)
        server_down = _FakeAnkiServer(fail=anki_connect.AnkiConnectError("down"))
        with patch.object(anki_connect, "invoke", side_effect=server_down.invoke), \
                patch("builtins.print") as printed:
            commands.run_command('/known sync es: deck "Bad" field Back')
        out = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("Sync failed:", out)
        self.assertEqual(anki_known.load_settings()["es"], good)

    def test_suggest_next_words_handles_unsupported_language_and_empty(self):
        self.assertIn("No word-frequency list for 'zz'", tools.suggest_next_words.call({"language": "zz", "count": 5}))
        with patch("wordfreq.available_languages", return_value=["es"]), \
                patch("wordfreq.iter_wordlist", return_value=iter(["uno"])):
            known.vocabulary("es", ["uno"])
            self.assertIn(
                "No new frequent words found",
                tools.suggest_next_words.call({"language": "es", "count": 5}),
            )

if __name__ == "__main__":
    unittest.main()


class LanguageTagTests(unittest.TestCase):
    """wikt2anki notes carry a wikt2anki::<lang> tag, so /known sync can tell their language
    without the Source link naming it (cards made so far have no #Language fragment)."""

    LANGS = ["es", "fr", "ja", "zh-Hant", "en"]

    def test_apkg_word_and_cloze_notes_are_tagged_with_their_language(self):
        import genanki
        from wikt2anki import cards as cards_mod
        added = []
        real_add = genanki.Deck.add_note
        for lang in self.LANGS:
            with self.subTest(lang=lang), tempfile.TemporaryDirectory() as tmp:
                added.clear()
                rows = [("perro", "<p>dog</p>", "https://en.wiktionary.org/wiki/perro", lang)]
                clozes = {("perro", lang): (cards_mod.Cloze("un perro", 3, 8),)}
                with patch.object(genanki.Deck, "add_note",
                                  lambda deck, note: (added.append(note), real_add(deck, note))):
                    cards_mod.write_apkg(rows, "Deck", Path(tmp, "out.apkg"), clozes=clozes)
                self.assertEqual(len(added), 2)
                for note in added:
                    self.assertEqual(note.tags, [f"wikt2anki::{lang}"])

    def test_default_sync_counts_tagged_notes_without_a_language_fragment(self):
        from wikt2anki import anki_known
        source = '<a href="https://en.wiktionary.org/wiki/perro">Wiktionary</a>'
        def note(word, tags):
            return {"modelName": cards.word_model_name(False), "tags": tags,
                    "fields": {"Word": {"value": word}, "Source": {"value": source}}}
        cases = [
            (note("perro", ["wikt2anki::es"]), "es", "perro"),
            (note("perro", ["wikt2anki::fr"]), "es", ""),
            (note("perro", []), "es", ""),
            (note("perro", ["other", "wikt2anki::es"]), "es", "perro"),
            (note("perro", "wikt2anki::es"), "es", ""),  # malformed tags
        ]
        for n, lang, expected in cases:
            with self.subTest(tags=n["tags"], lang=lang):
                self.assertEqual(
                    anki_known._extract_scoped_word(n, lang, anki_known.SyncSettings()), expected)

    def test_custom_scope_strips_the_language_suffix_wikt2anki_adds(self):
        # Decks mixing languages get fronts like "perro [es]".
        from wikt2anki import anki_known
        settings = anki_known.SyncSettings(deck="Spanish", field="Word")
        for value, expected in (("perro [es]", "perro"), ("perro", "perro"), ("<b>casa</b> [es]", "casa")):
            with self.subTest(value=value):
                note = {"modelName": "Basic", "tags": [], "fields": {"Word": {"value": value}}}
                self.assertEqual(anki_known._extract_scoped_word(note, "es", settings), expected)


class SyncOptionTests(unittest.TestCase):
    def test_reviewed_undoes_a_saved_mature_option(self):
        # "/known sync es:" alone reuses saved settings, so "mature" needs a way back.
        from wikt2anki import anki_known
        cases = [
            ("es: mature", True),
            ("es: reviewed", False),
            ("es: mature reviewed", False),
            ("es: reviewed mature", True),
            ('es: deck "Spanish" field Word reviewed', False),
        ]
        for arg, mature in cases:
            with self.subTest(arg=arg):
                lang, settings = anki_known.parse_sync_args(arg)
                self.assertEqual((lang, settings.mature), ("es", mature))
        self.assertEqual(anki_known.parse_sync_args("es:"), ("es", None))
