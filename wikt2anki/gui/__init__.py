"""Standalone desktop GUI for wikt2anki."""


def main(argv=None):
    from .app import main as _main
    return _main(argv)


__all__ = ["main"]
