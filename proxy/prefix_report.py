"""Per-request prefix report: where each request stopped matching the previous
one of the same conversation, and how much llama.cpp took from its cache.

One line per upstream round in proxy.log (logger telecode.proxy.prefix), always
on and cheap (a hash per message). Read it as:

    prefix conv=<key> round=<n> msgs=<n> break=<where>|append cached=<c>/<prompt>

`break=append` means the request only added to the previous one (the cache can
serve all of it); anything else names the first thing that differed: the
template kwargs (effort), the tool list, or message <i> (<role>). With
proxy.debug the exact body sent upstream is also written next to the request
dumps (data/logs/requests/up_<rid>_r<round>.json) for a diff.
"""
from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from typing import Any

from proxy.conv_state import sha

log = logging.getLogger("telecode.proxy.prefix")

_MAX = 256
_last: OrderedDict[str, list[str]] = OrderedDict()


def _rendered_tools(body: dict[str, Any]) -> list[Any]:
    """Tools marked `defer_loading` stay out of the rendered chat prompt unless revealed."""
    out: list[Any] = []
    for t in body.get("tools") or []:
        fn = t.get("function") if isinstance(t, dict) and isinstance(t.get("function"), dict) else None
        if fn and fn.get("defer_loading"):
            continue
        out.append(t)
    return out


def body_hashes(body: dict[str, Any]) -> list[str]:
    """The rendered order: template kwargs, tools (both render before the messages), then each message."""
    out = ["kw:" + sha(body.get("chat_template_kwargs") or {}, 10),
           "tools:" + sha(_rendered_tools(body), 10)]
    out += [sha(m, 12) for m in body.get("messages") or []]
    return out


def _label(i: int, body: dict[str, Any]) -> str:
    if i == 0:
        return "template_kwargs"
    if i == 1:
        return "tools"
    msgs = body.get("messages") or []
    j = i - 2
    role = msgs[j].get("role", "?") if 0 <= j < len(msgs) else "?"
    return f"msg[{j}]({role})"


def begin(conv_key: str | None, body: dict[str, Any], round_no: int = 1, rid: str | None = None) -> dict[str, Any]:
    """Compare with the previous request of this conversation; remember this one. Returns the context for finish()."""
    t0 = time.monotonic()
    hashes = body_hashes(body)
    ctx: dict[str, Any] = {"conv": (conv_key or "-")[:10], "round": round_no, "msgs": len(body.get("messages") or [])}
    prev = _last.get(conv_key) if conv_key else None
    if prev is None:
        ctx["break"] = "new"
    else:
        i = 0
        n = min(len(prev), len(hashes))
        while i < n and prev[i] == hashes[i]:
            i += 1
        ctx["break"] = "append" if i == len(prev) else _label(i, body)
    if conv_key:
        _last[conv_key] = hashes
        _last.move_to_end(conv_key)
        while len(_last) > _MAX:
            _last.popitem(last=False)
    ctx["hash_ms"] = round((time.monotonic() - t0) * 1000, 1)
    if rid:
        _dump(rid, round_no, body)
    return ctx


def note_event(stats: dict[str, Any], event: dict[str, Any]) -> None:
    """Pick llama.cpp's cache numbers out of a response or stream event (timings and / or usage). Logging only: an event
    that is not a dict (an empty / `null` stream chunk) is ignored, never an error in the request."""
    if not isinstance(event, dict):
        return
    t = event.get("timings")
    if isinstance(t, dict):
        if "cache_n" in t:
            stats["cache_n"] = t.get("cache_n")
        if "prompt_n" in t:
            stats["prompt_n"] = t.get("prompt_n")
    u = event.get("usage")
    if isinstance(u, dict):
        if u.get("prompt_tokens") is not None:
            stats["prompt_tokens"] = u.get("prompt_tokens")
        det = u.get("prompt_tokens_details")
        if isinstance(det, dict) and det.get("cached_tokens") is not None:
            stats.setdefault("cache_n", det.get("cached_tokens"))


def finish(ctx: dict[str, Any], stats: dict[str, Any] | None) -> None:
    stats = stats or {}
    cached = stats.get("cache_n")
    prompt = stats.get("prompt_tokens")
    if prompt is None and cached is not None and stats.get("prompt_n") is not None:
        prompt = int(cached) + int(stats["prompt_n"])
    nums = f" cached={cached}/{prompt}" if cached is not None else ""
    log.info("prefix conv=%s round=%d msgs=%d break=%s%s",
             ctx.get("conv"), ctx.get("round", 1), ctx.get("msgs", 0), ctx.get("break"), nums)


def _dump(rid: str, round_no: int, body: dict[str, Any]) -> None:
    try:
        from proxy import config as pc
        if not pc.debug():
            return
        from proxy.request_log import _dumps_dir
        path = _dumps_dir() / f"up_{rid}_r{round_no}.json"
        path.write_text(json.dumps(body, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    except Exception as exc:
        log.debug("upstream body dump failed: %s", exc)


def clear() -> None:
    _last.clear()
