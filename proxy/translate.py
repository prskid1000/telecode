"""Dual-protocol translator: Anthropic ↔ OpenAI ↔ llama.cpp.

Internal canonical format is OpenAI-shape (llama.cpp speaks it natively).
Every incoming request is translated to the internal shape; the intercept
loop operates on that shape; on the way out we translate back to whatever
protocol the client used.

Public functions:

    ## Incoming (client → internal)
    anthropic_request_to_internal(body, *, inference_defaults) -> dict
    openai_request_to_internal(body, *, inference_defaults) -> dict

    ## Outgoing (internal → client, streaming)
    async for chunk in stream_internal_to_anthropic(openai_sse, *, state): ...
    async for chunk in stream_internal_to_openai(openai_sse): ...

    ## Outgoing (internal → client, non-streaming)
    openai_response_to_anthropic(body, *, reasoning_cfg) -> dict
    openai_response_to_internal(body) -> dict   # identity + normalization

    ## Gemini (third client protocol) and the Responses passthrough
    gemini_request_to_internal(body, *, inference_defaults) -> dict
    GeminiStreamState / openai_response_to_gemini(body, ...) -> dict
    normalize_responses_request(body, *, active_model, ...) -> (dict, dropped)

    ## Helpers
    drop_cache_control(obj)            # recursively removes cache_control
    tool_result_to_openai(tool_result) # handles image lifting done right
"""
from __future__ import annotations

import base64
import copy
import importlib
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

log = logging.getLogger("telecode.proxy.translate")
_WARNED_BLOCK_TYPES: set[str] = set()


def _extract_pdf_text_bytes(raw_bytes: bytes) -> str:
    """Best-effort PDF text extraction using an already-installed library, else ''."""
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = importlib.import_module(mod_name)
            reader = mod.PdfReader(io.BytesIO(raw_bytes))
            pages = [p.extract_text() or "" for p in getattr(reader, "pages", ())]
            text = "\n".join(t for t in pages if t.strip()).strip()
            if text:
                return text
        except Exception:
            pass
    try:
        fitz = importlib.import_module("fitz")
        doc = fitz.open(stream=raw_bytes, filetype="pdf")
        pages = [page.get_text() or "" for page in doc]
        text = "\n".join(t for t in pages if t.strip()).strip()
        if text:
            return text
    except Exception:
        pass
    return ""


def _render_document_block(block: dict[str, Any]) -> str:
    """Render an Anthropic `document` block visibly (text, extracted PDF, or explicit placeholder)."""
    src = block.get("source", {}) or {}
    if not isinstance(src, dict):
        return "[Document not shown: this model cannot read it]"
    src_type = str(src.get("type") or "")
    media_type = str(src.get("media_type") or "")
    if src_type == "text":
        return str(src.get("data") or "")
    if src_type == "content":
        nested = src.get("content")
        if isinstance(nested, str):
            return nested
        if isinstance(nested, list):
            parts: list[str] = []
            for nb in nested:
                if isinstance(nb, dict):
                    nt = str(nb.get("type") or "")
                    if nt == "text":
                        parts.append(str(nb.get("text") or ""))
                    elif nt == "document":
                        parts.append(_render_document_block(nb))
                    elif nt == "tool_reference":
                        parts.append(_render_tool_reference_block(nb))
                    else:
                        parts.append(_render_unknown_block(nt))
            return "\n".join(p for p in parts if p)
    is_pdf = "pdf" in media_type.lower() or str(src.get("url") or "").lower().endswith(".pdf")
    if is_pdf:
        if src_type == "base64" and src.get("data"):
            try:
                raw = base64.b64decode(str(src["data"]), validate=False)
                extracted = _extract_pdf_text_bytes(raw)
                if extracted:
                    title = str(block.get("title") or block.get("filename") or "").strip()
                    return f"[PDF: {title}]\n{extracted}" if title else extracted
            except Exception:
                pass
        return "[PDF not shown: this model cannot read it]"
    label = media_type or src_type or "unknown"
    return f"[Document ({label}) not shown: this model cannot read it]"


def _render_tool_reference_block(block: dict[str, Any]) -> str:
    name = str(block.get("tool_name") or block.get("name") or "").strip() or "unknown"
    return f"[Tool reference: {name}]"


def _render_unknown_block(btype: Any) -> str:
    name = str(btype or "unknown")
    if name not in _WARNED_BLOCK_TYPES:
        _WARNED_BLOCK_TYPES.add(name)
        log.warning("translate: unknown Anthropic content block type %r — replacing with placeholder", name)
    return f"[Unsupported {name} block omitted]"


# ── Utilities ────────────────────────────────────────────────────────────


log = logging.getLogger("telecode.proxy.translate")

def drop_cache_control(obj: Any) -> Any:
    """Recursively strip `cache_control` keys from dicts/lists.

    `cache_control` is Anthropic prompt-caching metadata. llama.cpp has its
    own slot-based KV cache and doesn't want this key. We drop it during
    every translation so it can never reach upstream.
    """
    if isinstance(obj, dict):
        return {k: drop_cache_control(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [drop_cache_control(x) for x in obj]
    return obj


def _gen_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def _system_content_to_text(content: Any) -> str:
    """Flatten a system message's content (str | Anthropic block list) to text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text", "").strip()
                if t:
                    parts.append(t)
            elif isinstance(block, str) and block.strip():
                parts.append(block.strip())
        return "\n\n".join(parts)
    return ""


def _normalize_system_messages(
    messages: list[dict[str, Any]],
    mode: str | None = None,
) -> list[dict[str, Any]]:
    """Guarantee at most ONE system message, at index 0 — WITHOUT relocating
    anything that was not already at the front.

    Templates like Qwen 3.8's refuse a system message that is not first:
        {% if message['role'] == 'system' and not loop.first %}
            raise_exception('System message must be at the beginning.')

    The obvious fix — hoist every system message into one merged block at
    index 0 — silently destroys prompt caching. Clients (Claude Code) emit a
    fresh system message after *every* turn (`<total_tokens>…`), so each
    request appends to the TAIL of that front block and shifts the entire
    conversation a few tokens along. llama.cpp's longest-common-prefix match
    then stops dead at the end of the system block and re-prefills the whole
    history, every turn, forever.

    So: merge only the LEADING run of system messages — the real system
    prompt plus our own injections, which is the only content that legitimately
    belongs at the front. A system message that shows up after the conversation
    has started keeps its exact position and is demoted to `user`: template-safe,
    and the prompt prefix stays strictly append-only.

    One exception to "keeps its exact position": a demoted message that would
    land between an assistant `tool_calls` turn and its `role:"tool"` results
    is held back until the tool run closes. Qwen renders the split fine, but
    stricter templates require that pairing to be adjacent. The hold-back is
    computed identically every turn, so the prefix stays append-only.

    `mode` selects what happens to those mid-conversation system messages —
    "demote" (above; the proxy always uses it, there is no setting), "strip"
    or "keep" (no-op), the last two for callers and tests only. The old
    "merge_top" hoist is gone (it pinned the prefix cache) and reads as
    "demote".
    See proxy/config.py::mid_system_messages for the full trade-offs.
    """
    if mode is None or mode == "merge_top":   # merge_top was removed: it appended to the front block every turn
        mode = "demote"
    if mode == "keep":
        return [m for m in messages if isinstance(m, dict)]

    lead: list[str] = []
    rest: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    started = False

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role != "system":
            started = True
            if role != "tool":
                # Any tool run is over — safe to land what we held back.
                rest.extend(held)
                held.clear()
            rest.append(msg)
            continue
        text = _system_content_to_text(msg.get("content"))
        if not started:
            if text:
                lead.append(text)
            continue
        if not text:
            continue
        if mode == "strip":
            continue
        demoted = {"role": "user", "content": text}
        in_tool_run = bool(rest) and bool(
            rest[-1].get("tool_calls") or rest[-1].get("role") == "tool"
        )
        (held if in_tool_run else rest).append(demoted)

    rest.extend(held)

    if not lead:
        return rest
    return [{"role": "system", "content": "\n\n".join(lead)}, *rest]


# ── Video and audio ──────────────────────────────────────────────────────
#
# llama.cpp accepts both on /v1/chat/completions as content parts of its own:
#     {"type": "input_video", "input_video": {"data": "<base64>"}}
#     {"type": "input_audio", "input_audio": {"data": "<base64>"}}
# Its README calls these "an extension from OAI schema" — though `input_audio`
# happens to match OpenAI's own spelling, so an OpenAI client's audio part
# already arrives in the right shape. Three things drive everything below:
#
#   1. We inline every remote URL ourselves. llama.cpp CAN fetch one (its
#      `handle_media` takes `http…`), but it does so with a 10 MB cap and a
#      10 s timeout, and it runs on this machine — so a URL the caller could
#      not reach becomes one llama.cpp can. server.py's _inline_media_urls
#      fetches instead, before translation, through proxy/media_fetch's SSRF
#      guards. By the time a body reaches here every clip is inline, so the
#      refusals below are a backstop for a caller that bypassed that path,
#      not the policy itself.
#   2. llama.cpp REJECTS unknown content types outright
#      (`throw std::invalid_argument("unsupported content[].type")`), so a
#      passthrough of OpenAI's own `video_url` part is a hard 400. It has to be
#      renamed, not forwarded. Audio needs the same for the `audio_url`
#      spelling some clients mirror from video.
#   3. `input_audio.format` is accepted and ignored — llama.cpp sniffs the
#      container itself (miniaudio: mp3, wav, flac), so we never have to get
#      the declared type right.
#
# Both need an mmproj; without one llama.cpp answers "<kind> input is not
# supported - hint: ... you may need to provide the mmproj". Audio needs an
# audio-capable projector specifically (Qwen2-Audio, Ultravox, Voxtral) — a
# vision mmproj does not carry the audio tower.

_DATA_URI_RE = re.compile(r"^data:([^;,]*);base64,(.*)$", re.S)


class VideoInputError(ValueError):
    """A video block that cannot be represented to llama.cpp."""


class AudioInputError(ValueError):
    """An audio block that cannot be represented to llama.cpp."""


def _media_part_from_b64(kind: str, data: str) -> dict[str, Any]:
    key = f"input_{kind}"
    return {"type": key, key: {"data": data}}


def _media_part_from_url(kind: str, url: str) -> dict[str, Any]:
    """Accept a base64 data: URI; refuse anything else.

    Remote URLs are resolved upstream by server.py's _inline_media_urls, so a
    non-data URI arriving here means that pass was skipped. Refusing is the
    safe failure: this function cannot await, and guessing would either block
    the event loop or fetch unguarded.

    A raw (non-URI) base64 payload is passed through — that is what OpenAI's
    own `input_audio.data` carries, and llama.cpp accepts it directly.
    """
    text = url or ""
    m = _DATA_URI_RE.match(text)
    if m:
        return _media_part_from_b64(kind, m.group(2))
    if text and "://" not in text[:16]:
        # Raw base64, already inline. Nothing to resolve.
        return _media_part_from_b64(kind, text)
    err = AudioInputError if kind == "audio" else VideoInputError
    raise err(
        f"{kind} must be inline by this point — remote URLs are resolved "
        f"earlier by server.py's _inline_media_urls, through the SSRF guards "
        f"in proxy/media_fetch"
    )


def _video_part_from_b64(data: str) -> dict[str, Any]:
    return _media_part_from_b64("video", data)


def _video_part_from_url(url: str) -> dict[str, Any]:
    return _media_part_from_url("video", url)


def _audio_part_from_b64(data: str) -> dict[str, Any]:
    return _media_part_from_b64("audio", data)


def _audio_part_from_url(url: str) -> dict[str, Any]:
    return _media_part_from_url("audio", url)


def _normalize_media_parts(messages: list[Any]) -> None:
    """Rewrite OpenAI video/audio parts in place into llama.cpp's spelling.

    `video_url` and `audio_url` are renamed to `input_video` / `input_audio`,
    because llama.cpp throws on any content type it does not recognise. An
    `input_audio` part is already the right type, but its payload still gets
    normalised: OpenAI sends raw base64 in `.data`, some clients send a data:
    URI, and llama.cpp also allows `.url` — all three collapse to inline
    base64 here so exactly one shape reaches the server. `format` is dropped
    with the rest of the wrapper; llama.cpp ignores it anyway.
    """
    renames = {"video_url": "video", "audio_url": "audio",
               "input_video": "video", "input_audio": "audio"}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for i, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            kind = renames.get(str(part.get("type")))
            if kind is None:
                continue
            inner = part.get(str(part.get("type"))) or {}
            if not isinstance(inner, dict):
                continue
            payload = inner.get("data") or inner.get("url") or ""
            content[i] = _media_part_from_url(kind, payload)


# ── Anthropic request → internal (OpenAI-shape) ──────────────────────────

def _anthropic_content_to_openai(content: Any) -> Any:
    """Convert an Anthropic `content` field (string | list of blocks) to an
    OpenAI content field (string | list of text/image_url parts).

    Tool-use and tool-result blocks are NOT handled here — they become
    separate messages in OpenAI's shape, so the caller decomposes them.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return content

    parts: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append({"type": "text", "text": block.get("text", "")})
        elif btype == "image":
            src = block.get("source", {}) or {}
            src_type = src.get("type", "base64")
            if src_type == "base64":
                mime = src.get("media_type", "image/png")
                data = src.get("data", "")
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{data}"},
                })
            elif src_type == "url":
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": src.get("url", "")},
                })
        elif btype in ("video", "audio"):
            # NEITHER is in Anthropic's Messages API — it has no video or audio
            # content block. Both mirror the shape of Anthropic's own `image`
            # block so a client that wants them through the Anthropic surface
            # has one obvious spelling, and both are documented as telecode
            # extensions. `media_type` is carried by the client but unused:
            # llama.cpp sniffs the container.
            src = block.get("source", {}) or {}
            if src.get("type") == "url":
                parts.append(_media_part_from_url(btype, src.get("url", "")))
            else:
                parts.append(_media_part_from_b64(btype, src.get("data", "")))
        elif btype == "document":
            txt = _render_document_block(block)
            if txt:
                parts.append({"type": "text", "text": txt})
        elif btype == "tool_reference":
            parts.append({"type": "text", "text": _render_tool_reference_block(block)})
        elif btype in ("thinking", "redacted_thinking"):
            continue
        else:
            parts.append({"type": "text", "text": _render_unknown_block(btype)})
        # tool_use / tool_result handled separately (see _decompose_anthropic_message)

    # If the result is a single text part, collapse to a string — llama.cpp
    # prefers string content for simple messages.
    if len(parts) == 1 and parts[0].get("type") == "text":
        return parts[0]["text"]
    return parts


