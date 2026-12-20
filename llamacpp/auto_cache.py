"""Automatic size of the MoE expert cache (`llamacpp.models.<m>.moe_cache_auto`).

The cache is VRAM that must fit next to the dense weights, the KV cache and the compute buffers; guessing it wrong costs
a failed start (out of memory) or, on Windows, a model that spills into shared memory and runs several times slower.
So the size is worked out at every spawn from what is free right now, and the supervisor retries smaller when the
server runs out of memory anyway.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Optional

import config as app_config
from llamacpp import config as cfg
from llamacpp import gguf_info, vram

_LOG = logging.getLogger("telecode.llamacpp.auto_cache")

# what llama-server / ggml print when an allocation on the GPU fails
_OOM = re.compile(r"out of memory|failed to allocate|cudamalloc failed|unable to allocate|cuda error: .*memory|"
                  r"alloc_tensor_range", re.I)


def enabled(model_name: str) -> bool:
    m = cfg.model_cfg(model_name)
    return bool(m.get("moe_hybrid_auto") if m.get("moe_hybrid") else m.get("moe_cache_auto"))


def target_key(model_name: str) -> str:
    """The setting the plan sizes: the hybrid mode's slots or the MoE cache."""
    return "moe_hybrid_mib" if cfg.model_cfg(model_name).get("moe_hybrid") else "moe_cache_mib" 


def headroom_mib(model_name: str) -> int:
    try:
        return max(0, int(cfg.model_cfg(model_name).get("moe_cache_auto_headroom_mib", 1500) or 0))
    except (TypeError, ValueError):
        return 1500


# bytes per element of the KV cache types relative to f16
_KV_TYPE = {"f32": 2.0, "f16": 1.0, "bf16": 1.0, "q8_0": 0.53, "q5_1": 0.38, "q5_0": 0.34, "q4_1": 0.31, "q4_0": 0.28, "iq4_nl": 0.28}


def kv_factor(model_name: str) -> float:
    m = cfg.model_cfg(model_name)
    k = _KV_TYPE.get(str(m.get("cache_type_k") or "f16").lower(), 1.0)
    v = _KV_TYPE.get(str(m.get("cache_type_v") or "f16").lower(), 1.0)
    return (k + v)/2


def _free_mib() -> Optional[int]:
    """Free VRAM now; the previous model may still be releasing it, so read until the value stops rising
    (every 0.25 s, at most 1 s; the supervisor has normally confirmed the release already)."""
    best = vram.free_vram_mib()
    if best is None:
        return None
    for _ in range(4):
        time.sleep(0.25)
        v = vram.free_vram_mib()
        if v is None or v <= best:
            break
        best = v
    return best


