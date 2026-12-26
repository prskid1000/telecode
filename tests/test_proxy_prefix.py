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
    b5 = copy.deepcopy(b4)
    b5["tools"].append({"type": "function", "function": {"name": "DeferredTool", "defer_loading": True, "description": "v1"}})
    assert prefix_report.begin("k", b5)["break"] == "append"
    b6 = copy.deepcopy(b5)
    b6["tools"][-1]["function"]["description"] = "v2"
    b6["messages"].append({"role": "assistant", "content": "y"})
    assert prefix_report.begin("k", b6)["break"] == "append"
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
    assert srv._upstream_priority(req) == 3

    # Even if Claude Code sends the status spinner without tools / on haiku / tiny max_tokens,
    # multi-turn ephemeral calls must still reuse the warm prefix instead of cold prefilling.
    req_notools = {
        "messages": req["messages"],
        "max_tokens": 32,
        "cache_prompt": True,
    }
    srv._pin_side_request(req_notools, "m", "claude-haiku-5-5", client_has_tools=False)
    assert req_notools["cache_prompt"] is True
    assert req_notools["cache_save"] is False
    assert "id_slot" not in req_notools


def test_list_agents_sorted_after_agent():
    base = [_tool("Bash"), _tool("Read"), _tool("Agent")]
    with_team = base + [_tool("ListAgents"), _tool("SendMessage")]
    b_out, _ = srv._apply_tool_transforms({"tools": base}, {}, False, [])
    t_out, _ = srv._apply_tool_transforms({"tools": with_team}, {}, False, [])
    b_names = [t["function"]["name"] for t in b_out["tools"]]
    t_names = [t["function"]["name"] for t in t_out["tools"]]
    assert b_names == ["Bash", "Read", "Agent"]
    assert t_names == ["Bash", "Read", "Agent", "ListAgents", "SendMessage"]


def test_tools_stability_tier_keeps_shared_core_first():
    read_core = ["Bash", "Glob", "Grep", "Monitor", "Read", "TaskStop", "ToolSearch"]
    write_web = ["Edit", "Write", "web_search"]
    core = read_core + write_web
    parent_tools = [_tool("Agent")] + [_tool(n) for n in reversed(core)]
    sub_tools = [_tool(n) for n in read_core] + [_tool("StructuredOutput")]
    mcp_tools = [_tool("Agent"), _tool("mcp__magic-db__run_sql")] + [_tool(n) for n in core]

    p_out, _ = srv._apply_tool_transforms({"tools": parent_tools}, {}, False, [])
    s_out, _ = srv._apply_tool_transforms({"tools": sub_tools}, {}, False, [])
    m_out, _ = srv._apply_tool_transforms({"tools": mcp_tools}, {}, False, [])

    p_names = [t["function"]["name"] for t in p_out["tools"]]
    s_names = [t["function"]["name"] for t in s_out["tools"]]
    m_names = [t["function"]["name"] for t in m_out["tools"]]
    # Read-only subagent shares entire read_core prefix identically with coding & MCP sessions
    assert p_names[:7] == read_core
    assert s_names[:7] == read_core
    assert m_names[:7] == read_core
    assert p_names[7:10] == write_web
    assert s_names[7:] == ["StructuredOutput"]
    assert p_names[10:] == ["Agent"]
    assert m_names[10:] == ["Agent", "mcp__magic-db__run_sql"]


def test_upstream_priority_warm_vs_cold():
    req = {
        "messages": [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ],
        "cache_prompt": True,
    }
    assert srv._upstream_priority(req, warm=False) == 2
    assert srv._upstream_priority(req, warm=True, delta_chars=20000) == 1
    assert srv._upstream_priority(req, warm=True, delta_chars=500) == 0


def test_cold_pp_gate_releases_on_first_token(monkeypatch):
    async def _run():
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 5)
        srv._UPSTREAM_GATES.clear()
        big_msg = "x" * 13000
        cold_req = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": big_msg}]}
        warm_req = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "ok"}]}

        events: list[str] = []
        four_cold_in = asyncio.Event()
        release_evt = asyncio.Event()
        cold_entered = 0

        async def cold_task(idx: int):
            nonlocal cold_entered
            async with srv._acquire_upstream_slot(cold_req, warm=False) as rel:
                cold_entered += 1
                events.append(f"cold_in_{idx}")
                if cold_entered == srv._lane_limits(5)[1]:
                    four_cold_in.set()
                await release_evt.wait()
                rel()
                await asyncio.sleep(0.02)
                events.append(f"cold_done_{idx}")

        async def warm_task():
            await four_cold_in.wait()
            async with srv._acquire_upstream_slot(warm_req, warm=True, delta_chars=100):
                events.append("warm_ran_immediately")

        colds = [asyncio.create_task(cold_task(i)) for i in (1, 2, 3, 4, 5)]
        tw = asyncio.create_task(warm_task())
        await four_cold_in.wait()
        await asyncio.sleep(0.02)
        assert "warm_ran_immediately" in events  # warm was NOT blocked by 4 heavy/cold PPs
        assert "cold_in_5" not in events        # 5th cold PP waited for first-token release
        release_evt.set()
        await asyncio.gather(*colds, tw)
        assert "cold_in_5" in events

    asyncio.run(_run())


def test_same_conv_cold_coalesces_until_leader_first_token(monkeypatch):
    async def _run():
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 5)
        srv._UPSTREAM_GATES.clear()
        srv._CONV_COLD_LOCKS.clear()
        srv._WARM_CONVS.clear()
        big_msg = "x" * 13000
        req1 = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": big_msg}]}
        req2 = {**req1, "cache_save": False}

        events: list[str] = []
        leader_in = asyncio.Event()
        release_leader = asyncio.Event()

        async def leader():
            async with srv._acquire_upstream_slot(req1, warm=False, conv_key="conv_coalesce") as rel:
                events.append("leader_in")
                leader_in.set()
                await release_leader.wait()
                rel()
                events.append("leader_first_tok")

        async def follower():
            await leader_in.wait()
            async with srv._acquire_upstream_slot(req2, warm=False, conv_key="conv_coalesce"):
                events.append("follower_in")

        tl = asyncio.create_task(leader())
        tf = asyncio.create_task(follower())
        await leader_in.wait()
        await asyncio.sleep(0.03)
        assert "follower_in" not in events
        release_leader.set()
        await asyncio.gather(tl, tf)
        assert events.index("leader_first_tok") < events.index("follower_in")

    asyncio.run(_run())


