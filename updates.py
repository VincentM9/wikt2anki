"""Download and update offline dictionary data from kaikki.org, and update the app itself.

kaikki.org publishes English Wiktionary as one file per word language, e.g. the Spanish
words with their English definitions. Installing a language downloads its file, adds its
entries to wiktionary.db and records the file's date in the database's `dumps` table, so
the app can tell when kaikki.org has a newer one. Used by chat.py (/languages,
/download, /update) and offline.py (languages, download, update).
"""

import gzip
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote

import requests
from rich.console import Console
from rich.progress import (BarColumn, DownloadColumn, Progress, TaskProgressColumn,
                           TextColumn, TimeRemainingColumn, TransferSpeedColumn)
from rich.table import Table

import offline

KAIKKI = "https://kaikki.org/dictionary/"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
APP_PAGE = "https://github.com/VincentM9/wikt2anki"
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
    return _kaikki_names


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
    modified = reply.headers.get("Last-Modified")
    return {"url": url, "size": int(reply.headers.get("Content-Length") or 0),
            "modified": parsedate_to_datetime(modified).astimezone(timezone.utc).isoformat()
            if modified else None}


# ----- What's installed -----------------------------------------------------------------

def _connect(db_path):
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE IF NOT EXISTS dumps (lang_code TEXT PRIMARY KEY, name TEXT, "
               "url TEXT, remote_modified TEXT, size INTEGER, installed_at TEXT, "
               "entries INTEGER)")
    return db


def installed(db_path=offline.DEFAULT_DB):
    """code -> {"name", "remote_modified", "installed_at", "entries", "size"} for every
    language in the database. Languages added before dates were recorded have None dates."""
    if not os.path.exists(db_path):
        return {}
    with closing(_connect(db_path)) as db:
        has_entries = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'entries'").fetchone()
        codes = [c for (c,) in db.execute("SELECT DISTINCT lang_code FROM entries")] \
            if has_entries else []
        rows = {r[0]: r for r in db.execute(
            "SELECT lang_code, name, remote_modified, installed_at, entries, size FROM dumps")}
    result = {}
    for code in sorted(codes):
        row = rows.get(code)
        result[code] = {"name": row[1] if row else offline.LANGUAGE_NAMES.get(code),
                        "remote_modified": row[2] if row else None,
                        "installed_at": row[3] if row else None,
                        "entries": row[4] if row else None,
                        "size": row[5] if row else None}
    return result


def record(db_path, code, name, info, entries):
    with closing(_connect(db_path)) as db, db:
        db.execute("INSERT OR REPLACE INTO dumps VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (code, name, info["url"], info["modified"], info["size"],
                    datetime.now(timezone.utc).isoformat(), entries))


def adopt_existing_file(db_path, code, name, info, folder="."):
    """Record the date of a language installed before dates were kept, if its kaikki file
    is still in `folder` and has the same size as kaikki.org's current one (same version)."""
    path = os.path.join(folder, f"kaikki.org-dictionary-{name.replace(' ', '')}.jsonl.gz")
    if info["size"] and os.path.exists(path) and os.path.getsize(path) == info["size"]:
        with closing(sqlite3.connect(db_path)) as db:
            entries = db.execute("SELECT COUNT(*) FROM entries WHERE lang_code = ?",
                                 (code,)).fetchone()[0]
        record(db_path, code, name, info, entries)
        return True
    return False


def check(db_path=offline.DEFAULT_DB):
    """Each installed language with its state: "current", "outdated", "unknown" (no date
    recorded) or "error" (couldn't reach kaikki.org), plus the remote file's info."""
    results = []
    for code, info in installed(db_path).items():
        name = info["name"] or offline.language_name(code)
        try:
            remote = remote_info(name)
        except (requests.RequestException, LookupError) as e:
            results.append((code, name, info, None, "error", str(e)))
            continue
        if not info["remote_modified"] and adopt_existing_file(db_path, code, name, remote):
            info = installed(db_path)[code]
        if not info["remote_modified"]:
            state = "unknown"
        elif remote["modified"] and remote["modified"] > info["remote_modified"]:
            state = "outdated"
        else:
            state = "current"
        results.append((code, name, info, remote, state, None))
    return results


