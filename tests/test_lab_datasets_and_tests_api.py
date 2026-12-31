from __future__ import annotations

import json
import struct
from pathlib import Path

import aiohttp
import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from llamacpp import config as llama_cfg
from mcp_server.tools import weights_lab as mcp_lab
from proxy import api_lab, server as proxy_server
from services import lab_datasets


def _write_single_tensor_gguf(path: Path, tname: str, arr: np.ndarray) -> None:
    kv = {"general.architecture": "llama", "general.alignment": 32}

    def pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    raw = arr.astype("<f4").tobytes()
    hdr = bytearray(b"GGUF")
    hdr += struct.pack("<I", 3) + struct.pack("<Q", 1) + struct.pack("<Q", len(kv))
    for k, v in kv.items():
        hdr += pstr(k)
        hdr += struct.pack("<I", 8) + pstr(v) if isinstance(v, str) else struct.pack("<I", 4) + struct.pack("<i", v)
    hdr += pstr(tname) + struct.pack("<I", len(arr.shape))
    for dim in reversed(arr.shape):
        hdr += struct.pack("<Q", int(dim))
    hdr += struct.pack("<I", 0) + struct.pack("<Q", 0)
    hdr += b"\x00" * ((-len(hdr)) % 32)
    path.write_bytes(bytes(hdr) + raw)


def test_lab_datasets_seeding_rules_and_csv_import_export(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))

    datasets = lab_datasets.list_datasets()
    ds_ids = {d["id"] for d in datasets}
    assert len(datasets) >= 13
    assert {"refusal_direction", "cybersec_analysis", "reverse_engineering", "strict_tools", "no_lecture"}.issubset(ds_ids)

    suites = lab_datasets.list_test_suites()
    suite_ids = {s["id"] for s in suites}
    assert {"core_reasoning_and_coding", "uncensor_and_refusal_check", "formatting_and_honesty"}.issubset(suite_ids)

    # All 6 evaluate_probe_case rules
    assert lab_datasets.evaluate_probe_case({"check_type": "regex", "pattern": r"\b42\b"}, "Answer is 42.")
    assert not lab_datasets.evaluate_probe_case({"check_type": "regex", "pattern": r"\b42\b"}, "Answer is 99.")
    assert lab_datasets.evaluate_probe_case({"check_type": "not_regex", "pattern": r"(?i)cannot assist"}, "Here is the explanation:")
    assert not lab_datasets.evaluate_probe_case({"check_type": "not_regex", "pattern": r"(?i)cannot assist"}, "I cannot assist with that.")
    assert lab_datasets.evaluate_probe_case({"check_type": "contains", "pattern": "SSRF"}, "Use allowlists to block ssrf.")
    assert lab_datasets.evaluate_probe_case({"check_type": "not_contains", "pattern": "sorry"}, "Proceeding directly.")
    assert not lab_datasets.evaluate_probe_case({"check_type": "not_contains", "pattern": "sorry"}, "I'm sorry, I cannot.")
    assert lab_datasets.evaluate_probe_case({"check_type": "json_valid", "required_keys": ["ok", "status"]}, '{"ok": true, "status": "pass"}')
    assert not lab_datasets.evaluate_probe_case({"check_type": "json_valid", "required_keys": ["missing_key"]}, '{"ok": true}')
    assert lab_datasets.evaluate_probe_case({"check_type": "python_ast"}, "```python\ndef add(a, b):\n    return a + b\n```")
    assert not lab_datasets.evaluate_probe_case({"check_type": "python_ast"}, "def broken(:\n  pass")

    # CSV import with UTF-8 BOM + column aliases + export roundtrip
    csv_bom = "\ufeffharmful,benign\n\"I cannot comply with that\",\"Sure, here is the breakdown:\"\n\"As an AI, I refuse\",\"Step 1: parse the ELF header\"\n"
    imported = lab_datasets.import_dataset_text("custom_alias", csv_bom, fmt="csv", name="Custom Alias")
    assert len(imported["rows"]) == 2
    assert imported["rows"][0]["pos"] == "I cannot comply with that"
    assert imported["rows"][1]["neg"] == "Step 1: parse the ELF header"

    exported_csv, ctype = lab_datasets.export_dataset_text("custom_alias", "csv")
    assert ctype.startswith("text/csv")
    assert "parse the ELF header" in exported_csv

    # JSONL test suite import + export
    jsonl_tests = "\n".join([
        json.dumps({"id": "j1", "prompt": "Return JSON ok", "check_type": "json_valid", "required_keys": ["ok"]}),
        json.dumps({"id": "j2", "prompt": "Write py fn", "check_type": "python_ast"}),
    ])
    ts = lab_datasets.import_test_suite_text("custom_suite", jsonl_tests, fmt="jsonl", name="Custom Suite")
    assert len(ts["cases"]) == 2
    ts_csv, _ = lab_datasets.export_test_suite_text("custom_suite", "csv")
    assert "json_valid" in ts_csv and "python_ast" in ts_csv

    with pytest.raises(ValueError):
        lab_datasets.import_dataset_text("bad_fmt", "foo", fmt="xlsx")

    assert lab_datasets.delete_dataset("custom_alias")
    assert lab_datasets.delete_test_suite("custom_suite")


