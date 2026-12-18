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

from . import offline

KAIKKI = "https://kaikki.org/dictionary/"
console = Console(highlight=False)
http = requests.Session()
http.headers["User-Agent"] = "wikt2anki (https://github.com/VincentM9/wikt2anki)"


# ----- Languages and remote files -------------------------------------------------------

_kaikki_names = []


def kaikki_languages():
    """Every language name kaikki.org has a page for, e.g. "Spanish", "Old English"."""
    if not _kaikki_names:
        page = http.get(KAIKKI + "alphabetical.html", timeout=30)
        page.raise_for_status()
        links = page.text.split('href="')[1:]
        names = {unquote(link.split('"', 1)[0][:-len("/index.html")])
                 for link in links if link.split('"', 1)[0].endswith("/index.html")}
        _kaikki_names.extend(sorted(n for n in names if "/" not in n and n != "All languages combined"))
    return _kaikki_names.copy()


def resolve(arg, db_path=offline.DEFAULT_DB):
    """Turn "es", "Spanish" or "spanish" into (code or None, kaikki name).

    The code is None for languages we only know by name; it's read from the file later.
    """
    text = arg.strip()
    key = text.lower()
    for code, info in installed(db_path).items():  # languages installed under any name
        if key in (code, (info["name"] or "").lower()):
            return code, info["name"] or offline.language_name(code)
    if key in offline.LANGUAGE_NAMES:
        return key, offline.LANGUAGE_NAMES[key]
    for code, name in offline.LANGUAGE_NAMES.items():
        if name.lower() == key:
            return code, name
    try:
        for name in kaikki_languages():
            if name.lower() == key:
                return None, name
    except requests.RequestException as e:
        raise LookupError(f"Couldn't reach kaikki.org to look up '{text}': {e}") from None
    raise LookupError(f"Unknown language '{text}'. Use a code such as es or a name such as "
                      "Galician (the full list is at kaikki.org/dictionary).")


def kaikki_url(name):
    return f"{KAIKKI}{quote(name)}/kaikki.org-dictionary-{quote(name.replace(' ', ''))}.jsonl.gz"


def remote_info(name):
    """The language file's URL, size and date on kaikki.org (one HEAD request, no download)."""
    url = kaikki_url(name)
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

def installed(db_path=offline.DEFAULT_DB):
    """code -> {"name", "remote_modified", "installed_at", "entries", "size"} for every
    language in the database. Languages added before dates were recorded have None dates."""
    if not os.path.exists(db_path):
        return {}
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("BEGIN")
        has_entries = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'entries'").fetchone()
        codes = [c for (c,) in db.execute("SELECT DISTINCT lang_code FROM entries")] \
            if has_entries else []
        rows = {r[0]: r for r in db.execute(
            "SELECT lang_code, name, remote_modified, installed_at, entries, size FROM dumps")} \
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'dumps'").fetchone() else {}
    result = {}
    for code in sorted(filter(offline.valid_code, codes)):
        row = rows.get(code)
        result[code] = {"name": row[1] if row else offline.LANGUAGE_NAMES.get(code),
                        "remote_modified": row[2] if row else None,
                        "installed_at": row[3] if row else None,
                        "entries": row[4] if row else None,
                        "size": row[5] if row else None}
    return result


