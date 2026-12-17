"""The Anthropic stream must carry llama.cpp's token usage, which arrives in a chunk AFTER the finish chunk.

With zeros in message_delta Claude Code believes the context is empty and never auto-compacts (2026-12-17).
"""
import json

from proxy import translate as xlate


def _events(raw: bytes):
    out = []
    for block in raw.decode().split("\n\n"):
        for line in block.split("\n"):
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


def _chunk(delta=None, finish=None, usage=None, choices=True):
    c = {"id": "x", "object": "chat.completion.chunk"}
    c["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}] if choices else []
    if usage:
        c["usage"] = usage
    return c


USAGE = {"prompt_tokens": 1000, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 900}}


def test_usage_after_finish_reaches_message_delta():
    st = xlate.AnthropicStreamState()
    raw = st.step(_chunk({"content": "hello"}))
    raw += st.step(_chunk(finish="stop"))
    assert not any(e.get("type") == "message_stop" for e in _events(raw)), "held until usage"
    raw += st.step(_chunk(choices=False, usage=USAGE))
    raw += st.finish()  # [DONE]: nothing more to send
    ev = _events(raw)
    deltas = [e for e in ev if e.get("type") == "message_delta"]
    assert len(deltas) == 1
    u = deltas[0]["usage"]
    assert u["input_tokens"] == 100 and u["cache_read_input_tokens"] == 900 and u["output_tokens"] == 20
    assert deltas[0]["delta"]["stop_reason"] == "end_turn"
    assert [e["type"] for e in ev][-1] == "message_stop"
    assert sum(e.get("type") == "message_stop" for e in ev) == 1


def test_usage_in_finish_chunk_sends_at_once():
    st = xlate.AnthropicStreamState()
    raw = st.step(_chunk({"content": "hi"}))
    raw += st.step(_chunk(finish="stop", usage=USAGE))
    ev = _events(raw)
    assert ev[-1]["type"] == "message_stop"
    assert [e for e in ev if e.get("type") == "message_delta"][0]["usage"]["input_tokens"] == 100
    assert st.finish() == b""


def test_no_usage_chunk_finishes_at_end_of_stream():
    st = xlate.AnthropicStreamState()
    raw = st.step(_chunk({"content": "hi"}))
    raw += st.step(_chunk(finish="tool_calls"))
    tail = st.finish()
    ev = _events(tail)
    assert [e["type"] for e in ev] == ["message_delta", "message_stop"]
    assert ev[0]["delta"]["stop_reason"] == "tool_use"


def test_finish_before_finish_reason_sends_nothing():
    st = xlate.AnthropicStreamState()
    st.step(_chunk({"content": "partial"}))
    assert st.finish() == b""