def plan(model_name: str, scale: float = 1.0) -> Optional[dict]:
    """The settings to override for this spawn, e.g. {"moe_cache_mib": 4200}, or None to leave the config alone.

    scale < 1 is applied after an out-of-memory start. A configured moe_cache_mib above 0 is a ceiling."""
    mcfg = cfg.model_cfg(model_name)
    if not enabled(model_name):
        return None
    key = target_key(model_name)
    free = _free_mib()
    if free is None:
        _LOG.info("auto cache: free VRAM unknown (no nvidia-smi), using moe_cache_mib as configured")
        return None
    path = mcfg.get("path")
    if not path:
        return None
    # what other programs hold right now (the previous server is gone by the time a spawn plans)
    base = vram.used_vram_mib() or 0
    _BASE[model_name] = base
    # the most the whole server may take, CUDA runtime included: what the checks against a real plan or a measured peak use
    room = free
    # Respect vram_budget_mib and vram_ceiling_mib
    overhead = cfg.preflight_overhead_mib()
    ceiling = cfg.vram_ceiling_mib()
    budget = cfg.as_int(mcfg.get("vram_budget_mib"))
    limit = budget if budget > 0 else ceiling
    if limit > 0:
        free = min(free, max(0, limit - overhead))
        room = min(room, max(0, limit - base))  # both limits count the whole GPU
    # Windows: the per-process WDDM budget (shrinks as other apps take GPU memory)
    wddm = vram.wddm_budget_mib()
    if wddm:
        free = min(free, max(0, wddm - overhead))
        # The budget is a hint, not a CUDA limit: a no-model probe (2026-12-08, cudaMalloc and VMM) kept 11,543 MiB in VRAM
        # at full speed against a budget of 11,176, and 5 x 193k at 1M peaked 11,106 without paging. So a model's own
        # vram_budget_mib (a whole-GPU figure the user measured against) decides; without one the peak stays at the budget
        # (the margin is taken off the room later), the safety net for the unexplained 2026-11-24 paging (peak 11,330)
        if budget <= 0:
            room = min(room, wddm + _CALIB_MARGIN_MIB)

    headroom = headroom_mib(model_name)
    ubatch = cfg.as_int(mcfg.get("ubatch_size")) or cfg.as_int(app_config.get_nested("llamacpp.ubatch_size")) or 512
    parallel = cfg.as_int(mcfg.get("parallel")) or 1
    is_unified = bool(mcfg.get("kv_unified", True))
    extra_headroom = 0
    if ubatch >= 2048:
        extra_headroom += 500 if ubatch >= 4096 else 250
    if parallel > 1 and not is_unified:
        extra_headroom += (parallel - 1) * 350
    headroom += extra_headroom
    try:
        # the suggestion plans with 1500 MiB of headroom: shift the free memory so that it means the configured headroom
        # ctx_size 0 means the trained context for llama-server: plan the KV cache for that, not for 8192
        s = gguf_info.summarize(str(cfg.resolve_path(path)), ctx_size=cfg.effective_ctx_size(model_name),
                                free_vram_mib=free + 1500 - headroom, kv_factor=kv_factor(model_name), unset_ctx_is_trained=True)
    except Exception as exc:
        _LOG.warning("auto cache: cannot read %s: %s", path, exc)
        return None
    sg = s.get("suggested")
    if not sg:
        return None  # not a MoE model

    # memory left after the dense weights, the KV cache and the headroom (the suggestion keeps 70% of it for the cache)
    avail = float(sg["moe_cache_mib"]) / 0.7
    layers = s.get("expert_bytes_per_layer") or {}
    n_moe = len(layers) or int(s.get("n_layers") or 0)
    if n_moe:
        # experts of layers that are not offloaded sit on the GPU too
        # n_cpu_moe 0 or absent = no expert layer on the CPU (llama.cpp's meaning), so every layer's experts sit on the GPU
        try:
            n_cpu = n_moe if (mcfg.get("cpu_moe") or mcfg.get("moe_hybrid")) else max(0, min(n_moe, cfg.as_int(mcfg.get("n_cpu_moe"))))
        except (TypeError, ValueError):
            n_cpu = 0
        avail -= max(0, n_moe - n_cpu) * float(s["expert_bytes_total"]) / n_moe / (1 << 20)
    factor = 0.88 if mcfg.get("moe_hybrid") else 0.7
    mib = int(max(0.0, avail) * factor * max(0.05, min(1.0, scale)))
    cap = cfg.as_int(mcfg.get(key))
    if cap > 0:
        mib = min(mib, cap)
    measured = measured_other_mib(model_name)
    if measured:
        # what this setup really used besides the slots, measured on an earlier run: runtime and draft context included,
        # so it is held against the whole room, not against the room minus the runtime. It replaces the GGUF estimate
        # rather than capping it: that estimate knows nothing of lending / K/V in RAM and came out at half the real fit
        # (2026-12-08: 3,008 MiB against 6,136 measured to fit)
        mib = int(max(0, room - measured - _CALIB_MARGIN_MIB) * max(0.05, min(1.0, scale)))
        if cap > 0:
            mib = min(mib, cap)
    else:
        mib = _fit_to_server_plan(model_name, key, mib, room, cap)
    mib = (mib // 64) * 64
    if mib < 256:
        mib = 0
    _LOG.info("auto cache: %d MiB free, ctx %d, headroom %d, scale %.2f -> %s %d%s%s",
              free, sg["ctx_size"], headroom, scale, key, mib, f" (ceiling {cap})" if cap > 0 else "",
              f" (measured {measured} MiB besides the slots)" if measured else "")
    return {key: mib}


def _fit_to_server_plan(model_name: str, key: str, mib: int, room: int, cap: int = 0) -> int:
    """No measured peak yet: hold the size against llama-server's own memory plan of this command line (preflight, no
    weights loaded; it counts the draft / MTP context, which the GGUF estimate does not). The plan is linear in the slots.

    With moe_hybrid_lend the prompt compute buffer lies inside the slots, and with kv_host the K/V cache is in host
    memory; the GGUF estimate knows neither: there the plan may also raise the size up to the room (and the ceiling)."""
    if mib <= 0 or not cfg.preflight_vram():
        return mib
    try:
        import shutil
        from llamacpp import preflight
        from llamacpp.argv import build_argv
        argv = build_argv(model_name, {key: mib})
        argv[0] = shutil.which(argv[0]) or argv[0]
        p = preflight.planned_mib(argv, cfg.spawn_env(model_name))
    except Exception as exc:  # noqa: BLE001
        _LOG.debug("auto cache: no server plan: %s", exc)
        return mib
    if not p:
        return mib
    # what a run uses beyond the plan (runtime, draft context, allocator slack): the largest gap any measured setup of
    # this model showed, so a new context size or slot count starts from what the model really did, not from constants
    unplanned = cfg.preflight_overhead_mib() + (_DRAFT_UNPLANNED_MIB if (p.get("draft") or preflight._expects_draft(argv)) else 0)
    seen = _plan_gap_mib(model_name)
    if seen is not None:
        unplanned = max(unplanned, seen)
    _PLAN_OTHER[model_name] = int(p["total"]) - mib
    need = p["total"] + unplanned + _CALIB_MARGIN_MIB
    if need <= room:
        if _lend(model_name) or _kv_host(model_name):
            grown = mib + (room - need)
            if cap > 0:
                grown = min(grown, cap)
            if grown > mib:
                _LOG.info("auto cache: the server plans %d MiB, %d MiB under the room: slots %d -> %d",
                          p["total"], room - need, mib, grown)
            return grown
        return mib
    _LOG.info("auto cache: the server plans %d MiB (draft context %d), %d MiB over the room: slots %d -> %d",
              p["total"], p.get("draft") or 0, need - room, mib, max(0, mib - (need - room)))
    return max(0, mib - (need - room))


def log_says_oom(log_path: str, tail_bytes: int = 96 * 1024) -> bool:
    """Whether the end of llama.log looks like a failed GPU allocation."""
    try:
        p = Path(log_path)
        with p.open("rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_bytes))
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    # only the last spawn: the log is appended to across spawns
    marker = text.rfind("===== telecode: spawning llama-server")
    if marker >= 0:
        text = text[marker:]
    return bool(_OOM.search(text))


# ---- measured calibration --------------------------------------------------------------------------------------------
# The GGUF-based plan underestimates what a model needs besides its slots (measured on the 35B at 200k: ~1.5 GB low), so
# the supervisor records peak used VRAM minus the slot memory of every run, per model and setup (context, ubatch, slots),
# and plan() keeps the slots below free - that measured figure - a margin. Kept as the maximum seen: one prompt that
# ran a big batch sets it. data/moe-auto-calib.json; delete an entry to measure again.
_CALIB_MARGIN_MIB = 256
# A draft / MTP context used more than the server planned for it (Qwen4-35B, MTP depth 2, 2026-12-04: peak 315-423 MiB over
# plan + runtime, against 110 MiB without a draft context, which the margin covers). Only until a peak is measured.
_DRAFT_UNPLANNED_MIB = 256
# used VRAM of other programs when plan() last ran, per model: taken out of the recorded peak
_BASE: dict = {}
# the server's plan besides the slots, per model, when the slots were sized from the plan: stored with the peak, so the
# gap between plan and peak is known for the next setup that has no peak of its own
_PLAN_OTHER: dict = {}


def _calib_path() -> Path:
    return Path(cfg.resolve_path("./data/moe-auto-calib.json"))


def _lend(model_name: str) -> bool:
    m = cfg.model_cfg(model_name)
    return bool(m.get("moe_hybrid") and m.get("moe_hybrid_lend"))


def _kv_host(model_name: str) -> bool:
    return bool(cfg.model_cfg(model_name).get("kv_host"))


def _calib_key(model_name: str) -> str:
    m = cfg.model_cfg(model_name)
    ub = cfg.as_int(m.get("ubatch_size")) or cfg.as_int(app_config.get_nested("llamacpp.ubatch_size")) or 512
    return f"{model_name}|ctx={cfg.effective_ctx_size(model_name)}|ub={ub}|np={cfg.as_int(m.get('parallel')) or 1}{_draft_sig(model_name)}{'|lend' if _lend(model_name) else ''}{'|kvhost' if _kv_host(model_name) else ''}{'|kvidx' if m.get('kv_index_unshared') else ''}{'|kvvram=' + str(m.get('kv_index_vram')) if m.get('kv_index_vram') not in (None, '', 'off', '0', 0) else ''}"


def _draft_sig(model_name: str) -> str:
    """A draft / MTP context is a different setup (its KV, hidden states and compute buffer): '' without one, so the
    n-gram-only entries keep their key."""
    try:
        from llamacpp import preflight
        from llamacpp.argv import build_argv
        argv = build_argv(model_name)
        if not preflight._expects_draft(argv):
            return ""
        val = lambda f: next((argv[i + 1] for i in range(len(argv) - 1) if argv[i] == f), "")  # noqa: E731
        types = "+".join(t.strip() for t in val("--spec-type").split(",") if t.strip().startswith("draft-")) or "model"
        return f"|draft={types}|dn={val('--spec-draft-n-max') or 0}|dub={val('--spec-draft-n-ubatch') or 0}"
    except Exception:  # noqa: BLE001
        return ""


def _calib_load() -> dict:
    import json
    try:
        return json.loads(_calib_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def measured_other_mib(model_name: str) -> Optional[int]:
    v = _calib_load().get(_calib_key(model_name))
    return int(v["other_mib"]) if isinstance(v, dict) and v.get("other_mib") else None


def _plan_gap_mib(model_name: str) -> Optional[int]:
    """Largest (measured memory besides the slots - planned memory besides the slots) over this model's entries."""
    gaps = [int(v["other_mib"]) - int(v["plan_other_mib"]) for k, v in _calib_load().items()
            if k.startswith(model_name + "|") and isinstance(v, dict) and v.get("other_mib") and v.get("plan_other_mib")]
    return max(gaps) if gaps else None


def record_peak(model_name: str, peak_used_mib: int, slots_mib: int, *, exact_pid: bool = False) -> None:
    """Called by the supervisor with a new peak of a running server; keeps the largest peak - slots per setup."""
    import json
    import os
    if not model_name or not enabled(model_name) or peak_used_mib <= 0 or slots_mib <= 0:
        return
    # When exact per-PID NVML memory is measured, external app VRAM is already excluded; otherwise subtract spawn base.
    base_mib = 0 if exact_pid else int(_BASE.get(model_name) or 0)
    other = peak_used_mib - slots_mib - base_mib
    if other <= 0:
        return
    data = _calib_load()
    key = _calib_key(model_name)
    old = data.get(key) if isinstance(data.get(key), dict) else {}
    if other <= int(old.get("other_mib") or 0):
        return
    data[key] = {"other_mib": other, "peak_mib": peak_used_mib, "slots_mib": slots_mib, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    plan_other = _PLAN_OTHER.get(model_name) or old.get("plan_other_mib")
    if plan_other:
        data[key]["plan_other_mib"] = int(plan_other)
    p = _calib_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:
        _LOG.debug("auto cache calibration: %s", exc)
