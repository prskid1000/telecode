"""AIOHTTP routes for the Telecode Model Lab & Live Weight Editor (`/api/lab/*`).

All mutating endpoints are guarded against foreign browser `Origin` headers
and proxy to llama-server's engine-native `--live-weights` endpoints using the
ephemeral `X-Telecode-Owner` token owned by `LlamaSupervisor`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

import config as app_config
from llamacpp import config as llama_cfg

log = logging.getLogger("telecode.proxy.api_lab")

_MUTATING = ("POST", "PUT", "PATCH", "DELETE")
_DAMAGE_JOBS: dict[str, dict[str, Any]] = {}


def _err(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"success": False, "error": msg}, status=status)


def _is_same_origin(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    if origin == "null":
        return False
    host = request.host or "127.0.0.1:1235"
    allowed = {f"http://{host}", f"https://{host}", "http://127.0.0.1:1235", "http://localhost:1235"}
    return origin.rstrip("/") in allowed


@web.middleware
async def lab_guard_middleware(request: web.Request, handler):
    if request.method in _MUTATING and request.path.startswith("/api/lab/"):
        if not _is_same_origin(request):
            return _err("Cross-origin write refused", 403)
    return await handler(request)


def _sup_owner_token() -> str:
    try:
        import process
        sup = getattr(process, "_SUPERVISOR", None)
        if sup and hasattr(sup, "live_weights_token"):
            tok = sup.live_weights_token()
            if tok:
                return tok
    except Exception:
        pass
    return llama_cfg.live_weights_token()


def _upstream_headers() -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    tok = _sup_owner_token()
    if tok:
        headers["X-Telecode-Owner"] = tok
    return headers


def _journal_path() -> Path:
    d = Path(llama_cfg.resolve_path("./data/live_weights"))
    d.mkdir(parents=True, exist_ok=True)
    return d / "journal.jsonl"


def _export_dir() -> Path:
    d = Path(llama_cfg.resolve_path("./data/live_weights/exports"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _append_journal(entry: dict[str, Any]) -> None:
    try:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        with open(_journal_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception as exc:
        log.debug("live weights journal append failed: %s", exc)


def _read_journal(limit: int = 100) -> list[dict[str, Any]]:
    p = _journal_path()
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for raw in lines[-limit:]:
            if not raw.strip():
                continue
            try:
                out.append(json.loads(raw))
            except ValueError:
                pass
        return out
    except OSError:
        return []


async def _proxy_llama(
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json_body: Any = None,
    raw_bytes: bool = False,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    url = f"{llama_cfg.upstream_url()}{path}"
    to = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=to) as session:
        async with session.request(
            method, url, params=params, json=json_body, headers=_upstream_headers()
        ) as resp:
            if raw_bytes:
                return resp.status, await resp.read()
            text = await resp.text()
            try:
                return resp.status, json.loads(text)
            except ValueError:
                return resp.status, {"raw": text}


_PLACEMENT_ALIASES: dict[str, str] = {
    "ram": "ram",
    "cpu": "ram",
    "cpu_only": "ram",
    "vram": "vram",
    "gpu": "vram",
    "gpu_only": "vram",
    "vram_ram": "vram_ram",
    "vram+ram": "vram_ram",
    "hybrid": "vram_ram",
    "auto": "vram_ram",
}


def normalize_placement_mode(mode: Any) -> str:
    key = str(mode or "vram_ram").strip().lower().replace("-", "_").replace(" ", "")
    if key in _PLACEMENT_ALIASES:
        return _PLACEMENT_ALIASES[key]
    raise ValueError(f"Unsupported placement mode '{mode}'. Use 'ram', 'vram', or 'vram_ram'.")


def build_placement_overrides(mode: Any, body: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Map TeleLab placement mode ('ram', 'vram', 'vram_ram') to LlamaSupervisor spawn overrides."""
    norm = normalize_placement_mode(mode)
    data = body if isinstance(body, dict) else {}
    live_weights = bool(data.get("live_weights", True))
    routing_trace = bool(data.get("routing_trace", True))

    if norm == "ram":
        ov: dict[str, Any] = {
            "device": "none",
            "n_gpu_layers": 0,
            "fit": "off",
            "kv_offload": False,
            "op_offload": False,
            "moe_hybrid": False,
            "moe_hybrid_mib": 0,
            "moe_cache_mib": 0,
            "cpu_moe": False,
            "n_cpu_moe": "",
            "load_mode": "none" if live_weights else "auto",
            "live_weights": live_weights,
            "routing_trace": routing_trace,
        }
    elif norm == "vram":
        ngl = data.get("n_gpu_layers")
        ov = {
            "fit": "off",
            "n_gpu_layers": int(ngl) if ngl not in (None, "") else 999,
            "kv_offload": True,
            "op_offload": True,
            "moe_hybrid": False,
            "moe_hybrid_mib": 0,
            "moe_cache_mib": 0,
            "cpu_moe": False,
            "n_cpu_moe": "",
            "live_weights": live_weights,
            "routing_trace": routing_trace,
        }
        if live_weights:
            ov["load_mode"] = "none"
        if str(data.get("device") or "").strip():
            ov["device"] = str(data["device"]).strip()
    else:
        # vram_ram (hybrid): split cleanly across VRAM + system RAM via --fit or explicit ngl/budget
        ov = {
            "kv_offload": True,
            "live_weights": live_weights,
            "routing_trace": routing_trace,
        }
        if live_weights:
            ov["load_mode"] = "none"
        if str(data.get("device") or "").strip():
            ov["device"] = str(data["device"]).strip()
        ngl = data.get("n_gpu_layers")
        budget = data.get("vram_budget_mib")
        if ngl not in (None, ""):
            ov["n_gpu_layers"] = int(ngl)
            ov["fit"] = "off"
        elif budget not in (None, "") and int(budget) > 0:
            ov["fit"] = "on"
            ov["vram_budget_mib"] = int(budget)
        else:
            ov["fit"] = "on"

    if bool(data.get("lean", False)):
        ov.update({
            "ctx_size": int(data.get("ctx_size") or 65536),
            "parallel": int(data.get("parallel") or 1),
            "cache_prompt": False,
            "lmcache": False,
            "lmcache_ram_mb": 0,
            "lmcache_disk": False,
            "ctx_checkpoints": 0,
            "cache_ram": 0,
            "mmproj": "",
            "mmproj_offload": False,
            "draft_model": "",
            "spec_type": "",
            "shard": "",
        })
    return norm, ov


def _kv_factor_for_cfg(mcfg: dict[str, Any]) -> float:
    raw_kt = mcfg.get("cache_type_k") or app_config.get_nested("llamacpp.cache_type_k", "") or ""
    kt = str(raw_kt).lower()
    if not kt:
        return 0.3125  # TeleLab defaults unconfigured/custom models to q4_0 int4 KV
    if "q8" in kt:
        return 0.53
    if "q4" in kt or "iq4" in kt:
        return 0.28
    if "q5" in kt:
        return 0.38
    return 1.0


_SUMMARY_CACHE: dict[tuple[str, int, int, int, float], dict[str, Any]] = {}


def _cached_gguf_summary(resolved_path: str, ctx_cfg: int, kv_factor: float) -> dict[str, Any]:
    from llamacpp import gguf_info
    st = Path(resolved_path).stat()
    key = (resolved_path, st.st_size, st.st_mtime_ns, ctx_cfg, kv_factor)
    hit = _SUMMARY_CACHE.get(key)
    if hit is not None:
        return hit
    summary = gguf_info.summarize(
        resolved_path,
        ctx_size=ctx_cfg if ctx_cfg > 0 else None,
        kv_factor=kv_factor,
    )
    if len(_SUMMARY_CACHE) >= 16:
        _SUMMARY_CACHE.pop(next(iter(_SUMMARY_CACHE)))
    _SUMMARY_CACHE[key] = summary
    return summary


