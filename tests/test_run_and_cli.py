"""run.py's setup logic, offline.py's command line, and updates.py's remaining paths."""

import gzip
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from rich.console import Console

import offline
import run
import updates


class RunPyTests(unittest.TestCase):
    """run.py: create .venv only when needed, reinstall only when requirements.txt changes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.venv = root / ".venv"
        self.requirements = root / "requirements.txt"
        self.requirements.write_text("requests\n")
        self.calls = []
        for name, value in [("VENV", str(self.venv)), ("REQUIREMENTS", str(self.requirements)),
                            ("STAMP", str(self.venv / ".requirements-installed")),
                            ("VENV_PYTHON", str(self.venv / "bin" / "python"))]:
            patcher = patch.object(run, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_run(self, returncodes=None):
        codes = dict(returncodes or {})

        def fake(cmd, **kwargs):
            self.calls.append(cmd)
            key = "venv" if "venv" in cmd else "pip" if "pip" in cmd else "script"
            if key == "venv" and codes.get("venv", 0) == 0:
                self.venv.mkdir()
            return NS(returncode=codes.get(key, 0))
        return patch("subprocess.run", side_effect=fake)

    def test_installs_only_when_requirements_change(self):
        self.venv.mkdir()
        with self.fake_run(), patch("sys.stderr"):
            run.install_requirements()
            run.install_requirements()  # stamp is newer: nothing to do
            self.assertEqual(sum("pip" in c for c in self.calls), 1)
            future = time.time() + 10
            os.utime(self.requirements, (future, future))
            run.install_requirements()
        self.assertEqual(sum("pip" in c for c in self.calls), 2)

    def test_failed_install_exits_without_stamp(self):
        self.venv.mkdir()
        with self.fake_run({"pip": 1}), patch("sys.stderr"):
            with self.assertRaisesRegex(SystemExit, "Installing requirements failed"):
                run.install_requirements()
        self.assertFalse((self.venv / ".requirements-installed").exists())

    def test_create_venv_failure_suggests_package(self):
        with self.fake_run({"venv": 1}), patch("sys.stderr"), \
                patch("sys.platform", "linux"):
            with self.assertRaisesRegex(SystemExit, "python3-venv"):
                run.create_venv()

    def test_main_sets_up_then_runs_the_script_with_its_exit_code(self):
        with self.fake_run({"script": 3}), patch("sys.stderr"), \
                patch.object(run, "venv_works", return_value=False), \
                patch("signal.signal"), patch("sys.argv", ["run.py", "chat.py", "--help"]):
            self.assertEqual(run.main(), 3)
        self.assertTrue(any("venv" in c for c in self.calls))
        self.assertEqual(self.calls[-1][1:], ["chat.py", "--help"])

    def test_main_without_arguments_only_sets_up(self):
        with self.fake_run(), patch("sys.stderr"), patch.object(run, "venv_works",
                                                                return_value=True), \
                patch("sys.argv", ["run.py"]):
            self.venv.mkdir()
            self.assertEqual(run.main(), 0)
        self.assertFalse(any(c[-1:] == ["chat.py"] for c in self.calls))

    def test_venv_works_is_false_when_missing(self):
        self.assertFalse(run.venv_works())


class OfflineCommandLineTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = str(self.root / "words.db")
        self.dump = str(self.root / "dump.jsonl.gz")
        with gzip.open(self.dump, "wt", encoding="utf-8") as f:
            f.write(json.dumps({"word": "pomme", "lang_code": "fr", "pos": "noun", "senses": [
                {"glosses": ["apple"], "examples": [{"text": "une pomme", "english": "an apple"}]},
                {"glosses": ["apple"]},  # duplicate gloss: kept once
                {"tags": ["form-of"], "glosses": ["plural of pomme"]}]}) + "\n")
            f.write(json.dumps({"title": "redirect page"}) + "\n")
        self.addCleanup(self.close)

    def close(self):
        offline._languages.pop(self.db, None)
        conn = offline._connections.pop(self.db, None)
        if conn:
            conn.close()

    def main(self, *argv):
        with patch("sys.argv", ["offline.py", *argv]), patch("builtins.print") as printed:
            offline.main()
        return "\n".join(" ".join(map(str, c.args)) for c in printed.call_args_list)

    def test_build_and_lookup(self):
        output = self.main("build", self.dump, "--lang", "fr", "--db", self.db)
        self.assertIn("Saved 1 entries", output)
        output = self.main("lookup", "pomme", "--lang", "fr", "--db", self.db)
        self.assertIn("apple", output)
        self.assertEqual(offline.languages(self.db), ["fr"])

    def test_lookup_errors(self):
        with self.assertRaisesRegex(SystemExit, "not found"):
            self.main("lookup", "pomme", "--db", str(self.root / "missing.db"))
        self.main("build", self.dump, "--lang", "fr", "--db", self.db)
        with self.assertRaisesRegex(SystemExit, "No 'fr' entry for 'poire'"):
            self.main("lookup", "poire", "--lang", "fr", "--db", self.db)

    def test_build_with_missing_language_fails(self):
        with patch("sys.stderr"), self.assertRaisesRegex(SystemExit, "No usable entries"):
            self.main("build", self.dump, "--lang", "de", "--db", self.db)

    def test_data_subcommands_call_updates(self):
        with patch.object(updates, "show_languages") as show, \
                patch.object(updates, "download_languages") as download, \
                patch.object(updates, "update_languages") as update, \
                patch.object(updates, "update_app") as app:
            self.main("languages", "--db", self.db)
            self.main("download", "es", "Galician", "--db", self.db)
            self.main("update", "--db", self.db)
            self.main("update", "app")
        show.assert_called_once_with(self.db)
        download.assert_called_once_with(["es", "Galician"], self.db)
        update.assert_called_once_with([], self.db)
        app.assert_called_once()

    def test_language_names(self):
        self.assertEqual(offline.language_name("es"), "Spanish")
        self.assertEqual(offline.language_name("tlh"), "tlh")


class MoreUpdatesTests(unittest.TestCase):

    def setUp(self):
        self.output = io.StringIO()
        patcher = patch.object(updates, "console", Console(file=self.output, width=200))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_show_languages_table_and_empty(self):
        updates.show_languages(os.path.join(tempfile.gettempdir(), "no-such.db"))
        self.assertIn("No languages downloaded yet", self.output.getvalue())
        info = {"name": "Spanish", "entries": 813999, "remote_modified": "2026-10-30T00:00:00+00:00"}
        rows = [("es", "Spanish", info, {"modified": "2026-11-06T00:00:00+00:00"}, "outdated", None),
                ("fr", "French", dict(info, name="French"), None, "error", "timed out")]
        with patch.object(updates, "installed", return_value={"es": info}), \
                patch.object(updates, "check", return_value=rows):
            updates.show_languages("x.db")
        text = self.output.getvalue()
        for expected in ("Spanish (es)", "813,999", "30 Oct 2026", "06 Nov 2026",
                         "↑ update available", "couldn't check", "Run /update"):
            self.assertIn(expected, text)

    def test_remote_info_missing_file(self):
        with patch.object(updates.http, "head", return_value=NS(status_code=404)):
            with self.assertRaisesRegex(LookupError, "no download for Klingon"):
                updates.remote_info("Klingon")

    def test_kaikki_languages_parses_index(self):
        page = NS(text='<a href="Spanish/index.html">x</a><a href="Old%20English/index.html">'
                       '<a href="All%20languages%20combined/index.html"><a href="other.html">',
                  raise_for_status=lambda: None)
        with patch.object(updates, "_kaikki_names", []), \
                patch.object(updates.http, "get", return_value=page):
            self.assertEqual(updates.kaikki_languages(), ["Old English", "Spanish"])

    def test_download_and_update_with_nothing_installed(self):
        with patch.object(updates, "installed", return_value={}):
            updates.update_languages([], "x.db")
        self.assertIn("No languages downloaded yet", self.output.getvalue())


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.com",
                           *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class MoreAppUpdateTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = io.StringIO()
        patcher = patch.object(updates, "console", Console(file=self.output, width=200))
        patcher.start()
        self.addCleanup(patcher.stop)

    def repo(self, name):
        path = self.root / name
        path.mkdir()
        git(path, "init", "-q")
        (path / "a.txt").write_text("1")
        git(path, "add", ".")
        git(path, "commit", "-q", "-m", "first")
        return path

    def test_branch_without_upstream(self):
        with patch.object(updates, "APP_DIR", str(self.repo("solo"))):
            self.assertFalse(updates.update_app())
        self.assertIn("doesn't track a branch on GitHub", self.output.getvalue())

    def test_local_commits_block_update(self):
        origin = self.repo("origin")
        git(self.root, "clone", "-q", str(origin), "app")
        app = self.root / "app"
        (origin / "a.txt").write_text("2")
        git(origin, "commit", "-q", "-am", "upstream change")
        (app / "a.txt").write_text("mine")
        git(app, "commit", "-q", "-am", "local change")
        with patch.object(updates, "APP_DIR", str(app)):
            self.assertFalse(updates.update_app())
        self.assertIn("1 commit(s) that aren't on GitHub", self.output.getvalue())

    def test_unreachable_remote(self):
        origin = self.repo("origin")
        git(self.root, "clone", "-q", str(origin), "app")
        git(self.root / "app", "remote", "set-url", "origin", str(self.root / "gone"))
        with patch.object(updates, "APP_DIR", str(self.root / "app")):
            self.assertFalse(updates.update_app())
        self.assertIn("Couldn't reach GitHub", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
