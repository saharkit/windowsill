"""Shared bounded readers for voice-loop's cross-script state contracts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass

MAX_CONFIG_BYTES = 1 << 20
MAX_STATE_BYTES = 4 << 10


def config_path(environ=os.environ) -> str:
    """Return the one relocatable config path used by every voice-loop script."""
    return environ.get(
        "VOICE_LOOP_CONFIG",
        os.path.join(environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "voice-loop", "config.json"),
    )


def read_bounded_text(path: str, limit: int = MAX_CONFIG_BYTES) -> str:
    """Read UTF-8 text with one bounded read and a sentinel byte."""
    with open(path, "rb") as fh:
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"over {limit} bytes")
    return raw.decode("utf-8")


def resolve_number(value, default, setting: str, log, *, minimum=None, maximum=None, integer=False):
    """Coerce a typed setting or log once and return its safe default."""
    try:
        number = int(value) if integer else float(value)
        valid = True
        if isinstance(number, float) and not __import__("math").isfinite(number):
            valid = False
        if minimum is not None and number < minimum:
            valid = False
        if maximum is not None and number > maximum:
            valid = False
        if not valid:
            raise ValueError
        return number
    except (TypeError, ValueError, OverflowError):
        log(f"{setting} rejected {value!r} — using default {default!r}")
        return default


def read_config(path: str):
    """Read JSON while preserving a non-object value for diagnostic callers."""
    return json.loads(read_bounded_text(path, MAX_CONFIG_BYTES))


def load_config(path: str, on_error=None, *, strict: bool = False) -> dict:
    """Read config with the normal zero-setup fallback.

    ``strict`` is for contour_poll, whose caller must distinguish a broken monitor config from an
    absent one. Other callers retain their established ``{}`` fallback and optional diagnostic
    callback for malformed input.
    """
    try:
        loaded = read_config(path)
        if not isinstance(loaded, dict):
            if strict:
                raise ValueError(f"must hold a JSON object, not {type(loaded).__name__}")
            return {}
        return loaded
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeDecodeError) as err:
        if strict:
            raise
        if on_error is not None:
            on_error(err)
        return {}


@dataclass(frozen=True)
class PlayingPid:
    """The identities recorded in ``playing.pid``; process groups are never ordinary PIDs."""

    pids: tuple[int, ...]
    pgids: tuple[int, ...]


def read_playing_pid(path: str) -> PlayingPid | None:
    """Parse the bounded ``playing.pid`` grammar, returning None for absent/bad records."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_STATE_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_STATE_BYTES:
        return None
    try:
        tokens = raw.decode("ascii").split()
    except UnicodeDecodeError:
        return None
    pids: list[int] = []
    pgids: list[int] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "pg":
            if index + 1 >= len(tokens):
                index += 1
                continue
            value = tokens[index + 1]
            index += 2
            if not value.isdigit() or int(value) <= 0:
                continue
            pgids.append(int(value))
            continue
        if token.isdigit() and int(token) > 0:
            pids.append(int(token))
        index += 1
    return PlayingPid(tuple(pids), tuple(pgids))