def _decompose_anthropic_message(
    msg: dict[str, Any],
    drop_prior_thinking: bool = True,
    think_start: str = "<think>",
    think_end: str = "</think>",
) -> list[dict[str, Any]]:
    """Split one Anthropic message into one or more OpenAI messages.

    Anthropic packs tool_use + text into a single assistant message, and
    tool_result + text into a single user message. OpenAI requires separate
    messages: assistant(content + tool_calls) vs tool(one per tool_use_id).

    If `drop_prior_thinking=False`, prior-turn thinking blocks are carried as
    the assistant message's `reasoning_content`, which the chat template renders
    in the model's own form, so trained-adaptive models retain their reasoning
    context across turns. (think_start / think_end are no longer used.)
    """
    role = msg.get("role", "user")
    content = msg.get("content", "")

    # Plain string content → single OpenAI message
    if isinstance(content, str):
        return [{"role": role, "content": content}]

    if not isinstance(content, list):
        return [{"role": role, "content": str(content)}]

    # ── Split assistant messages ────────────────────────────────────────
    if role == "assistant":
        text_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        thinking_text: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                text_parts.append({"type": "text", "text": block.get("text", "")})
            elif btype == "thinking":
                if drop_prior_thinking:
                    continue
                raw = block.get("thinking", "") or ""
                if raw:
                    thinking_text.append(raw)
            elif btype == "redacted_thinking":
                continue
            elif btype == "tool_use":
                args = block.get("input", {})
                tool_calls.append({
                    "id": block.get("id", _gen_id("call")),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(args),
                    },
                })
            else:
                text_parts.append({"type": "text", "text": _render_unknown_block(btype)})
        out_msg: dict[str, Any] = {"role": "assistant"}
        if thinking_text:
            # As reasoning_content, which llama-server hands to the chat template: the template then renders
            # it the way the model generated it (Qwen: `<think>` + reasoning + `</think>` + content). Inlined
            # into content as `<think>...</think>` the template added its own empty pair in front, a turn the
            # model never produced.
            out_msg["reasoning_content"] = "\n\n".join(thinking_text)
        # Flatten single-text content to string (llama.cpp prefers it)
        if len(text_parts) == 1:
            out_msg["content"] = text_parts[0]["text"]
        elif text_parts:
            out_msg["content"] = text_parts
        else:
            out_msg["content"] = None if tool_calls else ""
        if tool_calls:
            out_msg["tool_calls"] = tool_calls
        return [out_msg]

    # ── Split user messages (possibly containing tool_results) ──────────
    if role == "user":
        out: list[dict[str, Any]] = []
        plain_parts: list[dict[str, Any]] = []  # text/image for the "user" message
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_result":
                # Emit one OpenAI `tool` message per tool_result. Content may
                # be string OR an array with text + image blocks. llama.cpp
                # (being OpenAI-compatible) accepts string content for `tool`
                # role; arrays only go to `user` messages. So we lift images
                # out AFTER flushing the tool message.
                tr_content = block.get("content", "")
                tool_text, lifted_parts = _split_tool_result_content(tr_content)
                out.append({
                    "role": "tool",
                    "tool_call_id": block.get("tool_use_id", ""),
                    "content": tool_text,
                })
                # Append lifted images as a separate user message so the
                # model can still see them contextually linked to this tool.
                if lifted_parts:
                    out.append({"role": "user", "content": lifted_parts})
            elif btype == "text":
                plain_parts.append({"type": "text", "text": block.get("text", "")})
            elif btype == "image":
                src = block.get("source", {}) or {}
                src_type = src.get("type", "base64")
                if src_type == "base64":
                    mime = src.get("media_type", "image/png")
                    data = src.get("data", "")
                    plain_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{data}"},
                    })
                elif src_type == "url":
                    plain_parts.append({
                        "type": "image_url",
                        "image_url": {"url": src.get("url", "")},
                    })
            elif btype == "document":
                doc_text = _render_document_block(block)
                if doc_text:
                    plain_parts.append({"type": "text", "text": doc_text})
            elif btype == "tool_reference":
                plain_parts.append({"type": "text", "text": _render_tool_reference_block(block)})
            elif btype in ("thinking", "redacted_thinking"):
                continue
            else:
                plain_parts.append({"type": "text", "text": _render_unknown_block(btype)})

        if plain_parts:
            if len(plain_parts) == 1 and plain_parts[0].get("type") == "text":
                out.append({"role": "user", "content": plain_parts[0]["text"]})
            else:
                out.append({"role": "user", "content": plain_parts})
        return out

    # Unknown role — pass through with best-effort content conversion
    return [{"role": role, "content": _anthropic_content_to_openai(content)}]


def _split_tool_result_content(content: Any) -> tuple[str, list[dict[str, Any]]]:
    """Return (text_for_tool_message, lifted_image_parts).

    For string content: returns (content, []).
    For array content: joins text blocks; image blocks are returned
    separately so the caller can attach them to a subsequent user message
    (OpenAI's `tool` role requires string content).
    """
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return str(content), []

    text_parts: list[str] = []
    images: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(block.get("text", ""))
        elif btype == "image":
            src = block.get("source", {}) or {}
            src_type = src.get("type", "base64")
            if src_type == "base64":
                mime = src.get("media_type", "image/png")
                data = src.get("data", "")
                images.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{data}"},
                })
            elif src_type == "url":
                images.append({
                    "type": "image_url",
                    "image_url": {"url": src.get("url", "")},
                })
        elif btype == "document":
            doc_text = _render_document_block(block)
            if doc_text:
                text_parts.append(doc_text)
        elif btype == "tool_reference":
            text_parts.append(_render_tool_reference_block(block))
        elif btype in ("thinking", "redacted_thinking"):
            continue
        else:
            text_parts.append(_render_unknown_block(btype))

    text_out = "\n".join(text_parts)
    if images and not text_out:
        text_out = f"[{len(images)} image(s) from this tool attached in next message]"
    return text_out, images


def _merge_chat_template_kwargs(out_body: dict[str, Any], patch: dict[str, Any]) -> None:
    """Merge a dict into body.chat_template_kwargs (creating it if needed)."""
    if not patch:
        return
    kwargs = dict(out_body.get("chat_template_kwargs") or {})
    kwargs.update(patch)
    out_body["chat_template_kwargs"] = kwargs


def _apply_effort_entry(
    entry: dict[str, Any],
    out_body: dict[str, Any],
    defaults: dict[str, Any] | None = None,
) -> str:
    """Apply one reasoning_effort_map entry to the outgoing body.

    Recognized keys:
      thinking_budget_tokens int   → body.thinking_budget_tokens. llama.cpp
                                      enforces this server-side as a hard cap
                                      on reasoning tokens.
                                      Convention: key present → cap; key absent
                                      → unlimited (model decides). Any present
                                      value is normalised to ≥ 1 because the
                                      body field is silently dropped by
                                      llama-server when 0 (unlike the
                                      --reasoning-budget CLI flag), and
                                      negative values are equally meaningless
                                      in the body — so 0 / negative / malformed
                                      all clamp to 1, the smallest cap that
                                      actually bites. Matches Anthropic /
                                      OpenAI body conventions where absence
                                      means "no limit".
      max_tokens             int   → body.max_tokens (hard cap on total output)
      system_nudge           str   → returned — caller prepends to system

    Template-specific knobs (Qwen's `enable_thinking`, GPT-OSS's
    `reasoning_effort`) live on the per-model `chat_template_kwargs` config,
    not here — this map is the universal effort layer.

    Returns the system_nudge (may be "") so the caller can handle prompt-level
    injection in its own flow.
    """
    budget_cfg = (defaults or {}).get("thinking_budget")
    budget_on = bool(budget_cfg.get("enabled")) if isinstance(budget_cfg, dict) else bool(budget_cfg)
    if budget_on and "thinking_budget_tokens" in entry:
        try:
            n = int(entry["thinking_budget_tokens"])
        except (TypeError, ValueError):
            n = 1
        out_body["thinking_budget_tokens"] = max(1, n)

    if "max_tokens" in entry and entry["max_tokens"] is not None:
        cur = out_body.get("max_tokens")
        new = int(entry["max_tokens"])
        if cur is None or new < cur:
            out_body["max_tokens"] = new

    return str(entry.get("system_nudge", "") or "")


def _is_structured_request(body: dict[str, Any]) -> bool:
    if "grammar" in body:
        return True
    rf = body.get("response_format")
    if isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema"):
        return True
    tf = (body.get("text") or {}).get("format") if isinstance(body.get("text"), dict) else None
    if isinstance(tf, dict) and tf.get("type") in ("json_object", "json_schema"):
        return True
    tools = body.get("tools")
    if isinstance(tools, list) and any(_tool_name(t) == _SO_TOOL_NAME for t in tools):
        return True
    return False


def output_limit(body: dict[str, Any]) -> int:
    """The request's output token limit, 0 for none. llama-server reads max_completion_tokens before max_tokens."""
    for key in ("max_completion_tokens", "max_tokens", "max_output_tokens"):
        if body.get(key) is not None:
            try:
                return max(0, int(body[key]))
            except (TypeError, ValueError):
                return 0
    return 0


