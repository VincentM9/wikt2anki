"""Download and update the offline dictionary's languages from kaikki.org.

kaikki.org publishes English Wiktionary as one file per word language, e.g. the Spanish
words with their English definitions. Installing a language downloads its file into
data/, adds its entries to wiktionary.db and records the file's date in the database's
`dumps` table, so the app can tell when kaikki.org has a newer one. Used by the chat
(/languages, /download, /update) and the `dictionary` command.
"""

import gzip
import json
import os
import sqlite3
import tempfile
import zlib
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote

import requests
from rich.console import Console
from rich.progress import (BarColumn, DownloadColumn, Progress, TaskProgressColumn,
                           TextColumn, TimeRemainingColumn, TransferSpeedColumn)
from rich.table import Table

from . import editions, offline

KAIKKI = "https://kaikki.org/dictionary/"
console = Console(highlight=False)
http = requests.Session()
http.headers["User-Agent"] = "wikt2anki (https://github.com/VincentM9/wikt2anki)"


# ----- Languages and remote files -------------------------------------------------------

_kaikki_names = []
_kaikki_names_by_edition = {}


def kaikki_languages(def_lang="en"):
    """Every language name kaikki.org has a page for, e.g. "Spanish" or "Anglais"."""
    def_lang = editions.normalize_def_lang(def_lang)
    base = editions.edition_url(def_lang)
    cache = _kaikki_names if def_lang == "en" else _kaikki_names_by_edition.setdefault(def_lang, [])
    if not cache:
        page = http.get(base + "alphabetical.html", timeout=30)
        page.raise_for_status()
        links = page.text.split('href="')[1:]
        names = {unquote(link.split('"', 1)[0][:-len("/index.html")])
                 for link in links if link.split('"', 1)[0].endswith("/index.html")}
        cache.extend(sorted(n for n in names if "/" not in n and n != "All languages combined"))
    return cache.copy()


def resolve(arg, db_path=offline.DEFAULT_DB, def_lang="en"):
    """Turn "es", "Spanish" or "Anglais" into (code or None, kaikki name).

    The code is None for languages we only know by name; it's read from the file later.
    """
    def_lang = editions.normalize_def_lang(def_lang)
    edition = editions.get_edition(def_lang)
    text = arg.strip()
    key = text.lower()
    for (code, dl), info in installed_pairs(db_path).items():
        if dl == def_lang and key in (code, (info["name"] or "").lower()):
            return code, info["name"] or offline.language_name(code)
    if def_lang == "en":
        if key in offline.LANGUAGE_NAMES:
            return key, offline.LANGUAGE_NAMES[key]
        for code, name in offline.LANGUAGE_NAMES.items():
            if name.lower() == key:
                return code, name
    else:
        mapped = edition.lang_names.get(key)
        if mapped:
            return key, mapped
        for code, eng_name in offline.LANGUAGE_NAMES.items():
            if eng_name.lower() == key and code in edition.lang_names:
                return code, edition.lang_names[code]
    try:
        for name in kaikki_languages(def_lang):
            if name.lower() == key:
                return None, name
    except requests.RequestException as e:
        raise LookupError(f"Couldn't reach kaikki.org to look up '{text}': {e}") from None
    hint = (f"a code such as en or a name such as {next(iter(edition.lang_names.values()), 'Anglais')}"
            if def_lang != "en" else "a code such as es or a name such as Galician")
    raise LookupError(f"Unknown language '{text}' for {edition.name} Wiktionary. Use {hint} "
                      f"(the full list is at {editions.edition_url(def_lang)}).")


def kaikki_url(name, def_lang="en"):
    return editions.kaikki_url(name, def_lang)


def remote_info(name, def_lang="en"):
    """The language file's URL, size and date on kaikki.org (one HEAD request, no download)."""
    url = kaikki_url(name, def_lang)
    reply = http.head(url, timeout=30, allow_redirects=True)
    if reply.status_code == 404:
        raise LookupError(f"kaikki.org has no download for {name}")
    reply.raise_for_status()
    try:
        size = int(reply.headers.get("Content-Length", 0))
    except (TypeError, ValueError):
        size = 0
    modified = None
    if value := reply.headers.get("Last-Modified"):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo:
                modified = date.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError):
            pass  # Malformed headers don't establish freshness.
    return {"url": url, "size": max(0, size), "modified": modified}


# ----- What's installed -----------------------------------------------------------------

