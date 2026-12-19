"""The package's entry point (python -m wikt2anki) and moving data from older versions."""

import errno
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wikt2anki import __main__ as entry
from wikt2anki import paths
from wikt2anki.dictionary import offline


class EntryPointTests(unittest.TestCase):

    def test_commands_and_old_script_names(self):
        for argv, module in [(["chat", "--no-menu"], "wikt2anki.chat.app"),
                             (["make_deck.py", "hola"], "wikt2anki.deck"),
                             (["dictionary", "languages"], "wikt2anki.dictionary.cli")]:
            with self.subTest(argv=argv), patch("sys.argv", ["x", *argv]), \
                    patch.object(entry.importlib, "import_module") as load:
                self.assertEqual(entry.main(argv), 0)
                load.assert_called_once_with(module)
                load.return_value.main.assert_called_once()
                self.assertEqual(sys.argv, [f"run.py {argv[0].replace('make_deck.py', 'deck')}",
                                            *argv[1:]])

    def test_help_and_unknown_commands(self):
        with patch("sys.stderr"):
            self.assertEqual(entry.main([]), 0)
            self.assertEqual(entry.main(["--help"]), 0)
            self.assertEqual(entry.main(["nope"]), 2)


class LegacyDatabaseTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.old_db = self.root / "wiktionary.db"
        for name, value in [("ROOT", str(self.root)), ("DATA_DIR", str(self.root / "data")),
                            ("DEFAULT_DB", str(self.root / "data" / "wiktionary.db"))]:
            patcher = patch.object(paths, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_database_and_downloads_move_into_data(self):
        with closing(sqlite3.connect(self.old_db)) as db:
            db.execute("CREATE TABLE entries (word)")
        for name in ("kaikki.org-dictionary-French.jsonl.gz", "notes.txt"):
            (self.root / name).write_text(name)
        with patch("sys.stderr"):
            paths.prepare_default_db(paths.DEFAULT_DB)
        self.assertEqual(sorted(os.listdir(self.root / "data")),
                         ["kaikki.org-dictionary-French.jsonl.gz", "wiktionary.db"])
        self.assertTrue((self.root / "notes.txt").exists())

    def test_legacy_downloads_stay_usable_and_directories_are_skipped(self):
        with closing(sqlite3.connect(self.old_db)) as db:
            db.execute("CREATE TABLE entries (word)")
        dump = self.root / "kaikki.org-dictionary-English.jsonl"
        dump.write_text("original")
        folder = self.root / "kaikki.org-dictionary-French.jsonl"
        folder.mkdir()
        paths.prepare_default_db(paths.DEFAULT_DB)
        self.assertTrue(folder.is_dir())
        self.assertEqual(dump.read_text(), "original")
        self.assertEqual((Path(paths.DATA_DIR) / dump.name).read_text(), "original")

    def test_explicit_database_and_build_input_stay_usable(self):
        from wikt2anki.dictionary import cli
        dump = self.root / "kaikki.org-dictionary-English.jsonl"
        dump.write_text('{"word":"cat","lang_code":"en","senses":[{"glosses":["a feline"]}]}\n')
        with patch("sys.argv", []), patch("builtins.print") as printed:
            entry.main(["dictionary", "build", str(dump), "--lang", "en", "--db", str(self.old_db)])
            try:
                entry.main(["dictionary", "lookup", "cat", "--db", str(self.old_db)])
                self.assertIn("a feline", str(printed.call_args))
                self.assertFalse(Path(paths.DEFAULT_DB).exists())
                with patch.object(cli, "DEFAULT_DB", paths.DEFAULT_DB):
                    entry.main(["dictionary", "build", str(dump), "--lang", "en"])
                self.assertTrue(dump.exists())
                self.assertTrue(self.old_db.exists())
                self.assertTrue(Path(paths.DEFAULT_DB).exists())
            finally:
                connection = offline._connections.pop(str(self.old_db), None)
                if connection:
                    connection.close()

    def test_snapshot_recovers_interrupted_transaction(self):
        with closing(sqlite3.connect(self.old_db)) as db, db:
            db.execute("CREATE TABLE entries (word)")
            db.executemany("INSERT INTO entries VALUES (?)", [("a" * 800,)] * 2500)
        subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=5')
db.execute("UPDATE entries SET word=replace(word, 'a', 'b')")
os._exit(0)
""", str(self.old_db)], check=True)
        self.assertTrue(Path(str(self.old_db) + "-journal").exists())
        paths.prepare_default_db(paths.DEFAULT_DB)
        with closing(sqlite3.connect(paths.DEFAULT_DB)) as db:
            count, = db.execute("SELECT COUNT(*) FROM entries WHERE word LIKE 'a%'").fetchone()
            self.assertEqual(count, 2500)

    def test_snapshot_includes_committed_wal_entries(self):
        with closing(sqlite3.connect(self.old_db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE entries (word)")
            db.execute("INSERT INTO entries VALUES ('cat')")
            db.commit()
            paths.prepare_default_db(paths.DEFAULT_DB)
        with closing(sqlite3.connect(paths.DEFAULT_DB)) as copy:
            self.assertEqual(copy.execute("SELECT word FROM entries").fetchall(), [("cat",)])

    def test_nothing_happens_without_an_old_database_or_with_a_new_one(self):
        paths.prepare_default_db(paths.DEFAULT_DB)
        self.assertFalse((self.root / "data").exists())
        (self.root / "data").mkdir()
        (self.root / "data" / "wiktionary.db").write_text("new")
        (self.root / "wiktionary.db").write_text("old")
        paths.prepare_default_db(paths.DEFAULT_DB)
        self.assertEqual((self.root / "data" / "wiktionary.db").read_text(), "new")

    def test_migrates_when_hard_links_are_unsupported(self):
        with closing(sqlite3.connect(self.old_db)) as db, db:
            db.execute("CREATE TABLE entries (word)")
            db.execute("INSERT INTO entries VALUES ('cat')")
        dump = self.root / "kaikki.org-dictionary-English.jsonl"
        dump.write_text("dump content")
        errors = [
            PermissionError(errno.EPERM, "Operation not permitted"),
            OSError(errno.EXDEV, "Invalid cross-device link"),
        ]
        if hasattr(errno, "ENOTSUP"):
            errors.append(OSError(errno.ENOTSUP, "Operation not supported"))
        for error in errors:
            with self.subTest(error=error):
                data_dir = Path(paths.DATA_DIR)
                if data_dir.exists():
                    shutil.rmtree(data_dir)
                with patch.object(paths.os, "link", side_effect=error), patch("sys.stderr"):
                    paths.prepare_default_db(paths.DEFAULT_DB)
                with closing(sqlite3.connect(paths.DEFAULT_DB)) as db:
                    self.assertEqual(db.execute("SELECT word FROM entries").fetchall(), [("cat",)])
                self.assertEqual((data_dir / dump.name).read_text(), "dump content")

    def test_never_overwrites_existing_destination_on_concurrent_publish(self):
        with closing(sqlite3.connect(self.old_db)) as db, db:
            db.execute("CREATE TABLE entries (word)")
            db.execute("INSERT INTO entries VALUES ('old')")
        dump = self.root / "kaikki.org-dictionary-English.jsonl"
        dump.write_text("new dump")

        for error in (FileExistsError("exists"), PermissionError("no hard links")):
            with self.subTest(case="db", error=error):
                data_dir = Path(paths.DATA_DIR)
                if data_dir.exists():
                    shutil.rmtree(data_dir)

                def race_db(src, dst, err=error):
                    Path(dst).write_text("existing db")
                    raise err

                stderr = io.StringIO()
                with patch.object(paths.os, "link", side_effect=race_db), \
                        patch("sys.stderr", stderr):
                    paths.prepare_default_db(paths.DEFAULT_DB)
                self.assertEqual(Path(paths.DEFAULT_DB).read_text(), "existing db")
                self.assertEqual(stderr.getvalue(), "")

            with self.subTest(case="dump", error=error):
                data_dir = Path(paths.DATA_DIR)
                if data_dir.exists():
                    shutil.rmtree(data_dir)

                def race_dump(src, dst, err=error):
                    if Path(dst).name == dump.name:
                        Path(dst).write_text("existing dump")
                        raise err
                    return real_link(src, dst)

                real_link = os.link
                stderr = io.StringIO()
                with patch.object(paths.os, "link", side_effect=race_dump), \
                        patch("sys.stderr", stderr):
                    paths.prepare_default_db(paths.DEFAULT_DB)
                self.assertEqual((data_dir / dump.name).read_text(), "existing dump")
                self.assertNotIn("Couldn't copy", stderr.getvalue())

    def test_fallback_removes_partial_dump_and_continues_on_copy_error(self):
        with closing(sqlite3.connect(self.old_db)) as db, db:
            db.execute("CREATE TABLE entries (word)")
            db.execute("INSERT INTO entries VALUES ('cat')")
        bad_dump = self.root / "kaikki.org-dictionary-Bad.jsonl"
        bad_dump.write_text("bad content")
        good_dump = self.root / "kaikki.org-dictionary-Good.jsonl"
        good_dump.write_text("good content")
        real_copyfileobj = shutil.copyfileobj

        def flaky_copy(src, dst, *args, **kwargs):
            if Path(src.name).name == bad_dump.name:
                dst.write(b"partial")
                raise OSError("disk full")
            return real_copyfileobj(src, dst, *args, **kwargs)

        stderr = io.StringIO()
        with patch.object(paths.os, "link", side_effect=PermissionError("no hard links")), \
                patch.object(paths.shutil, "copyfileobj", side_effect=flaky_copy), \
                patch("sys.stderr", stderr):
            paths.prepare_default_db(paths.DEFAULT_DB)
        data_dir = Path(paths.DATA_DIR)
        with closing(sqlite3.connect(paths.DEFAULT_DB)) as db:
            self.assertEqual(db.execute("SELECT word FROM entries").fetchall(), [("cat",)])
        self.assertFalse((data_dir / bad_dump.name).exists())
        self.assertEqual((data_dir / good_dump.name).read_text(), "good content")
        self.assertIn("Couldn't copy", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
