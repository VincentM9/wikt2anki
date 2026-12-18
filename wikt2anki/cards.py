"""Turn definitions into Anki cards: the HTML on the back of a card, and the files Anki
imports (.apkg packages, or .tsv text files for File > Import)."""

import csv
import hashlib
import html
import itertools
import json
import os
import re
import sqlite3
import tempfile
import time
import zipfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


CUSTOM_CARD_SOURCE = "Custom card"


@dataclass(frozen=True)
class SubtitleCue:
    filename: str
    timestamp: str
    text: str


@dataclass(frozen=True)
class Cloze:
    sentence: str
    start: int
    end: int

    def __post_init__(self):
        if (not isinstance(self.sentence, str) or type(self.start) is not int or type(self.end) is not int
                or not 0 <= self.start < self.end <= len(self.sentence)):
            raise ValueError("invalid cloze text selection")

    def question(self):
        return self.sentence[:self.start] + "[…]" + self.sentence[self.end:]

    def markup(self):
        def escape(text):
            return html.escape(text).replace("{", "&#123;").replace("}", "&#125;").replace(":", "&#58;")
        return (escape(self.sentence[:self.start]) + "{{c1::" + escape(self.sentence[self.start:self.end])
                + "}}" + escape(self.sentence[self.end:]))


@dataclass(frozen=True)
class Pronunciation:
    ipa: str
    region: str
    source: str
    media: str = ""
    recording: str = ""
    artist: str = ""
    license: str = ""
    license_url: str = ""

    def __post_init__(self):
        if not all(isinstance(v, str) for v in vars(self).values()):
            raise ValueError("invalid pronunciation metadata")
        if self.media and not re.fullmatch(r"wikt-[0-9a-f]{64}\.(ogg|wav|mp3|flac)", self.media):
            raise ValueError("invalid recording filename")

    def answer_html(self):
        details = html.escape(" · ".join(filter(None, (self.ipa, self.region))))
        result = f"<div>{details} · {html.escape(self.source)}</div>"
        if self.media:
            credit = " · ".join(filter(None, (self.artist, self.license, self.license_url, self.recording)))
            result += f"[sound:{self.media}]<small>{html.escape(credit)}</small>"
        return result


@dataclass(frozen=True)
class CardEntry:
    definitions: list[tuple[str, str, list[str]]]
    source: str
    # One-based positions in dictionary order. An empty tuple includes every sense.
    selected: tuple[int, ...] = ()
    context: SubtitleCue | None = None
    clozes: tuple[Cloze, ...] = ()
    pronunciation: Pronunciation | None = None

    def included_definitions(self):
        if not self.selected:
            return self.definitions
        return [self.definitions[number - 1] for number in self.selected]

    def examples(self):
        texts = [text for _, _, examples in self.included_definitions() for text in examples]
        if self.context:
            texts.append(self.context.text)
        return list(dict.fromkeys(texts))

    def back_html(self):
        if self.source == CUSTOM_CARD_SOURCE:
            _, answer, _ = self.definitions[0]
            back = "<div>" + "<br>".join(map(html.escape, answer.split("\n"))) + "</div>"
        else:
            back = format_back(self.included_definitions())
        if self.context:
            cue = self.context
            back += (f"<div class='example'>{html.escape(cue.text)}<br>"
                     f"<small>{html.escape(cue.filename)} · {html.escape(cue.timestamp)}</small></div>")
        return back


def format_back(defs):
    """Render definitions as HTML for the back of the card."""
    parts, last_pos = [], None
    for pos, definition, exs in defs:
        if pos != last_pos:
            if last_pos is not None:
                parts.append("</ol>")
            parts.append(f"<b><i>{html.escape(pos)}</i></b><ol>")
            last_pos = pos
        item = html.escape(definition)
        for e in exs:
            item += f"<span class='example' style='color:#888'><br>“{html.escape(e)}”</span>"
        parts.append(f"<li>{item}</li>")
    parts.append("</ol>")
    return "".join(parts)


def stable_id(name):
    # genanki needs fixed integer IDs so re-imports update the same deck instead of duplicating it.
    return int(hashlib.sha1(name.encode()).hexdigest()[:8], 16) | (1 << 30)


def _fronts(cards, default_lang="en"):
    rows = list(cards)
    languages = {}
    for word, _, _, *codes in rows:
        languages.setdefault(word, set()).add(codes[0] if codes else default_lang)
    for word, back, source, *codes in rows:
        lang = codes[0] if codes else default_lang
        front = f"{word} [{lang}]" if len(languages[word]) > 1 else word
        yield word, back, source, lang, html.escape(front)