def installed_pairs(db_path=offline.DEFAULT_DB):
    """(code, def_lang) -> {"name", "def_lang", "remote_modified", "installed_at", "entries", "size"}."""
    if not os.path.exists(db_path):
        return {}
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("BEGIN")
        has_entries = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'entries'").fetchone()
        if has_entries:
            if offline.has_column(db, "entries", "def_lang"):
                pairs = list(db.execute("SELECT DISTINCT lang_code, def_lang FROM entries"))
            else:
                pairs = [(c, "en") for (c,) in db.execute("SELECT DISTINCT lang_code FROM entries")]
        else:
            pairs = []
        rows = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'dumps'").fetchone():
            if offline.has_column(db, "dumps", "def_lang"):
                for r in db.execute(
                    "SELECT lang_code, def_lang, name, remote_modified, installed_at, entries, size FROM dumps"
                ):
                    rows[(r[0], r[1])] = r[2:]
            else:
                for r in db.execute(
                    "SELECT lang_code, name, remote_modified, installed_at, entries, size FROM dumps"
                ):
                    rows[(r[0], "en")] = r[1:]
    result = {}
    for code, def_lang in sorted(
        (c, dl) for c, dl in pairs if offline.valid_code(c) and offline.valid_code(dl)
    ):
        row = rows.get((code, def_lang))
        default_name = (offline.LANGUAGE_NAMES.get(code) if def_lang == "en"
                        else editions.localized_name(code, def_lang) if def_lang in editions.EDITIONS
                        else offline.LANGUAGE_NAMES.get(code))
        result[(code, def_lang)] = {
            "name": row[0] if row else default_name,
            "def_lang": def_lang,
            "remote_modified": row[1] if row else None,
            "installed_at": row[2] if row else None,
            "entries": row[3] if row else None,
            "size": row[4] if row else None,
        }
    return result


def installed(db_path=offline.DEFAULT_DB, def_lang="en"):
    """code -> info for every word language installed with `def_lang` definitions."""
    def_lang = editions.normalize_def_lang(def_lang)
    return {code: info for (code, dl), info in installed_pairs(db_path).items() if dl == def_lang}


def record(db, code, name, info, entries, def_lang="en"):
    def_lang = editions.normalize_def_lang(def_lang)
    offline.ensure_dumps_schema(db)
    db.execute(
        "INSERT OR REPLACE INTO dumps "
        "(lang_code, def_lang, name, url, remote_modified, size, installed_at, entries) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (code, def_lang, name, info["url"], info["modified"], info["size"],
         datetime.now(timezone.utc).isoformat(), entries))


def _date(value):
    try:
        date = datetime.fromisoformat(value)
        return date if date.tzinfo else None
    except (TypeError, ValueError):
        return None


def _state(info, remote):
    local, latest = _date(info["remote_modified"]), _date(remote["modified"])
    if not local or not latest:
        return "unknown"
    if latest > local or (latest == local and remote["size"] and info["size"]
                          and remote["size"] != info["size"]):
        return "outdated"
    return "current"


def check(db_path=offline.DEFAULT_DB, codes=None, def_lang=None):
    """Each installed (word_lang, def_lang) with its state: "current", "outdated", "unknown"
    (no date recorded) or "error" (couldn't reach kaikki.org), plus the remote file's info."""
    target_def = editions.normalize_def_lang(def_lang) if def_lang is not None else None
    results = []
    for (code, dl), info in installed_pairs(db_path).items():
        if target_def is not None and dl != target_def:
            continue
        if codes is not None and code not in codes:
            continue
        name = info["name"] or offline.language_name(code)
        try:
            remote = remote_info(name) if dl == "en" else remote_info(name, dl)
        except (requests.RequestException, LookupError, ValueError, OverflowError) as e:
            results.append((code, name, info, None, "error", str(e)))
            continue
        state = _state(info, remote)
        results.append((code, name, info, remote, state, None))
    return results


# ----- Showing it -----------------------------------------------------------------------

def when(iso):
    """'30 Oct 2026 (29 days ago)' for an ISO date, or 'unknown'."""
    date = _date(iso)
    if not date:
        return "unknown"
    days = (datetime.now(timezone.utc) - date).days
    age = "today" if days < 1 else "yesterday" if days == 1 else f"{days} days ago"
    return f"{date:%d %b %Y} ({age})"


def mb(size):
    return f"{size / 1e6:,.0f} MB" if size else "?"


