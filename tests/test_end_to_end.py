"""End to end: run the real chat in a separate process against a fake AI server.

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

from wikt2anki.dictionary import offline

ROOT = str(Path(__file__).resolve().parents[1])
CHAT = ["-m", "wikt2anki", "chat"]


class FakeModelServer(BaseHTTPRequestHandler):
    requests = []  # chat completion bodies received

    def reply(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    models = ("fake-model", "other-model")

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            self.reply({"object": "list", "data": [
                {"id": name, "object": "model", "created": 0, "owned_by": "test"}
                for name in self.models]})
        else:
            self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        last = body["messages"][-1]
        tool_names = {t["function"]["name"] for t in body.get("tools", [])}
        if last["role"] == "tool" and last["content"].startswith("Result"):
            first_line = last["content"].splitlines()[0]
            message = {"role": "assistant", "content": f"The web says: {first_line}"}
            finish = "stop"
        elif last["role"] == "tool" and last["content"].startswith("Added 2 custom"):
            message = {"role": "assistant", "content": "Added two custom cards."}
            finish = "stop"
        elif last["role"] == "tool":
            message = {"role": "assistant", "content": "Added chat to your deck."}
            finish = "stop"
        elif "write custom cards" in last["content"] and "create_cards" in tool_names:
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_custom", "type": "function", "function": {
                    "name": "create_cards", "arguments": json.dumps({"entries": [
                        {"front": "What does x < 2 mean?", "back": "x is less than two.\nExample: x = 1."},
                        {"front": "What does x > 2 mean?", "back": "x is greater than two."},
                    ]})}}]}
            finish = "tool_calls"
        elif "search the web" in last["content"]:
            if "web_search" not in tool_names:
                message = {"role": "assistant", "content": "I have no web search tool."}
                finish = "stop"
            else:
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_w", "type": "function", "function": {
                        "name": "web_search", "arguments": json.dumps({"query": "chat"})}}]}
                finish = "tool_calls"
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


# Runs the chat with the known local servers replaced by fake ones (so the real Ollama or
# LM Studio on a developer's computer don't matter) and Exa's search replaced by a canned
# reply. FAKE_SERVERS is a JSON list of [name, url, installed].
LAUNCHER = """
import json, os, sys
from wikt2anki.chat import app, local
from wikt2anki.web import exa
# An installed server is one whose "install folder" exists: use Python's own path.
local.SERVERS[:] = [local.Server(name, url, "start " + name, (),
                                 (sys.executable,) if installed else ())
                    for name, url, installed in json.loads(os.environ["FAKE_SERVERS"])]
reply = {"result": {"content": [{"type": "text", "text":
         "Title: Result about chat\\nURL: https://example.com/chat\\nText:\\nchat means cat"}]}}
