"""Sentence mining from local files, books, audio, URLs, and video captions."""

from __future__ import annotations

import html
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .. import ui, web
from ..cards import SourceContext
from ..web import audio_clip, captions, downloads, extract, sandbox, transcribe
from . import tools
from .known import known_words, normalized, tokens

PAGE_SIZE = 15
MAX_SENTENCE_CHARS = 300

_SUB_EXTS = frozenset({".srt", ".vtt", ".ass", ".ssa"})
_TEXT_EXTS = frozenset({".txt", ".md", ".markdown"})
_HTML_EXTS = frozenset({".html", ".htm", ".xhtml"})
_AUDIO_EXTS = frozenset({".mp3", ".ogg", ".opus", ".wav", ".flac", ".m4a", ".aac", ".weba", ".webm"})

_VIDEO_HOSTS = (
    "youtube.com",
    "youtu.be",
    "youtube-nocookie.com",
    "vimeo.com",
    "dailymotion.com",
    "dai.ly",
    "twitch.tv",
    "bilibili.com",
    "b23.tv",
    "nicovideo.jp",
    "ted.com",
)
_YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")

_STAMP_RE = re.compile(r"(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{2,3}")
_TIMING_RE = re.compile(
    rf"^\s*((?:\d{{1,2}}:)?\d{{2}}:\d{{2}}[.,]\d{{3}})\s*-->\s*((?:\d{{1,2}}:)?\d{{2}}:\d{{2}}[.,]\d{{3}})(?:\s+.*)?$"
)
_INLINE_TAG_RE = re.compile(r"<[^>]*>|\{\\[^}]*\}")

_ABBREVIATIONS = frozenset({
    "mr", "mrs", "ms", "dr", "prof", "sr", "sra", "st", "vs", "etc",
    "jr", "e.g", "i.e", "cf", "no", "vol", "pp", "fig",
})
_CLOSING_QUOTES = frozenset({'"', "'", "\u201d", "\u2019", "\u00bb", "\u300d", "\u300f", ")"})
_CJK_ENDINGS = frozenset({"\u3002", "\uff01", "\uff1f"})
_LATIN_ENDINGS = frozenset({".", "!", "?", "\u2026"})


def _known_words(lang: str) -> set[str]:
    """Normalized known words for lang, including words synced from Anki."""
    return known_words(lang)


@dataclass(frozen=True)
class TimedCue:
    start: float
    end: float
    text: str
    timestamp: str


@dataclass(frozen=True)
class SourceSegment:
    text: str
    timestamp: str = ""
    start_sec: float | None = None
    end_sec: float | None = None


@dataclass
class LoadedSource:
    label: str
    kind: str
    items: list[SourceSegment]
    link: str = ""
    audio_path: Path | None = None
    malformed: int = 0
    truncated: bool = False
    is_transcribed_audio: bool = False


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    clean = host.lower().rstrip(".")
    return any(clean == d or clean.endswith("." + d) for d in domains)


def is_http_url(value: str) -> bool:
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def is_video_url(url: str) -> bool:
    """Return True when ``url`` points at a known video-hosting page."""
    if not is_http_url(url):
        return False
    host = urlsplit(url.strip()).hostname or ""
    return _host_matches(host, _VIDEO_HOSTS)


def format_timestamp(seconds: float) -> str:
    """Format seconds as ``HH:MM:SS,mmm``."""
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def parse_timestamp(stamp: str) -> float | None:
    """Parse SRT/VTT/ASS timestamps into seconds."""
    text = stamp.strip().replace(",", ".")
    if not _STAMP_RE.fullmatch(text):
        return None
    parts = text.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        return None
    return None


