import csv
import html
import json
import re
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path

from wikt2anki import cards


# Hard-coded from the existing implementation so users' review history cannot break.
EXPECTED_MODELS = {
    3270475353: {
        "name": "Wiktionary Word",
        "fields": ["Word", "Definition", "Source"],
        "templates": ["Word -> Definition"],
        "type": 0,
    },
    2052669179: {
        "name": "Wiktionary Word (and reversed)",
        "fields": ["Word", "Definition", "Source"],
        "templates": ["Word -> Definition", "Definition -> Word"],
        "type": 0,
    },
    1958879171: {
        "name": "Wiktionary Sentence",
        "fields": ["Text", "Extra", "Source"],
        "templates": ["Sentence"],
        "type": 1,
    },
}


class _DOMNode:
    def __init__(self, tag, attrs, parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.parent = parent
        self.text = []

    def classes(self):
        return set(self.attrs.get("class", "").split())

    def full_text(self):
        return "".join(self.text)


class _DOMParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _DOMNode("root", {})
        self.stack = [self.root]
        self.nodes = []
        self.void = {"br", "hr", "img", "input", "meta", "link"}

    def handle_starttag(self, tag, attrs):
        node = _DOMNode(tag, attrs, parent=self.stack[-1])
        self.nodes.append(node)
        if tag not in self.void:
            self.stack.append(node)

    def handle_endtag(self, tag):
        while len(self.stack) > 1:
            popped = self.stack.pop()
            if popped.tag == tag:
                break

    def handle_data(self, data):
        for node in self.stack:
            node.text.append(data)


def _matches_compound(node, selector):
    """Match a simple compound selector such as 'div', '.foo', or 'blockquote.example'."""
    tag_match = re.match(r"([a-zA-Z][a-zA-Z0-9_-]*)", selector)
    if tag_match and node.tag != tag_match.group(1):
        return False
    for cls in re.findall(r"\.([a-zA-Z0-9_-]+)", selector):
        if cls not in node.classes():
            return False
    for attr_name, attr_val in re.findall(r"\[([a-zA-Z0-9_-]+)=['\"]([^'\"]*)['\"]\]", selector):
        if node.attrs.get(attr_name) != attr_val:
            return False
    return True


def _is_hidden_by_css(node, hidden_selectors):
    ancestors = []
    cur = node
    while cur is not None and cur.tag != "root":
        ancestors.append(cur)
        cur = cur.parent
    for raw in hidden_selectors:
        parts = raw.strip().split()
        if not parts:
            continue
        if not _matches_compound(ancestors[0], parts[-1]):
            continue
        idx = 1
        matched = True
        for part in reversed(parts[:-1]):
            while idx < len(ancestors) and not _matches_compound(ancestors[idx], part):
                idx += 1
            if idx >= len(ancestors):
                matched = False
                break
            idx += 1
        if matched:
            return True
    return False


def _parse_css_rules(css):
    rules = []
    for match in re.finditer(r"([^{}]+)\{([^{}]+)\}", css):
        selectors = [s.strip() for s in match.group(1).split(",") if s.strip()]
        decls = {}
        for item in match.group(2).split(";"):
            if ":" in item:
                prop, val = item.split(":", 1)
                decls[prop.strip().lower()] = val.strip()
        rules.append((selectors, decls))
    return rules


def _contrast_ratio(fg_hex, bg_hex):
    def lum(h):
        h = h.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        rgb = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    l1, l2 = sorted((lum(fg_hex), lum(bg_hex)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


class CardStyleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _export_and_read_apkg(self, rows, *, reverse=False, clozes=None, pronunciations=None, name="deck.apkg"):
        path = self.root / name
        cards.write_apkg(rows, "Test Deck", path, reverse=reverse, clozes=clozes, pronunciations=pronunciations)
        with zipfile.ZipFile(path) as archive:
            db_path = archive.extract("collection.anki2", self.root / f"extract-{name}")
        with closing(sqlite3.connect(db_path)) as db:
            models = {int(k): v for k, v in json.loads(db.execute("SELECT models FROM col").fetchone()[0]).items()}
            notes = db.execute("SELECT mid, flds FROM notes").fetchall()
        return models, notes

    def test_model_ids_names_fields_and_templates_unchanged(self):
        rows = [("casa", cards.format_back([("Noun", "house", ["La casa es grande."])]),
                 "https://en.wiktionary.org/wiki/casa", "es")]
        cloze = {("casa", "es"): (cards.Cloze("La casa es grande.", 3, 7),)}

        models_normal, _ = self._export_and_read_apkg(rows, reverse=False, name="normal.apkg")
        models_rev, _ = self._export_and_read_apkg(rows, reverse=True, clozes=cloze, name="rev.apkg")
        all_models = {**models_normal, **models_rev}

        self.assertEqual(set(all_models), set(EXPECTED_MODELS))
        for model_id, expected in EXPECTED_MODELS.items():
            with self.subTest(model_id=model_id):
                model = all_models[model_id]
                self.assertEqual(model["name"], expected["name"])
                self.assertEqual(model["type"], expected["type"])
                self.assertEqual([f["name"] for f in model["flds"]], expected["fields"])
                self.assertEqual([t["name"] for t in model["tmpls"]], expected["templates"])

    def test_back_html_is_semantic_unstyled_and_escapes_hostile_input(self):
        cases = [
            ("Noun", "<script>alert(1)</script> & \"quotes\"", ["Ex <img src=x onerror=1> 'quote'"]),
            ("Verb", "to test <b>tags</b>", ["first example", "second example"]),
            ("", "posless sense", ["example without pos"]),
        ]
        back = cards.format_back(cases)
        self.assertNotIn("style=", back.lower())
        self.assertNotIn("<b><i>", back)
        self.assertNotIn("<script>", back)
        self.assertNotIn("<img ", back)
        self.assertEqual(back.count("<ol>"), back.count("</ol>"))
        self.assertIn("<h3", back)
        self.assertIn("<blockquote", back)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", back)
        self.assertIn("&quot;quotes&quot;", back)
        self.assertIn("&lt;img src=x onerror=1&gt;", back)
        self.assertIn("posless sense", back)
        self.assertNotIn("<h3></h3>", back)
        self.assertNotIn("<h3 class='pos'></h3>", back)

        # Subtitle cue context also stays semantic, unstyled, and escaped.
        entry = cards.CardEntry(
            [("Noun", "house", ["Mi casa."])],
            "https://en.wiktionary.org/wiki/casa",
            context=cards.SubtitleCue("ep<1>.srt", "00:00:01,000", "En <b>mi</b> casa"),
        )
        full_back = entry.back_html()
        self.assertNotIn("style=", full_back.lower())
        self.assertNotIn("<b>mi</b>", full_back)
        self.assertIn("En &lt;b&gt;mi&lt;/b&gt; casa", full_back)
        self.assertIn("ep&lt;1&gt;.srt", full_back)

    def test_property_format_back_never_leaks_html_or_inline_styles(self):
        payloads = [
            "<script>x()</script>",
            "a'\" onclick='bad()",
            "style='color:red'",
            "text & <tag attr=\"1\">end</tag>",
        ]
        for pos in payloads:
            for gloss in payloads:
                for ex in payloads:
                    with self.subTest(pos=pos, gloss=gloss, ex=ex):
                        out = cards.format_back([(pos, gloss, [ex])])
                        parser = _DOMParser()
                        parser.feed(out)
                        for node in parser.nodes:
                            self.assertNotIn("style", node.attrs)
                            self.assertNotIn("onclick", node.attrs)
                            self.assertNotIn(node.tag, {"script", "img"})
                        self.assertEqual(out.count("<ol>"), 1)
                        self.assertEqual(out.count("</ol>"), 1)

    def test_format_source_links_only_http_and_labels_wiktionary(self):
        self.assertEqual(
            cards.format_source("https://en.wiktionary.org/wiki/casa"),
            '<a href="https://en.wiktionary.org/wiki/casa">Wiktionary</a>',
        )
        self.assertEqual(
            cards.format_source("https://fr.wiktionary.org/wiki/caf%C3%A9?a=1&b=2"),
            '<a href="https://fr.wiktionary.org/wiki/caf%C3%A9?a=1&amp;b=2">Wiktionary</a>',
        )
        self.assertEqual(
            cards.format_source("http://wiktionary.org/wiki/dog"),
            '<a href="http://wiktionary.org/wiki/dog">Wiktionary</a>',
        )
        # Non-Wiktionary http(s) URLs must not be labelled "Wiktionary".
        other = cards.format_source("https://en.wiktionary.org.evil.com/wiki/casa")
        self.assertIn('<a href="https://en.wiktionary.org.evil.com/wiki/casa">', other)
        self.assertNotIn(">Wiktionary<", other)

        # Custom card and non-http(s) URLs must remain non-link escaped text.
        non_links = [
            cards.CUSTOM_CARD_SOURCE,
            "source",
            "wiktionary",
            "",
            "javascript:alert(1)",
            "JAVASCRIPT:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "ftp://example.com/file",
            "//en.wiktionary.org/wiki/casa",
            "https://en.wiktionary.org/wiki/a\" onclick=\"alert(1)",
            "http://[invalid",
        ]
        for raw in non_links:
            with self.subTest(source=raw):
                out = cards.format_source(raw)
                self.assertNotIn("<a ", out)
                self.assertEqual(out, html.escape(raw))

        # Hostile characters without whitespace remain escaped inside href.
        hostile = 'https://en.wiktionary.org/wiki/x"><script>alert(1)</script>'
        out = cards.format_source(hostile)
        self.assertNotIn("<script>", out)
        self.assertEqual(
            out,
            f'<a href="{html.escape(hostile, quote=True)}">Wiktionary</a>',
        )

    def test_pronunciation_answer_html_is_clean_and_escaped(self):
        pron = cards.Pronunciation(
            ipa="/ˈka.sa/ <x>",
            region="Spain \"ES\"",
            source="https://kaikki.org/eswiktionary/casa.html",
            media="wikt-" + "a" * 64 + ".ogg",
            recording="https://commons.wikimedia.org/wiki/File:Casa.ogg",
            artist="<b>Artist</b>",
            license="CC BY 4.0",
            license_url="javascript:alert(1)",
        )
        out = pron.answer_html()
        self.assertNotIn("style=", out.lower())
        self.assertNotIn("<x>", out)
        self.assertNotIn("<b>Artist</b>", out)
        self.assertNotIn('href="javascript:', out)
        parser = _DOMParser()
        parser.feed(out)
        for node in parser.nodes:
            self.assertNotIn("style", node.attrs)
            if node.tag == "a":
                self.assertTrue(node.attrs.get("href", "").startswith(("http://", "https://")))
        self.assertIn("[sound:wikt-" + "a" * 64 + ".ogg]", out)
        self.assertIn("CC BY 4.0", out)
        self.assertIn("javascript:alert(1)", out)
        self.assertIn("&lt;b&gt;Artist&lt;/b&gt;", out)

        # No leading middle dot when ipa and region are empty.
        audio_only = cards.Pronunciation("", "", "https://kaikki.org/es.html")
        self.assertNotIn("> · ", audio_only.answer_html())

    def test_reverse_question_hides_examples_and_context(self):
        example_text = "El perro ladra fuerte."
        cue_text = "Vi un perro ayer."
        entry = cards.CardEntry(
            [("Noun", "a domesticated canine", [example_text])],
            "https://en.wiktionary.org/wiki/perro",
            context=cards.SubtitleCue("ep1.srt", "00:00:05,000", cue_text),
        )
        back = entry.back_html()
        models, _ = self._export_and_read_apkg(
            [("perro", back, entry.source, "es")],
            reverse=True,
        )
        rev_model = models[2052669179]
        rev_qfmt = rev_model["tmpls"][1]["qfmt"]
        rendered_q = rev_qfmt.replace("{{Definition}}", back)

        rules = _parse_css_rules(rev_model["css"])
        hidden_selectors = [
            sel for selectors, decls in rules
            if decls.get("display", "").lower().startswith("none")
            for sel in selectors
        ]
        self.assertTrue(hidden_selectors, "Expected at least one display:none rule in CSS")

        parser = _DOMParser()
        parser.feed(rendered_q)
        example_nodes = [n for n in parser.nodes if "example" in n.classes() or n.tag == "blockquote"]
        self.assertEqual(len(example_nodes), 2)
        for node in example_nodes:
            with self.subTest(tag=node.tag, text=node.full_text()):
                self.assertTrue(
                    _is_hidden_by_css(node, hidden_selectors),
                    f"Example <{node.tag} class='{node.attrs.get('class', '')}'> is not hidden by {hidden_selectors}",
                )

    def test_css_has_night_mode_variants_and_good_contrast(self):
        rows = [("casa", cards.format_back([("Noun", "house", ["Mi casa."])]),
                 "https://en.wiktionary.org/wiki/casa", "es")]
        cloze = {("casa", "es"): (cards.Cloze("Mi casa.", 3, 7),)}
        models, _ = self._export_and_read_apkg(rows, reverse=True, clozes=cloze)

        color_props = {
            "color", "background", "background-color",
            "border", "border-color", "border-top", "border-top-color",
            "border-bottom", "border-bottom-color", "border-left", "border-left-color",
            "border-right", "border-right-color",
        }
        for model_id in (2052669179, 1958879171):
            css = models[model_id]["css"]
            rules = _parse_css_rules(css)
            light_colors = {}
            night_camel = set()
            night_snake = set()

            def base_selector(sel):
                cleaned = sel.replace(".nightMode", "").replace(".night_mode", "").strip()
                return re.sub(r"\s+", " ", cleaned)

            for selectors, decls in rules:
                color_keys = [k for k in decls if k in color_props and "#" in decls[k]]
                if not color_keys:
                    continue
                for sel in selectors:
                    if ".nightMode" in sel:
                        night_camel.add(base_selector(sel))
                    elif ".night_mode" in sel:
                        night_snake.add(base_selector(sel))
                    else:
                        light_colors.setdefault(base_selector(sel), {}).update(
                            {k: decls[k] for k in color_keys}
                        )

            self.assertTrue(light_colors, "Expected light-mode color rules")
            for sel, decls in light_colors.items():
                with self.subTest(model_id=model_id, selector=sel):
                    self.assertIn(sel, night_camel, f"Missing .nightMode rule for {sel!r}")
                    self.assertIn(sel, night_snake, f"Missing .night_mode rule for {sel!r}")

            # Verify primary text-on-background contrast in both light and night modes.
            card_light = light_colors[".card"]
            self.assertGreaterEqual(_contrast_ratio(card_light["color"], card_light["background-color"]), 4.5)
            night_card = next(
                decls for sels, decls in rules
                if any(".nightMode" in s and base_selector(s) == ".card" for s in sels)
            )
            self.assertGreaterEqual(_contrast_ratio(night_card["color"], night_card["background-color"]), 4.5)

    def test_apkg_and_tsv_store_new_css_templates_and_source_links(self):
        back = cards.format_back([("Noun", "house", ["Mi casa."])])
        source_url = "https://en.wiktionary.org/wiki/casa"
        rows = [("casa", back, source_url, "es")]
        cloze = {("casa", "es"): (cards.Cloze("Mi casa.", 3, 7),)}

        models, notes = self._export_and_read_apkg(rows, reverse=True, clozes=cloze, name="styled.apkg")
        word_model = models[2052669179]
        cloze_model = models[1958879171]

        self.assertEqual(word_model["css"], cards.CARD_CSS)
        self.assertEqual(cloze_model["css"], cards.CARD_CSS)
        self.assertIn("max-width:", word_model["css"])
        self.assertIn("line-height:", word_model["css"])
        self.assertIn("text-align: center", word_model["css"])
        self.assertIn("{{#Source}}", word_model["tmpls"][0]["afmt"])
        self.assertIn("{{#Source}}", word_model["tmpls"][1]["afmt"])
        self.assertIn("{{#Source}}", cloze_model["tmpls"][0]["afmt"])
        self.assertIn("cloze-sentence", cloze_model["tmpls"][0]["qfmt"])

        expected_link = '<a href="https://en.wiktionary.org/wiki/casa">Wiktionary</a>'
        for _, flds in notes:
            parts = flds.split("\x1f")
            self.assertEqual(parts[1], back)
            self.assertEqual(parts[2], expected_link)

        tsv_path = self.root / "styled.tsv"
        cards.write_tsv(rows, tsv_path)
        with tsv_path.open(encoding="utf-8", newline="") as f:
            self.assertEqual(f.readline().strip(), "#separator:tab")
            self.assertEqual(f.readline().strip(), "#html:true")
            tsv_rows = list(csv.reader(f, delimiter="\t"))
        self.assertEqual(tsv_rows, [["casa", back, expected_link]])


if __name__ == "__main__":
    unittest.main()
