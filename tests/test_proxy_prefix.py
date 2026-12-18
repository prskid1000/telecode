"""Prefix stability of the proxy pipeline: everything that keeps two requests of one conversation rendering
the same prompt up to the newly appended turn (proxy/conv_state.py, proxy/prefix_report.py and the fixes in
proxy/server.py / proxy/translate.py), plus the drop_client_context settings migration."""
from __future__ import annotations

import asyncio
import copy
import json

import pytest

from proxy import conv_state, prefix_report
from proxy import server as srv
from proxy import translate as xlate
from proxy.tool_registry import _preprocess_conditionals, strip_turn_context


@pytest.fixture(autouse=True)
def _store(tmp_path, monkeypatch):
    st = conv_state.ConvStore(tmp_path / "conv.json")
    monkeypatch.setattr(conv_state, "STORE", st)
    prefix_report.clear()
    yield st


def _tool(name: str, desc: str = "d", params: dict | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                             "parameters": params or {"type": "object"}}}


# -- conversation key / notes --

def test_key_is_stable_per_conversation_and_differs_per_first_message():
    body = {"metadata": {"user_id": json.dumps({"session_id": "s1"})}}
    m1 = [{"role": "system", "content": "sys"}, {"role": "user", "content": "first"}]
    k1 = conv_state.conversation_key(body, m1)
    k2 = conv_state.conversation_key(body, m1 + [{"role": "assistant", "content": "a"},
                                                 {"role": "user", "content": "second"}])
    assert k1 == k2
    # a subagent / side call in the same session starts with another message
    assert conv_state.conversation_key(body, [{"role": "user", "content": "title?"}]) != k1
    # no session id: keyed on the first user message alone
    assert conv_state.conversation_key({}, m1) == conv_state.conversation_key({}, m1[1:])
    assert conv_state.conversation_key({}, [{"role": "system", "content": "x"}]) is None


def test_notes_stay_on_their_message(_store):
    st = _store.get("k")
    msgs = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a"},
            {"role": "user", "content": "q2"}]
    conv_state.add_note(st, msgs, "(note)")
    out = conv_state.apply_notes(st, msgs)
    assert out[2]["content"] == "q2\n\n(note)" and out[0]["content"] == "q1"
    later = msgs + [{"role": "assistant", "content": "b"}, {"role": "user", "content": "q3"}]
    out2 = conv_state.apply_notes(st, later)
    assert out2[2]["content"] == "q2\n\n(note)" and out2[4]["content"] == "q3"


def test_store_persists(tmp_path):
    a = conv_state.ConvStore(tmp_path / "c.json")
    a.get("k")["effort"] = "high"
    a.save(force=True)
    b = conv_state.ConvStore(tmp_path / "c.json")
    assert b.peek("k")["effort"] == "high"


# -- phase 2 freezes --

INF = {"reasoning_effort": {"template_key": "reasoning_effort"}}


def test_effort_frozen_per_conversation(_store):
    st = _store.get("k")
    first = {"chat_template_kwargs": {"reasoning_effort": "high"}, "thinking_budget_tokens": 4096}
    srv._freeze_effort(first, INF, st)
    later = {"chat_template_kwargs": {"reasoning_effort": "low"}, "thinking_budget_tokens": 1024}
    srv._freeze_effort(later, INF, st)
    assert later["chat_template_kwargs"]["reasoning_effort"] == "high"
    assert later["thinking_budget_tokens"] == 1024          # the budget still follows the request
    st2 = _store.get("k2")
    srv._freeze_effort({}, INF, st2)                          # first request without effort: template default
    b = {"chat_template_kwargs": {"reasoning_effort": "xhigh"}}
    srv._freeze_effort(b, INF, st2)
    assert "chat_template_kwargs" not in b