def test_llama_caps_force_ignores_preboot_cooldown(monkeypatch):
    from proxy import llama_caps
    llama_caps.invalidate()
    monkeypatch.setattr(llama_caps.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:9")
    monkeypatch.setattr(llama_caps, "_PROBE_TIMEOUT", 0.5)
    assert asyncio.run(llama_caps.supports_defer_loading("m")) is False
    assert llama_caps.has_settled("m") is False
    # Calling again with force=True must bypass cooldown (verified cleanly even if still unreachable)
    assert asyncio.run(llama_caps.supports_defer_loading("m", force=True)) is False
    llama_caps.invalidate()


def test_upstream_winerror64_emits_clean_sse_error(monkeypatch):
    import aiohttp

    class _FakeSupervisor:
        async def begin_request(self):
            pass

        async def end_request(self):
            pass

    class _FailSession:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise aiohttp.ClientOSError(64, "The specified network name is no longer available")

    class _DummyResp:
        prepared = True

        def __init__(self):
            self.chunks: list[bytes] = []

        async def write(self, data: bytes):
            self.chunks.append(data)

    async def _run():
        async def _sup():
            return _FakeSupervisor()

        monkeypatch.setattr(srv, "get_supervisor", _sup)
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 0)
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:1234")
        monkeypatch.setattr(srv.aiohttp, "ClientSession", _FailSession)

        resp = _DummyResp()
        adapter = srv.AnthropicAdapter("claude-sonnet-5-5")
        res = await srv._run_upstream_round(
            {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            {},
            resp,
            object(),
            adapter,
            {},
            intercept_names=set(),
            known_names=set(),
            write_lock=asyncio.Lock(),
        )
        assert res is None
        payload = b"".join(resp.chunks).decode("utf-8")
        assert "event: error" in payload
        assert "api_error" in payload
        assert "no longer available" in payload

    asyncio.run(_run())


def test_prepare_compaction_drops_trailing_env_and_disables_cache_save():
    internal = {
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "No response requested."},
            {"role": "user", "content": [
                {"type": "text", "text": "<system-reminder>\n[SYSTEM NOTIFICATION - NOT USER INPUT]\n</system-reminder>"},
                {"type": "text", "text": "CRITICAL: Respond with TEXT ONLY. Your task is to create a detailed summary of the conversation so far. Respond with plain text only — a <summary> block."},
            ]},
            {"role": "user", "content": "# Environment\n - Primary working directory: D:\\Codebase\n - Shell: PowerShell"},
        ],
        "cache_prompt": True,
        "cache_save": True,
    }
    assert srv._prepare_compaction(internal) is True
    assert internal["cache_prompt"] is True
    assert internal["cache_save"] is False
    assert len(internal["messages"]) == 3  # trailing # Environment popped
    last_text = internal["messages"][-1]["content"][-1]["text"]
    assert "[COMPACTION REQUIRED:" in last_text
    assert srv._upstream_priority(internal, warm=True, compaction=True) == 0


def test_compaction_retries_when_first_reply_is_empty_or_no_response(monkeypatch):
    class _FakeSupervisor:
        async def begin_request(self):
            pass

        async def end_request(self):
            pass

    class _FakeContent:
        def __init__(self, chunks: list[bytes]):
            self._chunks = chunks

        async def iter_any(self):
            for c in self._chunks:
                yield c

    class _FakeResp:
        status = 200

        def __init__(self, chunks: list[bytes]):
            self.content = _FakeContent(chunks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    call_no = 0
    sse_attempt_0 = [
        b'data: {"choices":[{"delta":{"content":"<think>skip</think>No response requested."}}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        b'data: [DONE]\n\n',
    ]
    sse_attempt_1 = [
        b'data: {"choices":[{"delta":{"content":"<summary>Detailed summary of the work and verification results.</summary>"}}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
        b'data: [DONE]\n\n',
    ]

    class _MockSession:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            nonlocal call_no
            call_no += 1
            return _FakeResp(sse_attempt_0 if call_no == 1 else sse_attempt_1)

    class _DummyResp:
        prepared = True

        def __init__(self):
            self.chunks: list[bytes] = []

        async def write(self, data: bytes):
            self.chunks.append(data)

    async def _run():
        async def _sup():
            return _FakeSupervisor()

        monkeypatch.setattr(srv, "get_supervisor", _sup)
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 0)
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:1234")
        monkeypatch.setattr(srv.aiohttp, "ClientSession", _MockSession)

        resp = _DummyResp()
        adapter = srv.AnthropicAdapter("claude-sonnet-5-5")
        lock = asyncio.Lock()
        stats0: dict = {}
        res0 = await srv._run_upstream_round(
            {"model": "m", "messages": [{"role": "user", "content": "summarize"}]},
            {}, resp, object(), adapter, {},
            intercept_names=set(), known_names=set(), write_lock=lock,
            stats=stats0, require_text=True, compaction=True,
        )
        assert res0 is None
        assert stats0.get("retry_empty") is True
        assert resp.chunks == []  # empty junk was buffered and dropped

        stats1: dict = {}
        res1 = await srv._run_upstream_round(
            {"model": "m", "messages": [{"role": "user", "content": "retry"}]},
            {}, resp, object(), adapter, {},
            intercept_names=set(), known_names=set(), write_lock=lock,
            stats=stats1, require_text=False, compaction=True,
        )
        assert res1 is None
        out = b"".join(resp.chunks).decode("utf-8")
        assert "Detailed summary of the work" in out
        assert "No response requested" not in out

    asyncio.run(_run())


