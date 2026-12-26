"""Step 6: Anthropic Compaction API (`compact-2026-09-04`, `compact_20260112`, `thinking-binding-controls-2026-08-01`).

Opt-in behind `proxy.compaction_api` (default OFF). Supports:
- On-demand compaction (`top-level compaction: {type: 'summarize', instructions?}`)
- Threshold compaction (`context_management.edits`: `compact_20260112`, min 50k, default 150k capped below window)
- Inbound `{type: 'compaction', content, signature}` validation (HMAC-SHA256 + content digest) and history reset
- `thinking.block_binding.prefix_mismatch_behavior` accepted and harmlessly ignored
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("telecode.proxy.compaction_api")

COMPACTION_API_BETAS: frozenset[str] = frozenset({
    "compact-2026-09-04",
    "compact-2026-01-12",
    "thinking-binding-controls-2026-08-01",
})

SUPPORTED_ANTHROPIC_BETAS: frozenset[str] = frozenset({
    "claude-code-20250219",
    "interleaved-thinking-2025-05-14",
    "context-management-2025-06-27",
    "mid-conversation-tool-changes-2026-07-01",
    "thinking-token-count-2026-05-13",
    "effort-2025-11-24",
    "thinking-display-updates-2026-08-18",
    "fallback-credit-2026-06-01",
    "fine-grained-tool-streaming-2025-05-14",
    "prompt-caching-2024-07-31",
    "token-efficient-tools-2025-02-19",
    "advanced-tool-use-2025-11-20",
    "structured-outputs-2025-11-13",
    "output-128k-2025-02-19",
    "max-tokens-3-5-sonnet-2024-07-15",
    "extended-cache-ttl-2025-04-11",
    "pdfs-2024-09-25",
    "computer-use-2025-01-24",
    "mcp-client-2025-04-04",
    "files-api-2025-04-14",
    "fast-mode-2026-02-01",
})


def parse_anthropic_betas(headers: Any) -> list[str]:
    """Return ordered list of `anthropic-beta` header tokens (case-preserved)."""
    if not headers:
        return []
    vals: list[str] = []
    if hasattr(headers, "getall"):
        vals = [str(v) for v in headers.getall("anthropic-beta", [])]
    elif hasattr(headers, "get"):
        v = headers.get("anthropic-beta")
        if v is None and hasattr(headers, "items"):
            for k, hv in headers.items():
                if isinstance(k, str) and k.lower() == "anthropic-beta":
                    vals.append(str(hv))
        elif v is not None:
            vals = [str(v)]
    out: list[str] = []
    for raw in vals:
        for tok in raw.split(","):
            t = tok.strip()
            if t:
                out.append(t)
    return out


def find_unsupported_beta(
    betas: list[str],
    *,
    extra_supported: frozenset[str] = frozenset(),
) -> str | None:
    """Return the first unsupported beta tag, or None if every tag is accepted."""
    allowed = SUPPORTED_ANTHROPIC_BETAS | extra_supported
    for b in betas:
        if b not in allowed:
            return b
    return None

MAX_INSTRUCTIONS_CHARS = 16384
DEFAULT_SUMMARY_PROMPT = (
    "Create a thorough, concise conversation summary covering user goals, key facts, "
    "decisions, file paths, and tool results needed to continue seamlessly. Output plain text only."
)

_SECRET_CACHE: bytes | None = None


def _secret_path() -> Path:
    import config as app_config
    try:
        base = Path(app_config._settings_dir())
    except Exception:
        base = Path.cwd()
    return base / "data" / "compaction_secret.key"


def _hmac_secret() -> bytes:
    global _SECRET_CACHE
    if _SECRET_CACHE is not None:
        return _SECRET_CACHE
    p = _secret_path()
    try:
        if p.is_file():
            raw = p.read_bytes()
            if len(raw) >= 16:
                _SECRET_CACHE = raw
                return _SECRET_CACHE
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(32)
        p.write_bytes(raw)
        _SECRET_CACHE = raw
        return _SECRET_CACHE
    except Exception:
        _SECRET_CACHE = hashlib.sha256(f"{os.getpid()}-telecode-compaction".encode()).digest()
        return _SECRET_CACHE


def sign_content(content: str) -> str:
    """Create HMAC-SHA256 signature binding both integrity and exact content digest."""
    chash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    mac = hmac.new(_hmac_secret(), chash.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1.{chash}.{mac}"


def verify_signature(content: str, sig: Any) -> str | None:
    """Return None if valid, else `compaction_signature_invalid` or `compaction_content_mismatch`."""
    if not isinstance(sig, str) or not sig.startswith("v1.") or sig.count(".") != 2:
        return "compaction_signature_invalid"
    _, chash, mac = sig.split(".", 2)
    if len(chash) != 16 or len(mac) != 64:
        return "compaction_signature_invalid"
    expected_mac = hmac.new(_hmac_secret(), chash.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mac, expected_mac):
        return "compaction_signature_invalid"
    actual_chash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    if not hmac.compare_digest(chash, actual_chash):
        return "compaction_content_mismatch"
    return None


def process_inbound_compaction_blocks(body: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Validate and apply any `{type: 'compaction'}` blocks in Anthropic `messages`.

    Returns `(possibly_rewritten_body, error_code_or_none)`.
    - Non-assistant role or compaction block after real assistant blocks -> `compaction_block_misplaced`
    - `content: null` -> ignored and stripped cleanly
    - Bad HMAC -> `compaction_signature_invalid`
    - Valid HMAC for different text -> `compaction_content_mismatch`
    - Valid block -> drop everything before the last valid block, render its summary first, keep rest intact.
    """
    msgs = body.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return body, None

    last_idx = -1
    last_text = ""
    has_null_only = False
    cleaned_msgs: list[dict[str, Any]] = []

    for idx, msg in enumerate(msgs):
        if not isinstance(msg, dict):
            cleaned_msgs.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            cleaned_msgs.append(msg)
            continue

        comp_positions = [i for i, b in enumerate(content) if isinstance(b, dict) and b.get("type") == "compaction"]
        if not comp_positions:
            cleaned_msgs.append(msg)
            continue

        if msg.get("role") != "assistant":
            return body, "compaction_block_misplaced"

        new_blocks: list[dict[str, Any]] = []
        saw_non_compaction_content = False
        for bi, blk in enumerate(content):
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype != "compaction":
                if btype not in ("thinking", "redacted_thinking"):
                    saw_non_compaction_content = True
                new_blocks.append(blk)
                continue
            if saw_non_compaction_content:
                return body, "compaction_block_misplaced"
            cval = blk.get("content")
            if cval is None:
                has_null_only = True
                continue
            if not isinstance(cval, str):
                return body, "compaction_content_mismatch"
            err = verify_signature(cval, blk.get("signature"))
            if err is not None:
                return body, err
            last_idx = idx
            last_text = cval
            new_blocks.append({"type": "text", "text": f"[Compacted conversation summary]\n{cval}"})

        if new_blocks:
            cleaned_msgs.append({**msg, "content": new_blocks})
        elif not has_null_only:
            cleaned_msgs.append({**msg, "content": ""})

    if last_idx >= 0:
        # Locate corresponding cleaned position of last_idx
        dropped_prefix = len(msgs) - len(cleaned_msgs)
        keep_from = max(0, last_idx - dropped_prefix)
        tail = cleaned_msgs[keep_from:]
        # Ensure Anthropic alternating starts with user role cleanly by anchoring the summary as user context
        # followed by assistant ack if tail[0] was assistant containing ONLY the summary text.
        if tail and isinstance(tail[0], dict) and tail[0].get("role") == "assistant":
            first_c = tail[0].get("content")
            rest = tail[1:]
            tail = [
                {"role": "user", "content": f"[Prior conversation summary]\n{last_text}"},
                {"role": "assistant", "content": first_c if isinstance(first_c, list) and len(first_c) > 1 else "Understood, continuing from the summary."},
                *rest,
            ]
        return {**body, "messages": tail}, None

    if has_null_only:
        return {**body, "messages": [m for m in cleaned_msgs if m.get("content") not in ("", [])]}, None
    return body, None