exa.fetch = lambda *args, **kwargs: "data: " + json.dumps(reply)
sys.argv = ["run.py chat", *sys.argv[1:]]
app.main()
"""


def model_server(*models):
    """Start a fake model server with these models. Returns (server, base URL)."""
    handler = type("Handler", (FakeModelServer,), {"models": models})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


def unused_port_url():
    """The address of a port nothing listens on: a server that isn't running."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}/v1"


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
                        COLUMNS="100", LINES="40", PYTHONPATH=ROOT, WIKT2ANKI_DATA=str(self.root))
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
            [sys.executable, *CHAT, "--no-menu", "--base-url", self.base_url, "--model",
             "fake-model", "--offline"],
            input="add the French word chat\n/save deck.apkg\n/log\nquit\n", text=True,
            encoding="utf-8", capture_output=True, cwd=self.root, env=self.env, timeout=120)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Using local (fake-model)", output)
        self.check_conversation_and_deck(output)
        self.assertEqual(FakeModelServer.requests[0]["model"], "fake-model")

        log, = (self.root / "chat-logs").glob("*.jsonl")
        self.assertIn(str(log), output)
        rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[0]["model"], "fake-model")
        replies = [r for r in rows if r["event"] == "model_reply"]
        self.assertEqual([r["stop_reason"] for r in replies], ["tool_calls", "stop"])
        self.assertEqual(replies[-1]["input_tokens"], 1)
        self.assertEqual([r["text"] for r in rows if r["event"] == "user"],
                         ["add the French word chat", "/save deck.apkg", "/log", "quit"])
        self.assertIn("lookup_words", [r["name"] for r in rows if r["event"] == "tool_call"])
        self.assertIn("cat", next(r["content"] for r in rows if r["event"] == "tool_result"))
        self.assertEqual(next(r["text"] for r in rows if r["event"] == "assistant"),
                         "Added chat to your deck.")
        self.assertTrue(any("saved 1 card" in r["text"] for r in rows if r["event"] == "command_output"))
        self.assertEqual(rows[-1]["deck_words"], 1)

    def test_logging_disabled(self):
        result = subprocess.run([sys.executable, *CHAT, "--base-url", self.base_url, "--model",
                                 "fake-model", "--no-log"], input="/log\nquit\n", text=True,
                                capture_output=True, cwd=self.root, env=self.env, timeout=60, check=True)
        self.assertIn("Chat logging is off", result.stdout)
        self.assertFalse((self.root / "chat-logs").exists())

    def test_model_creates_custom_cards_that_resume_and_export(self):
        command = [sys.executable, *CHAT, "--no-menu", "--base-url", self.base_url, "--model",
                   "fake-model", "--no-web"]
        def chat(inputs, *args):
            return subprocess.run([*command, *args], input=inputs, text=True, encoding="utf-8",
                                  capture_output=True, cwd=self.root, env=self.env, timeout=60, check=True)

        result = chat("write custom cards about inequalities\nquit\n")
        self.assertIn("Added two custom cards.", result.stdout)
        result = chat("/preview\n/save deck.apkg\n/save deck.tsv\nquit\n", "--resume")
        self.assertIn("x is greater than two.", result.stdout)
        self.assertIn("Source: Custom card", result.stdout)
        self.assertIn("x is less than two.<br>Example: x = 1.",
                      (self.root / "deck.tsv").read_text(encoding="utf-8"))
        with zipfile.ZipFile(self.root / "deck.apkg") as package:
            package.extract("collection.anki2", self.root)
        with closing(sqlite3.connect(self.root / "collection.anki2")) as db:
            fields = {row[0] for row in db.execute("SELECT flds FROM notes")}
        self.assertEqual(len(fields), 2)
        self.assertIn("What does x &lt; 2 mean?\x1f<div>x is less than two.<br>Example: x = 1.</div>"
                      "\x1fCustom card", fields)

    def test_resume_in_another_process_without_a_prompt(self):
        command = [sys.executable, *CHAT, "--no-menu", "--base-url", self.base_url,
                   "--model", "fake-model", "--offline"]
        def chat(args, words):
            return subprocess.run([*command, *args], input=words, text=True, encoding="utf-8",
                                  capture_output=True, cwd=self.root, env=self.env, timeout=60, check=True)
        first = chat([], "/add fr: chat\nquit\n")
        self.assertIn("--resume ", first.stdout)
        second = chat(["--resume"], "/preview fr: chat\n/save resumed.tsv\nquit\n")
        self.assertIn("Resumed 1 word(s).", second.stdout)
        self.assertNotIn("Resume last deck?", second.stdout)
        self.assertIn("1. (Noun) cat", second.stdout)
        self.assertIn("<li>cat</li>", (self.root / "resumed.tsv").read_text(encoding="utf-8"))

    def terminal(self, argv, env=None):
        """Start the chat in a pseudo-terminal, so its arrow-key menus are used. Returns
        (expect, press, process, screen): expect(text) waits for text and returns what was
        shown since the previous match, press(keys) types, screen() is everything shown."""
        import fcntl
        import pty
        import struct
        import termios

        main_fd, child_fd = pty.openpty()
        fcntl.ioctl(child_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        process = subprocess.Popen(
            [sys.executable, *argv], stdin=child_fd, stdout=child_fd, stderr=child_fd,
            cwd=self.root, env=env or self.env, start_new_session=True)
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

        return expect, press, process, lambda: screen

    @unittest.skipIf(os.name == "nt", "needs a POSIX pseudo-terminal")
    def test_arrow_key_menus(self):
        expect, press, process, screen = self.terminal([*CHAT, "--base-url", self.base_url])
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
        self.check_conversation_and_deck(screen())


class LocalServersAndWebTests(unittest.TestCase):
    """The chat with several fake local servers, one installed but not running, and a fake
    web search. Nothing here depends on the servers installed on the computer running it."""

    def setUp(self):
        FakeModelServer.requests.clear()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.urls = {}
        for name, models in (("Alpha", ("fake-model", "other-model")), ("Beta", ("beta-model",))):
            server, self.urls[name] = model_server(*models)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.urls["Gamma"] = unused_port_url()
        self.env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
                        TERM="xterm-256color", COLUMNS="100", LINES="40", PYTHONPATH=ROOT,
                        WIKT2ANKI_DATA=str(self.root))
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
            self.env.pop(name, None)
        self.servers([("Alpha", True), ("Beta", True), ("Gamma", True)])

    def servers(self, which):
        """Set which fake servers the chat knows: [(name, installed)]."""
        self.env["FAKE_SERVERS"] = json.dumps([[name, self.urls[name], installed]
                                               for name, installed in which])

    def chat(self, *argv, text="quit\n"):
        result = subprocess.run([sys.executable, "-c", LAUNCHER, "--no-menu", *argv],
                                input=text, encoding="utf-8", capture_output=True,
                                cwd=self.root, env=self.env, timeout=120)
        return result.returncode, result.stdout + result.stderr

    def test_finds_the_first_running_server_or_the_one_with_the_model(self):
        code, output = self.chat("--provider", "local")
        self.assertEqual(code, 0, output)
        self.assertIn("Using Alpha (fake-model)", output)
        code, output = self.chat("--provider", "local", "--model", "beta-model")
        self.assertIn("Using Beta (beta-model)", output)

    def test_no_running_server_says_how_to_start_the_installed_ones(self):
        self.servers([("Gamma", True)])
        code, output = self.chat("--provider", "local")
        self.assertEqual(code, 1)
        self.assertIn("No local model server is running. Start one:", output)
        self.assertIn(f"Gamma ({self.urls['Gamma'].split('/')[2]}): start Gamma", output)
        self.servers([("Gamma", False)])
        code, output = self.chat("--provider", "local")
        self.assertIn("No local model server found", output)

    def test_web_search_goes_through_the_tool(self):
        code, output = self.chat("--provider", "local",
                                 text="search the web for chat\n/list\nquit\n")
        self.assertEqual(code, 0, output)
        self.assertIn("searching the web: chat", output)
        self.assertIn("ai> The web says: Result about chat", output)
        tool_result = FakeModelServer.requests[-1]["messages"][-1]["content"]
        self.assertEqual(tool_result, "Result about chat\nhttps://example.com/chat\nchat means cat")

    def test_no_web_hides_the_web_tools(self):
        code, output = self.chat("--provider", "local", "--no-web",
                                 text="search the web for chat\nquit\n")
        self.assertIn("ai> I have no web search tool.", output)
        sent = FakeModelServer.requests[-1]
        names = {tool["function"]["name"] for tool in sent["tools"]}
        self.assertTrue({"lookup_words", "create_cards", "read_chat_log"} <= names)
        for name in ("web_search", "read_web_page"):
            self.assertNotIn(name, names)
            self.assertNotIn(name, sent["messages"][0]["content"])

    @unittest.skipIf(os.name == "nt", "needs a POSIX pseudo-terminal")
    def test_model_menu_has_a_section_per_server(self):
        terminal = EndToEndTests.terminal.__get__(self)
        expect, press, process, screen = terminal(["-c", LAUNCHER, "--provider", "local"])
        down, left, enter = "\x1b[B", "\x1b[D", "\r"
        # No offline dictionary in this test, so Offline is greyed out.
        self.assertIn("- Offline", expect("no languages downloaded yet"))
        press(enter)  # Online
        menu = expect("(start Gamma)")
        alpha, beta = self.urls["Alpha"].split("/")[2], self.urls["Beta"].split("/")[2]
        for line in (f"── Alpha  {alpha}", "» fake-model", "other-model", f"── Beta  {beta}",
                     "beta-model", "- server not running (start Gamma)"):
            self.assertIn(line, menu)
        press(left)  # back to the mode menu, then forward again
        expect("no languages downloaded yet")
        press(enter)
        expect("(start Gamma)")
        # Down twice goes past the Beta heading to its model (headings and Gamma's
        # greyed-out line are skipped: one more would wrap around to the top).
        press(down + down + enter)
        welcome = expect("quit to exit")
        self.assertIn("Beta · beta-model · online", welcome)
        expect("you>")
        press("quit" + enter)
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertEqual(screen().count("you>"), 1)


if __name__ == "__main__":
    unittest.main()