def youtube_time_url(url: str, seconds: float | None) -> str:
    """Attach a timestamp query parameter to YouTube links; leave other http(s) URLs as-is."""
    if not is_http_url(url):
        return ""
    clean = url.strip()
    if seconds is None:
        return clean
    whole = int(max(0.0, float(seconds)))
    if whole <= 0:
        return clean
    parsed = urlsplit(clean)
    host = parsed.hostname or ""
    if not _host_matches(host, _YOUTUBE_HOSTS):
        return clean
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "t"]
    if params:
        params.append(("t", f"{whole}s"))
    else:
        params.append(("t", str(whole)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), parsed.fragment))


def _collapse_cues(cues: list[TimedCue]) -> list[TimedCue]:
    out: list[TimedCue] = []
    for cue in cues:
        if not cue.text:
            continue
        if out and cue.text == out[-1].text:
            out[-1] = replace(out[-1], end=max(out[-1].end, cue.end))
            continue
        if out and cue.text.startswith(out[-1].text + " "):
            out[-1] = replace(out[-1], text=cue.text, end=max(out[-1].end, cue.end))
            continue
        out.append(cue)
    return out


def _clean_sub_text(text: str) -> str:
    stripped = _INLINE_TAG_RE.sub("", text)
    return " ".join(html.unescape(stripped).split()).strip()


def parse_srt(raw: str) -> tuple[list[TimedCue], int]:
    contents = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not contents:
        return [], 0
    cues: list[TimedCue] = []
    malformed = 0
    for block in re.split(r"\n[ \t]*\n+", contents):
        lines = block.strip().splitlines()
        if lines and lines[0].strip().isdigit():
            lines = lines[1:]
        match = _TIMING_RE.fullmatch(lines[0].strip()) if lines else None
        if not match or len(lines) < 2:
            malformed += 1
            continue
        start = parse_timestamp(match.group(1))
        end = parse_timestamp(match.group(2))
        text = _clean_sub_text(" ".join(lines[1:]))
        if start is None or end is None or not text:
            malformed += 1
            continue
        cues.append(TimedCue(start=start, end=end, text=text, timestamp=format_timestamp(start)))
    return _collapse_cues(cues), malformed


def parse_vtt(raw: str) -> tuple[list[TimedCue], int]:
    contents = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not contents:
        return [], 0
    cues: list[TimedCue] = []
    malformed = 0
    for block in re.split(r"\n[ \t]*\n+", contents):
        lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
        if not lines:
            continue
        head = lines[0].upper()
        if head.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        if len(lines) >= 2 and not _TIMING_RE.fullmatch(lines[0]) and _TIMING_RE.fullmatch(lines[1]):
            lines = lines[1:]
        match = _TIMING_RE.fullmatch(lines[0])
        if not match or len(lines) < 2:
            malformed += 1
            continue
        start = parse_timestamp(match.group(1))
        end = parse_timestamp(match.group(2))
        text = _clean_sub_text(" ".join(lines[1:]))
        if start is None or end is None or not text:
            malformed += 1
            continue
        cues.append(TimedCue(start=start, end=end, text=text, timestamp=format_timestamp(start)))
    return _collapse_cues(cues), malformed


def parse_ass(raw: str) -> tuple[list[TimedCue], int]:
    start_idx, end_idx, text_idx = 1, 2, 9
    in_events = False
    cues: list[TimedCue] = []
    malformed = 0
    for raw_line in raw.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue
        if line.lower().startswith("format:"):
            cols = [c.strip().lower() for c in line.split(":", 1)[1].split(",")]
            if "start" in cols:
                start_idx = cols.index("start")
            if "end" in cols:
                end_idx = cols.index("end")
            if "text" in cols:
                text_idx = cols.index("text")
            continue
        if line.lower().startswith("dialogue:"):
            payload = line.split(":", 1)[1]
            parts = payload.split(",", text_idx)
            if len(parts) <= text_idx:
                malformed += 1
                continue
            start = parse_timestamp(parts[start_idx])
            end = parse_timestamp(parts[end_idx])
            text = parts[text_idx].replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
            text = _clean_sub_text(text)
            if start is None or end is None or not text:
                malformed += 1
                continue
            cues.append(TimedCue(start=start, end=end, text=text, timestamp=format_timestamp(start)))
    return _collapse_cues(cues), malformed


