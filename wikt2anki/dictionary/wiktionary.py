"""Look up definitions on Wiktionary's REST API (online)."""

import html
import math
import queue
import re
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, InvalidStateError, wait as wait_futures
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import requests

API = "https://{wiki}.wiktionary.org/api/rest_v1/page/definition/{word}"
# Wikimedia asks for a descriptive User-Agent with contact info; requests without one may be blocked.
HEADERS = {
    "User-Agent": f"wikt2anki/1.0 (https://github.com/VincentM9/wikt2anki) python-requests/{requests.__version__}"
}
DEFAULT_DELAY = 0.25
DEFAULT_WORKERS = 3
MAX_WORKERS = 3

_thread_state = threading.local()


class _RateLimiter:
    """Thread-safe start-time limiter with a shared pause window for 429 responses."""

    _real_sleep = staticmethod(time.sleep)

    def __init__(self, delay=DEFAULT_DELAY):
        self.delay = delay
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
            target = time.monotonic() + wait
            if target > self._pause_until:
                self._pause_until = target
            if self._next_start is None or target > self._next_start:
                self._next_start = target

    def _sleep(self, seconds):
        if time.sleep is not _RateLimiter._real_sleep:
            time.sleep(seconds)
            return self._stop_event.is_set()
        return self._stop_event.wait(seconds)

    def wait(self):
        reserved = None
        slept = False
        while True:
            with self._lock:
                if self._stopped:
                    return False
                now = time.monotonic()
                earliest = max(now, self._pause_until)
                if reserved is None:
                    if self._next_start is not None:
                        earliest = max(earliest, self._next_start)
                    reserved = earliest
                    self._next_start = reserved + self.delay
                elif self._pause_until > reserved:
                    reserved = max(self._pause_until, self._next_start or 0.0)
                    self._next_start = reserved + self.delay
                    slept = False
                elif slept:
                    return True
                wait_for = reserved - now
            if wait_for <= 0:
                return True
            if self._sleep(wait_for):
                return False
            slept = True


def fetch_many(words, fetch_fn, *, delay=DEFAULT_DELAY, workers=DEFAULT_WORKERS,
               session_factory=requests.Session):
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

    limiter = _RateLimiter(delay)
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
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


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


def fetch_definitions(word, lang="en", wiki="en", max_defs=3, examples=True, session=None):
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
            if len(results) >= max_defs:
                return results
    return results
