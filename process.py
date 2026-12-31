"""Subprocess lifecycle — everything process-related for telecode.

Two layers in one file:

1. **Generic primitives** (top half)
   - Windows kill-on-close Job Object: spawned children go down with the
     interpreter even on hard kill (Task Manager End Process, pythonw
     crash, OS logoff).
   - `kill_process_tree(pid, force=True)` — taskkill /T on Windows,
     killpg on Unix.
   - `sweep_port(port, whitelist)` — command-line-aware orphan killer.
     A previous telecode that died before its Job Object tore down
     llama-server leaves an orphan holding our port; the new spawn
     fails to bind. This sweeps only processes whose exe **or** command
     line matches a whitelist (so a foreign app on the same port is
     logged, not murdered).
   - `atexit` fallback: best-effort `proc.kill()` on clean exit when
     the Job Object path wasn't available (pywin32 missing).

2. **Sidecar supervisor** (bottom half)
   - `LlamaSupervisor` — one-active-model llama-server lifecycle with
     readiness probe (poll-death guard + post-/health stability check),
     idle-unload watcher, inflight request gating, graceful stop.
   - Module singleton via `get_supervisor()` / `shutdown_supervisor()`.

Everything here used to live in `proc_group.py` and
`llamacpp/supervisor.py`; consolidated so there's exactly one place
to look for process-lifecycle behaviour.
"""
from __future__ import annotations

import asyncio
import atexit
import contextlib
import logging
import os
import shutil
import signal as _sig
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

import aiohttp

from llamacpp import config as cfg
from llamacpp import state as llama_state
from llamacpp.argv import build_argv, describe


log = logging.getLogger("telecode.process")


# ═══════════════════════════════════════════════════════════════════════
# Section 1 — Generic process primitives
# ═══════════════════════════════════════════════════════════════════════


# ── Kill-on-close Job Object (Windows crash safety) ──────────────────
#
# One process-wide Job Object flagged KILL_ON_JOB_CLOSE. Every spawned
# sidecar is assigned to it. When this Python interpreter exits for ANY
# reason (clean shutdown, Ctrl+C, Task Manager End Process, pythonw
# crash, OS logout) Windows releases the handle, the Job closes, and
# every assigned process dies. This is what prevents orphans from
# stealing our port across restarts.

_JOB_HANDLE = None
_TRACKED_PIDS: set[int] = set()
# Popen / asyncio.subprocess.Process objects for the atexit fallback
_TRACKED_PROCS: list = []


_JOB_CREATE_LOCK = threading.Lock()


def _create_kill_on_close_job():
    """Idempotent: create the Job Object on first call. No-op off Windows.

    Under a lock: two first-time callers racing (a parallel pipeline phase
    spawning its CLIs at once) used to create two Jobs; the loser's handle was
    garbage-collected — closing a KILL_ON_JOB_CLOSE Job — which killed the
    child just assigned to it (NtResumeProcess → STATUS_PROCESS_IS_TERMINATING)."""
    global _JOB_HANDLE
    if sys.platform != "win32" or _JOB_HANDLE is not None:
        return _JOB_HANDLE
    with _JOB_CREATE_LOCK:
        if _JOB_HANDLE is not None:
            return _JOB_HANDLE
        return _create_job_locked()


def _create_job_locked():
    global _JOB_HANDLE
    try:
        import win32job
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        win32job.SetInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation, info
        )
        _JOB_HANDLE = job
        log.info("created kill-on-close Job Object")
    except Exception as exc:
        log.warning("could not create Job Object (orphans possible on "
                    "hard-kill of telecode): %s", exc)
    return _JOB_HANDLE


def bind_to_lifetime_job(pid: int, proc=None) -> bool:
    """Assign `pid` to the kill-on-close Job Object.

    Pass `proc` too — we stash it for the atexit fallback even when the
    Job binding itself is available. Idempotent: re-binding the same PID
    is harmless. Returns True when the Job assignment succeeded (or the
    PID was already tracked), False otherwise.
    """
    if proc is not None and proc not in _TRACKED_PROCS:
        _TRACKED_PROCS.append(proc)

    if sys.platform != "win32":
        return False
    if pid <= 0 or pid in _TRACKED_PIDS:
        return True

    job = _create_kill_on_close_job()
    if job is None:
        return False
    try:
        import win32api
        import win32con
        import win32job
        ph = win32api.OpenProcess(win32con.PROCESS_ALL_ACCESS, False, pid)
        try:
            win32job.AssignProcessToJobObject(job, ph)
        finally:
            win32api.CloseHandle(ph)
        _TRACKED_PIDS.add(pid)
        return True
    except Exception as exc:
        log.warning("could not assign PID %d to Job Object: %s", pid, exc)
        return False


# ── Tree kill ────────────────────────────────────────────────────────

def kill_process_tree(pid: int, force: bool = False, timeout: float = 5.0) -> bool:
    """Kill `pid` AND every descendant (child workers, etc.).

    Windows: `taskkill /T` walks the parent-PID map.
    Unix:    `killpg` on the process group (assumes setsid on spawn).

    Returns True on apparent success. The Job Object binding is strictly
    better for CRASH safety; this helper is for GRACEFUL shutdown paths
    where we need descendants gone before we move on.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        args = ["taskkill.exe", "/PID", str(pid), "/T"]
        if force:
            args.append("/F")
        try:
            subprocess.run(
                args,
                timeout=timeout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except (subprocess.TimeoutExpired, OSError) as exc:
            log.warning("taskkill failed for pid %d: %s", pid, exc)
            return False
    try:
        os.killpg(os.getpgid(pid), _sig.SIGKILL if force else _sig.SIGTERM)
        return True
    except (ProcessLookupError, PermissionError, OSError) as exc:
        log.debug("killpg failed for pid %d: %s", pid, exc)
        return False


def _terminate_child(proc: "subprocess.Popen") -> None:
    """End a child we spawned without a helper process (TerminateProcess on Windows, SIGKILL elsewhere)."""
    try:
        proc.kill()
    except OSError as exc:
        log.warning("kill failed for pid %d: %s", proc.pid, exc)


# ── Port probe + orphan sweep ────────────────────────────────────────

def _port_in_use(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex((host, port)) == 0
    except OSError:
        return False


def _pids_listening_on(port: int) -> list[int]:
    """PIDs holding 127.0.0.1:<port> in LISTEN state. Windows-only."""
    if sys.platform != "win32":
        return []
    ps = (
        "$c = Get-NetTCPConnection -LocalAddress 127.0.0.1 "
        f"-LocalPort {int(port)} -State Listen -ErrorAction SilentlyContinue; "
        "if ($c) { $c.OwningProcess | Sort-Object -Unique }"
    )
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=5.0, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return []
    pids: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def _process_image(pid: int) -> tuple[str, str]:
    """Return (exe_path, command_line) for `pid`. Both "" if unknown.

    Both matter: a .exe under our sidecar tree is typically launched by
    pyenv's python.exe, so the owning process `Path` points at pyenv
    while the real identity is in argv — check both.
    """
    if sys.platform != "win32":
        return "", ""
    ps = (
        f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' "
        "-ErrorAction SilentlyContinue; "
        "if ($p) { $p.ExecutablePath; '---'; $p.CommandLine }"
    )
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=5.0, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return "", ""
    parts = out.split("---", 1)
    exe = parts[0].strip() if parts else ""
    cmd = parts[1].strip() if len(parts) > 1 else ""
    return exe, cmd


def _listener_pid(port: int) -> Optional[int]:
    """Pid of the process listening on TCP `port` (IPv4), from the OS's own table; None when unknown or
    not on Windows. Lets the ready check confirm that its own child answered without waiting."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        get_table = ctypes.windll.iphlpapi.GetExtendedTcpTable
        size = wintypes.DWORD(0)
        AF_INET, TCP_TABLE_OWNER_PID_LISTENER = 2, 3
        get_table(None, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0)
        buf = ctypes.create_string_buffer(size.value + 4096)
        size = wintypes.DWORD(len(buf))
        if get_table(buf, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0) != 0:
            return None
        rows = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))
        n = rows[0]
        for i in range(n):
            # MIB_TCPROW_OWNER_PID: state, local addr, local port (network order), remote addr, remote port, pid
            row = 1 + i * 6
            local_port = ((rows[row + 2] & 0xFF) << 8) | ((rows[row + 2] >> 8) & 0xFF)
            if local_port == port:
                return int(rows[row + 5])
    except Exception as exc:  # noqa: BLE001 — unknown = the caller waits as before
        log.debug("listener pid of port %d unreadable: %s", port, exc)
    return None