def test_responses_priority_and_chars_hint():
    cold = {"model": "m", "instructions": "sys prompt", "input": [{"role": "user", "content": "hi" * 7000}]}
    warm = {
        "model": "m",
        "instructions": "sys prompt",
        "input": [
            {"role": "developer", "content": "dev"},
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "turn 2"},
        ],
    }
    assert srv._upstream_priority(cold) == 2
    assert srv._upstream_priority(warm) == 0
    assert srv._body_chars_hint(cold) == len("sys prompt") + len(str(cold["input"][0]))


def test_responses_upstream_handles_winerror64_stream_and_nonstream(monkeypatch):
    calls: list[str] = []

    class _FakeSupervisor:
        async def begin_request(self):
            calls.append("begin")

        async def end_request(self):
            calls.append("end")

    class _FailSession:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise srv.aiohttp.ClientOSError(64, "The specified network name is no longer available")

    class _DummyStreamResp:
        def __init__(self):
            self.prepared = False
            self.headers: dict[str, str] = {}
            self.chunks: list[bytes] = []
            self.eof = False

        async def prepare(self, _req):
            self.prepared = True

        async def write(self, data: bytes):
            self.chunks.append(data)

        async def write_eof(self):
            self.eof = True

    async def _run():
        async def _sup():
            return _FakeSupervisor()

        finished: list[tuple[object, int, str | None]] = []
        monkeypatch.setattr(srv, "get_supervisor", _sup)
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 0)
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:1234")
        monkeypatch.setattr(srv.aiohttp, "ClientSession", _FailSession)
        monkeypatch.setattr(srv.request_log, "finish", lambda rid, status, error=None: finished.append((rid, status, error)))

        non_stream = await srv._responses_upstream(
            object(), "rid1", {"model": "m", "input": "hi", "stream": False}, "gpt-5"
        )
        assert non_stream.status == 502
        assert b"no longer available" in non_stream.body
        assert calls == ["begin", "end"]
        assert finished[-1][1] == 502

        created_streams: list[_DummyStreamResp] = []

        def _make_stream_resp():
            r = _DummyStreamResp()
            created_streams.append(r)
            return r

        async def _fake_heartbeat(resp, req, lock, *, protocol):
            await srv._ensure_prepared(resp, req)
            return None

        monkeypatch.setattr(srv.web, "StreamResponse", _make_stream_resp)
        monkeypatch.setattr(srv, "_apply_cors_to_stream", lambda *_a, **_kw: None)
        monkeypatch.setattr(srv, "_start_heartbeat", _fake_heartbeat)

        stream_resp = await srv._responses_upstream(
            object(), "rid2", {"model": "m", "input": "hi", "stream": True}, "gpt-5"
        )
        assert stream_resp is created_streams[0]
        assert stream_resp.eof is True
        payload = b"".join(stream_resp.chunks).decode("utf-8")
        assert "event: error" in payload
        assert "upstream_error" in payload
        assert "no longer available" in payload
        assert calls == ["begin", "end", "begin", "end"]
        assert finished[-1][1] == 502

    asyncio.run(_run())


def test_downstream_client_reset_not_logged_as_upstream_error(monkeypatch, caplog):
    class _FakeSupervisor:
        async def begin_request(self):
            pass

        async def end_request(self):
            pass

    class _FakeContent:
        async def iter_any(self):
            yield b'data: {"choices":[{"delta":{"content":"hello world this is enough visible text to passthrough"}}]}\n\n'
            yield b'data: [DONE]\n\n'

    class _FakeResp:
        status = 200

        def __init__(self):
            self.content = _FakeContent()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _MockSession:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            return _FakeResp()

    class _ClosingResp:
        prepared = True

        async def write(self, _data: bytes):
            raise srv.aiohttp.ClientConnectionResetError("Cannot write to closing transport")

    async def _run():
        async def _sup():
            return _FakeSupervisor()

        monkeypatch.setattr(srv, "get_supervisor", _sup)
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 0)
        monkeypatch.setattr(srv.llama_cfg, "upstream_url", lambda: "http://127.0.0.1:1234")
        monkeypatch.setattr(srv.aiohttp, "ClientSession", _MockSession)

        caplog.clear()
        adapter = srv.AnthropicAdapter("claude-sonnet-5-5")
        try:
            await srv._run_upstream_round(
                {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                {},
                _ClosingResp(),
                object(),
                adapter,
                {},
                intercept_names=set(),
                known_names=set(),
                write_lock=asyncio.Lock(),
            )
            raise AssertionError("expected ConnectionResetError")
        except ConnectionResetError as exc:
            assert type(exc) is ConnectionResetError
            assert not isinstance(exc, srv.aiohttp.ClientError)
        assert "upstream connection error" not in caplog.text

    asyncio.run(_run())


def test_lane_limits_auto_scale_from_parallel_and_reserve_fast_slot(monkeypatch):
    assert srv._lane_limits(2) == (0, 2, 2)
    assert srv._lane_limits(3) == (1, 2, 2)
    assert srv._lane_limits(4) == (1, 3, 3)
    assert srv._lane_limits(5) == (1, 4, 4)
    assert srv._lane_limits(8) == (2, 4, 4)

    async def _run():
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 4)
        srv._UPSTREAM_GATES.clear()
        heavy_req = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "x" * 15000}]}
        fast_req = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "ok"}]}

        events: list[str] = []
        three_heavy_in = asyncio.Event()
        release_evt = asyncio.Event()
        heavy_count = 0

        async def heavy_task(idx: int):
            nonlocal heavy_count
            async with srv._acquire_upstream_slot(heavy_req, warm=True, delta_chars=15000) as rel:
                heavy_count += 1
                events.append(f"heavy_{idx}")
                if heavy_count == 3:
                    three_heavy_in.set()
                await release_evt.wait()
                rel()

        async def fast_task():
            await three_heavy_in.wait()
            async with srv._acquire_upstream_slot(fast_req, warm=True, delta_chars=100):
                events.append("fast_ran")

        tasks = [asyncio.create_task(heavy_task(i)) for i in range(4)]
        tf = asyncio.create_task(fast_task())
        await three_heavy_in.wait()
        await asyncio.sleep(0.02)
        assert "fast_ran" in events
        assert "heavy_3" not in events
        release_evt.set()
        await asyncio.gather(*tasks, tf)
        assert "heavy_3" in events

    asyncio.run(_run())


