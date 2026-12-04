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

BASE = "https://kaikki.org/eswiktionary/All%20languages%20combined/meaning"
COMMONS = "https://commons.wikimedia.org/w/api.php"


def cache_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp, "download")
        staged.write_bytes(data)
        os.replace(staged, path)


def variants(word, folder):
    key = hashlib.sha256(word.encode()).hexdigest()
    cached = folder / f"es-{key}.json"
    if cached.is_file():
        return json.loads(cached.read_text(encoding="utf-8"))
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
        if entry.get("lang_code") != "es" or entry.get("word") != word:
            continue
        for sound in entry.get("sounds", []):
            ipa, audio = sound.get("ipa", ""), sound.get("audio", "")
            if ipa or audio:
                region = ", ".join([*sound.get("tags", []), *sound.get("raw_tags", [])])
                option = dict(ipa=ipa, audio=audio, region=region, source=url + ".html")
                if option not in options:
                    options.append(option)
    if options:
        cache_write(cached, json.dumps(options, ensure_ascii=False).encode())
    return options


def recording(title, folder):
    key = hashlib.sha256(title.encode()).hexdigest()
    cached = folder / f"recording-{key}.json"
    if cached.is_file():
        info = json.loads(cached.read_text(encoding="utf-8"))
        saved = Pronunciation("", "", "", **info)
        if (folder / saved.media).is_file():
            return info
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
    if address.scheme != "https" or address.hostname != "upload.wikimedia.org":
        raise ValueError("unexpected Commons media URL")
    with requests.get(item["url"], headers=HEADERS, timeout=25, stream=True, allow_redirects=False) as audio:
        audio.raise_for_status()
        if audio.status_code != 200:
            raise ValueError("unexpected Commons media response")
        data = bytearray()
        for chunk in audio.iter_content(65536):
            data.extend(chunk)
            if len(data) > 16 * 1024 * 1024:
                raise ValueError("recording exceeds 16 MB")
    if not data or (item.get("size") and len(data) != item["size"]):
        raise ValueError("incomplete recording")
    filename = f"wikt-{hashlib.sha256(data).hexdigest()}.{ext}"
    info = dict(media=filename, recording=item["descriptionurl"], artist=artist,
                license=license_name, license_url=meta.get("LicenseUrl", {}).get("value", ""))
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
