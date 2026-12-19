"""Operating-system sandboxing for untrusted download parsing and caption fetching.

Provides one API across Linux, macOS, and Windows:

    status() -> Status(available, kind, reason, how_to_fix)
    run(argv, *, cwd, env, timeout, read_paths=(), write_paths=(), network=False)

Isolation mechanisms:
    - Linux: bubblewrap (``bwrap``) with user/PID/IPC/UTS/cgroup (and net when
      ``network=False``) namespaces, ``--cap-drop ALL``, ``--clearenv``, and minimal
      explicit bind mounts (no ``--ro-bind / /``, no repo root, no home folder).
      No seccomp filter is installed.
    - macOS: Seatbelt (``/usr/bin/sandbox-exec``) with ``(deny default)`` SBPL rules.
    - Windows: AppContainer profile (``wikt2anki.sandbox``) via ``ctypes`` (no extra
      packages), capability-gated networking (empty or ``internetClient``), additive
      ``icacls`` grants, and a Job Object enforcing kill-on-close, active-process,
      and optional memory limits.

When no OS sandbox is available, ``resolve_mode(store)`` asks the user once per
session before falling back to the weaker containment in ``extract.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .. import paths, ui
from .common import WebError

PACKAGE_DIR = Path(__file__).resolve().parents[1]  # repo_root/wikt2anki ONLY (never repo_root)

APPCONTAINER_NAME = "wikt2anki.sandbox"
INTERNET_CLIENT_CAPABILITY = "S-1-15-3-1"
_ACL_STAMP_NAME = ".sandbox-acl-stamp.json"

_BWRAP_INSTALL_FIX = (
    "Install bubblewrap: sudo apt install bubblewrap (Debian/Ubuntu/Mint), "
    "sudo dnf install bubblewrap (Fedora), sudo pacman -S bubblewrap (Arch)"
)
_BWRAP_APPARMOR_FIX = (
    "Ubuntu 24.04+/Mint 22 restrict unprivileged user namespaces with AppArmor. "
    "Enable or install the distro's bwrap AppArmor profile, or as a last resort run: "
    "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0"
)

_LINUX_SYS_RO_PATHS = (
    "/usr",
    "/lib",
    "/lib64",
    "/lib32",
    "/bin",
    "/sbin",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/alternatives",
    "/etc/localtime",
)
_LINUX_NET_RO_PATHS = (
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/pki",
)

_MACOS_SYS_RO_SUBPATHS = (
    "/usr/lib",
    "/usr/share",
    "/System",
    "/Library/Apple",
    "/private/var/db/dyld",
    "/private/var/db/timezone",
    # macOS 13+ keeps the dyld shared cache in the OS cryptex; without it the
    # loader aborts (SIGABRT) before Python can print anything.
    "/System/Volumes/Preboot/Cryptexes",
    "/private/preboot/Cryptexes",
    "/System/Cryptexes",
)
_MACOS_SYS_RO_LITERALS = (
    "/",  # the root directory listing only; realpath() and dyld walk it
    "/dev/null",
    "/dev/urandom",
    "/dev/random",
)
_MACOS_NET_MACH_SERVICES = (
    "com.apple.dnssd.service",
    "com.apple.trustd",
    "com.apple.SecurityServer",
    "com.apple.system.opendirectoryd.libinfo",
)
_MACOS_NET_RO_SUBPATHS = ("/private/etc/ssl",)
_MACOS_NET_RO_LITERALS = (
    "/private/etc/hosts",
    "/private/etc/resolv.conf",
    "/private/var/run/resolv.conf",
)

_SELFTEST_CODE = "import pypdf"
_SELFTEST_TIMEOUT = 20


@dataclass(frozen=True)
class Status:
    available: bool
    kind: str | None  # "bubblewrap" | "seatbelt" | "appcontainer" | None
    reason: str
    how_to_fix: str = ""


_STATUS_LOCK = threading.Lock()
_CACHED_STATUS: Status | None = None
_CACHED_BWRAP_PATH: str | None = None
_WINDOWS_SID_LOCK = threading.Lock()
_CACHED_WINDOWS_SID: str | None = None


def _dedupe_realpaths(items: Sequence[str | Path]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not item:
            continue
        rp = os.path.realpath(str(item))
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def _is_within(child: str, parent: str) -> bool:
    if child == parent:
        return True
    prefix = parent if parent.endswith(os.sep) else parent + os.sep
    return child.startswith(prefix)


def runtime_read_paths() -> list[str]:
    """Minimal Python runtime + wikt2anki package directory (NEVER the repo root)."""
    return _dedupe_realpaths([
        sys.base_prefix,
        sys.prefix,
        os.path.dirname(os.path.realpath(sys.executable)),
        PACKAGE_DIR,
    ])


# ---------------------------------------------------------------------------
# Linux: bubblewrap (bwrap)
# ---------------------------------------------------------------------------

def _is_apparmor_userns_error(text: str) -> bool:
    low = (text or "").lower()
    if "apparmor" in low or "unprivileged" in low:
        return True
    if "setting up uid map" in low and ("permission denied" in low or "operation not permitted" in low):
        return True
    if "creating new namespace" in low and ("operation not permitted" in low or "permission denied" in low):
        return True
    return False


def build_bwrap_argv(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: dict[str, str],
    read_paths: Sequence[str | Path] = (),
    write_paths: Sequence[str | Path] = (),
    network: bool = False,
    bwrap_path: str = "bwrap",
    extra_ro_paths: Sequence[str | Path] | None = None,
) -> list[str]:
    """Build the bubblewrap command line with minimal mounts and no root/home exposure."""
    args = [bwrap_path, "--unshare-all"]
    if network:
        args.append("--share-net")
    args.extend([
        "--die-with-parent",
        "--new-session",
        "--cap-drop", "ALL",
        "--clearenv",
    ])
    for key, val in env.items():
        if key == "HOME":
            continue
        args.extend(["--setenv", str(key), str(val)])
    args.extend(["--setenv", "HOME", "/tmp"])

    args.extend([
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
    ])

    sys_paths = list(_LINUX_SYS_RO_PATHS)
    if network:
        sys_paths.extend(_LINUX_NET_RO_PATHS)
    bound_ro: list[str] = []
    for p in sys_paths:
        args.extend(["--ro-bind-try", p, p])
        bound_ro.append(p)

    runtime_paths = list(extra_ro_paths) if extra_ro_paths is not None else runtime_read_paths()
    for rp in _dedupe_realpaths([*runtime_paths, *read_paths]):
        if any(_is_within(rp, existing) for existing in bound_ro):
            continue
        args.extend(["--ro-bind", rp, rp])
        bound_ro.append(rp)

    bound_rw: list[str] = []
    for wp in _dedupe_realpaths(write_paths):
        args.extend(["--bind", wp, wp])
        bound_rw.append(wp)

    real_cwd = os.path.realpath(str(cwd)) if cwd else "/tmp"
    if _is_within(real_cwd, "/tmp") or any(_is_within(real_cwd, p) for p in (*bound_ro, *bound_rw)):
        args.extend(["--chdir", real_cwd])
    else:
        args.extend(["--chdir", "/tmp"])

    args.append("--")
    args.extend(str(a) for a in argv)
    return args


def _probe_linux() -> Status:
    global _CACHED_BWRAP_PATH
    bwrap_path = shutil.which("bwrap")
    if not bwrap_path:
        return Status(False, None, "bubblewrap (bwrap) is not installed", _BWRAP_INSTALL_FIX)
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"}
    cmd = build_bwrap_argv(
        [sys.executable, "-I", "-c", _SELFTEST_CODE],
        cwd="/tmp",
        env=env,
        read_paths=(),
        write_paths=(),
        network=False,
        bwrap_path=bwrap_path,
    )
    try:
        proc = subprocess.run(
            cmd,
            cwd="/tmp",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SELFTEST_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Status(False, None, f"bubblewrap self-test failed: {exc}", _BWRAP_INSTALL_FIX)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        fix = _BWRAP_APPARMOR_FIX if _is_apparmor_userns_error(detail) else _BWRAP_INSTALL_FIX
        return Status(False, None, f"bubblewrap self-test failed: {detail[:240]}", fix)
    _CACHED_BWRAP_PATH = bwrap_path
    return Status(True, "bubblewrap", "", "")


# ---------------------------------------------------------------------------
# macOS: Seatbelt (sandbox-exec)
# ---------------------------------------------------------------------------

def quote_sbpl(path: str | Path) -> str:
    """Safely quote a filesystem path for a Seatbelt SBPL string literal."""
    escaped = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _sbpl_path_rule(path: str) -> str:
    if os.path.isfile(path):
        return f"(literal {quote_sbpl(path)})"
    return f"(subpath {quote_sbpl(path)})"


def build_seatbelt_profile(
    argv: Sequence[str],
    *,
    read_paths: Sequence[str | Path] = (),
    write_paths: Sequence[str | Path] = (),
    network: bool = False,
    extra_ro_paths: Sequence[str | Path] | None = None,
) -> str:
    """Build a default-deny Seatbelt SBPL policy for ``argv``."""
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow signal (target self))",
        "(allow process-info* (target self))",
        "(allow sysctl-read)",
        "(allow file-read-metadata)",
    ]

    exec_candidates: list[str] = [sys.executable, os.path.realpath(sys.executable)]
    if argv:
        first = str(argv[0])
        exec_candidates.extend([first, os.path.realpath(first)])
    # python.org framework builds: bin/python3.x is a stub that re-executes
    # Resources/Python.app/Contents/MacOS/Python.
    framework_python = os.path.join(sys.base_prefix, "Resources", "Python.app", "Contents", "MacOS", "Python")
    if os.path.isfile(framework_python):
        exec_candidates.append(framework_python)
    exec_rules = " ".join(f"(literal {quote_sbpl(p)})" for p in _dedupe_realpaths(exec_candidates))
    lines.append(f"(allow process-exec {exec_rules})")

    ro_items: list[str] = [f"(subpath {quote_sbpl(p)})" for p in _MACOS_SYS_RO_SUBPATHS]
    ro_items.extend(f"(literal {quote_sbpl(p)})" for p in _MACOS_SYS_RO_LITERALS)
    extra_ro = list(extra_ro_paths) if extra_ro_paths is not None else runtime_read_paths()
    for rp in _dedupe_realpaths([*extra_ro, *read_paths]):
        ro_items.append(_sbpl_path_rule(rp))
    lines.append("(allow file-read* " + " ".join(ro_items) + ")")

    rw_items = ['(literal "/dev/null")']
    for wp in _dedupe_realpaths(write_paths):
        rw_items.append(_sbpl_path_rule(wp))
    lines.append("(allow file-write* " + " ".join(rw_items) + ")")

    if not network:
        lines.append("(deny network*)")
    else:
        lines.append("(allow network-outbound)")
        mach = " ".join(f'(global-name "{svc}")' for svc in _MACOS_NET_MACH_SERVICES)
        lines.append(f"(allow mach-lookup {mach})")
        net_ro = [f"(subpath {quote_sbpl(p)})" for p in _MACOS_NET_RO_SUBPATHS]
        net_ro.extend(f"(literal {quote_sbpl(p)})" for p in _MACOS_NET_RO_LITERALS)
        lines.append("(allow file-read* " + " ".join(net_ro) + ")")

    return "\n".join(lines)


def build_seatbelt_argv(argv: Sequence[str], profile: str) -> list[str]:
    return ["/usr/bin/sandbox-exec", "-p", profile, "--", *(str(a) for a in argv)]


def _probe_macos() -> Status:
    if not os.path.isfile("/usr/bin/sandbox-exec"):
        return Status(False, None, "/usr/bin/sandbox-exec is missing", "")
    cmd_inner = [sys.executable, "-I", "-c", _SELFTEST_CODE]
    profile = build_seatbelt_profile(cmd_inner, read_paths=(), write_paths=(), network=False)
    cmd = build_seatbelt_argv(cmd_inner, profile)
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1", "HOME": "/tmp"}
    try:
        proc = subprocess.run(
            cmd,
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SELFTEST_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Status(False, None, f"Seatbelt self-test failed: {exc}", "")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return Status(False, None, f"Seatbelt self-test failed: {detail[:240]}", "")
    return Status(True, "seatbelt", "", "")


# ---------------------------------------------------------------------------
# Windows: AppContainer (ctypes + icacls + Job Object)
# ---------------------------------------------------------------------------

def windows_capabilities(network: bool) -> list[str]:
    """Return the AppContainer capability SID list (empty offline, internetClient online)."""
    return [INTERNET_CLIENT_CAPABILITY] if network else []


# CreateProcessW fails with ERROR_ENVVAR_NOT_FOUND (203) for an AppContainer child
# whose environment lacks these: Windows reads them to set up the container's own
# profile folder. They are paths only; the container's ACLs still block access.
_WINDOWS_REQUIRED_ENV = (
    "SYSTEMROOT",
    "WINDIR",
    "SYSTEMDRIVE",
    "USERPROFILE",
    "LOCALAPPDATA",
    "APPDATA",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "TEMP",
    "TMP",
)


def windows_child_env(
    env: dict[str, str],
    source: dict[str, str] | None = None,
    *,
    container_home: str | None = None,
) -> dict[str, str]:
    """Return ``env`` without HOME, plus the variables AppContainer creation needs.

    USERPROFILE is set to the container's own folder, so the child's home is not
    the user's home, the same way HOME is /tmp in the macOS and Linux sandboxes.
    """
    source = os.environ if source is None else source
    upper = {k.upper(): v for k, v in source.items()}
    if container_home is None and upper.get("LOCALAPPDATA"):
        container_home = os.path.join(upper["LOCALAPPDATA"], "Packages", APPCONTAINER_NAME, "AC")
    out = {k: v for k, v in env.items() if k.upper() not in ("HOME", "USERPROFILE")}
    if container_home:
        out["USERPROFILE"] = container_home
    present = {k.upper() for k in out}
    for key in _WINDOWS_REQUIRED_ENV:
        if key not in present and key in upper:
            out[key] = upper[key]
    return out


def windows_direct_argv(
    argv: Sequence[str],
    env: dict[str, str],
    *,
    executable: str | None = None,
    base_executable: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Start the real interpreter instead of the venv's python.exe stub.

    The stub re-launches the base python.exe as a second process, which fails
    inside the AppContainer and its one-process Job limit. The base interpreter
    still uses the venv when ``__PYVENV_LAUNCHER__`` names the venv's python.exe,
    which is what the stub itself does.
    """
    executable = sys.executable if executable is None else executable
    base = getattr(sys, "_base_executable", "") if base_executable is None else base_executable
    out_argv = [str(a) for a in argv]
    out_env = dict(env)
    if (
        out_argv
        and base
        and os.path.normcase(os.path.abspath(out_argv[0])) == os.path.normcase(os.path.abspath(executable))
        and os.path.normcase(os.path.abspath(base)) != os.path.normcase(os.path.abspath(executable))
    ):
        out_argv[0] = base
        out_env["__PYVENV_LAUNCHER__"] = executable
    return out_argv, out_env