def test_effort_unified_across_subagents_on_same_model(_store):
    st_main = _store.get("main_conv")
    st_sub = _store.get("sub_conv")
    b_main = {"chat_template_kwargs": {"reasoning_effort": "low"}, "thinking_budget_tokens": 1024}
    b_sub = {"chat_template_kwargs": {"reasoning_effort": "high"}, "thinking_budget_tokens": 4096}

    srv._freeze_effort(b_main, INF, st_main, model_key="qwen4-test")
    srv._freeze_effort(b_sub, INF, st_sub, model_key="qwen4-test")

    # one value for the whole model, and it comes from the config / template, never from the first caller
    assert "chat_template_kwargs" not in b_main and "chat_template_kwargs" not in b_sub
    assert b_sub["thinking_budget_tokens"] == 4096


def test_effort_model_wide_uses_the_configured_default_not_the_first_request(_store):
    inf = {"reasoning_effort": {**INF["reasoning_effort"], "default": "high"}}
    off = {"chat_template_kwargs": {"reasoning_effort": "off"}, "thinking_budget_tokens": 1}
    srv._freeze_effort(off, inf, _store.get("first"), model_key="m")
    later = {"chat_template_kwargs": {"reasoning_effort": "xhigh"}, "thinking_budget_tokens": 9000}
    srv._freeze_effort(later, inf, _store.get("second"), model_key="m")
    assert later["chat_template_kwargs"]["reasoning_effort"] == "high"
    # thinking off without a budget can only be done by the template: kept, and not remembered for the conversation
    st = _store.get("third")
    bare = {"chat_template_kwargs": {"reasoning_effort": "off"}}
    srv._freeze_effort(bare, inf, st, model_key="m")
    assert bare["chat_template_kwargs"]["reasoning_effort"] == "off" and "effort" not in st


def test_gate_gives_the_permit_back_when_a_granted_waiter_is_cancelled():
    async def _run():
        gate = srv._UpstreamGate()
        release = asyncio.Event()

        async def hold():
            async with gate.slot(1, 0):
                await release.wait()

        first = asyncio.create_task(hold())
        await asyncio.sleep(0)
        waiter = asyncio.create_task(hold())
        await asyncio.sleep(0)
        release.set()
        while not first.done():   # first leaves: the waiter is granted but has not run yet
            if gate.waiters == [] and gate.in_flight == 1:
                break
            await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.gather(first, waiter, return_exceptions=True)
        assert (gate.in_flight, gate.warm_active, gate.heavy_active) == (0, 0, 0)

    asyncio.run(_run())


def test_tools_web_read_before_edit():
    read_and_web = ["Bash", "Glob", "Grep", "Read", "WebFetch", "WebSearch"]
    parent_tools = [_tool("Agent"), _tool("AskUserQuestion"), _tool("Write"), _tool("Edit")] + [
        _tool(n) for n in reversed(read_and_web)
    ]
    sub_tools = [_tool(n) for n in read_and_web] + [_tool("StructuredOutput")]

    p_out, _ = srv._apply_tool_transforms({"tools": parent_tools}, {}, False, [])
    s_out, _ = srv._apply_tool_transforms({"tools": sub_tools}, {}, False, [])

    p_names = [t["function"]["name"] for t in p_out["tools"]]
    s_names = [t["function"]["name"] for t in s_out["tools"]]
    assert p_names[:6] == read_and_web
    assert s_names[:6] == read_and_web
    assert p_names[6:8] == ["Edit", "Write"]
    assert p_names[8:] == ["Agent", "AskUserQuestion"]


def test_cold_pp_serializes_while_warm_slot_active(monkeypatch):
    async def _run():
        # Streamlined gate: removes redundant eff_cold=1 choke, enforces heavy_max & fast_reserve
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 4)  # heavy_max = 3, fast_reserve = 1
        srv._UPSTREAM_GATES.clear()
        big_msg = "x" * 13000
        warm_req = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "ok"}]}
        cold_req = {"model": "m", "messages": [{"role": "user", "content": big_msg}]}

        events: list[str] = []
        warm_in = asyncio.Event()
        three_cold_in = asyncio.Event()
        release_all = asyncio.Event()

        async def warm_task():
            async with srv._acquire_upstream_slot(warm_req, warm=True, delta_chars=50):
                events.append("warm_in")
                warm_in.set()
                await release_all.wait()

        async def cold_task(idx: int):
            await warm_in.wait()
            async with srv._acquire_upstream_slot(cold_req, warm=False) as rel:
                events.append(f"cold_in_{idx}")
                if sum(1 for e in events if e.startswith("cold_in_")) >= 3:
                    three_cold_in.set()
                await release_all.wait()
                rel()

        tw = asyncio.create_task(warm_task())
        colds = [asyncio.create_task(cold_task(i)) for i in (1, 2, 3, 4)]
        await three_cold_in.wait()
        await asyncio.sleep(0.02)
        # Cold bursts concurrently up to heavy_max=3 while #4 queues (preserving fast slot)
        assert sum(1 for e in events if e.startswith("cold_in_")) == 3
        release_all.set()
        await asyncio.gather(tw, *colds)
        assert sum(1 for e in events if e.startswith("cold_in_")) == 4

    asyncio.run(_run())


