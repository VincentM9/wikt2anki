"""Arrow-key menus and the welcome screen for chat.py.

Only imported when chat.py runs in an interactive terminal, so `questionary` and
`rich` are needed for the menus but not for --no-menu, piped input or tests.
"""

import os
import sys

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
    offline = questionary.Choice(
        "Offline  look words up in your local database", value="offline")
    if not os.path.exists(db_path):
        offline.disabled = f"{db_path} not found, build it with offline.py"
    choices = [questionary.Choice("Online   look words up on en.wiktionary.org", value="online"),
               offline]
    return _select("Mode", choices, default, back)


def choose_provider(providers, default=None, back=False):
    """`providers` maps name -> (API key variable or None, default model)."""
    labels = {"claude": "Claude", "openai": "OpenAI", "gemini": "Gemini",
              "local": "Local    Ollama or another server on this computer"}
    choices = []
    for name, (env, model) in providers.items():
        label = labels.get(name, name)
        if env:
            label = f"{label:<8} {model}"
            if os.environ.get(env):
                label += f"  (key found in {env})"
        choices.append(questionary.Choice(label, value=name))
    return _select("Provider", choices, default, back)


def choose_model(models, default=None, back=False):
    """Pick one of the models a local server offers."""
    return _select("Model", models, default if default in models else None, back)


def setup(db_path, providers, list_local_models, offline=None, provider=None, model=None):
    """Ask for whatever wasn't given on the command line, with ← going back a menu.

    `list_local_models()` returns the local server's models, or None if it can't be reached.
    Returns (offline DB path or None, provider, model or None for the provider's default).
    """
    answers = {"mode": None if offline is None else "offline", "provider": provider,
               "model": model}
    steps = [name for name in ("mode", "provider", "model") if answers[name] is None]
    shown = []  # steps whose menu was shown, so ← knows where to go
    i = 0
    while i < len(steps):
        step, back = steps[i], bool(shown)
        if step == "mode":
            answer = choose_mode(db_path, answers["mode"], back)
        elif step == "provider":
            answer = choose_provider(providers, answers["provider"], back)
        elif answers["provider"] != "local":
            answers["model"] = None  # cloud providers use their default model
            i += 1
            continue
        else:
            models = list_local_models()
            if models is None:
                console.print("[red]Couldn't reach the local model server. Is it running? "
                              "(For Ollama: ollama serve)[/red]")
                if not shown:  # --provider local was given, so there's no menu to go back to
                    sys.exit(1)
                answer = BACK
            elif not models:
                i += 1  # the server lists nothing, so let chat.py use the default name
                continue
            else:
                answer = choose_model(models, answers["model"], back)
        if answer == BACK:
            i = shown.pop()
            continue
        answers[step] = answer
        shown.append(i)
        i += 1
    db = offline or (db_path if answers["mode"] == "offline" else None)
    return db, answers["provider"], answers["model"]


def welcome(provider, model, mode):
    """Clear the screen and show the Anki logo with the session details, centered."""
    console.clear()
    star = Text(STAR, style="bold #ffffff", justify="left")
    card = Panel(Align.center(star), box=box.ROUNDED, style="on #2f6db5",
                 border_style="#a8c8f0", width=32, padding=(1, 2))
    title = Text("wikt2anki", style="bold #4a90e2", justify="center")
    details = Text(f"{provider} · {model} · {mode}", style="#a0a0a0", justify="center")
    hints = Text("Ask for words, e.g. \"20 French kitchen words\".\n"
                 "/save deck.apkg to save · quit to exit",
                 style="#808080", justify="center")
    console.print()
    console.print(Align.center(Group(Align.center(card), Text(), title, details, Text(), hints)))
    console.print()
