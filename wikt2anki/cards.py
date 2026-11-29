"""Turn definitions into Anki cards: the HTML on the back of a card, and the files Anki
imports (.apkg packages, or .tsv text files for File > Import)."""

import csv
import hashlib
import html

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
            item += f"<br><span style='color:#888'>“{html.escape(e)}”</span>"
        parts.append(f"<li>{item}</li>")
    parts.append("</ol>")
    return "".join(parts)


def stable_id(name):
    # genanki needs fixed integer IDs so re-imports update the same deck instead of duplicating it.
    return int(hashlib.sha1(name.encode()).hexdigest()[:8], 16) | (1 << 30)


def write_apkg(cards, deck_name, out_path, reverse=False, legacy_guid_lang="en"):
    import genanki

    templates = [{
        "name": "Word -> Definition",
        "qfmt": "<div class='word'>{{Word}}</div>",
        "afmt": "{{FrontSide}}<hr id='answer'>{{Definition}}",
    }]
    if reverse:
        templates.append({
            "name": "Definition -> Word",
            "qfmt": "{{Definition}}",
            "afmt": "{{FrontSide}}<hr id='answer'><div class='word'>{{Word}}</div>",
        })

    model = genanki.Model(
        stable_id("wikt2anki-model" + ("-rev" if reverse else "")),
        "Wiktionary Word" + (" (and reversed)" if reverse else ""),
        fields=[{"name": "Word"}, {"name": "Definition"}, {"name": "Source"}],
        templates=templates,
        css=(".card { font-family: sans-serif; font-size: 18px; text-align: left; }"
             ".word { font-size: 32px; text-align: center; font-weight: bold; }"),
    )
    deck = genanki.Deck(stable_id(deck_name), deck_name)
    for card in cards:
        word, back, source = card[:3]
        lang = card[3] if len(card) == 4 else legacy_guid_lang
        guid = (genanki.guid_for(deck_name, word) if lang == legacy_guid_lang
                else genanki.guid_for(deck_name, word, lang))
        deck.add_note(genanki.Note(
            model=model,
            fields=[html.escape(word), back, source],
            guid=guid,
        ))
    genanki.Package(deck).write_to_file(out_path)


def write_tsv(cards, out_path):
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        f.write("#separator:tab\n#html:true\n")
        writer = csv.writer(f, delimiter="\t", quoting=csv.QUOTE_ALL)
        for card in cards:
            word, back, source = card[:3]
            writer.writerow([html.escape(word), back, source])
