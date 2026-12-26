"""Anthropic Context Editing (`context-management-2025-06-27` / `proxy.context_clear`).

Supports client-sent `context_management.edits` (`clear_tool_uses_20250919`,
`clear_thinking_20251015`) and the proxy's own monotonic 70%-window forward
clearing (`proxy.context_clear`, default OFF). Scoped strictly to Anthropic
requests (`not is_compaction`); leaves Codex, Gemini, and OpenAI untouched.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger("telecode.proxy.context_edit")

CONTEXT_MANAGEMENT_BETA = "context-management-2025-06-27"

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


def find_unsupported_beta(betas: list[str]) -> str | None:
    """Return the first unsupported beta tag, or None if every tag is accepted."""
    for b in betas:
        if b not in SUPPORTED_ANTHROPIC_BETAS:
            return b
    return None


def _cleared_result_placeholder(tool_name: str) -> str:
    name = tool_name or "tool"
    return f"[Old tool result for {name} cleared to save context; call {name} again if needed.]"


def _cleared_input_json() -> str:
    return '{"_cleared":true}'


def _parse_clear_thinking(edits: list[dict[str, Any]]) -> int | None:
    """Return number of recent assistant turns to keep thinking for, or None for 'all'."""
    for ed in edits:
        if ed.get("type") != "clear_thinking_20251015":
            continue
        keep = ed.get("keep")
        if keep == "all" or keep is None:
            return None
        if isinstance(keep, dict) and keep.get("type") == "thinking_turns":
            try:
                return max(0, int(keep.get("value", 1)))
            except (TypeError, ValueError):
                return 1
        if isinstance(keep, int):
            return max(0, keep)
    return None


def _parse_clear_tool_uses(edits: list[dict[str, Any]]) -> dict[str, Any] | None:
    for ed in edits:
        if isinstance(ed, dict) and ed.get("type") == "clear_tool_uses_20250919":
            return ed
    return None


def _extract_keep_count(spec: Any, default: int = 3) -> int:
    if isinstance(spec, int):
        return max(1, spec)
    if isinstance(spec, dict):
        try:
            return max(1, int(spec.get("value", default)))
        except (TypeError, ValueError):
            return default
    return default


def _msg_chars(msg: dict[str, Any]) -> int:
    c = msg.get("content")
    if isinstance(c, str):
        return len(c)
    return len(json.dumps(c or "", ensure_ascii=False, default=str))


def _apply_thinking_clear(messages: list[dict[str, Any]], keep_turns: int) -> dict[str, Any] | None:
    asst_indices = [
        i for i, m in enumerate(messages)
        if isinstance(m, dict) and m.get("role") == "assistant" and m.get("reasoning_content")
    ]
    cutoff = len(asst_indices) - keep_turns if keep_turns > 0 else len(asst_indices)
    if cutoff <= 0:
        return None
    cleared_turns = 0
    cleared_chars = 0
    for idx in asst_indices[:cutoff]:
        rc = messages[idx].get("reasoning_content")
        if isinstance(rc, str) and rc:
            cleared_chars += len(rc)
            messages[idx] = {k: v for k, v in messages[idx].items() if k != "reasoning_content"}
            cleared_turns += 1
    if cleared_turns <= 0:
        return None
    return {
        "type": "clear_thinking_20251015",
        "cleared_thinking_turns": cleared_turns,
        "cleared_input_tokens": max(1, cleared_chars // 4),
    }


def _collect_completed_tools(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[int]]:
    """Collect completed tool calls & result indices; exclude any call/batch still running."""
    asst_batches: dict[int, list[str]] = {}
    call_meta: dict[str, tuple[int, int, str]] = {}  # call_id -> (asst_idx, tc_pos, tool_name)
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        tcs = m.get("tool_calls") or []
        if not isinstance(tcs, list):
            continue
        batch_ids: list[str] = []
        for tc_pos, tc in enumerate(tcs):
            if not isinstance(tc, dict):
                continue
            cid = str(tc.get("id") or "")
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "") if isinstance(fn, dict) else ""
            if cid:
                batch_ids.append(cid)
                call_meta[cid] = (i, tc_pos, name)
        if batch_ids:
            asst_batches[i] = batch_ids

    tool_msgs: dict[str, int] = {}
    for i, m in enumerate(messages):
        if isinstance(m, dict) and m.get("role") == "tool":
            cid = str(m.get("tool_call_id") or "")
            if cid and cid not in tool_msgs:
                tool_msgs[cid] = i

    # A call batch with any tool_call missing a tool_result is still running: never clear any of it.
    unfinished_assts = {
        aidx for aidx, cids in asst_batches.items()
        if any(cid not in tool_msgs for cid in cids)
    }

    completed: list[dict[str, Any]] = []
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        cid = str(m.get("tool_call_id") or "")
        meta = call_meta.get(cid)
        if meta is None:
            continue
        aidx, tc_pos, tname = meta
        if aidx in unfinished_assts:
            continue
        completed.append({
            "msg_idx": i,
            "asst_idx": aidx,
            "tc_pos": tc_pos,
            "call_id": cid,
            "tool_name": tname,
            "orig_chars": _msg_chars(m),
        })
    return completed, unfinished_assts


def _apply_placeholder_range(
    messages: list[dict[str, Any]],
    completed: list[dict[str, Any]],
    *,
    end_msg_idx: int,
    exclude_tools: set[str],
    clear_inputs: bool,
) -> list[dict[str, Any]]:
    """Return a copy of `messages` with eligible completed tools `< end_msg_idx` replaced."""
    targets = {
        item["msg_idx"]: item for item in completed
        if item["msg_idx"] < end_msg_idx and item["tool_name"] not in exclude_tools
    }
    if not targets:
        return messages
    asst_tc_clear: dict[int, set[int]] = {}
    if clear_inputs:
        for item in targets.values():
            asst_tc_clear.setdefault(item["asst_idx"], set()).add(item["tc_pos"])

    out = list(messages)
    for midx, item in targets.items():
        placeholder = _cleared_result_placeholder(item["tool_name"])
        if str(out[midx].get("content") or "") != placeholder:
            out[midx] = {**out[midx], "content": placeholder}
    for aidx, positions in asst_tc_clear.items():
        m = out[aidx]
        tcs = list(m.get("tool_calls") or [])
        changed = False
        for pos in positions:
            if 0 <= pos < len(tcs) and isinstance(tcs[pos], dict):
                fn = tcs[pos].get("function") or {}
                if isinstance(fn, dict) and fn.get("arguments") != _cleared_input_json():
                    tcs[pos] = {**tcs[pos], "function": {**fn, "arguments": _cleared_input_json()}}
                    changed = True
        if changed:
            out[aidx] = {**m, "tool_calls": tcs}
    return out


async def apply_context_edits(
    internal: dict[str, Any],
    *,
    client_cm: Any,
    betas: list[str],
    proxy_clear_enabled: bool,
    conv_window: int,
    trigger_pct: int,
    step_pct: int,
    state: dict[str, Any] | None,
    count_tokens_fn: Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], Awaitable[int]],
    is_compaction: bool = False,
) -> dict[str, Any] | None:
    """Apply Anthropic context editing / proxy 70%-window forward clearing.

    Returns `{"applied_edits": [...]}` when `context-management-2025-06-27` /
    `context_management` was requested or edits were applied, else `None`.
    Never modifies prompts on compaction turns or when both switch & client
    tool-clearing edit are inactive.
    """
    raw_edits = client_cm.get("edits") if isinstance(client_cm, dict) else []
    edits = [e for e in (raw_edits or []) if isinstance(e, dict)]
    cm_requested = CONTEXT_MANAGEMENT_BETA in betas or isinstance(client_cm, dict)
    if is_compaction:
        return {"applied_edits": []} if cm_requested else None

    applied_edits: list[dict[str, Any]] = []
    messages = list(internal.get("messages") or [])
    tools = internal.get("tools") or None

    keep_thinking = _parse_clear_thinking(edits)
    if keep_thinking is not None:
        th_res = _apply_thinking_clear(messages, keep_thinking)
        if th_res is not None:
            applied_edits.append(th_res)

    client_tool_edit = _parse_clear_tool_uses(edits)
    if not proxy_clear_enabled and client_tool_edit is None:
        if applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if cm_requested else None

    completed, _ = _collect_completed_tools(messages)
    keep_recent = _extract_keep_count(client_tool_edit.get("keep") if client_tool_edit else None, default=3)
    exclude_tools = {
        str(x) for x in (client_tool_edit.get("exclude_tools") or [])
    } if client_tool_edit else set()
    clear_inputs = bool(client_tool_edit.get("clear_tool_inputs", False)) if client_tool_edit else False

    clearable = [
        it for it in completed
        if it["tool_name"] not in exclude_tools and it["orig_chars"] >= 256
    ]
    if len(clearable) <= keep_recent:
        if applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if (cm_requested or proxy_clear_enabled) else None

    cutoff_msg_idx = clearable[-keep_recent]["msg_idx"]
    prev_cp = state.get("clear_point") if isinstance(state, dict) else None
    prev_end = int(prev_cp.get("end", 0)) if isinstance(prev_cp, dict) else (int(prev_cp) if isinstance(prev_cp, int) else 0)
    prev_end = max(0, min(prev_end, cutoff_msg_idx))

    # Re-apply previously committed clearing point monotonically so prefix stays cache-identical.
    if prev_end > 0:
        messages = _apply_placeholder_range(
            messages, completed, end_msg_idx=prev_end,
            exclude_tools=exclude_tools, clear_inputs=clear_inputs,
        )

    # Compute active trigger.
    trig_spec = (client_tool_edit.get("trigger") if client_tool_edit else None) or {}
    trig_type = str(trig_spec.get("type") or "input_tokens") if isinstance(trig_spec, dict) else "input_tokens"
    client_trig_val = None
    if client_tool_edit is not None:
        try:
            client_trig_val = int(trig_spec.get("value", 100000 if trig_type == "input_tokens" else 20))
        except (TypeError, ValueError):
            client_trig_val = 100000 if trig_type == "input_tokens" else 20

    proxy_trig_tok = int(conv_window * trigger_pct / 100.0) if (proxy_clear_enabled and conv_window > 0) else 0
    if trig_type == "tool_uses" and client_trig_val is not None:
        remaining_tools = sum(1 for it in clearable if it["msg_idx"] >= prev_end)
        tok_threshold = proxy_trig_tok
    else:
        remaining_tools = 0
        candidates = [v for v in (client_trig_val, proxy_trig_tok) if v and v > 0]
        tok_threshold = min(candidates) if candidates else 0

    est_chars = sum(_msg_chars(m) for m in messages) + (
        len(json.dumps(tools, ensure_ascii=False, default=str)) if tools else 0
    )
    need_token_check = (tok_threshold > 0 and est_chars >= tok_threshold) or (
        trig_type == "tool_uses" and client_trig_val is not None and remaining_tools >= client_trig_val
    )
    if not need_token_check:
        if prev_end > 0 or applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if (cm_requested or proxy_clear_enabled) else None

    try:
        used_tokens = await count_tokens_fn(messages, tools)
    except Exception as exc:
        log.warning("context_edit: count_tokens failed (%s) — skipping clear", exc)
        if prev_end > 0 or applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if (cm_requested or proxy_clear_enabled) else None

    triggered = (
        (trig_type == "tool_uses" and client_trig_val is not None and remaining_tools >= client_trig_val)
        or (tok_threshold > 0 and used_tokens >= tok_threshold)
    )
    if not triggered:
        if prev_end > 0 or applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if (cm_requested or proxy_clear_enabled) else None

    clear_at_least = 0
    if client_tool_edit and isinstance(client_tool_edit.get("clear_at_least"), dict):
        if client_tool_edit["clear_at_least"].get("type", "input_tokens") == "input_tokens":
            try:
                clear_at_least = max(0, int(client_tool_edit["clear_at_least"].get("value", 0)))
            except (TypeError, ValueError):
                clear_at_least = 0

    if proxy_clear_enabled and conv_window > 0:
        step_goal = max(int(conv_window * step_pct / 100.0), clear_at_least, 1)
    elif clear_at_least > 0:
        step_goal = clear_at_least
    else:
        step_goal = max(int(max(conv_window or used_tokens, tok_threshold) * step_pct / 100.0), 1)

    eligible_next = [
        it for it in clearable
        if prev_end <= it["msg_idx"] < cutoff_msg_idx
    ]
    if not eligible_next:
        if prev_end > 0 or applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if (cm_requested or proxy_clear_enabled) else None

    per_char = used_tokens / max(est_chars, 1)
    est_saved = 0.0
    chosen: list[dict[str, Any]] = []
    for it in eligible_next:
        placeholder_len = len(_cleared_result_placeholder(it["tool_name"]))
        delta_c = max(0, it["orig_chars"] - placeholder_len)
        chosen.append(it)
        est_saved += delta_c * per_char
        if est_saved >= step_goal:
            break

    new_end = chosen[-1]["msg_idx"] + 1
    trial_messages = _apply_placeholder_range(
        messages, completed, end_msg_idx=new_end,
        exclude_tools=exclude_tools, clear_inputs=clear_inputs,
    )
    try:
        after_tokens = await count_tokens_fn(trial_messages, tools)
    except Exception:
        after_tokens = max(0, used_tokens - int(est_saved))
    freed_tokens = max(0, used_tokens - after_tokens)

    # If exact measurement came up short of step_goal / clear_at_least and more clearable items remain, extend to reach goal.
    while freed_tokens < step_goal and len(chosen) < len(eligible_next):
        nxt = eligible_next[len(chosen)]
        chosen.append(nxt)
        new_end = nxt["msg_idx"] + 1
        trial_messages = _apply_placeholder_range(
            messages, completed, end_msg_idx=new_end,
            exclude_tools=exclude_tools, clear_inputs=clear_inputs,
        )
        try:
            after_tokens = await count_tokens_fn(trial_messages, tools)
        except Exception:
            after_tokens = max(0, after_tokens - max(0, int((nxt["orig_chars"] - 64) * per_char)))
        freed_tokens = max(0, used_tokens - after_tokens)

    if clear_at_least > 0 and freed_tokens < clear_at_least:
        log.info("context_edit: clear_at_least=%d unreachable (%d freed) — clearing nothing", clear_at_least, freed_tokens)
        if prev_end > 0 or applied_edits:
            internal["messages"] = messages
        return {"applied_edits": applied_edits} if (cm_requested or proxy_clear_enabled) else None

    if isinstance(state, dict) and new_end > prev_end:
        state["clear_point"] = {"end": new_end}
        try:
            from proxy import conv_state
            conv_state.STORE.dirty()
        except Exception:
            pass

    log.info(
        "context_edit: cleared %d tool results (end=%d->%d, tokens %d->%d, freed=%d)",
        len(chosen), prev_end, new_end, used_tokens, after_tokens, freed_tokens,
    )
    internal["messages"] = trial_messages
    applied_edits.append({
        "type": "clear_tool_uses_20250919",
        "cleared_tool_uses": len(chosen),
        "cleared_input_tokens": freed_tokens,
    })
    return {"applied_edits": applied_edits}
