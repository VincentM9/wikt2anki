"""Update this copy of wikt2anki from GitHub (/update app, or dictionary update app)."""

import os
import shutil
import subprocess

from rich.console import Console

from .paths import ROOT

APP_DIR = ROOT
APP_PAGE = "https://github.com/VincentM9/wikt2anki"
console = Console(highlight=False)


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
