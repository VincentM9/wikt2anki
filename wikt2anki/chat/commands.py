"""The /commands typed in the chat. They don't use the AI, so they're instant and free."""

import os
import re
import sqlite3
from dataclasses import replace
from pathlib import Path

import requests

from .. import anki_connect
from ..paths import DEFAULT_DB
from ..wordlist import read_words, unique_words
from . import tools, transcript
from .known import vocabulary

HELP = """Commands (these don't use the AI, so they're instant and free):
  /add WORDS      look up words and add them:  /add es: hola, gracias, buenos días
  /card FRONT | BACK  add a custom card:  /card es: buenos días | good morning
  /add-file FILE  add words from a text file (one per line, # starts a comment)
  /remove-file FILE  remove words from a text file; e.g. /remove-file es: words.txt
  /remove WORDS   remove words:  /remove hola, gracias   (or /remove es: hola)
  /mine LANG: SRC mine vocabulary from subtitles, text, books, audio, or URLs
  /known [WORDS]  list or mark known words: /known es: casa, perro
  /known sync LANG: [deck "NAME"] [field NAME] [mature|reviewed]  sync known words from Anki
  /next LANG: [N] suggest the N most frequent unknown words (default 20)
  /unlearn WORDS  remove from the known list: /unlearn es: casa
  /list           show the words in the deck
  /undo, /redo    undo or redo the last deck edit (up to 20 steps this session)
  /preview [WORD] show the card (add --reverse to preview definition → word)
  /keep WORD N    choose meanings: /keep es: banco 2,3   or   /keep es: banco all
  /cloze WORD     choose a sentence and text to hide in an extra .apkg card
  /pronounce WORD add Spanish IPA and an available recording to the answer
  /save FILE      save as .apkg or .tsv; /save --reverse FILE.apkg adds reverse cards
  /send [DECK]    send to running Anki via AnkiConnect (/send --reverse NAME for reverse cards)
  /languages      show downloaded dictionary languages and whether they're up to date
  /download LANG [--defs DEF]  download a language for offline lookups:  /download en --defs fr
  /downloads [ask|auto]  show download mode/files, or skip approval for this session
  /update [LANG]  update all downloaded languages, or only some:  /update es fr
  /update app     update wikt2anki itself from GitHub
  /history        list previous chats and their opening messages
  /log            show the path to this chat transcript
  /clear          erase this chat's context and saved history and keep the deck{ai_commands}
  /help           show this help
  quit            exit
Separate words with commas (or spaces, if there are no phrases). Start with a language
code and a colon, such as es: or fr:, to choose the language. Otherwise /add uses the
language of the last lookup (currently {lang})."""

AI_COMMANDS = """
  /continue [LOG] continue the latest chat or a filename from /history
  /autocompact    show the trigger or set it with a percentage, off, or default
  /auto [on|off]  keep going on multi-step tasks without asking to continue (default: off)"""


def split_language(arg):
    match = re.match(r"([a-z]{2,3}(?:-[a-z]+)?):\s*(.*)", arg.strip(), re.S)
    return match.groups() if match else (None, arg.strip())


def split_command_words(arg, *, allow_file=False):
    """Read words from a list or a file, with an optional language prefix."""
    lang, arg = split_language(arg)
    if allow_file:
        words = read_words(arg.strip())
    else:
        words = arg.split(",") if "," in arg else arg.split()
    return lang, unique_words(words)


