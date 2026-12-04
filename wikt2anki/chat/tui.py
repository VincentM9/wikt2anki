"""Arrow-key menus and the welcome screen for the chat.

Only imported when the chat runs in an interactive terminal, so `questionary` and
`rich` are needed for the menus but not for --no-menu, piped input or tests.
"""

import os
import sys
from typing import NamedTuple

import questionary
from prompt_toolkit.keys import Keys
from rich import box
from rich.align import Align
from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text

console = Console()

# The Anki star on a card.
STAR = """\
         ▄██▄
        ▟████▙
▄▄▄▄▄▄▄▟██████▙▄▄▄▄▄▄▄
 ▀▜████████████████▛▀
    ▀▜██████████▛▀
     ▟██████████▙
    ▟████▛▀▀▜████▙
   ▟██▛▀      ▀▜██▙
  ▀▀            ▀▀"""

STYLE = questionary.Style([
    ("qmark", "fg:#4a90e2 bold"),
    ("question", "bold"),
    ("pointer", "fg:#4a90e2 bold"),
    ("highlighted", "fg:#4a90e2 bold"),
    ("instruction", "fg:#808080"),
    ("disabled", "fg:#808080 italic"),
])


BACK = "__back__"  # what a menu returns when you press the left arrow


def _select(message, choices, default=None, back=False):
    """Show an arrow-key menu. Returns BACK on the left arrow if `back`, exits on Ctrl+C."""
    hint = "↑/↓ move · Enter choose" + (" · ← back" if back else "")
    question = questionary.select(message, choices=choices, default=default, style=STYLE,
                                  qmark="›", instruction=f"({hint})")
    if back:
        # Added after questionary's own bindings, so it wins over its catch-all key handler.
        @question.application.key_bindings.add(Keys.Left, eager=True)
        def go_back(event):
            event.app.exit(result=BACK)
    answer = question.ask()
    if answer is None:  # Ctrl+C
        sys.exit(0)
    return answer


def choose_mode(db_path, default=None, back=False):
    """Online Wiktionary or the offline database. Returns "online" or "offline"."""
    label = "Offline  look words up in your local database"
    disabled = None
    if os.path.exists(db_path):
        from ..dictionary import offline as offline_db
        try:
            names = [offline_db.language_name(c) for c in offline_db.languages(db_path)]
            label = f"Offline  local database: {', '.join(names)} (other languages online)"
        except Exception:  # e.g. a damaged file: let chat.py report it if it's chosen
            pass
    else:
        disabled = "no languages downloaded yet: use /download es in the chat"
    offline = questionary.Choice(label, value="offline", disabled=disabled)
    choices = [questionary.Choice("Online   look words up on en.wiktionary.org", value="online"),
               offline]
    return _select("Mode", choices, default, back)


def choose_provider(providers, default=None, back=False):
    """`providers` maps name -> (API key variable or None, default model)."""
    labels = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini",
              "openrouter": "OpenRouter", "local": "Local models"}
    notes = {"openrouter": "free models available",
             "local": "on this computer: Ollama, LM Studio, llama.cpp, ..."}
    width = max(len(labels.get(name, name)) for name in providers) + 2
    choices = []
    for name, (env, model) in providers.items():
        label = f"{labels.get(name, name):<{width}}"
        if env:
            label += model
        if name in notes:
            label += ("  " if env else "") + notes[name]
        if env:
            if os.environ.get(env):
                label += f"  (key found in {env})"
        choices.append(questionary.Choice(label, value=name))
    return _select("Provider", choices, default, back)


class ModelGroup(NamedTuple):
    """A section of the model menu, e.g. one local server and its models."""
    title: str
    models: list  # model IDs or (label, value) pairs
    problem: str = None  # shown greyed out instead, e.g. "server not running"
    hint: str = None  # what to do about the problem


def choose_model(models, default=None, back=False):
    """Pick a model. Each entry is a model ID, a (label, value) pair or a ModelGroup."""
    choices, values = [], []

    def add(model):
        label, value = model if isinstance(model, tuple) else (model, model)
        choices.append(questionary.Choice(label, value=value))
        values.append(value)

    for entry in models:
        if isinstance(entry, ModelGroup):
            choices.append(questionary.Separator(f"── {entry.title}"))
            if entry.problem:
                choices.append(questionary.Choice(entry.problem, disabled=entry.hint or True))
            for model in entry.models:
                add(model)
        else:
            add(entry)
    return _select("Model", choices, default if default in values else None, back)


def setup(db_path, providers, list_models, sign_in_choices, offline=None, provider=None,
          model=None, check_model=None):
    """Ask for whatever wasn't given on the command line, with ← going back a menu.

    `list_models(provider, sign_in)` returns the choices for the model menu (an empty list skips
    it, so the provider's default model is used), or an error message as a string.
    `sign_in_choices(provider)` returns (label, value) pairs for how to sign in, or [].
    Returns (offline DB path or None, provider, model or None for the provider's default,
    sign-in choice or None).
    """
    answers = {"mode": None if offline is None else "offline", "provider": provider,
               "model": model, "sign_in": None}
    steps = [name for name in ("mode", "provider", "sign_in", "model") if answers[name] is None]
    shown = []  # steps whose menu was shown, so ← knows where to go
    i = 0
    while i < len(steps):
        step, back = steps[i], bool(shown)
        if step == "mode":
            answer = choose_mode(db_path, answers["mode"], back)
        elif step == "provider":
            answer = choose_provider(providers, answers["provider"], back)
        elif step == "sign_in":
            choices = sign_in_choices(answers["provider"])
            if not choices:
                answers["sign_in"] = None
                i += 1
                continue
            answer = _select("Sign in", [questionary.Choice(label, value=value)
                                         for label, value in choices],
                             answers["sign_in"], back)
        else:
            models = list_models(answers["provider"], answers["sign_in"])
            if isinstance(models, str):
                console.print(Text(models, style="red"))
                if not shown:  # --provider was given, so there's no menu to go back to
                    sys.exit(1)
                answer = BACK
            elif not models:
                answers["model"] = None  # no menu: use the provider's default model
                i += 1
                continue
            else:
                answer = choose_model(models, answers["model"], back)
                if answer != BACK and check_model:
                    problem = check_model(answers["provider"], answer)
                    if problem:
                        console.print(Text(problem, style="red"))
                        continue
        if answer == BACK:
            i = shown.pop()
            continue
        answers[step] = answer
        shown.append(i)
        i += 1
    db = offline or (db_path if answers["mode"] == "offline" else None)
    return db, answers["provider"], answers["model"], answers["sign_in"]


def welcome(provider, model, mode, note=None):
    """Clear the screen and show the Anki logo with the session details, centered."""
    console.clear()
    star = Text(STAR, style="bold #ffffff", justify="left")
    card = Panel(Align.center(star), box=box.ROUNDED, style="on #2f6db5",
                 border_style="#a8c8f0", width=32, padding=(1, 2))
    title = Text("wikt2anki", style="bold #4a90e2", justify="center")
    details = Text(f"{provider} · {model} · {mode}", style="#a0a0a0", justify="center")
    if note:
        details.append(f"\n{note}", style="#808080")
    hints = Text("Ask for words, e.g. \"20 French kitchen words\".\n"
                 "/help for commands · /save deck.apkg to save · quit to exit",
                 style="#808080", justify="center")
    console.print()
    console.print(Align.center(Group(Align.center(card), Text(), title, details, Text(), hints)))
    console.print()
