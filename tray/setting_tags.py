"""Tags shown as small coloured badges next to llama.cpp setting labels (same pill as PATCHED BUILD).

Warnings only: a row with no badge is exact, needs no extra memory, works for every model and applies at the next model
load. One table, keyed by the setting's last path segment (``llamacpp.models.<m>.moe_threshold`` -> ``moe_threshold``),
read by ``tray.qt_widgets.row_label`` and the cache matrix. ``tests/test_setting_tags.py`` checks every key is a real
setting and every LOSSY key is marked lossy in docs/llama-feature-catalog.md.

No Qt import here: the table is plain data so tests can read it.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Tag:
    text: str      # badge text
    color: str     # pill background (text is the page background, as PATCHED BUILD)
    meaning: str   # first line of the tooltip and the legend entry


LOSSY = Tag("LOSSY", "#dc9089", "Answers can differ from the exact model.")
GPU_RISK = Tag("GPU RISK", "#e0a070", "Raising it can push dedicated VRAM toward the card's limit; on this 12 GB laptop "
               "about 11.7 GB hard-crashes the machine. Check tools/vram_plan.py first.")
CONFLICTS = Tag("CONFLICTS", "#e0ce8a", "Clashes with another setting.")
RAM = Tag("+RAM", "#b9a3e3", "Costs host RAM.")
VRAM = Tag("+VRAM", "#b9a3e3", "Costs GPU memory.")
LIVE = Tag("LIVE", "#7fc8c0", "Applies at once, no model reload (other llama.cpp settings apply at the next load).")
MOE_ONLY = Tag("MOE ONLY", "#8fb2d8", "Only for mixture-of-experts models; hidden for dense ones.")
INDEX_ATTN = Tag("INDEXED ATTN", "#8fb2d8", "Only for models whose attention picks its cells with an indexer "
                 "(Qwen4 QSA, DeepSeek V4 / GLM5 DSA); hidden for others.")

ALL_TAGS: tuple[Tag, ...] = (LOSSY, GPU_RISK, CONFLICTS, RAM, VRAM, LIVE, MOE_ONLY, INDEX_ATTN)

# setting key -> ((tag, note), ...). The note is the setting-specific part of the tooltip.
SETTING_TAGS: dict[str, tuple[tuple[Tag, str], ...]] = {
    # -- lossy (each is off by default; none passes the near-100 % accuracy bar)
    "moe_threshold": ((LOSSY, "Drops experts whose router weight is below the threshold. Not measured on this model; "
                              "an earlier expert skip of ours changed answers and gave no speed."),
                      (MOE_ONLY, "")),
    "layer_prune_ratio": ((LOSSY, "Drops whole layers. Not measured; large loss expected on code and long answers."),),
    "layer_drop_range": ((LOSSY, "Drops whole layers. Not measured; large loss expected on code and long answers."),),
    "moe_hybrid_cache_bias": ((LOSSY, "Changes which experts the router picks. Strata's equivalent: KL 0.07 for +4 % "
                                      "on an RTX 5070."),),
    "moe_hybrid_gpu_only": ((LOSSY, "Skips every expert that is not in the GPU slots. A timing tool, not for real use."),),
    "head_subset": ((LOSSY, "Only the kept rows of the output head can be produced; any other token is lost. "
                            "The draft-only subset (MTP / draft steps) is exact."),),
    "head_subset_ids": ((LOSSY, "Only the listed tokens can be produced."),),

    # -- GPU memory that can reach the crash level
    "ctx_size": ((GPU_RISK, "KV cache on the GPU grows with it (unless KV Cache in RAM)."),),
    "ubatch_size": ((GPU_RISK, "The prompt compute buffer grows with it (~2 GB at 2048 on Qwen4-35B)."),),
    "n_gpu_layers": ((GPU_RISK, ""),),
    "n_gpu_layers_draft": ((GPU_RISK, ""),),
    "spec_draft_n_ubatch": ((GPU_RISK, "The draft's compute buffer grows with it."),),
    "moe_hybrid_mib": ((GPU_RISK, "The expert slots take exactly this much."),),
    "moe_cache_mib": ((GPU_RISK, ""),),
    "vram_ceiling_mib": ((GPU_RISK, "The guard that kills llama-server above this level: 0 turns the guard off."),
                         (LIVE, "Read by the running watchdog.")),

    # -- memory costs
    "kv_host": ((RAM, "About 5.8 KB of RAM per token on Qwen4-35B (and no VRAM)."), (INDEX_ATTN, "")),
    "kv_index_vram": ((VRAM, "~0.9 GB (pooled) or ~1.7 GB (whole) at 1M cells, taken from the expert slots."),
                      (INDEX_ATTN, "")),
    "swa_full": ((VRAM, "A full-context cache for the sliding-window layers: large at long context."),),
    "cache_ram": ((RAM, "Up to this many MiB."), (CONFLICTS, "Holds the same conversations as LMCache: use one of the two.")),
    "lmcache": ((RAM, "Up to LMCache RAM."), (CONFLICTS, "Holds the same conversations as the prompt cache "
                                                         "(Prompt Cache RAM): use one of the two.")),
    "lmcache_ram_mb": ((RAM, "Grows on use up to this ceiling."),),
    "lmcache_checkpoints": ((RAM, "Each checkpoint is kept with every saved conversation."),),
    "ctx_checkpoints": ((RAM, "Per slot."),),
    "ctx_checkpoint_tool_call": ((RAM, "One more checkpoint per reply."),),
    "spec_dflash_far_pages": ((RAM, "~2 GB at 5 x 150k (q8_0 pages)."),),
    "hidraft_type": ((RAM, "f16 doubles the far pages' RAM."),),
    "cache_idle_slots": ((CONFLICTS, "With several slots sharing one large unified KV cache, leave it off: idle "
                                     "conversations are lost when the prompt cache is smaller than all of them."),),

    # -- applies without a model reload
    "watchdog_sec": ((LIVE, ""),),
    "switch_max_wait_sec": ((LIVE, ""),),
    "ready_timeout_sec": ((LIVE, "Used by the next load or switch."),),
    "unload_confirm_timeout_sec": ((LIVE, ""),),
    "structured_output": ((LIVE, "Per request (proxy)."),),
    "thinking_budget": ((LIVE, "Per request (proxy)."),),
    "live_weights": ((LIVE, "Enables in-memory tensor surgery, AlphaEdit steering, and layer masking without reload."),),

    # -- model scope (rows outside a card that already says so)
    "kv_index_unshared": ((INDEX_ATTN, ""),),
    "kv_rows_per_token": ((INDEX_ATTN, ""),),
    "kv_index_trim": ((INDEX_ATTN, ""),),
    "indexer_inplace": ((INDEX_ATTN, ""),),
    "indexer_chunk": ((INDEX_ATTN, ""),),
    "kv_host_distinct": ((INDEX_ATTN, ""),),
    "kv_host_dedup": ((INDEX_ATTN, ""),),
    "trace_kv_overlap": ((INDEX_ATTN, ""),),
    "cpu_vec_dot_x4": ((MOE_ONLY, ""),),
    "cpu_vec_dot_xn": ((MOE_ONLY, ""),),
    "cpu_xn_tiled_from": ((MOE_ONLY, ""),),
    "cpu_mmid_skip_unused": ((MOE_ONLY, ""),),
    "mmid_chunk": ((MOE_ONLY, ""),),
    "trace_mmid_stats": ((MOE_ONLY, ""),),
}


def setting_key(path: str) -> str:
    """The table key of a settings path: its last segment, or for ``...inference.<x>.enabled`` the ``<x>``."""
    parts = [p for p in path.replace("\\.", "\0").split(".") if p]
    if len(parts) >= 2 and parts[-1] == "enabled" and "inference" in parts:
        return parts[-2]
    return parts[-1].replace("\0", ".") if parts else ""


def tags_for(path: str) -> tuple[tuple[Tag, str], ...]:
    """Tags of a llama.cpp settings path (``llamacpp.*``) or a bare key; other paths have none."""
    if "." in path and not path.startswith("llamacpp."):
        return ()
    return SETTING_TAGS.get(setting_key(path), ())


def is_lossy(path: str) -> bool:
    return any(t is LOSSY for t, _ in tags_for(path))


def tooltip(tag: Tag, note: str) -> str:
    return f"{tag.text}: {tag.meaning}" + (f"\n{note}" if note else "")
