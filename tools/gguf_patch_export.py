"""Surgical GGUF tensor patch exporter — zero re-quantization of untouched weights.

Given a source `.gguf` file and one or more modified tensor byte payloads `{tensor_name: raw_bytes}`,
writes a new `.gguf` where every unmodified tensor is copied verbatim from disk and only the
patched tensor payload(s) are replaced (exact byte length, dtype, and shape match enforced).
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import re
import struct
import sys
from pathlib import Path
from typing import Any

import numpy as np

from llamacpp.gguf_info import GGML_TYPES, _tensor_bytes, read_header


_SHARD_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})(\.gguf)$", re.IGNORECASE)


def list_gguf_shards(path: str) -> list[str]:
    """Return all shard paths belonging to a split GGUF, or `[path]` for single-file models."""
    p = Path(path)
    m = _SHARD_RE.match(p.name)
    if not m:
        return [str(p)]
    prefix, _, total_s, ext = m.groups()
    total = int(total_s)
    out = []
    for idx in range(1, total + 1):
        cand = p.parent / f"{prefix}-{idx:05d}-of-{total:05d}{ext}"
        if cand.exists():
            out.append(str(cand))
    return out or [str(p)]


def gguf_total_bytes(path: str) -> int:
    total = 0
    for shard in list_gguf_shards(path):
        try:
            total += Path(shard).stat().st_size
        except OSError:
            pass
    return total


def _dequantize_q4_k(raw: bytes, rows: int, width: int) -> np.ndarray:
    n_blk = rows * (width // 256)
    buf = np.frombuffer(raw, dtype=np.uint8).reshape(n_blk, 144)
    d = np.nan_to_num(buf[:, 0:2].view("<f2").reshape(n_blk, 1).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    dmin = np.nan_to_num(buf[:, 2:4].view("<f2").reshape(n_blk, 1).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    sc_bytes = buf[:, 4:16]
    qs = buf[:, 16:144]

    sc = np.empty((n_blk, 8), dtype=np.float32)
    mn = np.empty((n_blk, 8), dtype=np.float32)
    sc[:, 0:4] = sc_bytes[:, 0:4] & 63
    mn[:, 0:4] = sc_bytes[:, 4:8] & 63
    sc[:, 4:8] = (sc_bytes[:, 8:12] & 0x0F) | ((sc_bytes[:, 0:4] >> 6) << 4)
    mn[:, 4:8] = (sc_bytes[:, 8:12] >> 4) | ((sc_bytes[:, 4:8] >> 6) << 4)

    out = np.empty((n_blk, 256), dtype=np.float32)
    for grp in range(4):
        q = qs[:, grp * 32:(grp + 1) * 32]
        d1 = d * sc[:, 2 * grp:2 * grp + 1]
        m1 = dmin * mn[:, 2 * grp:2 * grp + 1]
        d2 = d * sc[:, 2 * grp + 1:2 * grp + 2]
        m2 = dmin * mn[:, 2 * grp + 1:2 * grp + 2]
        out[:, grp * 64:grp * 64 + 32] = d1 * (q & 0x0F).astype(np.float32) - m1
        out[:, grp * 64 + 32:(grp + 1) * 64] = d2 * ((q >> 4) & 0x0F).astype(np.float32) - m2
    return out.reshape(rows, width)


def _quantize_q4_k_once(sub: np.ndarray, scale_gain: float = 1.0) -> tuple[bytes, np.ndarray]:
    n_blk = sub.shape[0]
    s_min = np.minimum(0.0, np.min(sub, axis=2))
    s_max = np.max(sub, axis=2)
    scales = np.maximum(0.0, (s_max - s_min) / 15.0) * scale_gain
    mins = -s_min

    max_s = np.maximum(np.max(scales, axis=1, keepdims=True), 1e-12)
    max_m = np.maximum(np.max(mins, axis=1, keepdims=True), 1e-12)
    d = (max_s / 63.0).astype("<f2")
    dmin = (max_m / 63.0).astype("<f2")
    d_f = np.maximum(d.astype(np.float32), 1e-12)
    dm_f = np.maximum(dmin.astype(np.float32), 1e-12)

    ls = np.clip(np.round(scales / d_f), 0, 63).astype(np.uint8)
    lm = np.clip(np.round(mins / dm_f), 0, 63).astype(np.uint8)
    eff_d = d_f * ls.astype(np.float32)
    eff_m = dm_f * lm.astype(np.float32)
    inv_d = np.where(eff_d > 0, 1.0 / eff_d, 0.0)[:, :, None]
    q_nib = np.clip(np.round((sub + eff_m[:, :, None]) * inv_d), 0, 15).astype(np.uint8)

    out = np.empty((n_blk, 144), dtype=np.uint8)
    out[:, 0:2] = d.view(np.uint8)
    out[:, 2:4] = dmin.view(np.uint8)
    out[:, 4:8] = (ls[:, 0:4] & 63) | ((ls[:, 4:8] >> 4) << 6)
    out[:, 8:12] = (lm[:, 0:4] & 63) | ((lm[:, 4:8] >> 4) << 6)
    out[:, 12:16] = (ls[:, 4:8] & 0x0F) | ((lm[:, 4:8] & 0x0F) << 4)
    for grp in range(4):
        out[:, 16 + grp * 32:16 + (grp + 1) * 32] = q_nib[:, 2 * grp, :] | (q_nib[:, 2 * grp + 1, :] << 4)
    recon = eff_d[:, :, None] * q_nib.astype(np.float32) - eff_m[:, :, None]
    return out.tobytes(), recon


def _quantize_q4_k(mat: np.ndarray, *, precision: str = "fast") -> bytes:
    n_blk = mat.size // 256
    sub = mat.reshape(n_blk, 8, 32).astype(np.float32)
    raw, recon = _quantize_q4_k_once(sub, 1.0)
    if precision != "refined":
        return raw
    best_arr = np.frombuffer(raw, dtype=np.uint8).reshape(n_blk, 144).copy()
    best_err = np.mean((sub - recon) ** 2, axis=(1, 2))
    for gain in (0.94, 0.97, 1.03, 1.06):
        cand_raw, cand_recon = _quantize_q4_k_once(sub, gain)
        cand_err = np.mean((sub - cand_recon) ** 2, axis=(1, 2))
        better = cand_err < best_err
        if np.any(better):
            best_arr[better] = np.frombuffer(cand_raw, dtype=np.uint8).reshape(n_blk, 144)[better]
            best_err[better] = cand_err[better]
    return best_arr.tobytes()


def _dequantize_q6_k(raw: bytes, rows: int, width: int) -> np.ndarray:
    n_blk = rows * (width // 256)
    buf = np.frombuffer(raw, dtype=np.uint8).reshape(n_blk, 210)
    ql = buf[:, 0:128]
    qh = buf[:, 128:192]
    sc = buf[:, 192:208].view(np.int8).astype(np.float32)
    d = np.nan_to_num(buf[:, 208:210].view("<f2").reshape(n_blk, 1).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)

    out = np.empty((n_blk, 256), dtype=np.float32)
    for n_idx in range(2):
        ql_h = ql[:, n_idx * 64:(n_idx + 1) * 64]
        qh_h = qh[:, n_idx * 32:(n_idx + 1) * 32]
        sc_h = sc[:, n_idx * 8:(n_idx + 1) * 8]
        q1 = ((ql_h[:, 0:32] & 0x0F) | (((qh_h >> 0) & 3) << 4)).astype(np.int16) - 32
        q2 = ((ql_h[:, 32:64] & 0x0F) | (((qh_h >> 2) & 3) << 4)).astype(np.int16) - 32
        q3 = ((ql_h[:, 0:32] >> 4) | (((qh_h >> 4) & 3) << 4)).astype(np.int16) - 32
        q4 = ((ql_h[:, 32:64] >> 4) | (((qh_h >> 6) & 3) << 4)).astype(np.int16) - 32

        s0 = np.repeat(sc_h[:, 0:2], 16, axis=1)
        s2 = np.repeat(sc_h[:, 2:4], 16, axis=1)
        s4 = np.repeat(sc_h[:, 4:6], 16, axis=1)
        s6 = np.repeat(sc_h[:, 6:8], 16, axis=1)
        base = n_idx * 128
        out[:, base + 0:base + 32] = d * s0 * q1
        out[:, base + 32:base + 64] = d * s2 * q2
        out[:, base + 64:base + 96] = d * s4 * q3
        out[:, base + 96:base + 128] = d * s6 * q4
    return out.reshape(rows, width)


def _quantize_q6_k_once(sub: np.ndarray, scale_gain: float = 1.0) -> tuple[bytes, np.ndarray]:
    n_blk = sub.shape[0]
    abs_m = np.max(np.abs(sub), axis=2)
    raw_sc = (abs_m / 31.0) * scale_gain
    max_sc = np.maximum(np.max(raw_sc, axis=1, keepdims=True), 1e-12)
    d = (max_sc / 127.0).astype("<f2")
    d_f = np.maximum(d.astype(np.float32), 1e-12)
    sc = np.clip(np.round(raw_sc / d_f), -127, 127).astype(np.int8)
    eff_d = d_f * sc.astype(np.float32)
    inv_d = np.where(eff_d != 0, 1.0 / eff_d, 0.0)[:, :, None]
    q_s = np.clip(np.round(sub * inv_d), -32, 31).astype(np.int16)
    q_u = (q_s + 32).astype(np.uint8).reshape(n_blk, 256)

    out = np.empty((n_blk, 210), dtype=np.uint8)
    for n_idx in range(2):
        b = n_idx * 128
        l1, l2, l3, l4 = q_u[:, b:b + 32], q_u[:, b + 32:b + 64], q_u[:, b + 64:b + 96], q_u[:, b + 96:b + 128]
        out[:, n_idx * 64:n_idx * 64 + 32] = (l1 & 0x0F) | ((l3 & 0x0F) << 4)
        out[:, n_idx * 64 + 32:n_idx * 64 + 64] = (l2 & 0x0F) | ((l4 & 0x0F) << 4)
        out[:, n_idx * 32 + 128:n_idx * 32 + 160] = ((l1 >> 4) & 3) | (((l2 >> 4) & 3) << 2) | (((l3 >> 4) & 3) << 4) | (((l4 >> 4) & 3) << 6)
    out[:, 192:208] = sc.view(np.uint8)
    out[:, 208:210] = d.view(np.uint8)
    recon = eff_d[:, :, None] * q_s.astype(np.float32)
    return out.tobytes(), recon


def _quantize_q6_k(mat: np.ndarray, *, precision: str = "fast") -> bytes:
    n_blk = mat.size // 256
    sub = mat.reshape(n_blk, 16, 16).astype(np.float32)
    raw, recon = _quantize_q6_k_once(sub, 1.0)
    if precision != "refined":
        return raw
    best_arr = np.frombuffer(raw, dtype=np.uint8).reshape(n_blk, 210).copy()
    best_err = np.mean((sub - recon) ** 2, axis=(1, 2))
    for gain in (0.94, 0.97, 1.03, 1.06):
        cand_raw, cand_recon = _quantize_q6_k_once(sub, gain)
        cand_err = np.mean((sub - cand_recon) ** 2, axis=(1, 2))
        better = cand_err < best_err
        if np.any(better):
            best_arr[better] = np.frombuffer(cand_raw, dtype=np.uint8).reshape(n_blk, 210)[better]
            best_err[better] = cand_err[better]
    return best_arr.tobytes()


DEFAULT_ABLATE_PATTERN = r"(blk\.\d+\.|layers\.\d+\.)?(attn_output|ffn_down|ffn_down_exps|ffn_down_shexp|ssm_out|o_proj|down_proj|out_proj)"


_SUPPORTED_PATCH_TYPES = (0, 1, 30, 8, 2, 12, 13, 14)


def _dequantize_q5_k(raw: bytes, rows: int, width: int) -> np.ndarray:
    n_blk = (rows * width) // 256
    buf = np.frombuffer(raw, dtype=np.uint8).reshape(n_blk, 176)
    d = np.nan_to_num(buf[:, 0:2].view("<f2").reshape(n_blk, 1).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    dmin = np.nan_to_num(buf[:, 2:4].view("<f2").reshape(n_blk, 1).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0)
    sc_bytes = buf[:, 4:16]
    qh = buf[:, 16:48]
    qs = buf[:, 48:176]

    sc = np.empty((n_blk, 8), dtype=np.float32)
    mn = np.empty((n_blk, 8), dtype=np.float32)
    sc[:, 0:4] = sc_bytes[:, 0:4] & 63
    mn[:, 0:4] = sc_bytes[:, 4:8] & 63
    sc[:, 4:8] = (sc_bytes[:, 8:12] & 0x0F) | ((sc_bytes[:, 0:4] >> 6) << 4)
    mn[:, 4:8] = (sc_bytes[:, 8:12] >> 4) | ((sc_bytes[:, 4:8] >> 6) << 4)

    out = np.empty((n_blk, 256), dtype=np.float32)
    for grp in range(4):
        q = qs[:, grp * 32:(grp + 1) * 32]
        u1 = 1 << (2 * grp)
        u2 = 2 << (2 * grp)
        h1 = np.where((qh & u1) != 0, 16.0, 0.0).astype(np.float32)
        h2 = np.where((qh & u2) != 0, 16.0, 0.0).astype(np.float32)
        d1 = d * sc[:, 2 * grp:2 * grp + 1]
        m1 = dmin * mn[:, 2 * grp:2 * grp + 1]
        d2 = d * sc[:, 2 * grp + 1:2 * grp + 2]
        m2 = dmin * mn[:, 2 * grp + 1:2 * grp + 2]
        out[:, grp * 64:grp * 64 + 32] = d1 * ((q & 0x0F).astype(np.float32) + h1) - m1
        out[:, grp * 64 + 32:(grp + 1) * 64] = d2 * (((q >> 4) & 0x0F).astype(np.float32) + h2) - m2
    return out.reshape(rows, width)


def _quantize_q5_k_once(sub: np.ndarray, scale_gain: float = 1.0) -> tuple[bytes, np.ndarray]:
    n_blk = sub.shape[0]
    s_min = np.minimum(0.0, np.min(sub, axis=2))
    s_max = np.max(sub, axis=2)
    scales = np.maximum(0.0, (s_max - s_min) / 31.0) * scale_gain
    mins = -s_min

    max_s = np.maximum(np.max(scales, axis=1, keepdims=True), 1e-12)
    max_m = np.maximum(np.max(mins, axis=1, keepdims=True), 1e-12)
    d = (max_s / 63.0).astype("<f2")
    dmin = (max_m / 63.0).astype("<f2")
    d_f = np.maximum(d.astype(np.float32), 1e-12)
    dm_f = np.maximum(dmin.astype(np.float32), 1e-12)

    ls = np.clip(np.round(scales / d_f), 0, 63).astype(np.uint8)
    lm = np.clip(np.round(mins / dm_f), 0, 63).astype(np.uint8)
    eff_d = d_f * ls.astype(np.float32)
    eff_m = dm_f * lm.astype(np.float32)
    inv_d = np.where(eff_d > 0, 1.0 / eff_d, 0.0)[:, :, None]
    q5 = np.clip(np.round((sub + eff_m[:, :, None]) * inv_d), 0, 31).astype(np.uint8)

    out = np.empty((n_blk, 176), dtype=np.uint8)
    out[:, 0:2] = d.view(np.uint8)
    out[:, 2:4] = dmin.view(np.uint8)
    out[:, 4:8] = (ls[:, 0:4] & 63) | ((ls[:, 4:8] >> 4) << 6)
    out[:, 8:12] = (lm[:, 0:4] & 63) | ((lm[:, 4:8] >> 4) << 6)
    out[:, 12:16] = (ls[:, 4:8] & 0x0F) | ((lm[:, 4:8] & 0x0F) << 4)
    qh = np.zeros((n_blk, 32), dtype=np.uint8)
    for grp in range(4):
        lo = q5[:, 2 * grp, :]
        hi = q5[:, 2 * grp + 1, :]
        out[:, 48 + grp * 32:48 + (grp + 1) * 32] = (lo & 0x0F) | ((hi & 0x0F) << 4)
        qh |= ((lo >> 4) & 1) << (2 * grp)
        qh |= ((hi >> 4) & 1) << (2 * grp + 1)
    out[:, 16:48] = qh
    recon = eff_d[:, :, None] * q5.astype(np.float32) - eff_m[:, :, None]
    return out.tobytes(), recon


def _quantize_q5_k(mat: np.ndarray, *, precision: str = "fast") -> bytes:
    n_blk = mat.size // 256
    sub = mat.reshape(n_blk, 8, 32).astype(np.float32)
    raw, recon = _quantize_q5_k_once(sub, 1.0)
    if precision != "refined":
        return raw
    best_arr = np.frombuffer(raw, dtype=np.uint8).reshape(n_blk, 176).copy()
    best_err = np.mean((sub - recon) ** 2, axis=(1, 2))
    for gain in (0.94, 0.97, 1.03, 1.06):
        cand_raw, cand_recon = _quantize_q5_k_once(sub, gain)
        cand_err = np.mean((sub - cand_recon) ** 2, axis=(1, 2))
        better = cand_err < best_err
        if np.any(better):
            best_arr[better] = np.frombuffer(cand_raw, dtype=np.uint8).reshape(n_blk, 176)[better]
            best_err[better] = cand_err[better]
    return best_arr.tobytes()


def _bytes_per_row(ttype: int, width: int) -> int:
    if ttype == 0:
        return width * 4
    if ttype in (1, 30):
        return width * 2
    if ttype == 8:
        return (width // 32) * 34
    if ttype == 2:
        return (width // 32) * 18
    if ttype == 12:
        return (width // 256) * 144
    if ttype == 13:
        return (width // 256) * 176
    if ttype == 14:
        return (width // 256) * 210
    raise ValueError(f"unsupported GGUF tensor type {ttype}")


def _dequantize_chunk(raw: bytes, ttype: int, rows: int, width: int) -> np.ndarray:
    if ttype == 0:
        return np.frombuffer(raw, dtype="<f4").reshape(rows, width).astype(np.float32)
    if ttype == 1:
        return np.frombuffer(raw, dtype="<f2").reshape(rows, width).astype(np.float32)
    if ttype == 30:
        u16 = np.frombuffer(raw, dtype="<u2").reshape(rows, width).astype(np.uint32)
        return (u16 << 16).view(np.float32)
    if ttype == 8:
        buf = np.frombuffer(raw, dtype=np.uint8).reshape(rows * (width // 32), 34)
        d = buf[:, :2].view("<f2").reshape(-1, 1).astype(np.float32)
        return (d * buf[:, 2:34].view(np.int8).astype(np.float32)).reshape(rows, width)
    if ttype == 2:
        buf = np.frombuffer(raw, dtype=np.uint8).reshape(rows * (width // 32), 18)
        d = buf[:, :2].view("<f2").reshape(-1, 1).astype(np.float32)
        qs = buf[:, 2:18]
        lo = (qs & 0x0F).astype(np.float32) - 8.0
        hi = ((qs >> 4) & 0x0F).astype(np.float32) - 8.0
        return (d * np.concatenate([lo, hi], axis=1)).reshape(rows, width)
    if ttype == 12:
        return _dequantize_q4_k(raw, rows, width)
    if ttype == 13:
        return _dequantize_q5_k(raw, rows, width)
    if ttype == 14:
        return _dequantize_q6_k(raw, rows, width)
    raise ValueError(f"unsupported GGUF tensor type {ttype}")


def _quantize_chunk(mat: np.ndarray, ttype: int, *, precision: str = "fast") -> bytes:
    if ttype == 0:
        return mat.astype("<f4").tobytes()
    if ttype == 1:
        return mat.astype("<f2").tobytes()
    if ttype == 30:
        return (mat.astype(np.float32).view(np.uint32) >> 16).astype("<u2").tobytes()
    if ttype == 8:
        blocks = mat.reshape(-1, 32)
        amax = np.max(np.abs(blocks), axis=1, keepdims=True)
        scales = np.where(amax > 0, amax / 127.0, 0.0).astype("<f2")
        inv = np.where(scales.astype(np.float32) > 0, 1.0 / scales.astype(np.float32), 0.0)
        qs = np.clip(np.round(blocks * inv), -127, 127).astype(np.int8)
        out_buf = np.empty((blocks.shape[0], 34), dtype=np.uint8)
        out_buf[:, :2] = scales.view(np.uint8)
        out_buf[:, 2:] = qs.view(np.uint8)
        return out_buf.tobytes()
    if ttype == 2:
        blocks = mat.reshape(-1, 32)
        abs_idx = np.argmax(np.abs(blocks), axis=1)
        max_signed = blocks[np.arange(blocks.shape[0]), abs_idx][:, None]
        scales = (max_signed / -8.0).astype("<f2")
        inv = np.where(scales.astype(np.float32) != 0, 1.0 / scales.astype(np.float32), 0.0)
        q = np.clip(np.round(blocks * inv + 8.5), 0, 15).astype(np.uint8)
        packed = q[:, :16] | (q[:, 16:] << 4)
        out_buf = np.empty((blocks.shape[0], 18), dtype=np.uint8)
        out_buf[:, :2] = scales.view(np.uint8)
        out_buf[:, 2:] = packed
        return out_buf.tobytes()
    if ttype == 12:
        return _quantize_q4_k(mat, precision=precision)
    if ttype == 13:
        return _quantize_q5_k(mat, precision=precision)
    if ttype == 14:
        return _quantize_q6_k(mat, precision=precision)
    raise ValueError(f"unsupported GGUF tensor type {ttype}")


def orthogonalize_gguf_tensors(
    src_path: str,
    dst_path: str,
    direction: list[float],
    *,
    tensor_names: list[str] | None = None,
    pattern: str | None = None,
    alpha: float = 1.0,
    axis: str = "auto",
    preserve_norm: bool = False,
    precision: str = "fast",
    chunk_rows: int = 128,
    buf_bytes: int = 4 << 20,
) -> dict[str, Any]:
    """Streaming vectorized rank-1 orthogonalization (`W' = W - alpha * (W r) r^T`) on
    F32/F16/BF16/Q8_0/Q4_0/Q4_K/Q6_K GGUF tensors (2D dense and 3D MoE `*_exps` stacks).

    Processes target tensors in `chunk_rows`-row slices directly to `dst_path` so peak
    RAM stays <64 MiB even on 25+ GB multi-billion-parameter GGUFs.
    """

    r_vec = np.asarray(direction, dtype=np.float32).reshape(-1)
    r_norm = float(np.linalg.norm(r_vec))
    if r_norm <= 1e-12:
        raise ValueError("direction vector norm must be non-zero")
    u = r_vec / r_norm

    h = read_header(src_path)
    tensors = h["tensors"]
    sizes = _tensor_bytes(tensors, h["file_size"], h["data_start"])
    by_name = {t["name"]: (t, n) for t, n in zip(tensors, sizes)}
    pat = re.compile(pattern or DEFAULT_ABLATE_PATTERN)
    targets = tensor_names or [
        t["name"] for t in tensors
        if len(t["dims"]) >= 2 and pat.search(t["name"])
    ]

    spans: list[tuple[int, int, str, dict[str, Any], str, int, int, int]] = []
    for name in targets:
        if name not in by_name:
            continue
        info, expected_b = by_name[name]
        ttype = int(info["type"])
        dims = [int(d) for d in info["dims"]]
        if len(dims) < 2 or ttype not in _SUPPORTED_PATCH_TYPES:
            continue
        width = dims[0]
        slice_rows = dims[1]
        n_slices = int(np.prod(dims[2:])) if len(dims) >= 3 else 1
        use_axis = axis
        if use_axis == "auto":
            use_axis = "row" if u.size == width else ("col" if u.size == slice_rows else "")
        if not use_axis or (use_axis == "row" and u.size != width) or (use_axis == "col" and u.size != slice_rows):
            continue
        spans.append((int(info["offset"]), expected_b, name, info, use_axis, width, slice_rows, n_slices))

    if not spans:
        raise ValueError("no matching F32/F16/BF16/Q8_0/Q4_0/Q4_K/Q6_K tensors matched direction shape")

    spans.sort(key=lambda s: s[0])
    data_start = int(h["data_start"])
    total_data = int(h["file_size"]) - data_start
    chunk_sz = max(1, int(chunk_rows))
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")

    patched_hashes: dict[str, str] = {}
    with open(src_path, "rb") as fin, open(tmp, "wb") as fout:
        rem_hdr = data_start
        while rem_hdr > 0:
            c = fin.read(min(buf_bytes, rem_hdr))
            if not c:
                raise EOFError("unexpected EOF copying GGUF header")
            fout.write(c)
            rem_hdr -= len(c)

        pos = 0
        for off, expected_b, name, info, use_axis, width, slice_rows, n_slices in spans:
            if off > pos:
                gap = off - pos
                fin.seek(data_start + pos)
                while gap > 0:
                    c = fin.read(min(buf_bytes, gap))
                    if not c:
                        raise EOFError("unexpected EOF copying untouched tensor data")
                    fout.write(c)
                    gap -= len(c)
                pos = off

            ttype = int(info["type"])
            bpr = _bytes_per_row(ttype, width)
            rows_total = slice_rows * n_slices
            if bpr * rows_total != expected_b:
                raise ValueError(f"tensor {name!r} byte layout mismatch ({bpr} * {rows_total} != {expected_b})")

            fin.seek(data_start + off)
            hasher = hashlib.sha256()
            if use_axis == "row":
                done_rows = 0
                while done_rows < rows_total:
                    take = min(chunk_sz, rows_total - done_rows)
                    raw_c = fin.read(take * bpr)
                    if len(raw_c) != take * bpr:
                        raise EOFError(f"unexpected EOF reading {name}")
                    mat = _dequantize_chunk(raw_c, ttype, take, width)
                    orig_norms = np.linalg.norm(mat, axis=1, keepdims=True) if preserve_norm else None
                    dots = mat @ u
                    mat = mat - float(alpha) * np.outer(dots, u)
                    if preserve_norm and orig_norms is not None:
                        new_norms = np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12)
                        mat = mat * (orig_norms / new_norms)
                    out_c = _quantize_chunk(mat, ttype, precision=precision)
                    fout.write(out_c)
                    hasher.update(out_c)
                    done_rows += take
            else:
                for _ in range(n_slices):
                    raw_s = fin.read(slice_rows * bpr)
                    if len(raw_s) != slice_rows * bpr:
                        raise EOFError(f"unexpected EOF reading {name}")
                    mat = _dequantize_chunk(raw_s, ttype, slice_rows, width)
                    orig_norms = np.linalg.norm(mat, axis=1, keepdims=True) if preserve_norm else None
                    proj = u @ mat
                    mat = mat - float(alpha) * np.outer(u, proj)
                    if preserve_norm and orig_norms is not None:
                        new_norms = np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12)
                        mat = mat * (orig_norms / new_norms)
                    out_s = _quantize_chunk(mat, ttype, precision=precision)
                    fout.write(out_s)
                    hasher.update(out_s)

            patched_hashes[name] = hasher.hexdigest()[:16]
            pos += expected_b

        if pos < total_data:
            fin.seek(data_start + pos)
            rem = total_data - pos
            while rem > 0:
                c = fin.read(min(buf_bytes, rem))
                if not c:
                    raise EOFError("unexpected EOF copying tail tensor data")
                fout.write(c)
                rem -= len(c)

    os.replace(tmp, dst)
    return {
        "src": src_path,
        "dst": str(dst),
        "bytes": dst.stat().st_size,
        "patched_tensors": patched_hashes,
        "precision": precision,
        "chunk_rows": chunk_sz,
    }


def write_lora_gguf(
    dst_path: str,
    *,
    architecture: str,
    pairs: dict[str, tuple[np.ndarray, np.ndarray]],
    lora_alpha: float = 1.0,
    dtype: str = "f16",
    alignment: int = 32,
) -> dict[str, Any]:
    """Write a valid `llama.cpp` GGUF LoRA adapter (`{name}.lora_a`, `{name}.lora_b`).

    Each entry `(lora_a, lora_b)` in `pairs` expects C-order numpy arrays:
    `lora_a.shape == (rank, in_cols)` and `lora_b.shape == (out_rows, rank)`.
    Uses F16 by default for 50% smaller adapter footprints (~KB-few MB).
    """
    if not pairs:
        raise ValueError("pairs must contain at least one LoRA tensor pair")
    use_f16 = str(dtype).lower() in ("f16", "float16", "half")
    ggml_type = 1 if use_f16 else 0
    np_dtype = "<f2" if use_f16 else "<f4"

    def _pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    kv_items: list[tuple[str, int, bytes]] = [
        ("general.architecture", 8, _pstr(str(architecture))),
        ("general.type", 8, _pstr("adapter")),
        ("general.alignment", 4, struct.pack("<I", alignment)),
        ("adapter.type", 8, _pstr("lora")),
        ("adapter.lora.alpha", 6, struct.pack("<f", float(lora_alpha))),
    ]

    tensors: list[tuple[str, tuple[int, int], np.ndarray]] = []
    for base_name, (a_arr, b_arr) in pairs.items():
        a_np = np.asarray(a_arr, dtype=np_dtype)
        b_np = np.asarray(b_arr, dtype=np_dtype)
        if a_np.ndim != 2 or b_np.ndim != 2 or a_np.shape[0] != b_np.shape[1]:
            raise ValueError(f"invalid LoRA shape for {base_name}: a={a_np.shape}, b={b_np.shape}")
        rank, in_cols = a_np.shape
        out_rows, _ = b_np.shape
        tensors.append((f"{base_name}.lora_a", (in_cols, rank), np.ascontiguousarray(a_np)))
        tensors.append((f"{base_name}.lora_b", (rank, out_rows), np.ascontiguousarray(b_np)))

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
            hdr += struct.pack("<Q", int(d))
        hdr += struct.pack("<I", ggml_type)
        hdr += struct.pack("<Q", rel_offset)
        raw = arr.tobytes(order="C")
        pad = (-len(raw)) % alignment
        data_chunks.append(raw + (b"\x00" * pad))
        rel_offset += len(raw) + pad

    hdr_pad = (-len(hdr)) % alignment
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    tmp.write_bytes(bytes(hdr) + (b"\x00" * hdr_pad) + b"".join(data_chunks))
    os.replace(tmp, dst)
    return {
        "dst": str(dst),
        "bytes": dst.stat().st_size,
        "tensors": len(pairs),
        "dtype": "F16" if use_f16 else "F32",
        "lora_alpha": float(lora_alpha),
    }


def export_ablation_lora(
    src_path: str,
    dst_path: str,
    direction: list[float],
    *,
    tensor_names: list[str] | None = None,
    pattern: str | None = None,
    alpha: float = 1.0,
    axis: str = "auto",
    dtype: str = "f16",
    chunk_rows: int = 128,
) -> dict[str, Any]:
    """Export exact rank-1 directional ablation (`Delta W = -alpha * (W u) u^T`) as a tiny `.lora.gguf`.

    Streams source tensors in `chunk_rows` slices so peak RAM stays <32 MiB and disk writes are >99.9%
    smaller than cloning a multi-GB GGUF. Skips 3D `*_exps` stacks cleanly (incompatible with 2D LoRA).
    """
    r_vec = np.asarray(direction, dtype=np.float32).reshape(-1)
    r_norm = float(np.linalg.norm(r_vec))
    if r_norm <= 1e-12:
        raise ValueError("direction vector norm must be non-zero")
    u = r_vec / r_norm

    h = read_header(src_path)
    arch = str((h.get("kv") or {}).get("general.architecture") or h.get("architecture") or "llama")
    tensors = h["tensors"]
    sizes = _tensor_bytes(tensors, h["file_size"], h["data_start"])
    by_name = {t["name"]: (t, n) for t, n in zip(tensors, sizes)}
    pat = re.compile(pattern or DEFAULT_ABLATE_PATTERN)
    targets = tensor_names or [
        t["name"] for t in tensors
        if len(t["dims"]) == 2 and pat.search(t["name"])
    ]

    pairs: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    skipped_3d: list[str] = []
    chunk_sz = max(1, int(chunk_rows))
    data_start = int(h["data_start"])

    with open(src_path, "rb") as fin:
        for name in targets:
            if name not in by_name:
                continue
            info, expected_b = by_name[name]
            ttype = int(info["type"])
            dims = [int(d) for d in info["dims"]]
            if len(dims) >= 3:
                skipped_3d.append(name)
                continue
            if len(dims) != 2 or ttype not in _SUPPORTED_PATCH_TYPES:
                continue
            width, out_rows = dims[0], dims[1]
            use_axis = axis
            if use_axis == "auto":
                use_axis = "row" if u.size == width else ("col" if u.size == out_rows else "")
            if not use_axis or (use_axis == "row" and u.size != width) or (use_axis == "col" and u.size != out_rows):
                continue
            bpr = _bytes_per_row(ttype, width)
            if bpr * out_rows != expected_b:
                continue

            fin.seek(data_start + int(info["offset"]))
            if use_axis == "row":
                b_col = np.empty((out_rows, 1), dtype=np.float32)
                done = 0
                while done < out_rows:
                    take = min(chunk_sz, out_rows - done)
                    mat = _dequantize_chunk(fin.read(take * bpr), ttype, take, width)
                    b_col[done:done + take, 0] = -float(alpha) * (mat @ u)
                    done += take
                a_row = u.reshape(1, width)
                pairs[name] = (a_row, b_col)
            else:
                a_acc = np.zeros((1, width), dtype=np.float32)
                done = 0
                while done < out_rows:
                    take = min(chunk_sz, out_rows - done)
                    mat = _dequantize_chunk(fin.read(take * bpr), ttype, take, width)
                    a_acc[0, :] += u[done:done + take] @ mat
                    done += take
                b_col = (-float(alpha) * u).reshape(out_rows, 1)
                pairs[name] = (a_acc, b_col)

    if not pairs:
        raise ValueError("no matching 2D linear tensors for LoRA export")

    meta = write_lora_gguf(dst_path, architecture=arch, pairs=pairs, lora_alpha=1.0, dtype=dtype)
    meta.update({
        "src": src_path,
        "format": "lora_gguf",
        "rank": 1,
        "alpha": float(alpha),
        "patched_tensors": sorted(pairs.keys()),
        "skipped_3d": skipped_3d,
    })
    return meta


def write_control_vector_gguf(
    dst_path: str,
    *,
    model_hint: str,
    vectors: dict[int, list[float] | np.ndarray],
    alignment: int = 32,
) -> dict[str, Any]:
    """Write a standard `llama.cpp` control vector GGUF (`direction.{layer}` F32 1D tensors).

    Matches `tools/cvector-generator/cvector-generator.cpp` schema so `--control-vector`
    and `--control-vector-scaled` load the exported artifact directly at runtime.
    """
    if not vectors:
        raise ValueError("vectors must contain at least one {layer: vector} entry")

    def _pstr(s: str) -> bytes:
        b = s.encode("utf-8")
        return struct.pack("<Q", len(b)) + b

    sorted_items = sorted((int(k), np.asarray(v, dtype="<f4").reshape(-1)) for k, v in vectors.items())
    layer_count = max(k for k, _ in sorted_items) + 1
    kv_items: list[tuple[str, int, bytes]] = [
        ("general.architecture", 8, _pstr("controlvector")),
        ("controlvector.model_hint", 8, _pstr(str(model_hint or "llama"))),
        ("controlvector.layer_count", 4, struct.pack("<i", int(layer_count))),
        ("general.alignment", 4, struct.pack("<I", alignment)),
    ]

    hdr = bytearray(b"GGUF")
    hdr += struct.pack("<I", 3)
    hdr += struct.pack("<Q", len(sorted_items))
    hdr += struct.pack("<Q", len(kv_items))
    for k, vtype, payload in kv_items:
        hdr += _pstr(k) + struct.pack("<I", vtype) + payload

    rel_offset = 0
    data_chunks: list[bytes] = []
    for il, arr in sorted_items:
        name = f"direction.{il}"
        hdr += _pstr(name)
        hdr += struct.pack("<I", 1)  # 1D tensor
        hdr += struct.pack("<Q", int(arr.size))
        hdr += struct.pack("<I", 0)  # GGML_TYPE_F32
        hdr += struct.pack("<Q", rel_offset)
        raw = np.ascontiguousarray(arr, dtype="<f4").tobytes(order="C")
        pad = (-len(raw)) % alignment
        data_chunks.append(raw + (b"\x00" * pad))
        rel_offset += len(raw) + pad

    hdr_pad = (-len(hdr)) % alignment
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    tmp.write_bytes(bytes(hdr) + (b"\x00" * hdr_pad) + b"".join(data_chunks))
    os.replace(tmp, dst)
    return {
        "dst": str(dst),
        "bytes": dst.stat().st_size,
        "format": "cvec_gguf",
        "model_hint": str(model_hint or "llama"),
        "layers": [il for il, _ in sorted_items],
    }


def export_control_vector(
    src_path: str,
    dst_path: str,
    direction: list[float] | dict[int | str, list[float]],
    *,
    layer_range: tuple[int, int] | None = None,
    alpha: float = 1.0,
) -> dict[str, Any]:
    """Export a steering/control direction (single unit vector or per-layer dict) as `.cvec.gguf`."""
    h = read_header(src_path)
    kv = h.get("kv") or {}
    arch = str(kv.get("general.architecture") or h.get("architecture") or "llama")
    n_layers = int(kv.get(f"{arch}.block_count") or kv.get("llama.block_count") or 0)
    if n_layers <= 0:
        max_blk = -1
        for t in h.get("tensors") or []:
            m = re.match(r"blk\.(\d+)\.", str(t.get("name") or ""))
            if m:
                max_blk = max(max_blk, int(m.group(1)))
        n_layers = max(1, max_blk + 1)

    vectors: dict[int, np.ndarray] = {}
    if isinstance(direction, dict):
        for k, vals in direction.items():
            il = int(k)
            arr = np.asarray(vals, dtype=np.float32).reshape(-1)
            n = float(np.linalg.norm(arr))
            if n > 1e-12:
                vectors[il] = (arr / n) * float(alpha)
    else:
        arr = np.asarray(direction, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(arr))
        if n <= 1e-12:
            raise ValueError("direction vector norm must be non-zero")
        vec = (arr / n) * float(alpha)
        lo, hi = layer_range if layer_range else (0, max(1, n_layers - 1))
        lo = max(0, int(lo))
        hi = min(max(1, n_layers - 1), int(hi))
        for il in range(lo, hi + 1):
            vectors[il] = vec

    meta = write_control_vector_gguf(dst_path, model_hint=arch, vectors=vectors)
    meta["src"] = src_path
    meta["alpha"] = float(alpha)
    return meta


def extract_lora_from_gguf_diff(
    base_path: str,
    patched_path: str,
    dst_lora_path: str,
    *,
    rank: int = 8,
    pattern: str | None = None,
    min_norm: float = 1e-6,
    dtype: str = "f16",
    chunk_rows: int = 128,
) -> dict[str, Any]:
    """Factor weight deltas `(W_patched - W_base)` into a compact rank-`r` `.lora.gguf` via SVD.

    Identical byte spans are skipped immediately with zero dequantization; uses exact SVD for
    moderate tensors and randomized streaming SVD for very large matrices.
    """
    r_req = max(1, int(rank))
    hb = read_header(base_path)
    hp = read_header(patched_path)
    arch = str((hb.get("kv") or {}).get("general.architecture") or hb.get("architecture") or "llama")
    tb = {t["name"]: (t, s) for t, s in zip(hb["tensors"], _tensor_bytes(hb["tensors"], hb["file_size"], hb["data_start"]))}
    tp = {t["name"]: (t, s) for t, s in zip(hp["tensors"], _tensor_bytes(hp["tensors"], hp["file_size"], hp["data_start"]))}
    pat = re.compile(pattern) if pattern else None

    pairs: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    tensor_stats: dict[str, dict[str, Any]] = {}
    rng = np.random.default_rng(7)
    chunk_sz = max(1, int(chunk_rows))

    with open(base_path, "rb") as fb, open(patched_path, "rb") as fp:
        for name, (ib, sb) in tb.items():
            if name not in tp:
                continue
            if pat and not pat.search(name):
                continue
            ip, sp = tp[name]
            dims = [int(d) for d in ib["dims"]]
            if len(dims) != 2 or dims != [int(d) for d in ip["dims"]] or sb != sp:
                continue
            ttype_b, ttype_p = int(ib["type"]), int(ip["type"])
            if ttype_b not in _SUPPORTED_PATCH_TYPES or ttype_p not in _SUPPORTED_PATCH_TYPES:
                continue
            width, out_rows = dims[0], dims[1]
            bpr_b, bpr_p = _bytes_per_row(ttype_b, width), _bytes_per_row(ttype_p, width)
            if bpr_b * out_rows != sb or bpr_p * out_rows != sp:
                continue

            # Fast byte-equality skip without dequantizing
            fb.seek(int(hb["data_start"]) + int(ib["offset"]))
            fp.seek(int(hp["data_start"]) + int(ip["offset"]))
            same = True
            rem = sb
            while rem > 0:
                step = min(chunk_sz * bpr_b, rem)
                if fb.read(step) != fp.read(step):
                    same = False
                    break
                rem -= step
            if same:
                continue

            fb.seek(int(hb["data_start"]) + int(ib["offset"]))
            fp.seek(int(hp["data_start"]) + int(ip["offset"]))
            if out_rows * width <= 2_000_000:
                mb = _dequantize_chunk(fb.read(sb), ttype_b, out_rows, width)
                mp = _dequantize_chunk(fp.read(sp), ttype_p, out_rows, width)
                delta = mp - mb
                frob = float(np.linalg.norm(delta))
                if frob < min_norm:
                    continue
                U, S, Vt = np.linalg.svd(delta, full_matrices=False)
            else:
                # Two-pass streaming randomized range finder
                sketch_k = min(width, out_rows, r_req + 4)
                omega = rng.normal(0.0, 1.0 / math.sqrt(sketch_k), size=(width, sketch_k)).astype(np.float32)
                Y = np.empty((out_rows, sketch_k), dtype=np.float32)
                done = 0
                sq_norm = 0.0
                while done < out_rows:
                    take = min(chunk_sz, out_rows - done)
                    dc = _dequantize_chunk(fp.read(take * bpr_p), ttype_p, take, width) - _dequantize_chunk(fb.read(take * bpr_b), ttype_b, take, width)
                    sq_norm += float(np.sum(dc * dc))
                    Y[done:done + take, :] = dc @ omega
                    done += take
                frob = math.sqrt(sq_norm)
                if frob < min_norm:
                    continue
                Q, _ = np.linalg.qr(Y, mode="reduced")
                B = np.zeros((Q.shape[1], width), dtype=np.float32)
                fb.seek(int(hb["data_start"]) + int(ib["offset"]))
                fp.seek(int(hp["data_start"]) + int(ip["offset"]))
                done = 0
                while done < out_rows:
                    take = min(chunk_sz, out_rows - done)
                    dc = _dequantize_chunk(fp.read(take * bpr_p), ttype_p, take, width) - _dequantize_chunk(fb.read(take * bpr_b), ttype_b, take, width)
                    B += Q[done:done + take, :].T @ dc
                    done += take
                U_b, S, Vt = np.linalg.svd(B, full_matrices=False)
                U = Q @ U_b

            keep = int(np.sum(S > max(min_norm * 0.1, float(S[0]) * 1e-5)))
            k = max(1, min(r_req, keep, len(S)))
            root_s = np.sqrt(S[:k] * float(k))  # Compensates llama.cpp scale = alpha(=1.0) / k
            lora_b = U[:, :k] * root_s[None, :]
            lora_a = Vt[:k, :] * root_s[:, None]
            pairs[name] = (lora_a, lora_b)
            captured = float(np.sum(S[:k] ** 2)) / max(frob * frob, 1e-18)
            tensor_stats[name] = {"rank": k, "delta_l2": round(frob, 5), "energy_captured": round(min(1.0, captured), 4)}

    if not pairs:
        raise ValueError("no differing 2D tensors exceeded min_norm")

    meta = write_lora_gguf(dst_lora_path, architecture=arch, pairs=pairs, lora_alpha=1.0, dtype=dtype)
    meta.update({
        "base": base_path,
        "patched": patched_path,
        "format": "lora_gguf",
        "max_rank": r_req,
        "tensor_stats": tensor_stats,
    })
    return meta


def extract_lora_from_replacements(
    src_path: str,
    replacements: dict[str, bytes],
    dst_lora_path: str,
    *,
    rank: int = 8,
    min_norm: float = 1e-6,
    dtype: str = "f16",
) -> dict[str, Any]:
    """Factor modified raw tensor byte payloads against `src_path` into a compact `.lora.gguf` (zero full GGUF write)."""
    r_req = max(1, int(rank))
    hb = read_header(src_path)
    arch = str((hb.get("kv") or {}).get("general.architecture") or hb.get("architecture") or "llama")
    tb = {t["name"]: (t, s) for t, s in zip(hb["tensors"], _tensor_bytes(hb["tensors"], hb["file_size"], hb["data_start"]))}
    pairs: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    tensor_stats: dict[str, dict[str, Any]] = {}

    with open(src_path, "rb") as fb:
        for name, payload in replacements.items():
            if name not in tb:
                continue
            ib, sb = tb[name]
            dims = [int(d) for d in ib["dims"]]
            ttype_b = int(ib["type"])
            if len(dims) != 2 or len(payload) != sb or ttype_b not in _SUPPORTED_PATCH_TYPES:
                continue
            width, out_rows = dims[0], dims[1]
            fb.seek(int(hb["data_start"]) + int(ib["offset"]))
            raw_b = fb.read(sb)
            if raw_b == payload:
                continue
            mb = _dequantize_chunk(raw_b, ttype_b, out_rows, width)
            mp = _dequantize_chunk(payload, ttype_b, out_rows, width)
            delta = mp - mb
            frob = float(np.linalg.norm(delta))
            if frob < min_norm:
                continue
            U, S, Vt = np.linalg.svd(delta, full_matrices=False)
            keep = int(np.sum(S > max(min_norm * 0.1, float(S[0]) * 1e-5)))
            k = max(1, min(r_req, keep, len(S)))
            root_s = np.sqrt(S[:k] * float(k))
            pairs[name] = (Vt[:k, :] * root_s[:, None], U[:, :k] * root_s[None, :])
            captured = float(np.sum(S[:k] ** 2)) / max(frob * frob, 1e-18)
            tensor_stats[name] = {"rank": k, "delta_l2": round(frob, 5), "energy_captured": round(min(1.0, captured), 4)}

    if not pairs:
        raise ValueError("no differing 2D tensors exceeded min_norm")
    meta = write_lora_gguf(dst_lora_path, architecture=arch, pairs=pairs, lora_alpha=1.0, dtype=dtype)
    meta.update({"src": src_path, "format": "lora_gguf", "max_rank": r_req, "tensor_stats": tensor_stats})
    return meta


def export_patched_gguf(
    src_path: str,
    dst_path: str,
    replacements: dict[str, bytes],
    *,
    buf_bytes: int = 4 << 20,
) -> dict[str, Any]:
    """Stream-copy `src_path` to `dst_path`, substituting byte-matched tensors in `replacements`."""
    if not replacements:
        raise ValueError("replacements dict must not be empty")
    h = read_header(src_path)
    tensors = h["tensors"]
    sizes = _tensor_bytes(tensors, h["file_size"], h["data_start"])
    by_name = {t["name"]: (t, n) for t, n in zip(tensors, sizes)}

    for name, payload in replacements.items():
        if name not in by_name:
            raise KeyError(f"tensor {name!r} not found in {src_path}")
        _, expected = by_name[name]
        if len(payload) != expected:
            raise ValueError(f"tensor {name!r} byte length mismatch: got {len(payload)}, expected {expected}")

    data_start = int(h["data_start"])
    total_data = int(h["file_size"]) - data_start
    # Sort replacements by ascending offset inside the data section
    patch_spans = sorted(
        ((int(by_name[name][0]["offset"]), by_name[name][1], name, payload) for name, payload in replacements.items()),
        key=lambda x: x[0],
    )

    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")

    patched_hashes: dict[str, str] = {}
    with open(src_path, "rb") as fin, open(tmp, "wb") as fout:
        # 1. Copy GGUF header verbatim up to data_start
        rem_hdr = data_start
        while rem_hdr > 0:
            chunk = fin.read(min(buf_bytes, rem_hdr))
            if not chunk:
                raise EOFError("unexpected EOF copying GGUF header")
            fout.write(chunk)
            rem_hdr -= len(chunk)

        # 2. Stream data section while splicing patched tensors
        pos = 0
        for off, length, name, payload in patch_spans:
            if off > pos:
                gap = off - pos
                fin.seek(data_start + pos)
                while gap > 0:
                    chunk = fin.read(min(buf_bytes, gap))
                    if not chunk:
                        raise EOFError("unexpected EOF copying untouched tensor data")
                    fout.write(chunk)
                    gap -= len(chunk)
                pos = off
            fout.write(payload)
            patched_hashes[name] = hashlib.sha256(payload).hexdigest()[:16]
            pos += length

        # 3. Copy trailing data after the last patched tensor
        if pos < total_data:
            fin.seek(data_start + pos)
            rem = total_data - pos
            while rem > 0:
                chunk = fin.read(min(buf_bytes, rem))
                if not chunk:
                    raise EOFError("unexpected EOF copying tail tensor data")
                fout.write(chunk)
                rem -= len(chunk)

    os.replace(tmp, dst)
    return {
        "src": src_path,
        "dst": str(dst),
        "bytes": dst.stat().st_size,
        "patched_tensors": patched_hashes,
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m tools.gguf_patch_export", description="Surgically splice patched tensor bytes into a GGUF.")
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--tensor", required=True, help="tensor name in src GGUF")
    ap.add_argument("--bin", required=True, help="raw bytes file matching the tensor payload")
    ns = ap.parse_args(argv)
    payload = Path(ns.bin).read_bytes()
    res = export_patched_gguf(ns.src, ns.dst, {ns.tensor: payload})
    print(res)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
