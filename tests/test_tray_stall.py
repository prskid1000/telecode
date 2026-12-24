"""Tests for StallWatchdog modal suppression and tray UI deduplication."""
from __future__ import annotations

import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def test_stall_watchdog_skips_modal_loop_and_resumes():
    from PySide6.QtCore import QCoreApplication
    from tray.qt_stall import StallWatchdog

    app = QCoreApplication.instance() or QCoreApplication([])
    assert app is not None

    reported: list[tuple[float, str]] = []
    wd = StallWatchdog(interval_ms=40, threshold_ms=80, rate_limit_s=0.0, other_threads=False)
    try:
        wd.listeners.append(lambda s, st: reported.append((s, st)))

        # Native modal menu active: prolonged pause must not emit a false UI stall.
        wd.set_modal(True)
        time.sleep(0.18)
        wd._on_beat()
        assert reported == []

        # Closing modal resets the beat cleanly; a pause immediately after does not blame modal time.
        wd.set_modal(False)
        wd._on_beat()
        assert reported == []

        # Real non-modal stall above threshold still reports accurately.
        time.sleep(0.18)
        wd._on_beat()
        assert len(reported) == 1
        assert reported[0][0] >= 0.08
    finally:
        wd.stop()


def test_a_stall_of_the_whole_process_says_so():
    from PySide6.QtCore import QCoreApplication
    from tray.qt_stall import StallWatchdog

    app = QCoreApplication.instance() or QCoreApplication([])
    assert app is not None
    reported: list[str] = []
    wd = StallWatchdog(interval_ms=40, threshold_ms=80, rate_limit_s=0.0)
    try:
        wd.listeners.append(lambda s, st: reported.append(st))
        wd._stop.set()                      # the monitor thread gets no turn, as when another thread holds the GIL
        wd._thread.join(2)
        wd._beat = wd._monitor_at = time.monotonic() - 0.5
        wd._sample = None
        wd._on_beat()
        assert "whole process stood still" in reported[0] and "Other threads" in reported[0]
        wd._beat = wd._monitor_at = time.monotonic() - 0.7     # another length, still one line in the log per rate limit
        wd._on_beat()
        assert len(reported) == 2 and len(wd._last_logged) == 1
    finally:
        wd.stop()
