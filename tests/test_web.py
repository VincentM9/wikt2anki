"""The web folder (search, page reading, URL checks) and the chat's web tools. No network."""

import json
import unittest
from unittest.mock import Mock, patch

import requests

from wikt2anki import web
from wikt2anki.chat import tools
from wikt2anki.web import common, exa, reader, urls

EXA_TEXT = """Title: Most common words in Spanish
URL: https://en.wikipedia.org/wiki/Most_common_words_in_Spanish
Published: 2026-04-24T03:13:59.000Z
Author: N/A
Highlights:
The list below comes from the RAE.

---

Title: 1000 formas
URL: https://corpus.rae.es/frec/1000_formas.TXT
Published: N/A
Author: N/A
Text:
1. de 2. la 3. que"""


def exa_reply(text=EXA_TEXT, error=None, is_error=False):
    message = {"jsonrpc": "2.0", "id": 1}
    if error:
        message["error"] = error
    else:
        message["result"] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    return f"event: message\ndata: {json.dumps(message)}\n\n"


class UrlTests(unittest.TestCase):

    def test_public_urls_are_normalized(self):
        self.assertEqual(urls.public_url("en.wikipedia.org/wiki/Hola"),
                         "https://en.wikipedia.org/wiki/Hola")
        self.assertEqual(urls.public_url("http://8.8.8.8/x"), "http://8.8.8.8/x")

    def test_local_and_private_addresses_are_refused(self):
        for url in ("http://localhost:8080", "http://127.0.0.1", "http://0x7f.1", "http://10.0.0.5",
                    "http://192.168.1.1", "http://[::1]/", "http://printer.local", "http://router",
                    "file:///etc/passwd", "ftp://example.com", "http://user:pw@example.com",
                    "http://example.com:99999", "", "http://exa mple.com", "http://a\\b.com"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                urls.public_url(url)


class SearchTests(unittest.TestCase):

    def test_malformed_envelopes_are_unavailable(self):
        for message in (None, [], {}, {"error": "bad"}, {"result": 1},
                        *({"result": {"content": value}} for value in
                          (None, {}, [], [None], [{"type": "text", "text": 4}]))):
            with self.subTest(message=message), patch.object(exa, "fetch", return_value=json.dumps(message)):
                with self.assertRaises(web.WebError) as caught:
                    web.search("word")
                self.assertEqual(caught.exception.kind, "unavailable")

    def test_results_are_parsed(self):
        with patch.object(exa, "fetch", return_value=exa_reply()) as fetch:
            results = web.search("spanish frequency", limit=20)
        sent = json.loads(fetch.call_args.kwargs["data"])
        self.assertEqual(sent["params"]["name"], "web_search_exa")
        self.assertEqual(sent["params"]["arguments"]["numResults"], 10)  # capped
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["title"], "Most common words in Spanish")
        self.assertIsNone(results[0]["author"])
        self.assertEqual(results[0]["text"], "The list below comes from the RAE.\n\n---")
        self.assertIsNone(results[1]["published"])
        self.assertEqual(results[1]["text"], "1. de 2. la 3. que")

    def test_errors(self):
        with self.assertRaises(web.WebError) as caught:
            web.search("  ")
        self.assertEqual(caught.exception.kind, "bad_input")
        cases = [(exa_reply(error={"code": 429, "message": "slow down"}), "rate_limited"),
                 (exa_reply("You are out of credits", is_error=True), "rate_limited"),
                 (exa_reply(error={"code": -32602, "message": "bad args"}), "bad_input"),
                 (exa_reply("something odd"), "unavailable"),  # text, but no results in it
                 ("<html>not json</html>", "unavailable")]
        for raw, kind in cases:
            with self.subTest(raw=raw[:40]), patch.object(exa, "fetch", return_value=raw):
                with self.assertRaises(web.WebError) as caught:
                    web.search("x")
                self.assertEqual(caught.exception.kind, kind)
        with patch.object(exa, "fetch", return_value=exa_reply("")):
            self.assertEqual(web.search("nothing"), [])

    def test_no_matches_are_reported_by_the_chat_tool(self):
        reply = exa_reply("No search results found. Please try a different query.")
        with patch.object(exa, "fetch", return_value=reply), patch("builtins.print"):
            self.assertEqual(tools.web_search.call({"query": "nothing"}), "No results.")