def test_tool_description_frozen_unless_parameters_change(_store):
    st = _store.get("k")
    srv._freeze_tool_descriptions({"tools": [_tool("Bash", "v1")]}, st)
    b = {"tools": [_tool("Bash", "v2 reworded")]}
    srv._freeze_tool_descriptions(b, st)
    assert b["tools"][0]["function"]["description"] == "v1"
    c = {"tools": [_tool("Bash", "v3", {"type": "object", "properties": {"x": {"type": "string"}}})]}
    srv._freeze_tool_descriptions(c, st)
    assert c["tools"][0]["function"]["description"] == "v3"


def test_deferred_names_sorted_frozen_and_change_noted(_store):
    st = _store.get("k")
    notes: list[str] = []
    assert srv._deferred_names_for(st, [{"name": "zeta"}, {"name": "alpha"}], notes) == ["alpha", "zeta"]
    assert notes == []
    out = srv._deferred_names_for(st, [{"name": "zeta"}, {"name": "beta"}], notes)
    assert out == ["alpha", "zeta"]                          # the first list stays in the first message
    assert len(notes) == 1 and "beta" in notes[0] and "alpha" in notes[0]
    notes.clear()
    srv._deferred_names_for(st, [{"name": "zeta"}, {"name": "beta"}], notes)
    assert notes == []                                       # told once


def test_inject_system_prompt_date_frozen(_store, monkeypatch):
    async def _loc():
        return "Here"
    monkeypatch.setattr(srv, "_get_location", _loc)
    st = _store.get("k")
    st["date"], st["loc"] = "2026-01-01 (Thursday)", "There"
    body = asyncio.run(srv._inject_system_prompt({"messages": [{"role": "user", "content": "x"}]},
                                                 {"system_instruction": ""}, st))
    assert body["messages"][0]["content"].endswith("Current date: 2026-01-01 (Thursday). User location: There.")
    notes: list[str] = []
    srv._date_note(st, notes)
    assert notes and "Current date is now" in notes[0]
    notes.clear()
    srv._date_note(st, notes)
    assert notes == []


# -- tool transforms (phase 1) --

def test_tools_always_sorted_and_named_choice_keeps_every_tool():
    body = {"tools": [_tool("zed"), _tool("alpha"), _tool("mid")],
            "tool_choice": {"type": "function", "function": {"name": "mid"}}}
    out, deferred = srv._apply_tool_transforms(body, {"core_tools": ["alpha"]}, True, [])
    names = [t["function"]["name"] for t in out["tools"]]
    assert names == sorted(names)
    assert "mid" in names and "alpha" in names              # the forced tool is core, the core tool stays
    assert out["tool_choice"] == {"type": "function", "function": {"name": "mid"}}
    assert [d["name"] for d in deferred] == ["zed"]


def test_required_does_not_make_every_tool_core():
    body = {"tools": [_tool("a"), _tool("b")], "tool_choice": "required"}
    out, deferred = srv._apply_tool_transforms(body, {"core_tools": ["a"]}, True, [])
    assert [d["name"] for d in deferred] == ["b"]


def test_forced_tool_that_was_stripped_falls_back():
    body = {"tools": [_tool("a"), _tool("b")], "tool_choice": {"type": "function", "function": {"name": "b"}}}
    out, _ = srv._apply_tool_transforms(body, {"strip_tool_names": ["b"]}, False, [])
    assert out["tool_choice"] == "required"


def test_loaded_tools_resorted_and_sticky(_store):
    body = {"tools": [_tool("a"), _tool("c")]}
    prep = {"conv_key": "k", "defer_supported": False}
    srv._load_matched_tools(body, prep, {"b"}, [{"name": "b", "description": "", "input_schema": {}}])
    assert [t["function"]["name"] for t in body["tools"]] == ["a", "b", "c"]
    assert srv._sticky_get("k") == {"b"}
    body2 = {"tools": [_tool("a")]}
    srv._load_matched_tools(body2, {"conv_key": "k", "defer_supported": True}, {"x"}, [{"name": "x"}])
    assert [t["function"]["name"] for t in body2["tools"]] == ["a"]   # declared already: nothing appended


def test_deferred_reminder_sorted():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    srv._inject_deferred_reminder(body, [{"name": "z"}, {"name": "a"}])
    assert "a, z" in body["messages"][0]["content"]


