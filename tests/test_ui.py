import contextvars
import io
import random
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from wikt2anki import ui
from wikt2anki.chat import commands, history, known, tools
from wikt2anki.chat.drafts import Draft


class FakeFrontend:
    def __init__(self, *, ask_answers=(), choose_answers=(), confirm_answers=(), choose_many_answers=()):
        self.ask_answers = list(ask_answers)
        self.choose_answers = list(choose_answers)
        self.confirm_answers = list(confirm_answers)
        self.choose_many_answers = list(choose_many_answers)
        self.calls = []

    def ask(self, prompt, default=None):
        self.calls.append(("ask", prompt, default))
        return self.ask_answers.pop(0) if self.ask_answers else None

    def choose(self, prompt, options):
        self.calls.append(("choose", prompt, list(options)))
        return self.choose_answers.pop(0) if self.choose_answers else None

    def confirm(self, prompt, default=False):
        self.calls.append(("confirm", prompt, default))
        return self.confirm_answers.pop(0) if self.confirm_answers else default

    def choose_many(self, prompt, options, page_size):
        self.calls.append(("choose_many", prompt, list(options), page_size))
        return self.choose_many_answers.pop(0) if self.choose_many_answers else None


class MinimalFrontend:
    """Implements only ask, choose, and confirm (no choose_many)."""

    def __init__(self, *, ask_answers=(), choose_answers=(), confirm_answers=()):
        self.ask_answers = list(ask_answers)
        self.choose_answers = list(choose_answers)
        self.confirm_answers = list(confirm_answers)
        self.calls = []

    def ask(self, prompt, default=None):
        self.calls.append(("ask", prompt, default))
        return self.ask_answers.pop(0) if self.ask_answers else None

    def choose(self, prompt, options):
        self.calls.append(("choose", prompt, list(options)))
        return self.choose_answers.pop(0) if self.choose_answers else None

    def confirm(self, prompt, default=False):
        self.calls.append(("confirm", prompt, default))
        return self.confirm_answers.pop(0) if self.confirm_answers else default