def test_cold_pp_scales_headroom_with_limit_8(monkeypatch):
    async def _run():
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 8)  # heavy_max = 4, fast_reserve = 2
        srv._UPSTREAM_GATES.clear()
        big_msg = "x" * 13000
        warm_req = {"model": "m", "messages": [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}, {"role": "user", "content": "ok"}]}
        cold_req = {"model": "m", "messages": [{"role": "user", "content": big_msg}]}

        events: list[str] = []
        warm_in = asyncio.Event()
        four_cold_in = asyncio.Event()
        release_all = asyncio.Event()

        async def warm_task():
            async with srv._acquire_upstream_slot(warm_req, warm=True, delta_chars=50):
                events.append("warm_in")
                warm_in.set()
                await release_all.wait()

        async def cold_task(idx: int):
            await warm_in.wait()
            async with srv._acquire_upstream_slot(cold_req, warm=False) as rel:
                events.append(f"cold_in_{idx}")
                if sum(1 for e in events if e.startswith("cold_in_")) >= 4:
                    four_cold_in.set()
                await release_all.wait()
                rel()

        tw = asyncio.create_task(warm_task())
        colds = [asyncio.create_task(cold_task(i)) for i in range(1, 8)]
        await four_cold_in.wait()
        await asyncio.sleep(0.02)
        # At limit=8 (heavy_max=4, fast_reserve=2), 4 cold calls overlap while #5..#7 queue cleanly.
        assert sum(1 for e in events if e.startswith("cold_in_")) == 4
        release_all.set()
        await asyncio.gather(tw, *colds)
        assert sum(1 for e in events if e.startswith("cold_in_")) == 7

    asyncio.run(_run())


def test_volatile_system_tags_move_to_end():
    from proxy.tool_registry import strip_client_system_noise

    raw = (
        "Core prompt part 1.\n\n"
        "<fast_mode_info>\nFast mode uses X.\n</fast_mode_info>\n\n"
        "Core prompt part 2 with memory directory at `/tmp/proj-a/memory`.\n\n"
        "<claude_background_info>\nBackground task rules.\n</claude_background_info>\n\n"
        "Core prompt tail."
    )
    cleaned = strip_client_system_noise(raw)
    idx_tail = cleaned.index("Core prompt tail.")
    assert cleaned.index("<fast_mode_info>") > idx_tail
    assert cleaned.index("<claude_background_info>") > idx_tail
    assert cleaned.index("# Memory folder\n`/tmp/proj-a/memory`") > idx_tail


def test_a_conversation_the_running_server_holds_is_not_read_ahead(monkeypatch):
    import process

    class Sup:
        def loaded_at(self): return 100.0
    monkeypatch.setattr(process, "_SUPERVISOR", Sup())
    monkeypatch.setitem(srv._WARM_CONVS, "since", 150.0)
    monkeypatch.setitem(srv._WARM_CONVS, "before", 50.0)      # the server was unloaded and started again
    assert srv._held_by_running_server("since")
    assert not srv._held_by_running_server("before")
    assert not srv._held_by_running_server("never") and not srv._held_by_running_server(None)


def test_queued_request_triggers_lmcache_prefetch(monkeypatch):
    async def _run():
        monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 1)
        srv._UPSTREAM_GATES.clear()
        calls: list[dict] = []

        async def fake_fire(body):
            calls.append(dict(body))

        monkeypatch.setattr(srv, "_fire_lmcache_prefetch", fake_fire)
        monkeypatch.setattr(
            srv.config,
            "get_nested",
            # only the model's own entry turns the disk tier on, as in the live settings
            lambda k, default=None: {"lmcache": True, "lmcache_disk": False} if k == "llamacpp" else default,
        )
        monkeypatch.setattr(srv.llama_cfg, "model_cfg", lambda _m: {"lmcache_disk": True})

        big_req = {"model": "m", "messages": [{"role": "user", "content": "x" * 13000}]}
        entered = asyncio.Event()
        release = asyncio.Event()

        async def holder():
            async with srv._acquire_upstream_slot(big_req, warm=True, delta_chars=50):
                entered.set()
                await release.wait()

        async def waiter():
            await entered.wait()
            async with srv._acquire_upstream_slot(big_req, warm=False):
                pass

        t1 = asyncio.create_task(holder())
        t2 = asyncio.create_task(waiter())
        await entered.wait()
        await asyncio.sleep(0.02)
        assert len(calls) == 1  # only the queued second request triggered prefetch
        release.set()
        await asyncio.gather(t1, t2)

    asyncio.run(_run())


def test_record_peak_exact_pid_ignores_base(tmp_path, monkeypatch):
    from llamacpp import auto_cache

    calib = tmp_path / "calib.json"
    monkeypatch.setattr(auto_cache, "_calib_path", lambda: calib)
    monkeypatch.setattr(auto_cache, "enabled", lambda _m: True)
    monkeypatch.setattr(auto_cache, "_calib_key", lambda _m: "m|test")
    auto_cache._BASE["m"] = 2000

    auto_cache.record_peak("m", 11000, 5952, exact_pid=True)
    saved = auto_cache._calib_load()["m|test"]
    assert saved["other_mib"] == 11000 - 5952


def test_large_one_shot_prompt_is_not_pinned_as_side_call(monkeypatch):
    monkeypatch.setattr(
        srv.llama_cfg,
        "model_cfg",
        lambda _m: {"parallel": 8},
    )
    large = {
        "messages": [{"role": "user", "content": "x" * 15000}],
        "max_tokens": 2048,
    }
    srv._pin_side_request(large, "qwen4", "qwen4", client_has_tools=False)
    assert "cache_prompt" not in large
    assert "id_slot" not in large

    tiny = {
        "messages": [{"role": "user", "content": "Title this chat"}],
        "max_tokens": 128,
    }
    srv._pin_side_request(tiny, "qwen4", "qwen4", client_has_tools=False)
    assert tiny["cache_prompt"] is False
    assert tiny["id_slot"] == 7


