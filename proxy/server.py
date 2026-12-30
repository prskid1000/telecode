"""Multi-protocol proxy in front of llama-server.

Exposes Anthropic `/v1/messages`, OpenAI `/v1/chat/completions` and Gemini
`/v1beta/models/*` to clients, plus OpenAI `/v1/responses` as a passthrough
to llama-server's own Responses endpoint (for Codex, which speaks nothing
else). Internally everything is translated to OpenAI shape (llama.cpp
native) before hitting the upstream; the response stream is translated
back to whatever protocol the client used.

The intercept loop (ToolSearch / managed tools / auto-load / hallucination
guard) runs on the internal OpenAI shape. Per-protocol differences are
confined to the `ClientAdapter` subclasses at the top of this file.
"""
from __future__ import annotations

import asyncio
import codecs
import copy
import heapq
import json
import logging
import re
import time
import uuid
import weakref
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp import web

from proxy import config as proxy_config
import config
from proxy import managed_tools  # noqa: F401  side-effect: registers tools
from proxy import request_log
from proxy import conv_state
from proxy import compaction_api
from proxy import prefix_report
from proxy import translate as xlate
from proxy import tokenizer as toks
from proxy import api_triggers
from proxy import api_approvals
from proxy import api_sessions
from proxy import api_tasks
from proxy import api_agents
from proxy import api_jobs
from proxy import api_lab
from proxy import api_skills
from proxy import api_runs
from proxy import api_events
from proxy import api_telemetry
from proxy import api_continue
from proxy import api_design
from proxy import api_design_agents
from proxy import api_design_editor
from proxy import api_design_export
from proxy import api_design_systems
from proxy.tool_registry import (
    proxy_system_instruction,
    strip_all_reminders,
    limit_claude_md,
    strip_client_system_noise,
    strip_turn_context,
)
from proxy.tool_search import BM25Index
from llamacpp import config as llama_cfg
import process
from process import ModelLoadError, get_supervisor

log = logging.getLogger("telecode.proxy")

_HEARTBEAT_INTERVAL = 2.0

# Upstream (llama.cpp) request timeout. aiohttp's default is total=300, which
# silently kills any generation running longer than 5 minutes — the slot is
# cancelled mid-stream and the client gets a 500 with an empty message
# (asyncio.TimeoutError stringifies to ""). Cap the wall clock at 1 hour and
# rely on sock_read to catch a genuinely hung upstream: during streaming,
# tokens arrive continuously so the read timer never trips.
_UPSTREAM_TIMEOUT = aiohttp.ClientTimeout(total=3600, sock_connect=10, sock_read=600)


# ═══════════════════════════════════════════════════════════════════════
# SSE utilities
# ═══════════════════════════════════════════════════════════════════════

async def _ensure_prepared(resp: web.StreamResponse, request: web.Request) -> None:
    if resp.prepared:
        return
    resp.content_type = "text/event-stream"
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Connection"] = "keep-alive"
    _apply_cors_to_stream(resp, request)
    await resp.prepare(request)


async def _write_sse(resp: web.StreamResponse, data: bytes) -> None:
    """Write downstream SSE bytes, normalizing aiohttp's ClientConnectionResetError
    (which subclasses aiohttp.ClientError) to bare ConnectionResetError so client
    disconnects are never mislogged as upstream connection errors."""
    try:
        await resp.write(data)
    except ConnectionResetError as exc:
        if type(exc) is ConnectionResetError:
            raise
        raise ConnectionResetError(str(exc)) from exc


async def _start_heartbeat(
    resp: web.StreamResponse,
    request: web.Request,
    write_lock: asyncio.Lock,
    *,
    protocol: str,
) -> asyncio.Task:
    """Send wire-level keep-alives every 2s and protocol pings every N seconds.

    Anthropic protocol: `event: ping` frames (CC / pivot recognize these).
    OpenAI / Responses protocol: SSE comment lines only (no ping event).
    Gemini protocol: `data: {}` — the genai SDK's stream reader fails the
    whole turn on any line that does not start with `data:`, comments included.
    """
    await _ensure_prepared(resp, request)
    ping_every = max(_HEARTBEAT_INTERVAL, proxy_config.ping_interval())
    anthropic_ping = b"event: ping\ndata: {\"type\":\"ping\"}\n\n"
    keepalive = xlate.GEMINI_KEEPALIVE if protocol == "gemini" else b": keepalive\n\n"

    async def _beat() -> None:
        elapsed = 0.0
        last_ping = 0.0
        try:
            while True:
                await asyncio.sleep(_HEARTBEAT_INTERVAL)
                elapsed += _HEARTBEAT_INTERVAL
                async with write_lock:
                    try:
                        if elapsed - last_ping >= ping_every and protocol == "anthropic":
                            await resp.write(anthropic_ping)
                            last_ping = elapsed
                        else:
                            await resp.write(keepalive)
                    except (ConnectionResetError, ConnectionError):
                        return
        except asyncio.CancelledError:
            return

    return asyncio.create_task(_beat())


