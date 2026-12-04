"""The `deck` command: look up a list of words and write an Anki deck, without the AI.

Usage:
    python run.py deck hello world serendipity -o words.apkg
    python run.py deck -f words.txt --lang fr --deck "French vocab"
    python run.py deck -f words.txt --tsv words.tsv      # plain-text import file instead
    python run.py deck -f words.txt --lang fr --offline  # no internet; see `dictionary`
"""

import argparse
import os
import sys
import time
from urllib.parse import quote

import requests

from .cards import format_back, write_apkg, write_tsv
from .dictionary import offline
from .dictionary.wiktionary import fetch_definitions
from .paths import DEFAULT_DB, prepare_default_db


def main():
    p = argparse.ArgumentParser(description="Make Anki flashcards from Wiktionary definitions.")
    p.add_argument("words", nargs="*", help="words to look up")
    p.add_argument("-f", "--file", help="text file with one word per line")
    p.add_argument("-l", "--lang", default="en",
                   help="language code of the words' entries, e.g. en, fr, de, es, ja (default: en)")
    p.add_argument("--wiki", default="en",
                   help="which Wiktionary to query, i.e. the language of the definitions (default: en)")
    p.add_argument("-d", "--deck", default="Wiktionary Vocabulary", help="Anki deck name")
    p.add_argument("-o", "--out", default="wiktionary.apkg", help="output .apkg path")
    p.add_argument("--tsv", help="write a tab-separated text file for Anki's File > Import instead")
    p.add_argument("-n", "--max-defs", type=int, default=3, help="max definitions per word")
    p.add_argument("--no-examples", action="store_true", help="omit usage examples")
    p.add_argument("--reverse", action="store_true", help="also make definition -> word cards")
    p.add_argument("--legacy-guid-lang", default="en",
                   help="language that keeps pre-multilingual note IDs for this deck (default: en)")
    p.add_argument("--delay", type=float, default=0.5, help="seconds between requests")
    p.add_argument("--offline", nargs="?", const=DEFAULT_DB, metavar="DB",
                   help="look words up in the offline dictionary instead of online "
                        "(default DB: data/wiktionary.db)")
    args = p.parse_args()
    prepare_default_db(args.offline, args.file)
    if args.offline and not os.path.exists(args.offline):
        p.error(f"{args.offline} not found. Download a language first: "
                "python run.py dictionary download es")

    words = list(args.words)
    if args.file:
        with open(args.file, encoding="utf-8") as f:
            words += [line.strip() for line in f if line.strip() and not line.startswith("#")]
    words = list(dict.fromkeys(words))  # dedupe, keep order
    if not words:
        p.error("give some words or --file")

    session = requests.Session()
    cards, missing = [], []
    for i, word in enumerate(words, 1):
        try:
            if args.offline:
                defs = offline.fetch_definitions(word, args.lang, args.max_defs,
                                                 not args.no_examples, args.offline)
            else:
                defs = fetch_definitions(word, args.lang, args.wiki, args.max_defs,
                                         not args.no_examples, session)
        except requests.RequestException as e:
            print(f"[{i}/{len(words)}] {word}: error ({e})", file=sys.stderr)
            missing.append(word)
            continue
        if defs:
            source = f"https://{args.wiki}.wiktionary.org/wiki/{quote(word.replace(' ', '_'))}"
            cards.append((word, format_back(defs), source, args.lang))
            print(f"[{i}/{len(words)}] {word}: {len(defs)} definition(s)")
        else:
            print(f"[{i}/{len(words)}] {word}: no '{args.lang}' entry found", file=sys.stderr)
            missing.append(word)
        if not args.offline:
            time.sleep(args.delay)

    if not cards:
        sys.exit("No cards made.")
    if args.tsv:
        write_tsv(cards, args.tsv)
        print(f"Wrote {len(cards)} cards to {args.tsv}")
    else:
        write_apkg(cards, args.deck, args.out, args.reverse, args.legacy_guid_lang)
        print(f"Wrote {len(cards)} cards to {args.out} (deck '{args.deck}')")
    if missing:
        print("Not found: " + ", ".join(missing), file=sys.stderr)


if __name__ == "__main__":
    main()
