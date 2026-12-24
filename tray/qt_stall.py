"""UI stall watchdog: logs where the Qt thread was when it stopped answering.

A QTimer on the Qt thread beats every `interval_ms`; a daemon thread checks
the beat. When the Qt thread has not beaten for `threshold_ms`, the monitor
samples that thread's stack (`sys._current_frames()`), and when the beat
comes back the stall is reported once, on the Qt thread: a WARNING in
telecode.log with the duration and the top frames, rate-limited to one line
per distinct stack per minute. Listeners (tests) get every stall.

Cheap by design: one timer tick per 100 ms and one dict lookup per monitor
pass. Nothing here may block — it exists to catch things that do.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
import traceback
from typing import Callable, Optional

from PySide6.QtCore import QObject, QTimer

log = logging.getLogger("telecode.tray.stall")

_INSTANCE: Optional["StallWatchdog"] = None


class StallWatchdog(QObject):
    def __init__(self, interval_ms: int = 100, threshold_ms: int = 250,
                 rate_limit_s: float = 60.0, depth: int = 14, other_threads: bool = True) -> None:
        super().__init__()
        self.interval = interval_ms / 1000.0
        self.threshold = threshold_ms / 1000.0
        self.rate_limit_s = rate_limit_s
        self.depth = depth
        # A Qt thread blocked in a plain acquire can mean another thread holds
        # the GIL: then the busy Python thread is the real culprit, so the
        # report lists what every other thread was running too (top frames).
        self.other_threads = other_threads
        self.listeners: list[Callable[[float, str], None]] = []
        self._qt_ident = threading.get_ident()
        self._beat = time.monotonic()
        self._sample: Optional[str] = None      # stack captured during the current stall
        self._monitor_at = self._beat           # when the monitor thread last ran
        self._lock = threading.Lock()
        self._modal_depth = 0
        self._last_logged: dict[str, float] = {}
        self._stop = threading.Event()
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._on_beat)
        self._timer.start()
        self._thread = threading.Thread(target=self._monitor, name="ui-stall-watchdog", daemon=True)
        self._thread.start()

    # ── Qt thread ───────────────────────────────────────────────────
    def set_modal(self, active: bool) -> None:
        """Pause beat/sampling while a native Win32 modal loop (e.g. tray menu popup) owns the UI thread."""
        now = time.monotonic()
        with self._lock:
            self._modal_depth = self._modal_depth + 1 if active else max(0, self._modal_depth - 1)
            self._beat = now
            self._sample = None

    def _on_beat(self) -> None:
        now = time.monotonic()
        with self._lock:
            if self._modal_depth > 0:
                self._beat = now
                self._sample = None
                return
            gap = now - self._beat
            self._beat = now
            stack, self._sample = self._sample, None
            monitor_late = now - self._monitor_at
        # the timer itself is late by up to one interval under normal load
        stall = gap - self.interval
        if stall < self.threshold:
            return
        if not stack:
            if monitor_late >= self.threshold / 2:
                # the monitor polls every 20 ms: it did not run either, so nothing on the Qt thread was slow
                stack = ("(the whole process stood still, the monitor thread too (%.0f ms): another thread held the GIL, or the "
                         "machine was overloaded)\n" % (monitor_late * 1000)) + self._others({self._qt_ident})
            else:
                stack = "(stack not captured: the stall ended before the monitor sampled it)"
        for cb in list(self.listeners):
            try:
                cb(stall, stack)
            except Exception:
                pass
        # one log line per distinct place on the Qt thread (the other threads'
        # frames vary from sample to sample and must not defeat the rate limit)
        own = stack.split("Other threads at that moment:")[0].strip()
        key = "\n".join(own.splitlines()[-2:]) if own else ""
        if own.startswith("(the whole process stood still"):
            key = "(whole process)"  # its text holds the measured time, different on every stall
        last = self._last_logged.get(key, 0.0)
        if now - last >= self.rate_limit_s:
            self._last_logged[key] = now
            # written by a worker: the log file's flush waited 2 s on a busy disk, on this (the Qt) thread
            ms = stall * 1000
            try:
                from tray.qt_bg import submit
                submit(lambda: log.warning("UI stall: the Qt thread was blocked for %.0f ms. Where it was:\n%s", ms, stack))
            except Exception:
                log.warning("UI stall: the Qt thread was blocked for %.0f ms. Where it was:\n%s", ms, stack)

    @staticmethod
    def _others(skip: set[int]) -> str:
        names = {t.ident: t.name for t in threading.enumerate()}
        others = []
        for ident, fr in sys._current_frames().items():
            if ident not in skip:
                others.append(f"  [{names.get(ident, ident)}]\n" + "".join("    " + l for l in traceback.format_stack(fr)[-2:]))
        return "Other threads at that moment:\n" + "\n".join(others) if others else ""

    # ── monitor thread ──────────────────────────────────────────────
    def _monitor(self) -> None:
        # Sample from half the threshold on and keep the latest sample, so even
        # a stall just over the threshold is reported with where it was.
        poll = max(0.01, min(0.02, self.threshold / 8))
        while not self._stop.wait(poll):
            with self._lock:
                self._monitor_at = time.monotonic()
                if self._modal_depth > 0:
                    continue
                late = self._monitor_at - self._beat - self.interval
            if late < self.threshold / 2:
                continue
            frame = sys._current_frames().get(self._qt_ident)
            if frame is None:
                continue
            stack = "".join(traceback.format_stack(frame)[-self.depth:])
            if self.other_threads:
                stack += self._others({self._qt_ident, threading.get_ident()})
            with self._lock:
                # only if the stall is still the same one
                if time.monotonic() - self._beat - self.interval >= self.threshold / 2:
                    self._sample = stack

    def stop(self) -> None:
        self._stop.set()
        self._timer.stop()


def install(**kw) -> StallWatchdog:
    """Start the watchdog once, on the Qt thread (call after QApplication exists)."""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = StallWatchdog(**kw)
        log.info("UI stall watchdog on (threshold %d ms)", int(_INSTANCE.threshold * 1000))
    return _INSTANCE


def set_modal(active: bool) -> None:
    """Notify the active watchdog (if installed) about a native modal UI loop."""
    if _INSTANCE is not None:
        _INSTANCE.set_modal(active)
