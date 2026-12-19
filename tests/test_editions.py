"""Non-English Wiktionary editions: fixtures, schema migration, GUIDs, CLI and chat plumbing."""

import gzip
import io
import json
import random
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import genanki
from rich.console import Console

from wikt2anki import cards, deck
from wikt2anki.chat import app as chat_app, commands, drafts, tools
from wikt2anki.dictionary import cli, downloads, editions, offline

FIXTURES = Path(__file__).parent / "fixtures" / "editions"

# Hard-coded baseline GUIDs computed from cards._guid BEFORE edition support was added.
BASELINE_EN_GUIDS = [
    (("Wiktionary Vocabulary", "hello", "en", "en"), "jm{o0Qx3++"),
    (("Wiktionary Vocabulary", "hola", "es", "en"), "rqOXO=o{eQ"),
    (("Mixed", "chat", "fr", "en"), "l~s;IXQW6*"),
    (("Mixed", "chat", "en", "en"), "n{Q~&LE%>("),
    (("My Deck", "café", "fr", "en"), "rKbjbCiLhK"),
    (("My Deck", "__weird__", "en", "en"), "wfDD!5$)}L"),
    (("My Deck", "a_b", "en", "en"), "y)8#KqWy6u"),
    (("My Deck", "日本語", "ja", "en"), "y,#}#_K/#{"),
    (("French vocab", "pomme", "fr", "fr"), "ymobB;;-;y"),
]


class FakeReply:
    def __init__(self, status=200, headers=None, body=b""):
        self.status_code, self.headers, self.body = status, headers or {}, body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise downloads.requests.HTTPError(str(self.status_code))

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _make_gz(path, entries):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return Path(path).read_bytes()


