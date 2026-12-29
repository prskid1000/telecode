"""Proxy configuration — reads from main settings.json.

Upstream is always llama-server (spawned by the supervisor in `llamacpp/`).
The proxy presents both Anthropic (`/v1/messages`) and OpenAI
(`/v1/chat/completions`) surfaces to clients and translates to llama.cpp's
OpenAI-compatible endpoints internally.
"""
from __future__ import annotations

import config as app_config
from llamacpp import config as llama_cfg

# BM25 tuning (kept — proxy-internal ToolSearch engine)
BM25_K1 = 0.9
BM25_B = 0.4
MAX_SEARCH_RESULTS = 5


def core_tools() -> list[str]:
    """Global default core tool names. Profiles may override via profile.core_tools.
    Empty = no core tools (everything is deferred when tool_search is on)."""
    return app_config.get_nested("proxy.core_tools", []) or []


def proxy_host() -> str:
    return app_config.get_nested("proxy.host", "127.0.0.1")


def proxy_port() -> int:
    return int(app_config.get_nested("proxy.port", 1235))


def upstream_url() -> str:
    """llama-server base URL.

    Sourced from `llamacpp.host`/`llamacpp.port` (the supervisor owns the
    process). Falls back to `proxy.upstream_url` only if `llamacpp.enabled`
    is false — i.e. someone is running a stand-alone llama-server and
    pointed the proxy at it manually.
    """
    if llama_cfg.enabled():
        return llama_cfg.upstream_url()
    override = app_config.get_nested("proxy.upstream_url", "") or ""
    return override or llama_cfg.upstream_url()


def protocols() -> list[str]:
    """Which client-facing protocols to expose.

    Values: "anthropic" (/v1/messages), "openai" (/v1/chat/completions and
    the /v1/responses passthrough), "gemini" (/v1beta/models/*). Default all
    three. Disabling one just unregisters the corresponding routes; there is
    no per-request toggle.
    """
    default = ["anthropic", "openai", "gemini"]
    configured = app_config.get_nested("proxy.protocols", default)
    if not configured:
        return default
    # Normalize + filter
    known = set(default)
    return [p for p in configured if p in known] or default


def enabled() -> bool:
    return bool(app_config.get_nested("proxy.enabled", False))


def debug() -> bool:
    return bool(app_config.get_nested("proxy.debug", False))


def max_roundtrips() -> int:
    """Max intercept round-trips per request (ToolSearch, managed tools,
    auto-load, unloaded-guard each consume one)."""
    return int(app_config.get_nested("proxy.max_roundtrips", 15))


def max_concurrent_upstream() -> int:
    """Max concurrent upstream llama-server requests from the proxy.

    0 = auto (match the active model's `parallel` slot count when >= 2; unlimited otherwise).
    -1 = disabled (unlimited). Positive int = explicit cap.
    """
    try:
        return int(app_config.get_nested("proxy.max_concurrent_upstream", 0) or 0)
    except (TypeError, ValueError):
        return 0


def uniform_template_effort() -> bool:
    """Share one template effort line across all sessions/subagents on the same model."""
    val = app_config.get_nested("proxy.uniform_template_effort", True)
    return True if val is None else bool(val)


def heavy_delta_chars() -> int:
    """Delta-char threshold separating fast warm turns (priority 0) from heavy-PP warm turns (priority 1).
    0 = disable heavy/fast split."""
    try:
        val = app_config.get_nested("proxy.heavy_delta_chars", 12000)
        return max(0, int(12000 if val is None else val))
    except (TypeError, ValueError):
        return 12000


def max_request_mb() -> int:
    """Largest request body the proxy accepts, in MiB (read when the proxy starts).

    Default 32 = the Anthropic Messages API's own request limit, so anything
    Claude Code can send fits; a 200k-token text context is only ~1 MB, the
    size comes from images. llama-server itself has no body cap. Raise it for
    clients that send base64 video. aiohttp's default (1 MiB) 413'd long
    Claude Code sessions."""
    try:
        return max(1, int(app_config.get_nested("proxy.max_request_mb", 32)))
    except (TypeError, ValueError):
        return 32


def ping_interval() -> float:
    """Seconds between `event: ping` heartbeats."""
    return float(app_config.get_nested("proxy.ping_interval", 10))


def tool_search() -> bool:
    return bool(app_config.get_nested("proxy.tool_search", False))


def compaction_api() -> bool:
    """Anthropic Compaction API (`compact-2026-09-04` / `compact_20260112`, default OFF)."""
    return bool(app_config.get_nested("proxy.compaction_api", False))


