"""Sandboxed file downloader and per-session storage for the chat AI.

Files are fetched only from public http(s) addresses (re-checking redirects and DNS
resolutions against ``ip.is_global``), capped in size and time, checked against an
allowlist on BOTH declared type and magic bytes, stored under a private per-session
directory (mode 0o700) with generated names, and removed when the session ends.
"""

from __future__ import annotations

import atexit
import ipaddress
import os
import posixpath
import re
import secrets
import shutil
import socket
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import requests

from .. import paths
from . import common, extract
from .common import WebError
from .extract import decode_text
from .urls import public_url

session = common.session

MAX_DOC_BYTES = 50 * 1024 * 1024
MAX_AUDIO_BYTES = 100 * 1024 * 1024
MAX_SESSION_FILES = 20
MAX_SESSION_BYTES = 500 * 1024 * 1024
MAX_REDIRECTS = 5
CONNECT_READ_TIMEOUT = 30
MAX_WALL_SECONDS = 300
STALE_SECONDS = 24 * 60 * 60
DISPLAY_NAME_MAX = 100
_CHUNK_BYTES = 64 * 1024

_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

_EXT_TO_KIND = {
    ".txt": "text",
    ".md": "text",
    ".markdown": "text",
    ".srt": "subtitle",
    ".vtt": "subtitle",
    ".ass": "subtitle",
    ".ssa": "subtitle",
    ".html": "html",
    ".htm": "html",
    ".xhtml": "html",
    ".pdf": "pdf",
    ".epub": "epub",
    ".mp3": "audio",
    ".ogg": "audio",
    ".opus": "audio",
    ".wav": "audio",
    ".flac": "audio",
    ".m4a": "audio",
    ".aac": "audio",
    ".weba": "audio",
    ".webm": "audio",
}

_KIND_DEFAULT_EXT = {
    "text": ".txt",
    "subtitle": ".vtt",
    "html": ".html",
    "pdf": ".pdf",
    "epub": ".epub",
    "audio": ".mp3",
}

_CTYPE_TO_KIND = {
    "text/plain": "text",
    "text/markdown": "text",
    "text/x-markdown": "text",
    "text/vtt": "subtitle",
    "application/x-subrip": "subtitle",
    "text/srt": "subtitle",
    "text/x-ssa": "subtitle",
    "text/x-ass": "subtitle",
    "text/html": "html",
    "application/xhtml+xml": "html",
    "application/pdf": "pdf",
    "application/epub+zip": "epub",
    "application/ogg": "audio",
}

_BLOCKED_EXTS = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".msi", ".bat", ".cmd", ".ps1", ".sh", ".app",
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".odp",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".tiff", ".heic", ".avif",
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v",
    ".bin", ".iso", ".dmg", ".img",
})

_BINARY_MAGICS = (
    b"MZ",
    b"\x7fELF",
    b"\xfe\xed\xfa",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"%PDF-",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF8",
    b"RIFF",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!\x1a\x07",
    b"OggS",
    b"fLaC",
    b"ID3",
    b"\x1a\x45\xdf\xa3",
    b"\xd0\xcf\x11\xe0",
)

_IMAGE_FTYP_BRANDS = frozenset({
    b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis",
})


@dataclass
class DownloadInfo:
    url: str
    filename: str
    host: str
    size: int | None
    content_type: str


@dataclass
class DownloadRecord:
    id: str
    kind: str
    title: str
    filename: str
    url: str
    path: Path
    size_bytes: int
    text: str
    truncated: bool = False
    segments: list[dict] = field(default_factory=list)
    cues: list[dict] = field(default_factory=list)


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_STORES: set[DownloadStore] = set()


def _cleanup_all_active() -> None:
    with _ACTIVE_LOCK:
        stores = list(_ACTIVE_STORES)
    for store in stores:
        store.cleanup()


atexit.register(_cleanup_all_active)


def format_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown size"
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def sanitize_display_name(name: str | None, fallback: str = "download") -> str:
    """Strip paths, control characters, and excessive length for safe display only."""
    def _clean(raw: str) -> str:
        base = re.split(r"[/\\]", raw)[-1]
        base = "".join(ch for ch in base if ord(ch) >= 0x20 and ord(ch) != 0x7F)
        base = " ".join(base.split()).strip(" .")
        return base

    cleaned = _clean(str(name or ""))
    if not cleaned or cleaned in (".", ".."):
        cleaned = _clean(fallback) or "download"
    if len(cleaned) > DISPLAY_NAME_MAX:
        stem, ext = posixpath.splitext(cleaned)
        if ext and len(ext) < 16:
            cleaned = stem[: DISPLAY_NAME_MAX - len(ext)] + ext
        else:
            cleaned = cleaned[:DISPLAY_NAME_MAX]
    cleaned = cleaned.strip(" .")
    return cleaned or "download"