def estimate_memory_for_op(
    *,
    model: str = "",
    path: str = "",
    mode: str = "ram",
    op: str = "load",
    lora: str | None = None,
    telelab_stack: str = "",
    vram_budget_mib: int = 0,
    ctx_size_override: int = 0,
    lean: bool = False,
) -> dict[str, Any]:
    """Estimate RAM, VRAM, and Disk requirements (in MiB) using header-only GGUF inspection."""
    import process
    from llamacpp import ram, telelab_catalog, vram
    from tools.gguf_patch_export import gguf_total_bytes, list_gguf_shards

    norm_mode = normalize_placement_mode(mode or "ram")
    op_key = str(op or "load").strip().lower()
    sup = getattr(process, "_SUPERVISOR", None)

    resolved_model = llama_cfg.resolve_model(model) if model else ""
    mcfg = dict(llama_cfg.model_cfg(resolved_model or model))
    if sup and sup.alive() and sup.active_model() == (resolved_model or model):
        mcfg.update(sup.active_overrides())
    if telelab_stack:
        mcfg["telelab_stack"] = telelab_stack
    if (telelab_stack or mcfg.get("telelab_stack")) and not lora:
        stack_ov, _ = telelab_catalog.resolve_stack_overrides(mcfg)
        if stack_ov:
            mcfg.update(stack_ov)

    raw_path = str(path or mcfg.get("path") or "").strip()
    if not raw_path:
        raise FileNotFoundError("Select a model or GGUF path to estimate memory.")
    resolved_path = llama_cfg.resolve_path(raw_path)
    if not Path(resolved_path).exists():
        raise FileNotFoundError(f"GGUF not found: {resolved_path}")

    raw_ctx = int(ctx_size_override or mcfg.get("ctx_size") or 0)
    raw_par = max(1, int(mcfg.get("parallel") or 1))
    ctx_cfg = min(raw_ctx, 65536) if (lean and raw_ctx > 0) else raw_ctx
    parallel = 1 if lean else raw_par
    lmc_mib = 0 if lean else (int(mcfg.get("lmcache_ram_mb") or app_config.get_nested("llamacpp.lmcache_ram_mb", 0) or 0) if mcfg.get("lmcache") else 0)
    kv_factor = _kv_factor_for_cfg(mcfg)
    summary = _cached_gguf_summary(resolved_path, ctx_cfg, kv_factor)
    shard_paths = list_gguf_shards(resolved_path)
    disk_bytes = max(int(summary.get("file_size_bytes") or 0), gguf_total_bytes(resolved_path))
    weights_mib = max(1, round(disk_bytes / (1024 * 1024)))

    lora_raw = str(lora if lora is not None else (mcfg.get("lora") or "")).strip()
    lora_mib = 0
    if lora_raw:
        parts = [p.strip() for p in lora_raw.split(",") if p.strip()]
        if len(parts) == 1 and ":" in parts[0] and not Path(llama_cfg.resolve_path(parts[0])).exists():
            parts = [parts[0].rsplit(":", 1)[0]]
        for part in parts:
            lp = Path(llama_cfg.resolve_path(part))
            if lp.exists():
                lora_mib += max(1, round(lp.stat().st_size / (1024 * 1024)))

    kv_sizing = summary.get("kv_sizing") or {}
    single_kv_mib = float(kv_sizing.get("single_request_mib") or 0.0)
    kv_only_bytes = int(kv_sizing.get("kv_bytes_per_request") or 0)
    rec_bytes = int(kv_sizing.get("recurrent_s_bytes_per_request") or 0)
    kv_unified = bool(mcfg.get("kv_unified")) if ("kv_unified" in mcfg) else bool(app_config.get_nested("llamacpp.kv_unified", True) if not mcfg else False)
    recurrent_s_mib = round(rec_bytes * parallel / (1024 * 1024), 2)
    if kv_only_bytes > 0 or rec_bytes > 0:
        kv_bytes_tot = (kv_only_bytes if kv_unified else kv_only_bytes * parallel) + (rec_bytes * parallel)
        kv_mib = max(8 if weights_mib >= 16 else 2, round(kv_bytes_tot / (1024 * 1024)))
    else:
        kv_mib = max(8 if weights_mib >= 16 else 2, round(single_kv_mib * (1 if kv_unified else parallel)))
    compute_mib = max(64, min(1536, round(weights_mib * 0.08)))
    cuda_overhead_mib = 450 if weights_mib >= 64 else 180

    free_ram_mib = ram.available_mib()
    free_vram_mib = vram.free_vram_mib()
    total_vram_mib = vram.total_vram_mib()

    n_layers = max(1, int(summary.get("n_layers") or 1))
    dense_mib = max(1, round(int(summary.get("dense_bytes") or 0) / (1024 * 1024)))
    exp_mib = round(int(summary.get("expert_bytes_total") or 0) / (1024 * 1024))

    if norm_mode == "ram":
        base_ram = weights_mib + kv_mib + lmc_mib + lora_mib + compute_mib + 96
        base_vram = 0
    elif norm_mode == "vram":
        base_vram = weights_mib + kv_mib + lora_mib + compute_mib + cuda_overhead_mib
        base_ram = max(128, round(weights_mib * 0.05) + 64) + lmc_mib
    else:
        budget = int(vram_budget_mib or mcfg.get("vram_budget_mib") or 0)
        if budget <= 0 and free_vram_mib is not None:
            budget = max(512, int(free_vram_mib * 0.85))
        elif budget <= 0 and total_vram_mib is not None:
            budget = max(512, int(total_vram_mib * 0.75))
        is_moe_hybrid = bool(mcfg.get("moe_hybrid")) and exp_mib > 0
        is_kv_host = bool(mcfg.get("kv_host"))
        if is_moe_hybrid:
            slots_cap = max(0, int(mcfg.get("moe_hybrid_mib") or 6144))
            # For multi-shard GGUFs, summarize() inspects shard 1; scale expert/dense ratio across total disk bytes.
            s1_mib = max(1, round(int(summary.get("file_size_bytes") or 1) / (1024 * 1024)))
            scale_shards = max(1.0, weights_mib / s1_mib)
            tot_exp_mib = min(weights_mib, round(exp_mib * scale_shards))
            tot_dense_mib = max(1, weights_mib - tot_exp_mib)
            gpu_exp = min(tot_exp_mib, slots_cap)
            gpu_weights = min(weights_mib, tot_dense_mib + gpu_exp)
            host_weights = max(0, weights_mib - gpu_weights) if (bool(mcfg.get("moe_hybrid_dedup", True)) and not lora_raw) else tot_exp_mib
            need_gpu = gpu_weights + (0 if is_kv_host else kv_mib) + lora_mib + compute_mib + cuda_overhead_mib
            base_vram = min(need_gpu, budget) if budget > 0 else need_gpu
            spill = max(0, need_gpu - base_vram)
            base_ram = host_weights + (kv_mib if is_kv_host else 0) + lmc_mib + spill + max(128, round(weights_mib * 0.05) + 64)
        else:
            need_gpu = weights_mib + (0 if is_kv_host else kv_mib) + lora_mib + compute_mib + cuda_overhead_mib
            if budget > 0:
                base_vram = min(need_gpu, budget)
                spill = max(0, need_gpu - base_vram)
            else:
                base_vram = round(need_gpu * 0.6)
                spill = need_gpu - base_vram
            base_ram = spill + (kv_mib if is_kv_host else 0) + lmc_mib + max(128, round(weights_mib * 0.05) + 64)

    largest_slice_mib = max(4, round(max(dense_mib, exp_mib) / max(1, n_layers * 2)))

    op_extra_ram = 0
    op_extra_vram = 0
    disk_mib = 0
    runtime_needed = True

    if op_key == "load":
        pass
    elif op_key == "tweak":
        op_extra_ram = max(8, min(256, largest_slice_mib * 2))
    elif op_key in ("ablate", "ablate_pipeline", "ablate_batch"):
        target_mib = round((dense_mib * 0.35) + (exp_mib * 0.33))
        op_extra_ram = max(24, min(4096, round(target_mib * 1.15) + 32))
    elif op_key == "damage":
        op_extra_ram = max(16, min(256, largest_slice_mib * 2))
    elif op_key == "export":
        op_extra_ram = 64
        disk_mib = weights_mib
    elif op_key in ("export_lora", "offline_lora", "extract_lora", "export_cvec", "offline_cvec"):
        if op_key in ("offline_lora", "extract_lora", "offline_cvec"):
            runtime_needed = False
            base_ram = 0
            base_vram = 0
        op_extra_ram = 32
        disk_mib = max(1, round(weights_mib * (0.001 if "cvec" in op_key else 0.002)))
    elif op_key == "offline_ablate":
        runtime_needed = False
        base_ram = 0
        base_vram = 0
        op_extra_ram = max(24, min(128, largest_slice_mib * 2))
        disk_mib = weights_mib
    elif op_key in ("scan", "diff"):
        runtime_needed = False
        base_ram = 0
        base_vram = 0
        op_extra_ram = 64 if op_key == "scan" else 96
        disk_mib = 0

    total_ram = base_ram + op_extra_ram
    total_vram = base_vram + op_extra_vram
    fits_ram = True if free_ram_mib is None else (total_ram <= free_ram_mib)
    fits_vram = True if (total_vram == 0 or free_vram_mib is None) else (total_vram <= free_vram_mib)

    return {
        "success": True,
        "model": resolved_model or model or Path(resolved_path).stem,
        "path": resolved_path,
        "shards": len(shard_paths),
        "mode": norm_mode,
        "op": op_key,
        "runtime_needed": runtime_needed,
        "architecture": summary.get("architecture") or "",
        "n_layers": n_layers,
        "ctx_size": int(kv_sizing.get("ctx_size") or ctx_cfg or 0),
        "parallel": parallel,
        "weights_mib": weights_mib,
        "kv_mib": kv_mib,
        "recurrent_s_mib": recurrent_s_mib,
        "recurrent_layers": int(kv_sizing.get("recurrent_layers") or 0),
        "lora_mib": lora_mib,
        "compute_mib": compute_mib if runtime_needed else 0,
        "op_extra_ram_mib": op_extra_ram,
        "ram_mib": total_ram,
        "vram_mib": total_vram,
        "disk_mib": disk_mib,
        "free_ram_mib": free_ram_mib,
        "free_vram_mib": free_vram_mib,
        "total_vram_mib": total_vram_mib,
        "fits_ram": fits_ram,
        "fits_vram": fits_vram,
    }


async def lab_estimate(request: web.Request) -> web.Response:
    """Header-only memory estimator for the selected model, placement mode, and operation."""
    q = request.query
    try:
        vram_b = int(q.get("vram_budget_mib") or 0)
    except ValueError:
        vram_b = 0
    try:
        ctx_ov = int(q.get("ctx_size") or 0)
    except ValueError:
        ctx_ov = 0
    try:
        est = await asyncio.to_thread(
            estimate_memory_for_op,
            model=str(q.get("model") or llama_cfg.default_model() or "").strip(),
            path=str(q.get("path") or "").strip(),
            mode=str(q.get("mode") or "ram").strip(),
            op=str(q.get("op") or "load").strip(),
            lora=str(q["lora"]).strip() if "lora" in q else None,
            telelab_stack=str(q.get("telelab_stack") or "").strip(),
            vram_budget_mib=vram_b,
            ctx_size_override=ctx_ov,
            lean=str(q.get("lean") or "").lower() in ("1", "true", "yes"),
        )
        return web.json_response(est)
    except FileNotFoundError as exc:
        return _err(str(exc), 404)
    except ValueError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        return _err(f"memory estimate failed: {exc}", 500)


async def lab_gguf_files(request: web.Request) -> web.Response:
    """Discover exported/ablated GGUFs, LoRAs, and Control Vectors for TeleLab runtime/patcher quick selection."""
    from llamacpp import telelab_catalog
    cat = telelab_catalog.load_catalog()
    exports: list[dict[str, Any]] = []
    loras: list[dict[str, Any]] = []
    control_vectors: list[dict[str, Any]] = []
    exp_dir = _export_dir()
    if exp_dir.exists():
        for p in sorted(exp_dir.glob("*.gguf"), key=lambda fp: fp.stat().st_mtime, reverse=True)[:40]:
            st = p.stat()
            item = {"name": p.name, "path": str(p), "mib": round(st.st_size / (1024 * 1024), 2), "kib": round(st.st_size / 1024, 1), "mtime": round(st.st_mtime, 1)}
            kind = telelab_catalog.classify_gguf(p)
            if kind == "lora":
                loras.append(item)
            elif kind == "cvec":
                control_vectors.append(item)
            else:
                exports.append(item)
    for _, mcfg in llama_cfg.models().items():
        if not isinstance(mcfg, dict):
            continue
        for raw in str(mcfg.get("lora") or "").split(","):
            raw = raw.strip()
            if not raw:
                continue
            lp = Path(llama_cfg.resolve_path(raw))
            if lp.exists() and not any(x["path"] == str(lp) for x in loras):
                st = lp.stat()
                loras.append({"name": lp.name, "path": str(lp), "mib": round(st.st_size / (1024 * 1024), 2), "kib": round(st.st_size / 1024, 1)})
    return web.json_response({"success": True, "exports": exports, "loras": loras, "control_vectors": control_vectors, "stacks": cat.get("stacks") or {}})


async def lab_fs_browse(request: web.Request) -> web.Response:
    """Safe directory and GGUF file browser for TeleLab's local/remote UI picker."""
    raw_dir = str(request.query.get("path") or "").strip()
    roots: list[dict[str, str]] = []
    exp_dir = _export_dir()
    if exp_dir.exists():
        roots.append({"label": "Exports", "path": str(exp_dir)})
    seen_roots: set[str] = {str(exp_dir)} if exp_dir.exists() else set()
    for mname, mcfg in llama_cfg.models().items():
        if not isinstance(mcfg, dict) or not mcfg.get("path"):
            continue
        p = Path(llama_cfg.resolve_path(str(mcfg["path"]))).parent
        if p.exists() and str(p) not in seen_roots:
            seen_roots.add(str(p))
            roots.append({"label": str(mname), "path": str(p)})
    proj_dir = Path(__file__).resolve().parents[1]
    proj = str(proj_dir)
    if proj not in seen_roots:
        roots.append({"label": "Telecode", "path": proj})
        seen_roots.add(proj)
    if os.name == "nt":
        for drv in ("C:\\", "D:\\", "E:\\"):
            if Path(drv).exists() and drv not in seen_roots:
                roots.append({"label": drv.rstrip("\\"), "path": drv})

    if not raw_dir:
        target = Path(roots[0]["path"]) if roots else proj_dir
    else:
        target = Path(llama_cfg.resolve_path(raw_dir))
    if target.is_file():
        target = target.parent
    if not target.exists():
        return _err(f"directory not found: {target}", 404)

    dirs: list[dict[str, str]] = []
    files: list[dict[str, Any]] = []
    try:
        entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        for entry in entries:
            if entry.name.startswith(".") and entry.name not in (".models",):
                continue
            try:
                if entry.is_dir():
                    dirs.append({"name": entry.name, "path": str(entry)})
                elif entry.suffix.lower() == ".gguf":
                    st = entry.stat()
                    files.append({
                        "name": entry.name,
                        "path": str(entry),
                        "mib": round(st.st_size / (1024 * 1024), 2),
                    })
            except OSError:
                continue
            if len(dirs) + len(files) >= 200:
                break
    except PermissionError as exc:
        return _err(f"permission denied: {exc}", 403)

    parent = str(target.parent) if target.parent != target else ""
    return web.json_response({
        "success": True,
        "path": str(target),
        "parent": parent,
        "roots": roots,
        "dirs": dirs,
        "files": files,
    })


