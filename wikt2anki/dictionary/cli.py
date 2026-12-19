"""The `dictionary` command: download, update and check the offline dictionary.

    python run.py dictionary languages              # what's installed, and is it up to date?
    python run.py dictionary download es Galician   # add languages from kaikki.org
    python run.py dictionary update [es fr | app]   # newer data, or a newer wikt2anki
    python run.py dictionary lookup pomme --lang fr # check a word
    python run.py dictionary build FILE --lang fr   # build from a file you downloaded yourself

Files come from https://kaikki.org/dictionary/ (one per language, or rawdata.html for all).
"""

import argparse
import sqlite3
import sys
import zlib

from ..paths import DEFAULT_DB, prepare_default_db
from . import editions, offline


def main():
    try:
        _main()
    except (OSError, EOFError, ValueError, sqlite3.Error, zlib.error, OverflowError) as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        sys.exit(130)


def _main():
    p = argparse.ArgumentParser(description="The offline dictionary: Wiktionary data from kaikki.org.")
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="build the lookup database from a kaikki.org .jsonl or .jsonl.gz file")
    b.add_argument("dump", help="path to the kaikki.org download")
    b.add_argument("-l", "--lang", action="append",
                   help="language code to include (repeatable, e.g. --lang fr --lang en); default: all")
    b.add_argument("--defs", default="en",
                   help="language of the definitions / Wiktionary edition (default: en)")
    b.add_argument("--db", default=DEFAULT_DB, help="database to write (default: data/wiktionary.db)")
    q = sub.add_parser("lookup", help="print a word's definitions from the database")
    q.add_argument("word")
    q.add_argument("-l", "--lang", default="en")
    q.add_argument("--defs", default="en",
                   help="language of the definitions / Wiktionary edition (default: en)")
    q.add_argument("-n", "--max-defs", type=int, default=5)
    q.add_argument("--db", default=DEFAULT_DB)
    s = sub.add_parser("languages", help="show downloaded languages and whether kaikki.org "
                                         "has newer data")
    d = sub.add_parser("download", help="download languages from kaikki.org and add them, "
                                        "e.g. download es Galician  or  download en --defs fr")
    d.add_argument("languages", nargs="+", help="language codes or names")
    d.add_argument("--defs", default="en",
                   help="language of the definitions / Wiktionary edition (default: en)")
    u = sub.add_parser("update", help="update downloaded languages (all by default), or "
                                      "'update app' to update wikt2anki from GitHub")
    u.add_argument("languages", nargs="*", help="language codes or names, or 'app'")
    u.add_argument("--defs", default=None,
                   help="update only languages with this definition language")
    for cmd in (s, d, u):
        cmd.add_argument("--db", default=DEFAULT_DB)
    args = p.parse_args()
    if args.command == "update" and args.languages == ["app"]:
        from .. import app_update
        app_update.update_app()
        return
    if args.command == "lookup" and args.max_defs <= 0:
        p.error("--max-defs must be positive")
    prepare_default_db(args.db, getattr(args, "dump", None))

    if args.command in ("languages", "download", "update"):
        from . import downloads  # needs rich, which only these commands use
        if args.command == "languages":
            success = downloads.show_languages(args.db)
        elif args.command == "download":
            def_lang = editions.normalize_def_lang(args.defs)
            success = (downloads.download_languages(args.languages, args.db)
                       if def_lang == "en"
                       else downloads.download_languages(args.languages, args.db, def_lang=def_lang))
        else:
            success = (downloads.update_languages(args.languages, args.db)
                       if args.defs is None
                       else downloads.update_languages(args.languages, args.db,
                                                       def_lang=editions.normalize_def_lang(args.defs)))
        if success is False:
            sys.exit(1)
        return

    if args.command == "build":
        if not args.lang:
            print("No --lang given: including every language. This takes much longer and makes "
                  "a much bigger database.", file=sys.stderr)
        def_lang = editions.normalize_def_lang(args.defs)
        kept, counts = (offline.build(args.dump, args.db, args.lang)
                        if def_lang == "en"
                        else offline.build(args.dump, args.db, args.lang, def_lang=def_lang))
        print(f"Saved {kept:,} entries to {args.db}: "
              + ", ".join(f"{code} {n:,}" for code, n in counts))
    else:
        def_lang = editions.normalize_def_lang(args.defs)
        defs = (offline.fetch_definitions(args.word, args.lang, args.max_defs, db_path=args.db)
                if def_lang == "en"
                else offline.fetch_definitions(args.word, args.lang, args.max_defs,
                                               db_path=args.db, def_lang=def_lang))
        if not defs:
            extra = "" if def_lang == "en" else f" (defs: '{def_lang}')"
            sys.exit(f"No '{args.lang}' entry{extra} for {args.word!r} in {args.db}.")
        for pos, gloss, exs in defs:
            print(f"{pos}: {gloss}")
            for e in exs:
                print(f"    “{e}”")


if __name__ == "__main__":
    main()
