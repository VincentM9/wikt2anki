#!/usr/bin/env python3
"""Run a wikt2anki script inside the project's virtual environment (.venv),
creating it and installing requirements.txt first if needed. Works on Linux,
macOS and Windows.

    python run.py chat.py --provider local
    python run.py make_deck.py hello world
    python run.py -m unittest discover tests
    python run.py                     # set up only

Packages are reinstalled automatically whenever requirements.txt changes.
"""

import os
import shutil
import signal
import subprocess
import sys

if sys.version_info < (3, 10):
    sys.exit("Python 3.10 or newer is required (this is %d.%d)." % sys.version_info[:2])

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".venv")
REQUIREMENTS = os.path.join(HERE, "requirements.txt")
STAMP = os.path.join(VENV, ".requirements-installed")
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


def install_requirements():
    if os.path.exists(STAMP) and os.path.getmtime(STAMP) >= os.path.getmtime(REQUIREMENTS):
        return
    print("Installing requirements ...", file=sys.stderr)
    result = subprocess.run([VENV_PYTHON, "-m", "pip", "install", "--quiet",
                             "--disable-pip-version-check", "-r", REQUIREMENTS])
    if result.returncode != 0:
        sys.exit("Installing requirements failed (see the pip output above).")
    open(STAMP, "w").close()


def main():
    if not venv_works():
        create_venv()
    install_requirements()
    if len(sys.argv) == 1:
        print("Setup complete. Usage: python run.py chat.py [options]"
              "  or  python run.py make_deck.py words...", file=sys.stderr)
        return 0
    # Ctrl+C goes to the child script too. Let it handle it, and just pass on its exit code.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    return subprocess.run([VENV_PYTHON, *sys.argv[1:]]).returncode


if __name__ == "__main__":
    sys.exit(main())