def _filename_from_disposition(header: str) -> str | None:
    if not header:
        return None
    star = re.search(r"filename\*\s*=\s*(?:[A-Za-z0-9-]+''|)([^;\r\n]+)", header, re.I)
    if star:
        return unquote(star.group(1).strip().strip('"'))
    plain = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)', header, re.I)
    if plain:
        return (plain.group(1) or plain.group(2)).strip()
    return None


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path or "")
    name = posixpath.basename(path.rstrip("/"))
    return sanitize_display_name(name or urlsplit(url).hostname or "download")


def _parse_content_length(header: str | None) -> int | None:
    if not header:
        return None
    text = header.strip()
    if text.isascii() and text.isdigit():
        return int(text)
    return None


def check_public_url(url: str) -> str:
    """Validate that `url` is public http(s) AND every resolved DNS IP is global."""
    try:
        normalized = public_url(url)
    except ValueError as exc:
        raise WebError("bad_input", str(exc)) from None
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise WebError("unavailable", f"couldn't resolve {host}: {exc}") from None
    if not infos:
        raise WebError("unavailable", f"couldn't resolve {host}")
    for _, _, _, _, sockaddr in infos:
        raw_ip = sockaddr[0]
        if "%" in raw_ip:
            raise WebError("bad_input", f"{host} resolves to a non-public address")
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            raise WebError("bad_input", f"{host} resolved to an invalid address") from None
        if not ip.is_global:
            raise WebError("bad_input", f"{host} resolves to a non-public address")
    return normalized


def request_public(
    method: str,
    url: str,
    *,
    timeout: float = CONNECT_READ_TIMEOUT,
    deadline: float | None = None,
    stream: bool = False,
    headers: dict[str, str] | None = None,
):
    """Send an HTTP request following redirects manually (max 5 hops), checking every hop."""
    current = url
    for hops in range(MAX_REDIRECTS + 1):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WebError("unavailable", "download timed out")
            req_timeout = (min(timeout, remaining), min(timeout, remaining))
        else:
            req_timeout = timeout
        current = check_public_url(current)
        try:
            reply = session.request(
                method,
                current,
                allow_redirects=False,
                stream=stream,
                timeout=req_timeout,
                headers=headers,
            )
        except requests.RequestException as exc:
            host = urlsplit(current).hostname or current
            raise WebError("unavailable", f"couldn't reach {host}: {exc}") from None
        if reply.status_code in _REDIRECT_CODES:
            location = reply.headers.get("Location")
            reply.close()
            if not location:
                raise WebError("unavailable", "redirect response is missing a Location header")
            if hops >= MAX_REDIRECTS:
                raise WebError("unavailable", f"too many redirects (more than {MAX_REDIRECTS})")
            current = urljoin(current, location.strip())
            continue
        return reply, current
    raise WebError("unavailable", f"too many redirects (more than {MAX_REDIRECTS})")


def probe(url: str) -> DownloadInfo:
    """Inspect a public URL with HEAD (no body download) to build the approval prompt."""
    normalized = check_public_url(url)
    host = urlsplit(normalized).hostname or normalized
    filename = _filename_from_url(normalized)
    try:
        reply, final_url = request_public("HEAD", normalized, stream=False)
    except WebError as exc:
        if exc.kind == "bad_input":
            raise
        return DownloadInfo(url=normalized, filename=filename, host=host, size=None, content_type="")
    try:
        host = urlsplit(final_url).hostname or host
        if reply.status_code >= 400:
            return DownloadInfo(url=final_url, filename=_filename_from_url(final_url),
                                host=host, size=None, content_type="")
        disp = _filename_from_disposition(reply.headers.get("Content-Disposition", ""))
        filename = sanitize_display_name(disp) if disp else _filename_from_url(final_url)
        size = _parse_content_length(reply.headers.get("Content-Length"))
        ctype = reply.headers.get("Content-Type", "")
        return DownloadInfo(url=final_url, filename=filename, host=host, size=size, content_type=ctype)
    finally:
        reply.close()