class EditionFixtureParserTests(unittest.TestCase):
    """Verify every supported non-English edition parses cleanly from real saved fixtures."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = str(self.root / "wiktionary.db")
        self.addCleanup(self.close_db)

    def close_db(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def test_all_edition_fixtures_parse_and_preserve_pos_and_gloss(self):
        fixture_files = sorted(FIXTURES.glob("*.ndjson"))
        self.assertGreaterEqual(len(fixture_files), 10)
        for fixture in fixture_files:
            code = fixture.stem
            with self.subTest(edition=code):
                db_path = str(self.root / f"{code}.db")
                self.addCleanup(lambda p=db_path: (
                    offline._languages.pop(p, None),
                    (c := offline._connections.pop(p, None)) and c.close(),
                ))
                raw_entries = [json.loads(line) for line in fixture.read_text(encoding="utf-8").splitlines() if line.strip()]
                kept, _ = offline.build(str(fixture), db_path, langs=["en"], def_lang=code,
                                        progress=lambda *a: None)
                self.assertEqual(kept, len(raw_entries))
                self.assertEqual(offline.languages(db_path, def_lang=code), ["en"])
                self.assertEqual(offline.languages(db_path, def_lang="en"), [])
                self.assertIn(("en", code), offline.language_pairs(db_path))

                first = raw_entries[0]
                defs = offline.fetch_definitions(first["word"], "en", max_defs=5, db_path=db_path, def_lang=code)
                self.assertTrue(defs, f"no definitions returned for {first['word']} in {code}")
                expected_gloss = first["senses"][0]["glosses"][-1]
                self.assertIn(expected_gloss, [g for _, g, _ in defs])
                if first.get("pos_title"):
                    # Keep localized part-of-speech titles (strip trailing homonym numbers if any).
                    base_title = first["pos_title"].strip().rstrip("0123456789 ")
                    self.assertTrue(any(pos == base_title or pos == first["pos_title"] for pos, _, _ in defs),
                                    f"expected pos {first['pos_title']!r} in {[p for p, _, _ in defs]!r}")

    def test_french_examples_include_translations(self):
        fr_fixture = str(FIXTURES / "fr.ndjson")
        offline.build(fr_fixture, self.db, langs=["en"], def_lang="fr", progress=lambda *a: None)
        defs = offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="fr")
        self.assertEqual(defs[0][0], "Nom commun")
        self.assertEqual(defs[0][1], "Oiseau.")
        self.assertTrue(any("Les canards et les moineaux sont des oiseaux." in ex for ex in defs[0][2]))

    def test_portuguese_ref_is_not_treated_as_translation(self):
        pt_fixture = str(FIXTURES / "pt.ndjson")
        offline.build(pt_fixture, self.db, langs=["en"], def_lang="pt", progress=lambda *a: None)
        defs = offline.fetch_definitions("may", "en", db_path=self.db, def_lang="pt")
        for _, _, exs in defs:
            for ex in exs:
                self.assertNotIn("ABBA", ex)

    def test_russian_without_pos_title_falls_back_to_pos_name(self):
        ru_fixture = str(FIXTURES / "ru.ndjson")
        offline.build(ru_fixture, self.db, langs=["en"], def_lang="ru", progress=lambda *a: None)
        defs = offline.fetch_definitions("abuse", "en", db_path=self.db, def_lang="ru")
        self.assertEqual(defs[0][0], "Noun")
        self.assertEqual(defs[0][1], "злоупотребление")


class SchemaMigrationTests(unittest.TestCase):
    """Existing English-only databases keep working and migrate cleanly."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = str(self.root / "legacy.db")
        # Create an exact old-schema database (no def_lang column).
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE entries (word TEXT, word_lower TEXT, lang_code TEXT, pos TEXT, senses TEXT)")
            db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                       ("bird", "bird", "en", "Noun", json.dumps([["a feathered animal", []]])))
            db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                       ("pomme", "pomme", "fr", "Noun", json.dumps([["apple", []]])))
            db.execute("CREATE INDEX by_word ON entries (lang_code, word)")
            db.execute("CREATE INDEX by_word_lower ON entries (lang_code, word_lower)")
            db.execute("CREATE TABLE dumps (lang_code TEXT PRIMARY KEY, name TEXT, url TEXT, "
                       "remote_modified TEXT, size INTEGER, installed_at TEXT, entries INTEGER)")
            db.execute("INSERT INTO dumps VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("en", "English", "https://kaikki.org/dictionary/English/x.jsonl.gz",
                        "2026-10-30T00:00:00+00:00", 100, "2026-10-31T00:00:00+00:00", 1))
        self.addCleanup(self.close_db)

    def close_db(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def test_old_schema_reads_english_without_migration(self):
        self.assertEqual(offline.languages(self.db), ["en", "fr"])
        self.assertEqual(offline.languages(self.db, def_lang="en"), ["en", "fr"])
        self.assertEqual(offline.languages(self.db, def_lang="fr"), [])
        self.assertEqual(offline.language_pairs(self.db), [("en", "en"), ("fr", "en")])
        defs = offline.fetch_definitions("bird", "en", db_path=self.db)
        self.assertEqual(defs, [("Noun", "a feathered animal", [])])
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="fr"), [])
        self.assertEqual(downloads.installed(self.db)["en"]["entries"], 1)
        self.assertIn(("en", "en"), downloads.installed_pairs(self.db))

    def test_building_non_english_migrates_and_preserves_english(self):
        offline.build(str(FIXTURES / "fr.ndjson"), self.db, langs=["en"], def_lang="fr",
                      progress=lambda *a: None)
        # Old English definitions and French word entry are preserved intact.
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="en"),
                         [("Noun", "a feathered animal", [])])
        self.assertEqual(offline.fetch_definitions("pomme", "fr", db_path=self.db, def_lang="en"),
                         [("Noun", "apple", [])])
        # New French definitions live alongside them under (en, fr).
        fr_defs = offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="fr")
        self.assertEqual(fr_defs[0][1], "Oiseau.")
        self.assertEqual(offline.language_pairs(self.db), [("en", "en"), ("en", "fr"), ("fr", "en")])
        # Old dumps row survived migration under ('en', 'en').
        self.assertEqual(downloads.installed_pairs(self.db)[("en", "en")]["remote_modified"],
                         "2026-10-30T00:00:00+00:00")

        # Rebuilding (en, fr) leaves (en, en) untouched.
        offline.build(str(FIXTURES / "de.ndjson"), self.db, langs=["en"], def_lang="de",
                      progress=lambda *a: None)
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="en")[0][1],
                         "a feathered animal")
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="fr")[0][1],
                         "Oiseau.")
        self.assertEqual(offline.fetch_definitions("April", "en", db_path=self.db, def_lang="de")[0][0],
                         "Substantiv")

    def test_failed_non_english_build_preserves_old_schema_data(self):
        bad = self.root / "bad.jsonl"
        bad.write_text("{not json\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            offline.build(str(bad), self.db, langs=["en"], def_lang="fr", progress=lambda *a: None)
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db),
                         [("Noun", "a feathered animal", [])])


