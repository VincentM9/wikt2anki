import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

try:
    import httpx2 as httpx
except ImportError:
    import httpx

import anthropic
import openai

from wikt2anki.chat import app, compaction, providers, tools


def user(text):
    return {"role": "user", "content": text}


def earlier_turn():
    return [user("Build a Spanish sailing deck. Use one example."),
            {"role": "assistant", "content": "Worked on the deck. " * 500}]


def error(api, code, message):
    response = httpx.Response(code, request=httpx.Request("POST", "https://example.invalid"))
    return api.APIStatusError(message, response=response, body=None)


class CompactionTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("cards", {}), ("draft", None), ("unsaved", False)):
            p = patch.object(tools, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_multiple_turns_retain_goal_and_current_request_without_rewriting_input(self):
        budget = compaction.ContextBudget(None, "sys", [])
        budget.limit = 3000
        latest = user("Only include verbs.")
        messages = [*earlier_turn(), latest]
        with patch("builtins.print"):
            self.assertTrue(budget.compact(messages))
            self.assertIs(messages[-1], latest)
            self.assertIn("Spanish sailing", messages[1]["content"])
            self.assertIn("Current deck: 0", messages[1]["content"])
            messages.extend([{"role": "assistant", "content": "Example " * 1000}, user("continue")])
            self.assertTrue(budget.compact(messages))
        self.assertIn("Spanish sailing", messages[1]["content"])
        self.assertIn("Only include verbs", messages[1]["content"])
        self.assertEqual(messages[-1], user("continue"))
        self.assertEqual(sum(m == user(compaction.RECAP) for m in messages), 1)

    def test_provider_overflow_after_tools_retries_only_request(self):
        client = Mock()
        client.api_key = "fake"
        tool = Mock()
        tool.name, tool.description, tool.input_schema = "save", "Save deck", {}
        tool.call.return_value = "Saved deck.apkg " + "." * 10000
        call = {"id": "a", "type": "function", "function": {"name": "save", "arguments": "{}"},
                "extra_content": {"google": {"thought_signature": "signed"}}}
        reply = Mock(content=None, tool_calls=[NS(id="a", function=NS(name="save", arguments="{}"))])
        reply.model_dump.return_value = {"role": "assistant", "content": None, "tool_calls": [call]}
        final = Mock(content="Done", tool_calls=[])
        final.model_dump.return_value = {"role": "assistant", "content": "Done"}
        send = client.chat.completions.create
        send.side_effect = [NS(choices=[NS(message=reply, finish_reason="tool_calls")]),
                            error(openai, 400, "maximum context length exceeded"),
                            NS(choices=[NS(message=final, finish_reason="stop")])]
        messages = [user("Save my deck")]
        with patch("builtins.print"):
            providers.run_turn_openai(client, "model", messages, [tool], "system")
        self.assertEqual(send.call_count, 3)
        tool.call.assert_called_once_with({})
        sent = send.call_args.kwargs["messages"]
        self.assertEqual(sent[0]["content"], "system")
        self.assertEqual(sent[-2]["tool_calls"], [call])
        self.assertEqual(sent[-1]["tool_call_id"], "a")
        self.assertLess(len(sent[-1]["content"]), 1000)
        self.assertIn("Saved deck.apkg", sent[-1]["content"])

    def test_claude_restarts_with_completed_result_and_signature(self):
        client = Mock()
        block = NS(type="tool_use", id="a", name="list_words", input={})
        first, second = MagicMock(), MagicMock()
        first.__iter__.return_value = iter([NS(content=[block], stop_reason="tool_use")])
        first.generate_tool_call_response.return_value = {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "abc" * 5000}]}
        second.__iter__.return_value = iter([NS(content=[NS(type="text", text="Done")], stop_reason="end_turn")])
        second.generate_tool_call_response.return_value = None
        snapshots = []
        def make(**kwargs):
            snapshots.append(list(kwargs["messages"]))
            return (first, second)[len(snapshots) - 1]
        client.beta.messages.tool_runner.side_effect = make
        with patch.object(compaction, "CLOUD_BYTES", 3000), patch("builtins.print"):
            providers.run_turn_claude(client, "model", [user("Show my deck")], [tools.list_words])
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(snapshots[1][-2]["content"], [block])
        result, = snapshots[1][-1]["content"]
        self.assertEqual(result["tool_use_id"], "a")
        self.assertLess(len(result["content"]), 1000)
        first.generate_tool_call_response.assert_called_once()
        first.close.assert_called_once()

    def test_unrelated_errors_and_irreducible_input_are_not_retried(self):
        client = Mock()
        create = client.chat.completions.create
        for code, message, expected in [(400, "prompt is too long", compaction.ContextTooLarge),
                                        (429, "rate limit", openai.APIStatusError),
                                        (400, "invalid tool schema", openai.APIStatusError)]:
            with self.subTest(message=message):
                create.reset_mock()
                create.side_effect = error(openai, code, message)
                messages = [user("long text " * 1000)]
                before = list(messages)
                with self.assertRaises(expected):
                    providers.run_turn_openai(client, "model", messages)
                create.assert_called_once()
                self.assertEqual(messages, before)

    def test_compacted_failed_turn_restores_last_successful_history(self):
        seen = []
        def run(client, model, messages, *_):
            seen.append([dict(m) for m in messages])
            if len(seen) == 1:
                messages.append({"role": "assistant", "content": "Working." * 1000})
            elif len(seen) == 2:
                budget = compaction.ContextBudget(None, "sys", [])
                budget.recover(messages)
                raise RuntimeError("connection interrupted after compaction")
        with patch("builtins.input", side_effect=["initial", "second", "third", "quit"]), patch("builtins.print"):
            app.chat(anthropic, None, run, "claude", "model", [], "sys")
        self.assertEqual(seen[2], [user("initial"), {"role": "assistant", "content": "Working." * 1000},
                                   user("third")])
