"""AIOHTTP routes for the Telecode Model Lab & Live Weight Editor (`/api/lab/*`).

All mutating endpoints are guarded against foreign browser `Origin` headers
and proxy to llama-server's engine-native `--live-weights` endpoints using the
ephemeral `X-Telecode-Owner` token owned by `LlamaSupervisor`.
"""
from __future__ import annotations

import asyncio
import json
import logging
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
            "moe_cache_mib": 0,
            "cpu_moe": False,
            "n_cpu_moe": "",
            "load_mode": "none" if live_weights else "auto",
            "live_weights": live_weights,
            "routing_trace": routing_trace,
        }
        return norm, ov

    if norm == "vram":
        ngl = data.get("n_gpu_layers")
        ov = {
            "fit": "off",
            "n_gpu_layers": int(ngl) if ngl not in (None, "") else 999,
            "kv_offload": True,
            "op_offload": True,
            "moe_hybrid": False,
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
        return norm, ov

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
    return norm, ov


async def lab_status(request: web.Request) -> web.Response:
    import process
    sup = getattr(process, "_SUPERVISOR", None)
    active = sup.active_model() if sup else ""
    alive = sup.alive() if sup else False
    placement = sup.placement_mode() if sup else ""
    lw_on = bool(alive and sup and sup.live_weights_token()) or llama_cfg.live_weights_enabled(active)
    return web.json_response({
        "success": True,
        "active_model": active,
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
                   }
                   for k, v in llama_cfg.models().items() if isinstance(v, dict)},
    })


async def lab_model_load(request: web.Request) -> web.Response:
    """Load or reload a registered model specifically for TeleLab in ram / vram / vram_ram mode."""
    import process
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return _err("JSON object required")
    model = str(body.get("model") or llama_cfg.default_model() or "").strip()
    if not model:
        return _err("No model selected and llamacpp.default_model is empty", 400)
    resolved = llama_cfg.resolve_model(model)
    if not resolved:
        return _err(f"Unknown model '{model}'", 404)
    try:
        norm_mode, overrides = build_placement_overrides(body.get("mode", "vram_ram"), body)
    except (ValueError, TypeError) as exc:
        return _err(str(exc), 400)
    try:
        sup = await process.get_supervisor()
        loaded = await sup.load_with_overrides(resolved, overrides, placement=norm_mode)
    except Exception as exc:
        return _err(f"Failed to load '{resolved}' in {norm_mode} mode: {exc}", 502)
    return web.json_response({
        "success": True,
        "active_model": loaded,
        "placement_mode": norm_mode,
        "server_alive": sup.alive(),
        "live_weights_enabled": bool(overrides.get("live_weights", True)),
        "overrides": {k: v for k, v in overrides.items() if k != "live_weights_token"},
    })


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
    """Offline zero-GPU vectorized rank-1 orthogonalization (`tools/gguf_patch_export.py`)."""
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
    dst_raw = str(body.get("dst") or "").strip()
    if dst_raw:
        dst = llama_cfg.resolve_path(dst_raw)
    else:
        src_p = Path(src)
        out_dir = _export_dir()
        dst = str(out_dir / f"{src_p.stem}.ablate-{int(time.time())}{src_p.suffix}")

    from tools.gguf_patch_export import orthogonalize_gguf_tensors
    try:
        res = await asyncio.to_thread(
            orthogonalize_gguf_tensors,
            src,
            dst,
            [float(x) for x in direction],
            pattern=str(body.get("pattern") or "") or None,
            alpha=float(body.get("alpha", 1.0)),
            axis=str(body.get("axis") or "auto"),
            preserve_norm=bool(body.get("preserve_norm", True)),
        )
        _append_journal({
            "ts": round(time.time(), 3),
            "action": "offline_ablate",
            "src": src,
            "dst": dst,
            "alpha": float(body.get("alpha", 1.0)),
            "tensors_patched": len(res.get("patched_tensors") or {}),
        })
        return web.json_response({"success": True, **res})
    except Exception as exc:
        return _err(f"offline ablate failed: {exc}", 500)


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
    try:
        st, data = await _proxy_llama("POST", "/weights/activations", json_body=body, timeout=60.0)
        return web.json_response(data, status=st)
    except Exception as exc:
        return _err(f"activation probe failed: {exc}", 502)


async def weights_ablate_presets(request: web.Request) -> web.Response:
    from tools.ablate_gguf import PRESET_CONTRASTS
    return web.json_response({"success": True, "presets": PRESET_CONTRASTS})


