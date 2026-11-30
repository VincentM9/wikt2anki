"""The chat: the AI tool loops, providers, key handling at startup, and chat-time errors."""

import importlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

import anthropic
import openai

from wikt2anki.chat import app, commands, local, providers, tools
from wikt2anki.paths import DEFAULT_DB

try:  # the HTTP library the API clients are built on
    http_lib = importlib.import_module("httpx2")
except ImportError:
    http_lib = importlib.import_module("httpx")
REQUEST = http_lib.Request("POST", "https://example.invalid/v1")


def api_error(api, name, status=400, message="something went wrong"):
    return getattr(api, name)(message, response=http_lib.Response(status, request=REQUEST),
                              body=None)


def connection_error(api):
    return api.APIConnectionError(request=REQUEST)


class ToolLoopTests(unittest.TestCase):
    """run_turn_openai and run_turn_claude run tools until the model gives a plain reply."""

    def setUp(self):
        for target, value in [("cards", {}), ("unsaved", False)]:
            patcher = patch.object(tools, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def openai_message(content=None, calls=()):
        tool_calls = [NS(id=f"call{i}", function=NS(name=name, arguments=args))
                      for i, (name, args) in enumerate(calls)] or None
        message = NS(content=content, tool_calls=tool_calls)
        message.model_dump = lambda exclude_none: {"role": "assistant", "content": content}
        return NS(choices=[NS(message=message)])

    def test_openai_loop_runs_tools_and_reports_bad_calls(self):
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            self.openai_message("Checking.", [("list_words", "{}"),
                                              ("list_words", "{not json"),
                                              ("no_such_tool", "{}")]),
            self.openai_message("Your deck is empty."),
        ]
        messages = [{"role": "user", "content": "what's in my deck?"}]
        with patch("builtins.print") as printed:
            providers.run_turn_openai(client, "model", messages)
        results = [m["content"] for m in messages if m.get("role") == "tool"]
        self.assertEqual(results[0], "The deck is empty.")
        self.assertTrue(results[1].startswith("Error:"))  # bad JSON goes back to the model
        self.assertTrue(results[2].startswith("Error:"))  # so does an unknown tool
        self.assertEqual(messages[-1]["content"], "Your deck is empty.")
        printed.assert_any_call("\nai> Your deck is empty.")
        sent = client.chat.completions.create.call_args.kwargs
        self.assertEqual(sent["messages"][0], {"role": "system", "content": tools.SYSTEM})
        self.assertEqual({t["function"]["name"] for t in sent["tools"]},
                         {"lookup_words", "remove_words", "list_words", "save_deck",
                          "word_frequency", "common_words", "web_search", "read_web_page"})

    def test_claude_loop_mirrors_history_and_shows_refusals(self):
        replies = [NS(content=[NS(type="text", text="Looking."), NS(type="tool_use", text="")],
                      stop_reason="tool_use"),
                   NS(content=[], stop_reason="refusal")]
        runner = MagicMock()
        runner.__iter__.return_value = iter(replies)
        runner.generate_tool_call_response.side_effect = [{"role": "user", "content": "result"},
                                                          None]
        client = MagicMock()
        client.beta.messages.tool_runner.return_value = runner
        messages = [{"role": "user", "content": "hi"}]
        with patch("builtins.print") as printed:
            providers.run_turn_claude(client, "claude-model", messages)
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user", "assistant"])
        printed.assert_any_call("\nai> Looking.")
        printed.assert_any_call("\nai> (declined to answer this request)")


