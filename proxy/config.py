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


def strip_reminders() -> bool:
    return bool(app_config.get_nested("proxy.strip_reminders", False))


def strip_client_system_prompt() -> bool:
    """Drop the client's own system prompt and rely on `system_instruction`.

    Removes the LEADING system message wholesale — for Claude Code that is the
    billing header, the SDK identity line and the built-in agent prompt, 6,754
    chars flattened into one block. `_inject_system_prompt` then prepends ours
    in its place.

    Only sensible with a `system_instruction` set: with neither, the model
    gets no system prompt at all. It also applies to EVERY request the profile
    matches, including Claude Code's session-title call, whose entire
    instruction ("You are naming a coding session… return JSON with a single
    title field") lives in that block — strip it and titles stop working.

    Per-profile `strip_client_system_prompt` overrides this.
    """
    return bool(app_config.get_nested("proxy.strip_client_system_prompt", False))


def strip_skills() -> bool:
    """Drop the `The following skills are available…` catalogue.

    Arrives in a mid-conversation `role:"system"` message, NOT a
    <system-reminder>, so `strip_reminders` never reaches it. Measured at
    8,518 chars. Strip it and the model can no longer pick a skill by name.
    Per-profile `strip_skills` overrides this.
    """
    return bool(app_config.get_nested("proxy.strip_skills", False))


def strip_agent_types() -> bool:
    """Drop the `Available agent types for the Agent tool:` roster.

    Same carrier as the skills catalogue. On by default (it used to be
    unconditional). Turn it off for a client that uses the Agent / Workflow
    tools: without the roster the model has to guess `subagent_type` names.
    Per-profile `strip_agent_types` overrides this.
    """
    return bool(app_config.get_nested("proxy.strip_agent_types", True))


def claude_alias_to_loaded() -> bool:
    """Send every `claude-*` model name to the llama model already loaded.

    Claude Code picks models per request — subagents, workflow agents, the
    session-title call — and each name would otherwise resolve on its own
    (mapping, else `default_model`), swapping llama models mid-task. On: any
    `claude-*` name, mapped or not, goes to the running model; the mapping
    and `default_model` only decide when nothing is loaded yet.
    """
    return bool(app_config.get_nested("proxy.claude_alias_to_loaded", True))


def strip_mcp_instructions() -> bool:
    """Drop the `# MCP Server Instructions` block.

    Same carrier as the skills catalogue. Off by default because, unlike the
    listings, this one is operating guidance the MCP servers themselves
    supplied — stripping it makes the model use those tools blind.
    Per-profile `strip_mcp_instructions` overrides this.
    """
    return bool(app_config.get_nested("proxy.strip_mcp_instructions", False))


def keep_claude_md() -> int:
    """How many CLAUDE.md documents to let through, in load order.

    `# claudeMd` is every CLAUDE.md on the path concatenated — managed policy,
    user (`~/.claude/CLAUDE.md`), project, then nested — so this is a count,
    not a switch. MEMORY.md is excluded from the count; see `keep_memory`.

      -1  leave the block alone (default)
       0  drop every CLAUDE.md document
       N  keep the first N documents

    Doubles as the exclusion from `strip_reminders`: the block rides inside
    the <system-reminder> on the first user turn, so stripping reminders would
    otherwise take it whatever this is set to. Any value >= 0 is honoured in
    both modes. Per-profile `keep_claude_md` overrides this.
    """
    try:
        return int(app_config.get_nested("proxy.keep_claude_md", -1))
    except (TypeError, ValueError):
        return -1


