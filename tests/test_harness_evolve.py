from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from llamacpp import config as llama_cfg
from proxy import api_lab
from services.self_improve import harness_evolve
from services.skills import skill_store


@pytest.mark.asyncio
async def test_dgm_harness_evolve_gates_regressions_and_rolls_back(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAUDE_SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))

    skill_store.upsert_skill("dev-rules", "Base instructions.")

    probes = [
        {"id": "json_chk", "kind": "json_valid", "required_keys": ["status"], "prompt": "Return status JSON."},
        {"id": "ast_chk", "kind": "python_ast", "prompt": "Write add(a, b)."},
    ]

    async def fake_infer(artifact_text: str, prompt: str, seed: int, temp: float) -> str:
        assert seed == 42 and temp == 0.0
        if "GOOD_CANDIDATE" in artifact_text:
            return '{"status": "ok"}' if "JSON" in prompt else "def add(a, b):\n    return a + b\n"
        if "REGRESS_CANDIDATE" in artifact_text:
            return "not valid json" if "JSON" in prompt else "def broken(:"
        # Baseline fails JSON, passes python AST
        return "```here is json```" if "JSON" in prompt else "def add(a, b):\n    return a + b\n"

    # 1. Regressing candidate MUST be archived but REJECTED from overwriting SKILL.md
    res_bad = await harness_evolve.evaluate_and_archive(
        "dev-rules", "skill", "Base.\nREGRESS_CANDIDATE", fake_infer,
        note="bad mutation", probes=probes, auto_promote=True,
    )
    assert res_bad["promoted"] is False
    assert "regression" in res_bad["gate_reason"]
    assert skill_store.get_skill("dev-rules")["content"] == "Base instructions."

    # 2. Improving zero-regression candidate MUST promote cleanly to SKILL.md
    res_good = await harness_evolve.evaluate_and_archive(
        "dev-rules", "skill", "Base.\nGOOD_CANDIDATE", fake_infer,
        note="good mutation", probes=probes, auto_promote=True,
    )
    assert res_good["promoted"] is True
    assert res_good["summary"]["discordant_gain_n01"] == 1
    assert res_good["summary"]["discordant_loss_n10"] == 0
    assert "GOOD_CANDIDATE" in skill_store.get_skill("dev-rules")["content"]

    # 3. Rollback to gen0 restores original content bit-for-bit
    rb = harness_evolve.rollback_to_node("dev-rules", "gen0")
    assert rb["champion_id"] == "gen0"
    assert skill_store.get_skill("dev-rules")["content"] == "Base instructions."


@pytest.mark.asyncio
async def test_dgm_tool_rule_evolution_and_http_routes(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAUDE_SKILLS_DIR", str(tmp_path / "skills"))
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))

    up_app = web.Application()

    async def up_chat(req):
        body = await req.json()
        sys_txt = " ".join(m.get("content", "") for m in body.get("messages", []) if m.get("role") == "system")
        user_txt = body["messages"][-1]["content"]
        has_json_rule = "json" in sys_txt.lower()
        if "status" in user_txt:
            ans = '{"status": "ok", "count": 2}' if has_json_rule else "not-json"
        else:
            ans = "def add(a: int, b: int) -> int:\n    return a + b"
        return web.json_response({"choices": [{"message": {"content": ans}}]})

    up_app.router.add_post("/v1/chat/completions", up_chat)

    async with TestClient(TestServer(up_app)) as up_cli:
        up_url = str(up_cli.make_url("")).rstrip("/")
        monkeypatch.setattr(llama_cfg, "upstream_url", lambda: up_url)

        lab_app = web.Application()
        api_lab.register_routes(lab_app)

        async with TestClient(TestServer(lab_app)) as cli:
            r = await cli.post("/api/lab/evolve/propose", json={
                "target": "strict-tool-json",
                "kind": "tool_rule",
                "note": "heuristic mutation",
                "probes": [
                    {"id": "j", "kind": "json_valid", "required_keys": ["status"], "prompt": "Return status JSON"},
                    {"id": "p", "kind": "python_ast", "prompt": "Write add"},
                ],
            })
            assert r.status == 200
            body = await r.json()
            assert body["promoted"] is True
            assert body["node"]["id"] == "gen1"

            r_arch = await cli.get("/api/lab/evolve/archive?target=strict-tool-json")
            assert r_arch.status == 200
            arch_body = await r_arch.json()
            assert arch_body["archive"]["champion_id"] == "gen1"

            # Verify promoted tool_rule is live-injected by proxy_system_instruction
            from proxy import tool_registry
            sys_out = tool_registry.proxy_system_instruction("system.md")
            assert "Evolved Harness Rules" in sys_out
            assert "[strict-tool-json]" in sys_out

            r_rb = await cli.post("/api/lab/evolve/rollback", json={"target": "strict-tool-json", "node_id": "gen0"})
            assert r_rb.status == 200
            assert (await r_rb.json())["champion_id"] == "gen0"
            sys_after_rb = tool_registry.proxy_system_instruction("system.md")
            assert "[strict-tool-json]" not in sys_after_rb
