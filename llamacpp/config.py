"""llama.cpp configuration accessors.

Every knob comes from settings.json under `llamacpp.*`. Models live in a
registry under `llamacpp.models`; each model can override any of the
top-level knobs (ctx_size, n_gpu_layers, etc.) and the inference defaults
(temperature, top_p, …).

The argv builder in `llamacpp.argv` walks this config to produce the
command line passed to llama-server. Anything not special-cased can be
set via `extra_args: [["--flag", "value"], ...]`.
"""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from typing import Any

import config as app_config

_LOG = logging.getLogger("telecode.llamacpp.config")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


# ── Top-level server knobs ───────────────────────────────────────────────

def enabled() -> bool:
    return bool(app_config.get_nested("llamacpp.enabled", False))


# where the llama.cpp install lives when llamacpp.binary is empty (relative to the settings.json directory)
DEFAULT_BINARY = "./llama/llama-server.exe" if sys.platform == "win32" else "llama-server"
DEFAULT_OMNI_BINARY = "./llama-omni/llama-omni-server.exe" if sys.platform == "win32" else "llama-omni-server"


def as_int(value: Any, default: int = 0) -> int:
    """int() that survives a hand-edited settings value ("abc", "32768.0", None)."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if v == v else default  # NaN


def binary() -> str:
    """Path to llama-server executable.

    Default is `./llama/llama-server.exe` — the install lives inside the
    telecode dir so the updater overlays releases there, not in a stray
    `~/.llama`. A bare name ("llama-server") is still resolved on PATH; a
    relative path is anchored to the settings.json directory like
    `resolve_path`, so it does not depend on the process cwd."""
    raw = str(app_config.get_nested("llamacpp.binary", "") or "").strip() or DEFAULT_BINARY
    if ("/" in raw or "\\" in raw) and not Path(raw).is_absolute():
        return resolve_path(raw)
    return raw


def omni_binary() -> str:
    """Path to OpenBMB `llama-omni-server` executable for full-duplex omni models."""
    raw = str(app_config.get_nested("llamacpp.omni_binary", "") or "").strip() or DEFAULT_OMNI_BINARY
    if ("/" in raw or "\\" in raw) and not Path(raw).is_absolute():
        return resolve_path(raw)
    return raw


def _looks_like_omni_bundle(model_path_raw: str) -> bool:
    """True if `model_path_raw` sits in an OpenBMB omni bundle (`{dir}/audio/*.gguf` & `{dir}/tts/*.gguf`)."""
    if not model_path_raw:
        return False
    p = Path(resolve_path(model_path_raw))
    parent = p.parent
    if not parent.is_dir():
        return False
    audio_dir = parent / "audio"
    tts_dir = parent / "tts"
    return (
        audio_dir.is_dir()
        and tts_dir.is_dir()
        and any(audio_dir.glob("*.gguf"))
        and any(tts_dir.glob("*.gguf"))
    )


def is_omni_model(model_name: str = "") -> bool:
    """True when the resolved model uses `backend: "omni"` (or auto-detected omni bundle layout)."""
    if not model_name:
        return False
    m = model_cfg(resolve_model(model_name) or model_name)
    backend = str(m.get("backend") or "").strip().lower()
    if backend == "omni":
        return True
    if backend in ("llama", "standard", "server"):
        return False
    return _looks_like_omni_bundle(str(m.get("path") or ""))


def host() -> str:
    return str(app_config.get_nested("llamacpp.host", "127.0.0.1"))


def port() -> int:
    return int(app_config.get_nested("llamacpp.port", 1234))


def auto_start() -> bool:
    """Eagerly load the default model when telecode starts.

    Default False — the model loads on the first `/v1/messages` or
    `/v1/chat/completions` request. Saves VRAM if you don't always need it.
    Per-model `preload: true` overrides this for specific entries.
    """
    return bool(app_config.get_nested("llamacpp.auto_start", False))


def idle_unload_sec() -> float:
    """Seconds of idleness before the supervisor stops llama-server.

    "Idle" = no in-flight requests AND last upstream call was > N seconds
    ago. The model is then unloaded; the next request reloads it. Default
    300 (5 minutes). Set 0 to disable auto-unload.
    """
    return float(app_config.get_nested("llamacpp.idle_unload_sec", 300))


def watchdog_sec() -> float:
    """Restart llama-server when its /health has not answered for this many seconds (0 = off).

    A server that is busy loading or generating still answers /health; one that hangs in the driver or a deadlock does not."""
    try:
        return max(0.0, float(app_config.get_nested("llamacpp.watchdog_sec", 0) or 0))
    except (TypeError, ValueError):
        return 0.0


def win_power_throttle_off() -> bool:
    """Opt out of Windows power throttling (EcoQoS) for llama-server.

    On hybrid CPUs Windows may park a background-looking process on the E-cores; Strata measured
    +18% decode with it off. Off by default so the spawn is unchanged."""
    return bool(app_config.get_nested("llamacpp.win_power_throttle_off", False))


def win_process_priority() -> str:
    """Priority class set on llama-server after the spawn: '' (leave it), idle, below_normal, normal,
    above_normal or high. Not the same as the llama.cpp --prio thread priority."""
    v = str(app_config.get_nested("llamacpp.win_process_priority", "") or "").strip().lower()
    return v if v in ("idle", "below_normal", "normal", "above_normal", "high") else ""


def ram_floor() -> bool:
    """Windows: keep llama-server's private memory resident (a working-set minimum, not a lock).

    After each load Telecode reads the server's private working set (weights kept in RAM, KV in RAM, buffers) and
    sets that as the process's minimum working set, raising it if the server grows; so it follows the model, no
    per-model number. Windows trimmed ~6.4 GB of it with 19 GB free (2026-12-17) and the server then took ~12,500
    page faults a second. Memory-mapped files (the n-gram shard, read on demand) stay pageable; `--mlock` would pin
    those whole. Not a llama-server flag, so it never reaches argv."""
    return bool(app_config.get_nested("llamacpp.ram_floor", False))


def prevent_sleep() -> bool:
    """Keep Windows awake while llama-server has a request in flight.

    Default False. Held only while the supervisor's inflight count is above zero
    and released the moment it returns to zero or the model stops; no effect off
    Windows. Not a llama-server flag, so it never reaches argv."""
    return bool(app_config.get_nested("llamacpp.prevent_sleep", False))


def vram_ceiling_mib() -> int:
    """Stop llama-server the moment the memory in use on the first NVIDIA GPU passes this many MiB (0 = off).

    A GPU that runs full can hard-crash a machine (WDDM thrashing), a killed server only costs a reload; the check
    runs every half second from the spawn on, so it covers the model load too. It counts the whole GPU, other programs included.
    Not a llama-server flag, so it never reaches argv."""
    return as_int(app_config.get_nested("llamacpp.vram_ceiling_mib", 0))


def preflight_vram() -> bool:
    """Before every start, ask llama-server for its own memory plan (no weights loaded) and refuse to start when the plan plus what other programs
    already use passes `vram_ceiling_mib`. Needs a ceiling > 0 and nvidia-smi. Not a llama-server flag, never reaches argv."""
    return bool(app_config.get_nested("llamacpp.preflight_vram", False))


def preflight_overhead_mib() -> int:
    """Memory of the CUDA runtime itself (context, cuBLAS workspaces, graph pools) that llama.cpp's plan does not count; measured about 440-450 MiB
    with the 27B. Added to the plan by the preflight check."""
    return as_int(app_config.get_nested("llamacpp.preflight_overhead_mib", 512))


def min_free_vram_mib() -> int:
    """Refuse to spawn llama-server when the first NVIDIA GPU has less free VRAM (MiB).

    0 (default) = no check. Guards against the driver spilling a model into shared
    system memory, which runs an order of magnitude slower than failing early.
    Not a llama-server flag, so it never reaches argv."""
    return as_int(app_config.get_nested("llamacpp.min_free_vram_mib", 0))


# Note: telecode always remembers the last-active model (no toggle).
# `data/llama-state.json` is written on every ensure_model() call.


# `restart_on_exit` was a placeholder that was never wired — removed.


def preload_models() -> list[str]:
    """Models flagged with `preload: true` — loaded at startup regardless
    of `auto_start`. The DEFAULT model is also loaded if `auto_start` is true."""
    out: list[str] = []
    for name, cfg in models().items():
        if isinstance(cfg, dict) and cfg.get("preload"):
            out.append(name)
    return out


def ready_timeout_sec() -> float:
    return float(app_config.get_nested("llamacpp.ready_timeout_sec", 120))


def switch_max_wait_sec() -> float:
    """Longest a request for another model waits while new requests for the loaded model keep starting.

    A switch first lets the loaded model's in-flight requests finish (never killed); new requests for the
    loaded model still join until the switch has waited this long, then they queue behind it. Default 120."""
    try:
        return max(0.0, float(app_config.get_nested("llamacpp.switch_max_wait_sec", 120)))
    except (TypeError, ValueError):
        return 120.0


def unload_confirm_timeout_sec() -> float:
    """After stopping llama-server, how long to wait for its process to exit and its GPU memory to be released.

    No new llama-server is started while the old one still holds the GPU; past this the load fails. Default 30."""
    try:
        return max(1.0, float(app_config.get_nested("llamacpp.unload_confirm_timeout_sec", 30)))
    except (TypeError, ValueError):
        return 30.0


def api_key() -> str:
    """Optional auth token expected by llama-server's --api-key."""
    return str(app_config.get_nested("llamacpp.api_key", "") or "")