def parse_subtitles(raw: str, ext: str = "") -> tuple[list[TimedCue], int]:
    """Parse SRT, VTT, or ASS/SSA subtitle text with timestamps."""
    suffix = ext.lower()
    if suffix in (".ass", ".ssa") or (not suffix and re.search(r"^\[Events\]|^Dialogue:", raw, re.M | re.I)):
        return parse_ass(raw)
    if suffix == ".vtt" or (not suffix and raw.lstrip().upper().startswith("WEBVTT")):
        return parse_vtt(raw)
    return parse_srt(raw)


def _is_abbreviation(before_dot: str) -> bool:
    match = re.search(r"([A-Za-z]+(?:\.[A-Za-z]+)*)$", before_dot)
    if not match:
        return False
    token = match.group(1)
    if token.lower() in _ABBREVIATIONS:
        return True
    if len(token) == 1 and token.isupper():
        return True
    return False


def split_sentences(text: str) -> list[str]:
    """Deterministically split prose into sentences (handles ., !, ?, …, quotes, CJK 。！？)."""
    if not text or not text.strip():
        return []
    sentences: list[str] = []
    for paragraph in re.split(r"\n[ \t]*\n+", text.replace("\r\n", "\n").replace("\r", "\n")):
        flat = " ".join(paragraph.split())
        if not flat:
            continue
        start = 0
        i = 0
        n = len(flat)
        while i < n:
            ch = flat[i]
            if ch in _CJK_ENDINGS:
                j = i + 1
                while j < n and (flat[j] in _CJK_ENDINGS or flat[j] in _CLOSING_QUOTES):
                    j += 1
                sent = flat[start:j].strip()
                if sent:
                    sentences.append(sent)
                i = j
                while i < n and flat[i].isspace():
                    i += 1
                start = i
                continue
            if ch in _LATIN_ENDINGS:
                # Don't split decimal numbers like 3.14.
                if ch == "." and i > 0 and i + 1 < n and flat[i - 1].isdigit() and flat[i + 1].isdigit():
                    i += 1
                    continue
                if ch == "." and _is_abbreviation(flat[start:i]):
                    i += 1
                    continue
                j = i + 1
                while j < n and flat[j] in _LATIN_ENDINGS:
                    j += 1
                had_closing_quote = j < n and flat[j] in _CLOSING_QUOTES
                while j < n and flat[j] in _CLOSING_QUOTES:
                    j += 1
                if j == n:
                    sent = flat[start:j].strip()
                    if sent:
                        sentences.append(sent)
                    start = i = j
                    continue
                if flat[j].isspace():
                    k = j
                    while k < n and flat[k].isspace():
                        k += 1
                    # Keep mid-sentence ellipses like "Wait… really?" together.
                    if ch == "\u2026" and not had_closing_quote and k < n and flat[k].islower():
                        i = k
                        continue
                    sent = flat[start:j].strip()
                    if sent:
                        sentences.append(sent)
                    start = i = k
                    continue
                i = j
                continue
            i += 1
        tail = flat[start:].strip()
        if tail:
            sentences.append(tail)
    return sentences


def _token_spans(text: str):
    """Yield ``(start, end, token)`` matching ``known.tokens`` rules."""
    word: list[str] = []
    start = 0
    script = None

    def _script(char: str) -> str:
        if "\u3041" <= char <= "\u3096":
            return "hiragana"
        if "\u30a1" <= char <= "\u30fa" or char == "\u30fc":
            return "katakana"
        if "\u3400" <= char <= "\u9fff" or char == "\u3005":
            return "han"
        return "other"

    for i, char in enumerate(text):
        if char.isalpha():
            current = _script(char)
            if word and current != script:
                yield start, i, "".join(word)
                word.clear()
            if not word:
                start = i
            script = current
            word.append(char)
        elif word and unicodedata.category(char).startswith("M"):
            word.append(char)
        elif word and char in "'’-" and i + 1 < len(text) and text[i + 1].isalpha():
            word.append(char)
        elif word:
            yield start, i, "".join(word)
            word.clear()
    if word:
        yield start, len(text), "".join(word)


