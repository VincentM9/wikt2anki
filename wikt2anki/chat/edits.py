"""Session-local undo/redo, one step per command or model turn."""

from collections import deque

from . import tools


def _same_deck(left, right):
    # Dict equality alone ignores order, which matters for preview, export and resume.
    return left == right and all(a == b for a, b in zip(left, right))


class EditHistory:
    def __init__(self):
        self.past = deque(maxlen=20)
        self.future = []

    def record(self, before):
        """Card edits replace frozen CardEntry objects, so a shallow snapshot suffices."""
        if _same_deck(before, tools.cards):
            return False
        self.past.append(before)
        self.future.clear()
        return True

    def apply(self, command):
        source, target = ((self.past, self.future) if command == "/undo"
                          else (self.future, self.past))
        if not source:
            print(f"Nothing to {command[1:]}.")
            return False
        target.append(tools.cards.copy())
        restored = source.pop()
        tools.cards.clear()
        tools.cards.update(restored)
        tools.unsaved = tools.last_export is None or not _same_deck(restored, tools.last_export)
        if tools.draft:
            # Reinsert in the original order, including cards removed from the middle.
            tools.draft.needs_snapshot = True
            tools.checkpoint()
        print(f"{'Undid' if command == '/undo' else 'Redid'} the last edit. "
              f"Deck now has {len(restored)} card(s).")
        return True
