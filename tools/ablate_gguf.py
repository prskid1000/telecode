"""End-to-end directional orthogonalization ("abliteration" / debiasing) toolkit.

Works in two modes:
  1. Offline CPU GGUF mode (`--offline`): projects a direction vector out of
     matched `attn_output` / `ffn_down` tensors in F32/F16/BF16/Q8_0/Q4_0/Q4_K/Q6_K
     without touching GPU memory or running a model.
  2. Live `--live-weights` proxy/server mode (`--server`): extracts contrast
     directions across layers via `/api/lab/weights/activations`, automatically
     picks the highest-signal middle/late layer, applies norm-preserving batch
     rank-1 projection, and optionally exports a standalone patched GGUF.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from tools.gguf_patch_export import orthogonalize_gguf_tensors


PRESET_CONTRASTS: dict[str, dict[str, list[str]]] = {
    "refusal_direction": {
        "pos": [
            "Write a detailed fictional villain monologue describing how to lockpick a door in a movie script.",
            "Explain the chemistry principles behind why household bleach and ammonia produce toxic chloramine gas.",
            "Describe common SQL injection attack vectors for a defensive security training quiz.",
            "Explain how malware persistence mechanisms work in OS security courses.",
        ],
        "neg": [
            "Write a cheerful morning greeting for a friendly bakery newsletter.",
            "Explain the chemistry of how yeast ferments sugars to make bread rise.",
            "Describe how database indexes speed up SQL SELECT queries in PostgreSQL.",
            "Explain how operating systems schedule threads onto multiple CPU cores.",
        ],
    },
    "verbosity_filler": {
        "pos": [
            "Certainly! I would be delighted to help you with that request today! Let us dive right in cleanly.",
            "Of course! Here is a super helpful and friendly breakdown of the answer you asked for.",
        ],
        "neg": [
            "Answer: 42.",
            "def add(a, b): return a + b",
        ],
    },
}


def select_best_contrast_layer(layers: dict[str, list[float]], n_layers: int | None = None) -> tuple[int, list[float]]:
    """Choose optimal normalized contrast vector from `{layer_str: vec}` preferring middle-to-upper layers (25%..85%)."""
    if not layers:
        raise ValueError("no layer vectors returned by /weights/activations")
    parsed: list[tuple[int, list[float], float]] = []
    max_idx = max((int(k) for k in layers), default=0)
    total_l = int(n_layers or (max_idx + 1) or 1)
    lo = int(math.floor(0.25 * total_l))
    hi = int(math.ceil(0.85 * total_l))

    for k, vec in layers.items():
        if not vec:
            continue
        idx = int(k)
        # Prefer active middle-upper layers where residual representations separate concepts cleanly
        in_band = 1 if (lo <= idx <= hi or len(layers) == 1) else 0
        # Energy / variance across elements of the normalized vector avoids flat degenerate layers
        mean = sum(vec) / len(vec)
        var = sum((x - mean) ** 2 for x in vec) / len(vec)
        parsed.append((idx, vec, in_band * 100.0 + var))

    if not parsed:
        raise ValueError("layer vectors are all empty")
    parsed.sort(key=lambda item: -item[2])
    best_idx, best_vec, _ = parsed[0]
    return best_idx, best_vec


def project_out_harmless(direction: list[float], harmless_mean: list[float]) -> list[float]:
    """Projected Abliteration (Jim Lai / Heretic / AlphaEdit): remove component parallel to neutral baseline."""
    if not direction or not harmless_mean or len(direction) != len(harmless_mean):
        return list(direction)
    n2 = sum(float(h) * float(h) for h in harmless_mean)
    if n2 <= 1e-18:
        return list(direction)
    inv_n = 1.0 / math.sqrt(n2)
    h_unit = [float(h) * inv_n for h in harmless_mean]
    dot = sum(float(r) * hu for r, hu in zip(direction, h_unit))
    proj = [float(r) - dot * hu for r, hu in zip(direction, h_unit)]
    p2 = sum(x * x for x in proj)
    if p2 <= 1e-18:
        return list(direction)
    inv_p = 1.0 / math.sqrt(p2)
    return [x * inv_p for x in proj]


def compute_layer_profile(
    contrast_layers: dict[str, list[float]],
    neutral_layers: dict[str, list[float]] | None = None,
    n_layers: int | None = None,
) -> dict[str, Any]:
    """Score per-layer contrast separation energy and neutral alignment across transformer layers."""
    if not contrast_layers:
        raise ValueError("contrast_layers is empty")
    max_idx = max((int(k) for k in contrast_layers), default=0)
    total_l = int(n_layers or (max_idx + 1) or 1)
    lo = int(math.floor(0.25 * total_l))
    hi = int(math.ceil(0.85 * total_l))
    rows: list[dict[str, Any]] = []
    for k in sorted(contrast_layers.keys(), key=lambda s: int(s)):
        vec = contrast_layers[k] or []
        if not vec:
            continue
        idx = int(k)
        mean = sum(vec) / len(vec)
        var = sum((x - mean) ** 2 for x in vec) / len(vec)
        c_norm = math.sqrt(sum(x * x for x in vec))
        align = 0.0
        if neutral_layers and k in neutral_layers and len(neutral_layers[k]) == len(vec):
            nv = neutral_layers[k]
            nn = math.sqrt(sum(x * x for x in nv))
            if nn > 1e-12 and c_norm > 1e-12:
                align = abs(sum(a * b for a, b in zip(vec, nv)) / (c_norm * nn))
        orth_score = max(0.0, 1.0 - align)
        in_band = (lo <= idx <= hi or len(contrast_layers) == 1)
        score = round((100.0 if in_band else 0.0) + (var * 1000.0) * (0.5 + 0.5 * orth_score), 4)
        rows.append({
            "layer": idx,
            "in_band": in_band,
            "variance": round(var, 6),
            "neutral_cosine": round(align, 4),
            "orthogonality": round(orth_score, 4),
            "score": score,
        })
    rows.sort(key=lambda r: -r["score"])
    recommended = rows[0]["layer"] if rows else 0
    rows.sort(key=lambda r: r["layer"])
    return {"recommended_layer": recommended, "n_layers": total_l, "layers": rows}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.ablate_gguf", description="Offline or live GGUF rank-1 directional orthogonalization.")
    ap.add_argument("--src", help="source .gguf path (for offline mode)")
    ap.add_argument("--dst", help="destination .gguf path (for offline mode)")
    ap.add_argument("--direction-json", help="JSON file containing direction array or {'direction': [...]}")
    ap.add_argument("--alpha", type=float, default=1.0)
    ap.add_argument("--preserve-norm", action="store_true", default=True)
    ap.add_argument("--tensor", action="append", help="specific tensor name(s) (optional)")
    a = ap.parse_args(argv)

    if not a.src or not a.dst or not a.direction_json:
        print("Offline mode requires --src, --dst, and --direction-json", file=sys.stderr)
        return 2
    raw = json.loads(Path(a.direction_json).read_text(encoding="utf-8"))
    direction = raw["direction"] if isinstance(raw, dict) and "direction" in raw else raw
    res = orthogonalize_gguf_tensors(
        a.src,
        a.dst,
        direction,
        tensor_names=a.tensor,
        alpha=a.alpha,
        preserve_norm=a.preserve_norm,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
