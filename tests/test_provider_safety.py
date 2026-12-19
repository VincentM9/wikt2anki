import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

import openai

from wikt2anki.chat import providers, tools
from wikt2anki.chat.compaction import ContextBudget


def reply(text, calls=()):
    msg = Mock(content=text, tool_calls=[NS(id=str(i), function=NS(name=name, arguments="{}"))
                                        for i, name in enumerate(calls)])
    msg.model_dump.return_value = {"role": "assistant", "content": text}
    return NS(choices=[NS(message=msg, finish_reason="tool_calls" if calls else "stop")])


class ProviderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.send = self.client.chat.completions.create
        self.messages = [{"role": "user", "content": "collect words"}]
        # TestCase.enterContext needs Python 3.11; the project supports 3.10.
        printing = patch("builtins.print")
        printing.start()
        self.addCleanup(printing.stop)

    def test_transient_key_errors_are_not_bad_keys(self):
        client = Mock(base_url="https://example.invalid", api_key="sk-secret")
        for code in (400, 404, 429, 500, 503):
            with self.subTest(code=code):
                client.models.list.side_effect = openai.APIStatusError(
                    "busy sk-secret", response=MagicMock(status_code=code), body=None)
                with self.assertRaisesRegex(RuntimeError, str(code)) as raised:
                    providers.check_key(openai, client)
                self.assertNotIn(client.api_key, str(raised.exception))

    def test_check_key_treats_api_key_400_and_401_as_rejections_only(self):
        client = Mock(base_url="https://example.invalid", api_key="AIza-secret")
        for code, message in (
            (400, "API key not valid for AIza-secret"),
            (400, "API_KEY_INVALID for AIza-secret"),
            (400, "Invalid ApiKey: AIza-secret"),
            (401, "Incorrect key AIza-secret"),
        ):
            with self.subTest(code=code, message=message):
                client.models.list.side_effect = openai.APIStatusError(
                    message, response=MagicMock(status_code=code), body=None)
                problem = providers.check_key(openai, client)
                self.assertIsInstance(problem, str)
                self.assertIn(f"HTTP {code}", problem)
                self.assertNotIn(client.api_key, problem)
                self.assertIn("[REDACTED]", problem)

        for code, message in (
            (400, "bad request parameter AIza-secret"),
            (429, "rate limit for api key AIza-secret"),
            (500, "internal error with API key AIza-secret"),
        ):
            with self.subTest(code=code, message=message):
                client.models.list.side_effect = openai.APIStatusError(
                    message, response=MagicMock(status_code=code), body=None)
                with self.assertRaisesRegex(RuntimeError, str(code)) as raised:
                    providers.check_key(openai, client)
                self.assertNotIn(client.api_key, str(raised.exception))
                self.assertIn("[REDACTED]", str(raised.exception))

    def test_connection_failure_is_recoverable(self):
        self.client.models.list.side_effect = openai.APIConnectionError(request=MagicMock())
        with self.assertRaises(RuntimeError):
            providers.check_key(openai, self.client)

    def test_default_off_and_destructive_questions_never_nudged(self):
        self.assertFalse(providers.auto_continue)

    def test_never_nudge_destructive_questions(self):
        with patch.object(providers, "auto_continue", True):
            for text in ("Should I proceed with deleting all cards?", "Overwrite deck? Ready for the next batch?",
                         "This removes all words. Want me to continue?", "Should I proceed?"):
                with self.subTest(text=text):
                    self.send.side_effect = [reply(text), reply("unexpected")]
                    messages = self.messages.copy()
                    providers.run_turn_openai(self.client, "m", messages)
                    self.assertEqual(len(messages), 2)

    def test_nudge_does_not_enable_removal_or_replace_original_during_compaction(self):
        tool = Mock(description="remove", input_schema={})
        tool.name = "remove_words"
        tool.call.return_value = "removed"
        original = self.messages[0]
        original["content"] += " important" * 1000
        self.messages[:0] = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "x" * 10000}]
        self.send.side_effect = [reply("Ready for the next batch?"), reply(None, [tool.name]), reply("done")]
        with patch.object(providers, "auto_continue", True):
            providers.run_turn_openai(self.client, "m", self.messages, [tool])
        self.assertEqual(self.send.call_count, 3)
        budget = ContextBudget(None, "sys", [])
        self.assertTrue(budget.compact(self.messages, rejected=True))
        self.assertIn(original, self.messages)
        tool.call.assert_not_called()

    def test_empty_tool_list_is_not_all_tools(self):
        self.send.return_value = reply("done")
        providers.run_turn_openai(self.client, "m", self.messages, [])
        self.assertFalse(self.send.call_args.kwargs.get("tools"))
        providers.run_turn_claude(self.client, "m", self.messages, [])
        self.assertEqual(self.client.beta.messages.tool_runner.call_args.kwargs["tools"], [])

    def test_parallel_and_sequential_calls_are_bounded(self):
        for batches in ((3,), (1, 1, 1)):
            with self.subTest(batches=batches), patch.object(providers, "MAX_TOOL_CALLS", 2, create=True):
                self.send.side_effect = [reply(None, ["list_words"] * count) for count in batches] + [reply("done")]
                with patch.object(tools.list_words, "call", return_value="ok") as invoke:
                    with self.assertRaisesRegex(RuntimeError, "limit"):
                        providers.run_turn_openai(self.client, "m", self.messages.copy(), [tools.list_words])
                    self.assertEqual(invoke.call_count, 0 if len(batches) == 1 else 2)

    def test_claude_stops_before_over_limit_execution(self):
        runner = self.client.beta.messages.tool_runner.return_value
        block = NS(type="tool_use", name="list_words", id="a", input={})
        runner.__iter__.return_value = [NS(content=[block], stop_reason="tool_use")] * 3
        runner.generate_tool_call_response.return_value = {"role": "user", "content": []}
        with patch.object(providers, "MAX_TOOL_CALLS", 2, create=True), self.assertRaisesRegex(RuntimeError, "limit"):
            providers.run_turn_claude(self.client, "m", self.messages, [tools.list_words])
        self.assertEqual(runner.generate_tool_call_response.call_count, 2)
        runner.close.assert_called_once()
