"""GreenLLM / PALS-inspired event-driven NVML phase DVFS controller and cached GPU health telemetry.

No background polling threads: phase transitions run strictly on request arrival / first-token / finish events,
and thermal/clock telemetry reads are cached to prevent NVML overhead.
"""
from __future__ import annotations

import ctypes
import logging
import threading
import time

log = logging.getLogger("telecode.llamacpp.dvfs")

_NVML_CLOCK_SM = 0
_NVML_TEMP_GPU = 0


class PhaseGovernor:
    """Adjust GPU SM clock ceiling across compute-bound prefill vs memory-bound decode phases."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_prefill = 0
        self._active_decode = 0
        self._phase = "idle"
        self._supported: bool | None = None
        self._locked = False

    def current_phase(self) -> str:
        with self._lock:
            return self._phase

    def _target_phase_locked(self) -> str:
        if self._active_prefill > 0:
            return "prefill"
        if self._active_decode > 0:
            return "decode"
        return "idle"

    def _decode_cap_mhz(self) -> int:
        try:
            import config as app_config
            return max(0, int(app_config.get_nested("llamacpp.dvfs_decode_max_mhz", 0) or 0))
        except Exception:
            return 0

    def _apply_phase(self, phase: str, decode_cap_mhz: int) -> None:
        # Unlock immediately whenever leaving pure decode or if feature is disabled.
        want_lock = phase == "decode" and decode_cap_mhz > 0
        if not want_lock and not self._locked:
            return
        if self._supported is False:
            return
        try:
            from llamacpp import vram
            lib, dev = vram._nvml_handle()
            if lib is None or dev is None:
                return
            if want_lock:
                fn = getattr(lib, "nvmlDeviceSetGpuLockedClocks", None)
                if fn is None:
                    self._supported = False
                    return
                if hasattr(ctypes, "_CFuncPtr") and isinstance(fn, ctypes._CFuncPtr):
                    fn.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
                    fn.restype = ctypes.c_int
                rc = fn(dev, ctypes.c_uint(0), ctypes.c_uint(decode_cap_mhz))
                if rc == 0:
                    self._supported = True
                    self._locked = True
                else:
                    self._supported = False
                    self._locked = False
                    log.info("dvfs: GPU clock cap unsupported/unprivileged on this driver (nvml rc=%s); disabling", rc)
            elif self._locked:
                fn = getattr(lib, "nvmlDeviceResetGpuLockedClocks", None)
                if fn is not None:
                    if hasattr(ctypes, "_CFuncPtr") and isinstance(fn, ctypes._CFuncPtr):
                        fn.argtypes = [ctypes.c_void_p]
                        fn.restype = ctypes.c_int
                    fn(dev)
                self._locked = False
        except Exception as exc:  # noqa: BLE001
            self._supported = False
            self._locked = False
            log.debug("dvfs: error adjusting clocks: %s", exc)

    def enter_prefill(self) -> None:
        with self._lock:
            self._active_prefill += 1
            new_phase = self._target_phase_locked()
            changed = new_phase != self._phase
            self._phase = new_phase
            cap = self._decode_cap_mhz()
        if changed:
            self._apply_phase(new_phase, cap)

    def prefill_to_decode(self) -> None:
        with self._lock:
            if self._active_prefill > 0:
                self._active_prefill -= 1
            self._active_decode += 1
            new_phase = self._target_phase_locked()
            changed = new_phase != self._phase
            self._phase = new_phase
            cap = self._decode_cap_mhz()
        if changed:
            self._apply_phase(new_phase, cap)

    def enter_decode(self) -> None:
        with self._lock:
            self._active_decode += 1
            new_phase = self._target_phase_locked()
            changed = new_phase != self._phase
            self._phase = new_phase
            cap = self._decode_cap_mhz()
        if changed:
            self._apply_phase(new_phase, cap)

    def leave(self, was_prefill: bool) -> None:
        with self._lock:
            if was_prefill:
                if self._active_prefill > 0:
                    self._active_prefill -= 1
            elif self._active_decode > 0:
                self._active_decode -= 1
            new_phase = self._target_phase_locked()
            changed = new_phase != self._phase
            self._phase = new_phase
            cap = self._decode_cap_mhz()
        if changed:
            self._apply_phase(new_phase, cap)


GOVERNOR = PhaseGovernor()

_HEALTH_LOCK = threading.Lock()
_HEALTH_TS = 0.0
_HEALTH_CACHE: dict[str, int | float] | None = None


def read_gpu_health(cache_sec: float = 2.0) -> dict[str, int | float] | None:
    """Rate-limited NVML read returning GPU temp (C), SM clock (MHz), and power (W)."""
    global _HEALTH_TS, _HEALTH_CACHE
    now = time.monotonic()
    with _HEALTH_LOCK:
        if _HEALTH_CACHE is not None and (now - _HEALTH_TS) < cache_sec:
            return dict(_HEALTH_CACHE)
    try:
        from llamacpp import vram
        lib, dev = vram._nvml_handle()
        if lib is None or dev is None:
            return None
        out: dict[str, int | float] = {}
        temp = ctypes.c_uint()
        if lib.nvmlDeviceGetTemperature(dev, _NVML_TEMP_GPU, ctypes.byref(temp)) == 0:
            out["temp_c"] = int(temp.value)
        clk = ctypes.c_uint()
        if lib.nvmlDeviceGetClockInfo(dev, _NVML_CLOCK_SM, ctypes.byref(clk)) == 0:
            out["sm_mhz"] = int(clk.value)
        mw = ctypes.c_uint()
        if hasattr(lib, "nvmlDeviceGetPowerUsage") and lib.nvmlDeviceGetPowerUsage(dev, ctypes.byref(mw)) == 0:
            out["power_w"] = round(mw.value / 1000.0, 1)
        if not out:
            return None
        with _HEALTH_LOCK:
            _HEALTH_TS = time.monotonic()
            _HEALTH_CACHE = dict(out)
        return out
    except Exception:
        return None