def sweep_port(port: int, expected_image_substrings: tuple[str, ...],
               host: str = "127.0.0.1") -> None:
    """Kill processes holding `host:port` whose exe OR command line
    contains any `expected_image_substrings` (case-insensitive). Foreign
    listeners are logged, never killed.

    Call before spawning a sidecar whose previous instance may have been
    orphaned (Job binding failed, parent SIGKILLed, etc.).
    """
    if not _port_in_use(host, port):
        return
    wanted = tuple(s.lower() for s in expected_image_substrings if s)
    for pid in _pids_listening_on(port):
        exe, cmd = _process_image(pid)
        exe_lc, cmd_lc = exe.lower(), cmd.lower()
        if any((w in exe_lc) or (w in cmd_lc) for w in wanted):
            log.warning("port %d held by orphan PID %d (%s) — killing",
                        port, pid, exe or cmd or "unknown")
            kill_process_tree(pid, force=True)
        else:
            log.error("port %d in use by foreign PID %d (exe=%s cmd=%s) — "
                      "not killing; sidecar spawn will fail",
                      port, pid, exe or "?", cmd or "?")
    for _ in range(20):
        if not _port_in_use(host, port):
            return
        time.sleep(0.1)


# ── atexit fallback ──────────────────────────────────────────────────

def _atexit_kill_tracked() -> None:
    """Clean-exit fallback when the Job Object path wasn't available.
    Hard-kill paths (SIGKILL, OS shutdown) are covered by the Job itself."""
    for proc in list(_TRACKED_PROCS):
        try:
            if hasattr(proc, "poll") and proc.poll() is None:
                proc.kill()
                if hasattr(proc, "wait"):
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            elif hasattr(proc, "returncode") and proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        except Exception:
            pass


atexit.register(_atexit_kill_tracked)


# ═══════════════════════════════════════════════════════════════════════
# Section 2 — llama-server supervisor
# ═══════════════════════════════════════════════════════════════════════

_LLAMA_LOG = logging.getLogger("telecode.llamacpp")

# ES_CONTINUOUS | ES_SYSTEM_REQUIRED: the thread keeps the system awake until it
# clears the state or exits. Thread-bound, so set and cleared on the event loop
# thread, which is where every begin_request / end_request / stop runs.
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_AWAKE_HELD = False


def _keep_awake(on: bool) -> None:
    """Hold (`on`) or release the Windows keep-awake request. No-op off Windows
    and when the state is already as asked."""
    global _AWAKE_HELD
    if sys.platform != "win32" or on == _AWAKE_HELD:
        return
    try:
        import ctypes
        flags = _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED if on else _ES_CONTINUOUS
        if ctypes.windll.kernel32.SetThreadExecutionState(flags):
            _AWAKE_HELD = on
            _LLAMA_LOG.info("llama.cpp: %s", "keeping Windows awake while requests run"
                            if on else "released keep-awake request")
    except Exception as exc:
        _LLAMA_LOG.debug("SetThreadExecutionState failed: %s", exc)


_VRAM_CHECK_WARNED = False


def _free_vram_short(minimum: int) -> Optional[str]:
    """None when the first NVIDIA GPU has at least `minimum` MiB free (or cannot be
    read — logged once, check skipped); else a message saying how short it is.
    Blocking (runs nvidia-smi): call it off the event loop."""
    global _VRAM_CHECK_WARNED
    from llamacpp import vram
    free = vram.free_vram_mib()
    for _ in range(2):            # a model that was just stopped may still be releasing VRAM
        if free is None or free >= minimum:
            break
        time.sleep(1.5)
        free = vram.free_vram_mib()
    if free is None:
        if not _VRAM_CHECK_WARNED:
            _VRAM_CHECK_WARNED = True
            _LLAMA_LOG.warning("llama.cpp: min_free_vram_mib is set but nvidia-smi could not be read "
                               "— skipping the free-VRAM check")
        return None
    if free >= minimum:
        return None
    return f"{free} MiB free < min_free_vram_mib {minimum} MiB"


def _private_ws_bytes(pid: int) -> int:
    """Private working set of a process in bytes (Windows; 0 when unknown)."""
    if sys.platform != "win32":
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        class _PMC2(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX2
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                        ("PrivateUsage", ctypes.c_size_t), ("PrivateWorkingSetSize", ctypes.c_size_t),
                        ("SharedCommitUsage", ctypes.c_ulonglong)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return 0
        try:
            c = _PMC2()
            c.cb = ctypes.sizeof(c)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD)
            if not psapi.GetProcessMemoryInfo(h, ctypes.byref(c), c.cb):
                return 0
            return int(c.PrivateWorkingSetSize)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return 0


def _set_ws_min(pid: int, min_bytes: int) -> bool:
    """Soft minimum working set for a process (Windows): the trimmer leaves this much resident; the maximum is not
    enforced. Returns True when applied."""
    if sys.platform != "win32" or min_bytes <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        h = k32.OpenProcess(0x0100 | 0x0400, False, pid)  # PROCESS_SET_QUOTA | PROCESS_QUERY_INFORMATION
        if not h:
            return False
        try:
            k32.SetProcessWorkingSetSizeEx.argtypes = (wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD)
            # QUOTA_LIMITS_HARDWS_MIN_DISABLE (0x2) | QUOTA_LIMITS_HARDWS_MAX_DISABLE (0x8): a soft floor, no cap
            ok = bool(k32.SetProcessWorkingSetSizeEx(h, min_bytes, min_bytes + (1 << 30), 0x2 | 0x8))
            if not ok:
                _LLAMA_LOG.warning("llama.cpp: working-set floor for pid %d failed (error %d)", pid, ctypes.get_last_error())
            return ok
        finally:
            k32.CloseHandle(h)
    except Exception as exc:
        _LLAMA_LOG.warning("llama.cpp: working-set floor skipped: %s", exc)
        return False