class ReadTests(unittest.TestCase):

    def test_empty_jina_falls_back_without_splitting_page_headings(self):
        text = "first\nTitle: second\nlast"
        for body in ("", "Title: Empty\nMarkdown Content:\n ",
                     "Warning: Content truncated\nMarkdown Content:\nshort"):
            with self.subTest(body=body), patch.object(reader, "fetch", return_value=body), \
                    patch.object(reader, "exa_call", return_value="Title: Page\nText:\n" + text):
                self.assertEqual(web.read_page("example.com")["text"], text)

    def test_page_limit_applies_to_either_provider(self):
        for body in ("abcdef", ""):
            with self.subTest(body=body), patch.object(reader, "fetch", return_value=body), \
                    patch.object(reader, "exa_call", return_value="abcdef"):
                self.assertEqual(web.read_page("example.com", max_characters=3)["text"], "abc")

    def test_jina_page(self):
        body = ("Title: Hola\n\nURL Source: https://example.com/\n\nMarkdown Content:\n"
                "# Hola\nhello")
        with patch.object(reader, "fetch", return_value=body) as fetch:
            page = web.read_page("example.com")
        self.assertEqual(fetch.call_args.args[0], "https://r.jina.ai/https://example.com")
        self.assertEqual(page, {"title": "Hola", "url": "https://example.com",
                                "text": "# Hola\nhello"})

    def test_antibot_page_falls_back_to_exa(self):
        challenge = ("Title: Just a moment...\nWarning: This page maybe requiring CAPTCHA, please "
                     "make sure you are authorized to access this page.\n"
                     "## Performing security verification")
        replies = [challenge, exa_reply("Title: Real\nURL: N/A\nText:\nthe content")]
        with patch.object(reader, "fetch", side_effect=replies[:1]), \
                patch.object(exa, "fetch", side_effect=replies[1:]):
            page = web.read_page("https://example.com/a")
        self.assertEqual(page, {"title": "Real", "url": "https://example.com/a",
                                "text": "the content"})
        self.assertTrue(reader.is_antibot_page(challenge))
        # Only clear challenge pages count, not pages that merely mention one.
        self.assertFalse(reader.is_antibot_page("Title: Just a moment...\n## Performing "
                                                "security verification"))

    def test_site_errors_from_jina_fall_back_to_exa(self):
        error_page = ("Title: 520: Web server is returning an unknown error\n\n"
                      "Warning: Target URL returned error 520: Unknown\n\n"
                      "Markdown Content:\n## What can I do?")
        with patch.object(reader, "fetch", return_value=error_page), \
                patch.object(exa, "fetch", return_value=exa_reply("Title: List\nURL: N/A\nText:\n1. de")):
            self.assertEqual(web.read_page("https://example.com")["text"], "1. de")
        with patch.object(reader, "fetch", return_value=error_page), \
                patch.object(exa, "fetch", side_effect=web.WebError("unavailable", "down")):
            with self.assertRaisesRegex(web.WebError, "error 520: Unknown; Exa: down"):
                web.read_page("https://example.com")

    def test_both_failing_and_bad_urls(self):
        down = web.WebError("unavailable", "down")
        with patch.object(reader, "fetch", side_effect=down), \
                patch.object(exa, "fetch", side_effect=down):
            with self.assertRaisesRegex(web.WebError, "Jina Reader: down; Exa: down"):
                web.read_page("https://example.com")
        with self.assertRaises(web.WebError) as caught:
            web.read_page("http://localhost/admin")
        self.assertEqual(caught.exception.kind, "bad_input")


class ExaPageTests(unittest.TestCase):

    def test_chat_pages_through_the_exa_fallback(self):
        url = "https://example.com/words"
        body = "🦊" * tools.PAGE_CHARS + "\n" + "word " * 4000 + "the end"

        def fetch_prefix(tool, arguments, timeout):
            encoded = body.encode("utf-16-le")[:2 * arguments["maxCharacters"]]
            prefix = encoded.decode("utf-16-le", errors="ignore").rstrip()
            return f"Title: Words\nURL: {url}\nText:\n{prefix}"

        with patch.object(reader, "fetch", side_effect=web.WebError("unavailable", "down")), \
                patch.object(reader, "exa_call", side_effect=fetch_prefix), patch("builtins.print"):
            for start in range(0, len(body), tools.PAGE_CHARS):
                result = tools.read_web_page.call({"url": url, "start": start})
                end = start + tools.PAGE_CHARS
                expected = f"Words\n{url}\n\n" + body[start:end]
                if end < len(body):
                    expected += f"\n\n[Call again with start={end} for more.]"
                self.assertEqual(result, expected)

    def test_exa_pages_without_headers_or_content(self):
        with patch.object(exa, "fetch", return_value=exa_reply("just some text")):
            self.assertEqual(reader.read_exa("https://a.com"),
                             {"title": None, "url": "https://a.com", "text": "just some text"})
        with patch.object(exa, "fetch", return_value=exa_reply("  ")):
            with self.assertRaisesRegex(web.WebError, "Exa returned no content"):
                reader.read_exa("https://a.com")


