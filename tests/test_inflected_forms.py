import gzip
import heapq
import io
import json
import os
import random
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from wikt2anki import cards, deck
from wikt2anki.dictionary import offline, wiktionary

# Shaped like real en.wiktionary.org/api/rest_v1/page/definition/went responses.
WENT_FIXTURE = {
    "en": [
        {
            "partOfSpeech": "Verb",
            "language": "English",
            "definitions": [
                {
                    "definition": (
                        '<span class="form-of-definition use-with-mention" about="#mwt21" typeof="mw:Transclusion">'
                        'simple <a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#past_tense" title="Appendix:Glossary">past</a> of '
                        '<span class="form-of-definition-link"><i class="Latn mention" lang="en">'
                        '<a rel="mw:WikiLink" href="/wiki/go#English" title="go">go</a></i></span></span>'
                    )
                },
                {
                    "definition": (
                        '<span class="usage-label-sense" about="#mwt22" typeof="mw:Transclusion"></span> '
                        '<span class="form-of-definition use-with-mention" about="#mwt23" typeof="mw:Transclusion">'
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#past_tense" title="Appendix:Glossary">past</a> '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#participle" title="Appendix:Glossary">participle</a> of '
                        '<span class="form-of-definition-link"><i class="Latn mention" lang="en">'
                        '<a rel="mw:WikiLink" href="/wiki/go#English" title="go">go</a></i></span></span>'
                        '<link rel="mw:PageProp/Category" href="./Category:English_past_participles#WENT" about="#mwt23">'
                    )
                },
                {
                    "definition": (
                        '<span class="usage-label-sense" about="#mwt27" typeof="mw:Transclusion"></span> '
                        '<span class="form-of-definition use-with-mention" about="#mwt28" typeof="mw:Transclusion">'
                        '<span class="inflection-of-conjoined">simple '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#past_tense" title="Appendix:Glossary">past</a></span> and '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#past_tense" title="Appendix:Glossary">past</a> '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#participle" title="Appendix:Glossary">participle</a> of '
                        '<span class="form-of-definition-link"><i class="Latn mention" lang="en">'
                        '<a rel="mw:WikiLink" href="/wiki/wend#English" title="wend">wend</a></i></span></span>'
                    )
                },
            ],
        },
        {
            "partOfSpeech": "Noun",
            "language": "English",
            "definitions": [
                {
                    "definition": (
                        '<span class="usage-label-sense" about="#mwt33" typeof="mw:Transclusion"></span> '
                        'A <a rel="mw:WikiLink" href="/wiki/course" title="course">course</a>; '
                        'a <a rel="mw:WikiLink" href="/wiki/way" title="way">way</a>, '
                        'a <a rel="mw:WikiLink" href="/wiki/path" title="path">path</a>; '
                        'a <a rel="mw:WikiLink" href="/wiki/journey" title="journey">journey</a>.'
                    )
                }
            ],
        },
    ],
    "nl": [
        {
            "partOfSpeech": "Verb",
            "language": "Dutch",
            "definitions": [
                {
                    "definition": (
                        '<span class="form-of-definition use-with-mention" about="#mwt53" typeof="mw:Transclusion">'
                        'inflection of <span class="form-of-definition-link"><i class="Latn mention" lang="nl">'
                        '<a rel="mw:WikiLink" href="/wiki/wennen#Dutch" title="wennen">wennen</a></i></span>:</span>'
                        '<ol about="#mwt53"><li><span class="form-of-definition use-with-mention">sub</span></li></ol>'
                    )
                },
                {
                    "definition": (
                        '<span class="form-of-definition use-with-mention">'
                        '<span class="inflection-of-conjoined">second/third-person</span> singular present indicative</span>'
                    )
                },
            ],
        }
    ],
}

GO_FIXTURE = {
    "en": [
        {
            "partOfSpeech": "Verb",
            "language": "English",
            "definitions": [
                {"definition": "To move from one place to another.", "examples": ["Let's go home."]},
                {"definition": "To depart; to leave."},
                {"definition": "To function or work."},
                {"definition": "Fourth sense beyond max_defs."},
            ],
        }
    ]
}

