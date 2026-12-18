"""Spanish pronunciation from Kaikki's Spanish Wiktionary extract and Wikimedia Commons."""

import hashlib
import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from ..cards import Pronunciation
from .wiktionary import HEADERS, strip_html

MAX_AUDIO = 16 * 1024 * 1024
BASE = "https://kaikki.org/eswiktionary/All%20languages%20combined/meaning"
COMMONS = "https://commons.wikimedia.org/w/api.php"


def cache_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp, "download")
        staged.write_bytes(data)
        os.replace(staged, path)


def _valid_option(option):
    return (isinstance(option, dict) and all(isinstance(option.get(key), str)
            for key in ("ipa", "region", "audio", "source")) and (option["ipa"] or option["audio"]))


def variants(word, folder):
    key = hashlib.sha256(word.encode()).hexdigest()
    cached = folder / f"es-{key}.json"
    if cached.is_file():
        try:
            options = json.loads(cached.read_text(encoding="utf-8"))
            if isinstance(options, list) and options and all(map(_valid_option, options)):
                return options
        except ValueError:
            pass  # Ignore broken cache entries and try the provider.
    parts = [quote(s, safe="") for s in (word[:1], word[:2], word)]
    url = BASE + "/" + "/".join(parts)
    reply = requests.get(url + ".jsonl", headers=HEADERS, timeout=15)
    if reply.status_code == 404:
        return []
    reply.raise_for_status()
    options = []
    for line in reply.content.decode("utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if not isinstance(entry, dict):
            raise ValueError("Invalid pronunciation entry")
        if entry.get("lang_code") != "es" or entry.get("word") != word:
            continue
        if not isinstance(entry.get("sounds", []), list):
            raise ValueError("Invalid pronunciation sounds")
        for sound in entry.get("sounds", []):
            if not isinstance(sound, dict) or not all(
                    isinstance(sound.get(key, []), list) and
                    all(isinstance(tag, str) for tag in sound.get(key, []))
                    for key in ("tags", "raw_tags")):
                raise ValueError("Invalid pronunciation sound")
            ipa, audio = sound.get("ipa", ""), sound.get("audio", "")
            if ipa or audio:
                region = ", ".join([*sound.get("tags", []), *sound.get("raw_tags", [])])
                option = dict(ipa=ipa, audio=audio, region=region, source=url + ".html")
                if not _valid_option(option):
                    raise ValueError("Invalid pronunciation option")
                if option not in options:
                    options.append(option)
    if options:
        cache_write(cached, json.dumps(options, ensure_ascii=False).encode())
    return options


def _audio_matches(data, ext):
    if ext == "wav":
        return data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    if ext == "mp3":
        return data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 255 and data[1] >= 224)
    return data.startswith({"flac": b"fLaC", "ogg": b"OggS"}[ext])


def recording(title, folder):
    key = hashlib.sha256(title.encode()).hexdigest()
    cached = folder / f"recording-{key}.json"
    if cached.is_file():
        try:
            info = json.loads(cached.read_text(encoding="utf-8"))
            saved = Pronunciation("", "", "", **info)
            path = folder / saved.media
            if (saved.media and saved.recording and saved.artist and saved.license
                    and not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_AUDIO):
                data = path.read_bytes()
                if (path.stem == "wikt-" + hashlib.sha256(data).hexdigest()
                        and _audio_matches(data, path.suffix[1:])):
                    return info
        except (TypeError, ValueError, OSError):
            pass  # Missing or corrupt cached recording: download it again.
    try:
        return _download_recording(title, folder, cached)
    except (AttributeError, TypeError, LookupError) as exc:
        raise ValueError("Malformed Commons response") from exc


def _download_recording(title, folder, cached):
    reply = requests.get(COMMONS, params={"action": "query", "format": "json", "formatversion": 2,
                         "redirects": 1, "titles": "File:" + title, "prop": "imageinfo",
                         "iiprop": "url|extmetadata|mime|size"}, headers=HEADERS, timeout=15)
    reply.raise_for_status()
    page = reply.json()["query"]["pages"][0]
    if not page.get("imageinfo"):
        raise ValueError("no recording on Commons")
    item = page["imageinfo"][0]
    meta = item.get("extmetadata", {})
    artist = strip_html(meta.get("Artist", {}).get("value", ""))
    license_name = strip_html(meta.get("LicenseShortName", {}).get("value", ""))
    ext = {"audio/ogg": "ogg", "application/ogg": "ogg", "audio/wav": "wav",
           "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/flac": "flac"}.get(item.get("mime"))
    address = urlsplit(item["url"])
    if not artist or not license_name or not ext:
        raise ValueError("missing audio format or attribution")
    if type(item.get("size")) is not int or not 0 < item["size"] <= MAX_AUDIO:
        raise ValueError("invalid recording size")
    if address.scheme != "https" or address.netloc != "upload.wikimedia.org":
        raise ValueError("unexpected Commons media URL")
    with requests.get(item["url"], headers=HEADERS, timeout=25, stream=True, allow_redirects=False) as audio:
        audio.raise_for_status()
        if audio.status_code != 200:
            raise ValueError("unexpected Commons media response")
        data = bytearray()
        for chunk in audio.iter_content(65536):
            data.extend(chunk)
            if len(data) > MAX_AUDIO:
                raise ValueError("recording exceeds 16 MB")
    if len(data) != item["size"] or not _audio_matches(data, ext):
        raise ValueError("incomplete recording")
    filename = f"wikt-{hashlib.sha256(data).hexdigest()}.{ext}"
    info = dict(media=filename, recording=item["descriptionurl"], artist=artist,
                license=license_name, license_url=meta.get("LicenseUrl", {}).get("value", ""))
    if not info["recording"]:
        raise ValueError("missing recording attribution")
    Pronunciation("", "", "", **info)
    cache_write(folder / filename, data)
    cache_write(cached, json.dumps(info).encode())
    return info


def resolve(option, folder):
    result = Pronunciation(option["ipa"], option["region"], option["source"])
    if option["audio"]:
        try:
            return replace(result, **recording(option["audio"], folder))
        except (requests.RequestException, OSError, KeyError, ValueError, IndexError) as e:
            if not result.ipa:
                raise
            print(f"Recording unavailable ({e}). Keeping IPA.")
    return result