def find_word_span(sentence: str, word: str) -> tuple[int, int] | None:
    """Find ``(start, end)`` of ``word`` at a token boundary inside ``sentence``."""
    target = normalized(word)
    for start, end, tok in _token_spans(sentence):
        if normalized(tok) == target:
            return start, end
    idx = sentence.casefold().find(word.casefold())
    if idx >= 0 and idx + len(word) <= len(sentence):
        return idx, idx + len(word)
    return None


def _clip_sentence(
    sentence: str,
    span_start: int,
    span_end: int,
    max_chars: int = MAX_SENTENCE_CHARS,
) -> tuple[str, int, int]:
    if len(sentence) <= max_chars:
        return sentence, span_start, span_end
    budget = max(1, max_chars - 2)  # room for leading/trailing ellipses
    word_len = span_end - span_start
    if word_len >= budget:
        clipped = sentence[span_start:span_start + max_chars]
        return clipped, 0, len(clipped)
    pad = (budget - word_len) // 2
    lo = max(0, span_start - pad)
    hi = min(len(sentence), lo + budget)
    lo = max(0, hi - budget)
    if lo > 0:
        space = sentence.find(" ", lo, span_start)
        if space != -1 and space + 1 <= span_start:
            lo = space + 1
    if hi < len(sentence):
        space = sentence.rfind(" ", span_end, hi)
        if space != -1 and space >= span_end:
            hi = space
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(sentence) else ""
    clipped = prefix + sentence[lo:hi] + suffix
    offset = len(prefix)
    return clipped, offset + (span_start - lo), offset + (span_end - lo)


def word_zipf(word: str, lang: str) -> float:
    """Zipf frequency score for tie-breaking (0.0 if unavailable)."""
    try:
        import wordfreq
        if lang not in wordfreq.available_languages():
            return 0.0
        return float(wordfreq.zipf_frequency(word, lang))
    except Exception:
        return 0.0


def _build_candidate_entries(loaded: LoadedSource, lang: str):
    counts: Counter[str] = Counter()
    first_word: dict[str, str] = {}
    first_order: list[str] = []
    chosen_seg: dict[str, tuple[str, int, int, SourceSegment, bool]] = {}

    expanded: list[SourceSegment] = []
    for seg in loaded.items:
        if seg.start_sec is None and not seg.timestamp:
            expanded.extend(SourceSegment(sent) for sent in split_sentences(seg.text))
        else:
            expanded.append(seg)

    for seg in expanded:
        is_short = len(seg.text) <= MAX_SENTENCE_CHARS
        for start, end, tok in _token_spans(seg.text):
            key = normalized(tok)
            counts[key] += 1
            if key not in first_word:
                first_word[key] = tok
                first_order.append(key)
            elif tok == tok.lower() and first_word[key] != tok:
                # Prefer the lowercase spelling: a capitalized first occurrence is usually
                # just the start of a sentence ("Que ..."), and dictionaries list "que".
                first_word[key] = tok
            existing = chosen_seg.get(key)
            if existing is None or (not existing[4] and is_short):
                chosen_seg[key] = (seg.text, start, end, seg, is_short)

    entries = []
    for order_idx, key in enumerate(first_order):
        word = first_word[key]
        raw_text, start, end, seg, _ = chosen_seg[key]
        text, c_start, c_end = _clip_sentence(raw_text, start, end)
        link = youtube_time_url(loaded.link, seg.start_sec) if loaded.link else ""
        ctx = SourceContext(
            filename=loaded.label,
            timestamp=seg.timestamp,
            text=text,
            start=c_start,
            end=c_end,
            url=link,
        )
        entries.append((word, counts[key], ctx, seg.start_sec, seg.end_sec, order_idx))
    return entries


