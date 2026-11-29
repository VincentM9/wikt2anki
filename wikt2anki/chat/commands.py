"""The /commands typed in the chat. They don't use the AI, so they're instant and free."""

import os
import re

from ..paths import DEFAULT_DB
from . import tools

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
    from ..dictionary import downloads  # needs rich, so only load it when it's used
    db = tools.offline_db or DEFAULT_DB
    if name == "/languages":
        downloads.show_languages(db)
    elif name == "/download":
        if not args:
            print("Usage: /download es  (a language code or name, e.g. /download Galician)")
            return False
        downloads.download_languages(args, db)
        if not tools.offline_db and os.path.exists(db):
            print("You're in online mode, so lookups still use online Wiktionary. Choose "
                  "Offline mode (or --offline) next time to use the downloaded data.")
    elif args == ["app"]:
        from .. import app_update
        if app_update.update_app():
            print("Your current deck is still in memory: save it before restarting.")
    else:
        downloads.update_languages(args, db)
    return False


def run_command(text):
    """Handle a /command typed by the user. Returns True if it changed the deck."""
    name, _, arg = text.partition(" ")
    if name == "/help":
        print(HELP.format(lang=tools.last_lang))
    elif name == "/list":
        print(tools.list_words.call({}))
    elif name == "/save":
        if not arg.strip():
            print("Usage: /save filename.apkg or /save filename.tsv")
            return False
        try:
            print(tools.save_deck.call({"filename": arg.strip()}))
        except Exception as e:
            print(f"Save failed: {e}. Your deck is still in memory.")
    elif name in ("/languages", "/download", "/update"):
        return run_data_command(name, arg.split())
    elif name in ("/add", "/remove"):
        lang, words = split_command_words(arg)
        if not words:
            print(f"Usage: {name} word, word, ...  (see /help)")
            return False
        before = dict(tools.cards)
        if name == "/remove":
            print(tools.remove_words.call({"words": words, "lang": lang or ""}))
            return tools.cards != before
        try:
            result = tools.lookup_words.call({"words": words, "lang": lang or tools.last_lang})
        except KeyboardInterrupt:
            print(f"\n(stopped, {len(tools.cards) - len(before)} word(s) added so far)")
            return tools.cards != before
        found = sum(1 for line in result.splitlines() if ": added." in line)
        print(f"Added {found} of {len(words)} word(s). Deck now has {len(tools.cards)} word(s).")
    else:
        print(f"Unknown command {name}. Type /help for the list.")
    return False