def _apply_win_process_tuning(pid: int) -> None:
    """Windows only: optional EcoQoS opt-out and process priority class for a freshly spawned llama-server.

    Both are off unless llamacpp.win_power_throttle_off / win_process_priority are set; failures are logged
    and ignored, the server runs either way."""
    if sys.platform != "win32":
        return
    throttle_off = cfg.win_power_throttle_off()
    prio = cfg.win_process_priority()
    if not throttle_off and not prio:
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        handle = k32.OpenProcess(0x0200 | 0x0400, False, pid)  # PROCESS_SET_INFORMATION | PROCESS_QUERY_INFORMATION
        if not handle:
            raise OSError(ctypes.get_last_error(), "OpenProcess failed")
        try:
            if throttle_off:
                class _PowerThrottling(ctypes.Structure):
                    _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                                ("StateMask", wintypes.ULONG)]

                st = _PowerThrottling(1, 0x1, 0)  # version 1, control EXECUTION_SPEED, state 0 = never throttle
                k32.SetProcessInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
                ok = k32.SetProcessInformation(handle, 4, ctypes.byref(st), ctypes.sizeof(st))  # ProcessPowerThrottling
                _LLAMA_LOG.info("llama.cpp: power throttling off for pid %d: %s", pid, "ok" if ok else "failed")
            if prio:
                classes = {"idle": 0x40, "below_normal": 0x4000, "normal": 0x20, "above_normal": 0x8000, "high": 0x80}
                ok = k32.SetPriorityClass(handle, classes[prio])
                _LLAMA_LOG.info("llama.cpp: priority class %s for pid %d: %s", prio, pid, "ok" if ok else "failed")
        finally:
            k32.CloseHandle(handle)
    except Exception as exc:
        _LLAMA_LOG.warning("llama.cpp: process tuning skipped: %s", exc)


class ModelLoadError(RuntimeError):
    """A model could not be made active: spawn failed, not ready in time, or the previous server still holds the GPU."""


# Called (no arguments) whenever llama-server's memory of past prompts is gone: a model was loaded or unloaded.
SERVER_CHANGE_HOOKS: list[Callable[[], None]] = []


def _server_changed() -> None:
    for hook in SERVER_CHANGE_HOOKS:
        try:
            hook()
        except Exception as exc:
            _LLAMA_LOG.debug("server change hook failed: %s", exc)