def validate_on_demand(
    body: dict[str, Any],
    *,
    compaction_api_enabled: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate top-level `compaction` directive on `/v1/messages`."""
    comp = body.get("compaction")
    if comp is None:
        return None, None
    if not compaction_api_enabled:
        return None, "capability_rejected: beta_header:compact-2026-09-04"
    if not isinstance(comp, dict) or comp.get("type") != "summarize":
        return None, "compaction.type must be 'summarize'"
    if body.get("context_management") is not None:
        return None, "compaction cannot be combined with context_management"
    if body.get("stop_sequences"):
        return None, "compaction cannot be combined with stop_sequences"
    oc = body.get("output_config")
    if (isinstance(oc, dict) and oc.get("format")) or body.get("response_format") or body.get("grammar"):
        return None, "compaction cannot be combined with an output format"
    tc = body.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") in ("tool", "any"):
        return None, "compaction cannot be combined with forced tool_choice"
    inst = comp.get("instructions")
    if inst is not None:
        if not isinstance(inst, str) or len(inst) > MAX_INSTRUCTIONS_CHARS:
            return None, f"compaction.instructions must be a string <= {MAX_INSTRUCTIONS_CHARS} chars"
    msgs = body.get("messages") or []
    has_msg = any(isinstance(m, dict) and m.get("content") not in (None, "", []) for m in msgs)
    if not has_msg:
        return None, "compaction_nothing_to_summarize"
    return comp, None


def parse_threshold_edit(
    body: dict[str, Any],
    *,
    conv_window: int,
    compaction_api_enabled: bool,
) -> dict[str, Any] | None:
    """Parse `compact_20260112` edit from `context_management.edits` when `compaction_api` is ON."""
    if not compaction_api_enabled:
        return None
    cm = body.get("context_management")
    if not isinstance(cm, dict):
        return None
    for ed in cm.get("edits") or []:
        if not isinstance(ed, dict) or ed.get("type") != "compact_20260112":
            continue
        trig = ed.get("trigger")
        val = 150000
        if isinstance(trig, dict):
            try:
                val = int(trig.get("value", 150000))
            except (TypeError, ValueError):
                val = 150000
        elif isinstance(trig, int):
            val = trig
        val = max(50000, val)
        if conv_window > 0 and val >= conv_window:
            capped = max(50000, min(val, conv_window - max(4096, conv_window // 10)))
            log.info("compact_20260112: trigger %d >= window %d — capped to %d", val, conv_window, capped)
            val = capped
        inst = ed.get("instructions")
        if isinstance(inst, str) and len(inst) > MAX_INSTRUCTIONS_CHARS:
            inst = inst[:MAX_INSTRUCTIONS_CHARS]
        return {
            "trigger": val,
            "instructions": inst if isinstance(inst, str) and inst.strip() else None,
            "pause_after_compaction": bool(ed.get("pause_after_compaction", False)),
        }
    return None


def build_summary_internal_request(
    internal: dict[str, Any],
    instructions: str | None = None,
) -> dict[str, Any]:
    """Create the single-shot non-tool summarization request keeping the existing system/tools prefix."""
    prompt_text = instructions.strip() if isinstance(instructions, str) and instructions.strip() else DEFAULT_SUMMARY_PROMPT
    msgs = list(internal.get("messages") or [])
    msgs.append({"role": "user", "content": prompt_text})
    req = {
        **internal,
        "messages": msgs,
        "stream": False,
        "cache_prompt": True,
        "cache_save": False,
    }
    if req.get("tools"):
        req["tool_choice"] = "none"
    return req


def parse_summary_openai_result(
    result: dict[str, Any],
    *,
    reasoning_cfg: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str, dict[str, int]]:
    """Extract `(compaction_block | None, stop_reason, iteration_usage)` from OpenAI response."""
    from proxy import translate as xlate

    choice = (result.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    raw_finish = str(choice.get("finish_reason") or "stop")
    tcs = msg.get("tool_calls") or []
    raw_content = str(msg.get("content") or "")

    # Strip <think>...</think> when reasoning mode is inlined
    rc_cfg = reasoning_cfg or {}
    rs = xlate.ReasoningState(
        start_tag=rc_cfg.get("start", "<think>"),
        end_tag=rc_cfg.get("end", "</think>"),
        emit_thinking=True,
        enabled=rc_cfg.get("enabled", True),
    )
    visible = "".join(t for k, t in (*rs.push(raw_content), *rs.flush()) if k == "text").strip()

    usage = result.get("usage") or {}
    pd = usage.get("prompt_tokens_details") or {}
    prompt_tot = int(usage.get("prompt_tokens", 0) or 0)
    cached = int(pd.get("cached_tokens", 0) or 0)
    comp_tot = int(usage.get("completion_tokens", 0) or 0)
    it_usage = {
        "type": "compaction",
        "input_tokens": max(0, prompt_tot - cached),
        "output_tokens": comp_tot,
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
    }

    if raw_finish == "stop" and not tcs and visible:
        block = {"type": "compaction", "content": visible, "signature": sign_content(visible)}
        return block, "compaction", it_usage

    true_stop = {
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "stop_sequence",
    }.get(raw_finish, "end_turn")
    return None, true_stop, it_usage


def format_on_demand_json(
    *,
    client_model: str,
    block: dict[str, Any] | None,
    stop_reason: str,
    it_usage: dict[str, int],
) -> dict[str, Any]:
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": client_model or "unknown",
        "content": [block] if block is not None else [],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "iterations": [it_usage],
        },
    }


def format_compaction_sse_frames(
    *,
    client_model: str,
    block: dict[str, Any] | None,
    stop_reason: str,
    it_usage: dict[str, int],
) -> list[bytes]:
    """Build Anthropic SSE stream for compaction response: whole block in start, zero deltas."""
    msg_id = f"msg_{uuid.uuid4().hex[:24]}"
    frames: list[bytes] = [
        _sse("message_start", {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": client_model or "unknown",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        })
    ]
    if block is not None:
        frames.append(_sse("content_block_start", {
            "type": "content_block_start",
            "index": 0,
            "content_block": block,
        }))
        frames.append(_sse("content_block_stop", {"type": "content_block_stop", "index": 0}))
    frames.append(_sse("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "iterations": [it_usage],
        },
    }))
    frames.append(_sse("message_stop", {"type": "message_stop"}))
    return frames


def _sse(ev: str, payload: dict[str, Any]) -> bytes:
    return f"event: {ev}\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
