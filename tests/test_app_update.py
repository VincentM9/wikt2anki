"""Updating wikt2anki itself from GitHub, with real temporary git repositories."""

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from wikt2anki import app_update


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.com",
                           "-c", "init.defaultBranch=main", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout


class AppUpdateTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        git(root, "init", "--bare", "-q", "origin.git")
        git(root, "clone", "-q", "origin.git", "app")
        self.app = root / "app"
        (self.app / "chat.py").write_text("v1\n")
        git(self.app, "add", ".")
        git(self.app, "commit", "-q", "-m", "v1")
        git(self.app, "push", "-q", "-u", "origin", "HEAD")
        git(root, "clone", "-q", "origin.git", "other")
        self.other = root / "other"
        self.output = io.StringIO()
        for target, value in [("APP_DIR", str(self.app)),
                              ("console", Console(file=self.output, width=200))]:
            patcher = patch.object(app_update, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def publish_v2(self):
        (self.other / "chat.py").write_text("v2\n")
        git(self.other, "commit", "-q", "-am", "Release v2")
        git(self.other, "push", "-q")

    def test_worktree_updates(self):
        linked = self.app.parent / "linked"
        git(self.app, "worktree", "add", "-b", "tracked", str(linked), "origin/main")
        git(linked, "branch", "--set-upstream-to=origin/main")
        self.publish_v2()
        with patch.object(app_update, "APP_DIR", str(linked)):
            self.assertTrue(app_update.update_app())
        self.assertEqual((linked / "chat.py").read_text(), "v2\n")

    def test_command_failure_is_nonzero_but_current_is_success(self):
        from wikt2anki import __main__ as entry
        with patch("sys.argv", []):
            self.assertEqual(entry.main(["dictionary", "update", "app"]), 0)
            git(self.app, "remote", "set-url", "origin", str(self.app / "gone"))
            with self.assertRaises(SystemExit) as error:
                entry.main(["offline.py", "update", "app"])
            self.assertEqual(error.exception.code, 1)

    def test_up_to_date(self):
        self.assertFalse(app_update.update_app())
        self.assertIn("up to date", self.output.getvalue())

    def test_fast_forward_update(self):
        self.publish_v2()
        self.assertTrue(app_update.update_app())
        self.assertEqual((self.app / "chat.py").read_text(), "v2\n")
        self.assertIn("Release v2", self.output.getvalue())

    def test_local_edits_are_never_overwritten(self):
        self.publish_v2()
        (self.app / "chat.py").write_text("my edit\n")
        self.assertFalse(app_update.update_app())
        self.assertEqual((self.app / "chat.py").read_text(), "my edit\n")
        self.assertIn("You've edited these files", self.output.getvalue())

    def test_not_a_git_copy(self):
        with patch.object(app_update, "APP_DIR", tempfile.gettempdir()):
            self.assertFalse(app_update.update_app())
        self.assertIn("wasn't installed with git", self.output.getvalue())


class MoreAppUpdateTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = io.StringIO()
        patcher = patch.object(app_update, "console", Console(file=self.output, width=200))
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
        with patch.object(app_update, "APP_DIR", str(self.repo("solo"))):
            self.assertFalse(app_update.update_app())
        self.assertIn("doesn't track a branch on GitHub", self.output.getvalue())

    def test_local_commits_block_update(self):
        origin = self.repo("origin")
        git(self.root, "clone", "-q", str(origin), "app")
        app = self.root / "app"
        (origin / "a.txt").write_text("2")
        git(origin, "commit", "-q", "-am", "upstream change")
        (app / "a.txt").write_text("mine")
        git(app, "commit", "-q", "-am", "local change")
        with patch.object(app_update, "APP_DIR", str(app)):
            self.assertFalse(app_update.update_app())
        self.assertIn("1 commit(s) that aren't on GitHub", self.output.getvalue())

    def test_unreachable_remote(self):
        origin = self.repo("origin")
        git(self.root, "clone", "-q", str(origin), "app")
        git(self.root / "app", "remote", "set-url", "origin", str(self.root / "gone"))
        with patch.object(app_update, "APP_DIR", str(self.root / "app")):
            self.assertFalse(app_update.update_app())
        self.assertIn("Couldn't reach GitHub", self.output.getvalue())


if __name__ == "__main__":
    unittest.main()