WEND_FIXTURE = {
    "en": [
        {
            "partOfSpeech": "Verb",
            "language": "English",
            "definitions": [
                {"definition": "To direct or turn; to proceed."},
            ],
        }
    ]
}

# Shaped like real en.wiktionary.org/api/rest_v1/page/definition/hablo responses.
HABLO_FIXTURE = {
    "other": [
        {
            "partOfSpeech": "Verb",
            "language": "Central Bikol",
            "definitions": [{"definition": 'to <a rel="mw:WikiLink" href="/wiki/eat" title="eat">eat</a>'}],
        }
    ],
    "es": [
        {
            "partOfSpeech": "Verb",
            "language": "Spanish",
            "definitions": [
                {
                    "definition": (
                        '<span class="form-of-definition use-with-mention" about="#mwt12" typeof="mw:Transclusion">'
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#first_person" title="Appendix:Glossary">first-person</a> '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#singular_number" title="Appendix:Glossary">singular</a> '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#present_tense" title="Appendix:Glossary">present</a> '
                        '<a rel="mw:WikiLink" href="/wiki/Appendix:Glossary#indicative_mood" title="Appendix:Glossary">indicative</a> of '
                        '<span class="form-of-definition-link"><i class="Latn mention" lang="es">'
                        '<a rel="mw:WikiLink" href="/wiki/hablar#Spanish" title="hablar">hablar</a></i></span></span>'
                    )
                }
            ],
        }
    ],
}

HABLAR_FIXTURE = {
    "es": [
        {
            "partOfSpeech": "Verb",
            "language": "Spanish",
            "definitions": [
                {"definition": "to speak, to talk", "examples": ["Quiero hablar contigo."]},
                {"definition": "to converse"},
            ],
        }
    ]
}


def _reply(status=200, data=None):
    resp = Mock(status_code=status, headers={})
    resp.json.return_value = data if data is not None else {}
    resp.raise_for_status.side_effect = (
        requests.HTTPError(str(status)) if status >= 400 else None
    )
    return resp


def _make_session(pages):
    requested = []

    def get(url, headers=None, timeout=15):
        key = url.rsplit("/", 1)[-1]
        requested.append(key)
        value = pages.get(key)
        if isinstance(value, Exception):
            raise value
        if value is None:
            return _reply(404)
        return _reply(200, value)

    session = Mock()
    session.get.side_effect = get
    session.requested = requested
    return session


def _form_of_def(text, href=None, title=None):
    if href is not None:
        title_attr = f' title="{title}"' if title is not None else ""
        link = f'<span class="form-of-definition-link"><a href="{href}"{title_attr}>link</a></span>'
    elif title is not None:
        link = f'<span class="form-of-definition-link"><a title="{title}">link</a></span>'
    else:
        link = ""
    return f'<span class="form-of-definition use-with-mention">{text}{link}</span>'


