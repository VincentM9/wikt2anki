"""Extract plain text from downloaded files in an isolated child process.

Runnable as ``python -m wikt2anki.web.extract <kind> <path>``.

Security / containment note:
    By default, ``run_extract`` runs inside the platform's OS sandbox via
    ``wikt2anki.web.sandbox`` (bubblewrap on Linux, Seatbelt on macOS, AppContainer on
    Windows) with ``network=False`` and read access restricted to the session directory
    (plus the Whisper model cache for audio). When no OS sandbox is available and the
    user approves weaker containment for the session, ``use_sandbox=False`` falls back
    to ``python -I`` with a reduced environment, unreachable proxy variables,
    ``HF_HUB_OFFLINE=1``, a wall-clock timeout, and (on POSIX) ``setrlimit`` caps.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import posixpath
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from .common import WebError

MAX_EXTRACTED_CHARS = 2_000_000
MAX_PDF_PAGES = 1000
MAX_EPUB_ENTRIES = 2000
MAX_EPUB_UNCOMPRESSED = 200 * 1024 * 1024
DOC_TIMEOUT = 120
TRANSCRIBE_TIMEOUT = 1800
_DOC_MEM_LIMIT = 2 * 1024 * 1024 * 1024
_FSIZE_LIMIT = 10 * 1024 * 1024
_CHUNK = 64 * 1024

_PACKAGE_ROOT = str(Path(__file__).resolve().parents[2])

# Executed under `python -I`, which ignores cwd and PYTHONPATH so planted files in the
# sandbox directory cannot shadow stdlib or package imports.
# Load the wikt2anki package straight from its own folder. Putting the repo root
# on sys.path would need the sandbox to let the child list the repo root, which
# the Windows AppContainer (rightly) does not.
PACKAGE_IMPORT = (
    "import sys, importlib.util as _u; "
    "root = sys.argv.pop(1); "
    "_d = root + '/wikt2anki'; "
    "_s = _u.spec_from_file_location('wikt2anki', _d + '/__init__.py', submodule_search_locations=[_d]); "
    "_m = _u.module_from_spec(_s); sys.modules['wikt2anki'] = _m; _s.loader.exec_module(_m); "
)

BOOTSTRAP = (
    PACKAGE_IMPORT
    + "from wikt2anki.web import extract; "
    "extract.apply_limits(sys.argv.pop(1)); "
    "raise SystemExit(extract.main(sys.argv[1:]))"
)

_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4",
    "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section",
    "table", "tr", "ul",
})
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})
_SUB_TIMING = re.compile(
    r"^(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3}(?:\s+.*)?$"
)
_SUB_TIMING_CAP = re.compile(
    r"^((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{3})(?:\s+.*)?$"
)
_INLINE_TAG = re.compile(r"<[^>]*>|\{\\[^}]*\}")


def _parse_stamp_seconds(stamp: str) -> float | None:
    parts = stamp.strip().replace(",", ".").split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        return None
    return None


def _collapse_cues(cues: list[dict]) -> list[dict]:
    out: list[dict] = []
    for cue in cues:
        text = cue["text"]
        if not text:
            continue
        if out and text == out[-1]["text"]:
            out[-1]["end"] = max(out[-1]["end"], cue["end"])
            continue
        if out and text.startswith(out[-1]["text"] + " "):
            out[-1]["text"] = text
            out[-1]["end"] = max(out[-1]["end"], cue["end"])
            continue
        out.append(dict(cue))
    return out


def subtitles_to_cues(raw: str) -> list[dict]:
    """Extract timed cues ``{"start": float, "end": float, "text": str}`` from SRT/VTT/ASS/SSA."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cues: list[dict] = []
    if re.search(r"^\[Events\]|^Dialogue:", normalized, re.M | re.I):
        start_idx, end_idx, text_idx = 1, 2, 9
        in_events = False
        for raw_line in normalized.splitlines():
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
                    continue
                s = _parse_stamp_seconds(parts[start_idx])
                e = _parse_stamp_seconds(parts[end_idx])
                if s is None or e is None:
                    continue
                text = parts[text_idx].replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
                text = html.unescape(_INLINE_TAG.sub("", text))
                text = " ".join(text.split())
                if text:
                    cues.append({"start": round(s, 3), "end": round(e, 3), "text": text})
        return _collapse_cues(cues)

    raw_lines = normalized.split("\n")
    skip_block = False
    in_header = True
    i = 0
    while i < len(raw_lines):
        stripped = raw_lines[i].strip()
        if not stripped:
            skip_block = False
            in_header = False
            i += 1
            continue
        if skip_block:
            i += 1
            continue
        upper = stripped.upper()
        if in_header and (
            upper.startswith("WEBVTT")
            or upper.startswith("KIND:")
            or upper.startswith("LANGUAGE:")
            or upper.startswith("NOTE")
            or upper.startswith("STYLE")
            or upper.startswith("REGION")
        ):
            if upper.startswith(("NOTE", "STYLE", "REGION")):
                skip_block = True
            i += 1
            continue
        if upper.startswith(("NOTE ", "NOTE\t", "STYLE", "REGION")) or upper == "NOTE":
            skip_block = True
            i += 1
            continue
        in_header = False
        match = _SUB_TIMING_CAP.match(stripped)
        if not match:
            i += 1
            continue
        s = _parse_stamp_seconds(match.group(1))
        e = _parse_stamp_seconds(match.group(2))
        i += 1
        text_lines = []
        while i < len(raw_lines) and raw_lines[i].strip():
            cleaned = html.unescape(_INLINE_TAG.sub("", raw_lines[i].strip()))
            cleaned = " ".join(cleaned.split())
            if cleaned:
                text_lines.append(cleaned)
            i += 1
        if s is not None and e is not None and text_lines:
            cues.append({"start": round(s, 3), "end": round(e, 3), "text": " ".join(text_lines)})
    return _collapse_cues(cues)