class CardGuidPropertyTests(unittest.TestCase):
    """English-definition GUIDs stay byte-identical; other editions never collide."""

    def test_english_guids_match_hardcoded_baseline(self):
        for (deck_name, word, lang, legacy_lang), expected in BASELINE_EN_GUIDS:
            with self.subTest(deck_name=deck_name, word=word, lang=lang, legacy=legacy_lang):
                actual = cards.note_guid(genanki, deck_name, word, lang, legacy_lang, def_lang="en")
                self.assertEqual(actual, expected)

    def test_property_en_unchanged_and_other_editions_distinct(self):
        rng = random.Random(20261219)
        words = ["hello", "bird", "chat", "café", "日本語", "a_b", "x__y", "__z__", "a:b", "defs:fr", ""]
        langs = ["en", "fr", "es", "de", "ja", "pt", "zh"]
        def_langs = ["fr", "de", "es", "pt", "ru", "zh", "ja", "it", "pl", "nl", "ko"]
        decks = ["Wiktionary Vocabulary", "Mixed", "a__b", "Deck 1"]
        for _ in range(150):
            deck_name = rng.choice(decks)
            word = rng.choice(words)
            lang = rng.choice(langs)
            legacy = rng.choice(("en", "fr"))
            with self.subTest(deck=deck_name, word=word, lang=lang, legacy=legacy):
                old_en = (cards._guid(genanki, deck_name, word) if lang == legacy
                          else cards._guid(genanki, deck_name, word, lang))
                new_en = cards.note_guid(genanki, deck_name, word, lang, legacy, def_lang="en")
                self.assertEqual(new_en, old_en)
                seen = {new_en}
                for dl in def_langs:
                    g = cards.note_guid(genanki, deck_name, word, lang, legacy, def_lang=dl)
                    self.assertNotIn(g, seen, f"collision for def_lang={dl}")
                    seen.add(g)

    def test_cross_lang_and_delimiter_collisions_impossible(self):
        pairs = [
            (("Mixed", "dog", "fr", "en", "en"), ("Mixed", "dog", "en", "en", "fr")),
            (("Mixed", "x__defs:fr", "en", "en", "en"), ("Mixed", "x", "en", "en", "fr")),
            (("Mixed", "x", "en__defs:fr", "en", "en"), ("Mixed", "x", "en", "en", "fr")),
            (("Mixed", "bird", "en", "en", "en"), ("Mixed", "bird", "en", "en", "fr")),
        ]
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                self.assertNotEqual(cards.note_guid(genanki, *a), cards.note_guid(genanki, *b))

    def test_apkg_keeps_en_and_fr_def_cards_separate_with_edition_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "both.apkg"
            rows = [
                ("bird", "<p>feathered animal</p>", "https://en.wiktionary.org/wiki/bird", "en"),
                ("bird", "<p>Oiseau.</p>", "https://fr.wiktionary.org/wiki/bird", "en", "fr"),
            ]
            cards.write_apkg(rows, "Mixed", out)
            with zipfile.ZipFile(out) as zf:
                db = zf.extract("collection.anki2", tmp)
            with closing(sqlite3.connect(db)) as conn:
                notes = conn.execute("SELECT guid, flds FROM notes").fetchall()
            self.assertEqual(len(notes), 2)
            by_guid = dict(notes)
            en_guid = cards._guid(genanki, "Mixed", "bird")
            self.assertIn(en_guid, by_guid)
            self.assertIn("https://en.wiktionary.org/wiki/bird", by_guid[en_guid])
            other_guid = next(g for g in by_guid if g != en_guid)
            self.assertIn("https://fr.wiktionary.org/wiki/bird", by_guid[other_guid])


class DownloadsAndCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = str(self.root / "wiktionary.db")
        self.output = io.StringIO()
        patcher = patch.object(downloads, "console", Console(file=self.output, width=200))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.close_db)

    def close_db(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def test_edition_urls_and_resolution(self):
        self.assertEqual(
            editions.kaikki_url("Anglais", "fr"),
            "https://kaikki.org/frwiktionary/Anglais/kaikki.org-dictionary-Anglais.jsonl.gz",
        )
        self.assertEqual(
            editions.wiktionary_source("café au lait", "fr"),
            "https://fr.wiktionary.org/wiki/caf%C3%A9_au_lait",
        )
        self.assertEqual(downloads.resolve("en", self.db, def_lang="fr"), ("en", "Anglais"))
        self.assertEqual(downloads.resolve("English", self.db, def_lang="fr"), ("en", "Anglais"))
        with patch.object(downloads, "kaikki_languages", return_value=["Anglais", "Espagnol"]):
            self.assertEqual(downloads.resolve("espagnol", self.db, def_lang="fr"), (None, "Espagnol"))
        with self.assertRaisesRegex(LookupError, "not supported"):
            downloads.resolve("en", self.db, def_lang="th")

    def test_download_non_english_edition_and_show_languages(self):
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        en_body = _make_gz(self.root / "en.gz", [
            {"word": "bird", "lang_code": "en", "pos": "noun", "senses": [{"glosses": ["an animal"]}]},
        ])
        fr_entries = [json.loads(l) for l in (FIXTURES / "fr.ndjson").read_text(encoding="utf-8").splitlines()]
        fr_body = _make_gz(self.root / "fr.gz", fr_entries)
        files = {
            downloads.kaikki_url("English", "en"): (en_body, now),
            downloads.kaikki_url("Anglais", "fr"): (fr_body, now),
        }

        def fake_head(url, **kwargs):
            if url not in files:
                return FakeReply(404)
            body, date = files[url]
            return FakeReply(headers={"Content-Length": str(len(body)),
                                      "Last-Modified": date.strftime("%a, %d %b %Y %H:%M:%S GMT")})

        def fake_get(url, **kwargs):
            return FakeReply(body=files[url][0])

        with patch.object(downloads.http, "head", side_effect=fake_head), \
                patch.object(downloads.http, "get", side_effect=fake_get):
            self.assertTrue(downloads.download_languages(["en"], self.db, def_lang="en"))
            self.assertTrue(downloads.download_languages(["en"], self.db, def_lang="fr"))
            self.output.seek(0)
            self.output.truncate()
            downloads.show_languages(self.db)
        text = self.output.getvalue()
        self.assertIn("English (en)", text)
        self.assertIn("French (fr)", text)
        self.assertIn("Definitions", text)
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="en")[0][1],
                         "an animal")
        self.assertEqual(offline.fetch_definitions("bird", "en", db_path=self.db, def_lang="fr")[0][1],
                         "Oiseau.")

    def test_cli_download_and_lookup_accept_defs(self):
        with patch.object(downloads, "download_languages", return_value=True) as dl:
            with patch("sys.argv", ["run.py dictionary", "download", "en", "--defs", "fr", "--db", self.db]):
                cli.main()
        dl.assert_called_once_with(["en"], self.db, def_lang="fr")

        offline.build(str(FIXTURES / "fr.ndjson"), self.db, langs=["en"], def_lang="fr",
                      progress=lambda *a: None)
        with patch("sys.argv", ["run.py dictionary", "lookup", "bird", "--lang", "en",
                                "--defs", "fr", "--db", self.db]), \
                patch("builtins.print") as printed:
            cli.main()
        out = "\n".join(" ".join(map(str, c.args)) for c in printed.call_args_list)
        self.assertIn("Nom commun: Oiseau.", out)


class DeckAndChatPlumbingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = str(self.root / "wiktionary.db")
        offline.build(str(FIXTURES / "fr.ndjson"), self.db, langs=["en"], def_lang="fr",
                      progress=lambda *a: None)
        for target, value in [
            ("cards", {}), ("unsaved", False), ("last_lang", "en"),
            ("legacy_guid_lang", "en"), ("offline_db", None), ("def_lang", "en"),
        ]:
            if hasattr(tools, target):
                p = patch.object(tools, target, value)
                p.start()
                self.addCleanup(p.stop)
        self.addCleanup(self.close_db)

    def close_db(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def test_deck_online_non_english_gives_clear_error_without_network(self):
        with patch("sys.argv", ["run.py deck", "bird", "--lang", "en", "--defs", "fr"]), \
                patch.object(deck, "fetch_many") as net, \
                patch("sys.stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exc:
                deck.main()
        self.assertTrue(exc.exception.code)
        net.assert_not_called()
        self.assertIn("dictionary download en --defs fr", err.getvalue())

    def test_deck_offline_defs_fr_writes_distinct_guid_and_source(self):
        out = self.root / "frdefs.apkg"
        with patch("sys.argv", ["run.py deck", "bird", "--lang", "en", "--offline", self.db,
                                "--defs", "fr", "-o", str(out), "--deck", "Mixed"]), \
                patch("builtins.print"):
            deck.main()
        with zipfile.ZipFile(out) as zf:
            db = zf.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            guid, flds = conn.execute("SELECT guid, flds FROM notes").fetchone()
        self.assertNotEqual(guid, cards._guid(genanki, "Mixed", "bird"))
        self.assertIn("https://fr.wiktionary.org/wiki/bird", flds)
        self.assertIn("Oiseau.", flds)

    def test_deck_offline_missing_edition_gives_clear_error(self):
        with patch("sys.argv", ["run.py deck", "bird", "--lang", "en", "--offline", self.db,
                                "--defs", "de"]), \
                patch("sys.stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exc:
                deck.main()
        self.assertTrue(exc.exception.code)
        self.assertIn("dictionary download en --defs de", err.getvalue())

    def test_chat_parse_args_accepts_defs(self):
        with patch("sys.argv", ["run.py chat", "--commands-only", "--defs", "fr"]):
            _, args = chat_app.parse_args()
        self.assertEqual(args.defs, "fr")

    def test_chat_download_command_parses_defs_flag(self):
        with patch.object(downloads, "download_languages", return_value=True) as dl, \
                patch("builtins.print"):
            commands.run_command("/download en --defs fr")
        dl.assert_called_once_with(["en"], tools.DEFAULT_DB if hasattr(tools, "DEFAULT_DB") else downloads.offline.DEFAULT_DB,
                                   def_lang="fr")

    def test_chat_tools_online_non_english_errors_clearly_without_network(self):
        tools.def_lang = "fr"
        tools.offline_db = None
        with patch.object(tools, "fetch_many") as net:
            result = tools.collect_words(["bird"], "en")
        net.assert_not_called()
        self.assertIn("dictionary download en --defs fr", result)
        self.assertEqual(tools.cards, {})

    def test_chat_tools_offline_defs_fr_and_save_deck_guid(self):
        tools.def_lang = "fr"
        tools.offline_db = self.db
        result = tools.collect_words(["bird"], "en")
        self.assertIn("Oiseau.", result)
        entry = tools.cards[("bird", "en")]
        self.assertEqual(entry.source, "https://fr.wiktionary.org/wiki/bird")

        # Save via draft and restore: source preserves edition so GUID stays distinct.
        draft = drafts.Draft(self.root)
        draft.save(tools.cards, [("bird", "en")], "en", "en", True)
        restored, _, _, _ = draft.restore(draft.id)
        tools.cards.clear()
        tools.cards.update(restored)

        previous = Path.cwd()
        import os
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        tools.save_deck.call({"deck_name": "Mixed", "filename": "out.apkg"})
        with zipfile.ZipFile(self.root / "out.apkg") as zf:
            db = zf.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(db)) as conn:
            guid, flds = conn.execute("SELECT guid, flds FROM notes").fetchone()
        self.assertNotEqual(guid, cards._guid(genanki, "Mixed", "bird"))
        self.assertIn("https://fr.wiktionary.org/wiki/bird", flds)

    def test_anki_connect_query_distinguishes_non_english_defs(self):
        from wikt2anki import anki_connect
        self.assertEqual(
            anki_connect._note_query("Mixed", "Wiktionary Word", "bird", "en"),
            'deck:"Mixed" note:"Wiktionary Word" Word:"bird"',
        )
        self.assertEqual(
            anki_connect._note_query("Mixed", "Wiktionary Word", "bird", "fr"),
            'deck:"Mixed" note:"Wiktionary Word" Word:"bird" Source:"fr.wiktionary.org"',
        )


if __name__ == "__main__":
    unittest.main()
