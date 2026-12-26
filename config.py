"""
Single source of truth — everything loaded from settings.json.

No .env file. No os.getenv() calls anywhere else in the project.
All modules import accessors from here only.

Hot-reload: call config.reload() at runtime (e.g. from /settings reload).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_SETTINGS_PATH = Path(os.environ.get("TELECODE_SETTINGS", "settings.json")).resolve()


def _settings_dir() -> Path:
    """Directory containing the active settings.json (for resolving relative paths)."""
    return _SETTINGS_PATH.resolve().parent


def _resolve_path(path_str: str) -> str:
    """Resolve `store_path` / `logs_dir`: absolute paths unchanged; relative paths
    are anchored to the directory containing settings.json (not process cwd).

    This matches how `proxy/server.py` resolves `data/logs` for debug dumps, so
    `telecode.log` and `proxy_full_*.json` stay in the same folder when cwd differs
    (e.g. Scheduled Task, `pythonw` from another working directory).
    """
    p = Path(path_str)
    if p.is_absolute():
        return str(p)
    return str((_settings_dir() / p).resolve())


def _load() -> dict[str, Any]:
    if not _SETTINGS_PATH.exists():
        raise FileNotFoundError(
            f"\n\nsettings.json not found at: {_SETTINGS_PATH.resolve()}\n"
            "→ Edit settings.json and fill in your values.\n"
        )
    with open(_SETTINGS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def write_settings_file(path: Any, data: dict[str, Any]) -> None:
    """Write settings.json so a crash or power cut leaves the old file or the
    new one, never a hole: temp file → flush → fsync → os.replace. Rewriting in
    place (truncate + write) once left a settings.json of 13,973 NUL bytes after
    a shutdown landed between the size update and the data flush."""
    target = os.fspath(path)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)


def _save(data: dict[str, Any]) -> None:
    write_settings_file(_SETTINGS_PATH, data)


# Standard effort presets. Auto-seeded into reasoning_effort_map on load so
# every value a client can send hits a real entry. Users edit values freely
# but the tray blocks deletion of these keys.
#
# The list is the union of three sources, not one vocabulary:
#   Claude Code's effort slider  low | medium | high | xhigh | max
#   OpenAI Responses API         minimal | low | medium | high | xhigh | none
#   Anthropic `thinking.type`    disabled -> none, adaptive -> adaptive
#                                (resolved in translate.py, never sent as an
#                                 effort string by the client itself)
# So `minimal` is OpenAI-only and `adaptive`/`none` are proxy-internal —
# none of them are droppable just because Claude Code's slider lacks them.
#
# Order is the tray's render + sort order (`_EFF_ORDER`), so it must read as
# ascending effort. `adaptive` is last because it is not a level at all: it
# hands the decision to the model.
STANDARD_EFFORT_KEYS: tuple[str, ...] = (
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "adaptive",
)

# Ladder is capped at 8192 at `max`. Note this makes `max` a real cap rather
# than the "key absent -> unlimited" case it used to be; nothing here is
# unlimited any more. Remove a key entirely to get unlimited back.
_STANDARD_EFFORT_DEFAULTS: dict[str, dict[str, Any]] = {
    "none":     {"thinking_budget_tokens": 1},
    "minimal":  {"thinking_budget_tokens": 512},
    "low":      {"thinking_budget_tokens": 1024},
    "medium":   {"thinking_budget_tokens": 2048},
    "high":     {"thinking_budget_tokens": 4096},
    "xhigh":    {"thinking_budget_tokens": 8192},
    "max":      {"thinking_budget_tokens": 16384},
    "adaptive": {"thinking_budget_tokens": 2048},
}


# Per-model twin of _STANDARD_EFFORT_DEFAULTS, for the *template* string
# rather than the token budget. Keys are the effort levels above; values are
# what the model's chat template expects. low/medium/high is the one trio
# valid across both families we care about — GPT-OSS takes it verbatim, and
# Qwen 3.8 aliases high -> xhigh before its raise check, which is why `xhigh`
# and `max` map to "high" rather than to "xhigh": the alias is portable, the
# literal is not (GPT-OSS rejects "xhigh").
#
# Consequence worth knowing when tuning a Qwen 3.8 model: high/xhigh/max all
# land on the template's top tier, so the top three levels are one level in
# practice. Override per model if you want them to differ. Qwen 3.8's tiers
# are prompt text, not budgets — `medium` injects no instruction at all.
_STANDARD_EFFORT_TEMPLATE_DEFAULTS: dict[str, str] = {
    "none":     "low",
    "minimal":  "low",
    "low":      "low",
    "medium":   "medium",
    "high":     "high",
    "xhigh":    "high",
    "max":      "high",
    "adaptive": "medium",
}


# The two default tables above are seeded into two different places — the
# budget one into llamacpp.inference.reasoning_effort_map, the template one
# into every model's inference_defaults.reasoning_effort.map — and both must
# offer the same key set or the tray shows a key in one map and not the
# other. Letting them drift is exactly how `xhigh` ended up missing from the
# code while present in settings.example.json. Fail loudly at import rather
# than silently seeding a half-populated map.
def _assert_effort_tables_agree() -> None:
    canonical = set(STANDARD_EFFORT_KEYS)
    for name, table in (("_STANDARD_EFFORT_DEFAULTS", _STANDARD_EFFORT_DEFAULTS),
                        ("_STANDARD_EFFORT_TEMPLATE_DEFAULTS",
                         _STANDARD_EFFORT_TEMPLATE_DEFAULTS)):
        missing = canonical - set(table)
        extra = set(table) - canonical
        if missing or extra:
            raise RuntimeError(
                f"{name} disagrees with STANDARD_EFFORT_KEYS: "
                f"missing={sorted(missing)} extra={sorted(extra)}"
            )


_assert_effort_tables_agree()


def _ensure_model_effort_maps(data: dict[str, Any]) -> bool:
    """Seed each model's inference_defaults.reasoning_effort.

    Same contract as _ensure_standard_effort_map: fill only what is missing,
    never overwrite. Without this the tray renders empty boxes for a mapping
    that is actually in force via _INFERENCE_DEFAULTS — the "looks unset but
    isn't" trap that makes a settings UI untrustworthy.
    """
    models = data.get("llamacpp", {}).get("models")
    if not isinstance(models, dict):
        return False
    changed = False
    for _name, model in models.items():
        if not isinstance(model, dict):
            continue
        inf = model.setdefault("inference_defaults", {})
        if not isinstance(inf, dict):
            continue
        eff = inf.get("reasoning_effort")
        if not isinstance(eff, dict):
            eff = {}
            inf["reasoning_effort"] = eff
            changed = True
        if "template_key" not in eff:
            eff["template_key"] = "reasoning_effort"
            changed = True
        mapping = eff.get("map")
        if not isinstance(mapping, dict):
            mapping = {}
            eff["map"] = mapping
            changed = True
        # Iterate STANDARD_EFFORT_KEYS, not the defaults dict — the canonical
        # list is the single source of truth for *which* keys exist, so this
        # map and llamacpp.inference.reasoning_effort_map can never disagree
        # about its key set.
        for k in STANDARD_EFFORT_KEYS:
            if k not in mapping:
                mapping[k] = _STANDARD_EFFORT_TEMPLATE_DEFAULTS[k]
                changed = True
    return changed


def _ensure_standard_effort_map(data: dict[str, Any]) -> bool:
    """Seed any missing STANDARD_EFFORT_KEYS into the reasoning_effort_map.

    Returns True if the settings dict was mutated (caller should persist).
    Existing entries are never overwritten — only missing keys are filled.
    """
    inf = data.get("llamacpp", {}).get("inference")
    if not isinstance(inf, dict):
        return False
    mapping = inf.get("reasoning_effort_map")
    if mapping is None:
        mapping = {}
        inf["reasoning_effort_map"] = mapping
    if not isinstance(mapping, dict):
        return False
    changed = False
    for k in STANDARD_EFFORT_KEYS:
        if k not in mapping:
            mapping[k] = dict(_STANDARD_EFFORT_DEFAULTS[k])
            changed = True
    return changed


# Moved from llamacpp.* to llamacpp.models.<m>.*: every slot's KV decides whether a model fits, so one value cannot serve all models.
_PER_MODEL_SLOT_KEYS = ("parallel", "kv_unified", "kv_unified_per_slot")


def _migrate_slot_keys(data: dict[str, Any]) -> bool:
    """Copy a leftover top-level llamacpp.parallel / kv_unified / kv_unified_per_slot into every model that has no value of its own,
    then drop the top-level key (argv reads them per model only). Returns True if the settings dict was mutated."""
    lc = data.get("llamacpp")
    if not isinstance(lc, dict):
        return False
    models = lc.get("models") if isinstance(lc.get("models"), dict) else {}
    changed = False
    for k in _PER_MODEL_SLOT_KEYS:
        if k not in lc:
            continue
        val = lc.pop(k)
        changed = True
        for model in models.values():
            if isinstance(model, dict) and k not in model:
                model[k] = val
    return changed


# Proxy client-profile keys folded into proxy.drop_client_context (one list of ids), and keys whose behaviour is
# now always on (no setting). See proxy/config.py DROP_IDS.
_OLD_DROP_BOOLS = {"strip_client_system_prompt": ("client_system_prompt", False), "strip_reminders": ("reminders", False),
                   "strip_agent_types": ("agent_types", True), "strip_skills": ("skills", False),
                   "strip_mcp_instructions": ("mcp_instructions", False)}
_OLD_KEEP_COUNTS = {"keep_claude_md": "claude_md", "keep_rules": "rules", "keep_memory": "memory"}
_REMOVED_PROXY_KEYS = ("sort_tools", "mid_system_messages", "inject_date_location", "auto_load_tools")
_DROP_ORDER = ("client_system_prompt", "reminders", "agent_types", "skills", "mcp_instructions", "claude_md", "rules",
               "memory")


def _old_drop_list(scope: dict[str, Any], base: dict[str, Any]) -> list[str]:
    """The drop list the old keys describe: a key in `scope` wins over `base` (the global keys), else its default.
    A keep count drops its documents only at 0; -1 and N >= 1 keep them (N was never used)."""
    def val(k: str, default: Any) -> Any:
        return scope[k] if k in scope else base.get(k, default)
    out = {i for k, (i, d) in _OLD_DROP_BOOLS.items() if bool(val(k, d))}
    for k, i in _OLD_KEEP_COUNTS.items():
        try:
            if int(val(k, -1)) == 0:
                out.add(i)
        except (TypeError, ValueError):
            pass
    return [i for i in _DROP_ORDER if i in out]


def _migrate_proxy_profile_keys(data: dict[str, Any]) -> bool:
    """Convert the old per-setting proxy keys once into proxy.drop_client_context (globally and per profile, same
    behaviour), and drop the keys that are now always on. Returns True if the settings dict was mutated."""
    px = data.get("proxy")
    if not isinstance(px, dict):
        return False
    old = set(_OLD_DROP_BOOLS) | set(_OLD_KEEP_COUNTS) | set(_REMOVED_PROXY_KEYS)
    profs = [p for p in (px.get("client_profiles") or []) if isinstance(p, dict)]
    if not (old & set(px)) and not any(old & set(p) for p in profs):
        return False
    base = {k: px[k] for k in px if k in old}
    global_list = (_old_drop_list(base, {}) if "drop_client_context" not in px
                   else [i for i in px["drop_client_context"] if i in _DROP_ORDER])
    if "drop_client_context" not in px and (set(_OLD_DROP_BOOLS) | set(_OLD_KEEP_COUNTS)) & set(px):
        px["drop_client_context"] = global_list
    converted = []
    for p in profs:
        own = {k: p[k] for k in p if k in old}
        if "drop_client_context" not in p and (set(_OLD_DROP_BOOLS) | set(_OLD_KEEP_COUNTS)) & set(own):
            lst = _old_drop_list(own, base)
            if lst != global_list:
                p["drop_client_context"] = lst
                converted.append(f"{p.get('name', '?')}={lst}")
        for k in own:
            p.pop(k, None)
    for k in list(base):
        px.pop(k, None)
    import logging
    logging.getLogger("telecode.config").info(
        "settings: proxy profile keys migrated to drop_client_context (global=%s%s); removed %s",
        global_list, "; " + ", ".join(converted) if converted else "", ", ".join(sorted(old)))
    return True


def _fixups(data: dict[str, Any]) -> bool:
    return (_ensure_standard_effort_map(data) | _ensure_model_effort_maps(data) | _migrate_slot_keys(data)
            | _migrate_proxy_profile_keys(data))


_raw: dict[str, Any] = _load()
if _fixups(_raw):
    _save(_raw)


def reload() -> None:
    global _raw
    _raw = _load()
    if _fixups(_raw):
        _save(_raw)


def save() -> None:
    _save(_raw)


def raw() -> dict[str, Any]:
    return _raw


def set_nested(dotpath: str, value: Any) -> None:
    keys = _split_path(dotpath)
    node = _raw
    for key in keys[:-1]:
        node = node.setdefault(key, {})
    node[keys[-1]] = value
    save()


def get_nested(dotpath: str, default: Any = None) -> Any:
    node = _raw
    for key in _split_path(dotpath):
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def _split_path(path: str) -> list[str]:
    """Split dotpath by '.' but allow escaping dots with '\\.'."""
    parts = []
    current = []
    escaped = False
    for char in path:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ".":
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


# ── Telegram ──────────────────────────────────────────────────────────────────
def telegram_token()    -> str:      return _raw["telegram"]["bot_token"]
def telegram_group_id() -> int:      return int(_raw["telegram"]["group_id"])
def allowed_user_ids()  -> set[int]:
    ids = _raw["telegram"].get("allowed_user_ids", [])
    return set(ids) if ids else set()
def telegram_auto_start()   -> bool: return bool(_raw["telegram"].get("auto_start",   True))
def telegram_auto_restart() -> bool: return bool(_raw["telegram"].get("auto_restart", True))


# ── Paths ─────────────────────────────────────────────────────────────────────
def store_path() -> str:
    return _resolve_path(_raw["paths"]["store_path"])


def logs_dir() -> str:
    return _resolve_path(_raw["paths"].get("logs_dir", "./data/logs"))


def pty_cwd() -> str:
    """PTY working directory — always home directory."""
    return str(Path.home())


# ── Streaming ─────────────────────────────────────────────────────────────────
def stream_interval() -> float: return float(_raw["streaming"]["interval_sec"])
def max_msg_length()  -> int:   return int(_raw["streaming"]["max_message_length"])
def idle_timeout()    -> int:   return int(_raw["streaming"]["idle_timeout_sec"])


def _streaming_cfg() -> dict[str, Any]:
    return _raw.get("streaming", {}) or {}


def stream_idle_sec() -> float:
    """Seconds of PTY silence before treating a streaming burst as complete."""
    return float(_streaming_cfg().get("idle_sec", 2.0))


def stream_max_wait_sec() -> float:
    """Upper bound on how long to buffer a continuous stream before forcing a flush."""
    return float(_streaming_cfg().get("max_wait_sec", 5.0))


def tool_stream_idle_sec(key: str) -> float:
    """Per-tool override for PTY idle flush; falls back to the global default."""
    override = tool_cfg(key).get("streaming", {}).get("idle_sec")
    # the tray row's 0 means "inherit global" — the slider can't store "unset"
    return float(override) if override else stream_idle_sec()


def tool_stream_max_wait_sec(key: str) -> float:
    """Per-tool override for PTY max-wait flush; falls back to the global default."""
    override = tool_cfg(key).get("streaming", {}).get("max_wait_sec")
    return float(override) if override else stream_max_wait_sec()   # 0 = inherit global


# ── STT ───────────────────────────────────────────────────────────────────────
# Only the connection target. VoxType controls which STT model is loaded.
def stt_enabled()  -> bool: return bool(_raw["voice"]["stt"]["enabled"])
def stt_base_url() -> str:  return _raw["voice"]["stt"]["base_url"]


# ── TTS ───────────────────────────────────────────────────────────────────────
# Only the connection target. VoxType controls which TTS model + voice is used.
def tts_enabled()  -> bool:
    return bool(((_raw.get("voice") or {}).get("tts") or {}).get("enabled", False))
def tts_base_url() -> str:
    return str(((_raw.get("voice") or {}).get("tts") or {}).get(
        "base_url", "http://127.0.0.1:6600/v1"))


# ── Capture intervals ────────────────────────────────────────────────────────
def image_interval() -> float:
    """Seconds between image capture sends."""
    return float(_raw.get("capture", {}).get("image_interval", 15))

def video_interval() -> int:
    """Seconds per video chunk (= recording length per segment)."""
    return int(_raw.get("capture", {}).get("video_interval", 60))


# ── Tools ─────────────────────────────────────────────────────────────────────
def tool_cfg(key: str) -> dict[str, Any]:
    return _raw.get("tools", {}).get(key, {})

def tool_name(key: str) -> str:
    return tool_cfg(key).get("name", "") or key.replace("-", " ").title()

def tool_icon(key: str) -> str:
    return tool_cfg(key).get("icon", "") or "🔧"

def tool_startup_cmd(key: str) -> list[str]:
    return list(tool_cfg(key).get("startup_cmd", [key]))

def tool_flags(key: str) -> list[str]:
    return list(tool_cfg(key).get("flags", []))

def tool_env(key: str) -> dict[str, str]:
    env = {k: v for k, v in tool_cfg(key).get("env", {}).items() if v}
    # A Claude Code tool pointed at this proxy (claude-local) compacts at the server's per-conversation room,
    # not at the window Claude Code assumes for the model name; a value set in the tool's env wins.
    base = str(env.get("ANTHROPIC_BASE_URL", "")).rstrip("/")
    if base.endswith(f":{proxy_port()}"):
        mname = str(env.get("ANTHROPIC_MODEL", "")).strip()
        if mname:
            for tier in ("OPUS", "SONNET", "HAIKU", "FABLE"):
                env.setdefault(f"ANTHROPIC_DEFAULT_{tier}_MODEL", mname)
        if "CLAUDE_CODE_GATEWAY_HINT_HEADERS" not in env:
            env["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] = "1"
        try:
            import llamacpp.config as llama_cfg
            w = llama_cfg.conversation_window(str(env.get("ANTHROPIC_MODEL", "")))
            if w > 0:
                if "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env:
                    env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(w)
                if "CLAUDE_CODE_MAX_CONTEXT_TOKENS" not in env:
                    env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(w)
        except Exception:
            pass
    return env

def tool_session_args(key: str) -> dict[str, str]:
    return dict(tool_cfg(key).get("session", {}))

def all_tool_keys() -> list[str]:
    return list(_raw.get("tools", {}).keys())


# ── Computer control ────────────────────────────────────────────────────────
def _computer_cfg() -> dict[str, Any]:
    return tool_cfg("computer")

def computer_api_base_url() -> str:
    return _computer_cfg().get("api", {}).get("base_url", "http://localhost:1234/v1")

def computer_api_key() -> str:
    return _computer_cfg().get("api", {}).get("api_key", "")

def computer_model() -> str:
    return _computer_cfg().get("api", {}).get("model", "")

def computer_api_format() -> str:
    fmt = _computer_cfg().get("api", {}).get("format", "openai").lower()
    return fmt if fmt in ("openai", "anthropic") else "openai"

def computer_capture_interval() -> float:
    return float(_computer_cfg().get("capture_interval", 3))

def computer_system_prompt() -> str:
    return _computer_cfg().get("system_prompt", "")

def computer_max_history() -> int:
    return int(_computer_cfg().get("max_history", 20))


# ── MCP server ────────────────────────────────────────────────────────────────
def mcp_server_enabled() -> bool: return bool(get_nested("mcp_server.enabled", False))
def mcp_server_host()    -> str:  return get_nested("mcp_server.host", "127.0.0.1")
def mcp_server_port()    -> int:  return int(get_nested("mcp_server.port", 1236))


def audio_endpoint(kind: str) -> str:
    """Root URL (no /v1) of the STT / TTS server — ONE setting per modality,
    Audio → STT / TTS → Endpoint (voice.<kind>.base_url), shared by Telegram
    voice and the transcribe / speak tools (MCP + proxy)."""
    url = str(get_nested(f"voice.{kind}.base_url", "") or "").strip().rstrip("/")
    if not url:
        return "http://127.0.0.1:6600"
    return url[:-3] if url.endswith("/v1") else url


def audio_enabled(kind: str) -> bool:
    """Audio → STT / TTS → Enabled — gates Telegram voice and the tools alike."""
    return bool(get_nested(f"voice.{kind}.enabled", True))


# ── Triggers (the one scheduler, services/triggers) ─────────────────────────
# heartbeat.enabled keeps its meaning: HEARTBEAT.md-compiled triggers fire on
# their schedule only while it is on ("fire now" always works). Other triggers
# fire whenever the proxy is up. Fresh-session fires live this long.
def heartbeat_enabled()                  -> bool: return bool(get_nested("heartbeat.enabled", False))
def heartbeat_ephemeral_ttl_seconds()    -> int:  return int(get_nested("heartbeat.ephemeral_ttl_seconds", 3600))
def triggers_tick_seconds()              -> int:  return _int_setting("triggers.tick_seconds", 15)
def triggers_max_fires_per_tick()        -> int:  return _int_setting("triggers.max_fires_per_tick", 4)


# ── Proxy ─────────────────────────────────────────────────────────────────────
def proxy_enabled()      -> bool: return bool(get_nested("proxy.enabled", False))
def proxy_port()         -> int:  return int(get_nested("proxy.port", 1235))
def proxy_upstream_url() -> str:  return get_nested("proxy.upstream_url", "http://localhost:1234")


# ── Task engines: local mode (is_local=True) ──────────────────────────────────
def _int_setting(path: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(get_nested(path, default) or default))
    except (TypeError, ValueError):
        return default


# Task queue worker pools. Interactive = Task-mode submits and TeleDesign turns;
# background = routines, heartbeat fires and pipeline-run steps. Separate pools
# so a burst of background work can never starve an interactive request.
# Read once when the queue is created (restart to resize).
def tasks_interactive_workers() -> int: return _int_setting("tasks.pools.interactive_workers", 4)
def tasks_background_workers()  -> int: return _int_setting("tasks.pools.background_workers", 3)


def tasks_kill_grace_seconds() -> float:
    """Engine Runner: seconds between the graceful CTRL_BREAK and the tree kill
    on cancel/timeout (`tasks.kill_grace_sec`, default 3; 0 = kill at once)."""
    try:
        return max(0.0, float(get_nested("tasks.kill_grace_sec", 3.0)))
    except (TypeError, ValueError):
        return 3.0


def _float_setting(path: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(get_nested(path, default)))
    except (TypeError, ValueError):
        return default


# Session rotation (P2): a resumed conversation whose cumulative budget tokens
# (input + cache writes + output; cache reads excluded) pass this is asked for
# a handoff and continued in a fresh session. 0 = never rotate on tokens.
def _count_setting(path: str, default: int) -> int:
    """Like _int_setting, but 0 is a real value (= off), not "unset"."""
    v = get_nested(path, default)
    try:
        return max(0, int(default if v is None or v == "" else v))
    except (TypeError, ValueError):
        return default


def tasks_rotate_after_tokens() -> int: return _count_setting("tasks.rotate_after_tokens", 400_000)
# A routine's conversation is rotated after this many fires (0 = never).
def tasks_rotate_after_fires()  -> int: return _count_setting("tasks.rotate_after_fires", 50)
# Auto-retry backoff for transient step failures: base * 2**(n-1) seconds.
def tasks_retry_backoff_seconds() -> float: return _float_setting("tasks.retry_backoff_sec", 10.0)


# Workspace snapshots (shadow git under data/snapshots/<workspace>.git).
def snapshots_enabled()     -> bool: return bool(get_nested("tasks.snapshots.enabled", True))
def snapshots_keep()        -> int:  return _int_setting("tasks.snapshots.keep", 200)
def snapshots_max_file_mb() -> int:  return _int_setting("tasks.snapshots.max_file_mb", 50)
def snapshots_max_repo_mb() -> int:  return _int_setting("tasks.snapshots.max_repo_mb", 2048)


# ── Agent memory (P4, services/memory/) ──────────────────────────────────────
# Reflection: after N runs of an agent (0 = off), and nightly on the cron (UTC by
# default) when switched on per agent. Runs in the cloud unless reflect_local.
def tasks_memory_reflect_after_runs() -> int: return _count_setting("tasks.memory.reflect_after_runs", 10)
def tasks_memory_reflect_cron() -> str: return str(get_nested("tasks.memory.reflect_cron", "30 3 * * *") or "30 3 * * *")
def tasks_memory_reflect_tz() -> str: return str(get_nested("tasks.memory.reflect_tz", "UTC") or "UTC")
def tasks_memory_reflect_local() -> bool: return bool(get_nested("tasks.memory.reflect_local", False))
def tasks_memory_reflect_model() -> str: return str(get_nested("tasks.memory.reflect_model", "") or "").strip()


def tasks_local_max_output_tokens() -> int:
    """CLAUDE_CODE_MAX_OUTPUT_TOKENS for local-mode Claude Code runs. Default
    16384, matching the hand-run `claudel.bat` launcher."""
    try:
        return int(get_nested("tasks.local.max_output_tokens", 16384) or 16384)
    except (TypeError, ValueError):
        return 16384


# ── Validation ────────────────────────────────────────────────────────────────
def validate() -> list[str]:
    w: list[str] = []
    if not telegram_token() or "YOUR_BOT_TOKEN" in telegram_token():
        w.append("⚠️  telegram.bot_token is not set")
    if telegram_group_id() == -1001234567890:
        w.append("⚠️  telegram.group_id is still the placeholder — set your actual group ID")
    if not allowed_user_ids():
        w.append("⚠️  telegram.allowed_user_ids is empty — anyone can use this bot!")
    for key in all_tool_keys():
        if not tool_startup_cmd(key):
            w.append(f"⚠️  tools.{key}.startup_cmd is empty")
    return w
