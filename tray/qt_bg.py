"""Run blocking work off the Qt thread — the one pattern the tray uses.

Nothing that can block (a subprocess, git, a binary's --help, nvidia-smi, a
GGUF header read, HTTP, a big file read, a wait on the bot loop) may run on
the Qt thread: the whole tray freezes while it does (tray/qt_stall.py logs
every stall that gets past 250 ms).

    run_in_bg(fn, on_done, key="…", owner=widget)

runs `fn()` on a worker thread and calls `on_done(result, error)` on the Qt
thread. `key` coalesces: while a job with that key is running, another
request does not start a second one — it is remembered and run once more
after the current one ends, so the last request always gets a fresh answer.
`owner`: a QObject; when it has been destroyed by the time the result lands,
`on_done` is skipped (a closed page never gets touched). Callers show a
placeholder ("checking…") until `on_done` runs and never touch widgets from
`fn`.

    BgValue(fn, ttl, key=…)  — a cached probe: .get() answers at once with the
    last value (or `default`) and refreshes in the background when stale.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
import traceback
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, Signal

log = logging.getLogger("telecode.tray.bg")


class _Dispatcher(QObject):
    deliver = Signal(object)


_DISPATCH: Optional[_Dispatcher] = None
_LOCK = threading.Lock()
_RUNNING: dict[str, dict] = {}      # key -> {"again": job | None}

# Long-lived workers fed by a queue. Starting a thread waits until the new
# thread holds the GIL once; with another thread busy in Python that wait
# alone was measured at 150-1800 ms on the Qt thread. Handing a job to a
# worker that already exists is a queue put.
_POOL_SIZE = 6
_POOL_Q: "queue.SimpleQueue" = None   # type: ignore[assignment]
_POOL_LOCK = threading.Lock()


def _pool_loop() -> None:
    while True:
        fn = _POOL_Q.get()
        try:
            fn()
        except RuntimeError as exc:
            # a card destroyed while its job ran: the job's late signal emit
            # has nobody to reach, which is fine
            if "has been deleted" in str(exc) or "already deleted" in str(exc):
                log.debug("tray bg worker: result for a destroyed widget dropped")
            else:
                log.exception("tray bg worker: job raised")
        except BaseException:          # a job never takes its worker down
            log.exception("tray bg worker: job raised")


def start_pool() -> None:
    """Start the workers (idempotent). Called when the tray window is built,
    before anything is busy, so even this never waits on a busy GIL."""
    global _POOL_Q
    with _POOL_LOCK:
        if _POOL_Q is not None:
            return
        _POOL_Q = queue.SimpleQueue()
        for i in range(_POOL_SIZE):
            threading.Thread(target=_pool_loop, name=f"tray-bg-{i}", daemon=True).start()


def submit(fn: Callable[[], Any]) -> None:
    """Fire-and-forget on a tray worker (no result delivery)."""
    start_pool()
    _POOL_Q.put(fn)


def _dispatcher() -> _Dispatcher:
    """Lives on the Qt thread (created on first use there); its queued signal
    is how a worker's result gets back onto the Qt thread."""
    global _DISPATCH
    if _DISPATCH is None:
        _DISPATCH = _Dispatcher()
        _DISPATCH.deliver.connect(lambda call: call())
    return _DISPATCH


def _alive(owner: Optional[QObject]) -> bool:
    if owner is None:
        return True
    try:
        owner.objectName()           # raises once the C++ side is gone
        return True
    except RuntimeError:
        return False


def run_in_bg(fn: Callable[[], Any], on_done: Optional[Callable[[Any, Optional[BaseException]], None]] = None,
              *, key: Optional[str] = None, owner: Optional[QObject] = None, name: str = "") -> bool:
    """Start `fn` on a worker thread. Returns False when it was coalesced into
    a job with the same key that is already running (it will run again once,
    with this request's callback, when that one ends)."""
    disp = _dispatcher()
    job = (fn, on_done, owner, name or key or getattr(fn, "__name__", "job"))
    if key is not None:
        with _LOCK:
            st = _RUNNING.get(key)
            if st is not None:
                st["again"] = job
                return False
            _RUNNING[key] = {"again": None}
    submit(lambda: _work(disp, job, key))
    return True


