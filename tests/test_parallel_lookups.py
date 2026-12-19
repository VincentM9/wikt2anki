import heapq
import os
import random
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from wikt2anki import deck
from wikt2anki.chat import commands, tools
from wikt2anki.chat.drafts import Draft
from wikt2anki.dictionary import wiktionary


class _FakeClock:
    """Thread-safe virtual monotonic clock for rate-limiter spacing tests."""

    def __init__(self, expected_starts):
        self.cond = threading.Condition()
        self.now = 0.0
        self.starts = []
        self.heap = []
        self.woken = 0
        self.expected_starts = expected_starts

    def monotonic(self):
        with self.cond:
            return self.now

    def sleep(self, seconds):
        with self.cond:
            target = self.now + seconds
            token = (target, threading.get_ident())
            heapq.heappush(self.heap, token)
            self.cond.notify_all()
            while not (self.heap[0] == token and len(self.starts) >= self.woken + 1):
                if not self.cond.wait(timeout=1):
                    break
            if self.heap and self.heap[0] == token:
                heapq.heappop(self.heap)
            if target > self.now:
                self.now = target
            self.woken += 1
            self.cond.notify_all()

    def record_start(self, word):
        with self.cond:
            self.starts.append((word, self.now))
            self.cond.notify_all()


def _fast_fetch_many(*args, **kwargs):
    lock = threading.Lock()
    now = 0.0

    def clock():
        with lock:
            return now

    def sleep(seconds):
        nonlocal now
        with lock:
            now += seconds

    kwargs.setdefault("_clock", clock)
    kwargs.setdefault("_sleep", sleep)
    return wiktionary.fetch_many(*args, **kwargs)


class _FakeSession:
    def __init__(self, creator_id=None, handler=None):
        self.creator_id = creator_id
        self.handler = handler
        self.closed = False

    def get(self, url, headers=None, timeout=15):
        return self.handler(url, headers=headers, timeout=timeout, session=self)

    def close(self):
        self.closed = True