def test_structured_output_never_deferred_behind_tool_search():
    tools = [_tool("Read"), _tool("CustomHelper"), _tool("StructuredOutput")]
    out, deferred = srv._apply_tool_transforms(
        {"tools": tools},
        None,
        True,
        [],
        defer_supported=False,
    )
    visible = {t["function"]["name"] for t in out["tools"]}
    assert "StructuredOutput" in visible
    assert all(d["name"] != "StructuredOutput" for d in deferred)
    assert srv._structured_tool_needed(out, visible, False) is True

    body = dict(out)
    body["messages"] = [{"role": "user", "content": "x"}]
    srv._apply_structured_output_retry(body, {}, '{"ok": true}', "thinking")
    assert body["tool_choice"] == {"type": "function", "function": {"name": "StructuredOutput"}}
    assert body["messages"][-2]["reasoning_content"] == "thinking"
    assert srv._structured_tool_needed(body, visible, False) is False

    # 1. Grammar mode only when no other tools are present (no real tools -> suppress managed tools & keep schema)
    rf_only, rf_def = srv._apply_tool_transforms(
        {"response_format": {"type": "json_schema", "json_schema": {"name": "r", "schema": {"type": "object"}}}},
        None,
        True,
        ["web_search"],
        defer_supported=False,
    )
    assert "tools" not in rf_only
    assert "tool_choice" not in rf_only
    assert "response_format" in rf_only
    assert rf_def == []

    # 2. When real tools ARE present alongside output_config.format / response_format:
    # keep tools, move schema onto synthetic StructuredOutput, drop grammar during tool rounds
    rf_tools, rf_def2 = srv._apply_tool_transforms(
        {
            "tools": [_tool("Read"), _tool("Bash")],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "r", "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}},
            },
        },
        {"core_tools": ["Read", "Bash"]},
        True,
        [],
        defer_supported=False,
    )
    vis2 = {t["function"]["name"] for t in rf_tools["tools"]}
    assert {"Read", "Bash", "StructuredOutput"} <= vis2
    assert rf_def2 == []
    assert "response_format" not in rf_tools
    assert rf_tools.get("_telecode_synthetic_so") is True
    assert "tool_choice" not in rf_tools  # not forced up front — only forced at the end