async def lab_status(request: web.Request) -> web.Response:
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    active = sup.active_model() if sup else ""
    alive = sup.alive() if sup else False
    placement = sup.placement_mode() if sup else ""
    act_ov = sup.active_overrides() if (sup and hasattr(sup, "active_overrides")) else {}
    lw_on = bool(alive and sup and sup.live_weights_token()) or llama_cfg.live_weights_enabled(active)
    return web.json_response({
        "success": True,
        "active_model": active,
        "active_model_path": str(act_ov.get("path") or (llama_cfg.model_cfg(active) or {}).get("path") or ""),
        "active_lora": str(act_ov.get("lora") or act_ov.get("lora_scale") or (llama_cfg.model_cfg(active) or {}).get("lora") or ""),
        "active_telelab_stack": str(act_ov.get("telelab_stack") or (llama_cfg.model_cfg(active) or {}).get("telelab_stack") or ""),
        "server_alive": alive,
        "placement_mode": placement,
        "default_model": llama_cfg.default_model(),
        "live_weights_enabled": lw_on,
        "routing_trace_enabled": bool(app_config.get_nested("llamacpp.routing_trace", False)),
        "models": {k: {
                       "path": v.get("path", ""),
                       "architecture": v.get("architecture", ""),
                       "backend": v.get("backend", ""),
                       "lora": v.get("lora", ""),
                       "lora_scale": v.get("lora_scale", ""),
                       "telelab_stack": v.get("telelab_stack", ""),
                   }
                   for k, v in llama_cfg.models().items() if isinstance(v, dict)},
    })


async def lab_model_load(request: web.Request) -> web.Response:
    """Load or reload a registered model OR ad-hoc GGUF path with optional LoRA in ram / vram / vram_ram mode."""
    import process
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return _err("JSON object required")

    raw_model = str(body.get("model") or "").strip()
    raw_model_path = str(body.get("model_path") or "").strip()
    if not raw_model_path and raw_model.lower().endswith(".gguf"):
        raw_model_path = raw_model
        raw_model = ""

    resolved = llama_cfg.resolve_model(raw_model) if raw_model else None
    if not raw_model_path and not resolved:
        fallback = str(raw_model or llama_cfg.default_model() or "").strip()
        if not fallback:
            return _err("Select a model or provide a GGUF file path.", 400)
        resolved = llama_cfg.resolve_model(fallback)
        if not resolved:
            return _err(f"Unknown model '{fallback}'", 404)

    try:
        norm_mode, overrides = build_placement_overrides(body.get("mode", "vram_ram"), body)
    except (ValueError, TypeError) as exc:
        return _err(str(exc), 400)

    if raw_model_path:
        resolved_gguf = llama_cfg.resolve_path(raw_model_path)
        if not Path(resolved_gguf).exists():
            return _err(f"Model GGUF not found: {resolved_gguf}", 404)
        from llamacpp import telelab_catalog
        kind_g = telelab_catalog.classify_gguf(Path(resolved_gguf))
        if kind_g in ("lora", "cvec"):
            return _err(f"'{Path(resolved_gguf).name}' is a {kind_g.upper()} artifact, not a base GGUF model — pick it under TeleLab Stack or LoRA(s).", 400)
        overrides["path"] = resolved_gguf
        if not resolved:
            resolved = raw_model or f"custom:{Path(resolved_gguf).stem}"
        # Ensure standalone/unregistered GGUFs default safely to q4_0 int4 KV (when head_dim % 32 == 0) + unified cache instead of FP16
        overrides.setdefault("ctx_size", int(body.get("ctx_size") or 65536))
        overrides.setdefault("kv_unified", True)
        if not resolved or not llama_cfg.model_cfg(resolved):
            try:
                from llamacpp.gguf_info import read_header
                hdr = read_header(resolved_gguf)
                kv_m = hdr.get("kv") or {}
                arch = str(kv_m.get("general.architecture") or "llama")
                klen = kv_m.get(f"{arch}.attention.key_length")
                if not klen:
                    hc = kv_m.get(f"{arch}.attention.head_count")
                    emb = kv_m.get(f"{arch}.embedding_length")
                    klen = (int(emb) // int(hc)) if (hc and emb) else 0
                if int(klen or 0) >= 32 and int(klen) % 32 == 0:
                    overrides.setdefault("flash_attn", "on")
                    overrides.setdefault("cache_type_k", "q4_0")
                    overrides.setdefault("cache_type_v", "q4_0")
            except Exception:
                pass

    desired_lora_scales: list[tuple[int, float]] = []
    if "telelab_stack" in body and not str(body.get("lora") or "").strip():
        from llamacpp import telelab_catalog
        stack_id = str(body.get("telelab_stack") or "").strip()
        overrides["telelab_stack"] = stack_id
        if stack_id:
            stack_ov, desired_lora_scales = telelab_catalog.resolve_stack_overrides({"telelab_stack": stack_id})
            for k, v in stack_ov.items():
                if k == "path" and raw_model_path:
                    continue
                overrides[k] = v
        else:
            overrides["lora"] = ""
            overrides["lora_scale"] = ""
            overrides["control_vector"] = ""
            overrides["control_vector_scaled"] = ""

    if "control_vector_scaled" in body:
        overrides["control_vector_scaled"] = str(body.get("control_vector_scaled") or "").strip()
        if overrides["control_vector_scaled"]:
            overrides["control_vector"] = ""
    if "control_vector_layer_range" in body:
        overrides["control_vector_layer_range"] = str(body.get("control_vector_layer_range") or "").strip()

    if "lora" in body:
        raw_lora = str(body.get("lora") or "").strip()
        if not raw_lora:
            overrides["lora"] = ""
            overrides["lora_scale"] = ""
        else:
            raw_parts = [p.strip() for p in raw_lora.split(",") if p.strip()]
            resolved_loras: list[str] = []
            for part in raw_parts:
                lp = llama_cfg.resolve_path(part)
                if not Path(lp).exists():
                    return _err(f"LoRA GGUF not found: {lp}", 404)
                resolved_loras.append(lp)
            overrides["lora"] = ",".join(resolved_loras)
            overrides["lora_scale"] = ""  # Avoid llama-server's ':' split breaking Windows drive paths (C:\...)
            overrides["moe_hybrid_dedup"] = False  # llama-graph.cpp forbids compacted expert pools with --lora

            scales_raw = body.get("lora_scales")
            if isinstance(scales_raw, list):
                for idx, val in enumerate(scales_raw[:len(resolved_loras)]):
                    try:
                        sc = float(val)
                    except (TypeError, ValueError):
                        return _err("lora_scales must contain numbers", 400)
                    desired_lora_scales.append((idx, sc))
            elif body.get("lora_scale") not in (None, ""):
                s_val = body.get("lora_scale")
                if isinstance(s_val, str) and "," in s_val:
                    parts_s = [x.strip() for x in s_val.split(",") if x.strip()]
                    for idx, val in enumerate(parts_s[:len(resolved_loras)]):
                        try:
                            desired_lora_scales.append((idx, float(val)))
                        except ValueError:
                            return _err("lora_scale must contain numbers", 400)
                else:
                    try:
                        sc = float(s_val)
                    except (TypeError, ValueError):
                        return _err("lora_scale must be a number", 400)
                    if abs(sc - 1.0) > 1e-6:
                        desired_lora_scales = [(idx, sc) for idx in range(len(resolved_loras))]
            if "lora_init_without_apply" in body:
                overrides["lora_init_without_apply"] = bool(body["lora_init_without_apply"])

    try:
        sup = await process.get_supervisor()
        loaded = await sup.load_with_overrides(resolved, overrides, placement=norm_mode)
    except Exception as exc:
        return _err(f"Failed to load '{resolved}' in {norm_mode} mode: {exc}", 502)

    if desired_lora_scales:
        try:
            await _proxy_llama(
                "POST",
                "/lora-adapters",
                json_body=[{"id": idx, "scale": sc} for idx, sc in desired_lora_scales],
                timeout=10.0,
            )
        except Exception as exc:
            log.debug("initial LoRA scale apply failed: %s", exc)
    return web.json_response({
        "success": True,
        "active_model": loaded,
        "active_model_path": str(overrides.get("path") or (llama_cfg.model_cfg(loaded) or {}).get("path") or ""),
        "active_lora": str(overrides.get("lora") or overrides.get("lora_scale") or ""),
        "placement_mode": norm_mode,
        "server_alive": sup.alive(),
        "live_weights_enabled": bool(overrides.get("live_weights", True)),
        "overrides": {k: v for k, v in overrides.items() if k != "live_weights_token"},
    })


async def lab_chat(request: web.Request) -> web.Response:
    """Quick deterministic verification prompt directly against the active TeleLab llama-server."""
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    if not sup or not sup.alive():
        return _err("No model is currently loaded in TeleLab.", 503)
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    prompt = str(body.get("prompt") or "").strip()
    messages = body.get("messages")
    if not prompt and not isinstance(messages, list):
        return _err("'prompt' or 'messages' is required")
    req = {
        "messages": messages if isinstance(messages, list) and messages else [{"role": "user", "content": prompt}],
        "temperature": float(body.get("temperature", 0.0)),
        "seed": int(body.get("seed", 42)),
        "max_tokens": max(1, min(512, int(body.get("max_tokens", 128)))),
        "cache_prompt": False,
        "stream": False,
    }
    try:
        st, data = await _proxy_llama("POST", "/v1/chat/completions", json_body=req, timeout=180.0)
        if st != 200 or not isinstance(data, dict):
            return web.json_response(data if isinstance(data, dict) else {"error": str(data)}, status=st)
        ch = (data.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        return web.json_response({
            "success": True,
            "output": str(msg.get("content") or ""),
            "finish_reason": ch.get("finish_reason", ""),
            "usage": data.get("usage") or {},
            "timings": data.get("timings") or {},
        })
    except Exception as exc:
        return _err(f"quick probe failed: {exc}", 502)


async def lab_model_unload(request: web.Request) -> web.Response:
    """Stop the active llama-server and free its RAM/VRAM cleanly."""
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    if sup is not None:
        try:
            await sup.stop()
        except Exception as exc:
            return _err(f"Unload failed: {exc}", 500)
    return web.json_response({
        "success": True,
        "active_model": "",
        "placement_mode": "",
        "server_alive": False,
    })


async def weights_tensors(request: web.Request) -> web.Response:
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    if not sup or not sup.alive():
        return web.json_response({
            "success": False,
            "server_alive": False,
            "tensors": [],
            "error": "No model is currently loaded. Select RAM, VRAM, or VRAM + RAM above and click Load for TeleLab.",
        }, status=503)
    try:
        st, data = await _proxy_llama("GET", "/weights/tensors", timeout=15.0)
        return web.json_response(data if isinstance(data, dict) else {"tensors": data}, status=st)
    except Exception as exc:
        return _err(f"upstream unavailable: {exc}", 502)


async def weights_read(request: web.Request) -> web.Response:
    q = dict(request.query)
    if not q.get("t"):
        return _err("query param 't' (tensor name) is required")
    try:
        st, data = await _proxy_llama("GET", "/weights/read", params=q, timeout=20.0)
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"upstream unavailable: {exc}", 502)


async def weights_stats(request: web.Request) -> web.Response:
    q = dict(request.query)
    if not q.get("t"):
        return _err("query param 't' (tensor name) is required")
    try:
        st, data = await _proxy_llama("GET", "/weights/stats", params=q, timeout=30.0)
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"upstream unavailable: {exc}", 502)