STATES = {"current": "[green]✓ up to date[/green]",
          "outdated": "[yellow]↑ update available[/yellow]",
          "unknown": "[yellow]? date unknown[/yellow]",
          "error": "[red]couldn't check[/red]"}


def show_languages(db_path=offline.DEFAULT_DB):
    """Print a table of the installed languages and whether kaikki.org has newer data."""
    if not installed_pairs(db_path) and not installed(db_path):
        console.print("No languages downloaded yet. Get one with [bold]/download es[/bold] "
                      "(or any language name, e.g. /download Galician).")
        return
    with console.status("Checking kaikki.org for newer dictionary data ..."):
        rows = check(db_path)
    table = Table(title=f"Offline dictionary ({db_path})", title_justify="left")
    for column in ("", "Language", "Definitions", "Entries", "Your data from",
                   "Latest on kaikki.org", "Status"):
        table.add_column(column)
    for code, name, info, remote, state, error in rows:
        dl = info.get("def_lang", "en")
        def_label = f"{editions.edition_name(dl)} ({dl})"
        table.add_row("[green]●[/green]", f"{name} ({code})", def_label,
                      f"{info['entries']:,}" if info["entries"] else "",
                      when(info["remote_modified"]),
                      when(remote["modified"]) if remote else (error or "")[:40],
                      STATES[state])
    console.print(table)
    if any(r[4] in ("outdated", "unknown") for r in rows):
        console.print("Run [bold]/update[/bold] to update them all, or e.g. "
                      "[bold]/update es[/bold] for one.")
    return not any(r[4] == "error" for r in rows)


# ----- Downloading and installing -------------------------------------------------------

def _progress():
    return Progress(TextColumn("  {task.description}"), BarColumn(), TaskProgressColumn(),
                    DownloadColumn(), TransferSpeedColumn(), TimeRemainingColumn(),
                    console=console, transient=True)


def download(url, path, size=0):
    """Download `url` to `path` with a progress bar. A partial file is removed on failure."""
    with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(path))) as staging:
        part = os.path.join(staging, "download.part")
        with http.get(url, stream=True, timeout=60) as reply, _progress() as bar:
            reply.raise_for_status()
            task = bar.add_task("Downloading", total=size or None)
            with open(part, "wb") as f:
                for chunk in reply.iter_content(1 << 20):
                    f.write(chunk)
                    bar.advance(task, len(chunk))
        if size and os.path.getsize(part) != size:
            raise ValueError("Download size differs from advertised size")
        os.replace(part, path)


