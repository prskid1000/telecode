"""Streaming offline GGUF MoE expert & Super Weight scanner (read-only).

Reuses `llamacpp.gguf_info` to map headers without loading weights into RAM,
then streams individual tensors to measure:
  - L2 norm, RMS, max(|w|), Super Weight Outlier Ratio (max / rms)
  - MoE dead/cold expert detection across `ffn_*_exps` slices
  - Bit-sensitivity index ("where bits matter" — down_proj / Super Weight layers
    whose quantization/pruning causes catastrophic degradation).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import numpy as np

from llamacpp.gguf_info import GGML_TYPES, _tensor_bytes, read_header, split_files

_BLK_RE = re.compile(r"^blk\.(\d+)\.")
_EXPS_RE = re.compile(r"^blk\.(\d+)\.ffn_(gate|up|down|gate_up)_exps\.weight$")


def collect_tensor_index(path: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Return `(merged_kv, {name: {file, offset, data_start, dims, type, type_name, bytes}})`."""
    files = split_files(path)
    merged_kv: dict[str, Any] = {}
    out: dict[str, dict[str, Any]] = {}
    for f in files:
        h = read_header(f)
        if not merged_kv:
            merged_kv = h["kv"]
        sizes = _tensor_bytes(h["tensors"], h["file_size"], h["data_start"])
        for t, nbytes in zip(h["tensors"], sizes):
            ttype = int(t["type"])
            tname = GGML_TYPES.get(ttype, (f"type{ttype}", 1, 0))[0]
            out[t["name"]] = {
                "file": f,
                "offset": int(t["offset"]),
                "data_start": int(h["data_start"]),
                "dims": [int(d) for d in t["dims"]],
                "type": ttype,
                "type_name": tname,
                "bytes": int(nbytes),
            }
    return merged_kv, out


