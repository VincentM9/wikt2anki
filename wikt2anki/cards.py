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
from urllib.parse import urlsplit


CUSTOM_CARD_SOURCE = "Custom card"

CARD_CSS = """\
.card {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans", "Helvetica Neue", Arial, sans-serif;
  font-size: 18px;
  line-height: 1.55;
  text-align: left;
  color: #1f2328;
  background-color: #ffffff;
  max-width: 40rem;
  margin: 0 auto;
  padding: 1.25rem 1.25rem;
}
.word {
  font-size: 2rem;
  line-height: 1.25;
  text-align: center;
  font-weight: 700;
  margin: 0.75rem 0;
}
.cloze-sentence {
  font-size: 1.35rem;
  line-height: 1.6;
  text-align: center;
  margin: 0.75rem 0;
}
.cloze {
  font-weight: 700;
  color: #0969da;
}
hr#answer {
  border: none;
  border-top: 1px solid #d0d7de;
  margin: 1.25rem 0;
}
.definitions h3, .pos {
  font-size: 0.78rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: #1d4ed8;
  margin: 1.1rem 0 0.35rem;
}
.definitions ol, ol {
  margin: 0 0 0.75rem;
  padding-left: 1.4rem;
}
.definitions li, li {
  margin-bottom: 0.55rem;
}
blockquote.example, .example {
  margin: 0.35rem 0 0;
  padding: 0.1rem 0 0.1rem 0.75rem;
  border-left: 3px solid #d0d7de;
  color: #57606a;
  font-size: 0.92rem;
  line-height: 1.5;
}
blockquote.context {
  margin-top: 0.9rem;
}
.meta {
  font-size: 0.8rem;
  color: #57606a;
}
.source {
  margin-top: 1.25rem;
  padding-top: 0.65rem;
  border-top: 1px solid #e1e4e8;
  font-size: 0.85rem;
  line-height: 1.45;
  color: #57606a;
}
.source a, a {
  color: #0969da;
  text-decoration: none;
}
.source a:hover, a:hover {
  text-decoration: underline;
}
.pronunciation {
  margin-top: 0.35rem;
}
.ipa {
  font-family: "Charis SIL", "Doulos SIL", "Noto Sans", "Segoe UI", "DejaVu Sans", sans-serif;
  color: #1f2328;
}
.pronunciation-media {
  margin-top: 0.3rem;
}
.reverse-question .example { display: none; }
.nightMode .card, .night_mode .card, .card.nightMode, .card.night_mode {
  color: #e6edf3;
  background-color: #161b22;
}
.nightMode .cloze, .night_mode .cloze {
  color: #79c0ff;
}
.nightMode hr#answer, .night_mode hr#answer {
  border-top-color: #30363d;
}
.nightMode .definitions h3, .night_mode .definitions h3,
.nightMode .pos, .night_mode .pos {
  color: #93c5fd;
}
.nightMode blockquote.example, .night_mode blockquote.example,
.nightMode .example, .night_mode .example {
  color: #b1bac4;
  border-left-color: #484f58;
}
.nightMode .meta, .night_mode .meta {
  color: #9da7b3;
}
.nightMode .source, .night_mode .source {
  color: #9da7b3;
  border-top-color: #30363d;
}
.nightMode .source a, .night_mode .source a,
.nightMode a, .night_mode a {
  color: #79c0ff;
}
.nightMode .ipa, .night_mode .ipa {
  color: #e6edf3;
}
"""


def _is_http_url(url):
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.hostname)


def _format_link(url, label=None):
    if not _is_http_url(url):
        return html.escape(url)
    href = html.escape(url, quote=True)
    text = html.escape(label if label is not None else url)
    return f'<a href="{href}">{text}</a>'


def format_source(source):
    """Format a card's Source field: link http(s) URLs (labelling Wiktionary pages)."""
    if source == CUSTOM_CARD_SOURCE or not _is_http_url(source):
        return html.escape(source)
    host = (urlsplit(source).hostname or "").lower()
    is_wiktionary = host == "wiktionary.org" or host.endswith(".wiktionary.org")
    return _format_link(source, "Wiktionary" if is_wiktionary else None)


