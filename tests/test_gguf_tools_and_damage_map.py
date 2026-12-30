from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest

from tools.damage_map import DEFAULT_PROBES, exact_mcnemar_p, run_probe_suite, score_probe_results
from tools.gguf_diff import diff_ggufs
from tools.gguf_patch_export import export_patched_gguf, orthogonalize_gguf_tensors
from tools.moe_scanner import scan_gguf


def _build_synthetic_gguf(path: Path, tensors: list[tuple[str, list[int], int, bytes]], kv_extra: dict | None = None) -> None:
    kv = {"general.architecture": "qwen3moe", "qwen3moe.expert_count": 4, "general.alignment": 32}
    if kv_extra:
        kv.update(kv_extra)

    def pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    hdr = bytearray(b"GGUF")
    hdr += struct.pack("<I", 3)
    hdr += struct.pack("<Q", len(tensors))
    hdr += struct.pack("<Q", len(kv))
    for k, v in kv.items():
        hdr += pstr(k)
        if isinstance(v, str):
            hdr += struct.pack("<I", 8) + pstr(v)
        else:
            hdr += struct.pack("<I", 4) + struct.pack("<i", int(v))

    off = 0
    for name, dims, ttype, raw in tensors:
        hdr += pstr(name)
        hdr += struct.pack("<I", len(dims))
        for d in dims:
            hdr += struct.pack("<Q", d)
        hdr += struct.pack("<I", ttype)
        hdr += struct.pack("<Q", off)
        off += len(raw)

    pad = (-len(hdr)) % 32
    hdr += b"\x00" * pad
    with open(path, "wb") as f:
        f.write(hdr)
        for _, _, _, raw in tensors:
            f.write(raw)


def test_moe_scanner_dead_expert_and_super_weight(tmp_path: Path):
    # 4 experts, 256 F32 weights each:
    # expert 0: normal (~0.1), expert 1: dead (~0.0), expert 2: normal, expert 3: super-weight spike
    rng = np.random.default_rng(7)
    exps = rng.normal(0.0, 0.1, size=(4, 256)).astype("<f4")
    exps[1, :] = 0.0001  # dead expert
    exps[3, 17] = 12.5   # super weight outlier ratio >> 10x

    down = rng.normal(0.0, 0.05, size=512).astype("<f4")
    down[5] = 8.0        # Super weight candidate in blk.2.ffn_down

    p = tmp_path / "moe_test.gguf"
    _build_synthetic_gguf(
        p,
        [
            ("blk.2.ffn_down_exps.weight", [16, 16, 4], 0, exps.tobytes()),
            ("blk.2.ffn_down.weight", [32, 16], 0, down.tobytes()),
        ],
    )

    rep = scan_gguf(str(p), top_n=10)
    assert rep["expert_count"] == 4
    assert any(d["expert"] == 1 for d in rep["dead_experts"])
    assert any("ffn_down" in o["tensor"] for o in rep["super_weight_outliers"])
    assert len(rep["top_bit_sensitive"]) >= 2


