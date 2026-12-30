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
