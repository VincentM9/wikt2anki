"""Web search and page reading for the AI, so local models can look things up too.

    exa.py      search the web with Exa's free hosted search (no API key)
    reader.py   read a page as plain text with Jina Reader, falling back to Exa
    urls.py     only public http(s) URLs are ever sent to these services
    common.py   the error type and a size-capped HTTP request

The core logic is adapted from the web channel of Agent Reach
(https://github.com/Panniantong/Agent-Reach), MIT License, see LICENSE-agent-reach.
Both services are free, keyless and rate-limited, so they can stop working or start
refusing requests at any time; errors say so instead of failing silently.
"""

from .common import WebError
from .exa import search
from .reader import read_page

__all__ = ["WebError", "read_page", "search"]