class OnlineInflectedFormsTests(unittest.TestCase):

    def test_went_follows_go_and_wend_and_keeps_form_of_lines(self):
        session = _make_session({"went": WENT_FIXTURE, "go": GO_FIXTURE, "wend": WEND_FIXTURE})
        defs = wiktionary.fetch_definitions("went", lang="en", max_defs=3, session=session)
        self.assertEqual(session.requested, ["went", "go", "wend"])
        self.assertEqual(defs, [
            ("Verb", "simple past of go", []),
            ("Verb", "past participle of go", []),
            ("Verb", "simple past and past participle of wend", []),
            ("Verb — go", "To move from one place to another.", ["Let's go home."]),
            ("Verb — go", "To depart; to leave.", []),
            ("Verb — go", "To function or work.", []),
            ("Verb — wend", "To direct or turn; to proceed.", []),
        ])
        rendered = cards.format_back(defs)
        self.assertIn("<h3 class='pos'>Verb — go</h3>", rendered)
        self.assertIn("<h3 class='pos'>Verb — wend</h3>", rendered)

    def test_went_dutch_subsense_without_link_still_follows_parent_lemma(self):
        wennen = {
            "nl": [{"partOfSpeech": "Verb", "language": "Dutch",
                    "definitions": [{"definition": "to get used to"}]}]
        }
        session = _make_session({"went": WENT_FIXTURE, "wennen": wennen})
        defs = wiktionary.fetch_definitions("went", lang="nl", max_defs=3, session=session)
        self.assertEqual(session.requested, ["went", "wennen"])
        self.assertEqual(defs[-1], ("Verb — wennen", "to get used to", []))

    def test_hablo_follows_hablar_in_spanish(self):
        session = _make_session({"hablo": HABLO_FIXTURE, "hablar": HABLAR_FIXTURE})
        defs = wiktionary.fetch_definitions("hablo", lang="es", max_defs=3, session=session)
        self.assertEqual(session.requested, ["hablo", "hablar"])
        self.assertEqual(defs, [
            ("Verb", "first-person singular present indicative of hablar", []),
            ("Verb — hablar", "to speak, to talk", ["Quiero hablar contigo."]),
            ("Verb — hablar", "to converse", []),
        ])

    def test_word_with_own_meanings_is_not_followed(self):
        # With max_defs=10, "went" includes its Noun sense, so it is NOT followed.
        session = _make_session({"went": WENT_FIXTURE, "go": GO_FIXTURE, "wend": WEND_FIXTURE})
        defs = wiktionary.fetch_definitions("went", lang="en", max_defs=10, session=session)
        self.assertEqual(session.requested, ["went"])
        self.assertEqual(len(defs), 4)
        self.assertEqual(defs[-1], ("Noun", "A course; a way, a path; a journey.", []))

    def test_mixed_form_of_and_own_meaning_not_followed(self):
        mixed = {
            "en": [{"partOfSpeech": "Noun", "language": "English", "definitions": [
                {"definition": _form_of_def("plural of ", "/wiki/foo#English", "foo")},
                {"definition": "A completely independent meaning."},
            ]}]
        }
        session = _make_session({"foos": mixed, "foo": GO_FIXTURE})
        defs = wiktionary.fetch_definitions("foos", lang="en", max_defs=3, session=session)
        self.assertEqual(session.requested, ["foos"])
        self.assertEqual([d[1] for d in defs], ["plural of link", "A completely independent meaning."])

    def test_href_decoding_and_title_fallback(self):
        pages = {
            "form": {"fr": [{"partOfSpeech": "Noun", "language": "French", "definitions": [
                {"definition": _form_of_def("plural of ", "/wiki/caf%C3%A9#French", "wrong-title")},
                {"definition": _form_of_def("form of ", title="être")},
            ]}]},
            "caf%C3%A9": {"fr": [{"partOfSpeech": "Noun", "language": "French", "definitions": [
                {"definition": "coffee"},
            ]}]},
            "%C3%AAtre": {"fr": [{"partOfSpeech": "Verb", "language": "French", "definitions": [
                {"definition": "to be"},
            ]}]},
        }
        session = _make_session(pages)
        defs = wiktionary.fetch_definitions("form", lang="fr", max_defs=3, session=session)
        self.assertEqual(session.requested, ["form", "caf%C3%A9", "%C3%AAtre"])
        self.assertEqual(defs[2:], [
            ("Noun — café", "coffee", []),
            ("Verb — être", "to be", []),
        ])

    def test_lemma_404_and_network_error_keep_form_of_lines(self):
        for outcome in (None, requests.ConnectionError("boom")):
            with self.subTest(outcome=type(outcome).__name__):
                session = _make_session({"hablo": HABLO_FIXTURE, "hablar": outcome})
                defs = wiktionary.fetch_definitions("hablo", lang="es", max_defs=3, session=session)
                self.assertEqual(defs, [
                    ("Verb", "first-person singular present indicative of hablar", []),
                ])

    def test_no_recursion_and_max_two_lemmas_and_no_self_lookup(self):
        pages = {
            "start": {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": [
                {"definition": _form_of_def("self ", "/wiki/start#English", "start")},
                {"definition": _form_of_def("first ", "/wiki/one#English", "one")},
                {"definition": _form_of_def("first again ", "/wiki/one#English", "one")},
                {"definition": _form_of_def("second ", "/wiki/two#English", "two")},
                {"definition": _form_of_def("third ", "/wiki/three#English", "three")},
            ]}]},
            "one": {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": [
                {"definition": _form_of_def("nested ", "/wiki/deep#English", "deep")},
            ]}]},
            "two": {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": [
                {"definition": "meaning two"},
            ]}]},
            "three": {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": [
                {"definition": "meaning three"},
            ]}]},
            "deep": {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": [
                {"definition": "should never be fetched"},
            ]}]},
        }
        session = _make_session(pages)
        defs = wiktionary.fetch_definitions("start", lang="en", max_defs=10, session=session)
        self.assertEqual(session.requested, ["start", "one", "two"])
        self.assertNotIn("deep", session.requested)
        self.assertNotIn("three", session.requested)
        self.assertEqual(defs[5:], [
            ("Verb — one", "nested link", []),
            ("Verb — two", "meaning two", []),
        ])

    def test_follow_forms_false_does_not_fetch_lemma(self):
        session = _make_session({"hablo": HABLO_FIXTURE, "hablar": HABLAR_FIXTURE})
        defs = wiktionary.fetch_definitions("hablo", lang="es", max_defs=3, session=session,
                                            follow_forms=False)
        self.assertEqual(session.requested, ["hablo"])
        self.assertEqual(defs, [
            ("Verb", "first-person singular present indicative of hablar", []),
        ])

    def test_extra_lemma_request_respects_fetch_many_rate_limiter(self):
        cond = threading.Condition()
        now = 0.0
        heap = []
        woken = 0
        starts = []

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

        pages = {"hablo": HABLO_FIXTURE, "hablar": HABLAR_FIXTURE, "hola": {
            "es": [{"partOfSpeech": "Interjection", "language": "Spanish",
                    "definitions": [{"definition": "hello"}]}]
        }}

        class TimedSession:
            def get(self, url, headers=None, timeout=15):
                key = url.rsplit("/", 1)[-1]
                with cond:
                    starts.append((key, now))
                    cond.notify_all()
                return _reply(200, pages[key])

            def close(self):
                pass

        with closing(wiktionary.fetch_many(
            ["hablo", "hola"],
            lambda word, session: wiktionary.fetch_definitions(word, "es", session=session),
            delay=0.5,
            workers=2,
            session_factory=TimedSession,
            _clock=fake_monotonic,
            _sleep=fake_sleep,
        )) as results:
            output = list(results)

        self.assertEqual([w for w, _, _ in output], ["hablo", "hola"])
        self.assertTrue(all(err is None for _, _, err in output))
        self.assertEqual(sorted(w for w, _ in starts), ["hablar", "hablo", "hola"])
        times = sorted(t for _, t in starts)
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, 0.5)


class DeckFlagTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def test_no_follow_forms_flag_online(self):
        calls = []

        def fake_fetch(*args, **kwargs):
            calls.append((args, kwargs))
            return [("Verb", "first-person singular of hablar", [])]

        with patch("sys.argv", ["deck", "hablo", "--lang", "es", "--no-follow-forms", "--tsv", "out.tsv"]), \
                patch.object(deck, "fetch_definitions", side_effect=fake_fetch), \
                patch("builtins.print"):
            deck.main()

        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][1].get("follow_forms"), False)

    def test_no_follow_forms_flag_offline(self):
        db = self.root / "words.db"
        db.touch()
        with patch("sys.argv", ["deck", "hablo", "--lang", "es", "--offline", str(db),
                                "--no-follow-forms", "--tsv", "out.tsv"]), \
                patch.object(deck.offline, "fetch_definitions",
                             return_value=[("Verb", "first-person singular of hablar", [])]) as mock_off, \
                patch("builtins.print"):
            deck.main()

        mock_off.assert_called_once()
        self.assertIs(mock_off.call_args.kwargs.get("follow_forms"), False)


class OfflineInflectedFormsTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "words.db")
        self.dump = str(self.root / "words.jsonl.gz")
        self.addCleanup(self.close)

    def close(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn is not None:
            conn.close()

    def build(self, entries):
        with gzip.open(self.dump, "wt", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")
        offline.build(self.dump, self.db, progress=lambda *_: None)

    def test_compact_senses_keeps_form_of_only_when_present(self):
        senses = [
            {"glosses": ["plain gloss"], "examples": [{"text": "ex"}]},
            {"glosses": ["empty form_of"], "form_of": []},
            {"glosses": ["simple past of go"], "form_of": [{"word": "go"}, {"word": "go"}, {"word": "wend"}]},
        ]
        self.assertEqual(offline.compact_senses(senses), [
            ["plain gloss", ["ex"]],
            ["empty form_of", []],
            ["simple past of go", [], ["go", "wend"]],
        ])

    def test_reads_old_two_element_rows_and_new_three_element_rows(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE entries (word TEXT, word_lower TEXT, lang_code TEXT, pos TEXT, senses TEXT)")
            db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                       ("old", "old", "en", "Noun", json.dumps([["an old sense", ["e"]]])))
            db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                       ("went", "went", "en", "Verb", json.dumps([["simple past of go", [], ["go"]]])))
            db.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                       ("go", "go", "en", "Verb", json.dumps([["to move", ["Let's go."]]])))
            db.execute("CREATE INDEX by_word ON entries (lang_code, word)")
            db.execute("CREATE INDEX by_word_lower ON entries (lang_code, word_lower)")

        self.assertEqual(offline.fetch_definitions("old", "en", db_path=self.db),
                         [("Noun", "an old sense", ["e"])])
        self.assertEqual(offline.fetch_definitions("went", "en", db_path=self.db), [
            ("Verb", "simple past of go", []),
            ("Verb — go", "to move", ["Let's go."]),
        ])
        self.assertEqual(offline.fetch_definitions("went", "en", db_path=self.db, follow_forms=False), [
            ("Verb", "simple past of go", []),
        ])

    def test_build_and_follow_respects_max_two_lemmas_and_no_recursion(self):
        self.build([
            {"word": "start", "lang_code": "en", "pos": "verb", "senses": [
                {"glosses": ["form of start"], "form_of": [{"word": "start"}]},
                {"glosses": ["form of one"], "form_of": [{"word": "one"}]},
                {"glosses": ["form of two"], "form_of": [{"word": "two"}]},
                {"glosses": ["form of three"], "form_of": [{"word": "three"}]},
            ]},
            {"word": "one", "lang_code": "en", "pos": "verb", "senses": [
                {"glosses": ["form of deep"], "form_of": [{"word": "deep"}]},
            ]},
            {"word": "two", "lang_code": "en", "pos": "verb", "senses": [
                {"glosses": ["meaning two"]},
            ]},
            {"word": "three", "lang_code": "en", "pos": "verb", "senses": [
                {"glosses": ["meaning three"]},
            ]},
            {"word": "deep", "lang_code": "en", "pos": "verb", "senses": [
                {"glosses": ["should not follow"]},
            ]},
        ])
        defs = offline.fetch_definitions("start", "en", max_defs=10, db_path=self.db)
        self.assertEqual(defs, [
            ("Verb", "form of start", []),
            ("Verb", "form of one", []),
            ("Verb", "form of two", []),
            ("Verb", "form of three", []),
            ("Verb — one", "form of deep", []),
            ("Verb — two", "meaning two", []),
        ])