def keep_memory() -> int:
    """How many auto-memory documents to let through. Same three modes as
    `keep_claude_md`:

      -1  keep every memory document (default)
       0  drop them
       N  keep the first N

    Split from `keep_claude_md` because the two are the same shape but
    different things. MEMORY.md is model-written, sits LAST in load order, and
    is the smallest document in the block — so a single positional count drops
    it before anything else, which is exactly backwards: `keep_claude_md: 2`
    in a project with its own CLAUDE.md would keep a 13KB project file and
    silently discard a 2.7KB memory index. Counting them separately means
    neither dial decides the other's fate.

    A count rather than a switch because the memory directory is plural —
    a MEMORY.md index plus one topic file per memory. Only the index is loaded
    at session start (the topic files are read on demand), so today this dial
    sees a single document per request; the count keeps it the same shape as
    its sibling and needs no rework if that ever changes.

    Per-profile `keep_memory` overrides this.
    """
    try:
        return int(app_config.get_nested("proxy.keep_memory", -1))
    except (TypeError, ValueError):
        return -1


def keep_rules() -> int:
    """How many `.claude/rules/**.md` documents to let through. Same three
    modes as `keep_claude_md` (`-1` all / `0` none / `N` first N).

    Rules are counted apart from CLAUDE.md because they are many and small
    where CLAUDE.md files are few and large, so one shared limit cuts by
    accident of load order. A project with six rules files emits eight
    documents; `keep_claude_md: 2` would keep the two big CLAUDE.md files and
    silently drop every rule.

    Claude Code gives a rules file the SAME `(project instructions, checked
    into the codebase)` label as a project CLAUDE.md — verified against a live
    request — so they are told apart by path alone. Path-scoped rules (`paths:`
    frontmatter) never reach this block: they arrive mid-conversation when
    Claude reads a matching file.

    Per-profile `keep_rules` overrides this.
    """
    try:
        return int(app_config.get_nested("proxy.keep_rules", -1))
    except (TypeError, ValueError):
        return -1


# What to do with a `system` message that arrives AFTER the conversation has
# started. Chat templates like Qwen's refuse a system message that is not
# first, so something has to give.
MID_SYSTEM_MODES = ("demote", "strip", "merge_top", "keep")


def mid_system_messages() -> str:
    """Policy for mid-conversation system messages.

      demote     keep its position, re-role it to `user` (default). The only
                 mode that is both template-safe and cache-safe: the prompt
                 prefix stays append-only.
      strip      drop it entirely.
      merge_top  hoist it into the leading system block. Template-safe but
                 it PINS llama.cpp's prefix cache — clients that emit one
                 system message per turn append to the front block every
                 turn, shifting the whole conversation. Legacy behaviour;
                 only pick it for a model that genuinely needs the content
                 to carry system role.
      keep       leave it untouched, in place. Will 500 on templates that
                 enforce system-first.
    """
    mode = str(app_config.get_nested("proxy.mid_system_messages", "demote") or "demote")
    return mode if mode in MID_SYSTEM_MODES else "demote"


def auto_load_tools() -> bool:
    return bool(app_config.get_nested("proxy.auto_load_tools", False))


def sort_tools() -> bool:
    """When true, sort body.tools alphabetically by name before sending
    to llama.cpp. Stabilises the prompt prefix across turns when a client
    reorders its tool list, at the cost of overriding any deliberate
    primacy ordering. Off by default — enable per-profile for known-bad
    clients."""
    return bool(app_config.get_nested("proxy.sort_tools", False))


def inject_date_location() -> bool:
    """Append today's date + location to the tail of the system block.

    Default True, matching the literal fallback this replaced — requests
    that match no client_profile previously had no way to turn this off,
    because it was the only per-profile switch with no global twin.
    """
    return bool(app_config.get_nested("proxy.inject_date_location", True))


def strip_tool_names() -> list[str]:
    """Client tool names dropped from every request ("prefix*" = every name starting with prefix). Empty = none.

    Per-profile `strip_tool_names` replaces this list (a profile that sets [] strips nothing)."""
    v = app_config.get_nested("proxy.strip_tool_names", []) or []
    return [str(x) for x in v if str(x).strip()] if isinstance(v, list) else []


def system_instruction() -> str:
    """Markdown file prepended to the system block. Empty = none.

    Per-profile `system_instruction` overrides this. Relevant mainly to
    requests matching no profile, which otherwise get no instruction at
    all — and get none *at all* if strip_client_system_prompt is on.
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