def reserve_structured_thinking_headroom(body: dict[str, Any]) -> None:
    """Ensure bounded structured-output requests keep >= 50% of max_tokens for JSON output.

    Without an explicit thinking cap, `<think>...</think>` can consume the entire
    `max_tokens` window (e.g. 2048–4096) and leave an empty or truncated JSON reply.
    """
    if not _is_structured_request(body):
        return
    mt = output_limit(body)
    if mt <= 0:
        return
    ctk = body.get("chat_template_kwargs")
    if isinstance(ctk, dict) and ctk.get("enable_thinking") is False:
        return
    cur = body.get("thinking_budget_tokens")
    if cur == 0:
        return
    cap = max(1, mt // 2)
    if cur is None:
        body["thinking_budget_tokens"] = cap
    else:
        try:
            body["thinking_budget_tokens"] = max(1, min(int(cur), cap))
        except (TypeError, ValueError):
            body["thinking_budget_tokens"] = cap


def _apply_reasoning_effort_template(body: dict[str, Any],
                                    defaults: dict[str, Any],
                                    effort: str | None) -> None:
    """Translate the request effort level into the MODEL own template value.

    Deliberately per-model and separate from `reasoning_effort_map`, because
    the two live on different layers:

      reasoning_effort_map   -> `thinking_budget_tokens`, a llama.cpp body
                                param. Model-agnostic, so it stays global.
      this                   -> `reasoning_effort`, a chat-template string
                                whose vocabulary each model defines itself.

    The vocabularies genuinely disagree: Qwen 3.8 takes xhigh|medium|low
    (aliasing high->xhigh) and raise_exception's on anything else, GPT-OSS
    wants low|medium|high, and llama.cpp own --reasoning-effort accepts
    minimal|low|medium|high|xhigh|max. One global list cannot serve them, which
    is why the mapping is per-model.

    Config (per model, under inference_defaults):

        "reasoning_effort": {
            "template_key": "reasoning_effort",
            "map": {"none": "low", "minimal": "low", "low": "low",
                    "medium": "medium", "adaptive": "medium",
                    "high": "high", "max": "high"}
        }

    Map keys are Claude Code effort levels; values are whatever this model
    template expects. An empty `template_key` disables the mapping outright,
    and an unmapped or empty value emits nothing -- both safe defaults. Values are not validated: they are per-model and visible in the
    tray, so an unusable value is a visible configuration error rather than
    something to guard against here.
    """
    if not effort:
        return
    cfg = defaults.get("reasoning_effort")
    if not isinstance(cfg, dict):
        return
    key = str(cfg.get("template_key") or "").strip()
    if not key:
        # Same rule as `thinking`: the KEY gates this. Clearing it is how you
        # switch the whole mapping off for a model whose template has no such
        # variable — Qwen 3.6, for one, defines enable_thinking and
        # preserve_thinking but no reasoning_effort at all.
        return
    value = (cfg.get("map") or {}).get(str(effort).lower())
    if value is None or value == "":
        return
    _merge_chat_template_kwargs(body, {key: value})


def _apply_thinking_mode(body: dict[str, Any],
                         defaults: dict[str, Any]) -> None:
    """Turn the model thinking on or off through its own template switch.

    Config (per model, under inference_defaults):

        "thinking": {"template_key": "enable_thinking", "enabled": true}

    The KEY gates this, not the toggle. An empty or absent `template_key`
    emits nothing at all and the template decides for itself -- the safe
    default, and what the proxy did before this existed. Once a key IS set the
    toggle picks the value: on -> true, off -> false. So a plain boolean is
    enough; "leave it alone" is simply "no key", which is why this is not a
    three-way control.

    Per-model because the switch is model-specific: Qwen 3.x/3.8 read
    `enable_thinking`, and false makes the template prefill an empty
    <think></think> so no reasoning is generated at all. Models whose lever is
    an effort string rather than a boolean are served by `reasoning_effort`
    instead -- that is what it is for.

    Deliberately NOT the same as `reasoning.enabled`, which only decides
    whether the proxy PARSES think blocks; the model still generates them and
    still pays the context.
    """
    cfg = defaults.get("thinking")
    if not isinstance(cfg, dict):
        return
    key = str(cfg.get("template_key") or "").strip()
    if not key:
        return
    _merge_chat_template_kwargs(body, {key: bool(cfg.get("enabled"))})


def _apply_model_chat_template_kwargs(body: dict[str, Any],
                                       defaults: dict[str, Any]) -> None:
    """Merge the model's configured `chat_template_kwargs` dict into the
    outgoing body. Arbitrary keys — whatever the model's jinja template
    reads (Qwen: `enable_thinking`; GPT-OSS: `reasoning_effort`; custom
    templates: whatever you declared). Per-request entries added later
    via effort resolution take precedence."""
    cfg = defaults.get("chat_template_kwargs")
    if isinstance(cfg, dict) and cfg:
        _merge_chat_template_kwargs(body, cfg)


def _resolve_reasoning_effort(
    effort: str | None,
    defaults: dict[str, Any],
) -> dict[str, Any]:
    """Look up a `reasoning_effort` string in the per-model map.

    Returns the matched entry dict (empty dict if not found). Caller passes it
    to `_apply_effort_entry` to apply the knobs to the outgoing body.
    """
    if not effort:
        return {}
    mapping = (defaults.get("reasoning_effort_map") or {})
    entry = mapping.get(str(effort).lower())
    return dict(entry) if isinstance(entry, dict) else {}


def _anthropic_system_to_openai(system: Any) -> str:
    """Flatten Anthropic system (string | list of text blocks) to a single string."""
    if not system:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts = []
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif isinstance(block, str):
                parts.append(block)
        return "\n\n".join(p for p in parts if p)
    return str(system)


def _anthropic_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Anthropic tool schema → OpenAI function-calling schema."""
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        out.append({
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {"type": "object"}),
            },
        })
    return out


def _named_tool_choice(name: str) -> dict[str, Any]:
    """OpenAI's named tool_choice, which llama-server takes as is (common_chat_tool_choice_parse_oaicompat)."""
    return {"type": "function", "function": {"name": name}}


def _allowed_tools_choice(names: list[str], mode: str = "required") -> dict[str, Any]:
    """OpenAI's allowed_tools tool_choice: the grammar allows only these names, every tool stays declared."""
    return {"type": "allowed_tools", "allowed_tools": {
        "mode": mode, "tools": [{"type": "function", "function": {"name": n}} for n in names]}}


def tool_choice_names(tc: Any) -> list[str]:
    """The tool names a normalized tool_choice forces (empty for the string forms)."""
    if not isinstance(tc, dict):
        return []
    if tc.get("type") == "function":
        fn = tc.get("function") or {}
        return [fn.get("name", "")] if isinstance(fn, dict) and fn.get("name") else []
    if tc.get("type") == "allowed_tools":
        return [((t.get("function") or {}).get("name") or "")
                for t in ((tc.get("allowed_tools") or {}).get("tools") or []) if isinstance(t, dict)]
    return []


_SO_TOOL_NAME = "StructuredOutput"


def _tool_name(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    fn = tool.get("function")
    if isinstance(fn, dict):
        return str(fn.get("name") or "")
    return str(tool.get("name") or "")


def _sole_structured_output_choice(
    tc: Any, tools: list[dict[str, Any]] | None
) -> dict[str, Any] | None:
    """Force StructuredOutput when it is the only tool offered and caller left choice auto/unset."""
    if not tools or len(tools) != 1 or _tool_name(tools[0]) != _SO_TOOL_NAME:
        return None
    if tc is None:
        return _named_tool_choice(_SO_TOOL_NAME)
    if isinstance(tc, str) and tc in ("auto", "any", "required"):
        return _named_tool_choice(_SO_TOOL_NAME)
    if isinstance(tc, dict) and tc.get("type") in ("auto", "any"):
        return _named_tool_choice(_SO_TOOL_NAME)
    return None


def _normalize_tool_choice(
    tc: Any, tools: list[dict[str, Any]] | None
) -> tuple[str | dict[str, Any] | None, list[dict[str, Any]] | None]:
    """Normalize tool_choice for llama-server.

    The string forms map to 'auto' / 'none' / 'required'. A named tool choice
    (Anthropic {"type": "tool", "name": "X"} or OpenAI {"type": "function",
    "function": {"name": "X"}}) becomes OpenAI's named form, which llama-server
    honours in the grammar. The tool list is never filtered: tools render at the
    very start of the prompt, so dropping the others for one request would move
    the whole prefix (a full re-prefill now and again on the next request). A
    name that is not among the tools falls back to "required". When
    StructuredOutput is the sole tool offered and choice is unset/auto, it is
    promoted to a named choice so the model emits schema-validated JSON args.
    """
    forced = _sole_structured_output_choice(tc, tools)
    if forced is not None:
        return forced, tools
    if not tc:
        return None, tools
    if isinstance(tc, str):
        if tc in ("auto", "none"):
            return tc, tools
        if tc in ("any", "required"):
            return "required", tools
        return "auto", tools
    if isinstance(tc, dict):
        ttype = tc.get("type", "")
        if ttype == "auto":
            return "auto", tools
        if ttype == "none":
            return "none", tools
        if ttype == "any":
            return "required", tools

        target_name = ""
        if ttype == "tool":
            target_name = tc.get("name", "")
        elif ttype == "function":
            fn = tc.get("function")
            if isinstance(fn, dict):
                target_name = fn.get("name", "")
            elif isinstance(fn, str):
                target_name = fn
        elif "name" in tc:
            target_name = tc.get("name", "")
        elif "function" in tc and isinstance(tc["function"], dict):
            target_name = tc["function"].get("name", "")

        if target_name:
            if tools and any((t.get("function", {}).get("name")
                              if isinstance(t.get("function"), dict)
                              else t.get("name")) == target_name for t in tools):
                return _named_tool_choice(target_name), tools
            return "required", tools

        return "auto", tools

    return None, tools


def _anthropic_tool_choice_to_openai(tc: Any) -> Any:
    """Anthropic tool_choice → OpenAI tool_choice for llama-server."""
    choice, _ = _normalize_tool_choice(tc, None)
    return choice


def _add_system_nudge(messages: list[dict[str, Any]], nudge: str) -> list[dict[str, Any]]:
    """Append an effort entry's system_nudge to the END of the leading system message.

    At the tail, not the head: the nudge depends on the request's effort, and
    anything that changes early in the prompt costs a re-prefill of all of it.
    """
    if not nudge:
        return messages
    if messages and messages[0].get("role") == "system":
        existing = messages[0].get("content", "")
        if isinstance(existing, list):
            existing = "\n".join(p.get("text", "") for p in existing
                                 if isinstance(p, dict) and p.get("type") == "text")
        elif not isinstance(existing, str):
            existing = ""
        return [{**messages[0], "content": f"{existing}\n\n{nudge}" if existing else nudge}, *messages[1:]]
    return [{"role": "system", "content": nudge}, *messages]


def anthropic_request_to_internal(
    body: dict[str, Any],
    *,
    inference_defaults: dict[str, Any] | None = None,
    system_mode: str | None = None,
) -> dict[str, Any]:
    """Translate an Anthropic /v1/messages body to an internal (OpenAI-shape) body.

    The result is directly POST-able to llama-server's /v1/chat/completions.
    """
    body = drop_cache_control(body)
    defaults = inference_defaults or {}

    # ── Anthropic reasoning controls ─────────────────────────────────────
    # Two parameters, can combine:
    #
    #   thinking:
    #     {"type": "disabled"}               → effort="none" (map-resolved)
    #     {"type": "enabled",                  → older models (pre-4.6)
    #      "budget_tokens": N,                  bucketed via effort_map
    #      "display": "summarized"|"omitted"}   omitted → strip <think> output
    #     {"type": "adaptive",               → Opus 4.6+: model decides
    #      "display": "summarized"|"omitted"}
    #
    #   output_config:
    #     {"effort": "low"|"medium"|"high"|  → maps via reasoning_effort_map
    #               "xhigh"|"max"}
    #
    # If BOTH `output_config.effort` and `thinking.budget_tokens` are set,
    # effort wins (Anthropic's newer control model).
    thinking_param = body.get("thinking") or {}
    output_config = body.get("output_config") or {}
    explicit_effort = output_config.get("effort") if isinstance(output_config, dict) else None
    raw_output_format = body.pop("output_format", None)
    anthropic_format = output_config.get("format") if isinstance(output_config, dict) else None

    tt = thinking_param.get("type", "")

    # Output display — if omitted, don't forward thinking deltas.
    # Hints ride on the returned body's `_telecode_hints` key; the server
    # pops them via `pop_hints()` before forwarding upstream.
    display = thinking_param.get("display")
    hints_to_propagate: dict[str, Any] = {}
    if display == "omitted":
        hints_to_propagate["emit_thinking_blocks"] = False

    # Resolve effort with precedence:
    #   output_config.effort > budget_tokens bucket > thinking.type
    effort: str | None = None
    direct_budget: int | None = None
    if explicit_effort:
        effort = str(explicit_effort).lower()
    elif tt == "enabled":
        # Pass the explicit budget through verbatim — llama.cpp enforces it.
        budget = int(thinking_param.get("budget_tokens", 0) or 0)
        if budget:
            direct_budget = budget
        # Also bucket to an effort string so nudges (if configured) still apply.
        if not budget:
            effort = "medium"
        elif budget < 1000:
            effort = "low"
        elif budget > 20000:
            effort = "max"
        elif budget > 10000:
            effort = "high"
        else:
            effort = "medium"
    elif tt == "adaptive":
        effort = "adaptive"
    elif tt == "disabled":
        effort = "none"

    # Strip Anthropic-specific fields so llama.cpp doesn't reject them
    body.pop("thinking", None)
    body.pop("output_config", None)

    messages: list[dict[str, Any]] = []

    # Resolve effort → entry dict, then apply to `out` (chat_template_kwargs,
    # thinking_budget_tokens, max_tokens, optional system_nudge). The direct
    # Anthropic budget_tokens wins over whatever the map says for budget.
    entry = _resolve_reasoning_effort(effort, defaults)

    system_text = _anthropic_system_to_openai(body.get("system"))

    if system_text:
        messages.append({"role": "system", "content": system_text})

    reasoning_cfg = defaults.get("reasoning") or {}
    drop_prior = bool(defaults.get("drop_prior_thinking", True))
    think_start = str(reasoning_cfg.get("start", "<think>") or "<think>")
    think_end = str(reasoning_cfg.get("end", "</think>") or "</think>")
    for msg in body.get("messages", []):
        messages.extend(_decompose_anthropic_message(
            msg,
            drop_prior_thinking=drop_prior,
            think_start=think_start,
            think_end=think_end,
        ))

    messages = _normalize_system_messages(messages, system_mode)

    out: dict[str, Any] = {
        "model": body.get("model", ""),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }

    # Merge the model's configured chat_template_kwargs FIRST so per-request
    # effort resolution can still override individual keys.
    _apply_model_chat_template_kwargs(out, defaults)
    _apply_thinking_mode(out, defaults)
    _apply_reasoning_effort_template(out, defaults, effort)
    nudge = _apply_effort_entry(entry, out, defaults)
    # direct budget from client overrides whatever the map said
    if direct_budget is not None:
        out["thinking_budget_tokens"] = direct_budget
    if nudge:
        out["messages"] = _add_system_nudge(out["messages"], nudge)

    # Inference params — body wins over defaults
    def _pick(key: str, fallback_key: str | None = None) -> Any:
        if key in body:
            return body[key]
        if fallback_key and fallback_key in body:
            return body[fallback_key]
        if key in defaults:
            return defaults[key]
        return None

    temperature = _pick("temperature")
    if temperature is not None:
        out["temperature"] = temperature
    top_p = _pick("top_p")
    if top_p is not None:
        out["top_p"] = top_p
    top_k = _pick("top_k")
    if top_k is not None:
        out["top_k"] = top_k
    min_p = defaults.get("min_p")
    if min_p is not None:
        out["min_p"] = min_p
    rep = defaults.get("repeat_penalty")
    if rep is not None:
        out["repeat_penalty"] = rep
    pres = _pick("presence_penalty")
    if pres is not None:
        out["presence_penalty"] = pres
    freq = _pick("frequency_penalty")
    if freq is not None:
        out["frequency_penalty"] = freq

    max_tokens = _pick("max_tokens")
    if max_tokens is not None:
        out["max_tokens"] = max_tokens

    stop_seqs = body.get("stop_sequences") or defaults.get("stop") or []
    if stop_seqs:
        out["stop"] = list(stop_seqs)

    tools = _anthropic_tools_to_openai(body.get("tools", []))
    tc, tools = _normalize_tool_choice(body.get("tool_choice"), tools)
    if tools:
        out["tools"] = tools
    if tc is not None:
        out["tool_choice"] = tc

    # Structured output — support OpenAI response_format, Anthropic
    # output_config.format, legacy output_format, and model defaults.
    fmt_spec = body.get("response_format") or anthropic_format or raw_output_format
    norm_fmt = _normalize_response_format(fmt_spec)
    if norm_fmt is not None:
        out["response_format"] = norm_fmt
    else:
        _apply_default_structured_output(out, defaults)

    # Ask llama.cpp to include usage on the final streaming chunk
    if out["stream"]:
        out["stream_options"] = {"include_usage": True}

    # Slot-based prompt cache is on by default in llama.cpp; make it explicit
    out["cache_prompt"] = True

    if hints_to_propagate:
        out["_telecode_hints"] = hints_to_propagate

    return out


# ── OpenAI request → internal (almost identity) ─────────────────────────

def pop_hints(body: dict[str, Any]) -> dict[str, Any]:
    """Pop proxy-internal hints the translator left in the body.

    Called by the server layer BEFORE forwarding the body upstream so
    llama.cpp never sees these keys. Returns the hint dict (may be empty).
    """
    return body.pop("_telecode_hints", {}) or {}


def openai_request_to_internal(
    body: dict[str, Any],
    *,
    inference_defaults: dict[str, Any] | None = None,
    system_mode: str | None = None,
) -> dict[str, Any]:
    """Normalize an OpenAI /v1/chat/completions body for llama.cpp.

    - strips cache_control anywhere it appears (defensive; some clients mirror it)
    - maps `reasoning_effort` through `inference.reasoning_effort_map`
    - applies missing inference defaults
    - ensures stream_options.include_usage when streaming
    - ensures cache_prompt
    """
    body = drop_cache_control(copy.deepcopy(body))
    defaults = inference_defaults or {}

    # Resolve reasoning effort from either of OpenAI's two shapes:
    #   flat:   body.reasoning_effort: "minimal"|"low"|"medium"|"high"|"xhigh"|"none"
    #   nested: body.reasoning.effort (Responses API / newer Chat Completions)
    # Nested wins if both present. Strip both from the body either way.
    effort = body.pop("reasoning_effort", None)
    nested = body.pop("reasoning", None)
    if isinstance(nested, dict) and nested.get("effort"):
        effort = nested["effort"]

    entry = _resolve_reasoning_effort(effort, defaults)
    _apply_model_chat_template_kwargs(body, defaults)
    _apply_thinking_mode(body, defaults)
    _apply_reasoning_effort_template(body, defaults, effort)
    sys_nudge = _apply_effort_entry(entry, body, defaults)

    _normalize_media_parts(body.get("messages") or [])

    messages = _normalize_system_messages(body.get("messages") or [], system_mode)
    body["messages"] = _add_system_nudge(messages, sys_nudge)

    def _fill(key: str, val: Any) -> None:
        if key not in body and val is not None:
            body[key] = val

    _fill("temperature", defaults.get("temperature"))
    _fill("top_p", defaults.get("top_p"))
    _fill("top_k", defaults.get("top_k"))
    _fill("min_p", defaults.get("min_p"))
    _fill("repeat_penalty", defaults.get("repeat_penalty"))
    _fill("presence_penalty", defaults.get("presence_penalty"))
    _fill("frequency_penalty", defaults.get("frequency_penalty"))

    if "max_tokens" not in body and defaults.get("max_tokens") is not None:
        body["max_tokens"] = defaults["max_tokens"]

    if "stop" not in body and defaults.get("stop"):
        body["stop"] = list(defaults["stop"])

    if body.get("stream"):
        opts = body.get("stream_options") or {}
        opts.setdefault("include_usage", True)
        body["stream_options"] = opts

    if "tool_choice" in body or body.get("tools"):
        tc, tools = _normalize_tool_choice(body.get("tool_choice"), body.get("tools"))
        if tc is not None:
            body["tool_choice"] = tc
        if tools is not None:
            body["tools"] = tools

    if "response_format" in body:
        norm_fmt = _normalize_response_format(body["response_format"])
        if norm_fmt is not None:
            body["response_format"] = norm_fmt
    else:
        _apply_default_structured_output(body, defaults)

    if (defaults.get("reasoning") or {}).get("enabled", False) or "response_format" in body:
        body.setdefault("reasoning_format", "deepseek")

    body.setdefault("cache_prompt", True)

    return body


# ── Reasoning state machine ──────────────────────────────────────────────

@dataclass
class ReasoningState:
    """Tracks whether the current text stream is inside a `<think>` section.

    The model may emit the opener or closer tag split across multiple deltas
    (e.g. "<thi" then "nk>"). We buffer up to `len(longest_tag)` characters
    of pending output so we can recognize a tag that lands across a boundary.
    """
    start_tag: str = "<think>"
    end_tag: str = "</think>"
    emit_thinking: bool = True
    enabled: bool = True

    # Mutable state
    in_think: bool = False
    pending: str = ""  # text held back while we watch for partial tag matches
    thinking_chars: int = 0

    def _max_tag_len(self) -> int:
        return max(len(self.start_tag), len(self.end_tag))

    def _could_extend_to_tag(self, s: str) -> bool:
        """True if s is a (strict) prefix of either start_tag or end_tag."""
        return (
            (self.start_tag.startswith(s) and s != self.start_tag)
            or (self.end_tag.startswith(s) and s != self.end_tag)
        )

    def push(self, text: str) -> list[tuple[str, str]]:
        """Feed a chunk of model text. Returns a list of (kind, emit) pairs.

        kind ∈ {"text", "thinking"} — destination Anthropic block type.
        emit is the substring to emit to that block. Empty strings are
        never returned.

        Tags themselves are consumed, not emitted. If `enabled=False`, the
        whole stream is flushed as "text" verbatim.
        """
        if not self.enabled:
            return [("text", text)] if text else []

        out: list[tuple[str, str]] = []
        self.pending += text

        while True:
            if not self.pending:
                break

            target_tag = self.end_tag if self.in_think else self.start_tag

            # Look for a full tag hit
            idx = self.pending.find(target_tag)
            if idx >= 0:
                # Emit anything before the tag to the current kind
                before = self.pending[:idx]
                if before:
                    kind = "thinking" if self.in_think else "text"
                    if kind == "thinking":
                        self.thinking_chars += len(before)
                    if kind == "thinking" and not self.emit_thinking:
                        pass  # drop
                    else:
                        out.append((kind, before))
                # Consume the tag, flip state
                self.pending = self.pending[idx + len(target_tag):]
                self.in_think = not self.in_think
                continue

            # No full hit. Might a tail of `pending` be a prefix of a tag?
            max_tail = min(len(self.pending), self._max_tag_len() - 1)
            keep_tail = 0
            for k in range(max_tail, 0, -1):
                if self._could_extend_to_tag(self.pending[-k:]):
                    keep_tail = k
                    break

            if keep_tail:
                emit = self.pending[:-keep_tail]
                self.pending = self.pending[-keep_tail:]
            else:
                emit = self.pending
                self.pending = ""

            if emit:
                kind = "thinking" if self.in_think else "text"
                if kind == "thinking":
                    self.thinking_chars += len(emit)
                if kind == "thinking" and not self.emit_thinking:
                    pass  # drop
                else:
                    out.append((kind, emit))

            if not self.pending:
                break
            # Otherwise loop: pending is a partial tag; wait for more input.
            # But if we didn't shrink pending this iteration, break.
            break

        return out

    def flush(self) -> list[tuple[str, str]]:
        """Emit any buffered trailing text at stream end. Partial tag buffers
        get flushed as their current kind (assume tag was garbage)."""
        if not self.pending:
            return []
        kind = "thinking" if self.in_think else "text"
        if kind == "thinking":
            self.thinking_chars += len(self.pending)
        out = []
        if not (kind == "thinking" and not self.emit_thinking):
            out.append((kind, self.pending))
        self.pending = ""
        return out


def estimate_thinking_tokens(
    completion_total: int,
    existing_reasoning: int,
    think_chars: int,
    visible_chars: int,
) -> int:
    """Estimate reasoning tokens from tracked thinking vs visible chars when upstream omits it."""
    if existing_reasoning > 0:
        return existing_reasoning
    if think_chars <= 0 or completion_total <= 0:
        return 0
    if visible_chars <= 0:
        return completion_total
    return max(1, min(completion_total, round(completion_total * think_chars / (think_chars + visible_chars))))


def hit_token_limit(
    finish: str | None,
    output_tokens: int,
    max_tokens: int,
    in_think: bool,
) -> bool:
    """True when output ended due to token limit, including inside an open <think> block."""
    if finish == "length":
        return True
    if max_tokens > 0 and output_tokens >= max_tokens:
        return True
    if finish in (None, "") and in_think and output_tokens > 0:
        return True
    return False


def enrich_openai_usage_and_finish(
    payload: dict[str, Any],
    think_chars: int,
    visible_chars: int,
    *,
    max_tokens: int = 0,
    in_think: bool = False,
) -> dict[str, Any]:
    """Ensure OpenAI completion/chunk carries reasoning_tokens and length finish_reason when limit hits."""
    usage = payload.get("usage")
    completion_total = 0
    if isinstance(usage, dict):
        completion_total = int(usage.get("completion_tokens", 0) or 0)
        cd = dict(usage.get("completion_tokens_details") or {})
        existing = int(cd.get("reasoning_tokens", 0) or 0)
        est = estimate_thinking_tokens(completion_total, existing, think_chars, visible_chars)
        if est > 0 and existing != est:
            cd["reasoning_tokens"] = est
            usage = {**usage, "completion_tokens_details": cd}
            payload = {**payload, "usage": usage}
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        fr = choices[0].get("finish_reason")
        if fr is not None or (in_think and max_tokens > 0 and completion_total >= max_tokens):
            if hit_token_limit(fr, completion_total, max_tokens, in_think):
                ch0 = {**choices[0], "finish_reason": "length"}
                payload = {**payload, "choices": [ch0, *choices[1:]]}
    return payload


def enrich_responses_usage(
    payload: dict[str, Any],
    reasoning_chars: int,
    output_chars: int,
    *,
    max_output_tokens: int = 0,
) -> dict[str, Any]:
    """Ensure /v1/responses response usage includes output_tokens_details.reasoning_tokens."""
    if not isinstance(payload, dict):
        return payload
    target = payload.get("response") if isinstance(payload.get("response"), dict) else payload
    usage = target.get("usage")
    if not isinstance(usage, dict):
        return payload
    out_tok = int(usage.get("output_tokens", 0) or 0)
    od = dict(usage.get("output_tokens_details") or {})
    existing = int(od.get("reasoning_tokens", 0) or 0)
    # Inspect non-stream output items if counts weren't passed in
    r_chars, o_chars = reasoning_chars, output_chars
    if r_chars == 0 and o_chars == 0 and isinstance(target.get("output"), list):
        for item in target["output"]:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "reasoning":
                for c in item.get("content") or []:
                    if isinstance(c, dict):
                        r_chars += len(str(c.get("text") or ""))
            elif itype == "message":
                for c in item.get("content") or []:
                    if isinstance(c, dict):
                        o_chars += len(str(c.get("text") or ""))
            elif itype == "function_call":
                o_chars += len(str(item.get("arguments") or ""))
    est = estimate_thinking_tokens(out_tok, existing, r_chars, o_chars)
    changed = False
    new_target = dict(target)
    if est > 0 and existing != est:
        od["reasoning_tokens"] = est
        new_target["usage"] = {**usage, "output_tokens_details": od}
        changed = True
    if max_output_tokens > 0 and out_tok >= max_output_tokens and new_target.get("status") != "incomplete":
        new_target["status"] = "incomplete"
        new_target["incomplete_details"] = {"reason": "max_output_tokens"}
        changed = True
    if not changed:
        return payload
    if target is payload:
        return new_target
    return {**payload, "response": new_target}


# ── OpenAI stream → Anthropic SSE ────────────────────────────────────────

def _sse_event(event_type: str, data: dict[str, Any]) -> bytes:
    """Build one `event: X\\n` + `data: {...}\\n\\n` SSE frame."""
    return (
        f"event: {event_type}\n"
        f"data: {json.dumps(data)}\n\n"
    ).encode()


@dataclass
class AnthropicStreamState:
    """Assembles Anthropic SSE output from OpenAI chat.completion.chunk events.

    One instance per request. Caller feeds each parsed `data: {...}` object
    to `step()` and writes the returned bytes (if any) to the wire.
    """
    reasoning: ReasoningState = field(default_factory=ReasoningState)
    client_model: str = ""
    max_tokens: int = 0
    leading_iterations: list[dict[str, Any]] | None = None

    # Per-stream state
    _message_id: str = ""
    _message_started: bool = False
    _stop_reason: str = "end_turn"
    _raw_finish: str | None = None
    _think_chars: int = 0
    _visible_chars: int = 0
    _usage: dict[str, int] = field(default_factory=lambda: {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "thinking_tokens": 0,
        "audio_tokens": 0
    })
    _extra_meta: dict[str, Any] = field(default_factory=dict)

    # Set once `reasoning_content` has been seen. `deepseek-legacy` is
    # documented as emitting BOTH shapes; this build sends only the separate
    # field, but if one ever sends both, the inline copy is a duplicate of
    # thinking we have already emitted, not a second thought.
    _saw_reasoning_field: bool = False

    # Content block bookkeeping
    _next_index: int = 0
    _current_kind: str = ""   # "" | "text" | "thinking" | "tool_use"
    _current_index: int = -1

    # Tool-call assembly (OpenAI sends tool_calls with `index` field)
    _tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    # Map OpenAI tool_call.index → Anthropic content block index
    _tool_index_map: dict[int, int] = field(default_factory=dict)
    # Closed/open tracking for tool_use blocks
    _tool_closed: set = field(default_factory=set)
    # finish_reason seen; message_delta / message_stop held until the usage chunk llama.cpp sends AFTER the finish chunk
    # (or the end of the stream). Sent with zeros, Claude Code saw no context use and never auto-compacted.
    _finished: bool = False
    _stopped: bool = False

    def start_message(self) -> bytes:
        """Return the message_start frame. Call exactly once per stream."""
        if self._message_started:
            return b""
        self._message_started = True
        self._message_id = _gen_id("msg")
        msg = {
            "type": "message_start",
            "message": {
                "id": self._message_id,
                "type": "message",
                "role": "assistant",
                "model": self.client_model or "unknown",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "thinking_tokens": 0,
                    "audio_tokens": 0
                },
            },
        }
        return _sse_event("message_start", msg)

    def _open_block(self, kind: str) -> tuple[int, bytes]:
        """Open a new content block of `kind`. Returns (index, sse_bytes)."""
        idx = self._next_index
        self._next_index += 1
        self._current_kind = kind
        self._current_index = idx
        if kind == "thinking":
            block = {"type": "thinking", "thinking": ""}
        elif kind == "text":
            block = {"type": "text", "text": ""}
        else:
            # tool_use is opened via a separate path (_open_tool_block)
            raise ValueError(f"use _open_tool_block for {kind}")
        return idx, _sse_event("content_block_start", {
            "type": "content_block_start",
            "index": idx,
            "content_block": block,
        })

    def _open_tool_block(self, tool_id: str, tool_name: str) -> tuple[int, bytes]:
        idx = self._next_index
        self._next_index += 1
        self._current_kind = "tool_use"
        self._current_index = idx
        return idx, _sse_event("content_block_start", {
            "type": "content_block_start",
            "index": idx,
            "content_block": {
                "type": "tool_use",
                "id": tool_id,
                "name": tool_name,
                "input": {},
            },
        })

    def _close_current(self) -> bytes:
        """Close the currently open content block (if any)."""
        if self._current_index < 0:
            return b""
        out = _sse_event("content_block_stop", {
            "type": "content_block_stop",
            "index": self._current_index,
        })
        # If a tool block, also emit an empty signature / input_json completion
        self._current_kind = ""
        self._current_index = -1
        return out

    def step(self, chunk: dict[str, Any]) -> bytes:
        """Consume one OpenAI chat.completion.chunk and return SSE bytes (may be empty)."""
        out = bytearray()

        if not self._message_started:
            out += self.start_message()

        # Always capture usage if present in any chunk
        usage = chunk.get("usage")
        if self._stopped:
            return bytes(out)
        if usage:
            prompt_total = int(usage.get("prompt_tokens", 0) or 0)
            completion_total = int(usage.get("completion_tokens", 0) or 0)

            # OpenAI/llama.cpp breakdown
            pd = usage.get("prompt_tokens_details") or {}
            cd = usage.get("completion_tokens_details") or {}
            cached = int(pd.get("cached_tokens", 0) or 0)
            reasoning = int(cd.get("reasoning_tokens", 0) or 0)
            audio = int(pd.get("audio_tokens", 0) or 0) + int(cd.get("audio_tokens", 0) or 0)

            self._usage["input_tokens"] = prompt_total - cached
            self._usage["output_tokens"] = completion_total
            self._usage["cache_read_input_tokens"] = cached
            self._usage["cache_creation_input_tokens"] = 0
            self._usage["thinking_tokens"] = estimate_thinking_tokens(
                completion_total,
                reasoning,
                self._think_chars + self.reasoning.thinking_chars,
                self._visible_chars,
            )
            self._usage["audio_tokens"] = audio
            if hit_token_limit(self._raw_finish, completion_total, self.max_tokens, self.reasoning.in_think):
                self._stop_reason = "max_tokens"

        # Capture all other non-OpenAI metadata from llama.cpp (timings, id_slot, etc)
        for k, v in chunk.items():
            if k not in ["id", "object", "created", "model", "choices", "usage"]:
                self._extra_meta[k] = v

        choices = chunk.get("choices", [])
        if not choices:
            if usage and self._finished:
                out += self.finish()
            return bytes(out)

        choice = choices[0]
        delta = choice.get("delta", {}) or {}
        finish = choice.get("finish_reason")

        # ── Handle tool_calls delta ─────────────────────────────────────
        for tc in delta.get("tool_calls", []) or []:
            ti = tc.get("index", 0)
            entry = self._tool_calls.setdefault(ti, {
                "id": tc.get("id", _gen_id("call")),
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

            # First time we see this call — close prior block, open tool block
            if ti not in self._tool_index_map:
                # Flush any pending reasoning buffer before switching blocks
                for kind, text in self.reasoning.flush():
                    out += self._emit_text_like(kind, text)

                if self._current_index >= 0:
                    out += self._close_current()

                idx, b = self._open_tool_block(entry["id"], entry["name"] or "")
                self._tool_index_map[ti] = idx
                out += b
            else:
                # Name may still be arriving piecemeal — skip; we don't need
                # to re-emit content_block_start. (OpenAI usually sends the
                # full name in the first chunk.)
                pass

            # Stream arguments as input_json_delta on the mapped index
            if "arguments" in fn and fn["arguments"]:
                self._visible_chars += len(fn["arguments"])
                anth_idx = self._tool_index_map[ti]
                out += _sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": anth_idx,
                    "delta": {"type": "input_json_delta", "partial_json": fn["arguments"]},
                })

        # ── Handle separated reasoning delta ────────────────────────────
        # llama.cpp's default `--reasoning-format deepseek` puts the model's
        # thinking HERE instead of inlining <think> tags in `content`. Same
        # destination either way; this shape just arrives pre-split, so it
        # bypasses ReasoningState rather than being parsed by it. Handling
        # both is what makes the proxy indifferent to `reasoning_format`.
        rc = delta.get("reasoning_content")
        if isinstance(rc, str) and rc:
            self._saw_reasoning_field = True
            self._think_chars += len(rc)
            if self.reasoning.emit_thinking:
                if self._current_kind == "tool_use":
                    out += self._close_current()
                out += self._emit_text_like("thinking", rc)

        # ── Handle text content delta ───────────────────────────────────
        content = delta.get("content")
        if content is not None and content != "":
            # If we're currently in a tool block, close it; text resumes
            if self._current_kind == "tool_use":
                out += self._close_current()

            for kind, text in self.reasoning.push(content):
                if kind == "thinking" and self._saw_reasoning_field:
                    continue  # already emitted from reasoning_content
                if kind == "text":
                    self._visible_chars += len(text)
                out += self._emit_text_like(kind, text)

        # ── Handle finish_reason ────────────────────────────────────────
        if finish:
            was_in_think = self.reasoning.in_think
            # Flush reasoning buffer
            for kind, text in self.reasoning.flush():
                if kind == "text":
                    self._visible_chars += len(text)
                out += self._emit_text_like(kind, text)

            if self._current_index >= 0:
                out += self._close_current()

            self._raw_finish = finish
            if hit_token_limit(finish, self._usage["output_tokens"], self.max_tokens, was_in_think):
                self._stop_reason = "max_tokens"
            else:
                self._stop_reason = _finish_reason_to_anthropic(finish)
            self._finished = True
            if usage:  # usage in the finish chunk itself: nothing to wait for
                out += self.finish()

        return bytes(out)

    def finish(self, *, force: bool = False) -> bytes:
        """message_delta (stop reason + usage + llama.cpp metadata) and message_stop, once.

        Sent when the usage chunk arrives after finish_reason, or at the end of the stream (`[DONE]`)
        when `force=True` or finish_reason was already observed.
        """
        if self._stopped or (not self._finished and not force):
            return b""
        out = bytearray()
        if not self._finished:
            was_in_think = self.reasoning.in_think
            for kind, text in self.reasoning.flush():
                if kind == "text":
                    self._visible_chars += len(text)
                out += self._emit_text_like(kind, text)
            if self._current_index >= 0:
                out += self._close_current()
            if hit_token_limit(self._raw_finish, self._usage["output_tokens"], self.max_tokens, was_in_think):
                self._stop_reason = "max_tokens"
            self._finished = True
        self._stopped = True
        # Re-sync thinking_tokens after final flush
        if self._usage["thinking_tokens"] == 0:
            self._usage["thinking_tokens"] = estimate_thinking_tokens(
                self._usage["output_tokens"],
                0,
                self._think_chars + self.reasoning.thinking_chars,
                self._visible_chars,
            )
        usage_out: dict[str, Any] = {
            "input_tokens":  self._usage["input_tokens"],
            "output_tokens": self._usage["output_tokens"],
            "cache_read_input_tokens": self._usage["cache_read_input_tokens"],
            "cache_creation_input_tokens": self._usage["cache_creation_input_tokens"],
            "thinking_tokens": self._usage["thinking_tokens"],
            "audio_tokens": self._usage["audio_tokens"],
        }
        if self.leading_iterations:
            usage_out["iterations"] = [*self.leading_iterations, {
                "type": "message",
                "input_tokens": self._usage["input_tokens"],
                "output_tokens": self._usage["output_tokens"],
                "cache_read_input_tokens": self._usage["cache_read_input_tokens"],
                "cache_creation_input_tokens": self._usage["cache_creation_input_tokens"],
            }]
        delta_payload: dict[str, Any] = {
            "type": "message_delta",
            "delta": {"stop_reason": self._stop_reason, "stop_sequence": None},
            "usage": usage_out,
        }
        # Spread timings, id_slot, generation_settings etc. into the payload
        delta_payload.update(self._extra_meta)
        out += _sse_event("message_delta", delta_payload)
        out += _sse_event("message_stop", {"type": "message_stop"})

        return bytes(out)

    def _emit_text_like(self, kind: str, text: str) -> bytes:
        """Emit a text or thinking delta, opening a new block if needed."""
        out = bytearray()
        # If current block is wrong kind, close it first
        if self._current_kind != kind:
            if self._current_index >= 0:
                out += self._close_current()
            _, b = self._open_block(kind)
            out += b

        delta_type = "thinking_delta" if kind == "thinking" else "text_delta"
        delta_field = "thinking" if kind == "thinking" else "text"
        out += _sse_event("content_block_delta", {
            "type": "content_block_delta",
            "index": self._current_index,
            "delta": {"type": delta_type, delta_field: text},
        })
        return bytes(out)


def _finish_reason_to_anthropic(reason: str) -> str:
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "stop_sequence",
        "function_call": "tool_use",
    }.get(reason, "end_turn")