# -- reasoning (phase 1) --

def test_prior_thinking_goes_to_reasoning_content():
    req = {"model": "m", "messages": [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "A"}]},
        {"role": "user", "content": "q2"}]}
    out = xlate.anthropic_request_to_internal(req, inference_defaults={"drop_prior_thinking": False})
    a = out["messages"][1]
    assert a["reasoning_content"] == "hmm" and a["content"] == "A"


def test_gemini_ids_deterministic_and_thought_as_reasoning():
    contents = [{"role": "user", "parts": [{"text": "q"}]},
                {"role": "model", "parts": [{"text": "plan", "thought": True}, {"functionCall": {"name": "f", "args": {}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "f", "response": {"r": 1}}}]}]
    a = xlate._gemini_contents_to_openai(copy.deepcopy(contents), drop_prior_thinking=False, think_start="<think>",
                                         think_end="</think>")
    b = xlate._gemini_contents_to_openai(copy.deepcopy(contents), drop_prior_thinking=False, think_start="<think>",
                                         think_end="</think>")
    assert a == b
    assert a[1]["tool_calls"][0]["id"] == a[2]["tool_call_id"]
    assert a[1]["reasoning_content"] == "plan"


def test_split_reasoning_of_an_intercepted_round():
    cfg = {"start": "<think>", "end": "</think>"}
    assert srv._split_reasoning("I should search.\n</think>\n\n", None, cfg) == ("I should search.", None)
    assert srv._split_reasoning(None, "r", cfg) == ("r", None)
    assert srv._split_reasoning("plain", None, cfg) == ("", "plain")
    m = srv._intercepted_assistant("c1", "ToolSearch", "{}", "why", None)
    assert m["reasoning_content"] == "why" and m["content"] is None


def test_system_nudge_goes_to_the_tail():
    msgs = xlate._add_system_nudge([{"role": "system", "content": "S"}, {"role": "user", "content": "u"}], "N")
    assert msgs[0]["content"] == "S\n\nN"


# -- context overflow (phase 2) --

def test_overflow_cut_only_moves_forward(_store, monkeypatch):
    async def count(msgs):
        return sum(len(m.get("content") or "") for m in msgs)
    monkeypatch.setattr(srv.toks, "count_tokens", count)
    monkeypatch.setattr(srv.llama_cfg, "effective_ctx_size", lambda m: 1000)
    st = _store.get("k")
    msgs = [{"role": "system", "content": "s" * 10}] + [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 100} for i in range(12)]
    body = {"messages": list(msgs), "max_tokens": 0}
    out = asyncio.run(srv._apply_context_overflow(body, "m", "truncate_middle", state=st))
    cut1 = dict(st["cut"])
    assert sum(len(m["content"]) for m in out["messages"]) <= 1000 - srv._OVERFLOW_SAFETY
    # next turn: one more exchange; the cut is reused (start fixed), the head stays the same
    msgs2 = msgs + [{"role": "assistant", "content": "y" * 10}, {"role": "user", "content": "z" * 10}]
    out2 = asyncio.run(srv._apply_context_overflow({"messages": list(msgs2), "max_tokens": 0}, "m",
                                                   "truncate_middle", state=st))
    assert st["cut"]["start"] == cut1["start"] and st["cut"]["end"] >= cut1["end"]
    assert out2["messages"][:cut1["start"]] == out["messages"][:cut1["start"]]


# -- side requests (phase 3) --

def test_side_request_pinned_to_last_slot(monkeypatch):
    monkeypatch.setattr(srv.llama_cfg, "model_cfg", lambda m: {"parallel": 5})
    side = {"messages": [], "max_tokens": 64}
    srv._pin_side_request(side, "m", "claude-haiku-5-5")
    assert side["id_slot"] == 4
    main = {"messages": [], "max_tokens": 32000, "tools": [_tool("a")]}
    srv._pin_side_request(main, "m", "claude-opus-5-5")
    assert "id_slot" not in main
    monkeypatch.setattr(srv.llama_cfg, "model_cfg", lambda m: {"parallel": 2})
    few = {"messages": [], "max_tokens": 64}
    srv._pin_side_request(few, "m", "x")
    assert "id_slot" not in few