class InflectedFormPropertyTests(unittest.TestCase):

    def test_property_online_and_offline_invariants(self):
        rng = random.Random(20261218)
        vocab = ["alpha", "beta", "gamma", "delta", "epsilon"]
        followed_online = 0
        followed_offline = 0
        for trial in range(40):
            word = vocab[0]
            max_defs = rng.randint(1, 5)
            n_word_defs = rng.randint(1, 5)
            all_form_of = rng.choice([True, False])
            online_defs = []
            offline_senses = []
            form_lines = []
            for i in range(n_word_defs):
                is_form = True if all_form_of else rng.choice([True, False])
                if is_form:
                    targets = rng.sample(vocab, k=rng.randint(0, 3))
                    if targets:
                        html_def = _form_of_def(f"form {i} of ", f"/wiki/{targets[0]}#English", targets[0])
                        text = f"form {i} of link"
                    else:
                        html_def = _form_of_def(f"form {i}")
                        text = f"form {i}"
                    online_defs.append({"definition": html_def})
                    offline_senses.append({"glosses": [text], **({"form_of": [{"word": t} for t in targets]} if targets else {})})
                    if len(form_lines) < max_defs:
                        form_lines.append(text)
                else:
                    text = f"own {i}"
                    online_defs.append({"definition": text})
                    offline_senses.append({"glosses": [text]})
                    if len(form_lines) < max_defs:
                        form_lines.append(text)

            pages = {
                word: {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": online_defs}]}
            }
            for other in vocab[1:]:
                pages[other] = {"en": [{"partOfSpeech": "Verb", "language": "English", "definitions": [
                    {"definition": f"{other} def {k}"} for k in range(rng.randint(1, 6))
                ]}]}

            with self.subTest(trial=trial, max_defs=max_defs, all_form_of=all_form_of):
                session = _make_session(pages)
                res_online = wiktionary.fetch_definitions(word, "en", max_defs=max_defs, session=session)
                # Never looks up the word itself again.
                self.assertEqual(session.requested.count(word), 1)
                # Original definitions (including form-of lines) are always preserved first.
                self.assertEqual([d[1] for d in res_online[:len(form_lines)]], form_lines)
                # Lemma definitions per lemma never exceed max_defs, and at most 2 lemmas.
                lemma_counts = {}
                for pos, _, _ in res_online[len(form_lines):]:
                    self.assertIn(" — ", pos)
                    lemma = pos.split(" — ", 1)[1]
                    self.assertNotEqual(lemma.casefold(), word.casefold())
                    lemma_counts[lemma] = lemma_counts.get(lemma, 0) + 1
                self.assertLessEqual(len(lemma_counts), 2)
                if lemma_counts:
                    followed_online += 1
                for lemma, count in lemma_counts.items():
                    self.assertLessEqual(count, max_defs)

                # Same invariants offline.
                with tempfile.TemporaryDirectory() as td:
                    db_path = str(Path(td) / "t.db")
                    dump_path = str(Path(td) / "t.jsonl")
                    try:
                        entries = [{"word": word, "lang_code": "en", "pos": "verb", "senses": offline_senses}]
                        for other in vocab[1:]:
                            entries.append({
                                "word": other, "lang_code": "en", "pos": "verb",
                                "senses": [{"glosses": [d["definition"]]}
                                           for d in pages[other]["en"][0]["definitions"]],
                            })
                        Path(dump_path).write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
                        offline.build(dump_path, db_path, progress=lambda *_: None)
                        res_offline = offline.fetch_definitions(word, "en", max_defs=max_defs, db_path=db_path)
                        self.assertEqual([d[1] for d in res_offline[:len(form_lines)]], form_lines)
                        off_counts = {}
                        for pos, _, _ in res_offline[len(form_lines):]:
                            self.assertIn(" — ", pos)
                            lemma = pos.split(" — ", 1)[1]
                            self.assertNotEqual(lemma.casefold(), word.casefold())
                            off_counts[lemma] = off_counts.get(lemma, 0) + 1
                        self.assertLessEqual(len(off_counts), 2)
                        if off_counts:
                            followed_offline += 1
                        for lemma, count in off_counts.items():
                            self.assertLessEqual(count, max_defs)
                    finally:
                        offline._languages.pop(db_path, None)
                        conn = offline._connections.pop(db_path, None)
                        if conn is not None:
                            conn.close()
        self.assertGreater(followed_online, 0)
        self.assertGreater(followed_offline, 0)


if __name__ == "__main__":
    unittest.main()
