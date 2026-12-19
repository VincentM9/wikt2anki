"""Find local model servers (Ollama, LM Studio, llama.cpp, ...) and the models they have.

All of them offer the OpenAI Chat Completions API on a fixed default port, so the chat
uses them the same way. A server can be installed but not running (LM Studio's server
is off until you start it, for example); those are reported with how to start them.
"""

import glob
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

HOME = os.path.expanduser("~")
APPDATA = os.environ.get("APPDATA", os.path.join(HOME, "AppData", "Roaming"))
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.join(HOME, "AppData", "Local"))


@dataclass(frozen=True)
class Server:
    name: str
    url: str  # the OpenAI-compatible API's default address
    start: str  # how to start the server, for "not running" messages
    commands: tuple = ()  # programs that mean it's installed
    paths: tuple = field(default=(), compare=False)  # files or folders (glob patterns) that do

    def installed(self):
        return (any(shutil.which(c) for c in self.commands)
                or any(glob.glob(os.path.expanduser(p)) for p in self.paths))


OLLAMA = Server("Ollama", "http://localhost:11434/v1", "run: ollama serve", ("ollama",),
                ("/Applications/Ollama.app", os.path.join(LOCALAPPDATA, "Programs", "Ollama")))
SERVERS = [
    OLLAMA,
    Server("LM Studio", "http://localhost:1234/v1",
           "open LM Studio and start its server in the Developer tab", ("lms",),
           ("~/.lmstudio", "~/.var/app/ai.lmstudio.lm-studio", "/Applications/LM Studio.app",
            os.path.join(LOCALAPPDATA, "Programs", "LM Studio"))),
    Server("llama.cpp", "http://localhost:8080/v1", "run: llama-server -m MODEL.gguf",
           ("llama-server",)),
    Server("Jan", "http://localhost:1337/v1",
           "open Jan and start its Local API Server in Settings", ("jan",),
           ("~/.var/app/ai.jan.Jan", "/Applications/Jan.app",
            os.path.join(LOCALAPPDATA, "Programs", "jan"))),
    Server("vLLM", "http://localhost:8000/v1", "run: vllm serve MODEL", ("vllm",)),
    Server("KoboldCpp", "http://localhost:5001/v1", "start KoboldCpp and load a model",
           ("koboldcpp",)),
    Server("GPT4All", "http://localhost:4891/v1",
           "turn on Enable Local API Server in GPT4All's settings", (),
           ("~/.local/share/nomic.ai/GPT4All", "~/Library/Application Support/nomic.ai/GPT4All",
            os.path.join(LOCALAPPDATA, "nomic.ai", "GPT4All"))),
    Server("text-generation-webui", "http://localhost:5000/v1",
           "start it with the --api option"),
]


@dataclass
class Found:
    """A server that's running (`models` is a list) or installed but not running (None)."""
    server: Server
    models: list = None  # [(model ID, loaded?)], loaded models first

    @property
    def running(self):
        return self.models is not None


def _same(a, b):
    return a.rstrip("/") == b.rstrip("/")


def server_for(url):
    """The known server at `url`, or a "Custom" one for any other address."""
    for server in SERVERS:
        if _same(server.url, url):
            return server
    return Server("Custom", url.rstrip("/"), "check that the server is running")


def host(url):
    return urlsplit(url).netloc


def list_models(url, timeout=3):
    """Chat models a server has, loaded ones first: [(model ID, loaded?)].

    Raises requests.RequestException or ValueError if there's no model server at `url`.
    LM Studio's own API also says which models are loaded and which are embedding
    models (those can't chat); other servers only give the standard OpenAI list.
    """
    reply = requests.get(url.rstrip("/") + "/models", timeout=timeout)
    reply.raise_for_status()
    models = [(m["id"], False) for m in reply.json()["data"]]
    root = url.rstrip("/").removesuffix("/v1")
    try:  # LM Studio
        native = requests.get(root + "/api/v0/models", timeout=timeout).json()["data"]
        if native and all("type" in m for m in native):
            models = [(m["id"], m.get("state") == "loaded") for m in native
                      if m["type"] in ("llm", "vlm")]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    try:  # Ollama lists the models in memory at /api/ps
        running = requests.get(root + "/api/ps", timeout=timeout).json()["models"]
        loaded = {m["name"] for m in running} | {m["model"] for m in running}
        models = [(m, was or m in loaded) for m, was in models]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    models = [(name, loaded) for name, loaded in models
              if isinstance(name, str) and name.strip() and "embed" not in name.lower()]
    models.sort(key=lambda m: not m[1])  # stable, so the server's order is kept otherwise
    return models


def _probe(server):
    try:
        return Found(server, list_models(server.url))
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return Found(server) if server.installed() else None


def discover(urls=()):
    """Every known server that's running or installed, plus the servers at `urls`
    (from --base-url). Checked in parallel, so this takes at most a few seconds."""
    servers = [server_for(url) for url in urls]
    servers += [s for s in SERVERS if not any(_same(s.url, x.url) for x in servers)]
    with ThreadPoolExecutor(len(servers)) as pool:
        found = list(pool.map(_probe, servers))
    result = []
    for i, (server, f) in enumerate(zip(servers, found)):
        if i < len(urls):
            result.append(f or Found(server))  # always listed, so a problem with it shows
        elif f:
            result.append(f)
    return result


def not_running(found):
    """A message for when no local server can be used, with how to start the installed ones."""
    lines = [f"  {f.server.name} ({host(f.server.url)}): {f.server.start}"
             for f in found if not f.running]
    if any(f.running for f in found):  # running, but with no models
        names = ", ".join(f.server.name for f in found if f.running)
        return f"{names} has no models. Download one first (e.g. ollama pull gemma4:e4b)."
    if not lines:
        return ("No local model server found. Install one, e.g. Ollama (ollama.com) or "
                "LM Studio (lmstudio.ai), or use --base-url for another server.")
    return "No local model server is running. Start one:\n" + "\n".join(lines)


def pick(found, model=None):
    """(server URL, model ID) to use: the server that has `model`, or else the first
    running server's first (loaded) model. None if there's nothing to use."""
    running = [f for f in found if f.running and f.models]
    for f in running:
        ids = [m for m, _ in f.models]
        if model is None:
            return f.server.url, ids[0]
        if model in ids or f"{model}:latest" in ids:
            return f.server.url, model
    return None


def server_down(url):
    """Why the server at `url` can't be reached, with how to start it."""
    server = server_for(url)
    hint = "" if server.name == "Custom" else f" ({server.name}: {server.start}.)"
    return f"Couldn't reach the local model server at {url}. Is it running?{hint}"


def check_local_model(client, model):
    """Warn if the server doesn't list `model`. Some servers accept any name, so don't stop."""
    try:
        available = [m.id for m in client.models.list()]
    except Exception:
        return
    names = set(available) | {name.removesuffix(":latest") for name in available}
    if available and model not in names:
        print(f"Warning: the server doesn't list '{model}'. Available: {', '.join(available)}",
              file=sys.stderr)
        if _same(str(client.base_url), OLLAMA.url):
            print(f"(For Ollama, download it with: ollama pull {model})", file=sys.stderr)
