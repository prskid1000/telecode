from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import config as app_config
from llamacpp import argv as llama_argv
from llamacpp import gguf_info
from proxy import api_telemetry, prefix_report, valkey_cache


def _write_minimal_gguf(path: Path, kv: dict[str, Any]) -> None:
    """Write a small valid GGUF v3 header with scalar KV entries and 0 tensors."""
    buf = bytearray(b"GGUF")
    buf += struct.pack("<I", 3)        # version 3
    buf += struct.pack("<Q", 0)        # n_tensors
    buf += struct.pack("<Q", len(kv))  # n_kv

    def pack_str(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    for k, v in kv.items():
        buf += pack_str(k)
        if isinstance(v, str):
            buf += struct.pack("<I", 8) + pack_str(v)
        elif isinstance(v, int):
            buf += struct.pack("<I", 4) + struct.pack("<i", v)
        else:
            raise TypeError(f"unsupported kv type {type(v)}")
    path.write_bytes(bytes(buf))


def test_argv_lmcache_suppression_and_secret_redaction(monkeypatch):
    fake_settings = {
        "llamacpp": {
            "enabled": True,
            "binary": "llama-server",
            "host": "127.0.0.1",
            "port": 1234,
            "lmcache": False,
            "lmcache_ram_compress": True,
            "lmcache_ckpt_offload": True,
            "lmcache_ttl_sec": 900,
            "lmcache_disk_chunk_mb": 16,
            "live_weights": False,
            "live_weights_token": "secret-should-not-emit",
            "routing_trace": True,
            "models": {
                "m1": {"path": "m1.gguf", "ctx_size": 8192},
            },
        }
    }
    monkeypatch.setattr(
        app_config,
        "get_nested",
        lambda path, default=None: (
            fake_settings["llamacpp"]
            if path == "llamacpp"
            else fake_settings["llamacpp"]["models"]
            if path == "llamacpp.models"
            else fake_settings["llamacpp"].get(path.split(".", 1)[1], default)
            if path.startswith("llamacpp.")
            else default
        ),
    )
    monkeypatch.setattr(llama_argv, "_drop_unsupported", lambda args: args)

    args = llama_argv.build_argv("m1")
    for suppressed in (
        "--lmcache-ram-compress",
        "--no-lmcache-ram-compress",
        "--lmcache-ckpt-offload",
        "--no-lmcache-ckpt-offload",
        "--lmcache-ttl-sec",
        "--lmcache-disk-chunk-mb",
        "--live-weights-token",
    ):
        assert suppressed not in args
    assert "--routing-trace" in args

    desc = llama_argv.describe("m1", {"live_weights": True, "live_weights_token": "top-secret-xyz"})
    assert "top-secret-xyz" not in desc
    assert "<redacted>" in desc


def test_kv_working_set_sizing_hybrid(tmp_path: Path):
    p = tmp_path / "hybrid.gguf"
    _write_minimal_gguf(
        p,
        {
            "general.architecture": "qwen3next",
            "qwen3next.block_count": 32,
            "qwen3next.context_length": 65536,
            "qwen3next.embedding_length": 2048,
            "qwen3next.attention.head_count": 16,
            "qwen3next.attention.head_count_kv": 4,
            "qwen3next.attention.key_length": 128,
            "qwen3next.attention.value_length": 128,
            "qwen3next.full_attention_interval": 4,
            "qwen3next.ssm.state_size": 128,
            "qwen3next.ssm.inner_size": 2048,
        },
    )
    cap = gguf_info.lmcache_capacity_estimate(str(p), ctx_size=16384, parallel=2, kv_factor=0.5)
    assert cap["recurrent_layers"] == 24
    assert cap["recurrent_s_bytes_per_request"] > 0
    assert cap["valkey_chunk_mb"] <= 32
    assert cap["recommended_ram_mb"] >= int(cap["working_set_mib"] * 1.29)


def test_prefix_report_recompute_telemetry():
    prefix_report.clear()
    ctx1 = prefix_report.begin("c1", {"messages": [{"role": "user", "content": "hi"}]})
    prefix_report.finish(ctx1, {"prompt_tokens": 10000, "cache_n": 8000, "prompt_ms": 120.0})
    ctx2 = prefix_report.begin("c1", {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "ok"}]})
    prefix_report.finish(ctx2, {"prompt_tokens": 12000, "cache_n": 0, "prompt_ms": 800.0})

    snap = prefix_report.kv_telemetry_snapshot()
    assert snap["requests"] == 2
    assert snap["prompt_tokens_total"] == 22000
    assert snap["cached_tokens_total"] == 8000
    assert snap["uncached_tokens_total"] == 14000
    assert snap["cold_eviction_recomputes"] == 1
    assert snap["buckets"]["8k-32k"]["count"] == 2
    prefix_report.clear()


