"""Per-conversation proxy state: what must stay the same for the life of one
conversation so the rendered prompt prefix does not move.

llama.cpp reuses its KV cache only for the longest common token prefix with
what a slot holds. Anything the proxy renders early in the prompt that changes
between two requests of one conversation (the template's effort line, the date,
a tool description, the deferred-tool list, the truncation cut) costs a
re-prefill of everything after it. This store remembers the first value per
conversation, so later requests render the same text.

Key: the client's session id when it sends one (Claude Code: metadata.user_id
-> session_id) plus a hash of the first user message as translated, so a
subagent or a side call in the same session (another first message) gets its
own entry, and a compaction (a new first message) starts a fresh one. Clients
without a session id are keyed on the first user message alone; for them a first turn (nothing answered yet)
starts the entry afresh when it was last used on an earlier day (restart), or the same prompt sent every day would
keep the first day's date. On the same day it is kept: the request may be a retry, or the older conversation may go on.

Persisted to data/proxy_conv_state.json (write-behind, at most every 2 s) so a
proxy restart does not break every open conversation once more; LRU-capped and
aged out. Long texts (tool descriptions) are stored once by hash.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

log = logging.getLogger("telecode.proxy.conv_state")

MAX_CONVS = 256
MAX_AGE_SEC = 7 * 86400
_SAVE_EVERY_SEC = 2.0
_FILE = "proxy_conv_state.json"


def sha(obj: Any, n: int = 16) -> str:
    """Stable short hash of a JSON-able value (key order does not matter)."""
    if not isinstance(obj, str):
        obj = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha1(obj.encode("utf-8", "replace")).hexdigest()[:n]


def _header_value(headers: Any, name: str) -> str | None:
    if not headers:
        return None
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val:
            return str(val).strip()
        target = name.lower()
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == target and v:
                return str(v).strip()
    return None


def session_id(client_body: dict[str, Any], headers: Any = None) -> str | None:
    """Claude Code's session id from `x-claude-code-session-id` header or `metadata.user_id`."""
    hdr_sid = _header_value(headers, "x-claude-code-session-id")
    if hdr_sid:
        return hdr_sid[:128]
    meta = client_body.get("metadata")
    raw = meta.get("user_id") if isinstance(meta, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        sid = json.loads(raw).get("session_id")
    except (json.JSONDecodeError, AttributeError, TypeError):
        return raw[:128]
    return str(sid) if sid else None


def conversation_key(client_body: dict[str, Any], messages: list[dict[str, Any]], headers: Any = None) -> str | None:
    """Stable id of one conversation (see the module docstring), or None when there is nothing to key on.

    `messages` is the translated (internal, OpenAI-shape) list BEFORE any proxy transform, so stripping
    settings and our own injections never change the key."""
    first = next((m for m in messages if isinstance(m, dict) and m.get("role") == "user"), None)
    sid = session_id(client_body, headers=headers)
    aid = _header_value(headers, "x-claude-code-agent-id")
    if first is None and not sid and not aid:
        return None
    payload: dict[str, Any] = {"s": sid or "", "u": first.get("content") if first else None}
    if aid:
        payload["a"] = aid[:128]
    return sha(payload, 20)


def _default_path() -> Path:
    try:
        from config import _settings_dir  # type: ignore[attr-defined]
        base = Path(_settings_dir())
    except Exception:
        base = Path(os.getcwd())
    return base / "data" / _FILE


class ConvStore:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._convs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._texts: dict[str, str] = {}
        self._loaded = False
        self._dirty = False
        self._last_save = 0.0
        self._lock = threading.Lock()

    # -- persistence --
    def _file(self) -> Path:
        return self._path or _default_path()

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = json.loads(self._file().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:
            log.warning("conv state: %s unreadable (%s), starting empty", self._file(), exc)
            return
        now = time.time()
        convs = data.get("convs") or {}
        for k, v in sorted(convs.items(), key=lambda kv: (kv[1] or {}).get("seen", 0)):
            if isinstance(v, dict) and now - float(v.get("seen", 0)) < MAX_AGE_SEC:
                self._convs[k] = v
        self._texts = {k: v for k, v in (data.get("texts") or {}).items() if isinstance(v, str)}

    def save(self, force: bool = False) -> None:
        with self._lock:
            if not self._dirty or (not force and time.monotonic() - self._last_save < _SAVE_EVERY_SEC):
                return
            used: set[str] = set()
            for c in self._convs.values():
                for ent in (c.get("tools") or {}).values():
                    if isinstance(ent, list) and len(ent) > 1:
                        used.add(ent[1])
            self._texts = {k: v for k, v in self._texts.items() if k in used}
            data = {"convs": dict(self._convs), "texts": self._texts}
            self._dirty = False
            self._last_save = time.monotonic()
        path = self._file()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            log.warning("conv state: could not write %s (%s)", path, exc)

    # -- access --
    def get(self, key: str | None) -> dict[str, Any] | None:
        """The state dict of `key` (created when new), or None without a key. Mutate it, then call dirty()."""
        if not key:
            return None
        with self._lock:
            self._load()
            st = self._convs.get(key)
            if st is None:
                st = {}
                self._convs[key] = st
            self._convs.move_to_end(key)
            st["seen"] = int(time.time())
            while len(self._convs) > MAX_CONVS:
                self._convs.popitem(last=False)
            self._dirty = True
            return st

    def restart(self, key: str | None, day: str, keep: tuple[str, ...] = ()) -> dict[str, Any] | None:
        """The state dict of `key`, started afresh with only the `keep` entries unless it was
        last used on `day` (its "day" field). A request that still holds the old dict goes on with it undisturbed."""
        if not key:
            return None
        with self._lock:
            self._load()
            old = self._convs.get(key)
            if old and old.get("day") != day:
                self._convs[key] = {k: old[k] for k in keep if k in old}
        return self.get(key)

    def drop_fields(self, *fields: str) -> None:
        """Remove these entries from every conversation (what they described is gone)."""
        with self._lock:
            self._load()
            for st in self._convs.values():
                for f in fields:
                    if st.pop(f, None) is not None:
                        self._dirty = True

    def clear_compacted(self, active_key: str | None, sid: str | None = None, aid: str | None = None) -> list[str]:
        """Clear stale prefix/cut/clearing state after compaction for `active_key` and prior keys in the session."""
        fields = ("cut", "clear_point", "warm", "last_chars")
        cleared: list[str] = []
        with self._lock:
            self._load()
            for k, st in self._convs.items():
                match = (active_key and k == active_key) or (
                    sid and st.get("sid") == sid and (not aid or st.get("aid") == aid)
                )
                if not match:
                    continue
                if [f for f in fields if st.pop(f, None) is not None]:
                    self._dirty = True
                cleared.append(k)
        return cleared

    def peek(self, key: str | None) -> dict[str, Any]:
        if not key:
            return {}
        with self._lock:
            self._load()
            return self._convs.get(key) or {}

    def dirty(self) -> None:
        self._dirty = True

    def put_text(self, text: str) -> str:
        h = sha(text, 20)
        with self._lock:
            self._texts[h] = text
        return h

    def text(self, h: str) -> str | None:
        return self._texts.get(h)

    def clear(self) -> None:
        with self._lock:
            self._convs.clear()
            self._texts.clear()
            self._loaded = True
            self._dirty = True


STORE = ConvStore()


# -- Notes: text appended to one fixed message, the same on every later request --

def message_anchor(msg: dict[str, Any]) -> str:
    """Identity of a message for a note: hash of its role and content as they are when notes are applied."""
    return sha({"r": msg.get("role"), "c": msg.get("content")})


def add_note(state: dict[str, Any], messages: list[dict[str, Any]], text: str) -> None:
    """Anchor `text` to the last user / tool message (nothing comes after it, so adding it moves nothing that
    was already cached). apply_notes renders it on that message from then on."""
    for m in reversed(messages):
        if m.get("role") in ("user", "tool") and not m.get("tool_calls"):
            state.setdefault("notes", []).append({"a": message_anchor(m), "t": text})
            del state["notes"][:-16]
            return


def apply_notes(state: dict[str, Any], messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    notes = state.get("notes") or []
    if not notes:
        return messages
    by_anchor: dict[str, list[str]] = {}
    for n in notes:
        by_anchor.setdefault(n.get("a", ""), []).append(n.get("t", ""))
    out = []
    for m in messages:
        texts = by_anchor.get(message_anchor(m)) if m.get("role") in ("user", "tool") else None
        if texts:
            add = "\n\n".join(t for t in texts if t)
            c = m.get("content")
            if isinstance(c, str):
                m = {**m, "content": f"{c}\n\n{add}" if c else add}
            elif isinstance(c, list):
                m = {**m, "content": [*c, {"type": "text", "text": add}]}
        out.append(m)
    return out