class ParallelLookupTests(unittest.TestCase):

    def test_headers_include_contact_and_requests_version(self):
        agent = wiktionary.HEADERS["User-Agent"]
        self.assertIn("https://github.com/VincentM9/wikt2anki", agent)
        self.assertIn(f"python-requests/{requests.__version__}", agent)

    def test_results_return_in_input_order_when_completions_are_shuffled(self):
        words = ["first", "second", "third", "fourth"]
        # Force reverse completion inside each 3-worker window: third finishes before second before first.
        ready = {w: threading.Event() for w in words}

        def fetch(word, session):
            if word == "first":
                ready["second"].wait(timeout=2)
            elif word == "second":
                ready["third"].wait(timeout=2)
            ready[word].set()
            return [("Noun", f"def-{word}", [])]

        with closing(wiktionary.fetch_many(words, fetch, delay=0, workers=3)) as results:
            output = list(results)

        self.assertEqual([w for w, _, _ in output], words)
        self.assertEqual([d[0][1] for _, d, _ in output], [f"def-{w}" for w in words])
        self.assertTrue(all(err is None for _, _, err in output))

    def test_property_order_and_uniqueness_across_shuffled_completions(self):
        rng = random.Random(1234)
        for size in (1, 2, 3, 5, 10, 25):
            words = [f"w{i}" for i in range(size)]
            delays = [rng.uniform(0, 0.015) for _ in range(size)]
            delay_by_word = dict(zip(words, delays))
            error_word = words[rng.randrange(size)] if size > 2 else None
            seen_lock = threading.Lock()
            seen = []

            def fetch(word, session):
                time.sleep(delay_by_word[word])
                with seen_lock:
                    seen.append(word)
                if word == error_word:
                    raise requests.Timeout(f"timeout {word}")
                return [("Noun", word, [])]

            with self.subTest(size=size, error_word=error_word):
                with closing(wiktionary.fetch_many(words, fetch, delay=0, workers=3)) as results:
                    output = list(results)
                self.assertEqual([w for w, _, _ in output], words)
                self.assertEqual(sorted(seen), sorted(words))
                self.assertEqual(len(seen), len(words))
                for word, defs, err in output:
                    if word == error_word:
                        self.assertIsNone(defs)
                        self.assertIsInstance(err, requests.Timeout)
                    else:
                        self.assertIsNone(err)
                        self.assertEqual(defs, [("Noun", word, [])])

    def test_global_delay_and_max_three_concurrent_workers(self):
        words = [f"w{i}" for i in range(8)]
        clock = _FakeClock(len(words))
        active_lock = threading.Lock()
        active = 0
        max_active = 0
        real_sleep = time.sleep

        def fetch(word, session):
            nonlocal active, max_active
            with active_lock:
                active += 1
                max_active = max(max_active, active)
            clock.record_start(word)
            try:
                # Yield briefly so sibling workers can overlap when permitted.
                real_sleep(0.005)
                return [("Noun", word, [])]
            finally:
                with active_lock:
                    active -= 1

        with closing(wiktionary.fetch_many(
            words, fetch, delay=0.25, workers=3, _clock=clock.monotonic, _sleep=clock.sleep
        )) as results:
            output = list(results)

        self.assertEqual([w for w, _, _ in output], words)
        self.assertLessEqual(max_active, 3)
        times = sorted(t for _, t in clock.starts)
        self.assertEqual(len(times), len(words))
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, 0.25)

    def test_separate_session_per_worker_and_closed_at_end(self):
        sessions = []
        sessions_lock = threading.Lock()
        thread_sessions = {}

        def make_session():
            tid = threading.get_ident()
            sess = _FakeSession(creator_id=tid)
            with sessions_lock:
                sessions.append(sess)
            return sess

        def fetch(word, session):
            tid = threading.get_ident()
            with sessions_lock:
                if tid in thread_sessions:
                    self.assertIs(thread_sessions[tid], session)
                else:
                    thread_sessions[tid] = session
                self.assertEqual(session.creator_id, tid)
            time.sleep(0.01)
            return [("Noun", word, [])]

        with closing(wiktionary.fetch_many(
            ["a", "b", "c", "d", "e", "f"], fetch, delay=0, workers=3, session_factory=make_session
        )) as results:
            output = list(results)

        self.assertEqual(len(output), 6)
        self.assertGreaterEqual(len(sessions), 1)
        self.assertLessEqual(len(sessions), 3)
        self.assertTrue(all(s.closed for s in sessions))

    def test_rate_limit_429_pauses_all_workers(self):
        lock = threading.Lock()
        now = 0.0
        alpha_paused = threading.Event()
        first_429_done = False
        starts = []

        def fake_monotonic():
            with lock:
                return now

        def fake_sleep(seconds):
            nonlocal now
            # If this is the initial 0.25s slot sleep before alpha's 429, hold until alpha registers its pause.
            if seconds < 1.0:
                alpha_paused.wait(timeout=2)
            else:
                alpha_paused.set()
            with lock:
                now += seconds

        def reply(status, data=None, headers=None):
            resp = Mock(status_code=status, headers=headers or {})
            resp.json.return_value = data if data is not None else {
                "en": [{"partOfSpeech": "Noun", "language": "English",
                        "definitions": [{"definition": "ok"}]}]
            }
            resp.raise_for_status.side_effect = (
                requests.HTTPError(str(status)) if status >= 400 else None)
            return resp

        def handler(url, headers=None, timeout=15, session=None):
            nonlocal first_429_done
            word = url.rsplit("/", 1)[-1]
            with lock:
                t = now
                starts.append((word, t))
                if word == "alpha" and not first_429_done:
                    first_429_done = True
                    return reply(429, headers={"Retry-After": "10"})
            return reply(200)

        with patch("sys.stderr"):
            with closing(wiktionary.fetch_many(
                ["alpha", "beta"],
                lambda word, session: wiktionary.fetch_definitions(word, "en", session=session),
                delay=0.25, workers=2,
                session_factory=lambda: _FakeSession(handler=handler),
                _clock=fake_monotonic, _sleep=fake_sleep,
            )) as results:
                output = list(results)

        self.assertEqual([w for w, _, _ in output], ["alpha", "beta"])
        self.assertTrue(all(err is None for _, _, err in output))
        alpha_times = [t for w, t in starts if w == "alpha"]
        beta_times = [t for w, t in starts if w == "beta"]
        self.assertEqual(len(alpha_times), 2)
        self.assertEqual(len(beta_times), 1)
        self.assertGreaterEqual(alpha_times[1] - alpha_times[0], 10.0)
        self.assertGreaterEqual(beta_times[0] - alpha_times[0], 10.0)

    def test_keyboard_interrupt_cancels_pending_ignores_late_and_checkpoints_partial(self):
        with tempfile.TemporaryDirectory() as folder:
            draft = Draft(folder)
            words = ["one", "two", "three", "four", "five"]
            submitted = []
            submitted_lock = threading.Lock()
            late_event = threading.Event()
            release_late = threading.Event()
            late_done = threading.Event()

            def fetch(word, lang, max_defs=3, session=None):
                with submitted_lock:
                    submitted.append(word)
                if word == "one":
                    return [("Noun", "first", [])]
                if word == "two":
                    # Stay running until after KeyboardInterrupt unwinds.
                    late_event.set()
                    release_late.wait(timeout=2)
                    try:
                        return [("Noun", "late", [])]
                    finally:
                        late_done.set()
                return [("Noun", word, [])]

            orig_checkpoint = tools.checkpoint

            def interrupt_on_first(changed=()):
                orig_checkpoint(changed)
                raise KeyboardInterrupt

            with patch.object(tools, "cards", {}), \
                    patch.object(tools, "draft", draft), \
                    patch.object(tools, "unsaved", False), \
                    patch.object(tools, "offline_db", None), \
                    patch.object(tools, "last_lang", "en"), \
                    patch.object(tools, "fetch_definitions", side_effect=fetch), \
                    patch.object(tools, "checkpoint", side_effect=interrupt_on_first), \
                    patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), \
                    patch("builtins.print") as printed:
                commands.run_command("/add en: " + ", ".join(words))
                release_late.set()
                if late_event.is_set():
                    self.assertTrue(late_done.wait(timeout=2))
                output = "\n".join(str(c.args[0]) for c in printed.call_args_list if c.args)
                self.assertIn("(stopped, 1 word(s) added so far)", output)
                self.assertEqual(list(tools.cards), [("one", "en")])
                restored, _, _, dirty = Draft(folder).restore(draft.id)
                self.assertTrue(dirty)
                self.assertEqual(list(restored), [("one", "en")])
                self.assertNotIn("four", submitted)
                self.assertNotIn("five", submitted)

    def test_collect_words_does_not_fetch_kept_custom_or_selected_words(self):
        selected_entry = tools.CardEntry(
            [("Noun", "first", []), ("Noun", "second", [])],
            "https://en.wiktionary.org/wiki/keep_sel",
            selected=(2,),
        )
        custom_entry = tools.CardEntry([("Answer", "custom", [])], tools.CUSTOM_CARD_SOURCE)
        fetched = []

        def fake_fetch(word, lang, max_defs=3, session=None):
            fetched.append(word)
            return [("Noun", f"{word} def", [])]

        with patch.object(tools, "cards", {
            ("keep_custom", "en"): custom_entry,
            ("keep_sel", "en"): selected_entry,
        }), patch.object(tools, "draft", None), \
                patch.object(tools, "unsaved", False), \
                patch.object(tools, "offline_db", None), \
                patch.object(tools, "last_lang", "en"), \
                patch.object(tools, "fetch_definitions", side_effect=fake_fetch), \
                patch.object(tools, "fetch_many", side_effect=_fast_fetch_many), \
                patch("builtins.print"):
            result = tools.collect_words(
                ["keep_custom", "fresh1", "keep_sel", "fresh2"], "en", include_known=True
            )

        self.assertEqual(sorted(fetched), ["fresh1", "fresh2"])
        self.assertNotIn("keep_custom", fetched)
        self.assertNotIn("keep_sel", fetched)
        self.assertEqual(
            result.splitlines()[:4],
            [
                "keep_custom: already in deck. Kept custom answer.",
                "fresh1: added. (Noun) fresh1 def",
                "keep_sel: already in deck. Kept selected meanings. (Noun) second",
                "fresh2: added. (Noun) fresh2 def",
            ],
        )

    def test_blocked_fetch_returns_promptly_on_close_and_interrupt(self):
        for workers in (1, 2, 3):
            for mode in ("close", "keyboard_interrupt"):
                with self.subTest(workers=workers, mode=mode):
                    words = (["fast", "blocked"] + [f"extra{i}" for i in range(workers - 2)] + ["later"]
                             if workers >= 2 else ["blocked", "later"])
                    started = {w: threading.Event() for w in words if w not in ("fast", "later")}
                    never_set = threading.Event()
                    self.addCleanup(never_set.set)
                    blocked_threads = []
                    sessions = {}
                    sessions_lock = threading.Lock()

                    def make_session():
                        return _FakeSession()

                    def fetch(word, session):
                        with sessions_lock:
                            sessions[word] = session
                            if word != "fast":
                                blocked_threads.append(threading.current_thread())
                        if word != "fast":
                            if word in started:
                                started[word].set()
                            never_set.wait()
                        else:
                            for event in started.values():
                                event.wait(timeout=2)
                        return [("Noun", word, [])]

                    results = wiktionary.fetch_many(
                        words, fetch, delay=0, workers=workers, session_factory=make_session
                    )
                    if "fast" in words:
                        first = next(results)
                        self.assertEqual(first[0], "fast")
                        for event in started.values():
                            self.assertTrue(event.wait(timeout=2))

                    start = time.monotonic()
                    if "fast" in words:
                        if mode == "close":
                            results.close()
                        else:
                            with self.assertRaises(KeyboardInterrupt):
                                results.throw(KeyboardInterrupt)
                    else:
                        # Interrupt a blocked first next() call via KeyboardInterrupt in wait_futures.
                        def interrupt_wait(*args, **kwargs):
                            for event in started.values():
                                self.assertTrue(event.wait(timeout=2))
                            raise KeyboardInterrupt

                        with patch.object(wiktionary, "wait_futures", side_effect=interrupt_wait):
                            with self.assertRaises(KeyboardInterrupt):
                                next(results)
                    elapsed = time.monotonic() - start

                    self.assertLess(elapsed, 1.0)
                    with sessions_lock:
                        blocked_snapshot = list(blocked_threads)
                        blocked_words = [w for w in sessions if w != "fast"]
                    self.assertEqual(len(blocked_snapshot), len(started))
                    self.assertTrue(all(t.daemon for t in blocked_snapshot))
                    self.assertTrue(all(t.is_alive() for t in blocked_snapshot))
                    with sessions_lock:
                        for w in blocked_words:
                            self.assertFalse(sessions[w].closed)
                        self.assertNotIn("later", sessions)
                        if "fast" in sessions:
                            self.assertTrue(sessions["fast"].closed)
                    never_set.set()
                    for t in blocked_snapshot:
                        t.join(timeout=2)

    def test_rate_limiter_stop_wakes_sleeping_wait_promptly(self):
        limiter = wiktionary._RateLimiter(delay=30.0)
        self.assertTrue(limiter.wait())
        results = []
        waiting = threading.Event()

        def worker():
            waiting.set()
            results.append(limiter.wait())

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(waiting.wait(timeout=1))
        time.sleep(0.05)
        start = time.monotonic()
        limiter.stop()
        thread.join(timeout=1.0)
        elapsed = time.monotonic() - start
        self.assertFalse(thread.is_alive())
        self.assertLess(elapsed, 0.5)
        self.assertEqual(results, [False])

    def test_rate_limiter_does_not_detect_patched_time_sleep(self):
        self.assertFalse(hasattr(wiktionary._RateLimiter, "_real_sleep"))
        limiter = wiktionary._RateLimiter(delay=30.0)
        self.assertTrue(limiter.wait())
        results = []
        waiting = threading.Event()

        def worker():
            waiting.set()
            results.append(limiter.wait())

        with patch("time.sleep", side_effect=AssertionError("time.sleep must not be called")):
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            self.assertTrue(waiting.wait(timeout=1))
            # Give worker a moment to enter stop-event wait (use an Event timeout, not time.sleep).
            threading.Event().wait(0.05)
            start = time.monotonic()
            limiter.stop()
            thread.join(timeout=1.0)
            elapsed = time.monotonic() - start
        self.assertFalse(thread.is_alive())
        self.assertLess(elapsed, 0.5)
        self.assertEqual(results, [False])

    def test_rate_limiter_wait_loops_until_reserved_time_on_early_wakeups(self):
        now = 0.0
        sleep_calls = []

        def fake_clock():
            return now

        def fake_sleep(seconds):
            nonlocal now
            sleep_calls.append(seconds)
            # Simulate waking up early, advancing at most 0.1s per sleep.
            now += min(seconds, 0.1)

        limiter = wiktionary._RateLimiter(delay=0.25, clock=fake_clock, sleep=fake_sleep)
        self.assertTrue(limiter.wait())
        self.assertEqual(sleep_calls, [])
        self.assertTrue(limiter.wait())
        self.assertGreaterEqual(now, 0.25)
        self.assertEqual(len(sleep_calls), 3)
        self.assertAlmostEqual(sleep_calls[0], 0.25)
        self.assertAlmostEqual(sleep_calls[1], 0.15)
        self.assertAlmostEqual(sleep_calls[2], 0.05)

    def test_rate_limiter_stop_during_injected_sleep_returns_false(self):
        now = 0.0
        sleep_calls = []

        def fake_clock():
            return now

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            limiter.stop()

        limiter = wiktionary._RateLimiter(delay=5.0, clock=fake_clock, sleep=fake_sleep)
        self.assertTrue(limiter.wait())
        self.assertFalse(limiter.wait())
        self.assertEqual(sleep_calls, [5.0])
        # Once stopped, wait returns False immediately without sleeping.
        self.assertFalse(limiter.wait())
        self.assertEqual(sleep_calls, [5.0])

    def test_rate_limiter_property_spacing_and_pause_across_partial_sleeps(self):
        rng = random.Random(2026)
        for delay in (0.0, 0.1, 0.25, 1.0):
            for sleep_fraction in (0.25, 0.5, 1.0):
                with self.subTest(delay=delay, sleep_fraction=sleep_fraction):
                    now = 10.0
                    paused_until = 0.0
                    injected_mid_pause = False

                    def fake_clock():
                        return now

                    def fake_sleep(seconds):
                        nonlocal now, paused_until, injected_mid_pause
                        if not injected_mid_pause and rng.random() < 0.3:
                            injected_mid_pause = True
                            extra = rng.uniform(0.5, 3.0)
                            paused_until = max(paused_until, now + extra)
                            limiter.pause(extra)
                        now += seconds if seconds < 1e-6 else seconds * sleep_fraction

                    limiter = wiktionary._RateLimiter(delay=delay, clock=fake_clock, sleep=fake_sleep)
                    limiter.pause(0)
                    limiter.pause(-5)
                    starts = []
                    for _ in range(12):
                        injected_mid_pause = False
                        if rng.random() < 0.25:
                            extra = rng.uniform(0.5, 4.0)
                            paused_until = max(paused_until, now + extra)
                            limiter.pause(extra)
                        self.assertTrue(limiter.wait())
                        starts.append(now)
                        self.assertGreaterEqual(now, paused_until - 1e-9)
                    for earlier, later in zip(starts, starts[1:]):
                        self.assertGreaterEqual(later - earlier, delay - 1e-9)
                    if delay == 0.0 and paused_until == 0.0:
                        self.assertTrue(all(t == 10.0 for t in starts))
                    limiter.stop()
                    self.assertFalse(limiter.wait())

    def test_deck_rejects_workers_outside_one_to_three(self):
        import io
        with tempfile.TemporaryDirectory() as folder:
            previous = os.getcwd()
            os.chdir(folder)
            # Leave the folder before it's deleted; Windows can't remove the current directory.
            try:
                for bad in ("0", "4", "-1"):
                    stderr = io.StringIO()
                    with self.subTest(workers=bad), patch("sys.stderr", stderr), \
                            patch("sys.argv", ["deck", "hello", "--workers", bad]):
                        with self.assertRaises(SystemExit) as stop:
                            deck.main()
                        self.assertEqual(stop.exception.code, 2)
                        self.assertIn("--workers must be between 1 and 3", stderr.getvalue())
            finally:
                os.chdir(previous)


if __name__ == "__main__":
    unittest.main()