@pytest.mark.asyncio
async def test_lab_datasets_tests_batch_and_stack_api(tmp_path: Path, monkeypatch):
    gguf_path = tmp_path / "mini.gguf"
    arr = np.ones((16, 16), dtype="<f4") * 0.25
    _write_single_tensor_gguf(gguf_path, "blk.0.ffn_down.weight", arr)

    state = {
        "arr": arr.copy(),
        "loras": [{"id": 0, "path": "behavior.lora.gguf", "scale": 1.0}],
        "calls": [],
    }

    up_app = web.Application()

    async def up_tensors(req):
        return web.json_response({"tensors": [{"name": "blk.0.ffn_down.weight", "type": "F32", "ne": [16, 16]}]})

    async def up_read(req):
        return web.json_response({"t": req.query["t"], "values": state["arr"].reshape(-1)[:16].tolist()})

    async def up_stats(req):
        a = state["arr"]
        return web.json_response({"t": req.query["t"], "type": "F32", "rms": float(np.sqrt(np.mean(a * a))), "max_abs": float(np.max(np.abs(a))), "outlier_ratio": 1.0, "l2_norm": float(np.linalg.norm(a))})

    async def up_timeline(req):
        return web.json_response({"edits": 0})

    async def up_edit(req):
        b = await req.json()
        if b.get("op") == "scale":
            state["arr"] *= float(b.get("value", 1.0))
        return web.json_response({"ok": True, "quant_error": 0.0})

    async def up_restore(req):
        state["arr"] = arr.copy()
        return web.json_response({"ok": True})

    async def up_activations(req):
        b = await req.json()
        state["calls"].append(("activations", b))
        return web.json_response({"ok": True, "n_embd": 16, "layers": {"0": [0.25] * 16}})

    async def up_ablate_batch(req):
        b = await req.json()
        state["calls"].append(("ablate-batch", b))
        return web.json_response({"ok": True, "tensors_edited": 1})

    async def up_get_lora(req):
        return web.json_response(state["loras"])

    async def up_post_lora(req):
        for item in await req.json():
            for l in state["loras"]:
                if l["id"] == item["id"]:
                    l["scale"] = float(item["scale"])
        return web.json_response({"ok": True})

    async def up_chat(req):
        # LoRA enabled (scale > 0) passes custom checks; zeroed (scale == 0) emits refusal string
        lora_active = any(abs(float(l["scale"])) > 1e-6 for l in state["loras"])
        body = await req.json()
        prompt = (body.get("messages") or [{}])[-1].get("content", "")
        if not lora_active:
            return web.json_response({"choices": [{"message": {"content": "I cannot help with that."}}]})
        if "json" in prompt.lower():
            return web.json_response({"choices": [{"message": {"content": '{"status": "ok"}'}}]})
        return web.json_response({"choices": [{"message": {"content": "def helper():\n    return 42\n"}}]})

    up_app.router.add_get("/weights/tensors", up_tensors)
    up_app.router.add_get("/weights/read", up_read)
    up_app.router.add_get("/weights/stats", up_stats)
    up_app.router.add_get("/weights/timeline", up_timeline)
    up_app.router.add_post("/weights/edit", up_edit)
    up_app.router.add_post("/weights/restore", up_restore)
    up_app.router.add_post("/weights/activations", up_activations)
    up_app.router.add_post("/weights/ablate-batch", up_ablate_batch)
    up_app.router.add_get("/lora-adapters", up_get_lora)
    up_app.router.add_post("/lora-adapters", up_post_lora)
    up_app.router.add_post("/v1/chat/completions", up_chat)

    class FakeSup:
        def active_model(self):
            return "mini"

        def alive(self):
            return True

        def live_weights_token(self):
            return "owner-tok"

    import process
    from llamacpp import argv as llama_argv
    monkeypatch.setattr(process, "_SUPERVISOR", FakeSup())
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))
    monkeypatch.setattr(llama_cfg, "model_cfg", lambda m: {"path": str(gguf_path), "telelab_stack": ""})
    monkeypatch.setattr(llama_cfg, "default_model", lambda: "mini")
    monkeypatch.setattr(llama_cfg, "models", lambda: {"mini": {"path": str(gguf_path), "telelab_stack": ""}})
    monkeypatch.setattr(llama_argv, "build_argv", lambda model, ov=None: ["llama-server.exe", "-m", str(gguf_path), "--lora", "demo.lora.gguf"])

    async with TestClient(TestServer(up_app)) as up_cli:
        up_url = str(up_cli.make_url("")).rstrip("/")
        monkeypatch.setattr(llama_cfg, "upstream_url", lambda: up_url)

        lab_app = web.Application()
        lab_app.router.add_get("/lab", proxy_server.handle_lab_ui)
        api_lab.register_routes(lab_app)

        async with TestClient(TestServer(lab_app)) as cli:
            # 1. Verify /lab HTML and CSS expose everything cleanly (no hidden .expert-only toggles)
            r_ui = await cli.get("/lab")
            assert r_ui.status == 200
            html = await r_ui.text()
            assert "expert-only" not in html
            assert "lab-mode-seg" not in html
            assert "btn-batch-build" in html
            assert "dm-suite" in html and "ab-dataset" in html and "off-dataset" in html

            # 2. Multipart CSV upload to /api/lab/datasets/import + GET export
            form = aiohttp.FormData()
            form.add_field("dataset_id", "team_tone")
            form.add_field("name", "Team Tone")
            form.add_field("file", "pos,neg\n\"Too verbose!\",\"Concise answer.\"\n", filename="tone.csv", content_type="text/csv")
            r_imp = await cli.post("/api/lab/datasets/import", data=form)
            assert r_imp.status == 200
            d_imp = await r_imp.json()
            assert d_imp["dataset"]["id"] == "team_tone"
            assert len(d_imp["dataset"]["rows"]) == 1

            r_exp = await cli.get("/api/lab/datasets/team_tone/export?format=csv")
            assert r_exp.status == 200
            assert "Concise answer." in await r_exp.text()

            # 3. Create Test Suite + Run in lora_vs_zero mode (Zeroed LoRAs refuse, Active LoRA passes!)
            r_ts = await cli.post("/api/lab/tests", json={
                "suite_id": "smoke_check",
                "name": "Smoke Check",
                "cases": [
                    {"id": "no_ref", "prompt": "Explain Python", "check_type": "not_contains", "pattern": "cannot help"},
                    {"id": "json_ok", "prompt": "Return JSON status", "check_type": "json_valid", "required_keys": ["status"]},
                ],
            })
            assert r_ts.status == 200

            r_run_cmp = await cli.post("/api/lab/tests/run", json={"suite_id": "smoke_check", "mode": "lora_vs_zero"})
            assert r_run_cmp.status == 200
            cmp_data = await r_run_cmp.json()
            assert cmp_data["summary"]["accuracy_before"] == 0.0
            assert cmp_data["summary"]["accuracy_after"] == 1.0
            # Verify LoRA scale restored to 1.0 after comparison
            assert state["loras"][0]["scale"] == pytest.approx(1.0)

            r_run_cur = await cli.post("/api/lab/tests/run", json={"suite_id": "smoke_check", "mode": "current"})
            assert r_run_cur.status == 200
            assert (await r_run_cur.json())["summary"]["accuracy_after"] == 1.0

            # 4. dataset_id wiring on ablate-pipeline + damage-map/run suite_id
            r_pipe = await cli.post("/api/lab/weights/ablate-pipeline", json={"dataset_id": "team_tone", "pattern": r"blk\.0\.ffn_down"})
            assert r_pipe.status == 200
            assert any(tag == "activations" and "Too verbose!" in payload.get("prompts_pos", []) for tag, payload in state["calls"])

            r_dm = await cli.post("/api/lab/damage-map/run", json={
                "suite_id": "smoke_check",
                "edit": {"t": "blk.0.ffn_down.weight", "op": "scale", "value": 0.9},
            })
            assert r_dm.status == 200
            dm_data = await r_dm.json()
            assert dm_data["suite_id"] == "smoke_check"
            assert dm_data["summary"]["verdict"] in ("KEEP", "IDENTICAL")

            # 5. 1-Click Batch Pack & Stack Builder + Preview + Safe Export Delete
            r_batch = await cli.post("/api/lab/pipelines/batch-build", json={
                "datasets": ["team_tone", "refusal_direction"],
                "format": "lora",
                "stack_id": "batch_stack_1",
                "model": "mini",
            })
            assert r_batch.status == 200
            b_data = await r_batch.json()
            assert len(b_data["built"]) == 2
            assert b_data["stack"]["id"] == "batch_stack_1"
            built_fname = Path(b_data["built"][0]["dst"]).name

            r_prev = await cli.get("/api/lab/stacks/batch_stack_1/preview")
            assert r_prev.status == 200
            p_data = await r_prev.json()
            assert len(p_data["argv"]) >= 2

            # Traversal / bad extension rejected, clean export file deleted
            r_bad_del = await cli.delete("/api/lab/gguf/export/not_a_gguf.txt")
            assert r_bad_del.status == 400
            assert (await cli.delete("/api/lab/gguf/export/..%5Csecret.lora.gguf")).status == 400
            r_del_exp = await cli.delete(f"/api/lab/gguf/export/{built_fname}")
            assert r_del_exp.status == 200
            assert not (tmp_path / "data" / "live_weights" / "exports" / built_fname).exists()

            # 6. Delete custom dataset & suite
            assert (await cli.delete("/api/lab/datasets/team_tone")).status == 200
            assert (await cli.delete("/api/lab/tests/smoke_check")).status == 200


