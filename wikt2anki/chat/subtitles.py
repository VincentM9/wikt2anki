"""Select Spanish or English vocabulary from a local SubRip file."""

import html
import re
import unicodedata
from collections import Counter
from pathlib import Path

from ..cards import SubtitleCue
from . import tools
from .known import normalized, vocabulary

STAMP = r"\d{2,}:[0-5]\d:[0-5]\d[,\.]\d{3}"
TIMING = re.compile(rf"({STAMP})\s*-->\s*({STAMP})(?:\s+.*)?")
WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", re.UNICODE)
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
        for word in WORD.findall(unicodedata.normalize("NFC", text).casefold()):
            counts[word] += 1
            first.setdefault(word, cue)
    return [(word, n, first[word]) for word, n in counts.most_common()], malformed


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
    rows = [row for row in rows if normalized(row[0]) not in known and (row[0], lang) not in tools.cards]
    if not rows:
        print("No new subtitle words.")
        return False
    for start in range(0, len(rows), PAGE_SIZE):
        page = rows[start:start + PAGE_SIZE]
        for number, (word, count, cue) in enumerate(page, 1):
            print(f"{number}. {word} (×{count}) · {cue.timestamp} · {cue.text}")
        while True:
            try:
                answer = input("Choose numbers (1,3), n for next, or Enter to cancel: ").strip()
            except (EOFError, KeyboardInterrupt):
                return False
            if not answer:
                return False
            if answer.lower() == "n":
                break
            wanted = {n.strip() for n in answer.split(",")}
            if not wanted <= {str(n) for n in range(1, len(page) + 1)}:
                print("Choose numbers shown on this page.")
                continue
            before = len(tools.cards)
            chosen = {word: cue for number, (word, _, cue) in enumerate(page, 1) if str(number) in wanted}
            try:
                print(tools.collect_words(chosen.keys(), lang, contexts=chosen))
            except KeyboardInterrupt:
                print("Subtitle lookup interrupted.")
            return len(tools.cards) != before
    print("End of the candidate list.")
    return False