def live_weights_enabled(model_name: str = "") -> bool:
    """True when `--live-weights` is enabled globally or for `model_name`."""
    if model_name:
        m = model_cfg(resolve_model(model_name) or model_name)
        if "live_weights" in m and m["live_weights"] is not None:
            return bool(m["live_weights"])
    return bool(app_config.get_nested("llamacpp.live_weights", False))


def live_weights_token(model_name: str = "") -> str:
    """Optional static auth token for `--live-weights-token`."""
    if model_name:
        m = model_cfg(resolve_model(model_name) or model_name)
        tok = m.get("live_weights_token")
        if tok:
            return str(tok).strip()
    return str(app_config.get_nested("llamacpp.live_weights_token", "") or "").strip()


def log_file() -> str:
    """Absolute path to the llama-server log (stdout+stderr merged)."""
    import os
    logs_dir = app_config.logs_dir()
    os.makedirs(logs_dir, exist_ok=True)
    return os.path.join(logs_dir, "llama.log")


# ── Model registry ───────────────────────────────────────────────────────

def models() -> dict[str, dict[str, Any]]:
    """Registered models: name → config dict."""
    return dict(app_config.get_nested("llamacpp.models", {}) or {})


def default_model() -> str:
    """Fallback model name when a request doesn't specify one (or maps to nothing)."""
    cfg = app_config.get_nested("llamacpp.default_model", "") or ""
    if cfg:
        return str(cfg)
    # Fallback: first key in registry
    reg = models()
    return next(iter(reg), "")