MINE_MEDIA_RE = re.compile(r"mine-[0-9a-f]{64}\.(ogg|wav|mp3|flac)")


@dataclass(frozen=True)
class SourceContext:
    filename: str
    timestamp: str
    text: str
    start: int | None = None
    end: int | None = None
    url: str = ""
    media: str = ""

    def __post_init__(self):
        if not all(isinstance(v, str) for v in (self.filename, self.timestamp, self.text, self.url, self.media)):
            raise ValueError("invalid source context metadata")
        if self.start is not None or self.end is not None:
            if (type(self.start) is not int or type(self.end) is not int
                    or not 0 <= self.start < self.end <= len(self.text)):
                raise ValueError("invalid source context word span")
        if self.media and not MINE_MEDIA_RE.fullmatch(self.media):
            raise ValueError("invalid mined clip filename")

    def sentence_html(self):
        if self.start is not None and self.end is not None:
            return (html.escape(self.text[:self.start])
                    + "<b>" + html.escape(self.text[self.start:self.end]) + "</b>"
                    + html.escape(self.text[self.end:]))
        return html.escape(self.text)

    def render_html(self):
        meta_parts = []
        if self.url and _is_http_url(self.url):
            meta_parts.append(_format_link(self.url, self.filename or self.url))
        elif self.filename:
            meta_parts.append(html.escape(self.filename))
        if self.timestamp:
            meta_parts.append(html.escape(self.timestamp))
        meta = " · ".join(meta_parts)
        if self.media:
            sound = f"[sound:{self.media}]"
            meta = f"{meta} · {sound}" if meta else sound
        return (f"<blockquote class='example context'>{self.sentence_html()}<br>"
                f"<small class='meta'>{meta}</small></blockquote>")


SubtitleCue = SourceContext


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
        parts = []
        if self.ipa:
            parts.append(f"<span class='ipa'>{html.escape(self.ipa)}</span>")
        if self.region:
            parts.append(html.escape(self.region))
        if self.source:
            parts.append(format_source(self.source))
        result = f"<div class='pronunciation'>{' · '.join(parts)}</div>"
        if self.media:
            credit_parts = []
            if self.artist:
                credit_parts.append(html.escape(self.artist))
            if self.license_url and _is_http_url(self.license_url):
                credit_parts.append(_format_link(self.license_url, self.license or None))
            else:
                if self.license:
                    credit_parts.append(html.escape(self.license))
                if self.license_url:
                    credit_parts.append(html.escape(self.license_url))
            if self.recording:
                credit_parts.append(_format_link(self.recording, "Recording") if _is_http_url(self.recording)
                                    else html.escape(self.recording))
            credit = " · ".join(credit_parts)
            result += f"<div class='pronunciation-media'>[sound:{self.media}] <small>{credit}</small></div>"
        return result


@dataclass(frozen=True)
class CardEntry:
    definitions: list[tuple[str, str, list[str]]]
    source: str
    # One-based positions in dictionary order. An empty tuple includes every sense.
    selected: tuple[int, ...] = ()
    context: SourceContext | None = None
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
            back += self.context.render_html()
        return back


def format_back(defs):
    """Render definitions as semantic HTML for the back of the card."""
    parts, last_pos = [], None
    for pos, definition, exs in defs:
        if pos != last_pos:
            if last_pos is not None:
                parts.append("</ol>")
            if pos:
                parts.append(f"<h3 class='pos'>{html.escape(pos)}</h3>")
            parts.append("<ol>")
            last_pos = pos
        item = html.escape(definition)
        for e in exs:
            item += f"<blockquote class='example'>“{html.escape(e)}”</blockquote>"
        parts.append(f"<li>{item}</li>")
    if last_pos is not None:
        parts.append("</ol>")
    return "".join(parts)


def stable_id(name):
    # genanki needs fixed integer IDs so re-imports update the same deck instead of duplicating it.
    return int(hashlib.sha1(name.encode()).hexdigest()[:8], 16) | (1 << 30)


def language_tag(lang):
    """Anki tag naming a note's word language, e.g. wikt2anki::es. Lets /known sync tell
    which language a wikt2anki note is in (the Word and Source fields don't say)."""
    return f"wikt2anki::{lang}"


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


