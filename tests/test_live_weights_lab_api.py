from __future__ import annotations

import json
import struct
from pathlib import Path

import numpy as np
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from llamacpp import config as llama_cfg
from proxy import api_lab, server as proxy_server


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
    hdr += pstr(tname) + struct.pack("<I", 1) + struct.pack("<Q", arr.size) + struct.pack("<I", 0) + struct.pack("<Q", 0)
    hdr += b"\x00" * ((-len(hdr)) % 32)
    path.write_bytes(bytes(hdr) + raw)


@pytest.mark.asyncio
async def test_lab_api_edit_journal_mask_damage_and_export(tmp_path: Path, monkeypatch):
    gguf_path = tmp_path / "tiny.gguf"
    arr = np.ones(16, dtype="<f4")
    _write_single_tensor_gguf(gguf_path, "blk.0.ffn_down.weight", arr)

    # Mock llama-server upstream
    state = {
        "arr": arr.copy(),
        "undo": [],
        "mask": {"start": 0, "end": 0},
        "tokens_seen": [],
    }

    def need_owner(req: web.Request) -> web.Response | None:
        state["tokens_seen"].append(req.headers.get("X-Telecode-Owner", ""))
        if req.headers.get("X-Telecode-Owner") != "ephemeral-owner-123":
            return web.json_response({"error": "forbidden"}, status=403)
        return None

    up_app = web.Application()

    async def up_tensors(req):
        return web.json_response({"tensors": [{"name": "blk.0.ffn_down.weight", "type": "F32", "ne": [16]}]})

    async def up_read(req):
        return web.json_response({"t": req.query["t"], "values": state["arr"].tolist()})

    async def up_stats(req):
        a = state["arr"]
        return web.json_response({"t": req.query["t"], "type": "F32", "rms": float(np.sqrt(np.mean(a * a))), "max_abs": float(np.max(np.abs(a))), "outlier_ratio": 1.0, "l2_norm": float(np.linalg.norm(a))})

    async def up_timeline(req):
        return web.json_response({"edits": len(state["undo"])})

    async def up_edit(req):
        bad = need_owner(req)
        if bad:
            return bad
        b = await req.json()
        state["undo"].append(state["arr"].copy())
        if b.get("op") == "scale":
            state["arr"] *= float(b.get("value", 1.0))
        return web.json_response({"ok": True, "quant_error": 0.0, "after_rms": float(np.sqrt(np.mean(state["arr"] ** 2)))})

    async def up_undo(req):
        bad = need_owner(req)
        if bad:
            return bad
        if state["undo"]:
            state["arr"] = state["undo"].pop()
        return web.json_response({"ok": True})

    async def up_restore(req):
        bad = need_owner(req)
        if bad:
            return bad
        state["arr"] = arr.copy()
        state["undo"].clear()
        return web.json_response({"ok": True})

    async def up_mask(req):
        bad = need_owner(req)
        if bad:
            return bad
        b = await req.json()
        state["mask"] = b
        return web.json_response({"ok": True, **b})

    async def up_export(req):
        return web.Response(body=state["arr"].astype("<f4").tobytes(), content_type="application/octet-stream")

    async def up_ablate_batch(req):
        bad = need_owner(req)
        if bad:
            return bad
        b = await req.json()
        state["undo"].append(state["arr"].copy())
        return web.json_response({"ok": True, "tensors_edited": 1, "alpha": b.get("alpha", 1.0), "elapsed_ms": 0.4})

    async def up_activations(req):
        b = await req.json()
        return web.json_response({"ok": True, "contrast_direction": bool(b.get("prompts_neg")), "n_embd": 16, "layers": {"0": [0.25] * 16}})

    async def up_diag(req):
        return web.json_response({"moe": {"enabled": True, "layers": []}, "qsa": {"enabled": True}})

    state["loras"] = [{"id": 0, "path": "demo.lora.gguf", "scale": 1.0}]

    async def up_get_lora(req):
        return web.json_response(state["loras"])

    async def up_post_lora(req):
        items = await req.json()
        for it in items:
            for a in state["loras"]:
                if a["id"] == it["id"]:
                    a["scale"] = it["scale"]
        return web.json_response({"ok": True})

    async def up_chat(req):
        assert state["arr"].shape == (16,)
        edited = not np.allclose(state["arr"], arr)
        ans = "1591" if edited else "0"
        return web.json_response({"choices": [{"message": {"content": ans}}]})

    up_app.router.add_get("/weights/tensors", up_tensors)
    up_app.router.add_get("/weights/read", up_read)
    up_app.router.add_get("/weights/stats", up_stats)
    up_app.router.add_get("/weights/timeline", up_timeline)
    up_app.router.add_post("/weights/edit", up_edit)
    up_app.router.add_post("/weights/undo", up_undo)
    up_app.router.add_post("/weights/restore", up_restore)
    up_app.router.add_post("/weights/layer-mask", up_mask)
    up_app.router.add_post("/weights/ablate-batch", up_ablate_batch)
    up_app.router.add_post("/weights/activations", up_activations)
    up_app.router.add_get("/weights/export", up_export)
    up_app.router.add_get("/lora-adapters", up_get_lora)
    up_app.router.add_post("/lora-adapters", up_post_lora)
    up_app.router.add_get("/diag/routing", up_diag)
    up_app.router.add_post("/v1/chat/completions", up_chat)

    class FakeSup:
        def active_model(self):
            return "tiny"

        def alive(self):
            return True

        def live_weights_token(self):
            return "ephemeral-owner-123"

    import process
    monkeypatch.setattr(process, "_SUPERVISOR", FakeSup())
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))
    monkeypatch.setattr(llama_cfg, "model_cfg", lambda m: {"path": str(gguf_path)})

    async with TestClient(TestServer(up_app)) as up_cli:
        up_url = str(up_cli.make_url("")).rstrip("/")
        monkeypatch.setattr(llama_cfg, "upstream_url", lambda: up_url)

        lab_app = web.Application()
        lab_app.router.add_get("/lab", proxy_server.handle_lab_ui)
        api_lab.register_routes(lab_app)

        async with TestClient(TestServer(lab_app)) as cli:
            # 1. Foreign Origin blocked on mutating route
            r_forb = await cli.post(
                "/api/lab/weights/edit",
                json={"t": "blk.0.ffn_down.weight", "op": "scale", "value": 0.5},
                headers={"Origin": "https://evil.example"},
            )
            assert r_forb.status == 403

            # 2. /lab UI serves cleanly
            r_ui = await cli.get("/lab")
            assert r_ui.status == 200
            assert "Model Lab" in await r_ui.text()

            # 3. Edit + journal + export GGUF + restore
            r_ed = await cli.post(
                "/api/lab/weights/edit",
                json={"t": "blk.0.ffn_down.weight", "op": "scale", "value": 2.0, "hypothesis": "test scale"},
            )
            assert r_ed.status == 200
            assert "ephemeral-owner-123" in state["tokens_seen"]

            r_exp = await cli.post("/api/lab/weights/export", json={"t": "blk.0.ffn_down.weight"})
            assert r_exp.status == 200
            exp_body = await r_exp.json()
            assert Path(exp_body["dst"]).exists()

            r_rst = await cli.post("/api/lab/weights/restore", json={})
            assert r_rst.status == 200
            assert np.allclose(state["arr"], arr)

            # 4. Damage-map before/after + auto-restore
            r_dm = await cli.post(
                "/api/lab/damage-map/run",
                json={
                    "edit": {"t": "blk.0.ffn_down.weight", "op": "scale", "value": 0.5},
                    "probes": [{"id": "m", "prompt": "37 * 43", "pattern": r"1591"}],
                },
            )
            assert r_dm.status == 200
            dm_body = await r_dm.json()
            assert dm_body["summary"]["discordant_gain_n01"] == 1
            assert np.allclose(state["arr"], arr)  # restored cleanly after probe!

            # 5. Journal exists + activation probe + ablate-batch routes
            r_act = await cli.post("/api/lab/weights/activations", json={"prompts_pos": ["hi"], "prompts_neg": ["no"], "layer": 0})
            assert r_act.status == 200
            assert (await r_act.json())["contrast_direction"] is True

            r_ab = await cli.post("/api/lab/weights/ablate-batch", json={"direction": [0.25] * 16, "alpha": 1.0, "preserve_norm": True})
            assert r_ab.status == 200
            assert (await r_ab.json())["tensors_edited"] == 1

            r_pipe = await cli.post("/api/lab/weights/ablate-pipeline", json={"preset": "refusal_direction", "export": True})
            assert r_pipe.status == 200
            pipe_body = await r_pipe.json()
            assert pipe_body["chosen_layer"] == 0
            assert pipe_body["ablation"]["tensors_edited"] == 1

            r_pre = await cli.get("/api/lab/weights/ablate-presets")
            assert r_pre.status == 200
            assert "refusal_direction" in (await r_pre.json())["presets"]

            # 6. Runtime LoRA hot-swap & scale + offline GGUF orthogonalization
            r_lg = await cli.get("/api/lab/lora")
            assert r_lg.status == 200
            assert (await r_lg.json())["adapters"][0]["scale"] == 1.0

            r_lp = await cli.post("/api/lab/lora", json=[{"id": 0, "scale": 0.65}])
            assert r_lp.status == 200
            assert state["loras"][0]["scale"] == pytest.approx(0.65)

            # Offline 2D GGUF orthogonalization test
            off_src = tmp_path / "tiny_2d.gguf"
            mat = np.ones((4, 4), dtype="<f4")
            kv2 = {"general.architecture": "llama", "general.alignment": 32}

            def _ps(s: str) -> bytes:
                b = s.encode("utf-8")
                return struct.pack("<Q", len(b)) + b

            h2 = bytearray(b"GGUF")
            h2 += struct.pack("<I", 3) + struct.pack("<Q", 1) + struct.pack("<Q", len(kv2))
            for k, v in kv2.items():
                h2 += _ps(k)
                h2 += struct.pack("<I", 8) + _ps(v) if isinstance(v, str) else struct.pack("<I", 4) + struct.pack("<i", v)
            h2 += _ps("blk.0.ffn_down.weight") + struct.pack("<I", 2) + struct.pack("<QQ", 4, 4) + struct.pack("<I", 0) + struct.pack("<Q", 0)
            h2 += b"\x00" * ((-len(h2)) % 32)
            off_src.write_bytes(bytes(h2) + mat.tobytes())

            off_dst = tmp_path / "tiny_off_orth.gguf"
            r_off = await cli.post("/api/lab/gguf/offline-ablate", json={
                "path": str(off_src),
                "dst": str(off_dst),
                "direction": [1.0, 0.0, 0.0, 0.0],
                "alpha": 1.0,
            })
            assert r_off.status == 200
            assert off_dst.exists()

            jpath = tmp_path / "data" / "live_weights" / "journal.jsonl"
            assert jpath.exists()
            entries = [json.loads(ln) for ln in jpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert any(e["action"] == "edit" and e["hypothesis"] == "test scale" for e in entries)
            assert any(e["action"] == "ablate_batch" for e in entries)


@pytest.mark.asyncio
async def test_lab_placement_modes_and_offline_states(monkeypatch, tmp_path):
    """Verify RAM / VRAM / VRAM+RAM placement overrides, argv emission, /api/lab/model/*, and clean offline states."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    import config as app_config
    import process
    from llamacpp import argv as llama_argv
    from proxy import api_lab

    model_file = tmp_path / "fake.gguf"
    model_file.write_bytes(b"GGUF\x03\x00\x00\x00")

    monkeypatch.setattr(app_config, "_settings_dir", lambda: tmp_path)
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))
    monkeypatch.setattr(
        app_config,
        "get_nested",
        lambda path, default=None: {
            "llamacpp.binary": "llama-server.exe",
            "llamacpp.host": "127.0.0.1",
            "llamacpp.port": 12999,
            "llamacpp.default_model": "qwen-test",
            "llamacpp.models": {
                "qwen-test": {
                    "path": str(model_file),
                    "ctx_size": 4096,
                    "moe_hybrid": True,
                    "fit": "on",
                }
            },
        }.get(path, default),
    )

    _, ov_ram = api_lab.build_placement_overrides("ram")
    argv_ram = llama_argv.build_argv("qwen-test", ov_ram)
    assert "--device" in argv_ram and argv_ram[argv_ram.index("--device") + 1] == "none"
    assert "--n-gpu-layers" in argv_ram and argv_ram[argv_ram.index("--n-gpu-layers") + 1] == "0"
    assert "--no-kv-offload" in argv_ram
    assert "--load-mode" in argv_ram and argv_ram[argv_ram.index("--load-mode") + 1] == "none"
    assert "--fit" in argv_ram and argv_ram[argv_ram.index("--fit") + 1] == "off"
    assert "--live-weights" in argv_ram
    assert "--routing-trace" in argv_ram

    _, ov_vram = api_lab.build_placement_overrides("vram")
    argv_vram = llama_argv.build_argv("qwen-test", ov_vram)
    assert "--n-gpu-layers" in argv_vram and argv_vram[argv_vram.index("--n-gpu-layers") + 1] == "999"
    assert "--kv-offload" in argv_vram

    _, ov_hyb = api_lab.build_placement_overrides("vram_ram", {"n_gpu_layers": 14})
    argv_hyb = llama_argv.build_argv("qwen-test", ov_hyb)
    assert "--n-gpu-layers" in argv_hyb and argv_hyb[argv_hyb.index("--n-gpu-layers") + 1] == "14"
    assert "--fit" in argv_hyb and argv_hyb[argv_hyb.index("--fit") + 1] == "off"

    # LoRA auto-suppresses --moe-hybrid-dedup so llama-graph.cpp never hits compacted-expert assert
    argv_dedup = llama_argv.build_argv("qwen-test", {"moe_hybrid": True, "moe_hybrid_dedup": True, "lora": str(model_file)})
    assert "--moe-hybrid-dedup" not in argv_dedup

    class _FakeSup:
        def __init__(self):
            self._alive = False
            self._active = ""
            self._placement = ""
            self._tok = ""
            self.calls = []

        def active_model(self):
            return self._active

        def alive(self):
            return self._alive

        def placement_mode(self):
            return self._placement if self._alive else ""

        def live_weights_token(self):
            return self._tok

        async def load_with_overrides(self, model_name, overrides=None, placement=""):
            self.calls.append((model_name, dict(overrides or {}), placement))
            self._alive = True
            self._active = model_name
            self._placement = placement
            self._tok = "tok-ephemeral"
            return model_name

        async def stop(self):
            self._alive = False
            self._active = ""
            self._placement = ""
            self._tok = ""

    fake_sup = _FakeSup()
    monkeypatch.setattr(process, "_SUPERVISOR", fake_sup)

    async def _get_sup():
        return fake_sup

    monkeypatch.setattr(process, "get_supervisor", _get_sup)

    app = web.Application()
    api_lab.register_routes(app)

    async with TestClient(TestServer(app)) as cli:
        # Clean offline states when server is stopped (no raw WinError connection refused string)
        r_lora_off = await cli.get("/api/lab/lora")
        assert r_lora_off.status == 200
        d_lora_off = await r_lora_off.json()
        assert d_lora_off["server_alive"] is False
        assert "127.0.0.1" not in d_lora_off["error"]

        r_tens_off = await cli.get("/api/lab/weights/tensors")
        assert r_tens_off.status == 503
        assert (await r_tens_off.json())["server_alive"] is False

        # Load via TeleLab in RAM mode
        r_load = await cli.post("/api/lab/model/load", json={"model": "qwen-test", "mode": "ram"})
        assert r_load.status == 200
        d_load = await r_load.json()
        assert d_load["placement_mode"] == "ram"
        assert d_load["server_alive"] is True
        assert fake_sup.calls[-1][2] == "ram"

        r_st = await cli.get("/api/lab/status")
        d_st = await r_st.json()
        assert d_st["placement_mode"] == "ram"
        assert d_st["live_weights_enabled"] is True

        # Unload cleanly
        r_un = await cli.post("/api/lab/model/unload", json={})
        assert r_un.status == 200
        assert (await r_un.json())["server_alive"] is False


def test_q4k_q6k_refined_precision_and_shard_estimate(tmp_path):
    """Verify Q4_K/Q6_K refined MSE export preserves exact byte size & quality and list_gguf_shards detects multi-part files."""
    from tools.gguf_patch_export import _dequantize_q4_k, _quantize_q4_k, _dequantize_q6_k, _quantize_q6_k, list_gguf_shards, gguf_total_bytes

    rng = np.random.default_rng(19)
    mat = rng.normal(0.0, 0.35, size=(8, 256)).astype(np.float32)

    q4_fast = _quantize_q4_k(mat, precision="fast")
    q4_ref = _quantize_q4_k(mat, precision="refined")
    assert len(q4_fast) == len(q4_ref) == 8 * 144
    mse4_fast = float(np.mean((_dequantize_q4_k(q4_fast, 8, 256) - mat) ** 2))
    mse4_ref = float(np.mean((_dequantize_q4_k(q4_ref, 8, 256) - mat) ** 2))
    assert mse4_ref <= mse4_fast + 1e-12

    q6_fast = _quantize_q6_k(mat, precision="fast")
    q6_ref = _quantize_q6_k(mat, precision="refined")
    assert len(q6_fast) == len(q6_ref) == 8 * 210
    mse6_fast = float(np.mean((_dequantize_q6_k(q6_fast, 8, 256) - mat) ** 2))
    mse6_ref = float(np.mean((_dequantize_q6_k(q6_ref, 8, 256) - mat) ** 2))
    assert mse6_ref <= mse6_fast + 1e-12

    from tools.gguf_patch_export import _dequantize_q5_k, _quantize_q5_k
    q5_fast = _quantize_q5_k(mat, precision="fast")
    q5_ref = _quantize_q5_k(mat, precision="refined")
    assert len(q5_fast) == len(q5_ref) == 8 * 176
    assert float(np.mean((_dequantize_q5_k(q5_ref, 8, 256) - mat) ** 2)) <= float(np.mean((_dequantize_q5_k(q5_fast, 8, 256) - mat) ** 2)) + 1e-12

    s1 = tmp_path / "model-00001-of-00002.gguf"
    s2 = tmp_path / "model-00002-of-00002.gguf"
    s1.write_bytes(b"A" * 1024)
    s2.write_bytes(b"B" * 2048)
    assert list_gguf_shards(str(s1)) == [str(s1), str(s2)]
    assert gguf_total_bytes(str(s1)) == 3072


def test_qwen4exp_hybrid_kv_and_projected_lora_math(tmp_path):
    """Verify hybrid qwen4exp KV+recurrent sizing fix, projected ablation math, and chunked streaming LoRA extraction."""
    import struct
    from tools.ablate_gguf import compute_layer_profile, project_out_harmless
    from tools.gguf_patch_export import extract_lora_from_gguf_diff, orthogonalize_gguf_tensors, write_lora_gguf
    from llamacpp.gguf_info import read_header

    # 1. Projected ablation removes harmless component orthogonally
    proj = project_out_harmless([1.0, 1.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0])
    assert abs(proj[0]) < 1e-6 and abs(proj[1] - 1.0) < 1e-6

    prof = compute_layer_profile(
        {"0": [0.1, 0.1, 0.1, 0.1], "1": [1.0, -1.0, 0.5, -0.5]},
        {"0": [0.1, 0.1, 0.1, 0.1], "1": [0.0, 0.0, 0.0, 0.0]},
        n_layers=2,
    )
    assert prof["recommended_layer"] == 1

    # 2. Hybrid qwen4exp KV + DeltaNet S state estimate (previously returned clamped 8 MiB!)
    def _pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    kvs = [
        ("general.architecture", 8, _pstr("qwen4exp")),
        ("qwen4exp.block_count", 4, struct.pack("<I", 41)),
        ("qwen4exp.full_attention_interval", 4, struct.pack("<I", 4)),
        ("qwen4exp.attention.head_count_kv", 4, struct.pack("<I", 2)),
        ("qwen4exp.attention.key_length", 4, struct.pack("<I", 256)),
        ("qwen4exp.attention.value_length", 4, struct.pack("<I", 256)),
        ("qwen4exp.ssm.state_size", 4, struct.pack("<I", 128)),
        ("qwen4exp.ssm.inner_size", 4, struct.pack("<I", 4096)),
        ("qwen4exp.context_length", 4, struct.pack("<I", 262144)),
    ]
    q4_path = tmp_path / "qwen4exp-header.gguf"
    hdr = bytearray(b"GGUF") + struct.pack("<IQQ", 3, 0, len(kvs))
    for k, vt, pl in kvs:
        hdr += _pstr(k) + struct.pack("<I", vt) + pl
    q4_path.write_bytes(bytes(hdr) + b"\x00" * 64)

    est = api_lab.estimate_memory_for_op(path=str(q4_path), mode="ram", op="offline_lora", ctx_size_override=32768)
    assert est["recurrent_layers"] == 30
    assert est["recurrent_s_mib"] == pytest.approx(30.0, abs=0.5)
    assert est["kv_mib"] > 50.0
    assert est["op_extra_ram_mib"] == 32

    # Lean TeleLab overrides + standalone custom GGUF q4_0 defaults
    _, ov_lean = api_lab.build_placement_overrides("vram_ram", {"lean": True})
    assert ov_lean["ctx_size"] == 65536 and ov_lean["parallel"] == 1
    assert ov_lean["lmcache"] is False and ov_lean["mmproj"] == "" and ov_lean["draft_model"] == ""

    est_lean = api_lab.estimate_memory_for_op(path=str(q4_path), mode="ram", op="load", ctx_size_override=262144, lean=True)
    est_full = api_lab.estimate_memory_for_op(path=str(q4_path), mode="ram", op="load", ctx_size_override=262144, lean=False)
    assert est_lean["ctx_size"] == 65536 and est_lean["parallel"] == 1
    assert est_lean["ram_mib"] < est_full["ram_mib"]

    # 3. Streaming chunk_rows=2 orthogonalization matches math & extracts exact LoRA
    base_g = tmp_path / "base.gguf"
    orth_g = tmp_path / "orth.gguf"
    lora_g = tmp_path / "svd.lora.gguf"
    rng = np.random.default_rng(99)
    w = rng.normal(0.0, 0.25, size=(12, 16)).astype("<f4")
    tkvs = [("general.architecture", 8, _pstr("llama"))]
    thdr = bytearray(b"GGUF") + struct.pack("<IQQ", 3, 1, len(tkvs))
    for k, vt, pl in tkvs:
        thdr += _pstr(k) + struct.pack("<I", vt) + pl
    thdr += _pstr("blk.0.ffn_down.weight") + struct.pack("<IQQIQ", 2, 16, 12, 0, 0)
    hpad = (-len(thdr)) % 32
    base_g.write_bytes(bytes(thdr) + (b"\x00" * hpad) + w.tobytes(order="C"))

    res = orthogonalize_gguf_tensors(str(base_g), str(orth_g), [1.0] + [0.0] * 15, alpha=1.0, chunk_rows=2)
    assert res["chunk_rows"] == 2
    svd = extract_lora_from_gguf_diff(str(base_g), str(orth_g), str(lora_g), rank=4, dtype="f32", chunk_rows=2)
    assert svd["tensor_stats"]["blk.0.ffn_down.weight"]["rank"] == 1
    assert svd["tensor_stats"]["blk.0.ffn_down.weight"]["energy_captured"] >= 0.999
    lh = read_header(str(lora_g))
    assert lh["kv"].get("general.architecture") == "llama"
    assert any(t["name"] == "blk.0.ffn_down.weight.lora_a" for t in lh["tensors"])

    # Verify non-llama architecture (qwen4exp) propagates into extracted .lora.gguf
    q4_b = tmp_path / "q4_b.gguf"
    q4_p = tmp_path / "q4_p.gguf"
    q4_l = tmp_path / "q4.lora.gguf"
    q4_kvs = [("general.architecture", 8, _pstr("qwen4exp"))]
    q4_hdr = bytearray(b"GGUF") + struct.pack("<IQQ", 3, 1, len(q4_kvs))
    for k, vt, pl in q4_kvs:
        q4_hdr += _pstr(k) + struct.pack("<I", vt) + pl
    q4_hdr += _pstr("blk.0.attn_output.weight") + struct.pack("<IQQIQ", 2, 16, 12, 0, 0)
    q4_hdr += b"\x00" * ((-len(q4_hdr)) % 32)
    q4_b.write_bytes(bytes(q4_hdr) + w.tobytes(order="C"))
    orthogonalize_gguf_tensors(str(q4_b), str(q4_p), [1.0] + [0.0] * 15, alpha=1.0, chunk_rows=4)
    extract_lora_from_gguf_diff(str(q4_b), str(q4_p), str(q4_l), rank=2, dtype="f16")
    assert read_header(str(q4_l))["kv"].get("general.architecture") == "qwen4exp"


@pytest.mark.asyncio
async def test_telelab_stacks_multi_format_and_tray_dedup(tmp_path, monkeypatch):
    """Verify multi-format TeleLab Stacks (LoRA + ControlVector + Patched GGUF), API, argv, and non-duplicated Tray UI."""
    import json
    import struct
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    import config as app_config
    import process
    from llamacpp import argv as llama_argv
    from llamacpp import config as llama_cfg
    from llamacpp import telelab_catalog
    from llamacpp.gguf_info import read_header
    from proxy import api_lab
    from tools.gguf_patch_export import export_ablation_lora, export_control_vector

    def _pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    # Build a tiny valid base model GGUF
    base_g = tmp_path / "base.gguf"
    kvs = [("general.architecture", 8, _pstr("qwen4exp")), ("qwen4exp.block_count", 4, struct.pack("<I", 4))]
    hdr = bytearray(b"GGUF") + struct.pack("<IQQ", 3, 1, len(kvs))
    for k, vt, pl in kvs:
        hdr += _pstr(k) + struct.pack("<I", vt) + pl
    hdr += _pstr("blk.0.ffn_down.weight") + struct.pack("<IQQIQ", 2, 8, 6, 0, 0)
    hdr += b"\x00" * ((-len(hdr)) % 32)
    weights = (b"\x00\x00\x80\x3f" * (8 * 6))
    base_g.write_bytes(bytes(hdr) + weights)

    exports_dir = tmp_path / "exports"
    exports_dir.mkdir()
    lora1 = exports_dir / "steer1.lora.gguf"
    lora2 = exports_dir / "steer2.lora.gguf"
    cvec1 = exports_dir / "refusal.cvec.gguf"
    patched_g = exports_dir / "base-tuned.gguf"
    patched_g.write_bytes(base_g.read_bytes())

    dvec = [1.0] + [0.0] * 7
    export_ablation_lora(str(base_g), str(lora1), dvec, alpha=0.8)
    export_ablation_lora(str(base_g), str(lora2), dvec, alpha=0.5)
    cv_meta = export_control_vector(str(base_g), str(cvec1), dvec, layer_range=(1, 2), alpha=0.9)
    assert cv_meta["format"] == "cvec_gguf"
    assert cv_meta["layers"] == [1, 2]
    cv_hdr = read_header(str(cvec1))
    assert cv_hdr["kv"]["general.architecture"] == "controlvector"
    assert cv_hdr["kv"]["controlvector.model_hint"] == "qwen4exp"

    assert telelab_catalog.classify_gguf(lora1) == "lora"
    assert telelab_catalog.classify_gguf(cvec1) == "cvec"
    assert telelab_catalog.classify_gguf(patched_g) == "gguf"

    # Point settings.json and exports dir into tmp_path cleanly
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({
        "paths": {"store_path": str(tmp_path / "data"), "logs_dir": str(tmp_path / "logs")},
        "llamacpp": {
            "binary": str(tmp_path / "llama-server.exe"),
            "default_model": "qtest",
            "models": {
                "qtest": {
                    "path": str(base_g),
                    "ctx_size": 4096,
                    "moe_hybrid": True,
                    "moe_hybrid_dedup": True,
                }
            },
        }
    }), encoding="utf-8")
    monkeypatch.setattr(app_config, "_raw", dict(app_config._raw))
    monkeypatch.setattr(app_config, "_SETTINGS_PATH", settings_path)
    monkeypatch.setattr(telelab_catalog, "export_dir", lambda: exports_dir)
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(Path(p)) if Path(p).is_absolute() else str(tmp_path / p))
    app_config.reload()

    # Save mixed stack (Patched GGUF + 2 scaled LoRAs + scaled ControlVector + Skip-Layer range)
    saved = telelab_catalog.save_stack(
        "stack_a",
        description="Uncensored + steering",
        path_override="base-tuned.gguf",
        adapters=[["steer1.lora.gguf", 0.75], ["steer2.lora.gguf", 0.4]],
        control_vectors=[["refusal.cvec.gguf", 1.25]],
        control_vector_layer_range="1 2",
        layer_drop_range="1..2",
        model="qtest",
    )
    assert saved["id"] == "stack_a"
    assert saved["layer_drop_range"] == "1-2"

    choices = dict(telelab_catalog.list_tray_choices())
    assert "Stack: stack_a (2 LoRAs, 1 CVec, Skip 1-2, GGUF)" in choices
    assert "export:refusal.cvec.gguf" in choices.values()
    assert "export:steer1.lora.gguf" in choices.values()
    assert "export:base-tuned.gguf" in choices.values()

    # Assign via API and confirm argv + legacy key cleanup + single-source behavior
    app = web.Application()
    api_lab.register_routes(app)
    monkeypatch.setattr(api_lab, "_export_dir", lambda: exports_dir)

    async with TestClient(TestServer(app)) as cli:
        r_list = await cli.get("/api/lab/stacks")
        assert r_list.status == 200
        d_list = await r_list.json()
        assert "stack_a" in d_list["stacks"]

        # Reject passing a LoRA or ControlVector GGUF as a standalone base model
        r_bad = await cli.post("/api/lab/model/load", json={"model_path": str(cvec1), "mode": "ram"})
        assert r_bad.status == 400
        assert "CVEC" in (await r_bad.json())["error"]

        r_cvec = await cli.post("/api/lab/gguf/export-cvec", json={
            "model": "qtest",
            "direction": dvec,
            "layer_range": "0 2",
            "alpha": 0.6,
            "dst": str(exports_dir / "api.cvec.gguf"),
        })
        assert r_cvec.status == 200
        assert (await r_cvec.json())["format"] == "cvec_gguf"

        r_assign = await cli.post("/api/lab/stacks/assign", json={"model": "qtest", "telelab_stack": "stack_a"})
        assert r_assign.status == 200
        assert (await r_assign.json())["telelab_stack"] == "stack_a"

    spawn_env = llama_cfg.spawn_env("qtest")
    assert spawn_env is not None and spawn_env.get("LLAMA_PRUNE_LAYERS") == "1-2"

    built_argv = llama_argv.build_argv("qtest")
    assert "--model" in built_argv and built_argv[built_argv.index("--model") + 1] == str(patched_g)
    assert "--lora" in built_argv
    lora_val = built_argv[built_argv.index("--lora") + 1]
    assert str(lora1) in lora_val and str(lora2) in lora_val and "," in lora_val
    assert "--moe-hybrid-dedup" not in built_argv
    assert "--control-vector-scaled" in built_argv
    assert built_argv[built_argv.index("--control-vector-scaled") + 1] == f"{cvec1}:1.25"
    assert "--control-vector-layer-range" in built_argv
    lr_idx = built_argv.index("--control-vector-layer-range")
    assert built_argv[lr_idx + 1:lr_idx + 3] == ["1", "2"]

    # Post-ready LoRA scaler sends exact per-adapter scales for stack_a
    posted = []
    class _FakeResp:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
    class _FakeSess:
        def post(self, url, json=None, timeout=None):
            posted.append((url, json))
            return _FakeResp()
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(process.aiohttp, "ClientSession", lambda: _FakeSess())
    sup = process.LlamaSupervisor()
    await sup._apply_lora_scales_post_ready("qtest", None)
    assert posted and posted[0][1] == [{"id": 0, "scale": 0.75}, {"id": 1, "scale": 0.4}]
    await sup.stop()

    # Tray section has ONLY telelab_stack selector and no duplicated lora_scale / control_vector_scaled inputs
    qt_src = (Path(__file__).resolve().parents[1] / "tray" / "qt_sections.py").read_text(encoding="utf-8")
    assert "telelab_stack" in qt_src
    assert '_number_row(f"{p}.lora_scale"' not in qt_src
    assert '_line_row(f"{p}.control_vector"' not in qt_src
    assert '_line_row(f"{p}.control_vector_scaled"' not in qt_src



