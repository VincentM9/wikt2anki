import json
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

try:
    import httpx2 as httpx
except ImportError:
    import httpx

import anthropic
import openai

from wikt2anki.chat import app, compaction, context_window, history, providers, tools, transcript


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
        budget.window = 750
        counter = patch.object(budget, "token_count", return_value=(800, "counted"))
        counter.start()
        self.addCleanup(counter.stop)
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

    def test_configured_window_counts_whole_request_and_triggers_at_83_percent(self):
        client = Mock()
        api = client.with_options.return_value
        api.get.return_value = {"data": [{"id": "small", "meta": {"n_ctx": 2048}},
                                         {"id": "loaded", "meta": {"n_ctx": 65536}}]}
        api.post.side_effect = [{"input_tokens": 54394}, {"input_tokens": 54395}]
        budget = compaction.ContextBudget(client, "system", [tools.list_words],
                                          provider="local", model="loaded")
        messages = [*earlier_turn(), user("Continue")]
        with patch("builtins.print"):
            self.assertFalse(budget.compact(messages))
            self.assertTrue(budget.compact(messages))
        api.get.assert_called_once()
        body = api.post.call_args.kwargs["body"]
        self.assertEqual(body["messages"][0], {"role": "system", "content": "system"})
        self.assertEqual(body["tools"][0]["function"]["name"], "list_words")

    def test_unknown_capacity_does_not_compact_on_byte_size(self):
        messages = [user("hello"), {"role": "assistant", "content": "x" * 100_000}, user("more")]
        budget = compaction.ContextBudget(None, "sys", [])
        self.assertFalse(budget.compact(messages))
        budget.observe(messages[1], 7900, 100)
        budget.window = 10000
        self.assertFalse(budget.compact(messages))
        budget.observe(messages[1], 8200, 100)
        with patch("builtins.print"):
            self.assertTrue(budget.compact(messages))

    def test_every_configurable_threshold_triggers_at_first_whole_token(self):
        for window in (1000, 4093, 65536):
            for percent in range(1, 101):
                with self.subTest(window=window, percent=percent):
                    messages = [*earlier_turn(), user("Continue")]
                    before = list(messages)
                    budget = compaction.ContextBudget(None, "sys", [], window=window)
                    budget.percent = percent
                    trigger = (window * percent + 99) // 100
                    budget.observe(messages[1], trigger - 1, 0)
                    self.assertFalse(budget.compact(messages))
                    self.assertEqual(messages, before)
                    budget.observe(messages[1], trigger - 1, 1)
                    with patch("builtins.print"):
                        self.assertTrue(budget.compact(messages))
                    self.assertEqual(messages[-1], before[-1])

    def test_discarded_turn_usage_cannot_trigger_compaction_of_restored_history(self):
        messages = [*earlier_turn(), user("Retry")]
        budget = compaction.ContextBudget(None, "sys", [], window=1000)
        discarded_reply = dict(messages[1])  # Same text as a live reply, from another request.
        budget.observe(discarded_reply, 850, 20)
        self.assertFalse(budget.compact(messages))

    def test_auto_compacted_dialogue_is_still_readable_in_the_saved_log(self):
        messages = [*earlier_turn(), user("Include conjugations")]
        full_reply = messages[1]["content"]
        budget = compaction.ContextBudget(None, "sys", [], window=1000)
        budget.observe(messages[1], 800, 30)
        with tempfile.TemporaryDirectory() as folder, patch("builtins.print"):
            with transcript.session(folder, True, []):
                for msg in messages:
                    transcript.record(msg["role"], text=msg["content"])
                path = transcript.current_path()
                self.assertTrue(budget.compact(messages))
            self.assertNotIn(full_reply, [m["content"] for m in messages])
            excerpt, archive = history.load(path)
            self.assertIn(full_reply, archive)
            self.assertIn("Include conjugations", excerpt)

    def test_local_window_becomes_available_after_the_first_model_reply(self):
        client = Mock()
        api = client.with_options.return_value
        api.post.return_value = {}  # No prompt-count endpoint on this backend.
        budget = compaction.ContextBudget(client, "sys", [], model="local-model", provider="local")
        messages = earlier_turn()
        with patch.object(context_window, "window_tokens", side_effect=[None, 1000]), patch("builtins.print"):
            self.assertFalse(budget.compact(messages[:1]))
            budget.observe(messages[1], 800, 30)
            messages.append(user("Continue"))
            self.assertTrue(budget.compact(messages))
        self.assertEqual(messages[-1], user("Continue"))

    def test_usage_only_applies_to_latest_assistant(self):
        messages = earlier_turn()
        budget = compaction.ContextBudget(None, "sys", [], window=1000)
        budget.observe(messages[-1], 990, 1)
        messages.extend([user("next"), {"role": "assistant", "content": "done"}])
        self.assertEqual(budget.token_count(messages), (None, None))

    def test_discovery_retries_after_successful_replies_not_every_compact(self):
        for provider in ("local", "openrouter"):
            with self.subTest(provider=provider), patch.object(
                    context_window, "window_tokens", side_effect=[None, None, 1000]) as lookup:
                budget = compaction.ContextBudget(Mock(), "sys", [], provider=provider, model="model")
                messages = earlier_turn()
                for i in range(3):
                    budget.compact(messages)
                    budget.compact(messages)
                    self.assertEqual(lookup.call_count, i + 1)
                    budget.observe(messages[-1], 1, 1)
                self.assertEqual(budget.window, 1000)

    def test_native_window_when_standard_listing_fails(self):
        client = Mock(base_url="http://localhost/v1")
        client.with_options.return_value.get.side_effect = [
            error(openai, 503, "busy"), {"models": [{"name": "model", "context_length": 4000}]}]
        self.assertEqual(context_window.window_tokens(client, "local", "model"), 4000)

    def test_counter_retries_after_transient_failure_and_new_reply(self):
        client = Mock()
        api = client.with_options.return_value
        api.beta.messages.count_tokens.side_effect = [error(anthropic, 503, "busy"), NS(input_tokens=9)]
        budget = compaction.ContextBudget(client, "sys", [], provider="claude", window=1000)
        messages = earlier_turn()
        self.assertEqual(budget.token_count(messages), (None, None))
        budget.observe(messages[-1], 1, 1)
        self.assertEqual(budget.token_count(messages), (9, "counted"))

    def test_threshold_is_private(self):
        import os
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            compaction.configure_threshold(Mock(), "42", folder)
            if os.name != "nt":
                self.assertEqual((Path(folder) / "autocompact.txt").stat().st_mode & 0o077, 0)

    def test_disabled_threshold_skips_counting_and_still_recovers_from_overflow(self):
        budget = compaction.ContextBudget(None, "sys", [], provider="local")
        budget.percent = None
        messages = [*earlier_turn(), user("Continue")]
        with patch.object(context_window, "window_tokens") as lookup, \
                patch.object(budget, "token_count") as count, patch("builtins.print"):
            self.assertFalse(budget.compact(messages))
            budget.recover(messages)
            lookup.assert_not_called()
            count.assert_not_called()
        self.assertEqual(messages[0], user(compaction.RECAP))

    def test_loaded_instance_and_cloud_capacities(self):
        client = Mock(base_url="http://localhost:1234/v1/")
        api = client.with_options.return_value
        api.get.side_effect = [
            {"data": [{"id": "other"}, {"id": "m"}]}, {"models": []},
            {"models": [{"key": "m", "max_context_length": 131072, "loaded_instances": [
                {"id": "chosen", "config": {"context_length": 8192}}]}]}]
        self.assertEqual(context_window.window_tokens(client, "local", "m"), 8192)
        api.get.side_effect = None
        api.get.return_value = {"inputTokenLimit": 1000000}
        self.assertEqual(context_window.window_tokens(client, "gemini", "m"), 1000000)
        api.get.return_value = {"data": [{"id": "router/m", "context_length": 128000}]}
        self.assertEqual(context_window.window_tokens(client, "openrouter", "router/m"), 128000)
        api.models.retrieve.return_value = NS(max_input_tokens=200000)
        self.assertEqual(context_window.window_tokens(client, "claude", "m"), 200000)
        self.assertEqual(context_window.window_tokens(client, "openai", "gpt-5"), 400000)

    def test_local_message_counter_preserves_parallel_tool_results(self):
        def call(i):
            return {"id": str(i), "function": {"name": "lookup", "arguments": '{"word":"a"}'}}
        messages = [user("hi"), {"role": "assistant", "content": None, "tool_calls": [call(1), call(2)]},
                    {"role": "tool", "tool_call_id": "1", "content": "first"},
                    {"role": "tool", "tool_call_id": "2", "content": "second"}]
        client = Mock()
        counter = client.with_options.return_value.post
        counter.side_effect = [error(openai, 404, "not supported"), {"input_tokens": 51}, {"input_tokens": 52}]
        budget = compaction.ContextBudget(client, "sys", [], provider="local", model="m", window=1000)
        self.assertFalse(budget.compact(messages))
        self.assertFalse(budget.compact(messages))
        self.assertEqual(counter.call_args.args[0], "/messages/count_tokens")
        native = counter.call_args.kwargs["body"]["messages"]
        self.assertEqual([b["tool_use_id"] for b in native[-1]["content"]], ["1", "2"])
        self.assertEqual([b["input"] for b in native[-2]["content"]], [{"word":"a"}] * 2)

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
        with tempfile.TemporaryDirectory() as folder, patch("builtins.print"), \
                transcript.session(folder, True, []):
            providers.run_turn_openai(client, "model", messages, [tool], "system")
            rows = [json.loads(line) for line in transcript.current_path().read_text().splitlines()]
            self.assertIn("context_compacted", [row["event"] for row in rows])
            result, = [row["content"] for row in rows if row["event"] == "tool_result"]
            self.assertEqual(result, tool.call.return_value)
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
        budget = compaction.ContextBudget(client, "sys", [tools.list_words], window=750)
        with patch("builtins.print"), patch.object(budget, "token_count", side_effect=[(10, "counted"), (8200, "counted")]):
            providers.run_turn_claude(client, "model", [user("Show my deck")], [tools.list_words], "sys", budget)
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
