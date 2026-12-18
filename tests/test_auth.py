import os
import stat
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from wikt2anki.chat import auth


class EnvFileTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, ".env")

    def test_load_parses_quotes_comments_and_export(self):
        Path(self.path).write_text(
            "# comment\n\nA_KEY=plain\nexport B_KEY=\"quoted value\"\nC_KEY='single'\n"
            "EMPTY=\nnot a variable\nSET_ALREADY=from-file\n")
        with patch.dict(os.environ, {"SET_ALREADY": "real"}, clear=True):
            loaded = auth.load_env(self.path)
            self.assertEqual(sorted(loaded), ["A_KEY", "B_KEY", "C_KEY"])
            self.assertEqual(os.environ["B_KEY"], "quoted value")
            self.assertEqual(os.environ["C_KEY"], "single")
            self.assertEqual(os.environ["SET_ALREADY"], "real")  # the environment wins

    def test_failed_replace_preserves_original_and_removes_staging(self):
        path = Path(self.path)
        path.write_text("KEY=old\n")
        with patch("os.replace", side_effect=OSError("busy")), self.assertRaises(OSError):
            auth.save_env("KEY", "new", self.path)
        self.assertEqual(path.read_text(), "KEY=old\n")
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_save_rejects_extra_env_entries(self):
        for value in ("key\nOTHER=secret", "key\rOTHER=secret", "key\u2028OTHER=secret", "key\x00"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                auth.save_env("KEY", value, self.path)
        self.assertFalse(Path(self.path).exists())

    def test_load_missing_file(self):
        self.assertEqual(auth.load_env(self.path), [])

    def test_save_creates_updates_and_keeps_other_lines(self):
        auth.save_env("OPENROUTER_API_KEY", "sk-or-1", self.path)
        Path(self.path).write_text(Path(self.path).read_text() + "# mine\nOTHER=x\n")
        auth.save_env("OPENROUTER_API_KEY", "sk-or-2", self.path)
        auth.save_env("GEMINI_API_KEY", "AIza", self.path)
        lines = Path(self.path).read_text().splitlines()
        self.assertIn("OPENROUTER_API_KEY=sk-or-2", lines)
        self.assertNotIn("OPENROUTER_API_KEY=sk-or-1", lines)
        self.assertEqual(lines[-3:], ["# mine", "OTHER=x", "GEMINI_API_KEY=AIza"])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_save_tightens_existing_permissions(self):
        if os.name == "nt":
            self.skipTest("POSIX permissions")
        Path(self.path).write_text("A=1\n")
        os.chmod(self.path, 0o644)
        auth.save_env("B", "2", self.path)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


class LoginTests(unittest.TestCase):

    def test_pkce_challenge_matches_rfc_7636(self):
        self.assertEqual(auth.pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def exchange(self, status=200, body=None):
        reply = Mock(status_code=status)
        reply.json.return_value = body if body is not None else {"key": "sk-or-new"}
        return Mock(return_value=reply)

    def test_browser_login(self):
        opened = []

        def browser(url):
            # Act like the user approving: OpenRouter redirects to the callback with a code.
            opened.append(url)
            query = parse_qs(urlparse(url).query)
            callback = query["callback_url"][0].replace("localhost", "127.0.0.1")
            threading.Thread(target=urllib.request.urlopen,
                             args=(f"{callback}?code=abc123",)).start()
            return True

        post = self.exchange()
        with patch("builtins.print"):
            key = auth.openrouter_login(open_browser=browser, post=post, timeout=10)
        self.assertEqual(key, "sk-or-new")
        query = parse_qs(urlparse(opened[0]).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["code"], "abc123")
        # The verifier sent in the exchange must match the challenge in the login link.
        self.assertEqual(auth.pkce_challenge(sent["code_verifier"]), query["code_challenge"][0])

    def test_no_browser_falls_back_to_pasting_the_code(self):
        post = self.exchange()
        with patch("builtins.print"):
            key = auth.openrouter_login(open_browser=lambda url: False,
                                        ask=lambda prompt: " pasted-code ", post=post)
        self.assertEqual(key, "sk-or-new")
        self.assertEqual(post.call_args.kwargs["json"]["code"], "pasted-code")

    def test_cancel_and_refusal_raise_readable_errors(self):
        with patch("builtins.print"):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                auth.openrouter_login(open_browser=lambda url: False, ask=lambda p: "")
            refused = self.exchange(403, {"error": {"message": "Invalid code or code_verifier"}})
            with self.assertRaisesRegex(RuntimeError, "HTTP 403.*Invalid code"):
                auth.openrouter_login(open_browser=lambda url: False, ask=lambda p: "x",
                                      post=refused)

    def test_callback_ignores_other_requests(self):
        def browser(url):
            port = urlparse(parse_qs(urlparse(url).query)["callback_url"][0]).port

            def visit():
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico")
                except Exception:
                    pass  # 404, as expected
                urllib.request.urlopen(f"http://127.0.0.1:{port}/callback?code=real")
            threading.Thread(target=visit).start()
            return True

        post = self.exchange()
        with patch("builtins.print"):
            auth.openrouter_login(open_browser=browser, post=post, timeout=10)
        self.assertEqual(post.call_args.kwargs["json"]["code"], "real")


if __name__ == "__main__":
    unittest.main()