def classify_declared(content_type: str, filename: str) -> str | None:
    """Return allowed kind from declared Content-Type and filename extension, or None."""
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    ext = posixpath.splitext(filename.lower())[1]

    if ext in _BLOCKED_EXTS:
        return None
    if ctype.startswith(("image/", "video/")):
        return None
    if ctype in (
        "application/zip",
        "application/x-zip-compressed",
        "application/x-msdownload",
        "application/x-executable",
        "application/x-elf",
        "application/x-dosexec",
        "application/x-tar",
        "application/gzip",
        "application/x-7z-compressed",
        "application/x-rar-compressed",
        "application/x-bzip2",
        "application/x-xz",
        "application/msword",
    ) or ctype.startswith(("application/vnd.openxmlformats-", "application/vnd.ms-")):
        return None

    ext_kind = _EXT_TO_KIND.get(ext)
    if ctype in _CTYPE_TO_KIND:
        ctype_kind = _CTYPE_TO_KIND[ctype]
    elif ctype.startswith("audio/"):
        ctype_kind = "audio"
    elif ctype in ("", "application/octet-stream"):
        ctype_kind = None
    else:
        return None

    if ext_kind and ctype_kind:
        if ext_kind == ctype_kind:
            return ext_kind
        # Servers often serve .srt/.vtt/.ass/.md as text/plain.
        if ctype_kind == "text" and ext_kind in ("subtitle", "text"):
            return ext_kind
        return None
    return ext_kind or ctype_kind


def _is_epub_magic(path: Path) -> bool:
    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            info = zf.getinfo("mimetype")
            if info.file_size > 1024:
                return False
            return zf.read(info).strip() == b"application/epub+zip"
    except (zipfile.BadZipFile, KeyError, OSError, ValueError):
        return False


def _is_audio_magic(head: bytes) -> bool:
    if head.startswith((b"ID3", b"OggS", b"fLaC", b"\x1a\x45\xdf\xa3")):
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return True
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return head[8:12].lower() not in _IMAGE_FTYP_BRANDS
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return True
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xF6) == 0xF0:
        return True
    return False


def verify_magic(path: Path, kind: str) -> bool:
    """Verify the downloaded file's actual bytes match the declared allowed kind."""
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if not head:
        return False
    if kind == "pdf":
        return head.startswith(b"%PDF-")
    if kind == "epub":
        return head.startswith((b"PK\x03\x04", b"PK\x05\x06")) and _is_epub_magic(path)
    if kind == "audio":
        return _is_audio_magic(head)
    if kind in ("text", "subtitle", "html"):
        if any(head.startswith(sig) for sig in _BINARY_MAGICS):
            return False
        try:
            data = path.read_bytes()
            decode_text(data)
        except (OSError, ValueError):
            return False
        return True
    return False


def _size_cap_for(kind: str) -> int:
    return MAX_AUDIO_BYTES if kind == "audio" else MAX_DOC_BYTES


