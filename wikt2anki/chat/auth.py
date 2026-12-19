"""API keys in a .env file, and logging in to OpenRouter through the browser.

The .env file sits in the project folder and holds lines like OPENROUTER_API_KEY=sk-or-...
Variables already set in the environment take priority over it. Keep it out of git.

The browser login uses OpenRouter's OAuth PKCE flow (openrouter.ai/docs, "OAuth PKCE"):
open openrouter.ai/auth, let the user approve, receive a one-time code on a local
callback (or have them paste it when there's no browser), and exchange it for an API key.
"""

import base64
import hashlib
import http.server
import os
import secrets
import sys
import tempfile
import threading
import time
import webbrowser
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from ..paths import ENV_FILE
OPENROUTER_AUTH_URL = "https://openrouter.ai/auth"
OPENROUTER_EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"
LOGIN_TIMEOUT = 300  # seconds to wait for the browser


def load_env(path=ENV_FILE):
    """Copy variables from a .env file into os.environ, without overriding ones already set.

    Returns the names that were loaded from the file.
    """
    loaded = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return loaded
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name and value and name not in os.environ:
            os.environ[name] = value
            loaded.append(name)
    return loaded


def save_env(name, value, path=ENV_FILE):
    """Set `name` in the .env file, keeping its other lines. Only the owner can read it."""
    if not name.isidentifier() or "\x00" in value or value.splitlines() != [value]:
        raise ValueError("Expected one environment variable and a single-line API key.")
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = ["# wikt2anki API keys. This file is in .gitignore: never commit it."]
    entry = f"{name}={value}"
    for i, line in enumerate(lines):
        if line.strip().removeprefix("export ").split("=", 1)[0].strip() == name:
            lines[i] = entry
            break
    else:
        lines.append(entry)
    # Stage beside the target with owner-only permissions, even on updates.
    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(path))) as folder:
        staged = os.path.join(folder, ".env")
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(staged, path)


def pkce_pair():
    """A random code verifier and its S256 code challenge (RFC 7636)."""
    verifier = secrets.token_urlsafe(64)
    return verifier, pkce_challenge(verifier)


def pkce_challenge(verifier):
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


PAGE = """<!doctype html><meta charset="utf-8"><title>wikt2anki</title>
<body style="font-family:sans-serif;text-align:center;margin-top:20vh">
<h2>{}</h2><p>You can close this tab and go back to the terminal.</p>"""


class _CallbackServer(http.server.HTTPServer):
    code = None


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlparse(self.path)
        code = parse_qs(url.query).get("code", [None])[0]
        if url.path != "/callback" or not code:
            self.send_error(404)
            return
        self.server.code = code
        body = PAGE.format("Logged in to OpenRouter").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the terminal quiet
        pass


def openrouter_login(open_browser=webbrowser.open, ask=input, post=requests.post,
                     timeout=LOGIN_TIMEOUT):
    """Log in to OpenRouter in the browser and return a new API key.

    Raises RuntimeError with a readable message if the login doesn't complete.
    """
    verifier, challenge = pkce_pair()
    params = {"code_challenge": challenge, "code_challenge_method": "S256",
              "key_label": "wikt2anki"}
    server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
    try:
        port = server.server_address[1]
        url = f"{OPENROUTER_AUTH_URL}?" + urlencode(
            {"callback_url": f"http://localhost:{port}/callback", **params})
        print("Opening OpenRouter in your browser. Log in and approve wikt2anki.")
        print(f"If the browser doesn't open, go to:\n  {url}")
        if open_browser(url):
            code = _wait_for_code(server, timeout)
        else:
            code = None
    finally:
        server.server_close()

    if code is None:
        # No browser here (e.g. over SSH): OpenRouter shows the code for the user to paste.
        url = f"{OPENROUTER_AUTH_URL}?" + urlencode(params)
        print(f"\nOpen this link on any device, approve, and paste the code it shows:\n  {url}")
        try:
            code = ask("Code: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            code = ""
        if not code:
            raise RuntimeError("Login cancelled")

    try:
        reply = post(OPENROUTER_EXCHANGE_URL, timeout=30, json={
            "code": code, "code_verifier": verifier, "code_challenge_method": "S256"})
    except requests.RequestException as e:
        raise RuntimeError(f"Couldn't reach OpenRouter: {e}") from None
    if reply.status_code != 200:
        try:
            detail = reply.json()["error"]["message"]
        except Exception:
            detail = reply.text[:200]
        raise RuntimeError(f"OpenRouter refused the login (HTTP {reply.status_code}): {detail}")
    try:
        return reply.json()["key"]
    except (ValueError, KeyError):
        raise RuntimeError("OpenRouter's reply didn't contain a key") from None


def _wait_for_code(server, timeout):
    """Serve the callback until the code arrives. Returns None on timeout or Ctrl+C."""
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                              daemon=True)
    thread.start()
    print(f"Waiting for the login (up to {timeout // 60} minutes, Ctrl+C to paste a code "
          "instead) ...", file=sys.stderr)
    deadline = time.monotonic() + timeout
    try:
        while server.code is None and time.monotonic() < deadline:
            time.sleep(0.2)
    except KeyboardInterrupt:
        print()
    finally:
        server.shutdown()
    return server.code