class ProviderTests(unittest.TestCase):

    def test_make_client_per_provider(self):
        api, client, run_turn = providers.make_client("claude", "sk-ant-x")
        self.assertIs(api, anthropic)
        self.assertIs(run_turn, providers.run_turn_claude)
        _, client, run_turn = providers.make_client("openai", "sk-x")
        self.assertIn("api.openai.com", str(client.base_url))
        self.assertIs(run_turn, providers.run_turn_openai)
        _, client, _ = providers.make_client("gemini", "AIza")
        self.assertIn("generativelanguage.googleapis.com", str(client.base_url))
        _, client, _ = providers.make_client("openrouter", "sk-or-x")
        self.assertTrue(str(client.base_url).startswith(providers.OPENROUTER_BASE_URL))
        self.assertEqual(client.default_headers.get("X-Title"), "wikt2anki")
        _, client, _ = providers.make_client("local", None)
        self.assertTrue(str(client.base_url).startswith(local.OLLAMA.url))  # Ollama by default
        self.assertEqual(client.timeout, 600)
        _, client, _ = providers.make_client("local", None, "http://localhost:8080/v1")
        self.assertIn("8080", str(client.base_url))

    def test_guess_provider(self):
        for key, provider in [("AIzaSy", "gemini"), ("AQ.abc", "gemini"), ("hello", None),
                              ("sk-or-v1-x", "openrouter"), ("sk-ant-x", "claude")]:
            self.assertEqual(providers.guess_provider(key), provider)

    def test_check_key(self):
        client = Mock(api_key="sk-secret", base_url="https://api.openai.com/v1/")
        self.assertIsNone(providers.check_key(openai, client))
        client.models.list.side_effect = api_error(openai, "AuthenticationError", 401,
                                                   "Incorrect key sk-secret")
        problem = providers.check_key(openai, client)
        self.assertIn("HTTP 401", problem)
        self.assertNotIn("sk-secret", problem)  # the key is never echoed back
        self.assertIn("[REDACTED]", problem)

    def test_check_key_uses_openrouter_key_endpoint(self):
        client = Mock(api_key="sk-or-x", base_url=providers.OPENROUTER_BASE_URL + "/")
        self.assertIsNone(providers.check_key(openai, client))
        client.get.assert_called_once()
        self.assertEqual(client.get.call_args.args[0], "/key")
        client.models.list.assert_not_called()

    def test_check_key_unreachable_exits(self):
        client = Mock(api_key="local", base_url="http://localhost:11434/v1/")
        client.models.list.side_effect = connection_error(openai)
        with self.assertRaisesRegex(SystemExit, "ollama serve"):
            providers.check_key(openai, client)
        client.api_key = "sk-x"
        with self.assertRaisesRegex(SystemExit, "internet connection"):
            providers.check_key(openai, client)

    def test_check_local_model(self):
        client = Mock(base_url=local.OLLAMA.url + "/")
        client.models.list.return_value = [NS(id="qwen3.6:latest"), NS(id="gemma4:e4b")]
        with patch("builtins.print") as printed:
            local.check_local_model(client, "qwen3.6")  # ":latest" may be left out
            local.check_local_model(client, "gemma4:e4b")
            printed.assert_not_called()
            local.check_local_model(client, "llama9")
        self.assertIn("doesn't list 'llama9'", printed.call_args_list[0].args[0])
        self.assertIn("ollama pull llama9", printed.call_args_list[1].args[0])


