"""Tests for OS sandboxing (bubblewrap, Seatbelt, AppContainer) and fallback policy."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import MagicMock, patch

from wikt2anki import ui
from wikt2anki.chat import commands, tools
from wikt2anki.web import WebError, captions, downloads, extract, sandbox, transcribe

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = (ROOT / "wikt2anki").resolve()


def _sandbox_available() -> bool:
    try:
        return bool(sandbox.status().available)
    except Exception:
        return False


def _pairs(argv: list[str], flag: str) -> list[tuple[str, str]]:
    out = []
    i = 0
    while i < len(argv):
        if argv[i] == flag and i + 2 < len(argv):
            out.append((argv[i + 1], argv[i + 2]))
            i += 3
        else:
            i += 1
    return out


class BuilderTests(unittest.TestCase):
    def test_bwrap_argv_no_network_is_minimal_and_isolated(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            ro_dir = base / "session"
            ro_dir.mkdir()
            env = {
                "PATH": "/usr/bin:/bin",
                "PYTHONUTF8": "1",
                "HOME": str(Path.home()),
                "SECRET_TOKEN": "should-be-cleared-by-clearenv",
            }
            argv = sandbox.build_bwrap_argv(
                [sys.executable, "-I", "-c", "print(1)"],
                cwd=ro_dir,
                env=env,
                read_paths=[ro_dir],
                write_paths=(),
                network=False,
            )

        self.assertIn("--unshare-all", argv)
        self.assertNotIn("--share-net", argv)
        self.assertIn("--die-with-parent", argv)
        self.assertIn("--new-session", argv)
        self.assertIn("--clearenv", argv)
        cap_idx = argv.index("--cap-drop")
        self.assertEqual(argv[cap_idx + 1], "ALL")

        ro_binds = _pairs(argv, "--ro-bind")
        ro_try_binds = _pairs(argv, "--ro-bind-try")
        rw_binds = _pairs(argv, "--bind")
        all_ro_sources = {src for src, _ in ro_binds + ro_try_binds}

        # Never expose root, repo root, or home folder.
        self.assertNotIn("/", all_ro_sources)
        self.assertNotIn(str(ROOT.resolve()), all_ro_sources)
        self.assertNotIn(str(Path.home().resolve()), all_ro_sources)
        self.assertEqual(rw_binds, [])

        # Package dir, venv, and read_path are bound read-only.
        self.assertIn((str(PACKAGE_DIR), str(PACKAGE_DIR)), ro_binds)
        self.assertIn((str(Path(sys.prefix).resolve()), str(Path(sys.prefix).resolve())), ro_binds)
        self.assertIn((str(ro_dir), str(ro_dir)), ro_binds)

        # Network-only /etc paths are omitted when network=False.
        for net_path in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl"):
            self.assertNotIn(net_path, all_ro_sources)

        # HOME is forced to /tmp and real HOME is never placed in --setenv.
        setenvs = dict(_pairs(argv, "--setenv"))
        self.assertEqual(setenvs.get("HOME"), "/tmp")
        self.assertEqual(setenvs.get("PYTHONUTF8"), "1")
        self.assertNotIn(str(Path.home()), [v for k, v in _pairs(argv, "--setenv") if k == "HOME"])

        # Separator before child argv.
        sep = argv.index("--")
        self.assertEqual(argv[sep + 1 :], [sys.executable, "-I", "-c", "print(1)"])

    def test_bwrap_argv_with_network_and_write_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            rw_dir = (Path(folder) / "out").resolve()
            rw_dir.mkdir()
            argv = sandbox.build_bwrap_argv(
                [sys.executable, "-I", "-c", "print(1)"],
                cwd=rw_dir,
                env={"PATH": "/usr/bin:/bin"},
                read_paths=(),
                write_paths=[rw_dir],
                network=True,
            )

        self.assertIn("--unshare-all", argv)
        self.assertIn("--share-net", argv)
        ro_try_sources = {src for src, _ in _pairs(argv, "--ro-bind-try")}
        for net_path in (
            "/etc/resolv.conf",
            "/etc/hosts",
            "/etc/nsswitch.conf",
            "/etc/ssl",
            "/etc/ca-certificates",
            "/etc/pki",
        ):
            self.assertIn(net_path, ro_try_sources)
        self.assertIn((str(rw_dir), str(rw_dir)), _pairs(argv, "--bind"))
        self.assertNotIn((str(rw_dir), str(rw_dir)), _pairs(argv, "--ro-bind"))

    def test_seatbelt_profile_default_deny_and_network_modes(self):
        profile_offline = sandbox.build_seatbelt_profile(
            ["/usr/bin/python3", "-I", "-c", "pass"],
            read_paths=["/tmp/session-ro"],
            write_paths=(),
            network=False,
        )
        self.assertIn("(version 1)", profile_offline)
        self.assertIn("(deny default)", profile_offline)
        self.assertIn("(deny network*)", profile_offline)
        self.assertNotIn("(allow network-outbound)", profile_offline)
        self.assertIn(sandbox.quote_sbpl(os.path.realpath("/tmp/session-ro")), profile_offline)
        self.assertIn('(literal "/dev/null")', profile_offline)

        profile_net = sandbox.build_seatbelt_profile(
            ["/usr/bin/python3", "-I", "-c", "pass"],
            read_paths=(),
            write_paths=["/tmp/session-rw"],
            network=True,
        )
        self.assertIn("(deny default)", profile_net)
        self.assertNotIn("(deny network*)", profile_net)
        self.assertIn("(allow network-outbound)", profile_net)
        for svc in (
            "com.apple.dnssd.service",
            "com.apple.trustd",
            "com.apple.SecurityServer",
            "com.apple.system.opendirectoryd.libinfo",
        ):
            self.assertIn(f'(global-name "{svc}")', profile_net)
        for net_file in (
            "/private/etc/ssl",
            "/private/etc/hosts",
            "/private/etc/resolv.conf",
            "/private/var/run/resolv.conf",
        ):
            self.assertIn(net_file, profile_net)

        argv = sandbox.build_seatbelt_argv(["/usr/bin/python3", "-V"], profile_offline)
        self.assertEqual(argv[:4], ["/usr/bin/sandbox-exec", "-p", profile_offline, "--"])

    def test_property_seatbelt_path_quoting(self):
        tricky_paths = [
            '/tmp/simple',
            '/tmp/with spaces/my file',
            '/tmp/with"quote',
            r'/tmp/with\backslash',
            r'/tmp/both\"and\\slashes',
            '/tmp/unicode-café-日本語-ñ',
            '/tmp/(parens) "quoted" \\dir',
            '/tmp/trailing\\',
        ]
        for raw in tricky_paths:
            with self.subTest(path=raw):
                quoted = sandbox.quote_sbpl(raw)
                self.assertTrue(quoted.startswith('"') and quoted.endswith('"'))
                inner = quoted[1:-1]
                # Every backslash must be followed by either \ or " (no raw unescaped quote).
                i = 0
                unescaped = []
                while i < len(inner):
                    ch = inner[i]
                    if ch == "\\":
                        self.assertLess(i + 1, len(inner), f"dangling backslash in {quoted}")
                        self.assertIn(inner[i + 1], ('\\', '"'))
                        unescaped.append(inner[i + 1])
                        i += 2
                    else:
                        self.assertNotEqual(ch, '"', f"unescaped quote in {quoted}")
                        unescaped.append(ch)
                        i += 1
                self.assertEqual("".join(unescaped), raw)

                profile = sandbox.build_seatbelt_profile(
                    ["/usr/bin/python3"],
                    read_paths=[raw],
                    write_paths=[raw],
                    network=False,
                    extra_ro_paths=(),
                )
                # The profile names resolved paths (/tmp is /private/tmp on macOS).
                self.assertIn(sandbox.quote_sbpl(os.path.realpath(raw)), profile)

    def test_windows_capabilities_and_env_block(self):
        self.assertEqual(sandbox.windows_capabilities(False), [])
        self.assertEqual(sandbox.windows_capabilities(True), ["S-1-15-3-1"])
        block = sandbox._windows_env_block({"z": "1", "A": "2", "m": "3"})
        self.assertEqual(block, "A=2\x00m=3\x00z=1\x00\x00")

    def test_linux_status_reports_missing_bwrap_and_apparmor(self):
        with patch.object(sandbox.sys, "platform", "linux"), \
                patch.object(sandbox.shutil, "which", return_value=None):
            st = sandbox._probe_linux()
        self.assertFalse(st.available)
        self.assertIsNone(st.kind)
        self.assertIn("bubblewrap", st.how_to_fix.lower())
        self.assertIn("sudo apt install bubblewrap", st.how_to_fix)

        fail_proc = NS(
            returncode=1,
            stdout="",
            stderr="bwrap: setting up uid map: Permission denied\n",
        )
        with patch.object(sandbox.sys, "platform", "linux"), \
                patch.object(sandbox.shutil, "which", return_value="/usr/bin/bwrap"), \
                patch.object(sandbox.subprocess, "run", return_value=fail_proc):
            st = sandbox._probe_linux()
        self.assertFalse(st.available)
        self.assertIn("apparmor", st.how_to_fix.lower())
        self.assertIn("kernel.apparmor_restrict_unprivileged_userns=0", st.how_to_fix)

    def test_other_platform_status_unavailable(self):
        with patch.object(sandbox.sys, "platform", "freebsd14"):
            st = sandbox._detect_status()
        self.assertFalse(st.available)
        self.assertIsNone(st.kind)
        self.assertIn("no supported OS sandbox", st.reason)


class FallbackPolicyAndCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = tools.reset_downloads(self.tmp.name)
        self.addCleanup(tools.close_downloads)
        self.unavailable = sandbox.Status(
            available=False,
            kind=None,
            reason="bwrap not installed",
            how_to_fix="Install bubblewrap: sudo apt install bubblewrap",
        )
        self.available = sandbox.Status(
            available=True,
            kind="bubblewrap",
            reason="",
            how_to_fix="",
        )

    def _fake_fetch(self, content: bytes = b"hello world\n", ext: str = ".txt", kind: str = "text"):
        did, path = self.store.allocate_path(ext)
        path.write_bytes(content)
        return (did, path, kind, f"sample{ext}", f"https://example.org/sample{ext}", len(content))

    def test_unavailable_approved_uses_fallback_and_asks_once_per_session(self):
        with patch.object(sandbox, "status", return_value=self.unavailable), \
                patch.object(ui, "can_prompt", return_value=True), \
                patch.object(ui, "confirm", return_value=True) as confirm, \
                patch.object(downloads, "fetch_to_sandbox", side_effect=[
                    self._fake_fetch(b"first\n"),
                    self._fake_fetch(b"second\n"),
                ]), \
                patch.object(extract, "run_extract", return_value={"title": None, "text": "ok", "truncated": False}) as run_ext:
            rec1 = downloads.download_and_extract("https://example.org/1.txt", self.store)
            rec2 = downloads.download_and_extract("https://example.org/2.txt", self.store)

        self.assertEqual(rec1.text, "ok")
        self.assertEqual(rec2.text, "ok")
        confirm.assert_called_once()
        self.assertFalse(confirm.call_args.kwargs.get("default", True))
        self.assertIn("bwrap not installed", confirm.call_args.args[0])
        self.assertIn("sudo apt install bubblewrap", confirm.call_args.args[0])
        self.assertEqual(self.store.allow_unsandboxed, True)
        for call in run_ext.call_args_list:
            self.assertEqual(call.kwargs.get("use_sandbox"), False)

    def test_unavailable_declined_deletes_file_and_returns_fix(self):
        fetched = self._fake_fetch(b"untrusted\n")
        file_path = fetched[1]
        self.assertTrue(file_path.exists())

        with patch.object(sandbox, "status", return_value=self.unavailable), \
                patch.object(ui, "can_prompt", return_value=True), \
                patch.object(ui, "confirm", return_value=False) as confirm, \
                patch.object(downloads, "fetch_to_sandbox", return_value=fetched):
            with self.assertRaises(WebError) as ctx:
                downloads.download_and_extract("https://example.org/1.txt", self.store)

        self.assertFalse(file_path.exists())
        self.assertIn("sandbox", str(ctx.exception).lower())
        self.assertIn("sudo apt install bubblewrap", str(ctx.exception))
        self.assertEqual(self.store.allow_unsandboxed, False)
        confirm.assert_called_once()

        # Second attempt in the same session does not re-prompt.
        fetched2 = self._fake_fetch(b"untrusted2\n")
        with patch.object(sandbox, "status", return_value=self.unavailable), \
                patch.object(ui, "can_prompt", return_value=True), \
                patch.object(ui, "confirm") as confirm2, \
                patch.object(downloads, "fetch_to_sandbox", return_value=fetched2):
            with self.assertRaises(WebError):
                downloads.download_and_extract("https://example.org/2.txt", self.store)
        confirm2.assert_not_called()
        self.assertFalse(fetched2[1].exists())

    def test_unavailable_non_promptable_refuses_and_deletes_file(self):
        fetched = self._fake_fetch(b"untrusted\n")
        file_path = fetched[1]
        with patch.object(sandbox, "status", return_value=self.unavailable), \
                patch.object(ui, "can_prompt", return_value=False), \
                patch.object(ui, "confirm") as confirm, \
                patch.object(downloads, "fetch_to_sandbox", return_value=fetched):
            with self.assertRaises(WebError) as ctx:
                downloads.download_and_extract("https://example.org/1.txt", self.store)
        confirm.assert_not_called()
        self.assertFalse(file_path.exists())
        self.assertIn("sudo apt install bubblewrap", str(ctx.exception))

    def test_available_never_prompts_for_fallback(self):
        fetched = self._fake_fetch(b"trusted\n")
        with patch.object(sandbox, "status", return_value=self.available), \
                patch.object(ui, "confirm") as confirm, \
                patch.object(downloads, "fetch_to_sandbox", return_value=fetched), \
                patch.object(extract, "run_extract", return_value={"title": None, "text": "ok", "truncated": False}) as run_ext:
            downloads.download_and_extract("https://example.org/1.txt", self.store)
        confirm.assert_not_called()
        self.assertEqual(run_ext.call_args.kwargs.get("use_sandbox"), True)

    def test_downloads_command_shows_sandbox_status(self):
        buf = io.StringIO()
        with patch.object(sandbox, "status", return_value=self.available), patch("sys.stdout", buf):
            commands.run_command("/downloads")
        self.assertIn("Sandbox: bubblewrap (no network, only the downloaded file is visible)", buf.getvalue())

        buf2 = io.StringIO()
        with patch.object(sandbox, "status", return_value=self.unavailable), patch("sys.stdout", buf2):
            commands.run_command("/downloads")
        self.assertIn("Sandbox: unavailable (bwrap not installed)", buf2.getvalue())

    def test_captions_fallback_uses_child_without_proxy_vars(self):
        def fake_subproc(cmd, **kwargs):
            out_dir = Path(kwargs["cwd"])
            sub_path = out_dir / "d1.en.vtt"
            sub_path.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHola\n", encoding="utf-8")
            payload = json.dumps({"ok": True, "title": "Demo", "path": str(sub_path), "chosen": "en"})
            return NS(returncode=0, stdout=payload, stderr="")

        with patch.object(sandbox, "status", return_value=self.unavailable), \
                patch.object(ui, "can_prompt", return_value=True), \
                patch.object(ui, "confirm", return_value=True), \
                patch.object(captions.subprocess, "run", side_effect=fake_subproc) as cap_run, \
                patch.object(extract, "run_extract", return_value={"title": None, "text": "Hola", "truncated": False}) as run_ext:
            rec = captions.fetch_captions("https://www.youtube.com/watch?v=abc", self.store, language="en")

        self.assertEqual(rec.kind, "captions")
        self.assertEqual(rec.title, "Demo")
        self.assertEqual(rec.text, "Hola")
        env = cap_run.call_args.kwargs["env"]
        self.assertNotIn("HTTP_PROXY", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("ALL_PROXY", env)
        self.assertNotIn("HF_HUB_OFFLINE", env)
        self.assertEqual(run_ext.call_args.kwargs.get("use_sandbox"), False)

    def test_captions_sandboxed_runs_with_network_true_and_extracts_offline(self):
        def fake_sb_run(cmd, **kwargs):
            self.assertTrue(kwargs["network"])
            self.assertEqual(list(kwargs["read_paths"]), [])
            self.assertEqual(len(kwargs["write_paths"]), 1)
            out_dir = Path(kwargs["write_paths"][0])
            sub_path = out_dir / "d1.en.vtt"
            sub_path.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n", encoding="utf-8")
            payload = json.dumps({"ok": True, "title": "Clip", "path": str(sub_path), "chosen": "en"})
            return NS(returncode=0, stdout=payload, stderr="")

        with patch.object(sandbox, "status", return_value=self.available), \
                patch.object(sandbox, "run", side_effect=fake_sb_run) as sb_run, \
                patch.object(extract, "run_extract", return_value={"title": None, "text": "Hi", "truncated": False}) as run_ext:
            rec = captions.fetch_captions("https://www.youtube.com/watch?v=abc", self.store, language="en")

        self.assertEqual(rec.text, "Hi")
        sb_run.assert_called_once()
        self.assertEqual(run_ext.call_args.kwargs.get("use_sandbox"), True)


class TranscriptionFixTests(unittest.TestCase):
    def test_transcribing_message_printed_after_model_download_question(self):
        events = []

        def fake_ensure_installed(model_name=None):
            events.append("install_prompt")
            return True, ""

        def fake_ensure_model(model_name, cache_dir, *, already_approved=False):
            events.append("model_prompt")
            return True, ""

        def fake_print(*args, **kwargs):
            events.append("print:" + " ".join(str(a) for a in args))

        def fake_run_extract(*args, **kwargs):
            events.append("run_extract")
            return {"title": None, "text": "hi", "truncated": False}

        with tempfile.TemporaryDirectory() as folder:
            audio = Path(folder) / "clip.ogg"
            audio.write_bytes(b"OggS")
            with patch.object(transcribe, "is_installed", return_value=True), \
                    patch.object(transcribe, "ensure_installed", side_effect=fake_ensure_installed), \
                    patch.object(transcribe, "ensure_model", side_effect=fake_ensure_model), \
                    patch.object(extract, "run_extract", side_effect=fake_run_extract), \
                    patch("builtins.print", side_effect=fake_print):
                transcribe.transcribe_audio(audio, cwd=Path(folder), data_dir=folder, use_sandbox=False)

        self.assertEqual(events.index("install_prompt"), 0)
        self.assertEqual(events.index("model_prompt"), 1)
        print_idx = next(i for i, e in enumerate(events) if "transcribing" in e.lower())
        self.assertGreater(print_idx, events.index("model_prompt"))
        self.assertLess(print_idx, events.index("run_extract"))

    def test_ensure_model_silences_hf_warnings_and_preserves_errors(self):
        seen_state = {}
        verbosity_calls = []

        fake_hf_logging = ModuleType("huggingface_hub.utils.logging")
        fake_hf_logging.get_verbosity = lambda: 20
        fake_hf_logging.set_verbosity_error = lambda: verbosity_calls.append("error")
        fake_hf_logging.set_verbosity = lambda level: verbosity_calls.append(("restore", level))

        fake_hf_utils = ModuleType("huggingface_hub.utils")
        fake_hf_utils.logging = fake_hf_logging
        fake_hf = ModuleType("huggingface_hub")
        fake_hf.utils = fake_hf_utils

        def fake_whisper_model(*args, **kwargs):
            seen_state["HF_HUB_DISABLE_PROGRESS_BARS"] = os.environ.get("HF_HUB_DISABLE_PROGRESS_BARS")
            seen_state["HF_HUB_VERBOSITY"] = os.environ.get("HF_HUB_VERBOSITY")
            seen_state["verbosity_calls"] = list(verbosity_calls)
            return object()

        fake_fw = ModuleType("faster_whisper")
        fake_fw.WhisperModel = fake_whisper_model

        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "models"
            with patch.dict(sys.modules, {
                "faster_whisper": fake_fw,
                "huggingface_hub": fake_hf,
                "huggingface_hub.utils": fake_hf_utils,
                "huggingface_hub.utils.logging": fake_hf_logging,
            }), patch.object(ui, "can_prompt", return_value=True), \
                    patch.object(ui, "confirm", return_value=True):
                old_pb = os.environ.get("HF_HUB_DISABLE_PROGRESS_BARS")
                old_vb = os.environ.get("HF_HUB_VERBOSITY")
                ok, msg = transcribe.ensure_model("base", cache)
                self.assertTrue(ok, msg)
                self.assertEqual(os.environ.get("HF_HUB_DISABLE_PROGRESS_BARS"), old_pb)
                self.assertEqual(os.environ.get("HF_HUB_VERBOSITY"), old_vb)

        self.assertEqual(seen_state["HF_HUB_DISABLE_PROGRESS_BARS"], "1")
        self.assertEqual(seen_state["HF_HUB_VERBOSITY"], "error")
        self.assertEqual(seen_state["verbosity_calls"], ["error"])
        self.assertIn(("restore", 20), verbosity_calls)

        # Real errors are still surfaced.
        fake_fw.WhisperModel = MagicMock(side_effect=RuntimeError("network exploded"))
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "models"
            with patch.dict(sys.modules, {"faster_whisper": fake_fw}), \
                    patch.object(ui, "can_prompt", return_value=True), \
                    patch.object(ui, "confirm", return_value=True):
                ok, msg = transcribe.ensure_model("base", cache)
        self.assertFalse(ok)
        self.assertIn("network exploded", msg)


@unittest.skipUnless(_sandbox_available(), "OS sandbox unavailable on this host")
class PlatformSetupTests(unittest.TestCase):
    """Regressions found when the sandboxes first ran on macOS and Windows CI."""

    WINDOWS_SOURCE = {
        "SystemRoot": r"C:\Windows",
        "WINDIR": r"C:\Windows",
        "SystemDrive": "C:",
        "USERPROFILE": r"C:\Users\runner",
        "LOCALAPPDATA": r"C:\Users\runner\AppData\Local",
        "APPDATA": r"C:\Users\runner\AppData\Roaming",
        "ProgramData": r"C:\ProgramData",
        "ALLUSERSPROFILE": r"C:\ProgramData",
        "TEMP": r"C:\Temp",
        "TMP": r"C:\Temp",
        "SECRET_TOKEN": "do-not-leak",
    }

    def test_appcontainer_env_has_profile_variables(self):
        # CreateProcessW returned error 203 when USERPROFILE/LOCALAPPDATA were missing.
        cases = [
            {},
            {"PATH": r"C:\Python"},
            {"PATH": r"C:\Python", "HOME": "/tmp", "PYTHONUTF8": "1"},
            {"USERPROFILE": r"D:\Custom", "TEMP": r"D:\T"},
        ]
        for env in cases:
            with self.subTest(env=env):
                out = sandbox.windows_child_env(env, source=self.WINDOWS_SOURCE)
                upper = {k.upper() for k in out}
                for key in sandbox._WINDOWS_REQUIRED_ENV:
                    self.assertIn(key, upper)
                self.assertNotIn("HOME", upper)
                self.assertNotIn("SECRET_TOKEN", upper)
                # The child's home is the container's folder, never the user's home.
                self.assertEqual(
                    out["USERPROFILE"],
                    os.path.join(self.WINDOWS_SOURCE["LOCALAPPDATA"], "Packages", sandbox.APPCONTAINER_NAME, "AC"),
                )
                for key, value in env.items():
                    if key.upper() not in ("HOME", "USERPROFILE"):
                        self.assertEqual(out[key], value)
                block = sandbox._windows_env_block(out)
                self.assertTrue(block.endswith("\x00\x00"))
                self.assertEqual(block.count("\x00"), len(out) + 1)

    def test_windows_runs_base_interpreter_not_venv_stub(self):
        # The venv stub printed "Unable to create process" inside the AppContainer.
        venv = r"C:\proj\.venv\Scripts\python.exe"
        base = r"C:\Python311\python.exe"
        cases = [
            ([venv, "-I", "-c", "import pypdf"], venv, base, True),
            ([venv], venv, base, True),
            ([base, "-I"], base, base, False),  # not in a venv
            ([r"C:\tools\other.exe", "-x"], venv, base, False),
            ([venv, "-I"], venv, "", False),  # no base known
            ([], venv, base, False),
        ]
        for argv, exe, base_exe, rewritten in cases:
            with self.subTest(argv=argv, base=base_exe):
                env = {"PATH": "x"}
                out_argv, out_env = sandbox.windows_direct_argv(
                    argv, env, executable=exe, base_executable=base_exe
                )
                self.assertEqual(out_argv[1:], argv[1:])
                self.assertEqual(env, {"PATH": "x"})
                if rewritten:
                    self.assertEqual(out_argv[0], base_exe)
                    self.assertEqual(out_env["__PYVENV_LAUNCHER__"], exe)
                else:
                    self.assertEqual(out_argv, list(argv))
                    self.assertNotIn("__PYVENV_LAUNCHER__", out_env)

    def test_seatbelt_allows_framework_python_app(self):
        # python.org's bin/python3.x re-executes Python.app; posix_spawn was denied.
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp, "Resources", "Python.app", "Contents", "MacOS", "Python")
            app.parent.mkdir(parents=True)
            app.write_bytes(b"")
            for exists in (True, False):
                with self.subTest(exists=exists):
                    if not exists:
                        app.unlink()
                    with patch.object(sandbox.sys, "base_prefix", tmp):
                        profile = sandbox.build_seatbelt_profile(
                            [sys.executable], network=False, extra_ro_paths=()
                        )
                    execs = next(l for l in profile.splitlines() if l.startswith("(allow process-exec"))
                    rule = f"(literal {sandbox.quote_sbpl(os.path.realpath(app))})"
                    self.assertEqual(rule in execs, exists)

    def test_child_imports_package_without_repo_root_on_path(self):
        # Windows' AppContainer cannot list the repo root, so the child must not
        # depend on finding wikt2anki through it.
        from wikt2anki.web import extract
        code = extract.PACKAGE_IMPORT + (
            "import os, wikt2anki.web.extract as e; "
            "print(e.__file__); "
            "print(any(os.path.normcase(os.path.abspath(p or '.')) == os.path.normcase(root) for p in sys.path))"
        )
        root = str(ROOT.resolve())
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", code, root],
                cwd=tmp, capture_output=True, text=True, timeout=30,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        file_line, on_path = proc.stdout.split()
        self.assertEqual(Path(file_line).resolve(), (ROOT / "wikt2anki" / "web" / "extract.py").resolve())
        self.assertEqual(on_path, "False")

    def test_seatbelt_profile_allows_dyld_shared_cache(self):
        # Python aborted with SIGABRT under Seatbelt on macOS 13+ runners.
        profile = sandbox.build_seatbelt_profile(
            [sys.executable], read_paths=(), write_paths=(), network=False, extra_ro_paths=()
        )
        reads = next(l for l in profile.splitlines() if l.startswith("(allow file-read*"))
        for path in ("/System/Volumes/Preboot/Cryptexes", "/private/preboot/Cryptexes", "/private/var/db/dyld"):
            with self.subTest(path=path):
                self.assertIn(f'(subpath "{path}")', reads)
        self.assertNotIn("/Users", reads)


class RealSandboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.ro_dir = self.base / "ro"
        self.rw_dir = self.base / "rw"
        self.secret_dir = self.base / "secret"
        for d in (self.ro_dir, self.rw_dir, self.secret_dir):
            d.mkdir()
        self.secret_file = self.secret_dir / "token.txt"
        self.secret_file.write_text("TOP_SECRET_VALUE", encoding="utf-8")
        self.env = {"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"}

    def test_can_read_and_extract_inside_read_paths(self):
        doc = self.ro_dir / "d1.txt"
        doc.write_text("Hello from inside the OS sandbox!", encoding="utf-8")
        res = extract.run_extract("text", doc, cwd=self.ro_dir, use_sandbox=True)
        self.assertEqual(res["text"], "Hello from inside the OS sandbox!")

    def test_cannot_read_secret_outside_read_paths_or_home(self):
        real_home = Path.home().resolve()
        repo_env = ROOT / ".env"
        ssh_dir = real_home / ".ssh"
        code = (
            "import os, pathlib, sys\n"
            "secret_file, secret_dir, real_home, repo_env, ssh_dir = sys.argv[1:6]\n"
            "for p in (secret_file, repo_env):\n"
            "    try:\n"
            "        with open(p, 'rb') as f:\n"
            "            f.read(1)\n"
            "        print('LEAK_FILE', p)\n"
            "        sys.exit(2)\n"
            "    except OSError:\n"
            "        pass\n"
            "for d in (secret_dir, ssh_dir):\n"
            "    try:\n"
            "        entries = os.listdir(d)\n"
            "        print('LEAK_DIR', d, entries)\n"
            "        sys.exit(2)\n"
            "    except OSError:\n"
            "        pass\n"
            "# Path.home() is redirected to /tmp inside the sandbox.\n"
            "sandbox_home = pathlib.Path.home().resolve()\n"
            "if str(sandbox_home) == real_home:\n"
            "    print('LEAK_HOME_ENV', sandbox_home)\n"
            "    sys.exit(2)\n"
            "# Real home directory may exist only as an empty synthetic parent leading to the package.\n"
            "# Seatbelt refuses to list it at all, which also counts as blocked.\n"
            "try:\n"
            "    entries = os.listdir(real_home) if os.path.isdir(real_home) else []\n"
            "except OSError:\n"
            "    entries = []\n"
            "if entries:\n"
            "    for e in entries:\n"
            "        if e.startswith('.'):\n"
            "            print('LEAK_HOME_DOTFILE', e)\n"
            "            sys.exit(2)\n"
            "print('BLOCKED')\n"
        )
        proc = sandbox.run(
            [
                sys.executable, "-I", "-c", code,
                str(self.secret_file), str(self.secret_dir),
                str(real_home), str(repo_env), str(ssh_dir),
            ],
            cwd=self.ro_dir,
            env=self.env,
            timeout=10,
            read_paths=[self.ro_dir],
            write_paths=(),
            network=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED", proc.stdout)

    def test_network_false_blocks_tcp_connect(self):
        code = (
            "import socket, sys\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "s.settimeout(2)\n"
            "try:\n"
            "    s.connect(('1.1.1.1', 443))\n"
            "    print('CONNECTED')\n"
            "    sys.exit(2)\n"
            "except OSError as e:\n"
            "    print('BLOCKED', type(e).__name__, e.errno)\n"
        )
        proc = sandbox.run(
            [sys.executable, "-I", "-c", code],
            cwd=self.ro_dir,
            env=self.env,
            timeout=10,
            read_paths=[self.ro_dir],
            write_paths=(),
            network=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED", proc.stdout)

    def test_cannot_write_to_read_path(self):
        target = self.ro_dir / "escape.txt"
        code = (
            "import sys\n"
            "try:\n"
            "    open(sys.argv[1], 'w').write('nope')\n"
            "    print('WROTE')\n"
            "    sys.exit(2)\n"
            "except OSError:\n"
            "    print('BLOCKED')\n"
        )
        proc = sandbox.run(
            [sys.executable, "-I", "-c", code, str(target)],
            cwd=self.ro_dir,
            env=self.env,
            timeout=10,
            read_paths=[self.ro_dir],
            write_paths=(),
            network=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("BLOCKED", proc.stdout)
        self.assertFalse(target.exists())

    def test_network_true_with_write_path_can_write(self):
        target = self.rw_dir / "ok.txt"
        code = "import sys; open(sys.argv[1], 'w').write('written'); print('OK')"
        proc = sandbox.run(
            [sys.executable, "-I", "-c", code, str(target)],
            cwd=self.rw_dir,
            env=self.env,
            timeout=10,
            read_paths=(),
            write_paths=[self.rw_dir],
            network=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "written")


if __name__ == "__main__":
    unittest.main()
