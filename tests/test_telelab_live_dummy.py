"""Live end-to-end TeleLab test against the real patched llama-server.exe binary
using a tiny synthetic 2-layer LLaMA F32 GGUF loaded strictly in CPU RAM (`mode="ram"`).

Verifies all live TeleLab features (placement load/unload, tensor list, stats,
slice read, scale + nullspace edits, activation probing, ablate-batch,
ablate-pipeline, layer mask, routing trace, damage-map paired probe, GGUF export,
diff, offline GGUF orthogonalization, undo, restore, timeline, LoRA GET) with
ZERO GPU VRAM usage (--device none -ngl 0 --no-kv-offload).
"""
from __future__ import annotations

import socket
import struct
from pathlib import Path

import numpy as np
import pytest


_LLAMA_BIN = Path(__file__).resolve().parents[1] / "llama" / "llama-server.exe"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_tiny_llama_gguf(path: Path) -> None:
    """Create a valid tiny 2-layer LLaMA F32 GGUF (~400 KB) with deterministic weights + 1 super-weight spike."""
    rng = np.random.default_rng(7)
    n_embd = 64
    n_ff = 128
    n_head = 4
    n_head_kv = 2
    head_dim = n_embd // n_head  # 16
    kv_dim = n_head_kv * head_dim  # 32

    tokens = ["<unk>", "<s>", "</s>"] + [f"<0x{b:02X}>" for b in range(256)] + ["hi", "no", "yes", "hello", "world", "ok"]
    n_vocab = len(tokens)
    scores = [0.0] * n_vocab
    tok_types = [2, 3, 3] + [6] * 256 + [1] * (n_vocab - 259)

    def _pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    # GGUF types: uint32=4, int32=5, float32=6, string=8, array=9
    kv_items: list[tuple[str, int, bytes]] = []

    def add_u32(k: str, v: int) -> None:
        kv_items.append((k, 4, struct.pack("<I", v)))

    def add_f32(k: str, v: float) -> None:
        kv_items.append((k, 6, struct.pack("<f", v)))

    def add_str(k: str, v: str) -> None:
        kv_items.append((k, 8, _pstr(v)))

    def add_str_arr(k: str, vals: list[str]) -> None:
        body = struct.pack("<IQ", 8, len(vals)) + b"".join(_pstr(v) for v in vals)
        kv_items.append((k, 9, body))

    def add_f32_arr(k: str, vals: list[float]) -> None:
        body = struct.pack("<IQ", 6, len(vals)) + struct.pack(f"<{len(vals)}f", *vals)
        kv_items.append((k, 9, body))

    def add_i32_arr(k: str, vals: list[int]) -> None:
        body = struct.pack("<IQ", 5, len(vals)) + struct.pack(f"<{len(vals)}i", *vals)
        kv_items.append((k, 9, body))

    align = 32
    add_str("general.architecture", "llama")
    add_str("general.name", "telelab-dummy-tiny")
    add_u32("general.alignment", align)
    add_u32("llama.context_length", 256)
    add_u32("llama.embedding_length", n_embd)
    add_u32("llama.block_count", 2)
    add_u32("llama.feed_forward_length", n_ff)
    add_u32("llama.attention.head_count", n_head)
    add_u32("llama.attention.head_count_kv", n_head_kv)
    add_u32("llama.rope.dimension_count", head_dim)
    add_f32("llama.attention.layer_norm_rms_epsilon", 1e-5)
    add_u32("llama.vocab_size", n_vocab)

    add_str("tokenizer.ggml.model", "llama")
    add_u32("tokenizer.ggml.bos_token_id", 1)
    add_u32("tokenizer.ggml.eos_token_id", 2)
    add_u32("tokenizer.ggml.unknown_token_id", 0)
    add_u32("tokenizer.ggml.padding_token_id", 0)
    add_str_arr("tokenizer.ggml.tokens", tokens)
    add_f32_arr("tokenizer.ggml.scores", scores)
    add_i32_arr("tokenizer.ggml.token_type", tok_types)

    def make_w(shape_ggml: tuple[int, ...], std: float = 0.05) -> np.ndarray:
        # GGUF ne[0] is fastest-varying (width); numpy C-order reverses dimensions.
        np_shape = tuple(reversed(shape_ggml))
        return rng.normal(0.0, std, size=np_shape).astype("<f4")

    tensors: list[tuple[str, tuple[int, ...], np.ndarray]] = [
        ("token_embd.weight", (n_embd, n_vocab), make_w((n_embd, n_vocab))),
    ]
    for i in range(2):
        ffn_down = make_w((n_ff, n_embd))
        if i == 0:
            ffn_down[0, 3] = 18.0  # super-weight spike for TeleLab detection
        tensors.extend([
            (f"blk.{i}.attn_norm.weight", (n_embd,), np.ones((n_embd,), dtype="<f4")),
            (f"blk.{i}.attn_q.weight", (n_embd, n_embd), make_w((n_embd, n_embd))),
            (f"blk.{i}.attn_k.weight", (n_embd, kv_dim), make_w((n_embd, kv_dim))),
            (f"blk.{i}.attn_v.weight", (n_embd, kv_dim), make_w((n_embd, kv_dim))),
            (f"blk.{i}.attn_output.weight", (n_embd, n_embd), make_w((n_embd, n_embd))),
            (f"blk.{i}.ffn_norm.weight", (n_embd,), np.ones((n_embd,), dtype="<f4")),
            (f"blk.{i}.ffn_gate.weight", (n_embd, n_ff), make_w((n_embd, n_ff))),
            (f"blk.{i}.ffn_up.weight", (n_embd, n_ff), make_w((n_embd, n_ff))),
            (f"blk.{i}.ffn_down.weight", (n_ff, n_embd), ffn_down),
        ])
    tensors.extend([
        ("output_norm.weight", (n_embd,), np.ones((n_embd,), dtype="<f4")),
        ("output.weight", (n_embd, n_vocab), make_w((n_embd, n_vocab))),
    ])

    hdr = bytearray(b"GGUF")
    hdr += struct.pack("<I", 3)
    hdr += struct.pack("<Q", len(tensors))
    hdr += struct.pack("<Q", len(kv_items))
    for k, vtype, payload in kv_items:
        hdr += _pstr(k) + struct.pack("<I", vtype) + payload

    # Write tensor infos with offsets relative to start of data section (aligned to 32)
    rel_offset = 0
    data_chunks: list[bytes] = []
    for name, ne, arr in tensors:
        hdr += _pstr(name)
        hdr += struct.pack("<I", len(ne))
        for d in ne:
            hdr += struct.pack("<Q", d)
        hdr += struct.pack("<I", 0)  # GGML_TYPE_F32
        hdr += struct.pack("<Q", rel_offset)
        raw = arr.tobytes(order="C")
        pad = (-len(raw)) % align
        data_chunks.append(raw + b"\x00" * pad)
        rel_offset += len(raw) + pad

    hdr_pad = (-len(hdr)) % align
    path.write_bytes(bytes(hdr) + (b"\x00" * hdr_pad) + b"".join(data_chunks))