class TerminalFrontendTests(unittest.TestCase):
    def test_ask_prompt_default_strip_and_cancel(self):
        tf = ui.TerminalFrontend()
        with patch("builtins.input", return_value="  café  ") as inp:
            self.assertEqual(tf.ask("Exact text to hide [default: cafe]: ", default="cafe"), "café")
            inp.assert_called_once_with("Exact text to hide [default: cafe]: ")
        with patch("builtins.input", return_value="   "):
            self.assertEqual(tf.ask("Text: ", default="fallback"), "fallback")
            self.assertEqual(tf.ask("Text: "), "")
        for exc in (EOFError, KeyboardInterrupt):
            with self.subTest(exc=exc), patch("builtins.input", side_effect=exc):
                self.assertIsNone(tf.ask("Text: ", default="fallback"))

    def test_choose_prints_numbered_options_and_parses_strictly(self):
        tf = ui.TerminalFrontend()
        options = ["first", "second"]
        with patch("builtins.print") as printed, patch("builtins.input", return_value=" 2 ") as inp:
            self.assertEqual(tf.choose("Pick: ", options), 1)
            inp.assert_called_once_with("Pick: ")
            self.assertEqual([c.args[0] for c in printed.call_args_list], ["  1. first", "  2. second"])
        for bad in ("", "0", "3", "01", "two"):
            with self.subTest(bad=bad), patch("builtins.print"), patch("builtins.input", return_value=bad):
                self.assertIsNone(tf.choose("Pick: ", options))
        for exc in (EOFError, KeyboardInterrupt):
            with self.subTest(exc=exc), patch("builtins.print"), patch("builtins.input", side_effect=exc):
                self.assertIsNone(tf.choose("Pick: ", options))

    def test_confirm_parsing_default_and_cancel(self):
        tf = ui.TerminalFrontend()
        for raw, default, expected in [
            ("y", False, True),
            (" YES ", False, True),
            ("n", True, False),
            ("no", True, False),
            ("", False, False),
            ("", True, True),
            ("maybe", True, False),
        ]:
            with self.subTest(raw=raw, default=default), patch("builtins.input", return_value=raw) as inp:
                self.assertIs(tf.confirm("Allow? [y/N] ", default=default), expected)
                inp.assert_called_once_with("Allow? [y/N] ")
        for exc in (EOFError, KeyboardInterrupt):
            with self.subTest(exc=exc), patch("builtins.input", side_effect=exc):
                self.assertFalse(tf.confirm("Allow? [y/N] ", default=True))

    def test_choose_many_paging_validation_and_cancel(self):
        tf = ui.TerminalFrontend()
        prompt = "Choose numbers (1,3), n for next, or Enter to cancel: "
        options = ["uno", "dos", "tres"]
        with patch("builtins.print") as printed, \
                patch("builtins.input", side_effect=["n", "9", "1"]) as inp:
            self.assertEqual(tf.choose_many(prompt, options, page_size=2), [2])
            self.assertEqual(inp.call_count, 3)
            self.assertTrue(all(c.args[0] == prompt for c in inp.call_args_list))
            lines = [c.args[0] for c in printed.call_args_list]
            self.assertEqual(lines, ["1. uno", "2. dos", "1. tres", "Choose numbers shown on this page."])

        with patch("builtins.print") as printed, patch("builtins.input", side_effect=["3, 1, 1"]):
            self.assertEqual(tf.choose_many(prompt, options, page_size=5), [0, 2])
            self.assertEqual([c.args[0] for c in printed.call_args_list], ["1. uno", "2. dos", "3. tres"])

        with patch("builtins.print") as printed, patch("builtins.input", side_effect=["n"]):
            self.assertIsNone(tf.choose_many(prompt, ["uno"], page_size=2))
            self.assertEqual([c.args[0] for c in printed.call_args_list], ["1. uno", "End of the candidate list."])

        for side_effect in ([""], [EOFError], [KeyboardInterrupt]):
            with self.subTest(side_effect=side_effect), patch("builtins.print"), \
                    patch("builtins.input", side_effect=side_effect):
                self.assertIsNone(tf.choose_many(prompt, options, page_size=2))

        self.assertIsNone(tf.choose_many(prompt, [], page_size=2))


class FakeFrontendIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for module, name, value in [
            (known, "DATA_DIR", temp.name),
            (tools, "DATA_DIR", temp.name),
            (tools, "draft", Draft(temp.name)),
            (tools, "cards", {}),
            (tools, "offline_db", None),
            (tools, "unsaved", False),
            (tools, "last_lang", "en"),
            (tools, "legacy_guid_lang", "en"),
        ]:
            p = patch.object(module, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_cloze_uses_fake_frontend_without_calling_input(self):
        key = ("ana", "en")
        tools.cards[key] = tools.CardEntry([("Noun", "fruit", ["banana"])], "")
        fake = FakeFrontend(choose_answers=[0, 1], ask_answers=[""])
        with ui.frontend(fake), patch("builtins.input") as inp, patch("builtins.print"):
            self.assertTrue(commands.run_command("/cloze en: ana"))
            inp.assert_not_called()
        self.assertEqual(tools.cards[key].clozes[0].start, 3)
        self.assertEqual(fake.calls[0], ("choose", "Choose a sentence number, or Enter to cancel: ", ["banana"]))
        self.assertEqual(fake.calls[1], ("ask", "Exact text to hide [default: ana]: ", "ana"))
        self.assertEqual(fake.calls[2], ("choose", "Choose occurrence: ", ["b[…]na", "ban[…]"]))

    def test_cloze_cancel_on_ask_returns_false(self):
        key = ("ana", "en")
        tools.cards[key] = tools.CardEntry([("Noun", "fruit", ["banana"])], "")
        fake = FakeFrontend(choose_answers=[0], ask_answers=[None])
        with ui.frontend(fake), patch("builtins.input") as inp, patch("builtins.print"):
            self.assertFalse(commands.run_command("/cloze en: ana"))
            inp.assert_not_called()
        self.assertEqual(tools.cards[key].clozes, ())

    def test_mine_uses_fake_frontend_without_calling_input(self):
        srt = self.root / "ep.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nPan y café.\n", encoding="utf-8")
        fake = FakeFrontend(choose_many_answers=[[2]])
        with ui.frontend(fake), patch("builtins.input") as inp, patch("builtins.print"), \
                patch.object(tools, "fetch_definitions", return_value=[("Noun", "coffee", [])]):
            self.assertTrue(commands.run_command(f"/mine es: {srt}"))
            inp.assert_not_called()
        self.assertEqual(list(tools.cards), [("café", "es")])
        self.assertEqual(fake.calls[0][0], "choose_many")
        self.assertEqual(fake.calls[0][1], "Choose numbers (1,3), n for next, or Enter to cancel: ")
        self.assertEqual(fake.calls[0][3], 15)

    def test_mine_works_with_minimal_three_method_frontend(self):
        srt = self.root / "ep.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nPan y café.\n", encoding="utf-8")
        minimal = MinimalFrontend(ask_answers=["3"])
        with ui.frontend(minimal), patch("builtins.input") as inp, patch("builtins.print"), \
                patch.object(tools, "fetch_definitions", return_value=[("Noun", "coffee", [])]):
            self.assertTrue(commands.run_command(f"/mine es: {srt}"))
            inp.assert_not_called()
        self.assertEqual(list(tools.cards), [("café", "es")])

    def test_history_permission_uses_fake_frontend_even_without_tty(self):
        (self.root / "chat-logs").mkdir()
        (self.root / "chat-logs" / "chat-old.jsonl").write_text(
            '{"event": "user", "text": "private lesson"}\n', encoding="utf-8"
        )
        chats = history.ChatHistory(self.root)
        _, reader = chats.tools
        deny = FakeFrontend(confirm_answers=[False])
        with ui.frontend(deny), patch("sys.stdin.isatty", return_value=False), \
                patch("sys.stdout.isatty", return_value=False), patch("builtins.input") as inp:
            self.assertNotIn("private lesson", reader.call({}))
            inp.assert_not_called()
        self.assertEqual(deny.calls, [
            ("confirm", "Allow the model to read earlier chat logs this session? [y/N] ", False),
        ])

        allow = FakeFrontend(confirm_answers=[True])
        with ui.frontend(allow), patch("sys.stdin.isatty", return_value=False), \
                patch("sys.stdout.isatty", return_value=False), patch("builtins.input") as inp:
            self.assertIn("private lesson", reader.call({}))
            inp.assert_not_called()
        self.assertEqual(len(allow.calls), 1)


class ContextIsolationTests(unittest.TestCase):
    def test_frontends_are_isolated_per_thread_and_nested(self):
        barrier = threading.Barrier(2)
        results = {}

        def worker(name, answer):
            fake = FakeFrontend(ask_answers=[answer])
            with ui.frontend(fake):
                barrier.wait(timeout=5)
                results[name] = ui.ask("prompt?")

        t1 = threading.Thread(target=worker, args=("a", "alpha"))
        t2 = threading.Thread(target=worker, args=("b", "beta"))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(results, {"a": "alpha", "b": "beta"})
        self.assertTrue(ui.is_terminal())

        outer = FakeFrontend(ask_answers=["outer"])
        inner = FakeFrontend(ask_answers=["inner"])
        with ui.frontend(outer):
            with ui.frontend(inner):
                self.assertEqual(ui.ask("q"), "inner")
            self.assertEqual(ui.ask("q"), "outer")
        self.assertTrue(ui.is_terminal())

    def test_copied_context_propagates_frontend_to_new_thread(self):
        fake = FakeFrontend(ask_answers=["inherited"])
        result = []
        with ui.frontend(fake):
            ctx = contextvars.copy_context()

        def worker():
            result.append(ui.ask("q"))

        t = threading.Thread(target=ctx.run, args=(worker,))
        t.start()
        t.join(timeout=5)
        self.assertEqual(result, ["inherited"])


