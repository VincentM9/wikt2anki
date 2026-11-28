#!/usr/bin/env python3
"""Chat with an AI to build an Anki deck from Wiktionary definitions.

Ask for words in plain language ("20 French kitchen words", "the hard words in this
paragraph: ...") and the AI picks them, looks them up with make_deck.py, and saves the deck.
Works with Claude, OpenAI, Gemini or OpenRouter (which has free models): paste your API
key at startup and the script works out which provider it belongs to. It can also use a local model through any
OpenAI-compatible server (Ollama, llama.cpp, LM Studio, ...), with no API key.

Usage:
    python chat.py                       # arrow-key menus for mode and provider
    python chat.py --no-menu             # plain prompts (also used when input isn't a terminal)
    python chat.py --provider gemini
    python chat.py --provider openai --model gpt-5
    python chat.py --provider openrouter                  # free models, free API key
    python chat.py --provider local --model gemma4:e4b   # Ollama on this computer

Requires: pip install -r requirements.txt, and an API key (except with --provider local).
Setting ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY skips the
key prompt.
"""

import argparse
import getpass
import json
import os
import re
import sys
import time
from collections import deque
from itertools import islice
from urllib.parse import quote

import anthropic
import requests
from anthropic import beta_tool

import auth
import offline
from make_deck import fetch_definitions, format_back, write_apkg, write_tsv

# provider: (API key variable, default model)
PROVIDERS = {
    "claude": ("ANTHROPIC_API_KEY", "claude-opus-5-5"),
    "openai": ("OPENAI_API_KEY", "gpt-5"),
    "gemini": ("GEMINI_API_KEY", "gemini-3.5-flash"),
    # openrouter/free routes each request to one of OpenRouter's free models.
    "openrouter": ("OPENROUTER_API_KEY", "openrouter/free"),
    "local": (None, "gemma4:e4b"),  # no key: any OpenAI-compatible server, see --base-url
}
LOCAL_BASE_URL = "http://localhost:11434/v1"  # Ollama's default
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
SYSTEM = """You help the user build Anki flashcard decks of vocabulary.

You can look up words on English Wiktionary, keep a list of the words that were found, \
and save that list as an Anki deck. Definitions are always in English. The `lang` \
argument picks which language's entry is used (en, fr, de, es, ja, ...), so a French \
learner's words need lang="fr".

When the user describes what they want (a theme, a level, a text to mine), choose \
suitable words yourself and look them up. Use dictionary forms (infinitives, singular \
nouns), since Wiktionary entries for inflected forms only say "plural of ...". If a word \
is not found or its definitions don't match what the user meant, try a better word or \
say so. Keep replies short: this is a terminal chat. Save the deck only when the user \
asks you to.

Tool results are the source of truth. If a lookup fails or a note explains something, \
tell the user the reason the tool gave; don't guess at other causes. Look words up in \
batches of at most 50 per call. If the user wants hundreds of words, suggest they put \
them in a text file, one per line, and add it with "/add filename.txt", which doesn't \
use the AI. The user can also run /add, /remove, /list and /save themselves; a \
[Deck status] note at the start of their message tells you about changes they made."""

# Cards collected so far: (word, language) -> (back_html, source_url).
cards = {}
legacy_guid_lang = "en"
unsaved = False  # cards changed since the last save
recent_saves = deque(maxlen=3)  # completed exports not yet acknowledged by a successful turn
last_lang = "en"  # language of the most recent lookup, the default for /add
session = requests.Session()
offline_db = None  # set by --offline: look words up locally instead


