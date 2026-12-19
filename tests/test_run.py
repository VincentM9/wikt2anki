"""run.py: set up .venv once, reinstall when requirements.txt changes, run commands."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import run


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
            future = time.time() + 10
            os.utime(self.requirements, (future, future))
            run.install_requirements()  # unchanged bytes despite a newer timestamp
            self.assertEqual(sum("pip" in c for c in self.calls), 1)
            self.requirements.write_text("rich\n")
            past = time.time() - 100
            os.utime(self.requirements, (past, past))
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
                patch("signal.signal"), patch("sys.argv", ["run.py", "chat", "--help"]):
            self.assertEqual(run.main(), 3)
        self.assertTrue(any("venv" in c for c in self.calls))
        self.assertEqual(self.calls[-1][1:], ["-m", "wikt2anki", "chat", "--help"])

    def test_old_script_names_and_plain_python_arguments(self):
        with self.fake_run(), patch("sys.stderr"), patch.object(run, "venv_works",
                                                                return_value=True), \
                patch("signal.signal"):
            self.venv.mkdir()
            for argv in (["make_deck.py", "hola"], ["-m", "unittest"]):
                with patch("sys.argv", ["run.py", *argv]):
                    run.main()
        self.assertEqual(self.calls[-2][1:], ["-m", "wikt2anki", "make_deck.py", "hola"])
        self.assertEqual(self.calls[-1][1:], ["-m", "unittest"])

    def test_main_without_arguments_only_sets_up(self):
        with self.fake_run(), patch("sys.stderr"), patch.object(run, "venv_works",
                                                                return_value=True), \
                patch("sys.argv", ["run.py"]):
            self.venv.mkdir()
            self.assertEqual(run.main(), 0)
        self.assertFalse(any("wikt2anki" in c for c in self.calls))

    def test_venv_works_is_false_when_missing(self):
        self.assertFalse(run.venv_works())

    def test_requires_python_3_11_or_newer(self):
        import runpy
        cases = [((3, 9, 18), False), ((3, 10, 12), False), ((3, 10, 99), False),
                 ((3, 11, 0), True), ((3, 13, 1), True)]
        for version, allowed in cases:
            with self.subTest(version=version), \
                    patch("sys.version_info", (*version, "final", 0)):
                if allowed:
                    runpy.run_path(run.__file__)  # Not __main__, so it only defines things.
                else:
                    with self.assertRaises(SystemExit) as stop:
                        runpy.run_path(run.__file__)
                    self.assertEqual(str(stop.exception),
                                     "Python 3.11 or newer is required (this is %d.%d)." % version[:2])


if __name__ == "__main__":
    unittest.main()
