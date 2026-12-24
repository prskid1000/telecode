"""LlamaSupervisor model switching: drain before switch, one switch per batch,
starvation cap, and no spawn while the old server still holds the GPU.

No llama-server runs: `_spawn_locked` is replaced by a fake that installs a
FakeProc, `kill_process_tree` marks it exited, and nvidia-smi is a FakeGpu.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
from types import SimpleNamespace

import aiohttp.web
import pytest

import process
from llamacpp import auto_cache, vram
from process import LlamaSupervisor, ModelLoadError


class FakeProc:
    _next_pid = 40000

    def __init__(self) -> None:
        FakeProc._next_pid += 1
        self.pid = FakeProc._next_pid
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("llama-server", timeout)
        return self.returncode

    def kill(self):  # TerminateProcess: set by the fixture to model the GPU
        self.on_kill(self)


class FakeGpu:
    def __init__(self) -> None:
        self.base = 500
        self.held: dict[int, int] = {}       # pid -> MiB
        self.keep_after_kill: set[int] = set()

    def used(self) -> int:
        return self.base + sum(self.held.values())

    def pids(self) -> set[int]:
        return set(self.held)


@pytest.fixture
def sup(monkeypatch):
    t = SimpleNamespace(gpu=FakeGpu(), spawns=[], procs=[], order=[], fail=set(),
                        settings={"switch_max_wait_sec": 120.0, "unload_confirm_timeout_sec": 30.0})

    monkeypatch.setattr(process.cfg, "resolve_model", lambda n: n)
    monkeypatch.setattr(process.cfg, "switch_max_wait_sec", lambda: t.settings["switch_max_wait_sec"])
    monkeypatch.setattr(process.cfg, "unload_confirm_timeout_sec", lambda: t.settings["unload_confirm_timeout_sec"])
    monkeypatch.setattr(process.cfg, "idle_unload_sec", lambda: 0.0)
    monkeypatch.setattr(process.cfg, "watchdog_sec", lambda: 0.0)
    monkeypatch.setattr(process.cfg, "vram_ceiling_mib", lambda: 0)
    monkeypatch.setattr(process.cfg, "prevent_sleep", lambda: False)
    monkeypatch.setattr(process.llama_state, "save", lambda m: None)
    monkeypatch.setattr(auto_cache, "enabled", lambda m: False)
    monkeypatch.setattr(vram, "used_vram_mib", t.gpu.used)
    monkeypatch.setattr(vram, "compute_app_pids", t.gpu.pids)

    def fake_kill(pid, force=False, timeout=5.0):
        t.order.append(("kill", pid))
        if pid in t.taskkill_hangs:  # taskkill timed out: nothing happened
            return False
        for p in t.procs:
            if p.pid == pid:
                p.returncode = 1
        if pid not in t.gpu.keep_after_kill:
            t.gpu.held.pop(pid, None)
        return True

    monkeypatch.setattr(process, "kill_process_tree", fake_kill)

    def direct_kill(p):
        t.order.append(("terminate", p.pid))
        if p.pid in t.unkillable:
            return
        p.returncode = 1
        t.gpu.held.pop(p.pid, None)

    t.unkillable = set()
    t.taskkill_hangs = set()

    async def fake_spawn(self, model_name, cache_scale=1.0):
        t.spawns.append(model_name)
        await asyncio.sleep(0.05)  # a load takes a while
        if model_name in t.fail:
            raise RuntimeError(f"llama-server exited during startup ({model_name})")
        proc = FakeProc()
        proc.on_kill = direct_kill
        t.procs.append(proc)
        t.gpu.held[proc.pid] = 8000
        self._proc = proc
        self._active_model = model_name

    monkeypatch.setattr(LlamaSupervisor, "_spawn_locked", fake_spawn)

    s = LlamaSupervisor()
    s.t = t
    yield s


async def _hold(sup, model: str, release: asyncio.Event, tag: str) -> None:
    async with sup.use_model(model):
        sup.t.order.append(("start", tag, sup.active_model()))
        await release.wait()
        sup.t.order.append(("end", tag))


async def _until(pred, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def _started(sup, tag: str) -> bool:
    return any(e[0] == "start" and e[1] == tag for e in sup.t.order)


@pytest.mark.asyncio
async def test_switch_waits_for_inflight_requests(sup, caplog):
    await sup.ensure_model("A")
    old_pid = sup.t.procs[0].pid
    r1 = asyncio.Event()
    a1 = asyncio.create_task(_hold(sup, "A", r1, "a1"))
    await _until(lambda: sup.inflight_count() == 1)

    b = asyncio.create_task(sup.ensure_model("B"))
    await asyncio.sleep(0.3)
    assert not b.done()
    assert sup.t.spawns == ["A"]
    assert ("kill", old_pid) not in sup.t.order, "an in-flight request's server was killed"

    with caplog.at_level(logging.INFO, logger="telecode.llamacpp"):
        r1.set()
        assert await b == "B"
    await a1
    assert sup.t.spawns == ["A", "B"]
    assert sup.t.order.index(("end", "a1")) < sup.t.order.index(("kill", old_pid))
    assert "===== llama-server unloaded (VRAM freed: 8000 MiB, RAM freed: unknown) =====" in caplog.text


@pytest.mark.asyncio
async def test_same_model_requests_run_before_the_switch(sup):
    await sup.ensure_model("A")
    old_pid = sup.t.procs[0].pid
    r1, r2 = asyncio.Event(), asyncio.Event()
    a1 = asyncio.create_task(_hold(sup, "A", r1, "a1"))
    await _until(lambda: sup.inflight_count() == 1)
    b = asyncio.create_task(sup.ensure_model("B"))
    await asyncio.sleep(0.1)

    # a request for the loaded model, arriving while B waits, still starts on A
    a2 = asyncio.create_task(_hold(sup, "A", r2, "a2"))
    await _until(lambda: _started(sup, "a2"))
    assert ("start", "a2", "A") in sup.t.order

    r1.set()
    await asyncio.sleep(0.3)
    assert not b.done(), "switched while a2 was still in flight"
    r2.set()
    assert await b == "B"
    await asyncio.gather(a1, a2)
    assert sup.t.spawns == ["A", "B"]
    assert sup.t.order.index(("end", "a2")) < sup.t.order.index(("kill", old_pid))


@pytest.mark.asyncio
async def test_starvation_cap_stops_new_requests_for_the_loaded_model(sup):
    sup.t.settings["switch_max_wait_sec"] = 0.3
    await sup.ensure_model("A")
    r1, rb, r2 = asyncio.Event(), asyncio.Event(), asyncio.Event()
    a1 = asyncio.create_task(_hold(sup, "A", r1, "a1"))
    await _until(lambda: sup.inflight_count() == 1)
    b = asyncio.create_task(_hold(sup, "B", rb, "b"))
    await asyncio.sleep(0.5)  # past the cap

    a2 = asyncio.create_task(_hold(sup, "A", r2, "a2"))
    await asyncio.sleep(0.3)
    assert not _started(sup, "a2"), "a new A request started after the switch passed its max wait"
    assert sup.inflight_count() == 1

    r1.set()
    await _until(lambda: _started(sup, "b"))
    assert sup.t.spawns == ["A", "B"]
    assert not _started(sup, "a2")

    rb.set()
    await _until(lambda: _started(sup, "a2"))
    assert sup.t.spawns == ["A", "B", "A"]
    r2.set()
    await asyncio.gather(a1, b, a2)


@pytest.mark.asyncio
async def test_waiters_for_one_model_share_one_spawn(sup):
    # from nothing loaded
    assert await asyncio.gather(sup.ensure_model("A"), sup.ensure_model("A")) == ["A", "A"]
    assert sup.t.spawns == ["A"]

    # and as a switch away from a busy model
    r1, rb = asyncio.Event(), asyncio.Event()
    a1 = asyncio.create_task(_hold(sup, "A", r1, "a1"))
    await _until(lambda: sup.inflight_count() == 1)
    b1 = asyncio.create_task(sup.ensure_model("B"))
    b2 = asyncio.create_task(_hold(sup, "B", rb, "b2"))
    await asyncio.sleep(0.1)
    r1.set()
    assert await b1 == "B"
    await _until(lambda: _started(sup, "b2"))
    assert sup.t.spawns == ["A", "B"]
    rb.set()
    await asyncio.gather(a1, b2)


@pytest.mark.asyncio
async def test_failed_load_reaches_every_waiter_with_one_attempt(sup):
    sup.t.fail.add("C")
    results = await asyncio.gather(sup.ensure_model("C"), sup.ensure_model("C"), return_exceptions=True)
    assert all(isinstance(r, ModelLoadError) for r in results), results
    assert sup.t.spawns == ["C"]
    assert sup.inflight_count() == 0


@pytest.mark.asyncio
async def test_no_spawn_while_the_old_pid_holds_vram(sup, caplog):
    sup.t.settings["unload_confirm_timeout_sec"] = 0.3
    await sup.ensure_model("A")
    old_pid = sup.t.procs[0].pid
    sup.t.gpu.keep_after_kill.add(old_pid)  # exits, but nvidia-smi still lists it

    with caplog.at_level(logging.INFO, logger="telecode.llamacpp"):
        with pytest.raises(ModelLoadError, match="has not released the GPU"):
            await sup.ensure_model("B")
    assert sup.t.spawns == ["A"]
    assert "still holds the GPU" in caplog.text

    # still held: the next request refuses too, without spawning
    with pytest.raises(ModelLoadError, match="has not released the GPU"):
        await sup.ensure_model("B")
    assert sup.t.spawns == ["A"]

    # released: the load goes ahead
    sup.t.gpu.held.pop(old_pid)
    assert await sup.ensure_model("B") == "B"
    assert sup.t.spawns == ["A", "B"]


@pytest.mark.asyncio
async def test_hung_taskkill_falls_back_to_a_direct_kill(sup):
    # 2026-12-17: taskkill /F timed out after 5 s on a loaded machine and the server held the GPU for 8 min
    sup.t.settings["unload_confirm_timeout_sec"] = 0.5
    await sup.ensure_model("A")
    old_pid = sup.t.procs[0].pid
    sup.t.taskkill_hangs.add(old_pid)
    assert await sup.ensure_model("B") == "B"
    assert ("terminate", old_pid) in sup.t.order
    assert sup.t.spawns == ["A", "B"]


@pytest.mark.asyncio
async def test_refusal_retries_the_kill_of_a_still_running_server(sup):
    sup.t.settings["unload_confirm_timeout_sec"] = 0.5
    await sup.ensure_model("A")
    old_pid = sup.t.procs[0].pid
    sup.t.taskkill_hangs.add(old_pid)
    sup.t.unkillable.add(old_pid)
    with pytest.raises(ModelLoadError, match="process still running"):
        await sup.ensure_model("B")
    # the process can be ended now: the next request kills it again and loads
    sup.t.unkillable.discard(old_pid)
    assert await sup.ensure_model("B") == "B"
    assert sup.t.order.count(("terminate", old_pid)) >= 2
    assert sup.t.spawns == ["A", "B"]


@pytest.mark.asyncio
async def test_unload_waits_for_vram_to_drop(sup):
    sup.t.settings["unload_confirm_timeout_sec"] = 2.0
    await sup.ensure_model("A")
    old_pid = sup.t.procs[0].pid
    sup.t.gpu.keep_after_kill.add(old_pid)

    async def release_later():
        await asyncio.sleep(0.4)
        sup.t.gpu.held.pop(old_pid)

    releaser = asyncio.create_task(release_later())
    assert await sup.ensure_model("B") == "B"
    await releaser
    assert sup.t.spawns == ["A", "B"]
    assert old_pid not in sup.t.gpu.held


@pytest.mark.asyncio
async def test_cancelled_request_gives_its_lease_back(sup):
    await sup.ensure_model("A")
    never = asyncio.Event()
    a1 = asyncio.create_task(_hold(sup, "A", never, "a1"))
    await _until(lambda: sup.inflight_count() == 1)
    a1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a1
    assert sup.inflight_count() == 0
    assert await sup.ensure_model("B") == "B"


@pytest.mark.asyncio
async def test_run_exclusive_drains_unloads_and_holds_requests(sup):
    """The load benchmark's mode: in-flight requests finish first, the model is unloaded, a request arriving
    meanwhile waits until the job ends and then loads its model as usual."""
    import threading
    await sup.ensure_model("A")
    pid_a = sup.t.procs[0].pid
    r1 = asyncio.Event()
    a1 = asyncio.create_task(_hold(sup, "A", r1, "a1"))
    await _until(lambda: sup.inflight_count() == 1)

    job_started, job_go = threading.Event(), threading.Event()
    seen = {}

    def job(x):
        seen["alive_during_job"] = sup.alive()
        job_started.set()
        job_go.wait(5)
        return x * 2

    excl = asyncio.create_task(sup.run_exclusive(job, 21))
    await asyncio.sleep(0.2)
    assert not job_started.is_set(), "the job ran while a request was in flight"
    r1.set()
    await a1
    await _until(job_started.is_set)
    assert seen["alive_during_job"] is False and ("kill", pid_a) in sup.t.order

    b = asyncio.create_task(sup.ensure_model("B"))
    await asyncio.sleep(0.2)
    assert not b.done() and sup.t.spawns == ["A"], "a model was loaded during the job"
    job_go.set()
    assert await excl == 42
    assert await b == "B"
    assert sup.t.spawns == ["A", "B"]


@pytest.mark.asyncio
async def test_run_exclusive_gets_its_turn_under_steady_traffic(sup, monkeypatch):
    monkeypatch.setattr(process.cfg, "switch_max_wait_sec", lambda: 0.3)
    await sup.ensure_model("A")
    stop = asyncio.Event()

    async def agent(offset):
        await asyncio.sleep(offset)
        while not stop.is_set():
            async with sup.use_model("A"):
                await asyncio.sleep(0.1)

    agents = [asyncio.create_task(agent(0.03 * i)) for i in range(4)]   # some request is always in flight
    await asyncio.sleep(0.15)
    assert await asyncio.wait_for(sup.run_exclusive(lambda: 7), 5) == 7
    stop.set()
    await asyncio.wait_for(asyncio.gather(*agents), 5)                  # they go on afterwards
    assert not sup._exclusive_since and sup.inflight_count() == 0


@pytest.mark.asyncio
async def test_vram_guard_watches_a_server_started_during_its_kill(sup, monkeypatch):
    await sup.ensure_model("A")
    old = sup._proc
    monkeypatch.setattr(process.cfg, "vram_ceiling_mib", lambda: 1000)
    killed = []

    class New:
        pid = 999999
        def poll(self): return 1 if killed else None

    def kill(proc):
        if proc is old:
            old.returncode = 1
            sup._proc = New()                                           # the next request already started one
        else:
            killed.append(proc.pid)
    monkeypatch.setattr(process, "_terminate_child", kill)
    from llamacpp import vram
    monkeypatch.setattr(vram, "used_vram_mib", lambda: 8000)
    await asyncio.wait_for(sup._vram_guard_loop(), 10)
    assert killed == [999999]


@pytest.mark.asyncio
async def test_vram_guard_keeps_killing_until_the_server_is_gone(sup, monkeypatch):
    await sup.ensure_model("A")
    pid = sup.t.procs[0].pid
    sup.t.taskkill_hangs.add(pid)
    sup.t.unkillable.add(pid)
    monkeypatch.setattr(process.cfg, "vram_ceiling_mib", lambda: 1000)   # the fake server holds 8000
    guard = asyncio.create_task(sup._vram_guard_loop())
    while sup.t.order.count(("terminate", pid)) < 2:                     # the first kill did nothing: it tries again
        assert not guard.done()
        await asyncio.sleep(0.05)
    sup.t.unkillable.discard(pid)
    await asyncio.wait_for(guard, 10)
    assert sup.t.procs[0].poll() is not None


@pytest.mark.asyncio
async def test_watchdog_spares_a_server_that_recovered_during_the_snapshot(sup, monkeypatch):
    await sup.ensure_model("A")
    health = {"ok": False}

    async def handler(_req):
        return aiohttp.web.Response(status=200 if health["ok"] else 500)

    app = aiohttp.web.Application()
    app.router.add_get("/health", handler)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(process.cfg, "upstream_url", lambda: f"http://127.0.0.1:{port}")
    monkeypatch.setattr(process.cfg, "watchdog_sec", lambda: 0.01)
    snapshots = []

    async def snapshot(pid, when):
        snapshots.append(when)
        if when == "before the restart":
            health["ok"] = True
    monkeypatch.setattr(sup, "_log_stall_snapshot", snapshot)
    dog = asyncio.create_task(sup._watchdog_loop())
    try:
        while "before the restart" not in snapshots:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        assert sup.alive() and not dog.done()
    finally:
        dog.cancel()
        await asyncio.gather(dog, return_exceptions=True)
        await runner.cleanup()


@pytest.mark.asyncio
async def test_only_a_planned_stop_saves_the_conversations_first(sup, monkeypatch):
    order = sup.t.order

    async def save(model, timeout=20.0):
        order.append(("save", model))
    monkeypatch.setattr(sup, "_save_conversations", save)
    await sup.ensure_model("A")
    pid = sup.t.procs[0].pid
    await sup.ensure_model("B")
    assert order.index(("save", "A")) < order.index(("kill", pid))
    async with sup._lock:
        await sup._stop_locked()            # the watchdog's stop of a server that does not answer
    assert ("save", "B") not in order


@pytest.mark.asyncio
async def test_a_server_that_does_not_answer_never_blocks_the_stop(sup, monkeypatch):
    monkeypatch.setattr(process.cfg.app_config, "get_nested", lambda k, d=None: {"lmcache": True, "lmcache_disk": True} if k == "llamacpp" else d)
    monkeypatch.setattr(process.cfg, "model_cfg", lambda m: {})
    monkeypatch.setattr(process.cfg, "upstream_url", lambda: "http://127.0.0.1:9")
    monkeypatch.setattr(process.cfg, "api_key", lambda: "")
    await sup.ensure_model("A")
    await asyncio.wait_for(sup.stop(), 10)
    assert not sup.alive()


@pytest.mark.asyncio
async def test_a_request_during_the_save_of_a_stop_gets_a_fresh_server(sup, monkeypatch):
    saving, go = asyncio.Event(), asyncio.Event()

    async def save(model, timeout=20.0):
        saving.set()
        await go.wait()
    monkeypatch.setattr(sup, "_save_conversations", save)
    await sup.ensure_model("A")
    stop = asyncio.create_task(sup.stop())
    await saving.wait()
    assert sup.saving()

    async def request():
        async with sup.use_model("A"):
            return sup.alive(), sup._proc
    req = asyncio.create_task(request())
    await asyncio.sleep(0.1)
    assert not req.done() and sup._inflight == 0
    go.set()
    await stop
    alive, proc = await asyncio.wait_for(req, 10)
    assert alive and proc is not sup.t.procs[0] and not sup.saving()


@pytest.mark.asyncio
async def test_a_closed_supervisor_loads_nothing_again(sup):
    await sup.ensure_model("A")
    await sup.close()
    with pytest.raises(ModelLoadError):
        await asyncio.wait_for(sup.ensure_model("A"), 5)
    assert not sup.alive() and len(sup.t.procs) == 1


@pytest.mark.asyncio
async def test_quitting_during_a_switch_does_not_load_the_other_model(sup, monkeypatch):
    saving, go = asyncio.Event(), asyncio.Event()

    async def save(model, timeout=20.0):
        saving.set()
        await go.wait()
    monkeypatch.setattr(sup, "_save_conversations", save)
    await sup.ensure_model("A")
    req = asyncio.create_task(sup.ensure_model("B"))
    await saving.wait()
    close = asyncio.create_task(sup.close())
    await asyncio.sleep(0.05)
    go.set()
    await asyncio.wait_for(close, 5)
    with pytest.raises(ModelLoadError):
        await req
    assert not sup.alive() and sup.t.spawns == ["A"]


@pytest.mark.asyncio
async def test_an_exclusive_job_that_waited_does_not_start_after_the_quit(sup):
    release, ran = asyncio.Event(), []
    holder = asyncio.create_task(_hold(sup, "A", release, "a"))
    while not sup._inflight:
        await asyncio.sleep(0.01)
    job = asyncio.create_task(sup.run_exclusive(ran.append, 1))
    await asyncio.sleep(0.05)
    await sup.close()
    release.set()
    with pytest.raises(ModelLoadError):
        await asyncio.wait_for(job, 5)
    await holder
    assert ran == []


@pytest.mark.asyncio
async def test_a_load_under_way_ends_when_telecode_quits(sup, monkeypatch):
    monkeypatch.setattr(process.cfg, "ready_timeout_sec", lambda: 60.0)
    monkeypatch.setattr(process.cfg, "upstream_url", lambda: "http://127.0.0.1:9")
    sup._proc = FakeProc()
    wait = asyncio.create_task(sup._wait_ready())
    await asyncio.sleep(0.1)
    sup._closed = True
    with pytest.raises(ModelLoadError):
        await asyncio.wait_for(wait, 5)
    sup._proc = None