def run_data_command(name, args):
    """/languages, /download and /update. Returns False: they never change the deck."""
    from ..dictionary import downloads, editions  # needs rich, so only load it when it's used
    db = tools.offline_db or DEFAULT_DB
    if name == "/languages":
        downloads.show_languages(db)
    elif name == "/download":
        try:
            langs, def_lang = editions.parse_defs_flag(args)
        except ValueError as e:
            print(e)
            return False
        if not langs:
            print("Usage: /download es  or  /download en --defs fr")
            return False
        if def_lang == "en":
            downloads.download_languages(langs, db)
        else:
            downloads.download_languages(langs, db, def_lang=def_lang)
        if not tools.offline_db and os.path.exists(db):
            print("You're in online mode, so lookups still use online Wiktionary. Choose "
                  "Offline mode (or --offline) next time to use the downloaded data.")
    elif args == ["app"]:
        from .. import app_update
        if app_update.update_app():
            print("Your current deck is still in memory: save it before restarting.")
    else:
        try:
            langs, def_lang = editions.parse_defs_flag(args, default=None)
        except ValueError as e:
            print(e)
            return False
        if def_lang is None:
            downloads.update_languages(langs, db)
        else:
            downloads.update_languages(langs, db, def_lang=def_lang)
    return False


def find_card(target):
    if not tools.cards:
        print("The deck is empty.")
        return None
    if not target:
        return next(reversed(tools.cards))
    lang, word = split_language(target)
    matches = [key for key in tools.cards if key[0] == word and (not lang or key[1] == lang)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        print("Specify a language: " + " or ".join(f"{lang}: {word}" for word, lang in matches))
    else:
        print(f"No card for {target!r}. Use /list to see the deck.")
    return None


def keep_senses(arg):
    choice = re.fullmatch(r"(.+?)\s+(all|[0-9]+(?:\s*,\s*[0-9]+)*)", arg.strip())
    if not choice:
        print("Usage: /keep [lang:] word 2,3  or  /keep [lang:] word all")
        return False
    target, selection = choice.groups()
    key = find_card(target)
    if key is None:
        return False
    entry = tools.cards[key]
    numbers = tuple(range(1, len(entry.definitions) + 1))
    selected = numbers
    if selection != "all":
        requested = {n.strip() for n in selection.split(",")}
        selected = tuple(n for n in numbers if str(n) in requested)
        if len(selected) != len(requested):
            print(f"Choose meaning numbers from 1 to {len(numbers)}.")
            return False
    updated = replace(entry, selected=() if selected == numbers else selected)
    word, lang = key
    print(f"Keeping meanings {', '.join(map(str, selected))} for {word} ({lang}).")
    if updated == entry:
        return False
    tools.cards[key] = updated
    tools.unsaved = True
    tools.checkpoint([key])
    return True


def preview_card(arg):
    flag, _, target = arg.strip().partition(" ")
    reverse = flag == "--reverse"
    key = find_card(target.strip() if reverse else arg.strip())
    if key is None:
        return
    entry = tools.cards[key]
    word, lang = key
    if reverse:
        print("Front:")
        for pos, gloss, _ in entry.included_definitions():
            print(f"  ({pos}) {gloss}")
        print(f"Back: {word} ({lang})")
    else:
        print(f"Front: {word} ({lang})\nBack:")
    example_numbers = {text: n for n, text in enumerate(entry.examples(), 1)}
    for n, (pos, gloss, examples) in enumerate(entry.definitions, 1):
        if not entry.selected or n in entry.selected:
            print(f"  {n}. ({pos}) {gloss}")
            for example in examples:
                print(f"     Example {example_numbers[example]}. “{example}”")
    if entry.selected:
        print("Excluded meanings:")
        for n, (pos, gloss, _) in enumerate(entry.definitions, 1):
            if n not in entry.selected:
                print(f"  {n}. ({pos}) {gloss}")
    if entry.context:
        cue = entry.context
        meta = " · ".join(filter(None, (cue.filename, cue.timestamp, cue.url)))
        sound = f" [sound:{cue.media}]" if cue.media else ""
        print(f"Context (example {example_numbers[cue.text]}): {cue.text}\n  {meta}{sound}")
    for cloze in entry.clozes:
        print(f"Cloze: {cloze.question()}")
    if entry.pronunciation:
        sound = entry.pronunciation
        print(f"Pronunciation: {sound.ipa} {sound.region} {sound.recording}".strip())
    print(f"Source: {entry.source}")


def run_command(text, *, commands_only=False):
    """Handle a /command typed by the user. Returns True if it changed the deck."""
    name, _, arg = text.partition(" ")
    if name == "/help":
        print(HELP.format(lang=tools.last_lang, ai_commands="" if commands_only else AI_COMMANDS))
    elif name == "/log":
        print(transcript.location())
    elif name == "/list":
        print(tools.list_words.call({"limit": 0}))
    elif name == "/card":
        lang, pair = split_language(arg)
        front, _, back = pair.partition("|")
        if not front.strip() or not back.strip():
            print("Usage: /card [lang:] front | back")
            return False
        before = len(tools.cards)
        print(tools.add_custom_cards([{"front": front, "back": back}], lang or tools.last_lang))
        return len(tools.cards) != before
    elif name == "/auto":
        configure_auto(arg)
    elif name == "/downloads":
        configure_downloads(arg)
    elif name == "/preview":
        preview_card(arg)
    elif name == "/keep":
        return keep_senses(arg)
    elif name == "/cloze":
        from .cloze import add_cloze
        key = find_card(arg.strip())
        return add_cloze(key) if key else False
    elif name == "/pronounce":
        return add_pronunciation(arg)
    elif name == "/known" and re.match(r"^sync(?:\s+|$)", arg.strip()):
        from .. import anki_known
        return anki_known.run_sync_command(arg.strip()[4:].strip())
    elif name == "/next":
        from .. import anki_known
        return anki_known.run_next_command(arg)
    elif name in ("/known", "/unlearn"):
        lang, words = split_command_words(arg, allow_file=False)
        lang = lang or tools.last_lang
        try:
            known = vocabulary(lang, words, remove=name == "/unlearn")
            summary = str(len(known)) if words else ", ".join(known.values()) or "none"
            print(f"Known words ({lang}): {summary}")
        except (sqlite3.Error, OSError) as e:
            print(f"Couldn't access the known-word list: {e}")
    elif name == "/mine":
        from .mining import mine
        lang, source = split_language(arg)
        return mine(lang or tools.last_lang, source)
    elif name == "/save":
        flag, _, rest = arg.strip().partition(" ")
        reverse = flag == "--reverse"
        filename = rest.strip() if reverse else arg.strip()
        if not filename:
            print("Usage: /save filename.apkg or /save filename.tsv")
            return False
        if reverse and not filename.endswith(".apkg"):
            print("Reverse cards require an .apkg file.")
            return False
        try:
            print(tools.save_deck.call({"filename": filename, "reverse": reverse}))
        except Exception as e:
            print(f"Save failed: {e}. Your deck is still in memory.")
    elif name == "/send":
        send_to_anki(arg)
    elif name in ("/languages", "/download", "/update"):
        return run_data_command(name, arg.split())
    elif name in ("/add", "/remove", "/add-file", "/remove-file"):
        try:
            lang, words = split_command_words(arg, allow_file=name.endswith("-file"))
        except (OSError, ValueError) as e:
            print(f"Couldn't read the word list: {e}")
            return False
        if not words:
            print(f"Usage: {name} word, word, ...  (see /help)")
            return False
        before = dict(tools.cards)
        if name in ("/remove", "/remove-file"):
            print(tools.remove_words.call({"words": words, "lang": lang or ""}))
            return tools.cards != before
        try:
            tools.lookup_words.call({"words": words, "lang": lang or tools.last_lang,
                                     "include_known": True})
        except KeyboardInterrupt:
            print(f"\n(stopped, {len(tools.cards) - len(before)} word(s) added so far)")
            return tools.cards != before
        found = len(tools.cards) - len(before)
        print(f"Added {found} of {len(words)} word(s). Deck now has {len(tools.cards)} word(s).")
        return tools.cards != before
    else:
        print(f"Unknown command {name}. Type /help for the list.")
    return False


def send_to_anki(arg):
    raw = arg.strip()
    if raw == "--reverse":
        reverse, deck_name = True, "Wiktionary Vocabulary"
    else:
        flag, _, rest = raw.partition(" ")
        reverse = flag == "--reverse"
        deck_name = (rest.strip() if reverse else raw) or "Wiktionary Vocabulary"
    if not tools.cards:
        print("Not sent: the deck is empty.")
        return
    from ..dictionary import editions
    rows = [
        (word, entry.back_html(), entry.source, lang)
        if (dl := editions.source_def_lang(entry.source)) == "en"
        else (word, entry.back_html(), entry.source, lang, dl)
        for (word, lang), entry in tools.cards.items()
    ]
    sounds = {key: entry.pronunciation for key, entry in tools.cards.items() if entry.pronunciation}
    media_dir = os.path.join(tools.DATA_DIR, "pronunciation")
    context_media = {entry.context.media for entry in tools.cards.values() if entry.context and entry.context.media}
    context_media_dir = os.path.join(tools.DATA_DIR, "mined-audio")
    try:
        result = anki_connect.send_cards(
            rows, deck_name, reverse, tools.legacy_guid_lang,
            pronunciations=sounds, media_dir=media_dir,
            context_media=context_media, context_media_dir=context_media_dir,
        )
    except anki_connect.AnkiConnectError as e:
        print(f"Send failed: {e}. Your deck is still in memory.")
        return
    print(anki_connect.format_result(result, deck_name))
    if not result.failed:
        tools.unsaved = False
        tools.last_export = tools.cards.copy()
        tools.checkpoint()


def configure_auto(arg):
    from . import providers
    value = arg.strip().lower()
    if value in ("on", "true", "yes"):
        providers.auto_continue = True
    elif value in ("off", "false", "no"):
        providers.auto_continue = False
    elif value:
        print("Usage: /auto [on|off]")
        return
    state = "on" if providers.auto_continue else "off"
    print(f"Auto-continue is {state}."
          + ("" if providers.auto_continue else " Use /auto on to resume automatic continuation."))


def configure_downloads(arg):
    from ..web import downloads as web_downloads, sandbox as web_sandbox

    store = tools.get_downloads()
    value = arg.strip().lower()
    if value == "auto":
        store.auto_approve = True
        print("Downloads approval: auto (for this session only).")
        return
    if value == "ask":
        store.auto_approve = False
        print("Downloads approval: ask before every download.")
        return
    if value:
        print("Usage: /downloads [ask|auto]")
        return
    print(web_sandbox.format_status())
    mode = "auto" if store.auto_approve else "ask"
    print(f"Downloads approval: {mode}")
    if not store.records:
        print("No downloads this session.")
        return
    for rec in store.records.values():
        size = web_downloads.format_size(rec.size_bytes)
        print(f"  {rec.id}  {rec.kind:<9}  {size:>10}  {rec.url}")


def add_pronunciation(arg):
    from ..dictionary.pronunciation import resolve, variants
    from .cloze import select
    key = find_card(arg.strip())
    if not key:
        return False
    if key[1] != "es":
        print("Pronunciation is available for Spanish cards.")
        return False
    folder = Path(tools.DATA_DIR, "pronunciation")
    try:
        choices = variants(key[0], folder)
        if not choices:
            print("No Spanish pronunciation found.")
            return False
        labels = [" · ".join(filter(None, (c["ipa"], c["region"], c["audio"]))) for c in choices]
        index = 0 if len(choices) == 1 else select(labels, "Choose a pronunciation: ")
        if index is None:
            return False
        sound = resolve(choices[index], folder)
    except (KeyboardInterrupt, EOFError):
        return False
    except (requests.RequestException, OSError, ValueError, KeyError, IndexError) as e:
        print(f"Couldn't add pronunciation: {e}")
        return False
    if tools.cards[key].pronunciation == sound:
        print("This pronunciation is already on the card.")
        return False
    tools.cards[key] = replace(tools.cards[key], pronunciation=sound)
    tools.unsaved = True
    tools.checkpoint([key])
    print(f"Added pronunciation: {labels[index]}")
    return True