async def weights_timeline(request: web.Request) -> web.Response:
    server_tl: Any = []
    try:
        st, data = await _proxy_llama("GET", "/weights/timeline", timeout=10.0)
        if st == 200:
            server_tl = data
    except Exception:
        pass
    return web.json_response({
        "success": True,
        "server": server_tl,
        "journal": _read_journal(100),
    })


async def weights_edit(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict) or not body.get("t"):
        return _err("'t' (tensor name) is required")
    hypothesis = str(body.pop("hypothesis", "") or "")
    try:
        st, data = await _proxy_llama("POST", "/weights/edit", json_body=body, timeout=30.0)
    except Exception as exc:
        return _err(f"upstream edit failed: {exc}", 502)
    if st == 200:
        _append_journal({
            "ts": round(time.time(), 3),
            "action": "edit",
            "tensor": body.get("t"),
            "op": body.get("op"),
            "scope": body.get("scope"),
            "row": body.get("row"),
            "block": body.get("block"),
            "value": body.get("value"),
            "hypothesis": hypothesis,
            "result": data,
        })
    return web.json_response(data, status=st)


async def weights_undo(request: web.Request) -> web.Response:
    try:
        st, data = await _proxy_llama("POST", "/weights/undo", json_body={}, timeout=20.0)
        if st == 200:
            _append_journal({"ts": round(time.time(), 3), "action": "undo", "result": data})
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"upstream undo failed: {exc}", 502)


async def weights_restore(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    payload: dict[str, Any] = {}
    if isinstance(body, dict) and body.get("t"):
        payload["t"] = str(body["t"])
    try:
        st, data = await _proxy_llama("POST", "/weights/restore", json_body=payload, timeout=30.0)
        if st == 200:
            _append_journal({"ts": round(time.time(), 3), "action": "restore", "tensor": payload.get("t", "all"), "result": data})
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"upstream restore failed: {exc}", 502)


async def lora_list(request: web.Request) -> web.Response:
    """List loaded runtime LoRA adapters from llama-server (`GET /lora-adapters`) + model config fallback."""
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    active = sup.active_model() if sup else ""
    mcfg = llama_cfg.model_cfg(active) if active else {}
    configured = {
        "lora": mcfg.get("lora", ""),
        "lora_scale": mcfg.get("lora_scale", ""),
        "lora_init_without_apply": bool(mcfg.get("lora_init_without_apply", False)),
        "telelab_stack": mcfg.get("telelab_stack", ""),
        "control_vector_scaled": mcfg.get("control_vector_scaled", ""),
        "control_vector_layer_range": mcfg.get("control_vector_layer_range", ""),
    }
    if not sup or not sup.alive():
        return web.json_response({
            "success": False,
            "server_alive": False,
            "adapters": [],
            "configured": configured,
            "error": "No model is currently loaded. Pick RAM, VRAM, or VRAM + RAM above and click Load for TeleLab.",
        }, status=200)
    try:
        st, data = await _proxy_llama("GET", "/lora-adapters", timeout=10.0)
        adapters = data if isinstance(data, list) else (data.get("adapters") if isinstance(data, dict) else [])
        return web.json_response({"success": st == 200, "server_alive": True, "adapters": adapters or [], "configured": configured}, status=st)
    except Exception as exc:
        return web.json_response({"success": False, "server_alive": True, "adapters": [], "configured": configured, "error": f"upstream unavailable: {exc}"}, status=200)


async def lora_update(request: web.Request) -> web.Response:
    """Hot-update runtime LoRA adapter scales via llama-server `POST /lora-adapters`."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    raw_items = body if isinstance(body, list) else (body.get("adapters") if isinstance(body, dict) else None)
    if not isinstance(raw_items, list) or not raw_items:
        return _err("array of {id, scale} adapters is required")
    cleaned: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict) or "id" not in item:
            return _err("each adapter entry must include 'id'")
        cleaned.append({"id": int(item["id"]), "scale": float(item.get("scale", 1.0))})
    try:
        st, data = await _proxy_llama("POST", "/lora-adapters", json_body=cleaned, timeout=15.0)
        if st == 200:
            _append_journal({"ts": round(time.time(), 3), "action": "lora_update", "adapters": cleaned, "result": data})
        return web.json_response({"success": st == 200, "adapters": cleaned, "result": data}, status=st)
    except Exception as exc:
        return _err(f"upstream lora-adapters failed: {exc}", 502)


async def gguf_offline_ablate(request: web.Request) -> web.Response:
    """Offline zero-GPU vectorized rank-1 orthogonalization (`gguf` or tiny `.lora.gguf`)."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    src = _resolve_model_or_path(body)
    if not src:
        return _err("source model or path not found", 404)
    direction = body.get("direction")
    if not isinstance(direction, list) or not direction:
        return _err("non-empty 'direction' float vector is required")
    out_format = str(body.get("format") or body.get("output_mode") or "gguf").strip().lower()
    is_lora = out_format in ("lora", "lora_gguf", "adapter")
    is_cvec = out_format in ("cvec", "cvec_gguf", "controlvector", "control_vector")
    dst_raw = str(body.get("dst") or "").strip()
    if dst_raw:
        dst = llama_cfg.resolve_path(dst_raw)
    else:
        src_p = Path(src)
        out_dir = _export_dir()
        ts = int(time.time())
        suffix = f".ablate-{ts}.lora.gguf" if is_lora else (f".steer-{ts}.cvec.gguf" if is_cvec else f".ablate-{ts}{src_p.suffix}")
        dst = str(out_dir / f"{src_p.stem}{suffix}")

    from tools.gguf_patch_export import export_ablation_lora, export_control_vector, orthogonalize_gguf_tensors
    try:
        if is_cvec:
            rng_raw = str(body.get("layer_range") or "").strip()
            layer_range = None
            if rng_raw:
                pts = [int(x) for x in rng_raw.replace(",", " ").split() if x.lstrip("-").isdigit()]
                if len(pts) == 2:
                    layer_range = (pts[0], pts[1])
            res = await asyncio.to_thread(
                export_control_vector,
                src,
                dst,
                [float(x) for x in direction],
                layer_range=layer_range,
                alpha=float(body.get("alpha", 1.0)),
            )
            patched_count = len(res.get("layers") or [])
        elif is_lora:
            res = await asyncio.to_thread(
                export_ablation_lora,
                src,
                dst,
                [float(x) for x in direction],
                pattern=str(body.get("pattern") or "") or None,
                alpha=float(body.get("alpha", 1.0)),
                axis=str(body.get("axis") or "auto"),
                dtype=str(body.get("dtype") or "f16"),
            )
            patched_count = len(res.get("patched_tensors") or [])
        else:
            res = await asyncio.to_thread(
                orthogonalize_gguf_tensors,
                src,
                dst,
                [float(x) for x in direction],
                pattern=str(body.get("pattern") or "") or None,
                alpha=float(body.get("alpha", 1.0)),
                axis=str(body.get("axis") or "auto"),
                preserve_norm=bool(body.get("preserve_norm", True)),
                precision=str(body.get("precision") or "fast").strip().lower(),
            )
            patched_count = len(res.get("patched_tensors") or {})
        _append_journal({
            "ts": round(time.time(), 3),
            "action": "offline_ablate_cvec" if is_cvec else ("offline_ablate_lora" if is_lora else "offline_ablate"),
            "src": src,
            "dst": dst,
            "alpha": float(body.get("alpha", 1.0)),
            "tensors_patched": patched_count,
        })
        return web.json_response({"success": True, **res})
    except Exception as exc:
        return _err(f"offline ablate failed: {exc}", 500)


async def gguf_extract_lora(request: web.Request) -> web.Response:
    """Factor diff between a base and patched GGUF into a tiny SVD `.lora.gguf` adapter."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    base = _resolve_model_or_path({"path": body.get("path_a") or body.get("base") or "", "model": body.get("model") or ""})
    patched_raw = str(body.get("path_b") or body.get("patched") or "").strip()
    patched = llama_cfg.resolve_path(patched_raw) if patched_raw else ""
    if not base or not patched or not Path(patched).exists():
        return _err("valid base ('path_a'/'model') and patched ('path_b') GGUF paths are required", 404)
    dst_raw = str(body.get("dst") or "").strip()
    dst = llama_cfg.resolve_path(dst_raw) if dst_raw else str(_export_dir() / f"{Path(patched).stem}-svd-{int(time.time())}.lora.gguf")
    rank = max(1, min(64, int(body.get("rank") or 8)))
    from tools.gguf_patch_export import extract_lora_from_gguf_diff
    try:
        res = await asyncio.to_thread(
            extract_lora_from_gguf_diff,
            base,
            patched,
            dst,
            rank=rank,
            pattern=str(body.get("pattern") or "") or None,
            dtype=str(body.get("dtype") or "f16"),
        )
        return web.json_response({"success": True, **res})
    except Exception as exc:
        return _err(f"LoRA SVD extraction failed: {exc}", 500)


async def weights_layer_mask(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    try:
        st, data = await _proxy_llama("POST", "/weights/layer-mask", json_body=body, timeout=15.0)
        if st == 200:
            _append_journal({"ts": round(time.time(), 3), "action": "layer_mask", "body": body, "result": data})
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"layer-mask failed: {exc}", 502)


async def weights_ablate_batch(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    hypothesis = str(body.pop("hypothesis", "") or "")
    try:
        st, data = await _proxy_llama("POST", "/weights/ablate-batch", json_body=body, timeout=120.0)
    except Exception as exc:
        return _err(f"upstream ablate-batch failed: {exc}", 502)
    if st == 200:
        _append_journal({
            "ts": round(time.time(), 3),
            "action": "ablate_batch",
            "pattern": body.get("pattern"),
            "alpha": body.get("alpha"),
            "hypothesis": hypothesis,
            "result": data,
        })
    return web.json_response(data, status=st)


async def weights_activations(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    ds_id = str(body.pop("dataset_id", "") or "").strip()
    if ds_id and not (body.get("prompts_pos") and body.get("prompts_neg")):
        from services.lab_datasets import dataset_prompts
        try:
            pos, neg, _ = dataset_prompts(ds_id)
            body.setdefault("prompts_pos", pos)
            body.setdefault("prompts_neg", neg)
        except (FileNotFoundError, ValueError) as exc:
            return _err(str(exc), 404)
    try:
        st, data = await _proxy_llama("POST", "/weights/activations", json_body=body, timeout=60.0)
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"activation probe failed: {exc}", 502)


async def weights_ablate_presets(request: web.Request) -> web.Response:
    from tools.ablate_gguf import PRESET_CONTRASTS
    from services.lab_datasets import list_datasets
    return web.json_response({"success": True, "presets": PRESET_CONTRASTS, "datasets": list_datasets()})


async def weights_layer_profile(request: web.Request) -> web.Response:
    """Profile per-layer contrast separation variance and neutral alignment to pick optimal layers."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    from tools.ablate_gguf import PRESET_CONTRASTS, compute_layer_profile
    from services.lab_datasets import dataset_prompts
    ds_id = str(body.get("dataset_id") or "").strip()
    ds_pos, ds_neg, ds_neu = ([], [], [])
    if ds_id:
        try:
            ds_pos, ds_neg, ds_neu = dataset_prompts(ds_id)
        except (FileNotFoundError, ValueError) as exc:
            return _err(str(exc), 404)
    preset = PRESET_CONTRASTS.get(str(body.get("preset") or "").strip(), {})
    pos = body.get("prompts_pos") or ds_pos or preset.get("pos") or []
    neg = body.get("prompts_neg") or ds_neg or preset.get("neg") or []
    neutral = body.get("prompts_neutral") or ds_neu or neg
    if not pos or not neg:
        return _err("provide 'prompts_pos' and 'prompts_neg' (or valid 'dataset_id'/'preset')")
    try:
        st, act = await _proxy_llama("POST", "/weights/activations", json_body={
            "prompts_pos": pos,
            "prompts_neg": neg,
            "layer": -1,
        }, timeout=90.0)
        if st != 200 or not isinstance(act, dict) or not act.get("layers"):
            return web.json_response(act if isinstance(act, dict) else {"error": "activation probe failed"}, status=st)
        neutral_layers = None
        if neutral:
            nst, nact = await _proxy_llama("POST", "/weights/activations", json_body={
                "prompts_pos": neutral,
                "layer": -1,
            }, timeout=90.0)
            if nst == 200 and isinstance(nact, dict):
                neutral_layers = nact.get("layers")
        prof = compute_layer_profile(act["layers"], neutral_layers, act.get("n_layers"))
        return web.json_response({"success": True, **prof})
    except Exception as exc:
        return _err(f"layer profile failed: {exc}", 502)


