from __future__ import annotations

import asyncio
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
import pytest

import config as app_config
from llamacpp import argv as llama_argv
from llamacpp import config as llama_cfg
from proxy import server as proxy_server


def test_omni_model_argv_and_env(monkeypatch, tmp_path):
    fake = {
        "llamacpp": {
            "enabled": True,
            "binary": "./llama/llama-server.exe",
            "omni_binary": "./llama-omni/llama-omni-server.exe",
            "host": "127.0.0.1",
            "port": 1234,
            "live_weights": True,
            "lmcache": True,
            "models": {
                "minicpm-o-5_5": {
                    "path": str(tmp_path / "LCO-MiniCPM-o-5_5-Q4_K_M.gguf"),
                    "backend": "omni",
                    "ctx_size": 16384,
                    "n_gpu_layers": 99,
                    "moe_slot_bank": 256,
                    "moe_decode_window": 48,
                    "tts_ctx_size": 4096,
                }
            },
        }
    }
    monkeypatch.setattr(
        app_config,
        "get_nested",
        lambda path, default=None: (
            fake["llamacpp"]
            if path == "llamacpp"
            else fake["llamacpp"]["models"]
            if path == "llamacpp.models"
            else fake["llamacpp"].get(path.split(".", 1)[1], default)
            if path.startswith("llamacpp.")
            else default
        ),
    )
    monkeypatch.setattr(llama_argv, "_drop_unsupported", lambda args: args)

    assert llama_cfg.is_omni_model("minicpm-o-5_5") is True
    args = llama_argv.build_argv("minicpm-o-5_5")
    assert args[0].endswith("llama-omni-server.exe")
    assert "--no-ui" not in args
    assert "--moe-slot-bank" in args and "256" in args
    assert "--moe-decode-window" in args and "48" in args
    assert "--tts-ctx-size" in args and "4096" in args

    env = llama_cfg.extra_env("minicpm-o-5_5")
    assert env["OMNI_TTS_RETRY_FIRST"] == "1"
    assert env["LLAMA_MOE_LOOKAHEAD_PREFETCH"] == "1"

    # Unpacked GGUF (no `les.moe.layout` KV) auto-suppresses `--moe-slot-bank` to prevent runtime error
    unpacked_gguf = tmp_path / "unpacked.gguf"
    unpacked_gguf.write_bytes(b"GGUF\x03\x00\x00\x00" + b"\x00" * 16)
    fake["llamacpp"]["models"]["minicpm-o-5_5"]["path"] = str(unpacked_gguf)
    monkeypatch.setattr(llama_argv, "_gguf_has_les_packed", lambda p: False if str(p) == str(unpacked_gguf) else True)
    args_unpacked = llama_argv.build_argv("minicpm-o-5_5")
    assert "--moe-slot-bank" not in args_unpacked
    assert "--moe-decode-window" not in args_unpacked
    assert "--tts-ctx-size" in args_unpacked