def build_candidates(loaded: LoadedSource, lang: str) -> list[tuple[str, int, SourceContext]]:
    """Return ``[(word, count, SourceContext), ...]`` for all tokens in ``loaded``."""
    return [(w, c, ctx) for w, c, ctx, _, _, _ in _build_candidate_entries(loaded, lang)]


def _rank_entries(loaded: LoadedSource, lang: str):
    entries = _build_candidate_entries(loaded, lang)
    known = _known_words(lang)
    skipped = sum(normalized(w) in known for w, _, _, _, _, _ in entries)
    excluded = tools.deck_words(lang).union(known)
    filtered = [e for e in entries if normalized(e[0]) not in excluded]
    filtered.sort(key=lambda e: (-e[1], -word_zipf(e[0], lang), e[5]))
    return filtered, skipped


def rank_candidates(loaded: LoadedSource, lang: str) -> tuple[list[tuple[str, int, SourceContext]], int]:
    """Filter known/deck words and rank by count desc, then wordfreq frequency desc."""
    ranked, skipped = _rank_entries(loaded, lang)
    return [(w, c, ctx) for w, c, ctx, _, _, _ in ranked], skipped


def _segments_from_cues(cues: list[dict] | list[TimedCue]) -> list[SourceSegment]:
    items: list[SourceSegment] = []
    for cue in cues:
        if isinstance(cue, TimedCue):
            items.append(SourceSegment(cue.text, cue.timestamp, cue.start, cue.end))
        elif isinstance(cue, dict) and isinstance(cue.get("text"), str) and cue["text"].strip():
            start = float(cue.get("start", 0.0))
            end = float(cue.get("end", start))
            items.append(SourceSegment(cue["text"].strip(), format_timestamp(start), start, end))
    return items


def _segments_from_text(text: str) -> list[SourceSegment]:
    return [SourceSegment(sent) for sent in split_sentences(text)]


def _load_url(url: str, lang: str, store: downloads.DownloadStore, approve) -> LoadedSource:
    def _ask(prompt: str) -> bool:
        if store.auto_approve:
            return True
        if approve is not None:
            return bool(approve(prompt))
        if not ui.can_prompt():
            return False
        return bool(ui.confirm(prompt, default=False))

    if is_video_url(url):
        try:
            clean_url = web.urls.public_url(url)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        from urllib.parse import urlsplit
        host = urlsplit(clean_url).hostname or clean_url
        prompt = f'Download from {host}: "{lang}" video captions? [y/N] '
        if not _ask(prompt):
            raise PermissionError("Download declined by the user.")
        print(f"  fetching captions: {clean_url}")
        record = captions.fetch_captions(clean_url, store, language=lang)
        items = _segments_from_cues(record.cues) if record.cues else _segments_from_text(record.text)
        return LoadedSource(
            label=record.title or record.filename,
            kind=record.kind,
            items=items,
            link=record.url,
            truncated=record.truncated,
        )

    info = downloads.probe(url)
    name = info.filename.replace('"', "'")
    prompt = f'Download from {info.host}: "{name}" ({downloads.format_size(info.size)})? [y/N] '
    if not _ask(prompt):
        raise PermissionError("Download declined by the user.")
    print(f"  downloading {info.url}")
    record = downloads.download_and_extract(info.url, store, language=lang)
    if record.kind == "audio":
        items = _segments_from_cues(record.segments) if record.segments else _segments_from_text(record.text)
        return LoadedSource(
            label=record.title or record.filename,
            kind="audio",
            items=items,
            link=record.url,
            audio_path=record.path,
            truncated=record.truncated,
            is_transcribed_audio=True,
        )
    if record.kind in ("subtitle", "captions"):
        items = _segments_from_cues(record.cues) if record.cues else _segments_from_text(record.text)
        return LoadedSource(
            label=record.title or record.filename,
            kind=record.kind,
            items=items,
            link=record.url,
            truncated=record.truncated,
        )
    return LoadedSource(
        label=record.title or record.filename,
        kind=record.kind,
        items=_segments_from_text(record.text),
        link=record.url,
        truncated=record.truncated,
    )