async def weights_ablate_pipeline(request: web.Request) -> web.Response:
    """One-click directional ablation/debiasing pipeline: activations -> optional projected orthogonalization -> live patch -> optional export (`gguf` or tiny `.lora.gguf`)."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")

    from tools.ablate_gguf import PRESET_CONTRASTS, project_out_harmless, select_best_contrast_layer
    from services.lab_datasets import dataset_prompts
    ds_id = str(body.get("dataset_id") or "").strip()
    ds_pos, ds_neg, ds_neu = ([], [], [])
    if ds_id:
        try:
            ds_pos, ds_neg, ds_neu = dataset_prompts(ds_id)
        except (FileNotFoundError, ValueError) as exc:
            return _err(str(exc), 404)
    preset_key = str(body.get("preset") or ds_id or "").strip()
    preset = PRESET_CONTRASTS.get(preset_key, {})
    pos = body.get("prompts_pos") or ds_pos or preset.get("pos") or []
    neg = body.get("prompts_neg") or ds_neg or preset.get("neg") or []
    direction = body.get("direction")
    chosen_layer = int(body.get("layer", -1))
    projected = bool(body.get("projected", False))

    if not direction:
        if not pos or not neg:
            return _err("provide 'direction', 'dataset_id', or both 'prompts_pos' and 'prompts_neg' (or valid 'preset')")
        st, act = await _proxy_llama("POST", "/weights/activations", json_body={
            "prompts_pos": pos,
            "prompts_neg": neg,
            "layer": chosen_layer,
        }, timeout=90.0)
        if st != 200 or not isinstance(act, dict) or not act.get("layers"):
            return web.json_response(act if isinstance(act, dict) else {"error": "activation probe failed"}, status=st)
        chosen_layer, direction = select_best_contrast_layer(act["layers"], act.get("n_layers"))

        if projected:
            neutral_prompts = body.get("prompts_neutral") or ds_neu or neg
            if neutral_prompts:
                nst, nact = await _proxy_llama("POST", "/weights/activations", json_body={
                    "prompts_pos": neutral_prompts,
                    "layer": chosen_layer,
                }, timeout=60.0)
                if nst == 200 and isinstance(nact, dict):
                    nlayers = nact.get("layers") or {}
                    nvec = nlayers.get(str(chosen_layer))
                    if isinstance(nvec, list) and len(nvec) == len(direction):
                        direction = project_out_harmless(direction, nvec)

    ab_req = {
        "pattern": body.get("pattern") or r"blk\.\d+\.(attn_output|ffn_down|ffn_down_exps|ffn_down_shexp|ssm_out)\.weight",
        "layer_start": int(body.get("layer_start", 0)),
        "layer_end": int(body.get("layer_end", -1)),
        "alpha": float(body.get("alpha", 1.0)),
        "axis": str(body.get("axis") or "auto"),
        "preserve_norm": bool(body.get("preserve_norm", True)),
        "direction": direction,
    }
    if isinstance(body.get("nullspace_basis"), list):
        ab_req["nullspace_basis"] = body["nullspace_basis"]

    st, ab_res = await _proxy_llama("POST", "/weights/ablate-batch", json_body=ab_req, timeout=120.0)
    if st != 200:
        return web.json_response(ab_res, status=st)

    hypothesis = str(body.get("hypothesis") or f"directional orthogonalization ({preset_key or 'custom'})")
    _append_journal({
        "ts": round(time.time(), 3),
        "action": "ablate_pipeline",
        "layer": chosen_layer,
        "projected": projected,
        "alpha": ab_req["alpha"],
        "preserve_norm": ab_req["preserve_norm"],
        "hypothesis": hypothesis,
        "result": ab_res,
    })

    export_res = None
    export_fmt = str(body.get("format") or "gguf").strip().lower()
    if body.get("export") and isinstance(ab_res, dict) and ab_res.get("edited_tensors"):
        import process
        sup = getattr(process, "_SUPERVISOR", None)
        model = body.get("model") or (sup.active_model() if sup else llama_cfg.default_model())
        src_raw = (llama_cfg.model_cfg(model) or {}).get("path")
        if src_raw:
            src_path = llama_cfg.resolve_path(src_raw)
            out_dir = _export_dir()
            if export_fmt in ("cvec", "cvec_gguf", "controlvector", "control_vector"):
                dst_path = str(out_dir / f"{Path(src_path).stem}-steer-{int(time.time())}.cvec.gguf")
                from tools.gguf_patch_export import export_control_vector
                export_res = await asyncio.to_thread(
                    export_control_vector,
                    src_path,
                    dst_path,
                    [float(x) for x in direction],
                    alpha=ab_req["alpha"],
                )
            elif export_fmt in ("lora", "lora_gguf", "adapter"):
                dst_path = str(out_dir / f"{Path(src_path).stem}-ablate-{int(time.time())}.lora.gguf")
                from tools.gguf_patch_export import export_ablation_lora
                export_res = await asyncio.to_thread(
                    export_ablation_lora,
                    src_path,
                    dst_path,
                    [float(x) for x in direction],
                    tensor_names=[str(t) for t in ab_res["edited_tensors"]],
                    alpha=ab_req["alpha"],
                    axis=ab_req["axis"],
                )
            else:
                replacements: dict[str, bytes] = {}
                for tname in ab_res["edited_tensors"]:
                    est, payload = await _proxy_llama("GET", "/weights/export", params={"t": str(tname)}, raw_bytes=True, timeout=60.0)
                    if est == 200:
                        replacements[str(tname)] = payload
                if replacements:
                    dst_path = str(out_dir / f"{Path(src_path).stem}-orthogonalized-{int(time.time())}.gguf")
                    from tools.gguf_patch_export import export_patched_gguf
                    export_res = await asyncio.to_thread(export_patched_gguf, src_path, dst_path, replacements)

    return web.json_response({
        "success": True,
        "chosen_layer": chosen_layer,
        "projected": projected,
        "ablation": ab_res,
        "export": export_res,
    })


async def weights_export(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    tensors = body.get("tensors") or ([] if not body.get("t") else [body["t"]])
    if not tensors:
        return _err("provide 't' or 'tensors' list to export")
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    model = body.get("model") or (sup.active_model() if sup else llama_cfg.default_model())
    mcfg = llama_cfg.model_cfg(model)
    src_raw = body.get("src_path") or mcfg.get("path")
    if not src_raw:
        return _err("source GGUF path unknown")
    src_path = llama_cfg.resolve_path(src_raw)

    replacements: dict[str, bytes] = {}
    for tname in tensors:
        st, payload = await _proxy_llama("GET", "/weights/export", params={"t": str(tname)}, raw_bytes=True, timeout=60.0)
        if st != 200:
            return _err(f"upstream export for {tname} failed ({st})", st)
        replacements[str(tname)] = payload

    out_dir = _export_dir()
    stem = Path(src_path).stem
    fmt = str(body.get("format") or "gguf").strip().lower()
    if fmt in ("lora", "lora_gguf", "adapter"):
        dst_path = str(out_dir / f"{stem}-patched-{int(time.time())}.lora.gguf")
        from tools.gguf_patch_export import extract_lora_from_replacements
        try:
            res = await asyncio.to_thread(
                extract_lora_from_replacements,
                src_path,
                replacements,
                dst_path,
                rank=max(1, min(64, int(body.get("rank") or 8))),
                dtype=str(body.get("dtype") or "f16"),
            )
        except Exception as exc:
            return _err(f"LoRA export failed: {exc}", 500)
        return web.json_response({"success": True, **res})

    dst_path = str(out_dir / f"{stem}-patched-{int(time.time())}.gguf")

    from tools.gguf_patch_export import export_patched_gguf
    try:
        res = await asyncio.to_thread(export_patched_gguf, src_path, dst_path, replacements)
    except Exception as exc:
        return _err(f"GGUF patch export failed: {exc}", 500)
    return web.json_response({"success": True, **res})


async def routing_diag(request: web.Request) -> web.Response:
    try:
        st, data = await _proxy_llama("GET", "/diag/routing", timeout=10.0)
        return web.json_response({"success": st == 200, "diag": data}, status=st)
    except Exception as exc:
        return _err(f"routing diag unavailable: {exc}", 502)


async def gguf_scan_api(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    path = _resolve_model_or_path(body)
    if not path:
        return _err("model or path not found", 404)
    from tools.moe_scanner import scan_gguf
    try:
        rep = await asyncio.to_thread(
            scan_gguf,
            path,
            layer_start=body.get("layer_start"),
            layer_end=body.get("layer_end"),
            top_n=int(body.get("top_n") or 25),
        )
        return web.json_response({"success": True, "scan": rep})
    except Exception as exc:
        return _err(f"scan failed: {exc}", 500)


async def gguf_diff_api(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    pa = body.get("path_a")
    pb = body.get("path_b")
    if not pa or not pb:
        return _err("path_a and path_b required")
    from tools.gguf_diff import diff_ggufs
    try:
        rep = await asyncio.to_thread(
            diff_ggufs, llama_cfg.resolve_path(pa), llama_cfg.resolve_path(pb),
            compare_data=bool(body.get("compare_data", False)),
        )
        return web.json_response({"success": True, "diff": rep})
    except Exception as exc:
        return _err(f"diff failed: {exc}", 500)


async def damage_map_run(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        body = {}
    edit_spec = body.get("edit")
    if not isinstance(edit_spec, dict) or not edit_spec.get("t"):
        return _err("'edit' spec with 't' (tensor name) is required")
    seed = int(body.get("seed") or 42)
    max_tok = max(8, min(512, int(body.get("max_tokens") or 96)))
    probes = body.get("probes")
    suite_id = str(body.get("suite_id") or "").strip()
    if not (isinstance(probes, list) and probes) and suite_id:
        from services.lab_datasets import get_test_suite
        ts_obj = get_test_suite(suite_id)
        if not ts_obj:
            return _err(f"Test suite '{suite_id}' not found", 404)
        probes = ts_obj.get("cases") or []
        seed = int(body.get("seed") or ts_obj.get("seed") or 42)
        max_tok = max(8, min(512, int(body.get("max_tokens") or ts_obj.get("max_tokens") or max_tok)))

    from tools.damage_map import DEFAULT_PROBES, run_probe_suite, score_probe_results
    suite = probes if isinstance(probes, list) and probes else DEFAULT_PROBES

    async def infer(prompt: str, s: int, temp: float) -> str:
        req = {
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temp,
            "seed": s,
            "max_tokens": max_tok,
            "cache_prompt": False,
            "stream": False,
        }
        st, resp = await _proxy_llama("POST", "/v1/chat/completions", json_body=req, timeout=60.0)
        if st != 200 or not isinstance(resp, dict):
            return ""
        ch = (resp.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        return str(msg.get("content") or "")

    control_after = None
    try:
        before = await run_probe_suite(infer, suite, seed=seed)
        st, ed = await _proxy_llama("POST", "/weights/edit", json_body=edit_spec, timeout=30.0)
        if st != 200:
            return web.json_response(ed, status=st)
        after = await run_probe_suite(infer, suite, seed=seed)
        await _proxy_llama("POST", "/weights/restore", json_body={}, timeout=30.0)

        ctrl_spec = body.get("control_edit")
        if isinstance(ctrl_spec, dict) and ctrl_spec.get("t"):
            cs, _ = await _proxy_llama("POST", "/weights/edit", json_body=ctrl_spec, timeout=30.0)
            if cs == 200:
                control_after = await run_probe_suite(infer, suite, seed=seed)
                await _proxy_llama("POST", "/weights/restore", json_body={}, timeout=30.0)
    except Exception as exc:
        try:
            await _proxy_llama("POST", "/weights/restore", json_body={}, timeout=15.0)
        except Exception:
            pass
        return _err(f"damage map run failed: {exc}", 500)

    summary = score_probe_results(
        [r.passed for r in before],
        [r.passed for r in after],
        [r.passed for r in control_after] if control_after else None,
    )
    job_id = f"dm-{int(time.time())}"
    payload = {
        "job_id": job_id,
        "suite_id": suite_id,
        "summary": summary,
        "rows": [
            {
                "id": b.probe_id,
                "before_ok": b.passed,
                "after_ok": a.passed,
                "before_out": b.output[:240],
                "after_out": a.output[:240],
            }
            for b, a in zip(before, after)
        ],
    }
    _DAMAGE_JOBS[job_id] = payload
    return web.json_response({"success": True, **payload})


async def damage_map_list(request: web.Request) -> web.Response:
    return web.json_response({"success": True, "jobs": list(_DAMAGE_JOBS.values())[-10:]})


async def evolve_archive_get(request: web.Request) -> web.Response:
    from services.self_improve import harness_evolve
    target = str(request.query.get("target") or "").strip()
    if not target:
        return web.json_response({"success": True, "targets": harness_evolve.list_targets()})
    return web.json_response({"success": True, "archive": harness_evolve.get_archive(target)})


async def evolve_propose(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    target = str(body.get("target") or "").strip()
    kind = str(body.get("kind") or "skill").strip()
    if not target:
        return _err("'target' is required")
    from services.self_improve import harness_evolve
    base_text = harness_evolve.read_target_artifact(target, kind)
    candidate_text = body.get("candidate_text")
    if not isinstance(candidate_text, str) or not candidate_text.strip():
        candidate_text = harness_evolve.propose_heuristic_mutation(base_text)

    async def infer_with_artifact(artifact_text: str, prompt: str, s: int, temp: float) -> str:
        msgs = []
        if artifact_text.strip():
            msgs.append({"role": "system", "content": artifact_text})
        msgs.append({"role": "user", "content": prompt})
        req = {
            "messages": msgs,
            "temperature": temp,
            "seed": s,
            "max_tokens": 128,
            "stream": False,
        }
        st, resp = await _proxy_llama("POST", "/v1/chat/completions", json_body=req, timeout=45.0)
        if st != 200 or not isinstance(resp, dict):
            return ""
        ch = (resp.get("choices") or [{}])[0]
        return str((ch.get("message") or {}).get("content") or "")

    probes = body.get("probes")
    suite_id = str(body.get("suite_id") or "").strip()
    if not (isinstance(probes, list) and probes) and suite_id:
        from services.lab_datasets import get_test_suite
        ts_obj = get_test_suite(suite_id)
        if not ts_obj:
            return _err(f"Test suite '{suite_id}' not found", 404)
        probes = ts_obj.get("cases") or []
    try:
        res = await harness_evolve.evaluate_and_archive(
            target,
            kind,
            candidate_text,
            infer_with_artifact,
            note=str(body.get("note") or ""),
            parent_id=body.get("parent_id"),
            probes=probes,
            seed=int(body.get("seed") or 42),
            auto_promote=bool(body.get("auto_promote", True)),
        )
        return web.json_response({"success": True, **res})
    except Exception as exc:
        return _err(f"harness evolution failed: {exc}", 500)


async def evolve_rollback(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    target = str(body.get("target") or "").strip()
    node_id = str(body.get("node_id") or "").strip()
    if not target or not node_id:
        return _err("'target' and 'node_id' are required")
    from services.self_improve import harness_evolve
    try:
        return web.json_response(harness_evolve.rollback_to_node(target, node_id))
    except FileNotFoundError as exc:
        return _err(str(exc), 404)


def _resolve_model_or_path(body: dict[str, Any]) -> str:
    raw = str(body.get("path") or "").strip()
    if not raw and body.get("model"):
        mcfg = llama_cfg.model_cfg(str(body["model"]))
        raw = str(mcfg.get("path") or "")
    if not raw:
        return ""
    p = llama_cfg.resolve_path(raw)
    return p if Path(p).exists() else ""


async def gguf_export_cvec(request: web.Request) -> web.Response:
    """Export an extracted activation contrast vector as a llama.cpp Control Vector `.cvec.gguf`."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    src = _resolve_model_or_path(body)
    if not src:
        return _err("source model or path not found", 404)
    direction = body.get("direction")
    if not isinstance(direction, (list, dict)) or not direction:
        return _err("'direction' vector (array or {layer: vector}) is required")
    dst_raw = str(body.get("dst") or "").strip()
    dst = llama_cfg.resolve_path(dst_raw) if dst_raw else str(_export_dir() / f"{Path(src).stem}-steer-{int(time.time())}.cvec.gguf")
    rng_raw = str(body.get("layer_range") or "").strip()
    layer_range = None
    if rng_raw:
        pts = [int(x) for x in rng_raw.replace(",", " ").split() if x.lstrip("-").isdigit()]
        if len(pts) == 2:
            layer_range = (pts[0], pts[1])
    from tools.gguf_patch_export import export_control_vector
    try:
        res = await asyncio.to_thread(
            export_control_vector,
            src,
            dst,
            direction,
            layer_range=layer_range,
            alpha=float(body.get("alpha", 1.0)),
        )
        return web.json_response({"success": True, **res})
    except Exception as exc:
        return _err(f"Control vector export failed: {exc}", 500)


