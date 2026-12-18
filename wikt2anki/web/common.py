"""Shared pieces: the error type and a size-capped HTTP request.

Adapted from Agent Reach (agent_reach/runtime/run.py and result.py), MIT License,
see LICENSE-agent-reach.
"""

import requests

USER_AGENT = "wikt2anki (https://github.com/VincentM9/wikt2anki)"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
session = requests.Session()
session.headers["User-Agent"] = USER_AGENT


class WebError(Exception):
    """A search or page read that failed. `kind` is "bad_input", "rate_limited" or
    "unavailable"; `hint` says what to do about it."""

    def __init__(self, kind, message, hint=None):
        super().__init__(message)
        self.kind, self.hint = kind, hint

    def __str__(self):
        text = super().__str__()
        return f"{text} ({self.hint})" if self.hint else text


def fetch(url, *, timeout, data=None, headers=None):
    """GET (or POST `data`) and return the body as text, refusing replies over 5 MB."""
    method = "POST" if data is not None else "GET"
    try:
        with session.request(method, url, data=data, headers=headers, timeout=timeout,
                             stream=True) as reply:
            if reply.status_code == 429:
                raise WebError("rate_limited", f"{url.split('/')[2]} is rate-limiting requests",
                               "wait a minute and try again")
            reply.raise_for_status()
            body = b""
            for chunk in reply.iter_content(64 * 1024):
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise WebError("unavailable",
                                   f"the reply is bigger than {MAX_RESPONSE_BYTES:,} bytes")
            # requests assumes Latin-1 for text without a charset; these services send UTF-8.
            charset = "charset=" in reply.headers.get("Content-Type", "").lower()
            if charset and reply.encoding:
                try:
                    return body.decode(reply.encoding, errors="replace")
                except (LookupError, ValueError):
                    pass
            return body.decode("utf-8", errors="replace")
    except requests.RequestException as e:
        raise WebError("unavailable", f"couldn't reach {url.split('/')[2]}: {e}") from None