def model_cfg(name: str) -> dict[str, Any]:
    """Raw per-model config dict (may be empty)."""
    return models().get(name, {}) or {}


def spec_active() -> bool:
    """True when speculative decoding is on: a real --spec-type strategy or --spec-default."""
    g = app_config.get_nested("llamacpp", {}) or {}
    types = [t.strip().lower() for t in str(g.get("spec_type", "") or "").split(",")]
    return any(t and t != "none" for t in types) or bool(g.get("spec_default"))


def effective_ctx_size(name: str) -> int:
    """Context the server is started with for `name`.

    `ctx_size_spec` (0 = off) caps it while speculative decoding is on: the draft / MTP
    context and its KV take VRAM, so a model that just fits without them needs a smaller window.
    """
    m = model_cfg(name)
    ctx = as_int(m.get("ctx_size"))
    cap = as_int(m.get("ctx_size_spec"))
    if cap > 0 and ctx > 0 and spec_active():
        return min(ctx, cap)
    return ctx


def conversation_window(name: str = "") -> int:
    """Tokens one conversation may hold on the server for `name` (default model when blank).

    The CLIs are told this so they compact before the server runs out: Claude Code via
    CLAUDE_CODE_AUTO_COMPACT_WINDOW, Codex via model_context_window / model_auto_compact_token_limit,
    Antigravity via the Gemini model list's inputTokenLimit. `conversation_ctx` sets it per model; otherwise
    the server context split over its slots (1M / 5 = 200k), since the slots share one cache. 0 = unknown."""
    key = resolve_model(name) if name else default_model()
    if not key:
        return 0
    m = model_cfg(key)
    explicit = as_int(m.get("conversation_ctx"))
    if explicit > 0:
        return explicit
    ctx = effective_ctx_size(key)
    slots = max(1, as_int(m.get("parallel")) or 1)
    return ctx // slots if ctx > 0 else 0