@pytest.mark.asyncio
async def test_valkey_parallel_hash_and_fallback_and_router():
    store: dict[str, dict[bytes, bytes]] = {}
    ttls: dict[str, int] = {}
    allow_ph = False

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        def bulk(b: bytes | None) -> bytes:
            if b is None:
                return b"$-1\r\n"
            return f"${len(b)}\r\n".encode("ascii") + b + b"\r\n"

        try:
            while True:
                hdr = await reader.readline()
                if not hdr:
                    break
                assert hdr.startswith(b"*")
                n = int(hdr[1:-2])
                argv: list[bytes] = []
                for _ in range(n):
                    ln = int((await reader.readline())[1:-2])
                    argv.append(await reader.readexactly(ln))
                    await reader.readexactly(2)
                cmd = argv[0].decode("ascii").upper()
                if cmd in ("PHSET", "PHGET") and not allow_ph:
                    writer.write(b"-ERR unknown command\r\n")
                elif cmd in ("PHSET", "HSET"):
                    key = argv[1].decode("utf-8")
                    h = store.setdefault(key, {})
                    for i in range(2, len(argv), 2):
                        h[argv[i]] = argv[i + 1]
                    writer.write(b":1\r\n")
                elif cmd in ("PHGET", "HGET"):
                    key = argv[1].decode("utf-8")
                    val = store.get(key, {}).get(argv[2])
                    writer.write(bulk(val))
                elif cmd == "EXPIRE":
                    key = argv[1].decode("utf-8")
                    ttls[key] = int(argv[2].decode("ascii"))
                    writer.write(b":1\r\n")
                else:
                    writer.write(b"+OK\r\n")
                await writer.drain()
        finally:
            writer.close()

    srv = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    valkey_cache.reset_stats()
    try:
        client = valkey_cache.ValkeyL3Client(url=f"redis://127.0.0.1:{port}", ttl_sec=600, chunk_mb=1)
        payload = b"kv-state-bytes-" * 200_000  # ~3 MB -> 3 chunks
        ok = await client.put_prefix_state("abc123", payload)
        assert ok is True
        assert client._ph_supported is False
        assert ttls["telecode:kv:abc123"] == 600

        restored = await client.get_prefix_state("abc123")
        assert restored == payload

        # Now test PHSET path when Valkey 9.2 supports it
        allow_ph = True
        client_ph = valkey_cache.ValkeyL3Client(url=f"redis://127.0.0.1:{port}", ttl_sec=0, chunk_mb=32)
        assert await client_ph.put_prefix_state("ph99", b"hello-valkey92")
        assert client_ph._ph_supported is True
        assert await client_ph.get_prefix_state("ph99") == b"hello-valkey92"

        # CacheAwareRouter test
        router = valkey_cache.CacheAwareRouter(["http://w1", "http://w2"], max_skew=2)
        hashes = router.prefix_hashes(list(range(128)), block_size=64)
        router.record_prefix("http://w1", hashes)
        router.set_inflight("http://w1", 2)
        router.set_inflight("http://w2", 0)
        assert router.select_worker(hashes) == "http://w1"  # within max_skew=2
        router.set_inflight("http://w1", 5)
        assert router.select_worker(hashes) == "http://w2"  # skewed beyond max_skew -> failover
    finally:
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_api_telemetry_kv_route():
    prefix_report.clear()
    app = web.Application()
    api_telemetry.register_routes(app)
    async with TestClient(TestServer(app)) as cli:
        resp = await cli.get("/api/telemetry/kv")
        assert resp.status == 200
        body = await resp.json()
        assert body["success"] is True
        assert "recompute_share_pct" in body["kv"]
        assert "mode" in body["valkey"]
