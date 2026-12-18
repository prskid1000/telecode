"""Tests for llamacpp.preflight and its interaction with llamacpp.auto_cache."""
from __future__ import annotations

import io
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from llamacpp import auto_cache, preflight, vram


class _FakeProc:
    def __init__(self, lines: list[str], stay_alive: bool = False):
        self.stdout = io.StringIO("".join(lines))
        self._stay_alive = stay_alive
        self.killed = False

    def poll(self):
        return None if self._stay_alive and not self.killed else 0

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


def test_preflight_allows_single_row_when_extra_model_measurement_fails(monkeypatch):
    """When dflash2 fails extra-model fitting, only 1 CUDA0 row is printed before loading weights."""
    sample_lines = [
        "CUDA0 (RTX 5070 Ti) | 12227 =  9564 + ( 7210 =  5000 +   100 +  2110) + 1942\n",
        "failed to measure the memory of the extra model, fitting without it: failed to create llama_context from model\n",
    ]
    fake_proc = _FakeProc(sample_lines, stay_alive=True)

    monkeypatch.setattr(vram, "used_vram_mib", lambda: 1500)
    monkeypatch.setattr(preflight.subprocess, "Popen", lambda *a, **kw: fake_proc)

    argv = ["llama-server.exe", "--model", "m.gguf", "--spec-type", "draft-dflash2", "--model-draft", "d.gguf"]
    plan = preflight.planned_mib_uncached(argv, timeout=2.0)

    assert plan == {"target": 7210, "draft": 0, "mmproj": 0, "total": 7210}
    assert fake_proc.killed is True


def test_preflight_load_guard_uses_delta_above_base_vram(monkeypatch):
    """Pre-existing GPU usage from other apps should not falsely trigger _LOAD_GUARD_MIB."""
    sample_lines = [
        "CUDA0 (RTX 5070 Ti) | 12227 =  9564 + ( 7210 =  5000 +   100 +  2110) + 1942\n",
    ]
    fake_proc = _FakeProc(sample_lines, stay_alive=False)

    # Even with 3500 MiB already used by desktop apps before spawn, delta=0 should not trip guard.
    monkeypatch.setattr(vram, "used_vram_mib", lambda: 3500)
    monkeypatch.setattr(preflight.subprocess, "Popen", lambda *a, **kw: fake_proc)

    argv = ["llama-server.exe", "--model", "m.gguf"]
    plan = preflight.planned_mib_uncached(argv, timeout=2.0)

    assert plan == {"target": 7210, "draft": 0, "mmproj": 0, "total": 7210}


def test_preflight_load_guard_stops_when_delta_exceeds_limit(monkeypatch):
    """If GPU usage jumps by > _LOAD_GUARD_MIB during preflight, abort cleanly."""
    fake_proc = _FakeProc(["loading tensors...\n"], stay_alive=True)
    readings = iter([1500, 1500 + preflight._LOAD_GUARD_MIB + 100])

    monkeypatch.setattr(vram, "used_vram_mib", lambda: next(readings, 5000))
    monkeypatch.setattr(preflight.subprocess, "Popen", lambda *a, **kw: fake_proc)

    argv = ["llama-server.exe", "--model", "m.gguf"]
    plan = preflight.planned_mib_uncached(argv, timeout=2.0)

    assert plan is None
    assert fake_proc.killed is True


def test_auto_cache_counts_draft_unplanned_when_extra_model_unmeasured(monkeypatch):
    """When preflight returns draft=0 for an argv that expects a draft model, unplanned still reserves draft margin."""
    monkeypatch.setattr(auto_cache.cfg, "preflight_vram", lambda: True)
    monkeypatch.setattr(auto_cache.cfg, "preflight_overhead_mib", lambda: 450)
    monkeypatch.setattr(auto_cache.cfg, "spawn_env", lambda m: {})
    monkeypatch.setattr(auto_cache, "_plan_gap_mib", lambda m: None)
    monkeypatch.setattr(auto_cache, "_lend", lambda m: True)
    monkeypatch.setattr(auto_cache, "_kv_host", lambda m: True)
    monkeypatch.setattr(
        "llamacpp.argv.build_argv",
        lambda m, ov=None: ["llama-server.exe", "--model", "m.gguf", "--spec-type", "draft-dflash2"],
    )
    monkeypatch.setattr(
        preflight,
        "planned_mib",
        lambda argv, env=None: {"target": 4000, "draft": 0, "mmproj": 0, "total": 4000},
    )

    out = auto_cache._fit_to_server_plan("m", "moe_hybrid_mib", 640, room=10000, cap=6144)
    # other = 4000 - 640 = 3360; need = 4000 + 450 + 256 + 256 = 4962 -> grows by (10000 - 4962) = 5038 -> 5678
    expected = 640 + (10000 - (4000 + 450 + auto_cache._DRAFT_UNPLANNED_MIB + auto_cache._CALIB_MARGIN_MIB))
    assert out == expected