# ----- Showing it -----------------------------------------------------------------------

def when(iso):
    """'30 Oct 2026 (29 days ago)' for an ISO date, or 'unknown'."""
    if not iso:
        return "unknown"
    date = datetime.fromisoformat(iso)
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


# ----- Downloading and installing -------------------------------------------------------

def _progress():
    return Progress(TextColumn("  {task.description}"), BarColumn(), TaskProgressColumn(),
                    DownloadColumn(), TransferSpeedColumn(), TimeRemainingColumn(),
                    console=console, transient=True)


def download(url, path, size=0):
    """Download `url` to `path` with a progress bar. A partial file is removed on failure."""
    part = path + ".part"
    try:
        with http.get(url, stream=True, timeout=60) as reply, _progress() as bar:
            reply.raise_for_status()
            task = bar.add_task("Downloading", total=size or None)
            with open(part, "wb") as f:
                for chunk in reply.iter_content(1 << 20):
                    f.write(chunk)
                    bar.advance(task, len(chunk))
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)


def language_code_in(path):
    """The lang_code of the first entry in a kaikki file."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            code = json.loads(line).get("lang_code")
            if code:
                return code
    raise ValueError(f"{os.path.basename(path)} has no entries with a language code")


def install(code, name, db_path=offline.DEFAULT_DB, remote=None, folder="."):
    """Download a language's kaikki file and (re)build its entries. Returns the code."""
    remote = remote or remote_info(name)
    path = os.path.join(folder, f"kaikki.org-dictionary-{name.replace(' ', '')}.jsonl.gz")
    console.print(f"[bold]{name}[/bold]: downloading {mb(remote['size'])} from kaikki.org "
                  f"(data from {when(remote['modified'])})")
    download(remote["url"], path, remote["size"])
    try:
        code = code or language_code_in(path)
        progress = Progress(TextColumn("  {task.description}"), BarColumn(),
                            TaskProgressColumn(), TextColumn("{task.fields[kept]} entries"),
                            console=console, transient=True)
        with progress:
            task = progress.add_task("Building", total=1.0, kept="0")
            kept, _ = offline.build(path, db_path, [code], progress=lambda fraction, n:
                                    progress.update(task, completed=fraction, kept=f"{n:,}"))
            progress.update(task, description="Indexing")
        record(db_path, code, name, remote, kept)
    finally:
        os.remove(path)  # the database now holds the data
    console.print(f"[green]✓ {name} ({code}) installed:[/green] {kept:,} entries")
    return code


def download_languages(args, db_path=offline.DEFAULT_DB):
    """/download: install languages that aren't installed yet. Never downloads twice."""
    for arg in args:
        try:
            code, name = resolve(arg, db_path)
            have = installed(db_path).get(code) if code else None
            if have:
                remote = remote_info(name)
                if not have["remote_modified"] and adopt_existing_file(db_path, code, name,
                                                                        remote):
                    have = installed(db_path)[code]
                if not have["remote_modified"]:
                    console.print(f"[green]✓ {name} ({code}) is already installed[/green] "
                                  f"({have['entries'] or 'unknown number of'} entries, date "
                                  f"unknown). Run [bold]/update {code}[/bold] to get the "
                                  "latest data.")
                elif remote["modified"] and remote["modified"] > have["remote_modified"]:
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
            console.print("\n[yellow]Download cancelled.[/yellow] Nothing was changed.")
            return
        except (LookupError, ValueError, OSError, requests.RequestException) as e:
            console.print(f"[red]✗ {arg}: {e}[/red]")