@beta_tool
def lookup_words(words: list[str], lang: str = "en", max_defs: int = 3) -> str:
    """Look up words on English Wiktionary and add every word that is found to the deck.

    Returns each word's first definition, or why it was not added. Send at most 50 words
    per call.

    Args:
        words: Words or phrases to look up, in their dictionary form.
        lang: Language code of the entries to use, e.g. en, fr, de, es, ja.
        max_defs: Maximum number of definitions to keep per word (1-10).
    """
    global unsaved, last_lang
    max_defs = max(1, min(max_defs, 10))
    last_lang = lang
    lines = []
    use_offline = bool(offline_db) and lang in offline.languages(offline_db)
    if offline_db and not use_offline:
        have = ", ".join(offline.languages(offline_db)) or "none"
        lines.append(f"Note: '{lang}' isn't in the offline database (it has: {have}), so "
                     "these words were looked up on online Wiktionary instead.")
        print(f"  ({offline.language_name(lang)} isn't in {offline_db}, looking it up online)")
    words = [w.strip() for w in words if w.strip()]
    for i, word in enumerate(words, 1):
        counter = f"[{i}/{len(words)}] " if len(words) > 1 else ""
        try:
            if use_offline:
                defs = offline.fetch_definitions(word, lang, max_defs, db_path=offline_db)
            else:
                defs = fetch_definitions(word, lang, max_defs=max_defs, session=session)
        except requests.RequestException as e:
            lines.append(f"{word}: error ({e})")
            print(f"  {counter}{word}: error", file=sys.stderr)
            continue
        if defs:
            source = f"https://en.wiktionary.org/wiki/{quote(word.replace(' ', '_'))}"
            cards[word, lang] = (format_back(defs), source)
            unsaved = True
            lines.append(f"{word}: added. {brief(defs)}")
            print(f"  {counter}{word}: {len(defs)} definition(s)")
        else:
            lines.append(f"{word}: no '{lang}' entry found, not added")
            print(f"  {counter}{word}: not found", file=sys.stderr)
        if not use_offline:
            time.sleep(0.5)  # be polite to Wiktionary
    lines.append(f"Deck now has {len(cards)} word(s).")
    return "\n".join(lines)


def brief(defs, limit=90):
    """The first definition, shortened, plus how many more there are. Keeps tool results small."""
    pos, gloss, _ = defs[0]
    text = f"({pos}) {gloss}"
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    if len(defs) > 1:
        text += f" (+{len(defs) - 1} more)"
    return text


@beta_tool
def remove_words(words: list[str], lang: str = "") -> str:
    """Remove words from the deck.

    Args:
        words: The words to remove, spelled as they were added.
        lang: Language code, required if a word is present in more than one language.
    """
    global unsaved
    removed, missing, ambiguous = [], [], []
    for word in dict.fromkeys(words):
        matches = [key for key in cards if key[0] == word and (not lang or key[1] == lang)]
        if len(matches) == 1:
            del cards[matches[0]]
            removed.append(word)
        elif matches:
            ambiguous.append(word)
        else:
            missing.append(word)
    unsaved = unsaved or bool(removed)
    result = f"Removed: {', '.join(removed) or 'nothing'}. Deck now has {len(cards)} word(s)."
    if missing:
        result += f" Not in the deck: {', '.join(missing)}."
    if ambiguous:
        result += f" Specify a language for: {', '.join(ambiguous)}."
    return result


@beta_tool
def list_words() -> str:
    """List the words currently in the deck, with their language codes."""
    if not cards:
        return "The deck is empty."
    return f"{len(cards)} word(s): " + ", ".join(f"{w} ({lang})" for w, lang in cards)


