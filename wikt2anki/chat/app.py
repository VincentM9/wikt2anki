"""The `chat` command: chat with an AI to build an Anki deck from Wiktionary definitions.

Ask for words in plain language ("20 French kitchen words", "the hard words in this
paragraph: ...") and the AI picks them, looks them up and saves the deck. Works with
Claude, OpenAI, Gemini or OpenRouter (which has free models), or a local model in
Ollama, LM Studio, llama.cpp and other servers, which needs no API key.

Usage:
    python run.py chat                        # arrow-key menus for mode, provider and model
    python run.py chat --no-menu              # plain prompts (also used when input isn't a terminal)
    python run.py chat --commands-only        # edit and export without signing in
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
from contextlib import contextmanager

import requests

from .. import anki_known
from ..dictionary import editions
from ..paths import DATA_DIR, DEFAULT_DB, prepare_default_db
from .drafts import Draft
from .edits import EditHistory
from . import auth, history, local, providers, tools, transcript
from .commands import run_command
from .compaction import ContextBudget, ContextTooLarge, configure_threshold, load_threshold
from .models import check_gemini_model, cloud_model_choices
from .providers import (PROVIDERS, ask_for_key, ask_for_provider,
                        check_key, guess_provider, make_client,
                        openrouter_free_requests)


def parse_args():
    p = argparse.ArgumentParser(description="Chat with an AI to build an Anki deck.")
    p.add_argument("--provider", choices=PROVIDERS,
                   help="which AI to use (default: worked out from the API key)")
    p.add_argument("--model", help="model name (default depends on the provider)")
    p.add_argument("--context-window", type=int, metavar="TOKENS",
                   help="set the model context window in tokens (default: detect from provider)")
    p.add_argument("--base-url", metavar="URL",
                   help="address of a local model server, for servers that aren't found "
                        "automatically (implies --provider local)")
    p.add_argument("--legacy-guid-lang",
                   help="language that keeps pre-multilingual note IDs for this deck (default: en)")
    p.add_argument("--offline", nargs="?", const=DEFAULT_DB, metavar="DB",
                   help="look words up in the offline dictionary instead of online Wiktionary "
                        "(default DB: data/wiktionary.db). The AI still needs internet "
                        "unless you use --provider local.")
    p.add_argument("--defs", default="en",
                   help="language of the definitions, e.g. fr, de, es (offline only for non-English)")
    p.add_argument("--no-web", action="store_true",
                   help="don't let the AI search the web or read web pages")
    p.add_argument("--no-menu", action="store_true",
                   help="skip the arrow-key menus and welcome screen")
    p.add_argument("--commands-only", action="store_true",
                   help="edit and export with slash commands, without an AI or API key")
    p.add_argument("--no-log", action="store_true", help="skip the local chat transcript")
    drafts = p.add_mutually_exclusive_group()
    drafts.add_argument("--resume", nargs="?", const="", metavar="ID",
                        help="resume the latest local draft, or a specific draft ID")
    drafts.add_argument("--no-draft", action="store_true", help="turn off draft saving for this chat")
    p.add_argument("--login", action="store_true",
                   help="log in to OpenRouter in the browser instead of pasting a key "
                        "(implies --provider openrouter)")
    args = p.parse_args()
    ai_options = (args.provider, args.model, args.base_url, args.context_window)
    if args.commands_only and (args.login or any(value is not None for value in ai_options)):
        p.error("--commands-only cannot be combined with AI provider, login or model options")
    if args.context_window is not None and args.context_window < 1:
        p.error("--context-window must be a positive token count")
    if args.base_url and args.provider is None:
        args.provider = "local"
    if args.login:
        if args.provider not in (None, "openrouter"):
            p.error("--login only works with --provider openrouter")
        args.provider = "openrouter"
    if args.base_url and args.provider != "local":
        p.error("--base-url only works with --provider local")
    return p, args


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


def startup_check(api, client):
    try:
        return check_key(api, client)
    except RuntimeError as e:
        sys.exit(str(e))


def connect(args, from_dotenv):
    """Get a working client: find the key (or ask for it, or log in) and check it.

    Returns (api module, client, run_turn function, provider).
    """
    if args.provider == "local":
        args.base_url, args.model = resolve_local(args.base_url, args.model)
        api, client, run_turn = make_client("local", None, args.base_url)
        problem = startup_check(api, client)
        if problem is not None:
            sys.exit(problem)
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
        problem = startup_check(api, client)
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


def chat(api=None, client=None, run_turn=None, provider="commands", model=None, tool_list=(),
         system="", window=None):
    """Read commands and optional model requests until the user quits."""
    providers.auto_continue = False
    tools.get_downloads().auto_approve = False
    commands_only = run_turn is None
    edits = EditHistory()
    messages = []
    previous_chats = history.ChatHistory(DATA_DIR)
    active_tools = [*tool_list, *previous_chats.tools]

    def log_start():
        transcript.record("session_start", provider=provider, model=model,
                          offline=bool(tools.offline_db), web=any(t in tools.WEB_TOOLS for t in tool_list),
                          deck_words=len(tools.cards))

    log_start()
    anki_known.start_background_refresh()
    if not commands_only:
        budget = ContextBudget(client, system, active_tools, provider=provider, model=model, window=window)
        budget.percent = load_threshold(DATA_DIR)
    pending_context = None
    interrupted_changes = False
    changed_by_user = bool(tools.cards)
    tools.recent_saves.clear()
    tools.last_export = None if tools.unsaved else tools.cards.copy()
    while True:
        try:
            text = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not text:
            continue
        transcript.record("user", text=text, deck_words=len(tools.cards))
        if text.lower() in ("quit", "exit"):
            break
        command, _, selector = text.partition(" ")
        if commands_only and (not text.startswith("/") or command in ("/continue", "/auto", "/autocompact")):
            print("Commands only. Type /help for commands or restart without --commands-only to use AI.")
            continue
        if command == "/autocompact":
            configure_threshold(budget, selector.strip(), DATA_DIR)
            continue
        if command == "/clear":
            if selector:
                print("Use /clear by itself to erase this chat.")
                continue
            messages.clear()
            previous_chats.reset()
            if not commands_only:
                budget.reset_usage()
            pending_context = None
            interrupted_changes = False
            changed_by_user = bool(tools.cards)
            tools.recent_saves.clear()
            try:
                transcript.clear()
            except OSError as e:
                print(f"Cleared model context, but couldn't erase this chat's saved history. {e}")
            else:
                log_start()
                print("Cleared this chat's context and history. Your deck is still available.")
            continue
        if command in ("/history", "/continue"):
            try:
                if command == "/history":
                    print(previous_chats.listing())
                    continue
                excerpt = previous_chats.select(selector.strip())
            except (OSError, ValueError) as e:
                print(f"Couldn't read the previous chat: {e}")
                continue
            source = previous_chats.selected.name
            print(f"Continuing from {source}.")
            pending_context = f"Previous conversation ({source}):\n{excerpt}"
            transcript.record("history_context", source=source, text=excerpt)
            text = "Summarize where we left off and identify the next step."
        if text.startswith("/"):
            # The AI doesn't see these, so tell it about deck changes with the next message.
            moving = command in ("/undo", "/redo")
            cards_before = None if moving else tools.cards.copy()
            try:
                with transcript.command_output():
                    if moving:
                        if selector:
                            print(f"Usage: {command}")
                        else:
                            changed_by_user = edits.apply(command) or changed_by_user
                    else:
                        run_command(text, commands_only=commands_only)
            except (Exception, KeyboardInterrupt) as e:
                transcript.error(e)
                print(f"Command failed: {str(e) or type(e).__name__}. Your deck is still in memory.")
            else:
                transcript.record("command_done", deck_words=len(tools.cards))
            finally:
                if not moving:
                    changed_by_user = edits.record(cards_before) or changed_by_user
            continue

        cards_before = dict(tools.cards)
        content = text
        if interrupted_changes or tools.recent_saves or changed_by_user:
            prefix = "Previous turn interrupted. " if interrupted_changes else ""
            if changed_by_user:
                prefix += "The user changed the deck with commands. "
            content = f"{prefix}{tools.recovery_note()}\n\n{text}"
        if pending_context:
            content = f"{pending_context}\n\nCurrent session: {tools.recovery_note()}\n\n{text}"
        turn_messages = [*messages, {"role": "user", "content": content}]
        try:
            budget.retries = 0
            run_turn(client, model, turn_messages, active_tools, system, budget)
        except ContextTooLarge as e:
            transcript.error(e)
            print(f"\n{e}")
        except KeyboardInterrupt:
            transcript.record("interrupted", deck_words=len(tools.cards))
            print("\n(interrupted)")
        # anthropic and openai name their exceptions the same way.
        except api.AuthenticationError as e:
            transcript.error(e)
            print("Your API key was rejected. Use /save filename.apkg or /save filename.tsv "
                  "to save locally without an API call, then quit.")
        except api.RateLimitError as e:
            transcript.error(e)
            print("\nRate-limited by the API. Wait a moment and try again.")
            if provider == "openrouter":
                print("Free OpenRouter models have per-minute and daily limits, and busy ones "
                      "are often rate-limited. Try again later or pick another model.")
        except api.NotFoundError as e:
            transcript.error(e)
            print(f"\nModel or endpoint not found ({e.message}). Try a different --model.")
            if provider == "openrouter":
                print("If it mentions your data policy, free models may need to be allowed "
                      "at https://openrouter.ai/settings/privacy")
        except api.APIStatusError as e:
            transcript.error(e)
            print(f"\nAPI error ({e.status_code}): {e.message}")
        except api.APIConnectionError as e:
            transcript.error(e)
            if provider == "local":
                print(f"\n{local.server_down(str(client.base_url))}")
            else:
                print("\nCouldn't reach the API. Check your internet connection.")
        except Exception as e:  # keep the session (and the unsaved deck) alive on any other error
            transcript.error(e)
            print(f"\nUnexpected error: {type(e).__name__}: {e}")
            if tools.cards:
                print(f"Your {len(tools.cards)} collected word(s) are kept. Ask to save the "
                      "deck to be safe.")
        else:
            messages = turn_messages
            pending_context = None
            interrupted_changes = changed_by_user = False
            tools.recent_saves.clear()
            continue
        finally:
            edited = edits.record(cards_before)
        # Lookups or removals that ran before the failure are kept in `cards`, but the AI
        # no longer sees them in the history, so tell it the current deck on the next turn.
        interrupted_changes = interrupted_changes or edited or bool(tools.recent_saves)

    if tools.unsaved:
        print(f"Note: the deck's last changes weren't saved ({len(tools.cards)} word(s) "
              "collected).")
    if tools.draft and tools.draft.revision:
        mode = "--commands-only " if commands_only else ""
        print(f"Resume the last checkpoint with: python run.py chat {mode}--resume {tools.draft.id}")


def build_tools(no_web=False):
    """Return (tool_list, system_prompt) for the AI chat loop."""
    tool_list, system = tools.TOOLS, tools.SYSTEM
    if no_web:
        tool_list = [t for t in tools.TOOLS if t not in tools.WEB_TOOLS]
        system = system.replace(tools.WEB_PARAGRAPH, "")
    def_lang = editions.normalize_def_lang(tools.def_lang)
    if def_lang != "en":
        system += (
            f"\n\nActive definition language: {editions.edition_name(def_lang)} ({def_lang}). "
            "Use lookup_words with the offline dictionary for this edition."
        )
    return tool_list, system


def restore_draft(draft, draft_id, legacy_guid_lang=None):
    """Restore a saved draft into tools.* state and return the number of cards restored."""
    entries, tools.last_lang, guid_lang, tools.unsaved = draft.restore(draft_id)
    tools.legacy_guid_lang = legacy_guid_lang or guid_lang
    tools.cards.clear()
    tools.cards.update(entries)
    return len(entries)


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
        count = restore_draft(draft, latest[0], args.legacy_guid_lang)
        print(f"Resumed {count} word(s).")
    except (EOFError, KeyboardInterrupt):
        sys.exit(0)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as e:
        sys.exit(f"Couldn't read the draft at {draft.path}: {e}. Use --no-draft to start fresh.")
    return draft


def main():
    p, args = parse_args()
    prepare_default_db(args.offline or DEFAULT_DB)
    if args.commands_only:
        set_dictionary(p, args.offline, args.defs)
        print("Commands only. Type /help for commands or 'quit' to exit.")
        with session(args):
            chat()
        return
    # Keys saved in .env work like environment variables (real ones take priority).
    from_dotenv = auth.load_env(auth.ENV_FILE)
    menus = not args.no_menu and sys.stdin.isatty() and sys.stdout.isatty()
    connection = None
    if menus:
        from . import tui  # needs questionary and rich, so only load it when it's used

        connected_for = None
        catalog = None
        excluded = set()

        def list_models(provider, sign_in):
            nonlocal connection, connected_for, catalog
            if provider == "local":
                return local_model_groups(tui, args.base_url)
            if connected_for != (provider, sign_in):
                options = argparse.Namespace(**vars(args))
                options.provider = provider
                options.login = args.login or sign_in == "browser"
                connection = connect(options, from_dotenv)
                connected_for = (provider, sign_in)
                excluded.clear()
                catalog = None
            if catalog is None:
                api, client, _, _ = connection
                choices = cloud_model_choices(api, client, provider)
                if isinstance(choices, str):
                    return choices
                catalog = choices
            if provider == "gemini":
                print("Selecting a Gemini model sends one short test request. "
                      "It uses project quota and may incur a charge.")
            return [choice for choice in catalog if choice[1] not in excluded] or (
                f"No more compatible {provider} models are available for this key.")

        def check_model(provider, model):
            if provider == "gemini":
                api, client, _, _ = connection
                problem, denied = check_gemini_model(api, client, model)
                if denied:
                    excluded.add(model)
                return problem

        def sign_in_choices(provider):
            """How to get an OpenRouter key, if there isn't one yet ([] skips the menu)."""
            if provider != "openrouter" or args.login or os.environ.get("OPENROUTER_API_KEY"):
                return []
            return [("Log in with your browser  creates a key on your account", "browser"),
                    ("Paste an API key", "paste")]

        args.offline, args.provider, model, sign_in = tui.setup(
            DEFAULT_DB, PROVIDERS, list_models, sign_in_choices,
            args.offline, args.provider, args.model, check_model)
        if connected_for != (args.provider, sign_in):
            connection = None
        if isinstance(model, tuple):  # a local model: (server URL, model ID)
            args.base_url, model = model
        args.model = args.model or model
        args.login = args.login or sign_in == "browser"
    set_dictionary(p, args.offline, args.defs)

    api, client, run_turn, provider = connection or connect(args, from_dotenv)
    model = args.model or PROVIDERS[provider][1]
    label, note = provider, None
    if provider == "local":
        server = local.server_for(args.base_url).name
        label = "local" if server == "Custom" else server
    elif provider == "openrouter" and model.endswith((":free", "openrouter/free")):
        left = openrouter_free_requests(client)
        if left:
            note = f"{left} free requests left today"
    tool_list, system = build_tools(args.no_web)
    if menus:
        tui.welcome(label, model, "offline" if tools.offline_db else "online", note)
    else:
        print(f"Using {label} ({model}). Tell me what words you want flashcards for. "
              "Type /help for commands or 'quit' to exit.")
        if note:
            print(f"({note})")
    with session(args, client):
        chat(api, client, run_turn, provider, model, tool_list, system, args.context_window)


