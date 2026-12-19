"""Local audio transcription with faster-whisper (lazy install, cached model).

Neither faster-whisper nor its Whisper model is installed until the user tries to
transcribe audio for the first time and explicitly approves the download.
Model download happens in the parent process; transcription runs in the offline
child process (``HF_HUB_OFFLINE=1``).
"""

from __future__ import annotations

import hashlib
import importlib
import os
import subprocess
import sys
from pathlib import Path

from .. import paths, ui
from .common import WebError

MAX_AUDIO_SECONDS = 2 * 60 * 60  # 2 hours
DEFAULT_MODEL = "base"

_REPO_ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS_PATH = _REPO_ROOT / "requirements-transcribe.txt"
STAMP_PATH = Path(sys.prefix) / ".requirements-transcribe-installed"  # the venv pip installs into


def configured_model() -> str:
    return (os.environ.get("WIKT2ANKI_WHISPER_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def is_installed() -> bool:
    try:
        importlib.import_module("faster_whisper")
        return True
    except ImportError:
        return False


def ensure_installed(model_name: str | None = None) -> tuple[bool, str]:
    """Ensure faster-whisper is installed after explicit user approval."""
    if is_installed():
        return True, ""
    if not ui.can_prompt():
        return False, "Transcription is unavailable (speech recognition packages are not installed)."
    chosen = model_name or configured_model()
    prompt = (
        f"Install speech recognition? This downloads the packages in "
        f"requirements-transcribe.txt (roughly 300 MB) plus a Whisper model "
        f'(about 150 MB for the default "base" model; selected: "{chosen}"). [y/N] '
    )
    if not ui.confirm(prompt, default=False):
        return False, "Transcription is unavailable because speech recognition installation was declined."
    if not REQUIREMENTS_PATH.is_file():
        return False, f"Transcription is unavailable ({REQUIREMENTS_PATH.name} not found)."
    result = subprocess.run([
        sys.executable, "-m", "pip", "install", "--quiet",
        "--disable-pip-version-check", "-r", str(REQUIREMENTS_PATH),
    ])
    if result.returncode != 0:
        return False, "Transcription is unavailable because installing speech recognition failed."
    digest = hashlib.sha256(REQUIREMENTS_PATH.read_bytes()).hexdigest().encode("ascii")
    STAMP_PATH.parent.mkdir(parents=True, exist_ok=True)
    STAMP_PATH.write_bytes(digest)
    importlib.invalidate_caches()
    return True, ""


def model_cache_dir(data_dir: str | Path | None = None) -> Path:
    base = Path(data_dir) if data_dir is not None else Path(paths.DATA_DIR)
    return base / "whisper-models"


def is_model_cached(model_name: str, cache_dir: Path) -> bool:
    if not cache_dir.is_dir():
        return False
    target = model_name.lower().replace("/", "--")
    for entry in cache_dir.iterdir():
        if entry.is_dir() and target in entry.name.lower():
            return True
    return False


def ensure_model(model_name: str, cache_dir: Path, *, already_approved: bool = False) -> tuple[bool, str]:
    """Ensure the Whisper model is downloaded into ``cache_dir`` in the parent process."""
    if is_model_cached(model_name, cache_dir):
        return True, ""
    if not already_approved:
        if not ui.can_prompt():
            return False, f'Transcription is unavailable (Whisper model "{model_name}" is not cached).'
        prompt = f'Download Whisper model "{model_name}" (about 150 MB for "base") to {cache_dir}? [y/N] '
        if not ui.confirm(prompt, default=False):
            return False, "Transcription is unavailable because the Whisper model download was declined."
    cache_dir.mkdir(parents=True, exist_ok=True)
    old_pb = os.environ.get("HF_HUB_DISABLE_PROGRESS_BARS")
    old_vb = os.environ.get("HF_HUB_VERBOSITY")
    hf_logging = None
    old_hf_level = None
    try:
        os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        os.environ["HF_HUB_VERBOSITY"] = "error"
        try:
            from huggingface_hub.utils import logging as hf_logging_mod

            hf_logging = hf_logging_mod
            if hasattr(hf_logging, "get_verbosity") and hasattr(hf_logging, "set_verbosity"):
                old_hf_level = hf_logging.get_verbosity()
            if hasattr(hf_logging, "set_verbosity_error"):
                hf_logging.set_verbosity_error()
        except Exception:
            hf_logging = None

        from faster_whisper import WhisperModel

        WhisperModel(model_name, device="cpu", compute_type="int8", download_root=str(cache_dir))
    except Exception as exc:
        return False, f'Couldn\'t download Whisper model "{model_name}": {exc}'
    finally:
        if hf_logging is not None and old_hf_level is not None:
            try:
                hf_logging.set_verbosity(old_hf_level)
            except Exception:
                pass
        if old_pb is None:
            os.environ.pop("HF_HUB_DISABLE_PROGRESS_BARS", None)
        else:
            os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = old_pb
        if old_vb is None:
            os.environ.pop("HF_HUB_VERBOSITY", None)
        else:
            os.environ["HF_HUB_VERBOSITY"] = old_vb
    return True, ""


def audio_duration_seconds(path: Path) -> float | None:
    """Return the audio duration in seconds from its metadata (PyAV), or None if unknown."""
    try:
        import av

        with av.open(str(path)) as container:
            if container.duration:
                return container.duration / 1_000_000.0
    except Exception:
        pass
    # Without duration metadata, rely on the 100 MB download cap and the child's time limit.
    return None


def transcribe_segments_in_child(
    path: str | Path,
    *,
    language: str = "",
    model_name: str = DEFAULT_MODEL,
    model_cache: str = "",
) -> dict:
    """Run local faster-whisper transcription inside the offline child process.

    Returns ``{"text": str, "segments": [{"start": float, "end": float, "text": str}, ...]}``.
    """
    audio_path = Path(path)
    duration = audio_duration_seconds(audio_path)
    if duration is not None and duration > MAX_AUDIO_SECONDS:
        raise ValueError("audio is longer than 2 hours (refused)")

    from faster_whisper import WhisperModel

    kwargs = {
        "device": "cpu",
        "compute_type": "int8",
        "local_files_only": True,
    }
    if model_cache:
        kwargs["download_root"] = model_cache
    model = WhisperModel(model_name, **kwargs)
    raw_segments, _ = model.transcribe(str(audio_path), language=language.strip() or None)
    segments = []
    lines = []
    for seg in raw_segments:
        text = getattr(seg, "text", "").strip()
        if not text:
            continue
        lines.append(text)
        start = getattr(seg, "start", None)
        end = getattr(seg, "end", None)
        if isinstance(start, (int, float)) and isinstance(end, (int, float)):
            segments.append({
                "start": round(max(0.0, float(start)), 3),
                "end": round(max(0.0, float(end)), 3),
                "text": text,
            })
    return {"text": "\n".join(lines), "segments": segments}


def transcribe_in_child(
    path: str | Path,
    *,
    language: str = "",
    model_name: str = DEFAULT_MODEL,
    model_cache: str = "",
) -> str:
    """Run local faster-whisper transcription inside the offline child process."""
    return transcribe_segments_in_child(
        path,
        language=language,
        model_name=model_name,
        model_cache=model_cache,
    )["text"]


def transcribe_audio(
    path: Path,
    *,
    cwd: Path,
    data_dir: str | Path | None = None,
    language: str = "",
    use_sandbox: bool = True,
) -> dict:
    """Approve/install faster-whisper and model in parent, then transcribe in offline child."""
    from . import extract

    model_name = configured_model()
    was_installed = is_installed()
    ok, msg = ensure_installed(model_name)
    if not ok:
        raise WebError("unavailable", msg)
    cache_dir = model_cache_dir(data_dir)
    ok, msg = ensure_model(model_name, cache_dir, already_approved=not was_installed)
    if not ok:
        raise WebError("unavailable", msg)
    print("  transcribing (this can take a while) ...")
    read_paths: list[str | Path] = [cwd, cache_dir]
    if Path(path).resolve().parent != Path(cwd).resolve():
        read_paths.append(path)
    return extract.run_extract(
        "audio",
        path,
        cwd=cwd,
        language=language,
        model_name=model_name,
        model_cache=str(cache_dir),
        timeout=extract.TRANSCRIBE_TIMEOUT,
        read_paths=read_paths,
        use_sandbox=use_sandbox,
    )