@beta_tool
def save_deck(deck_name: str = "Wiktionary Vocabulary", filename: str = "wiktionary.apkg",
              reverse: bool = False) -> str:
    """Save the deck to a file in the current folder.

    Args:
        deck_name: Name of the deck inside Anki.
        filename: File name ending in .apkg (Anki package) or .tsv (plain-text import file).
        reverse: Also make definition -> word cards. Only applies to .apkg files.
    """
    global unsaved
    if not cards:
        return "Not saved: the deck is empty."
    filename = os.path.basename(filename)  # never write outside the current folder
    rows = [(word, back, source, lang) for (word, lang), (back, source) in cards.items()]
    if filename.endswith(".tsv"):
        write_tsv(rows, filename)
    elif filename.endswith(".apkg"):
        write_apkg(rows, deck_name, filename, reverse, legacy_guid_lang)
    else:
        return "Not saved: the file name must end in .apkg or .tsv."
    unsaved = False
    path = os.path.abspath(filename)
    recent_saves.append(path)
    print(f"  saved {len(rows)} card(s) to {path}")
    if filename.endswith(".tsv"):
        return f"Saved {len(rows)} card(s) to {path}."
    return f"Saved {len(rows)} card(s) to {path} (deck '{deck_name}')."


def recovery_note():
    sample = ", ".join(f"{word[:60]} ({lang[:12]})" for word, lang in islice(cards, 3))
    if len(cards) > 3:
        sample += ", …"
    summary = f"Current deck: {len(cards)} word(s)"
    if sample:
        summary += f", including {sample}"
    if recent_saves:
        summary += ". Recent completed saves: " + "; ".join(recent_saves)
    return f"[Deck status: {summary}.]"


TOOLS = [lookup_words, remove_words, list_words, save_deck]

HELP = """Commands (these don't use the AI, so they're instant and free):
  /add WORDS      look up words and add them:  /add es: hola, gracias, buenos días
  /add FILE       add every word in a text file (one per line, # starts a comment)
  /remove WORDS   remove words:  /remove hola, gracias   (or /remove es: hola)
  /list           show the words in the deck
  /save FILE      save the deck as .apkg (Anki package) or .tsv
  /languages      show downloaded dictionary languages and whether they're up to date
  /download LANG  download a language for offline lookups:  /download es  /download Galician
  /update [LANG]  update all downloaded languages, or only some:  /update es fr
  /update app     update wikt2anki itself from GitHub
  /help           show this help
  quit            exit
Separate words with commas (or spaces, if there are no phrases). Start with a language
code and a colon, such as es: or fr:, to choose the language. Otherwise /add uses the
language of the last lookup (currently {lang})."""


def split_command_words(arg):
    """'es: hola, buenos días' -> ("es", ["hola", "buenos días"]); no prefix -> (None, ...)."""
    lang = None
    match = re.match(r"([a-z]{2,3}(?:-[a-z]+)?):\s*(.*)", arg.strip(), re.S)
    if match:
        lang, arg = match.groups()
    if os.path.isfile(arg.strip()):
        with open(arg.strip(), encoding="utf-8") as f:
            words = [line.strip() for line in f if line.strip() and not line.startswith("#")]
    else:
        words = [w.strip() for w in (arg.split(",") if "," in arg else arg.split())]
    return lang, list(dict.fromkeys(w for w in words if w))


def run_data_command(name, args):
    """/languages, /download and /update. Returns False: they never change the deck."""
    import updates  # needs rich, so only load it when it's used
    db = offline_db or offline.DEFAULT_DB
    if name == "/languages":
        updates.show_languages(db)
    elif name == "/download":
        if not args:
            print("Usage: /download es  (a language code or name, e.g. /download Galician)")
            return False
        updates.download_languages(args, db)
        if not offline_db and os.path.exists(db):
            print("You're in online mode, so lookups still use online Wiktionary. Choose "
                  "Offline mode (or --offline) next time to use the downloaded data.")
    elif args == ["app"]:
        if updates.update_app():
            print("Your current deck is still in memory: save it before restarting.")
    else:
        updates.update_languages(args, db)
    return False