def _work(disp: _Dispatcher, job, key: Optional[str]) -> None:
    fn, on_done, owner, name = job
    t0 = time.monotonic()
    res, err = None, None
    try:
        res = fn()
    except BaseException as exc:      # delivered to on_done, never raised in the worker
        err = exc
        log.debug("tray bg job %s failed: %s\n%s", name, exc, traceback.format_exc())
    log.debug("tray bg job %s: %.0f ms", name, (time.monotonic() - t0) * 1000)

    def _deliver() -> None:
        try:
            if on_done is not None and _alive(owner):
                on_done(res, err)
        except RuntimeError:
            pass                        # a widget went away between the check and the call
        except Exception:
            log.exception("tray bg job %s: on_done failed", name)
        finally:
            if key is not None:
                with _LOCK:
                    st = _RUNNING.pop(key, None)
                again = st and st.get("again")
                if again:
                    run_in_bg(again[0], again[1], key=key, owner=again[2], name=again[3])
    try:
        disp.deliver.emit(_deliver)
    except RuntimeError:
        pass


def is_running(key: str) -> bool:
    """True while a keyed job runs — pollers check this instead of queueing reruns."""
    with _LOCK:
        return key in _RUNNING


class BgValue:
    """A slow value kept fresh in the background: `get()` never blocks."""

    def __init__(self, fn: Callable[[], Any], ttl: float, *, key: str, default: Any = None) -> None:
        self.fn, self.ttl, self.key = fn, ttl, key
        self.value = default
        self.at = 0.0
        self._busy = False
        self._listeners: list[Callable[[Any], None]] = []

    def on_update(self, cb: Callable[[Any], None]) -> None:
        self._listeners.append(cb)

    def get(self) -> Any:
        if not self.at or time.monotonic() - self.at >= self.ttl:     # never fetched, or stale
            self.refresh()
        return self.value

    def refresh(self) -> None:
        if self._busy:
            return
        self._busy = True

        def _done(res, err) -> None:
            self._busy = False
            self.at = time.monotonic()
            if err is None:
                self.value = res
                for cb in list(self._listeners):
                    try:
                        cb(res)
                    except RuntimeError:
                        self._listeners.remove(cb)
        run_in_bg(self.fn, _done, key=f"bgvalue:{self.key}")


# ── Building big widget trees without freezing ────────────────────────
#
# A page or a matrix with hundreds of rows costs a second or more of pure
# widget construction. A builder written as a generator `yield`s between
# cards / rows; `drive()` runs it in slices of `budget_ms` per event-loop
# turn, so the window keeps painting and answering in between.

_ACTIVE_DRIVES: set = set()


class Drive:
    def __init__(self, gen, owner: Optional[QObject], budget_ms: float,
                 on_done: Optional[Callable[[Any], None]]) -> None:
        self.gen, self.owner, self.budget = gen, owner, budget_ms / 1000.0
        self.on_done = on_done
        self.cancelled = False
        self.result: Any = None
        _ACTIVE_DRIVES.add(self)

    def cancel(self) -> None:
        self.cancelled = True
        _ACTIVE_DRIVES.discard(self)
        try:
            self.gen.close()
        except Exception:
            pass

    def _step(self) -> None:
        from PySide6.QtCore import QTimer
        if self.cancelled:
            return
        if not _alive(self.owner):
            self.cancel()
            return
        end = time.monotonic() + self.budget
        try:
            while time.monotonic() < end:
                next(self.gen)
        except StopIteration as stop:
            _ACTIVE_DRIVES.discard(self)
            self.result = stop.value
            if self.on_done is not None:
                try:
                    self.on_done(stop.value)
                except RuntimeError:
                    pass
            return
        except RuntimeError as exc:          # a widget the builder used went away
            log.debug("drive: builder stopped: %s", exc)
            self.cancel()
            return
        except Exception:
            log.exception("drive: builder failed")
            self.cancel()
            return
        QTimer.singleShot(0, self._step)


def drive(gen, *, owner: Optional[QObject] = None, budget_ms: float = 25,
          on_done: Optional[Callable[[Any], None]] = None, first_now: bool = True) -> Drive:
    """Run generator `gen` in time slices on the Qt thread (see above)."""
    d = Drive(gen, owner, budget_ms, on_done)
    if first_now:
        d._step()
    else:
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, d._step)
    return d


def building() -> bool:
    """True while any drive() is still filling something in (tests wait on it)."""
    return bool(_ACTIVE_DRIVES)