def update_languages(args, db_path=offline.DEFAULT_DB):
    """/update [languages]: download newer data for installed languages (all by default)."""
    if not installed(db_path):
        console.print("No languages downloaded yet. Get one with [bold]/download es[/bold].")
        return
    with console.status("Checking kaikki.org for newer dictionary data ..."):
        rows = {code: row for code, *row in check(db_path)}
    if args and args != ["all"]:
        wanted = []
        for arg in args:
            try:
                code, name = resolve(arg, db_path)
            except LookupError as e:
                console.print(f"[red]✗ {e}[/red]")
                continue
            if code not in rows:
                console.print(f"[red]✗ {name} isn't installed.[/red] Use "
                              f"[bold]/download {arg}[/bold] to get it.")
                continue
            wanted.append(code)
    else:
        wanted = list(rows)
    for code in wanted:
        name, info, remote, state, error = rows[code]
        if state == "current":
            console.print(f"[green]✓ {name} ({code}) is up to date[/green] (data from "
                          f"{when(info['remote_modified'])}).")
            continue
        if state == "error":
            console.print(f"[red]✗ {name}: couldn't check kaikki.org ({error})[/red]")
            continue
        try:
            install(code, name, db_path, remote)
        except KeyboardInterrupt:
            console.print(f"\n[yellow]Update cancelled.[/yellow] {name} keeps its old data.")
            return
        except (ValueError, OSError, requests.RequestException) as e:
            console.print(f"[red]✗ {name}: {e}. It keeps its old data.[/red]")


# ----- Updating the app -----------------------------------------------------------------

def _git(*args, check=True):
    return subprocess.run(["git", *args], cwd=APP_DIR, capture_output=True, text=True,
                          check=check)


def update_app():
    """Update this copy of wikt2anki from GitHub with a fast-forward `git pull`.

    Returns True if new code was installed (the app must be restarted to use it).
    """
    if not shutil.which("git") or not os.path.isdir(os.path.join(APP_DIR, ".git")):
        console.print(f"This copy wasn't installed with git, so it can't update itself. "
                      f"Download the latest version from {APP_PAGE}")
        return False
    try:
        upstream = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}").stdout.strip()
    except subprocess.CalledProcessError:
        branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        console.print(f"[red]✗ The branch '{branch}' doesn't track a branch on GitHub,[/red] so "
                      "there's nothing to update from.")
        return False
    with console.status("Checking GitHub for updates ..."):
        fetched = _git("fetch", "--quiet", check=False)
    if fetched.returncode:
        console.print(f"[red]✗ Couldn't reach GitHub:[/red] {fetched.stderr.strip()}")
        return False
    behind = int(_git("rev-list", "--count", "HEAD..@{u}").stdout)
    ahead = int(_git("rev-list", "--count", "@{u}..HEAD").stdout)
    if not behind:
        console.print(f"[green]✓ wikt2anki is up to date[/green] ({upstream}).")
        return False
    if ahead:
        console.print(f"[red]✗ Your copy has {ahead} commit(s) that aren't on GitHub[/red], so "
                      "it can't be updated automatically. Merge it with git yourself.")
        return False
    changed = _git("status", "--porcelain", "--untracked-files=no").stdout.strip()
    if changed:
        console.print("[red]✗ You've edited these files, so the update would overwrite your "
                      "changes:[/red]\n" + changed +
                      "\nCommit or undo the changes (git stash), then try again.")
        return False
    log = _git("log", "--format=  %h %s (%cr)", "HEAD..@{u}").stdout.rstrip()
    console.print(f"{behind} update(s) available from {upstream}:\n{log}")
    merged = _git("merge", "--ff-only", "--quiet", "@{u}", check=False)
    if merged.returncode:
        console.print(f"[red]✗ The update failed:[/red] {merged.stderr.strip()}")
        return False
    console.print("[green]✓ wikt2anki was updated.[/green] Quit and start it again to use the "
                  "new version (run.py installs any new requirements automatically).")
    return True