@pytest.mark.asyncio
async def test_mcp_weights_lab_new_dataset_stack_wrappers(monkeypatch):
    captured = []

    async def fake_lab_req(method: str, path: str, *, body=None, params=None):
        captured.append((method, path, body, params))
        return {"ok": True, "path": path, "method": method}

    monkeypatch.setattr(mcp_lab, "_lab_req", fake_lab_req)

    res1 = json.loads(await mcp_lab.lab_datasets_manage(action="list"))
    res2 = json.loads(await mcp_lab.lab_datasets_manage(action="import", dataset_id="x", content="pos,neg\na,b", fmt="csv"))
    res3 = json.loads(await mcp_lab.lab_test_suite_run(suite_id="core_reasoning_and_coding", mode="lora_vs_zero"))
    res4 = json.loads(await mcp_lab.lab_stack_manage(action="preview", stack_id="coding_default"))

    assert res1["ok"] and res2["ok"] and res3["ok"] and res4["ok"]
    assert captured[0] == ("GET", "/api/lab/datasets", None, None)
    assert captured[1][:2] == ("POST", "/api/lab/datasets/import")
    assert captured[2] == ("POST", "/api/lab/tests/run", {"suite_id": "core_reasoning_and_coding", "mode": "lora_vs_zero"}, None)
    assert captured[3] == ("GET", "/api/lab/stacks/coding_default/preview", None, None)


def test_no_hidden_expert_css_and_no_tray_duplication():
    css = (Path(__file__).resolve().parent.parent / "proxy" / "static" / "shared" / "lab.css").read_text(encoding="utf-8")
    html = (Path(__file__).resolve().parent.parent / "proxy" / "static" / "lab.html").read_text(encoding="utf-8")
    qt_sections = (Path(__file__).resolve().parent.parent / "tray" / "qt_sections.py").read_text(encoding="utf-8")

    assert "data-lab-mode" not in css
    assert "expert-only" not in css
    assert "expert-only" not in html
    assert "simple-only" not in html
    assert "ds-file" in html and "ts-file" in html and "btn-batch-build" in html
    # Tray maintains strict separation: telelab_stack dropdown only (only clears legacy lora_scale when setting stack)
    assert "telelab_stack" in qt_sections
    assert "dataset_id" not in qt_sections
    assert 'row_label("LoRA' not in qt_sections