async def _stop_heartbeat(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


def _apply_cors_to_stream(resp: web.StreamResponse, request: web.Request) -> None:
    origins = proxy_config.cors_origins()
    if not origins:
        return
    origin = request.headers.get("Origin", "")
    allowed = "*" in origins or origin in origins
    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = origin or "*"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"


# ═══════════════════════════════════════════════════════════════════════
# Location detection (for date/location injection)
# ═══════════════════════════════════════════════════════════════════════

_location_cache: str | None = None


async def _get_location() -> str:
    global _location_cache
    configured = proxy_config.location()
    if configured:
        return configured
    if _location_cache is not None:
        return _location_cache
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get("http://ip-api.com/json/?fields=city,country") as resp:
                if resp.status == 200:
                    data = await resp.json()
                    city = data.get("city", "")
                    country = data.get("country", "")
                    _location_cache = f"{city}, {country}" if (city and country) else (country or "")
                else:
                    _location_cache = ""
    except Exception:
        _location_cache = ""
    return _location_cache or ""


# ═══════════════════════════════════════════════════════════════════════
# Profile matching
# ═══════════════════════════════════════════════════════════════════════

def _match_profile(headers) -> dict | None:
    for profile in proxy_config.client_profiles():
        match = profile.get("match", {})
        hdr = match.get("header", "")
        needle = match.get("contains", "")
        if not hdr or not needle:
            continue
        value = headers.get(hdr, "") or ""
        if needle.lower() in value.lower():
            return profile
    return None


# ═══════════════════════════════════════════════════════════════════════
# Client adapters — per-protocol status emission
# ═══════════════════════════════════════════════════════════════════════

class ClientAdapter:
    """Per-protocol helpers. Each adapter knows how to:
      - emit message_start/initial-frame ONCE at request start (so status
        blocks that follow aren't buffered by the client SSE parser)
      - emit a status line (tool-call visibility) between rounds
      - translate upstream OpenAI chunks to the client's protocol
    """

    protocol = "anthropic"

    def __init__(self, client_model: str) -> None:
        self.client_model = client_model
        self.initial_emitted = False

    def initial_frame(self) -> bytes:
        """Frame the client must see before any status/content. Override per protocol."""
        raise NotImplementedError

    def emit_status(self, text: str) -> bytes:
        raise NotImplementedError

    def reset_state(self, reasoning_cfg: dict[str, Any]) -> None:
        raise NotImplementedError

    def translate_openai_chunk(self, chunk: dict[str, Any]) -> bytes:
        raise NotImplementedError

    def end_stream(self) -> bytes:
        raise NotImplementedError

    def close_open_block(self) -> bytes:
        """Close whatever content block the round left open. Only protocols
        with explicit block framing need this; the rest return nothing."""
        return b""


class AnthropicAdapter(ClientAdapter):
    protocol = "anthropic"

    def __init__(
        self,
        client_model: str,
        *,
        leading_compaction: dict[str, Any] | None = None,
        leading_iterations: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(client_model)
        # Content-block indices are message-scoped, not round-scoped: a round
        # that ends in an intercept can still have streamed a thinking block,
        # so the counter has to survive into the next round's stream state or
        # the two would collide on the same index.
        self._next_index = 0
        self.state: xlate.AnthropicStreamState | None = None
        self.leading_compaction = leading_compaction
        self.leading_iterations = leading_iterations
        # Shared across rounds so start_message/end_stream fire exactly once.
        self._message_id = f"msg_{uuid.uuid4().hex[:24]}"

    def initial_frame(self) -> bytes:
        """Emit Anthropic `message_start` once. Clients buffer ALL subsequent
        events until they see this — critical for status-block visibility."""
        if self.initial_emitted:
            return b""
        self.initial_emitted = True
        ev = {
            "type": "message_start",
            "message": {
                "id": self._message_id,
                "type": "message",
                "role": "assistant",
                "model": self.client_model or "unknown",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        }
        return (
            f"event: message_start\n"
            f"data: {json.dumps(ev)}\n\n"
        ).encode()

    def emit_status(self, text: str) -> bytes:
        """Status = synthetic text content block, taking the next index in
        the same sequence as real content blocks."""
        frame = xlate.emit_anthropic_status_block(text, self._next_index)
        self._next_index += 1
        return frame

    def reset_state(self, reasoning_cfg: dict[str, Any], *, max_tokens: int = 0) -> None:
        """Create a fresh AnthropicStreamState for a new upstream round.
        Stream state's next_index is offset past already-emitted status
        blocks. message_start was already emitted by `initial_frame` at
        request start, so we mark the state as 'started' to suppress its
        own message_start emission in step()."""
        state = xlate.AnthropicStreamState(
            reasoning=xlate.ReasoningState(
                start_tag=reasoning_cfg.get("start", "<think>"),
                end_tag=reasoning_cfg.get("end", "</think>"),
                emit_thinking=reasoning_cfg.get("emit_thinking_blocks", True),
                enabled=reasoning_cfg.get("enabled", True),
            ),
            client_model=self.client_model,
            max_tokens=max_tokens,
            leading_iterations=self.leading_iterations,
        )
        state._next_index = self._next_index
        state._message_started = True  # initial_frame already sent it
        state._message_id = self._message_id
        self.state = state

    def emit_final_text(self, text: str, reasoning_cfg: dict[str, Any], *,
                        usage: dict[str, Any] | None = None,
                        think_chars: int = 0, truncated: bool = False) -> bytes:
        """Emit complete final text block + message_delta/stop after intercepting synthetic StructuredOutput."""
        if self.state is None:
            self.reset_state(reasoning_cfg)
        assert self.state is not None
        out = bytearray()
        if isinstance(usage, dict) and usage:
            prompt_total = int(usage.get("prompt_tokens", 0) or 0)
            completion_total = int(usage.get("completion_tokens", 0) or 0)
            pd = usage.get("prompt_tokens_details") or {}
            cd = usage.get("completion_tokens_details") or {}
            cached = int(pd.get("cached_tokens", 0) or 0)
            self.state._usage["input_tokens"] = prompt_total - cached
            self.state._usage["output_tokens"] = completion_total
            self.state._usage["cache_read_input_tokens"] = cached
            self.state._usage["thinking_tokens"] = xlate.estimate_thinking_tokens(
                completion_total, int(cd.get("reasoning_tokens", 0) or 0), think_chars, len(text or ""),
            )
        if text:
            out += self.state._emit_text_like("text", text)
            out += self.state._close_current()
        self.state._stop_reason = "max_tokens" if truncated else "end_turn"
        self.state._finished = True
        self._next_index = self.state._next_index
        out += self.state.finish()
        return bytes(out)

    def translate_openai_chunk(self, chunk: dict[str, Any]) -> bytes:
        assert self.state is not None
        out = self.state.step(chunk)
        # Pull the counter back so the next round (and any status block
        # emitted between the two) continues where this one stopped.
        self._next_index = self.state._next_index
        return out

    def close_open_block(self) -> bytes:
        """Close the block this round left open.

        Needed only when a round ends in an intercept: the finishing chunk is
        consumed by the intercept path and never reaches the stream state, so
        its `content_block_stop` would otherwise never be sent.
        """
        if self.state is None:
            return b""
        return self.state._close_current()

    def end_stream(self) -> bytes:
        # message_delta / message_stop if the usage chunk or finish_reason never came cleanly
        return self.state.finish(force=True) if self.state is not None else b""

    def emit_leading_compaction(self) -> bytes:
        if self.leading_compaction is None:
            return b""
        idx = self._next_index
        self._next_index += 1
        start = {
            "type": "content_block_start",
            "index": idx,
            "content_block": self.leading_compaction,
        }
        stop = {"type": "content_block_stop", "index": idx}
        self.leading_compaction = None
        return (
            f"event: content_block_start\ndata: {json.dumps(start)}\n\n"
            f"event: content_block_stop\ndata: {json.dumps(stop)}\n\n"
        ).encode("utf-8")


class OpenAIAdapter(ClientAdapter):
    protocol = "openai"

    def __init__(self, client_model: str) -> None:
        super().__init__(client_model)
        self.completion_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        self._reasoning: xlate.ReasoningState | None = None
        self._think_chars = 0
        self._visible_chars = 0
        self._max_tokens = 0
        self._saw_rc = False

    def initial_frame(self) -> bytes:
        """Emit a `role: "assistant"` opener chunk once. OpenAI clients
        expect the first chunk's delta to carry the role — putting it
        before status/content keeps strict parsers happy."""
        if self.initial_emitted:
            return b""
        self.initial_emitted = True
        chunk = {
            "id": self.completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.client_model or "unknown",
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": ""},
                "finish_reason": None,
            }],
        }
        return f"data: {json.dumps(chunk)}\n\n".encode()

    def emit_status(self, text: str) -> bytes:
        return xlate.emit_openai_status_chunk(text, self.client_model, self.completion_id)

    def reset_state(self, reasoning_cfg: dict[str, Any], *, max_tokens: int = 0) -> None:
        self._reasoning = xlate.ReasoningState(
            start_tag=reasoning_cfg.get("start", "<think>"),
            end_tag=reasoning_cfg.get("end", "</think>"),
            emit_thinking=True,
            enabled=reasoning_cfg.get("enabled", True),
        )
        self._think_chars = 0
        self._visible_chars = 0
        self._max_tokens = max_tokens
        self._saw_rc = False

    def translate_openai_chunk(self, chunk: dict[str, Any]) -> bytes:
        """Rewrite `model`/`id`, track reasoning vs visible chars for real usage & finish_reason."""
        if self.client_model:
            chunk = {**chunk, "model": self.client_model}
        chunk["id"] = self.completion_id  # unify the id across round-trips
        for ch in chunk.get("choices", []) or []:
            d = ch.get("delta")
            if isinstance(d, dict):
                if "role" in d:
                    d.pop("role", None)
                rc = d.get("reasoning_content")
                if isinstance(rc, str) and rc:
                    self._saw_rc = True
                    self._think_chars += len(rc)
                c = d.get("content")
                if isinstance(c, str) and c and self._reasoning is not None:
                    for kind, piece in self._reasoning.push(c):
                        if kind == "text":
                            self._visible_chars += len(piece)
                for tc in d.get("tool_calls") or []:
                    args = (tc.get("function") or {}).get("arguments")
                    if isinstance(args, str):
                        self._visible_chars += len(args)
        think_total = self._think_chars + (self._reasoning.thinking_chars if self._reasoning and not self._saw_rc else 0)
        in_think = bool(self._reasoning and self._reasoning.in_think)
        chunk = xlate.enrich_openai_usage_and_finish(
            chunk, think_total, self._visible_chars, max_tokens=self._max_tokens, in_think=in_think,
        )
        return f"data: {json.dumps(chunk)}\n\n".encode()

    def emit_final_text(self, text: str, reasoning_cfg: dict[str, Any], *,
                        usage: dict[str, Any] | None = None,
                        think_chars: int = 0, truncated: bool = False) -> bytes:
        out = bytearray()
        if text:
            ch = {
                "id": self.completion_id,
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": self.client_model or "unknown",
                "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
            }
            out += f"data: {json.dumps(ch)}\n\n".encode()
        fin = {
            "id": self.completion_id,
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": self.client_model or "unknown",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "length" if truncated else "stop"}],
        }
        if isinstance(usage, dict) and usage:
            fin["usage"] = usage
            fin = xlate.enrich_openai_usage_and_finish(fin, think_chars, len(text or ""))
        out += f"data: {json.dumps(fin)}\n\n".encode()
        return bytes(out)

    def end_stream(self) -> bytes:
        return b"data: [DONE]\n\n"


class GeminiAdapter(ClientAdapter):
    """Gemini `streamGenerateContent?alt=sse` framing.

    One GeminiStreamState for the whole request (not per round): a round that
    ends in an intercept never reaches finish_reason in the state, so nothing
    is held back across it, and the response id stays constant. There is no
    initial frame — Gemini streams have no opener, and an empty first chunk
    would only be noise. No `[DONE]` sentinel either: the genai SDK would try
    to JSON-decode it.
    """

    protocol = "gemini"

    def __init__(self, client_model: str) -> None:
        super().__init__(client_model)
        self.state: xlate.GeminiStreamState | None = None
        self._response_id = f"resp_{uuid.uuid4().hex[:24]}"

    def initial_frame(self) -> bytes:
        self.initial_emitted = True
        return b""

    def reset_state(self, reasoning_cfg: dict[str, Any], *, max_tokens: int = 0) -> None:
        self.state = xlate.GeminiStreamState(
            reasoning=xlate.ReasoningState(
                start_tag=reasoning_cfg.get("start", "<think>"),
                end_tag=reasoning_cfg.get("end", "</think>"),
                emit_thinking=reasoning_cfg.get("emit_thinking_blocks", False),
                enabled=reasoning_cfg.get("enabled", True),
            ),
            client_model=self.client_model,
            response_id=self._response_id,
            max_tokens=max_tokens,
        )

    def emit_final_text(self, text: str, reasoning_cfg: dict[str, Any], *,
                        usage: dict[str, Any] | None = None,
                        think_chars: int = 0, truncated: bool = False) -> bytes:
        if self.state is None:
            self.reset_state(reasoning_cfg)
        assert self.state is not None
        if isinstance(usage, dict) and usage:
            self.state._usage = usage
        self.state._think_chars = max(self.state._think_chars, think_chars)
        self.state._visible_chars += len(text or "")
        self.state._finish = "length" if truncated else "stop"
        if text:
            self.state._held.append({"text": text})
        return self.state.finish()

    def emit_status(self, text: str) -> bytes:
        if self.state is None:
            self.reset_state({})
        assert self.state is not None
        return self.state.status(text)

    def translate_openai_chunk(self, chunk: dict[str, Any]) -> bytes:
        assert self.state is not None
        return self.state.step(chunk)

    def end_stream(self) -> bytes:
        return self.state.finish() if self.state is not None else b""


# ═══════════════════════════════════════════════════════════════════════
# Request preparation (shared by Anthropic + OpenAI paths)
# ═══════════════════════════════════════════════════════════════════════

async def _inject_system_prompt(
    body: dict[str, Any],
    profile: dict | None,
    state: dict[str, Any] | None = None,
    system_mode: str | None = None,
) -> dict[str, Any]:
    """Add the profile system_instruction and/or date+location to body.

    body is in INTERNAL (OpenAI) shape — we extend the first system message,
    or create one if there is none.

    `system_instruction` goes at the HEAD (it is the system prompt).
    Date/location goes at the TAIL, as plain text, for two reasons:

      * Plain text, not a <system-reminder> block. Dropping reminders removes
        every reminder block it does not explicitly preserve, so a wrapped
        injection would be deleted again a couple of steps later.
      * At the tail, because the date rolls over once a day. Anything after
        the injection point has to be re-prefilled when it changes; putting it
        last means that is only the conversation, not the whole system prompt
        and tool listing ahead of it.

    Always on, and frozen per conversation (`state`, see proxy/conv_state.py):
    the date a conversation started with stays its date, so even the tail
    never moves; a later day is told once, as a note on the newest message
    (_date_note).
    """
    head_parts: list[str] = []
    tail_parts: list[str] = []

    system_md = (profile.get("system_instruction") if profile and "system_instruction" in profile
                 else proxy_config.system_instruction())
    if system_md:
        instruction = proxy_system_instruction(system_md, profile)
        if instruction:
            head_parts.append(instruction)

    date_str = _today()
    location = await _get_location()
    if state is not None:
        if "date" not in state:
            state["date"], state["loc"] = date_str, location
            conv_state.STORE.dirty()
        date_str, location = state["date"], state.get("loc", location)
    segs = [f"Current date: {date_str}."]
    if location:
        segs.append(f"User location: {location}.")
    tail_parts.append(" ".join(segs))

    if not head_parts and not tail_parts:
        return body

    head = "\n\n".join(head_parts)
    tail = "\n\n".join(tail_parts)

    messages = xlate._normalize_system_messages(body.get("messages", []), system_mode)
    if messages and messages[0].get("role") == "system":
        existing = messages[0].get("content", "")
        if isinstance(existing, list):
            # Re-emit as string (llama.cpp handles both but string is cheaper)
            existing = "\n".join(p.get("text", "") for p in existing
                                 if isinstance(p, dict) and p.get("type") == "text")
        elif not isinstance(existing, str):
            existing = ""
        merged = "\n\n".join(part for part in (head, existing, tail) if part)
        messages[0] = {**messages[0], "content": merged}
    else:
        merged = "\n\n".join(part for part in (head, tail) if part)
        messages = [{"role": "system", "content": merged}] + list(messages)

    body["messages"] = messages
    return body


def _today() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d (%A)")


def _date_note(state: dict[str, Any] | None, pending_notes: list[str]) -> None:
    """The day changed since the conversation started: say so once, on the newest message (nothing after it is
    cached), instead of changing the date line ahead of the whole history."""
    if state is None or "date" not in state:
        return
    today = _today()
    if today != state.get("date_seen", state["date"]):
        pending_notes.append(f"(Current date is now {today}.)")
        state["date_seen"] = today
        conv_state.STORE.dirty()


# Invariant core tools shared across main agents, subagents, and MCP variants render first so optional tools
# (Agent, StructuredOutput, mcp__*) append afterward instead of shifting token 63 on subagent forks.
_CORE_READ_TOOLS: frozenset[str] = frozenset({
    "Bash", "Glob", "Grep", "Monitor", "Read", "TaskStop", "ToolSearch",
})
_CORE_WEB_READ_TOOLS: frozenset[str] = frozenset({
    "WebFetch", "WebSearch",
})
_CORE_EDIT_WEB_TOOLS: frozenset[str] = frozenset({
    "Edit", "NotebookEdit", "Write", "web_search",
})
_OPTIONAL_AGENT_TOOLS: frozenset[str] = frozenset({
    "Agent", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode",
    "ListAgents", "SendMessage", "StructuredOutput", "TeamCreate", "TeamDelete",
})


def _tool_sort_key(tool: dict[str, Any]) -> tuple[int, str]:
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
    name = str((fn.get("name", "") if fn else tool.get("name", "")) or "")
    if name in _CORE_READ_TOOLS:
        return (0, name)
    if name in _CORE_WEB_READ_TOOLS:
        return (1, name)
    if name in _CORE_EDIT_WEB_TOOLS:
        return (2, name)
    if name in _OPTIONAL_AGENT_TOOLS:
        return (4, name)
    if name.startswith("mcp__"):
        return (5, name)
    return (3, name)


def _apply_tool_transforms(
    body: dict[str, Any],
    profile: dict | None,
    use_tool_search: bool,
    managed_inject_names: list[str],
    sticky: set[str] | None = None,
    defer_supported: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Split tools into core + deferred for the internal body.

    The result is always sorted by name (no setting): tools render at the very
    start of the prompt, so a client that reorders its list would otherwise
    move the whole prefix. A tool_choice that names tools keeps every tool
    declared (only the grammar narrows), and the named tools are core.

    The internal body uses OpenAI-shape `tools: [{type:"function", function:{...}}]`.
    We work with those directly.

    Returns (body, deferred_anthropic_shape_for_ToolSearch_BM25).
    """
    def _fn_name(tool: dict[str, Any]) -> str:
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        return fn.get("name", "") if fn else tool.get("name", "")

    # Strip cache_control (defensive — translate.py already does this, but
    # clients sometimes mirror it on tool definitions too).
    tools_raw = body.get("tools", []) or []
    tools: list[dict[str, Any]] = []
    for t in tools_raw:
        if isinstance(t, dict):
            tools.append({k: v for k, v in t.items() if k != "cache_control"})

    # Keep real tools when a structured schema is sent:
    # - Apply grammar (`response_format`/`grammar`) ONLY when no other tools are present.
    # - When real tools (Bash, Read, Edit, etc.) ARE present alongside a schema, drop
    #   `response_format`/`grammar` for llama.cpp compatibility and route final output
    #   through the `StructuredOutput` tool path (forced only at the end).
    rf = body.get("response_format")
    has_schema_req = "grammar" in body or (
        isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema")
    )
    if has_schema_req and not any(_fn_name(t) != "StructuredOutput" for t in tools):
        body.pop("tools", None)
        body.pop("tool_choice", None)
        return body, []
    if has_schema_req and body.get("tool_choice") != "none":  # "none": no call can carry the schema, the grammar stays
        body.pop("response_format", None)
        body.pop("grammar", None)
        if not any(_fn_name(t) == "StructuredOutput" for t in tools):
            schema_obj: dict[str, Any] = {"type": "object", "additionalProperties": True}
            if isinstance(rf, dict):
                js = rf.get("json_schema")
                if isinstance(js, dict) and isinstance(js.get("schema"), dict):
                    schema_obj = js["schema"]
            tools.append({
                "type": "function",
                "function": {
                    "name": "StructuredOutput",
                    "description": "Return the final structured JSON response matching the required schema.",
                    "parameters": schema_obj,
                },
            })
            body["_telecode_synthetic_so"] = True

    # Resolve managed tools to inject
    from proxy.managed_tools import _REGISTRY as _MGR
    inject_schemas: list[dict[str, Any]] = []
    managed_strip: set[str] = set()
    for name in managed_inject_names:
        mt = _MGR.get(name)
        if not mt:
            continue
        managed_strip.add(mt.name)
        managed_strip.update(mt.strip_from_cc)
        inject_schemas.append(mt.schema)

    # Strip managed-tool-equivalents the client sent
    tools = [t for t in tools if _fn_name(t) not in managed_strip]

    # strip_tool_names: client tools the model should never see (profile list replaces the global one; "prefix*" matches by prefix)
    strip_names = (profile.get("strip_tool_names") if profile and "strip_tool_names" in profile
                   else proxy_config.strip_tool_names()) or []
    if strip_names:
        exact = {s for s in strip_names if not s.endswith("*")}
        prefixes = tuple(s[:-1] for s in strip_names if s.endswith("*") and len(s) > 1)
        dropped = {n for n in (_fn_name(t) for t in tools) if n in exact or (prefixes and n.startswith(prefixes))}
        if dropped:
            tools = [t for t in tools if _fn_name(t) not in dropped]
            log.debug("strip_tool_names: dropped %s", ", ".join(sorted(dropped)))

    # Convert Anthropic-shape managed schemas to OpenAI-shape tools for injection
    def _anth_to_openai_tool(s: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": s.get("name", ""),
                "description": s.get("description", ""),
                "parameters": s.get("input_schema", {"type": "object"}),
            },
        }

    managed_oa = [_anth_to_openai_tool(s) for s in inject_schemas]

    deferred: list[dict[str, Any]] = []
    if use_tool_search:
        # an empty profile list inherits the global one, as the tray says — its
        # list editor stores [] when emptied and has no "unset" state
        core_names = set((profile or {}).get("core_tools") or proxy_config.core_tools() or [])
        core_names.add("StructuredOutput")
        # Tools this conversation has already loaded stay core for its lifetime.
        # Without this the array reverts on the next request and the whole
        # prefix re-prefills a second time — see the sticky-tools note below.
        #
        # Inert when the server supports defer_loading: everything is declared
        # already, so promoting a tool would only make it *rendered* — moving
        # the prefix, which is the very thing this whole path exists to avoid.
        # (Entries can survive from a pre-patch session, hence the guard rather
        # than trusting the intercept loop not to have written any.)
        if not defer_supported:
            core_names |= (sticky or set())
        # a tool the request forces must be rendered for the model to know its parameters
        core_names |= set(xlate.tool_choice_names(body.get("tool_choice")))

        core_tools_out: list[dict[str, Any]] = []
        for t in tools:
            name = _fn_name(t)
            if name == "ToolSearch":
                # Never defer the meta-tool itself — we always re-inject it below
                # if there's anything deferred. Drop incoming copies so it can't
                # leak into the deferred listing.
                continue
            if name in core_names:
                core_tools_out.append(t)
            else:
                # Convert to Anthropic shape for BM25 / ToolSearch results
                fn = t.get("function") or {}
                deferred.append({
                    "name": fn.get("name", name),
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", {"type": "object"}),
                })

        # Managed tools go through the same core/deferred split as client tools.
        # If a managed tool's name is in core_names it stays core; otherwise it
        # lands in deferred so ToolSearch can load it on demand.
        for oa, anth in zip(managed_oa, inject_schemas):
            if _fn_name(oa) in core_names:
                core_tools_out.append(oa)
            else:
                deferred.append(anth)  # already Anthropic shape, ready for BM25

        # Inject ToolSearch meta-tool whenever we have deferred tools
        if deferred:
            from proxy.tool_registry import TOOL_SEARCH_TOOL
            core_tools_out.insert(0, _anth_to_openai_tool(TOOL_SEARCH_TOOL))

        if defer_supported and deferred:
            # llama.cpp carries our defer_loading patch: declare EVERY tool so
            # the sampling grammar accepts it, and let the server leave the
            # deferred schemas out of the rendered prompt. The declared set is
            # then constant for the whole conversation, so revealing a schema
            # later costs nothing — no position-0 change, no re-prefill.
            deferred_names_local = {d["name"] for d in deferred}
            all_tools = list(core_tools_out)
            for t in tools:
                if _fn_name(t) in deferred_names_local:
                    t.setdefault("function", {})["defer_loading"] = True
                    all_tools.append(t)
            for oa, anth in zip(managed_oa, inject_schemas):
                if _fn_name(oa) in deferred_names_local:
                    oa.setdefault("function", {})["defer_loading"] = True
                    all_tools.append(oa)
            tools = all_tools
        else:
            tools = core_tools_out
    else:
        tools = managed_oa + tools

    tools.sort(key=_tool_sort_key)

    if tools:
        body["tools"] = tools
    elif "tools" in body:
        del body["tools"]
    # a forced name that did not survive (stripped / managed equivalent) would make llama-server reject the request
    forced = xlate.tool_choice_names(body.get("tool_choice"))
    if forced and not set(forced) <= {_fn_name(t) for t in tools}:
        body["tool_choice"] = "required" if tools else "auto"
    if (len(tools) == 1 and _fn_name(tools[0]) == "StructuredOutput"
            and body.get("tool_choice") in (None, "auto", "required")):
        body["tool_choice"] = {"type": "function", "function": {"name": "StructuredOutput"}}

    return body, deferred


# ── Sticky loaded tools ──────────────────────────────────────────────────────
# Kept in the per-conversation store (proxy/conv_state.py), so they survive a
# restart and apply to every client, not only one that sends a session id.
# Tools render at position 0 of the prompt, so ANY change to the array shifts
# the whole prefix and llama.cpp re-prefills the entire conversation (measured:
# 68K tokens / 51s). A ToolSearch load used to pay that twice — once on the
# retry round, when the schema is appended to body["tools"], and again on the
# NEXT request, because _apply_tool_transforms recomputes the core/deferred
# split from the static `core_tools` list and the loaded tool falls back to
# deferred, reverting the array.
#
# Remembering per conversation what has been loaded removes the second break.
# The first is unavoidable without declaring every deferred schema up front,
# which measures at ~10,400 tokens of permanent context — a worse trade.
def _sticky_get(key: str | None) -> set[str]:
    return set(conv_state.STORE.peek(key).get("sticky") or [])


def _sticky_add(key: str | None, names: set[str]) -> None:
    st = conv_state.STORE.get(key)
    if st is None or not names:
        return
    st["sticky"] = sorted(set(st.get("sticky") or []) | set(names))
    conv_state.STORE.dirty()


def _deferred_names_for(state: dict[str, Any] | None, deferred: list[dict[str, Any]],
                        pending_notes: list[str]) -> list[str]:
    """The unloaded-tool names to list, sorted, frozen per conversation.

    The list sits in the FIRST user message, so a change (a DocGraph host coming up or going down, an MCP
    server connecting late, a runtime toggle) would re-prefill nearly everything. The first list stays; a
    change is told once as a note on the newest message (queued in `pending_notes`, anchored by the caller
    once the messages are final)."""
    names = sorted({t["name"] for t in deferred})
    if state is None:
        return names
    if "deferred" not in state:
        state["deferred"] = names
        state["deferred_view"] = names
        conv_state.STORE.dirty()
        return names
    view = set(state.get("deferred_view") or state["deferred"])
    cur = set(names)
    if cur != view:
        added, gone = sorted(cur - view), sorted(view - cur)
        parts = []
        if added:
            parts.append("now also unloaded and available through ToolSearch: " + ", ".join(added))
        if gone:
            parts.append("no longer available: " + ", ".join(gone))
        pending_notes.append("(Tool list update: " + "; ".join(parts) + ".)")
        state["deferred_view"] = names
        conv_state.STORE.dirty()
    return list(state["deferred"])


def _inject_deferred_reminder(
    body: dict[str, Any],
    deferred: list[dict[str, Any]],
    names_list: list[str] | None = None,
) -> dict[str, Any]:
    """Tell the model which tool NAMES are unloaded (schemas retrievable via ToolSearch). Sorted always."""
    if not deferred:
        return body
    names = ", ".join(names_list if names_list is not None else sorted({t["name"] for t in deferred}))
    reminder = (
        "<system-reminder>\n"
        f"Unloaded tools (call ToolSearch to load schema before use): {names}\n"
        "</system-reminder>"
    )
    messages = body.get("messages", [])
    # Append to the first user message so the model sees it in context
    for i, msg in enumerate(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            messages[i] = {**msg, "content": f"{reminder}\n\n{content}" if content else reminder}
        elif isinstance(content, list):
            messages[i] = {**msg, "content": [{"type": "text", "text": reminder}] + list(content)}
        break
    return body


def _drop_empty_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove turns that the strippers above emptied out.

    A message whose text is now blank contributes nothing but chat-template
    scaffolding (`<|im_start|>user
<|im_end|>`) — tokens spent on an empty
    turn, and a shape some templates handle badly.

    Two exemptions. Tool-protocol turns are never dropped: losing an assistant
    `tool_calls` turn or its `role:"tool"` reply breaks the pairing the
    template requires. And a turn carrying non-text content (an image) is kept
    with its remaining blocks, since only the text went away.

    Dropping an emptied LEADING system message is safe and deliberate: this
    runs before `_inject_system_prompt`, which prepends a fresh system message
    when there is none to extend.
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        if (msg.get("tool_calls") or msg.get("tool_call_id")
                or msg.get("role") == "tool"):
            out.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if content.strip():
                out.append(msg)
            continue
        if isinstance(content, list):
            kept = [b for b in content
                    if not (isinstance(b, dict) and b.get("type") == "text"
                            and not (b.get("text") or "").strip())]
            if kept:
                out.append({**msg, "content": kept})
            continue
        out.append(msg)
    # Never hand upstream an empty conversation — if everything emptied, the
    # request is malformed and the original is the more useful error.
    return out or messages


# Content blocks that can carry a remote URL, by inbound protocol. `image` is
# Anthropic's own block; `video` and `audio` are telecode extensions (the
# Messages API has neither). The OpenAI side is llama.cpp's `input_*` plus the
# `*_url` variants clients mirror from `image_url`.
#
# All three kinds are inlined here rather than handed to llama.cpp. Images used
# to be the exception — llama.cpp fetched those itself — but that is the same
# SSRF primitive as the other two: llama.cpp runs on this machine, so a URL the
# caller cannot reach is one it can, and its fetch caps at 10 MB / 10 s besides.
# Consequence worth knowing: an image URL on localhost or the LAN is now
# REFUSED where it previously worked. Drop the "image" entries to restore that.
_URL_MEDIA_ANTHROPIC = {
    "image": "image/png",
    "video": "video/mp4",
    "audio": "audio/mpeg",
}
_URL_MEDIA_OPENAI = {
    "image_url": ("image_url", "image/png"),
    "video_url": ("video_url", "video/mp4"),
    "audio_url": ("audio_url", "audio/mpeg"),
    "input_video": ("input_video", "video/mp4"),
    "input_audio": ("input_audio", "audio/mpeg"),
}


async def _inline_media_urls(body: dict[str, Any], inbound_protocol: str) -> None:
    """Replace video/audio-by-URL with inline base64, in place.

    Anthropic shape:  {"type": "audio",       "source": {"type": "url", "url": ...}}
    OpenAI shape:     {"type": "input_audio", "input_audio": {"url": ...}}
                      {"type": "audio_url",   "audio_url": {"url": ...}}

    A data: URI is left alone — translate.py decodes those — as is raw base64,
    which is what OpenAI's own `input_audio.data` carries. Only a real remote
    URL is fetched, and we fetch it rather than letting llama.cpp do it: its
    own fetch caps at 10 MB / 10 s, and it runs on this machine, so a URL the
    caller cannot reach is one llama.cpp can. media_fetch's guards apply here.

    The declared `media_type` is cosmetic — llama.cpp sniffs the container —
    so a fetched clip is labelled by kind rather than by probing the bytes.
    """
    from proxy.media_fetch import MediaFetchError, fetch_media_b64

    if inbound_protocol == "gemini":
        # Gemini shape: {"fileData": {"mimeType": ..., "fileUri": "https://..."}}
        # → {"inlineData": {"mimeType": ..., "data": <base64>}}. gs:// and
        # Files-API URIs are left for the translator to report as unresolvable.
        for content in body.get("contents") or []:
            parts = content.get("parts") if isinstance(content, dict) else None
            for part in parts or []:
                fd = part.get("fileData") if isinstance(part, dict) else None
                uri = fd.get("fileUri", "") if isinstance(fd, dict) else ""
                if not uri.startswith(("http://", "https://")):
                    continue
                try:
                    data = await fetch_media_b64(uri)
                except MediaFetchError as exc:
                    raise web.HTTPBadRequest(reason=f"fileData URL rejected: {exc}") from exc
                part.pop("fileData", None)
                part["inlineData"] = {"mimeType": fd.get("mimeType") or "application/octet-stream",
                                      "data": data}
        return

    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type"))
            url, key, mime = None, "", ""
            if inbound_protocol == "anthropic" and btype in _URL_MEDIA_ANTHROPIC:
                mime = _URL_MEDIA_ANTHROPIC[btype]
                src = block.get("source") or {}
                if src.get("type") == "url":
                    url = src.get("url", "")
            elif btype in _URL_MEDIA_OPENAI:
                key, mime = _URL_MEDIA_OPENAI[btype]
                inner = block.get(key) or {}
                if isinstance(inner, dict):
                    url = inner.get("url") or inner.get("data") or ""

            # Only an http(s) URL needs resolving. A data: URI is already
            # inline, and anything else is raw base64.
            if not url or not url.startswith(("http://", "https://")):
                continue
            try:
                data = await fetch_media_b64(url)
            except MediaFetchError as exc:
                # A refused or unreachable URL is the client's problem, and a
                # silent drop would look like the model ignoring the clip.
                raise web.HTTPBadRequest(
                    reason=f"{btype} URL rejected: {exc}") from exc

            if key:
                block[key] = {"url": f"data:{mime};base64,{data}"}
            else:
                block["source"] = {"type": "base64", "media_type": mime,
                                   "data": data}


def _freeze_effort(
    internal: dict[str, Any],
    inference: dict[str, Any],
    state: dict[str, Any] | None,
    *,
    model_key: str = "",
) -> None:
    """Keep one template effort value so the opening system line never moves.

    When `model_key` is given, all conversations on that model share the same template
    effort (eliminating token-9 prefix breaks between `low`/`high` subagents while per-turn
    `thinking_budget_tokens` still controls reasoning length independently): the configured
    `reasoning_effort.default`, else the template's own default. It is never taken from a request, or the
    first caller after a start (e.g. one with thinking off) would set it for everybody.
    """
    cfg = inference.get("reasoning_effort")
    key = str(cfg.get("template_key") or "").strip() if isinstance(cfg, dict) else ""
    if not key:
        return
    ctk = dict(internal.get("chat_template_kwargs") or {})
    cur = ctk.get(key)

    if cur in ("off", "none", False) and "thinking_budget_tokens" not in internal:
        return  # thinking off with no budget to enforce it: only the template can, so this request keeps it

    frozen: Any = None
    has_frozen = False
    if model_key:
        frozen = cfg.get("default")
        has_frozen = True

    if state is not None:
        if has_frozen:
            if state.get("effort", cur) != frozen or "effort" not in state:
                state["effort"] = frozen
                conv_state.STORE.dirty()
        elif "effort" not in state:
            if cur in ("off", "none", False):
                return
            state["effort"] = cur
            conv_state.STORE.dirty()
            return
        else:
            frozen = state["effort"]
            has_frozen = True
    elif not has_frozen:
        return

    if cur == frozen:
        return
    log.info("effort: keeping template %s=%r (request asked %r; thinking_budget_tokens still applies)",
             key, frozen, cur)
    if frozen is None:
        ctk.pop(key, None)
    else:
        ctk[key] = frozen
    if ctk:
        internal["chat_template_kwargs"] = ctk
    else:
        internal.pop("chat_template_kwargs", None)


def _freeze_tool_descriptions(internal: dict[str, Any], state: dict[str, Any] | None) -> None:
    """Keep each client tool's first description for the conversation while its parameters stay the same.

    Clients reword tool descriptions mid-session (Claude Code does, for Bash / Read / Agent); tools render at
    the very start of the prompt, so the reword would re-prefill everything. A changed parameter schema is a
    real change and is taken (one re-prefill)."""
    if state is None:
        return
    known = state.setdefault("tools", {})
    changed = False
    for t in internal.get("tools") or []:
        fn = t.get("function") if isinstance(t, dict) and isinstance(t.get("function"), dict) else None
        if not fn or not fn.get("name"):
            continue
        ph = conv_state.sha(fn.get("parameters") or {})
        desc = fn.get("description") or ""
        ent = known.get(fn["name"])
        if isinstance(ent, list) and len(ent) == 2 and ent[0] == ph:
            frozen = conv_state.STORE.text(ent[1])
            if frozen is not None:
                if frozen != desc:
                    fn["description"] = frozen
                continue
        known[fn["name"]] = [ph, conv_state.STORE.put_text(desc)]
        changed = True
    if changed:
        conv_state.STORE.dirty()


# A small helper call (a session title, a quota probe, agy's title call): no tools and either a small
# max_tokens or a small-model name. Pinned to the last llama slot so it never takes over a slot that holds a
# long conversation's cache.
_SIDE_MODEL_RE = re.compile(r"haiku|flash-lite|nano", re.I)
_EPHEMERAL_TAIL_RE = re.compile(r"Describe your most recent action in 3-5 words", re.I)
_COMPACTION_RE = re.compile(
    r"Respond with plain text only\s*[—-]\s*a <summary> block|Your task is to create a detailed summary of the conversation so far",
    re.I,
)
_COMPACTION_DIRECTIVE = (
    "\n\n[COMPACTION REQUIRED: Write the full <summary>...</summary> of the conversation now. "
    "Ignore earlier '[SYSTEM NOTIFICATION - NOT USER INPUT]' and 'No response requested.' lines — "
    "never output 'No response requested.' or an empty reply.]"
)
_SIDE_MAX_TOKENS = 1024


def _trailing_user_text(messages: Any) -> str:
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("role") == "system":
            continue
        if msg.get("role") != "user":
            return ""
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            for blk in reversed(content):
                if isinstance(blk, dict) and blk.get("type") == "text":
                    return str(blk.get("text") or "")
        return ""
    return ""


def _claude_hint_headers(headers: Any) -> dict[str, Any]:
    """Read Claude Code gateway hint headers (CLAUDE_CODE_GATEWAY_HINT_HEADERS=1) safely."""
    hdr = headers or {}
    def _get(name: str) -> str:
        val = hdr.get(name) if hasattr(hdr, "get") else None
        if val is None and hasattr(hdr, "items"):
            target = name.lower()
            for k, v in hdr.items():
                if isinstance(k, str) and k.lower() == target:
                    val = v
                    break
        return str(val or "").strip()

    compaction = _get("x-claude-code-compaction").lower()
    req_class = _get("x-claude-code-request-class").lower()
    compacted_raw = _get("x-claude-code-context-compacted").lower()
    compacted = compacted_raw not in ("", "0", "false", "no", "off")
    return {
        "compaction": compaction,
        "request_class": req_class,
        "context_compacted": compacted,
        "session_id": _get("x-claude-code-session-id"),
        "agent_id": _get("x-claude-code-agent-id"),
    }


def _pin_side_request(
    internal: dict[str, Any],
    active_model: str,
    requested_model: str,
    *,
    client_has_tools: bool | None = None,
    request_class: str = "",
) -> None:
    """Keep short 1-shot side requests (titles, summaries, suggestions) from polluting
    LMCache or evicting warm conversation slots.

    Multi-turn tool-using agents (even Haiku subagents) retain `cache_prompt = True`.
    Piggybacked ephemeral status calls (e.g. "Describe your most recent action ...")
    keep `cache_prompt = True` so they reuse the parent conversation's prefix, but set
    `cache_save = False` so they never overwrite LMCache or evict clean checkpoints.
    """
    has_tools = bool(internal.get("tools")) if client_has_tools is None else client_has_tools
    msgs = internal.get("messages") or []
    non_sys = sum(
        1 for m in msgs
        if isinstance(m, dict) and m.get("role") != "system"
    )
    try:
        mt = int(internal.get("max_tokens") or 0)
    except (TypeError, ValueError):
        mt = 0

    if non_sys >= 2 and _EPHEMERAL_TAIL_RE.search(_trailing_user_text(msgs)):
        internal["cache_save"] = False
        return

    is_small_limit = 0 < mt <= _SIDE_MAX_TOKENS
    is_side_model = bool(_SIDE_MODEL_RE.search(requested_model or ""))
    is_large_prompt = _body_chars_hint(internal) >= _COLD_PP_MIN_BYTES
    is_aux_header = request_class == "auxiliary"
    if is_aux_header:
        internal["cache_save"] = False
    is_one_shot_no_tools = (
        not has_tools
        and not is_large_prompt
        and (non_sys <= 1 or is_small_limit or is_side_model or is_aux_header)
    )
    is_one_shot_small = non_sys <= 1 and is_small_limit and not is_large_prompt
    if is_one_shot_no_tools or is_one_shot_small:
        internal["cache_prompt"] = False
        if "id_slot" in internal:
            return
        n = llama_cfg.as_int(llama_cfg.model_cfg(active_model).get("parallel"), 1)
        if n >= 3:
            internal["id_slot"] = n - 1
        return


def _msg_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _prepare_compaction(internal: dict[str, Any], *, headers: Any = None) -> bool:
    """Detect Claude Code automatic/manual compaction requests and prevent empty / 'No response requested.' replies.

    Uses gateway hint headers (`x-claude-code-compaction`, `x-claude-code-request-class: compaction`) first,
    with `_COMPACTION_RE` text match kept as fallback. Drops any trailing demoted `# Environment` block sitting
    after the compaction instructions, appends a brief anchor telling Qwen4 to ignore preceding background-task
    notifications, and sets `cache_save = False` so a dead-end compaction branch does not evict live conversations
    from LMCache while still reusing `cache_prompt = True`.
    """
    msgs = internal.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return False
    hdr = _claude_hint_headers(headers)
    hdr_compaction = bool(hdr["compaction"]) or hdr["request_class"] == "compaction"
    tail_idx = None
    for idx in range(len(msgs) - 1, max(-1, len(msgs) - 3), -1):
        m = msgs[idx]
        if isinstance(m, dict) and m.get("role") == "user" and _COMPACTION_RE.search(_msg_text(m)):
            tail_idx = idx
            break
    if tail_idx is None and not hdr_compaction:
        return False
    if tail_idx is None:
        tail_idx = next(
            (i for i in range(len(msgs) - 1, -1, -1)
             if isinstance(msgs[i], dict) and msgs[i].get("role") == "user"),
            None,
        )
    if tail_idx is not None and tail_idx < len(msgs) - 1 and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "user":
        if _msg_text(msgs[-1]).lstrip().startswith("# Environment\n"):
            msgs.pop()
    if tail_idx is not None and tail_idx < len(msgs):
        target = msgs[tail_idx]
        c = target.get("content")
        if isinstance(c, str) and "[COMPACTION REQUIRED:" not in c:
            msgs[tail_idx] = {**target, "content": c + _COMPACTION_DIRECTIVE}
        elif isinstance(c, list):
            new_blocks = list(c)
            last_txt = next(
                (i for i in range(len(new_blocks) - 1, -1, -1)
                 if isinstance(new_blocks[i], dict) and new_blocks[i].get("type") == "text"),
                None,
            )
            if last_txt is not None:
                txt = str(new_blocks[last_txt].get("text") or "")
                if "[COMPACTION REQUIRED:" not in txt:
                    new_blocks[last_txt] = {**new_blocks[last_txt], "text": txt + _COMPACTION_DIRECTIVE}
                    msgs[tail_idx] = {**target, "content": new_blocks}
    internal["cache_save"] = False
    return True


def _upstream_priority(
    internal_body: dict[str, Any],
    *,
    warm: bool | None = None,
    compaction: bool = False,
    delta_chars: int | None = None,
    request_class: str = "",
) -> int:
    """Lower runs sooner: 0=fast warm/compaction, 1=heavy-PP warm, 2=cold start, 3=ephemeral 1-shot/auxiliary."""
    if not compaction and (
        request_class == "auxiliary"
        or not internal_body.get("cache_prompt", True)
        or not internal_body.get("cache_save", True)
    ):
        return 3
    msgs = internal_body.get("messages")
    if msgs is not None:
        non_sys = sum(
            1 for m in msgs
            if isinstance(m, dict) and m.get("role") != "system"
        )
    else:
        inp = internal_body.get("input")
        if isinstance(inp, list):
            non_sys = sum(
                1 for m in inp
                if not (isinstance(m, dict) and m.get("role") in ("system", "developer"))
            )
        elif isinstance(inp, str) and inp:
            non_sys = 1
        else:
            non_sys = 0
    if non_sys <= 1 or (warm is False and not compaction):
        return 2
    heavy_thr = proxy_config.heavy_delta_chars()
    if not compaction and heavy_thr > 0 and delta_chars is not None and delta_chars >= heavy_thr:
        return 1
    return 0


# 1 = heavy warm, 2 = cold, 4 = an ephemeral one-shot with a large prompt (`_acquire_upstream_slot` raises 3 to 4):
# all of them prefill a lot, so all count against heavy_max.
_HEAVY_PRIOS = (1, 2, 4)


class _UpstreamGate:
    """Priority-ordered concurrency & lane limiter per asyncio loop so burst traffic
    queues cleanly in the proxy without starving warm agent turns.

    Waiters are ordered by arrival time + priority * AGING_SEC: a request is overtaken by a more urgent one only
    while that arrives within AGING_SEC per priority step, so steady warm traffic cannot starve the others.
    """

    AGING_SEC = 60.0

    def __init__(self) -> None:
        self.in_flight = 0
        self.warm_active = 0
        self.heavy_active = 0
        self.seq = 0
        self.waiters: list[tuple[float, int, int, int, asyncio.Future[None]]] = []  # (rank, seq, prio, heavy_max, fut)

    def _can_admit(self, limit: int, prio: int, heavy_max: int) -> bool:
        if self.in_flight >= limit:
            return False
        if prio in _HEAVY_PRIOS and heavy_max > 0 and limit > heavy_max and self.heavy_active >= heavy_max:
            return False
        return True

    def _admit_counts(self, limit: int, prio: int, heavy_max: int) -> tuple[bool, bool]:
        self.in_flight += 1
        track_warm = prio == 0
        if track_warm:
            self.warm_active += 1
        track_heavy = prio in _HEAVY_PRIOS and heavy_max > 0 and limit > heavy_max
        if track_heavy:
            self.heavy_active += 1
        return (track_warm, track_heavy)

    def _wake_next(self, limit: int) -> None:
        if not self.waiters or self.in_flight >= limit:
            return
        deferred: list[tuple[float, int, int, int, asyncio.Future[None]]] = []
        while self.in_flight < limit and self.waiters:
            item = heapq.heappop(self.waiters)
            _rank, _seq, prio, hmax, fut = item
            if fut.done():
                continue
            if self._can_admit(limit, prio, hmax):
                self._admit_counts(limit, prio, hmax)
                fut.set_result(None)
            else:
                deferred.append(item)
        for item in deferred:
            heapq.heappush(self.waiters, item)

    @asynccontextmanager
    async def slot(
        self,
        limit: int,
        priority: int,
        *,
        heavy_max: int = 0,
    ):
        if limit <= 0:
            yield (lambda: None)
            return
        track_warm = False
        track_heavy = False
        acquired = False
        if self._can_admit(limit, priority, heavy_max):
            track_warm, track_heavy = self._admit_counts(limit, priority, heavy_max)
            acquired = True
        else:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            self.seq += 1
            rank = time.monotonic() + priority * self.AGING_SEC
            heapq.heappush(self.waiters, (rank, self.seq, priority, heavy_max, fut))
            try:
                await fut
                acquired = True
                track_warm = priority == 0
                track_heavy = priority in _HEAVY_PRIOS and heavy_max > 0 and limit > heavy_max
            except BaseException:
                if not fut.done():
                    fut.cancel()
                elif not fut.cancelled():
                    # cancelled after _wake_next had already counted this waiter in: give the permit back
                    self.in_flight -= 1
                    if priority == 0:
                        self.warm_active -= 1
                    if priority in _HEAVY_PRIOS and heavy_max > 0 and limit > heavy_max:
                        self.heavy_active -= 1
                    self._wake_next(limit)
                raise

        def release_cold() -> None:
            nonlocal track_heavy
            if track_heavy:
                track_heavy = False
                self.heavy_active -= 1
                self._wake_next(limit)

        try:
            yield release_cold
        finally:
            if acquired:
                release_cold()
                if track_warm:
                    self.warm_active -= 1
                self.in_flight -= 1
                self._wake_next(limit)


_UPSTREAM_GATES: dict[int, _UpstreamGate] = {}
# weak: a lock lives as long as a request holds or waits for it
_CONV_COLD_LOCKS: weakref.WeakValueDictionary[tuple[int, str], asyncio.Lock] = weakref.WeakValueDictionary()
_COLD_PP_MIN_BYTES = 12000
_HEAVY_DELTA_CHARS = 12000
_WARM_CONVS: OrderedDict[str, float] = OrderedDict()
_WARM_MAX = 256


def _lane_limits(limit: int) -> tuple[int, int, int]:
    """Auto-partition `(fast_reserve, heavy_max, heavy_max)` from `N = parallel`."""
    if limit <= 0:
        return (0, 0, 0)
    if limit <= 2:
        return (0, limit, limit)
    if limit <= 5:
        return (1, limit - 1, limit - 1)
    fast_reserve = max(2, limit // 4)
    heavy_max = min(4, limit - fast_reserve)
    return (fast_reserve, heavy_max, heavy_max)


_PROMPT_GHOST_MAX = 512
_PREAMBLE_WARMED_MAX = 128
_CALLER_BUCKET_MAX = 64
_PROMPT_GHOST: OrderedDict[str, float] = OrderedDict()
_PREAMBLE_WARMED: OrderedDict[str, float] = OrderedDict()
_CALLER_REUSE_STATS: OrderedDict[tuple[str, bool, bool], dict[str, Any]] = OrderedDict()


def _reset_reuse_oracle() -> None:
    """Reset in-memory caller reuse stats and ghost filters (for tests)."""
    _PROMPT_GHOST.clear()
    _PREAMBLE_WARMED.clear()
    _CALLER_REUSE_STATS.clear()


def _ua_family(headers: Any) -> str:
    raw = ""
    if headers is not None:
        raw = str(headers.get("User-Agent") or headers.get("user-agent") or "")
    tok = raw.strip().split(" ", 1)[0].split("/", 1)[0].strip().lower()
    return (tok[:32] if tok else "unknown")


def _tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "")
    return str(tool.get("name") or "")


def _body_has_exec_tools(body: dict[str, Any], *, synthetic_so: bool = False) -> bool:
    if synthetic_so:
        # Synthetic StructuredOutput leaves real tools in body["tools"], so exclude StructuredOutput itself.
        return any(_tool_name(t) != "StructuredOutput" for t in (body.get("tools") or []) if _tool_name(t))
    tools = body.get("tools") or []
    names = [_tool_name(t) for t in tools if _tool_name(t)]
    if not names:
        return bool(tools)
    return any(n != "StructuredOutput" for n in names)


def _body_has_schema(body: dict[str, Any], *, synthetic_so: bool = False) -> bool:
    if synthetic_so or bool(body.get("response_format")):
        return True
    txt = body.get("text")
    if isinstance(txt, dict) and isinstance(txt.get("format"), dict):
        ftype = str(txt["format"].get("type") or "")
        if ftype and ftype != "text":
            return True
    return any(_tool_name(t) == "StructuredOutput" for t in (body.get("tools") or []))


def _non_sys_count(body: dict[str, Any]) -> int:
    msgs = body.get("messages")
    if msgs is not None:
        return sum(1 for m in msgs if isinstance(m, dict) and m.get("role") != "system")
    inp = body.get("input")
    if isinstance(inp, list):
        return sum(
            1 for m in inp
            if not (isinstance(m, dict) and m.get("role") in ("system", "developer"))
        )
    return 1 if isinstance(inp, str) and inp else 0


def _prompt_prefix_hashes(body: dict[str, Any]) -> tuple[str, str]:
    """Return `(full_hash, preamble_hash)` across both Chat/Anthropic/Gemini and `/v1/responses`."""
    schema_obj = body.get("response_format") or (body.get("text") if isinstance(body.get("text"), dict) else None)
    msgs = body.get("messages")
    if msgs is not None:
        sys_text = ""
        rest_parts: list[str] = []
        for m in msgs:
            if not isinstance(m, dict):
                continue
            txt = _msg_text(m)
            if not sys_text and m.get("role") == "system":
                sys_text = txt
            else:
                rest_parts.append(txt)
        full_hash = conv_state.sha({"msgs": msgs, "tools": body.get("tools") or [], "schema": schema_obj}, 16)
        rest_joined = "".join(rest_parts)
        tail_sample = rest_joined[:512] if len(sys_text) >= 1024 else rest_joined[:2048]
        preamble_hash = conv_state.sha({"p": sys_text + "\n" + tail_sample, "tools": body.get("tools") or []}, 16)
        return full_hash, preamble_hash
    inst = str(body.get("instructions") or "")
    inp = body.get("input")
    inp_txt = inp if isinstance(inp, str) else json.dumps(inp or "", ensure_ascii=False, sort_keys=True)
    full_hash = conv_state.sha({"inst": inst, "inp": inp, "tools": body.get("tools") or [], "schema": schema_obj}, 16)
    tail_sample = inp_txt[:512] if len(inst) >= 1024 else inp_txt[:2048]
    preamble_hash = conv_state.sha({"p": inst + "\n" + tail_sample, "tools": body.get("tools") or []}, 16)
    return full_hash, preamble_hash


def _apply_cache_admission(
    body: dict[str, Any],
    headers: Any,
    *,
    synthetic_so: bool = False,
    orig_has_exec_tools: bool | None = None,
) -> tuple[str, bool, bool] | None:
    """Zero-config Continuum + Hawkeye + S3-FIFO RAM admission filter.

    Multi-turn conversations and executable tool loops keep `cache_save = True`.
    For single-turn non-tool requests (>= `_COLD_PP_MIN_BYTES`), let the first
    probe warm the shared preamble (`_PREAMBLE_WARMED`); once the caller shape
    demonstrates low prefix reuse and no multi-turn follow-ups, mark subsequent
    new leaves `cache_save = False` (`cache_prompt` stays `True` so the shared
    preamble still restores), while promoting any 2nd-sight exact repeat seen
    in `_PROMPT_GHOST`.
    """
    if body.get("cache_prompt") is False or body.get("cache_save") is False:
        return None
    if _body_chars_hint(body) < _COLD_PP_MIN_BYTES:
        return None

    ua = _ua_family(headers)
    exec_tools = orig_has_exec_tools if orig_has_exec_tools is not None else _body_has_exec_tools(body, synthetic_so=synthetic_so)
    schema_flag = _body_has_schema(body, synthetic_so=synthetic_so)
    bucket = (ua, exec_tools, schema_flag)
    bstat = _CALLER_REUSE_STATS.get(bucket)
    if bstat is None:
        bstat = {"count": 0, "reuse_ema": 1.0, "multi_seen": 0}
        _CALLER_REUSE_STATS[bucket] = bstat
        while len(_CALLER_REUSE_STATS) > _CALLER_BUCKET_MAX:
            _CALLER_REUSE_STATS.popitem(last=False)
    else:
        _CALLER_REUSE_STATS.move_to_end(bucket)

    ns = _non_sys_count(body)
    if ns >= 2 or exec_tools:
        bstat["multi_seen"] = int(bstat.get("multi_seen", 0)) + 1
        return bucket

    full_hash, preamble_hash = _prompt_prefix_hashes(body)
    now = time.time()
    if full_hash in _PROMPT_GHOST:
        _PROMPT_GHOST.move_to_end(full_hash)
        bstat["reuse_ema"] = 0.65 * float(bstat.get("reuse_ema", 0.0)) + 0.35 * 1.0
        return bucket

    _PROMPT_GHOST[full_hash] = now
    while len(_PROMPT_GHOST) > _PROMPT_GHOST_MAX:
        _PROMPT_GHOST.popitem(last=False)

    preamble_warm = preamble_hash in _PREAMBLE_WARMED
    if preamble_warm:
        _PREAMBLE_WARMED.move_to_end(preamble_hash)
    else:
        _PREAMBLE_WARMED[preamble_hash] = now
        while len(_PREAMBLE_WARMED) > _PREAMBLE_WARMED_MAX:
            _PREAMBLE_WARMED.popitem(last=False)

    if (
        preamble_warm
        and int(bstat.get("multi_seen", 0)) == 0
        and int(bstat.get("count", 0)) >= 3
        and float(bstat.get("reuse_ema", 1.0)) < 0.25
    ):
        body["cache_save"] = False
    return bucket


def _record_cache_reuse(bucket: tuple[str, bool, bool] | None, stats: dict[str, Any] | None) -> None:
    """Update Hawkeye caller-bucket reuse EMA from upstream cached/prompt token counts."""
    if bucket is None or not stats:
        return
    cached = stats.get("cache_n")
    prompt = stats.get("prompt_tokens")
    if prompt is None and cached is not None and stats.get("prompt_n") is not None:
        prompt = int(cached) + int(stats["prompt_n"])
    if prompt is None or cached is None or int(prompt) < 2048:
        return
    ratio = min(1.0, max(0.0, float(cached) / float(prompt)))
    bstat = _CALLER_REUSE_STATS.get(bucket)
    if bstat is None:
        return
    cnt = int(bstat.get("count", 0))
    bstat["reuse_ema"] = ratio if cnt == 0 else (0.65 * float(bstat["reuse_ema"]) + 0.35 * ratio)
    bstat["count"] = cnt + 1
    _CALLER_REUSE_STATS.move_to_end(bucket)


def _is_conv_warm(conv_key: str | None, state: dict[str, Any] | None = None) -> bool:
    if not conv_key:
        return False
    if conv_key in _WARM_CONVS:
        _WARM_CONVS.move_to_end(conv_key)
        return True
    if state and state.get("warm"):
        _WARM_CONVS[conv_key] = time.time()
        while len(_WARM_CONVS) > _WARM_MAX:
            _WARM_CONVS.popitem(last=False)
        return True
    return False


def _held_by_running_server(conv_key: str | None) -> bool:
    """Warm, and used since llama-server last started: an unload empties the slots, not the warm marks."""
    used = _WARM_CONVS.get(conv_key or "")
    return used is not None and used >= (process._SUPERVISOR.loaded_at() if process._SUPERVISOR else 0.0)


def _forget_warm_convs() -> None:
    """llama-server was started or stopped: its slots hold no conversation any more."""
    _WARM_CONVS.clear()
    conv_state.STORE.drop_fields("warm", "last_chars")


process.SERVER_CHANGE_HOOKS.append(_forget_warm_convs)


def _still_warm(prep: dict[str, Any]) -> bool | None:
    """prep["warm"], checked again once the model is held: loading it may have emptied the slots since."""
    if prep.get("warm") and prep.get("conv_key"):
        return _is_conv_warm(prep["conv_key"])
    return prep.get("warm")


def _note_served(prep: dict[str, Any], stats: dict[str, Any]) -> None:
    """After a round: when llama-server produced output, it holds this prompt now. A failed one leaves no trace."""
    if not any(stats.get(k) for k in ("finish_reason", "usage", "content", "reasoning", "prompt_tokens")):
        return
    key = prep.get("conv_key")
    _mark_conv_warm(key)
    st = conv_state.STORE.get(key)
    if st is not None and prep.get("total_chars") and st.get("last_chars") != prep["total_chars"]:
        st["last_chars"] = prep["total_chars"]
        conv_state.STORE.dirty()
        conv_state.STORE.save()


def _mark_conv_warm(conv_key: str | None) -> None:
    if not conv_key:
        return
    _WARM_CONVS[conv_key] = time.time()
    _WARM_CONVS.move_to_end(conv_key)
    while len(_WARM_CONVS) > _WARM_MAX:
        _WARM_CONVS.popitem(last=False)
    st = conv_state.STORE.get(conv_key)
    if st is not None and not st.get("warm"):
        st["warm"] = True
        conv_state.STORE.dirty()
        conv_state.STORE.save()


def _body_chars_hint(internal_body: dict[str, Any]) -> int:
    total = 0
    msgs = internal_body.get("messages")
    if msgs is not None:
        for m in msgs or []:
            if isinstance(m, dict):
                c = m.get("content")
                total += len(c) if isinstance(c, str) else len(str(c or ""))
        return total
    inst = internal_body.get("instructions")
    if isinstance(inst, str):
        total += len(inst)
    inp = internal_body.get("input")
    if isinstance(inp, str):
        total += len(inp)
    elif isinstance(inp, list):
        for item in inp:
            total += len(item) if isinstance(item, str) else len(str(item or ""))
    return total


def _upstream_limit(active_model: str) -> int:
    cfg_limit = proxy_config.max_concurrent_upstream()
    if cfg_limit < 0:
        return 0
    if cfg_limit > 0:
        return cfg_limit
    if not active_model:
        return 0
    n = llama_cfg.as_int(llama_cfg.model_cfg(active_model).get("parallel"), 0)
    return n if n >= 2 else 0


_PREFETCH_TASKS: set[asyncio.Task[Any]] = set()


async def _fire_lmcache_prefetch(internal_body: dict[str, Any]) -> None:
    """CacheScout pre-arrival NVMe prefetch: overlaps disk read with _UpstreamGate queue wait."""
    upstream = llama_cfg.upstream_url()
    payload: dict[str, Any] = {"messages": internal_body["messages"]}
    if internal_body.get("tools"):
        payload["tools"] = internal_body["tools"]
    if internal_body.get("chat_template_kwargs"):  # they change the rendered prompt
        payload["chat_template_kwargs"] = internal_body["chat_template_kwargs"]
    headers = {"Content-Type": "application/json"}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        timeout = aiohttp.ClientTimeout(total=2.0, connect=0.5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(f"{upstream}/lmcache/prefetch", json=payload, headers=headers) as resp:
                await resp.read()
    except Exception:
        pass


def _maybe_schedule_prefetch(internal_body: dict[str, Any], model: str = "", *, warm: bool = False) -> None:
    """Read a queued conversation's saved state ahead. Not for a warm one: a slot most likely still holds it."""
    if warm:
        return
    # the model's own setting wins over the global one, as in argv.py
    cfg = {**(config.get_nested("llamacpp", {}) or {}), **llama_cfg.model_cfg(model)}
    if not cfg.get("lmcache") or not cfg.get("lmcache_disk"):
        return
    if internal_body.get("cache_prompt") is False or not internal_body.get("messages"):
        return
    if _body_chars_hint(internal_body) < _COLD_PP_MIN_BYTES:
        return
    if len(_PREFETCH_TASKS) >= 8:
        return
    task = asyncio.create_task(_fire_lmcache_prefetch(internal_body))
    _PREFETCH_TASKS.add(task)
    task.add_done_callback(_PREFETCH_TASKS.discard)


@asynccontextmanager
async def _acquire_upstream_slot(
    internal_body: dict[str, Any],
    *,
    warm: bool | None = None,
    compaction: bool = False,
    delta_chars: int | None = None,
    conv_key: str | None = None,
    request_class: str = "",
):
    model = str(internal_body.get("model") or "")
    limit = _upstream_limit(model)
    prio = _upstream_priority(
        internal_body, warm=warm, compaction=compaction,
        delta_chars=delta_chars, request_class=request_class,
    )
    is_cold = prio == 2 and _body_chars_hint(internal_body) >= _COLD_PP_MIN_BYTES
    loop_id = id(asyncio.get_running_loop())

    conv_lock: asyncio.Lock | None = None
    conv_lock_held = False
    if conv_key and _body_chars_hint(internal_body) >= _COLD_PP_MIN_BYTES:
        ck = (loop_id, conv_key)
        # Re-check warm state dynamically in case a parallel leader just finished warming this conversation.
        if (is_cold or prio == 3) and not _is_conv_warm(conv_key):
            conv_lock = _CONV_COLD_LOCKS.get(ck)
            if conv_lock is None:
                conv_lock = asyncio.Lock()
                _CONV_COLD_LOCKS[ck] = conv_lock
            await conv_lock.acquire()
            conv_lock_held = True
            if _is_conv_warm(conv_key):
                if is_cold:
                    warm = True
                    prio = _upstream_priority(internal_body, warm=True, compaction=compaction, delta_chars=delta_chars, request_class=request_class)
                    is_cold = False
                elif prio == 3:
                    # Leader already warmed this conversation; release lock so ephemeral call proceeds cleanly.
                    conv_lock_held = False
                    conv_lock.release()

    def _release_conv_lock() -> None:
        nonlocal conv_lock_held
        if conv_lock_held and conv_lock is not None:
            conv_lock_held = False
            conv_lock.release()

    from llamacpp import dvfs as _dvfs
    is_heavy_pp = is_cold or (delta_chars is not None and delta_chars >= _HEAVY_DELTA_CHARS)
    still_prefill = is_heavy_pp

    def _finish_dvfs() -> None:
        _dvfs.GOVERNOR.leave(still_prefill)

    def _promote_decode() -> None:
        nonlocal still_prefill
        if still_prefill:
            still_prefill = False
            _dvfs.GOVERNOR.prefill_to_decode()

    try:
        if is_heavy_pp:
            _dvfs.GOVERNOR.enter_prefill()
        else:
            _dvfs.GOVERNOR.enter_decode()
        if limit <= 0:
            def _rel_nolim() -> None:
                _promote_decode()
                if conv_key:
                    _mark_conv_warm(conv_key)
                _release_conv_lock()
            yield _rel_nolim
            return
        _fast_res, heavy_max, _ = _lane_limits(limit)
        if prio == 3 and _body_chars_hint(internal_body) >= _COLD_PP_MIN_BYTES:
            prio = 4
        gate = _UPSTREAM_GATES.get(loop_id)
        if gate is None:
            gate = _UpstreamGate()
            _UPSTREAM_GATES[loop_id] = gate
        if not gate._can_admit(limit, prio, heavy_max):
            _maybe_schedule_prefetch(internal_body, model, warm=_held_by_running_server(conv_key))
        async with gate.slot(limit, prio, heavy_max=heavy_max) as release_cold:
            def _release_all() -> None:
                release_cold()
                _promote_decode()
                if conv_key:
                    _mark_conv_warm(conv_key)
                _release_conv_lock()
            yield _release_all
    finally:
        _finish_dvfs()
        _release_conv_lock()


async def _prepare_internal_body(
    body: dict[str, Any],
    request: web.Request,
    inbound_protocol: str,
) -> dict[str, Any]:
    """Translate client body → internal body, apply all proxy transforms,
    return a dict with keys:
      body: internal-shape body (ready for llama.cpp /v1/chat/completions)
      deferred: list of deferred tools (Anthropic-shape, for BM25)
      managed_intercept: set of managed tool names to intercept
      auto_load: bool
      client_model: str (original requested model; for reverse mapping)
      active_model: str (resolved llama.cpp registry key)
      reasoning_cfg: dict (inference_for(active_model).reasoning)
      profile: matched profile or None
    """
    profile = _match_profile(request.headers)
    requested_model = body.get("model", "") or ""

    # 1. Resolve model via registry / mapping (so we can apply its inference defaults).
    #    A `claude-*` name goes to the already-loaded model first, so subagents
    #    and workflow agents asking for another Claude model never force a swap.
    active_model = (await _claude_alias_to_loaded(requested_model)
                    or llama_cfg.resolve_model(requested_model))
    if not active_model:
        raise web.HTTPBadRequest(reason=f"Unknown model: {requested_model}. Register in llamacpp.models.")

    inference = llama_cfg.inference_for(active_model)

    # 2. Profile-driven settings: a key present in the profile wins over the global one.
    def _pget(key: str, default):
        if profile and key in profile:
            return profile[key]
        return default

    # Mid-conversation system messages are always demoted (kept in place, re-roled to user): the only
    # handling that is both template-safe and leaves the prefix append-only. No setting.
    system_mode = "demote"
    drop = proxy_config.drop_for(profile)

    # 2b. Inline any video supplied by URL. llama.cpp's input_video takes
    #     base64 only, so a URL has to be fetched by someone — images get away
    #     with passing the URL through because llama.cpp fetches those itself.
    #     Done here rather than in translate.py because it needs to await, and
    #     translate.py is deliberately synchronous and pure.
    await _inline_media_urls(body, inbound_protocol)

    # 3. Client body → internal (OpenAI) body
    raw_cm = body.get("context_management") if inbound_protocol == "anthropic" else None
    comp_api_enabled = bool(_pget("compaction_api", proxy_config.compaction_api()))
    if inbound_protocol == "anthropic":
        body, cb_err = compaction_api.process_inbound_compaction_blocks(body)
        if cb_err is not None:
            if not comp_api_enabled:
                raise web.HTTPBadRequest(reason="capability_rejected: beta_header:compact-2026-09-04")
            raise web.HTTPBadRequest(reason=cb_err)
        internal = xlate.anthropic_request_to_internal(
            body, inference_defaults=inference, system_mode=system_mode)
    elif inbound_protocol == "gemini":
        internal = xlate.gemini_request_to_internal(
            body, inference_defaults=inference, system_mode=system_mode)
    else:
        internal = xlate.openai_request_to_internal(
            body, inference_defaults=inference, system_mode=system_mode)

    internal["model"] = active_model

    # 3a. Per-conversation state (proxy/conv_state.py): keyed on the translated messages before any of our
    #     transforms, so settings and injections never change the key.
    req_headers = getattr(request, "headers", None)
    cc_hints = _claude_hint_headers(req_headers)
    req_sid = conv_state.session_id(body, headers=req_headers)
    conv_key = conv_state.conversation_key(body, internal.get("messages") or [], headers=req_headers)
    if (req_sid is None
            and not request.path.endswith(("/count_tokens", ":countTokens"))  # only counts, starts nothing
            and not any(m.get("role") in ("assistant", "tool") for m in internal.get("messages") or [])):
        # No session id and nothing answered yet: a new conversation that only shares its first message with an
        # older one: an entry last used on an earlier day is started afresh.
        state = conv_state.STORE.restart(conv_key, _today(), keep=("warm", "last_chars"))
    else:
        state = conv_state.STORE.get(conv_key)
    if state is not None and not request.path.endswith(("/count_tokens", ":countTokens")):
        state["day"] = _today()
        if req_sid:
            state["sid"] = req_sid
        if cc_hints["agent_id"]:
            state["aid"] = cc_hints["agent_id"]
    if cc_hints["context_compacted"]:
        for ck in conv_state.STORE.clear_compacted(conv_key, sid=req_sid, aid=cc_hints["agent_id"]):
            _WARM_CONVS.pop(ck, None)
    _eff_hdr = (request.headers.get("X-Telecode-Uniform-Effort") or "").strip().lower()
    _uniform_effort = proxy_config.uniform_template_effort()
    if _eff_hdr in ("0", "false", "no", "off"):
        _uniform_effort = False
    elif _eff_hdr in ("1", "true", "yes", "on"):
        _uniform_effort = True
    _freeze_effort(internal, inference, state, model_key=(active_model if _uniform_effort else ""))
    _freeze_tool_descriptions(internal, state)
    _client_has_tools = bool(internal.get("tools"))
    _orig_has_exec_tools = _body_has_exec_tools(internal)
    _pin_side_request(
        internal, active_model, requested_model,
        client_has_tools=_client_has_tools, request_class=cc_hints["request_class"],
    )

    # 3b. Always-on system-prompt cleanup — billing header, `# Environment`
    #     and the `gitStatus:` snapshot. No setting: none of the three is
    #     useful to a local model, and gitStatus in particular sits early in
    #     the prompt and changes on every commit / dirty-file edit, so it
    #     invalidates ~90% of the prefix cache (CLAUDE.md included) every time
    #     the working tree moves. Scoped to the LEADING system message, which
    #     is the only place they occur, so nothing in the conversation can be
    #     caught by it. Runs before every injection of ours.
    #     `client_system_prompt` in drop_client_context is the all-or-nothing version: drop the
    #     leading block entirely and let `system_instruction` stand in its
    #     place. Emptied here rather than removed, so `_drop_empty_turns`
    #     below does the removal and `_inject_system_prompt` prepends a fresh
    #     system message.
    _drop_client_sys = "client_system_prompt" in drop
    # the instruction file that applies: the profile's own, else the global one (as _inject_system_prompt resolves it)
    if _drop_client_sys and not _pget("system_instruction", proxy_config.system_instruction()):
        log.warning(
            "drop_client_context has client_system_prompt for profile %r but it has no "
            "system_instruction — this request goes upstream with no system "
            "prompt at all.",
            (profile or {}).get("name", "<none>"))

    _sys_msgs = internal.get("messages", [])
    if _sys_msgs and _sys_msgs[0].get("role") == "system":
        if _drop_client_sys:
            _sys_msgs[0] = {**_sys_msgs[0], "content": ""}
        else:
            _c = _sys_msgs[0].get("content")
            if isinstance(_c, str):
                _sys_msgs[0] = {**_sys_msgs[0], "content": strip_client_system_noise(_c)}
            elif isinstance(_c, list):
                _sys_msgs[0] = {**_sys_msgs[0], "content": [
                    {**b, "text": strip_client_system_noise(b.get("text", ""))}
                    if isinstance(b, dict) and b.get("type") == "text" else b
                    for b in _c
                ]}

    # 3c. Per-turn context blocks (agent roster, skills, MCP instructions: ids in drop_client_context; Claude
    #     Code's `# Environment` / `gitStatus:` here always). These arrive in mid-conversation system messages
    #     which the reminder stripper cannot reach, and they are already demoted to `user` by now, so they are
    #     identified by POSITION (anything after the leading system block), never by role.
    _strip_agents = "agent_types" in drop
    _strip_skills = "skills" in drop
    _strip_mcp = "mcp_instructions" in drop
    # the proxy's own tool search replaces the client's deferred list and its "ToolSearch is no longer available" note
    _strip_client_ts = bool(_pget("tool_search", proxy_config.tool_search()))
    _msgs = internal.get("messages", [])
    _first = 1 if (_msgs and _msgs[0].get("role") == "system") else 0
    for _i in range(_first, len(_msgs)):
        _m = _msgs[_i]
        if _m.get("tool_calls") or _m.get("tool_call_id") or _m.get("role") == "tool":
            continue  # never touch tool-protocol turns
        _c = _m.get("content")
        if isinstance(_c, str):
            _msgs[_i] = {**_m, "content": strip_turn_context(
                _c, agents=_strip_agents, skills=_strip_skills, mcp=_strip_mcp,
                client_tool_search=_strip_client_ts)}
        elif isinstance(_c, list):
            _msgs[_i] = {**_m, "content": [
                {**b, "text": strip_turn_context(
                    b.get("text", ""), agents=_strip_agents, skills=_strip_skills, mcp=_strip_mcp,
                    client_tool_search=_strip_client_ts)}
                if isinstance(b, dict) and b.get("type") == "text" else b
                for b in _c
            ]}

    internal["messages"] = _drop_empty_turns(internal.get("messages", []))

    use_tool_search = bool(_pget("tool_search", proxy_config.tool_search()))
    use_strip_reminders = "reminders" in drop
    # a blind call to a deferred tool gets its schema instead of an error: always, whenever tool search is on
    use_auto_load = use_tool_search

    # 4. System-prompt injection (date frozen per conversation)
    internal = await _inject_system_prompt(internal, profile, state, system_mode)

    # 5. Tool transforms (split into core/deferred, inject managed)
    from proxy.managed_tools import _REGISTRY as _MGR
    from proxy.runtime_state import is_managed_enabled as _is_enabled
    # Profile > global > whole registry. The global returns None (not []) when
    # unset, so "inject nothing" stays expressible as an explicit empty list.
    _mi_global = proxy_config.inject_managed()
    managed_inject_raw: list[str] = (
        profile.get("inject_managed") if profile and "inject_managed" in profile
        else (_mi_global if _mi_global is not None else list(_MGR.keys()))
    ) or []
    # Honor live runtime toggles set via the control panel
    managed_inject: list[str] = [n for n in managed_inject_raw if _is_enabled(n)]

    # Cached after the first call per (server, model); any failure answers
    # False, which just means we keep doing the split ourselves.
    defer_supported = False
    defer_settled = True
    pre_tool_snapshot = None
    if use_tool_search:
        from proxy import llama_caps
        defer_settled = llama_caps.has_settled(active_model)
        defer_supported = await llama_caps.supports_defer_loading(active_model)
        defer_settled = llama_caps.has_settled(active_model)
        if not defer_settled:
            pre_tool_snapshot = [
                {**t, **({"function": dict(t["function"])} if isinstance(t.get("function"), dict) else {})}
                for t in (internal.get("tools") or [])
            ]
    internal, deferred = _apply_tool_transforms(
        internal, profile, use_tool_search, managed_inject,
        sticky=_sticky_get(conv_key),
        defer_supported=defer_supported,
    )

    # 6. Inject deferred-listing reminder into first user message (sorted, frozen per conversation)
    pending_notes: list[str] = []
    if deferred:
        internal = _inject_deferred_reminder(
            internal, deferred, _deferred_names_for(state, deferred, pending_notes))

    # 7. Strip reminders (after our own injection, so keep ours). The CLAUDE.md / rules / memory documents
    #    ride inside a reminder; each is dropped only when its own id is in the list (count 0), else kept
    #    (count -1), whether or not reminders go.
    keep_md = 0 if "claude_md" in drop else -1
    keep_mem = 0 if "memory" in drop else -1
    keep_rules = 0 if "rules" in drop else -1
    if use_strip_reminders:
        internal["messages"] = _strip_reminders_from_internal(
            internal.get("messages", []), keep_md, keep_mem, keep_rules)
    elif keep_md >= 0 or keep_mem >= 0 or keep_rules >= 0:
        internal["messages"] = limit_claude_md(
            internal.get("messages", []), keep_md, keep_mem, keep_rules)

    # 7b. Notes (a later date, a changed tool list): anchored on the newest message as it is now, rendered on
    #     that same message by every later request.
    if state is not None:
        _date_note(state, pending_notes)
        for text in pending_notes:
            conv_state.add_note(state, internal.get("messages") or [], text)
        internal["messages"] = conv_state.apply_notes(state, internal.get("messages") or [])
        conv_state.STORE.save()

    # 8. Context overflow — last, so it sees the final prepared body.
    synthetic_so = bool(internal.pop("_telecode_synthetic_so", False))
    xlate.reserve_structured_thinking_headroom(internal)
    is_compaction = _prepare_compaction(internal, headers=req_headers)
    conv_window = llama_cfg.conversation_window(active_model) or llama_cfg.effective_ctx_size(active_model)
    overflow_policy = str(_pget("context_overflow", inference.get("context_overflow", "error")) or "error")
    if inbound_protocol == "anthropic":
        if is_compaction:
            comp_policy = overflow_policy if overflow_policy in ("truncate_middle", "truncate_left") else "truncate_left"
            internal = await _apply_context_overflow(
                internal, active_model, comp_policy, state=state, window_override=conv_window,
            )
    else:
        internal = await _apply_context_overflow(
            internal, active_model, overflow_policy, state=state,
        )
    reuse_bucket = _apply_cache_admission(
        internal, getattr(request, "headers", None),
        synthetic_so=synthetic_so,
        orig_has_exec_tools=_orig_has_exec_tools,
    )
    total_chars = _body_chars_hint(internal)
    delta_chars = total_chars
    heavy_thr = proxy_config.heavy_delta_chars() or _HEAVY_DELTA_CHARS
    if state is not None:
        prev_chars = int(state.get("last_chars") or 0)
        if prev_chars > 0:
            diff = abs(total_chars - prev_chars)
            if total_chars >= prev_chars or diff < heavy_thr:
                delta_chars = diff

    managed_intercept = {
        _MGR[n].name for n in managed_inject if n in _MGR
    }

    # Translator may have embedded per-request reasoning overrides
    # (thinking.display=omitted, adaptive, etc.) in `_telecode_hints`.
    hints = xlate.pop_hints(internal)
    reasoning_cfg = dict(inference.get("reasoning", {}))
    if "emit_thinking_blocks" in hints:
        reasoning_cfg["emit_thinking_blocks"] = bool(hints["emit_thinking_blocks"])

    return {
        "body": internal,
        "deferred": deferred,
        "managed_intercept": managed_intercept,
        "auto_load": use_auto_load,
        "client_model": requested_model,
        "active_model": active_model,
        "reasoning_cfg": reasoning_cfg,
        "profile": profile,
        "conv_key": conv_key,
        "defer_supported": defer_supported,
        "defer_pending": bool(use_tool_search and not defer_settled and pre_tool_snapshot is not None),
        "defer_refresh": ({
            "tools_raw": pre_tool_snapshot,
            "profile": profile,
            "managed_inject": managed_inject,
            "sticky": _sticky_get(conv_key),
        } if (use_tool_search and not defer_settled and pre_tool_snapshot is not None) else None),
        "warm": _is_conv_warm(conv_key, state),
        "is_compaction": is_compaction,
        "delta_chars": delta_chars,
        "total_chars": total_chars,
        "synthetic_structured_output": synthetic_so,
        "reuse_bucket": reuse_bucket,
        "inbound_protocol": inbound_protocol,
        "window_limit": conv_window,
        "request_class": cc_hints["request_class"],
        "compaction_api_enabled": comp_api_enabled,
        "compaction_api_threshold": (
            compaction_api.parse_threshold_edit(
                {"context_management": raw_cm},
                conv_window=conv_window,
                compaction_api_enabled=comp_api_enabled,
            )
            if inbound_protocol == "anthropic" else None
        ),
    }


# ── Context overflow ─────────────────────────────────────────────────────
#
# llama.cpp has NO server-side prompt truncation. `--context-shift` covers a
# different case entirely (generation running past the context, mid-stream) and
# is disabled outright for many models. An oversized *prompt* is rejected at
# admission with `exceed_context_size_error`, deliberately, so the client picks
# what history to lose. That client is us.

_MIN_TAIL_MESSAGES = 2      # always keep the final exchange intact
_OVERFLOW_SAFETY = 64       # slack for template scaffolding we can't predict


def _is_tool_protocol(msg: dict[str, Any]) -> bool:
    return bool(msg.get("tool_calls") or msg.get("tool_call_id")
                or msg.get("role") == "tool")


def _drop_indices(messages: list[dict[str, Any]], policy: str) -> list[int]:
    """Indices eligible for dropping, in the order we should drop them.

    Never the leading system block, and never the last `_MIN_TAIL_MESSAGES`
    (the current question would be lost). Order encodes the policy:

      truncate_middle  outward from the centre — keeps both the oldest turns
                       (which the model treats as standing context) and the
                       most recent ones. Also the only cache-friendly choice:
                       the head stays byte-identical, so llama.cpp's prefix
                       cache survives everything before the cut.
      truncate_left    oldest first
      truncate_right   newest-eligible first
    """
    first = 1 if (messages and messages[0].get("role") == "system") else 0
    last = max(first, len(messages) - _MIN_TAIL_MESSAGES)
    eligible = list(range(first, last))
    if not eligible:
        return []
    if policy == "truncate_left":
        return eligible
    if policy == "truncate_right":
        return list(reversed(eligible))
    mid = len(eligible) // 2
    out: list[int] = []
    for off in range(len(eligible)):
        lo, hi = mid - off - 1, mid + off
        if hi < len(eligible):
            out.append(eligible[hi])
        if lo >= 0:
            out.append(eligible[lo])
    return out


async def _apply_context_overflow(
    internal: dict[str, Any],
    active_model: str,
    policy: str,
    state: dict[str, Any] | None = None,
    *,
    window_override: int = 0,
) -> dict[str, Any]:
    """Trim the prepared body so it fits the model's context window.

    Implements `llamacpp.inference.context_overflow`. Returns the body
    unchanged when it already fits, when the policy is "error" (let llama.cpp
    reject it, which is the pre-existing behaviour), or when we cannot
    establish a budget.

    Whole messages are dropped, never fragments: a partial message would
    orphan a `tool_calls` from its `role:"tool"` result and break the chat
    template. Tool-protocol messages are dropped together with the assistant
    turn that owns them.
    """
    if policy not in ("truncate_middle", "truncate_left", "truncate_right"):
        return internal

    ctx = int(window_override) if window_override > 0 else llama_cfg.effective_ctx_size(active_model)
    if ctx <= 0:
        return internal

    reserve = internal.get("max_tokens")
    try:
        reserve = int(reserve)
    except (TypeError, ValueError):
        reserve = 0
    budget = ctx - max(reserve, 0) - _OVERFLOW_SAFETY
    if budget <= 0:
        budget = ctx - _OVERFLOW_SAFETY

    messages = list(internal.get("messages") or [])
    if not messages:
        return internal

    if state is not None and policy in ("truncate_middle", "truncate_left"):
        return await _overflow_forward(internal, messages, policy, budget, state, active_model)

    try:
        used = await _count_prompt_tokens(messages, internal.get("tools"))
    except Exception as exc:
        log.warning("context_overflow: token count failed (%s) — forwarding as-is", exc)
        return internal
    if used <= 0 or used <= budget:
        return internal

    order = _drop_indices(messages, policy)
    dropped: set[int] = set()
    for idx in order:
        if used <= budget:
            break
        if idx in dropped:
            continue
        # Drop the message plus any tool-protocol run bound to it, so a
        # tool_calls turn never loses its results (or vice versa).
        group = {idx}
        if messages[idx].get("tool_calls"):
            j = idx + 1
            while j < len(messages) and messages[j].get("role") == "tool":
                group.add(j)
                j += 1
        elif messages[idx].get("role") == "tool":
            j = idx - 1
            while j >= 0 and messages[j].get("role") == "tool":
                j -= 1
            if j >= 0 and messages[j].get("tool_calls"):
                group.add(j)
                k = j + 1
                while k < len(messages) and messages[k].get("role") == "tool":
                    group.add(k)
                    k += 1
        dropped |= group
        kept = [m for i, m in enumerate(messages) if i not in dropped]
        try:
            used = await _count_prompt_tokens(kept, internal.get("tools"))
        except Exception as exc:
            log.warning("context_overflow: token count failed mid-trim (%s)", exc)
            return internal

    if not dropped:
        return internal

    kept = [m for i, m in enumerate(messages) if i not in dropped]
    log.warning(
        "context_overflow(%s): dropped %d/%d messages to fit %s "
        "(ctx=%d reserve=%d budget=%d, now %d tokens)",
        policy, len(dropped), len(messages), active_model,
        ctx, reserve, budget, used,
    )
    internal["messages"] = kept
    return internal


# Forward-only cut (per conversation): one contiguous dropped range [start, end) of the message list. `start`
# is fixed the first time the conversation overflows; later only `end` moves forward, and then by a chunk
# beyond what is needed, so most turns re-use the cut as it is. A cut that moved every turn (the stateless
# version) re-prefilled about half the context on every request; with this the prompt up to `start` stays
# cached always, and the part after it is rebuilt only when the cut grows.
_OVERFLOW_CHUNK = 0.15        # extra share of the budget freed each time the cut grows


def _run_end(messages: list[dict[str, Any]], i: int, last: int) -> int:
    """First index >= i that does not continue a tool run (a cut never splits tool_calls from its results)."""
    while i < last and messages[i].get("role") == "tool":
        i += 1
    return i


async def _overflow_forward(internal: dict[str, Any], messages: list[dict[str, Any]], policy: str,
                            budget: int, state: dict[str, Any], active_model: str) -> dict[str, Any]:
    first = 1 if (messages and messages[0].get("role") == "system") else 0
    last = max(first, len(messages) - _MIN_TAIL_MESSAGES)
    cut = state.get("cut") if isinstance(state.get("cut"), dict) else None
    start = end = None
    if cut:
        s0, e0 = int(cut.get("start", -1)), int(cut.get("end", -1))
        if first <= s0 < e0 <= last and conv_state.sha(messages[s0], 12) == cut.get("h"):
            start, end = s0, e0
    try:
        kept = messages if start is None else messages[:start] + messages[end:]
        used = await _count_prompt_tokens(kept, internal.get("tools"))
    except Exception as exc:
        log.warning("context_overflow: token count failed (%s), forwarding as-is", exc)
        return internal
    if used <= budget:
        if start is not None:
            internal["messages"] = kept
        return internal
    if start is None:
        start = first if policy == "truncate_left" else first + (last - first) // 2
        start = _run_end(messages, start, last)
        end = start
    if start >= last:
        log.warning("context_overflow: nothing left to drop for %s (%d tokens, budget %d)", active_model, used, budget)
        internal["messages"] = kept
        return internal
    target = budget - int(budget * _OVERFLOW_CHUNK)
    for _ in range(8):
        # estimate per message by characters, then check with one real count
        sizes = [len(json.dumps(m, ensure_ascii=False, default=str)) for m in messages]
        kept_chars = sum(sizes[:start]) + sum(sizes[end:]) or 1
        per_char = used / kept_chars
        need = used - target
        while end < last and need > 0:
            need -= sizes[end] * per_char
            end += 1
        end = _run_end(messages, end, last)
        kept = messages[:start] + messages[end:]
        try:
            used = await _count_prompt_tokens(kept, internal.get("tools"))
        except Exception as exc:
            log.warning("context_overflow: token count failed mid-trim (%s)", exc)
            return internal
        if used <= budget or end >= last:
            break
    state["cut"] = {"start": start, "end": end, "h": conv_state.sha(messages[start], 12)}
    conv_state.STORE.dirty()
    log.warning("context_overflow(%s, forward): messages %d..%d of %d dropped for %s (budget=%d, now %d tokens)",
                policy, start, end, len(messages), active_model, budget, used)
    internal["messages"] = kept
    return internal


def _strip_reminders_from_internal(messages: list[dict[str, Any]],
                                   keep_claude_md: int = -1,
                                   keep_memory: int = -1,
                                   keep_rules: int = -1) -> list[dict[str, Any]]:
    """Re-use the Anthropic-shape reminder stripper on the internal history.

    The content we care about is just the text inside messages — role labels
    are irrelevant, and `strip_all_reminders` already carries every other key
    through via `{**msg, ...}`.

    Stripped one message at a time on purpose: the stripper DROPS messages
    whose text empties out (common now that `<total_tokens>` bookkeeping is
    stripped — those messages are nothing else), and a batch call would then
    return a shorter list that no longer lines up index-for-index with the
    input. Tool-protocol messages are never dropped: losing an assistant
    `tool_calls` turn or its `role:"tool"` result would break the pairing the
    chat template requires, so they survive with empty content instead.
    """
    out: list[dict[str, Any]] = []
    for msg in messages:
        is_protocol = bool(
            msg.get("tool_calls")
            or msg.get("tool_call_id")
            or msg.get("role") == "tool"
        )
        cleaned = strip_all_reminders([msg], keep_claude_md, keep_memory,
                                      keep_rules)
        if cleaned:
            out.append(cleaned[0])
        elif is_protocol:
            out.append({**msg, "content": ""})
    return out


# ═══════════════════════════════════════════════════════════════════════
# ToolSearch / status helpers
# ═══════════════════════════════════════════════════════════════════════

def _format_functions_block(matched: list[dict[str, Any]]) -> str:
    if not matched:
        return "No matching tools found. Try a different query."
    lines = ["<functions>"]
    for t in matched:
        entry = {
            "description": t.get("description", ""),
            "name": t.get("name", ""),
            "parameters": t.get("input_schema", {}),
        }
        lines.append(f"<function>{json.dumps(entry)}</function>")
    lines.append("</functions>")
    return "\n".join(lines)


def _toolsearch_select_guidance(
    query: str,
    matched: list[dict[str, Any]],
    available_names: set[str],
) -> str | None:
    """For `select:` queries, rescue the model when it asks to load tools that
    are ALREADY available (core/visible) — a common stall for small models that
    ToolSearch a tool they could just call. Returns a guidance string, or None
    to fall back to the default functions-block formatting.

    Only fires when at least one requested name is already callable; genuinely
    unknown selects still get the plain 'No matching tools' message.
    """
    if not query.startswith("select:"):
        return None
    requested = [n.strip() for n in query[len("select:"):].split(",") if n.strip()]
    if not requested:
        return None
    matched_names = {m.get("name", "") for m in matched}
    already = [n for n in requested if n in available_names and n not in matched_names]
    if not already:
        return None

    parts: list[str] = []
    if matched:
        parts.append(_format_functions_block(matched))
    lst = ", ".join(f"`{n}`" for n in already)
    is_one = len(already) == 1
    parts.append(
        f"NOTE: {lst} {'is' if is_one else 'are'} ALREADY available in this "
        f"conversation — you do NOT need ToolSearch for {'it' if is_one else 'them'}. "
        f"Call {'it' if is_one else 'them'} directly by name."
    )
    return "\n\n".join(parts)


async def _do_tool_search(
    deferred: list[dict[str, Any]],
    args: dict[str, Any],
) -> list[dict[str, Any]]:
    query = args.get("query", "")
    max_results = args.get("max_results", 5)

    if query.startswith("select:"):
        names = {n.strip() for n in query[7:].split(",") if n.strip()}
        return [t for t in deferred if t.get("name", "") in names]

    if query.startswith("+"):
        parts = query.split(None, 1)
        required = parts[0][1:].lower()
        filtered = [t for t in deferred if required in t.get("name", "").lower()]
        if len(parts) > 1 and filtered:
            return BM25Index(filtered).search(parts[1], max_results)
        return filtered[:max_results]

    return BM25Index(deferred).search(query, max_results)


def _anth_tool_to_openai_tool(s: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": s.get("name", ""),
            "description": s.get("description", ""),
            "parameters": s.get("input_schema", {"type": "object"}),
        },
    }


# ═══════════════════════════════════════════════════════════════════════
# OpenAI SSE stream reader with first-tool-call decision
# ═══════════════════════════════════════════════════════════════════════

def _split_reasoning(content: str | None, reasoning: str | None,
                     reasoning_cfg: dict[str, Any]) -> tuple[str, str | None]:
    """(reasoning, content) of an intercepted round, for replaying it as an assistant message.

    With `--reasoning-format none` the thinking arrives inside content (`...</think>answer`, the opening tag
    being part of the generation prompt); it goes back as reasoning_content so the template renders the turn
    as the model produced it, rather than dropping the thinking (content None) as before."""
    rc = reasoning or ""
    txt = content or ""
    start = reasoning_cfg.get("start", "<think>") or "<think>"
    end = reasoning_cfg.get("end", "</think>") or "</think>"
    if not rc and end in txt:
        head, _, txt = txt.partition(end)
        rc = head.replace(start, "", 1)
    return rc.strip(), (txt.strip() or None)


def _intercepted_assistant(call_id: str, name: str, arguments: str, reasoning: str,
                           content: str | None) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": content,
        "tool_calls": [{"id": call_id, "type": "function",
                        "function": {"name": name, "arguments": arguments or "{}"}}],
    }
    if reasoning:
        msg["reasoning_content"] = reasoning
    return msg


