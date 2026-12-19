"""Select Spanish or English vocabulary from a local SubRip file."""

import html
import re
from collections import Counter
from pathlib import Path

from .. import ui
from ..cards import SubtitleCue
from . import tools
from .known import normalized, tokens, vocabulary

STAMP = r"\d{2,}:[0-5]\d:[0-5]\d[,\.]\d{3}"
TIMING = re.compile(rf"({STAMP})\s*-->\s*({STAMP})(?:\s+.*)?")
PAGE_SIZE = 15


def candidates(path):
    counts, first = Counter(), {}
    malformed = 0
    contents = path.read_text(encoding="utf-8-sig").strip()
    for block in re.split(r"\n[ \t]*\n+", contents):
        lines = block.strip().splitlines()
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        match = TIMING.fullmatch(lines[0].strip()) if lines else None
        if not match or len(lines) < 2:
            malformed += 1
            continue
        text = " ".join(" ".join(lines[1:]).split())
        text = html.unescape(re.sub(r"<[^>]*>|\{\\[^}]*\}", "", text)).strip()
        cue = SubtitleCue(path.name, match[1], text)
        for word in tokens(text):
            key = normalized(word)
            counts[key] += 1
            first.setdefault(key, (word, cue))
    return [(first[key][0], n, first[key][1]) for key, n in counts.most_common()], malformed


def mine(lang, filename):
    if lang not in ("es", "en") or not filename.strip():
        print("Usage: /mine es: episode.srt (use es for Spanish or en for English)")
        return False
    try:
        rows, malformed = candidates(Path(filename.strip()).expanduser())
    except (OSError, UnicodeError) as e:
        print(f"Couldn't read subtitles: {e}")
        return False
    if malformed:
        print(f"Skipped {malformed} malformed subtitle cue(s).")
    known = vocabulary(lang)
    skipped = sum(normalized(word) in known for word, _, _ in rows)
    if skipped:
        print(f"Skipped {skipped} known word(s).")
    excluded = tools.deck_words(lang).union(known)
    rows = [row for row in rows if normalized(row[0]) not in excluded]
    if not rows:
        print("No new subtitle words.")
        return False
    labels = [f"{word} (×{count}) · {cue.timestamp} · {cue.text}" for word, count, cue in rows]
    picked = ui.choose_many(
        "Choose numbers (1,3), n for next, or Enter to cancel: ",
        labels,
        page_size=PAGE_SIZE,
    )
    if not picked:
        return False
    before = len(tools.cards)
    chosen = {rows[i][0]: rows[i][2] for i in picked}
    try:
        print(tools.collect_words(chosen.keys(), lang, contexts=chosen))
    except KeyboardInterrupt:
        print("Subtitle lookup interrupted.")
    return len(tools.cards) != before