class OutputRouterTests(unittest.TestCase):
    def test_routes_per_thread_falls_back_and_uninstalls(self):
        original = io.StringIO()
        with patch.object(sys, "stdout", original):
            router = ui.OutputRouter.install("stdout")
            self.assertIs(sys.stdout, router)
            self.assertIs(ui.OutputRouter.install("stdout"), router)
            self.assertEqual(router.encoding, "utf-8")
            self.assertFalse(router.isatty())
            router.flush()

            print("before")
            captured = []
            with ui.capture_output(captured.append):
                print("inside")
                router.flush()
                self.assertFalse(router.isatty())
            print("after")

            router.uninstall()
            self.assertIs(sys.stdout, original)
            router.uninstall()  # idempotent
            print("restored")

        self.assertEqual("".join(captured), "inside\n")
        self.assertEqual(original.getvalue(), "before\nafter\nrestored\n")

    def test_stderr_install_and_uninstall(self):
        original = io.StringIO()
        with patch.object(sys, "stderr", original):
            router = ui.OutputRouter.install("stderr")
            captured = []
            with ui.capture_output(captured.append):
                sys.stderr.write("err")
            sys.stderr.write("orig")
            router.uninstall()
            self.assertIs(sys.stderr, original)
        self.assertEqual(captured, ["err"])
        self.assertEqual(original.getvalue(), "orig")

    def test_property_random_interleavings_stay_in_own_sink_in_order(self):
        seed = 20261218
        num_threads = 4
        writes_per_thread = 60
        original = io.StringIO()
        router = ui.OutputRouter(original)
        sinks = [[] for _ in range(num_threads)]
        expected = [[f"t{tid}-m{seq}\n" for seq in range(writes_per_thread)] for tid in range(num_threads)]
        start_gate = threading.Event()
        errors = []

        def worker(tid):
            rng = random.Random(seed + tid)
            try:
                start_gate.wait(timeout=5)
                with ui.capture_output(sinks[tid].append):
                    for msg in expected[tid]:
                        # Randomly split messages into pieces to increase interleaving.
                        cut = rng.randint(1, len(msg) - 1)
                        sys.stdout.write(msg[:cut])
                        if rng.random() < 0.35:
                            sys.stdout.flush()
                        if rng.random() < 0.5:
                            threading.Event().wait(rng.uniform(0.0, 0.001))
                        sys.stdout.write(msg[cut:])
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        with patch.object(sys, "stdout", router):
            threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(num_threads)]
            for t in threads:
                t.start()
            start_gate.set()
            for t in threads:
                t.join(timeout=10)
            sys.stdout.write("unscoped\n")

        self.assertEqual(errors, [])
        for tid in range(num_threads):
            with self.subTest(thread=tid):
                self.assertEqual("".join(sinks[tid]), "".join(expected[tid]))
        self.assertEqual(original.getvalue(), "unscoped\n")


class CanPromptTests(unittest.TestCase):
    def test_terminal_frontend_follows_stdin_isatty(self):
        for is_tty in (True, False):
            with self.subTest(is_tty=is_tty), patch.object(sys.stdin, "isatty", return_value=is_tty):
                self.assertEqual(ui.can_prompt(), is_tty)

    def test_non_terminal_frontend_defaults_true_unless_overridden(self):
        class BasicFrontend:
            pass

        class CustomFrontend:
            def __init__(self, allowed):
                self._allowed = allowed

            def can_prompt(self):
                return self._allowed

        with patch.object(sys.stdin, "isatty", return_value=False):
            with ui.frontend(BasicFrontend()):
                self.assertTrue(ui.can_prompt())
            with ui.frontend(CustomFrontend(False)):
                self.assertFalse(ui.can_prompt())
            with ui.frontend(CustomFrontend(True)):
                self.assertTrue(ui.can_prompt())


if __name__ == "__main__":
    unittest.main()
