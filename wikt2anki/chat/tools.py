"""The deck being built in the chat, and the tools the AI can call to change it.

The tools are plain functions wrapped by Anthropic's @beta_tool, which turns their
signature and docstring into the tool description sent to the AI. The OpenAI-style
providers reuse those descriptions (see providers.py). /commands call them too.
"""

import os
import sys
import time
from collections import deque
from itertools import islice
from urllib.parse import quote

import requests
from anthropic import beta_tool

from .. import web
from ..cards import format_back, write_apkg, write_tsv
from ..dictionary import frequency, offline
from ..dictionary.wiktionary import fetch_definitions

WEB_PARAGRAPH = """You can search the web with web_search and read a page with read_web_page, \
for things the other tools can't answer (e.g. a word list from a textbook or a course, \
slang, where a word is used). If a page links to what you need (such as a word list \
file), read that link too. Don't use them for definitions or frequencies, and say \
which page information came from.

"""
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

For how common words are, use word_frequency and common_words (word-frequency lists \
for about 40 languages that work without internet), not your memory. common_words \
includes inflected forms and function words; look up the dictionary form instead and \
skip words that don't suit flashcards.

""" + WEB_PARAGRAPH + """\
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
        print(f"  ({offline.language_name(lang)} isn't in the offline dictionary, "
              "looking it up online)")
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


@beta_tool
def word_frequency(words: list[str], lang: str = "en") -> str:
    """How common words are in everyday use, from word-frequency lists. Works offline.

    Uses the Zipf scale: about 7 for the most common words ("the"), 5 for common ones
    ("dog"), 3 for rare ones, and 0 for words that aren't in the lists.

    Args:
        words: Words to check.
        lang: Language code, e.g. en, fr, de, es, ja.
    """
    return frequency.word_frequency(words, lang)


@beta_tool
def common_words(lang: str = "en", count: int = 50, start: int = 0) -> str:
    """The most common words of a language, most common first. Works offline.

    Includes inflected forms ("was", "dogs") and function words ("the", "of").

    Args:
        lang: Language code, e.g. en, fr, de, es, ja.
        count: How many words to return (1-200).
        start: How many of the most common words to skip, e.g. 100 for words 101-150.
    """
    return frequency.common_words(lang, count, start)


PAGE_CHARS = 8000  # local models often have small context windows


@beta_tool
def web_search(query: str, limit: int = 5) -> str:
    """Search the web. Returns each result's title, URL and an excerpt.

    Args:
        query: What to search for, in plain words.
        limit: Number of results (1-10).
    """
    print(f"  searching the web: {query}")
    try:
        results = web.search(query, limit)
    except web.WebError as e:
        return f"Search failed: {e}"
    if not results:
        return "No results."
    blocks = []
    for r in results:
        excerpt = " ".join((r["text"] or "").split())
        if len(excerpt) > 400:
            excerpt = excerpt[:399].rstrip() + "…"
        blocks.append(f"{r['title'] or '(no title)'}\n{r['url']}\n{excerpt}")
    return "\n\n".join(blocks)


@beta_tool
def read_web_page(url: str, start: int = 0) -> str:
    """Read a public web page as plain text (Markdown). Long pages come in parts.

    Args:
        url: The page's address, e.g. from web_search.
        start: Character to start from, to read the next part of a long page.
    """
    print(f"  reading {url}")
    start = max(0, start)
    end = start + PAGE_CHARS
    try:
        # Fetch past the boundary: Exa returns a prefix and can trim trailing whitespace.
        # Allow two UTF-16 units per character for pages containing supplementary characters.
        page = web.read_page(url, max_characters=2 * (end + PAGE_CHARS))
    except web.WebError as e:
        return f"Couldn't read the page: {e}"
    text = page["text"]
    part = text[start:end]
    header = f"{page['title'] or '(no title)'}\n{page['url']}\n"
    if end < len(text):
        part += f"\n\n[Call again with start={end} for more.]"
    return header + "\n" + part


DECK_TOOLS = [lookup_words, remove_words, list_words, save_deck]
WORD_TOOLS = [word_frequency, common_words]
WEB_TOOLS = [web_search, read_web_page]
TOOLS = DECK_TOOLS + WORD_TOOLS + WEB_TOOLS
