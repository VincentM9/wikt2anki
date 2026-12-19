"""Tests for the Anki add-on (addon/) and its packager (python run.py addon)."""

import ast
import importlib.util
import json
import os
import random
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import run
from wikt2anki import __main__ as entry
from wikt2anki import cards
from wikt2anki.dictionary import offline

ROOT = Path(__file__).resolve().parents[1]
ADDON_DIR = ROOT / "addon"


def _load_addon_from_zip(zip_path, package_name="_test_wikt2anki_addon"):
    """Extract a built .ankiaddon zip into a temp directory and import it as a package."""
    temp = tempfile.TemporaryDirectory()
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(temp.name)
    pkg_dir = Path(temp.name)
    # Remove any prior import under this synthetic package name.
    for name in list(sys.modules):
        if name == package_name or name.startswith(package_name + "."):
            del sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        package_name,
        pkg_dir / "__init__.py",
        submodule_search_locations=[str(pkg_dir)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[package_name] = module
    spec.loader.exec_module(module)
    return temp, module


def _read_apkg_notes(apkg_path):
    """Return ({guid: (model_name, fields_list)}, {model_name: model_dict}) from an .apkg."""
    with tempfile.TemporaryDirectory() as tmp:
        with zipfile.ZipFile(apkg_path) as archive:
            archive.extract("collection.anki2", tmp)
        db_path = Path(tmp) / "collection.anki2"
        with closing(sqlite3.connect(db_path)) as db:
            models_raw, = db.execute("SELECT models FROM col").fetchone()
            models = {m["name"]: m for m in json.loads(models_raw).values()}
            model_names = {int(mid): m["name"] for mid, m in json.loads(models_raw).items()}
            notes = {}
            for guid, mid, flds in db.execute("SELECT guid, mid, flds FROM notes"):
                notes[guid] = (model_names[mid], flds.split("\x1f"))
            return notes, models


def _has_runtime_union_annotation(tree):
    """Detect PEP 604 `X | Y` inside annotations, which parses on 3.9 but fails at runtime."""
    def contains_bitor(node):
        return node is not None and any(
            isinstance(child, ast.BinOp) and isinstance(child.op, ast.BitOr)
            for child in ast.walk(node)
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and contains_bitor(node.annotation):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if contains_bitor(node.returns):
                return True
            all_args = (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
            )
            if node.args.vararg:
                all_args.append(node.args.vararg)
            if node.args.kwarg:
                all_args.append(node.args.kwarg)
            if any(contains_bitor(arg.annotation) for arg in all_args):
                return True
    return False


class _FakeDB:
    def __init__(self, notes_by_id):
        self._notes_by_id = notes_by_id

    def scalar(self, query, *args):
        if "from notes where guid" in query.lower():
            target = args[0]
            for note_id, note in self._notes_by_id.items():
                if note.guid == target:
                    return note_id
            return None
        raise AssertionError(f"Unexpected SQL query: {query}")


class _FakeNote:
    def __init__(self, model, note_id=None):
        self.id = note_id
        self.model = model
        self.guid = ""
        self._fields = {f["name"]: "" for f in model["flds"]}
        self.deck_id = None

    def __getitem__(self, key):
        return self._fields[key]

    def __setitem__(self, key, value):
        if key not in self._fields:
            raise KeyError(key)
        self._fields[key] = value

    def fields_list(self):
        return [self._fields[f["name"]] for f in self.model["flds"]]


class _FakeModels:
    def __init__(self):
        self._by_name = {}
        self._next_id = 100

    def by_name(self, name):
        return self._by_name.get(name)

    def new(self, name):
        return {"name": name, "flds": [], "tmpls": [], "css": ""}

    def new_field(self, name):
        return {"name": name}

    def add_field(self, model, field):
        model["flds"].append(field)

    def new_template(self, name):
        return {"name": name, "qfmt": "", "afmt": ""}

    def add_template(self, model, template):
        model["tmpls"].append(template)

    def add(self, model):
        model["id"] = self._next_id
        self._next_id += 1
        self._by_name[model["name"]] = model
        return model


class _FakeDecks:
    def __init__(self, initial=()):
        self._decks = {}
        self._next_id = 1
        for name in initial:
            self.id(name)

    def all_names(self):
        return sorted(self._decks)

    def id(self, name):
        if name not in self._decks:
            self._decks[name] = self._next_id
            self._next_id += 1
        return self._decks[name]


class _FakeCollection:
    def __init__(self, decks=("Default",)):
        self.decks = _FakeDecks(decks)
        self.models = _FakeModels()
        self.notes = {}
        self._next_note_id = 1
        self.db = _FakeDB(self.notes)
        self.added_calls = 0
        self.updated_calls = 0

    def new_note(self, model):
        return _FakeNote(model)

    def add_note(self, note, deck_id):
        if any(existing.guid == note.guid for existing in self.notes.values()):
            raise RuntimeError(f"Duplicate GUID: {note.guid}")
        note.id = self._next_note_id
        self._next_note_id += 1
        note.deck_id = deck_id
        self.notes[note.id] = note
        self.added_calls += 1

    def get_note(self, note_id):
        return self.notes[note_id]

    def update_note(self, note):
        self.notes[note.id] = note
        self.updated_calls += 1


def _make_fake_aqt(col=None):
    """Build fake `aqt` and `aqt.qt` modules for testing addon/__init__.py."""
    aqt = types.ModuleType("aqt")
    qt = types.ModuleType("aqt.qt")

    actions = []

    class FakeSignal:
        def __init__(self):
            self.slots = []

        def connect(self, fn):
            self.slots.append(fn)

    class FakeAction:
        def __init__(self, text, parent=None):
            self.text = text
            self.parent = parent
            self.triggered = FakeSignal()

    class FakeMenu:
        def __init__(self):
            self.actions = []

        def addAction(self, action):
            self.actions.append(action)

    class FakeTaskman:
        def __init__(self):
            self.background_calls = []
            self.main_calls = []

        def run_in_background(self, task, on_done=None):
            self.background_calls.append((task, on_done))

        def run_on_main(self, fn):
            self.main_calls.append(fn)
            fn()

    class FakeMW:
        def __init__(self):
            self.col = col if col is not None else _FakeCollection()
            self.form = types.SimpleNamespace(menuTools=FakeMenu())
            self.taskman = FakeTaskman()
            self.reset_count = 0

        def reset(self):
            self.reset_count += 1

    def qconnect(signal, slot):
        signal.connect(slot)

    mw = FakeMW()
    aqt.mw = mw
    aqt.qt = qt
    qt.QAction = FakeAction
    qt.qconnect = qconnect
    # Minimal widget stubs so dialog module can import cleanly when loaded.
    for name in (
        "QCheckBox", "QComboBox", "QDialog", "QDialogButtonBox", "QFormLayout",
        "QHBoxLayout", "QLabel", "QLineEdit", "QMessageBox", "QPlainTextEdit",
        "QProgressDialog", "QPushButton", "QSpinBox", "QVBoxLayout",
    ):
        setattr(qt, name, type(name, (), {}))
    actions.append(mw)
    return aqt, qt, mw


class AddonBuildTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out_path = Path(self.temp.name) / "wikt2anki.ankiaddon"

    def test_command_is_registered(self):
        self.assertIn("addon", run.COMMANDS)
        self.assertIn("addon", entry.COMMANDS)

    def test_build_creates_valid_zip_without_unwanted_files(self):
        from wikt2anki import addon_build

        # Plant unwanted decoy files inside addon/ check: only allowlisted files are packaged.
        result = addon_build.build_addon(self.out_path)
        self.assertEqual(Path(result), self.out_path)
        self.assertTrue(self.out_path.is_file())

        with zipfile.ZipFile(self.out_path) as archive:
            names = archive.namelist()
            self.assertIn("__init__.py", names)
            self.assertIn("manifest.json", names)
            self.assertIn("core.py", names)
            self.assertIn("dialog.py", names)
            self.assertIn("cards_compat.py", names)
            self.assertIn("cards_data.py", names)
            self.assertIn("wiktionary.py", names)
            for name in names:
                with self.subTest(entry=name):
                    self.assertNotIn("/", name)  # flat add-on root
                    self.assertNotIn("__pycache__", name)
                    self.assertFalse(name.endswith(".pyc"))
                    self.assertNotEqual(name, ".env")
                    self.assertFalse(name.startswith("test"))
                    self.assertFalse(name.startswith("data"))
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["package"], "wikt2anki")
            self.assertTrue(manifest["name"])

    def test_every_py_file_in_addon_parses_as_python_3_9(self):
        from wikt2anki import addon_build

        addon_build.build_addon(self.out_path)
        with zipfile.ZipFile(self.out_path) as archive:
            py_files = [n for n in archive.namelist() if n.endswith(".py")]
            self.assertGreaterEqual(len(py_files), 5)
            for name in py_files:
                source = archive.read(name).decode("utf-8")
                with self.subTest(file=name):
                    tree = ast.parse(source, filename=name, feature_version=(3, 9))
                    self.assertFalse(
                        _has_runtime_union_annotation(tree),
                        f"{name} uses PEP 604 `X | Y` type annotation which fails at runtime on Python 3.9",
                    )

    def test_vendored_wiktionary_matches_app_module(self):
        from wikt2anki import addon_build

        addon_build.build_addon(self.out_path)
        expected = (ROOT / "wikt2anki" / "dictionary" / "wiktionary.py").read_bytes()
        with zipfile.ZipFile(self.out_path) as archive:
            self.assertEqual(archive.read("wiktionary.py"), expected)

    def test_build_ignores_pycache_and_env_in_source_dir(self):
        from wikt2anki import addon_build

        with tempfile.TemporaryDirectory() as fake_src:
            src = Path(fake_src)
            for item in ("manifest.json", "__init__.py", "core.py", "dialog.py", "cards_compat.py"):
                (src / item).write_bytes((ADDON_DIR / item).read_bytes())
            (src / ".env").write_text("SECRET=1\n")
            (src / "test_leak.py").write_text("print('leak')\n")
            cache = src / "__pycache__"
            cache.mkdir()
            (cache / "core.cpython-311.pyc").write_bytes(b"pyc")
            data = src / "data"
            data.mkdir()
            (data / "wiktionary.db").write_bytes(b"db")
            addon_build.build_addon(self.out_path, addon_dir=src)

        with zipfile.ZipFile(self.out_path) as archive:
            names = set(archive.namelist())
            self.assertNotIn(".env", names)
            self.assertNotIn("test_leak.py", names)
            self.assertNotIn("wiktionary.db", names)
            self.assertFalse(any("__pycache__" in n for n in names))
            self.assertFalse(any(n.startswith("data/") or n == "data" for n in names))


class AddonLogicTests(unittest.TestCase):

    def setUp(self):
        from wikt2anki import addon_build

        self.build_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.build_temp.cleanup)
        self.zip_path = Path(self.build_temp.name) / "wikt2anki.ankiaddon"
        addon_build.build_addon(self.zip_path)

        self.aqt, self.qt, self.mw = _make_fake_aqt()
        self.anki = types.ModuleType("anki")
        self.sys_patch = patch.dict(sys.modules, {"aqt": self.aqt, "aqt.qt": self.qt, "anki": self.anki})
        self.sys_patch.start()
        self.addCleanup(self.sys_patch.stop)

        self.pkg_temp, self.pkg = _load_addon_from_zip(self.zip_path)
        self.addCleanup(self.pkg_temp.cleanup)
        self.core = sys.modules[self.pkg.__name__ + ".core"]
        self.cards_compat = sys.modules[self.pkg.__name__ + ".cards_compat"]

    def test_registers_tools_menu_item(self):
        actions = self.mw.form.menuTools.actions
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].text, "Wiktionary cards…")
        self.assertEqual(len(actions[0].triggered.slots), 1)

    def test_generated_data_matches_app_cards_and_languages(self):
        self.assertEqual(self.cards_compat.WORD_FIELDS, cards.WORD_FIELDS)
        self.assertEqual(self.cards_compat.CARD_CSS, cards.CARD_CSS)
        self.assertEqual(self.cards_compat.LANGUAGE_NAMES, offline.LANGUAGE_NAMES)
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.assertEqual(
                    self.cards_compat.word_model_name(reverse),
                    cards.word_model_name(reverse),
                )
                self.assertEqual(
                    self.cards_compat.word_model_templates(reverse),
                    cards.word_model_templates(reverse),
                )

    def test_note_fields_and_guids_match_write_apkg_property(self):
        rng = random.Random(20261219)
        sample_words = [
            "hello", "casa", "pomme", "foo_bar", "_leading", "trailing_",
            "a__b", "ice cream", "café", "日本語", "a & b <c>", "100%",
        ]
        sample_langs = ["en", "es", "fr", "de", "ja", "zh-cn"]
        sample_decks = ["Wiktionary Vocabulary", "Spanish", "My_Deck__1", "Café & Tea"]

        for trial in range(12):
            deck_name = rng.choice(sample_decks)
            reverse = bool(trial % 2)
            count = rng.randint(1, 5)
            chosen_cards = []
            for _ in range(count):
                word = rng.choice(sample_words)
                lang = rng.choice(sample_langs)
                defs = [
                    ("Noun", f"meaning of {word} ({lang})", [f"Example for {word}."]),
                    ("Verb", f"to {word} <now> & then", []),
                ]
                back = self.cards_compat.format_back(defs)
                source = f"https://en.wiktionary.org/wiki/{word.replace(' ', '_')}"
                chosen_cards.append((word, back, source, lang))

            with self.subTest(trial=trial, deck=deck_name, reverse=reverse):
                apkg_path = Path(self.build_temp.name) / f"trial-{trial}.apkg"
                cards.write_apkg(chosen_cards, deck_name, apkg_path, reverse=reverse)
                apkg_notes, apkg_models = _read_apkg_notes(apkg_path)

                col = _FakeCollection()
                result = self.core.apply_cards_to_collection(col, chosen_cards, deck_name, reverse=reverse)
                addon_notes = {
                    note.guid: (note.model["name"], note.fields_list())
                    for note in col.notes.values()
                }
                self.assertEqual(addon_notes, apkg_notes)
                self.assertEqual(result.added + result.updated, len(apkg_notes))

                model_name = cards.word_model_name(reverse)
                self.assertIn(model_name, col.models._by_name)
                addon_model = col.models.by_name(model_name)
                apkg_model = apkg_models[model_name]
                self.assertEqual(
                    [f["name"] for f in addon_model["flds"]],
                    [f["name"] for f in apkg_model["flds"]],
                )
                self.assertEqual(
                    [(t["name"], t["qfmt"], t["afmt"]) for t in addon_model["tmpls"]],
                    [(t["name"], t["qfmt"], t["afmt"]) for t in apkg_model["tmpls"]],
                )
                self.assertEqual(addon_model["css"], apkg_model["css"])

    def test_reuses_existing_note_type_and_updates_existing_guid(self):
        col = _FakeCollection(decks=("Default", "Spanish"))
        custom_model = col.models.new(cards.word_model_name(False))
        for name in cards.WORD_FIELDS:
            col.models.add_field(custom_model, col.models.new_field(name))
        tmpl = col.models.new_template("Custom")
        tmpl["qfmt"] = "{{Word}}"
        tmpl["afmt"] = "{{Definition}}"
        col.models.add_template(custom_model, tmpl)
        custom_model["css"] = "/* user custom css */"
        col.models.add(custom_model)

        first = [("casa", "<ol><li>house</li></ol>", "https://en.wiktionary.org/wiki/casa", "es")]
        r1 = self.core.apply_cards_to_collection(col, first, "Spanish", reverse=False)
        self.assertEqual((r1.added, r1.updated), (1, 0))
        self.assertEqual(len(col.notes), 1)
        self.assertEqual(col.models.by_name(cards.word_model_name(False))["css"], "/* user custom css */")
        original_note = next(iter(col.notes.values()))
        original_id = original_note.id
        original_guid = original_note.guid

        # Second run with updated definition must update in place instead of adding a duplicate.
        second = [("casa", "<ol><li>house</li><li>home</li></ol>", "https://en.wiktionary.org/wiki/casa", "es")]
        r2 = self.core.apply_cards_to_collection(col, second, "Spanish", reverse=False)
        self.assertEqual((r2.added, r2.updated), (0, 1))
        self.assertEqual(len(col.notes), 1)
        updated_note = col.get_note(original_id)
        self.assertEqual(updated_note.guid, original_guid)
        self.assertEqual(updated_note["Definition"], "<ol><li>house</li><li>home</li></ol>")

    def test_setup_packages_carry_the_apps_note_type_ids(self):
        # Anki won't let an add-on pick a note type id; importing these keeps the app's id,
        # so a later .apkg import doesn't make a "Wiktionary Word+" copy.
        import sqlite3
        with zipfile.ZipFile(self.zip_path) as archive:
            for reverse, name in ((False, "setup-word.apkg"), (True, "setup-word-reversed.apkg")):
                with self.subTest(reverse=reverse), tempfile.TemporaryDirectory() as tmp:
                    Path(tmp, "p.apkg").write_bytes(archive.read(name))
                    with zipfile.ZipFile(Path(tmp, "p.apkg")) as pkg:
                        pkg.extract("collection.anki2", tmp)
                    db = sqlite3.connect(Path(tmp, "collection.anki2"))
                    models = json.loads(db.execute("select models from col").fetchone()[0])
                    decks = json.loads(db.execute("select decks from col").fetchone()[0])
                    db.close()
                    (model,) = models.values()
                    self.assertEqual(model["name"], cards.word_model_name(reverse))
                    self.assertEqual(int(model["id"]),
                                     cards.stable_id("wikt2anki-model" + ("-rev" if reverse else "")))
                    self.assertIn(self.cards_compat.SETUP_DECK, [d["name"] for d in decks.values()])

    def test_missing_note_type_is_imported_then_setup_deck_removed(self):
        anki_collection = types.ModuleType("anki.collection")
        anki_collection.ImportAnkiPackageRequest = lambda **kw: kw
        anki_collection.ImportAnkiPackageOptions = lambda **kw: kw
        col = _FakeCollection()
        calls = []
        model_name = cards.word_model_name(False)

        def import_anki_package(request):
            calls.append(("import", os.path.basename(request["package_path"])))
            model = col.models.new(model_name)
            model["flds"] = [{"name": n} for n in cards.WORD_FIELDS]
            col.models.add(model)
            col.decks.id(self.cards_compat.SETUP_DECK)

        col.import_anki_package = import_anki_package
        col.decks.id_for_name = lambda name: col.decks._decks.get(name)
        col.decks.remove = lambda ids: calls.append(("remove_deck", list(ids)))
        col.find_notes = lambda query: [99] if self.cards_compat.SETUP_DECK in query else []
        col.remove_notes = lambda ids: calls.append(("remove_notes", list(ids)))
        with patch.dict(sys.modules, {"anki.collection": anki_collection}):
            model = self.core.ensure_note_type(col, reverse=False)
        self.assertEqual(model["name"], model_name)
        setup_deck_id = col.decks._decks[self.cards_compat.SETUP_DECK]
        self.assertEqual(calls, [("import", "setup-word.apkg"), ("remove_notes", [99]),
                                 ("remove_deck", [setup_deck_id])])

    def test_notes_get_the_same_language_tag_as_apkg_export(self):
        # The app's /known sync recognises wikt2anki notes by this tag.
        for lang in ("es", "fr", "zh-Hant"):
            with self.subTest(lang=lang):
                col = _FakeCollection(decks=("Default", "Deck"))
                rows = [("casa", "<ol><li>house</li></ol>", "https://en.wiktionary.org/wiki/casa", lang)]
                self.core.apply_cards_to_collection(col, rows, "Deck")
                note = next(iter(col.notes.values()))
                self.assertEqual(note.tags, [cards.language_tag(lang)])
                note.tags = ["mine", cards.language_tag(lang)]
                self.core.apply_cards_to_collection(col, rows, "Deck")
                self.assertEqual(note.tags, ["mine", cards.language_tag(lang)])

    def test_existing_note_type_missing_required_field_raises(self):
        col = _FakeCollection()
        broken = col.models.new(cards.word_model_name(False))
        col.models.add_field(broken, col.models.new_field("Word"))
        col.models.add(broken)

        sample = [("hola", "<ol><li>hello</li></ol>", "https://en.wiktionary.org/wiki/hola", "es")]
        with self.assertRaisesRegex(ValueError, "Definition"):
            self.core.apply_cards_to_collection(col, sample, "Spanish", reverse=False)

    def test_input_parsing_and_validation(self):
        cases = [
            ("es", "es"),
            ("ES", "es"),
            ("Spanish", "es"),
            ("  french ", "fr"),
            ("ja", "ja"),
            ("zh-cn", "zh-cn"),
            ("english", "en"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.core.resolve_language(raw), expected)

        for bad in ("", "   ", "klingon!", "123", "not a language"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.core.resolve_language(bad)

        words = self.core.parse_words("\n  casa  \n# comment\n\nCASA\ncasa\nperro\n")
        self.assertEqual(words, ["casa", "CASA", "perro"])

        req = self.core.validate_options(
            lang="Spanish",
            words_text="casa\nperro\n",
            deck="  Spanish Vocab  ",
            max_defs=3,
            include_examples=True,
            reverse=False,
        )
        self.assertEqual(req.lang, "es")
        self.assertEqual(req.words, ["casa", "perro"])
        self.assertEqual(req.deck, "Spanish Vocab")
        self.assertEqual(req.max_defs, 3)
        self.assertTrue(req.include_examples)
        self.assertFalse(req.reverse)

        for bad_max in (0, -1, 11, 100):
            with self.subTest(max_defs=bad_max):
                with self.assertRaises(ValueError):
                    self.core.validate_options("es", "casa", "Deck", bad_max, True, False)
        with self.assertRaises(ValueError):
            self.core.validate_options("es", "  \n# only comment\n", "Deck", 3, True, False)
        with self.assertRaises(ValueError):
            self.core.validate_options("es", "casa", "   ", 3, True, False)

    def test_lookup_words_handles_found_missing_errors_and_cancel(self):
        req = self.core.validate_options("es", "casa\nmissing\nbroken", "Spanish", 3, True, False)

        def fake_fetch(words, fetch_fn, **kwargs):
            for w in words:
                if w == "casa":
                    yield w, [("Noun", "house", ["Mi casa."])], None
                elif w == "missing":
                    yield w, [], None
                else:
                    yield w, None, RuntimeError("boom")

        seen = []
        with patch.object(self.core.wiktionary, "fetch_many", side_effect=fake_fetch):
            outcome = self.core.lookup_words(
                req,
                on_progress=lambda i, total, word: seen.append((i, total, word)),
            )
        self.assertFalse(outcome.cancelled)
        self.assertEqual(len(outcome.cards), 1)
        self.assertEqual(outcome.cards[0][0], "casa")
        self.assertEqual(outcome.cards[0][3], "es")
        self.assertEqual(outcome.cards[0][2], "https://en.wiktionary.org/wiki/casa")
        self.assertEqual(outcome.not_found, ["missing"])
        self.assertEqual(len(outcome.errors), 1)
        self.assertEqual(outcome.errors[0][0], "broken")
        self.assertEqual(seen, [(1, 3, "casa"), (2, 3, "missing"), (3, 3, "broken")])

        cancel = threading.Event()
        cancel.set()
        with patch.object(self.core.wiktionary, "fetch_many", side_effect=fake_fetch):
            cancelled = self.core.lookup_words(req, cancel_event=cancel)
        self.assertTrue(cancelled.cancelled)
        self.assertEqual(cancelled.cards, [])

    def test_format_summary(self):
        summary = self.core.format_summary(
            deck="Spanish",
            added=2,
            updated=1,
            not_found=["xyzzy"],
            errors=[("bad", "timeout")],
            cancelled=False,
        )
        self.assertIn("Added: 2", summary)
        self.assertIn("Updated: 1", summary)
        self.assertIn("Not found: 1", summary)
        self.assertIn("xyzzy", summary)
        self.assertIn("bad", summary)

        cancelled = self.core.format_summary(
            deck="Spanish",
            added=0,
            updated=0,
            not_found=[],
            errors=[],
            cancelled=True,
        )
        self.assertIn("Cancelled", cancelled)

    def test_background_lookup_applies_cards_resets_mw_and_shows_summary(self):
        dialog_mod = sys.modules[self.pkg.__name__ + ".dialog"]

        class FakeSignal:
            def __init__(self):
                self.slots = []

            def connect(self, fn):
                self.slots.append(fn)

            def emit(self):
                for fn in list(self.slots):
                    fn()

        class FakeProgress:
            def __init__(self, *args):
                self.canceled = FakeSignal()
                self.label = ""
                self.value = 0
                self.closed = False

            def setWindowTitle(self, _):
                pass

            def setAutoClose(self, _):
                pass

            def setAutoReset(self, _):
                pass

            def setMinimumDuration(self, _):
                pass

            def setValue(self, value):
                self.value = value

            def setLabelText(self, text):
                self.label = text

            def show(self):
                pass

            def close(self):
                self.closed = True

        class FakeFuture:
            def __init__(self, result=None, error=None):
                self._result = result
                self._error = error

            def result(self):
                if self._error is not None:
                    raise self._error
                return self._result

        messages = []

        class FakeMessageBox:
            @staticmethod
            def information(_parent, title, text):
                messages.append(("info", title, text))

            @staticmethod
            def critical(_parent, title, text):
                messages.append(("critical", title, text))

        req = self.core.validate_options("es", "casa\nmissing", "Spanish", 3, True, False)
        outcome = self.core.LookupOutcome(
            cards=[("casa", "<ol><li>house</li></ol>", "https://en.wiktionary.org/wiki/casa", "es")],
            not_found=["missing"],
        )

        with patch.object(dialog_mod, "QProgressDialog", FakeProgress), \
                patch.object(dialog_mod, "QMessageBox", FakeMessageBox), \
                patch.object(self.core, "lookup_words", return_value=outcome):
            dialog_mod._run_lookup(req)
            task, on_done = self.mw.taskman.background_calls.pop()
            result = task()
            on_done(FakeFuture(result=result))

        self.assertEqual(len(self.mw.col.notes), 1)
        self.assertEqual(self.mw.reset_count, 1)
        self.assertEqual(len(messages), 1)
        kind, _title, text = messages[0]
        self.assertEqual(kind, "info")
        self.assertIn("Added: 1", text)
        self.assertIn("Updated: 0", text)
        self.assertIn("Not found: 1", text)
        self.assertIn("missing", text)

        # Cancelling leaves the collection untouched and reports cancellation.
        messages.clear()
        captured_cancel = []

        def fake_cancel_lookup(request, on_progress=None, cancel_event=None):
            captured_cancel.append(cancel_event.is_set())
            return self.core.LookupOutcome(cancelled=True)

        with patch.object(dialog_mod, "QProgressDialog", FakeProgress) as progress_cls, \
                patch.object(dialog_mod, "QMessageBox", FakeMessageBox), \
                patch.object(self.core, "lookup_words", side_effect=fake_cancel_lookup):
            progress_instances = []
            orig_init = progress_cls.__init__

            def track_init(self_p, *args):
                orig_init(self_p, *args)
                progress_instances.append(self_p)

            with patch.object(progress_cls, "__init__", track_init):
                dialog_mod._run_lookup(req)
                progress_instances[0].canceled.emit()
                task, on_done = self.mw.taskman.background_calls.pop()
                result = task()
                on_done(FakeFuture(result=result))

        self.assertEqual(captured_cancel, [True])
        self.assertEqual(len(self.mw.col.notes), 1)
        self.assertEqual(self.mw.reset_count, 1)
        self.assertEqual(messages[0][0], "info")
        self.assertIn("Cancelled", messages[0][2])


if __name__ == "__main__":
    unittest.main()