def emit_anthropic_status_block(text: str, index: int) -> bytes:
    """Synthesize a short text content block carrying a status line.

    Used by the proxy to show ● / └ tool-call visibility inline between
    intercept rounds. The block is fully self-contained (start + delta +
    stop) so clients' content arrays stay well-formed.
    """
    return (
        _sse_event("content_block_start", {
            "type": "content_block_start", "index": index,
            "content_block": {"type": "text", "text": ""},
        })
        + _sse_event("content_block_delta", {
            "type": "content_block_delta", "index": index,
            "delta": {"type": "text_delta", "text": text + "\n\n"},
        })
        + _sse_event("content_block_stop", {
            "type": "content_block_stop", "index": index,
        })
    )


def emit_openai_status_chunk(text: str, model: str, completion_id: str) -> bytes:
    """Synthesize an OpenAI streaming chunk carrying a status line.

    OpenAI clients display role:"assistant" content deltas in sequence —
    prepending the status text before the real model output gives the same
    visual effect as Anthropic's synthetic content blocks.
    """
    chunk = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "delta": {"content": text + "\n\n"},
            "finish_reason": None,
        }],
    }
    return f"data: {json.dumps(chunk)}\n\n".encode()


# ── OpenAI response → Anthropic (non-stream) ─────────────────────────────