class StartupTests(unittest.TestCase):
    """main(): where the key comes from, when it's saved, and the menus' callbacks."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.env_file = os.path.join(temp.name, ".env")
        self.client = Mock(base_url=providers.OPENROUTER_BASE_URL)
        self.used = []  # (provider, key) passed to make_client

    def start(self, argv, environ=None, inputs=(), problems=(), keys=(), login=None, tty=False,
              setup=None, run_turn=None):
        """Run main() until the chat prompt, then quit. Returns everything printed."""
        def make_client(provider, key, base_url=None):
            self.used.append((provider, key) if base_url is None else (provider, key, base_url))
            return openai, self.client, run_turn or Mock()

        problems = list(problems)
        patches = [
            patch.object(tools, "cards", {}), patch.object(tools, "unsaved", False),
            patch.dict(os.environ, environ or {}, clear=True),
            patch("sys.argv", ["chat.py", "--no-draft", *argv]),
            patch.object(app.auth, "ENV_FILE", self.env_file),
            patch("builtins.input", side_effect=[*inputs, EOFError]),
            patch("getpass.getpass", side_effect=[*keys, EOFError]),
            patch.object(app, "make_client", side_effect=make_client),
            patch.object(local, "check_local_model"),
            patch.object(app, "check_key",
                         side_effect=lambda api, client: problems.pop(0) if problems else None),
            patch.object(app, "openrouter_free_requests", return_value="42 of 50"),
            patch("sys.stdin.isatty", return_value=tty),
            patch("sys.stdout.isatty", return_value=tty),
            patch("builtins.print"),
        ]
        if login:
            patches.append(patch.object(app.auth, "openrouter_login", side_effect=login))
        if setup:
            patches.append(patch("wikt2anki.chat.tui.setup", side_effect=setup))
            patches.append(patch("wikt2anki.chat.tui.welcome"))
        for p in patches:
            p.start()
        try:
            app.main()
            return "\n".join(" ".join(map(str, c.args)) for c in print.call_args_list)
        finally:
            for p in reversed(patches):
                p.stop()

    def saved(self):
        return Path(self.env_file).read_text() if os.path.exists(self.env_file) else ""

    def test_pasted_key_is_recognised_and_saved(self):
        output = self.start([], inputs=["sk-or-v1-new"])  # stdin isn't a tty: input() is used
        self.assertEqual(self.used, [("openrouter", "sk-or-v1-new")])
        self.assertIn("OPENROUTER_API_KEY=sk-or-v1-new", self.saved())
        self.assertIn("Saved the key to .env", output)
        self.assertIn("(42 of 50 free requests left today)", output)

    def test_unknown_key_format_asks_for_the_provider(self):
        self.start([], inputs=["weird-key", "nonsense", "gemini"])
        self.assertEqual(self.used, [("gemini", "weird-key")])
        self.assertIn("GEMINI_API_KEY=weird-key", self.saved())

    def test_rejected_key_is_asked_again_and_not_saved(self):
        output = self.start(["--provider", "openai"], inputs=["sk-bad", "sk-good"],
                            problems=["API check failed (HTTP 401): bad key."])
        self.assertIn("API check failed (HTTP 401): bad key. Try again.", output)
        self.assertIn("OPENAI_API_KEY=sk-good", self.saved())
        self.assertNotIn("sk-bad", self.saved())

    def test_key_from_dotenv_is_used_and_replaced_if_rejected(self):
        Path(self.env_file).write_text("OPENROUTER_API_KEY=sk-or-old\n")
        output = self.start(["--provider", "openrouter"], inputs=["sk-or-fresh"],
                            problems=["API check failed (HTTP 401): User not found"])
        self.assertIn("Using the API key in .env.", output)
        self.assertIn("The key saved in .env was rejected", output)
        self.assertEqual(self.saved().count("OPENROUTER_API_KEY="), 1)
        self.assertIn("OPENROUTER_API_KEY=sk-or-fresh", self.saved())

    def test_valid_dotenv_key_is_not_rewritten(self):
        Path(self.env_file).write_text("# mine\nOPENROUTER_API_KEY=sk-or-ok\n")
        self.start(["--provider", "openrouter"])
        self.assertEqual(self.used, [("openrouter", "sk-or-ok")])
        self.assertEqual(self.saved(), "# mine\nOPENROUTER_API_KEY=sk-or-ok\n")

    def test_rejected_environment_variable_exits(self):
        with self.assertRaisesRegex(SystemExit, "Check OPENAI_API_KEY"):
            self.start([], environ={"OPENAI_API_KEY": "sk-env"}, problems=["HTTP 401"])

    def test_environment_variable_wins_over_dotenv(self):
        Path(self.env_file).write_text("OPENROUTER_API_KEY=sk-or-file\n")
        self.start([], environ={"OPENROUTER_API_KEY": "sk-or-env"})
        self.assertEqual(self.used, [("openrouter", "sk-or-env")])

    def test_browser_login_and_fallback(self):
        output = self.start(["--login"], login=["sk-or-from-browser"])
        self.assertEqual(self.used, [("openrouter", "sk-or-from-browser")])
        self.assertIn("OPENROUTER_API_KEY=sk-or-from-browser", self.saved())
        self.used.clear()
        output = self.start(["--login"], login=RuntimeError("Login cancelled"),
                            inputs=["sk-or-pasted"])
        self.assertIn("Login cancelled. You can paste an API key instead.", output)
        self.assertEqual(self.used, [("openrouter", "sk-or-pasted")])

    def test_login_ignores_a_saved_key(self):
        Path(self.env_file).write_text("OPENROUTER_API_KEY=sk-or-old\n")
        self.start(["--login"], login=["sk-or-new"])
        self.assertEqual(self.used, [("openrouter", "sk-or-new")])

    def test_option_conflicts(self):
        with patch("sys.stderr"):
            for argv in (["--login", "--provider", "claude"], ["--base-url", "http://x", "--provider",
                                                               "gemini"]):
                with self.subTest(argv=argv), self.assertRaises(SystemExit):
                    self.start(argv)

    def test_base_url_implies_local_and_needs_no_key(self):
        self.start(["--base-url", "http://localhost:8080/v1", "--model", "m"])
        self.assertEqual(self.used, [("local", None, "http://localhost:8080/v1")])
        self.assertEqual(self.saved(), "")

    def test_menu_callbacks(self):
        """With menus, main() passes callbacks to tui.setup: check what they return."""
        seen = {}
        lm_studio = local.SERVERS[1]

        def setup(db_path, providers, list_models, sign_in_choices, *given):
            found = [local.Found(local.OLLAMA, [("gemma4:e4b", True), ("qwen3.6:latest", False)]),
                     local.Found(lm_studio)]
            with patch.object(local, "discover", return_value=found):
                seen["local"] = list_models("local")
            with patch.object(local, "discover", return_value=[local.Found(lm_studio)]):
                seen["local down"] = list_models("local")
            free = {"data": [{"id": "free:free", "pricing": {"prompt": "0", "completion": "0"},
                              "supported_parameters": ["tools"]}]}
            with patch.object(app.requests, "get", return_value=Mock(json=lambda: free)):
                seen["openrouter"] = list_models("openrouter")
            with patch.object(app.requests, "get", side_effect=app.requests.ConnectionError()):
                seen["openrouter down"] = list_models("openrouter")
            seen["claude"] = list_models("claude")
            seen["sign in"] = sign_in_choices("openrouter")
            seen["sign in claude"] = sign_in_choices("claude")
            return None, "openrouter", "free:free", "browser"

        self.start([], tty=True, setup=setup, login=["sk-or-from-browser"])
        ollama, studio = seen["local"]
        self.assertEqual(ollama.title, "Ollama  localhost:11434")
        self.assertEqual(ollama.models, [("gemma4:e4b  (loaded)", (local.OLLAMA.url, "gemma4:e4b")),
                                         ("qwen3.6:latest", (local.OLLAMA.url, "qwen3.6:latest"))])
        self.assertEqual(studio.models, [])
        self.assertEqual(studio.problem, "server not running")
        self.assertIn("open LM Studio", studio.hint)
        self.assertIn("No local model server is running", seen["local down"])
        self.assertIn("LM Studio (localhost:1234): open LM Studio", seen["local down"])
        self.assertEqual(seen["openrouter"][0][1], "openrouter/free")
        self.assertEqual(seen["openrouter"][1:], ["free:free"])
        self.assertEqual(seen["openrouter down"], [])
        self.assertEqual(seen["claude"], [])
        self.assertEqual([value for _, value in seen["sign in"]], ["browser", "paste"])
        self.assertEqual(seen["sign in claude"], [])
        # The "browser" choice from the menu started the login.
        self.assertEqual(self.used, [("openrouter", "sk-or-from-browser")])

    def test_local_model_from_the_menu_sets_the_server(self):
        url = local.SERVERS[1].url
        self.start([], tty=True,
                            setup=lambda *a: (None, "local", (url, "google/gemma-4-e4b"), None))
        self.assertEqual(self.used, [("local", None, url)])
        self.assertEqual(self.saved(), "")

    def test_local_without_menus_finds_a_server_and_model(self):
        found = [local.Found(local.OLLAMA, [("gemma4:e4b", False)])]
        with patch.object(local, "discover", return_value=found):
            output = self.start(["--provider", "local"])
            self.assertIn("Using Ollama (gemma4:e4b)", output)
        with patch.object(local, "discover", return_value=[]), \
                self.assertRaisesRegex(SystemExit, "No local model server found"):
            self.start(["--provider", "local"])
        with patch.object(local, "list_models", return_value=[("m1", True)]):
            self.assertIn("Using local (m1)", self.start(["--base-url", "http://localhost:9/v1"]))
        with patch.object(local, "list_models", side_effect=app.requests.ConnectionError()), \
                self.assertRaisesRegex(SystemExit, "Couldn't reach the local model server"):
            self.start(["--base-url", "http://localhost:9/v1"])

    def test_no_web_removes_the_web_tools(self):
        sent = {}

        def run_turn(client, model, messages, tool_list, system):
            sent.update(tools=[t.name for t in tool_list], system=system)

        self.start(["--base-url", "http://localhost:9/v1", "--model", "m", "--no-web"],
                   inputs=["hi"], run_turn=run_turn)
        self.assertNotIn("web_search", sent["tools"])
        self.assertIn("lookup_words", sent["tools"])
        self.assertNotIn("web_search", sent["system"])


class LocalStartupTests(unittest.TestCase):
    """app.py's local model choices: the menu's sections and finding a model without it."""

    def test_menu_sections_for_servers_without_models(self):
        from wikt2anki.chat import tui
        empty = local.Found(local.OLLAMA, [])
        with patch.object(local, "discover", return_value=[empty]):
            # Nothing can be chosen, so there's a message instead of a menu.
            self.assertIn("Ollama has no models", app.local_model_groups(tui))
        found = [empty, local.Found(local.SERVERS[1], [("m", False)])]
        with patch.object(local, "discover", return_value=found) as discover:
            groups = app.local_model_groups(tui, "http://localhost:9/v1")
        discover.assert_called_once_with(["http://localhost:9/v1"])
        self.assertEqual(groups[0].problem, "no models downloaded")
        self.assertEqual(groups[1].models, [("m", (local.SERVERS[1].url, "m"))])

    def test_resolve_local(self):
        url = "http://localhost:9/v1"
        self.assertEqual(app.resolve_local(url, "given"), (url, "given"))
        with patch.object(local, "list_models", return_value=[]), \
                self.assertRaisesRegex(SystemExit, "has no models"):
            app.resolve_local(url, None)
        # A model no server lists is tried on the first running server (with a warning later).
        found = [local.Found(local.SERVERS[1]), local.Found(local.OLLAMA, [("gemma", False)])]
        with patch.object(local, "discover", return_value=found):
            self.assertEqual(app.resolve_local(None, "nope"), (local.OLLAMA.url, "nope"))
            self.assertEqual(app.resolve_local(None, None), (local.OLLAMA.url, "gemma"))
        with patch.object(local, "discover", return_value=found[:1]), \
                self.assertRaisesRegex(SystemExit, "No local model server is running"):
            app.resolve_local(None, "nope")

    def test_offline_option(self):
        argv = ["run.py chat", "--no-menu", "--base-url", "http://localhost:9/v1", "--model", "m"]
        with tempfile.TemporaryDirectory() as folder:
            db = os.path.join(folder, "words.db")
            with patch("sys.argv", [*argv, "--offline", db]), patch("sys.stderr"), \
                    self.assertRaises(SystemExit):
                app.main()
            open(db, "w").close()
            with patch("sys.argv", [*argv, "--offline", db]), \
                    patch.object(tools, "offline_db", None), \
                    patch.object(app.auth, "load_env", return_value=[]), \
                    patch.object(app, "connect", return_value=(openai, Mock(), Mock(), "local")), \
                    patch("builtins.input", side_effect=EOFError), patch("builtins.print"):
                app.main()
                self.assertEqual(tools.offline_db, db)


class ChatErrorTests(unittest.TestCase):
    """Errors during a turn are explained, and the session continues."""

    def run_error(self, error, provider="openrouter"):
        def run_turn(client, model, messages, tool_list, system):
            raise error

        env = {"OPENROUTER_API_KEY": "sk-or-x", "ANTHROPIC_API_KEY": "sk-ant-x"}
        api = anthropic if provider == "claude" else openai
        client = Mock(base_url="http://localhost:11434/v1/")
        with patch.object(tools, "cards", {}), patch.object(tools, "unsaved", False), \
                patch.dict(os.environ, env, clear=True), \
                patch("sys.argv", ["chat.py", "--no-menu", "--provider", provider, "--model", "m"]), \
                patch.object(app.auth, "ENV_FILE", os.devnull), \
                patch("builtins.input", side_effect=["hello", "quit"]), \
                patch.object(app, "make_client", return_value=(api, client, run_turn)), \
                patch.object(app, "check_key", return_value=None), \
                patch.object(local, "check_local_model"), \
                patch.object(app, "resolve_local", return_value=(local.OLLAMA.url, "m")), \
                patch.object(app, "openrouter_free_requests", return_value=None), \
                patch("builtins.print") as printed:
            app.main()
        return "\n".join(" ".join(map(str, c.args)) for c in printed.call_args_list)

    def test_each_error_gets_a_helpful_message(self):
        cases = [
            (api_error(openai, "RateLimitError", 429), "openrouter",
             ["Rate-limited", "Free OpenRouter models have per-minute and daily limits"]),
            (api_error(openai, "NotFoundError", 404, "No endpoints matching your data policy"),
             "openrouter", ["Model or endpoint not found", "openrouter.ai/settings/privacy"]),
            (api_error(openai, "InternalServerError", 500, "upstream down"), "openrouter",
             ["API error (500)"]),
            (api_error(anthropic, "AuthenticationError", 401), "claude",
             ["Your API key was rejected"]),
            (connection_error(openai), "local", ["Couldn't reach the local model server"]),
            (connection_error(openai), "openrouter", ["Check your internet connection"]),
            (RuntimeError("boom"), "openrouter", ["Unexpected error: RuntimeError: boom"]),
        ]
        for error, provider, expected in cases:
            with self.subTest(error=type(error).__name__, provider=provider):
                output = self.run_error(error, provider)
                for text in expected:
                    self.assertIn(text, output)


class DeckToolTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        previous = os.getcwd()
        os.chdir(temp.name)
        self.addCleanup(os.chdir, previous)
        for target, value in [("cards", {}), ("unsaved", False)]:
            patcher = patch.object(tools, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_save_deck_rules(self):
        with patch("builtins.print"):
            self.assertIn("the deck is empty", tools.save_deck.call({"filename": "a.apkg"}))
            tools.cards["hola", "es"] = tools.CardEntry([("Interjection", "hello", [])], "src")
            self.assertIn("must end in .apkg or .tsv", tools.save_deck.call({"filename": "a.txt"}))
            # Paths are reduced to a file name, so nothing is written outside this folder.
            result = tools.save_deck.call({"filename": "../../escape.tsv"})
        self.assertIn("Saved 1 card(s)", result)
        self.assertTrue(os.path.exists("escape.tsv"))
        self.assertFalse(tools.unsaved)

    def test_remove_words_messages(self):
        for word, lang, gloss in [("chat", "fr", "cat"), ("chat", "en", "talk"), ("hola", "es", "hi")]:
            tools.cards[word, lang] = tools.CardEntry([("Noun", gloss, [])], "")
        result = tools.remove_words.call({"words": ["chat", "hola", "nope"]})
        self.assertIn("Removed: hola", result)
        self.assertIn("Not in the deck: nope", result)
        self.assertIn("Specify a language for: chat", result)

    def test_lookup_reports_network_errors_and_skips_blanks(self):
        with patch.object(tools, "offline_db", None), \
                patch.object(tools, "fetch_definitions",
                             side_effect=tools.requests.ConnectionError("no network")), \
                patch("time.sleep"), patch("builtins.print"):
            result = tools.lookup_words.call({"words": ["hola", "  "], "lang": "es"})
        self.assertIn("hola: error (no network)", result)
        self.assertIn("Deck now has 0 word(s)", result)

    def test_commands_usage_and_interrupt(self):
        with patch("builtins.print") as printed:
            commands.run_command("/save")
            commands.run_command("/add")
            commands.run_command("/remove ")
            with patch.object(tools.lookup_words, "call", side_effect=KeyboardInterrupt):
                self.assertFalse(commands.run_command("/add hola"))
        output = "\n".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("Usage: /save", output)
        self.assertIn("Usage: /add", output)
        self.assertIn("Usage: /remove", output)
        self.assertIn("stopped, 0 word(s) added so far", output)

    def test_data_commands(self):
        from wikt2anki import app_update
        from wikt2anki.dictionary import downloads
        with patch.object(tools, "offline_db", None), \
                patch.object(downloads, "show_languages") as show, \
                patch.object(downloads, "download_languages") as download, \
                patch.object(downloads, "update_languages") as update, \
                patch.object(app_update, "update_app", return_value=True) as update_app, \
                patch("os.path.exists", return_value=True), \
                patch("builtins.print") as printed:
            commands.run_command("/languages")
            commands.run_command("/download")
            commands.run_command("/download es fr")
            commands.run_command("/update")
            commands.run_command("/update es")
            commands.run_command("/update app")
        show.assert_called_once_with(DEFAULT_DB)
        download.assert_called_once_with(["es", "fr"], DEFAULT_DB)
        self.assertEqual([c.args[0] for c in update.call_args_list], [[], ["es"]])
        update_app.assert_called_once()
        output = "\n".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("Usage: /download es", output)
        self.assertIn("You're in online mode", output)
        self.assertIn("save it before restarting", output)


if __name__ == "__main__":
    unittest.main()