def _guid(genanki, *parts):
    # genanki joins components with '__'. Also avoid ambiguous boundary runs.
    if any("__" in part or part.startswith("_") or part.endswith("_") for part in parts):
        return genanki.guid_for(json.dumps(parts).encode().hex())
    return genanki.guid_for(*parts)


def write_apkg(cards, deck_name, out_path, reverse=False, legacy_guid_lang="en", *, clozes=None,
               pronunciations=None, media_dir=None):
    import genanki

    templates = [{
        "name": "Word -> Definition",
        "qfmt": "<div class='word'>{{Word}}</div>",
        "afmt": "{{FrontSide}}<hr id='answer'>{{Definition}}<br><small>{{Source}}</small>",
    }]
    if reverse:
        templates.append({
            "name": "Definition -> Word",
            "qfmt": "<div class='reverse-question'>{{Definition}}</div>",
            "afmt": "<div class='word'>{{Word}}</div><hr id='answer'>{{Definition}}<br><small>{{Source}}</small>",
        })

    model = genanki.Model(
        stable_id("wikt2anki-model" + ("-rev" if reverse else "")),
        "Wiktionary Word" + (" (and reversed)" if reverse else ""),
        fields=[{"name": "Word"}, {"name": "Definition"}, {"name": "Source"}],
        templates=templates,
        css=(".card { font-family: sans-serif; font-size: 18px; text-align: left; }"
             ".word { font-size: 32px; text-align: center; font-weight: bold; }"
             ".reverse-question .example { display: none; }"
             ".reverse-question span[style='color:#888'] { display: none; }"),
    )
    deck = genanki.Deck(stable_id(deck_name), deck_name)
    if clozes:
        cloze_model = genanki.Model(
            stable_id("wikt2anki-cloze"), "Wiktionary Sentence", model_type=genanki.Model.CLOZE,
            fields=[{"name": "Text"}, {"name": "Extra"}, {"name": "Source"}],
            templates=[{"name": "Sentence", "qfmt": "{{cloze:Text}}",
                        "afmt": "{{cloze:Text}}<hr>{{Extra}}<br>{{Source}}"}])
    media = set()
    for word, back, source, lang, front in _fronts(cards, legacy_guid_lang):
        guid = (_guid(genanki, deck_name, word) if lang == legacy_guid_lang
                else _guid(genanki, deck_name, word, lang))
        pronunciation = (pronunciations or {}).get((word, lang))
        if pronunciation:
            source = html.escape(source) + pronunciation.answer_html()
            if pronunciation.media:
                media.add(str(Path(media_dir, pronunciation.media)))
        deck.add_note(genanki.Note(
            model=model,
            fields=[front, back, source],
            guid=guid,
        ))
        for deletion in (clozes or {}).get((word, lang), ()):
            cloze_guid = genanki.guid_for(guid, "cloze", deletion.sentence,
                                         str(deletion.start), str(deletion.end))
            deck.add_note(genanki.Note(model=cloze_model, guid=cloze_guid,
                                       fields=[deletion.markup(), back, source]))
    package = genanki.Package(deck)

    # A missing recording or an interrupted export must leave any previous deck usable.
    with tempfile.TemporaryDirectory(dir=Path(out_path).parent) as directory:
        staged = Path(directory, "deck.apkg")
        # genanki.write_to_file leaves an unmanaged SQLite file in system temp.
        database = Path(directory, "collection.anki2")
        with closing(sqlite3.connect(database)) as db:
            now = time.time()
            package.write_to_db(db.cursor(), now, itertools.count(int(now * 1000)))
            db.commit()
        with zipfile.ZipFile(staged, "w") as archive:
            archive.write(database, database.name)
            names = {}
            for index, path in enumerate(sorted(media)):
                names[str(index)] = Path(path).name
                archive.write(path, str(index))
            archive.writestr("media", json.dumps(names))
        os.replace(staged, out_path)


def write_tsv(cards, out_path):
    with tempfile.TemporaryDirectory(dir=Path(out_path).parent) as directory:
        staged = Path(directory, "deck.tsv")
        with open(staged, "w", encoding="utf-8", newline="") as f:
            f.write("#separator:tab\n#html:true\n")
            writer = csv.writer(f, delimiter="\t", quoting=csv.QUOTE_ALL)
            for _, back, source, _, front in _fronts(cards):
                writer.writerow([front, back, source])
        staged.replace(out_path)