# What the proxy may drop from what the client sent: one list, globally and per profile (a profile list,
# even an empty one, replaces the global list). Each id is all-or-nothing.
#
#   client_system_prompt  the client's leading system prompt (system_instruction stands in for it; with no
#                         instruction file the model gets no system prompt at all, and Claude Code's title call
#                         loses its whole instruction)
#   reminders             every <system-reminder> block and <total_tokens> budget line in the history (skills
#                         listings, the deferred-tool listing and the kept CLAUDE.md documents survive)
#   agent_types           the Agent tool's subagent roster (without it the model guesses subagent_type names)
#   skills                the skills catalogue (~8.5 KB; the model can no longer pick a skill by name)
#   mcp_instructions      `# MCP Server Instructions` (guidance the MCP servers supplied)
#   claude_md             the CLAUDE.md documents (managed policy, ~/.claude, project, nested)
#   rules                 the .claude/rules/**.md documents
#   memory                the auto-memory index (MEMORY.md)
DROP_IDS = ("client_system_prompt", "reminders", "agent_types", "skills", "mcp_instructions",
            "claude_md", "rules", "memory")
DROP_DEFAULT = ("agent_types",)


def _drop_list(v) -> list[str]:
    return [x for x in v if x in DROP_IDS] if isinstance(v, list) else list(DROP_DEFAULT)


def drop_client_context() -> list[str]:
    """The global drop list (default: the agent roster only)."""
    return _drop_list(app_config.get_nested("proxy.drop_client_context", None))


def drop_for(profile: dict | None) -> set[str]:
    """The drop list that applies to a request: the profile's own list when it has the key, else the global one."""
    if profile and "drop_client_context" in profile:
        return set(_drop_list(profile.get("drop_client_context")))
    return set(drop_client_context())


def claude_alias_to_loaded() -> bool:
    """Send every `claude-*` model name to the llama model already loaded.

    Claude Code picks models per request — subagents, workflow agents, the
    session-title call — and each name would otherwise resolve on its own
    (mapping, else `default_model`), swapping llama models mid-task. On: any
    `claude-*` name, mapped or not, goes to the running model; the mapping
    and `default_model` only decide when nothing is loaded yet.
    """
    return bool(app_config.get_nested("proxy.claude_alias_to_loaded", True))


def strip_tool_names() -> list[str]:
    """Client tool names dropped from every request ("prefix*" = every name starting with prefix). Empty = none.

    Per-profile `strip_tool_names` replaces this list (a profile that sets [] strips nothing)."""
    v = app_config.get_nested("proxy.strip_tool_names", []) or []
    return [str(x) for x in v if str(x).strip()] if isinstance(v, list) else []


def system_instruction() -> str:
    """Markdown file prepended to the system block. Empty = none.

    Per-profile `system_instruction` overrides this. Relevant mainly to
    requests matching no profile, which otherwise get no instruction at
    all — and get none *at all* if drop_client_context has client_system_prompt.
    """
    return str(app_config.get_nested("proxy.system_instruction", "") or "")


def inject_managed() -> list[str] | None:
    """Managed tools to inject. None = inject the whole registry.

    None and [] are different: absent means "every registered tool" (the
    historical default), while an explicit empty list injects nothing.
    """
    val = app_config.get_nested("proxy.inject_managed", None)
    return val if isinstance(val, list) else None


def location() -> str:
    """User's location for context injection. Empty = omit."""
    return str(app_config.get_nested("proxy.location", "") or "")


def cors_origins() -> list[str]:
    """CORS allowed origins. Empty list = CORS disabled."""
    return app_config.get_nested("proxy.cors_origins", [])


def client_profiles() -> list[dict]:
    """Header-based client profiles for per-client request handling.

    First profile whose `match` matches wins. See README for full shape.
    Each profile can override any proxy feature flag.
    """
    return app_config.get_nested("proxy.client_profiles", []) or []


def model_mapping() -> dict[str, str]:
    """Map client-facing model names to llama.cpp registry keys.

    e.g. {"claude-opus-4-6": "qwen3.5-35b"}

    - /v1/models response lists the keys (client-facing names) alongside
      registered models
    - /v1/messages rewrites request's `model` field from key → value before
      the supervisor picks which model to run
    """
    return app_config.get_nested("proxy.model_mapping", {}) or {}


def valkey_cache_enabled() -> bool:
    """Opt-in remote Valkey L3 KV cache & CacheAwareRouter (off by default)."""
    return bool(app_config.get_nested("proxy.valkey_cache.enabled", False))


def valkey_url() -> str:
    """RESP endpoint (`redis://host:port` or `valkey://host:port`)."""
    return str(app_config.get_nested("proxy.valkey_cache.url", "redis://127.0.0.1:6379") or "redis://127.0.0.1:6379")


def valkey_ttl_sec() -> int:
    """Optional TTL in seconds for Valkey L3 KV chunks (0 = no TTL)."""
    try:
        return max(0, int(app_config.get_nested("proxy.valkey_cache.ttl_sec", 3600) or 0))
    except (TypeError, ValueError):
        return 3600


def valkey_chunk_mb() -> int:
    """Maximum chunk size (<= 32 MiB) stored per Valkey key/field."""
    try:
        return max(1, min(32, int(app_config.get_nested("proxy.valkey_cache.chunk_mb", 16) or 16)))
    except (TypeError, ValueError):
        return 16


def valkey_router_max_skew() -> int:
    """Max queue skew before CacheAwareRouter routes away from the prefix-hot worker."""
    try:
        return max(1, int(app_config.get_nested("proxy.valkey_cache.max_skew", 3) or 3))
    except (TypeError, ValueError):
        return 3