def _cmdline_of(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read(MAX_STATE_BYTES + 1)
    except OSError:
        return None
    raw = raw[:MAX_STATE_BYTES]
    return raw.replace(b"\0", b" ").decode("utf-8", "replace")


def _ps_cmdline_of(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            check=False,
            timeout=1.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", "replace").strip() or None


def _windows_process_is_live(pid: int) -> bool:  # pragma: windows-only — Windows-kernel32-handle probe; unreachable on the Linux CI job
    """Probe a Windows process without os.kill(pid, 0)."""
    import ctypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x00100000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        return False


def pid_looks_like_speak(pid: int, read_cmdline=_cmdline_of, platform_id: str | None = None) -> bool:
    """Check a recorded process against the voice-loop speaking identity seam."""
    default_platform = platform_id is None
    platform_id = sys.platform if default_platform else platform_id
    if platform_id == "win32":
        return default_platform and _windows_process_is_live(pid)
    if platform_id.startswith("linux"):
        cmdline = read_cmdline(pid)
    elif platform_id == "darwin":
        cmdline = _ps_cmdline_of(pid) if read_cmdline is _cmdline_of else read_cmdline(pid)
    else:
        return False
    return cmdline is not None and ("voice-loop-speak" in cmdline or "speak.py" in cmdline)


_WIN_SYNCHRONIZE = 0x00100000
_WIN_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN_ERROR_ACCESS_DENIED = 5
_WIN_WAIT_OBJECT_0 = 0
_WIN_WAIT_TIMEOUT = 0x102
_WIN_CTRL_C_EVENT = 0
_WIN_ATTACH_PARENT_PROCESS = -1


class _Kernel32:  # pragma: windows-only — the raw Windows kernel32 boundary, and the only region here a non-Windows runtime cannot enter
    """The ONE place this script speaks to kernel32.

    It holds no decisions. Every console entry point is a *bound* foreign function, every method is
    a single foreign call plus the values that call produced, and there is not one ``if`` in the
    class. The branching that used to surround these calls now lives in ``_win_pid_alive``,
    ``_win_image_is_recorder`` and ``_console_ctrl_c``, which take one of these objects as an
    argument — so those decisions are exercised on every platform, and what is left here has
    nothing to get wrong.
    """

    def __init__(self) -> None:
        import ctypes

        # use_last_error (not a bare windll): ctypes itself makes Win32 calls between our failing
        # call and the error read, so kernel32.GetLastError() can report a stale code and misread
        # access-denied as no-such-process. ctypes.get_last_error() is captured at the boundary and
        # is the reliable read.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Without argtypes/restype ctypes truncates a 64-bit handle to a C int on 64-bit Python —
        # exactly the class of defect that only shows up on the platform no lane runs. Declare
        # every signature.
        kernel32.OpenProcess.argtypes = (
            ctypes.c_uint32,  # dwDesiredAccess
            ctypes.c_int,  # bInheritHandle
            ctypes.c_uint32,  # dwProcessId
        )
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = (
            ctypes.c_void_p,  # hHandle
            ctypes.c_uint32,  # dwMilliseconds
        )
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.QueryFullProcessImageNameW.argtypes = (
            ctypes.c_void_p,  # hProcess
            ctypes.c_uint32,  # dwFlags (0 = the Win32 path form)
            ctypes.c_wchar_p,  # lpExeName
            ctypes.POINTER(ctypes.c_uint32),  # lpdwSize (in TCHARs, in and out)
        )
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int
        self._ctypes = ctypes
        self._kernel32 = kernel32
        # The console entry points are BOUND, not wrapped. A wrapper body would be a statement no
        # runner can execute without raising a console-wide Ctrl+C through the test runner itself;
        # bound here, they are declared by the same constructor the process probes already run.
        self.console_cp = kernel32.GetConsoleCP
        self.free_console = kernel32.FreeConsole
        self.attach_console = kernel32.AttachConsole
        self.set_ctrl_handler = kernel32.SetConsoleCtrlHandler
        self.generate_ctrl_event = kernel32.GenerateConsoleCtrlEvent

    def open_process(self, access: int, pid: int):
        """(handle, last_error). The error is captured at the boundary and is meaningful only when
        the handle is falsy — reading it after a success is allowed and ignored."""
        handle = self._kernel32.OpenProcess(access, False, pid)
        return handle, self._ctypes.get_last_error()

    def wait(self, handle, milliseconds: int) -> int:
        return self._kernel32.WaitForSingleObject(handle, milliseconds)

    def close(self, handle) -> None:
        self._kernel32.CloseHandle(handle)

    def image_name(self, handle):
        """(ok, path). The buffer is read back either way — it is zero-initialised, so a failed
        call yields the empty string and `ok` is what the caller decides on."""
        size = self._ctypes.c_uint32(32768)
        buffer = self._ctypes.create_unicode_buffer(size.value)
        ok = self._kernel32.QueryFullProcessImageNameW(handle, 0, buffer, self._ctypes.byref(size))
        return bool(ok), buffer.value


def _kernel32_api(api_factory=None):
    """Build the kernel32 boundary, or None when it cannot be built.

    A ctypes foreign function reports failure by RETURN CODE and does not raise — but BUILDING the
    boundary genuinely can: ``ctypes.WinDLL`` raises OSError when the library will not load, and a
    missing export raises AttributeError on lookup, which is exactly what a non-Windows runtime
    does with ``ctypes.WinDLL`` itself. None means "cannot ask", and every caller reads it as such
    rather than as an answer. ``api_factory`` is the seam: pass one and the Windows decision path
    runs against it on any host.
    """
    try:
        return (api_factory or _Kernel32)()
    except (OSError, AttributeError):
        return None


def _win_pid_alive(pid: int, api) -> bool:
    """The Windows liveness DECISION, given the kernel32 boundary — no ctypes in sight.

    Split out of ``_pid_alive`` so every arm below is exercised on every platform: which pid a CI
    runner may or may not open is a property of the runner, and the answer this function gives to
    each Win32 outcome is not."""
    handle, error = api.open_process(_WIN_SYNCHRONIZE | _WIN_PROCESS_QUERY_LIMITED_INFORMATION, pid)
    if not handle:
        if error == _WIN_ERROR_ACCESS_DENIED:
            # Exists but is not ours to open — the Windows twin of the POSIX arm's
            # PermissionError -> True, kept answering the same way on both arms.
            return True
        # Anything else (ERROR_INVALID_PARAMETER, 87, is "no such process") we cannot ask:
        # report dead rather than kill what we cannot see.
        return False
    try:
        wait = api.wait(handle, 0)
        if wait == _WIN_WAIT_TIMEOUT:
            return True  # still running
        if wait == _WIN_WAIT_OBJECT_0:
            return False  # exited
        return False  # WAIT_FAILED or anything else: cannot ask, report dead
    finally:
        api.close(handle)  # every path that opened it closes it


def _pid_alive(pid: int, api_factory=None) -> bool:
    """Is *pid* a live process? POSIX uses the signal-0 idiom; on Windows there IS no signal 0 —
    os.kill maps straight to TerminateProcess, so the same call would TERMINATE the very process
    it is probing. The Windows arm opens a kernel32 handle and polls it with a zero timeout — no
    subprocess, because both callers ask this per poll iteration and a spawned tasklist.exe per
    ask is a per-iteration process launch.

    ``api_factory`` lifts the platform fact out of the ambient ``os.name``: pass a boundary and the
    Windows arm answers on any host, which is how its decisions are tested where kernel32 is
    absent."""
    if pid <= 0:
        return False
    if api_factory is None and os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    api = _kernel32_api(api_factory)
    if api is None:
        return False  # kernel32 is not what we expect: report dead, do not fall back to spawn
    return _win_pid_alive(pid, api)



CLAIM_GRACE_SECONDS = 5.0


def recording_is_live(pid_path: str) -> bool:
    """Return whether a recorder PID or a fresh incomplete claim is live.

    Args:
        pid_path: Recorder claim file.

    Returns:
        Whether speech must yield to the claim.
    """
    try:
        with open(pid_path, "rb") as fh:
            age = time.time() - os.fstat(fh.fileno()).st_mtime
            raw = fh.read(MAX_STATE_BYTES + 1)
        if len(raw) > MAX_STATE_BYTES:
            raise ValueError("oversized claim")
        pid = int(raw)
    except (ValueError, UnicodeError):
        return age <= CLAIM_GRACE_SECONDS
    except OSError:
        return False
    return _pid_alive(pid)
