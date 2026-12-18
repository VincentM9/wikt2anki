"""The GitHub Actions workflow (.github/workflows/test.yml) and the README's commands.

Checks that CI still tests every system and the oldest supported Python, and that the
commands it and the README run exist. Plain text checks, so no YAML package is needed.
"""

import re
import unittest
from pathlib import Path

import run
from wikt2anki import __main__ as entry

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def run_py_commands(text):
    """The first argument of every `python run.py ...` in `text` (None for bare run.py)."""
    found = []
    # A command starts with a letter or "-"; "2>&1" or a closing ` isn't one.
    for match in re.finditer(r"python3? (?:\S*/)?run\.py(?:[ \t]+([A-Za-z-][\w.-]*))?", text):
        found.append(match.group(1))
    return found


class WorkflowTests(unittest.TestCase):

    def matrix(self, key):
        match = re.search(rf"^\s+{key}: \[(.*)\]", WORKFLOW, re.M)
        self.assertIsNotNone(match, f"no {key} list in the matrix")
        return [item.strip().strip('"') for item in match.group(1).split(",")]

    def test_bootstrap_uses_pins_and_ci_changes_content(self):
        for line in (ROOT / "requirements.txt").read_text().splitlines():
            if line and not line.startswith("#"):
                with self.subTest(line=line):
                    self.assertRegex(line, r"^[\w.-]+==\d")
        self.assertIn(">> requirements.txt", WORKFLOW)

    def test_runs_on_every_system(self):
        self.assertEqual(sorted(self.matrix("os")),
                         ["macos-latest", "ubuntu-latest", "windows-latest"])
        self.assertIn("fail-fast: false", WORKFLOW)  # one system failing doesn't hide others

    def test_tests_the_oldest_supported_python(self):
        versions = [tuple(map(int, v.split("."))) for v in self.matrix("python")]
        minimum = tuple(map(int, re.search(r"version_info < \((\d+), (\d+)\)",
                                           Path(run.__file__).read_text()).groups()))
        self.assertEqual(min(versions), minimum)
        self.assertGreater(max(versions), minimum)

    def test_runs_on_every_push_and_pull_request(self):
        triggers = WORKFLOW.split("\non:\n", 1)[1].split("\njobs:", 1)[0]
        for trigger in ("push", "pull_request", "workflow_dispatch"):
            self.assertIn(f"{trigger}:", triggers)

    def test_runs_the_unit_tests_through_run_py(self):
        self.assertIn("python run.py -m unittest discover tests", WORKFLOW)

    def test_starts_every_command(self):
        commands = run_py_commands(WORKFLOW)
        for command in entry.COMMANDS:
            self.assertIn(command, commands, f"CI doesn't start the {command} command")
        for old_name in entry.ALIASES:
            self.assertIn(old_name, commands, f"CI doesn't check the old name {old_name}")

    def test_every_run_py_command_exists(self):
        for source, text in (("workflow", WORKFLOW), ("README", README)):
            for command in run_py_commands(text):
                with self.subTest(source=source, command=command):
                    self.assertTrue(command is None or command.startswith("-")
                                    or command in run.COMMANDS,
                                    f"python run.py {command} isn't a command")

    def test_run_py_and_the_package_agree_on_the_commands(self):
        self.assertEqual(run.COMMANDS, set(entry.COMMANDS) | set(entry.ALIASES))


class ReadmeTests(unittest.TestCase):

    def test_no_old_script_commands(self):
        # The scripts moved into the package; only the note about old names mentions them.
        for old in ("python chat.py", "python make_deck.py", "python offline.py"):
            self.assertNotIn(old, README)

    def test_project_layout_lists_files_that_exist(self):
        layout = README.split("## Project layout", 1)[1].split("```")[1]
        parents = {0: ROOT}  # indentation -> the folder its lines are in
        for line in layout.splitlines():
            match = re.match(r"( *)(\S+)", line)
            if not match:
                continue
            indent, name = len(match.group(1)), match.group(2)
            path = parents[indent] / name.rstrip("/")
            if name.endswith("/"):
                parents[indent + 2] = path
            if name != "data/":  # created when the first language is downloaded
                self.assertTrue(path.exists(), f"README lists {path.relative_to(ROOT)}")


if __name__ == "__main__":
    unittest.main()