def note_guid(genanki, deck_name, word, lang, legacy_guid_lang="en", def_lang="en"):
    """Compute a note GUID. English-definition GUIDs stay byte-identical to pre-edition releases."""
    if not def_lang or def_lang == "en":
        return (_guid(genanki, deck_name, word) if lang == legacy_guid_lang
                else _guid(genanki, deck_name, word, lang))
    return genanki.guid_for(json.dumps([deck_name, word, lang, f"defs:{def_lang}"]).encode().hex())


WORD_FIELDS = ("Word", "Definition", "Source")


def word_model_name(reverse=False):
    return "Wiktionary Word" + (" (and reversed)" if reverse else "")


def word_model_templates(reverse=False):
    templates = [{
        "name": "Word -> Definition",
        "qfmt": "<div class='word'>{{Word}}</div>",
        "afmt": ("{{FrontSide}}<hr id='answer'>"
                 "<div class='definitions'>{{Definition}}</div>"
                 "{{#Source}}<div class='source'>{{Source}}</div>{{/Source}}"),
    }]
    if reverse:
        templates.append({
            "name": "Definition -> Word",
            "qfmt": "<div class='reverse-question'>{{Definition}}</div>",
            "afmt": ("<div class='word'>{{Word}}</div><hr id='answer'>"
                     "<div class='definitions'>{{Definition}}</div>"
                     "{{#Source}}<div class='source'>{{Source}}</div>{{/Source}}"),
        })
    return templates


def write_apkg(cards, deck_name, out_path, reverse=False, legacy_guid_lang="en", *, clozes=None,
               pronunciations=None, media_dir=None, context_media=None, context_media_dir=None):
    import genanki

    model = genanki.Model(
        stable_id("wikt2anki-model" + ("-rev" if reverse else "")),
        word_model_name(reverse),
        fields=[{"name": name} for name in WORD_FIELDS],
        templates=word_model_templates(reverse),
        css=CARD_CSS,
    )
    deck = genanki.Deck(stable_id(deck_name), deck_name)
    if clozes:
        cloze_model = genanki.Model(
            stable_id("wikt2anki-cloze"), "Wiktionary Sentence", model_type=genanki.Model.CLOZE,
            fields=[{"name": "Text"}, {"name": "Extra"}, {"name": "Source"}],
            templates=[{
                "name": "Sentence",
                "qfmt": "<div class='cloze-sentence'>{{cloze:Text}}</div>",
                "afmt": ("<div class='cloze-sentence'>{{cloze:Text}}</div><hr id='answer'>"
                         "<div class='definitions'>{{Extra}}</div>"
                         "{{#Source}}<div class='source'>{{Source}}</div>{{/Source}}"),
            }],
            css=CARD_CSS,
        )
    media = set()
    raw_rows = list(cards)
    def_langs = [row[4] if len(row) >= 5 and row[4] else "en" for row in raw_rows]
    for (word, back, source, lang, front), def_lang in zip(_fronts(raw_rows, legacy_guid_lang), def_langs):
        guid = note_guid(genanki, deck_name, word, lang, legacy_guid_lang, def_lang=def_lang)
        source_html = format_source(source)
        pronunciation = (pronunciations or {}).get((word, lang))
        if pronunciation:
            source_html += pronunciation.answer_html()
            if pronunciation.media:
                media.add(str(Path(media_dir, pronunciation.media)))
        deck.add_note(genanki.Note(
            model=model,
            fields=[front, back, source_html],
            guid=guid,
            tags=[language_tag(lang)],
        ))
        for deletion in (clozes or {}).get((word, lang), ()):
            cloze_guid = genanki.guid_for(guid, "cloze", deletion.sentence,
                                         str(deletion.start), str(deletion.end))
            deck.add_note(genanki.Note(model=cloze_model, guid=cloze_guid,
                                       fields=[deletion.markup(), back, source_html],
                                       tags=[language_tag(lang)]))
    if context_media and context_media_dir is not None:
        for name in context_media:
            if isinstance(name, str) and MINE_MEDIA_RE.fullmatch(name):
                clip_path = Path(context_media_dir, name)
                if clip_path.is_file():
                    media.add(str(clip_path))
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
                writer.writerow([front, back, format_source(source)])
        staged.replace(out_path)
