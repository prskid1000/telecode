"""Shared catalog for TeleLab artifacts & Stacks across all supported formats.

Single source of truth (`data/live_weights/exports/manifest.json` + `./data/live_weights/exports/`):
- **LoRA Adapters** (`*.lora.gguf`, `general.type = "adapter"`) -> `--lora` + post-boot `POST /lora-adapters`
- **Control Vectors** (`*.cvec.gguf`, `general.architecture = "controlvector"`) -> `--control-vector-scaled` + `--control-vector-layer-range`
- **Patched / Tuned / Pruned Full GGUFs** (`*.gguf`) -> `--model` (`path` override)
- **Named Stacks** (`Stack A`, `Stack B`, ...) -> combine any mix of full GGUF override, multiple scaled LoRAs, scaled Control Vectors, layer ranges, and runtime flags.

TeleLab (`/lab`) authors artifacts and Stacks; Telecode Model Settings exposes one
single `telelab_stack` selector per model with zero duplicate editing controls.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from llamacpp import config as llama_cfg

_STACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")


def export_dir() -> Path:
    return Path(llama_cfg.resolve_path("./data/live_weights/exports"))


def manifest_path() -> Path:
    return export_dir() / "manifest.json"


def classify_gguf(p: Path) -> str:
    """Return `'lora'`, `'cvec'`, or `'gguf'` by filename + GGUF metadata inspection."""
    name = p.name.lower()
    if name.endswith(".lora.gguf"):
        return "lora"
    if name.endswith(".cvec.gguf") or "cvec" in name or "controlvector" in name or "control_vector" in name:
        return "cvec"
    try:
        from llamacpp.gguf_info import read_header
        hdr = read_header(str(p))
        kv = hdr.get("kv") or {}
        arch = str(kv.get("general.architecture") or "").lower()
        gtype = str(kv.get("general.type") or "").lower()
        if gtype == "adapter" or kv.get("adapter.type") == "lora":
            return "lora"
        if arch == "controlvector" or gtype == "controlvector" or any(
            str(t.get("name") or "").startswith("direction.") for t in (hdr.get("tensors") or [])[:4]
        ):
            return "cvec"
    except Exception:
        pass
    if "lora" in name:
        return "lora"
    return "gguf"


def _fmt_size(nbytes: int) -> str:
    if nbytes >= 1024 * 1024 * 1024:
        return f"{nbytes / (1024 ** 3):.2f} GiB"
    if nbytes >= 1024 * 1024:
        return f"{nbytes / (1024 ** 2):.1f} MiB"
    return f"{max(1, round(nbytes / 1024))} KiB"


def _normalize_scaled_pairs(items: Any) -> list[list[Any]]:
    out: list[list[Any]] = []
    for item in (items or []):
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            ref = str(item[0]).strip()
            if ref:
                out.append([ref, round(float(item[1]), 4)])
        elif isinstance(item, dict) and item.get("path"):
            out.append([str(item["path"]).strip(), round(float(item.get("scale", 1.0)), 4)])
        elif isinstance(item, str) and item.strip():
            out.append([item.strip(), 1.0])
    return out


def load_catalog() -> dict[str, Any]:
    """Return `{model, adapters, control_vectors, patched_ggufs, stacks}` from manifest + exports dir."""
    exp = export_dir()
    mpath = manifest_path()
    raw: dict[str, Any] = {}
    if mpath.exists():
        try:
            loaded = json.loads(mpath.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except Exception:
            raw = {}

    adapters_by_name: dict[str, dict[str, Any]] = {}
    for entry in raw.get("adapters") or []:
        if not isinstance(entry, dict):
            continue
        fn = str(entry.get("filename") or Path(str(entry.get("path") or "")).name).strip()
        if fn:
            adapters_by_name[fn] = dict(entry)

    cvecs_by_name: dict[str, dict[str, Any]] = {}
    for entry in raw.get("control_vectors") or []:
        if not isinstance(entry, dict):
            continue
        fn = str(entry.get("filename") or Path(str(entry.get("path") or "")).name).strip()
        if fn:
            cvecs_by_name[fn] = dict(entry)

    patched_ggufs: list[dict[str, Any]] = []
    if exp.exists():
        for fp in sorted(exp.glob("*.gguf"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = fp.stat()
            kind = classify_gguf(fp)
            if kind == "lora":
                cur = adapters_by_name.get(fp.name)
                if cur is None:
                    adapters_by_name[fp.name] = {
                        "id": fp.stem.replace(".lora", "").replace("-", "_"),
                        "category": "Exported LoRA",
                        "filename": fp.name,
                        "path": str(fp),
                        "alpha": 1.0,
                        "lora_kib": round(st.st_size / 1024, 1),
                    }
                else:
                    cur["path"] = str(fp)
                    cur["lora_kib"] = round(st.st_size / 1024, 1)
            elif kind == "cvec":
                cur = cvecs_by_name.get(fp.name)
                if cur is None:
                    cvecs_by_name[fp.name] = {
                        "id": fp.stem.replace(".cvec", "").replace("-", "_"),
                        "category": "Control Vector",
                        "filename": fp.name,
                        "path": str(fp),
                        "kib": round(st.st_size / 1024, 1),
                    }
                else:
                    cur["path"] = str(fp)
                    cur["kib"] = round(st.st_size / 1024, 1)
            else:
                patched_ggufs.append({
                    "filename": fp.name,
                    "path": str(fp),
                    "bytes": st.st_size,
                    "size_label": _fmt_size(st.st_size),
                })

    stacks: dict[str, dict[str, Any]] = {}
    raw_stacks = raw.get("stacks") or {}
    if isinstance(raw_stacks, dict):
        for sid, sdata in raw_stacks.items():
            if not isinstance(sdata, dict):
                continue
            stacks[str(sid)] = {
                "description": str(sdata.get("description") or ""),
                "path_override": str(sdata.get("path_override") or ""),
                "lora_init_without_apply": bool(sdata.get("lora_init_without_apply", False)),
                "adapters": _normalize_scaled_pairs(sdata.get("adapters")),
                "control_vectors": _normalize_scaled_pairs(sdata.get("control_vectors")),
                "control_vector_layer_range": str(sdata.get("control_vector_layer_range") or ""),
                "layer_drop_range": str(sdata.get("layer_drop_range") or ""),
            }

    return {
        "model": str(raw.get("model") or llama_cfg.default_model() or ""),
        "adapters": list(adapters_by_name.values()),
        "control_vectors": list(cvecs_by_name.values()),
        "patched_ggufs": patched_ggufs,
        "stacks": stacks,
    }


def _write_manifest(data: dict[str, Any]) -> None:
    exp = export_dir()
    exp.mkdir(parents=True, exist_ok=True)
    mpath = manifest_path()
    tmp = mpath.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, mpath)


def save_stack(
    stack_id: str,
    *,
    description: str = "",
    adapters: list[Any] | None = None,
    control_vectors: list[Any] | None = None,
    control_vector_layer_range: str = "",
    layer_drop_range: str = "",
    path_override: str = "",
    lora_init_without_apply: bool = False,
    model: str = "",
) -> dict[str, Any]:
    """Create or update a named TeleLab Stack (`adapters`, `control_vectors`, `layer_drop_range`, `path_override`)."""
    sid = str(stack_id or "").strip()
    if not _STACK_ID_RE.match(sid):
        raise ValueError("stack_id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,47}")

    norm_adapters = _normalize_scaled_pairs(adapters)
    norm_cvecs = _normalize_scaled_pairs(control_vectors)
    po = str(path_override or "").strip()
    ldr = str(layer_drop_range or "").strip().replace("..", "-")
    if not norm_adapters and not norm_cvecs and not po and not ldr:
        raise ValueError("Stack must include at least one LoRA, Control Vector, Skip-Layer Range, or GGUF override")

    mpath = manifest_path()
    raw: dict[str, Any] = {}
    if mpath.exists():
        try:
            raw = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    if model:
        raw["model"] = model
    stacks = raw.setdefault("stacks", {})
    if not isinstance(stacks, dict):
        stacks = {}
        raw["stacks"] = stacks
    stacks[sid] = {
        "description": str(description or "").strip(),
        "path_override": po,
        "lora_init_without_apply": bool(lora_init_without_apply),
        "adapters": norm_adapters,
        "control_vectors": norm_cvecs,
        "control_vector_layer_range": str(control_vector_layer_range or "").strip(),
        "layer_drop_range": ldr,
    }
    _write_manifest(raw)
    return {"id": sid, **stacks[sid]}


def delete_stack(stack_id: str) -> bool:
    sid = str(stack_id or "").strip()
    mpath = manifest_path()
    if not sid or not mpath.exists():
        return False
    raw = json.loads(mpath.read_text(encoding="utf-8"))
    stacks = raw.get("stacks") if isinstance(raw, dict) else None
    if not isinstance(stacks, dict) or sid not in stacks:
        return False
    del stacks[sid]
    _write_manifest(raw)
    return True


def _resolve_artifact_path(ref: str) -> str:
    raw = str(ref or "").strip()
    if not raw:
        return ""
    cand = export_dir() / raw
    if cand.exists():
        return str(cand)
    return llama_cfg.resolve_path(raw)


def list_tray_choices() -> list[tuple[str, str]]:
    """Options `(label, value)` for the single Telecode Model Settings `telelab_stack` dropdown."""
    cat = load_catalog()
    choices: list[tuple[str, str]] = [("(None — Base Model Only)", "")]
    for sid, sdata in sorted((cat.get("stacks") or {}).items()):
        n_ad = len(sdata.get("adapters") or [])
        n_cv = len(sdata.get("control_vectors") or [])
        has_gguf = bool(sdata.get("path_override"))
        tags = []
        if n_ad:
            tags.append(f"{n_ad} LoRA{'s' if n_ad != 1 else ''}")
        if n_cv:
            tags.append(f"{n_cv} CVec{'s' if n_cv != 1 else ''}")
        if sdata.get("layer_drop_range"):
            tags.append(f"Skip {sdata['layer_drop_range']}")
        if has_gguf:
            tags.append("GGUF")
        suffix = f" ({', '.join(tags)})" if tags else ""
        choices.append((f"Stack: {sid}{suffix}", sid))
    for g in cat.get("patched_ggufs") or []:
        fn = str(g["filename"])
        choices.append((f"GGUF: {fn} ({g['size_label']})", f"export:{fn}"))
    for a in cat.get("adapters") or []:
        fn = str(a.get("filename") or "")
        if fn:
            kib = a.get("lora_kib") or 0
            choices.append((f"LoRA: {fn} ({kib} KiB)", f"export:{fn}"))
    for c in cat.get("control_vectors") or []:
        fn = str(c.get("filename") or "")
        if fn:
            kib = c.get("kib") or 0
            choices.append((f"ControlVector: {fn} ({kib} KiB)", f"export:{fn}"))
    return choices


def describe_selection(selection: str) -> str:
    sel = str(selection or "").strip()
    if not sel:
        return "Using base model weights only (create or manage LoRAs, Control Vectors, and GGUFs in TeleLab)."
    cat = load_catalog()
    if sel.startswith("export:"):
        fn = sel[len("export:"):]
        fp = export_dir() / fn
        kind = classify_gguf(fp) if fp.exists() else ("lora" if fn.lower().endswith(".lora.gguf") else ("cvec" if "cvec" in fn.lower() else "gguf"))
        if kind == "lora":
            return f"Attaches single TeleLab LoRA: {fn} (scale 1.0)"
        if kind == "cvec":
            return f"Applies single TeleLab Control Vector: {fn} (scale 1.0)"
        return f"Uses standalone TeleLab exported GGUF: {fn}"
    sdata = (cat.get("stacks") or {}).get(sel)
    if not isinstance(sdata, dict):
        return f"Unknown TeleLab selection '{sel}' (missing from manifest.json or exports folder)."
    parts: list[str] = []
    if sdata.get("path_override"):
        parts.append(f"GGUF: {Path(str(sdata['path_override'])).name}")
    ads = sdata.get("adapters") or []
    if ads:
        preview = ", ".join(f"{Path(str(p)).name}@{sc}" for p, sc in ads[:4])
        if len(ads) > 4:
            preview += f", +{len(ads) - 4} more"
        parts.append(f"{len(ads)} LoRAs ({preview})")
    cvs = sdata.get("control_vectors") or []
    if cvs:
        preview = ", ".join(f"{Path(str(p)).name}@{sc}" for p, sc in cvs[:3])
        if len(cvs) > 3:
            preview += f", +{len(cvs) - 3} more"
        rng = str(sdata.get("control_vector_layer_range") or "").strip()
        parts.append(f"{len(cvs)} ControlVectors ({preview}{f', layers {rng}' if rng else ''})")
    desc = str(sdata.get("description") or "").strip()
    if sdata.get("layer_drop_range"):
        parts.append(f"Skip layers: {sdata['layer_drop_range']}")
    if desc:
        parts.append(desc)
    return " · ".join(parts) if parts else sel


def resolve_stack_overrides(mcfg: dict[str, Any]) -> tuple[dict[str, Any], list[tuple[int, float]]]:
    """Resolve `telelab_stack` (or legacy raw keys) into argv overrides and post-boot `(id, scale)` LoRA pairs."""
    sel = str(mcfg.get("telelab_stack") or "").strip()
    ov: dict[str, Any] = {}
    scales: list[tuple[int, float]] = []

    if sel:
        cat = load_catalog()
        if sel.startswith("export:"):
            fn = sel[len("export:"):]
            resolved = _resolve_artifact_path(fn)
            if resolved and Path(resolved).exists():
                kind = classify_gguf(Path(resolved))
                if kind == "lora":
                    ov["lora"] = resolved
                    ov["lora_scale"] = ""
                    ov["moe_hybrid_dedup"] = False
                    scales = [(0, 1.0)]
                elif kind == "cvec":
                    ov["control_vector"] = ""
                    ov["control_vector_scaled"] = f"{resolved}:1.0"
                else:
                    ov["path"] = resolved
            return ov, scales

        sdata = (cat.get("stacks") or {}).get(sel)
        if isinstance(sdata, dict):
            po = str(sdata.get("path_override") or "").strip()
            if po:
                rpo = _resolve_artifact_path(po)
                if rpo and Path(rpo).exists():
                    ov["path"] = rpo
            paths: list[str] = []
            for ref, sc in sdata.get("adapters") or []:
                rp = _resolve_artifact_path(str(ref))
                if rp and Path(rp).exists():
                    paths.append(rp)
                    scales.append((len(paths) - 1, float(sc)))
            if paths:
                ov["lora"] = ",".join(paths)
                ov["lora_scale"] = ""
                ov["moe_hybrid_dedup"] = False
            cv_pairs: list[str] = []
            for ref, sc in sdata.get("control_vectors") or []:
                rp = _resolve_artifact_path(str(ref))
                if rp and Path(rp).exists():
                    cv_pairs.append(f"{rp}:{float(sc):g}")
            if cv_pairs:
                ov["control_vector"] = ""
                ov["control_vector_scaled"] = ",".join(cv_pairs)
            if sdata.get("control_vector_layer_range"):
                ov["control_vector_layer_range"] = str(sdata["control_vector_layer_range"]).strip()
            if sdata.get("layer_drop_range"):
                ov["layer_drop_range"] = str(sdata["layer_drop_range"]).strip()
            if sdata.get("lora_init_without_apply"):
                ov["lora_init_without_apply"] = True
            return ov, scales

    # Fallback: explicit manual overrides (`/api/lab/model/load` or legacy settings.json)
    raw_lora = str(mcfg.get("lora") or "").strip()
    if raw_lora:
        parts = [p.strip() for p in raw_lora.split(",") if p.strip()]
        explicit_scales = mcfg.get("lora_scales")
        if isinstance(explicit_scales, list):
            scales = [(i, float(explicit_scales[i])) for i in range(min(len(parts), len(explicit_scales)))]
        elif mcfg.get("lora_scale") not in (None, ""):
            try:
                sc = float(mcfg["lora_scale"])
                scales = [(i, sc) for i in range(len(parts))]
            except (TypeError, ValueError):
                pass
    return ov, scales
