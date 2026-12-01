import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openai

from wikt2anki.chat import app, history, tools, transcript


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

    def chat(self, prompts, turn, logging=False):
        with patch.object(app, "DATA_DIR", self.root), patch.object(tools, "cards", {}), \
                patch.object(tools, "draft", None), patch.object(tools, "unsaved", False), \
                patch("builtins.input", side_effect=[*prompts, "quit"]), patch("builtins.print") as out, \
                transcript.session(self.root, logging, []):
            app.chat(openai, None, turn, "openai", "test", [], "test prompt")
        return "\n".join(str(c.args[0]) for c in out.call_args_list if c.args)

    def test_history_is_local_and_selected_snapshot_is_paged(self):
        selected = self.log("chat-first.jsonl", {"event": "user", "text": "Spanish sailing terms"},
                            {"event": "tool_result", "content": "x" * 7500 + "tail result"},
                            {"event": "assistant", "text": "Next up: navigation."})
        self.log("chat-other.jsonl", {"event": "user", "text": "unrelated private topic"})
        with selected.open("ab") as f:
            f.write(b'{"event": "us')
        seen = []
        def turn(client, model, messages, tool_list, system):
            text = messages[-1]["content"]
            seen.append(text)
            if len(seen) == 1:
                self.assertEqual(tool_list, [])
                self.assertEqual(text, "hello")
            else:
                reader, = tool_list
                self.assertIn("Spanish sailing terms", text)
                self.assertIn("Next up: navigation.", text)
                self.assertNotIn("unrelated private topic", text)
                self.assertIn("Current deck: 0 word(s)", text)
                first = reader.call({})
                self.assertIn("Next offset: 6000", first)
                last = reader.call({"start": 6000})
                self.assertIn("tail result", last)
                self.assertIn("End of log", last)
            messages.append({"role": "assistant", "content": "ok"})
        out = self.chat(["/history", "hello", "/continue chat-first.jsonl"], turn, logging=True)
        self.assertIn("chat-other.jsonl  unrelated private topic", out)
        self.assertEqual(out.count("  (no conversation)"), 0)
        self.assertEqual(len(seen), 2)

    def test_latest_skips_empty_sessions_and_retry_keeps_intent(self):
        self.log("chat-deck.jsonl", {"event": "user", "text": "Use 40 travel words"})
        empty = self.log("chat-empty.jsonl", {"event": "user", "text": "/history"},
                         {"event": "user", "text": "quit"})
        os.utime(empty, (2000000000, 2000000000))
        seen = []
        def turn(client, model, messages, tool_list, system):
            seen.append(messages[-1]["content"])
            if len(seen) == 1:
                raise RuntimeError("lost connection")
            messages.append({"role": "assistant", "content": "ok"})
        self.chat(["Continue our last chat and add five words", "retry", "thanks"], turn)
        self.assertIn("Use 40 travel words", seen[0])
        self.assertTrue(seen[0].endswith("add five words"))
        self.assertIn("Use 40 travel words", seen[1])
        self.assertEqual(seen[2], "thanks")

    def test_outside_paths_and_missing_chats_are_handled_locally(self):
        path = self.root / "secret"
        path.write_text("private")
        self.log("chat-old.jsonl", {"event": "user", "text": "ok"})
        if os.name != "nt":
            (self.root / "chat-logs" / "chat-link.jsonl").symlink_to(path)
        out = self.chat(["/continue ../secret", "/continue chat-link.jsonl"], self.fail)
        self.assertIn("Unknown chat log", out)
        self.assertNotIn("private", out)

    def test_current_log_excluded_with_relative_data_path(self):
        prior = self.log("chat-older.jsonl", {"event": "user", "text": "make cards"})
        relative = os.path.relpath(self.root)
        with patch("builtins.print"), transcript.session(relative, True, []):
            self.assertEqual(history.logs(relative, transcript.current_path()), [prior])

    def test_large_dialogue_preserves_opening_and_latest_intent(self):
        path = self.log("chat-big.jsonl", {"event": "user", "text": "Original aim"},
                        {"event": "assistant", "text": "a" * 12000},
                        {"event": "user", "text": "Only include verbs"})
        excerpt, reader = history.load(path)
        self.assertLess(len(excerpt), 6200)
        self.assertIn("Original aim", excerpt)
        self.assertIn("Only include verbs", excerpt)
        self.assertIn("Next offset", reader.call({}))
