"""python -m wikt2anki <command> [options]  (python run.py <command> does the same in .venv)

    chat         chat with an AI that picks words and builds the deck
    gui          open the standalone desktop GUI
    deck         look up a list of words and write a deck
    dictionary   the offline dictionary: download, update, build, lookup, languages
    addon        build the Anki add-on package (dist/wikt2anki.ankiaddon)
"""

import importlib
import sys

COMMANDS = {
    "chat": "wikt2anki.chat.app",
    "gui": "wikt2anki.gui.app",
    "deck": "wikt2anki.deck",
    "dictionary": "wikt2anki.dictionary.cli",
    "addon": "wikt2anki.addon_build",
}
# The script names from before the code moved into this package.
ALIASES = {"chat.py": "chat", "make_deck.py": "deck", "offline.py": "dictionary"}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    command = ALIASES.get(argv[0], argv[0]) if argv else None
    if command not in COMMANDS:
        print(__doc__.strip(), file=sys.stderr)
        return 0 if command in (None, "-h", "--help", "help") else 2
    sys.argv = [f"run.py {command}", *argv[1:]]  # so --help shows how to run it
    module = importlib.import_module(COMMANDS[command])
    if command == "dictionary":
        from .app_update import exit_on_failure
        token = exit_on_failure.set(True)
        try:
            module.main()
        finally:
            exit_on_failure.reset(token)
    else:
        module.main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