class FetchTests(unittest.TestCase):

    def response(self, status=200, chunks=(b"ok",), content_type="text/plain"):
        reply = Mock(status_code=status, headers={"Content-Type": content_type}, encoding="latin-1")
        reply.iter_content.return_value = iter(chunks)
        reply.raise_for_status.side_effect = (
            requests.HTTPError(str(status)) if status >= 400 else None)
        reply.__enter__ = lambda self: self
        reply.__exit__ = lambda self, *a: None
        return reply

    def test_unknown_encoding_falls_back_to_utf8(self):
        response = self.response(chunks=["été".encode()], content_type="text/plain; charset=bogus")
        response.encoding = "bogus"
        with patch.object(common.session, "request", return_value=response):
            self.assertEqual(common.fetch("https://x.com", timeout=1), "été")

    def test_utf8_without_charset_size_limit_and_errors(self):
        with patch.object(common.session, "request",
                          return_value=self.response(chunks=["Español".encode()])):
            self.assertEqual(common.fetch("https://x.com", timeout=1), "Español")
        big = self.response(chunks=[b"x" * (common.MAX_RESPONSE_BYTES + 1)])
        with patch.object(common.session, "request", return_value=big), \
                self.assertRaisesRegex(web.WebError, "bigger than"):
            common.fetch("https://x.com", timeout=1)
        with patch.object(common.session, "request", return_value=self.response(429)), \
                self.assertRaises(web.WebError) as caught:
            common.fetch("https://x.com/a", timeout=1)
        self.assertEqual(caught.exception.kind, "rate_limited")
        self.assertIn("wait a minute", str(caught.exception))
        with patch.object(common.session, "request", side_effect=requests.ConnectionError("no")), \
                self.assertRaisesRegex(web.WebError, "couldn't reach x.com"):
            common.fetch("https://x.com/a", timeout=1)


class ChatWebToolTests(unittest.TestCase):

    def test_web_search_tool(self):
        results = [{"title": None, "url": "https://a.com", "text": "word " * 200}]
        with patch.object(web, "search", return_value=results), patch("builtins.print"):
            text = tools.web_search.call({"query": "x"})
        title, url, excerpt = text.split("\n")
        self.assertEqual((title, url), ("(no title)", "https://a.com"))
        self.assertLessEqual(len(excerpt), 400)
        self.assertTrue(excerpt.endswith("…"))
        with patch.object(web, "search", return_value=[]), patch("builtins.print"):
            self.assertEqual(tools.web_search.call({"query": "x"}), "No results.")
        with patch.object(web, "search", side_effect=web.WebError("rate_limited", "busy", "wait")), \
                patch("builtins.print"):
            self.assertEqual(tools.web_search.call({"query": "x"}), "Search failed: busy (wait)")

    def test_read_web_page_tool_comes_in_parts(self):
        page = {"title": "T", "url": "https://a.com", "text": "a" * tools.PAGE_CHARS + "b" * 10}
        with patch.object(web, "read_page", return_value=page), patch("builtins.print"):
            first = tools.read_web_page.call({"url": "a.com"})
            rest = tools.read_web_page.call({"url": "a.com", "start": tools.PAGE_CHARS})
        self.assertTrue(first.startswith("T\nhttps://a.com\n"))
        self.assertIn(f"Call again with start={tools.PAGE_CHARS}", first)
        self.assertTrue(rest.endswith("b" * 10))
        with patch.object(web, "read_page", side_effect=web.WebError("bad_input", "nope")), \
                patch("builtins.print"):
            self.assertEqual(tools.read_web_page.call({"url": "x"}), "Couldn't read the page: nope")


if __name__ == "__main__":
    unittest.main()