def set_dictionary(parser, path, def_lang="en"):
    def_lang = editions.normalize_def_lang(def_lang)
    if path and not os.path.exists(path):
        parser.error(f"{path} not found. Download a language first: "
                     "python run.py dictionary download es")
    tools.offline_db = path
    tools.def_lang = def_lang
    if def_lang != "en" and not path:
        print(editions.missing_edition_message("en", def_lang))


@contextmanager
def session(args, client=None, *, interactive=None):
    """Share draft, transcript and download sandbox handling across chat sessions."""
    from ..web import downloads as web_downloads

    is_interactive = (sys.stdin.isatty() and sys.stdout.isatty()) if interactive is None else interactive
    web_downloads.cleanup_stale_sandboxes(os.path.join(DATA_DIR, "downloads"))
    tools.reset_downloads(DATA_DIR)
    tools.draft = start_draft(args, is_interactive)
    try:
        keys = [os.environ.get(env) for env, _ in PROVIDERS.values() if env]
        keys.append(getattr(client, "api_key", None))
        with transcript.session(DATA_DIR, not args.no_log, keys):
            try:
                yield
            except Exception as e:
                transcript.error(e)
                raise
            finally:
                transcript.record("session_end", deck_words=len(tools.cards), unsaved=tools.unsaved)
    finally:
        tools.close_downloads()
        tools.draft = None
        tools.last_export = None


if __name__ == "__main__":
    main()