def _load_matched_tools(body: dict[str, Any], prep: dict[str, Any], names: set[str],
                        matched: list[dict[str, Any]]) -> None:
    """Make tools loaded by ToolSearch / auto-load callable from the next round on.

    With defer_loading support they are already declared (just not rendered): nothing to append, the prefix
    never moves. Without it they are appended, the list is re-sorted into the order the next request will
    have anyway (so that request does not move position 0 a second time), and remembered per conversation."""
    if prep.get("defer_supported"):
        return
    def _name(t: dict[str, Any]) -> str:
        fn = t.get("function") if isinstance(t.get("function"), dict) else None
        return fn.get("name", "") if fn else t.get("name", "")
    have = {_name(t) for t in body.get("tools", [])}
    tools = body.setdefault("tools", [])
    tools.extend(_anth_tool_to_openai_tool(m) for m in matched if m.get("name") not in have)
    tools.sort(key=_tool_sort_key)
    _sticky_add(prep.get("conv_key"), names)


def _clamp_retry_after(raw: Any, default: int = 5) -> int:
    try:
        val = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return default
    return max(1, min(60, val))


def _parse_exceed_ctx(errtext: str) -> tuple[int, int] | None:
    try:
        data = json.loads(errtext)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        err = data.get("error") if isinstance(data.get("error"), dict) else data
        if isinstance(err, dict) and (
            err.get("type") == "exceed_context_size_error"
            or ("n_prompt_tokens" in err and "n_ctx" in err)
        ):
            try:
                return int(err["n_prompt_tokens"]), int(err["n_ctx"])
            except (KeyError, TypeError, ValueError):
                pass
    m = re.search(r"request \((\d+) tokens\).*?context size \((\d+) tokens\)", errtext, re.I | re.S)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def _prompt_too_long_message(used: int, limit: int) -> str:
    return f"prompt is too long: {used} tokens > {limit} maximum (capability_rejected: prompt_too_long)"


