"""tui.py: the menu sequence (including going back with ←) and the welcome screen."""

import io
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import questionary
from rich.console import Console

from wikt2anki.chat import tui

PROVIDERS = {"claude": ("ANTHROPIC_API_KEY", "claude-x"), "openrouter": ("OPENROUTER_API_KEY",
                                                                       "openrouter/free"),
             "local": (None, "gemma")}


class MenuSequenceTests(unittest.TestCase):
    """setup() with scripted menu answers: each entry is what the user picks in a menu."""

    def run_setup(self, answers, db_exists=True, models=None, sign_in=None, **given):
        asked = []

        def select(message, choices, default=None, back=False):
            asked.append((message, default, back))
            return answers.pop(0)

        def list_models(provider, sign_in):
            return (models or {}).get(provider, [])

        def sign_in_choices(provider):
            return sign_in if provider == "openrouter" and sign_in else []

        with tempfile.TemporaryDirectory() as folder:
            db = os.path.join(folder, "wiktionary.db")
            if db_exists:
                open(db, "w").close()
            with patch.object(tui, "_select", side_effect=select), \
                    patch("wikt2anki.dictionary.offline.languages", return_value=["en", "fr"]), \
                    patch.object(tui.console, "print"):
                result = tui.setup(db, PROVIDERS, list_models, sign_in_choices, **given)
        return result, asked, db

    def test_cloud_provider_offers_models_from_the_authenticated_catalog(self):
        (db, provider, model, sign_in), asked, path = self.run_setup(
            ["offline", "claude", "claude-b"], models={"claude": ["claude-a", "claude-b"]})
        self.assertEqual((provider, model, sign_in), ("claude", "claude-b", None))
        self.assertEqual(db, path)
        self.assertEqual([m for m, _, _ in asked], ["Mode", "Provider", "Model"])
        self.assertEqual([b for _, _, b in asked], [False, True, True])  # no ← on the first menu

    def test_back_returns_to_previous_menu_with_answer_highlighted(self):
        result, asked, _ = self.run_setup(
            ["online", "local", tui.BACK, tui.BACK, "online", "local", "qwen"],
            models={"local": ["gemma", "qwen"]})
        self.assertEqual(result, (None, "local", "qwen", None))
        self.assertEqual([m for m, _, _ in asked],
                         ["Mode", "Provider", "Model", "Provider", "Mode", "Provider", "Model"])
        # Going back shows the earlier answer as the default.
        self.assertEqual(asked[3], ("Provider", "local", True))
        self.assertEqual(asked[4], ("Mode", "online", False))

    def test_openrouter_sign_in_step(self):
        result, asked, _ = self.run_setup(
            ["online", "openrouter", "paste", tui.BACK, "browser", "openrouter/free"],
            models={"openrouter": [("openrouter/free  any", "openrouter/free"), "free:free"]},
            sign_in=[("Log in", "browser"), ("Paste", "paste")])
        self.assertEqual(result, (None, "openrouter", "openrouter/free", "browser"))
        self.assertEqual([m for m, _, _ in asked][-3:], ["Model", "Sign in", "Model"])

    def test_unreachable_server_goes_back_to_provider(self):
        models = {"local": "Couldn't reach the local model server"}
        answers = ["online", "local", "claude"]
        result, asked, _ = self.run_setup(answers, models=models)
        self.assertEqual(result[1], "claude")
        self.assertEqual([m for m, _, _ in asked], ["Mode", "Provider", "Provider"])

    def test_unreachable_server_with_no_menu_to_return_to_exits(self):
        with self.assertRaises(SystemExit):
            self.run_setup([], models={"local": "down"}, offline="db", provider="local")

    def test_command_line_choices_skip_menus(self):
        result, asked, _ = self.run_setup([], offline="my.db", provider="claude", model="m")
        self.assertEqual(result, ("my.db", "claude", "m", None))
        self.assertEqual(asked, [])

    def test_empty_model_list_uses_default(self):
        result, asked, _ = self.run_setup(["online", "local"], models={"local": []})
        self.assertEqual(result, (None, "local", None, None))


