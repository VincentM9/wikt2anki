import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import openai
from openai.types.chat import ChatCompletion

from wikt2anki.chat import app, history, providers, tools, transcript


class ChatHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "chat-logs").mkdir()

    def log(self, name, *rows):
        path = self.root / "chat-logs" / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def chat(self, prompts, turn, logging=False, client=None):
        with patch.object(app, "DATA_DIR", self.root), patch.object(tools, "cards", {}), \
                patch.object(tools, "draft", None), patch.object(tools, "unsaved", False), \
                patch("builtins.input", side_effect=[*prompts, "quit"]), patch("builtins.print") as out, \
                transcript.session(self.root, logging, []):
            app.chat(openai, client, turn, "local", "test", [], "test prompt")
        return "\n".join(str(c.args[0]) for c in out.call_args_list if c.args)

    def test_history_is_local_and_selected_snapshot_is_paged(self):
        selected = self.log("chat-first.jsonl", {"event": "user", "text": "Spanish sailing terms"},
                            {"event": "tool_result", "content": "x" * 7500 + "tail result"},
                            {"event": "assistant", "text": "Next up: navigation."})
        self.log("chat-other.jsonl", {"event": "user", "text": "unrelated private topic"})
        with selected.open("ab") as f:
            f.write(b'{"event": "us')
        seen = []
        pages = []
        def turn(client, model, messages, tool_list, system, budget):
            seen.append(messages[-1]["content"])
            if len(seen) == 2:
                reader = next(t for t in tool_list if t.name == "read_chat_log")
                pages.extend([reader.call({}), reader.call({"start": 6000})])
            messages.append({"role": "assistant", "content": "ok"})
        out = self.chat(["/history", "hello", "/continue chat-first.jsonl"], turn, logging=True)
        self.assertIn("chat-other.jsonl  unrelated private topic", out)
        self.assertEqual(out.count("  (no conversation)"), 0)
        opening, continued = seen
        self.assertEqual(opening, "hello")
        self.assertIn("Spanish sailing terms", continued)
        self.assertIn("Next up: navigation.", continued)
        self.assertNotIn("unrelated private topic", continued)
        self.assertIn("Current deck: 0 word(s)", continued)
        first, last = pages
        self.assertIn("Next offset: 6000", first)
        self.assertIn("tail result", last)
        self.assertIn("End of log", last)

    def test_latest_skips_empty_sessions_and_retry_keeps_intent(self):
        self.log("chat-deck.jsonl", {"event": "user", "text": "Use 40 travel words"})
        empty = self.log("chat-empty.jsonl", {"event": "user", "text": "/history"},
                         {"event": "user", "text": "quit"})
        os.utime(empty, (2000000000, 2000000000))
        seen = []
        def turn(client, model, messages, tool_list, system, budget):
            seen.append(messages[-1]["content"])
            if len(seen) == 1:
                raise RuntimeError("lost connection")
            messages.append({"role": "assistant", "content": "ok"})
        self.chat(["/continue", "retry", "thanks"], turn)
        self.assertIn("Use 40 travel words", seen[0])
        self.assertIn("Summarize", seen[0])
        self.assertIn("Use 40 travel words", seen[1])
        self.assertEqual(seen[2], "thanks")

    def test_clear_forgets_context_and_truncates_only_the_current_log(self):
        prior = self.log("chat-past.jsonl", {"event": "user", "text": "Previous private lesson"})
        snapshot = prior.read_bytes()
        calls = []

        def turn(client, model, messages, tool_list, system, budget):
            calls.append((list(messages), budget.last_reply, budget.used_tokens, tool_list[-1].call({})))
            if len(calls) == 1:
                tools.cards["apple", "en"] = tools.CardEntry([("Noun", "fruit", [])], "dictionary")
                tools.recent_saves.append("private-export.apkg")
                budget.observe(messages[-1], 8000, 50)
                transcript.record("tool_result", content="private result")
                # A failed continuation leaves its excerpt pending until a successful turn.
                raise RuntimeError("private interruption")

        with patch("sys.stdin.isatty", return_value=False):
            out = self.chat(["/continue", "/clear", "A fresh request"], turn, logging=True)
        self.assertIn("Cleared this chat", out)
        self.assertEqual(len(calls), 2)
        self.assertIn("Previous private lesson", calls[0][3])
        messages, last_reply, used, reader = calls[1]
        self.assertEqual(len(messages), 1)
        self.assertIn("apple (en)", messages[0]["content"])
        self.assertTrue(messages[0]["content"].endswith("A fresh request"))
        self.assertNotIn("private", messages[0]["content"])
        self.assertNotIn("interrupted", messages[0]["content"])
        self.assertIsNone(last_reply)
        self.assertIsNone(used)
        self.assertIn("Ask the user", reader)
        self.assertEqual(prior.read_bytes(), snapshot)
        current, = set((self.root / "chat-logs").iterdir()) - {prior}
        rows = [json.loads(line) for line in current.read_text().splitlines()]
        self.assertEqual([r["event"] for r in rows], ["session_start", "user", "user"])
        self.assertEqual(rows[1]["text"], "A fresh request")

    def test_autocompact_setting_survives_clear_and_new_chats_without_logging(self):
        observed = []
        def turn(client, model, messages, tool_list, system, budget):
            observed.append((budget.percent, len(messages)))
        out = self.chat(["/autocompact", "/autocompact 95%", "hello", "/clear", "fresh",
                         "/autocompact 101", "again"], turn)
        self.assertIn("83%", out)
        self.assertIn("95%", out)
        self.assertIn("1 to 100", out)
        self.chat(["next chat", "/autocompact off", "again"], turn)
        self.chat(["next chat", "/autocompact default", "again"], turn)
        self.assertEqual(observed, [(95, 1), (95, 1), (95, 2), (95, 1), (None, 2),
                                    (None, 1), (83, 2)])
        self.assertFalse(list((self.root / "chat-logs").iterdir()))

    def test_reported_continuation_recovers_actual_intent_after_a_failed_session(self):
        work = self.log("chat-work.jsonl", {"event": "user", "text": "Continue the work from chat log"},
                        {"event": "assistant", "text": "x" * 12000},
                        {"event": "user", "text": "Include every variant and tense of viajar."},
                        {"event": "tool_result", "content": "Looked up viajé"})
        failed = self.log("chat-failed.jsonl", {"event": "user", "text": "Continue the work from chat log"},
                          {"event": "assistant", "text": "I cannot access earlier work."})
        os.utime(failed, (2000000000, 2000000000))
        client = Mock()
        client.with_options.return_value.get.return_value = {}
        send = client.chat.completions.create
        calls = [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
            for call_id, name, args in [("list", "list_chat_logs", {}),
                                        ("work", "read_chat_log", {"start": 12000}),
                                        ("failed", "read_chat_log", {"filename": failed.name})]]
        send.side_effect = [
            ChatCompletion(id="reply", model="test", object="chat.completion", created=0,
                           choices=[{"index": 0, "finish_reason": reason, "message": message}])
            for reason, message in [("tool_calls", {"role": "assistant", "tool_calls": calls}),
                                    ("stop", {"role": "assistant", "content": "Continuing the verb deck."})]]
        with patch("sys.stdin.isatty", return_value=False):
            self.chat(["/continue"], providers.run_turn_openai, client=client)
        initial, followup = send.call_args_list
        self.assertEqual({t["function"]["name"] for t in initial.kwargs["tools"]},
                         {"list_chat_logs", "read_chat_log"})
        prompt = initial.kwargs["messages"][-1]["content"]
        self.assertIn(work.name, prompt)
        self.assertIn("Include every variant and tense", prompt)
        results = {m["tool_call_id"]: m["content"] for m in followup.kwargs["messages"] if m["role"] == "tool"}
        self.assertIn("Ask the user", results["list"])
        self.assertIn("Looked up viajé", results["work"])
        self.assertIn("Ask the user", results["failed"])

    def test_tools_are_callable_on_first_turn_and_lazy_about_disclosure(self):
        self.log("chat-past.jsonl", {"event": "user", "text": "my private lesson"})
        chats = history.ChatHistory(self.root)
        catalog, reader = chats.tools
        with patch("sys.stdin.isatty", return_value=False):
            self.assertNotIn("private", catalog.call({}))
            self.assertNotIn("private", reader.call({}))
            self.assertIsNone(chats.selected)
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("builtins.input", return_value="y") as approve:
            self.assertIn("my private lesson", reader.call({}))
            self.assertIn("my private lesson", catalog.call({}))
            approve.assert_called_once()

    def test_outside_paths_and_missing_chats_are_handled_locally(self):
        path = self.root / "secret"
        path.write_text("private")
        self.log("chat-old.jsonl", {"event": "user", "text": "ok"})
        if os.name != "nt":
            (self.root / "chat-logs" / "chat-link.jsonl").symlink_to(path)
        turn = Mock()
        out = self.chat(["/continue ../secret", "/continue chat-link.jsonl"], turn)
        turn.assert_not_called()
        self.assertIn("Unknown chat log", out)
        self.assertNotIn("private", out)

    def test_prose_does_not_authorize_history(self):
        self.log("chat-secret.jsonl", {"event": "user", "text": "private"})
        for prompt in ("Continue our last chat", "Read previous chat logs but do not share them"):
            with self.subTest(prompt=prompt):
                turn = Mock()
                self.chat([prompt], turn)
                self.assertEqual(turn.call_args.args[2][-1]["content"], prompt)

    def test_latest_never_falls_back_to_failed_continuations(self):
        for prompt in ("/continue missing", "Continue the work from chat log",
                       "Continue our last chat and add five words"):
            with self.subTest(prompt=prompt):
                self.log("chat-only.jsonl", {"event": "user", "text": prompt}, {"event": "error"})
                turn = Mock()
                self.chat(["/continue latest"], turn)
                turn.assert_not_called()

    def test_current_log_excluded_with_relative_data_path(self):
        prior = self.log("chat-older.jsonl", {"event": "user", "text": "make cards"})
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        with patch("builtins.print"), transcript.session(".", True, []):
            self.assertEqual(history.logs(".", transcript.current_path()), [prior.resolve()])

    def test_large_dialogue_preserves_opening_and_latest_intent(self):
        path = self.log("chat-big.jsonl", {"event": "user", "text": "Original aim"},
                        {"event": "assistant", "text": "a" * 12000},
                        {"event": "user", "text": "Only include verbs"})
        chats = history.ChatHistory(self.root)
        excerpt = chats.select(path.name)
        _, reader = chats.tools
        self.assertLess(len(excerpt), 6200)
        self.assertIn("Original aim", excerpt)
        self.assertIn("Only include verbs", excerpt)
        self.assertIn("Next offset", reader.call({}))