def _windows_env_block(env: dict[str, str]) -> str:
    """Encode an environment dict as a sorted UTF-16-ready Windows environment block."""
    items = sorted(((str(k), str(v)) for k, v in env.items()), key=lambda kv: kv[0].upper())
    return "".join(f"{k}={v}\x00" for k, v in items) + "\x00"


def _acl_stamp_path() -> Path:
    return Path(paths.DATA_DIR) / _ACL_STAMP_NAME


def _read_acl_stamp(sid_str: str) -> set[str]:
    stamp_file = _acl_stamp_path()
    try:
        data = json.loads(stamp_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict) or data.get("sid") != sid_str:
        return set()
    folders = data.get("granted")
    if not isinstance(folders, list):
        return set()
    return {str(f) for f in folders}


def _write_acl_stamp(sid_str: str, granted: set[str]) -> None:
    stamp_file = _acl_stamp_path()
    try:
        stamp_file.parent.mkdir(parents=True, exist_ok=True)
        stamp_file.write_text(
            json.dumps({"sid": sid_str, "granted": sorted(granted)}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def _icacls_grant(target: str, sid_str: str, *, write: bool) -> None:
    """Add an allow ACE for ``sid_str`` without removing or replacing existing ACLs."""
    rights = "(M)" if write else "(RX)"
    perm = f"(OI)(CI){rights}" if os.path.isdir(target) else rights
    # /grant (never /grant:r) only ADDS the allow entry.
    proc = subprocess.run(
        ["icacls", target, "/grant", f"*{sid_str}:{perm}", "/Q"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        raise OSError(f"icacls failed for {target}: {detail[:200]}")


def _ensure_windows_appcontainer_sid() -> str:
    global _CACHED_WINDOWS_SID
    with _WINDOWS_SID_LOCK:
        if _CACHED_WINDOWS_SID:
            return _CACHED_WINDOWS_SID

        import ctypes
        from ctypes import wintypes

        userenv = ctypes.WinDLL("userenv", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
        userenv.CreateAppContainerProfile.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        userenv.CreateAppContainerProfile.restype = ctypes.c_long

        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        advapi32.FreeSid.argtypes = [ctypes.c_void_p]
        advapi32.FreeSid.restype = ctypes.c_void_p

        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        sid_ptr = ctypes.c_void_p()
        hr = userenv.CreateAppContainerProfile(
            APPCONTAINER_NAME,
            "wikt2anki sandbox",
            "Isolated download parser sandbox",
            None,
            0,
            ctypes.byref(sid_ptr),
        )
        hresult_already_exists = -2147024713  # 0x800700B7 signed
        if hr == hresult_already_exists:
            hr = userenv.DeriveAppContainerSidFromAppContainerName(APPCONTAINER_NAME, ctypes.byref(sid_ptr))
        if hr != 0 or not sid_ptr.value:
            raise OSError(f"CreateAppContainerProfile/Derive failed: HRESULT 0x{hr & 0xFFFFFFFF:08x}")

        str_ptr = wintypes.LPWSTR()
        try:
            if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr)):
                raise OSError(f"ConvertSidToStringSidW failed: error {ctypes.get_last_error()}")
            sid_str = str(str_ptr.value)
        finally:
            if str_ptr:
                kernel32.LocalFree(str_ptr)
            advapi32.FreeSid(sid_ptr)

        _CACHED_WINDOWS_SID = sid_str
        return sid_str


def _ensure_windows_acls(sid_str: str, read_paths: Sequence[str | Path], write_paths: Sequence[str | Path]) -> None:
    granted_base = _read_acl_stamp(sid_str)
    base_folders = runtime_read_paths()
    changed = False
    for folder in base_folders:
        if folder not in granted_base and os.path.exists(folder):
            _icacls_grant(folder, sid_str, write=False)
            granted_base.add(folder)
            changed = True
    if changed:
        _write_acl_stamp(sid_str, granted_base)

    for rp in _dedupe_realpaths(read_paths):
        if os.path.exists(rp) and rp not in granted_base:
            _icacls_grant(rp, sid_str, write=False)
    for wp in _dedupe_realpaths(write_paths):
        if os.path.exists(wp):
            _icacls_grant(wp, sid_str, write=True)


def _run_windows(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: dict[str, str],
    timeout: int | float,
    read_paths: Sequence[str | Path],
    write_paths: Sequence[str | Path],
    network: bool,
    mem_limit: int | None = None,
) -> subprocess.CompletedProcess[str]:
    import ctypes
    from ctypes import wintypes

    argv, env = windows_direct_argv(argv, env)
    sid_str = _ensure_windows_appcontainer_sid()
    _ensure_windows_acls(sid_str, read_paths, write_paths)

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Constants
    STARTF_USESTDHANDLES = 0x00000100
    HANDLE_FLAG_INHERIT = 0x00000001
    CREATE_SUSPENDED = 0x00000004
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    CREATE_NO_WINDOW = 0x08000000
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
    SE_GROUP_ENABLED = 0x00000004
    JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9
    WAIT_TIMEOUT = 0x00000102
    INFINITE = 0xFFFFFFFF

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Sid", ctypes.c_void_p),
            ("Attributes", wintypes.DWORD),
        ]

    class SECURITY_CAPABILITIES(ctypes.Structure):
        _fields_ = [
            ("AppContainerSid", ctypes.c_void_p),
            ("Capabilities", ctypes.POINTER(SID_AND_ATTRIBUTES)),
            ("CapabilityCount", wintypes.DWORD),
            ("Reserved", wintypes.DWORD),
        ]

    class STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", STARTUPINFOW),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL
    kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel32.SetHandleInformation.restype = wintypes.BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW),
        ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    app_sid_ptr = ctypes.c_void_p()
    cap_sid_ptrs: list[ctypes.c_void_p] = []
    stdout_r = wintypes.HANDLE()
    stdout_w = wintypes.HANDLE()
    stderr_r = wintypes.HANDLE()
    stderr_w = wintypes.HANDLE()
    attr_buf = None
    attr_initialized = False
    job = wintypes.HANDLE()
    pi = PROCESS_INFORMATION()

    try:
        if not advapi32.ConvertStringSidToSidW(sid_str, ctypes.byref(app_sid_ptr)):
            raise OSError(f"ConvertStringSidToSidW failed: error {ctypes.get_last_error()}")

        cap_strs = windows_capabilities(network)
        cap_array = None
        if cap_strs:
            cap_array = (SID_AND_ATTRIBUTES * len(cap_strs))()
            for idx, cap_sid_str in enumerate(cap_strs):
                cap_ptr = ctypes.c_void_p()
                if not advapi32.ConvertStringSidToSidW(cap_sid_str, ctypes.byref(cap_ptr)):
                    raise OSError(f"ConvertStringSidToSidW failed for capability: error {ctypes.get_last_error()}")
                cap_sid_ptrs.append(cap_ptr)
                cap_array[idx].Sid = cap_ptr
                cap_array[idx].Attributes = SE_GROUP_ENABLED

        sec_caps = SECURITY_CAPABILITIES()
        sec_caps.AppContainerSid = app_sid_ptr
        sec_caps.Capabilities = cap_array if cap_array is not None else None
        sec_caps.CapabilityCount = len(cap_strs)
        sec_caps.Reserved = 0

        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), None, True)
        if not kernel32.CreatePipe(ctypes.byref(stdout_r), ctypes.byref(stdout_w), ctypes.byref(sa), 0):
            raise OSError(f"CreatePipe(stdout) failed: error {ctypes.get_last_error()}")
        if not kernel32.CreatePipe(ctypes.byref(stderr_r), ctypes.byref(stderr_w), ctypes.byref(sa), 0):
            raise OSError(f"CreatePipe(stderr) failed: error {ctypes.get_last_error()}")
        kernel32.SetHandleInformation(stdout_r, HANDLE_FLAG_INHERIT, 0)
        kernel32.SetHandleInformation(stderr_r, HANDLE_FLAG_INHERIT, 0)

        size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        attr_buf = ctypes.create_string_buffer(size.value)
        attr_ptr = ctypes.cast(attr_buf, ctypes.c_void_p)
        if not kernel32.InitializeProcThreadAttributeList(attr_ptr, 2, 0, ctypes.byref(size)):
            raise OSError(f"InitializeProcThreadAttributeList failed: error {ctypes.get_last_error()}")
        attr_initialized = True

        if not kernel32.UpdateProcThreadAttribute(
            attr_ptr,
            0,
            PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.byref(sec_caps),
            ctypes.sizeof(sec_caps),
            None,
            None,
        ):
            raise OSError(f"UpdateProcThreadAttribute(SECURITY_CAPABILITIES) failed: error {ctypes.get_last_error()}")

        handle_list = (wintypes.HANDLE * 2)(stdout_w, stderr_w)
        if not kernel32.UpdateProcThreadAttribute(
            attr_ptr,
            0,
            PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
            ctypes.byref(handle_list),
            ctypes.sizeof(handle_list),
            None,
            None,
        ):
            raise OSError(f"UpdateProcThreadAttribute(HANDLE_LIST) failed: error {ctypes.get_last_error()}")

        si = STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput = None
        si.StartupInfo.hStdOutput = stdout_w
        si.StartupInfo.hStdError = stderr_w
        si.lpAttributeList = attr_ptr

        env_block = ctypes.create_unicode_buffer(_windows_env_block(windows_child_env(env)))
        cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline([str(a) for a in argv]))
        cwd_str = str(cwd) if cwd else None

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise OSError(f"CreateJobObjectW failed: error {ctypes.get_last_error()}")
        limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limit_flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        limits.BasicLimitInformation.ActiveProcessLimit = 4 if network else 1
        if mem_limit and mem_limit > 0:
            limit_flags |= JOB_OBJECT_LIMIT_PROCESS_MEMORY
            limits.ProcessMemoryLimit = int(mem_limit)
        limits.BasicLimitInformation.LimitFlags = limit_flags
        if not kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            raise OSError(f"SetInformationJobObject failed: error {ctypes.get_last_error()}")

        creation_flags = (
            EXTENDED_STARTUPINFO_PRESENT
            | CREATE_UNICODE_ENVIRONMENT
            | CREATE_SUSPENDED
            | CREATE_NO_WINDOW
        )
        ok = kernel32.CreateProcessW(
            None,
            cmdline,
            None,
            None,
            True,
            creation_flags,
            env_block,
            cwd_str,
            ctypes.byref(si.StartupInfo),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(f"CreateProcessW failed: error {ctypes.get_last_error()}")

        if not kernel32.AssignProcessToJobObject(job, pi.hProcess):
            kernel32.TerminateProcess(pi.hProcess, 1)
            raise OSError(f"AssignProcessToJobObject failed: error {ctypes.get_last_error()}")

        # Parent must close write ends before reading so EOF arrives when the child exits.
        kernel32.CloseHandle(stdout_w)
        stdout_w = wintypes.HANDLE()
        kernel32.CloseHandle(stderr_w)
        stderr_w = wintypes.HANDLE()

        def _drain(handle: wintypes.HANDLE, sink: list[bytes]) -> None:
            buf = ctypes.create_string_buffer(65536)
            read_bytes = wintypes.DWORD(0)
            while True:
                success = kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(read_bytes), None)
                if not success or read_bytes.value == 0:
                    break
                sink.append(buf.raw[: read_bytes.value])

        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        t_out = threading.Thread(target=_drain, args=(stdout_r, out_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(stderr_r, err_chunks), daemon=True)
        t_out.start()
        t_err.start()

        kernel32.ResumeThread(pi.hThread)

        timeout_ms = INFINITE if timeout is None else max(0, int(float(timeout) * 1000))
        wait_res = kernel32.WaitForSingleObject(pi.hProcess, timeout_ms)
        if wait_res == WAIT_TIMEOUT:
            kernel32.TerminateJobObject(job, 1)
            t_out.join(timeout=2)
            t_err.join(timeout=2)
            raise subprocess.TimeoutExpired(list(argv), timeout)

        exit_code = wintypes.DWORD(0)
        kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
        t_out.join(timeout=5)
        t_err.join(timeout=5)

        return subprocess.CompletedProcess(
            args=list(argv),
            returncode=int(exit_code.value),
            stdout=b"".join(out_chunks).decode("utf-8", errors="replace"),
            stderr=b"".join(err_chunks).decode("utf-8", errors="replace"),
        )
    finally:
        if attr_initialized and attr_buf is not None:
            kernel32.DeleteProcThreadAttributeList(ctypes.cast(attr_buf, ctypes.c_void_p))
        for handle in (stdout_r, stdout_w, stderr_r, stderr_w, pi.hThread, pi.hProcess, job):
            if handle:
                kernel32.CloseHandle(handle)
        if app_sid_ptr:
            kernel32.LocalFree(app_sid_ptr)
        for cap_ptr in cap_sid_ptrs:
            if cap_ptr:
                kernel32.LocalFree(cap_ptr)


def _probe_windows() -> Status:
    try:
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONUTF8": "1"}
        for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            if key in os.environ:
                env[key] = os.environ[key]
        proc = _run_windows(
            [sys.executable, "-I", "-c", _SELFTEST_CODE],
            cwd=os.environ.get("TEMP") or os.getcwd(),
            env=env,
            timeout=_SELFTEST_TIMEOUT,
            read_paths=(),
            write_paths=(),
            network=False,
        )
    except Exception as exc:
        return Status(False, None, f"AppContainer self-test failed: {exc}", "")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip()
        return Status(False, None, f"AppContainer self-test failed: {detail[:240]}", "")
    return Status(True, "appcontainer", "", "")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _detect_status() -> Status:
    if sys.platform.startswith("linux"):
        return _probe_linux()
    if sys.platform == "darwin":
        return _probe_macos()
    if sys.platform == "win32":
        return _probe_windows()
    return Status(False, None, "no supported OS sandbox", "")


def status(*, refresh: bool = False) -> Status:
    """Return the cached OS sandbox availability status for this process."""
    global _CACHED_STATUS
    with _STATUS_LOCK:
        if _CACHED_STATUS is None or refresh:
            _CACHED_STATUS = _detect_status()
        return _CACHED_STATUS


def format_status() -> str:
    """Human-readable sandbox status line for ``/downloads``."""
    st = status()
    if st.available:
        return f"Sandbox: {st.kind} (no network, only the downloaded file is visible)"
    return f"Sandbox: unavailable ({st.reason})"


def _refused_message(st: Status) -> str:
    msg = f"Can't read downloads without the OS sandbox ({st.reason})."
    if st.how_to_fix:
        msg += f" {st.how_to_fix}"
    return msg


def resolve_mode(store=None) -> tuple[str, str]:
    """Decide whether to run sandboxed, with weaker containment, or refuse.

    Returns ``("sandbox", "")``, ``("fallback", "")``, or ``("refused", message)``.
    When the OS sandbox is unavailable, asks the user at most once per session
    (remembered on ``store.allow_unsandboxed``) and defaults to NO.
    """
    st = status()
    if st.available:
        return "sandbox", ""
    if store is not None and store.allow_unsandboxed is not None:
        if store.allow_unsandboxed:
            return "fallback", ""
        return "refused", _refused_message(st)
    if not ui.can_prompt():
        if store is not None:
            store.allow_unsandboxed = False
        return "refused", _refused_message(st)
    fix = ""
    if st.how_to_fix:
        suffix = "" if st.how_to_fix.endswith(".") else "."
        fix = f" {st.how_to_fix}{suffix}"
    prompt = (
        f"The full sandbox isn't available here ({st.reason}).{fix} "
        "Read downloads with weaker containment for this session? [y/N] "
    )
    approved = bool(ui.confirm(prompt, default=False))
    if store is not None:
        store.allow_unsandboxed = approved
    if approved:
        return "fallback", ""
    return "refused", _refused_message(st)


def run(
    argv: Sequence[str],
    *,
    cwd: str | Path,
    env: dict[str, str],
    timeout: int | float,
    read_paths: Sequence[str | Path] = (),
    write_paths: Sequence[str | Path] = (),
    network: bool = False,
    mem_limit: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute ``argv`` inside the platform's OS sandbox."""
    st = status()
    if not st.available:
        raise WebError("unavailable", _refused_message(st))

    if st.kind == "bubblewrap":
        bwrap_path = _CACHED_BWRAP_PATH or shutil.which("bwrap") or "bwrap"
        cmd = build_bwrap_argv(
            argv,
            cwd=cwd,
            env=env,
            read_paths=read_paths,
            write_paths=write_paths,
            network=network,
            bwrap_path=bwrap_path,
        )
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    if st.kind == "seatbelt":
        profile = build_seatbelt_profile(
            argv,
            read_paths=read_paths,
            write_paths=write_paths,
            network=network,
        )
        cmd = build_seatbelt_argv(argv, profile)
        clean_env = {k: v for k, v in env.items() if k != "HOME"}
        clean_env["HOME"] = "/tmp"
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            env=clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    if st.kind == "appcontainer":
        return _run_windows(
            argv,
            cwd=cwd,
            env=env,
            timeout=timeout,
            read_paths=read_paths,
            write_paths=write_paths,
            network=network,
            mem_limit=mem_limit,
        )

    raise WebError("unavailable", _refused_message(st))