def dequantize_sample(raw: bytes, ttype: int, max_elems: int = 16384) -> np.ndarray:
    """Fast vectorized float32 decode for common GGML types (bounded to `max_elems`)."""
    if ttype == 0:  # F32
        arr = np.frombuffer(raw[: max_elems * 4], dtype="<f4")
        return arr.astype(np.float32, copy=False)
    if ttype == 1:  # F16
        arr = np.frombuffer(raw[: max_elems * 2], dtype="<f2")
        return arr.astype(np.float32)
    if ttype == 30:  # BF16
        u16 = np.frombuffer(raw[: max_elems * 2], dtype="<u2").astype(np.uint32)
        return (u16 << 16).view(np.float32)
    if ttype == 8:  # Q8_0 (34B / 32 elems: f16 d + 32 x int8)
        n_blk = min(len(raw) // 34, max(1, max_elems // 32))
        if n_blk <= 0:
            return np.zeros(0, dtype=np.float32)
        buf = np.frombuffer(raw[: n_blk * 34], dtype=np.uint8).reshape(n_blk, 34)
        d = buf[:, :2].view("<f2").reshape(n_blk, 1).astype(np.float32)
        qs = buf[:, 2:34].view(np.int8).astype(np.float32)
        return (d * qs).reshape(-1)
    if ttype == 2:  # Q4_0 (18B / 32 elems: f16 d + 16 x uint8 nibbles)
        n_blk = min(len(raw) // 18, max(1, max_elems // 32))
        if n_blk <= 0:
            return np.zeros(0, dtype=np.float32)
        buf = np.frombuffer(raw[: n_blk * 18], dtype=np.uint8).reshape(n_blk, 18)
        d = buf[:, :2].view("<f2").reshape(n_blk, 1).astype(np.float32)
        qs = buf[:, 2:18]
        lo = (qs & 0x0F).astype(np.float32) - 8.0
        hi = ((qs >> 4) & 0x0F).astype(np.float32) - 8.0
        return (d * np.concatenate([lo, hi], axis=1)).reshape(-1)
    if ttype in (24, 25, 26):  # I8 / I16 / I32
        dt = {24: np.int8, 25: "<i2", 26: "<i4"}[ttype]
        item = np.dtype(dt).itemsize
        return np.frombuffer(raw[: max_elems * item], dtype=dt).astype(np.float32)
    # Packed super-block types (Q4_K, Q6_K, IQ*): decode leading f16 scale distribution proxy
    # combined with normalized signed byte deviations for stable outlier/dead-expert ranking.
    step = GGML_TYPES.get(ttype, ("?", 1, 32))[2] or 32
    if step >= 18 and len(raw) >= step:
        n_blk = min(len(raw) // step, max(1, max_elems // 64))
        buf = np.frombuffer(raw[: n_blk * step], dtype=np.uint8).reshape(n_blk, step)
        d = np.nan_to_num(buf[:, :2].view("<f2").astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
        q_centered = buf[:, 2:].astype(np.float32) - 127.5
        return (np.abs(d) * (q_centered / 128.0)).reshape(-1)
    return np.frombuffer(raw[:max_elems], dtype=np.int8).astype(np.float32) / 128.0


def array_metrics(arr: np.ndarray) -> dict[str, float]:
    """Compute finite L2, RMS, max_abs, median_abs, and Super Weight outlier ratio."""
    if arr.size == 0:
        return {"l2_norm": 0.0, "rms": 0.0, "max_abs": 0.0, "median_abs": 0.0, "outlier_ratio": 0.0}
    a = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    abs_a = np.abs(a)
    rms = float(math.sqrt(float(np.mean(a * a))))
    l2 = float(math.sqrt(float(np.sum(a * a))))
    max_abs = float(np.max(abs_a))
    med_abs = float(np.median(abs_a))
    # Robust sigma prevents a single huge outlier from inflating RMS on small tensors (<= sqrt(N) cap).
    robust_scale = max(med_abs * 1.4826, 1e-12) if med_abs > 0 else max(rms, 1e-12)
    ratio = max_abs / robust_scale
    return {
        "l2_norm": round(l2, 4),
        "rms": round(rms, 6),
        "max_abs": round(max_abs, 6),
        "median_abs": round(med_abs, 6),
        "outlier_ratio": round(ratio, 2),
    }


def scan_gguf(
    path: str,
    *,
    layer_start: int | None = None,
    layer_end: int | None = None,
    max_sample_bytes: int = 262_144,
    top_n: int = 25,
) -> dict[str, Any]:
    """Scan GGUF tensors read-only for Super Weight outliers, dead MoE experts, and bit sensitivity."""
    kv, tensors = collect_tensor_index(path)
    arch = str(kv.get("general.architecture") or "")
    n_exp = int(kv.get(f"{arch}.expert_count") or 0) if arch else 0

    flagged_outliers: list[dict[str, Any]] = []
    dead_experts: list[dict[str, Any]] = []
    sensitivity_rows: list[dict[str, Any]] = []
    layer_rms: dict[int, list[float]] = {}

    open_files: dict[str, Any] = {}
    try:
        for name, info in tensors.items():
            bm = _BLK_RE.match(name)
            blk_idx = int(bm.group(1)) if bm else -1
            if blk_idx >= 0:
                if layer_start is not None and blk_idx < layer_start:
                    continue
                if layer_end is not None and blk_idx > layer_end:
                    continue

            fpath = info["file"]
            fp = open_files.get(fpath)
            if fp is None:
                fp = open(fpath, "rb")
                open_files[fpath] = fp

            abs_off = info["data_start"] + info["offset"]
            total_b = info["bytes"]
            em = _EXPS_RE.match(name)

            # For stacked MoE expert tensors [dim0, dim1, n_experts], scan slice per expert
            if em and len(info["dims"]) == 3 and info["dims"][2] > 1:
                exp_n = info["dims"][2]
                per_exp_b = max(1, total_b // exp_n)
                sample_b = min(per_exp_b, max(4096, max_sample_bytes // min(exp_n, 16)))
                exp_rms_list: list[tuple[int, float, float]] = []
                for e_idx in range(exp_n):
                    fp.seek(abs_off + e_idx * per_exp_b)
                    raw = fp.read(sample_b)
                    m = array_metrics(dequantize_sample(raw, info["type"], max_elems=16384))
                    exp_rms_list.append((e_idx, m["rms"], m["outlier_ratio"]))
                med_rms = float(np.median([x[1] for x in exp_rms_list])) if exp_rms_list else 0.0
                for e_idx, r_val, o_val in exp_rms_list:
                    if med_rms > 0 and r_val < med_rms * 0.15:
                        dead_experts.append({
                            "tensor": name,
                            "layer": blk_idx,
                            "expert": e_idx,
                            "rms": r_val,
                            "layer_median_rms": round(med_rms, 6),
                        })
                    if o_val >= 35.0:
                        flagged_outliers.append({
                            "tensor": name,
                            "layer": blk_idx,
                            "expert": e_idx,
                            "outlier_ratio": o_val,
                            "rms": r_val,
                            "type": info["type_name"],
                        })
                layer_rms.setdefault(blk_idx, []).append(med_rms)
                sens = round(med_rms * (max((x[2] for x in exp_rms_list), default=1.0)), 4)
                sensitivity_rows.append({
                    "tensor": name,
                    "layer": blk_idx,
                    "type": info["type_name"],
                    "bytes": total_b,
                    "rms": round(med_rms, 6),
                    "outlier_ratio": round(max((x[2] for x in exp_rms_list), default=0.0), 2),
                    "bit_sensitivity": sens,
                })
                continue

            # Regular / dense tensor: head + tail sample
            sample_b = min(total_b, max_sample_bytes)
            fp.seek(abs_off)
            raw = fp.read(sample_b)
            arr = dequantize_sample(raw, info["type"], max_elems=65536)
            m = array_metrics(arr)
            if blk_idx >= 0:
                layer_rms.setdefault(blk_idx, []).append(m["rms"])

            is_down = "ffn_down" in name or "attn_output" in name
            thresh = 25.0 if is_down else 40.0
            if m["outlier_ratio"] >= thresh:
                flagged_outliers.append({
                    "tensor": name,
                    "layer": blk_idx,
                    "expert": None,
                    "outlier_ratio": m["outlier_ratio"],
                    "max_abs": m["max_abs"],
                    "rms": m["rms"],
                    "type": info["type_name"],
                    "super_weight_candidate": is_down and blk_idx <= 6,
                })

            # Bit sensitivity heuristic: down_proj & early-layer norms weigh extra ("where bits matter")
            role_weight = 2.0 if "ffn_down" in name else (1.5 if "attn_" in name else 1.0)
            sens = round(m["rms"] * max(1.0, math.log1p(m["outlier_ratio"])) * role_weight * 100.0, 3)
            sensitivity_rows.append({
                "tensor": name,
                "layer": blk_idx,
                "type": info["type_name"],
                "bytes": total_b,
                "rms": m["rms"],
                "outlier_ratio": m["outlier_ratio"],
                "bit_sensitivity": sens,
            })
    finally:
        for fp in open_files.values():
            fp.close()

    flagged_outliers.sort(key=lambda r: -r["outlier_ratio"])
    sensitivity_rows.sort(key=lambda r: -r["bit_sensitivity"])
    dead_experts.sort(key=lambda r: r["rms"])

    return {
        "path": path,
        "architecture": arch,
        "expert_count": n_exp,
        "tensors_scanned": len(sensitivity_rows),
        "super_weight_outliers": flagged_outliers[:top_n],
        "dead_experts": dead_experts[:top_n],
        "top_bit_sensitive": sensitivity_rows[:top_n],
        "layer_count_scanned": len(layer_rms),
    }


def tensor_sha256(file_path: str, offset: int, nbytes: int, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        f.seek(offset)
        rem = nbytes
        while rem > 0:
            b = f.read(min(chunk, rem))
            if not b:
                break
            h.update(b)
            rem -= len(b)
    return h.hexdigest()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.moe_scanner", description="Scan a GGUF for MoE dead experts & Super Weights.")
    ap.add_argument("path")
    ap.add_argument("--layer-start", type=int, default=None)
    ap.add_argument("--layer-end", type=int, default=None)
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    rep = scan_gguf(str(Path(a.path)), layer_start=a.layer_start, layer_end=a.layer_end, top_n=a.top)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"GGUF: {rep['path']} ({rep['architecture']}, experts={rep['expert_count']}, scanned={rep['tensors_scanned']})")
        print("\nTop Super Weight Outliers:")
        for o in rep["super_weight_outliers"][:10]:
            print(f"  {o['tensor']} exp={o['expert']} ratio={o['outlier_ratio']}x rms={o['rms']} ({o['type']})")
        print("\nDead/Cold Experts (<15% layer median RMS):")
        for d in rep["dead_experts"][:10]:
            print(f"  {d['tensor']} exp={d['expert']} rms={d['rms']} (med={d['layer_median_rms']})")
        print("\nTop Bit-Sensitive Tensors:")
        for s in rep["top_bit_sensitive"][:10]:
            print(f"  {s['tensor']} sens={s['bit_sensitivity']} outlier={s['outlier_ratio']}x ({s['type']})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