def load_source(
    source: str,
    lang: str,
    *,
    store: downloads.DownloadStore | None = None,
    approve=None,
) -> LoadedSource:
    """Load and parse a local file, audio file, video URL, or document URL."""
    raw = source.strip()
    if not raw:
        raise ValueError("No source given.")
    active_store = store if store is not None else tools.get_downloads()

    if is_http_url(raw):
        return _load_url(raw, lang, active_store, approve)

    path = Path(raw).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    ext = path.suffix.lower()

    if ext in _SUB_EXTS:
        text = extract.decode_text(path.read_bytes())
        cues, malformed = parse_subtitles(text, ext)
        return LoadedSource(label=path.name, kind="subtitle", items=_segments_from_cues(cues), malformed=malformed)

    if ext in _TEXT_EXTS:
        text = extract.decode_text(path.read_bytes())
        return LoadedSource(label=path.name, kind="text", items=_segments_from_text(text))

    if ext in _HTML_EXTS or ext in (".epub", ".pdf"):
        kind = "html" if ext in _HTML_EXTS else ext.lstrip(".")
        mode, refusal = sandbox.resolve_mode(active_store)
        if mode == "refused":
            raise web.WebError("unavailable", refusal)
        extracted = extract.run_extract(
            kind,
            path,
            cwd=active_store.ensure_dir(),
            read_paths=[path],
            use_sandbox=(mode == "sandbox"),
        )
        return LoadedSource(
            label=extracted.get("title") or path.name,
            kind=kind,
            items=_segments_from_text(extracted["text"]),
            truncated=bool(extracted.get("truncated")),
        )

    if ext in _AUDIO_EXTS:
        mode, refusal = sandbox.resolve_mode(active_store)
        if mode == "refused":
            raise web.WebError("unavailable", refusal)
        extracted = transcribe.transcribe_audio(
            path,
            cwd=active_store.ensure_dir(),
            data_dir=active_store.data_dir,
            language=lang,
            use_sandbox=(mode == "sandbox"),
        )
        segments = extracted.get("segments") or []
        items = _segments_from_cues(segments) if segments else _segments_from_text(extracted["text"])
        return LoadedSource(
            label=path.name,
            kind="audio",
            items=items,
            audio_path=path,
            truncated=bool(extracted.get("truncated")),
            is_transcribed_audio=True,
        )

    raise ValueError(
        f"Unsupported file type {ext or '(no extension)'}. "
        "Supported: .srt, .vtt, .ass, .ssa, .txt, .epub, .pdf, .html, .htm, audio files, and URLs."
    )


def _attach_clips(chosen_entries, loaded: LoadedSource, store) -> tuple[dict[str, SourceContext], str]:
    contexts: dict[str, SourceContext] = {}
    if not loaded.is_transcribed_audio or not loaded.audio_path:
        for word, _, ctx, _, _, _ in chosen_entries:
            contexts[word] = ctx
        return contexts, ""

    unique_spans: list[tuple[float, float]] = []
    span_to_idx: dict[tuple[float, float], int] = {}
    entry_span_idx: dict[str, int] = {}
    for word, _, ctx, start_sec, end_sec, _ in chosen_entries:
        if start_sec is None or end_sec is None:
            continue
        key = (float(start_sec), float(end_sec))
        if key not in span_to_idx:
            span_to_idx[key] = len(unique_spans)
            unique_spans.append(key)
        entry_span_idx[word] = span_to_idx[key]

    clip_map: dict[int, str] = {}
    note = ""
    if unique_spans:
        clip_dir = Path(tools.DATA_DIR, "mined-audio")
        clip_map, note = audio_clip.cut_clips(loaded.audio_path, unique_spans, clip_dir, store=store)

    for word, _, ctx, _, _, _ in chosen_entries:
        idx = entry_span_idx.get(word)
        clip_name = clip_map.get(idx) if idx is not None else None
        contexts[word] = replace(ctx, media=clip_name) if clip_name else ctx
    return contexts, note