def _anthropic_error_parts(
    status: int,
    errtext: str,
    retry_after_hdr: Any = None,
) -> tuple[int, str, str, int | None]:
    """Map an HTTP status and upstream error payload into Anthropic error fields."""
    msg = ""
    raw_type = ""
    try:
        data = json.loads(errtext)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict):
        err = data.get("error") if isinstance(data.get("error"), dict) else data
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("body") or "")
            raw_type = str(err.get("type") or "")
    if not msg:
        msg = str(errtext or "").strip()[:500] or f"HTTP {status}"

    exceed = _parse_exceed_ctx(errtext)
    if exceed is not None or raw_type == "exceed_context_size_error" or "prompt is too long" in msg.lower():
        if exceed is not None:
            msg = _prompt_too_long_message(exceed[0], exceed[1])
        return 400, "invalid_request_error", msg, None

    low = (raw_type + " " + msg).lower()
    if status in (503, 529) or any(k in low for k in ("overloaded", "loading model", "model_load_error", "slot unavailable")):
        return 529, "overloaded_error", msg, _clamp_retry_after(retry_after_hdr, default=5)
    if status == 429:
        return 429, "rate_limit_error", msg, _clamp_retry_after(retry_after_hdr, default=5)
    if status == 401:
        return 401, "authentication_error", msg, None
    if status == 403:
        return 403, "permission_error", msg, None
    if status == 404:
        return 404, "not_found_error", msg, None
    if 400 <= status < 500:
        return status, "invalid_request_error", msg, None
    return (status if status >= 500 else 502), "api_error", msg, None