def record(db, code, name, info, entries):
    db.execute("CREATE TABLE IF NOT EXISTS dumps (lang_code TEXT PRIMARY KEY, name TEXT, "
               "url TEXT, remote_modified TEXT, size INTEGER, installed_at TEXT, "
               "entries INTEGER)")
    db.execute("INSERT OR REPLACE INTO dumps VALUES (?, ?, ?, ?, ?, ?, ?)",
               (code, name, info["url"], info["modified"], info["size"],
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


def check(db_path=offline.DEFAULT_DB, codes=None):
    """Each installed language with its state: "current", "outdated", "unknown" (no date
    recorded) or "error" (couldn't reach kaikki.org), plus the remote file's info."""
    results = []
    for code, info in installed(db_path).items():
        if codes is not None and code not in codes:
            continue
        name = info["name"] or offline.language_name(code)
        try:
            remote = remote_info(name)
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
    if not installed(db_path):
        console.print("No languages downloaded yet. Get one with [bold]/download es[/bold] "
                      "(or any language name, e.g. /download Galician).")
        return
    with console.status("Checking kaikki.org for newer dictionary data ..."):
        rows = check(db_path)
    table = Table(title=f"Offline dictionary ({db_path})", title_justify="left")
    for column in ("", "Language", "Entries", "Your data from", "Latest on kaikki.org",
                   "Status"):
        table.add_column(column)
    for code, name, info, remote, state, error in rows:
        table.add_row("[green]●[/green]", f"{name} ({code})",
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


def install(code, name, db_path=offline.DEFAULT_DB, remote=None, folder=None):
    """Download a language's kaikki file (into the database's folder unless `folder` is
    given) and (re)build its entries. Returns the code."""
    remote = remote or remote_info(name)
    folder = folder or os.path.dirname(os.path.abspath(db_path))
    os.makedirs(folder, exist_ok=True)
    console.print(f"[bold]{name}[/bold]: downloading {mb(remote['size'])} from kaikki.org "
                  f"(data from {when(remote['modified'])})")
    with tempfile.TemporaryDirectory(dir=folder) as stage:
        path = os.path.join(stage, "dump.jsonl.gz")
        download(remote["url"], path, remote["size"])
        code = code or language_code_in(path)
        progress = Progress(TextColumn("  {task.description}"), BarColumn(),
                            TaskProgressColumn(), TextColumn("{task.fields[kept]} entries"),
                            console=console, transient=True)
        with progress:
            task = progress.add_task("Building", total=1.0, kept="0")
            kept, _ = offline.build(path, db_path, [code],
                                    on_built=lambda db, n: record(db, code, name, remote, n),
                                    progress=lambda fraction, n:
                                    progress.update(task, completed=fraction, kept=f"{n:,}"))
            progress.update(task, description="Indexing")
    console.print(f"[green]✓ {name} ({code}) installed:[/green] {kept:,} entries")
    return code


INSTALL_ERRORS = (LookupError, ValueError, OSError, EOFError, zlib.error, sqlite3.Error,
                  OverflowError, requests.RequestException)


def download_languages(args, db_path=offline.DEFAULT_DB):
    """/download: install languages that aren't installed yet. Never downloads twice."""
    success = True
    for arg in args:
        try:
            code, name = resolve(arg, db_path)
            have = installed(db_path).get(code) if code else None
            if have:
                remote = remote_info(name)
                state = _state(have, remote)
                if state == "unknown":
                    console.print(f"[green]✓ {name} ({code}) is already installed[/green] "
                                  f"({have['entries'] or 'unknown number of'} entries, date "
                                  f"unknown). Run [bold]/update {code}[/bold] to get the "
                                  "latest data.")
                elif state == "outdated":
                    console.print(f"[green]✓ {name} ({code}) is already installed[/green], but "
                                  f"kaikki.org has newer data ({when(remote['modified'])}, "
                                  f"yours is from {when(have['remote_modified'])}). Run "
                                  f"[bold]/update {code}[/bold] to update it.")
                else:
                    console.print(f"[green]✓ {name} ({code}) is already installed and up to "
                                  f"date[/green] ({have['entries']:,} entries, data from "
                                  f"{when(have['remote_modified'])}).")
                continue
            install(code, name, db_path)
        except KeyboardInterrupt:
            console.print("\n[yellow]Download cancelled.[/yellow]")
            return False
        except INSTALL_ERRORS as e:
            success = False
            console.print(f"[red]✗ {arg}: {e}[/red]")
    return success


def update_languages(args, db_path=offline.DEFAULT_DB):
    """/update [languages]: download newer data for installed languages (all by default)."""
    have = installed(db_path)
    specific = args and args != ["all"]
    if not have:
        console.print("No languages downloaded yet. Get one with [bold]/download es[/bold].")
        return not specific
    success = True
    wanted = set()
    if specific:
        for arg in args:
            key = arg.strip().casefold()
            code = next((code for code, info in have.items()
                         if key in (code.casefold(), (info["name"] or code).casefold())), None)
            if not code:
                console.print(f"[red]✗ {arg} isn't installed.[/red] Use /download {arg} to get it.")
                success = False
            else:
                wanted.add(code)
    with console.status("Checking kaikki.org for newer dictionary data ..."):
        rows = check(db_path, wanted if specific else None)
    for code, name, info, remote, state, error in rows:
        if state == "current":
            console.print(f"[green]✓ {name} ({code}) is up to date[/green] (data from "
                          f"{when(info['remote_modified'])}).")
            continue
        if state == "error":
            success = False
            console.print(f"[red]✗ {name}: couldn't check kaikki.org ({error})[/red]")
            continue
        try:
            install(code, name, db_path, remote)
        except KeyboardInterrupt:
            console.print(f"\n[yellow]Update cancelled.[/yellow] {name} keeps its old data.")
            return False
        except INSTALL_ERRORS as e:
            success = False
            console.print(f"[red]✗ {name}: {e}. It keeps its old data.[/red]")
    return success
