"""Look up definitions on Wiktionary's REST API (online)."""

import html
from html.parser import HTMLParser
import math
import queue
import re
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, InvalidStateError, wait as wait_futures
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urldefrag

import requests

API = "https://{wiki}.wiktionary.org/api/rest_v1/page/definition/{word}"
# Wikimedia asks for a descriptive User-Agent with contact info; requests without one may be blocked.
HEADERS = {
    "User-Agent": f"wikt2anki/1.0 (https://github.com/VincentM9/wikt2anki) python-requests/{requests.__version__}"
}
DEFAULT_DELAY = 0.25
DEFAULT_WORKERS = 3
MAX_WORKERS = 3
MAX_LEMMAS = 2

_thread_state = threading.local()


class _RateLimiter:
    """Thread-safe start-time limiter with a shared pause window for 429 responses."""

    def __init__(self, delay=DEFAULT_DELAY, *, clock=time.monotonic, sleep=None):
        self.delay = delay
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_start = None
        self._pause_until = 0.0
        self._stopped = False
        self._stop_event = threading.Event()

    def stop(self):
        with self._lock:
            self._stopped = True
            self._stop_event.set()

    def pause(self, wait):
        if wait <= 0:
            return
        with self._lock:
            target = self._clock() + wait
            if target > self._pause_until:
                self._pause_until = target
            if self._next_start is None or target > self._next_start:
                self._next_start = target

    def wait(self):
        reserved = None
        while True:
            with self._lock:
                if self._stopped:
                    return False
                now = self._clock()
                earliest = max(now, self._pause_until)
                if reserved is None:
                    if self._next_start is not None:
                        earliest = max(earliest, self._next_start)
                    reserved = earliest
                    self._next_start = reserved + self.delay
                elif self._pause_until > reserved:
                    reserved = max(self._pause_until, self._next_start or 0.0)
                    self._next_start = reserved + self.delay
                wait_for = reserved - now
            if wait_for <= 0:
                return True
            if self._sleep is None:
                if self._stop_event.wait(wait_for):
                    return False
            else:
                self._sleep(wait_for)
                if self._stop_event.is_set():
                    return False


