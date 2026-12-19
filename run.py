#!/usr/bin/env python3
"""Run wikt2anki inside the project's virtual environment (.venv), creating it and
installing requirements.txt first if needed. Works on Linux, macOS and Windows.

    python run.py chat                        # chat with an AI to build a deck
    python run.py gui                         # desktop GUI (installs requirements-gui.txt)
    python run.py deck hello world            # make a deck from a word list
    python run.py dictionary download es      # the offline dictionary
    python run.py addon                       # build the Anki add-on (.ankiaddon)
    python run.py -m unittest discover tests  # anything else is passed to Python
    python run.py                             # set up only

Packages are reinstalled automatically whenever requirements.txt (or
requirements-gui.txt for `gui`) changes.
"""

import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

if sys.version_info < (3, 11):
    sys.exit("Python 3.11 or newer is required (this is %d.%d)." % sys.version_info[:2])

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".venv")
REQUIREMENTS = os.path.join(HERE, "requirements.txt")
STAMP = os.path.join(VENV, ".requirements-installed")
GUI_REQUIREMENTS = os.path.join(HERE, "requirements-gui.txt")
GUI_STAMP = os.path.join(VENV, ".requirements-gui-installed")
# wikt2anki's commands, and the script names they had before the code moved into wikt2anki/.
COMMANDS = {"chat", "gui", "deck", "dictionary", "addon", "chat.py", "make_deck.py", "offline.py"}
if os.name == "nt":
    VENV_PYTHON = os.path.join(VENV, "Scripts", "python.exe")
else:
    VENV_PYTHON = os.path.join(VENV, "bin", "python")


def venv_works():
    try:
        return subprocess.run([VENV_PYTHON, "-c", ""], capture_output=True).returncode == 0
    except OSError:
        return False


def create_venv():
    print("Creating virtual environment in .venv ...", file=sys.stderr)
    shutil.rmtree(VENV, ignore_errors=True)
    if subprocess.run([sys.executable, "-m", "venv", VENV]).returncode != 0:
        shutil.rmtree(VENV, ignore_errors=True)
        message = "\nCouldn't create the virtual environment."
        if sys.platform.startswith("linux"):
            message += " On Debian, Ubuntu or Mint, run:\n    sudo apt install python3-venv"
        sys.exit(message)


def install_requirements(requirements=None, stamp=None, label="requirements"):
    req_path = Path(REQUIREMENTS if requirements is None else requirements)
    stamp_path = Path(STAMP if stamp is None else stamp)
    digest = hashlib.sha256(req_path.read_bytes()).hexdigest().encode("ascii")
    if stamp_path.is_file() and stamp_path.read_bytes() == digest:
        return
    stamp_path.unlink(missing_ok=True)  # A failed install can leave a partially updated environment.
    print(f"Installing {label} ...", file=sys.stderr)
    result = subprocess.run([VENV_PYTHON, "-m", "pip", "install", "--quiet",
                             "--disable-pip-version-check", "-r", str(req_path)])
    if result.returncode != 0:
        sys.exit(f"Installing {label} failed (see the pip output above).")
    stamp_path.write_bytes(digest)


def main():
    if not venv_works():
        create_venv()
    install_requirements()
    if len(sys.argv) == 1:
        print("Setup complete. Usage: python run.py chat  or  python run.py gui  or  "
              "python run.py deck words...  or  python run.py dictionary --help", file=sys.stderr)
        return 0
    args = sys.argv[1:]
    if args[0] == "gui":
        install_requirements(GUI_REQUIREMENTS, GUI_STAMP, "GUI requirements")
    if args[0] in COMMANDS:
        args = ["-m", "wikt2anki", *args]
    # Let `-m wikt2anki` work from any folder, not just this one.
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (HERE, env.get("PYTHONPATH")) if p)
    # Ctrl+C goes to the child script too. Let it handle it, and just pass on its exit code.
    # A caught signal resets on exec; SIG_IGN would persist in the child.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        code = subprocess.run([VENV_PYTHON, *args], env=env).returncode
        return 130 if code == -signal.SIGINT else code
    finally:
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    sys.exit(main())