def openai_response_to_anthropic(
    body: dict[str, Any],
    *,
    reasoning_cfg: dict[str, Any] | None = None,
    client_model: str = "",
    max_tokens: int = 0,
) -> dict[str, Any]:
    """Convert a complete OpenAI chat.completion response into an Anthropic
    /v1/messages response.
    """
    reasoning_cfg = reasoning_cfg or {}
    reasoning = ReasoningState(
        start_tag=reasoning_cfg.get("start", "<think>"),
        end_tag=reasoning_cfg.get("end", "</think>"),
        emit_thinking=reasoning_cfg.get("emit_thinking_blocks", True),
        enabled=reasoning_cfg.get("enabled", True),
    )

    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message", {}) or {}

    content_blocks: list[dict[str, Any]] = []

    # Separated reasoning (`--reasoning-format deepseek`) arrives in its own
    # field, already split — no <think> parsing needed. Emitted before the
    # text so the thinking block leads, as it does in the inlined shape.
    rc = message.get("reasoning_content")
    saw_reasoning_field = isinstance(rc, str) and bool(rc)
    think_chars = len(rc) if saw_reasoning_field else 0
    visible_chars = 0
    if saw_reasoning_field and reasoning.emit_thinking:
        content_blocks.append({"type": "thinking", "thinking": rc, "signature": ""})

    # Text content — run through reasoning state machine to split thinking/text
    text = message.get("content") or ""
    if isinstance(text, list):
        # Rare: content arrays in non-stream response — flatten
        text = "".join(
            p.get("text", "") for p in text if isinstance(p, dict) and p.get("type") == "text"
        )

    if text:
        text_buf = ""
        think_buf = ""
        for kind, chunk in (*reasoning.push(text), *reasoning.flush()):
            if kind == "thinking":
                think_buf += chunk
            else:
                text_buf += chunk
        if not saw_reasoning_field:
            think_chars += reasoning.thinking_chars
        visible_chars += len(text_buf)
        if think_buf and not saw_reasoning_field:
            content_blocks.append({"type": "thinking", "thinking": think_buf, "signature": ""})
        if text_buf:
            content_blocks.append({"type": "text", "text": text_buf})

    # Tool calls
    for tc in message.get("tool_calls", []) or []:
        fn = tc.get("function", {}) or {}
        raw_args = fn.get("arguments", "{}") or "{}"
        visible_chars += len(raw_args)
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError:
            args = {}
        content_blocks.append({
            "type": "tool_use",
            "id": tc.get("id", _gen_id("call")),
            "name": fn.get("name", ""),
            "input": args,
        })

    if not content_blocks:
        content_blocks.append({"type": "text", "text": ""})

    usage = body.get("usage") or {}
    prompt_total = int(usage.get("prompt_tokens", 0) or 0)
    completion_total = int(usage.get("completion_tokens", 0) or 0)

    pd = usage.get("prompt_tokens_details") or {}
    cd = usage.get("completion_tokens_details") or {}
    cached = int(pd.get("cached_tokens", 0) or 0)
    reasoning_tok = estimate_thinking_tokens(
        completion_total, int(cd.get("reasoning_tokens", 0) or 0), think_chars, visible_chars
    )
    audio = int(pd.get("audio_tokens", 0) or 0) + int(cd.get("audio_tokens", 0) or 0)
    raw_finish = choice.get("finish_reason") or "stop"
    stop_reason = (
        "max_tokens"
        if hit_token_limit(raw_finish, completion_total, max_tokens, reasoning.in_think)
        else _finish_reason_to_anthropic(raw_finish)
    )

    out = {
        "id": body.get("id") or _gen_id("msg"),
        "type": "message",
        "role": "assistant",
        "model": client_model or body.get("model", "unknown"),
        "content": content_blocks,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": prompt_total - cached,
            "output_tokens": completion_total,
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": 0,
            "thinking_tokens": reasoning_tok,
            "audio_tokens": audio,
        },
    }
    # Capture all other non-OpenAI metadata from llama.cpp (timings, id_slot, etc)
    for k, v in body.items():
        if k not in ["id", "choices", "usage", "model", "object", "created"]:
            out[k] = v
    return out