def fetch_many(words, fetch_fn, *, delay=DEFAULT_DELAY, workers=DEFAULT_WORKERS,
               session_factory=requests.Session, _clock=time.monotonic, _sleep=None):
    """Fetch `words` concurrently with a global start-time limiter and yield in input order.

    Yields `(word, defs, error)` tuples where `error` is a `requests.RequestException` or None.
    Worker threads only perform the HTTP fetch; printing and result handling stay on the caller thread.
    """
    words = list(words)
    if not words:
        return
    if not 1 <= workers <= MAX_WORKERS:
        raise ValueError(f"workers must be between 1 and {MAX_WORKERS}")
    if not math.isfinite(delay) or delay < 0:
        raise ValueError("delay must be finite and non-negative")

    limiter = _RateLimiter(delay, clock=_clock, sleep=_sleep)
    sessions = {}
    in_use = set()
    sessions_lock = threading.Lock()
    stopped = False
    work_queue = queue.Queue()

    def close_session(session):
        try:
            session.close()
        except Exception:
            pass

    def finish_future(future, value=None, exc=None):
        if future.cancelled():
            return
        try:
            if exc is not None:
                future.set_exception(exc)
            else:
                future.set_result(value)
        except InvalidStateError:
            pass

    def worker(worker_id):
        while True:
            item = work_queue.get()
            if item is None:
                return
            word, future = item
            with sessions_lock:
                if stopped:
                    continue
            if not future.set_running_or_notify_cancel():
                continue
            notices = []
            if not limiter.wait():
                finish_future(future, (None, None, notices))
                continue
            with sessions_lock:
                if stopped:
                    continue
                session = sessions.get(worker_id)
                in_use.add(worker_id)
            if session is None:
                try:
                    session = session_factory()
                except BaseException as exc:
                    with sessions_lock:
                        in_use.discard(worker_id)
                    finish_future(future, exc=exc)
                    return
                with sessions_lock:
                    if stopped:
                        in_use.discard(worker_id)
                        close_now = True
                    else:
                        sessions[worker_id] = session
                        close_now = False
                if close_now:
                    close_session(session)
                    return
            prev_limiter = getattr(_thread_state, "limiter", None)
            prev_notices = getattr(_thread_state, "notices", None)
            _thread_state.limiter = limiter
            _thread_state.notices = notices
            result = None
            fatal = None
            try:
                result = (fetch_fn(word, session), None, notices)
            except requests.RequestException as exc:
                result = (None, exc, notices)
            except BaseException as exc:
                fatal = exc
            finally:
                _thread_state.limiter = prev_limiter
                _thread_state.notices = prev_notices
                with sessions_lock:
                    in_use.discard(worker_id)
                    deferred = sessions.pop(worker_id) if (stopped and worker_id in sessions) else None
                if deferred is not None:
                    close_session(deferred)
            if fatal is not None:
                finish_future(future, exc=fatal)
                return
            finish_future(future, result)

    worker_count = min(workers, len(words))
    threads = [
        threading.Thread(target=worker, args=(i,), daemon=True)
        for i in range(worker_count)
    ]
    for thread in threads:
        thread.start()

    in_flight = {}
    ready = {}
    next_submit = 0
    next_yield = 0
    interrupted = False
    try:
        while next_yield < len(words):
            while len(in_flight) < workers and next_submit < len(words):
                future = Future()
                in_flight[future] = next_submit
                work_queue.put((words[next_submit], future))
                next_submit += 1
            done, _ = wait_futures(in_flight, return_when=FIRST_COMPLETED)
            for future in done:
                ready[in_flight.pop(future)] = future
            while next_yield in ready:
                future = ready.pop(next_yield)
                defs, error, notices = future.result()
                for notice in notices:
                    print(notice, file=sys.stderr)
                yield words[next_yield], defs, error
                next_yield += 1
    except BaseException:
        interrupted = True
        raise
    finally:
        if interrupted:
            limiter.stop()
            with sessions_lock:
                stopped = True
            for future in in_flight:
                future.cancel()
            for future in ready.values():
                future.cancel()
            while True:
                try:
                    item = work_queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    item[1].cancel()
            for _ in threads:
                work_queue.put(None)
        else:
            for _ in threads:
                work_queue.put(None)
            for thread in threads:
                thread.join()
        with sessions_lock:
            stopped = True
            to_close = [s for wid, s in list(sessions.items()) if wid not in in_use]
            for wid in list(sessions):
                if wid not in in_use:
                    del sessions[wid]
        for session in to_close:
            close_session(session)