def _write_tiny_lora_gguf(path: Path) -> None:
    """Create a valid tiny LLaMA LoRA adapter GGUF matching `_write_tiny_llama_gguf` (rank=4 on blk.0.ffn_down)."""
    rng = np.random.default_rng(13)
    align = 32

    def _pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    kv_items: list[tuple[str, int, bytes]] = [
        ("general.architecture", 8, _pstr("llama")),
        ("general.type", 8, _pstr("adapter")),
        ("general.alignment", 4, struct.pack("<I", align)),
        ("adapter.type", 8, _pstr("lora")),
        ("adapter.lora.alpha", 6, struct.pack("<f", 8.0)),
    ]

    lora_a = rng.normal(0.0, 0.05, size=(4, 128)).astype("<f4")
    lora_b = rng.normal(0.0, 0.05, size=(64, 4)).astype("<f4")
    tensors = [
        ("blk.0.ffn_down.weight.lora_a", (128, 4), lora_a),
        ("blk.0.ffn_down.weight.lora_b", (4, 64), lora_b),
    ]

    hdr = bytearray(b"GGUF")
    hdr += struct.pack("<I", 3)
    hdr += struct.pack("<Q", len(tensors))
    hdr += struct.pack("<Q", len(kv_items))
    for k, vtype, payload in kv_items:
        hdr += _pstr(k) + struct.pack("<I", vtype) + payload

    rel_offset = 0
    data_chunks: list[bytes] = []
    for name, ne, arr in tensors:
        hdr += _pstr(name)
        hdr += struct.pack("<I", len(ne))
        for d in ne:
            hdr += struct.pack("<Q", d)
        hdr += struct.pack("<I", 0)
        hdr += struct.pack("<Q", rel_offset)
        raw = arr.tobytes(order="C")
        pad = (-len(raw)) % align
        data_chunks.append(raw + b"\x00" * pad)
        rel_offset += len(raw) + pad

    hdr_pad = (-len(hdr)) % align
    path.write_bytes(bytes(hdr) + (b"\x00" * hdr_pad) + b"".join(data_chunks))