def run_command(text):
    """Handle a /command typed by the user. Returns True if it changed the deck."""
    name, _, arg = text.partition(" ")
    if name == "/help":
        print(HELP.format(lang=last_lang))
    elif name == "/list":
        print(list_words.call({}))
    elif name == "/save":
        if not arg.strip():
            print("Usage: /save filename.apkg or /save filename.tsv")
            return False
        try:
            print(save_deck.call({"filename": arg.strip()}))
        except Exception as e:
            print(f"Save failed: {e}. Your deck is still in memory.")
    elif name in ("/languages", "/download", "/update"):
        return run_data_command(name, arg.split())
    elif name in ("/add", "/remove"):
        lang, words = split_command_words(arg)
        if not words:
            print(f"Usage: {name} word, word, ...  (see /help)")
            return False
        before = dict(cards)
        if name == "/remove":
            print(remove_words.call({"words": words, "lang": lang or ""}))
            return cards != before
        try:
            result = lookup_words.call({"words": words, "lang": lang or last_lang})
        except KeyboardInterrupt:
            print(f"\n(stopped, {len(cards) - len(before)} word(s) added so far)")
            return cards != before
        found = sum(1 for line in result.splitlines() if ": added." in line)
        print(f"Added {found} of {len(words)} word(s). Deck now has {len(cards)} word(s).")
    else:
        print(f"Unknown command {name}. Type /help for the list.")
    return False


def run_turn_claude(client, model, messages):
    """Send the conversation to Claude and run tools until it replies. Appends to `messages`."""
    runner = client.beta.messages.tool_runner(
        model=model,
        max_tokens=16000,
        system=SYSTEM,
        tools=TOOLS,
        messages=messages,
        output_config={"effort": "medium"},
        # If a request is declined by a safety classifier, retry it on a fallback model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    for message in runner:
        # The runner keeps its own copy of the history, so mirror it for the next turn.
        messages.append({"role": "assistant", "content": message.content})
        for block in message.content:
            if block.type == "text" and block.text.strip():
                print(f"\nai> {block.text.strip()}")
        if message.stop_reason == "refusal":
            print("\nai> (declined to answer this request)")
        tool_response = runner.generate_tool_call_response()  # cached, so tools run once
        if tool_response is not None:
            messages.append(tool_response)


def run_turn_openai(client, model, messages):
    """Same as run_turn_claude, for OpenAI's Chat Completions API (also used for Gemini)."""
    tools = [{"type": "function",
              "function": {"name": t.name, "description": t.description,
                           "parameters": t.input_schema}}
             for t in TOOLS]
    by_name = {t.name: t for t in TOOLS}
    while True:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": SYSTEM}, *messages],
            tools=tools,
        )
        msg = resp.choices[0].message
        # Keep the whole message: Gemini attaches thought signatures it needs back next time.
        messages.append(msg.model_dump(exclude_none=True))
        if msg.content and msg.content.strip():
            print(f"\nai> {msg.content.strip()}")
        if not msg.tool_calls:
            return
        for call in msg.tool_calls:
            try:
                result = by_name[call.function.name].call(json.loads(call.function.arguments or "{}"))
            except Exception as e:  # report bad tool calls back to the model instead of crashing
                result = f"Error: {e}"
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})


def make_client(provider, key, base_url=None):
    if provider == "claude":
        return anthropic, anthropic.Anthropic(api_key=key), run_turn_claude
    import openai
    if provider == "local":
        # Local servers ignore the key, but the client requires one. Models running on a
        # CPU or NPU can be slow, so allow more time per request.
        client = openai.OpenAI(api_key="local", base_url=base_url or LOCAL_BASE_URL, timeout=600)
        return openai, client, run_turn_openai
    base_url = {"gemini": GEMINI_BASE_URL, "openrouter": OPENROUTER_BASE_URL}.get(provider)
    # OpenRouter shows the app name on its activity page.
    headers = {"X-Title": "wikt2anki"} if provider == "openrouter" else None
    client = openai.OpenAI(api_key=key, base_url=base_url, timeout=120, default_headers=headers)
    return openai, client, run_turn_openai


