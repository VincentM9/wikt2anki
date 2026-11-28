"""End to end: run the real chat.py in a separate process against a fake AI server.

The fake server speaks the OpenAI chat API like Ollama or llama.cpp would: it lists two
models, and to any message it answers by calling lookup_words for the French word "chat",
then replies once it gets the tool result. So these tests cover the whole path: startup,
menus, the HTTP API client, tool calls, offline lookups, and saving a real .apkg.
"""

import gzip
import json
from contextlib import closing
import os
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import offline

CHAT = str(Path(__file__).resolve().parents[1] / "chat.py")


class FakeModelServer(BaseHTTPRequestHandler):
    requests = []  # chat completion bodies received

    def reply(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self.reply({"object": "list", "data": [
                {"id": name, "object": "model", "created": 0, "owned_by": "test"}
                for name in ("fake-model", "other-model")]})
        else:
            self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        if body["messages"][-1]["role"] == "tool":
            message = {"role": "assistant", "content": "Added chat to your deck."}
            finish = "stop"
        else:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function", "function": {
                    "name": "lookup_words",
                    "arguments": json.dumps({"words": ["chat"], "lang": "fr"})}}]}
            finish = "tool_calls"
        self.reply({"id": "chatcmpl-1", "object": "chat.completion", "created": 0,
                    "model": body["model"],
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    def log_message(self, *args):
        pass


class EndToEndTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeModelServer)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        FakeModelServer.requests.clear()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        dump = self.root / "dump.jsonl.gz"
        with gzip.open(dump, "wt", encoding="utf-8") as f:
            f.write(json.dumps({"word": "chat", "lang_code": "fr", "pos": "noun",
                                "senses": [{"glosses": ["cat"]}]}) + "\n")
        offline.build(str(dump), str(self.root / "wiktionary.db"), ["fr"],
                      progress=lambda *a: None)
        dump.unlink()
        self.env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", TERM="xterm-256color",
                        COLUMNS="100", LINES="40")
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
            self.env.pop(name, None)

    def check_conversation_and_deck(self, output):
        self.assertIn("chat: 1 definition(s)", output)
        self.assertIn("ai> Added chat to your deck.", output)
        self.assertIn("saved 1 card(s)", output)
        # The model got the tool result, in its short form.
        tool_results = [m["content"] for m in FakeModelServer.requests[-1]["messages"]
                        if m["role"] == "tool"]
        self.assertEqual(tool_results, ["chat: added. (Noun) cat\nDeck now has 1 word(s)."])
        with zipfile.ZipFile(self.root / "deck.apkg") as package:
            package.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(self.root / "collection.anki2")) as db:
            fields = db.execute("SELECT flds FROM notes").fetchone()[0]
        self.assertIn("chat", fields)
        self.assertIn("cat", fields)

    def test_plain_prompts(self):
        result = subprocess.run(
            [sys.executable, CHAT, "--no-menu", "--base-url", self.base_url, "--model",
             "fake-model", "--offline"],
            input="add the French word chat\n/save deck.apkg\nquit\n", text=True,
            encoding="utf-8", capture_output=True, cwd=self.root, env=self.env, timeout=120)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Using local (fake-model)", output)
        self.check_conversation_and_deck(output)
        self.assertEqual(FakeModelServer.requests[0]["model"], "fake-model")

    @unittest.skipIf(os.name == "nt", "needs a POSIX pseudo-terminal")
    def test_arrow_key_menus(self):
        import fcntl
        import pty
        import struct
        import termios

        main_fd, child_fd = pty.openpty()
        fcntl.ioctl(child_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        process = subprocess.Popen(
            [sys.executable, CHAT, "--base-url", self.base_url], stdin=child_fd,
            stdout=child_fd, stderr=child_fd, cwd=self.root, env=self.env,
            start_new_session=True)
        os.close(child_fd)
        self.addCleanup(os.close, main_fd)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        screen, position = "", 0

        def expect(text, timeout=60):
            """Read the terminal until `text` appears after the previous match, and return the
            screen from the previous match up to the end of this one. Searching from the last
            match (not from the end of what's been read) matters: one read can contain the
            text for several expects when the program is slow."""
            nonlocal screen, position
            deadline = time.monotonic() + timeout
            while True:
                found = screen.find(text, position)
                if found >= 0:
                    start, position = position, found + len(text)
                    return screen[start:position]
                if time.monotonic() > deadline:
                    break
                ready, _, _ = select.select([main_fd], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(main_fd, 65536).decode("utf-8", "replace")
                    except OSError:
                        break
                    screen += re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\x1b[=>]|\r",
                                     "", chunk)
            self.fail(f"Timed out waiting for {text!r}. Screen so far:\n{screen[-3000:]}")

        def press(keys):
            time.sleep(0.3)  # let the menu finish drawing before the next key
            os.write(main_fd, keys.encode())

        down, left, enter = "\x1b[B", "\x1b[D", "\r"
        mode = expect("(other languages online)")  # the end of the mode menu
        self.assertIn("Online   look words up", mode)
        self.assertIn("local database: French", mode)
        self.assertIn("(↑/↓ move · Enter choose)", mode)  # first menu: no ← hint
        press(down + enter)  # Offline
        models = expect("other-model")
        self.assertIn("← back", models)
        press(left)  # back to the mode menu, Offline still highlighted
        self.assertIn("» Offline", expect("(other languages online)"))
        press(enter)
        expect("other-model")
        press(enter)  # fake-model
        welcome = expect("quit to exit")
        self.assertIn("wikt2anki", welcome)
        self.assertIn("local · fake-model · offline", welcome)
        expect("you>")
        press("add the French word chat" + enter)
        expect("ai> Added chat to your deck.")
        press("/save deck.apkg" + enter)
        expect("saved 1 card(s)")
        press("quit" + enter)
        self.assertEqual(process.wait(timeout=30), 0)
        self.check_conversation_and_deck(screen)


if __name__ == "__main__":
    unittest.main()