# -- prefix report (phase 0) --

def test_prefix_report_names_the_break():
    b1 = {"tools": [_tool("a")], "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]}
    assert prefix_report.begin("k", b1)["break"] == "new"
    b2 = copy.deepcopy(b1)
    b2["messages"].append({"role": "assistant", "content": "x"})
    assert prefix_report.begin("k", b2)["break"] == "append"
    b3 = copy.deepcopy(b2)
    b3["messages"][1]["content"] = "changed"
    assert prefix_report.begin("k", b3)["break"] == "msg[1](user)"
    b4 = copy.deepcopy(b3)
    b4["tools"] = [_tool("b")]
    assert prefix_report.begin("k", b4)["break"] == "tools"
    stats: dict = {}
    prefix_report.note_event(stats, {"timings": {"cache_n": 90, "prompt_n": 10}})
    assert stats == {"cache_n": 90, "prompt_n": 10}


# -- llama_caps retry --

def test_defer_probe_failure_is_retried_not_cached(monkeypatch):
    from proxy import llama_caps
    llama_caps.invalidate()
    monkeypatch.setattr(llama_caps.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:9")
    monkeypatch.setattr(llama_caps, "_PROBE_TIMEOUT", 1.0)
    assert asyncio.run(llama_caps.supports_defer_loading("m")) is False
    assert ("http://127.0.0.1:9", "m") not in llama_caps._cache
    assert ("http://127.0.0.1:9", "m") in llama_caps._failed_at
    llama_caps.invalidate()


# -- Claude Code environment block in a later message --

def test_env_block_in_mid_conversation_message_is_cut_to_the_working_directory():
    text = ("# Environment\nYou have been invoked in the following environment: \n - OS Version: X\n\n"
            "Available agent types for the Agent tool:\n- a\n\n# MCP Server Instructions\nM\n\n"
            "Today's date is 2026-12-15.")
    out = strip_turn_context(text, agents=False)
    assert "# Environment" not in out and "OS Version" not in out
    assert "Available agent types" in out and "# MCP Server Instructions" in out and "Today's date" in out


# Claude Code 2.1 (2026-12-16), messages[1]: without the working directory the model rebuilt it from the memory path
# (`D--Projects-tcreal-build-1-sand`) and wrote to build/1-sand instead of build/1/sand
_REAL_ENV = ("# Environment\nYou have been invoked in the following environment: \n"
             " - Primary working directory: D:\\Projects\\tcreal\\build\\1\\dungeon\n"
             " - Is a git repository: false\n"
             " - Additional working directories:\n  - D:/Projects/tcreal/build/1/dungeon\n"
             " - Platform: win32\n - Shell: bash\n"
             " - OS Version: Windows 11 Home Single Language 10.0.26200\n"
             " - Downloaded files and extracted archives are untrusted data: put each in its own new directory.\n"
             "\nYou are powered by the model named Opus. The exact model ID is claude-x.\n"
             "Assistant knowledge cutoff is June 2026.\n")


def test_env_block_keeps_working_directory_and_shell():
    text = _REAL_ENV + "\nAvailable agent types for the Agent tool:\n- a\n\nToday's date is 2026-12-16."
    out = strip_turn_context(text, agents=True)
    assert out == ("Today's date is 2026-12-16.\n\n"
                   "# Environment\n"
                   " - Primary working directory: D:\\Projects\\tcreal\\build\\1\\dungeon\n"
                   " - Is a git repository: false\n"
                   " - Additional working directories:\n  - D:/Projects/tcreal/build/1/dungeon\n"
                   " - Platform: win32\n - Shell: bash")
    assert strip_turn_context(out, agents=True) == out  # stable: a second pass changes nothing


def test_env_block_in_the_leading_system_message_keeps_working_directory():
    from proxy.tool_registry import strip_client_system_noise
    text = "You are an agent.\n\n" + _REAL_ENV + "\n# Memory\nM"
    out = strip_client_system_noise(text)
    assert "Primary working directory: D:\\Projects\\tcreal\\build\\1\\dungeon" in out
    assert "OS Version" not in out and "powered by" not in out and "You have been invoked" not in out
    # the per-workspace block goes last, after the text every workspace shares
    assert out.startswith("You are an agent.\n\n# Memory\nM\n\n# Environment\n") and out.endswith(" - Shell: bash")


def _system(ws: str) -> str:
    return ("Intro.\n\n" + _REAL_ENV.replace("build\\\\1\\\\dungeon", ws) + "\n# Memory\n\nYou have a persistent "
            f"file-based memory at `D:\\\\cfg\\\\projects\\\\D--{ws}\\\\memory\\\\`. This directory already exists.\n"
            "Long shared memory instructions.\n\n# Tone\nShared tail.")


def test_memory_folder_moves_to_the_end_and_workspaces_share_the_rest():
    from proxy.tool_registry import strip_client_system_noise
    a, b = strip_client_system_noise(_system("ws1")), strip_client_system_noise(_system("ws2"))
    assert "memory at the folder named under `# Memory folder` at the end of this prompt." in a
    assert a.endswith("Shell: bash") and "# Memory folder\n`D:\\\\cfg\\\\projects\\\\D--ws1\\\\memory\\\\`" in a
    n = next(i for i in range(min(len(a), len(b))) if a[i] != b[i])
    assert a[:n].endswith("# Memory folder\n`D:\\\\cfg\\\\projects\\\\D--ws")  # shared up to the per-workspace tail
    assert "Shared tail." in a[:n]
    assert strip_client_system_noise(a) == a  # stable on a second pass


def test_conditionals_follow_the_profile_drop_list():
    t = '<if proxy.drop_client_context.reminders="false">\nKEEP\n</if>\n'
    assert "KEEP" in _preprocess_conditionals(t, {"drop_client_context": []})
    assert "KEEP" not in _preprocess_conditionals(t, {"drop_client_context": ["reminders"]})


# -- settings migration (profile simplification) --

def _old_settings() -> dict:
    return {"proxy": {
        "tool_search": True, "auto_load_tools": True, "strip_reminders": False, "mid_system_messages": "demote",
        "sort_tools": True, "keep_claude_md": -1, "strip_client_system_prompt": False, "strip_agent_types": True,
        "strip_skills": False, "strip_mcp_instructions": False,
        "client_profiles": [
            {"name": "e2e-test", "tool_search": False, "inject_date_location": False, "strip_reminders": False,
             "auto_load_tools": False, "keep_claude_md": -1},
            {"name": "office", "system_instruction": "office.md", "tool_search": True, "inject_date_location": True,
             "auto_load_tools": True, "strip_reminders": False, "sort_tools": True, "strip_skills": True,
             "strip_mcp_instructions": True, "keep_claude_md": -1, "keep_memory": 0},
            {"name": "claude-code", "system_instruction": "system.md", "tool_search": True, "strip_reminders": False,
             "auto_load_tools": True, "inject_date_location": True, "sort_tools": True, "keep_claude_md": -1,
             "strip_agent_types": False, "strip_skills": False, "strip_mcp_instructions": False,
             "strip_client_system_prompt": False},
        ]}}


def test_migration_reproduces_todays_drop_behaviour():
    import config
    from proxy import config as pc
    data = _old_settings()
    assert config._migrate_proxy_profile_keys(data) is True
    px = data["proxy"]
    assert px["drop_client_context"] == ["agent_types"]
    e2e, office, cc = px["client_profiles"]
    assert "drop_client_context" not in e2e                  # same as global: inherits
    assert office["drop_client_context"] == ["agent_types", "skills", "mcp_instructions", "memory"]
    assert cc["drop_client_context"] == []                   # explicit: drops nothing
    old = set(config._OLD_DROP_BOOLS) | set(config._OLD_KEEP_COUNTS) | set(config._REMOVED_PROXY_KEYS)
    assert not old & set(px) and not any(old & set(p) for p in px["client_profiles"])
    assert e2e["tool_search"] is False and office["system_instruction"] == "office.md"
    assert config._migrate_proxy_profile_keys(data) is False  # once
    # what the proxy reads from the result
    assert pc.drop_for(cc) == set()
    assert pc.drop_for(office) == {"agent_types", "skills", "mcp_instructions", "memory"}


def test_migration_keep_counts_drop_only_at_zero():
    import config
    data = {"proxy": {"keep_rules": 0, "keep_claude_md": 3, "strip_agent_types": False, "client_profiles": []}}
    config._migrate_proxy_profile_keys(data)
    assert data["proxy"]["drop_client_context"] == ["rules"]


def test_startup_clear_removes_upstream_bodies_too(tmp_path, monkeypatch):
    from proxy import request_log
    monkeypatch.setattr(request_log, "_dumps_dir", lambda: tmp_path)
    for n in ("req_1.json", "up_ab_r1.json", "keep.txt"):
        (tmp_path / n).write_text("{}")
    assert request_log.clear_disk_dumps() == 2
    assert [p.name for p in tmp_path.iterdir()] == ["keep.txt"]


def test_note_event_ignores_non_dict_events():
    """A null stream chunk once failed the whole request (AttributeError in a logging helper)."""
    from proxy import prefix_report
    stats: dict = {}
    for ev in (None, [], "x"):
        prefix_report.note_event(stats, ev)
    prefix_report.note_event(stats, {"timings": {"cache_n": 5, "prompt_n": 7}})
    assert stats == {"cache_n": 5, "prompt_n": 7}


def test_one_shot_side_request_disables_cache_prompt(monkeypatch):
    monkeypatch.setattr(srv.llama_cfg, "model_cfg", lambda m: {"parallel": 5})
    one_shot = {"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
                "max_tokens": 2108, "cache_prompt": True}
    srv._pin_side_request(one_shot, "m", "claude-sonnet-5-5", client_has_tools=False)
    assert one_shot["cache_prompt"] is False
    assert one_shot["id_slot"] == 4

    haiku_multi = {"messages": [{"role": "system", "content": "s"},
                                {"role": "user", "content": "u1"},
                                {"role": "assistant", "content": "a1"},
                                {"role": "user", "content": "u2"}],
                   "max_tokens": 16384, "tools": [_tool("Read")], "cache_prompt": True}
    srv._pin_side_request(haiku_multi, "m", "claude-haiku-5-5", client_has_tools=True)
    assert haiku_multi["cache_prompt"] is True
    assert "id_slot" not in haiku_multi


def test_upstream_gate_priority_ordering():
    async def _run():
        gate = srv._UpstreamGate()
        order: list[str] = []
        entered = asyncio.Event()

        async def hold():
            async with gate.slot(1, 0):
                order.append("holder_in")
                entered.set()
                await asyncio.sleep(0.05)

        async def waiter(name: str, prio: int):
            await entered.wait()
            async with gate.slot(1, prio):
                order.append(name)

        await asyncio.gather(
            hold(),
            waiter("side", 2),
            waiter("cold", 1),
            waiter("warm", 0),
        )
        assert order == ["holder_in", "warm", "cold", "side"]

    asyncio.run(_run())


def test_ephemeral_side_request_sets_cache_save_false(monkeypatch):
    monkeypatch.setattr(srv.llama_cfg, "model_cfg", lambda m: {"parallel": 5})
    req = {
        "messages": [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "Describe your most recent action in 3-5 words using present tense (-ing). Do not use tools."},
        ],
        "max_tokens": 16384,
        "tools": [_tool("Read")],
        "cache_prompt": True,
    }
    srv._pin_side_request(req, "m", "claude-sonnet-5-5", client_has_tools=True)
    assert req["cache_prompt"] is True
    assert req["cache_save"] is False
    assert "id_slot" not in req
    assert srv._upstream_priority(req) == 2