class MenuContentTests(unittest.TestCase):

    def choices(self, func, *args):
        with patch.object(tui, "_select", side_effect=lambda m, choices, d=None, b=False: choices):
            return func(*args)

    def test_mode_menu_shows_languages_or_is_disabled(self):
        with tempfile.TemporaryDirectory() as folder:
            db = os.path.join(folder, "wiktionary.db")
            online, offline = self.choices(tui.choose_mode, db)
            self.assertIn("/download es", offline.disabled)
            open(db, "w").close()
            with patch("wikt2anki.dictionary.offline.languages", return_value=["en", "es"]):
                _, offline = self.choices(tui.choose_mode, db)
        self.assertIsNone(offline.disabled)
        self.assertIn("English, Spanish", offline.title)

    def test_provider_labels(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-or-x"}, clear=True):
            choices = self.choices(tui.choose_provider, PROVIDERS)
        titles = {c.value: c.title for c in choices}
        self.assertIn("claude-x", titles["claude"])
        self.assertNotIn("key found", titles["claude"])
        self.assertIn("key found in OPENROUTER_API_KEY", titles["openrouter"])
        self.assertIn("free models available", titles["openrouter"])
        self.assertTrue(titles["local"].startswith("Local models"))
        self.assertIn("Ollama, LM Studio, llama.cpp", titles["local"])

    def test_model_menu_accepts_labels(self):
        with patch.object(tui, "_select", return_value="b") as select:
            tui.choose_model([("Label A", "a"), "b"], default="b")
        choices, default = select.call_args.args[1], select.call_args.args[2]
        self.assertEqual([getattr(c, "value", c) for c in choices], ["a", "b"])
        self.assertEqual(default, "b")

    def test_model_menu_groups_local_servers(self):
        groups = [tui.ModelGroup("Ollama  localhost:11434", [("gemma  (loaded)", ("o", "gemma"))]),
                  tui.ModelGroup("LM Studio  localhost:1234", [], "server not running", "open it")]
        with patch.object(tui, "_select", return_value=("o", "gemma")) as select:
            tui.choose_model(groups, default=("o", "gemma"))
        choices, default = select.call_args.args[1], select.call_args.args[2]
        self.assertIsInstance(choices[0], questionary.Separator)
        self.assertIn("Ollama  localhost:11434", choices[0].title)
        self.assertEqual((choices[1].title, choices[1].value), ("gemma  (loaded)", ("o", "gemma")))
        self.assertIn("LM Studio", choices[2].title)
        self.assertEqual((choices[3].title, choices[3].disabled), ("server not running", "open it"))
        self.assertEqual(default, ("o", "gemma"))


class SelectTests(unittest.TestCase):

    def test_left_arrow_binding_and_ctrl_c(self):
        question = MagicMock()
        question.ask.return_value = "picked"
        with patch("questionary.select", return_value=question) as select:
            self.assertEqual(tui._select("Mode", ["a"], back=True), "picked")
            self.assertIn("← back", select.call_args.kwargs["instruction"])
            question.application.key_bindings.add.assert_called_once()
            # The binding makes the menu return BACK.
            handler = question.application.key_bindings.add.return_value.call_args.args[0]
            event = MagicMock()
            handler(event)
            event.app.exit.assert_called_once_with(result=tui.BACK)

            question.reset_mock()
            tui._select("Mode", ["a"], back=False)
            question.application.key_bindings.add.assert_not_called()

            question.ask.return_value = None  # Ctrl+C
            with self.assertRaises(SystemExit):
                tui._select("Mode", ["a"])


class WelcomeTests(unittest.TestCase):

    def test_welcome_screen(self):
        screen = io.StringIO()
        with patch.object(tui, "console", Console(file=screen, width=80)):
            tui.welcome("openrouter", "free:free", "offline", "42 of 50 free requests left today")
        text = screen.getvalue()
        for expected in ("▟██████▙", "wikt2anki", "openrouter · free:free · offline",
                         "42 of 50 free requests left today", "/help for commands"):
            self.assertIn(expected, text)


if __name__ == "__main__":
    unittest.main()
