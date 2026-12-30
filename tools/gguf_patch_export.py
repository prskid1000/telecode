"""Surgical GGUF tensor patch exporter — zero re-quantization of untouched weights.

Given a source `.gguf` file and one or more modified tensor byte payloads `{tensor_name: raw_bytes}`,
writes a new `.gguf` where every unmodified tensor is copied verbatim from disk and only the
patched tensor payload(s) are replaced (exact byte length, dtype, and shape match enforced).
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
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


import re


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
) -> dict[str, Any]:
    """Offline fast vectorized rank-1 orthogonalization (`W' = W - alpha * (W r) r^T`) on
    F32/F16/BF16/Q8_0/Q4_0/Q4_K/Q6_K GGUF tensors (2D dense and 3D MoE `*_exps` stacks),
    surgically exported without touching untouched weights.

    `precision`: `'fast'` (single-pass direct quantize) or `'refined'` (multi-gain block MSE refinement for Q4_K/Q6_K).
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

    replacements: dict[str, bytes] = {}
    with open(src_path, "rb") as fin:
        for name in targets:
            if name not in by_name:
                continue
            info, expected_b = by_name[name]
            ttype = int(info["type"])
            dims = [int(d) for d in info["dims"]]
            if len(dims) < 2 or ttype not in (0, 1, 30, 8, 2, 12, 14):
                continue
            width = dims[0]
            slice_rows = dims[1]
            n_slices = int(np.prod(dims[2:])) if len(dims) >= 3 else 1
            rows = slice_rows * n_slices
            use_axis = axis
            if use_axis == "auto":
                use_axis = "row" if u.size == width else ("col" if u.size == slice_rows else "")
            if not use_axis:
                continue
            if use_axis == "row" and u.size != width:
                continue
            if use_axis == "col" and u.size != slice_rows:
                continue
            fin.seek(int(h["data_start"]) + int(info["offset"]))
            raw = fin.read(expected_b)

            if ttype == 0:
                mat = np.frombuffer(raw, dtype="<f4").reshape(rows, width).astype(np.float32)
            elif ttype == 1:
                mat = np.frombuffer(raw, dtype="<f2").reshape(rows, width).astype(np.float32)
            elif ttype == 30:
                u16 = np.frombuffer(raw, dtype="<u2").reshape(rows, width).astype(np.uint32)
                mat = (u16 << 16).view(np.float32)
            elif ttype == 8:
                buf = np.frombuffer(raw, dtype=np.uint8).reshape(rows * (width // 32), 34)
                d = buf[:, :2].view("<f2").reshape(-1, 1).astype(np.float32)
                mat = (d * buf[:, 2:34].view(np.int8).astype(np.float32)).reshape(rows, width)
            elif ttype == 2:  # Q4_0
                buf = np.frombuffer(raw, dtype=np.uint8).reshape(rows * (width // 32), 18)
                d = buf[:, :2].view("<f2").reshape(-1, 1).astype(np.float32)
                qs = buf[:, 2:18]
                lo = (qs & 0x0F).astype(np.float32) - 8.0
                hi = ((qs >> 4) & 0x0F).astype(np.float32) - 8.0
                mat = (d * np.concatenate([lo, hi], axis=1)).reshape(rows, width)
            elif ttype == 12:  # Q4_K
                mat = _dequantize_q4_k(raw, rows, width)
            else:  # Q6_K
                mat = _dequantize_q6_k(raw, rows, width)

            orig_norms = np.linalg.norm(mat, axis=1, keepdims=True) if preserve_norm else None
            if use_axis == "row":
                dots = mat @ u
                mat = mat - float(alpha) * np.outer(dots, u)
            elif n_slices == 1:
                proj = u @ mat
                mat = mat - float(alpha) * np.outer(u, proj)
            else:
                mat3 = mat.reshape(n_slices, slice_rows, width)
                proj = np.einsum("srw,r->sw", mat3, u)
                mat3 = mat3 - float(alpha) * np.einsum("r,sw->srw", u, proj)
                mat = mat3.reshape(rows, width)
            if preserve_norm and orig_norms is not None:
                new_norms = np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-12)
                mat = mat * (orig_norms / new_norms)

            if ttype == 0:
                replacements[name] = mat.astype("<f4").tobytes()
            elif ttype == 1:
                replacements[name] = mat.astype("<f2").tobytes()
            elif ttype == 30:
                replacements[name] = (mat.view(np.uint32) >> 16).astype("<u2").tobytes()
            elif ttype == 8:
                blocks = mat.reshape(-1, 32)
                amax = np.max(np.abs(blocks), axis=1, keepdims=True)
                scales = np.where(amax > 0, amax / 127.0, 0.0).astype("<f2")
                inv = np.where(scales.astype(np.float32) > 0, 1.0 / scales.astype(np.float32), 0.0)
                qs = np.clip(np.round(blocks * inv), -127, 127).astype(np.int8)
                out_buf = np.empty((blocks.shape[0], 34), dtype=np.uint8)
                out_buf[:, :2] = scales.view(np.uint8)
                out_buf[:, 2:] = qs.view(np.uint8)
                replacements[name] = out_buf.tobytes()
            elif ttype == 2:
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
                replacements[name] = out_buf.tobytes()
            elif ttype == 12:
                replacements[name] = _quantize_q4_k(mat, precision=precision)
            else:
                replacements[name] = _quantize_q6_k(mat, precision=precision)

    if not replacements:
        raise ValueError("no matching F32/F16/BF16/Q8_0/Q4_0/Q4_K/Q6_K tensors matched direction shape")
    res = export_patched_gguf(src_path, dst_path, replacements)
    res["precision"] = precision
    return res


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
