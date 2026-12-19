"""Cut short audio clips from a local audio file inside the OS sandbox using PyAV.

Runnable as ``python -m wikt2anki.web.audio_clip``. Clips are named
``mine-<sha256>.<ext>`` inside the target output directory with zero network access.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ..cards import MINE_MEDIA_RE
from . import extract, sandbox

CLIP_PADDING_SECONDS = 0.25
MAX_CLIP_SECONDS = 15.0
CLIP_TIMEOUT = 120
_CLIP_MEM_LIMIT = 2 * 1024 * 1024 * 1024
_PACKAGE_ROOT = str(Path(__file__).resolve().parents[2])
# A 15-second clip is far smaller than this; anything bigger is not a clip we made.
MAX_CLIP_BYTES = 4 * 1024 * 1024

CLIP_BOOTSTRAP = (
    extract.PACKAGE_IMPORT
    + "from wikt2anki.web import audio_clip, extract; "
    "extract.apply_limits(sys.argv.pop(1)); "
    "raise SystemExit(audio_clip.main(sys.argv[1:]))"
)


def clip_bounds(
    start: float,
    end: float,
    *,
    padding: float = CLIP_PADDING_SECONDS,
    max_seconds: float = MAX_CLIP_SECONDS,
) -> tuple[float, float]:
    """Expand a segment by ``padding`` on both sides, clamped to >= 0 and ``max_seconds``."""
    s = max(0.0, float(start) - padding)
    e = max(s, float(end) + padding)
    if e - s > max_seconds:
        e = s + max_seconds
    return round(s, 3), round(e, 3)


def _pick_encoder(av):
    """Choose a compact speech codec available in this PyAV build."""
    candidates = (
        ("ogg", "libopus", 48000, "s16", "mono"),
        ("wav", "pcm_s16le", 16000, "s16", "mono"),
    )
    for ext, codec_name, rate, fmt, layout in candidates:
        try:
            av.Codec(codec_name, "w")
            return ext, codec_name, rate, fmt, layout
        except Exception:
            continue
    raise RuntimeError("no supported audio encoder available in PyAV")


def _write_clip(av, audio_path: Path, out_dir: Path, start: float, end: float, encoder) -> str:
    ext, codec_name, rate, sample_fmt, layout = encoder
    s, e = clip_bounds(start, end)
    if e <= s:
        raise ValueError("empty clip range")

    fd, tmp_name = tempfile.mkstemp(prefix=".mine-tmp-", suffix=f".{ext}", dir=str(out_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)
    wrote_samples = False
    try:
        with av.open(str(audio_path)) as inp:
            audio_streams = [st for st in inp.streams if st.type == "audio"]
            if not audio_streams:
                raise ValueError("no audio stream found")
            in_stream = audio_streams[0]

            if s > 0:
                try:
                    target_pts = int(s / float(in_stream.time_base))
                    inp.seek(max(0, target_pts), stream=in_stream, any_frame=False, backward=True)
                except Exception:
                    pass

            resampler = av.AudioResampler(format=sample_fmt, layout=layout, rate=rate)
            with av.open(str(tmp_path), mode="w", format=ext) as out:
                out_stream = out.add_stream(codec_name, rate=rate)
                out_stream.layout = layout
                out_stream.format = sample_fmt
                if codec_name == "libopus":
                    out_stream.bit_rate = 48000

                tb = float(in_stream.time_base) if in_stream.time_base else 1.0
                for frame in inp.decode(in_stream):
                    if frame.pts is not None:
                        f_start = frame.pts * tb
                    else:
                        f_start = 0.0
                    f_dur = (frame.samples / float(frame.sample_rate)) if frame.sample_rate else 0.0
                    f_end = f_start + f_dur
                    if f_end <= s:
                        continue
                    if f_start >= e:
                        break
                    for resampled in resampler.resample(frame):
                        resampled.pts = None
                        for packet in out_stream.encode(resampled):
                            out.mux(packet)
                            wrote_samples = True
                for resampled in resampler.resample(None):
                    resampled.pts = None
                    for packet in out_stream.encode(resampled):
                        out.mux(packet)
                        wrote_samples = True
                for packet in out_stream.encode():
                    out.mux(packet)
                    wrote_samples = True

        if not wrote_samples or not tmp_path.is_file() or tmp_path.stat().st_size == 0:
            raise ValueError("clip contained no audio samples")

        digest = hashlib.sha256(tmp_path.read_bytes()).hexdigest()
        filename = f"mine-{digest}.{ext}"
        dest = out_dir / filename
        if dest.exists():
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, dest)
        return filename
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def cut_in_child(audio_path: Path, spans: list[tuple[float, float]], out_dir: Path) -> dict:
    try:
        import av
    except ImportError:
        return {"ok": False, "kind": "unavailable", "error": "PyAV is not installed"}

    try:
        encoder = _pick_encoder(av)
    except Exception as exc:
        return {"ok": False, "kind": "unavailable", "error": str(exc) or type(exc).__name__}

    clips: dict[str, str] = {}
    errors: list[str] = []
    for idx, (start, end) in enumerate(spans):
        try:
            clips[str(idx)] = _write_clip(av, audio_path, out_dir, start, end, encoder)
        except Exception as exc:
            errors.append(f"{idx}: {exc or type(exc).__name__}")
    if not clips and errors:
        return {"ok": False, "kind": "unavailable", "error": errors[0]}
    result: dict = {"ok": True, "clips": clips}
    if errors:
        result["warnings"] = errors[:5]
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cut audio clips inside the OS sandbox.")
    parser.add_argument("audio_path")
    parser.add_argument("out_dir")
    parser.add_argument("spans_json")
    args = parser.parse_args(argv)
    try:
        raw_spans = json.loads(args.spans_json)
        if not isinstance(raw_spans, list):
            raise ValueError("spans must be a list")
        spans = [(float(item[0]), float(item[1])) for item in raw_spans]
    except Exception as exc:
        sys.stdout.write(json.dumps({"ok": False, "kind": "bad_input", "error": str(exc)}))
        return 1
    result = cut_in_child(Path(args.audio_path), spans, Path(args.out_dir))
    sys.stdout.write(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


def cut_clips(
    audio_path: str | Path,
    spans: list[tuple[float, float]],
    out_dir: str | Path,
    *,
    store=None,
) -> tuple[dict[int, str], str]:
    """Cut clips for ``spans`` in a sandboxed offline child process.

    Returns ``(index_to_filename, note)``. Failures never raise: cards are kept
    without audio and ``note`` explains why.
    """
    if not spans:
        return {}, ""
    src = Path(audio_path)
    target = Path(out_dir)
    if not src.is_file():
        return {}, "Audio clips skipped: source audio file is missing."
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {}, f"Audio clips skipped: {exc}"

    mode, refusal = sandbox.resolve_mode(store)
    if mode == "refused":
        return {}, f"Audio clips skipped: {refusal}"
    use_sandbox = mode == "sandbox"

    # The child decodes untrusted audio, so it only ever writes into a fresh empty
    # folder. Clips are checked here before they join earlier clips in ``target``.
    try:
        scratch = Path(tempfile.mkdtemp(prefix=".clips-", dir=target))
    except OSError as exc:
        return {}, f"Audio clips skipped: {exc}"
    try:
        return _cut_into(src, spans, target, scratch, use_sandbox)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _clip_is_valid(path: Path, name: str) -> bool:
    """A clip must be a regular file under the size cap whose name is the SHA-256 of its
    bytes and whose header matches its extension."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_CLIP_BYTES:
            return False
        data = path.read_bytes()
    except OSError:
        return False
    if len(data) > MAX_CLIP_BYTES or name != f"mine-{hashlib.sha256(data).hexdigest()}{path.suffix}":
        return False
    ext = path.suffix[1:]
    if ext == "ogg":
        return data[:4] == b"OggS"
    if ext == "flac":
        return data[:4] == b"fLaC"
    if ext == "wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == "mp3":
        return data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)
    return False


