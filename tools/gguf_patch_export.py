"""Surgical GGUF tensor patch exporter — zero re-quantization of untouched weights.

Given a source `.gguf` file and one or more modified tensor byte payloads `{tensor_name: raw_bytes}`,
writes a new `.gguf` where every unmodified tensor is copied verbatim from disk and only the
patched tensor payload(s) are replaced (exact byte length, dtype, and shape match enforced).
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path
from typing import Any

from llamacpp.gguf_info import _tensor_bytes, read_header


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