@pytest.mark.asyncio
@pytest.mark.skipif(not _LLAMA_BIN.exists(), reason="llama/llama-server.exe not installed")
async def test_telelab_all_features_live_dummy_ram(monkeypatch, tmp_path):
    """Spawn real llama-server.exe in pure RAM mode (`--device none -ngl 0 --no-kv-offload`)
    using a <500 KB synthetic LLaMA GGUF and verify every live TeleLab feature end-to-end."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    import config as app_config
    import process
    from llamacpp import config as llama_cfg, vram
    from proxy import api_lab

    gguf_path = tmp_path / "tiny_dummy.gguf"
    _write_tiny_llama_gguf(gguf_path)
    port = _free_port()

    cfg_map = {
        "llamacpp.binary": str(_LLAMA_BIN),
        "llamacpp.host": "127.0.0.1",
        "llamacpp.port": port,
        "llamacpp.ready_timeout_sec": 30,
        "llamacpp.idle_unload_sec": 0,
        "llamacpp.watchdog_sec": 0,
        "llamacpp.vram_ceiling_mib": 0,
        "llamacpp.min_free_vram_mib": 0,
        "llamacpp.preflight_vram": False,
        "llamacpp.ram_floor": False,
        "llamacpp.threads": 2,
        "llamacpp.threads_batch": 2,
        "llamacpp.default_model": "dummy-tiny",
        "llamacpp.models": {
            "dummy-tiny": {
                "path": str(gguf_path),
                "ctx_size": 256,
                "parallel": 1,
                "warmup": False,
                "cache_ram": 0,
            }
        },
        "llamacpp": {
            "binary": str(_LLAMA_BIN),
            "host": "127.0.0.1",
            "port": port,
            "threads": 2,
            "threads_batch": 2,
        },
    }

    monkeypatch.setattr(app_config, "_settings_dir", lambda: tmp_path)
    monkeypatch.setattr(llama_cfg, "resolve_path", lambda p: str(tmp_path / p.lstrip("./")) if p.startswith("./") else str(p))
    monkeypatch.setattr(app_config, "get_nested", lambda key, default=None: cfg_map.get(key, default))

    sup = process.LlamaSupervisor()
    monkeypatch.setattr(process, "_SUPERVISOR", sup)

    async def _get_sup():
        return sup

    monkeypatch.setattr(process, "get_supervisor", _get_sup)

    app = web.Application()
    api_lab.register_routes(app)

    try:
        async with TestClient(TestServer(app)) as cli:
            # 1. Clean offline state before load
            r_off = await cli.get("/api/lab/lora")
            assert r_off.status == 200
            d_off = await r_off.json()
            assert d_off["server_alive"] is False
            assert "127.0.0.1" not in d_off["error"]

            # 2. Load tiny dummy GGUF strictly in RAM mode (0 VRAM)
            r_load = await cli.post("/api/lab/model/load", json={"model": "dummy-tiny", "mode": "ram"})
            assert r_load.status == 200, await r_load.text()
            d_load = await r_load.json()
            assert d_load["active_model"] == "dummy-tiny"
            assert d_load["placement_mode"] == "ram"
            assert d_load["server_alive"] is True

            # Verify zero GPU VRAM allocation by this child PID
            assert sup._proc is not None and sup.alive()
            pid_vram = vram.pid_vram_mib(sup._proc.pid)
            assert pid_vram in (None, 0)

            # 3. Status + Tensors + Super-weight Stats + Slice Read
            r_st = await cli.get("/api/lab/status")
            assert (await r_st.json())["placement_mode"] == "ram"

            r_ten = await cli.get("/api/lab/weights/tensors")
            assert r_ten.status == 200
            ten_data = await r_ten.json()
            names = {t["name"] for t in ten_data["tensors"]}
            assert "blk.0.ffn_down.weight" in names

            r_stats = await cli.get("/api/lab/weights/stats?t=blk.0.ffn_down.weight&block=0")
            assert r_stats.status == 200
            st_data = await r_stats.json()
            assert st_data["super_weight_risk"] is True

            r_read = await cli.get("/api/lab/weights/read?t=blk.0.ffn_down.weight&block=0&row=0&col=0&n=16")
            assert r_read.status == 200
            rd_before = (await r_read.json())["values"]
            assert pytest.approx(rd_before[3], abs=1e-3) == 18.0

            # 4. Single tensor live edit (scale + row_vector with nullspace) + undo
            r_ed = await cli.post("/api/lab/weights/edit", json={
                "t": "blk.0.ffn_down.weight",
                "op": "scale",
                "scope": "row",
                "row": 1,
                "value": 0.5,
                "hypothesis": "live ram dummy scale",
            })
            assert r_ed.status == 200, await r_ed.text()
            assert (await r_ed.json())["elements_changed"] == 128

            r_null = await cli.post("/api/lab/weights/edit", json={
                "t": "blk.0.ffn_down.weight",
                "op": "row_vector",
                "scope": "row",
                "row": 2,
                "vector_vals": [0.1] * 128,
                "nullspace_basis": [[1.0] + [0.0] * 127],
                "preserve_norm": True,
                "hypothesis": "live nullspace projection",
            })
            assert r_null.status == 200

            r_undo = await cli.post("/api/lab/weights/undo", json={})
            assert r_undo.status == 200

            # 5. Live inference-based Activation Probe + Ablate-Batch + Ablate-Pipeline + Layer Mask + Routing
            r_act = await cli.post("/api/lab/weights/activations", json={
                "prompts_pos": ["hi hello"],
                "prompts_neg": ["no"],
                "layer": -1,
            })
            assert r_act.status == 200
            act_data = await r_act.json()
            assert act_data["contrast_direction"] is True
            assert len(act_data["layers"]) == 2

            r_ab = await cli.post("/api/lab/weights/ablate-batch", json={
                "pattern": r"blk\.0\.ffn_down\.weight",
                "direction": [1.0] + [0.0] * 63,
                "alpha": 0.5,
                "preserve_norm": True,
                "hypothesis": "live rank-1 orth",
            })
            assert r_ab.status == 200
            assert (await r_ab.json())["tensors_edited"] == 1

            r_prof = await cli.post("/api/lab/weights/layer-profile", json={
                "prompts_pos": ["hi yes"],
                "prompts_neg": ["no"],
            })
            assert r_prof.status == 200
            prof_d = await r_prof.json()
            assert "recommended_layer" in prof_d and len(prof_d["layers"]) == 2

            r_pipe = await cli.post("/api/lab/weights/ablate-pipeline", json={
                "prompts_pos": ["hi yes"],
                "prompts_neg": ["no"],
                "alpha": 0.25,
                "preserve_norm": True,
                "projected": True,
                "export": True,
                "format": "lora",
                "hypothesis": "live projected contrast pipeline + tiny lora",
            })
            assert r_pipe.status == 200
            pipe_d = await r_pipe.json()
            assert pipe_d["ablation"]["tensors_edited"] >= 1
            assert pipe_d["projected"] is True
            assert pipe_d["export"]["format"] == "lora_gguf"
            assert Path(pipe_d["export"]["dst"]).stat().st_size < gguf_path.stat().st_size

            r_mask = await cli.post("/api/lab/weights/layer-mask", json={"start": 1, "end": 2})
            assert r_mask.status == 200
            assert (await r_mask.json())["prune_layer_start"] == 1

            r_rt = await cli.get("/api/lab/routing")
            assert r_rt.status == 200

            # 6. Damage Map paired probe (runs live completions before + after + auto-restores)
            r_dm = await cli.post("/api/lab/damage-map/run", json={
                "edit": {"t": "blk.0.ffn_down.weight", "op": "scale", "scope": "row", "row": 0, "value": 0.5},
                "max_tokens": 16,
                "probes": [{"id": "smoke", "prompt": "hi", "pattern": r".*"}],
            })
            assert r_dm.status == 200, await r_dm.text()
            assert (await r_dm.json())["summary"]["n"] == 1

            # 7. Export standalone edited GGUF + GGUF scan + GGUF diff + Offline ablate (full GGUF + tiny LoRA) + SVD extract
            # Ensure one edit is active for export
            r_ed2 = await cli.post("/api/lab/weights/edit", json={
                "t": "blk.1.ffn_down.weight",
                "op": "scale",
                "scope": "row",
                "row": 0,
                "value": 0.75,
            })
            assert r_ed2.status == 200

            r_exp = await cli.post("/api/lab/weights/export", json={"tensors": ["blk.1.ffn_down.weight"]})
            assert r_exp.status == 200
            exp_dst = Path((await r_exp.json())["dst"])
            assert exp_dst.exists()

            r_exp_lora = await cli.post("/api/lab/weights/export", json={"tensors": ["blk.1.ffn_down.weight"], "format": "lora", "rank": 2})
            assert r_exp_lora.status == 200
            exp_lora_d = await r_exp_lora.json()
            assert exp_lora_d["format"] == "lora_gguf" and Path(exp_lora_d["dst"]).exists()

            r_scan = await cli.post("/api/lab/gguf/scan", json={"path": str(gguf_path)})
            assert r_scan.status == 200

            r_diff = await cli.post("/api/lab/gguf/diff", json={"path_a": str(gguf_path), "path_b": str(exp_dst), "compare_data": True})
            assert r_diff.status == 200
            diff_data = await r_diff.json()
            assert any(c.get("tensor") == "blk.1.ffn_down.weight" for c in diff_data["diff"].get("data_changed", []))

            r_svd = await cli.post("/api/lab/gguf/extract-lora", json={"path_a": str(gguf_path), "path_b": str(exp_dst), "rank": 4})
            assert r_svd.status == 200
            svd_d = await r_svd.json()
            assert Path(svd_d["dst"]).exists()
            assert svd_d["tensor_stats"]["blk.1.ffn_down.weight"]["energy_captured"] > 0.99

            off_dst = tmp_path / "offline_orth.gguf"
            r_off_ab = await cli.post("/api/lab/gguf/offline-ablate", json={
                "path": str(gguf_path),
                "dst": str(off_dst),
                "direction": [1.0] + [0.0] * 63,
                "alpha": 1.0,
                "preserve_norm": True,
            })
            assert r_off_ab.status == 200
            assert off_dst.exists()

            off_lora_dst = tmp_path / "offline_orth.lora.gguf"
            r_off_lora = await cli.post("/api/lab/gguf/offline-ablate", json={
                "path": str(gguf_path),
                "dst": str(off_lora_dst),
                "direction": [1.0] + [0.0] * 63,
                "alpha": 1.0,
                "format": "lora",
            })
            assert r_off_lora.status == 200
            assert off_lora_dst.exists() and off_lora_dst.stat().st_size < off_dst.stat().st_size

            # 8. Quick probe + Estimate API + File browser + Offline GGUF files + Multi-LoRA Hot-Scale
            r_browse = await cli.get(f"/api/lab/fs/browse?path={tmp_path}")
            assert r_browse.status == 200
            br_d = await r_browse.json()
            assert any(f["name"] == "offline_orth.lora.gguf" for f in br_d["files"])

            r_probe = await cli.post("/api/lab/chat", json={"prompt": "hi", "max_tokens": 8, "temperature": 0.0, "seed": 42})
            assert r_probe.status == 200
            assert (await r_probe.json())["success"] is True

            r_est_ram = await cli.get("/api/lab/estimate?model=dummy-tiny&mode=ram&op=tweak")
            assert r_est_ram.status == 200
            d_est_ram = await r_est_ram.json()
            assert d_est_ram["vram_mib"] == 0 and d_est_ram["ram_mib"] > 0

            r_est_off = await cli.get("/api/lab/estimate?model=dummy-tiny&mode=ram&op=offline_lora")
            assert r_est_off.status == 200
            d_est_off = await r_est_off.json()
            assert d_est_off["vram_mib"] == 0 and d_est_off["op_extra_ram_mib"] <= 32

            r_files = await cli.get("/api/lab/gguf/files")
            assert r_files.status == 200
            assert any(str(exp_dst) == x["path"] for x in (await r_files.json())["exports"])

            r_rst = await cli.post("/api/lab/weights/restore", json={})
            assert r_rst.status == 200

            # Reload ad-hoc offline-ablated GGUF + MULTIPLE .lora.gguf adapters strictly in RAM mode!
            lora_path = tmp_path / "dummy.lora.gguf"
            _write_tiny_lora_gguf(lora_path)
            r_adhoc = await cli.post("/api/lab/model/load", json={
                "model_path": str(off_dst),
                "lora": f"{lora_path}, {off_lora_dst}",
                "lora_scales": [0.4, 0.8],
                "mode": "ram",
                "ctx_size": 256,
            })
            assert r_adhoc.status == 200, await r_adhoc.text()
            d_adhoc = await r_adhoc.json()
            assert d_adhoc["active_model_path"] == str(off_dst)
            assert d_adhoc["placement_mode"] == "ram"
            assert vram.pid_vram_mib(sup._proc.pid) in (None, 0)

            r_lora_real = await cli.get("/api/lab/lora")
            assert r_lora_real.status == 200
            d_lr = await r_lora_real.json()
            assert d_lr["server_alive"] is True
            assert len(d_lr["adapters"]) == 2

            r_lora_upd = await cli.post("/api/lab/lora", json=[
                {"id": d_lr["adapters"][0]["id"], "scale": 0.75},
                {"id": d_lr["adapters"][1]["id"], "scale": 0.25},
            ])
            assert r_lora_upd.status == 200
            assert (await r_lora_upd.json())["adapters"][1]["scale"] == pytest.approx(0.25)

            r_tl = await cli.get("/api/lab/weights/timeline")
            assert r_tl.status == 200
            assert len((await r_tl.json())["journal"]) >= 5

            r_un = await cli.post("/api/lab/model/unload", json={})
            assert r_un.status == 200
            assert (await r_un.json())["server_alive"] is False
            assert not sup.alive()
    finally:
        await sup.close()
