"""Compatibility wrapper for ``wikt2anki.chat.mining``."""

from pathlib import Path

from .mining import LoadedSource, SourceSegment, build_candidates, mine, parse_subtitles


def candidates(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    cues, malformed = parse_subtitles(text, Path(path).suffix)
    loaded = LoadedSource(
        label=Path(path).name,
        kind="subtitle",
        items=[SourceSegment(c.text, c.timestamp, c.start, c.end) for c in cues],
        malformed=malformed,
    )
    rows = build_candidates(loaded, "")
    rows.sort(key=lambda r: -r[1])
    return rows, malformed


__all__ = ["candidates", "mine"]