def language_code_in(path):
    """The lang_code of the first entry in a kaikki file."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            entry = json.loads(line)
            code = entry.get("lang_code") if isinstance(entry, dict) else None
            if offline.valid_code(code):
                return code
    raise ValueError(f"{os.path.basename(path)} has no entries with a language code")


def install(code, name, db_path=offline.DEFAULT_DB, remote=None, folder=None, def_lang="en"):
    """Download a language's kaikki file (into the database's folder unless `folder` is
    given) and (re)build its entries. Returns the code."""
    def_lang = editions.normalize_def_lang(def_lang)
    remote = remote or (remote_info(name) if def_lang == "en" else remote_info(name, def_lang))
    folder = folder or os.path.dirname(os.path.abspath(db_path))
    os.makedirs(folder, exist_ok=True)
    edition_note = "" if def_lang == "en" else f" ({editions.edition_name(def_lang)} defs)"
    console.print(f"[bold]{name}{edition_note}[/bold]: downloading {mb(remote['size'])} from "
                  f"kaikki.org (data from {when(remote['modified'])})")
    with tempfile.TemporaryDirectory(dir=folder) as stage:
        path = os.path.join(stage, "dump.jsonl.gz")
        download(remote["url"], path, remote["size"])
        code = code or language_code_in(path)
        progress = Progress(TextColumn("  {task.description}"), BarColumn(),
                            TaskProgressColumn(), TextColumn("{task.fields[kept]} entries"),
                            console=console, transient=True)
        with progress:
            task = progress.add_task("Building", total=1.0, kept="0")
            build_kwargs = {} if def_lang == "en" else {"def_lang": def_lang}
            kept, _ = offline.build(
                path, db_path, [code],
                on_built=lambda db, n: (record(db, code, name, remote, n) if def_lang == "en"
                                        else record(db, code, name, remote, n, def_lang=def_lang)),
                progress=lambda fraction, n:
                progress.update(task, completed=fraction, kept=f"{n:,}"),
                **build_kwargs)
            progress.update(task, description="Indexing")
    console.print(f"[green]✓ {name} ({code}){edition_note} installed:[/green] {kept:,} entries")
    return code


INSTALL_ERRORS = (LookupError, ValueError, OSError, EOFError, zlib.error, sqlite3.Error,
                  OverflowError, requests.RequestException)


def download_languages(args, db_path=offline.DEFAULT_DB, def_lang="en"):
    """/download: install languages that aren't installed yet. Never downloads twice."""
    def_lang = editions.normalize_def_lang(def_lang)
    try:
        editions.get_edition(def_lang)
    except LookupError as e:
        console.print(f"[red]✗ {e}[/red]")
        return False
    success = True
    update_flag = "" if def_lang == "en" else f" --defs {def_lang}"
    for arg in args:
        try:
            code, name = resolve(arg, db_path) if def_lang == "en" else resolve(arg, db_path, def_lang)
            have = installed_pairs(db_path).get((code, def_lang)) if code else None
            if have:
                remote = remote_info(name) if def_lang == "en" else remote_info(name, def_lang)
                state = _state(have, remote)
                if state == "unknown":
                    console.print(f"[green]✓ {name} ({code}) is already installed[/green] "
                                  f"({have['entries'] or 'unknown number of'} entries, date "
                                  f"unknown). Run [bold]/update {code}{update_flag}[/bold] to get "
                                  "the latest data.")
                elif state == "outdated":
                    console.print(f"[green]✓ {name} ({code}) is already installed[/green], but "
                                  f"kaikki.org has newer data ({when(remote['modified'])}, "
                                  f"yours is from {when(have['remote_modified'])}). Run "
                                  f"[bold]/update {code}{update_flag}[/bold] to update it.")
                else:
                    console.print(f"[green]✓ {name} ({code}) is already installed and up to "
                                  f"date[/green] ({have['entries']:,} entries, data from "
                                  f"{when(have['remote_modified'])}).")
                continue
            install(code, name, db_path) if def_lang == "en" else install(code, name, db_path, def_lang=def_lang)
        except KeyboardInterrupt:
            console.print("\n[yellow]Download cancelled.[/yellow]")
            return False
        except INSTALL_ERRORS as e:
            success = False
            console.print(f"[red]✗ {arg}: {e}[/red]")
    return success


def update_languages(args, db_path=offline.DEFAULT_DB, def_lang=None):
    """/update [languages]: download newer data for installed languages (all by default)."""
    target_def = editions.normalize_def_lang(def_lang) if def_lang is not None else None
    pairs = installed_pairs(db_path)
    if target_def is not None:
        pairs = {k: v for k, v in pairs.items() if k[1] == target_def}
    specific = args and args != ["all"]
    if not pairs:
        if target_def and target_def != "en":
            console.print(f"No '{target_def}'-definition languages downloaded yet. "
                          f"Get one with [bold]/download en --defs {target_def}[/bold].")
        else:
            console.print("No languages downloaded yet. Get one with [bold]/download es[/bold].")
        return not specific
    success = True
    wanted = set()
    if specific:
        for arg in args:
            key = arg.strip().casefold()
            matches = [code for (code, _), info in pairs.items()
                       if key in (code.casefold(), (info["name"] or code).casefold())]
            if not matches:
                hint = f" --defs {target_def}" if target_def and target_def != "en" else ""
                console.print(f"[red]✗ {arg} isn't installed.[/red] Use /download {arg}{hint} to get it.")
                success = False
            else:
                wanted.update(matches)
    with console.status("Checking kaikki.org for newer dictionary data ..."):
        rows = (check(db_path, wanted if specific else None) if target_def is None
                else check(db_path, wanted if specific else None, def_lang=target_def))
    for code, name, info, remote, state, error in rows:
        dl = info.get("def_lang", "en")
        if state == "current":
            console.print(f"[green]✓ {name} ({code}) is up to date[/green] (data from "
                          f"{when(info['remote_modified'])}).")
            continue
        if state == "error":
            success = False
            console.print(f"[red]✗ {name}: couldn't check kaikki.org ({error})[/red]")
            continue
        try:
            install(code, name, db_path, remote) if dl == "en" else install(code, name, db_path, remote, def_lang=dl)
        except KeyboardInterrupt:
            console.print(f"\n[yellow]Update cancelled.[/yellow] {name} keeps its old data.")
            return False
        except INSTALL_ERRORS as e:
            success = False
            console.print(f"[red]✗ {name}: {e}. It keeps its old data.[/red]")
    return success