def strip_html(text):
    text = re.sub(
        r"<(style|script)(?=[\s/>])[^>]*>.*?</\1\s*>",
        "",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _retry_delay(value):
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return min(int((value.lstrip("0") or "0")[:3]), 60)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo:
            return max(0, min(60, math.ceil(date.timestamp() - time.time())))
    except (ValueError, OverflowError, OSError, TypeError):
        pass
    return 5


def _expect(value, kind):
    if not isinstance(value, kind):
        raise requests.RequestException("Malformed Wiktionary response")
    return value


def _lemma_from_link(href, title):
    if href:
        path, _ = urldefrag(href)
        if "/wiki/" in path:
            raw = path.split("/wiki/", 1)[1]
        elif path.startswith("./"):
            raw = path[2:]
        else:
            raw = ""
        lemma = unquote(raw).replace("_", " ").strip()
        if lemma:
            return lemma
    return (title or "").strip()


class _FormOfParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.is_form_of = False
        self.lemmas = []
        self._form_depth = 0
        self._link_depth = 0

    def handle_starttag(self, tag, attrs):
        attr_map = {k.lower(): v for k, v in attrs if v is not None}
        if tag == "span":
            classes = attr_map.get("class", "").split()
            if self._form_depth:
                self._form_depth += 1
            elif "form-of-definition" in classes:
                self._form_depth = 1
                self.is_form_of = True
            if self._link_depth:
                self._link_depth += 1
            elif self._form_depth and "form-of-definition-link" in classes:
                self._link_depth = 1
        elif tag == "a" and self._link_depth:
            lemma = _lemma_from_link(attr_map.get("href", ""), attr_map.get("title", ""))
            if lemma:
                self.lemmas.append(lemma)

    def handle_endtag(self, tag):
        if tag == "span":
            if self._link_depth:
                self._link_depth -= 1
            if self._form_depth:
                self._form_depth -= 1


def _parse_form_of(raw_html):
    parser = _FormOfParser()
    parser.feed(raw_html)
    parser.close()
    return parser.is_form_of, parser.lemmas


def fetch_definitions(word, lang="en", wiki="en", max_defs=3, examples=True, session=None,
                      follow_forms=True):
    """Return a list of (part_of_speech, definition, [examples]) for `word` in `lang`."""
    if max_defs <= 0:
        return []
    session = session or requests.Session()
    url = API.format(wiki=wiki, word=quote(word.replace(" ", "_"), safe=""))
    resp = session.get(url, headers=HEADERS, timeout=15)
    if resp.status_code == 429:
        # Rate-limited: wait as asked (Retry-After may be seconds or an HTTP date) and retry once.
        retry_after = resp.headers.get("Retry-After", "")
        wait = _retry_delay(retry_after)
        notice = f"  rate-limited, retrying in {wait}s"
        notices = getattr(_thread_state, "notices", None)
        if notices is not None:
            notices.append(notice)
        else:
            print(notice, file=sys.stderr)
        limiter = getattr(_thread_state, "limiter", None)
        if limiter is not None:
            limiter.pause(wait)
            if not limiter.wait():
                return []
        else:
            time.sleep(wait)
        resp = session.get(url, headers=HEADERS, timeout=15)
    if resp.status_code == 404:
        return []
    resp.raise_for_status()
    try:
        data = _expect(resp.json(), dict)
    except ValueError as exc:
        raise requests.RequestException("Invalid Wiktionary JSON") from exc

    results = []
    lemmas = []
    seen_lemmas = {word.casefold()}
    all_form_of = True
    for entry in _expect(data.get(lang, []), list):
        _expect(entry, dict)
        if entry.get("language") == "Translingual":
            continue  # ISO codes, chemical symbols, etc. listed alongside the real entries
        pos = _expect(entry.get("partOfSpeech", ""), str)
        for d in _expect(entry.get("definitions"), list):
            _expect(d, dict)
            # Sub-senses are nested inside their parent and also listed separately; keep only the parent's own text.
            raw = re.sub(r"<(ol|ul)\b.*", "", _expect(d.get("definition"), str), flags=re.S)
            definition = strip_html(raw)
            if not definition:
                continue
            exs = [strip_html(_expect(e, str)) for e in _expect(d.get("examples", []), list)] \
                if examples else []
            results.append((pos, definition, [e for e in exs if e][:2]))
            is_form_of, form_lemmas = _parse_form_of(raw)
            if is_form_of:
                for lemma in form_lemmas:
                    key = lemma.casefold()
                    if key not in seen_lemmas:
                        seen_lemmas.add(key)
                        lemmas.append(lemma)
            else:
                all_form_of = False
            if len(results) >= max_defs:
                break
        if len(results) >= max_defs:
            break
    if follow_forms and results and all_form_of and lemmas:
        limiter = getattr(_thread_state, "limiter", None)
        for lemma in lemmas[:MAX_LEMMAS]:
            if limiter is not None and not limiter.wait():
                break
            try:
                lemma_defs = fetch_definitions(
                    lemma, lang, wiki, max_defs, examples, session=session, follow_forms=False
                )
            except requests.RequestException:
                continue
            for pos, definition, exs in lemma_defs:
                label = f"{pos} — {lemma}" if pos else lemma
                results.append((label, definition, exs))
    return results