async def weights_ablate_pipeline(request: web.Request) -> web.Response:
    """One-click directional ablation/debiasing pipeline: activations -> auto layer -> norm-preserving batch project -> optional export."""
    try:
        body = await request.json()
    except Exception:
        return _err("invalid JSON body")
    if not isinstance(body, dict):
        return _err("JSON object required")

    from tools.ablate_gguf import PRESET_CONTRASTS, select_best_contrast_layer
    preset_key = str(body.get("preset") or "").strip()
    preset = PRESET_CONTRASTS.get(preset_key, {})
    pos = body.get("prompts_pos") or preset.get("pos") or []
    neg = body.get("prompts_neg") or preset.get("neg") or []
    direction = body.get("direction")
    chosen_layer = int(body.get("layer", -1))

    if not direction:
        if not pos or not neg:
            return _err("provide 'direction' or both 'prompts_pos' and 'prompts_neg' (or valid 'preset')")
        st, act = await _proxy_llama("POST", "/weights/activations", json_body={
            "prompts_pos": pos,
            "prompts_neg": neg,
            "layer": chosen_layer,
        }, timeout=90.0)
        if st != 200 or not isinstance(act, dict) or not act.get("layers"):
            return web.json_response(act if isinstance(act, dict) else {"error": "activation probe failed"}, status=st)
        chosen_layer, direction = select_best_contrast_layer(act["layers"], act.get("n_layers"))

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
        "alpha": ab_req["alpha"],
        "preserve_norm": ab_req["preserve_norm"],
        "hypothesis": hypothesis,
        "result": ab_res,
    })

    export_res = None
    if body.get("export") and isinstance(ab_res, dict) and ab_res.get("edited_tensors"):
        import process
        sup = getattr(process, "_SUPERVISOR", None)
        model = body.get("model") or (sup.active_model() if sup else llama_cfg.default_model())
        src_raw = (llama_cfg.model_cfg(model) or {}).get("path")
        if src_raw:
            src_path = llama_cfg.resolve_path(src_raw)
            replacements: dict[str, bytes] = {}
            for tname in ab_res["edited_tensors"]:
                est, payload = await _proxy_llama("GET", "/weights/export", params={"t": str(tname)}, raw_bytes=True, timeout=60.0)
                if est == 200:
                    replacements[str(tname)] = payload
            if replacements:
                out_dir = _export_dir()
                dst_path = str(out_dir / f"{Path(src_path).stem}-orthogonalized-{int(time.time())}.gguf")
                from tools.gguf_patch_export import export_patched_gguf
                export_res = await asyncio.to_thread(export_patched_gguf, src_path, dst_path, replacements)

    return web.json_response({
        "success": True,
        "chosen_layer": chosen_layer,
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
    probes = body.get("probes")

    from tools.damage_map import DEFAULT_PROBES, run_probe_suite, score_probe_results
    suite = probes if isinstance(probes, list) and probes else DEFAULT_PROBES

    async def infer(prompt: str, s: int, temp: float) -> str:
        req = {
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temp,
            "seed": s,
            "max_tokens": 96,
            "stream": False,
        }
        st, resp = await _proxy_llama("POST", "/v1/chat/completions", json_body=req, timeout=45.0)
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

    try:
        res = await harness_evolve.evaluate_and_archive(
            target,
            kind,
            candidate_text,
            infer_with_artifact,
            note=str(body.get("note") or ""),
            parent_id=body.get("parent_id"),
            probes=body.get("probes"),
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


def register_routes(app: web.Application) -> None:
    if lab_guard_middleware not in app.middlewares:
        app.middlewares.append(lab_guard_middleware)
    app.router.add_get("/api/lab/status", lab_status)
    app.router.add_post("/api/lab/model/load", lab_model_load)
    app.router.add_post("/api/lab/model/unload", lab_model_unload)
    app.router.add_get("/api/lab/weights/tensors", weights_tensors)
    app.router.add_get("/api/lab/weights/read", weights_read)
    app.router.add_get("/api/lab/weights/stats", weights_stats)
    app.router.add_get("/api/lab/weights/timeline", weights_timeline)
    app.router.add_post("/api/lab/weights/edit", weights_edit)
    app.router.add_post("/api/lab/weights/undo", weights_undo)
    app.router.add_post("/api/lab/weights/restore", weights_restore)
    app.router.add_post("/api/lab/weights/layer-mask", weights_layer_mask)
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
    app.router.add_post("/api/lab/damage-map/run", damage_map_run)
    app.router.add_get("/api/lab/damage-map/status", damage_map_list)
    app.router.add_get("/api/lab/evolve/archive", evolve_archive_get)
    app.router.add_post("/api/lab/evolve/propose", evolve_propose)
    app.router.add_post("/api/lab/evolve/rollback", evolve_rollback)