def _anthropic_json_error(
    status: int,
    message: str,
    *,
    error_type: str | None = None,
    retry_after: int | None = None,
) -> web.Response:
    """Build a JSON error response in Anthropic's `{type:'error', error:{type, message}}` shape."""
    if error_type is None:
        status, error_type, message, inferred_ra = _anthropic_error_parts(status, message)
        if retry_after is None:
            retry_after = inferred_ra
    headers = {"Retry-After": str(_clamp_retry_after(retry_after))} if retry_after is not None else None
    return web.json_response(
        {"type": "error", "error": {"type": error_type, "message": message}},
        status=status,
        headers=headers,
    )


async def _count_prompt_tokens(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
) -> int:
    """Count exact rendered tokens including tools, falling back cleanly for 1-arg test mocks."""
    if tools:
        try:
            return await toks.count_tokens(messages, tools=tools)
        except TypeError:
            pass
    return await toks.count_tokens(messages)


async def _check_anthropic_prompt_limit(prep: dict[str, Any]) -> web.Response | None:
    """Reject oversized Anthropic prompts before message_start so Claude Code auto-compacts."""
    if prep.get("is_compaction"):
        return None
    limit = int(prep.get("window_limit") or 0)
    if limit <= 0:
        return None
    body = prep["body"]
    est_chars = _body_chars_hint(body) + len(json.dumps(body.get("tools") or [], ensure_ascii=False, default=str))
    if est_chars < limit:
        return None
    try:
        used = await _count_prompt_tokens(body.get("messages") or [], body.get("tools"))
    except Exception:
        return None
    if used > limit:
        log.warning("anthropic prompt exceeds window (%d > %d) — returning 400 prompt_too_long", used, limit)
        return _anthropic_json_error(
            400,
            _prompt_too_long_message(used, limit),
            error_type="invalid_request_error",
        )
    return None


async def _write_stream_error(
    resp: web.StreamResponse,
    request: web.Request,
    write_lock: asyncio.Lock,
    adapter: ClientAdapter,
    status: int,
    errtext: str,
) -> None:
    async with write_lock:
        await _ensure_prepared(resp, request)
        if adapter.protocol == "anthropic":
            _, err_type, msg, _ = _anthropic_error_parts(status, errtext)
            aerr = {"type": "error", "error": {"type": err_type, "message": msg}}
            await _write_sse(resp, b"event: error\n")
            await _write_sse(resp, f"data: {json.dumps(aerr)}\n\n".encode())
            return
        err = {
            "type": "error",
            "error": {
                "type": "upstream_error",
                "status": status,
                "body": errtext[:500],
            },
        }
        if adapter.protocol == "gemini":
            gerr = {"error": {"code": status, "message": errtext[:500], "status": "INTERNAL"}}
            await _write_sse(resp, f"data: {json.dumps(gerr)}\n\n".encode())
        else:
            await _write_sse(resp, f"data: {json.dumps(err)}\n\n".encode())
            await _write_sse(resp, b"data: [DONE]\n\n")


async def _end_with_error(
    resp: web.StreamResponse,
    request: web.Request,
    write_lock: asyncio.Lock,
    adapter: ClientAdapter,
    message: str,
) -> None:
    """Close the client's open block and end its message with an error."""
    tail = adapter.close_open_block()
    if tail:
        async with write_lock:
            await _ensure_prepared(resp, request)
            await _write_sse(resp, tail)
    await _write_stream_error(resp, request, write_lock, adapter, 502, message)


class InterceptedToolCall:
    """Signal object: upstream started with a tool_call that matched our
    intercept set. Caller handles the call and re-invokes upstream."""
    def __init__(self, id: str, name: str, arguments: str, hallucinated: bool = False) -> None:
        self.id = id
        self.name = name
        self.arguments = arguments
        self.hallucinated = hallucinated


def _apply_structured_output_retry(
    body: dict[str, Any],
    reasoning_cfg: dict[str, Any],
    prior_content: str,
    prior_reasoning: str = "",
) -> None:
    """Append the model's plain-text draft (if any) and force StructuredOutput on the retry."""
    msgs = list(body.get("messages") or [])
    rc, vis = _split_reasoning(prior_content, prior_reasoning, reasoning_cfg)
    if vis or rc:
        asst: dict[str, Any] = {"role": "assistant", "content": vis or ""}
        if rc:
            asst["reasoning_content"] = rc
        msgs.append(asst)
    msgs.append({
        "role": "user",
        "content": "Return the final answer now by calling the `StructuredOutput` tool matching its JSON schema.",
    })
    body["messages"] = msgs
    body["tool_choice"] = {"type": "function", "function": {"name": "StructuredOutput"}}


def _structured_tool_needed(body: dict[str, Any], visible_names: set[str], already_retried: bool) -> bool:
    if already_retried or "StructuredOutput" not in visible_names:
        return False
    tc = body.get("tool_choice")
    if tc == "none":
        return False
    if isinstance(tc, dict) and (tc.get("function") or {}).get("name") == "StructuredOutput":
        return False
    return True


async def _finalize_buffered_events(
    *,
    require_text: bool,
    require_structured_tool: bool,
    flushed_buffered: bool,
    visible_buf: list[str],
    pending_events: list[dict[str, Any]],
    stats: dict[str, Any],
    adapter: ClientAdapter,
    resp: web.StreamResponse,
    request: web.Request,
    write_lock: asyncio.Lock,
) -> bool:
    """Handle buffered tail on [DONE]/EOF; returns True when flushed cleanly."""
    if not ((require_text or require_structured_tool) and not flushed_buffered):
        return flushed_buffered
    if require_text:
        vis_txt = "".join(visible_buf).strip()
        if len(vis_txt) < 30 or "no response requested" in vis_txt.lower():
            stats["retry_empty"] = True
            return False
    if require_structured_tool:
        if stats.get("finish_reason") != "length":
            tail = adapter.close_open_block()
            if tail:
                async with write_lock:
                    await _ensure_prepared(resp, request)
                    await _write_sse(resp, tail)
            stats["retry_structured_tool"] = True
            return False
        if pending_events:
            async with write_lock:
                await _ensure_prepared(resp, request)
                for ev in pending_events:
                    await _write_sse(resp, adapter.translate_openai_chunk(ev))
            pending_events.clear()
            return True
        return flushed_buffered
    if pending_events:
        async with write_lock:
            await _ensure_prepared(resp, request)
            for ev in pending_events:
                await _write_sse(resp, adapter.translate_openai_chunk(ev))
        pending_events.clear()
        return True
    return flushed_buffered


async def _run_upstream_round(
    internal_body: dict[str, Any],
    headers: dict[str, str],
    resp: web.StreamResponse,
    request: web.Request,
    adapter: ClientAdapter,
    reasoning_cfg: dict[str, Any],
    *,
    intercept_names: set[str],
    known_names: set[str],
    write_lock: asyncio.Lock,
    stats: dict[str, Any] | None = None,
    warm: bool | None = None,
    compaction: bool = False,
    require_text: bool = False,
    require_structured_tool: bool = False,
    delta_chars: int | None = None,
    conv_key: str | None = None,
    request_class: str = "",
) -> Optional[InterceptedToolCall]:
    """One upstream round-trip. Returns InterceptedToolCall if the first
    content block is an intercepted tool_call (nothing written to client);
    otherwise streams the response through to the client and returns None.

    `stats` collects llama.cpp's cache numbers (timings / usage, for the prefix
    report) and the round's text and reasoning, so an intercepted round can be
    replayed with its reasoning on the next round.
    """
    if stats is None:
        stats = {}
    upstream = llama_cfg.upstream_url()
    url = f"{upstream}/v1/chat/completions"

    # OpenAI stream SSE parser state
    buf = ""
    decided: str | None = None  # None | "intercept" | "passthrough"
    pending_events: list[dict[str, Any]] = []
    visible_buf: list[str] = []
    flushed_buffered = False
    # An intercepted call whose round is complete but for llama.cpp's usage chunk (sent after the finish chunk)
    captured: InterceptedToolCall | None = None
    # Tool-call assembly (per-call-index)
    tool_parts: dict[int, dict[str, Any]] = {}
    tool_order: list[int] = []

    adapter.reset_state(reasoning_cfg, max_tokens=xlate.output_limit(internal_body))

    # Thinking is NOT a decision signal. llama.cpp's `--reasoning-format none`
    # inlines <think>…</think> into `delta.content`, so a rule of "any content
    # ⇒ passthrough" fires on the model's first THOUGHT token — before any
    # tool call exists — and every call in that turn then goes straight to the
    # client, ToolSearch and the managed tools included, which the client has
    # never heard of. This mirror of the adapter's own ReasoningState tells
    # real output apart from thinking; it is a separate instance so the two
    # tag buffers cannot disturb each other. (`reasoning_content` needs no
    # such care — it is thinking by construction and never reaches here.)
    decide_think = xlate.ReasoningState(
        start_tag=reasoning_cfg.get("start", "<think>"),
        end_tag=reasoning_cfg.get("end", "</think>"),
        emit_thinking=True,
        enabled=reasoning_cfg.get("enabled", True),
    )

    # Mark this round as in-flight so the supervisor's idle-unload watcher
    # never tears down llama-server mid-stream; released in the `finally`.
    supervisor = await get_supervisor()
    await supervisor.begin_request()
    # One release for every exit: the returns below, and exceptions — a
    # client that disconnects mid-stream raises out of resp.write(), which
    # used to skip end_request and pin the inflight count (and with it the
    # idle-unload watcher) forever.
    try:
        async with _acquire_upstream_slot(
            internal_body,
            warm=warm,
            compaction=compaction,
            delta_chars=delta_chars,
            conv_key=conv_key,
            request_class=request_class,
        ) as release_cold:
            async with aiohttp.ClientSession(timeout=_UPSTREAM_TIMEOUT) as session:
                async with session.post(url, json=internal_body, headers=headers) as upstream_resp:
                    if upstream_resp.status != 200:
                        errtext = await upstream_resp.text()
                        log.warning("upstream %d: %s", upstream_resp.status, errtext[:500])
                        await _write_stream_error(resp, request, write_lock, adapter, upstream_resp.status, errtext)
                        return None

                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")  # a read can end inside a character
                    async for chunk in upstream_resp.content.iter_any():
                        text = decoder.decode(chunk)
                        buf += text

                        while "\n\n" in buf:
                            event_block, buf = buf.split("\n\n", 1)
                            data_line = None
                            for line in event_block.split("\n"):
                                if line.startswith("data: "):
                                    data_line = line[6:]
                                    break
                            if data_line is None:
                                continue
                            # the first real event, not llama-server's ":" ping, says the prompt is read
                            release_cold()
                            if data_line.strip() == "[DONE]":
                                # End of stream
                                if captured is not None:
                                    return captured
                                flushed_buffered = await _finalize_buffered_events(
                                    require_text=require_text,
                                    require_structured_tool=require_structured_tool,
                                    flushed_buffered=flushed_buffered,
                                    visible_buf=visible_buf,
                                    pending_events=pending_events,
                                    stats=stats,
                                    adapter=adapter,
                                    resp=resp,
                                    request=request,
                                    write_lock=write_lock,
                                )
                                if stats.get("retry_empty") or stats.get("retry_structured_tool"):
                                    return None
                                if require_text and flushed_buffered:
                                    decided = "passthrough"
                                if decided == "passthrough" or (decided is None and adapter.protocol == "anthropic"):
                                    async with write_lock:
                                        await _write_sse(resp, adapter.end_stream())
                                return None

                            try:
                                event = json.loads(data_line)
                            except json.JSONDecodeError:
                                continue
                            prefix_report.note_event(stats, event)
                            if not isinstance(event, dict):
                                continue
                            if event.get("error") and not event.get("choices") and captured is None:
                                # llama.cpp failed mid-generation: the client must not take the partial text as an answer
                                _err = event["error"]
                                _msg = str(_err.get("message") or _err) if isinstance(_err, dict) else str(_err)
                                _code = _err.get("code") if isinstance(_err, dict) else None
                                log.warning("upstream error mid-stream: %s", _msg[:500])
                                tail = adapter.close_open_block()
                                if tail:
                                    async with write_lock:
                                        await _ensure_prepared(resp, request)
                                        await _write_sse(resp, tail)
                                await _write_stream_error(resp, request, write_lock, adapter,
                                                          _code if isinstance(_code, int) else 500, _msg)
                                return None
                            _ch = event.get("choices") or []
                            if _ch and isinstance(_ch[0], dict):
                                _dl = _ch[0].get("delta") or {}
                                if isinstance(_dl.get("reasoning_content"), str):
                                    stats.setdefault("reasoning", []).append(_dl["reasoning_content"])
                                if isinstance(_dl.get("content"), str):
                                    stats.setdefault("content", []).append(_dl["content"])
                                if _ch[0].get("finish_reason"):
                                    stats["finish_reason"] = _ch[0].get("finish_reason")
                            if isinstance(event.get("usage"), dict):
                                stats["usage"] = event["usage"]
                            if captured is not None:
                                if isinstance(event.get("usage"), dict):
                                    return captured
                                continue

                            # ── Pre-decision: watch first content signal ────────
                            just_decided = False
                            if decided is None:
                                choices = event.get("choices", [])
                                if choices:
                                    delta = choices[0].get("delta", {}) or {}
                                    tcs = delta.get("tool_calls", []) or []
                                    content = delta.get("content")

                                    if tcs:
                                        # First tool_call — assemble until we know the name,
                                        # then decide intercept/passthrough.
                                        for tc in tcs:
                                            idx = tc.get("index", 0)
                                            entry = tool_parts.setdefault(idx, {
                                                "id": tc.get("id", ""),
                                                "name": "",
                                                "arguments": "",
                                            })
                                            if tc.get("id"):
                                                entry["id"] = tc["id"]
                                            fn = tc.get("function", {}) or {}
                                            if fn.get("name"):
                                                entry["name"] += fn["name"]
                                            if "arguments" in fn:
                                                entry["arguments"] += fn["arguments"] or ""
                                            if idx not in tool_order:
                                                tool_order.append(idx)

                                        first_idx = tool_order[0]
                                        first_name = tool_parts[first_idx]["name"]
                                        if first_name:
                                            if first_name in intercept_names:
                                                decided = "intercept"
                                            elif known_names and first_name not in known_names:
                                                decided = "intercept"  # hallucinated
                                            else:
                                                decided = "passthrough"
                                            just_decided = True
                                        # else still waiting for full name
                                    elif choices[0].get("finish_reason"):
                                        # without the required StructuredOutput call the round is retried at [DONE]
                                        # (_finalize_buffered_events); only a token-limit stop goes out as it is
                                        if not require_text and not (
                                                require_structured_tool and choices[0].get("finish_reason") != "length"):
                                            decided = "passthrough"
                                            just_decided = True
                                    elif content:
                                        # Only NON-BLANK text outside a think block
                                        # settles the round. llama.cpp emits a bare
                                        # "\n\n" between </think> and the first
                                        # tool_call delta; counting that as an answer
                                        # committed the round to passthrough, so every
                                        # tool call after it escaped to the client
                                        # ("No such tool available: ToolSearch").
                                        # Whitespace is not an answer — keep watching.
                                        pushed = decide_think.push(content)
                                        for k, t in pushed:
                                            if k == "text":
                                                visible_buf.append(t)
                                        if require_text:
                                            vis_len = sum(len(x.strip()) for x in visible_buf)
                                            if vis_len >= 30 and "no response requested" not in "".join(visible_buf).lower():
                                                decided = "passthrough"
                                                just_decided = True
                                        elif not require_structured_tool and any(k == "text" and t.strip() for k, t in pushed):
                                            decided = "passthrough"
                                            just_decided = True

                            if (require_text or require_structured_tool) and not flushed_buffered and decided != "intercept":
                                if decided == "passthrough":
                                    pending_events.append(event)
                                    async with write_lock:
                                        await _ensure_prepared(resp, request)
                                        for ev in pending_events:
                                            await _write_sse(resp, adapter.translate_openai_chunk(ev))
                                    pending_events.clear()
                                    flushed_buffered = True
                                    continue
                                _d = (event.get("choices") or [{}])[0].get("delta", {}) or {}
                                if not _d.get("tool_calls"):
                                    pending_events.append(event)
                                continue

                            # ── Post-decision handling ──────────────────────────
                            # If decision flipped THIS event, we already consumed the
                            # tool-call fragment in the pre-decision branch; don't
                            # re-append name/arguments below.
                            if decided is None:
                                # Still undecided ⇒ what we have so far is thinking.
                                # Write it now rather than buffering: on a long think
                                # it is the only thing the user has to look at, and it
                                # belongs to the message whichever way the round goes.
                                # If this turns out to be an intercept, the block is
                                # closed below and the next round appends to the same
                                # message.
                                #
                                # Except a tool-call fragment: undecided here means the
                                # name is still arriving in pieces, and a tool_use block
                                # opened on half a name cannot be taken back.
                                _d = (event.get("choices") or [{}])[0].get("delta", {}) or {}
                                if not _d.get("tool_calls"):
                                    async with write_lock:
                                        await _ensure_prepared(resp, request)
                                        await _write_sse(resp, adapter.translate_openai_chunk(event))
                            elif decided == "passthrough":
                                async with write_lock:
                                    await _ensure_prepared(resp, request)
                                    await _write_sse(resp, adapter.translate_openai_chunk(event))
                            elif decided == "intercept":
                                # Keep assembling the first tool_call's arguments.
                                # Skip assembly on the decision tick — already done.
                                choices = event.get("choices", [])
                                if choices:
                                    delta = choices[0].get("delta", {}) or {}
                                    if not just_decided:
                                        for tc in delta.get("tool_calls", []) or []:
                                            idx = tc.get("index", 0)
                                            if idx not in tool_parts:
                                                continue
                                            fn = tc.get("function", {}) or {}
                                            if fn.get("name"):
                                                tool_parts[idx]["name"] += fn["name"]
                                            if "arguments" in fn:
                                                tool_parts[idx]["arguments"] += fn["arguments"] or ""
                                    if choices[0].get("finish_reason"):
                                        # Stream ended — return the captured call
                                        first_idx = tool_order[0]
                                        entry = tool_parts[first_idx]
                                        # This chunk never reaches the stream state, so
                                        # any thinking block opened above would be left
                                        # without its content_block_stop.
                                        tail = adapter.close_open_block()
                                        if tail:
                                            async with write_lock:
                                                await _ensure_prepared(resp, request)
                                                await _write_sse(resp, tail)
                                        captured = InterceptedToolCall(
                                            id=entry["id"] or f"call_{uuid.uuid4().hex[:12]}",
                                            name=entry["name"],
                                            arguments=entry["arguments"],
                                            hallucinated=(entry["name"] not in intercept_names),
                                        )
                                        if isinstance(event.get("usage"), dict):
                                            return captured
                            # else decided is None: still pre-decision, keep reading
                    if captured is not None:
                        return captured
                    if not stats.get("finish_reason"):
                        # cut off: neither a finished answer nor a call to run, and the client still waits for an end
                        await _end_with_error(resp, request, write_lock, adapter, "upstream closed the stream before the end of the answer")
                        return None
                    # stream closed without [DONE]: still finish the client's message
                    flushed_buffered = await _finalize_buffered_events(
                        require_text=require_text,
                        require_structured_tool=require_structured_tool,
                        flushed_buffered=flushed_buffered,
                        visible_buf=visible_buf,
                        pending_events=pending_events,
                        stats=stats,
                        adapter=adapter,
                        resp=resp,
                        request=request,
                        write_lock=write_lock,
                    )
                    if stats.get("retry_empty") or stats.get("retry_structured_tool"):
                        return None
                    if require_text and flushed_buffered:
                        decided = "passthrough"
                    if decided == "passthrough" or (decided is None and adapter.protocol == "anthropic"):
                        async with write_lock:
                            await _write_sse(resp, adapter.end_stream())
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        if captured is not None:
            return captured  # the call is complete, only its usage chunk is missing
        err_desc = str(exc) or type(exc).__name__
        log.warning("upstream connection error: %s", err_desc)
        await _write_stream_error(resp, request, write_lock, adapter, 502, f"upstream connection failed: {err_desc}")
        return None
    finally:
        try:
            await supervisor.end_request()
        except Exception:
            pass

    # Stream ended without [DONE] — treat as passthrough complete
    return None


