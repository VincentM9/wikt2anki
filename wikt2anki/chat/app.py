"""The `chat` command: chat with an AI to build an Anki deck from Wiktionary definitions.

Ask for words in plain language ("20 French kitchen words", "the hard words in this
paragraph: ...") and the AI picks them, looks them up and saves the deck. Works with
Claude, OpenAI, Gemini or OpenRouter (which has free models), or a local model in
Ollama, LM Studio, llama.cpp and other servers, which needs no API key.

Usage:
    python run.py chat                        # arrow-key menus for mode, provider and model
    python run.py chat --no-menu              # plain prompts (also used when input isn't a terminal)
    python run.py chat --provider gemini
    python run.py chat --provider openai --model gpt-5
    python run.py chat --provider openrouter                 # free models, free API key
    python run.py chat --provider local                      # any local server's model
    python run.py chat --provider local --model gemma4:e4b   # the server that has this model

Setting ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY (or saving
it in .env) skips the key prompt.
"""

import argparse
import os
import sqlite3
import sys

import requests

from ..paths import DATA_DIR, DEFAULT_DB, prepare_default_db
from .drafts import Draft
from . import auth, local, tools
from .commands import run_command
from .providers import (OPENROUTER_BASE_URL, PROVIDERS, ask_for_key, ask_for_provider,
                        check_key, guess_provider, make_client, openrouter_free_models,
                        openrouter_free_requests)


def parse_args():
    p = argparse.ArgumentParser(description="Chat with an AI to build an Anki deck.")
    p.add_argument("--provider", choices=PROVIDERS,
                   help="which AI to use (default: worked out from the API key)")
    p.add_argument("--model", help="model name (default depends on the provider)")
    p.add_argument("--base-url", metavar="URL",
                   help="address of a local model server, for servers that aren't found "
                        "automatically (implies --provider local)")
    p.add_argument("--legacy-guid-lang",
                   help="language that keeps pre-multilingual note IDs for this deck (default: en)")
    p.add_argument("--offline", nargs="?", const=DEFAULT_DB, metavar="DB",
                   help="look words up in the offline dictionary instead of online Wiktionary "
                        "(default DB: data/wiktionary.db). The AI still needs internet "
                        "unless you use --provider local.")
    p.add_argument("--no-web", action="store_true",
                   help="don't let the AI search the web or read web pages")
    p.add_argument("--no-menu", action="store_true",
                   help="skip the arrow-key menus and welcome screen")
    drafts = p.add_mutually_exclusive_group()
    drafts.add_argument("--resume", nargs="?", const="", metavar="ID",
                        help="resume the latest local draft, or a specific draft ID")
    drafts.add_argument("--no-draft", action="store_true", help="turn off draft saving for this chat")
    p.add_argument("--login", action="store_true",
                   help="log in to OpenRouter in the browser instead of pasting a key "
                        "(implies --provider openrouter)")
    args = p.parse_args()
    if args.base_url and args.provider is None:
        args.provider = "local"
    if args.login:
        if args.provider not in (None, "openrouter"):
            p.error("--login only works with --provider openrouter")
        args.provider = "openrouter"
    return p, args


def openrouter_models():
    """The OpenRouter model menu: openrouter/free, then each free model that can use tools."""
    try:
        reply = requests.get(f"{OPENROUTER_BASE_URL}/models", timeout=20)
        free = openrouter_free_models(reply.json()["data"])
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return []  # no menu: use the default, openrouter/free
    default = PROVIDERS["openrouter"][1]
    return [(f"{default}  any free model, chosen per request", default), *free]


