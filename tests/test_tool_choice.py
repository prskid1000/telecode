"""Tests for tool_choice normalization and llama-server compatibility."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from proxy.translate import (  # noqa: E402
    _anthropic_tool_choice_to_openai,
    _normalize_tool_choice,
    anthropic_request_to_internal,
    openai_request_to_internal,
)


def test_normalize_tool_choice_strings():
    assert _normalize_tool_choice("auto", None) == ("auto", None)
    assert _normalize_tool_choice("none", None) == ("none", None)
    assert _normalize_tool_choice("any", None) == ("required", None)
    assert _normalize_tool_choice("required", None) == ("required", None)
    assert _normalize_tool_choice(None, None) == (None, None)


def test_normalize_tool_choice_anthropic_named_tool():
    tools = [
        {"type": "function", "function": {"name": "web_search"}},
        {"type": "function", "function": {"name": "bash"}},
    ]
    tc, kept = _normalize_tool_choice({"type": "tool", "name": "web_search"}, tools)
    # named form for llama-server's grammar; every tool stays declared (the tool list starts the prompt)
    assert tc == {"type": "function", "function": {"name": "web_search"}}
    assert kept is tools


def test_normalize_tool_choice_openai_named_tool():
    tools = [
        {"type": "function", "function": {"name": "web_search"}},
        {"type": "function", "function": {"name": "bash"}},
    ]
    tc, kept = _normalize_tool_choice(
        {"type": "function", "function": {"name": "web_search"}}, tools
    )
    assert tc == {"type": "function", "function": {"name": "web_search"}}
    assert len(kept) == 2


def test_anthropic_request_to_internal_named_tool_choice():
    req = {
        "model": "claude-3-7-sonnet",
        "messages": [{"role": "user", "content": "Search for news"}],
        "tools": [
            {
                "name": "web_search",
                "description": "Search web",
                "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
            {
                "name": "bash",
                "description": "Run bash",
                "input_schema": {"type": "object", "properties": {"cmd": {"type": "string"}}},
            },
        ],
        "tool_choice": {"type": "tool", "name": "web_search"},
    }
    internal = anthropic_request_to_internal(req)
    assert internal["tool_choice"] == {"type": "function", "function": {"name": "web_search"}}
    assert [t["function"]["name"] for t in internal["tools"]] == ["web_search", "bash"]


def test_openai_request_to_internal_named_tool_choice():
    req = {
        "model": "gpt-4o",
        "messages": [{"role": "user", "content": "Search for news"}],
        "tools": [
            {
                "type": "function",
                "function": {"name": "web_search", "parameters": {"type": "object"}},
            },
            {
                "type": "function",
                "function": {"name": "bash", "parameters": {"type": "object"}},
            },
        ],
        "tool_choice": {"type": "function", "function": {"name": "web_search"}},
    }
    internal = openai_request_to_internal(req)
    assert internal["tool_choice"] == {"type": "function", "function": {"name": "web_search"}}
    assert len(internal["tools"]) == 2


def test_anthropic_tool_choice_to_openai_standalone():
    # no tool list to check the name against: falls back to "required"
    assert _anthropic_tool_choice_to_openai({"type": "tool", "name": "foo"}) == "required"
    assert _anthropic_tool_choice_to_openai("auto") == "auto"
    assert _anthropic_tool_choice_to_openai("any") == "required"
    assert _anthropic_tool_choice_to_openai("none") == "none"
    assert _anthropic_tool_choice_to_openai(None) is None


def test_structured_output_across_anthropic_openai_responses_and_gemini():
    from proxy.translate import gemini_request_to_internal, normalize_responses_request

    sample_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"ok": {"type": "boolean"}, "summary": {"type": "string"}},
        "required": ["ok", "summary"],
    }

    # 1. Anthropic output_config.format (effort preserved + format translated, $schema stripped)
    anth = anthropic_request_to_internal({
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "check"}],
        "output_config": {
            "effort": "high",
            "format": {"type": "json_schema", "schema": sample_schema},
        },
    })
    assert anth["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "response",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}, "summary": {"type": "string"}},
                "required": ["ok", "summary"],
            },
        },
    }

    # 2. Anthropic legacy output_format
    anth_legacy = anthropic_request_to_internal({
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "check"}],
        "output_format": {"type": "json_object"},
    })
    assert anth_legacy["response_format"] == {"type": "json_object"}

    # 3. Anthropic StructuredOutput sole-tool forcing vs multi-tool preservation
    so_tool = {"name": "StructuredOutput", "description": "Emit JSON", "input_schema": sample_schema}
    sole_anth = anthropic_request_to_internal({
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "check"}],
        "tools": [so_tool],
    })
    assert sole_anth["tool_choice"] == {"type": "function", "function": {"name": "StructuredOutput"}}
    multi_anth = anthropic_request_to_internal({
        "model": "claude-sonnet-4-6",
        "messages": [{"role": "user", "content": "check"}],
        "tools": [{"name": "Read", "input_schema": {"type": "object"}}, so_tool],
        "tool_choice": {"type": "auto"},
    })
    assert multi_anth["tool_choice"] == "auto"

    # 4. Codex /v1/responses text.format schema cleaning & top-level schema shape
    codex_body, _ = normalize_responses_request(
        {
            "model": "gpt-5.4",
            "input": [{"role": "user", "content": "hi"}],
            "text": {"format": {"type": "json_schema", "name": "answer", "json_schema": {"schema": sample_schema}}},
        },
        active_model="qwen4",
        inference_defaults={"reasoning": {"enabled": True}},
    )
    assert codex_body["text"]["format"] == {
        "type": "json_schema",
        "name": "answer",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}, "summary": {"type": "string"}},
            "required": ["ok", "summary"],
        },
    }
    assert codex_body["reasoning_format"] == "deepseek"

    # 5. OpenAI /v1/chat/completions response_format + reasoning_format split
    oa = openai_request_to_internal(
        {
            "model": "qwen4",
            "messages": [{"role": "user", "content": "hi"}],
            "response_format": {"type": "json_schema", "schema": sample_schema},
        },
        inference_defaults={"reasoning": {"enabled": True}},
    )
    assert oa["response_format"]["json_schema"]["schema"]["type"] == "object"
    assert "$schema" not in oa["response_format"]["json_schema"]["schema"]
    assert oa["reasoning_format"] == "deepseek"

    # 6. Gemini responseMimeType case-insensitive + schema cleanup
    gem = gemini_request_to_internal({
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "generationConfig": {
            "responseMimeType": "APPLICATION/JSON",
            "responseSchema": {"type": "OBJECT", "properties": {"count": {"type": "INTEGER"}}},
        },
    })
    assert gem["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "response",
            "strict": True,
            "schema": {"type": "object", "properties": {"count": {"type": "integer"}}},
        },
    }


def test_reserve_structured_thinking_headroom():
    from proxy.translate import normalize_responses_request, reserve_structured_thinking_headroom

    # 1.response_format with bounded max_tokens reserves 50% headroom when thinking cap unset
    b1 = {
        "max_tokens": 2048,
        "messages": [{"role": "user", "content": "hi"}],
        "response_format": {"type": "json_object"},
    }
    reserve_structured_thinking_headroom(b1)
    assert b1["thinking_budget_tokens"] == 1024

    # 2. Clamps an oversized explicit budget down to 50%, preserves smaller explicit budgets
    b2 = {"max_tokens": 2048, "thinking_budget_tokens": 16000, "response_format": {"type": "json_object"}}
    reserve_structured_thinking_headroom(b2)
    assert b2["thinking_budget_tokens"] == 1024

    b3 = {"max_tokens": 2048, "thinking_budget_tokens": 400, "response_format": {"type": "json_object"}}
    reserve_structured_thinking_headroom(b3)
    assert b3["thinking_budget_tokens"] == 400

    # 3. Leaves non-structured requests and thinking-disabled requests untouched
    b4 = {"max_tokens": 2048, "messages": [{"role": "user", "content": "hi"}]}
    reserve_structured_thinking_headroom(b4)
    assert "thinking_budget_tokens" not in b4

    b5 = {
        "max_tokens": 2048,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {"type": "json_object"},
    }
    reserve_structured_thinking_headroom(b5)
    assert "thinking_budget_tokens" not in b5

    # 4. StructuredOutput tool and Codex /v1/responses text.format + max_output_tokens
    b6 = {
        "max_tokens": 3000,
        "tools": [{"type": "function", "function": {"name": "StructuredOutput"}}],
    }
    reserve_structured_thinking_headroom(b6)
    assert b6["thinking_budget_tokens"] == 1500

    codex_b, _ = normalize_responses_request(
        {
            "model": "gpt-5.4",
            "max_output_tokens": 4096,
            "input": [{"role": "user", "content": "hi"}],
            "text": {"format": {"type": "json_object"}},
        },
        active_model="qwen4",
    )
    assert codex_b["thinking_budget_tokens"] == 2048

    # Codex keeps tools when schema is sent alongside real tools
    codex_tools_b, _ = normalize_responses_request(
        {
            "model": "gpt-5.4",
            "input": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "name": "shell", "parameters": {"type": "object"}}],
            "text": {"format": {"type": "json_schema", "name": "res", "schema": {"type": "object"}}},
        },
        active_model="qwen4",
    )
    assert len(codex_tools_b["tools"]) == 1
    assert "format" not in (codex_tools_b.get("text") or {})
    assert "matching schema" in codex_tools_b["instructions"]


def test_real_stop_reason_and_thinking_tokens_across_protocols():
    import json
    from proxy.translate import (
        AnthropicStreamState,
        GeminiStreamState,
        ReasoningState,
        enrich_openai_usage_and_finish,
        enrich_responses_usage,
        openai_response_to_anthropic,
        openai_response_to_gemini,
    )

    # 1. Anthropic stream hits max_tokens inside <think> with usage omitting reasoning_tokens
    st = AnthropicStreamState(
        reasoning=ReasoningState(emit_thinking=True, enabled=True),
        client_model="qwen4",
        max_tokens=100,
    )
    st._message_started = True
    st.step({"choices": [{"delta": {"content": "<think>deep reasoning without closing"}, "finish_reason": None}]})
    st.step({"choices": [{"delta": {}, "finish_reason": "length"}]})
    frames = st.step({"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 100}})
    assert b'"stop_reason": "max_tokens"' in frames
    assert b'"thinking_tokens": 100' in frames

    # 2. Anthropic stream truncated without finish_reason at max_tokens also reports max_tokens + thinking_tokens
    st2 = AnthropicStreamState(
        reasoning=ReasoningState(emit_thinking=False, enabled=True),
        client_model="qwen4",
        max_tokens=64,
    )
    st2._message_started = True
    st2.step({"choices": [{"delta": {"content": "<think>hidden thinking "}, "finish_reason": None}]})
    st2.step({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 64}})
    tail = st2.finish(force=True)
    assert b'"stop_reason": "max_tokens"' in tail
    assert b'"thinking_tokens": 64' in tail

    # 3. Non-stream Anthropic, Gemini, OpenAI, and Codex Responses
    raw_openai = {
        "id": "c1",
        "choices": [{"message": {"role": "assistant", "content": "<think>thinking steps</think>{\"ok\": true}"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 40},
    }
    anth = openai_response_to_anthropic(raw_openai, client_model="qwen4", max_tokens=100)
    assert anth["usage"]["thinking_tokens"] > 0
    assert anth["stop_reason"] == "end_turn"

    raw_cut = {
        "id": "c2",
        "choices": [{"message": {"role": "assistant", "content": "<think>still thinking..."}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 50},
    }
    anth_cut = openai_response_to_anthropic(raw_cut, client_model="qwen4", max_tokens=50)
    assert anth_cut["stop_reason"] == "max_tokens"
    assert anth_cut["usage"]["thinking_tokens"] == 50

    gem = openai_response_to_gemini(raw_cut, client_model="qwen4", max_tokens=50)
    assert gem["candidates"][0]["finishReason"] == "MAX_TOKENS"
    assert gem["usageMetadata"]["thoughtsTokenCount"] == 50

    oa = enrich_openai_usage_and_finish(raw_cut, 20, 0, max_tokens=50, in_think=True)
    assert oa["usage"]["completion_tokens_details"]["reasoning_tokens"] == 50
    assert oa["choices"][0]["finish_reason"] == "length"

    gs = GeminiStreamState(reasoning=ReasoningState(emit_thinking=False, enabled=True), client_model="qwen4", response_id="r1", max_tokens=50)
    gs.step({"choices": [{"delta": {"content": "<think>thinking..."}, "finish_reason": None}]})
    gs.step({"choices": [{"delta": {}, "finish_reason": "length"}], "usage": {"prompt_tokens": 10, "completion_tokens": 50}})
    gem_fin = json.loads(gs.finish().decode()[6:])
    assert gem_fin["candidates"][0]["finishReason"] == "MAX_TOKENS"
    assert gem_fin["usageMetadata"]["thoughtsTokenCount"] == 50

    resp_enriched = enrich_responses_usage(
        {
            "output": [
                {"type": "reasoning", "content": [{"type": "reasoning_text", "text": "a" * 30}]},
                {"type": "message", "content": [{"type": "output_text", "text": "b" * 10}]},
            ],
            "usage": {"input_tokens": 10, "output_tokens": 40, "total_tokens": 50},
            "status": "completed",
        },
        0, 0, max_output_tokens=40,
    )
    assert resp_enriched["usage"]["output_tokens_details"]["reasoning_tokens"] == 30
    assert resp_enriched["status"] == "incomplete"
    assert resp_enriched["incomplete_details"] == {"reason": "max_output_tokens"}