async def _emit_status(
    adapter: ClientAdapter,
    resp: web.StreamResponse,
    request: web.Request,
    write_lock: asyncio.Lock,
    text: str,
) -> None:
    """Write a status line (tool-call visibility) to the wire immediately."""
    await _ensure_prepared(resp, request)
    async with write_lock:
        await resp.write(adapter.emit_status(text))
        writer = getattr(resp, "_payload_writer", None)
        if writer is not None:
            try:
                await writer.drain()
            except (ConnectionResetError, ConnectionError):
                pass


# ═══════════════════════════════════════════════════════════════════════
# Streaming intercept loop
# ═══════════════════════════════════════════════════════════════════════

async def _until_client_leaves(request: web.Request, coro: Any, poll: float = 1.0) -> web.StreamResponse:
    """Await `coro`, cancelling it once the client's connection is gone.

    aiohttp does not cancel handlers on a disconnect, and a round that writes nothing (queued at the gate, reading a
    prompt, not streaming) would never notice: it kept its gate permit and a llama-server slot to the end."""
    task = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll)
            if done:
                return task.result()
            transport = request.transport
            if transport is None or transport.is_closing() is True:
                log.info("client disconnected, cancelling its request (%s %s)", request.method, request.path)
                return web.Response(status=499, reason="Client Closed Request")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _run_streaming(
    prep: dict[str, Any],
    request: web.Request,
    adapter: ClientAdapter,
) -> web.StreamResponse:
    """Execute the streaming intercept loop for one request, holding its model for every round."""
    active_model = prep["active_model"]
    try:
        supervisor = await get_supervisor()
        async with supervisor.use_model(active_model):
            return await _run_streaming_leased(prep, request, adapter)
    except ModelLoadError as exc:
        log.error("model swap failed: %s", exc, exc_info=True)
        err_msg = f"Failed to load model '{active_model}': {exc}"
        if adapter.protocol == "anthropic":
            return _anthropic_json_error(529, err_msg, error_type="overloaded_error", retry_after=5)
        return web.json_response(
            {"type": "error", "error": {"type": "model_load_error", "message": err_msg}},
            status=503,
        )


async def _run_streaming_leased(
    prep: dict[str, Any],
    request: web.Request,
    adapter: ClientAdapter,
) -> web.StreamResponse:
    """The streaming intercept loop; the caller holds the model (`use_model`)."""
    from proxy.managed_tools import is_managed, get_tool, format_visibility, run_pre_llm, run_post_llm

    body = prep["body"]
    deferred = prep["deferred"]
    managed_intercept = prep["managed_intercept"]
    auto_load = prep["auto_load"]
    reasoning_cfg = prep["reasoning_cfg"]
    active_model = prep["active_model"]
    if prep.get("defer_pending") and prep.get("defer_refresh"):
        from proxy import llama_caps
        if await llama_caps.supports_defer_loading(active_model, force=True):
            info = prep["defer_refresh"]
            # the synthetic StructuredOutput tool is newer than the snapshot, and the schema it carries is nowhere else
            extra = [t for t in body.get("tools") or []
                     if prep.get("synthetic_structured_output") and _tool_name(t) == "StructuredOutput"]
            tmp_body = {**body, "tools": [*info["tools_raw"], *extra]}
            tmp_body, new_deferred = _apply_tool_transforms(
                tmp_body, info["profile"], True, info["managed_inject"],
                sticky=info["sticky"], defer_supported=True,
            )
            body["tools"] = tmp_body.get("tools", [])
            if "tool_choice" in tmp_body:
                body["tool_choice"] = tmp_body["tool_choice"]
            deferred = new_deferred
            prep["defer_supported"] = True
        prep["defer_pending"] = False
        prep["defer_refresh"] = None

    deferred_names = {t["name"] for t in deferred}

    if adapter.protocol == "anthropic":
        limit_err = await _check_anthropic_prompt_limit(prep)
        if limit_err is not None:
            return limit_err

    resp = web.StreamResponse()
    write_lock = asyncio.Lock()
    resp._write_lock = write_lock
    heartbeat: asyncio.Task | None = None

    # Names currently exposed as callable tools
    def _fn_name(tool: dict[str, Any]) -> str:
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        return fn.get("name", "") if fn else tool.get("name", "")

    core_visible_names: set[str] = {_fn_name(t) for t in body.get("tools", [])}

    headers = {"Content-Type": "application/json"}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        heartbeat = await _start_heartbeat(resp, request, write_lock, protocol=adapter.protocol)

        # Emit the protocol's initial frame IMMEDIATELY so that any status
        # block we push between rounds isn't buffered by the client's SSE
        # parser. Anthropic: message_start. OpenAI: role:"assistant" opener.
        initial = adapter.initial_frame()
        if initial:
            await _ensure_prepared(resp, request)
            async with write_lock:
                await resp.write(initial)
                if isinstance(adapter, AnthropicAdapter):
                    lead_cb = adapter.emit_leading_compaction()
                    if lead_cb:
                        await resp.write(lead_cb)
                writer = getattr(resp, "_payload_writer", None)
                if writer is not None:
                    try:
                        await writer.drain()
                    except (ConnectionResetError, ConnectionError):
                        pass

        max_roundtrips = proxy_config.max_roundtrips()
        rounds_completed = 0
        client_gone = False
        is_compaction = bool(prep.get("is_compaction"))
        synthetic_so = bool(prep.get("synthetic_structured_output"))
        compact_retried = False
        structured_retried = False
        for _rt in range(max_roundtrips):
            rounds_completed = _rt + 1
            # Rebuild intercept set each round (tools joined core_visible_names
            # via auto_load should stop being intercepted).
            intercept_names: set[str] = set()
            if deferred:
                intercept_names.add("ToolSearch")
                intercept_names |= (deferred_names - core_visible_names)
            intercept_names |= managed_intercept
            if synthetic_so:
                intercept_names.add("StructuredOutput")

            known_names = core_visible_names | deferred_names | intercept_names

            while True:
                rep_ctx = prefix_report.begin(prep.get("conv_key"), body, _rt + 1, request.get("_rid"))
                round_stats: dict[str, Any] = {}
                try:
                    tool_call = await _run_upstream_round(
                        body, headers, resp, request, adapter, reasoning_cfg,
                        intercept_names=intercept_names,
                        known_names=known_names,
                        write_lock=write_lock,
                        stats=round_stats,
                        warm=True if _rt > 0 else _still_warm(prep),
                        compaction=is_compaction,
                        require_text=(is_compaction and _rt == 0 and not compact_retried),
                        require_structured_tool=(
                            not is_compaction
                            and _structured_tool_needed(body, core_visible_names, structured_retried)
                        ),
                        delta_chars=prep.get("delta_chars") if _rt == 0 else None,
                        conv_key=prep.get("conv_key"),
                        request_class=prep.get("request_class", ""),
                    )
                    prefix_report.finish(rep_ctx, round_stats)
                    _record_cache_reuse(prep.get("reuse_bucket"), round_stats)
                except ConnectionResetError:
                    # (aiohttp >= 3.10's ClientConnectionResetError subclasses it.)
                    # The client hung up mid-stream (agy cancels its background
                    # title call when the turn ends, for one). Leaving the `async
                    # with` already cancelled the upstream request, so llama.cpp
                    # frees the slot; nothing is left to write to.
                    log.info("client disconnected mid-stream (%s %s)", request.method, request.path)
                    client_gone = True
                    break
                finally:
                    _note_served(prep, round_stats)
                if round_stats.get("retry_empty") and is_compaction and not compact_retried:
                    compact_retried = True
                    log.warning("compaction produced empty/non-summary reply — retrying once with reinforced summary prompt")
                    body["messages"] = list(body.get("messages") or []) + [{
                        "role": "user",
                        "content": (
                            "Your previous attempt produced no summary text. Write the complete, detailed conversation "
                            "summary inside <summary>...</summary> tags right now (minimum 200 words; plain text only)."
                        ),
                    }]
                    body["temperature"] = 0.3
                    body["presence_penalty"] = 0.0
                    continue
                if round_stats.get("retry_structured_tool") and not structured_retried:
                    structured_retried = True
                    log.info("StructuredOutput offered without tool_call — forcing StructuredOutput on retry")
                    _apply_structured_output_retry(
                        body,
                        prep.get("reasoning_cfg") or {},
                        "".join(round_stats.get("content") or []),
                        "".join(round_stats.get("reasoning") or []),
                    )
                    continue
                break

            if client_gone or tool_call is None:
                break  # passthrough complete

            # ── Handle intercepted tool call ────────────────────────────
            try:
                tool_input = json.loads(tool_call.arguments) if tool_call.arguments else {}
            except json.JSONDecodeError:
                tool_input = {}

            tool_name = tool_call.name
            matched: list[dict[str, Any]] = []
            result_content: str | None = None
            status_line: str | None = None

            _rid = request.get("_rid")

            if tool_name == "StructuredOutput" and synthetic_so:
                truncated = False
                try:
                    compact_json = json.dumps(json.loads(tool_call.arguments), ensure_ascii=False)
                except (json.JSONDecodeError, TypeError):
                    compact_json = (tool_call.arguments or "").strip() or "{}"
                    truncated = round_stats.get("finish_reason") == "length"
                rs_txt, _ = _split_reasoning("".join(round_stats.get("content") or []),
                                             "".join(round_stats.get("reasoning") or []), reasoning_cfg)
                frame = adapter.emit_final_text(
                    compact_json,
                    reasoning_cfg,
                    usage=round_stats.get("usage"),
                    think_chars=len(rs_txt),
                    truncated=truncated,
                )
                async with write_lock:
                    await _ensure_prepared(resp, request)
                    if frame:
                        await _write_sse(resp, frame)
                    if adapter.protocol != "anthropic":
                        await _write_sse(resp, adapter.end_stream())
                break

            if tool_name == "ToolSearch":
                matched = await _do_tool_search(deferred, tool_input)
                q = str(tool_input.get("query", ""))
                guidance = _toolsearch_select_guidance(q, matched, core_visible_names)
                result_content = guidance or _format_functions_block(matched)
                if matched:
                    names = ", ".join(m.get("name", "") for m in matched[:5])
                    status_line = f'● ToolSearch("{q[:80]}")\n└  {len(matched)} schemas loaded: {names}'
                elif guidance:
                    status_line = f'● ToolSearch("{q[:80]}")\n└  Already available · told to call directly'
                else:
                    status_line = f'● ToolSearch("{q[:80]}")\n└  No matches'
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "tool_search",
                        "query": q,
                        "matched": [m.get("name", "") for m in matched],
                    })

            elif is_managed(tool_name):
                tool_entry = get_tool(tool_name)
                if tool_entry and tool_entry.handler:
                    try:
                        enriched = await run_pre_llm(tool_entry, tool_input)
                        summary, result_content = await tool_entry.handler(enriched)
                        result_content = await run_post_llm(tool_entry, result_content)
                    except Exception as exc:
                        summary = f"Failed: {exc}"
                        result_content = f"ERROR: {tool_name} failed: {exc}"
                    status_line = format_visibility(tool_name, tool_input, summary)
                    if _rid:
                        # Truncate bulky result bodies (e.g. web-search output)
                        # so the log entry stays compact; full body still goes
                        # back to the model.
                        preview = (result_content or "")
                        if len(preview) > 2000:
                            preview = preview[:2000] + f"…(+{len(result_content or '') - 2000} chars)"
                        request_log.append_intercept(_rid, {
                            "type": "managed_tool",
                            "name": tool_name,
                            "input": tool_input,
                            "summary": summary,
                            "result_preview": preview,
                        })

            elif auto_load and tool_name in deferred_names and tool_name not in core_visible_names:
                matched = [t for t in deferred if t["name"] == tool_name]
                result_content = (
                    f"The schema for `{tool_name}` has now been loaded:\n\n"
                    f"{_format_functions_block(matched)}\n\n"
                    f"Call the tool again using the parameter names from this schema."
                )
                status_line = f'● Loaded {tool_name}\n└  Schema delivered · awaiting retry'
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "auto_load", "name": tool_name,
                    })

            elif (not auto_load) and tool_name in deferred_names and tool_name not in core_visible_names:
                result_content = (
                    f"`{tool_name}` is currently UNLOADED in this conversation.\n\n"
                    f"Call `ToolSearch(query=\"select:{tool_name}\", max_results=5)` to load its schema, "
                    f"then call `{tool_name}` again using the parameter names from that schema."
                )
                status_line = (
                    f'● Blocked: {tool_name} (unloaded)\n'
                    f'└  Model instructed to ToolSearch first'
                )
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "blocked", "name": tool_name,
                        "reason": "unloaded",
                    })

            else:
                # Hallucination guard
                haystack_tools = [
                    {
                        "name": _fn_name(t),
                        "description": (t.get("function") or {}).get("description", ""),
                        "input_schema": (t.get("function") or {}).get("parameters", {}),
                    }
                    for t in body.get("tools", [])
                ]
                haystack = haystack_tools + deferred
                search_matches = await _do_tool_search(
                    haystack, {"query": tool_name, "max_results": 5}
                )
                if search_matches:
                    sugg = ", ".join(m.get("name", "") for m in search_matches[:5])
                    result_content = (
                        f"The tool `{tool_name}` does not exist. Did you mean one of these?\n\n"
                        f"{_format_functions_block(search_matches)}\n\n"
                        f"Call the correct tool with its exact name from the schema above."
                    )
                    status_line = f'● Unknown tool: {tool_name}\n└  Suggested: {sugg}'
                else:
                    result_content = (
                        f"The tool `{tool_name}` does not exist and no close matches were found. "
                        f"Call `ToolSearch(query=\"<keywords>\")` with keywords from the task."
                    )
                    status_line = (
                        f'● Unknown tool: {tool_name}\n'
                        f'└  No close matches · model told to ToolSearch with keywords'
                    )
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "hallucination", "name": tool_name,
                        "suggestions": [m.get("name", "") for m in search_matches],
                    })

            if result_content is None:
                await _end_with_error(resp, request, write_lock, adapter, f"the tool {tool_name} has no handler")
                break

            if status_line:
                await _emit_status(adapter, resp, request, write_lock, status_line)

            # Make the loaded tools callable from here on.
            #
            # With defer_loading support the tool is ALREADY declared — it was
            # simply not rendered — so there is nothing to append and the prefix
            # never moves. We only stop intercepting it; the model gets the
            # schema from the tool_result, which lands at the tail.
            #
            # Without it we must append to body["tools"], which shifts position 0
            # and costs one full re-prefill. _sticky_add at least keeps that to
            # once per tool per conversation rather than again on the next
            # request, when the core/deferred split is recomputed.
            if matched:
                names = {m["name"] for m in matched}
                _load_matched_tools(body, prep, names, matched)
                core_visible_names |= names

            # Append [assistant-tool_call, tool-result] to messages (OpenAI shape), the round's reasoning kept
            _rs, _ct = _split_reasoning("".join(round_stats.get("content") or []),
                                        "".join(round_stats.get("reasoning") or []), reasoning_cfg)
            body.setdefault("messages", []).extend([
                _intercepted_assistant(tool_call.id, tool_name, tool_call.arguments, _rs, _ct),
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": result_content,
                },
            ])
        else:
            # every round ended in a call of ours
            log.warning("no answer after %d tool rounds (proxy.max_roundtrips)", max_roundtrips)
            await _end_with_error(resp, request, write_lock, adapter, f"no answer after {max_roundtrips} tool rounds")
    finally:
        await _stop_heartbeat(heartbeat)

    # Streaming summary — we don't re-assemble the full text here (the
    # chunks went straight through to the client), but the intercept
    # list + round count already tells the "why was this slow / what did
    # the model do" story. The tray viewer's JSON tree is happy with a
    # tiny summary dict.
    _rid = request.get("_rid")
    if _rid:
        request_log.set_response_preview(_rid, {
            "mode": "stream",
            "rounds_completed": rounds_completed,
            "note": "streamed to client — content not re-captured here",
        })

    if client_gone:
        return resp
    if not resp.prepared:
        _apply_cors_to_stream(resp, request)
        await resp.prepare(request)
    await resp.write_eof()
    return resp


# ═══════════════════════════════════════════════════════════════════════
# Non-streaming intercept loop
# ═══════════════════════════════════════════════════════════════════════

async def _run_non_streaming(
    prep: dict[str, Any],
    request: web.Request,
    inbound_protocol: str,
) -> web.Response:
    """Execute the non-streaming intercept loop for one request, holding its model for every round."""
    try:
        supervisor = await get_supervisor()
        async with supervisor.use_model(prep["active_model"]):
            return await _run_non_streaming_leased(prep, request, inbound_protocol)
    except ModelLoadError as exc:
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(529, str(exc), error_type="overloaded_error", retry_after=5)
        return web.json_response(
            {"type": "error", "error": {"type": "model_load_error", "message": str(exc)}},
            status=503,
        )


async def _run_non_streaming_leased(
    prep: dict[str, Any],
    request: web.Request,
    inbound_protocol: str,
) -> web.Response:
    from proxy.managed_tools import is_managed, get_tool, format_visibility, run_pre_llm, run_post_llm

    if inbound_protocol == "anthropic":
        limit_err = await _check_anthropic_prompt_limit(prep)
        if limit_err is not None:
            return limit_err

    body = prep["body"]
    deferred = prep["deferred"]
    managed_intercept = prep["managed_intercept"]
    auto_load = prep["auto_load"]
    reasoning_cfg = prep["reasoning_cfg"]
    active_model = prep["active_model"]
    client_model = prep["client_model"]

    body["stream"] = False

    deferred_names = {t["name"] for t in deferred}

    def _fn_name(tool: dict[str, Any]) -> str:
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        return fn.get("name", "") if fn else tool.get("name", "")

    core_visible_names: set[str] = {_fn_name(t) for t in body.get("tools", [])}

    headers = {"Content-Type": "application/json"}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    upstream = llama_cfg.upstream_url()
    url = f"{upstream}/v1/chat/completions"

    max_roundtrips = proxy_config.max_roundtrips()
    result: dict[str, Any] = {}
    summaries: list[str] = []
    structured_retried = False
    synthetic_so = bool(prep.get("synthetic_structured_output"))
    max_tokens_int = xlate.output_limit(body)

    for _rt in range(max_roundtrips):
        rep_ctx = prefix_report.begin(prep.get("conv_key"), body, _rt + 1, request.get("_rid"))
        round_stats: dict[str, Any] = {}
        try:
            async with _acquire_upstream_slot(
                body,
                warm=True if _rt > 0 else _still_warm(prep),
                compaction=bool(prep.get("is_compaction")),
                delta_chars=prep.get("delta_chars") if _rt == 0 else None,
                conv_key=prep.get("conv_key"),
                request_class=prep.get("request_class", ""),
            ) as release_cold:
                async with aiohttp.ClientSession(timeout=_UPSTREAM_TIMEOUT) as session:
                    async with session.post(url, json=body, headers=headers) as upstream_resp:
                        release_cold()
                        if upstream_resp.status != 200:
                            errtext = await upstream_resp.text()
                            prefix_report.finish(rep_ctx, round_stats)
                            if inbound_protocol == "anthropic":
                                st, etype, emsg, ra = _anthropic_error_parts(
                                    upstream_resp.status,
                                    errtext,
                                    retry_after_hdr=upstream_resp.headers.get("Retry-After"),
                                )
                                return _anthropic_json_error(st, emsg, error_type=etype, retry_after=ra)
                            return web.json_response(
                                {"type": "error", "error": {"type": "upstream_error", "status": upstream_resp.status, "body": errtext[:500]}},
                                status=502,
                            )
                        result = await upstream_resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            err_desc = str(exc) or type(exc).__name__
            log.warning("upstream connection error (non-stream): %s", err_desc)
            prefix_report.finish(rep_ctx, round_stats)
            if inbound_protocol == "anthropic":
                return _anthropic_json_error(502, f"upstream connection failed: {err_desc}"[:500], error_type="api_error")
            return web.json_response(
                {"type": "error", "error": {"type": "upstream_error", "status": 502, "body": f"upstream connection failed: {err_desc}"[:500]}},
                status=502,
            )
        prefix_report.note_event(round_stats, result)
        prefix_report.finish(rep_ctx, round_stats)
        _record_cache_reuse(prep.get("reuse_bucket"), round_stats)

        choice = (result.get("choices") or [{}])[0]
        _note_served(prep, {**round_stats, "finish_reason": choice.get("finish_reason")})
        msg = choice.get("message", {}) or {}
        tool_calls = msg.get("tool_calls") or []
        finish = choice.get("finish_reason")

        if finish != "tool_calls" and not tool_calls:
            if (finish != "length" and _rt + 1 < max_roundtrips  # no round left to ask again: the text is the answer
                    and _structured_tool_needed(body, core_visible_names, structured_retried)):
                structured_retried = True
                log.info("non-stream StructuredOutput offered without tool_call — forcing StructuredOutput on retry")
                _apply_structured_output_retry(
                    body,
                    prep.get("reasoning_cfg") or {},
                    msg.get("content") or "",
                    msg.get("reasoning_content") or "",
                )
                continue
            break  # done

        # Same intercept sets as the streaming loop: a deferred tool that has been loaded is no longer intercepted
        intercept_names: set[str] = set()
        if deferred:
            intercept_names.add("ToolSearch")
            intercept_names |= (deferred_names - core_visible_names)
        intercept_names |= managed_intercept
        if synthetic_so:
            intercept_names.add("StructuredOutput")
        known_names = core_visible_names | deferred_names | intercept_names

        # Handle the first intercepted tool call (if any)
        handled = False
        synthetic_done = False
        for tc in tool_calls:
            fn = tc.get("function", {}) or {}
            tool_name = fn.get("name", "")
            try:
                tool_input = json.loads(fn.get("arguments", "{}") or "{}")
            except json.JSONDecodeError:
                tool_input = {}

            # Decide if we should intercept this call
            should_intercept = (
                tool_name in intercept_names
                or bool(tool_name and tool_name not in known_names)  # hallucinated
            )
            if not should_intercept:
                continue

            matched: list[dict[str, Any]] = []
            result_text: str | None = None
            _rid = request.get("_rid")

            if tool_name == "StructuredOutput" and synthetic_so:
                so_finish = "stop"
                try:
                    compact_json = json.dumps(json.loads(fn.get("arguments", "{}") or "{}"), ensure_ascii=False)
                except (json.JSONDecodeError, TypeError):
                    compact_json = (fn.get("arguments", "") or "").strip() or "{}"
                    if finish == "length":
                        so_finish = "length"
                new_msg = dict(msg)
                new_msg.pop("tool_calls", None)
                new_msg["content"] = compact_json
                choices = list(result.get("choices") or [{}])
                choices[0] = {**choice, "message": new_msg, "finish_reason": so_finish}
                result["choices"] = choices
                synthetic_done = True
                break

            if tool_name == "ToolSearch":
                matched = await _do_tool_search(deferred, tool_input)
                q = str(tool_input.get("query", ""))
                guidance = _toolsearch_select_guidance(q, matched, core_visible_names)
                result_text = guidance or _format_functions_block(matched)
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "tool_search",
                        "query": q,
                        "matched": [m.get("name", "") for m in matched],
                    })

            elif is_managed(tool_name):
                tool_entry = get_tool(tool_name)
                if tool_entry and tool_entry.handler:
                    try:
                        enriched = await run_pre_llm(tool_entry, tool_input)
                        summary, result_text = await tool_entry.handler(enriched)
                        result_text = await run_post_llm(tool_entry, result_text)
                    except Exception as exc:
                        summary = f"Failed: {exc}"
                        result_text = f"ERROR: {tool_name} failed: {exc}"
                    summaries.append(format_visibility(tool_name, tool_input, summary))
                    if _rid:
                        preview = (result_text or "")
                        if len(preview) > 2000:
                            preview = preview[:2000] + f"…(+{len(result_text or '') - 2000} chars)"
                        request_log.append_intercept(_rid, {
                            "type": "managed_tool",
                            "name": tool_name,
                            "input": tool_input,
                            "summary": summary,
                            "result_preview": preview,
                        })

            elif auto_load and tool_name in deferred_names and tool_name not in core_visible_names:
                matched = [t for t in deferred if t["name"] == tool_name]
                result_text = (
                    f"The schema for `{tool_name}` has now been loaded:\n\n"
                    f"{_format_functions_block(matched)}\n\n"
                    f"Call the tool again with the correct parameter names."
                )
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "auto_load", "name": tool_name,
                    })

            elif (not auto_load) and tool_name in deferred_names and tool_name not in core_visible_names:
                result_text = (
                    f"`{tool_name}` is currently UNLOADED. Call ToolSearch to load it."
                )
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "blocked", "name": tool_name,
                        "reason": "unloaded",
                    })

            else:
                # Hallucination guard
                haystack_tools = [
                    {
                        "name": _fn_name(t),
                        "description": (t.get("function") or {}).get("description", ""),
                        "input_schema": (t.get("function") or {}).get("parameters", {}),
                    }
                    for t in body.get("tools", [])
                ]
                haystack = haystack_tools + deferred
                search_matches = await _do_tool_search(haystack, {"query": tool_name, "max_results": 5})
                if search_matches:
                    result_text = (
                        f"The tool `{tool_name}` does not exist. Did you mean:\n\n"
                        f"{_format_functions_block(search_matches)}"
                    )
                else:
                    result_text = f"The tool `{tool_name}` does not exist."
                if _rid:
                    request_log.append_intercept(_rid, {
                        "type": "hallucination", "name": tool_name,
                        "suggestions": [m.get("name", "") for m in search_matches],
                    })

            if result_text is None:
                continue

            if matched:
                names = {m["name"] for m in matched}
                _load_matched_tools(body, prep, names, matched)
                core_visible_names |= names

            _rs, _ct = _split_reasoning(msg.get("content") if isinstance(msg.get("content"), str) else None,
                                        msg.get("reasoning_content"), reasoning_cfg)
            body.setdefault("messages", []).extend([
                _intercepted_assistant(tc.get("id", ""), tool_name, fn.get("arguments", "{}"), _rs, _ct),
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": result_text,
                },
            ])
            handled = True
            break

        if synthetic_done or not handled:
            break
    else:
        # every round ended in a call of ours: the last one is not the client's to run
        log.warning("no answer after %d tool rounds (proxy.max_roundtrips)", max_roundtrips)
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(502, f"no answer after {max_roundtrips} tool rounds", error_type="api_error")
        return web.json_response(
            {"type": "error", "error": {"type": "upstream_error", "status": 502, "body": f"no answer after {max_roundtrips} tool rounds"}},
            status=502,
        )

    # Prepend summaries to first text block (managed-tool visibility)
    if summaries:
        prefix = "\n".join(summaries) + "\n\n"
        choices = result.get("choices") or []
        if choices:
            mmsg = choices[0].get("message", {}) or {}
            content = mmsg.get("content") or ""
            if isinstance(content, str):
                mmsg["content"] = prefix + content
            choices[0]["message"] = mmsg
            result["choices"] = choices

    # Convert to client protocol
    _rid = request.get("_rid")
    if inbound_protocol == "anthropic":
        anth = xlate.openai_response_to_anthropic(
            result,
            reasoning_cfg=reasoning_cfg,
            client_model=client_model,
            max_tokens=max_tokens_int,
        )
        lead_cb = prep.get("leading_compaction")
        lead_its = prep.get("leading_iterations")
        if lead_cb is not None:
            anth["content"] = [lead_cb, *(anth.get("content") or [])]
        if lead_its:
            u = dict(anth.get("usage") or {})
            u["iterations"] = [*lead_its, {
                "type": "message",
                "input_tokens": int(u.get("input_tokens", 0) or 0),
                "output_tokens": int(u.get("output_tokens", 0) or 0),
                "cache_read_input_tokens": int(u.get("cache_read_input_tokens", 0) or 0),
                "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens", 0) or 0),
            }]
            anth["usage"] = u
        if _rid:
            request_log.set_response_preview(_rid, anth)
        return web.json_response(anth)
    elif inbound_protocol == "gemini":
        gem = xlate.openai_response_to_gemini(
            result, reasoning_cfg=reasoning_cfg, client_model=client_model, max_tokens=max_tokens_int,
        )
        if _rid:
            request_log.set_response_preview(_rid, gem)
        return web.json_response(gem)
    else:
        # OpenAI identity — rewrite `model` + populate real reasoning_tokens / length finish
        if client_model:
            result["model"] = client_model
        ch0 = (result.get("choices") or [{}])[0]
        m0 = ch0.get("message") or {}
        rs_state = xlate.ReasoningState(
            start_tag=reasoning_cfg.get("start", "<think>"),
            end_tag=reasoning_cfg.get("end", "</think>"),
            emit_thinking=True,
            enabled=reasoning_cfg.get("enabled", True),
        )
        rc0 = m0.get("reasoning_content")
        vis0 = 0
        if isinstance(m0.get("content"), str) and m0["content"]:
            for k, t in (*rs_state.push(m0["content"]), *rs_state.flush()):
                if k == "text":
                    vis0 += len(t)
        for tc0 in m0.get("tool_calls") or []:
            vis0 += len((tc0.get("function") or {}).get("arguments") or "")
        tc_count = len(rc0) if isinstance(rc0, str) and rc0 else rs_state.thinking_chars
        result = xlate.enrich_openai_usage_and_finish(
            result, tc_count, vis0, max_tokens=max_tokens_int, in_think=rs_state.in_think,
        )
        if _rid:
            request_log.set_response_preview(_rid, result)
        return web.json_response(result)