def decode_text(data: bytes) -> str:
    """Decode text bytes: UTF-8 BOM, UTF-16 BOM, or UTF-8/cp1252/latin-1 if NUL-free."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise ValueError("binary data (contains NUL bytes)")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("cp1252")
        except UnicodeDecodeError:
            return data.decode("latin-1")


class _TextHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "title" and not self._skip:
            self._in_title = True
        elif tag in _BLOCK_TAGS and not self._skip:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in _BLOCK_TAGS and not self._skip:
            self._parts.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._parts.append(data)

    def result(self) -> tuple[str | None, str]:
        title = " ".join("".join(self._title_parts).split()) or None
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        cleaned: list[str] = []
        blank = False
        for line in lines:
            if not line:
                if cleaned and not blank:
                    cleaned.append("")
                blank = True
            else:
                cleaned.append(line)
                blank = False
        return title, "\n".join(cleaned).strip()


def html_to_text(markup: str) -> tuple[str | None, str]:
    parser = _TextHTMLParser()
    parser.feed(markup)
    parser.close()
    return parser.result()


def _collapse_lines(lines: list[str]) -> str:
    """Collapse exact consecutive duplicates and progressive auto-caption prefixes."""
    out: list[str] = []
    for line in lines:
        if not line:
            continue
        if out and line == out[-1]:
            continue
        if out and line.startswith(out[-1] + " "):
            out[-1] = line
            continue
        out.append(line)
    return "\n".join(out)


def _ass_to_text(raw: str) -> str:
    text_idx = 9
    in_events = False
    lines: list[str] = []
    for raw_line in raw.splitlines():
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
            if "text" in cols:
                text_idx = cols.index("text")
            continue
        if line.lower().startswith("dialogue:"):
            payload = line.split(":", 1)[1]
            parts = payload.split(",", text_idx)
            if len(parts) <= text_idx:
                continue
            text = parts[text_idx].replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
            text = html.unescape(_INLINE_TAG.sub("", text))
            text = " ".join(text.split())
            if text:
                lines.append(text)
    return _collapse_lines(lines)


def subtitles_to_text(raw: str) -> str:
    """Convert SRT, VTT, or ASS/SSA subtitles to plain text with rolling lines collapsed."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"^\[Events\]|^Dialogue:", normalized, re.M | re.I):
        return _ass_to_text(normalized)

    lines: list[str] = []
    raw_lines = normalized.split("\n")
    skip_block = False
    in_header = True
    i = 0
    while i < len(raw_lines):
        stripped = raw_lines[i].strip()
        if not stripped:
            skip_block = False
            in_header = False
            i += 1
            continue
        if skip_block:
            i += 1
            continue
        upper = stripped.upper()
        if in_header and (
            upper.startswith("WEBVTT")
            or upper.startswith("KIND:")
            or upper.startswith("LANGUAGE:")
            or upper.startswith("NOTE")
            or upper.startswith("STYLE")
            or upper.startswith("REGION")
        ):
            if upper.startswith(("NOTE", "STYLE", "REGION")):
                skip_block = True
            i += 1
            continue
        if upper.startswith(("NOTE ", "NOTE\t", "STYLE", "REGION")) or upper == "NOTE":
            skip_block = True
            i += 1
            continue
        in_header = False
        if _SUB_TIMING.match(stripped):
            i += 1
            continue
        if stripped.isdigit() and i + 1 < len(raw_lines) and _SUB_TIMING.match(raw_lines[i + 1].strip()):
            i += 1
            continue
        cleaned = html.unescape(_INLINE_TAG.sub("", stripped))
        cleaned = " ".join(cleaned.split())
        if cleaned:
            lines.append(cleaned)
        i += 1
    return _collapse_lines(lines)