async def lab_stacks_get(request: web.Request) -> web.Response:
    """Return full TeleLab Stack & Export catalog (LoRAs, Control Vectors, Patched GGUFs, Named Stacks)."""
    from llamacpp import telelab_catalog
    cat = telelab_catalog.load_catalog()
    models = {
        k: {
            "telelab_stack": str(v.get("telelab_stack") or ""),
            "lora_init_without_apply": bool(v.get("lora_init_without_apply", False)),
        }
        for k, v in llama_cfg.models().items() if isinstance(v, dict)
    }
    return web.json_response({"success": True, **cat, "models": models})


async def lab_stacks_save(request: web.Request) -> web.Response:
    """Create or update a named TeleLab Stack in `manifest.json`."""
    from llamacpp import telelab_catalog
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    stack_id = str(body.get("stack_id") or body.get("id") or "").strip()
    try:
        stack = telelab_catalog.save_stack(
            stack_id,
            description=str(body.get("description") or ""),
            adapters=body.get("adapters") or [],
            control_vectors=body.get("control_vectors") or [],
            control_vector_layer_range=str(body.get("control_vector_layer_range") or ""),
            layer_drop_range=str(body.get("layer_drop_range") or ""),
            path_override=str(body.get("path_override") or ""),
            lora_init_without_apply=bool(body.get("lora_init_without_apply", False)),
            model=str(body.get("model") or ""),
        )
    except ValueError as exc:
        return _err(str(exc), 400)
    return web.json_response({"success": True, "stack": stack, "catalog": telelab_catalog.load_catalog()})


async def lab_stacks_delete(request: web.Request) -> web.Response:
    from llamacpp import telelab_catalog
    sid = str(request.match_info.get("stack_id") or "").strip()
    if not telelab_catalog.delete_stack(sid):
        return _err(f"Stack '{sid}' not found", 404)
    return web.json_response({"success": True, "deleted": sid, "catalog": telelab_catalog.load_catalog()})


async def lab_stacks_assign(request: web.Request) -> web.Response:
    """Enable/assign a TeleLab Stack or single exported artifact as a model's `telelab_stack` in `settings.json`."""
    from llamacpp import telelab_catalog
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    raw_model = str(body.get("model") or llama_cfg.default_model() or "").strip()
    resolved = llama_cfg.resolve_model(raw_model)
    if not resolved:
        return _err(f"Unknown model '{raw_model}'", 404)
    stack_id = str(body.get("telelab_stack") if "telelab_stack" in body else (body.get("stack_id") or "")).strip()

    # Clear legacy manual override keys on that model when switching to unified TeleLab stack
    # so there are never conflicting settings in two places.
    written = False
    try:
        from PySide6.QtWidgets import QApplication
        if QApplication.instance() is not None:
            from tray.qt_helpers import patch_settings, remove_path
            patch_settings(f"llamacpp.models.{resolved}.telelab_stack", stack_id)
            for legacy_k in ("lora", "lora_scale", "control_vector", "control_vector_scaled", "control_vector_layer_range"):
                remove_path(f"llamacpp.models.{resolved}.{legacy_k}")
            written = True
    except Exception:
        written = False

    if not written:
        cur = app_config._load()
        m_node = cur.setdefault("llamacpp", {}).setdefault("models", {}).setdefault(resolved, {})
        if stack_id:
            m_node["telelab_stack"] = stack_id
        else:
            m_node.pop("telelab_stack", None)
        for legacy_k in ("lora", "lora_scale", "control_vector", "control_vector_scaled", "control_vector_layer_range"):
            m_node.pop(legacy_k, None)
        app_config._save(cur)
        app_config.reload()

    return web.json_response({
        "success": True,
        "model": resolved,
        "telelab_stack": stack_id,
        "summary": telelab_catalog.describe_selection(stack_id),
    })