# ── OpenAI response → Anthropic (count_tokens) ───────────────────────────

def openai_tokenize_to_count_tokens(token_count: int) -> dict[str, Any]:
    return {"input_tokens": token_count}


# ── Model list conversions ───────────────────────────────────────────────

def _attach_ctx_fields(entry: dict[str, Any], name: str, ctx_for: Any) -> dict[str, Any]:
    if not callable(ctx_for):
        return entry
    try:
        res = ctx_for(name)
    except Exception:
        return entry
    if isinstance(res, tuple):
        served, conv = int(res[0] or 0), int(res[1] or 0)
    else:
        served = int(res or 0)
        conv = served
    if served > 0:
        entry["ctx_size"] = served
        entry["n_ctx"] = served
        entry["context_length"] = served
        entry["max_context_length"] = served
    if conv > 0:
        entry["conversation_ctx"] = conv
    return entry


def openai_models_to_anthropic(
    openai_data: dict,
    aliases: dict[str, str],
    ctx_for: Any = None,
) -> dict:
    """Convert llama.cpp `/v1/models` (OpenAI shape) to Anthropic shape.

    Prepends every alias key from `proxy.model_mapping` so clients see
    familiar Claude-ish names.
    """
    from datetime import datetime, timezone

    models: list[dict[str, Any]] = []

    for alias in aliases.keys():
        display = alias.replace("-", " ").replace("_", " ").title()
        models.append(_attach_ctx_fields({
            "id": alias,
            "type": "model",
            "display_name": display,
            "created_at": "2024-01-01T00:00:00Z",
        }, alias, ctx_for))

    for m in openai_data.get("data", []):
        created_ts = m.get("created", 0)
        try:
            created_at = datetime.fromtimestamp(
                int(created_ts), tz=timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, ValueError, TypeError):
            created_at = "2024-01-01T00:00:00Z"

        model_id = m.get("id", "unknown")
        display = model_id.replace("-", " ").replace("_", " ").title()
        item: dict[str, Any] = {
            "id": model_id,
            "type": "model",
            "display_name": display,
            "created_at": created_at,
        }
        for k in ("ctx_size", "n_ctx", "context_length", "max_context_length", "conversation_ctx"):
            if k in m:
                item[k] = m[k]
        models.append(_attach_ctx_fields(item, model_id, ctx_for))

    return {
        "data": models,
        "has_more": False,
        "first_id": models[0]["id"] if models else "",
        "last_id": models[-1]["id"] if models else "",
    }


def build_openai_models(
    registered: Iterable[str],
    aliases: dict[str, str],
    ctx_for: Any = None,
) -> dict[str, Any]:
    """Build an OpenAI-shape /v1/models response from our registry + aliases."""
    seen: set[str] = set()
    data: list[dict[str, Any]] = []
    for name in list(aliases.keys()) + list(registered):
        if name in seen:
            continue
        seen.add(name)
        data.append(_attach_ctx_fields({
            "id": name,
            "object": "model",
            "created": 0,
            "owned_by": "telecode",
        }, name, ctx_for))
    return {"object": "list", "data": data}



# ═══════════════════════════════════════════════════════════════════════
# Gemini (generativelanguage v1beta) ↔ internal
# ═══════════════════════════════════════════════════════════════════════
#
# Third client protocol, same rule as the other two: the Gemini request is
# translated to the internal OpenAI shape, runs through the unchanged pipeline
# (profiles, model mapping, managed tools, intercept loop), and only the
# outbound framing is Gemini's. Verified against Antigravity's `agy` 1.2.x
# (google-genai-sdk 1.71, Go), which is the client this exists for:
#
#   * tools arrive as `functionDeclarations[].parametersJsonSchema` — plain
#     JSON Schema. The older `parameters` field uses Gemini's OpenAPI subset
#     ("STRING"/"OBJECT", `nullable`), converted by _gemini_schema_to_json.
#   * `functionResponse` parts arrive under role **model**, not user/function —
#     so a functionResponse part becomes a `role:"tool"` message whatever the
#     role of the Content carrying it.
#   * prior-turn thinking is replayed as `{"text":…, "thought": true}` parts
#     (dropped per `drop_prior_thinking`, like Anthropic thinking blocks).
#   * the genai SDK's SSE reader rejects any line not starting with `data:`
#     ("iterateResponseStream: invalid stream chunk: : keepalive"), so the
#     heartbeat must not send SSE comments — `data: {}` (an empty
#     GenerateContentResponse) is what it tolerates. See GEMINI_KEEPALIVE.

GEMINI_KEEPALIVE = b"data: {}\n\n"

_GEMINI_TYPE_MAP = {
    "STRING": "string", "NUMBER": "number", "INTEGER": "integer",
    "BOOLEAN": "boolean", "ARRAY": "array", "OBJECT": "object", "NULL": "null",
}
# OpenAPI-subset keys Gemini accepts that JSON Schema either spells
# differently or that llama.cpp's schema→grammar converter has no use for.
_GEMINI_SCHEMA_DROP = {"propertyOrdering", "nullable", "$schema", "example"}


def _clean_json_schema(schema: Any) -> Any:
    """Normalize JSON Schema / Gemini OpenAPI subset schema for llama-server grammar."""
    if isinstance(schema, list):
        return [_clean_json_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _GEMINI_SCHEMA_DROP:
            continue
        if k == "type":
            if isinstance(v, str):
                t = _GEMINI_TYPE_MAP.get(v.upper(), v.lower())
                if t != "type_unspecified":
                    out["type"] = t
            else:
                out["type"] = v
        elif k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _clean_json_schema(pv) for pk, pv in v.items()}
        elif k in ("$defs", "definitions") and isinstance(v, dict):
            out[k] = {dk: _clean_json_schema(dv) for dk, dv in v.items()}
        elif k in ("items", "anyOf", "oneOf", "allOf", "not", "additionalProperties", "prefixItems"):
            out[k] = _clean_json_schema(v)
        else:
            out[k] = v
    if schema.get("nullable") is True and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
    return out


_gemini_schema_to_json = _clean_json_schema


def _normalize_response_format(fmt: Any) -> dict[str, Any] | None:
    """Normalize OpenAI, Anthropic (output_config.format), or Responses format specs into OpenAI response_format."""
    if not isinstance(fmt, dict):
        return None
    ftype = str(fmt.get("type") or "").strip().lower()
    if ftype in ("text", "json_object"):
        return {"type": ftype}
    if ftype == "json_schema" or "json_schema" in fmt or "schema" in fmt:
        js = fmt.get("json_schema") if isinstance(fmt.get("json_schema"), dict) else {}
        schema = js.get("schema") if "schema" in js else fmt.get("schema")
        if isinstance(schema, dict):
            name = str(js.get("name") or fmt.get("name") or "response")
            strict = js.get("strict") if "strict" in js else fmt.get("strict", True)
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": name,
                    "strict": bool(strict),
                    "schema": _clean_json_schema(schema),
                },
            }
        return {"type": "json_object"}
    return fmt


def _apply_default_structured_output(out: dict[str, Any], defaults: dict[str, Any]) -> None:
    so = defaults.get("structured_output")
    if isinstance(so, dict) and so.get("enabled"):
        if so.get("schema"):
            out["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": _clean_json_schema(so["schema"])},
            }
        elif so.get("grammar"):
            out["grammar"] = so["grammar"]


def _gemini_parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, dict):
        parts = content.get("parts")
        return [p for p in parts if isinstance(p, dict)] if isinstance(parts, list) else []
    if isinstance(content, str):
        return [{"text": content}]
    return []


def _gemini_inline_to_openai(mime: str, data: str) -> dict[str, Any] | None:
    """inlineData → OpenAI content part (image_url / input_video / input_audio / text)."""
    mime = (mime or "").lower()
    if mime.startswith("image/"):
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
    if mime.startswith("video/"):
        return _video_part_from_b64(data)
    if mime.startswith("audio/"):
        return _audio_part_from_b64(data)
    if mime.startswith("text/") or mime in ("application/json", "application/xml"):
        import base64
        try:
            return {"type": "text", "text": base64.b64decode(data).decode("utf-8", "replace")}
        except Exception:
            return None
    return {"type": "text",
            "text": f"[attachment of type {mime or 'unknown'} omitted — not supported by the local model]"}