class LlamaSupervisor:
    """One active llama-server process at a time.

    Public async surface:
        async with sup.use_model("qwen-35b"):   # load / switch, then count the request until the block ends
            ...
        await sup.ensure_model("qwen-35b")   # same, for callers that only want it loaded (tray, startup)
        await sup.stop()                     # graceful shutdown
        sup.alive() / active_model() / last_used() / loaded_at()

    Switch scheduling (all under `_cond`): a request for the loaded model takes a lease at once. A request for
    another model registers as a waiter; the switch starts only when no lease is held (in-flight requests are
    never killed), so the loaded model is preferred. New requests for the loaded model keep joining while a
    switch waits, until the oldest waiter has waited `llamacpp.switch_max_wait_sec` or the loaded model has
    drained; then they queue behind it. One switch serves every waiter for its target. Targets are served in
    the order they were first asked for.

    Thread-safety: everything async; caller must await from the loop.
    """

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._active_model: str = ""
        self._active_placement: str = ""
        self._live_weights_token: str = ""
        self._spawn_overrides: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()  # held by every stop / spawn
        self._log_fp = None  # file object for llama.log
        self._swap_token = 0  # increments on every swap; cancels readers
        # ── Lazy load + idle unload bookkeeping ─────────────────────
        self._last_used: float = 0.0
        self._inflight: int = 0
        self._idle_task: Optional[asyncio.Task] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self._ram_floor_task: Optional[asyncio.Task] = None
        self._loaded_at: float = 0.0
        self._vram_task: Optional[asyncio.Task] = None
        self._spawn_logged = False  # the current spawn attempt wrote its marker to llama.log
        self._planned_mib: Optional[int] = None  # the automatic cache size of the current spawn attempt
        # ── Switch scheduling ───────────────────────────────────────
        self._cond = asyncio.Condition()  # guards _inflight changes that gate a switch and everything below
        self._switching = False  # a stop + spawn (switch or idle unload) is running
        self._switch_task: Optional[asyncio.Task] = None
        self._wanted: dict[str, float] = {}  # target model -> when its first waiter arrived (insertion order = FIFO)
        self._wanted_n: dict[str, int] = {}  # target model -> waiters registered for it
        self._saving = False  # a planned stop is saving the conversations: the server is up, but no request may start on it
        self._closed = False  # Telecode is quitting: nothing is loaded any more
        self._exclusive_since: list[float] = []  # when each waiting run_exclusive arrived
        self._load_seq = 0  # bumped after every switch attempt
        self._load_errors: dict[str, tuple[int, BaseException]] = {}  # target -> (seq, error) of its last failed switch
        self._held_proc: Optional[subprocess.Popen] = None  # stopped server whose GPU release was not confirmed

    # ── Lifecycle ────────────────────────────────────────────────────

    @contextlib.asynccontextmanager
    async def use_model(self, model_name: str):
        """Make `model_name` (or a resolved alias) the active model and count one request on it for the block.

        Ensure and count are one step, so no switch can happen between them, and the model cannot be switched
        away while the block runs. Yields the resolved model name. Raises ModelLoadError when it cannot load."""
        resolved = await self._acquire(model_name)
        try:
            yield resolved
        finally:
            self._release()

    async def ensure_model(self, model_name: str) -> str:
        """Make `model_name` (or a resolved alias) the active model; returns the resolved name.

        Lazy load: spawns llama-server on demand if nothing is running. A different loaded model is switched
        only after its in-flight requests finish. Raises ModelLoadError on spawn failure or readiness timeout.
        Callers that then send requests should use `use_model` instead, which keeps the model loaded meanwhile."""
        async with self.use_model(model_name) as resolved:
            return resolved

    async def start_default(self) -> str:
        """Spawn the default model on startup."""
        default = cfg.default_model()
        if not default:
            raise RuntimeError("llamacpp.models is empty — register at least one model")
        return await self.ensure_model(default)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked(save=True)
        await self._notify()

    async def close(self) -> None:
        """Stop for good (Telecode quits): requests that wait or arrive now fail instead of loading a model again."""
        self._closed = True
        await self._notify()
        await self.stop()

    def _raise_if_closed(self) -> None:
        if self._closed:
            raise ModelLoadError("Telecode is shutting down")

    def saving(self) -> bool:
        return self._saving

    async def run_exclusive(self, fn, *args):
        """Run blocking `fn(*args)` in an executor with no llama-server of ours running (e.g. the load benchmark).

        Waits until no request is in flight and no switch runs (after `llamacpp.switch_max_wait_sec` new requests wait
        behind it, or steady traffic would hold it up forever), unloads the model, and keeps it that way while
        `fn` runs: requests that arrive meanwhile wait like they wait for a switch, then load their model as usual.
        Returns what `fn` returns."""
        async with self._cond:
            since = time.time()
            self._exclusive_since.append(since)
            try:
                while self._switching or self._inflight > 0:
                    await self._wait_locked()
                self._switching = True
            finally:
                self._exclusive_since.remove(since)
        try:
            async with self._lock:
                self._raise_if_closed()   # e.g. an install that waited for its turn must not start while Telecode quits
                await self._stop_locked(save=True)
                return await asyncio.get_running_loop().run_in_executor(None, fn, *args)
        finally:
            async with self._cond:
                self._switching = False
                self._load_seq += 1
                self._cond.notify_all()

    def active_model(self) -> str:
        return self._active_model

    def placement_mode(self) -> str:
        return self._active_placement if self.alive() else ""

    def active_overrides(self) -> dict[str, Any]:
        if not self.alive() or not self._active_model:
            return {}
        return dict(self._spawn_overrides.get(self._active_model) or {})

    def live_weights_token(self) -> str:
        return self._live_weights_token

    def alive(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)

    async def load_with_overrides(
        self,
        model_name: str,
        overrides: Optional[dict[str, Any]] = None,
        placement: str = "",
    ) -> str:
        """Stop any running server and load `model_name` (or an ad-hoc `overrides['path']` GGUF) with transient spawn `overrides`."""
        resolved = cfg.resolve_model(model_name)
        if not resolved:
            if overrides and overrides.get("path"):
                resolved = model_name
            else:
                raise ModelLoadError(f"No llama.cpp model registered for '{model_name}'")
        async with self._cond:
            since = time.time()
            self._exclusive_since.append(since)
            try:
                while self._switching or self._saving or self._inflight > 0:
                    self._raise_if_closed()
                    await self._wait_locked()
                self._raise_if_closed()
                self._switching = True
            finally:
                self._exclusive_since.remove(since)
        try:
            async with self._lock:
                self._raise_if_closed()
                await self._stop_locked(save=True)
                if overrides:
                    self._spawn_overrides[resolved] = dict(overrides)
                else:
                    self._spawn_overrides.pop(resolved, None)
                self._active_placement = placement
                await self._spawn_with_retry(resolved)
                self._loaded_at = time.time()
                self._ensure_idle_watcher()
                self._ensure_watchdog()
                try:
                    llama_state.save(resolved)
                except Exception:
                    pass
                return resolved
        except BaseException as exc:
            self._active_placement = ""
            self._spawn_overrides.pop(resolved, None)
            if isinstance(exc, ModelLoadError):
                raise
            err = ModelLoadError(str(exc) or type(exc).__name__)
            err.__cause__ = exc
            raise err from exc
        finally:
            async with self._cond:
                self._switching = False
                self._load_seq += 1
                self._cond.notify_all()

    # ── Switch scheduling ────────────────────────────────────────────

    async def _acquire(self, model_name: str) -> str:
        resolved = cfg.resolve_model(model_name)
        if not resolved:
            raise ModelLoadError(f"No llama.cpp model registered for '{model_name}'")
        arrived = time.time()
        self._last_used = arrived
        registered = False
        async with self._cond:
            seq0 = self._load_seq
            try:
                while True:
                    self._raise_if_closed()
                    if not self._switching and not self._saving and not self._exclusive_due_locked():
                        live = self.alive()
                        if live and self._active_model == resolved:
                            # a waiter registered for this model is part of the batch its switch served: always admitted
                            if registered or self._admits_new_locked():
                                self._take_lease_locked()
                                return resolved
                        else:
                            err = self._load_errors.get(resolved)
                            if err is not None and err[0] > seq0:  # a switch to it failed since this request arrived
                                raise err[1]
                            if not registered:
                                self._wanted.setdefault(resolved, arrived)
                                self._wanted_n[resolved] = self._wanted_n.get(resolved, 0) + 1
                                registered = True
                            if self._may_switch_to_locked(resolved, live):
                                self._start_switch_locked(resolved)
                    await self._wait_locked()
            finally:
                if registered:
                    n = self._wanted_n.get(resolved, 1) - 1
                    if n <= 0:
                        self._wanted_n.pop(resolved, None)
                        self._wanted.pop(resolved, None)
                    else:
                        self._wanted_n[resolved] = n

    def _exclusive_due_locked(self) -> bool:
        """Has a `run_exclusive` waited so long that nothing new may start before it?"""
        return bool(self._exclusive_since) and time.time() - min(self._exclusive_since) >= cfg.switch_max_wait_sec()

    def _other_wanted_locked(self) -> list[str]:
        """Targets that waiters want, other than the live loaded model, oldest first."""
        loaded = self._active_model if self.alive() else ""
        return [m for m in self._wanted if m != loaded]

    def _admits_new_locked(self) -> bool:
        """May a request that is not part of a switch batch start on the loaded model now?"""
        others = self._other_wanted_locked()
        if not others:
            return True
        if time.time() - self._wanted[others[0]] >= cfg.switch_max_wait_sec():
            return False  # starvation cap: the waiting switch goes next
        # drained and no batch of the loaded model still starting: the switch goes now
        return not (self._inflight == 0 and not self._wanted_n.get(self._active_model))

    def _may_switch_to_locked(self, target: str, live: bool) -> bool:
        others = self._other_wanted_locked()
        if not others or others[0] != target:
            return False  # an older target goes first
        if not live:
            return True  # nothing loaded (or it died): nothing to drain
        return self._inflight == 0 and not self._wanted_n.get(self._active_model)

    def _start_switch_locked(self, target: str) -> None:
        # The switch runs as its own task, so a waiter that is cancelled (client gone) does not abort a load
        # other waiters depend on. It reports back through _load_seq / _load_errors and wakes everyone.
        self._switching = True
        self._switch_task = asyncio.get_running_loop().create_task(self._run_switch(target))

    async def _run_switch(self, target: str) -> None:
        failure: Optional[BaseException] = None
        try:
            async with self._lock:
                await self._stop_locked(save=True)
                await self._spawn_with_retry(target)
                self._loaded_at = time.time()
                self._ensure_idle_watcher()
                self._ensure_watchdog()
                try:
                    llama_state.save(target)
                except Exception:
                    pass
        except BaseException as exc:  # noqa: BLE001 - handed to the waiters
            failure = exc if isinstance(exc, ModelLoadError) else ModelLoadError(str(exc) or type(exc).__name__)
            if failure is not exc:
                failure.__cause__ = exc
            _LLAMA_LOG.error("llama.cpp: loading '%s' failed: %s", target, failure)
        async with self._cond:
            self._switching = False
            self._load_seq += 1
            if failure is None:
                self._load_errors.pop(target, None)
            else:
                self._load_errors[target] = (self._load_seq, failure)
            self._cond.notify_all()

    async def _wait_locked(self) -> None:
        # Woken by every release and switch end; the timeout re-checks the starvation cap and a server that died.
        try:
            await asyncio.wait_for(self._cond.wait(), timeout=0.5)
        except asyncio.TimeoutError:
            pass

    def _take_lease_locked(self) -> None:
        self._inflight += 1
        self._last_used = time.time()
        if cfg.prevent_sleep():
            _keep_awake(True)
        self._ensure_idle_watcher()
        self._ensure_watchdog()
        self._ensure_vram_guard()

    def _release(self) -> None:
        # Synchronous, so a cancelled request still gives its lease back; waiters are woken by a task.
        self._inflight = max(0, self._inflight - 1)
        self._last_used = time.time()
        if self._inflight == 0:
            _keep_awake(False)
        try:
            asyncio.get_running_loop().create_task(self._notify())
        except RuntimeError:
            pass

    async def _notify(self) -> None:
        async with self._cond:
            self._cond.notify_all()

    # ── Activity tracking (for the idle watcher) ─────────────────────

    async def begin_request(self) -> None:
        """Count one upstream call so the idle watcher won't unload mid-stream. Pair with `end_request`.
        Does not load or hold a model by itself: call it inside `use_model`."""
        self._inflight += 1
        self._last_used = time.time()
        if cfg.prevent_sleep():
            _keep_awake(True)

    async def end_request(self) -> None:
        self._release()

    def inflight_count(self) -> int:
        return self._inflight

    def last_used(self) -> float:
        return self._last_used

    def loaded_at(self) -> float:
        return self._loaded_at

    # ── Idle unload watcher ──────────────────────────────────────────

    def _ensure_vram_guard(self) -> None:
        if self._vram_task is not None and not self._vram_task.done():
            return
        if cfg.vram_ceiling_mib() <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._vram_task = loop.create_task(self._vram_guard_loop())

    async def _vram_guard_loop(self) -> None:
        """Kill llama-server when the GPU memory in use passes llamacpp.vram_ceiling_mib.

        Started at the spawn, so the model load is covered. It does not take the supervisor lock (a spawn holds it until the
        server is ready): it kills the process, the spawn then fails with 'server exited' and the next request starts it again."""
        from llamacpp import vram, auto_cache
        loop = asyncio.get_running_loop()
        peak, peak_proc = 0, None
        while True:
            await asyncio.sleep(0.5)
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            ceiling = cfg.vram_ceiling_mib()
            if ceiling <= 0:
                return
            used = await loop.run_in_executor(None, vram.used_vram_mib)
            if proc is not peak_proc:
                peak, peak_proc = 0, proc
            # calibrate the automatic slot size using per-process VRAM when available and ignore samples
            # captured while shutting down or above ceiling (e.g. external app spikes or overlapping unloads).
            if used is not None and used <= ceiling and self._planned_mib and self._active_model and self.alive() and not self._switching:
                pid_used = await loop.run_in_executor(None, vram.pid_vram_mib, proc.pid)
                sample = pid_used if pid_used is not None else used
                if sample > peak + 32:
                    peak = sample
                    try:
                        await loop.run_in_executor(
                            None,
                            lambda: auto_cache.record_peak(
                                self._active_model, sample, self._planned_mib, exact_pid=(pid_used is not None)
                            ),
                        )
                    except Exception:  # noqa: BLE001
                        pass
            if used is not None and used > ceiling:
                _LLAMA_LOG.error("llama.cpp: GPU memory in use %d MiB passed llamacpp.vram_ceiling_mib %d MiB, killing llama-server (pid %d)",
                                 used, ceiling, proc.pid)
                # End our own child directly first: taskkill can time out on a loaded machine (2026-12-17), and a guard that
                # gives up then leaves the server growing towards the level that hard-crashes the machine.
                _terminate_child(proc)
                for _ in range(20):
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.1)
                else:
                    await loop.run_in_executor(None, lambda: kill_process_tree(proc.pid, force=True))
                if proc.poll() is not None:
                    continue  # not return: a new server may have started meanwhile, and it relies on this task
                _LLAMA_LOG.error("llama.cpp: pid %d is still running after the VRAM guard's kill, trying again", proc.pid)

    def _ensure_ram_floor(self) -> None:
        if not cfg.ram_floor() or sys.platform != "win32":
            return
        if self._ram_floor_task is not None and not self._ram_floor_task.done():
            self._ram_floor_task.cancel()  # a new server: start over from its own size
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._ram_floor_task = loop.create_task(self._ram_floor_loop())

    async def _ram_floor_loop(self) -> None:
        """Keep llama-server's private memory resident (llamacpp.ram_floor): its private working set becomes the
        process's minimum working set, raised whenever it grows (KV in RAM, caches). Checked every 30 s."""
        proc = self._proc
        if proc is None:
            return
        floor = 0
        while self._proc is proc and proc.poll() is None:
            if not cfg.ram_floor():
                if floor:
                    _set_ws_min(proc.pid, 1 << 20)  # back to a token minimum: Windows may trim again
                    _LLAMA_LOG.info("llama.cpp: working-set floor removed (pid %d)", proc.pid)
                return
            priv = await asyncio.to_thread(_private_ws_bytes, proc.pid)
            want = priv + (256 << 20)
            if priv and want > floor + (128 << 20):
                if await asyncio.to_thread(_set_ws_min, proc.pid, want):
                    _LLAMA_LOG.info("llama.cpp: working-set floor %d MiB for pid %d (private %d MiB)",
                                    want >> 20, proc.pid, priv >> 20)
                    floor = want
            await asyncio.sleep(30.0)

    def _ensure_watchdog(self) -> None:
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        if cfg.watchdog_sec() <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._watchdog_task = loop.create_task(self._watchdog_loop())

    async def _log_stall_snapshot(self, pid: int, when: str) -> None:
        """Log what the machine was doing (llamacpp/stall_diag.py); never raises."""
        try:
            from llamacpp import stall_diag
            text = await asyncio.get_running_loop().run_in_executor(None, stall_diag.snapshot, pid or None)
            _LLAMA_LOG.warning("llama.cpp: machine at the stall (%s):\n%s", when, text)
        except Exception as exc:  # noqa: BLE001 — a diagnostic, never a reason to fail
            _LLAMA_LOG.debug("stall snapshot failed: %s", exc)

    async def _watchdog_loop(self) -> None:
        """Stop a llama-server whose /health stops answering; the next request starts a fresh one."""
        url = f"{cfg.upstream_url()}/health"
        failing_since: Optional[float] = None
        watched_pid = 0
        async with aiohttp.ClientSession() as session:
            async def answers() -> bool:
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                        return resp.status in (200, 503)  # 503 = still loading a model
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    return False

            while True:
                limit = cfg.watchdog_sec()
                if limit <= 0:
                    return
                # Back off /health checks when idle and healthy so background C-states stay uninterrupted.
                interval = 5.0 if (self._inflight > 0 or failing_since is not None) else min(20.0, max(5.0, limit / 3.0))
                await asyncio.sleep(interval)
                if not self.alive():
                    return
                pid = self._proc.pid if self._proc else 0
                if pid != watched_pid:
                    # a new server (swap, restart): its start-up is not a failure of the old one
                    watched_pid = pid
                    failing_since = None
                limit = cfg.watchdog_sec()
                if limit <= 0:
                    return
                ok = await answers()
                now = time.time()
                if ok:
                    failing_since = None
                    continue
                if failing_since is None:
                    failing_since = now
                    await self._log_stall_snapshot(pid, "first missed /health")
                if now - failing_since >= limit:
                    await self._log_stall_snapshot(pid, "before the restart")
                    # the snapshot takes up to ~30 s: a server that recovered meanwhile keeps its requests
                    if await answers():
                        _LLAMA_LOG.warning("llama.cpp: /health answers again after %.0fs, not restarting", time.time() - failing_since)
                        failing_since = None
                        continue
                    _LLAMA_LOG.error("llama.cpp: /health has not answered for %.0fs, restarting llama-server", time.time() - failing_since)
                    try:
                        async with self._lock:
                            # a swap or spawn may have held the lock meanwhile: only stop the very server that stopped answering
                            if self._proc is not None and self._proc.pid == watched_pid and self._proc.poll() is None:
                                await self._stop_locked()
                    except Exception as exc:
                        _LLAMA_LOG.warning("watchdog stop failed: %s", exc)
                    return

    def _ensure_idle_watcher(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            return
        if cfg.idle_unload_sec() <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_task = loop.create_task(self._idle_watcher_loop())

    async def _idle_watcher_loop(self) -> None:
        idle_limit = cfg.idle_unload_sec()
        while True:
            await asyncio.sleep(min(30.0, max(5.0, idle_limit / 6)))
            if not self.alive():
                return
            if self._inflight > 0:
                continue
            if self._last_used == 0:
                continue
            idle_for = time.time() - self._last_used
            if idle_for >= idle_limit:
                async with self._cond:
                    # a lease or a switch may have started since the check above: then it is not idle
                    if self._inflight > 0 or self._switching or self._wanted:
                        continue
                    self._switching = True
                _LLAMA_LOG.info("llama.cpp: idle for %.0fs ≥ %.0fs limit — unloading",
                                idle_for, idle_limit)
                try:
                    await self.stop()
                except Exception as exc:
                    _LLAMA_LOG.warning("idle unload failed: %s", exc)
                finally:
                    async with self._cond:
                        self._switching = False
                        self._cond.notify_all()
                return  # next request will re-spawn

    # ── Internal spawn / readiness / stop ────────────────────────────

    def _is_cpu_only_spawn(self, model_name: str, extra_ov: Optional[dict[str, Any]] = None) -> bool:
        ov = extra_ov if extra_ov is not None else self._spawn_overrides.get(model_name)
        mcfg = {**cfg.model_cfg(model_name), **(ov or {})}
        dev = str(mcfg.get("device") or "").strip().lower()
        ngl = cfg.as_int(mcfg.get("n_gpu_layers"), -1) if "n_gpu_layers" in mcfg and mcfg.get("n_gpu_layers") not in (None, "") else -1
        return dev == "none" or ngl == 0

    async def _spawn_with_retry(self, model_name: str) -> None:
        """Spawn; with an automatic MoE cache size, start again with a smaller cache when the server ran out of GPU memory."""
        from llamacpp import auto_cache
        scale = 1.0
        extra_ov = self._spawn_overrides.get(model_name)
        cpu_only = self._is_cpu_only_spawn(model_name, extra_ov)
        for attempt in range(4):
            self._raise_if_closed()
            if not cpu_only:
                await self._refuse_if_gpu_held()
            self._spawn_logged = False
            self._planned_mib = None
            try:
                await self._spawn_locked(model_name, scale)
                return
            except RuntimeError as exc:
                # a retry only helps when this attempt really started a server with a planned cache that a smaller one would change;
                # every extra near-OOM load is a risk on a machine that crashes when the GPU memory runs full
                if (cpu_only or attempt >= 3 or not auto_cache.enabled(model_name) or not self._spawn_logged
                        or not self._planned_mib or not auto_cache.log_says_oom(cfg.log_file())):
                    raise
                nxt = await asyncio.get_running_loop().run_in_executor(None, auto_cache.plan, model_name, scale*0.8)
                key = auto_cache.target_key(model_name)
                if nxt is None or int(nxt.get(key) or 0) >= self._planned_mib:
                    raise
                scale *= 0.8
                _LLAMA_LOG.warning("llama.cpp: '%s' ran out of GPU memory (%s), trying again with a cache %d%% of the planned size",
                                   model_name, exc, int(scale*100))
                await self._stop_locked()

    async def _spawn_locked(self, model_name: str, cache_scale: float = 1.0) -> None:
        extra_ov = self._spawn_overrides.get(model_name)
        cpu_only = self._is_cpu_only_spawn(model_name, extra_ov)

        # Refuse to start into too little VRAM unless running strictly in CPU RAM mode.
        min_free = 0 if cpu_only else cfg.min_free_vram_mib()
        if min_free > 0:
            short = await asyncio.get_running_loop().run_in_executor(
                None, _free_vram_short, min_free)
            if short:
                _LLAMA_LOG.error("llama.cpp: not spawning '%s': %s", model_name, short)
                raise RuntimeError(
                    f"llama-server not started for '{model_name}': {short}. Free GPU memory "
                    f"or lower llamacpp.min_free_vram_mib."
                )

        overrides: Optional[dict[str, Any]] = None
        from llamacpp import auto_cache
        if not cpu_only and not (extra_ov and extra_ov.get("moe_hybrid") is False) and auto_cache.enabled(model_name):
            overrides = await asyncio.get_running_loop().run_in_executor(None, auto_cache.plan, model_name, cache_scale)
        if extra_ov:
            overrides = {**(overrides or {}), **extra_ov}
        key = auto_cache.target_key(model_name)
        self._planned_mib = int(overrides[key]) if (not cpu_only and overrides and overrides.get(key)) else None
        want_live_weights = bool(overrides and overrides.get("live_weights")) or cfg.live_weights_enabled(model_name)
        if want_live_weights:
            import secrets
            overrides = dict(overrides or {})
            overrides["live_weights"] = True
            tok = str(overrides.get("live_weights_token") or cfg.live_weights_token(model_name) or "").strip()
            if not tok:
                tok = secrets.token_hex(24)
                overrides["live_weights_token"] = tok
            self._live_weights_token = tok
        else:
            self._live_weights_token = ""
        argv = build_argv(model_name, overrides)
        binary = argv[0]
        resolved_binary = shutil.which(binary) or binary
        argv[0] = resolved_binary

        ceiling = 0 if cpu_only else cfg.vram_ceiling_mib()
        if ceiling > 0 and cfg.preflight_vram():
            from llamacpp import preflight, vram
            loop = asyncio.get_running_loop()
            plan = await loop.run_in_executor(None, preflight.planned_mib, list(argv), cfg.spawn_env(model_name))
            if plan is None:
                _LLAMA_LOG.warning("llama.cpp: preflight memory plan for '%s' could not be read, starting without the check", model_name)
            else:
                base = (await loop.run_in_executor(None, vram.used_vram_mib)) or 0
                overhead = cfg.preflight_overhead_mib()
                needed = plan["total"] + overhead + base
                # a peak measured on an earlier run of this setup beats the plan (a draft / MTP context uses more than planned)
                measured = auto_cache.measured_other_mib(model_name) if self._planned_mib else None
                if measured and measured + self._planned_mib + base > needed:
                    _LLAMA_LOG.info("llama.cpp: '%s' measured %d MiB besides its %d MiB of expert slots on an earlier run: %d MiB, above the plan",
                                    model_name, measured, self._planned_mib, measured + self._planned_mib + base)
                    needed = measured + self._planned_mib + base
                _LLAMA_LOG.info("llama.cpp: '%s' plans %d MiB of GPU memory (model, KV of every slot and compute buffers %d, draft context %d, vision projector %d), "
                                "CUDA runtime %d, other programs %d: %d MiB of the %d MiB ceiling",
                                model_name, plan["total"], plan["target"], plan["draft"], plan["mmproj"], overhead, base, needed, ceiling)
                if needed > ceiling:
                    raise RuntimeError(
                        f"llama-server not started for '{model_name}': it plans {plan['total']} MiB of GPU memory (model, KV cache of every slot and compute buffers "
                        f"{plan['target']} MiB, draft / MTP context {plan['draft']} MiB, vision projector {plan['mmproj']} MiB), the CUDA runtime needs about {overhead} MiB "
                        f"and other programs already use {base} MiB: {needed} MiB, above llamacpp.vram_ceiling_mib ({ceiling} MiB). Lower the context "
                        f"(ctx_size), the number of parallel slots, the micro-batch (ubatch_size) or the draft depth, or raise the ceiling.")

        log_path = cfg.log_file()
        self._log_fp = open(log_path, "ab", buffering=0)
        self._log_fp.write(
            f"\n\n===== telecode: spawning llama-server for '{model_name}' =====\n"
            .encode()
        )
        self._log_fp.write(f"argv: {describe(model_name, overrides)}\n".encode())
        # Extra environment (llamacpp.env, then the model's own env on top), rebuilt
        # for the model being started. Names only in the log; values may be paths.
        child_env = cfg.spawn_env(model_name)
        if child_env is not None:
            self._log_fp.write(
                f"env: {', '.join(sorted(cfg.extra_env(model_name)))}\n".encode())
        self._log_fp.flush()
        self._spawn_logged = True

        _LLAMA_LOG.info("llama.cpp: spawning '%s' on %s:%d",
                        model_name, cfg.host(), cfg.port())
        _LLAMA_LOG.info("llama.cpp: argv: %s", describe(model_name, overrides))

        # If a previous telecode crashed before its Job Object could tear
        # down llama-server (or the Job binding failed), an orphan may still
        # hold our port — llama-server would then die on bind. Sweep it.
        try:
            sweep_port(cfg.port(), ("llama-server", "llama_server", "llama.cpp"))
        except Exception as exc:
            _LLAMA_LOG.debug("port sweep skipped: %s", exc)

        creation = 0
        if sys.platform == "win32":
            creation = subprocess.CREATE_NO_WINDOW

        log_pos = self._log_fp.tell()  # this start's own lines begin here (record_load parses them)
        t_spawn = time.monotonic()
        try:
            self._proc = subprocess.Popen(
                argv,
                stdout=self._log_fp,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                creationflags=creation,
                env=child_env,
            )
        except FileNotFoundError as exc:
            self._log_fp.close()
            self._log_fp = None
            raise RuntimeError(
                f"llama.cpp binary not found: {binary}. Set llamacpp.binary "
                f"in settings.json to the absolute path."
            ) from exc

        _apply_win_process_tuning(self._proc.pid)
        if not cpu_only:
            self._ensure_vram_guard()

        # Bind to the shared kill-on-close Job so the OS kills llama-server
        # if THIS Python process dies unexpectedly. No-op on non-Windows.
        if bind_to_lifetime_job(self._proc.pid, proc=self._proc):
            _LLAMA_LOG.info("llama.cpp: pid %d bound to lifetime job", self._proc.pid)

        self._active_model = model_name

        try:
            await self._wait_ready()
        except Exception:
            await self._stop_locked()
            raise

        await self._apply_lora_scales_post_ready(model_name, overrides)
        self._record_load(model_name, log_pos, time.monotonic() - t_spawn)

        # A fresh process may be a different binary — a patched build installed
        # over the release, or a release update that replaced one. Capability
        # answers are probed from the running server, so they must not survive
        # a respawn; a stale "unsupported" would silently keep the proxy on the
        # slow tool path until telecode restarted.
        try:
            from proxy import llama_caps
            llama_caps.invalidate()
        except Exception as exc:
            _LLAMA_LOG.debug("llama_caps.invalidate failed: %s", exc)
        _server_changed()

        _LLAMA_LOG.info("llama.cpp: '%s' ready (pid %d)", model_name, self._proc.pid)
        self._ensure_ram_floor()

    async def _apply_lora_scales_post_ready(self, model_name: str, overrides: dict | None) -> None:
        from llamacpp import telelab_catalog
        mcfg = dict(cfg.model_cfg(model_name))
        if overrides:
            mcfg.update(overrides)
            if ("lora" in overrides or "path" in overrides) and "telelab_stack" not in overrides:
                mcfg.pop("telelab_stack", None)
        stack_ov, scales = telelab_catalog.resolve_stack_overrides(mcfg)
        if stack_ov:
            mcfg.update(stack_ov)
        if mcfg.get("lora_init_without_apply") or not scales:
            return
        if all(abs(sc - 1.0) <= 1e-6 for _, sc in scales):
            return
        payload = [{"id": idx, "scale": sc} for idx, sc in scales]
        url = f"{cfg.upstream_url()}/lora-adapters"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status >= 400:
                        _LLAMA_LOG.debug("llama.cpp: POST /lora-adapters returned HTTP %d", r.status)
        except Exception as exc:
            _LLAMA_LOG.debug("llama.cpp: initial LoRA scale apply failed: %s", exc)

    def _record_load(self, model_name: str, log_pos: int, ready_s: float) -> None:
        """Keep what this load achieved (data/load-bench.json, shown on the tray's model page) and log it."""
        try:
            from llamacpp import load_bench
            with open(cfg.log_file(), "rb") as f:
                f.seek(log_pos)
                text = f.read().decode("utf-8", "replace")
            rec = load_bench.record_load(model_name, ready_s, text)
            reads = (f" (weights {rec['read_gib']} GiB read at {rec['mib_s']} MiB/s, {rec['readers']} readers"
                     f"{' x ' + str(rec['chunk_mb']) + ' MiB' if rec.get('chunk_mb') else ''})") if rec.get("read_gib") else ""
            _LLAMA_LOG.info("llama.cpp: '%s' ready in %.1f s%s", model_name, ready_s, reads)
        except Exception as exc:  # noqa: BLE001 — a statistic, never a reason to fail a load
            _LLAMA_LOG.debug("llama.cpp: load record failed: %s", exc)

    async def _wait_ready(self) -> None:
        deadline = asyncio.get_event_loop().time() + cfg.ready_timeout_sec()
        url = f"{cfg.upstream_url()}/health"
        last_err: Exception | None = None

        async with aiohttp.ClientSession() as session:
            while asyncio.get_event_loop().time() < deadline:
                self._raise_if_closed()   # Telecode quits: a load must not hold up the rest of the shutdown
                if self._proc is None or self._proc.poll() is not None:
                    raise RuntimeError(
                        f"llama-server exited during startup "
                        f"(code {self._proc.returncode if self._proc else '?'}); "
                        f"see {cfg.log_file()}"
                    )
                try:
                    async with session.get(
                        url, timeout=aiohttp.ClientTimeout(total=2)
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            status = (data or {}).get("status", "")
                            if status == "ok":
                                # Guard against an orphan answering on our
                                # port. When the OS says our child owns the
                                # listening socket, that is the answer; else
                                # re-poll after a short stabilization window:
                                # if our child died, the probe was hitting
                                # someone else.
                                if self._proc is not None and _listener_pid(cfg.port()) == self._proc.pid:
                                    return
                                await asyncio.sleep(1.0)
                                if self._proc is None or self._proc.poll() is not None:
                                    raise RuntimeError(
                                        f"llama-server died right after /health=ok "
                                        f"(code {self._proc.returncode if self._proc else '?'}); "
                                        f"another process on port {cfg.port()}? "
                                        f"see {cfg.log_file()}"
                                    )
                                return
                        elif resp.status == 503:
                            pass  # still loading
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_err = exc

                await asyncio.sleep(0.25)  # a load is ~5-15 s now: a 1 s poll added up to a second to every start

        raise RuntimeError(
            f"llama-server did not become ready within {cfg.ready_timeout_sec()}s "
            f"(last error: {last_err}); see {cfg.log_file()}"
        )

    async def _save_conversations(self, model: str, timeout: float = 20.0) -> None:
        """Before a planned stop: the server is killed, not shut down, and what its slots hold would be lost. The patched
        build writes it to LMCache's disk tier on request; a build without the route answers 404. Never fails the stop."""
        conf = {**(cfg.app_config.get_nested("llamacpp", {}) or {}), **cfg.model_cfg(model)}
        if not model or not conf.get("lmcache") or not conf.get("lmcache_disk"):
            return
        key = cfg.api_key()
        t0 = time.time()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout, connect=1.0)) as session:
                async with session.post(f"{cfg.upstream_url()}/lmcache/flush", json={},
                                        headers={"Authorization": f"Bearer {key}"} if key else {}) as resp:
                    if resp.status == 200:
                        d = await resp.json()
                        _LLAMA_LOG.info("llama.cpp: conversations saved before the stop in %.1fs (%s from slots, all on disk: %s)",
                                        time.time() - t0, d.get("saved"), d.get("written"))
        except Exception as exc:  # noqa: BLE001
            _LLAMA_LOG.warning("llama.cpp: conversations not saved before the stop: %s", str(exc) or type(exc).__name__)

    async def _stop_locked(self, save: bool = False) -> None:
        """save: a planned stop of a healthy server, its conversations go to disk first."""
        if save and self.alive():
            self._saving = True
            try:
                await self._save_conversations(self._active_model)
            finally:
                self._saving = False  # no await from here to `_proc = None`: no request can start on the old server
        proc = self._proc
        self._proc = None
        self._active_model = ""
        self._active_placement = ""
        self._live_weights_token = ""
        self._spawn_overrides.clear()
        _keep_awake(False)

        if proc is None:
            if self._log_fp:
                try:
                    self._log_fp.close()
                except OSError:
                    pass
                self._log_fp = None
            return

        _server_changed()
        from llamacpp import ram, vram
        loop = asyncio.get_running_loop()
        used_before: Optional[int] = None
        pids_before: Optional[set[int]] = None
        ram_held: Optional[int] = None
        ram_before: Optional[int] = None
        if proc.poll() is None:
            used_before = await loop.run_in_executor(None, vram.used_vram_mib)
            pids_before = await loop.run_in_executor(None, vram.compute_app_pids)
            ram_held = ram.process_mib(proc.pid)
            ram_before = ram.available_mib()

            # Windows: nothing graceful reaches llama-server. It runs without a window (CREATE_NO_WINDOW), so
            # taskkill without /F has no window to close, and it ignores CTRL_BREAK; even a CTRL_C delivered to
            # its console did not end it within 8 s (measured 2026-11-09). The graceful step only waited 4 s
            # before the kill that always followed, so go straight to it (exit + VRAM free in ~1.2 s).
            if sys.platform != "win32":
                kill_process_tree(proc.pid, force=False)
                for _ in range(40):  # 40 * 0.1s = 4s
                    if proc.poll() is not None:
                        break
                    await asyncio.sleep(0.1)

            if proc.poll() is None:
                if not kill_process_tree(proc.pid, force=True):
                    # taskkill itself can time out on a machine under load (2026-12-17: 5 s, then the server held
                    # the GPU for 8 min); end our own child directly
                    _terminate_child(proc)
                try:
                    await loop.run_in_executor(None, proc.wait, 2)
                except subprocess.TimeoutExpired:
                    pass

        # A process that already died (crash, VRAM guard) may still be releasing its GPU memory: check it too.
        # The drop is required only when the server was seen holding the GPU (or the list could not tell).
        need_drop = used_before is not None and (not pids_before or proc.pid in pids_before)
        released, freed = await self._confirm_unloaded(proc, used_before, need_drop)
        if released:
            self._held_proc = None
            freed_txt = f"{freed} MiB" if freed is not None else "unknown"
            # the weights are read unbuffered (patched build), so the process's own memory is all the RAM a model holds
            ram_txt, ram_still_held = ram.describe_release(ram_held, ram_before, ram.available_mib())
            line = f"===== llama-server unloaded (VRAM freed: {freed_txt}, {ram_txt}) ====="
            _LLAMA_LOG.info("llama.cpp: %s", line)
            if ram_still_held:
                _LLAMA_LOG.warning("llama.cpp: available RAM rose by less than half of what llama-server held (%s); "
                                   "another program may have taken it, or the memory is still being released", ram_txt)
        else:
            self._held_proc = proc
            line = (f"===== llama-server (pid {proc.pid}) stopped but still holds the GPU after "
                    f"{cfg.unload_confirm_timeout_sec():.0f}s; no new server will start until it is released =====")
            _LLAMA_LOG.error("llama.cpp: %s", line)

        if self._log_fp:
            try:
                self._log_fp.write(f"{line}\n".encode())
                self._log_fp.close()
            except OSError:
                pass
            self._log_fp = None

    async def _gpu_released(self, proc: subprocess.Popen, used_before: Optional[int],
                            need_drop: bool) -> tuple[bool, Optional[int]]:
        """(released, freed MiB): the process has exited, nvidia-smi no longer lists its pid, and (when
        `need_drop`) the GPU memory in use has fallen below `used_before`. Unreadable nvidia-smi = not checked."""
        from llamacpp import vram
        if proc.poll() is None:
            return False, None
        loop = asyncio.get_running_loop()
        pids = await loop.run_in_executor(None, vram.compute_app_pids)
        if pids is not None and proc.pid in pids:
            return False, None
        used = await loop.run_in_executor(None, vram.used_vram_mib)
        freed = used_before - used if used_before is not None and used is not None else None
        if need_drop and used is not None and used >= used_before and used > 0:
            return False, freed
        return True, freed

    async def _confirm_unloaded(self, proc: subprocess.Popen, used_before: Optional[int],
                                need_drop: bool) -> tuple[bool, Optional[int]]:
        deadline = time.monotonic() + cfg.unload_confirm_timeout_sec()
        while True:
            released, freed = await self._gpu_released(proc, used_before, need_drop)
            if released or time.monotonic() >= deadline:
                return released, freed
            await asyncio.sleep(0.1)  # readings are NVML calls (well under 1 ms), not nvidia-smi runs

    async def _refuse_if_gpu_held(self) -> None:
        """Never start a server while a stopped one still holds the GPU: two models at once can crash the machine."""
        proc = self._held_proc
        if proc is None:
            return
        if proc.poll() is None:
            # still our child and still running: a kill that failed earlier gets another try before refusing
            _terminate_child(proc)
            try:
                await asyncio.get_running_loop().run_in_executor(None, proc.wait, 5)
            except subprocess.TimeoutExpired:
                pass
        released, _ = await self._gpu_released(proc, None, False)
        if released:
            self._held_proc = None
            return
        msg = (f"the previous llama-server (pid {proc.pid}) has not released the GPU "
               f"{'(process still running)' if proc.poll() is None else '(nvidia-smi still lists it)'}; "
               f"not starting a new one. Wait for it to exit, or end it in Task Manager.")
        _LLAMA_LOG.error("llama.cpp: %s", msg)
        raise ModelLoadError(msg)


# ── Module-level singleton ───────────────────────────────────────────

_SUPERVISOR: LlamaSupervisor | None = None


async def get_supervisor() -> LlamaSupervisor:
    """Get or create the global supervisor. Does not start a model yet —
    call `ensure_model` or `start_default` after."""
    global _SUPERVISOR
    if _SUPERVISOR is None:
        _SUPERVISOR = LlamaSupervisor()
    return _SUPERVISOR


async def shutdown_supervisor() -> None:
    """Telecode quits. The closed supervisor stays in place, so a late request cannot create a new one and load a model."""
    if _SUPERVISOR is not None:
        await _SUPERVISOR.close()


def supervisor_saving() -> bool:
    """Is a planned stop writing the conversations to disk right now? (any thread)"""
    return _SUPERVISOR is not None and _SUPERVISOR.saving()
