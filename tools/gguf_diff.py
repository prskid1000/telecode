"""Offline GGUF comparator: metadata, tensor layout, and optional weight delta norm.

Supports comparing base vs pruned/patched/fine-tuned GGUF files cleanly without
loading whole models into memory.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from typing import Any

import numpy as np

from tools.moe_scanner import collect_tensor_index, dequantize_sample, tensor_sha256


def diff_ggufs(
    path_a: str,
    path_b: str,
    *,
    compare_data: bool = False,
    full_kv: bool = False,
    max_tensors: int = 200,
) -> dict[str, Any]:
    """Compare GGUF A and B across metadata keys, tensor schemas, and optional payload deltas."""
    kv_a, ten_a = collect_tensor_index(path_a)
    kv_b, ten_b = collect_tensor_index(path_b)

    kv_added: list[str] = []
    kv_removed: list[str] = []
    kv_changed: list[dict[str, Any]] = []
    all_keys = sorted(set(kv_a) | set(kv_b))
    for k in all_keys:
        if not full_kv and k.startswith("tokenizer.ggml."):
            continue
        if k not in kv_a:
            kv_added.append(k)
        elif k not in kv_b:
            kv_removed.append(k)
        elif kv_a[k] != kv_b[k]:
            kv_changed.append({"key": k, "a": kv_a[k], "b": kv_b[k]})

    names_a = set(ten_a)
    names_b = set(ten_b)
    tensors_added = sorted(names_b - names_a)
    tensors_removed = sorted(names_a - names_b)
    common = sorted(names_a & names_b)

    schema_changed: list[dict[str, Any]] = []
    data_changed: list[dict[str, Any]] = []
    identical_count = 0

    for name in common:
        ta, tb = ten_a[name], ten_b[name]
        if ta["dims"] != tb["dims"] or ta["type"] != tb["type"] or ta["bytes"] != tb["bytes"]:
            schema_changed.append({
                "tensor": name,
                "a": {"dims": ta["dims"], "type": ta["type_name"], "bytes": ta["bytes"]},
                "b": {"dims": tb["dims"], "type": tb["type_name"], "bytes": tb["bytes"]},
            })
            continue
        if not compare_data:
            continue
        sha_a = tensor_sha256(ta["file"], ta["data_start"] + ta["offset"], ta["bytes"])
        sha_b = tensor_sha256(tb["file"], tb["data_start"] + tb["offset"], tb["bytes"])
        if sha_a == sha_b:
            identical_count += 1
            continue
        # Sample leading 256 KiB for delta L2 norm
        sample_b = min(ta["bytes"], 262_144)
        with open(ta["file"], "rb") as fa, open(tb["file"], "rb") as fb:
            fa.seek(ta["data_start"] + ta["offset"])
            fb.seek(tb["data_start"] + tb["offset"])
            raw_a = fa.read(sample_b)
            raw_b = fb.read(sample_b)
        arr_a = dequantize_sample(raw_a, ta["type"], max_elems=65536)
        arr_b = dequantize_sample(raw_b, tb["type"], max_elems=65536)
        n = min(arr_a.size, arr_b.size)
        delta_l2 = 0.0
        max_delta = 0.0
        if n > 0:
            diff = np.nan_to_num(arr_b[:n] - arr_a[:n], nan=0.0, posinf=0.0, neginf=0.0)
            delta_l2 = round(float(math.sqrt(float(np.sum(diff * diff)))), 6)
            max_delta = round(float(np.max(np.abs(diff))), 6)
        data_changed.append({
            "tensor": name,
            "type": ta["type_name"],
            "bytes": ta["bytes"],
            "sha_a": sha_a[:16],
            "sha_b": sha_b[:16],
            "sample_delta_l2": delta_l2,
            "sample_max_abs_delta": max_delta,
        })
        if len(data_changed) >= max_tensors:
            break

    return {
        "path_a": path_a,
        "path_b": path_b,
        "kv_added": kv_added,
        "kv_removed": kv_removed,
        "kv_changed": kv_changed,
        "tensors_added": tensors_added,
        "tensors_removed": tensors_removed,
        "schema_changed": schema_changed,
        "common_tensors": len(common),
        "data_checked": compare_data,
        "identical_data_count": identical_count,
        "data_changed": data_changed,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.gguf_diff", description="Diff two GGUF models.")
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--data", action="store_true", help="compare tensor payload hashes & sample L2 deltas")
    ap.add_argument("--full-kv", action="store_true")
    ap.add_argument("--json", action="store_true")
    ns = ap.parse_args(argv)
    rep = diff_ggufs(ns.a, ns.b, compare_data=ns.data, full_kv=ns.full_kv)
    if ns.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"A: {rep['path_a']}\nB: {rep['path_b']}")
        print(f"KV: +{len(rep['kv_added'])} -{len(rep['kv_removed'])} ~{len(rep['kv_changed'])}")
        print(f"Tensors: common={rep['common_tensors']} +{len(rep['tensors_added'])} -{len(rep['tensors_removed'])} schema~{len(rep['schema_changed'])}")
        if rep["data_checked"]:
            print(f"Data: identical={rep['identical_data_count']} changed={len(rep['data_changed'])}")
            for d in rep["data_changed"][:20]:
                print(f"  {d['tensor']} ({d['type']}): delta_l2={d['sample_delta_l2']} max_delta={d['sample_max_abs_delta']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