def test_generic_omni_bundle_autodetect_and_non_omni_suppression(tmp_path, monkeypatch):
    bundle = tmp_path / "generic-omni-model"
    (bundle / "audio").mkdir(parents=True)
    (bundle / "tts").mkdir(parents=True)
    (bundle / "audio" / "audio-F16.gguf").write_bytes(b"GGUF")
    (bundle / "tts" / "tts-F16.gguf").write_bytes(b"GGUF")
    main_gguf = bundle / "model-Q4_K_M.gguf"
    main_gguf.write_bytes(b"GGUF")

    plain_gguf = tmp_path / "plain.gguf"
    plain_gguf.write_bytes(b"GGUF")

    fake = {
        "llamacpp": {
            "enabled": True,
            "binary": "./llama/llama-server.exe",
            "omni_binary": "./llama-omni/llama-omni-server.exe",
            "models": {
                "any-omni": {
                    "path": str(main_gguf),
                    "omni_vision_backend": "gpu",
                },
                "forced-standard": {
                    "path": str(main_gguf),
                    "backend": "standard",
                },
                "plain-moe": {
                    "path": str(plain_gguf),
                    "moe_slot_bank": 128,
                    "tts_ctx_size": 2048,
                },
            },
        }
    }
    monkeypatch.setattr(
        app_config,
        "get_nested",
        lambda path, default=None: (
            fake["llamacpp"]
            if path == "llamacpp"
            else fake["llamacpp"]["models"]
            if path == "llamacpp.models"
            else fake["llamacpp"].get(path.split(".", 1)[1], default)
            if path.startswith("llamacpp.")
            else default
        ),
    )
    monkeypatch.setattr(llama_argv, "_drop_unsupported", lambda args: args)

    assert llama_cfg.is_omni_model("any-omni") is True
    assert llama_cfg.is_omni_model("forced-standard") is False
    omni_args = llama_argv.build_argv("any-omni")
    assert omni_args[0].endswith("llama-omni-server.exe")
    assert "--vision-preprocess" in omni_args and "gpu" in omni_args

    plain_args = llama_argv.build_argv("plain-moe")
    assert plain_args[0].endswith("llama-server.exe")
    assert "--tts-ctx-size" not in plain_args
    assert "--moe-slot-bank" not in plain_args


@pytest.mark.asyncio
async def test_proxy_websocket_realtime_and_omni_stream_forwarding(monkeypatch):
    seen = []

    up_app = web.Application()

    async def ws_echo(request: web.Request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        seen.append(request.path)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                await ws.send_str("echo:" + msg.data)
            elif msg.type == WSMsgType.BINARY:
                await ws.send_bytes(b"pcm:" + msg.data)
        return ws

    async def omni_init(request: web.Request):
        body = await request.json()
        return web.json_response({"success": True, "duplex": body.get("duplex_mode")})

    async def omni_decode(request: web.Request):
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(b'data: {"text":"hello"}\n\n')
        await resp.write_eof()
        return resp

    up_app.router.add_get("/v1/realtime", ws_echo)
    up_app.router.add_get("/backend", ws_echo)
    up_app.router.add_post("/v1/stream/omni_init", omni_init)
    up_app.router.add_post("/v1/stream/decode", omni_decode)

    async with TestClient(TestServer(up_app)) as up_cli:
        up_url = str(up_cli.make_url("")).rstrip("/")
        monkeypatch.setattr(llama_cfg, "upstream_url", lambda: up_url)
        monkeypatch.setattr(llama_cfg, "enabled", lambda: False)

        p_app = web.Application()
        p_app.router.add_get("/v1/realtime", proxy_server.handle_ws_realtime)
        p_app.router.add_get("/backend", proxy_server.handle_ws_omni_backend)
        p_app.router.add_route("*", "/v1/stream/{tail:.+}", proxy_server.handle_omni_stream_proxy)

        async with TestClient(TestServer(p_app)) as cli:
            # 1. Text & binary PCM over WebSocket /v1/realtime
            async with cli.ws_connect("/v1/realtime") as ws:
                await ws.send_str('{"type":"session.update"}')
                assert await ws.receive_str() == 'echo:{"type":"session.update"}'
                await ws.send_bytes(b"\x01\x02")
                assert await ws.receive_bytes() == b"pcm:\x01\x02"

            # 2. Full-duplex OpenBMB /backend WebSocket
            async with cli.ws_connect("/backend") as ws:
                await ws.send_str("ping")
                assert await ws.receive_str() == "echo:ping"

            # 3. Omni HTTP + SSE passthrough
            r1 = await cli.post("/v1/stream/omni_init", json={"duplex_mode": True})
            assert r1.status == 200 and (await r1.json())["duplex"] is True

            r2 = await cli.post("/v1/stream/decode", json={})
            assert r2.status == 200
            assert 'data: {"text":"hello"}' in await r2.text()

    assert "/v1/realtime" in seen and "/backend" in seen