def _gemini_user_parts_to_openai(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in parts:
        if p.get("thought"):
            continue  # a user turn has no business carrying thoughts
        if isinstance(p.get("text"), str):
            out.append({"type": "text", "text": p["text"]})
        elif isinstance(p.get("inlineData"), dict):
            d = p["inlineData"]
            part = _gemini_inline_to_openai(d.get("mimeType", ""), d.get("data", ""))
            if part:
                out.append(part)
        elif isinstance(p.get("fileData"), dict):
            # Remote http(s) URIs were already inlined by server.py's
            # _inline_media_urls (SSRF-guarded). Anything left is a gs:// or
            # Files-API reference we cannot resolve.
            uri = p["fileData"].get("fileUri", "")
            out.append({"type": "text", "text": f"[file reference {uri} could not be resolved]"})
        elif isinstance(p.get("executableCode"), dict):
            ec = p["executableCode"]
            out.append({"type": "text",
                        "text": f"```{(ec.get('language') or '').lower()}\n{ec.get('code', '')}\n```"})
        elif isinstance(p.get("codeExecutionResult"), dict):
            out.append({"type": "text", "text": str(p["codeExecutionResult"].get("output", ""))})
    return out


def _collapse_parts(parts: list[dict[str, Any]]) -> Any:
    if all(p.get("type") == "text" for p in parts):
        return "".join(p["text"] for p in parts)
    return parts


def _gemini_function_response_text(fr: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """functionResponse → (tool message text, lifted media parts)."""
    resp = fr.get("response")
    if isinstance(resp, dict) and set(resp) == {"output"} and isinstance(resp["output"], str):
        text = resp["output"]
    elif isinstance(resp, dict) and set(resp) == {"error"} and isinstance(resp["error"], str):
        text = f"ERROR: {resp['error']}"
    elif resp is None:
        text = ""
    else:
        text = json.dumps(resp, ensure_ascii=False)
    lifted: list[dict[str, Any]] = []
    for p in fr.get("parts") or []:
        if isinstance(p, dict) and isinstance(p.get("inlineData"), dict):
            d = p["inlineData"]
            part = _gemini_inline_to_openai(d.get("mimeType", ""), d.get("data", ""))
            if part and part.get("type") != "text":
                lifted.append(part)
    if lifted and not text:
        text = f"[{len(lifted)} attachment(s) from this tool attached in next message]"
    return text, lifted


def _gemini_contents_to_openai(
    contents: list[Any],
    *,
    drop_prior_thinking: bool,
    think_start: str,
    think_end: str,
) -> list[dict[str, Any]]:
    """Gemini `contents[]` → OpenAI messages.

    Tool-call ids: Gemini ids are optional. Every functionCall gets one (its
    own, else generated), and a functionResponse without an id is paired with
    the oldest still-open call of the same name — the order Gemini itself
    requires them in.
    """
    messages: list[dict[str, Any]] = []
    open_calls: list[tuple[str, str]] = []   # (id, name) awaiting a response
    # A call or response without an id gets one from its position, not a random one: the same history must
    # translate to the same messages on every request (a template that renders ids would otherwise see the
    # whole history change, and so would any later prefix comparison).
    n_gen = 0

    def _pos_id() -> str:
        nonlocal n_gen
        n_gen += 1
        return f"call_g{n_gen}"

    for content in contents or []:
        if not isinstance(content, dict):
            continue
        role = content.get("role") or "user"
        parts = _gemini_parts(content)

        # Function responses first: they close the previous assistant turn,
        # whatever role they ride under (agy sends them as role "model").
        lifted_all: list[dict[str, Any]] = []
        for p in parts:
            fr = p.get("functionResponse")
            if not isinstance(fr, dict):
                continue
            name = fr.get("name", "")
            cid = fr.get("id") or ""
            if cid:
                open_calls = [c for c in open_calls if c[0] != cid]
            else:
                for i, (oid, oname) in enumerate(open_calls):
                    if oname == name:
                        cid = oid
                        del open_calls[i]
                        break
                else:
                    cid = _pos_id()
            text, lifted = _gemini_function_response_text(fr)
            messages.append({"role": "tool", "tool_call_id": cid, "content": text})
            lifted_all.extend(lifted)
        if lifted_all:
            messages.append({"role": "user", "content": lifted_all})

        rest = [p for p in parts if "functionResponse" not in p]
        if not rest:
            continue

        if role == "model":
            text_parts: list[str] = []
            thinking: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for p in rest:
                if isinstance(p.get("functionCall"), dict):
                    fc = p["functionCall"]
                    cid = fc.get("id") or _pos_id()
                    open_calls.append((cid, fc.get("name", "")))
                    tool_calls.append({
                        "id": cid,
                        "type": "function",
                        "function": {"name": fc.get("name", ""),
                                     "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False)},
                    })
                elif isinstance(p.get("text"), str):
                    if p.get("thought"):
                        if not drop_prior_thinking and p["text"]:
                            thinking.append(p["text"])
                    else:
                        text_parts.append(p["text"])
                elif isinstance(p.get("executableCode"), dict):
                    ec = p["executableCode"]
                    text_parts.append(f"```{(ec.get('language') or '').lower()}\n{ec.get('code', '')}\n```")
            text = "".join(text_parts)
            if text or tool_calls or thinking:
                msg: dict[str, Any] = {"role": "assistant",
                                       "content": text if text else (None if tool_calls else "")}
                if thinking:
                    # reasoning_content: the chat template renders it as the model generated it (see
                    # _decompose_anthropic_message)
                    msg["reasoning_content"] = "\n\n".join(thinking)
                if tool_calls:
                    msg["tool_calls"] = tool_calls
                messages.append(msg)
        else:
            oparts = _gemini_user_parts_to_openai(rest)
            if oparts:
                messages.append({"role": "user", "content": _collapse_parts(oparts)})
    return messages


def _gemini_tools_to_openai(tools: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        decls = t.get("functionDeclarations") or t.get("function_declarations") or []
        for fd in decls:
            if not isinstance(fd, dict) or not fd.get("name"):
                continue
            if "parametersJsonSchema" in fd:
                params = _gemini_schema_to_json(fd.get("parametersJsonSchema"))
            elif "parameters" in fd:
                params = _gemini_schema_to_json(fd.get("parameters"))
            else:
                params = None
            if not isinstance(params, dict) or not params:
                params = {"type": "object", "properties": {}}
            out.append({
                "type": "function",
                "function": {"name": fd["name"],
                             "description": fd.get("description", "") or "",
                             "parameters": params},
            })
        other = [k for k in t if k not in ("functionDeclarations", "function_declarations")]
        if other:
            # googleSearch / codeExecution / urlContext are Google-hosted tools
            # with no local equivalent; the managed web_search covers one.
            log.info("gemini: ignoring non-function tool(s) %s", other)
    return out


def _gemini_tool_config_to_openai(
    tool_config: Any, tools: list[dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]]]:
    fcc = tool_config.get("functionCallingConfig") if isinstance(tool_config, dict) else None
    if not isinstance(fcc, dict):
        return None, tools
    mode = str(fcc.get("mode", "")).upper()
    allowed = [n for n in (fcc.get("allowedFunctionNames") or []) if isinstance(n, str)]
    if mode == "NONE":
        return "none", tools
    if mode == "ANY":
        # every tool stays declared (the tool list is the start of the prompt); the grammar narrows the choice
        known = {t["function"]["name"] for t in tools}
        names = [n for n in allowed if n in known]
        if len(names) == 1:
            return _named_tool_choice(names[0]), tools
        if names:
            return _allowed_tools_choice(names), tools
        return "required", tools
    if mode in ("AUTO", "VALIDATED"):
        return "auto", tools
    return None, tools


def _gemini_thinking_effort(gen: dict[str, Any]) -> tuple[str | None, int | None, bool]:
    """generationConfig.thinkingConfig → (effort, explicit budget, include_thoughts)."""
    tc = gen.get("thinkingConfig") if isinstance(gen.get("thinkingConfig"), dict) else {}
    include = bool(tc.get("includeThoughts", False))
    level = tc.get("thinkingLevel")
    if isinstance(level, str) and level:
        return level.lower(), None, include
    budget = tc.get("thinkingBudget")
    try:
        budget = int(budget) if budget is not None else None
    except (TypeError, ValueError):
        budget = None
    if budget is None or budget < 0:
        return None, None, include       # -1 = dynamic: the model decides
    if budget == 0:
        return "none", None, include
    if budget < 1000:
        eff = "low"
    elif budget > 20000:
        eff = "max"
    elif budget > 10000:
        eff = "high"
    else:
        eff = "medium"
    return eff, budget, include


def gemini_request_to_internal(
    body: dict[str, Any],
    *,
    inference_defaults: dict[str, Any] | None = None,
    system_mode: str | None = None,
) -> dict[str, Any]:
    """Translate a Gemini generateContent body into the internal OpenAI body.

    `body["model"]` and `body["stream"]` are set by the route handler (Gemini
    carries both in the URL, not the body). Precedence is the same as the
    other two protocols: request body > per-model > top-level defaults.
    """
    body = drop_cache_control(copy.deepcopy(body))
    body.pop("cachedContent", None)   # Gemini context caching — llama.cpp has its own
    defaults = inference_defaults or {}
    gen = body.get("generationConfig") or body.get("generation_config") or {}
    if not isinstance(gen, dict):
        gen = {}

    effort, direct_budget, include_thoughts = _gemini_thinking_effort(gen)
    entry = _resolve_reasoning_effort(effort, defaults)

    reasoning_cfg = defaults.get("reasoning") or {}
    think_start = str(reasoning_cfg.get("start", "<think>") or "<think>")
    think_end = str(reasoning_cfg.get("end", "</think>") or "</think>")

    messages: list[dict[str, Any]] = []
    sys_parts = _gemini_parts(body.get("systemInstruction") or body.get("system_instruction"))
    sys_text = "\n\n".join(p["text"] for p in sys_parts
                           if isinstance(p.get("text"), str) and p["text"].strip())
    if sys_text:
        messages.append({"role": "system", "content": sys_text})
    messages.extend(_gemini_contents_to_openai(
        body.get("contents") or [],
        drop_prior_thinking=bool(defaults.get("drop_prior_thinking", True)),
        think_start=think_start, think_end=think_end,
    ))
    messages = _normalize_system_messages(messages, system_mode)

    out: dict[str, Any] = {
        "model": body.get("model", ""),
        "messages": messages,
        "stream": bool(body.get("stream", False)),
    }

    _apply_model_chat_template_kwargs(out, defaults)
    _apply_thinking_mode(out, defaults)
    _apply_reasoning_effort_template(out, defaults, effort)
    nudge = _apply_effort_entry(entry, out, defaults)
    # An explicit thinkingBudget is honoured only behind the same gate as the
    # effort map's budget (thinking_budget.enabled, off by default): agy sends
    # 1024 on some calls, which would otherwise silently cap a local model's
    # reasoning at a number tuned for Gemini.
    budget_cfg = defaults.get("thinking_budget")
    budget_on = bool(budget_cfg.get("enabled")) if isinstance(budget_cfg, dict) else bool(budget_cfg)
    if direct_budget is not None and budget_on:
        out["thinking_budget_tokens"] = max(1, direct_budget)
    if nudge:
        out["messages"] = _add_system_nudge(out["messages"], nudge)

    def _pick(gkey: str, dkey: str) -> Any:
        if gen.get(gkey) is not None:
            return gen[gkey]
        return defaults.get(dkey)

    for gkey, okey in (("temperature", "temperature"), ("topP", "top_p"), ("topK", "top_k"),
                       ("presencePenalty", "presence_penalty"),
                       ("frequencyPenalty", "frequency_penalty")):
        v = _pick(gkey, okey)
        if v is not None:
            out[okey] = v
    for dkey in ("min_p", "repeat_penalty"):
        if defaults.get(dkey) is not None:
            out[dkey] = defaults[dkey]
    if gen.get("seed") is not None:
        out["seed"] = gen["seed"]

    max_tokens = _pick("maxOutputTokens", "max_tokens")
    if max_tokens is not None:
        cur = out.get("max_tokens")   # an effort entry may already have capped it
        if isinstance(cur, int) and cur > 0 and isinstance(max_tokens, int) and max_tokens > 0:
            max_tokens = min(cur, max_tokens)
        out["max_tokens"] = max_tokens

    stops = gen.get("stopSequences") or defaults.get("stop") or []
    if stops:
        out["stop"] = list(stops)

    tools = _gemini_tools_to_openai(body.get("tools"))
    tc, tools = _gemini_tool_config_to_openai(body.get("toolConfig") or body.get("tool_config"), tools)
    if tools:
        out["tools"] = tools
    if tc is not None:
        out["tool_choice"] = tc

    mime = str(gen.get("responseMimeType") or "").strip().lower()
    schema = gen.get("responseJsonSchema") or gen.get("responseSchema")
    if mime == "application/json" or schema:
        if isinstance(schema, dict):
            out["response_format"] = _normalize_response_format({"type": "json_schema", "schema": schema})
        else:
            out["response_format"] = {"type": "json_object"}
    else:
        _apply_default_structured_output(out, defaults)

    if out["stream"]:
        out["stream_options"] = {"include_usage": True}
    out["cache_prompt"] = True
    # Gemini's default is includeThoughts=false: thoughts are not returned
    # unless asked for, so the adapter drops them rather than surfacing them.
    out["_telecode_hints"] = {"emit_thinking_blocks": include_thoughts}
    return out


def _finish_reason_to_gemini(reason: str | None) -> str:
    return {
        "stop": "STOP", "tool_calls": "STOP", "function_call": "STOP",
        "length": "MAX_TOKENS", "content_filter": "SAFETY",
    }.get(reason or "stop", "STOP")


def _usage_to_gemini(
    usage: dict[str, Any] | None,
    *,
    think_chars: int = 0,
    visible_chars: int = 0,
) -> dict[str, Any]:
    usage = usage or {}
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    pd = usage.get("prompt_tokens_details") or {}
    cd = usage.get("completion_tokens_details") or {}
    thoughts = estimate_thinking_tokens(
        completion, int(cd.get("reasoning_tokens", 0) or 0), think_chars, visible_chars
    )
    out = {
        "promptTokenCount": prompt,
        "candidatesTokenCount": max(0, completion - thoughts),  # Gemini counts thoughts apart; the total has both
        "totalTokenCount": prompt + completion,
    }
    cached = int(pd.get("cached_tokens", 0) or 0)
    if cached:
        out["cachedContentTokenCount"] = cached
    if thoughts:
        out["thoughtsTokenCount"] = thoughts
    return out


def _gemini_function_call_part(name: str, arguments: str, call_id: str) -> dict[str, Any]:
    try:
        args = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        args = {"_raw_arguments": arguments}
    if not isinstance(args, dict):
        args = {"value": args}
    return {"functionCall": {"id": call_id, "name": name, "args": args}}


@dataclass
class GeminiStreamState:
    """Assembles Gemini `streamGenerateContent` chunks from OpenAI chunks.

    Text and thought deltas stream as they arrive. Function calls do not: a
    Gemini functionCall part carries complete `args`, so the OpenAI argument
    fragments are assembled and emitted whole. The finishing parts are held
    back until `finish()` so they share one chunk with `finishReason` and
    `usageMetadata` — llama.cpp sends the usage chunk AFTER the finish chunk.
    """
    reasoning: ReasoningState = field(default_factory=ReasoningState)
    client_model: str = ""
    response_id: str = ""
    max_tokens: int = 0

    _saw_reasoning_field: bool = False
    _think_chars: int = 0
    _visible_chars: int = 0
    _was_in_think: bool = False
    _tool_calls: dict[int, dict[str, Any]] = field(default_factory=dict)
    _tool_order: list[int] = field(default_factory=list)
    _finish: str | None = None
    _usage: dict[str, Any] = field(default_factory=dict)
    _held: list[dict[str, Any]] = field(default_factory=list)

    def _chunk(self, parts: list[dict[str, Any]], *, final: bool = False) -> bytes:
        cand: dict[str, Any] = {"content": {"role": "model", "parts": parts}, "index": 0}
        payload: dict[str, Any] = {"candidates": [cand]}
        if final:
            comp = int((self._usage or {}).get("completion_tokens", 0) or 0)
            finish_str = "length" if hit_token_limit(self._finish, comp, self.max_tokens, self._was_in_think or self.reasoning.in_think) else self._finish
            cand["finishReason"] = _finish_reason_to_gemini(finish_str)
            payload["usageMetadata"] = _usage_to_gemini(
                self._usage,
                think_chars=self._think_chars + self.reasoning.thinking_chars,
                visible_chars=self._visible_chars,
            )
        payload["modelVersion"] = self.client_model or "unknown"
        payload["responseId"] = self.response_id
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()

    def _text_parts(self, pieces: list[tuple[str, str]]) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for kind, text in pieces:
            if not text:
                continue
            if kind == "thinking":
                if self._saw_reasoning_field or not self.reasoning.emit_thinking:
                    continue
                parts.append({"text": text, "thought": True})
            else:
                parts.append({"text": text})
        return parts

    def step(self, chunk: dict[str, Any]) -> bytes:
        if chunk.get("usage"):
            self._usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if not choices:
            return b""
        choice = choices[0]
        delta = choice.get("delta", {}) or {}
        parts: list[dict[str, Any]] = []

        rc = delta.get("reasoning_content")
        if isinstance(rc, str) and rc:
            self._saw_reasoning_field = True
            self._think_chars += len(rc)
            if self.reasoning.emit_thinking:
                parts.append({"text": rc, "thought": True})

        content = delta.get("content")
        if content:
            pushed = self.reasoning.push(content)
            for k, t in pushed:
                if k == "text":
                    self._visible_chars += len(t)
            parts.extend(self._text_parts(pushed))

        for tc in delta.get("tool_calls") or []:
            ti = tc.get("index", 0)
            entry = self._tool_calls.setdefault(
                ti, {"id": tc.get("id") or _gen_id("call"), "name": "", "arguments": ""})
            if ti not in self._tool_order:
                self._tool_order.append(ti)
            if tc.get("id"):
                entry["id"] = tc["id"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                entry["name"] += fn["name"]
            if fn.get("arguments"):
                self._visible_chars += len(fn["arguments"])
                entry["arguments"] += fn["arguments"]

        if choice.get("finish_reason"):
            self._was_in_think = self.reasoning.in_think
            self._finish = choice["finish_reason"]
            flushed = self.reasoning.flush()
            for k, t in flushed:
                if k == "text":
                    self._visible_chars += len(t)
            parts.extend(self._text_parts(flushed))
            for ti in self._tool_order:
                e = self._tool_calls[ti]
                parts.append(_gemini_function_call_part(e["name"], e["arguments"], e["id"]))
            self._tool_calls.clear()
            self._tool_order.clear()
            self._held.extend(parts)
            return b""
        return self._chunk(parts) if parts else b""

    def status(self, text: str) -> bytes:
        return self._chunk([{"text": text + "\n\n"}])

    def finish(self) -> bytes:
        """The closing chunk: held parts + finishReason + usageMetadata."""
        parts = self._held + self._text_parts(self.reasoning.flush())
        self._held = []
        return self._chunk(parts, final=True)


def openai_response_to_gemini(
    body: dict[str, Any],
    *,
    reasoning_cfg: dict[str, Any] | None = None,
    client_model: str = "",
    max_tokens: int = 0,
) -> dict[str, Any]:
    """Complete OpenAI chat.completion → Gemini GenerateContentResponse."""
    reasoning_cfg = reasoning_cfg or {}
    rs = ReasoningState(
        start_tag=reasoning_cfg.get("start", "<think>"),
        end_tag=reasoning_cfg.get("end", "</think>"),
        emit_thinking=reasoning_cfg.get("emit_thinking_blocks", False),
        enabled=reasoning_cfg.get("enabled", True),
    )
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message", {}) or {}
    parts: list[dict[str, Any]] = []

    rc = message.get("reasoning_content")
    saw_rc = isinstance(rc, str) and bool(rc)
    think_chars = len(rc) if saw_rc else 0
    visible_chars = 0
    if saw_rc and rs.emit_thinking:
        parts.append({"text": rc, "thought": True})

    text = message.get("content") or ""
    if isinstance(text, list):
        text = "".join(p.get("text", "") for p in text
                       if isinstance(p, dict) and p.get("type") == "text")
    if text:
        think, plain = "", ""
        for kind, piece in (*rs.push(text), *rs.flush()):
            if kind == "thinking":
                think += piece
            else:
                plain += piece
        if not saw_rc:
            think_chars += rs.thinking_chars
        visible_chars += len(plain)
        if think and not saw_rc and rs.emit_thinking:
            parts.append({"text": think, "thought": True})
        if plain:
            parts.append({"text": plain})

    for tc in message.get("tool_calls") or []:
        fn = tc.get("function", {}) or {}
        args_str = fn.get("arguments", "")
        visible_chars += len(args_str or "")
        parts.append(_gemini_function_call_part(fn.get("name", ""), args_str,
                                                tc.get("id") or _gen_id("call")))
    if not parts:
        parts.append({"text": ""})

    usage = body.get("usage") or {}
    comp = int(usage.get("completion_tokens", 0) or 0)
    raw_finish = choice.get("finish_reason")
    finish_str = "length" if hit_token_limit(raw_finish, comp, max_tokens, rs.in_think) else raw_finish

    return {
        "candidates": [{
            "content": {"role": "model", "parts": parts},
            "finishReason": _finish_reason_to_gemini(finish_str),
            "index": 0,
        }],
        "usageMetadata": _usage_to_gemini(usage, think_chars=think_chars, visible_chars=visible_chars),
        "modelVersion": client_model or body.get("model", "unknown"),
        "responseId": body.get("id") or _gen_id("resp"),
    }


def build_gemini_models(registered: Iterable[str], aliases: dict[str, str],
                        ctx_for: Any = None) -> dict[str, Any]:
    """GET /v1beta/models — registry + aliases in Gemini's Model shape."""
    seen: set[str] = set()
    models: list[dict[str, Any]] = []
    for name in list(aliases.keys()) + list(registered):
        if name in seen:
            continue
        seen.add(name)
        ctx = 0
        if callable(ctx_for):
            try:
                ctx = int(ctx_for(name) or 0)
            except Exception:
                ctx = 0
        entry: dict[str, Any] = {
            "name": f"models/{name}",
            "baseModelId": name,
            "version": "local",
            "displayName": name,
            "description": "telecode local model",
            "inputTokenLimit": ctx or 32768,
            "outputTokenLimit": ctx or 32768,
            "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
            "thinking": True,
        }
        if ctx > 0:
            entry["ctx_size"] = ctx
            entry["n_ctx"] = ctx
            entry["context_length"] = ctx
        models.append(entry)
    return {"models": models}


# ═══════════════════════════════════════════════════════════════════════
# OpenAI Responses API (passthrough normalization)
# ═══════════════════════════════════════════════════════════════════════
#
# /v1/responses is forwarded to llama-server's own Responses endpoint
# (ggml-org/llama.cpp#18486), not translated. What little is done here keeps
# the request inside what that endpoint accepts; it converts to chat
# completions internally, so the same chat-template constraints apply.

def normalize_responses_request(
    body: dict[str, Any],
    *,
    active_model: str,
    inference_defaults: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Prepare a Responses body for llama-server. Returns (body, dropped_tool_types).

      * `model` → the resolved registry key.
      * cache_control stripped, as on every other path (Rule 7).
      * non-`function` tools dropped: llama.cpp's converter supports function
        tools only, so Codex's `custom` / `local_shell` / `web_search` kinds
        would fail the whole request.
      * leading system/developer input items fold into `instructions`; later
        ones are demoted to `user` (Qwen templates raise on a system message
        that is not first — same policy as `mid_system_messages: demote`).
      * inference defaults fill absent sampling keys, and the model's
        chat_template_kwargs / thinking switch / reasoning_effort template map
        are merged, exactly as on the chat-completions path.
    """
    body = drop_cache_control(copy.deepcopy(body))
    defaults = inference_defaults or {}
    body["model"] = active_model

    dropped: list[str] = []
    tools = body.get("tools")
    if isinstance(tools, list):
        kept = []
        for t in tools:
            if isinstance(t, dict) and t.get("type", "function") == "function":
                kept.append(t)
            else:
                dropped.append(str((t or {}).get("type")))
        if kept:
            body["tools"] = kept
        else:
            body.pop("tools", None)
            body.pop("tool_choice", None)
    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        body["tool_choice"] = "required" if tc.get("type") in ("function", "any", "tool") else "auto"

    inp = body.get("input")
    if isinstance(inp, list):
        lead: list[str] = []
        rest: list[Any] = []
        started = False
        for item in inp:
            is_sys = (isinstance(item, dict) and item.get("role") in ("system", "developer")
                      and item.get("type", "message") == "message")
            if is_sys and not started:
                c = item.get("content")
                if isinstance(c, str):
                    lead.append(c)
                elif isinstance(c, list):
                    lead.append("\n".join(
                        p.get("text", "") for p in c
                        if isinstance(p, dict) and p.get("type") in ("input_text", "text", "output_text")))
                continue
            if is_sys:
                item = {**item, "role": "user"}
            started = True
            rest.append(item)
        if lead:
            instr = body.get("instructions") or ""
            body["instructions"] = "\n\n".join(x for x in [instr, *lead] if x)
        body["input"] = rest

    effort = None
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
    _apply_model_chat_template_kwargs(body, defaults)
    _apply_thinking_mode(body, defaults)
    _apply_reasoning_effort_template(body, defaults, effort)

    for key in ("temperature", "top_p", "top_k", "min_p", "repeat_penalty",
                "presence_penalty", "frequency_penalty"):
        if key not in body and defaults.get(key) is not None:
            body[key] = defaults[key]
    mt = defaults.get("max_tokens")
    if "max_output_tokens" not in body and isinstance(mt, int) and mt > 0:
        body["max_output_tokens"] = mt
    # Models run with `--reasoning-format none` inline <think>…</think> into
    # the text, and on this path there is no ReasoningState to split it: the
    # thinking lands in `output_text` (shown to the user, replayed as the
    # assistant's words). A per-request `reasoning_format: deepseek` makes
    # llama.cpp emit proper `reasoning` output items instead — verified on
    # b10733 — and it turns replayed `reasoning` input items back into the
    # template's thinking field.
    # Structured output for Codex /v1/responses: server-chat.cpp converts `text.format`
    # (`type` in {"text","json_object","json_schema"} with top-level `schema`).
    raw_fmt = None
    if isinstance(body.get("text"), dict) and "format" in body["text"]:
        raw_fmt = body["text"]["format"]
    elif "response_format" in body:
        raw_fmt = body.pop("response_format")
    if isinstance(raw_fmt, dict):
        norm_fmt = _normalize_response_format(raw_fmt)
        if norm_fmt is not None:
            resp_fmt: dict[str, Any] = {"type": norm_fmt.get("type", "text")}
            if resp_fmt["type"] == "json_schema":
                js = norm_fmt.get("json_schema") or {}
                resp_fmt["name"] = js.get("name", "response")
                resp_fmt["strict"] = bool(js.get("strict", True))
                resp_fmt["schema"] = js.get("schema", {})
            text_cfg = dict(body.get("text") or {}) if isinstance(body.get("text"), dict) else {}
            text_cfg["format"] = resp_fmt
            body["text"] = text_cfg
            if resp_fmt["type"] in ("json_object", "json_schema"):
                if body.get("tools"):
                    # Keep tools when schema is sent alongside real tools (/v1/responses has no intercept loop)
                    text_cfg.pop("format", None)
                    if not text_cfg:
                        body.pop("text", None)
                    schema = resp_fmt.get("schema")
                    hint = (
                        "Return the final reply as ONE JSON object matching schema: "
                        + json.dumps(schema, ensure_ascii=False)
                        if isinstance(schema, dict)
                        else "Return the final reply as ONE valid JSON object only."
                    )
                    instr = body.get("instructions") or ""
                    body["instructions"] = f"{instr}\n\n{hint}".strip()
                else:
                    body.pop("tools", None)
                    body.pop("tool_choice", None)
    elif (defaults.get("structured_output") or {}).get("enabled"):
        so = defaults["structured_output"]
        if so.get("schema") and not body.get("tools"):
            text_cfg = dict(body.get("text") or {}) if isinstance(body.get("text"), dict) else {}
            text_cfg["format"] = {
                "type": "json_schema",
                "name": "response",
                "strict": True,
                "schema": _clean_json_schema(so["schema"]),
            }
            body["text"] = text_cfg
            body.pop("tools", None)
            body.pop("tool_choice", None)

    if (defaults.get("reasoning") or {}).get("enabled", True):
        body.setdefault("reasoning_format", "deepseek")
    reserve_structured_thinking_headroom(body)
    body.setdefault("cache_prompt", True)
    return body, dropped
