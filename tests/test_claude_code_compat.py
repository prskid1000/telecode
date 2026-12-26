"""Unit tests for Claude Code compatibility Steps 1-4 (telecode-spec.md)."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

import config
from process import ModelLoadError
from proxy import conv_state
from proxy import server as srv
from proxy import translate as xlate
from services.engine.adapters import claude as claude_adapter


class _DummyResp:
    def __init__(self) -> None:
        self.status = 200
        self.headers: dict[str, str] = {}
        self.chunks: list[bytes] = []
        self.prepared = False

    async def prepare(self, _req: Any) -> None:
        self.prepared = True

    async def write(self, data: bytes) -> None:
        self.chunks.append(bytes(data))


class _FakeSupervisor:
    def __init__(self, fail_load: Exception | None = None) -> None:
        self._fail = fail_load

    class _Lease:
        def __init__(self, fail: Exception | None) -> None:
            self._fail = fail

        async def __aenter__(self):
            if self._fail is not None:
                raise self._fail
            return None

        async def __aexit__(self, *args: Any) -> None:
            return None

    def use_model(self, _model: str):
        return self._Lease(self._fail)

    async def begin_request(self) -> None:
        return None

    async def end_request(self) -> None:
        return None


def _mock_sup(monkeypatch, fail_load: Exception | None = None) -> None:
    sup = _FakeSupervisor(fail_load=fail_load)

    async def _get_sup():
        return sup

    monkeypatch.setattr(srv, "get_supervisor", _get_sup)
    monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 0)


# ── Step 1: Environment variables ────────────────────────────────────────────


def test_step1_claude_local_env_and_config_tool_env():
    env = claude_adapter.local_env(
        "qwen4-35b-a3b", proxy_port=8088, max_output_tokens=16384, base={}, window=196608,
    )
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "196608"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "196608"
    assert env["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] == "1"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "16384"
    for tier in ("OPUS", "SONNET", "HAIKU", "FABLE"):
        assert env[f"ANTHROPIC_DEFAULT_{tier}_MODEL"] == "qwen4-35b-a3b"

    # Existing caller environment values win
    env_override = claude_adapter.local_env(
        "qwen4-35b-a3b", proxy_port=8088, max_output_tokens=16384,
        base={"CLAUDE_CODE_MAX_CONTEXT_TOKENS": "99999", "CLAUDE_CODE_GATEWAY_HINT_HEADERS": "0"},
        window=196608,
    )
    assert env_override["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "99999"
    assert env_override["CLAUDE_CODE_GATEWAY_HINT_HEADERS"] == "0"

    tc_env = config.tool_env("claude-local")
    assert tc_env.get("CLAUDE_CODE_GATEWAY_HINT_HEADERS") == "1"
    assert tc_env.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS") == "16384"
    for tier in ("OPUS", "SONNET", "HAIKU", "FABLE"):
        assert tc_env.get(f"ANTHROPIC_DEFAULT_{tier}_MODEL") == tc_env.get("ANTHROPIC_MODEL")
    assert int(tc_env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "0")) > 0
    assert tc_env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS") == tc_env.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW")


# ── Step 2: Anthropic error shapes, pre-stream too-long, Retry-After ─────────


def test_step2_anthropic_error_parts_and_retry_after():
    llama_ctx = json.dumps({
        "error": {
            "type": "exceed_context_size_error",
            "message": "request (205123 tokens) exceeds the available context size (196608 tokens)",
            "n_prompt_tokens": 205123,
            "n_ctx": 196608,
        }
    })
    st, et, msg, ra = srv._anthropic_error_parts(400, llama_ctx)
    assert st == 400
    assert et == "invalid_request_error"
    assert msg == "prompt is too long: 205123 tokens > 196608 maximum (capability_rejected: prompt_too_long)"
    assert ra is None

    st2, et2, msg2, ra2 = srv._anthropic_error_parts(503, "Loading model", retry_after_hdr="240")
    assert st2 == 529
    assert et2 == "overloaded_error"
    assert "Loading model" in msg2
    assert ra2 == 60

    st3, et3, _, _ = srv._anthropic_error_parts(404, "missing")
    assert (st3, et3) == (404, "not_found_error")

    st4, et4, _, ra4 = srv._anthropic_error_parts(429, "slow down", retry_after_hdr="12")
    assert (st4, et4, ra4) == (429, "rate_limit_error", 12)

    st5, et5, _, _ = srv._anthropic_error_parts(500, "boom")
    assert (st5, et5) == (500, "api_error")


def test_step2_pre_stream_prompt_too_long_blocks_before_message_start(monkeypatch):
    async def _run() -> None:
        _mock_sup(monkeypatch)
        called_upstream = False

        class _NoCallSession:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def post(self, *args: Any, **kwargs: Any):
                nonlocal called_upstream
                called_upstream = True
                raise AssertionError("upstream must not be called on pre-stream prompt_too_long")

        async def _count(_msgs: Any) -> int:
            return 145

        monkeypatch.setattr(srv.aiohttp, "ClientSession", _NoCallSession)
        monkeypatch.setattr(srv.toks, "count_tokens", _count)

        prep = {
            "body": {"model": "m", "messages": [{"role": "user", "content": "x" * 200}], "stream": True},
            "deferred": [],
            "managed_intercept": set(),
            "auto_load": False,
            "client_model": "claude-sonnet-4-6",
            "active_model": "qwen4-35b-a3b",
            "reasoning_cfg": {},
            "profile": {},
            "conv_key": "k1",
            "is_compaction": False,
            "window_limit": 100,
            "request_class": "",
        }
        req = make_mocked_request("POST", "/v1/messages")
        resp = await srv._run_streaming(prep, req, srv.AnthropicAdapter("claude-sonnet-4-6"))
        assert resp.status == 400
        assert not called_upstream
        payload = json.loads(resp.body)
        assert payload == {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "prompt is too long: 145 tokens > 100 maximum (capability_rejected: prompt_too_long)",
            },
        }

        resp_ns = await srv._run_non_streaming(prep, req, "anthropic")
        assert resp_ns.status == 400
        assert json.loads(resp_ns.body) == payload

    asyncio.run(_run())


def test_step2_model_load_error_and_non_stream_upstream_errors(monkeypatch):
    async def _run() -> None:
        _mock_sup(monkeypatch, fail_load=ModelLoadError("loading"))
        prep = {
            "body": {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            "deferred": [],
            "managed_intercept": set(),
            "auto_load": False,
            "client_model": "claude-sonnet-4-6",
            "active_model": "qwen4-35b-a3b",
            "reasoning_cfg": {},
            "profile": {},
            "conv_key": "k1",
            "is_compaction": False,
            "window_limit": 0,
            "request_class": "",
        }
        req = make_mocked_request("POST", "/v1/messages")
        r_stream = await srv._run_streaming(prep, req, srv.AnthropicAdapter("claude-sonnet-4-6"))
        assert r_stream.status == 529
        assert int(r_stream.headers["Retry-After"]) <= 60
        assert json.loads(r_stream.body)["error"]["type"] == "overloaded_error"

        r_ns = await srv._run_non_streaming(prep, req, "anthropic")
        assert r_ns.status == 529
        assert json.loads(r_ns.body)["error"]["type"] == "overloaded_error"

        # OpenAI route keeps existing shape
        r_oai = await srv._run_non_streaming(prep, req, "openai")
        assert r_oai.status == 503
        assert json.loads(r_oai.body)["error"]["type"] == "model_load_error"

    asyncio.run(_run())


def test_step2_non_stream_upstream_error_anthropic_vs_openai(monkeypatch):
    async def _run() -> None:
        _mock_sup(monkeypatch)

        class _ErrResp:
            status = 503
            headers = {"Retry-After": "99"}

            async def text(self) -> str:
                return json.dumps({"error": {"type": "unavailable_error", "message": "Loading model"}})

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

        class _ErrSession:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def post(self, *args: Any, **kwargs: Any):
                return _ErrResp()

        monkeypatch.setattr(srv.aiohttp, "ClientSession", _ErrSession)
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:1234")

        prep = {
            "body": {"model": "m", "messages": [{"role": "user", "content": "hi"}], "stream": False},
            "deferred": [],
            "managed_intercept": set(),
            "auto_load": False,
            "client_model": "claude-sonnet-4-6",
            "active_model": "m",
            "reasoning_cfg": {},
            "profile": {},
            "conv_key": "k2",
            "is_compaction": False,
            "window_limit": 0,
            "request_class": "",
        }
        req = make_mocked_request("POST", "/v1/messages")
        r_anth = await srv._run_non_streaming(prep, req, "anthropic")
        assert r_anth.status == 529
        assert r_anth.headers["Retry-After"] == "60"
        assert json.loads(r_anth.body)["error"]["type"] == "overloaded_error"

        r_oai = await srv._run_non_streaming(prep, req, "openai")
        assert r_oai.status == 502
        assert json.loads(r_oai.body)["error"]["type"] == "upstream_error"

    asyncio.run(_run())


def test_step2_anthropic_stream_ends_cleanly_even_when_thinking_only(monkeypatch):
    async def _run() -> None:
        _mock_sup(monkeypatch)
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"<think>hmm</think>"},"finish_reason":null}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"length"}],"usage":{"prompt_tokens":10,"completion_tokens":3}}\n\n',
            b"data: [DONE]\n\n",
        ]

        class _OkResp:
            status = 200

            class _Content:
                async def iter_any(self):
                    for c in chunks:
                        yield c

            content = _Content()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

        class _OkSession:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def post(self, *args: Any, **kwargs: Any):
                return _OkResp()

        monkeypatch.setattr(srv.aiohttp, "ClientSession", _OkSession)
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:1234")

        resp = _DummyResp()
        adapter = srv.AnthropicAdapter("claude-sonnet-4-6")
        res = await srv._run_upstream_round(
            {"model": "m", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 64},
            {},
            resp,
            make_mocked_request("POST", "/v1/messages"),
            adapter,
            {"enabled": True, "emit_thinking_blocks": True},
            intercept_names=set(),
            known_names=set(),
            write_lock=asyncio.Lock(),
        )
        assert res is None
        wire = b"".join(resp.chunks).decode("utf-8")
        assert "event: message_delta" in wire
        assert "event: message_stop" in wire

    asyncio.run(_run())


def test_step2_handlers_invalid_json_and_count_tokens_errors(monkeypatch):
    async def _run() -> None:
        _mock_sup(monkeypatch, fail_load=ModelLoadError("loading"))
        monkeypatch.setattr(srv, "_prepare_internal_body", lambda *_a, **_k: _async_val({
            "body": {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            "active_model": "m",
        }))

        bad_req = make_mocked_request("POST", "/v1/messages", payload=None)

        async def _bad_json():
            raise json.JSONDecodeError("bad", "", 0)

        bad_req.json = _bad_json  # type: ignore[method-assign]
        r_bad = await srv.handle_anthropic_messages(bad_req)
        assert r_bad.status == 400
        assert json.loads(r_bad.body)["error"]["type"] == "invalid_request_error"

        ct_bad = make_mocked_request("POST", "/v1/messages/count_tokens", headers={"anthropic-version": "2023-06-01"})
        ct_bad.json = _bad_json  # type: ignore[method-assign]
        r_ct_bad = await srv.handle_count_tokens(ct_bad)
        assert r_ct_bad.status == 400
        assert json.loads(r_ct_bad.body)["error"]["type"] == "invalid_request_error"

        ct_req = make_mocked_request("POST", "/v1/messages/count_tokens", headers={"anthropic-version": "2023-06-01"})

        async def _ok_json():
            return {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

        ct_req.json = _ok_json  # type: ignore[method-assign]
        r_ct_load = await srv.handle_count_tokens(ct_req)
        assert r_ct_load.status == 529
        assert r_ct_load.headers["Retry-After"] == "5"
        assert json.loads(r_ct_load.body)["error"]["type"] == "overloaded_error"

    asyncio.run(_run())


async def _async_val(val: Any) -> Any:
    return val


# ── Step 3: Hint headers, auxiliary lane, session/agent keys, compaction ────


def test_step3_hint_headers_conv_keys_and_auxiliary_lane():
    body = {
        "system": "You are Claude Code.",
        "messages": [{"role": "user", "content": "hello"}],
    }
    msgs = body["messages"]
    # Headerless stays identical to legacy behavior
    k_none = conv_state.conversation_key(body, msgs)
    k_sess = conv_state.conversation_key(body, msgs, headers={"x-claude-code-session-id": "sess-42"})
    k_agent = conv_state.conversation_key(body, msgs, headers={
        "x-claude-code-session-id": "sess-42",
        "x-claude-code-agent-id": "sub-7",
    })
    assert len({k_none, k_sess, k_agent}) == 3

    # Compaction via header works even without prompt regex marker
    comp_body = {"messages": [{"role": "user", "content": "summarise"}], "cache_prompt": True, "cache_save": True}
    assert srv._prepare_compaction(comp_body, headers={"x-claude-code-compaction": "1"}) is True
    assert comp_body["cache_prompt"] is True
    assert comp_body["cache_save"] is False

    # Auxiliary lane disables cache_save and lowers priority to side lane (3)
    aux_body = {"messages": [{"role": "user", "content": "ping"}], "cache_save": True}
    srv._pin_side_request(aux_body, "m", "claude-sonnet-4-6", request_class="auxiliary")
    assert aux_body["cache_save"] is False
    assert aux_body["cache_prompt"] is False
    assert srv._upstream_priority(aux_body, warm=False, request_class="auxiliary") == 3
    assert srv._upstream_priority(aux_body, warm=True, request_class="auxiliary") == 3


def test_step3_context_compacted_header_clears_compacted_state(monkeypatch):
    async def _run() -> None:
        monkeypatch.setattr(srv.llama_cfg, "default_model", lambda: "m")
        monkeypatch.setattr(srv.llama_cfg, "resolve_model", lambda _m: "m")
        monkeypatch.setattr(srv.llama_cfg, "inference_for", lambda _m: {"reasoning": {}, "generation": {}})
        monkeypatch.setattr(srv.llama_cfg, "model_cfg", lambda _m: {})
        monkeypatch.setattr(srv.llama_cfg, "conversation_window", lambda _m: 8192)

        store = conv_state.STORE
        req_body = {
            "model": "claude-sonnet-4-6",
            "system": "sys",
            "messages": [{"role": "user", "content": "turn 1"}],
            "stream": False,
        }
        headers = {"x-claude-code-session-id": "s-clear-test"}
        key = conv_state.conversation_key(req_body, req_body["messages"], headers=headers)
        st = store.get(key)
        st["cut"] = 3
        st["clear_point"] = 5
        st["warm"] = True
        srv._WARM_CONVS[key] = 1.0
        try:
            req = make_mocked_request("POST", "/v1/messages", headers={**headers, "x-claude-code-context-compacted": "1"})
            prep = await srv._prepare_internal_body(req_body, req, "anthropic")
            assert prep["conv_key"] == key
            st_after = store.peek(key)
            assert "cut" not in st_after
            assert "clear_point" not in st_after
            assert "warm" not in st_after
            assert key not in srv._WARM_CONVS
        finally:
            srv._WARM_CONVS.pop(key, None)
            with store._lock:
                store._convs.pop(key, None)

    asyncio.run(_run())


# ── Step 4: Document/tool_reference/unknown blocks + prefix preservation ─────


def test_step4_document_tool_reference_unknown_once_and_prefix_preserved(caplog):
    # 1. Standard conversation prefix is byte-for-byte unchanged
    base_req = {
        "model": "claude-sonnet-4-6",
        "system": [{"type": "text", "text": "You are Claude Code."}],
        "tools": [{"name": "Read", "description": "Read file", "input_schema": {"type": "object", "properties": {}}}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Read foo.py"}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "tu_1", "name": "Read", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "print(1)"}]},
        ],
    }
    int_a = xlate.anthropic_request_to_internal(base_req, inference_defaults={"reasoning": {"enable_thinking": False}})
    int_b = xlate.anthropic_request_to_internal(json.loads(json.dumps(base_req)), inference_defaults={"reasoning": {"enable_thinking": False}})
    assert json.dumps(int_a["messages"], sort_keys=True) == json.dumps(int_b["messages"], sort_keys=True)
    assert json.dumps(int_a["tools"], sort_keys=True) == json.dumps(int_b["tools"], sort_keys=True)

    # 2. Text doc, nested content doc, PDF placeholder doc, tool_reference, and unknown block warning once
    prev_warned = set(xlate._WARNED_BLOCK_TYPES)
    xlate._WARNED_BLOCK_TYPES.discard("custom_widget_xyz")
    try:
        with caplog.at_level(logging.WARNING, logger="telecode.proxy.translate"):
            rich_req = {
                "model": "claude-sonnet-4-6",
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "document", "title": "notes.txt", "source": {"type": "text", "data": "hello doc"}},
                        {"type": "document", "title": "part.md", "source": {"type": "content", "content": [{"type": "text", "text": "nested text"}]}},
                        {"type": "document", "title": "spec.pdf", "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQK"}},
                        {"type": "tool_reference", "tool_name": "Grep"},
                        {"type": "custom_widget_xyz", "foo": 1},
                        {"type": "custom_widget_xyz", "foo": 2},
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_2",
                            "content": [
                                {"type": "text", "text": "found:"},
                                {"type": "tool_reference", "tool_name": "Glob"},
                                {"type": "document", "title": "err.log", "source": {"type": "text", "data": "line 1"}},
                                {"type": "custom_widget_xyz", "foo": 3},
                            ],
                        },
                    ],
                }],
            }
            converted = xlate.anthropic_request_to_internal(rich_req)
        warns = [r for r in caplog.records if "custom_widget_xyz" in r.message]
        assert len(warns) == 1
        msgs = converted["messages"]
        user_msg = next(m for m in msgs if m["role"] == "user")
        tool_msg = next(m for m in msgs if m["role"] == "tool")
        user_txt = (
            user_msg["content"]
            if isinstance(user_msg["content"], str)
            else "\n".join(b.get("text", "") for b in user_msg["content"] if isinstance(b, dict))
        )
        assert "hello doc" in user_txt
        assert "nested text" in user_txt
        assert "[PDF not shown: this model cannot read it]" in user_txt
        assert "[Tool reference: Grep]" in user_txt
        assert "[Unsupported custom_widget_xyz block omitted]" in user_txt
        assert "[Tool reference: Glob]" in tool_msg["content"]
        assert "line 1" in tool_msg["content"]
        assert "[Unsupported custom_widget_xyz block omitted]" in tool_msg["content"]
    finally:
        xlate._WARNED_BLOCK_TYPES.clear()
        xlate._WARNED_BLOCK_TYPES.update(prev_warned)



# ── Step 5: Context editing (proxy.context_clear, default OFF) ────────────────


def _build_tool_history(n_turns: int = 8, payload_chars: int = 1200) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [{"role": "system", "content": "You are Claude Code."}]
    for i in range(n_turns):
        tname = "Grep" if i == 1 else "Read"
        msgs.append({"role": "user", "content": f"step {i}"})
        msgs.append({
            "role": "assistant",
            "reasoning_content": f"thinking step {i} " * 10,
            "content": None,
            "tool_calls": [{
                "id": f"call_{i}",
                "type": "function",
                "function": {"name": tname, "arguments": json.dumps({"path": f"f{i}.py", "pad": "a" * 80})},
            }],
        })
        msgs.append({"role": "tool", "tool_call_id": f"call_{i}", "content": f"RESULT_{i}: " + ("X" * payload_chars)})
        msgs.append({"role": "assistant", "content": f"noted {i}"})
    msgs.append({"role": "user", "content": "final question"})
    return msgs


def test_step5_defaults_off_and_beta_validation():
    from proxy import config as proxy_config
    from proxy import context_edit

    assert proxy_config.context_clear() is False
    assert proxy_config.context_clear_trigger_pct() == 70
    assert proxy_config.context_clear_step_pct() == 28

    # All real B1 betas observed from claude.exe are supported
    b1_betas = (
        "claude-code-20250219,interleaved-thinking-2025-05-14,"
        "context-management-2025-06-27,mid-conversation-tool-changes-2026-07-01,"
        "thinking-token-count-2026-05-13,effort-2025-11-24,thinking-display-updates-2026-08-18"
    )
    assert context_edit.find_unsupported_beta(context_edit.parse_anthropic_betas({"anthropic-beta": b1_betas})) is None
    assert context_edit.find_unsupported_beta(
        context_edit.parse_anthropic_betas({"anthropic-beta": "claude-code-20250219,unknown-beta-2099"})
    ) == "unknown-beta-2099"


def test_step5_unsupported_beta_returns_400_capability_rejected():
    async def _run() -> None:
        async def _body():
            return {"model": "m", "messages": [{"role": "user", "content": "hi"}]}

        req = make_mocked_request("POST", "/v1/messages", headers={"anthropic-beta": "foo-unsupported-2026"})
        req.json = _body  # type: ignore[method-assign]
        r = await srv.handle_anthropic_messages(req)
        assert r.status == 400
        assert json.loads(r.body) == {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "capability_rejected: beta_header:foo-unsupported-2026",
            },
        }

        req_ct = make_mocked_request(
            "POST", "/v1/messages/count_tokens",
            headers={"anthropic-version": "2023-06-01", "anthropic-beta": "foo-unsupported-2026"},
        )
        req_ct.json = _body  # type: ignore[method-assign]
        r_ct = await srv.handle_count_tokens(req_ct)
        assert r_ct.status == 400
        assert json.loads(r_ct.body)["error"]["message"] == "capability_rejected: beta_header:foo-unsupported-2026"

    asyncio.run(_run())


def test_step5_clear_tool_uses_keep_exclude_running_and_clear_at_least():
    from proxy import context_edit

    async def _approx_count(msgs: list[dict[str, Any]], _tools: Any = None) -> int:
        return sum(len(json.dumps(m)) // 4 for m in msgs)

    async def _run() -> None:
        # 1. With proxy_clear=False and clear_thinking keep=all: prompt is untouched, applied_edits=[]
        msgs_base = _build_tool_history(6, payload_chars=800)
        internal_noop = {"messages": json.loads(json.dumps(msgs_base))}
        res_noop = await context_edit.apply_context_edits(
            internal_noop,
            client_cm={"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
            betas=["context-management-2025-06-27"],
            proxy_clear_enabled=False,
            conv_window=10000,
            trigger_pct=70,
            step_pct=28,
            state={},
            count_tokens_fn=_approx_count,
        )
        assert res_noop == {"applied_edits": []}
        assert internal_noop["messages"] == msgs_base

        # 2. clear_tool_uses_20250919 respects keep=2, exclude_tools=['Grep'], clear_tool_inputs=True,
        #    and skips running call_99 (unmatched tool_call at tail)
        msgs_run = _build_tool_history(6, payload_chars=1000)
        msgs_run.insert(-1, {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_running", "type": "function", "function": {"name": "Bash", "arguments": '{"cmd":"sleep 9"}'}}],
        })
        internal_api = {"messages": json.loads(json.dumps(msgs_run))}
        res_api = await context_edit.apply_context_edits(
            internal_api,
            client_cm={"edits": [
                {"type": "clear_thinking_20251015", "keep": {"type": "thinking_turns", "value": 2}},
                {
                    "type": "clear_tool_uses_20250919",
                    "trigger": {"type": "input_tokens", "value": 1000},
                    "keep": {"type": "tool_uses", "value": 2},
                    "exclude_tools": ["Grep"],
                    "clear_tool_inputs": True,
                },
            ]},
            betas=["context-management-2025-06-27"],
            proxy_clear_enabled=False,
            conv_window=10000,
            trigger_pct=70,
            step_pct=28,
            state={},
            count_tokens_fn=_approx_count,
        )
        assert res_api is not None
        etypes = {e["type"]: e for e in res_api["applied_edits"]}
        assert etypes["clear_thinking_20251015"]["cleared_thinking_turns"] > 0
        assert etypes["clear_tool_uses_20250919"]["cleared_tool_uses"] >= 2
        assert etypes["clear_tool_uses_20250919"]["cleared_input_tokens"] > 0
        tool_by_id = {m["tool_call_id"]: m["content"] for m in internal_api["messages"] if m.get("role") == "tool"}
        assert "Old tool result for Read cleared" in tool_by_id["call_0"]
        assert "RESULT_1:" in tool_by_id["call_1"]  # Grep excluded!
        assert "RESULT_4:" in tool_by_id["call_4"]  # last 2 kept!
        assert "RESULT_5:" in tool_by_id["call_5"]
        asst_by_call = {
            tc["id"]: tc["function"]["arguments"]
            for m in internal_api["messages"] if m.get("role") == "assistant"
            for tc in (m.get("tool_calls") or [])
        }
        assert asst_by_call["call_0"] == '{"_cleared":true}'
        assert asst_by_call["call_running"] == '{"cmd":"sleep 9"}'

        # 3. Impossible clear_at_least -> clears nothing
        internal_unmet = {"messages": json.loads(json.dumps(msgs_base))}
        res_unmet = await context_edit.apply_context_edits(
            internal_unmet,
            client_cm={"edits": [{
                "type": "clear_tool_uses_20250919",
                "trigger": {"type": "input_tokens", "value": 500},
                "clear_at_least": {"type": "input_tokens", "value": 999999},
            }]},
            betas=["context-management-2025-06-27"],
            proxy_clear_enabled=False,
            conv_window=10000,
            trigger_pct=70,
            step_pct=28,
            state={},
            count_tokens_fn=_approx_count,
        )
        assert res_unmet == {"applied_edits": []}
        assert internal_unmet["messages"] == msgs_base

    asyncio.run(_run())


def test_step5_proxy_context_clear_monotonic_and_response_wiring():
    from proxy import context_edit

    async def _approx_count(msgs: list[dict[str, Any]], _tools: Any = None) -> int:
        return sum(len(json.dumps(m)) // 4 for m in msgs)

    async def _run() -> None:
        state: dict[str, Any] = {}
        # Window 3600 -> trigger at 70% = 2520 tokens, step 28% = 1008 tokens
        msgs_small = _build_tool_history(4, payload_chars=600)
        b1 = {"messages": json.loads(json.dumps(msgs_small))}
        r1 = await context_edit.apply_context_edits(
            b1, client_cm=None, betas=[], proxy_clear_enabled=True,
            conv_window=3600, trigger_pct=70, step_pct=28, state=state, count_tokens_fn=_approx_count,
        )
        assert r1 == {"applied_edits": []}
        assert "clear_point" not in state

        # Grow history past 70% (2520 tokens)
        msgs_big = _build_tool_history(8, payload_chars=1200)
        b2 = {"messages": json.loads(json.dumps(msgs_big))}
        r2 = await context_edit.apply_context_edits(
            b2, client_cm=None, betas=[], proxy_clear_enabled=True,
            conv_window=3600, trigger_pct=70, step_pct=28, state=state, count_tokens_fn=_approx_count,
        )
        assert r2 is not None and len(r2["applied_edits"]) == 1
        cp1 = state["clear_point"]["end"]
        assert cp1 > 0

        # Next turn appends one more small message: below trigger post-clear, MUST re-apply
        # the exact same clear_point [0..cp1) deterministically without advancing!
        msgs_next = json.loads(json.dumps(msgs_big)) + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}]
        b3 = {"messages": json.loads(json.dumps(msgs_next))}
        r3 = await context_edit.apply_context_edits(
            b3, client_cm=None, betas=[], proxy_clear_enabled=True,
            conv_window=3600, trigger_pct=70, step_pct=28, state=state, count_tokens_fn=_approx_count,
        )
        assert r3 == {"applied_edits": []}
        assert state["clear_point"]["end"] == cp1
        assert json.dumps(b3["messages"][:cp1], sort_keys=True) == json.dumps(b2["messages"][:cp1], sort_keys=True)

        # Response wiring: streaming message_delta & non-streaming JSON carry context_management.applied_edits
        st = xlate.AnthropicStreamState(
            client_model="claude-sonnet-4-6",
            context_management=r2,
        )
        wire = st.step({
            "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 1},
        }).decode("utf-8")
        assert '"applied_edits"' in wire and '"clear_tool_uses_20250919"' in wire

        ns = xlate.openai_response_to_anthropic(
            {
                "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 1},
            },
            client_model="claude-sonnet-4-6",
            context_management=r2,
        )
        assert ns["context_management"] == r2

    asyncio.run(_run())