def local_model_groups(tui, base_url=None):
    """The local model menu: a section per server, with the reason when it can't be used.

    Model values are (server URL, model ID). Returns a message instead if no model can
    be chosen at all.
    """
    found = local.discover([base_url] if base_url else [])
    groups = []
    for f in found:
        title = f"{f.server.name}  {local.host(f.server.url)}"
        if not f.running:
            groups.append(tui.ModelGroup(title, [], "server not running", f.server.start))
        elif not f.models:
            groups.append(tui.ModelGroup(title, [], "no models downloaded"))
        else:
            groups.append(tui.ModelGroup(title, [
                (f"{model}  (loaded)" if loaded else model, (f.server.url, model))
                for model, loaded in f.models]))
    if not any(g.models for g in groups):
        return local.not_running(found)
    return groups


def resolve_local(base_url, model):
    """(server URL, model ID) for --provider local when the model menu wasn't used."""
    if base_url:
        if model:
            return base_url, model
        try:
            models = local.list_models(base_url)
        except (requests.RequestException, ValueError, KeyError, TypeError):
            sys.exit(local.server_down(base_url))
        if not models:
            sys.exit(f"The server at {base_url} has no models. Download one first.")
        return base_url, models[0][0]
    found = local.discover()
    choice = local.pick(found, model)
    if choice:
        return choice
    running = [f for f in found if f.running and f.models]
    if running and model:  # no server lists it; try the first (check_local_model warns)
        return running[0].server.url, model
    sys.exit(local.not_running(found))


def connect(args, from_dotenv):
    """Get a working client: find the key (or ask for it, or log in) and check it.

    Returns (api module, client, run_turn function, provider).
    """
    if args.provider == "local":
        args.base_url, args.model = resolve_local(args.base_url, args.model)
        api, client, run_turn = make_client("local", None, args.base_url)
        check_key(api, client)  # exits if the server can't be reached
        local.check_local_model(client, args.model)
        return api, client, run_turn, "local"

    # A key already set in the environment (or .env) skips the prompt.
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

    if not from_env:
        auth.save_env(PROVIDERS[provider][0], key, auth.ENV_FILE)
        print("Saved the key to .env, so you won't be asked for it next time.")
    return api, client, run_turn, provider


def chat(api, client, run_turn, provider, model, tool_list, system):
    """Read messages until the user quits, running each through the AI and its tools."""
    messages = []
    interrupted_changes = False
    changed_by_user = bool(tools.cards)
    tools.recent_saves.clear()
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
        cards_before = dict(tools.cards)
        content = text
        if interrupted_changes or tools.recent_saves or changed_by_user:
            prefix = "Previous turn interrupted. " if interrupted_changes else ""
            if changed_by_user:
                prefix += "The user changed the deck with commands. "
            content = f"{prefix}{tools.recovery_note()}\n\n{text}"
        messages.append({"role": "user", "content": content})
        try:
            run_turn(client, model, messages, tool_list, system)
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
                print(f"\n{local.server_down(str(client.base_url))}")
            else:
                print("\nCouldn't reach the API. Check your internet connection.")
        except Exception as e:  # keep the session (and the unsaved deck) alive on any other error
            print(f"\nUnexpected error: {type(e).__name__}: {e}")
            if tools.cards:
                print(f"Your {len(tools.cards)} collected word(s) are kept. Ask to save the "
                      "deck to be safe.")
        else:
            interrupted_changes = changed_by_user = False
            tools.recent_saves.clear()
            continue
        # The turn failed part-way: drop it so the history stays valid for the next one.
        del messages[turn_start:]
        # Lookups or removals that ran before the failure are kept in `cards`, but the AI
        # no longer sees them in the history, so tell it the current deck on the next turn.
        interrupted_changes = (interrupted_changes or tools.cards != cards_before
                               or bool(tools.recent_saves))

    if tools.unsaved:
        print(f"Note: the deck's last changes weren't saved ({len(tools.cards)} word(s) "
              "collected).")
    if tools.draft and tools.draft.revision:
        print(f"Resume the last checkpoint with: python run.py chat --resume {tools.draft.id}")


