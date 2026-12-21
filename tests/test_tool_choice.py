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
