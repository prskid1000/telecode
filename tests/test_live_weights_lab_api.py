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