def start_draft(args, interactive):
    tools.cards.clear()
    tools.last_lang, tools.unsaved = "en", False
    tools.legacy_guid_lang = args.legacy_guid_lang or "en"
    if args.no_draft:
        return None
    draft = Draft(DATA_DIR)
    if args.resume is None and not interactive:
        return draft
    try:
        latest = draft.latest(args.resume)
        if not latest:
            if args.resume is not None:
                sys.exit("No matching saved deck draft.")
            return draft
        if args.resume is None:
            answer = input("Resume last deck? [y/N] ").strip().lower()
            if answer not in ("y", "yes"):
                return draft
        entries, tools.last_lang, guid_lang, tools.unsaved = draft.restore(latest[0])
        tools.legacy_guid_lang = args.legacy_guid_lang or guid_lang
        tools.cards.update(entries)
        print(f"Resumed {len(entries)} word(s).")
    except (EOFError, KeyboardInterrupt):
        sys.exit(0)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as e:
        sys.exit(f"Couldn't read the draft at {draft.path}: {e}. Use --no-draft to start fresh.")
    return draft


def main():
    p, args = parse_args()
    prepare_default_db(args.offline or DEFAULT_DB)
    # Keys saved in .env work like environment variables (real ones take priority).
    from_dotenv = auth.load_env(auth.ENV_FILE)
    menus = not args.no_menu and sys.stdin.isatty() and sys.stdout.isatty()
    if menus:
        from . import tui  # needs questionary and rich, so only load it when it's used

        def list_models(provider):
            """Choices for the model menu ([] skips it), or a message if there are none."""
            if provider == "local":
                return local_model_groups(tui, args.base_url)
            if provider == "openrouter":  # the list is public, so no key is needed yet
                return openrouter_models()
            return []

        def sign_in_choices(provider):
            """How to get an OpenRouter key, if there isn't one yet ([] skips the menu)."""
            if provider != "openrouter" or args.login or os.environ.get("OPENROUTER_API_KEY"):
                return []
            return [("Log in with your browser  creates a key on your account", "browser"),
                    ("Paste an API key", "paste")]

        args.offline, args.provider, model, sign_in = tui.setup(
            DEFAULT_DB, PROVIDERS, list_models, sign_in_choices,
            args.offline, args.provider, args.model)
        if isinstance(model, tuple):  # a local model: (server URL, model ID)
            args.base_url, model = model
        args.model = args.model or model
        args.login = args.login or sign_in == "browser"
    if args.base_url and args.provider != "local":
        p.error("--base-url only works with --provider local")
    if args.offline:
        if not os.path.exists(args.offline):
            p.error(f"{args.offline} not found. Download a language first: "
                    "python run.py dictionary download es")
        tools.offline_db = args.offline

    api, client, run_turn, provider = connect(args, from_dotenv)
    model = args.model or PROVIDERS[provider][1]
    label, note = provider, None
    if provider == "local":
        server = local.server_for(args.base_url).name
        label = "local" if server == "Custom" else server
    elif provider == "openrouter" and model.endswith((":free", "openrouter/free")):
        left = openrouter_free_requests(client)
        if left:
            note = f"{left} free requests left today"
    tool_list, system = tools.TOOLS, tools.SYSTEM
    if args.no_web:
        tool_list = [t for t in tools.TOOLS if t not in tools.WEB_TOOLS]
        system = system.replace(tools.WEB_PARAGRAPH, "")
    if menus:
        tui.welcome(label, model, "offline" if tools.offline_db else "online", note)
    else:
        print(f"Using {label} ({model}). Tell me what words you want flashcards for. "
              "Type /help for commands or 'quit' to exit.")
        if note:
            print(f"({note})")
    tools.draft = start_draft(args, sys.stdin.isatty() and sys.stdout.isatty())
    try:
        chat(api, client, run_turn, provider, model, tool_list, system)
    finally:
        tools.draft = None


if __name__ == "__main__":
    main()
