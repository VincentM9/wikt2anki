import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import openai

from wikt2anki.chat import app, providers, tools, transcript


class SessionSafetyTests(unittest.TestCase):
    def test_commands_only_skips_login_and_rejects_ai_options(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DATA_DIR", folder), \
                patch.object(tools, "cards", {}), patch.object(tools, "offline_db", None), \
                patch.object(providers, "auto_continue", False), \
                patch.object(app.auth, "load_env") as env, patch.object(app, "connect") as connect, \
                patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("builtins.input", side_effect=["/help", "/auto on", "/continue", "hi", "quit"]), \
                patch("builtins.print") as out, patch("sys.stderr"):
            argv = ["chat", "--commands-only", "--no-draft", "--no-log"]
            with patch("sys.argv", argv):
                app.main()
            self.assertIn("/card", str(out.call_args_list))
            self.assertFalse(providers.auto_continue)
            for flag in (["--login"], ["--model", "x"], ["--provider", "local"],
                         ["--base-url", "http://localhost"], ["--context-window", "100"]):
                with self.subTest(flag=flag), patch("sys.argv", argv + flag), self.assertRaises(SystemExit):
                    app.main()
            env.assert_not_called()
            connect.assert_not_called()

    def test_startup_stops_on_auth_or_transient_failure(self):
        for provider, result in [("local", "unauthorized"), ("local", RuntimeError("busy")),
                                 ("openai", RuntimeError("busy"))]:
            args = SimpleNamespace(provider=provider, login=False, base_url="http://localhost", model="x")
            with self.subTest(provider=provider, result=result), \
                    patch.dict(os.environ, OPENAI_API_KEY="test"), \
                    patch.object(app, "make_client", return_value=(openai, Mock(), Mock())), \
                    patch.object(app, "check_key", side_effect=[result]), \
                    patch.object(app.local, "check_local_model") as check, \
                    patch.object(app, "ask_for_key") as ask:
                with self.assertRaisesRegex(SystemExit, str(result)):
                    app.connect(args, set())
                check.assert_not_called()
                ask.assert_not_called()

    def test_session_defaults_to_manual_and_survives_command_errors(self):
        for error in (OSError("disk"), RuntimeError("lookup"), KeyboardInterrupt()):
            states = []
            def turn(*args):
                states.append(providers.auto_continue)
            with self.subTest(error=error), tempfile.TemporaryDirectory() as folder, \
                    patch.object(app, "DATA_DIR", folder), patch.object(tools, "cards", {}), \
                    patch.object(providers, "auto_continue", True), patch("builtins.print"), \
                    patch.object(app, "run_command", side_effect=error), \
                    patch("builtins.input", side_effect=["/add x", "hello", "quit"]):
                app.chat(openai, None, turn, "local", "test", [], "test")
                self.assertEqual(states, [False])

    def test_auto_opt_in(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "DATA_DIR", folder), \
                patch.object(providers, "auto_continue", False), patch("builtins.print"), \
                patch("builtins.input", side_effect=["/auto on", "quit"]):
            app.chat(openai, None, Mock(), "local", "test", [], "test")
            self.assertTrue(providers.auto_continue)

    def test_unserializable_log_field_cannot_abort_chat(self):
        with tempfile.TemporaryDirectory() as folder, patch("builtins.print") as report, \
                transcript.session(folder, True, []):
            transcript.record("tool_result", content=object())
            self.assertIn("Partial", transcript.location())
            self.assertIn("logging stopped", str(report.call_args))
