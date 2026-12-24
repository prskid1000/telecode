"""Streaming rounds against a fake llama-server, with its real event order: finish chunk, usage chunk, [DONE]."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import web

from proxy import conv_state, llama_caps, request_log
from proxy import server as srv

MODEL = "qwen4-35b-a3b"
BASH = {"type": "function", "function": {"name": "Bash", "description": "d", "parameters": {"type": "object", "properties": {}}}}
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}}
RF = {"type": "json_schema", "json_schema": {"name": "r", "schema": SCHEMA}}


def ev(d):
    return ("data: " + json.dumps(d) + "\n\n").encode()


def ch(delta=None, fin=None):
    return ev({"choices": [{"index": 0, "delta": delta or {}, "finish_reason": fin}]})


def so(args):
    return ch({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "StructuredOutput", "arguments": args}}]})


USAGE = ev({"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 50}})
DONE = b"data: [DONE]\n\n"
PROSE = [ch({"content": "plain answer, no json"}), ch({}, "stop"), USAGE, DONE]
CALL = [so('{"a":"b"}'), ch({}, "tool_calls"), USAGE, DONE]


class Sup:
    @asynccontextmanager
    async def use_model(self, m):
        yield m

    async def begin_request(self): ...
    async def end_request(self): ...
    def alive(self): return True
    def active_model(self): return MODEL


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(conv_state, "STORE", conv_state.ConvStore(tmp_path / "c.json"))
    for n in ("new_request", "set_request_preview", "append_intercept", "set_response_preview", "finish"):
        monkeypatch.setattr(request_log, n, lambda *a, **k: None)

    async def sup(): return Sup()
    async def loc(): return ""
    async def yes(*a, **k): return True
    monkeypatch.setattr(srv, "get_supervisor", sup)
    monkeypatch.setattr(srv.llama_cfg, "resolve_model", lambda m: MODEL)
    monkeypatch.setattr(srv, "_get_location", loc)
    monkeypatch.setattr(llama_caps, "supports_defer_loading", yes)
    monkeypatch.setattr(llama_caps, "has_settled", lambda m: True)

    class R:
        seen: list = []
        gone = None

        @asynccontextmanager
        async def up(self, *script):
            self.seen, left = [], list(script)

            async def handler(req):
                self.seen.append(await req.json())
                step = left.pop(0) if len(left) > 1 else left[0]
                if callable(step):
                    return await step(req)
                r = web.StreamResponse(headers={"content-type": "text/event-stream"})
                await r.prepare(req)
                for c in step:
                    await r.write(c)
                return r

            async def serve(app, cancel=False):
                runner = web.AppRunner(app, handler_cancellation=cancel)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

            a = web.Application()
            a.router.add_post("/v1/chat/completions", handler)
            r1, u1 = await serve(a, cancel=True)  # the fake server notices when the proxy drops the request
            monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: u1)
            b = web.Application()
            b.router.add_post("/v1/messages", srv.handle_anthropic_messages)
            b.router.add_post("/v1/chat/completions", srv.handle_openai_chat_completions)
            r2, u2 = await serve(b)
            async with aiohttp.ClientSession() as c:
                yield c, u2
            await r2.cleanup()
            await r1.cleanup()
    return R()


def openai(**k):
    return {"model": MODEL, "stream": True, "messages": [{"role": "user", "content": "q"}], **k}


def anthropic(**k):
    return {"model": MODEL, "stream": True, "max_tokens": 100, "messages": [{"role": "user", "content": "q"}], **k}


def go(rig, script, body, path="/v1/chat/completions"):
    async def run():
        async with rig.up(*script) as (c, u):
            async with c.post(u + path, json=body) as r:
                return await r.text()
    return asyncio.run(run())


def test_prose_instead_of_structured_output_is_retried(rig):
    out = go(rig, [PROSE, CALL], openai(tools=[BASH], response_format=RF))
    assert len(rig.seen) == 2
    assert "plain answer" not in out and '{\\"a\\": \\"b\\"}' in out and "[DONE]" in out


def test_intercepted_structured_output_reports_usage(rig):
    out = go(rig, [CALL], openai(tools=[BASH], response_format=RF))
    assert '"completion_tokens": 50' in out


def test_truncated_structured_output_says_so(rig):
    body = anthropic(tools=[{"name": "Bash", "input_schema": {"type": "object"}}],
                     output_config={"format": {"type": "json_schema", "schema": SCHEMA}})
    out = go(rig, [[so('{"a":"bbb'), ch({}, "length"), USAGE, DONE]], body, "/v1/messages")
    assert '"stop_reason": "max_tokens"' in out and "end_turn" not in out


def test_error_mid_stream_is_not_a_finished_answer(rig):
    script = [ch({"content": "Half an ans"}), ev({"error": {"code": 500, "message": "Compute error."}})]
    out = go(rig, [script], anthropic(), "/v1/messages")
    assert "event: error" in out and "Compute error." in out
    assert "message_stop" not in out and "end_turn" not in out
    assert out.count("content_block_start") == out.count("content_block_stop")


@pytest.mark.parametrize("stream", [True, False])
def test_a_request_whose_client_left_is_cancelled(rig, stream):
    async def run():
        started, dropped = asyncio.Event(), asyncio.Event()

        async def slow(req):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                dropped.set()
                raise

        async with rig.up(slow) as (c, u):
            t = asyncio.create_task(c.post(u + "/v1/chat/completions", json=openai(stream=stream)))
            await asyncio.wait_for(started.wait(), 10)
            if stream:
                (await t).close()   # the heartbeat has already opened the response
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            await asyncio.wait_for(dropped.wait(), 10)
    asyncio.run(run())


def test_a_defer_loading_refresh_keeps_the_synthetic_tool(rig, monkeypatch):
    # the first request after a model load: the probe answers only once the server is up
    async def probe(model, *, force=False): return force
    monkeypatch.setattr(llama_caps, "supports_defer_loading", probe)
    monkeypatch.setattr(llama_caps, "has_settled", lambda m: False)
    monkeypatch.setattr(srv, "_match_profile", lambda h: {"tool_search": True, "core_tools": [], "inject_managed": []})
    out = go(rig, [CALL], openai(tools=[BASH], response_format=RF))
    so_tool = [t["function"] for t in rig.seen[0]["tools"] if t["function"]["name"] == "StructuredOutput"]
    assert len(so_tool) == 1 and so_tool[0]["parameters"] == SCHEMA
    assert any(t["function"].get("defer_loading") for t in rig.seen[0]["tools"])
    assert '{\\"a\\": \\"b\\"}' in out


def test_a_failed_request_does_not_make_the_conversation_warm(rig):
    async def broken(req): return web.Response(status=500, text="no")
    body = openai()
    go(rig, [broken], body)
    key = conv_state.conversation_key(body, body["messages"])
    assert not conv_state.STORE.peek(key).get("warm") and "last_chars" not in conv_state.STORE.peek(key)
    go(rig, [PROSE], body)
    assert conv_state.STORE.peek(key)["warm"] and conv_state.STORE.peek(key)["last_chars"] > 0


def test_responses_ping_is_not_the_first_token(rig, monkeypatch):
    released = []

    @asynccontextmanager
    async def slot(body, **k):
        yield lambda: released.append(1)
    monkeypatch.setattr(srv, "_acquire_upstream_slot", slot)
    monkeypatch.setattr(srv.xlate, "normalize_responses_request", lambda b, **k: (dict(b), []))

    async def run():
        pinged, go_on = asyncio.Event(), asyncio.Event()

        async def up(req):
            r = web.StreamResponse()
            await r.prepare(req)
            await r.write(b":\n\n")
            pinged.set()
            await go_on.wait()
            await r.write(ev({"type": "response.created"}))
            return r
        a = web.Application()
        a.router.add_post("/v1/responses", up)
        b = web.Application()
        b.router.add_post("/v1/responses", srv.handle_openai_responses)
        urls, runners = [], []
        for app in (a, b):
            runners.append(web.AppRunner(app))
            await runners[-1].setup()
            site = web.TCPSite(runners[-1], "127.0.0.1", 0)
            await site.start()
            urls.append(f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}")
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: urls[0])
        async with aiohttp.ClientSession() as c:
            t = asyncio.create_task(c.post(urls[1] + "/v1/responses", json={"model": MODEL, "stream": True, "input": "q"}))
            await asyncio.wait_for(pinged.wait(), 10)
            await asyncio.sleep(0.2)
            assert released == []
            go_on.set()
            await (await t).text()
            assert released
        for r in runners:
            await r.cleanup()
    asyncio.run(run())