def _cap_text(text: str, *, extra_truncated: bool = False) -> tuple[str, bool]:
    if len(text) > MAX_EXTRACTED_CHARS:
        return text[:MAX_EXTRACTED_CHARS], True
    return text, extra_truncated


def _read_zip_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, tracker: list[int]) -> bytes:
    out = bytearray()
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            tracker[0] += len(chunk)
            if tracker[0] > MAX_EPUB_UNCOMPRESSED:
                raise ValueError("EPUB uncompressed size exceeds 200 MB limit")
            out.extend(chunk)
    return bytes(out)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def extract_epub(path: Path) -> dict:
    with zipfile.ZipFile(str(path), "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_EPUB_ENTRIES:
            raise ValueError(f"EPUB has too many archive entries (max {MAX_EPUB_ENTRIES})")
        declared_total = sum(max(0, info.file_size) for info in infos)
        if declared_total > MAX_EPUB_UNCOMPRESSED:
            raise ValueError("EPUB uncompressed size exceeds 200 MB limit")

        by_name: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            by_name.setdefault(info.filename, info)

        tracker = [0]
        mime_info = by_name.get("mimetype")
        if mime_info is None or mime_info.file_size > 1024:
            raise ValueError("not a valid EPUB (missing or invalid mimetype)")
        if _read_zip_bounded(zf, mime_info, tracker).strip() != b"application/epub+zip":
            raise ValueError("not a valid EPUB (unexpected mimetype)")

        container_info = by_name.get("META-INF/container.xml")
        if container_info is None:
            raise ValueError("not a valid EPUB (missing container.xml)")
        container_xml = ET.fromstring(_read_zip_bounded(zf, container_info, tracker))
        opf_path = None
        for elem in container_xml.iter():
            if _local_tag(elem.tag) == "rootfile":
                opf_path = elem.attrib.get("full-path")
                if opf_path:
                    break
        if not opf_path:
            raise ValueError("not a valid EPUB (missing OPF path)")
        opf_path = posixpath.normpath(unquote(opf_path)).lstrip("/")
        if opf_path.startswith("..") or opf_path not in by_name:
            raise ValueError("not a valid EPUB (OPF file not found)")

        opf_dir = posixpath.dirname(opf_path)
        opf_xml = ET.fromstring(_read_zip_bounded(zf, by_name[opf_path], tracker))

        title = None
        manifest: dict[str, tuple[str, str]] = {}
        spine_ids: list[str] = []
        for elem in opf_xml.iter():
            name = _local_tag(elem.tag)
            if name == "title" and title is None and elem.text and elem.text.strip():
                title = elem.text.strip()
            elif name == "item":
                item_id = elem.attrib.get("id")
                href = elem.attrib.get("href")
                mtype = (elem.attrib.get("media-type") or "").strip().lower()
                if item_id and href:
                    manifest[item_id] = (href, mtype)
            elif name == "itemref":
                idref = elem.attrib.get("idref")
                if idref:
                    spine_ids.append(idref)

        parts: list[str] = []
        total_chars = 0
        truncated = False
        for idref in spine_ids:
            entry = manifest.get(idref)
            if not entry:
                continue
            href, mtype = entry
            rel = unquote(href.split("#", 1)[0])
            member = posixpath.normpath(posixpath.join(opf_dir, rel)).lstrip("/")
            if member.startswith("..") or member not in by_name:
                continue
            suffix = posixpath.splitext(member)[1].lower()
            if mtype not in ("application/xhtml+xml", "text/html") and suffix not in (".xhtml", ".html", ".htm"):
                continue
            raw_bytes = _read_zip_bounded(zf, by_name[member], tracker)
            markup = decode_text(raw_bytes)
            _, text = html_to_text(markup)
            if text:
                parts.append(text)
                total_chars += len(text) + 2
                if total_chars >= MAX_EXTRACTED_CHARS:
                    truncated = True
                    break

        combined, truncated = _cap_text("\n\n".join(parts), extra_truncated=truncated)
        return {"title": title, "text": combined, "truncated": truncated}


def extract_pdf(path: Path) -> dict:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            unlocked = reader.decrypt("")
        except Exception:
            unlocked = 0
        if not unlocked:
            raise ValueError("PDF is encrypted and requires a password")

    meta = reader.metadata
    title = None
    if meta is not None:
        raw_title = getattr(meta, "title", None)
        if raw_title and str(raw_title).strip():
            title = str(raw_title).strip()

    total_pages = len(reader.pages)
    limit = min(total_pages, MAX_PDF_PAGES)
    parts: list[str] = []
    total_chars = 0
    truncated = total_pages > MAX_PDF_PAGES
    for idx in range(limit):
        try:
            page_text = reader.pages[idx].extract_text() or ""
        except Exception:
            continue
        cleaned = page_text.strip()
        if cleaned:
            parts.append(cleaned)
            total_chars += len(cleaned) + 2
            if total_chars >= MAX_EXTRACTED_CHARS:
                truncated = True
                break

    combined, truncated = _cap_text("\n\n".join(parts), extra_truncated=truncated)
    return {"title": title, "text": combined, "truncated": truncated}


def extract_file(
    kind: str,
    path: str | Path,
    *,
    language: str = "",
    model_name: str = "base",
    model_cache: str = "",
) -> dict:
    file_path = Path(path)
    if kind == "text":
        text, truncated = _cap_text(decode_text(file_path.read_bytes()))
        return {"title": None, "text": text, "truncated": truncated}
    if kind == "subtitle":
        raw_sub = decode_text(file_path.read_bytes())
        text, truncated = _cap_text(subtitles_to_text(raw_sub))
        return {"title": None, "text": text, "truncated": truncated, "cues": subtitles_to_cues(raw_sub)}
    if kind == "html":
        title, text = html_to_text(decode_text(file_path.read_bytes()))
        text, truncated = _cap_text(text)
        return {"title": title, "text": text, "truncated": truncated}
    if kind == "pdf":
        return extract_pdf(file_path)
    if kind == "epub":
        return extract_epub(file_path)
    if kind == "audio":
        from .transcribe import transcribe_segments_in_child

        res = transcribe_segments_in_child(
            file_path,
            language=language,
            model_name=model_name,
            model_cache=model_cache,
        )
        text, truncated = _cap_text(res["text"])
        return {"title": None, "text": text, "truncated": truncated, "segments": res["segments"]}
    raise ValueError(f"unsupported file kind: {kind!r}")


def child_env(*, network: bool = False) -> dict[str, str]:
    """Minimal child environment.

    When ``network=False`` (default), adds ``HF_HUB_OFFLINE=1``, ``TRANSFORMERS_OFFLINE=1``,
    and unreachable proxy variables for defense-in-depth (and for the non-sandbox fallback).
    When ``network=True`` (used for the yt-dlp captions child), omits those dead proxy
    and offline variables so the child can reach the video site over HTTPS.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    if not network:
        env.update({
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "ALL_PROXY": "http://127.0.0.1:9",
            "http_proxy": "http://127.0.0.1:9",
            "https_proxy": "http://127.0.0.1:9",
            "all_proxy": "http://127.0.0.1:9",
            "NO_PROXY": "",
            "no_proxy": "",
        })
    for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME"):
        if key in os.environ:
            env[key] = os.environ[key]
    if network:
        for key in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            if key in os.environ:
                env[key] = os.environ[key]
    return env


def _limits_arg(mem_limit: int | None, cpu_limit: int) -> str:
    return f"{mem_limit or 0},{cpu_limit},{_FSIZE_LIMIT}"


def apply_limits(spec: str) -> None:
    """Lower this (child) process's own POSIX resource limits: "address_space,cpu,fsize".

    Done in the child rather than with subprocess's preexec_fn, which isn't safe when the
    parent has threads (the desktop app runs tools on worker threads). 0 means no limit.
    """
    if os.name == "nt":
        return
    try:
        import resource
    except ImportError:
        return
    try:
        mem, cpu, fsize = (int(part) for part in spec.split(","))
    except ValueError:
        return
    for res, soft in ((resource.RLIMIT_AS, mem), (resource.RLIMIT_CPU, cpu),
                      (resource.RLIMIT_FSIZE, fsize)):
        if soft <= 0:
            continue
        try:
            _, hard = resource.getrlimit(res)
            target = soft if hard == resource.RLIM_INFINITY else min(soft, hard)
            resource.setrlimit(res, (target, hard))
        except (OSError, ValueError):
            pass  # e.g. macOS doesn't support lowering RLIMIT_AS


def run_extract(
    kind: str,
    path: str | Path,
    *,
    cwd: str | Path,
    language: str = "",
    model_name: str = "base",
    model_cache: str = "",
    timeout: int | None = None,
    read_paths: list[str | Path] | tuple[str | Path, ...] | None = None,
    use_sandbox: bool = True,
) -> dict:
    """Run ``extract_file`` in an isolated child process and return its JSON dict."""
    is_audio = kind == "audio"
    limit = timeout if timeout is not None else (TRANSCRIBE_TIMEOUT if is_audio else DOC_TIMEOUT)
    mem_limit = None if is_audio else _DOC_MEM_LIMIT  # ML runtimes reserve huge virtual memory
    cmd = [sys.executable, "-I", "-c", BOOTSTRAP, _PACKAGE_ROOT, _limits_arg(mem_limit, limit),
           kind, str(path)]
    if language:
        cmd.extend(["--language", language])
    if model_name:
        cmd.extend(["--model", model_name])
    if model_cache:
        cmd.extend(["--model-cache", str(model_cache)])

    env = child_env(network=False)
    try:
        if use_sandbox:
            from . import sandbox

            if read_paths is None:
                ro: list[str | Path] = [cwd]
                parent = Path(path).parent
                if Path(parent).resolve() != Path(cwd).resolve():
                    ro.append(parent)
                if model_cache:
                    ro.append(model_cache)
            else:
                ro = list(read_paths)
            proc = sandbox.run(
                cmd,
                cwd=cwd,
                env=env,
                timeout=limit,
                read_paths=ro,
                write_paths=(),
                network=False,
                mem_limit=mem_limit,
            )
        else:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=limit,
            )
    except subprocess.TimeoutExpired:
        raise WebError("unavailable", f"extraction timed out after {limit} seconds") from None
    except OSError as exc:
        raise WebError("unavailable", f"couldn't start extractor process: {exc}") from None

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        raise WebError("unavailable", f"couldn't extract content: {detail[:400]}")

    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise WebError("unavailable", "extractor returned invalid output") from None
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise WebError("unavailable", "extractor returned malformed output")

    text, truncated = _cap_text(data["text"], extra_truncated=bool(data.get("truncated")))
    title = data.get("title")
    out = {"title": title if isinstance(title, str) and title.strip() else None,
           "text": text, "truncated": truncated}
    for key in ("segments", "cues"):
        raw_items = data.get(key)
        if isinstance(raw_items, list):
            clean = []
            for item in raw_items:
                if (isinstance(item, dict)
                        and isinstance(item.get("start"), (int, float))
                        and isinstance(item.get("end"), (int, float))
                        and isinstance(item.get("text"), str)
                        and item["text"].strip()):
                    clean.append({
                        "start": max(0.0, float(item["start"])),
                        "end": max(0.0, float(item["end"])),
                        "text": item["text"].strip(),
                    })
            out[key] = clean
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract plain text from a downloaded file.")
    parser.add_argument("kind", choices=("text", "subtitle", "html", "pdf", "epub", "audio"))
    parser.add_argument("path")
    parser.add_argument("--language", default="")
    parser.add_argument("--model", default="base")
    parser.add_argument("--model-cache", default="")
    args = parser.parse_args(argv)
    try:
        result = extract_file(
            args.kind,
            args.path,
            language=args.language,
            model_name=args.model,
            model_cache=args.model_cache,
        )
    except Exception as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