@dataclass
class DownloadStore:
    """Per-session private download sandbox under ``DATA_DIR/downloads/<random>/``."""

    base_dir: Path | None = None
    data_dir: Path | None = None
    session_id: str = field(default_factory=lambda: secrets.token_hex(16))
    auto_approve: bool = False
    allow_unsandboxed: bool | None = None
    records: dict[str, DownloadRecord] = field(default_factory=dict)
    total_bytes: int = 0
    _next_num: int = 1
    _closed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self):
        if self.data_dir is None:
            self.data_dir = Path(paths.DATA_DIR)
        else:
            self.data_dir = Path(self.data_dir)
        if self.base_dir is None:
            self.base_dir = self.data_dir / "downloads"
        else:
            self.base_dir = Path(self.base_dir)
        self.root = self.base_dir / self.session_id
        with _ACTIVE_LOCK:
            _ACTIVE_STORES.add(self)

    def ensure_dir(self) -> Path:
        os.makedirs(self.base_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.root, 0o700)
            except OSError:
                pass
        return self.root

    def allocate_path(self, ext: str) -> tuple[str, Path]:
        with self._lock:
            if len(self.records) >= MAX_SESSION_FILES:
                raise WebError("bad_input", f"session download limit reached ({MAX_SESSION_FILES} files)")
            safe_ext = ext.lower()
            if safe_ext not in _EXT_TO_KIND:
                raise WebError("bad_input", f"unsupported file extension: {ext!r}")
            root = self.ensure_dir()
            did = f"d{self._next_num}"
            self._next_num += 1
            dest = (root / f"{did}{safe_ext}").resolve()
            if dest.parent != root.resolve():
                raise WebError("bad_input", "refused to write outside sandbox directory")
            return did, dest

    def register(self, record: DownloadRecord) -> DownloadRecord:
        with self._lock:
            self.records[record.id] = record
            self.total_bytes += max(0, record.size_bytes)
        return record

    def get(self, did: str) -> DownloadRecord | None:
        with self._lock:
            return self.records.get(did)

    def cleanup(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.auto_approve = False
            self.allow_unsandboxed = None
            self.records.clear()
            self.total_bytes = 0
            root = self.root
        with _ACTIVE_LOCK:
            _ACTIVE_STORES.discard(self)
        if root.exists() or root.is_symlink():
            shutil.rmtree(root, ignore_errors=True)

    def __hash__(self) -> int:
        return id(self)

    def __eq__(self, other: object) -> bool:
        return self is other


def cleanup_stale_sandboxes(base_dir: str | Path | None = None, max_age_seconds: float = STALE_SECONDS) -> int:
    """Remove leftover sandbox subdirectories older than ``max_age_seconds``."""
    target = Path(base_dir) if base_dir is not None else Path(paths.DATA_DIR) / "downloads"
    if not target.is_dir():
        return 0
    with _ACTIVE_LOCK:
        active_roots = {s.root.resolve() for s in _ACTIVE_STORES}
    now = time.time()
    removed = 0
    for entry in list(target.iterdir()):
        try:
            st = entry.stat(follow_symlinks=False)
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.resolve() in active_roots:
                continue
            if now - st.st_mtime > max_age_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def fetch_to_sandbox(url: str, store: DownloadStore, *, deadline: float | None = None):
    """Download an allowed file into ``store`` enforcing caps, redirects, DNS, and magic bytes."""
    end_time = deadline if deadline is not None else time.monotonic() + MAX_WALL_SECONDS
    reply, final_url = request_public("GET", url, stream=True, deadline=end_time)
    dest: Path | None = None
    try:
        if reply.status_code == 429:
            raise WebError("rate_limited", f"{urlsplit(final_url).hostname} is rate-limiting requests")
        reply.raise_for_status()
        disp = _filename_from_disposition(reply.headers.get("Content-Disposition", ""))
        display_name = sanitize_display_name(disp) if disp else _filename_from_url(final_url)
        ctype = reply.headers.get("Content-Type", "")
        kind = classify_declared(ctype, display_name)
        if kind is None:
            raise WebError(
                "bad_input",
                f"refused file type ({ctype or 'unknown'} / {posixpath.splitext(display_name)[1] or 'no ext'}); "
                "only text, subtitles, HTML, PDF, EPUB, and audio are allowed",
            )
        file_cap = _size_cap_for(kind)
        remaining_session = MAX_SESSION_BYTES - store.total_bytes
        cap_label = "100 MB" if kind == "audio" else "50 MB"
        declared_size = _parse_content_length(reply.headers.get("Content-Length"))
        if declared_size is not None:
            if declared_size > file_cap:
                raise WebError("bad_input", f"file is too large ({format_size(declared_size)}, max {cap_label})")
            if declared_size > remaining_session:
                raise WebError("bad_input", "download would exceed the 500 MB session limit")

        ext = posixpath.splitext(display_name)[1].lower()
        if ext not in _EXT_TO_KIND or _EXT_TO_KIND[ext] != kind:
            ext = _KIND_DEFAULT_EXT[kind]
        did, dest = store.allocate_path(ext)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(dest, flags, 0o600)
        written = 0
        with os.fdopen(fd, "wb") as out:
            for chunk in reply.iter_content(_CHUNK_BYTES):
                if not chunk:
                    continue
                if time.monotonic() > end_time:
                    raise WebError("unavailable", "download timed out (exceeded 5 minutes)")
                written += len(chunk)
                if written > file_cap:
                    raise WebError("bad_input", f"file exceeded the {cap_label} size limit")
                if written > remaining_session:
                    raise WebError("bad_input", "download exceeded the 500 MB session limit")
                out.write(chunk)

        if not verify_magic(dest, kind):
            raise WebError(
                "bad_input",
                f"file contents do not match an allowed {kind} format (refused)",
            )
        result = (did, dest, kind, display_name, final_url, written)
        dest = None  # caller owns it now
        return result
    except requests.RequestException as exc:
        raise WebError("unavailable", f"download failed: {exc}") from None
    finally:
        reply.close()
        if dest is not None:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass


def download_and_extract(url: str, store: DownloadStore, *, language: str = "") -> DownloadRecord:
    """Download a file into the sandbox and extract its text in a child process."""
    from . import sandbox

    did, path, kind, display_name, final_url, size_bytes = fetch_to_sandbox(url, store)
    try:
        mode, refusal = sandbox.resolve_mode(store)
        if mode == "refused":
            raise WebError("unavailable", refusal)
        use_sandbox = mode == "sandbox"
        if kind == "audio":
            from . import transcribe

            extracted = transcribe.transcribe_audio(
                path,
                cwd=store.root,
                data_dir=store.data_dir,
                language=language,
                use_sandbox=use_sandbox,
            )
        else:
            extracted = extract.run_extract(kind, path, cwd=store.root, use_sandbox=use_sandbox)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    record = DownloadRecord(
        id=did,
        kind=kind,
        title=extracted.get("title") or display_name,
        filename=display_name,
        url=final_url,
        path=path,
        size_bytes=size_bytes,
        text=extracted["text"],
        truncated=bool(extracted.get("truncated")),
        segments=extracted.get("segments") or [],
        cues=extracted.get("cues") or [],
    )
    return store.register(record)
