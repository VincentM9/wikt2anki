"""Fetch video captions only (never video or audio streams) via yt-dlp.

yt-dlp runs inside a sandboxed child process (``network=True``, ``read_paths=()``,
``write_paths=[session_dir]``), and the saved subtitle file is then extracted in a
second offline sandboxed child process (``network=False``).

Note: yt-dlp makes its own HTTP requests internally, so only the starting URL can be
checked with ``public_url`` before handing it to yt-dlp.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import downloads, extract, sandbox
from .common import WebError
from .urls import public_url

_ALLOWED_SUB_EXTS = frozenset({".vtt", ".srt", ".ass", ".ssa"})
CAPTIONS_TIMEOUT = 120
_PACKAGE_ROOT = str(Path(__file__).resolve().parents[2])

CAPTIONS_BOOTSTRAP = (
    "import sys; "
    "root = sys.argv.pop(1); "
    "sys.path.insert(0, root); "
    "from wikt2anki.web import captions, extract; "
    "extract.apply_limits(sys.argv.pop(1)); "
    "raise SystemExit(captions.main(sys.argv[1:]))"
)


def _base_lang(language: str) -> str:
    return (language or "en").strip().lower().replace("_", "-")


def _match_language(available: dict | None, wanted: str) -> str | None:
    if not isinstance(available, dict) or not available:
        return None
    target = _base_lang(wanted)
    primary = target.split("-", 1)[0]
    keys = list(available.keys())
    for key in keys:
        if key.lower().replace("_", "-") == target:
            return key
    for key in keys:
        norm = key.lower().replace("_", "-")
        if norm.startswith(target + "-"):
            return key
    if primary != target:
        for key in keys:
            norm = key.lower().replace("_", "-")
            if norm == primary or norm.startswith(primary + "-"):
                return key
    return None


def _base_opts(outtmpl: str, lang_list: list[str]) -> dict:
    return {
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": lang_list,
        "subtitlesformat": "vtt/srt/best",
        "noplaylist": True,
        "cookiefile": None,
        "cookiesfrombrowser": None,
        "postprocessors": [],
        "ignoreconfig": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "outtmpl": outtmpl,
        "restrictfilenames": True,
    }


def _find_created_files(sandbox_dir: Path, did: str) -> list[Path]:
    found: list[Path] = []
    if not sandbox_dir.is_dir():
        return found
    root_resolved = sandbox_dir.resolve()
    for entry in sorted(sandbox_dir.iterdir()):
        if not entry.name.startswith(f"{did}."):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        if entry.resolve().parent != root_resolved:
            continue
        found.append(entry)
    return found


def _cleanup_files(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _download_in_child(clean_url: str, out_dir: Path, did: str, language: str) -> dict:
    try:
        import yt_dlp
    except ImportError:
        return {"ok": False, "kind": "unavailable", "error": "yt-dlp is not installed"}

    outtmpl = str(out_dir / f"{did}.%(ext)s")
    wanted = _base_lang(language)
    primary = wanted.split("-", 1)[0]
    lang_patterns = [wanted] if wanted == primary else [wanted, primary]
    lang_patterns.append(f"{primary}.*")

    created_files: list[Path] = []
    try:
        with yt_dlp.YoutubeDL(_base_opts(outtmpl, lang_patterns)) as ydl:
            info = ydl.extract_info(clean_url, download=False)
        if not isinstance(info, dict):
            return {"ok": False, "kind": "unavailable", "error": "couldn't read video caption metadata"}

        human = info.get("subtitles") or {}
        auto = info.get("automatic_captions") or {}
        chosen = _match_language(human, wanted)
        is_human = chosen is not None
        if chosen is None:
            chosen = _match_language(auto, wanted)
        if chosen is None:
            avail = sorted(set(list(human.keys()) + list(auto.keys())))
            if avail:
                sample = ", ".join(avail[:30])
                more = f" (+{len(avail) - 30} more)" if len(avail) > 30 else ""
                return {
                    "ok": False,
                    "kind": "unavailable",
                    "error": f"no captions in '{wanted}' (available: {sample}{more})",
                }
            return {"ok": False, "kind": "unavailable", "error": "this video has no captions available"}

        dl_opts = _base_opts(outtmpl, [chosen])
        dl_opts["writesubtitles"] = is_human
        dl_opts["writeautomaticsub"] = not is_human
        with yt_dlp.YoutubeDL(dl_opts) as ydl:
            ydl.download([clean_url])

        created_files = _find_created_files(out_dir, did)
        if not created_files:
            return {
                "ok": False,
                "kind": "unavailable",
                "error": f"yt-dlp didn't save a caption file for '{chosen}'",
            }

        sub_file = created_files[0]
        if sub_file.suffix.lower() not in _ALLOWED_SUB_EXTS:
            _cleanup_files(created_files)
            return {
                "ok": False,
                "kind": "bad_input",
                "error": f"unexpected caption format: {sub_file.suffix}",
            }

        return {
            "ok": True,
            "title": info.get("title") or "video captions",
            "path": str(sub_file),
            "chosen": chosen,
        }
    except Exception as exc:
        _cleanup_files(created_files or _find_created_files(out_dir, did))
        return {"ok": False, "kind": "unavailable", "error": f"couldn't fetch captions: {exc}"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch video captions via yt-dlp.")
    parser.add_argument("url")
    parser.add_argument("out_dir")
    parser.add_argument("did")
    parser.add_argument("--language", default="en")
    args = parser.parse_args(argv)
    result = _download_in_child(args.url, Path(args.out_dir), args.did, args.language)
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def fetch_captions(url: str, store: downloads.DownloadStore, *, language: str = "en") -> downloads.DownloadRecord:
    """Download captions for a video page in a sandboxed child and extract them offline."""
    try:
        # yt-dlp makes its own requests internally, so only the starting URL can be checked here.
        clean_url = public_url(url)
    except ValueError as exc:
        raise WebError("bad_input", str(exc)) from None

    mode, refusal = sandbox.resolve_mode(store)
    if mode == "refused":
        raise WebError("unavailable", refusal)
    use_sandbox = mode == "sandbox"

    did, reserved_path = store.allocate_path(".vtt")
    sandbox_dir = store.ensure_dir()
    wanted = _base_lang(language)
    limits_spec = f"0,{CAPTIONS_TIMEOUT},{downloads.MAX_DOC_BYTES}"
    cmd = [
        sys.executable,
        "-I",
        "-c",
        CAPTIONS_BOOTSTRAP,
        _PACKAGE_ROOT,
        limits_spec,
        clean_url,
        str(sandbox_dir),
        did,
        "--language",
        wanted,
    ]
    env = extract.child_env(network=True)

    sub_file: Path | None = None
    try:
        try:
            if use_sandbox:
                proc = sandbox.run(
                    cmd,
                    cwd=sandbox_dir,
                    env=env,
                    timeout=CAPTIONS_TIMEOUT,
                    read_paths=(),
                    write_paths=(sandbox_dir,),
                    network=True,
                )
            else:
                proc = subprocess.run(
                    cmd,
                    cwd=str(sandbox_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=CAPTIONS_TIMEOUT,
                )
        except subprocess.TimeoutExpired:
            raise WebError("unavailable", f"fetching captions timed out after {CAPTIONS_TIMEOUT} seconds") from None
        except OSError as exc:
            raise WebError("unavailable", f"couldn't start captions process: {exc}") from None

        data = None
        if proc.stdout:
            try:
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict) and "ok" in parsed:
                    data = parsed
            except ValueError:
                data = None

        if data is None:
            detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
            raise WebError("unavailable", f"couldn't fetch captions: {detail[:400]}")

        if not data.get("ok"):
            kind = data.get("kind") if data.get("kind") in ("bad_input", "unavailable") else "unavailable"
            raise WebError(kind, str(data.get("error") or "couldn't fetch captions"))

        raw_path = data.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise WebError("unavailable", "captions process did not return a file path")

        candidate = Path(raw_path)
        root_resolved = sandbox_dir.resolve()
        if (
            candidate.is_symlink()
            or not candidate.is_file()
            or candidate.resolve().parent != root_resolved
            or not candidate.name.startswith(f"{did}.")
        ):
            raise WebError("bad_input", "captions process returned an invalid file path")

        sub_file = candidate
        if sub_file.suffix.lower() not in _ALLOWED_SUB_EXTS:
            raise WebError("bad_input", f"unexpected caption format: {sub_file.suffix}")
        size_bytes = sub_file.stat().st_size
        if size_bytes > downloads.MAX_DOC_BYTES:
            raise WebError("bad_input", "caption file exceeds the 50 MB size limit")
        if store.total_bytes + size_bytes > downloads.MAX_SESSION_BYTES:
            raise WebError("bad_input", "download would exceed the 500 MB session limit")

        extracted = extract.run_extract("subtitle", sub_file, cwd=sandbox_dir, use_sandbox=use_sandbox)
        title = downloads.sanitize_display_name(data.get("title") or "video captions")
        record = downloads.DownloadRecord(
            id=did,
            kind="captions",
            title=title,
            filename=sub_file.name,
            url=clean_url,
            path=sub_file,
            size_bytes=size_bytes,
            text=extracted["text"],
            truncated=bool(extracted.get("truncated")),
        )
        return store.register(record)
    except Exception:
        _cleanup_files(_find_created_files(sandbox_dir, did))
        raise
    finally:
        # Remove the reserved placeholder name if yt-dlp wrote a different filename.
        if reserved_path.exists() and (sub_file is None or reserved_path != sub_file):
            try:
                reserved_path.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
