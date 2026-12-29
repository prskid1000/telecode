"""Optional remote Valkey 9.2 L3 KV cache client & CacheAwareRouter (off by default).

Implements a lightweight dependency-free async RESP2 client supporting:
  - Valkey 9.2 Parallel Hash prefix operations (`PHSET` / `PHGET` / `PHPREFIXES`)
    with automatic fallback to standard Redis/Valkey `HSET` / `GET` / `EXPIRE`
    when running against older servers.
  - Strict `< 32 MiB` chunking so large KV states never stall single-threaded I/O.
  - TTL expiry bounds (`ttl_sec`) avoiding uncached eviction storms.
  - `CacheAwareRouter`: longest-prefix matching across multiple llama-server workers,
    trading off prefix locality against queue depth skew.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from proxy import config as proxy_config

log = logging.getLogger("telecode.proxy.valkey_cache")

MAX_VALKEY_CHUNK_BYTES = 32 * 1024 * 1024

_STATS: dict[str, Any] = {
    "enabled": False,
    "connected": False,
    "mode": "off",  # off | parallel_hash | standard_hash
    "gets": 0,
    "hits": 0,
    "misses": 0,
    "puts": 0,
    "bytes_written": 0,
    "bytes_read": 0,
    "errors": 0,
    "last_error": "",
    "router_selections": 0,
    "router_locality_hits": 0,
}


def stats_snapshot() -> dict[str, Any]:
    _STATS["enabled"] = proxy_config.valkey_cache_enabled()
    return dict(_STATS)


def reset_stats() -> None:
    _STATS.update({
        "enabled": proxy_config.valkey_cache_enabled(),
        "connected": False,
        "mode": "off" if not proxy_config.valkey_cache_enabled() else "standard_hash",
        "gets": 0,
        "hits": 0,
        "misses": 0,
        "puts": 0,
        "bytes_written": 0,
        "bytes_read": 0,
        "errors": 0,
        "last_error": "",
        "router_selections": 0,
        "router_locality_hits": 0,
    })


def encode_resp_command(*args: str | bytes) -> bytes:
    """Encode an array of bulk strings in RESP2 wire format."""
    parts = [f"*{len(args)}\r\n".encode("ascii")]
    for a in args:
        b = a if isinstance(a, (bytes, bytearray)) else str(a).encode("utf-8")
        parts.append(f"${len(b)}\r\n".encode("ascii"))
        parts.append(b)
        parts.append(b"\r\n")
    return b"".join(parts)


async def read_resp_reply(reader: asyncio.StreamReader) -> Any:
    """Parse one RESP2 reply frame from `reader`."""
    line = await reader.readline()
    if not line:
        raise EOFError("Valkey connection closed")
    prefix = chr(line[0])
    payload = line[1:-2]
    if prefix == "+":
        return payload.decode("utf-8", "replace")
    if prefix == "-":
        raise RuntimeError(payload.decode("utf-8", "replace"))
    if prefix == ":":
        return int(payload)
    if prefix == "$":
        length = int(payload)
        if length < 0:
            return None
        data = await reader.readexactly(length)
        await reader.readexactly(2)  # CRLF
        return data
    if prefix == "*":
        count = int(payload)
        if count < 0:
            return None
        return [await read_resp_reply(reader) for _ in range(count)]
    raise RuntimeError(f"Unsupported RESP prefix: {prefix!r}")


def chunk_payload(data: bytes, max_chunk_bytes: int | None = None) -> list[bytes]:
    """Split a KV blob into <= 32 MiB chunks."""
    cap = min(
        MAX_VALKEY_CHUNK_BYTES,
        max(65536, int(max_chunk_bytes or (proxy_config.valkey_chunk_mb() * 1024 * 1024))),
    )
    if not data:
        return [b""]
    return [data[i:i + cap] for i in range(0, len(data), cap)]


def parse_valkey_url(url: str) -> tuple[str, int, str]:
    u = urlparse(url if "://" in url else f"redis://{url}")
    host = u.hostname or "127.0.0.1"
    port = int(u.port or 6379)
    password = u.password or ""
    return host, port, password


class ValkeyL3Client:
    """Lightweight async RESP client for optional remote KV L3 persistence."""

    def __init__(self, url: str | None = None, ttl_sec: int | None = None, chunk_mb: int | None = None) -> None:
        self.url = url or proxy_config.valkey_url()
        self.ttl_sec = proxy_config.valkey_ttl_sec() if ttl_sec is None else max(0, int(ttl_sec))
        self.chunk_bytes = min(MAX_VALKEY_CHUNK_BYTES, max(1, int(chunk_mb or proxy_config.valkey_chunk_mb())) * 1024 * 1024)
        self._ph_supported: bool | None = None

    async def _exec(self, *args: str | bytes, timeout: float = 2.0) -> Any:
        host, port, password = parse_valkey_url(self.url)
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        try:
            if password:
                writer.write(encode_resp_command("AUTH", password))
                await writer.drain()
                await asyncio.wait_for(read_resp_reply(reader), timeout=timeout)
            writer.write(encode_resp_command(*args))
            await writer.drain()
            res = await asyncio.wait_for(read_resp_reply(reader), timeout=timeout)
            _STATS["connected"] = True
            return res
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def put_prefix_state(self, prefix_hash: str, blob: bytes) -> bool:
        """Store KV chunk(s) under `telecode:kv:<prefix_hash>`, using PHSET when available."""
        key = f"telecode:kv:{prefix_hash}"
        chunks = chunk_payload(blob, self.chunk_bytes)
        try:
            fields: list[str | bytes] = ["nchunks", str(len(chunks))]
            for idx, chunk in enumerate(chunks):
                fields.extend([f"c{idx}", chunk])
            used_ph = False
            if self._ph_supported is not False:
                try:
                    await self._exec("PHSET", key, *fields)
                    self._ph_supported = True
                    _STATS["mode"] = "parallel_hash"
                    used_ph = True
                except RuntimeError as exc:
                    if "unknown command" in str(exc).lower() or "err unknown" in str(exc).lower():
                        self._ph_supported = False
                    else:
                        raise
            if not used_ph:
                await self._exec("HSET", key, *fields)
                _STATS["mode"] = "standard_hash"
            if self.ttl_sec > 0:
                await self._exec("EXPIRE", key, str(self.ttl_sec))
            _STATS["puts"] += 1
            _STATS["bytes_written"] += len(blob)
            return True
        except Exception as exc:
            _STATS["errors"] += 1
            _STATS["last_error"] = str(exc)
            log.debug("valkey put failed: %s", exc)
            return False

    async def get_prefix_state(self, prefix_hash: str) -> bytes | None:
        """Fetch reassembled KV blob for `prefix_hash`, or None on miss/error."""
        key = f"telecode:kv:{prefix_hash}"
        _STATS["gets"] += 1
        try:
            getter = "PHGET" if self._ph_supported is True else "HGET"
            raw_n = await self._exec(getter, key, "nchunks")
            if raw_n is None:
                _STATS["misses"] += 1
                return None
            n = int(raw_n.decode("ascii") if isinstance(raw_n, bytes) else raw_n)
            if n <= 0:
                _STATS["misses"] += 1
                return None
            parts: list[bytes] = []
            for idx in range(n):
                chunk = await self._exec(getter, key, f"c{idx}")
                if not isinstance(chunk, (bytes, bytearray)):
                    _STATS["misses"] += 1
                    return None
                parts.append(bytes(chunk))
            out = b"".join(parts)
            _STATS["hits"] += 1
            _STATS["bytes_read"] += len(out)
            return out
        except Exception as exc:
            _STATS["errors"] += 1
            _STATS["last_error"] = str(exc)
            log.debug("valkey get failed: %s", exc)
            return None

    async def prefix_tree_stats(self, prefix: str = "telecode:kv:") -> list[str]:
        """Inspect active prefix keys (uses PHPREFIXES when present, else SCAN 0 MATCH)."""
        try:
            if self._ph_supported is True:
                try:
                    res = await self._exec("PHPREFIXES", prefix)
                    if isinstance(res, list):
                        return [x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x) for x in res]
                except RuntimeError:
                    pass
            res = await self._exec("SCAN", "0", "MATCH", f"{prefix}*", "COUNT", "64")
            if isinstance(res, list) and len(res) >= 2 and isinstance(res[1], list):
                return [x.decode("utf-8", "replace") if isinstance(x, bytes) else str(x) for x in res[1]]
        except Exception as exc:
            _STATS["errors"] += 1
            _STATS["last_error"] = str(exc)
        return []


@dataclass
class WorkerLoad:
    url: str
    inflight: int = 0
    last_seen: float = 0.0


class CacheAwareRouter:
    """Routes multi-worker upstream requests toward workers holding the longest KV prefix."""

    def __init__(self, workers: list[str] | None = None, max_skew: int | None = None) -> None:
        self._workers: dict[str, WorkerLoad] = {w: WorkerLoad(url=w) for w in (workers or [])}
        self._prefix_owners: dict[str, set[str]] = {}
        self.max_skew = max(1, int(max_skew or proxy_config.valkey_router_max_skew()))

    def register_worker(self, url: str) -> None:
        if url not in self._workers:
            self._workers[url] = WorkerLoad(url=url)

    def set_inflight(self, url: str, count: int) -> None:
        self.register_worker(url)
        self._workers[url].inflight = max(0, int(count))

    @staticmethod
    def prefix_hashes(tokens: list[int] | list[str], block_size: int = 64) -> list[str]:
        """Compute cumulative prefix block hashes `[b0, b0+b1, ...]`."""
        out: list[str] = []
        h = hashlib.sha256()
        for i in range(0, len(tokens), max(1, block_size)):
            block = tokens[i:i + block_size]
            h.update((",".join(str(x) for x in block) + ";").encode("utf-8"))
            out.append(h.hexdigest()[:16])
        return out

    def record_prefix(self, worker_url: str, hashes: list[str]) -> None:
        self.register_worker(worker_url)
        self._workers[worker_url].last_seen = time.time()
        for hx in hashes:
            self._prefix_owners.setdefault(hx, set()).add(worker_url)

    def select_worker(self, hashes: list[str]) -> str | None:
        """Pick worker with longest cached prefix unless its queue skew exceeds `max_skew`."""
        if not self._workers:
            return None
        _STATS["router_selections"] += 1
        min_load = min(w.inflight for w in self._workers.values())

        # Longest prefix match first
        for hx in reversed(hashes):
            owners = self._prefix_owners.get(hx)
            if not owners:
                continue
            candidates = [self._workers[u] for u in owners if u in self._workers]
            if not candidates:
                continue
            best = min(candidates, key=lambda w: w.inflight)
            if best.inflight <= min_load + self.max_skew:
                _STATS["router_locality_hits"] += 1
                return best.url

        # Fallback: least-loaded worker
        return min(self._workers.values(), key=lambda w: w.inflight).url