def _cut_into(src: Path, spans, target: Path, scratch: Path, use_sandbox: bool):

    limits_spec = f"{_CLIP_MEM_LIMIT},{CLIP_TIMEOUT},{extract._FSIZE_LIMIT}"
    cmd = [
        sys.executable,
        "-I",
        "-c",
        CLIP_BOOTSTRAP,
        _PACKAGE_ROOT,
        limits_spec,
        str(src),
        str(scratch),
        json.dumps([[float(s), float(e)] for s, e in spans]),
    ]
    env = extract.child_env(network=False)
    try:
        if use_sandbox:
            proc = sandbox.run(
                cmd,
                cwd=scratch,
                env=env,
                timeout=CLIP_TIMEOUT,
                read_paths=[src],
                write_paths=[scratch],
                network=False,
                mem_limit=_CLIP_MEM_LIMIT,
            )
        else:
            proc = subprocess.run(
                cmd,
                cwd=str(scratch),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CLIP_TIMEOUT,
            )
    except subprocess.TimeoutExpired:
        return {}, f"Audio clips skipped: timed out after {CLIP_TIMEOUT} seconds."
    except Exception as exc:
        return {}, f"Audio clips skipped: {exc}"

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
        return {}, f"Audio clips skipped: {detail[:200]}"
    if not data.get("ok"):
        return {}, f"Audio clips skipped: {data.get('error') or 'clip extraction failed'}"

    root_resolved = scratch.resolve()
    mapping: dict[int, str] = {}
    raw_clips = data.get("clips") or {}
    if isinstance(raw_clips, dict):
        for k, name in raw_clips.items():
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            if not isinstance(name, str) or not MINE_MEDIA_RE.fullmatch(name):
                continue
            clip_path = scratch / name
            if clip_path.is_symlink() or not clip_path.is_file():
                continue
            if clip_path.resolve().parent != root_resolved:
                continue
            if not _clip_is_valid(clip_path, name):
                continue
            final = target / name
            try:
                if not (final.is_file() and not final.is_symlink() and _clip_is_valid(final, name)):
                    os.replace(clip_path, final)
            except OSError:
                continue
            mapping[idx] = name
    note = ""
    if len(mapping) < len(spans):
        note = f"Created {len(mapping)} of {len(spans)} audio clip(s)."
    return mapping, note


if __name__ == "__main__":
    raise SystemExit(main())