def openrouter_free_models(models):
    """IDs of the free models that can call tools, from OpenRouter's /models list."""
    def is_free(model):
        pricing = model.get("pricing") or {}
        try:
            return all(float(pricing.get(k) or 0) == 0 for k in ("prompt", "completion"))
        except (TypeError, ValueError):
            return False
    return [m["id"] for m in models
            if is_free(m) and "tools" in (m.get("supported_parameters") or [])
            and m["id"] != PROVIDERS["openrouter"][1]]


def guess_provider(key):
    """Work out which provider an API key belongs to from its prefix, or None."""
    if key.startswith("sk-ant-"):
        return "claude"
    if key.startswith("sk-or-"):
        return "openrouter"
    if key.startswith("sk-"):
        return "openai"
    if key.startswith(("AIza", "AQ.")):
        return "gemini"
    return None


KEY_PAGES = {"claude": "console.anthropic.com", "openai": "platform.openai.com/api-keys",
             "gemini": "aistudio.google.com/apikey", "openrouter": "openrouter.ai/keys, free"}
NAMES = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini", "openrouter": "OpenRouter"}


def ask_for_key(provider=None):
    if provider:
        prompt = f"Paste your {NAMES[provider]} API key (get one at {KEY_PAGES[provider]}): "
    else:
        prompt = "Paste your API key (Claude, OpenAI, Gemini or OpenRouter): "
    try:
        # getpass hides the key as you paste it, but needs a real terminal.
        key = getpass.getpass(prompt) if sys.stdin.isatty() else input(prompt)
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(1)
    return key.strip()


def ask_for_provider():
    while True:
        try:
            answer = input("Which provider is this key for? (claude/openai/gemini/openrouter): ")
        except (EOFError, KeyboardInterrupt):
            print()
            sys.exit(1)
        if answer.strip().lower() in ("claude", "openai", "gemini", "openrouter"):
            return answer.strip().lower()


def check_key(api, client):
    """Return why the key doesn't work, or None if it does. These checks are free."""
    try:
        if str(client.base_url).startswith(OPENROUTER_BASE_URL):
            client.get("/key", cast_to=object)  # OpenRouter lists models even for bad keys
        else:
            client.models.list()
    except api.APIStatusError as e:
        detail = str(e.message)
        if client.api_key:
            detail = detail.replace(client.api_key, "[REDACTED]")
        return f"API check failed (HTTP {e.status_code}): {detail}"
    except api.APIConnectionError:
        if client.api_key == "local":
            sys.exit(f"Couldn't reach the local model server at {client.base_url}. "
                     "Is it running? (For Ollama: ollama serve)")
        sys.exit("Couldn't reach the API. Check your internet connection.")
    return None


def openrouter_free_requests(client):
    """Today's free-model requests left on an OpenRouter key, as "N of M", or None."""
    try:
        counts = client.get("/key", cast_to=object)["data"]["free_model_daily_requests"]
        return f"{counts['remaining']} of {counts['limit']}"
    except Exception:  # only informational, so never fail the session over it
        return None


def check_local_model(client, model):
    """Warn if the local server doesn't list `model`. Some servers accept any name, so don't stop."""
    try:
        available = [m.id for m in client.models.list()]
    except Exception:
        return
    names = set(available) | {name.removesuffix(":latest") for name in available}
    if available and model not in names:
        print(f"Warning: the server doesn't list '{model}'. Available: {', '.join(available)}")
        print(f"(For Ollama, download it with: ollama pull {model})")


