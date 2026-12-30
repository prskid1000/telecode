from __future__ import annotations

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from llamacpp import config as llama_cfg
from proxy import server as proxy_server


@pytest.mark.asyncio
async def test_proxy_websocket_realtime_forwarding(monkeypatch):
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

    up_app.router.add_get("/v1/realtime", ws_echo)

    async with TestClient(TestServer(up_app)) as up_cli:
        up_url = str(up_cli.make_url("")).rstrip("/")
        monkeypatch.setattr(llama_cfg, "upstream_url", lambda: up_url)
        monkeypatch.setattr(llama_cfg, "enabled", lambda: False)

        p_app = web.Application()
        p_app.router.add_get("/v1/realtime", proxy_server.handle_ws_realtime)

        async with TestClient(TestServer(p_app)) as cli:
            async with cli.ws_connect("/v1/realtime") as ws:
                await ws.send_str('{"type":"session.update"}')
                assert await ws.receive_str() == 'echo:{"type":"session.update"}'
                await ws.send_bytes(b"\x01\x02")
                assert await ws.receive_bytes() == b"pcm:\x01\x02"

    assert "/v1/realtime" in seen