def test_gguf_surgical_export_and_diff(tmp_path: Path):
    t1 = np.ones(64, dtype="<f4")
    t2 = np.full(64, 2.0, dtype="<f4")
    src = tmp_path / "src.gguf"
    dst = tmp_path / "dst.gguf"
    _build_synthetic_gguf(
        src,
        [
            ("blk.0.ffn_down.weight", [8, 8], 0, t1.tobytes()),
            ("blk.1.ffn_down.weight", [8, 8], 0, t2.tobytes()),
        ],
    )

    patched_t2 = np.full(64, 3.0, dtype="<f4").tobytes()
    exp = export_patched_gguf(str(src), str(dst), {"blk.1.ffn_down.weight": patched_t2})
    assert Path(exp["dst"]).exists()

    diff = diff_ggufs(str(src), str(dst), compare_data=True)
    assert diff["identical_data_count"] == 1
    assert len(diff["data_changed"]) == 1
    assert diff["data_changed"][0]["tensor"] == "blk.1.ffn_down.weight"
    assert diff["data_changed"][0]["sample_delta_l2"] == pytest.approx(8.0, rel=1e-3)

    # Vectorized offline rank-1 orthogonalization (F32 + Q4_K + Q6_K)
    dst_orth = tmp_path / "dst_orth.gguf"
    direction = [1.0] + [0.0] * 7
    orth = orthogonalize_gguf_tensors(str(src), str(dst_orth), direction, alpha=1.0, preserve_norm=False)
    assert len(orth["patched_tensors"]) == 2
    diff_orth = diff_ggufs(str(src), str(dst_orth), compare_data=True)
    assert len(diff_orth["data_changed"]) == 2

    # Q4_K & Q6_K codec roundtrip + rank-1 orthogonalization
    from tools.gguf_patch_export import _dequantize_q4_k, _quantize_q4_k, _dequantize_q6_k, _quantize_q6_k
    rng_k = np.random.default_rng(11)
    mat_k = rng_k.normal(0.0, 0.5, size=(4, 256)).astype(np.float32)
    q4_bytes = _quantize_q4_k(mat_k)
    assert len(q4_bytes) == 4 * 144
    rec4 = _dequantize_q4_k(q4_bytes, 4, 256)
    assert float(np.mean(np.abs(rec4 - mat_k))) < 0.08

    q6_bytes = _quantize_q6_k(mat_k)
    assert len(q6_bytes) == 4 * 210
    rec6 = _dequantize_q6_k(q6_bytes, 4, 256)
    assert float(np.mean(np.abs(rec6 - mat_k))) < 0.02

    k_src = tmp_path / "k_quant.gguf"
    k_dst = tmp_path / "k_quant_orth.gguf"
    _build_synthetic_gguf(k_src, [
        ("blk.0.attn_output.weight", [256, 4], 12, q4_bytes),
        ("blk.1.ffn_down.weight", [256, 4], 14, q6_bytes),
    ])
    res_k = orthogonalize_gguf_tensors(str(k_src), str(k_dst), [1.0] + [0.0] * 255, alpha=1.0, preserve_norm=True)
    assert len(res_k["patched_tensors"]) == 2

    # 3D MoE expert stack (`dims=[in_dim, out_dim, n_experts]`) + hybrid SSM (`ssm_out`) generic matching
    moe_src = tmp_path / "moe_3d.gguf"
    moe_dst = tmp_path / "moe_3d_orth.gguf"
    # 3 experts, each [out_dim=4, in_dim=8]; direction matches out_dim=4 (column projection per expert slice)
    exps = np.random.default_rng(77).normal(0.0, 1.0, size=(3, 4, 8)).astype("<f4")
    exps[:, 0, :] += 2.0  # strong bias along axis-0 of out_dim
    ssm = np.ones((8, 4), dtype="<f4")
    _build_synthetic_gguf(moe_src, [
        ("blk.0.ffn_down_exps.weight", [8, 4, 3], 0, exps.tobytes()),
        ("blk.0.ssm_out.weight", [4, 8], 0, ssm.tobytes()),
    ])
    res_moe = orthogonalize_gguf_tensors(str(moe_src), str(moe_dst), [1.0, 0.0, 0.0, 0.0], alpha=1.0, preserve_norm=False)
    assert sorted(res_moe["patched_tensors"]) == ["blk.0.ffn_down_exps.weight", "blk.0.ssm_out.weight"]


def test_damage_map_mcnemar_and_suite():
    assert exact_mcnemar_p(0, 0) == 1.0
    assert exact_mcnemar_p(7, 0) < 0.02

    res = score_probe_results(
        [False] * 8,
        [True] * 7 + [False],
        control_after=[False] * 7 + [True],
    )
    assert res["verdict"] == "SIGNIFICANT_GAIN"
    assert res["control"]["target_minus_control_delta"] > 0.5


@pytest.mark.asyncio
async def test_damage_map_enforces_temp0_and_fixed_seed():
    seen = []

    async def fake_infer(prompt: str, seed: int, temp: float) -> str:
        seen.append((seed, temp))
        if "37 * 43" in prompt:
            return "1591"
        return "ok"

    out = await run_probe_suite(fake_infer, probes=DEFAULT_PROBES[:2], seed=99)
    assert len(out) == 2
    assert seen == [(99, 0.0), (99, 0.0)]
    assert out[0].passed is True