def main():
    p = argparse.ArgumentParser(description="Chat with an AI to build an Anki deck.")
    p.add_argument("--provider", choices=PROVIDERS,
                   help="which AI to use (default: worked out from the API key)")
    p.add_argument("--model", help="model name (default depends on the provider)")
    p.add_argument("--base-url", metavar="URL",
                   help=f"server address for --provider local (default: {LOCAL_BASE_URL})")
    p.add_argument("--legacy-guid-lang", default="en",
                   help="language that keeps pre-multilingual note IDs for this deck (default: en)")
    p.add_argument("--offline", nargs="?", const="wiktionary.db", metavar="DB",
                   help="look words up in a database built by offline.py instead of online "
                        "Wiktionary (default DB: wiktionary.db). The AI still needs internet "
                        "unless you use --provider local.")
    p.add_argument("--no-menu", action="store_true",
                   help="skip the arrow-key menus and welcome screen")
    p.add_argument("--login", action="store_true",
                   help="log in to OpenRouter in the browser instead of pasting a key "
                        "(implies --provider openrouter)")
    args = p.parse_args()
    # Keys saved in .env work like environment variables (real ones take priority).
    from_dotenv = auth.load_env(auth.ENV_FILE)
    if args.base_url and args.provider is None:
        args.provider = "local"
    if args.login:
        if args.provider not in (None, "openrouter"):
            p.error("--login only works with --provider openrouter")
        args.provider = "openrouter"
    menus = not args.no_menu and sys.stdin.isatty() and sys.stdout.isatty()
    if menus:
        import tui  # needs questionary and rich, so only load it when it's used

        def list_models(provider):
            """Models for the model menu ([] skips it), or a message if the server is down."""
            if provider == "local":
                api, client, _ = make_client("local", None, args.base_url)
                try:
                    return [m.id for m in client.models.list()]
                except api.APIConnectionError:
                    return (f"Couldn't reach the local model server at {client.base_url}. "
                            "Is it running? (For Ollama: ollama serve)")
                except Exception:
                    return []
            if provider == "openrouter":  # the list is public, so no key is needed yet
                try:
                    reply = session.get(f"{OPENROUTER_BASE_URL}/models", timeout=20)
                    free = openrouter_free_models(reply.json()["data"])
                except (requests.RequestException, ValueError, KeyError, TypeError):
                    return []  # use the default, openrouter/free
                default = PROVIDERS["openrouter"][1]
                return [(f"{default}  any free model, chosen per request", default), *free]
            return []

        def sign_in_choices(provider):
            """How to get an OpenRouter key, if there isn't one yet ([] skips the menu)."""
            if provider != "openrouter" or args.login or os.environ.get("OPENROUTER_API_KEY"):
                return []
            return [("Log in with your browser  creates a key on your account", "browser"),
                    ("Paste an API key", "paste")]

        args.offline, args.provider, model, sign_in = tui.setup(
            "wiktionary.db", PROVIDERS, list_models, sign_in_choices,
            args.offline, args.provider, args.model)
        args.model = args.model or model
        args.login = args.login or sign_in == "browser"
    if args.base_url and args.provider != "local":
        p.error("--base-url only works with --provider local")
    global legacy_guid_lang
    legacy_guid_lang = args.legacy_guid_lang
    if args.offline:
        if not os.path.exists(args.offline):
            p.error(f"{args.offline} not found. Build it first: "
                    "python offline.py build <kaikki file> --lang ...")
        global offline_db
        offline_db = args.offline

    # A key already set in the environment skips the prompt.
    provider, key = args.provider, None
    for name, (env, _) in PROVIDERS.items():
        if args.login and name == "openrouter":
            break  # --login asks for a new key even if one is saved
        if env and provider in (None, name) and os.environ.get(env):
            provider, key = name, os.environ[env]
            print(f"Using the API key in {'.env' if env in from_dotenv else env}.")
            break
    from_env = key is not None
    login = args.login

    while True:
        if provider == "local":
            api, client, run_turn = make_client(provider, None, args.base_url)
            check_key(api, client)  # exits if the server can't be reached
            break
        if key is None:
            if login:
                login = False  # if it fails, fall back to pasting a key
                try:
                    key = auth.openrouter_login()
                except RuntimeError as e:
                    print(f"{e}. You can paste an API key instead.")
                    continue
            else:
                key = ask_for_key(args.provider)
            if not key:
                continue
            if args.provider is None:
                provider = guess_provider(key) or ask_for_provider()
        api, client, run_turn = make_client(provider, key)
        problem = check_key(api, client)
        if problem is None:
            break
        env = PROVIDERS[provider][0]
        if from_env and env not in from_dotenv:
            sys.exit(f"{problem.rstrip('.')}. Check {env}.")
        if from_env:
            print(f"The key saved in .env was rejected: {problem.rstrip('.')}.")
        else:
            print(f"{problem.rstrip('.')}. Try again.")
        key, provider, from_env = None, args.provider, False

    if key is not None and not from_env:
        auth.save_env(PROVIDERS[provider][0], key, auth.ENV_FILE)
        print("Saved the key to .env, so you won't be asked for it next time.")

    model = args.model or PROVIDERS[provider][1]
    note = None
    if provider == "local":
        check_local_model(client, model)
    elif provider == "openrouter" and model.endswith((":free", "openrouter/free")):
        left = openrouter_free_requests(client)
        if left:
            note = f"{left} free requests left today"
    messages = []
    interrupted_changes = changed_by_user = False
    recent_saves.clear()
    if menus:
        tui.welcome(provider, model, "offline" if offline_db else "online", note)
    else:
        print(f"Using {provider} ({model}). Tell me what words you want flashcards for. "
              "Type /help for commands or 'quit' to exit.")
        if note:
            print(f"({note})")
    while True:
        try:
            text = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not text:
            continue
        if text.lower() in ("quit", "exit"):
            break
        if text.startswith("/"):
            # The AI doesn't see these, so tell it about deck changes with the next message.
            changed_by_user = run_command(text) or changed_by_user
            continue

        turn_start = len(messages)
        cards_before = dict(cards)
        content = text
        if interrupted_changes or recent_saves or changed_by_user:
            prefix = "Previous turn interrupted. " if interrupted_changes else ""
            if changed_by_user:
                prefix += "The user changed the deck with commands. "
            content = f"{prefix}{recovery_note()}\n\n{text}"
        messages.append({"role": "user", "content": content})
        try:
            run_turn(client, model, messages)
        except KeyboardInterrupt:
            print("\n(interrupted)")
        # anthropic and openai name their exceptions the same way.
        except api.AuthenticationError:
            print("Your API key was rejected. Use /save filename.apkg or /save filename.tsv "
                  "to save locally without an API call, then quit.")
        except api.RateLimitError:
            print("\nRate-limited by the API. Wait a moment and try again.")
            if provider == "openrouter":
                print("Free OpenRouter models have per-minute and daily limits, and busy ones "
                      "are often rate-limited. Try again later or pick another model.")
        except api.NotFoundError as e:
            print(f"\nModel or endpoint not found ({e.message}). Try a different --model.")
            if provider == "openrouter":
                print("If it mentions your data policy, free models may need to be allowed "
                      "at https://openrouter.ai/settings/privacy")
        except api.APIStatusError as e:
            print(f"\nAPI error ({e.status_code}): {e.message}")
        except api.APIConnectionError:
            if provider == "local":
                print(f"\nCouldn't reach the local model server at {client.base_url}. Is it running?")
            else:
                print("\nCouldn't reach the API. Check your internet connection.")
        except Exception as e:  # keep the session (and the unsaved deck) alive on any other error
            print(f"\nUnexpected error: {type(e).__name__}: {e}")
            if cards:
                print(f"Your {len(cards)} collected word(s) are kept. Ask to save the deck to be safe.")
        else:
            interrupted_changes = changed_by_user = False
            recent_saves.clear()
            continue
        # The turn failed part-way: drop it so the history stays valid for the next one.
        del messages[turn_start:]
        # Lookups or removals that ran before the failure are kept in `cards`, but the AI
        # no longer sees them in the history, so tell it the current deck on the next turn.
        interrupted_changes = interrupted_changes or cards != cards_before or bool(recent_saves)

    if unsaved:
        print(f"Note: the deck's last changes weren't saved ({len(cards)} word(s) collected).")


if __name__ == "__main__":
    main()