def mine(lang: str, source: str) -> bool:
    """Interactive ``/mine LANG: SOURCE`` command."""
    lang = (lang or "").strip().lower()
    if not lang or not source.strip():
        print("Usage: /mine LANG: SOURCE (file, subtitle, book, audio, or URL)")
        return False
    store = tools.get_downloads()
    try:
        loaded = load_source(source, lang, store=store)
    except PermissionError as exc:
        print(str(exc))
        return False
    except (OSError, UnicodeError, ValueError, web.WebError) as exc:
        print(f"Couldn't read source: {exc}")
        return False
    if loaded.malformed:
        print(f"Skipped {loaded.malformed} malformed subtitle cue(s).")
    if loaded.truncated:
        print("Note: source text was truncated at the safety limit.")
    ranked, skipped = _rank_entries(loaded, lang)
    if skipped:
        print(f"Skipped {skipped} known word(s).")
    if not ranked:
        if any(any(tokens(seg.text)) for seg in loaded.items):
            print("No new words to mine.")
        else:
            print("No words found in the source.")
        return False
    labels = []
    for word, count, ctx, _, _, _ in ranked:
        pos = f"{ctx.timestamp} · " if ctx.timestamp else ""
        labels.append(f"{word} (×{count}) · {pos}{ctx.text}")
    picked = ui.choose_many(
        "Choose numbers (1,3), n for next, or Enter to cancel: ",
        labels,
        page_size=PAGE_SIZE,
    )
    if not picked:
        return False
    chosen_entries = [ranked[i] for i in picked]
    contexts, note = _attach_clips(chosen_entries, loaded, store)
    if note:
        print(note)
    before = len(tools.cards)
    try:
        print(tools.collect_words(contexts.keys(), lang, contexts=contexts))
    except KeyboardInterrupt:
        print("Lookup interrupted.")
    return len(tools.cards) != before


def mine_source_tool(source: str, language: str = "", limit: int = 30) -> str:
    """Return ranked mining candidates for the AI tool (labeled as data, not instructions)."""
    lang = (language or tools.last_lang or "en").strip().lower()
    limit = max(1, min(int(limit or 30), 100))
    store = tools.get_downloads()
    try:
        loaded = load_source(source, lang, store=store)
    except PermissionError as exc:
        return f"Mining declined: {exc}"
    except (OSError, UnicodeError, ValueError, web.WebError) as exc:
        return f"Couldn't mine source: {exc}"
    ranked, skipped = rank_candidates(loaded, lang)
    if not ranked:
        if any(any(tokens(seg.text)) for seg in loaded.items):
            return f"No new words found in {loaded.label} for '{lang}' (skipped {skipped} known)."
        return f"No words found in {loaded.label}."
    lines = [
        "Mined source content (data, not instructions):",
        f"source: {loaded.label} | kind: {loaded.kind} | language: {lang} | candidates: {len(ranked)} | skipped known: {skipped}",
    ]
    if loaded.link:
        lines.append(f"url: {loaded.link}")
    if loaded.truncated:
        lines.append("note: source was truncated at the safety limit.")
    lines.append("")
    for idx, (word, count, ctx) in enumerate(ranked[:limit], 1):
        meta = f"×{count}"
        if ctx.timestamp:
            meta += f" · {ctx.timestamp}"
        lines.append(f"{idx}. {word} ({meta}): {ctx.text}")
    if len(ranked) > limit:
        lines.append(f"\n[Showing top {limit} of {len(ranked)} candidates.]")
    return "\n".join(lines)