def test_context_size_endpoints_and_props(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setattr(srv.llama_cfg, "models", lambda: {"qwen4-35b-a3b": {"ctx_size": 1000000, "parallel": 8}})
    monkeypatch.setattr(srv.llama_cfg, "default_model", lambda: "qwen4-35b-a3b")
    monkeypatch.setattr(srv.llama_cfg, "resolve_model", lambda n: "qwen4-35b-a3b" if n in ("qwen4-35b-a3b", "claude-opus-5-5") else "")
    monkeypatch.setattr(srv.llama_cfg, "effective_ctx_size", lambda _n: 1000000)
    monkeypatch.setattr(srv.llama_cfg, "conversation_window", lambda _n: 125000)
    monkeypatch.setattr(srv.proxy_config, "model_mapping", lambda: {"claude-opus-5-5": "qwen4-35b-a3b"})

    class FakeSup:
        def alive(self): return False
        def active_model(self): return ""
        def inflight_count(self): return 0
        def loaded_at(self): return 0
        def last_used(self): return 0

    async def fake_sup():
        return FakeSup()

    monkeypatch.setattr(srv, "get_supervisor", fake_sup)

    async def _run():
        app = web.Application()
        app.router.add_get("/v1/models", srv.handle_models)
        app.router.add_get("/v1/models/active", srv.handle_model_status)
        app.router.add_get("/v1/models/{model_id}", srv.handle_model_by_id)
        app.router.add_get("/props", srv.handle_props)
        app.router.add_get("/v1beta/models", srv.handle_gemini_models)

        async with TestClient(TestServer(app)) as cli:
            r_oai = await cli.get("/v1/models")
            d_oai = await r_oai.json()
            assert d_oai["data"][0]["ctx_size"] == 1000000
            assert d_oai["data"][0]["n_ctx"] == 1000000
            assert d_oai["data"][0]["context_length"] == 1000000
            assert d_oai["data"][0]["conversation_ctx"] == 125000

            r_anth = await cli.get("/v1/models", headers={"anthropic-version": "2023-06-01"})
            d_anth = await r_anth.json()
            assert d_anth["data"][0]["ctx_size"] == 1000000
            assert d_anth["data"][0]["context_length"] == 1000000

            r_act = await cli.get("/v1/models/active")
            d_act = await r_act.json()
            assert d_act["ctx_size"] == 1000000
            assert d_act["n_ctx"] == 1000000
            assert d_act["context_length"] == 1000000

            r_props = await cli.get("/props")
            assert r_props.status == 200
            d_props = await r_props.json()
            assert d_props["ctx_size"] == 1000000
            assert d_props["n_ctx"] == 1000000
            assert d_props["context_length"] == 1000000
            assert d_props["default_generation_settings"]["n_ctx"] == 1000000

            r_gem = await cli.get("/v1beta/models")
            d_gem = await r_gem.json()
            assert d_gem["models"][0]["inputTokenLimit"] == 125000

    asyncio.run(_run())


def test_caller_reuse_oracle_filters_oneshots_across_protocols():
    """Zero-config Continuum + Hawkeye + S3-FIFO ghost admission protects LMCache across Chat/Anthropic/Gemini and Codex Responses."""
    srv._reset_reuse_oracle()
    shared_sys = "S" * 5000
    headers_bench = {"User-Agent": "python-httpx/0.27.2"}
    headers_claude = {"User-Agent": "claude-cli/2.1.0"}
    headers_codex = {"User-Agent": "codex_cli_rs/0.1"}

    def _mk_oneshot(tag: str, *, synthetic_so: bool = False):
        body = {
            "messages": [
                {"role": "system", "content": shared_sys},
                {"role": "user", "content": ("P" * 4000) + f"\ntask-{tag}-" + ("U" * 5000)},
            ],
            "response_format": {"type": "json_schema"},
        }
        if synthetic_so:
            body["tools"] = [{"type": "function", "function": {"name": "StructuredOutput"}}]
        return body

    # 1. Warmup + low-reuse observations (<25% shared prefix across 27k prompt)
    for i in range(3):
        b = _mk_oneshot(f"w{i}")
        bucket = srv._apply_cache_admission(b, headers_bench)
        assert bucket is not None
        assert b.get("cache_save", True) is True  # first probes warm shared preamble
        srv._record_cache_reuse(bucket, {"prompt_tokens": 25000, "cache_n": 1500})

    # 2. Subsequent unique 1-shots with same shared preamble set cache_save=False while keeping cache_prompt=True
    b_leaf = _mk_oneshot("unique_leaf")
    srv._apply_cache_admission(b_leaf, headers_bench)
    assert b_leaf.get("cache_prompt", True) is True
    assert b_leaf["cache_save"] is False

    # 3. Synthetic-only StructuredOutput caller without exec tools follows same 1-shot probation after learning
    for i in range(3):
        bs = _mk_oneshot(f"so{i}", synthetic_so=True)
        bk = srv._apply_cache_admission(bs, headers_bench, synthetic_so=True, orig_has_exec_tools=False)
        srv._record_cache_reuse(bk, {"prompt_tokens": 24000, "cache_n": 1200})
    bs_next = _mk_oneshot("so_unique", synthetic_so=True)
    srv._apply_cache_admission(bs_next, headers_bench, synthetic_so=True, orig_has_exec_tools=False)
    assert bs_next["cache_save"] is False

    # 4. Exact 2nd-sight repeat promotes back to cache_save=True via _PROMPT_GHOST
    b_repeat = _mk_oneshot("unique_leaf")
    srv._apply_cache_admission(b_repeat, headers_bench)
    assert b_repeat.get("cache_save", True) is True

    # 5. Interactive coding caller (Claude / Codex / Antigravity) with executable tools or multi-turn stays cache_save=True
    b_claude = {
        "messages": [
            {"role": "system", "content": shared_sys},
            {"role": "user", "content": "R" * 9000},
        ],
        "tools": [
            {"type": "function", "function": {"name": "Read"}},
            {"type": "function", "function": {"name": "StructuredOutput"}},
        ],
    }
    srv._apply_cache_admission(b_claude, headers_claude, synthetic_so=True, orig_has_exec_tools=True)
    assert b_claude.get("cache_save", True) is True

    # 6. Codex /v1/responses multi-turn & 1-shot schema shapes
    b_codex_multi = {
        "instructions": shared_sys,
        "input": [
            {"role": "user", "content": "U" * 5000},
            {"role": "assistant", "content": "A" * 3000},
            {"role": "user", "content": "next " + ("N" * 2000)},
        ],
        "tools": [{"type": "function", "name": "shell"}],
    }
    srv._apply_cache_admission(b_codex_multi, headers_codex)
    assert b_codex_multi.get("cache_save", True) is True
    srv._reset_reuse_oracle()











# -- clients without a session id, warm state, gate aging, limits --

def _prep(monkeypatch, body, day="2026-12-01 (Tuesday)"):
    async def loc(): return ""
    async def yes(*a, **k): return True
    from proxy import llama_caps
    monkeypatch.setattr(srv, "_get_location", loc)
    monkeypatch.setattr(srv, "_today", lambda: day)
    monkeypatch.setattr(srv.llama_cfg, "resolve_model", lambda m: "m")
    monkeypatch.setattr(srv.llama_cfg, "inference_for", lambda m: {})
    monkeypatch.setattr(srv, "_match_profile", lambda h: {"system_instruction": "", "tool_search": False, "inject_managed": []})
    monkeypatch.setattr(llama_caps, "supports_defer_loading", yes)

    class Req:
        headers: dict = {}
        path = "/v1/chat/completions"
    return asyncio.run(srv._prepare_internal_body(copy.deepcopy(body), Req(), "openai"))


def _said(prep) -> str:
    return json.dumps(prep["body"]["messages"])


def test_a_new_conversation_without_session_id_does_not_inherit_the_old_date(_store, monkeypatch):
    first = {"model": "m", "messages": [{"role": "user", "content": "daily report"}]}
    _prep(monkeypatch, first)
    day2 = _prep(monkeypatch, first, "2026-12-02 (Wednesday)")
    assert "Current date: 2026-12-02" in _said(day2) and "2026-12-01" not in _said(day2) and "is now" not in _said(day2)

    # its later turns keep the prefix they started with, also after midnight
    turn2 = {"model": "m", "messages": [*first["messages"], {"role": "assistant", "content": "ok"}, {"role": "user", "content": "more"}]}
    day3 = _prep(monkeypatch, turn2, "2026-12-03 (Thursday)")
    assert day3["body"]["messages"][:2] == day2["body"]["messages"][:2]
    assert "Current date is now 2026-12-03" in day3["body"]["messages"][-1]["content"]


def test_a_repeated_first_turn_with_a_session_id_keeps_its_prefix(_store, monkeypatch):
    body = {"model": "m", "metadata": {"user_id": "u1"}, "messages": [{"role": "user", "content": "hi"}]}
    a = _prep(monkeypatch, body)
    b = _prep(monkeypatch, body, "2026-12-02 (Wednesday)")
    assert a["body"]["messages"][0] == b["body"]["messages"][0]


def test_prompt_size_is_remembered_only_once_served(_store, monkeypatch):
    body = {"model": "m", "messages": [{"role": "user", "content": "x" * 50000}]}
    first = _prep(monkeypatch, body)
    srv._note_served(first, {})                       # the server failed: nothing was read
    again = _prep(monkeypatch, body)
    assert again["delta_chars"] == again["total_chars"] > 50000 and not again["warm"]
    srv._note_served(again, {"finish_reason": "stop"})
    third = _prep(monkeypatch, body)
    assert third["delta_chars"] == 0 and third["warm"]


def test_loading_or_unloading_a_model_forgets_what_was_warm(_store, monkeypatch):
    import process
    monkeypatch.setattr(srv, "_WARM_CONVS", type(srv._WARM_CONVS)())
    st = _store.get("c")
    st["last_chars"] = 9
    srv._mark_conv_warm("c")
    prep = {"conv_key": "c", "warm": srv._is_conv_warm("c", st)}
    assert srv._still_warm(prep)
    process._server_changed()
    assert not srv._still_warm(prep) and not srv._is_conv_warm("c", st)
    assert "warm" not in st and "last_chars" not in st


def test_gate_aging_lets_an_old_low_priority_request_pass_new_warm_ones(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(srv.time, "monotonic", lambda: now[0])

    async def _run():
        gate = srv._UpstreamGate()
        order: list[str] = []
        release = asyncio.Event()

        async def go(name, prio, wait=False):
            async with gate.slot(1, prio):
                if wait:
                    await release.wait()
                order.append(name)

        tasks = [asyncio.create_task(go("holder", 0, True))]
        await asyncio.sleep(0)
        for at, name, prio in ((0.0, "side", 3), (10.0, "warm early", 0), (3 * gate.AGING_SEC + 1, "warm late", 0)):
            now[0] = at
            tasks.append(asyncio.create_task(go(name, prio)))
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(*tasks)
        assert order == ["holder", "warm early", "side", "warm late"]

    asyncio.run(_run())


def test_cold_locks_do_not_pile_up(_store, monkeypatch):
    monkeypatch.setattr(srv, "_upstream_limit", lambda _m: 5)
    srv._CONV_COLD_LOCKS.clear()

    async def _run():
        for i in range(5):
            async with srv._acquire_upstream_slot({"model": "m", "messages": [{"role": "user", "content": "x" * 13000}]},
                                                  warm=False, conv_key=f"pile{i}"):
                assert len(srv._CONV_COLD_LOCKS) >= 1
    asyncio.run(_run())
    import gc
    gc.collect()
    assert len(srv._CONV_COLD_LOCKS) == 0


def test_conv_state_is_written_at_shutdown(tmp_path, monkeypatch):
    st = conv_state.ConvStore(tmp_path / "c.json")
    monkeypatch.setattr(conv_state, "STORE", st)
    st.get("a")["date"] = "d1"
    st.save()
    st.get("b")["date"] = "d2"
    st.save()   # held back by the throttle
    assert conv_state.ConvStore(tmp_path / "c.json").peek("b") == {}
    asyncio.run(srv._flush_conv_state(None))
    assert conv_state.ConvStore(tmp_path / "c.json").peek("b")["date"] == "d2"
    assert srv._flush_conv_state in srv.create_app().on_cleanup


def test_tool_choice_none_keeps_the_schema():
    rf = {"type": "json_schema", "json_schema": {"name": "r", "schema": {"type": "object"}}}
    body, _ = srv._apply_tool_transforms({"tools": [_tool("Bash")], "tool_choice": "none", "response_format": rf}, None, False, [])
    assert body["response_format"] == rf and [t["function"]["name"] for t in body["tools"]] == ["Bash"]
    assert "_telecode_synthetic_so" not in body


def test_thinking_headroom_reads_max_completion_tokens():
    # llama-server reads max_completion_tokens before max_tokens
    body = {"response_format": {"type": "json_object"}, "max_completion_tokens": 1000, "max_tokens": 9000}
    xlate.reserve_structured_thinking_headroom(body)
    assert body["thinking_budget_tokens"] == 500


def test_gemini_counts_thoughts_apart_from_the_answer():
    u = xlate._usage_to_gemini({"prompt_tokens": 10, "completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 30}})
    assert (u["candidatesTokenCount"], u["thoughtsTokenCount"], u["totalTokenCount"]) == (20, 30, 60)


def test_the_git_status_section_of_the_first_user_message_goes():
    from proxy.tool_registry import strip_turn_context
    text = ("<system-reminder>\n# claudeMd\nrules\n# gitStatus\nThis is the git status at the start of the conversation.\n\nCurrent branch: main\n\n"
            "Status:\n(clean)\n\nRecent commits:\nabc123 # fix a thing\n# currentDate\nToday\n</system-reminder>\ntask")
    out = strip_turn_context(text)
    assert "Recent commits" not in out and "abc123" not in out
    assert "rules" in out and "# currentDate\nToday" in out and out.endswith("task")
    last = strip_turn_context(text.replace("# currentDate\nToday\n", ""))
    assert "abc123" not in last and "</system-reminder>\ntask" in last
    mine = "# gitStatus\nhow do I read git status?"
    assert strip_turn_context(mine) == mine


def test_only_the_git_status_snapshot_itself_goes():
    from proxy.tool_registry import strip_turn_context
    snap = "This is the git status at the start of the conversation.\n\nCurrent branch: main\n\nRecent commits:\nabc1234 fix a thing\n"
    for head in ("# gitStatus\n", "gitStatus: "):
        out = strip_turn_context(f"Explain this:\n{head}{snap}\nWhy is the branch main?")
        assert "abc1234" not in out and out.startswith("Explain this:") and out.endswith("Why is the branch main?")
        out = strip_turn_context(f"{head}{snap}\nThe following skills are available\n- x\n\nToday's date is 2026-12-24.")
        assert "abc1234" not in out and "- x" in out and "Today's date is" in out
        cut = f"Explain this:\n{head}This is the git status at the start.\n\nWhy is the branch main?"
        assert strip_turn_context(cut) == cut
        empty = snap[:snap.index("abc1234")].rstrip()      # a repo without commits, at the very end of the text
        assert strip_turn_context(f"before\n{head}{empty}") == "before"