def resolve_model(name: str) -> str:
    """Resolve a requested model name to a registered model key.

    Lookup order:
      1. exact match in `llamacpp.models`
      2. match in `proxy.model_mapping` (then recurse — aliases may point at
         a registered model)
      3. fall back to `default_model()`

    Returns the chosen key or "" if nothing is registered at all.
    """
    if not name:
        return default_model()
    reg = models()
    if name in reg:
        return name
    mapping = app_config.get_nested("proxy.model_mapping", {}) or {}
    aliased = mapping.get(name)
    if aliased and aliased in reg:
        return aliased
    return default_model()


# ── Inference defaults ───────────────────────────────────────────────────

_INFERENCE_DEFAULTS: dict[str, Any] = {
    "temperature": 0.6,
    "top_p": 0.95,
    "top_k": 20,
    "min_p": 0.0,
    "repeat_penalty": 1.0,
    "presence_penalty": 0.0,
    "frequency_penalty": 0.0,
    "max_tokens": None,
    "stop": [],
    "context_overflow": "truncate_middle",
    "drop_prior_thinking": True,
    # Off by default: llama.cpp's own default is unrestricted thinking, and a
    # cap that bites is a deliberate choice, not something to inherit silently.
    "thinking_budget": {"enabled": False},
    # Keys are Claude Code's effort vocabulary (what the proxy is built for);
    # values are the MODEL's chat-template vocabulary. The default targets
    # low/medium/high, the one trio valid across both families we care about:
    # GPT-OSS takes it verbatim, and Qwen 3.8's template aliases high -> xhigh
    # before its `not in ('xhigh','medium','low')` raise, so nothing here can
    # trip it. Tighten `allowed` per model when the template is stricter.
    "reasoning_effort": {
        "template_key": "reasoning_effort",
        "map": {
            "none": "low", "minimal": "low", "low": "low",
            "medium": "medium", "adaptive": "medium",
            "high": "high", "xhigh": "high", "max": "high",
        },
    },
    "reasoning": {
        "enabled": True,
        "start": "<think>",
        "end": "</think>",
        "emit_thinking_blocks": True,
    },
    "structured_output": {
        "enabled": False,
        "schema": None,
        "grammar": None,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def inference_defaults() -> dict[str, Any]:
    """Global inference defaults from settings.json (merged over hard-coded defaults)."""
    override = app_config.get_nested("llamacpp.inference", {}) or {}
    return _deep_merge(_INFERENCE_DEFAULTS, override)


def inference_for(model_name: str) -> dict[str, Any]:
    """Resolved inference config for a specific model (per-model overrides global)."""
    global_cfg = inference_defaults()
    m_cfg = model_cfg(model_name)
    model_override = dict(m_cfg.get("inference_defaults") or {})
    for k in ("context_overflow", "drop_prior_thinking"):
        if k in m_cfg and k not in model_override:
            model_override[k] = m_cfg[k]
    return _deep_merge(global_cfg, model_override)


# ── Utilities ────────────────────────────────────────────────────────────

def upstream_url() -> str:
    """Base URL where llama-server is reachable (internal callers use this)."""
    h = host()
    # llama-server binds 0.0.0.0 by default for external access, but internal
    # callers should hit 127.0.0.1 to skip loopback round-trips.
    internal_host = "127.0.0.1" if h in ("0.0.0.0", "") else h
    return f"http://{internal_host}:{port()}"


def resolve_path(path_str: str) -> str:
    """Absolute path as-is; relative anchored to settings.json directory."""
    if not path_str:
        return ""
    p = Path(path_str)
    if p.is_absolute():
        return str(p)
    settings_path = Path(__import__("os").environ.get("TELECODE_SETTINGS", "settings.json"))
    return str((settings_path.resolve().parent / p).resolve())


# ── Environment for the spawned llama-server ─────────────────────────────

def parse_env_text(text: Any, source: str = "env") -> dict[str, str]:
    """Parse environment variables into a dict of {NAME: VALUE}.

    Supports:
    - dict: {"NAME": "VALUE", ...} (direct structured mapping)
    - list of pairs: [["NAME", "VALUE"], ...] or ["NAME=VALUE", ...]
    - multi-line text: one NAME=VALUE per line. Blank lines and lines starting
      with # are ignored. A line with multiple space-separated NAME=VALUE pairs
      is also supported.
    A name that is not [A-Za-z_][A-Za-z0-9_]* is dropped with a warning.
    Values have one pair of matching surrounding quotes removed. Later entries win.
    """
    out: dict[str, str] = {}
    if not text:
        return out

    if isinstance(text, dict):
        for k, v in text.items():
            name = str(k).strip()
            if not _ENV_NAME.match(name):
                _LOG.warning("llamacpp: %s invalid env var name ignored: %r", source, name)
                continue
            val = str(v).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            out[name] = val
        return out

    if isinstance(text, list):
        for item in text:
            if isinstance(item, (list, tuple)) and item:
                name = str(item[0]).strip()
                val = str(item[1]).strip() if len(item) > 1 else ""
                if not _ENV_NAME.match(name):
                    _LOG.warning("llamacpp: %s invalid env var name ignored: %r", source, name)
                    continue
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                out[name] = val
            elif isinstance(item, str) and "=" in item:
                name, _, val = item.partition("=")
                name = name.strip()
                if not _ENV_NAME.match(name):
                    _LOG.warning("llamacpp: %s invalid env var name ignored: %r", source, name)
                    continue
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                out[name] = val
        return out

    if not isinstance(text, str):
        _LOG.warning("llamacpp: %s must be a dict, list of pairs, or text; ignored: %r", source, type(text))
        return out

    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # Support space-separated NAME=VALUE pairs on a single line (e.g. from existing settings/profiles)
        tokens = line.split()
        if len(tokens) > 1 and all("=" in t and _ENV_NAME.match(t.partition("=")[0].strip()) for t in tokens):
            for t in tokens:
                name, _, val = t.partition("=")
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                out[name.strip()] = val
            continue

        name, eq, value = line.partition("=")
        name = name.strip()
        if not eq or not _ENV_NAME.match(name):
            _LOG.warning("llamacpp: %s line %d ignored (expected NAME=VALUE with a valid name): %r",
                         source, n, raw[:80])
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[name] = value
    return out


# Patched-build knobs that llama-server reads from its environment, by model setting:
# (setting, variable, kind). kind: "on" = "1" when true (absent / false sets nothing), "off" = "0" when false (the build's default
# is on), "int" = the number when > 0, "int0" = the number when set (0 included), "float" = the number when set, "str" = the text
# when not empty. A knob whose patch is switched off in the Patched Build card (or missing) sets nothing.
PATCHED_ENV_KNOBS: list[tuple[str, str, str]] = [
    # (setting, variable, kind); the patch that reads a variable is the one whose added lines name it (patcher.setting_patch_map)
    ("moe_lend_small_pools",  "LLAMA_MOE_LEND_SMALL_POOLS",    "on"),
    ("moe_hybrid_adaptive",   "LLAMA_MOE_HYBRID_ADAPTIVE",     "on"),
    ("cuda_mapped_demand",    "GGML_CUDA_MAPPED_DEMAND",       "off"),
    ("ws_limit_mib",          "LLAMA_WS_LIMIT_MIB",            "int0"),
    # Qwen4 attention index
    ("kv_index_vram",         "LLAMA_KV_INDEX_VRAM",           "str"),
    ("indexer_inplace",       "LLAMA_INDEXER_INPLACE",         "on"),
    ("kv_index_trim",         "LLAMA_KV_INDEX_TRIM",           "on"),
    ("tok_embd_lazy",         "LLAMA_TOK_EMBD_LAZY",           "on"),
    ("indexer_chunk",         "LLAMA_INDEXER_CHUNK",           "int0"),
    # Tier 2 / Tier 3 RAM optimization switches (patches 0002, 0003, 0005)
    ("kv_prune",              "LLAMA_KV_PRUNE",                "str"),
    ("kv_prune_budget",       "LLAMA_KV_PRUNE_BUDGET",         "int0"),
    ("kv_prune_sink",         "LLAMA_KV_PRUNE_SINK",           "int0"),
    ("kv_prune_window",       "LLAMA_KV_PRUNE_WINDOW",         "int0"),
    ("kv_think_keep",         "LLAMA_KV_THINK_KEEP",           "str"),
    ("kv_host_lowbit",        "LLAMA_KV_HOST_LOWBIT",          "str"),
    ("shadowkv_dir",          "LLAMA_SHADOWKV_DIR",            "str"),
    ("rs_ckpt_quant",         "LLAMA_RS_CKPT_QUANT",           "str"),
    ("moe_cold_trim",         "LLAMA_MOE_COLD_TRIM",           "on"),
    ("ws_trim",               "LLAMA_WS_TRIM",                 "off"),
    ("lmcache_dedup",         "LLAMA_LMCACHE_DEDUP",           "off"),
    ("ckpt_compress",         "LLAMA_CKPT_COMPRESS",           "off"),
    ("op_offload_min_batch",  "GGML_OP_OFFLOAD_MIN_BATCH",     "int"),
    # kernel switches, on in the build
    ("fattn_vec_pack",        "GGML_CUDA_FATTN_VEC_PACK",      "off"),
    ("fa_chunk_rows",         "GGML_CUDA_FA_CHUNK_ROWS",       "int"),
    ("fa_qload",              "GGML_CUDA_FA_QLOAD",            "int0"),
    ("kv_host_distinct",      "GGML_CUDA_KV_HOST_DISTINCT",    "int0"),
    ("cpu_vec_dot_x4",        "GGML_CPU_VEC_DOT_X4",           "off"),
    ("host_register_alloc",   "GGML_CUDA_HOST_REGISTER_ALLOC", "off"),
    ("kv_host_dedup",         "GGML_CUDA_KV_HOST_DEDUP",       "off"),
    ("mmid_chunk",            "GGML_CUDA_MMID_CHUNK",          "off"),
    ("cpu_vec_dot_xn",        "GGML_CPU_VEC_DOT_XN",           "off"),
    ("cpu_xn_tiled_from",     "GGML_CPU_XN_TILED_FROM",        "int"),
    ("cpu_mmid_skip_unused",  "GGML_CPU_MMID_SKIP_UNUSED",     "off"),
    ("cpu_q8k_avx2",          "GGML_CPU_Q8K_AVX2",             "off"),
    # speculative: the HiDraft far-page store (with --spec-dflash-far-pages)
    ("hidraft_type",          "LLAMA_HIDRAFT_TYPE",            "str"),
    ("hidraft_sel_layer",     "LLAMA_HIDRAFT_SEL_LAYER",       "int"),
    ("hidraft_max_tokens",    "LLAMA_HIDRAFT_MAX_TOKENS",      "int"),
    # diagnostics (logs only)
    ("trace_steps",           "LLAMA_SERVER_STEP_TRACE",       "on"),
    ("trace_cuda_pool",       "GGML_CUDA_POOL_TRACE",          "on"),
    ("trace_lend",            "LLAMA_MOE_HYBRID_LEND_TRACE",   "on"),
    ("trace_op_profile",      "GGML_CUDA_OP_PROFILE",          "on"),
    ("moe_hybrid_dump",       "LLAMA_MOE_HYBRID_DUMP",         "str"),
    ("trace_sched_prof",      "GGML_SCHED_PROF",               "int"),
    ("trace_kv_overlap",      "GGML_CUDA_KV_HOST_OVERLAP",     "int"),
    ("trace_mmid_stats",      "GGML_CPU_MMID_STATS",           "int"),
]


def patched_env_for(m_cfg: dict) -> dict[str, str]:
    """Environment variables of the PATCHED_ENV_KNOBS a model config sets."""
    out: dict[str, str] = {}
    try:
        from llamacpp import patcher
        owner = patcher.setting_patch_map()
        on = patcher.setting_patch_on
    except Exception:
        owner, on = {}, (lambda _k: False)
    for key, var, kind in PATCHED_ENV_KNOBS:
        if key not in m_cfg or m_cfg.get(key) is None:
            continue
        # only a variable some patch of the series reads, and only while that patch is switched on
        if key not in owner or not on(key):
            continue
        v = m_cfg.get(key)
        if kind == "on":
            if bool(v):
                out[var] = "1"
        elif kind == "off":
            if not bool(v):
                out[var] = "0"
        elif kind == "int":
            if as_int(v) > 0:
                out[var] = str(as_int(v))
        elif kind == "int0":
            out[var] = str(max(as_int(v), 0))
        elif kind == "float":
            out[var] = f"{as_float(v):g}"
        elif kind == "str":
            t = str(v).strip()
            if t and t.lower() not in ("off", "0", "none"):
                out[var] = t
    # the op profile times each op of an uncaptured graph: CUDA graphs must be off for it
    if out.get("GGML_CUDA_OP_PROFILE") == "1":
        out.setdefault("GGML_CUDA_DISABLE_GRAPHS", "1")
    return out


def extra_env(model_name: str = "") -> dict[str, str]:
    """Environment variables to add for a llama-server spawn: global `llamacpp.env`,
    then the model's own `llamacpp.models.<m>.env` on top (it overrides)."""
    env = parse_env_text(app_config.get_nested("llamacpp.env", {}) or {}, "llamacpp.env")

    # Global knobs that map to environment variables if not overridden
    g_moe_thresh = app_config.get_nested("llamacpp.moe_threshold", None)
    if g_moe_thresh is not None and "GGML_CUDA_MOE_THRESHOLD" not in env:
        try:
            if float(g_moe_thresh) > 0:
                env["GGML_CUDA_MOE_THRESHOLD"] = str(g_moe_thresh)
        except (ValueError, TypeError):
            pass

    g_prune = app_config.get_nested("llamacpp.layer_drop_range", None) or app_config.get_nested("llamacpp.prune_layers", None)
    if g_prune and "LLAMA_PRUNE_LAYERS" not in env:
        env["LLAMA_PRUNE_LAYERS"] = str(g_prune).strip()

    g_ratio = app_config.get_nested("llamacpp.layer_prune_ratio", None) or app_config.get_nested("llamacpp.keep_ratio", None)
    if g_ratio is not None and "LLAMA_KEEP_RATIO" not in env:
        try:
            rf = float(g_ratio)
            if 0.0 < rf < 1.0:
                env["LLAMA_KEEP_RATIO"] = f"{rf:.4f}"
        except (ValueError, TypeError):
            pass

    g_async = app_config.get_nested("llamacpp.async_decode", None)
    if g_async is not None and "LLAMA_SERVER_ASYNC_DECODE" not in env:
        env["LLAMA_SERVER_ASYNC_DECODE"] = "1" if bool(g_async) else "0" 

    g_sync = str(app_config.get_nested("llamacpp.cuda_sync_mode", "") or "").strip().lower()
    if g_sync in ("auto", "spin", "yield", "blocking") and "GGML_CUDA_SYNC_MODE" not in env:
        env["GGML_CUDA_SYNC_MODE"] = g_sync

    g_pace = app_config.get_nested("llamacpp.thermal_pace", None)
    if g_pace is not None and "LLAMA_SERVER_THERMAL_PACE" not in env:
        env["LLAMA_SERVER_THERMAL_PACE"] = "1" if bool(g_pace) else "0"

    if model_name:
        resolved = resolve_model(model_name) or model_name
        m_cfg = model_cfg(resolved)
        env.update(parse_env_text(m_cfg.get("env", {}) or {},
                                  f"llamacpp.models.{resolved}.env"))

        # Model-specific bandwidth & layer pruning knobs (Patch 0006)
        m_moe_thresh = m_cfg.get("moe_threshold")
        if m_moe_thresh is not None and "GGML_CUDA_MOE_THRESHOLD" not in (m_cfg.get("env") or {}):
            try:
                if float(m_moe_thresh) > 0:
                    env["GGML_CUDA_MOE_THRESHOLD"] = str(m_moe_thresh)
            except (ValueError, TypeError):
                pass

        m_prune = m_cfg.get("layer_drop_range") or m_cfg.get("prune_layers")
        if m_prune and "LLAMA_PRUNE_LAYERS" not in (m_cfg.get("env") or {}):
            env["LLAMA_PRUNE_LAYERS"] = str(m_prune).strip()

        m_ratio = m_cfg.get("layer_prune_ratio") or m_cfg.get("keep_ratio")
        if m_ratio is not None and "LLAMA_KEEP_RATIO" not in (m_cfg.get("env") or {}):
            try:
                rf = float(m_ratio)
                if 0.0 < rf < 1.0:
                    env["LLAMA_KEEP_RATIO"] = f"{rf:.4f}"
            except (ValueError, TypeError):
                pass

        # CUDA temporary pool (patched build): free cached buffers of N MiB and more before allocating a larger one, so
        # attention buffers that grow with long answers at depth do not all stay cached (Qwen4-35B, 3 x 190k, 400-token
        # answers: peak 11,447 -> 10,028 MiB together with kv_rows_per_token). 0 / absent = keep them, as upstream.
        m_trim = as_int(m_cfg.get("cuda_pool_trim_mib"))
        if m_trim > 0 and "GGML_CUDA_POOL_TRIM_MIB" not in (m_cfg.get("env") or {}):
            env["GGML_CUDA_POOL_TRIM_MIB"] = str(m_trim)

        # Patched-build environment knobs (tray: the model page). An explicit model env entry wins; an absent key sets nothing.
        own_env = m_cfg.get("env") or {}
        for k, v in patched_env_for(m_cfg).items():
            if k not in own_env:
                env[k] = v

        m_async = m_cfg.get("async_decode")
        if m_async is not None and "LLAMA_SERVER_ASYNC_DECODE" not in (m_cfg.get("env") or {}):
            env["LLAMA_SERVER_ASYNC_DECODE"] = "1" if bool(m_async) else "0" 

        m_sync = str(m_cfg.get("cuda_sync_mode") or "").strip().lower()
        if m_sync in ("auto", "spin", "yield", "blocking") and "GGML_CUDA_SYNC_MODE" not in (m_cfg.get("env") or {}):
            env["GGML_CUDA_SYNC_MODE"] = m_sync

        m_pace = m_cfg.get("thermal_pace")
        if m_pace is not None and "LLAMA_SERVER_THERMAL_PACE" not in (m_cfg.get("env") or {}):
            env["LLAMA_SERVER_THERMAL_PACE"] = "1" if bool(m_pace) else "0"

        # Model load (patch 0007): readers / read size from llamacpp.models.<m>.load_readers / load_chunk_mb (the tray's
        # Benchmark & tune writes them), fast_load false = the ordinary reader. An explicit model env entry wins.
        from llamacpp.load_bench import env_for
        for k, v in env_for(m_cfg).items():
            if k not in (m_cfg.get("env") or {}):
                env[k] = v

        # OpenBMB llama.cpp-omni LES 2.0 + TDM duplex defaults when using an omni model
        if is_omni_model(resolved):
            omni_defaults = {
                "OMNI_TTS_RETRY_FIRST": "1",
                "LLAMA_MOE_KEEP_DECODE": "1",
                "LLAMA_MOE_LOOKAHEAD_PREFETCH": "1",
                "LLAMA_MOE_LOOKAHEAD_PREFETCH_DEPTH": "8",
                "LLAMA_MOE_IO_THREADS": "8",
                "LLAMA_MOE_F_NOCACHE": "0",
                "OMNI_O5_WINDOW_MODE": "capacity",
                "OMNI_O5_EAGER_PCM": "1",
                "OMNI_O5_AUDIO_GRACE_MS": "120",
                "OMNI_O5_REQUIRE_PROMPT_CACHE": "1",
            }
            for ok, ov in omni_defaults.items():
                if ok not in own_env:
                    env.setdefault(ok, ov)

    # When Blackwell GPU is detected, keep GGML_CUDA_REGISTER_HOST=1 automatically on
    # (page-locks host model buffers for high-speed PCIe DMA saturation) unless user explicitly opted out.
    try:
        from llamacpp.vram import is_blackwell_gpu
        if is_blackwell_gpu() and "GGML_CUDA_REGISTER_HOST" not in env:
            env["GGML_CUDA_REGISTER_HOST"] = "1"
    except Exception:
        pass

    # Windows: llama.cpp's VMM memory pool (patch 0008 switch). WDDM gives a process a video-memory budget below
    # the card's free memory (DXGI: 11,176 of 11,944 MiB on the 12 GB RTX 5070 Ti); the VMM pool's
    # cuMemSetAccess fails with "device not ready" once the process is over it, cudaMalloc does not. The 27B at
    # 100k context loads at 11,333 MiB, so every real prompt aborted it. The legacy pool measured the same speed
    # (2026-11-09: 503 vs 505 tok/s prompt, 14.9 vs 15.6 tok/s generation). A value in the env settings wins.
    if sys.platform == "win32" and "GGML_CUDA_DISABLE_VMM" not in env:
        env["GGML_CUDA_DISABLE_VMM"] = "1"

    return env


def spawn_env(model_name: str = "") -> dict[str, str] | None:
    """Full child environment (os.environ + extras), or None when there are no
    extras so the child inherits unchanged. Rebuilt on every spawn."""
    extra = extra_env(model_name)
    if not extra:
        return None
    import os
    env = dict(os.environ)
    env.update(extra)
    return env