async def _read_import_body(request: web.Request, id_field: str) -> dict[str, Any]:
    """Parse either JSON body or multipart/form-data file upload for CSV/JSONL/JSON imports."""
    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        out: dict[str, Any] = {}
        while True:
            part = await reader.next()
            if part is None:
                break
            name = str(part.name or "")
            raw = await part.read(decode=False)
            txt = raw.decode("utf-8", errors="replace")
            if name in ("file", "content"):
                out["content"] = txt
                if part.filename and "." in part.filename and not out.get("format"):
                    out["format"] = part.filename.rsplit(".", 1)[-1].lower()
                if part.filename and not out.get(id_field):
                    out[id_field] = Path(part.filename).stem
            else:
                out[name] = txt.strip()
        return out
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError("JSON object required")
    return body


async def lab_datasets_list(request: web.Request) -> web.Response:
    from services.lab_datasets import list_datasets
    return web.json_response({"success": True, "datasets": list_datasets()})


async def lab_datasets_get(request: web.Request) -> web.Response:
    from services.lab_datasets import get_dataset
    did = str(request.match_info.get("dataset_id") or "").strip()
    try:
        ds = get_dataset(did)
    except ValueError as exc:
        return _err(str(exc), 400)
    if not ds:
        return _err(f"Dataset '{did}' not found", 404)
    return web.json_response({"success": True, "dataset": ds})


async def lab_datasets_save(request: web.Request) -> web.Response:
    from services.lab_datasets import list_datasets, save_dataset
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    did = str(body.get("id") or body.get("dataset_id") or "").strip()
    try:
        ds = save_dataset(
            did,
            name=str(body.get("name") or ""),
            category=str(body.get("category") or "Custom"),
            description=str(body.get("description") or ""),
            rows=body.get("rows"),
            prompts_pos=body.get("prompts_pos"),
            prompts_neg=body.get("prompts_neg"),
            prompts_neutral=body.get("prompts_neutral"),
            default_alpha=float(body.get("default_alpha", 0.8)),
            target_pattern=str(body.get("target_pattern") or ""),
        )
    except ValueError as exc:
        return _err(str(exc), 400)
    return web.json_response({"success": True, "dataset": ds, "datasets": list_datasets()})


async def lab_datasets_import(request: web.Request) -> web.Response:
    from services.lab_datasets import import_dataset_text, list_datasets
    try:
        body = await _read_import_body(request, "dataset_id")
    except Exception as exc:
        return _err(f"invalid import payload: {exc}", 400)
    did = str(body.get("dataset_id") or body.get("id") or "").strip()
    content = str(body.get("content") or "")
    try:
        ds = import_dataset_text(
            did,
            content,
            fmt=str(body.get("format") or ""),
            name=str(body.get("name") or ""),
            category=str(body.get("category") or "Imported"),
            description=str(body.get("description") or ""),
            default_alpha=float(body.get("default_alpha") or 0.8),
        )
    except Exception as exc:
        return _err(f"dataset import failed: {exc}", 400)
    return web.json_response({"success": True, "dataset": ds, "datasets": list_datasets()})


async def lab_datasets_export(request: web.Request) -> web.Response:
    from services.lab_datasets import export_dataset_text
    did = str(request.match_info.get("dataset_id") or "").strip()
    fmt = str(request.query.get("format") or "csv").strip().lower()
    try:
        payload, ctype = export_dataset_text(did, fmt=fmt)
    except FileNotFoundError as exc:
        return _err(str(exc), 404)
    except ValueError as exc:
        return _err(str(exc), 400)
    ext = "jsonl" if fmt == "jsonl" else ("json" if fmt == "json" else "csv")
    return web.Response(
        text=payload,
        content_type=ctype,
        headers={"Content-Disposition": f'attachment; filename="{did}.{ext}"'},
    )


async def lab_datasets_delete(request: web.Request) -> web.Response:
    from services.lab_datasets import delete_dataset, list_datasets
    did = str(request.match_info.get("dataset_id") or "").strip()
    try:
        ok = delete_dataset(did)
    except ValueError as exc:
        return _err(str(exc), 400)
    if not ok:
        return _err(f"Dataset '{did}' not found", 404)
    return web.json_response({"success": True, "deleted": did, "datasets": list_datasets()})


async def lab_tests_list(request: web.Request) -> web.Response:
    from services.lab_datasets import list_test_suites
    return web.json_response({"success": True, "suites": list_test_suites()})


async def lab_tests_get(request: web.Request) -> web.Response:
    from services.lab_datasets import get_test_suite
    sid = str(request.match_info.get("suite_id") or "").strip()
    try:
        ts = get_test_suite(sid)
    except ValueError as exc:
        return _err(str(exc), 400)
    if not ts:
        return _err(f"Test suite '{sid}' not found", 404)
    return web.json_response({"success": True, "suite": ts})


async def lab_tests_save(request: web.Request) -> web.Response:
    from services.lab_datasets import list_test_suites, save_test_suite
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    sid = str(body.get("id") or body.get("suite_id") or "").strip()
    try:
        ts = save_test_suite(
            sid,
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            cases=body.get("cases") or body.get("probes"),
            seed=int(body.get("seed") or 42),
            max_tokens=int(body.get("max_tokens") or 128),
        )
    except ValueError as exc:
        return _err(str(exc), 400)
    return web.json_response({"success": True, "suite": ts, "suites": list_test_suites()})


async def lab_tests_import(request: web.Request) -> web.Response:
    from services.lab_datasets import import_test_suite_text, list_test_suites
    try:
        body = await _read_import_body(request, "suite_id")
    except Exception as exc:
        return _err(f"invalid import payload: {exc}", 400)
    sid = str(body.get("suite_id") or body.get("id") or "").strip()
    content = str(body.get("content") or "")
    try:
        ts = import_test_suite_text(
            sid,
            content,
            fmt=str(body.get("format") or ""),
            name=str(body.get("name") or ""),
            description=str(body.get("description") or ""),
            seed=int(body.get("seed") or 42),
            max_tokens=int(body.get("max_tokens") or 128),
        )
    except Exception as exc:
        return _err(f"test suite import failed: {exc}", 400)
    return web.json_response({"success": True, "suite": ts, "suites": list_test_suites()})


async def lab_tests_export(request: web.Request) -> web.Response:
    from services.lab_datasets import export_test_suite_text
    sid = str(request.match_info.get("suite_id") or "").strip()
    fmt = str(request.query.get("format") or "csv").strip().lower()
    try:
        payload, ctype = export_test_suite_text(sid, fmt=fmt)
    except FileNotFoundError as exc:
        return _err(str(exc), 404)
    except ValueError as exc:
        return _err(str(exc), 400)
    ext = "jsonl" if fmt == "jsonl" else ("json" if fmt == "json" else "csv")
    return web.Response(
        text=payload,
        content_type=ctype,
        headers={"Content-Disposition": f'attachment; filename="{sid}.{ext}"'},
    )


async def lab_tests_delete(request: web.Request) -> web.Response:
    from services.lab_datasets import delete_test_suite, list_test_suites
    sid = str(request.match_info.get("suite_id") or "").strip()
    try:
        ok = delete_test_suite(sid)
    except ValueError as exc:
        return _err(str(exc), 400)
    if not ok:
        return _err(f"Test suite '{sid}' not found", 404)
    return web.json_response({"success": True, "deleted": sid, "suites": list_test_suites()})


