"""The `deck` command: look up a list of words and write an Anki deck, without the AI.

Usage:
    python run.py deck hello world serendipity -o words.apkg
    python run.py deck -f words.txt --lang fr --deck "French vocab"
    python run.py deck -f words.txt --tsv words.tsv      # plain-text import file instead
    python run.py deck -f words.txt --lang fr --offline  # no internet; see `dictionary`
"""

import argparse
import math
import os
import sqlite3
import sys
from contextlib import closing, nullcontext
from itertools import chain
from pathlib import Path
from urllib.parse import quote

import requests

from . import anki_connect
from .cards import format_back, write_apkg, write_tsv
from .dictionary import editions, offline
from .dictionary.wiktionary import (
    DEFAULT_DELAY, DEFAULT_WORKERS, MAX_WORKERS, fetch_definitions, fetch_many,
)
from .paths import DEFAULT_DB, prepare_default_db
from .wordlist import read_words, unique_words


def main():
    p = argparse.ArgumentParser(description="Make Anki flashcards from Wiktionary definitions.")
    p.add_argument("words", nargs="*", help="words to look up")
    p.add_argument("-f", "--file", help="text file with one word per line")
    p.add_argument("-l", "--lang", default="en",
                   help="language code of the words' entries, e.g. en, fr, de, es, ja (default: en)")
    p.add_argument("--wiki", default="en",
                   help="which Wiktionary to query, i.e. the language of the definitions (default: en)")
    p.add_argument("--defs", default=None,
                   help="language of the definitions, e.g. fr, de, es (offline only for non-English)")
    p.add_argument("-d", "--deck", default="Wiktionary Vocabulary", help="Anki deck name")
    output = p.add_mutually_exclusive_group()
    output.add_argument("-o", "--out", default="wiktionary.apkg", help="output .apkg path")
    output.add_argument("--tsv", help="write a tab-separated text file for Anki's File > Import instead")
    output.add_argument("--anki", action="store_true",
                        help="send cards straight to a running Anki desktop via AnkiConnect")
    p.add_argument("-n", "--max-defs", type=int, default=3, help="max definitions per word")
    p.add_argument("--no-examples", action="store_true", help="omit usage examples")
    p.add_argument("--no-follow-forms", action="store_true",
                   help="don't follow inflected-form definitions to their dictionary form")
    p.add_argument("--reverse", action="store_true", help="also make definition -> word cards")
    p.add_argument("--legacy-guid-lang", default="en",
                   help="language that keeps pre-multilingual note IDs for this deck (default: en)")
    p.add_argument("--delay", type=float, default=DEFAULT_DELAY,
                   help=f"minimum seconds between request starts across all workers (default: {DEFAULT_DELAY})")
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                   help=f"concurrent online lookups, 1 to {MAX_WORKERS} (default: {DEFAULT_WORKERS})")
    p.add_argument("--offline", nargs="?", const=DEFAULT_DB, metavar="DB",
                   help="look words up in the offline dictionary instead of online "
                        "(default DB: data/wiktionary.db)")
    args = p.parse_args()
    if args.max_defs < 1:
        p.error("--max-defs must be positive")
    if not math.isfinite(args.delay) or args.delay < 0:
        p.error("--delay must be finite and non-negative")
    if not 1 <= args.workers <= MAX_WORKERS:
        p.error(f"--workers must be between 1 and {MAX_WORKERS}")
    if args.tsv is not None and args.reverse:
        p.error("--reverse requires APKG output, not --tsv")
    try:
        _export(p, args)
    except KeyboardInterrupt:
        message = "Stopped. Nothing was sent to Anki." if args.anki else "Stopped. No file was written."
        print(message, file=sys.stderr)
        sys.exit(130)
    except anki_connect.AnkiConnectError as exc:
        sys.exit(str(exc))
    except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
        sys.exit(f"Deck export failed: {exc}")


def _export(p, args):
    if not args.anki:
        output = Path(args.tsv if args.tsv is not None else args.out).resolve()
        for source in (args.file, args.offline):
            if source and output == Path(source).resolve():
                p.error(f"Choose a different output path: {source} is an input file.")
    prepare_default_db(args.offline, args.file)
    if args.offline and not os.path.exists(args.offline):
        p.error(f"{args.offline} not found. Download a language first: "
                "python run.py dictionary download es")

    def_lang = editions.normalize_def_lang(args.defs if args.defs is not None else args.wiki)
    if not args.offline and def_lang != "en":
        p.error(editions.missing_edition_message(args.lang, def_lang))
    if args.offline and def_lang != "en" and args.lang not in offline.languages(args.offline, def_lang=def_lang):
        p.error(editions.offline_missing_message(args.lang, def_lang))

    words = unique_words(chain(args.words, read_words(args.file) if args.file else ()))
    if not words:
        p.error("give some words or --file")

    if args.anki:
        anki_connect.check_connection()

    cards, missing = [], []
    results = (None if args.offline else
               fetch_many(
                   words,
                   lambda word, session: (
                       fetch_definitions(
                           word, args.lang, def_lang, args.max_defs, not args.no_examples, session,
                           follow_forms=False)
                       if args.no_follow_forms else
                       fetch_definitions(
                           word, args.lang, def_lang, args.max_defs, not args.no_examples, session)
                   ),
                   delay=args.delay,
                   workers=args.workers,
               ))
    with closing(results) if results is not None else nullcontext():
        for i, word in enumerate(words, 1):
            error = None
            if args.offline:
                try:
                    kwargs = {} if def_lang == "en" else {"def_lang": def_lang}
                    if args.no_follow_forms:
                        defs = offline.fetch_definitions(
                            word, args.lang, args.max_defs, not args.no_examples, args.offline,
                            follow_forms=False, **kwargs)
                    else:
                        defs = offline.fetch_definitions(
                            word, args.lang, args.max_defs, not args.no_examples, args.offline,
                            **kwargs)
                except requests.RequestException as e:
                    defs, error = None, e
            else:
                _, defs, error = next(results)
            if error is not None:
                print(f"[{i}/{len(words)}] {word}: error ({error})", file=sys.stderr)
                missing.append(word)
                continue
            if defs:
                source = editions.wiktionary_source(word, def_lang)
                row = ((word, format_back(defs), source, args.lang) if def_lang == "en"
                       else (word, format_back(defs), source, args.lang, def_lang))
                cards.append(row)
                print(f"[{i}/{len(words)}] {word}: {len(defs)} definition(s)")
            else:
                print(f"[{i}/{len(words)}] {word}: no '{args.lang}' entry found", file=sys.stderr)
                missing.append(word)

    if not cards:
        sys.exit("No cards made.")
    failed = False
    if args.anki:
        result = anki_connect.send_cards(cards, args.deck, args.reverse, args.legacy_guid_lang)
        print(anki_connect.format_result(result, args.deck))
        failed = bool(result.failed)
    elif args.tsv is not None:
        write_tsv(cards, args.tsv)
        print(f"Wrote {len(cards)} cards to {args.tsv}")
    else:
        write_apkg(cards, args.deck, args.out, args.reverse, args.legacy_guid_lang)
        count = len(cards) * (2 if args.reverse else 1)
        print(f"Wrote {count} cards to {args.out} (deck '{args.deck}')")
    if missing:
        print("Not found: " + ", ".join(missing), file=sys.stderr)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