# ═══════════════════════════════════════════════════════════════════════
# Route handlers
# ═══════════════════════════════════════════════════════════════════════

def _compaction_api_enabled_for(request: web.Request) -> bool:
    prof = _match_profile(request.headers)
    if prof and "compaction_api" in prof:
        return bool(prof["compaction_api"])
    return proxy_config.compaction_api()


async def _run_compaction_summary_call(
    prep: dict[str, Any],
    instructions: str | None = None,
) -> tuple[dict[str, Any] | None, str, dict[str, int], web.Response | None]:
    """Run one single-shot summary call on the active model (used by Step 6 on-demand and threshold)."""
    summary_req = compaction_api.build_summary_internal_request(prep["body"], instructions=instructions)
    active_model = prep["active_model"]
    headers = {"Content-Type": "application/json"}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{llama_cfg.upstream_url()}/v1/chat/completions"

    try:
        supervisor = await get_supervisor()
        async with supervisor.use_model(active_model):
            async with _acquire_upstream_slot(
                summary_req,
                warm=_still_warm(prep),
                compaction=True,
                conv_key=prep.get("conv_key"),
                request_class="compaction",
            ) as release_cold:
                async with aiohttp.ClientSession(timeout=_UPSTREAM_TIMEOUT) as session:
                    async with session.post(url, json=summary_req, headers=headers) as upstream_resp:
                        release_cold()
                        if upstream_resp.status != 200:
                            errtext = await upstream_resp.text()
                            st, etype, emsg, ra = _anthropic_error_parts(
                                upstream_resp.status, errtext, upstream_resp.headers.get("Retry-After"),
                            )
                            return None, "error", {}, _anthropic_json_error(st, emsg, error_type=etype, retry_after=ra)
                        result = await upstream_resp.json()
    except ModelLoadError as exc:
        return None, "error", {}, _anthropic_json_error(
            529, f"Failed to load model '{active_model}': {exc}", error_type="overloaded_error", retry_after=5,
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return None, "error", {}, _anthropic_json_error(502, f"upstream connection failed: {exc}", error_type="api_error")

    block, stop_reason, it_usage = compaction_api.parse_summary_openai_result(
        result, reasoning_cfg=prep.get("reasoning_cfg") or {},
    )
    return block, stop_reason, it_usage, None


async def _serve_compaction_result(
    request: web.Request,
    *,
    stream: bool,
    client_model: str,
    block: dict[str, Any] | None,
    stop_reason: str,
    it_usage: dict[str, int],
) -> web.StreamResponse:
    if not stream:
        return web.json_response(compaction_api.format_on_demand_json(
            client_model=client_model, block=block, stop_reason=stop_reason, it_usage=it_usage,
        ))
    resp = web.StreamResponse()
    await _ensure_prepared(resp, request)
    for frame in compaction_api.format_compaction_sse_frames(
        client_model=client_model, block=block, stop_reason=stop_reason, it_usage=it_usage,
    ):
        await _write_sse(resp, frame)
    return resp


async def _maybe_run_threshold_compaction(
    prep: dict[str, Any],
    request: web.Request,
) -> web.StreamResponse | None:
    """Apply `compact_20260112` when prompt tokens reach the capped trigger."""
    thresh = prep.get("compaction_api_threshold")
    if not isinstance(thresh, dict):
        return None
    body = prep["body"]
    est_chars = _body_chars_hint(body) + len(json.dumps(body.get("tools") or [], ensure_ascii=False, default=str))
    if est_chars < thresh["trigger"]:
        return None
    try:
        used = await _count_prompt_tokens(body.get("messages") or [], body.get("tools"))
    except Exception:
        return None
    if used < thresh["trigger"]:
        return None

    cblock, cstop, it_usage, err_resp = await _run_compaction_summary_call(prep, instructions=thresh.get("instructions"))
    if err_resp is not None:
        return err_resp
    if cblock is None or thresh.get("pause_after_compaction"):
        return await _serve_compaction_result(
            request,
            stream=bool(body.get("stream", False)),
            client_model=prep["client_model"],
            block=cblock,
            stop_reason=cstop if cblock is None else "compaction",
            it_usage=it_usage,
        )

    msgs = list(body.get("messages") or [])
    sys_head = [msgs[0]] if (msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system") else []
    tail_user = [msgs[-1]] if (msgs and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "user") else []
    summary_msg = {"role": "user", "content": f"[Prior conversation summary]\n{cblock['content']}"}
    if tail_user:
        body["messages"] = sys_head + [
            summary_msg,
            {"role": "assistant", "content": "Understood, continuing with your request."},
            *tail_user,
        ]
    else:
        body["messages"] = sys_head + [summary_msg]
    prep["leading_compaction"] = cblock
    prep["leading_iterations"] = [it_usage]
    return None


async def handle_anthropic_messages(request: web.Request) -> web.StreamResponse:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return _anthropic_json_error(400, "Invalid JSON", error_type="invalid_request_error")
    if not isinstance(body, dict):
        return _anthropic_json_error(400, "Request body must be a JSON object", error_type="invalid_request_error")
    comp_api_on = _compaction_api_enabled_for(request)
    extra_betas = compaction_api.COMPACTION_API_BETAS if comp_api_on else frozenset()
    bad_beta = compaction_api.find_unsupported_beta(
        compaction_api.parse_anthropic_betas(request.headers), extra_supported=extra_betas,
    )
    if bad_beta:
        return _anthropic_json_error(400, f"capability_rejected: beta_header:{bad_beta}", error_type="invalid_request_error")
    on_demand_comp, comp_err = compaction_api.validate_on_demand(body, compaction_api_enabled=comp_api_on)
    if comp_err is not None:
        return _anthropic_json_error(400, comp_err, error_type="invalid_request_error")

    rid = request_log.new_request("POST", "/v1/messages",
                                  client_model=body.get("model", ""),
                                  inbound_protocol="anthropic")
    request_log.set_request_preview(rid, body)
    request["_rid"] = rid
    try:
        prep = await _prepare_internal_body(body, request, "anthropic")
        if on_demand_comp is not None:
            async def _on_demand():
                cblock, cstop, it_usage, err_resp = await _run_compaction_summary_call(
                    prep, instructions=on_demand_comp.get("instructions"),
                )
                if err_resp is not None:
                    return err_resp
                return await _serve_compaction_result(
                    request,
                    stream=bool(prep["body"].get("stream", False)),
                    client_model=prep["client_model"],
                    block=cblock,
                    stop_reason=cstop,
                    it_usage=it_usage,
                )
            resp = await _until_client_leaves(request, _on_demand())
        else:
            thresh_early = await _until_client_leaves(request, _maybe_run_threshold_compaction(prep, request))
            if thresh_early is not None:
                resp = thresh_early
            elif prep["body"].get("stream", False):
                adapter = AnthropicAdapter(
                    client_model=prep["client_model"],
                    leading_compaction=prep.get("leading_compaction"),
                    leading_iterations=prep.get("leading_iterations"),
                )
                resp = await _until_client_leaves(request, _run_streaming(prep, request, adapter))
            else:
                resp = await _until_client_leaves(request, _run_non_streaming(prep, request, "anthropic"))
        request_log.finish(rid, resp.status)
        return resp
    except web.HTTPException as exc:
        msg = exc.reason or str(exc) or f"HTTP {exc.status}"
        request_log.finish(rid, exc.status, error=msg)
        return _anthropic_json_error(exc.status, msg)
    except Exception as exc:
        request_log.finish(rid, 500, error=str(exc))
        return _anthropic_json_error(500, str(exc), error_type="api_error")


async def handle_openai_chat_completions(request: web.Request) -> web.StreamResponse:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    rid = request_log.new_request("POST", "/v1/chat/completions",
                                  client_model=body.get("model", ""),
                                  inbound_protocol="openai")
    request_log.set_request_preview(rid, body)
    request["_rid"] = rid
    try:
        prep = await _prepare_internal_body(body, request, "openai")
        if prep["body"].get("stream", False):
            adapter = OpenAIAdapter(client_model=prep["client_model"])
            resp = await _until_client_leaves(request, _run_streaming(prep, request, adapter))
        else:
            resp = await _until_client_leaves(request, _run_non_streaming(prep, request, "openai"))
        request_log.finish(rid, resp.status)
        return resp
    except Exception as exc:
        request_log.finish(rid, 500, error=str(exc))
        raise


# ── OpenAI Responses API: passthrough to llama-server ─────────────────────
#
# Codex CLI speaks only the Responses API (its Chat Completions wire was
# removed in openai/codex#10157). llama-server implements /v1/responses
# natively (ggml-org/llama.cpp#18486), so this is a forward, not a translator:
# model mapping + ensure_model + inflight gating + keepalive + reverse-mapped
# model name, with xlate.normalize_responses_request trimming the body to what
# llama.cpp accepts. The trade-off: no managed-tool injection, no ToolSearch,
# no intercept loop, no system_instruction / reminder stripping on this path —
# the client's own tool loop runs against llama.cpp directly.

def _rewrite_responses_model(obj: Any, client_model: str) -> Any:
    if isinstance(obj, dict):
        if isinstance(obj.get("model"), str):
            obj["model"] = client_model
        inner = obj.get("response")
        if isinstance(inner, dict) and isinstance(inner.get("model"), str):
            inner["model"] = client_model
    return obj


def _rewrite_responses_event(
    event: str,
    client_model: str,
    *,
    counts: dict[str, int] | None = None,
    max_output_tokens: int = 0,
) -> str:
    lines = event.split("\n")
    for i, line in enumerate(lines):
        if line.startswith("data:"):
            payload = line[5:].lstrip()
            try:
                obj = json.loads(payload)
            except (json.JSONDecodeError, ValueError):
                continue
            obj = _rewrite_responses_model(obj, client_model)
            if isinstance(obj, dict) and counts is not None:
                etype = str(obj.get("type") or "")
                if "reasoning" in etype and isinstance(obj.get("delta"), str):
                    counts["reasoning"] += len(obj["delta"])
                elif ("output_text" in etype or "function_call_arguments" in etype) and isinstance(obj.get("delta"), str):
                    counts["output"] += len(obj["delta"])
                elif etype in ("response.completed", "response.incomplete"):
                    obj = xlate.enrich_responses_usage(
                        obj, counts["reasoning"], counts["output"], max_output_tokens=max_output_tokens,
                    )
                    resp_obj = obj.get("response") if isinstance(obj.get("response"), dict) else obj
                    u = resp_obj.get("usage") if isinstance(resp_obj, dict) else None
                    if isinstance(u, dict) and u.get("input_tokens") is not None:
                        det = u.get("input_tokens_details") if isinstance(u.get("input_tokens_details"), dict) else {}
                        counts["prompt_tokens"] = int(u.get("input_tokens") or 0)
                        counts["cache_n"] = int(det.get("cached_tokens") or 0)
            lines[i] = "data: " + json.dumps(obj, ensure_ascii=False)
    return "\n".join(lines)


async def handle_openai_responses(request: web.Request) -> web.StreamResponse:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": {"message": "Invalid JSON", "type": "invalid_request_error"}},
                                 status=400)

    requested = str(body.get("model", "") or "")
    rid = request_log.new_request("POST", "/v1/responses", client_model=requested,
                                  inbound_protocol="responses")
    request_log.set_request_preview(rid, body)
    request["_rid"] = rid

    active = llama_cfg.resolve_model(requested)
    if not active:
        request_log.finish(rid, 400, error="unknown model")
        return web.json_response({"error": {"message": f"Unknown model: {requested}",
                                            "type": "invalid_request_error"}}, status=400)
    client_model = requested or active
    fwd, dropped = xlate.normalize_responses_request(
        body, active_model=active, inference_defaults=llama_cfg.inference_for(active))
    if dropped:
        log.warning("responses: dropped non-function tool type(s) %s — llama.cpp "
                    "supports function tools only", sorted(set(dropped)))

    async def _leased() -> web.StreamResponse:
        supervisor = await get_supervisor()
        async with supervisor.use_model(active):
            return await _responses_upstream(request, rid, fwd, client_model)

    try:
        resp = await _until_client_leaves(request, _leased())
        if resp.status == 499:
            request_log.finish(rid, 499, error="client disconnected")
        return resp
    except ModelLoadError as exc:
        log.error("model swap failed: %s", exc, exc_info=True)
        request_log.finish(rid, 503, error=str(exc))
        return web.json_response({"error": {"message": f"Failed to load model '{active}': {exc}",
                                            "type": "model_load_error"}}, status=503)


async def _write_responses_stream_error(
    resp: web.StreamResponse,
    request: web.Request,
    write_lock: asyncio.Lock,
    status: int,
    errtext: str,
) -> None:
    err = {
        "type": "error",
        "error": {
            "type": "upstream_error",
            "code": str(status),
            "message": errtext[:500],
            "param": None,
        },
    }
    async with write_lock:
        await _ensure_prepared(resp, request)
        await _write_sse(resp, f"event: error\ndata: {json.dumps(err)}\n\n".encode())


async def _responses_upstream(request: web.Request, rid: Any, fwd: dict[str, Any],
                              client_model: str) -> web.StreamResponse:
    """Forward one /v1/responses call; the caller holds the model (`use_model`)."""
    headers = {"Content-Type": "application/json"}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    url = f"{llama_cfg.upstream_url()}/v1/responses"
    stream = bool(fwd.get("stream"))

    resp: web.StreamResponse | None = None
    write_lock = asyncio.Lock()
    heartbeat: asyncio.Task | None = None
    supervisor = await get_supervisor()
    await supervisor.begin_request()
    reuse_bucket = _apply_cache_admission(fwd, getattr(request, "headers", None))
    try:
        if stream:
            resp = web.StreamResponse()
            heartbeat = await _start_heartbeat(resp, request, write_lock, protocol="openai")
        async with _acquire_upstream_slot(fwd) as release_cold:
            async with aiohttp.ClientSession(timeout=_UPSTREAM_TIMEOUT) as session:
                async with session.post(url, json=fwd, headers=headers) as up:
                    if up.status != 200:
                        errtext = await up.text()
                        log.warning("responses upstream %d: %s", up.status, errtext[:500])
                        request_log.finish(rid, up.status, error=errtext[:500])
                        if not stream or resp is None:
                            return web.Response(text=errtext, status=up.status,
                                                content_type=up.content_type or "application/json")
                        await _stop_heartbeat(heartbeat)
                        heartbeat = None
                        try:
                            await _write_responses_stream_error(resp, request, write_lock, up.status, errtext)
                            await resp.write_eof()
                        except ConnectionResetError:
                            pass
                        return resp
                    if not stream:
                        release_cold()
                        data = _rewrite_responses_model(await up.json(), client_model)
                        data = xlate.enrich_responses_usage(
                            data, 0, 0, max_output_tokens=int(fwd.get("max_output_tokens") or 0),
                        )
                        u = data.get("usage") if isinstance(data, dict) else None
                        if isinstance(u, dict) and u.get("input_tokens") is not None:
                            det = u.get("input_tokens_details") if isinstance(u.get("input_tokens_details"), dict) else {}
                            _record_cache_reuse(reuse_bucket, {
                                "prompt_tokens": int(u.get("input_tokens") or 0),
                                "cache_n": int(det.get("cached_tokens") or 0),
                            })
                        request_log.set_response_preview(rid, data)
                        request_log.finish(rid, 200)
                        return web.json_response(data)

                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    buf = ""
                    events = 0
                    resp_counts = {"reasoning": 0, "output": 0}
                    max_out = int(fwd.get("max_output_tokens") or 0)
                    async for chunk in up.content.iter_any():
                        buf += decoder.decode(chunk).replace("\r\n", "\n")
                        while "\n\n" in buf:
                            event, buf = buf.split("\n\n", 1)
                            if not event.strip():
                                continue
                            if any(ln.startswith("data:") for ln in event.split("\n")):
                                release_cold()  # not on llama-server's ":" ping: the prompt is still being read then
                            out = _rewrite_responses_event(
                                event, client_model, counts=resp_counts, max_output_tokens=max_out,
                            ) + "\n\n"
                            events += 1
                            async with write_lock:
                                await _write_sse(resp, out.encode("utf-8"))
                    buf += decoder.decode(b"", final=True)
                    if buf.strip():
                        async with write_lock:
                            await _write_sse(resp, (
                                _rewrite_responses_event(
                                    buf, client_model, counts=resp_counts, max_output_tokens=max_out,
                                ) + "\n\n"
                            ).encode())
                    _record_cache_reuse(reuse_bucket, resp_counts)
                    await _stop_heartbeat(heartbeat)
                    heartbeat = None
                    request_log.set_response_preview(rid, {"mode": "stream", "events": events,
                                                           "note": "passthrough from llama-server /v1/responses"})
                    request_log.finish(rid, 200)
                    await resp.write_eof()
                    return resp
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        err_desc = str(exc) or type(exc).__name__
        log.warning("responses upstream connection error: %s", err_desc)
        request_log.finish(rid, 502, error=err_desc)
        if not stream or resp is None:
            return web.json_response(
                {"error": {"message": f"upstream connection failed: {err_desc}"[:500],
                           "type": "upstream_error"}},
                status=502,
            )
        await _stop_heartbeat(heartbeat)
        heartbeat = None
        try:
            await _write_responses_stream_error(
                resp, request, write_lock, 502, f"upstream connection failed: {err_desc}"
            )
            await resp.write_eof()
        except ConnectionResetError:
            pass
        return resp
    except ConnectionResetError:
        log.info("responses client disconnected mid-stream (rid=%s)", rid)
        request_log.finish(rid, 499, error="client disconnected")
        return resp if resp is not None else web.Response(status=499)
    except Exception as exc:
        request_log.finish(rid, 500, error=str(exc))
        raise
    finally:
        await _stop_heartbeat(heartbeat)
        await supervisor.end_request()


# ── Gemini (generativelanguage v1beta) ────────────────────────────────────
#
# The model name rides in the URL. Antigravity's custom-model form
# `--model gemini-api://<anything>/models/<name>` still posts to
# GOOGLE_GEMINI_BASE_URL, with the whole `<anything>/models/<name>` as the
# model path — so the name is whatever follows the LAST "/models/".

def _gemini_model_from_path(model_path: str) -> str:
    name = model_path
    if "/models/" in name:
        name = name.rsplit("/models/", 1)[1]
    if name.startswith("models/"):
        name = name[len("models/"):]
    return name.strip("/")


async def _loaded_model() -> str:
    """The model llama-server is running now, else the last-active one, else ""."""
    try:
        sup = await get_supervisor()
        if sup.alive() and sup.active_model():
            return sup.active_model()
    except Exception:
        pass
    try:
        import llamacpp.state as llama_state
        last = llama_state.last_active_model()
        if last and last in llama_cfg.models():
            return last
    except Exception:
        pass
    return ""


async def _claude_alias_to_loaded(name: str) -> str:
    """`claude-*` names (mapped or not) → the loaded model, when
    `proxy.claude_alias_to_loaded` is on and a model is known. "" = resolve
    normally."""
    if (not name.lower().startswith("claude")
            or name in llama_cfg.models()
            or not proxy_config.claude_alias_to_loaded()):
        return ""
    return await _loaded_model()


async def _gemini_pick_model(name: str) -> str:
    """Registered or mapped names resolve normally. Anything else — agy's
    built-in `gemini-3.1-flash-lite-preview` title call, say — goes to the
    model that is ALREADY loaded (else the last-active one) rather than
    `default_model`, so a side request never forces a model swap mid-task."""
    if name in llama_cfg.models() or name in (proxy_config.model_mapping() or {}):
        return name
    return await _loaded_model() or name


def _gemini_error(status: int, message: str, code: str) -> web.Response:
    return web.json_response({"error": {"code": status, "message": message, "status": code}},
                             status=status)


async def handle_gemini_generate(request: web.Request) -> web.StreamResponse:
    """POST /v1beta/models/{model}:{generateContent|streamGenerateContent|countTokens}."""
    tail = request.match_info.get("tail", "")
    if ":" not in tail:
        log.warning("gemini: unhandled POST %s", request.path_qs)
        return _gemini_error(404, f"Unsupported path {request.path}", "NOT_FOUND")
    model_path, method = tail.rsplit(":", 1)
    if method not in ("generateContent", "streamGenerateContent", "countTokens"):
        log.warning("gemini: unhandled method %s (%s)", method, request.path_qs)
        return _gemini_error(404, f"Method {method} is not supported by telecode", "NOT_FOUND")
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return _gemini_error(400, "Invalid JSON", "INVALID_ARGUMENT")
    if not isinstance(body, dict):
        return _gemini_error(400, "Request body must be an object", "INVALID_ARGUMENT")

    client_name = _gemini_model_from_path(model_path)
    picked = await _gemini_pick_model(client_name)

    if method == "countTokens":
        gcr = body.get("generateContentRequest")
        if isinstance(gcr, dict):
            body = dict(gcr)
        body["model"] = picked
        prep = await _prepare_internal_body(body, request, "gemini")
        try:
            supervisor = await get_supervisor()
            async with supervisor.use_model(prep["active_model"]):
                count = await toks.count_tokens(prep["body"].get("messages", []))
        except ModelLoadError as exc:
            return _gemini_error(503, str(exc), "UNAVAILABLE")
        return web.json_response({"totalTokens": count})

    body["model"] = picked
    body["stream"] = method == "streamGenerateContent"
    rid = request_log.new_request("POST", request.path, client_model=client_name,
                                  inbound_protocol="gemini")
    request_log.set_request_preview(rid, body)
    request["_rid"] = rid
    try:
        prep = await _prepare_internal_body(body, request, "gemini")
        prep["client_model"] = client_name   # echoed back as modelVersion
        if body["stream"]:
            resp = await _until_client_leaves(request, _run_streaming(prep, request, GeminiAdapter(client_model=client_name)))
        else:
            resp = await _until_client_leaves(request, _run_non_streaming(prep, request, "gemini"))
        request_log.finish(rid, resp.status)
        return resp
    except Exception as exc:
        request_log.finish(rid, 500, error=str(exc))
        raise


def _gemini_models_payload() -> dict[str, Any]:
    return xlate.build_gemini_models(
        list(llama_cfg.models().keys()), proxy_config.model_mapping() or {},
        ctx_for=lambda n: llama_cfg.conversation_window(n))  # per conversation: the slots share one cache


async def handle_gemini_models(request: web.Request) -> web.Response:
    return web.json_response(_gemini_models_payload())


async def handle_gemini_model(request: web.Request) -> web.Response:
    name = _gemini_model_from_path(request.match_info.get("tail", ""))
    for m in _gemini_models_payload()["models"]:
        if m["baseModelId"] == name:
            return web.json_response(m)
    picked = await _gemini_pick_model(name)
    for m in _gemini_models_payload()["models"]:
        if m["baseModelId"] == picked:
            return web.json_response({**m, "name": f"models/{name}", "baseModelId": name})
    return _gemini_error(404, f"models/{name} is not found", "NOT_FOUND")


async def handle_gemini_unknown(request: web.Request) -> web.Response:
    """Anything else under /v1beta — logged, so a client's extra calls show up."""
    log.warning("gemini: unhandled %s %s", request.method, request.path_qs)
    return _gemini_error(404, f"{request.method} {request.path} is not implemented by telecode",
                         "NOT_FOUND")


async def handle_count_tokens(request: web.Request) -> web.Response:
    """POST /v1/messages/count_tokens — accurate via llama.cpp /tokenize."""
    inbound_protocol = "anthropic" if _is_anthropic_request(request) else "openai"
    try:
        body = await request.json()
    except json.JSONDecodeError:
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(400, "Invalid JSON", error_type="invalid_request_error")
        return web.json_response({"error": "Invalid JSON"}, status=400)
    if not isinstance(body, dict):
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(400, "Request body must be a JSON object", error_type="invalid_request_error")
        return web.json_response({"error": "Request body must be a JSON object"}, status=400)
    if inbound_protocol == "anthropic":
        extra_betas = compaction_api.COMPACTION_API_BETAS if _compaction_api_enabled_for(request) else frozenset()
        bad_beta = compaction_api.find_unsupported_beta(
            compaction_api.parse_anthropic_betas(request.headers), extra_supported=extra_betas,
        )
        if bad_beta:
            return _anthropic_json_error(400, f"capability_rejected: beta_header:{bad_beta}", error_type="invalid_request_error")

    try:
        prep = await _prepare_internal_body(body, request, inbound_protocol)
    except web.HTTPException as exc:
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(exc.status, exc.reason or str(exc) or f"HTTP {exc.status}")
        raise
    except Exception as exc:
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(500, str(exc), error_type="api_error")
        raise

    internal = prep["body"]
    active_model = prep["active_model"]

    # Ensure model is loaded so /apply-template + /tokenize use the right tokenizer
    try:
        supervisor = await get_supervisor()
        async with supervisor.use_model(active_model):
            count = await _count_prompt_tokens(internal.get("messages", []), internal.get("tools"))
    except ModelLoadError as exc:
        if inbound_protocol == "anthropic":
            return _anthropic_json_error(529, str(exc), error_type="overloaded_error", retry_after=5)
        return web.json_response(
            {"error": {"type": "model_load_error", "message": str(exc)}},
            status=503,
        )

    if inbound_protocol == "openai":
        return web.json_response({
            "object": "list",
            "data": [{"object": "token_count", "token_count": count}],
            "model": active_model,
            "usage": {
                "prompt_tokens": count,
                "completion_tokens": 0,
                "total_tokens": count,
                "prompt_tokens_details": {
                    "cached_tokens": 0,
                    "audio_tokens": 0
                },
                "completion_tokens_details": {
                    "reasoning_tokens": 0,
                    "audio_tokens": 0,
                    "accepted_prediction_tokens": 0,
                    "rejected_prediction_tokens": 0
                }
            }
        })
    else:
        return web.json_response({
            "input_tokens": count,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "thinking_tokens": 0,
            "audio_tokens": 0,
            "id_slot": 0,
            "generation_settings": {},
            "timings": {
                "prompt_n": count,
                "prompt_ms": 0,
                "prompt_per_token_ms": 0,
                "prompt_per_second": 0,
                "predicted_n": 0,
                "predicted_ms": 0,
                "predicted_per_token_ms": 0,
                "predicted_per_second": 0
            }
        })


def _is_anthropic_request(request: web.Request) -> bool:
    """Detect whether a request wants Anthropic-shape output by header sniff."""
    headers = request.headers
    if "anthropic-version" in headers:
        return True
    if "x-api-key" in headers:
        return True
    return False


def _model_ctx_info(name: str) -> tuple[int, int]:
    """Return `(served_ctx_size, conversation_window)` for a registered model or alias."""
    key = llama_cfg.resolve_model(name) or llama_cfg.default_model()
    if not key:
        return (0, 0)
    return (llama_cfg.effective_ctx_size(key), llama_cfg.conversation_window(key))


async def handle_models(request: web.Request) -> web.Response:
    """Dual-protocol /v1/models — shape chosen by header sniff."""
    registered = list(llama_cfg.models().keys())
    aliases = proxy_config.model_mapping()

    if _is_anthropic_request(request):
        openai_data = xlate.build_openai_models(registered, aliases, ctx_for=_model_ctx_info)
        return web.json_response(xlate.openai_models_to_anthropic(openai_data, aliases, ctx_for=_model_ctx_info))

    return web.json_response(xlate.build_openai_models(registered, aliases, ctx_for=_model_ctx_info))


async def handle_model_by_id(request: web.Request) -> web.Response:
    model_id = request.match_info["model_id"]
    registered = list(llama_cfg.models().keys())
    aliases = proxy_config.model_mapping()

    if _is_anthropic_request(request):
        openai_data = xlate.build_openai_models(registered, aliases, ctx_for=_model_ctx_info)
        anth = xlate.openai_models_to_anthropic(openai_data, aliases, ctx_for=_model_ctx_info)
        for m in anth.get("data", []):
            if m["id"] == model_id:
                return web.json_response(m)
        return web.json_response(
            {"type": "error", "error": {"type": "not_found_error", "message": f"model: {model_id}"}},
            status=404,
        )

    data = xlate.build_openai_models(registered, aliases, ctx_for=_model_ctx_info).get("data", [])
    for m in data:
        if m["id"] == model_id:
            return web.json_response(m)
    return web.json_response({"error": {"message": f"Model {model_id} not found", "type": "not_found"}}, status=404)


async def handle_model_load(request: web.Request) -> web.Response:
    """POST /v1/models/{model_id}/load — load (or swap to) a model."""
    model_id = request.match_info["model_id"]
    try:
        supervisor = await get_supervisor()
        resolved = await supervisor.ensure_model(model_id)
    except Exception as exc:
        return web.json_response(
            {"error": {"type": "model_load_error", "message": str(exc)}},
            status=503,
        )
    return web.json_response({
        "status": "loaded",
        "requested": model_id,
        "active_model": resolved,
        "loaded_at": supervisor.loaded_at(),
    })


async def handle_model_load_default(request: web.Request) -> web.Response:
    """POST /v1/models/load — load the configured default model."""
    try:
        supervisor = await get_supervisor()
        resolved = await supervisor.start_default()
    except Exception as exc:
        return web.json_response(
            {"error": {"type": "model_load_error", "message": str(exc)}},
            status=503,
        )
    return web.json_response({
        "status": "loaded",
        "active_model": resolved,
        "loaded_at": supervisor.loaded_at(),
    })


async def handle_model_unload(request: web.Request) -> web.Response:
    """POST /v1/models/unload — stop the active llama-server."""
    try:
        supervisor = await get_supervisor()
        was_active = supervisor.active_model()
        await supervisor.stop()
    except Exception as exc:
        return web.json_response(
            {"error": {"type": "model_unload_error", "message": str(exc)}},
            status=500,
        )
    return web.json_response({"status": "unloaded", "previous_model": was_active})


async def handle_model_status(request: web.Request) -> web.Response:
    """GET /v1/models/active — current supervisor state + served context window."""
    supervisor = await get_supervisor()
    active = supervisor.active_model()
    target = active or llama_cfg.default_model()
    served_ctx, conv_ctx = _model_ctx_info(target) if target else (0, 0)
    out: dict[str, Any] = {
        "alive": supervisor.alive(),
        "active_model": active,
        "inflight": supervisor.inflight_count(),
        "loaded_at": supervisor.loaded_at(),
        "last_used": supervisor.last_used(),
    }
    if served_ctx > 0:
        out["ctx_size"] = served_ctx
        out["n_ctx"] = served_ctx
        out["context_length"] = served_ctx
    if conv_ctx > 0:
        out["conversation_ctx"] = conv_ctx
    return web.json_response(out)


async def handle_props(request: web.Request) -> web.Response:
    """GET /props — llama.cpp-compatible server properties including served context length."""
    supervisor = await get_supervisor()
    active = supervisor.active_model()
    target = active or llama_cfg.default_model()
    served_ctx, conv_ctx = _model_ctx_info(target) if target else (0, 0)
    slots = max(1, llama_cfg.as_int((llama_cfg.model_cfg(target) if target else {}).get("parallel"), 1))
    data: dict[str, Any] = {}
    if supervisor.alive():
        upstream = llama_cfg.upstream_url()
        headers = {"Authorization": f"Bearer {llama_cfg.api_key()}"} if llama_cfg.api_key() else {}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5)) as session:
                async with session.get(f"{upstream}/props", headers=headers) as up:
                    if up.status == 200:
                        raw = await up.json()
                        if isinstance(raw, dict):
                            data = raw
        except Exception:
            pass
    dgs = dict(data.get("default_generation_settings") or {})
    if served_ctx > 0:
        dgs.setdefault("n_ctx", served_ctx)
        data["ctx_size"] = int(data.get("ctx_size") or dgs.get("n_ctx") or served_ctx)
        data["n_ctx"] = int(data.get("n_ctx") or dgs.get("n_ctx") or served_ctx)
        data["context_length"] = int(data.get("context_length") or data["ctx_size"])
    if conv_ctx > 0:
        data["conversation_ctx"] = conv_ctx
    data["default_generation_settings"] = dgs
    data.setdefault("total_slots", slots)
    if target:
        data.setdefault("model", target)
    return web.json_response(data)