async def lab_tests_run(request: web.Request) -> web.Response:
    """Run any test suite in `current`, `lora_vs_zero` (A/B hot-toggle), or `edit` mode."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return _err("JSON object required")
    from services.lab_datasets import get_test_suite
    from tools.damage_map import DEFAULT_PROBES, run_probe_suite, score_probe_results

    suite_id = str(body.get("suite_id") or "").strip()
    ts_obj = get_test_suite(suite_id) if suite_id else None
    if suite_id and not ts_obj:
        return _err(f"Test suite '{suite_id}' not found", 404)
    cases = body.get("cases") or (ts_obj.get("cases") if ts_obj else None) or DEFAULT_PROBES
    seed = int(body.get("seed") or (ts_obj.get("seed") if ts_obj else 42) or 42)
    max_tok = max(8, min(512, int(body.get("max_tokens") or (ts_obj.get("max_tokens") if ts_obj else 128) or 128)))
    mode = str(body.get("mode") or "current").strip().lower()

    if mode == "edit":
        return await damage_map_run(request)

    async def infer(prompt: str, s: int, temp: float) -> str:
        req = {
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temp,
            "seed": s,
            "max_tokens": max_tok,
            "cache_prompt": False,
            "stream": False,
        }
        st, resp = await _proxy_llama("POST", "/v1/chat/completions", json_body=req, timeout=60.0)
        if st != 200 or not isinstance(resp, dict):
            return ""
        ch = (resp.get("choices") or [{}])[0]
        return str(((ch.get("message") or {}).get("content")) or "")

    if mode == "lora_vs_zero":
        st_l, data_l = await _proxy_llama("GET", "/lora-adapters", timeout=10.0)
        adapters = data_l if isinstance(data_l, list) else (data_l.get("adapters") if isinstance(data_l, dict) else [])
        if st_l != 200 or not adapters:
            return _err("No runtime LoRA adapters loaded to compare on vs off (0.0)", 400)
        orig_scales = [{"id": a["id"], "scale": float(a.get("scale", 1.0))} for a in adapters]
        zero_scales = [{"id": a["id"], "scale": 0.0} for a in adapters]
        try:
            await _proxy_llama("POST", "/lora-adapters", json_body=zero_scales, timeout=15.0)
            before = await run_probe_suite(infer, cases, seed=seed)
            await _proxy_llama("POST", "/lora-adapters", json_body=orig_scales, timeout=15.0)
            after = await run_probe_suite(infer, cases, seed=seed)
        except Exception as exc:
            try:
                await _proxy_llama("POST", "/lora-adapters", json_body=orig_scales, timeout=10.0)
            except Exception:
                pass
            return _err(f"LoRA comparison failed: {exc}", 502)

        summary = score_probe_results([r.passed for r in before], [r.passed for r in after])
        rows = [
            {
                "id": b.probe_id,
                "before_ok": b.passed,
                "after_ok": a.passed,
                "before_out": b.output[:240],
                "after_out": a.output[:240],
            }
            for b, a in zip(before, after)
        ]
        job_id = f"tr-{int(time.time())}"
        payload = {"job_id": job_id, "mode": mode, "suite_id": suite_id, "summary": summary, "rows": rows}
        _DAMAGE_JOBS[job_id] = payload
        return web.json_response({"success": True, **payload})

    # mode == "current": evaluate currently loaded model once
    try:
        res = await run_probe_suite(infer, cases, seed=seed)
    except Exception as exc:
        return _err(f"Suite evaluation failed: {exc}", 502)
    outcomes = [r.passed for r in res]
    summary = {
        "n": len(res),
        "pass_before": sum(outcomes),
        "pass_after": sum(outcomes),
        "accuracy_before": round(sum(outcomes) / max(1, len(res)), 4),
        "accuracy_after": round(sum(outcomes) / max(1, len(res)), 4),
        "accuracy_delta": 0.0,
        "discordant_gain_n01": 0,
        "discordant_loss_n10": 0,
        "mcnemar_p": 1.0,
        "verdict": "ALL_PASS" if all(outcomes) else f"{sum(outcomes)}/{len(res)} PASSED",
    }
    rows = [
        {
            "id": r.probe_id,
            "before_ok": r.passed,
            "after_ok": r.passed,
            "before_out": r.output[:240],
            "after_out": r.output[:240],
        }
        for r in res
    ]
    return web.json_response({"success": True, "mode": "current", "suite_id": suite_id, "summary": summary, "rows": rows})


async def lab_gguf_export_delete(request: web.Request) -> web.Response:
    """Safely delete a generated `.lora.gguf`, `.cvec.gguf`, or exported `.gguf` inside `_export_dir()`."""
    fn = str(request.match_info.get("filename") or "").strip()
    if not fn or Path(fn).name != fn or not fn.lower().endswith(".gguf"):
        return _err("invalid export filename (must end with .gguf)", 400)
    exp = _export_dir().resolve()
    target = (exp / fn).resolve()
    if target.parent != exp or not target.exists():
        return _err(f"Export file '{fn}' not found", 404)
    target.unlink()
    from llamacpp import telelab_catalog
    return web.json_response({"success": True, "deleted": fn, "catalog": telelab_catalog.load_catalog()})


async def lab_stack_preview(request: web.Request) -> web.Response:
    """Preview resolved argv flags, env vars, and estimated memory for a Stack."""
    from llamacpp import argv as llama_argv, telelab_catalog
    sid = str(request.match_info.get("stack_id") or "").strip()
    model = str(request.query.get("model") or llama_cfg.default_model() or "").strip()
    mode = str(request.query.get("mode") or "vram_ram").strip()
    ov, scales = telelab_catalog.resolve_stack_overrides({"telelab_stack": sid})
    preview: dict[str, Any] = {
        "success": True,
        "stack_id": sid,
        "description": telelab_catalog.describe_selection(sid),
        "overrides": ov,
        "lora_scales": scales,
    }
    if model:
        try:
            preview["argv"] = llama_argv.build_argv(model, {"telelab_stack": sid})
        except Exception as exc:
            preview["argv_error"] = str(exc)
        try:
            preview["estimate"] = estimate_memory_for_op(model=model, mode=mode, telelab_stack=sid)
        except Exception as exc:
            preview["estimate_error"] = str(exc)
    return web.json_response(preview)


async def lab_batch_build(request: web.Request) -> web.Response:
    """Build multiple behavior `.lora.gguf`/`.cvec.gguf` packs from dataset IDs, bundle into a Stack, and optionally run a test suite."""
    from llamacpp import telelab_catalog
    from services.lab_datasets import dataset_prompts, get_dataset
    from tools.ablate_gguf import project_out_harmless, select_best_contrast_layer
    from tools.gguf_patch_export import export_ablation_lora, export_control_vector

    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")
    items = body.get("datasets") or []
    if not isinstance(items, list) or not items:
        return _err("'datasets' non-empty list is required")

    src = _resolve_model_or_path(body)
    if not src:
        import process
        sup = getattr(process, "_SUPERVISOR", None)
        model = str(body.get("model") or (sup.active_model() if sup else "") or llama_cfg.default_model() or "")
        src = _resolve_model_or_path({"model": model})
    else:
        model = str(body.get("model") or llama_cfg.default_model() or "")
    if not src:
        return _err("source model GGUF not found", 404)

    out_dir = _export_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    fmt = str(body.get("format") or "lora").strip().lower()
    is_cvec = fmt in ("cvec", "cvec_gguf", "controlvector")
    projected = bool(body.get("projected", True))
    built_adapters: list[list[Any]] = []
    built_cvecs: list[list[Any]] = []
    built_results: list[dict[str, Any]] = []

    for entry in items:
        if isinstance(entry, str):
            ds_id, alpha_ov = entry, None
        elif isinstance(entry, dict):
            ds_id, alpha_ov = str(entry.get("dataset_id") or entry.get("id") or ""), entry.get("alpha")
        else:
            continue
        ds = get_dataset(ds_id)
        if not ds:
            return _err(f"Dataset '{ds_id}' not found", 404)
        pos, neg, neu = dataset_prompts(ds_id)
        alpha = float(alpha_ov if alpha_ov is not None else ds.get("default_alpha", 0.8))

        st, act = await _proxy_llama("POST", "/weights/activations", json_body={"prompts_pos": pos, "prompts_neg": neg, "layer": -1}, timeout=90.0)
        if st != 200 or not isinstance(act, dict) or not act.get("layers"):
            return _err(f"activation extraction failed for '{ds_id}' (load a model in TeleLab first)", 502)
        layer, direction = select_best_contrast_layer(act["layers"], act.get("n_layers"))
        if projected:
            nst, nact = await _proxy_llama("POST", "/weights/activations", json_body={"prompts_pos": neu or neg, "layer": layer}, timeout=60.0)
            if nst == 200 and isinstance(nact, dict):
                nvec = (nact.get("layers") or {}).get(str(layer))
                if isinstance(nvec, list) and len(nvec) == len(direction):
                    direction = project_out_harmless(direction, nvec)

        safe_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", ds_id).strip("-")
        try:
            if is_cvec:
                dst = str(out_dir / f"{Path(src).stem}-{safe_slug}.cvec.gguf")
                res = await asyncio.to_thread(export_control_vector, src, dst, direction, alpha=alpha)
                built_cvecs.append([Path(dst).name, alpha])
            else:
                dst = str(out_dir / f"{Path(src).stem}-{safe_slug}.lora.gguf")
                pat = str(body.get("pattern") or ds.get("target_pattern") or "").strip() or None
                res = await asyncio.to_thread(export_ablation_lora, src, dst, direction, alpha=alpha, pattern=pat)
                built_adapters.append([Path(dst).name, alpha])
        except (ValueError, FileNotFoundError) as exc:
            return _err(f"pack build failed for '{ds_id}': {exc}", 400)
        built_results.append({"dataset_id": ds_id, "layer": layer, "alpha": alpha, "dst": dst, **res})

    stack = None
    stack_id = str(body.get("stack_id") or "").strip()
    if stack_id:
        stack = telelab_catalog.save_stack(
            stack_id,
            description=str(body.get("description") or f"Built from {', '.join(r['dataset_id'] for r in built_results)}"),
            adapters=built_adapters,
            control_vectors=built_cvecs,
            model=model,
        )

    return web.json_response({
        "success": True,
        "built": built_results,
        "stack": stack,
        "catalog": telelab_catalog.load_catalog(),
    })


def register_routes(app: web.Application) -> None:
    if lab_guard_middleware not in app.middlewares:
        app.middlewares.append(lab_guard_middleware)
    app.router.add_get("/api/lab/status", lab_status)
    app.router.add_get("/api/lab/estimate", lab_estimate)
    app.router.add_get("/api/lab/gguf/files", lab_gguf_files)
    app.router.add_get("/api/lab/stacks", lab_stacks_get)
    app.router.add_post("/api/lab/stacks", lab_stacks_save)
    app.router.add_get("/api/lab/stacks/{stack_id}/preview", lab_stack_preview)
    app.router.add_post("/api/lab/stacks/assign", lab_stacks_assign)
    app.router.add_delete("/api/lab/stacks/{stack_id}", lab_stacks_delete)
    app.router.add_get("/api/lab/datasets", lab_datasets_list)
    app.router.add_post("/api/lab/datasets", lab_datasets_save)
    app.router.add_post("/api/lab/datasets/import", lab_datasets_import)
    app.router.add_get("/api/lab/datasets/{dataset_id}", lab_datasets_get)
    app.router.add_get("/api/lab/datasets/{dataset_id}/export", lab_datasets_export)
    app.router.add_delete("/api/lab/datasets/{dataset_id}", lab_datasets_delete)
    app.router.add_get("/api/lab/tests", lab_tests_list)
    app.router.add_post("/api/lab/tests", lab_tests_save)
    app.router.add_post("/api/lab/tests/import", lab_tests_import)
    app.router.add_post("/api/lab/tests/run", lab_tests_run)
    app.router.add_get("/api/lab/tests/{suite_id}", lab_tests_get)
    app.router.add_get("/api/lab/tests/{suite_id}/export", lab_tests_export)
    app.router.add_delete("/api/lab/tests/{suite_id}", lab_tests_delete)
    app.router.add_post("/api/lab/pipelines/batch-build", lab_batch_build)
    app.router.add_get("/api/lab/fs/browse", lab_fs_browse)
    app.router.add_post("/api/lab/model/load", lab_model_load)
    app.router.add_post("/api/lab/model/unload", lab_model_unload)
    app.router.add_post("/api/lab/chat", lab_chat)
    app.router.add_get("/api/lab/weights/tensors", weights_tensors)
    app.router.add_get("/api/lab/weights/read", weights_read)
    app.router.add_get("/api/lab/weights/stats", weights_stats)
    app.router.add_get("/api/lab/weights/timeline", weights_timeline)
    app.router.add_post("/api/lab/weights/edit", weights_edit)
    app.router.add_post("/api/lab/weights/undo", weights_undo)
    app.router.add_post("/api/lab/weights/restore", weights_restore)
    app.router.add_post("/api/lab/weights/layer-mask", weights_layer_mask)
    app.router.add_post("/api/lab/weights/layer-profile", weights_layer_profile)
    app.router.add_post("/api/lab/weights/ablate-batch", weights_ablate_batch)
    app.router.add_post("/api/lab/weights/activations", weights_activations)
    app.router.add_get("/api/lab/weights/ablate-presets", weights_ablate_presets)
    app.router.add_post("/api/lab/weights/ablate-pipeline", weights_ablate_pipeline)
    app.router.add_post("/api/lab/weights/export", weights_export)
    app.router.add_get("/api/lab/lora", lora_list)
    app.router.add_post("/api/lab/lora", lora_update)
    app.router.add_get("/api/lab/routing", routing_diag)
    app.router.add_post("/api/lab/gguf/scan", gguf_scan_api)
    app.router.add_post("/api/lab/gguf/diff", gguf_diff_api)
    app.router.add_post("/api/lab/gguf/offline-ablate", gguf_offline_ablate)
    app.router.add_post("/api/lab/gguf/extract-lora", gguf_extract_lora)
    app.router.add_post("/api/lab/gguf/export-cvec", gguf_export_cvec)
    app.router.add_delete("/api/lab/gguf/export/{filename}", lab_gguf_export_delete)
    app.router.add_post("/api/lab/damage-map/run", damage_map_run)
    app.router.add_get("/api/lab/damage-map/status", damage_map_list)
    app.router.add_get("/api/lab/evolve/archive", evolve_archive_get)
    app.router.add_post("/api/lab/evolve/propose", evolve_propose)
    app.router.add_post("/api/lab/evolve/rollback", evolve_rollback)