async def handle_embeddings(request: web.Request) -> web.Response:
    """POST /v1/embeddings — forward to llama.cpp unchanged."""
    body = await request.read()
    upstream = llama_cfg.upstream_url()

    headers = {}
    for h in ("content-type", "authorization"):
        if h in request.headers:
            headers[h] = request.headers[h]
    headers.setdefault("content-type", "application/json")

    async with aiohttp.ClientSession() as session:
        async with session.post(f"{upstream}/v1/embeddings", data=body, headers=headers) as up:
            out = await up.read()
            return web.Response(body=out, status=up.status, content_type=up.content_type)


async def handle_health(request: web.Request) -> web.Response:
    """Forward /health to llama.cpp for clients that probe it."""
    upstream = llama_cfg.upstream_url()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{upstream}/health", timeout=aiohttp.ClientTimeout(total=5)) as up:
                out = await up.read()
                return web.Response(body=out, status=up.status, content_type=up.content_type)
    except Exception as exc:
        return web.json_response({"status": "error", "message": str(exc)}, status=503)


@asynccontextmanager
async def _maybe_lease_model(request: web.Request):
    """Hold a supervisor `use_model` lease on omni/realtime routes when llama.cpp supervision is active."""
    if not llama_cfg.enabled():
        yield
        return
    sup = await get_supervisor()
    target = str(request.query.get("model") or "").strip()
    if not target:
        active = sup.active_model() if sup else ""
        if active and llama_cfg.is_omni_model(active):
            target = active
        else:
            # Prefer a configured omni model when hitting omni/realtime routes without `?model=`
            omni_models = [k for k in llama_cfg.models() if llama_cfg.is_omni_model(k)]
            target = active or (omni_models[0] if omni_models else (llama_cfg.default_model() or ""))
    if sup and target:
        async with sup.use_model(target):
            yield
    else:
        yield


async def _proxy_ws(request: web.Request, upstream_path: str) -> web.StreamResponse:
    """Bidirectional WebSocket passthrough (OpenAI `/v1/realtime` and OpenBMB omni `/backend`)."""
    client_ws = web.WebSocketResponse()
    await client_ws.prepare(request)

    base = llama_cfg.upstream_url()
    qs = f"?{request.query_string}" if request.query_string else ""
    ws_url = base.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + upstream_path + qs
    headers = {}
    api_key = llama_cfg.api_key()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with _maybe_lease_model(request):
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(ws_url, headers=headers) as up_ws:
                    async def c2u():
                        async for msg in client_ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await up_ws.send_str(msg.data)
                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                await up_ws.send_bytes(msg.data)
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                await up_ws.close()
                                break

                    async def u2c():
                        async for msg in up_ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await client_ws.send_str(msg.data)
                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                await client_ws.send_bytes(msg.data)
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                await client_ws.close()
                                break

                    t1 = asyncio.create_task(c2u())
                    t2 = asyncio.create_task(u2c())
                    done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    for t in done:
                        t.exception()
    except Exception as exc:
        if not client_ws.closed:
            await client_ws.close(code=1011, message=str(exc).encode("utf-8", "replace")[:120])
    return client_ws


async def handle_ws_realtime(request: web.Request) -> web.StreamResponse:
    return await _proxy_ws(request, "/v1/realtime")


async def handle_ws_omni_backend(request: web.Request) -> web.StreamResponse:
    return await _proxy_ws(request, "/backend")


async def handle_omni_stream_proxy(request: web.Request) -> web.StreamResponse:
    """Forward `/v1/stream/{tail}` or `/sessions/{session_id}/close` to `llama-omni-server` (supports SSE)."""
    upstream = llama_cfg.upstream_url()
    target = f"{upstream}{request.path_qs}"
    headers = {}
    for h in ("content-type", "authorization"):
        if h in request.headers:
            headers[h] = request.headers[h]
    body = await request.read() if request.method in ("POST", "PUT", "PATCH") else None

    timeout = aiohttp.ClientTimeout(total=300)
    async with _maybe_lease_model(request):
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(request.method, target, data=body, headers=headers) as up:
                ctype = (up.content_type or "").lower()
                if "text/event-stream" in ctype:
                    resp = web.StreamResponse(status=up.status, headers={"Content-Type": "text/event-stream"})
                    await resp.prepare(request)
                    async for chunk in up.content.iter_any():
                        await resp.write(chunk)
                    await resp.write_eof()
                    return resp
                out = await up.read()
                return web.Response(body=out, status=up.status, content_type=up.content_type)


async def handle_ui(request: web.Request) -> web.FileResponse:
    """Serve the new Telecode UI."""
    path = Path(__file__).parent / "static" / "telecode.html"
    if not path.exists():
        # Fallback to legacy if new UI doesn't exist yet
        path = Path(__file__).parent / "static" / "index.html"
    return web.FileResponse(path)


def _redirect_to(target: str):
    async def _handler(request: web.Request) -> web.Response:
        qs = request.query_string
        raise web.HTTPMovedPermanently(target + (f"?{qs}" if qs else ""))
    return _handler


_SHARED_STATIC = Path(__file__).parent / "static" / "shared"


async def handle_shared_static(request: web.Request) -> web.StreamResponse:
    """Assets shared by /team, /tasks and /design (the app navbar)."""
    rel = request.match_info["path"]
    target = (_SHARED_STATIC / rel).resolve()
    if not rel or ".." in rel.split("/") or not target.is_file() or _SHARED_STATIC.resolve() not in target.parents:
        raise web.HTTPNotFound()
    return web.FileResponse(target, headers={"Cache-Control": "no-cache"})


async def handle_legacy_ui(request: web.Request) -> web.FileResponse:
    """Serve the legacy session management UI."""
    path = Path(__file__).parent / "static" / "index.html"
    return web.FileResponse(path)


async def handle_lab_ui(request: web.Request) -> web.FileResponse:
    """Serve the Model Lab & Live Weight Editor web UI."""
    path = Path(__file__).parent / "static" / "lab.html"
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})


# ═══════════════════════════════════════════════════════════════════════
# App factory
# ═══════════════════════════════════════════════════════════════════════

def _header_log_path() -> Path:
    """Resolve data/logs/request_headers.log next to telecode.log."""
    import os
    try:
        from config import _settings_dir  # type: ignore[attr-defined]
        base = _settings_dir()
    except Exception:
        base = Path(os.getcwd())
    d = base / "data" / "logs"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d / "request_headers.log"


# Headers worth redacting so we never write credentials to disk.
_REDACT_HEADERS = {"authorization", "x-api-key"}


@web.middleware
async def header_log_middleware(request: web.Request, handler):
    """Diagnostic: append every request's method/path/headers as one JSON line
    to data/logs/request_headers.log. Captures the full `anthropic-beta` set
    (and the `?beta=true` query) that the body dumps in request_log don't show.
    Secrets are redacted. Best-effort — never blocks the request on failure."""
    try:
        hdrs = {}
        for k, v in request.headers.items():
            lk = k.lower()
            hdrs[lk] = "<redacted>" if lk in _REDACT_HEADERS else v
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "method": request.method,
            "path": request.path_qs,  # includes ?beta=true
            "headers": hdrs,
        }
        with open(_header_log_path(), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return await handler(request)


@web.middleware
async def cors_middleware(request: web.Request, handler):
    origins = proxy_config.cors_origins()
    origin = request.headers.get("Origin", "")
    allowed = origins and ("*" in origins or origin in origins)

    if request.method == "OPTIONS":
        resp = web.Response(status=204)
        if allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin or "*"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = request.headers.get(
                "Access-Control-Request-Headers", "*"
            )
            resp.headers["Access-Control-Allow-Private-Network"] = "true"
            resp.headers["Access-Control-Max-Age"] = "86400"
        return resp

    resp = await handler(request)
    if allowed:
        resp.headers["Access-Control-Allow-Origin"] = origin or "*"
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
    return resp


def create_app() -> web.Application:
    app = web.Application(middlewares=[header_log_middleware, cors_middleware],
                          client_max_size=proxy_config.max_request_mb() * 1024 * 1024)

    protocols = set(proxy_config.protocols())

    if "anthropic" in protocols:
        app.router.add_post("/v1/messages/count_tokens", handle_count_tokens)
        app.router.add_post("/v1/messages", handle_anthropic_messages)

    if "openai" in protocols:
        app.router.add_post("/v1/chat/completions", handle_openai_chat_completions)
        app.router.add_post("/v1/responses", handle_openai_responses)

    if "gemini" in protocols:
        app.router.add_get("/v1beta/models", handle_gemini_models)
        app.router.add_get("/v1beta/models/{tail:.+}", handle_gemini_model)
        app.router.add_post("/v1beta/models/{tail:.+}", handle_gemini_generate)
        app.router.add_route("*", "/v1beta/{tail:.*}", handle_gemini_unknown)

    # /v1/models routes are shared — shape chosen by header sniff
    app.router.add_get("/v1/models", handle_models)
    app.router.add_get("/v1/models/active", handle_model_status)
    app.router.add_post("/v1/models/load", handle_model_load_default)
    app.router.add_post("/v1/models/unload", handle_model_unload)
    app.router.add_post("/v1/models/{model_id}/load", handle_model_load)
    app.router.add_get("/v1/models/{model_id}", handle_model_by_id)

    # Embeddings, props, health + WebSocket /v1/realtime & omni stream passthrough
    app.router.add_post("/v1/embeddings", handle_embeddings)
    app.router.add_get("/props", handle_props)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/v1/realtime", handle_ws_realtime)
    app.router.add_get("/backend", handle_ws_omni_backend)
    app.router.add_get("/v1/omni/ws", handle_ws_omni_backend)
    app.router.add_route("*", "/v1/stream/{tail:.+}", handle_omni_stream_proxy)
    app.router.add_post("/sessions/{session_id}/close", handle_omni_stream_proxy)
    # Clean URLs for the three apps; the old ones redirect so bookmarks keep working.
    app.router.add_get("/team", handle_ui)
    app.router.add_get("/tasks", handle_legacy_ui)
    app.router.add_get("/lab", handle_lab_ui)
    app.router.add_get("/telelab", handle_lab_ui)
    app.router.add_get("/ui", _redirect_to("/team"))
    app.router.add_get("/shared/{path:.*}", handle_shared_static)

    # Session and Task Management (pythonmagic-style)
    api_sessions.register_routes(app)
    api_tasks.register_routes(app)
    api_agents.register_routes(app)
    api_jobs.register_routes(app)
    api_skills.register_routes(app)
    api_runs.register_routes(app)
    api_events.register_routes(app)
    api_triggers.register_routes(app)
    api_approvals.register_routes(app)
    api_telemetry.register_routes(app)       # P5: OTLP receiver (loopback only) + dashboards
    api_continue.register_routes(app)        # P5: cross-engine continue
    api_lab.register_routes(app)             # Live Weights, MoE/QSA Diagnostics & GGUF Lab
    api_design.register_routes(app)
    api_design_export.register_routes(app)
    api_design_systems.register_routes(app)
    api_design_editor.register_routes(app)
    api_design_agents.register_routes(app)

    app.router.add_get("/ui/legacy", _redirect_to("/tasks"))
    app.on_cleanup.append(_stop_design_services)
    app.on_cleanup.append(_stop_trigger_scheduler)
    app.on_cleanup.append(_flush_conv_state)

    return app


async def start_proxy_background() -> web.AppRunner | None:
    """Start proxy as a background task (non-blocking)."""
    if not proxy_config.enabled():
        return None

    request_log.clear()
    removed = request_log.clear_disk_dumps()
    if removed:
        log.info("cleared %d previous request dump(s) on startup", removed)

    port = proxy_config.proxy_port()
    app = create_app()
    runner = web.AppRunner(app)
    await runner.setup()
    host = proxy_config.proxy_host()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info("proxy listening on %s:%d — protocols=%s", host, port, proxy_config.protocols())

    # The one scheduler (triggers: schedules, webhooks' bookkeeping, file watch,
    # HEARTBEAT.md compile). Replaces the routine manager and the heartbeat loop.
    try:
        from services.triggers import scheduler as trigger_scheduler
        trigger_scheduler.start()
    except Exception:
        log.exception("trigger scheduler: failed to start")

    # P4 agent memory: one-time layout migration + reflection results → approvals.
    try:
        from services.memory import reflection as memory_reflection
        memory_reflection.start()
    except Exception:
        log.exception("memory reflection: failed to start")

    # TeleDesign preview origin: a second site on design.preview_port serving
    # generated pages cross-origin from this API (docs/teledesign-contract.md §5).
    try:
        from services.design import preview as design_preview
        await design_preview.start_background()
    except Exception:
        log.exception("design preview: failed to start")

    return runner


async def _flush_conv_state(_app: web.Application) -> None:
    conv_state.STORE.save(force=True)  # the last changes may still wait behind the write throttle


async def _stop_trigger_scheduler(_app: web.Application) -> None:
    try:
        from services.triggers import scheduler as trigger_scheduler
        trigger_scheduler.stop()
    except Exception:
        log.exception("trigger scheduler: failed to stop")


async def _stop_design_services(_app: web.Application) -> None:
    """Tear down TeleDesign's preview site and shared headless browser."""
    try:
        from services.design import preview as design_preview
        await design_preview.stop()
    except Exception:
        log.exception("design preview: failed to stop")
    try:
        from services.design import render as design_render
        shutdown = getattr(design_render, "stop", None) or getattr(design_render, "shutdown", None)
        if shutdown:
            res = shutdown()  # render.stop() is sync; tolerate an async variant
            if asyncio.iscoroutine(res):
                await res
    except Exception:
        log.exception("design render: failed to stop")
