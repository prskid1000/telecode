"""Read-only GGUF header inspector — sizes the pieces of a model without loading it.

Parses the header only (magic, version 2/3, tensor count, KV metadata, tensor
infos); tensor data is never read. Every length and count taken from the file is
bounded before it is used (strings 1 MiB, arrays 10 million elements, tensors
200000, KV pairs 100000) and checked against the file length, so a corrupt or
hostile file raises ValueError instead of allocating or looping.

`summarize(path)` is what the tray's "Inspect GGUF" button shows. For MoE models
it also suggests a starting `n_cpu_moe` and `moe_cache_mib` (patched build).

    python -m llamacpp.gguf_info <path> [--ctx N] [--free-mib N]
"""
from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
from typing import Any, BinaryIO, Optional

MAX_STRING = 1 << 20
MAX_ARRAY = 10_000_000
MAX_TENSORS = 200_000
MAX_KV = 100_000
MAX_DIMS = 8
KEEP_ARRAY = 64            # arrays up to this long keep their values; longer ones keep only the length
KEEP_STRING = 4096         # longer strings (chat templates) are kept truncated

_MAGIC = b"GGUF"
_SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
_T_STRING, _T_ARRAY = 8, 9

# ggml type id → (name, elements per block, bytes per block). Types missing here
# (or added by a fork) are sized from the gaps between tensor offsets instead.
GGML_TYPES: dict[int, tuple[str, int, int]] = {
    0: ("F32", 1, 4), 1: ("F16", 1, 2), 2: ("Q4_0", 32, 18), 3: ("Q4_1", 32, 20),
    6: ("Q5_0", 32, 22), 7: ("Q5_1", 32, 24), 8: ("Q8_0", 32, 34), 9: ("Q8_1", 32, 36),
    10: ("Q2_K", 256, 84), 11: ("Q3_K", 256, 110), 12: ("Q4_K", 256, 144),
    13: ("Q5_K", 256, 176), 14: ("Q6_K", 256, 210), 15: ("Q8_K", 256, 292),
    16: ("IQ2_XXS", 256, 66), 17: ("IQ2_XS", 256, 74), 18: ("IQ3_XXS", 256, 98),
    19: ("IQ1_S", 256, 50), 20: ("IQ4_NL", 32, 18), 21: ("IQ3_S", 256, 110),
    22: ("IQ2_S", 256, 82), 23: ("IQ4_XS", 256, 136), 24: ("I8", 1, 1), 25: ("I16", 1, 2),
    26: ("I32", 1, 4), 27: ("I64", 1, 8), 28: ("F64", 1, 8), 29: ("IQ1_M", 256, 56),
    30: ("BF16", 1, 2), 34: ("TQ1_0", 256, 54), 35: ("TQ2_0", 256, 66), 39: ("MXFP4", 32, 17),
}

_EXPERT_RE = re.compile(r"ffn_(gate|up|down|gate_up)_exps")
_BLK_RE = re.compile(r"^blk\.(\d+)\.")
_MIB = 1024 * 1024


class _Reader:
    """Bounded sequential reader: no read or skip may run past the file's end."""

    def __init__(self, f: BinaryIO, size: int) -> None:
        self.f, self.size = f, size

    def read(self, n: int) -> bytes:
        if n < 0 or self.f.tell() + n > self.size:
            raise ValueError("GGUF truncated or length field impossible")
        b = self.f.read(n)
        if len(b) != n:
            raise ValueError("GGUF truncated")
        return b

    def skip(self, n: int) -> None:
        if n < 0 or self.f.tell() + n > self.size:
            raise ValueError("GGUF truncated or length field impossible")
        self.f.seek(n, 1)

    def u32(self) -> int:
        return struct.unpack("<I", self.read(4))[0]

    def u64(self) -> int:
        return struct.unpack("<Q", self.read(8))[0]

    def string(self, keep: bool = True) -> Optional[str]:
        n = self.u64()
        if n > MAX_STRING:
            raise ValueError(f"string of {n} bytes exceeds the {MAX_STRING} cap")
        if not keep:
            self.skip(n)
            return None
        s = self.read(n).decode("utf-8", "replace")
        return s if len(s) <= KEEP_STRING else s[:KEEP_STRING] + "…"


def _skip_string_array(r: _Reader, n: int) -> None:
    """Fast-skip `n` GGUF length-prefixed strings without per-element tell()/seek() syscalls."""
    f = r.f
    remaining_file = r.size - f.tell()
    if n * 8 > remaining_file:
        raise ValueError("GGUF string array exceeds file size")
    buf = bytearray()
    pos = 0
    done = 0
    chunk_sz = 4 << 20
    while done < n:
        if len(buf) - pos < 8:
            tail = buf[pos:]
            buf = bytearray(tail)
            pos = 0
            need = min(chunk_sz, r.size - f.tell())
            if need <= 0:
                raise ValueError("GGUF truncated in string array")
            buf.extend(f.read(need))
            if len(buf) < 8:
                raise ValueError("GGUF truncated in string array")
        slen = struct.unpack_from("<Q", buf, pos)[0]
        if slen > MAX_STRING:
            raise ValueError(f"string of {slen} bytes exceeds the {MAX_STRING} cap")
        total = 8 + slen
        avail = len(buf) - pos
        if total <= avail:
            pos += total
        else:
            over = total - avail
            if f.tell() + over > r.size:
                raise ValueError("GGUF truncated in string array")
            f.seek(over, 1)
            buf.clear()
            pos = 0
        done += 1
    unread = len(buf) - pos
    if unread > 0:
        f.seek(-unread, 1)


def _read_value(r: _Reader, t: int, depth: int = 0) -> Any:
    if t in _SCALARS:
        fmt = _SCALARS[t]
        return struct.unpack(fmt, r.read(struct.calcsize(fmt)))[0]
    if t == _T_STRING:
        return r.string()
    if t == _T_ARRAY:
        if depth >= 3:
            raise ValueError("arrays nested too deep")
        et, n = r.u32(), r.u64()
        if n > MAX_ARRAY:
            raise ValueError(f"array of {n} elements exceeds the {MAX_ARRAY} cap")
        keep = n <= KEEP_ARRAY
        if et in _SCALARS:
            if keep:
                return [_read_value(r, et, depth + 1) for _ in range(n)]
            r.skip(n * struct.calcsize(_SCALARS[et]))
        elif et == _T_STRING:
            if keep:
                return [r.string(True) for _ in range(n)]
            _skip_string_array(r, n)
        elif et == _T_ARRAY:
            for _ in range(n):
                _read_value(r, et, depth + 1)
        else:
            raise ValueError(f"unknown array element type {et}")
        return {"array_len": n}
    raise ValueError(f"unknown value type {t}")


def expert_count_quick(path: str) -> int:
    """`<arch>.expert_count` from the metadata, stopping as soon as it is found
    (it comes before the tokenizer arrays, whose 150k strings are what makes a
    full header read cost a second of pure Python). 0 = no such key, i.e. a
    dense model. Used by the tray to tell MoE from dense without hogging the
    GIL the UI thread needs. ValueError on a file that is not a GGUF."""
    size = os.path.getsize(path)
    if size < 24:
        raise ValueError("file too small to be a GGUF")
    with open(path, "rb", buffering=1 << 20) as f:
        r = _Reader(f, size)
        if r.read(4) != _MAGIC:
            raise ValueError("not a GGUF file (bad magic)")
        if r.u32() not in (2, 3):
            raise ValueError("unsupported GGUF version")
        _n_tensors, n_kv = r.u64(), r.u64()
        if n_kv > MAX_KV:
            raise ValueError(f"{n_kv} metadata entries exceeds the {MAX_KV} cap")
        seen_arch = False
        for _ in range(n_kv):
            key = r.string() or ""
            if key.startswith("tokenizer.") and seen_arch:
                # the converters write every <arch>.* parameter before the
                # tokenizer: past them with no expert_count = a dense model
                return 0
            val = _read_value(r, r.u32())
            if key.endswith(".block_count"):
                seen_arch = True
            if key.endswith(".expert_count"):
                try:
                    return int(val)
                except (TypeError, ValueError):
                    return 0
    return 0


def attention_index_quick(path: str) -> bool:
    """Does the model pick its attended cells with an indexer (`<arch>.attention.indexer.*` metadata, or a qwen4exp
    architecture)? Stops at the tokenizer arrays like expert_count_quick. ValueError on a file that is not a GGUF."""
    size = os.path.getsize(path)
    if size < 24:
        raise ValueError("file too small to be a GGUF")
    with open(path, "rb", buffering=1 << 20) as f:
        r = _Reader(f, size)
        if r.read(4) != _MAGIC:
            raise ValueError("not a GGUF file (bad magic)")
        if r.u32() not in (2, 3):
            raise ValueError("unsupported GGUF version")
        _n_tensors, n_kv = r.u64(), r.u64()
        if n_kv > MAX_KV:
            raise ValueError(f"{n_kv} metadata entries exceeds the {MAX_KV} cap")
        seen_arch = False
        for _ in range(n_kv):
            key = r.string() or ""
            if key.startswith("tokenizer.") and seen_arch:
                return False
            val = _read_value(r, r.u32())
            if key == "general.architecture" and str(val) == "qwen4exp":
                return True
            if ".attention.indexer." in key:
                return True
            if key.endswith(".block_count"):
                seen_arch = True
    return False


def gguf_kind_quick(path: str) -> str:
    """Fast header-only classification (`'lora'`, `'cvec'`, or `'gguf'`) stopping before tokenizer arrays."""
    size = os.path.getsize(path)
    if size < 24:
        return "gguf"
    with open(path, "rb", buffering=1 << 16) as f:
        r = _Reader(f, size)
        if r.read(4) != _MAGIC or r.u32() not in (2, 3):
            return "gguf"
        n_tensors, n_kv = r.u64(), r.u64()
        if n_kv > MAX_KV or n_tensors > MAX_TENSORS:
            return "gguf"
        for _ in range(min(n_kv, 64)):
            key = r.string() or ""
            if key.startswith("tokenizer."):
                break
            val = _read_value(r, r.u32())
            if key == "general.type" and str(val).lower() == "adapter":
                return "lora"
            if key == "adapter.type" and str(val).lower() == "lora":
                return "lora"
            if key == "general.architecture" and str(val).lower() == "controlvector":
                return "cvec"
            if key == "general.type" and str(val).lower() == "controlvector":
                return "cvec"
    return "gguf"


# Lookup tables read by row (Qwen4's per-layer n-gram embedding, DeepSeek V4.1's Engram, Gemma 4's per-layer embedding, ...).
# The detection is llama.cpp's own rule, not a list of architectures: every architecture that has such a table stores it as
# this one tensor and marks it TENSOR_READ_LAZY, and `--lazy-mode auto` reads it by row once it is larger than 4 GiB
# (llama-model-loader.cpp lazy_read::add). Rows are picked by the input tokens alone, so the table never needs the GPU.
LOOKUP_TABLE_TENSORS = ("per_layer_token_embd",)
LOOKUP_TABLE_MIN_BYTES = 4 << 30
_SPLIT_RE = re.compile(r"^(.*)-(\d{5})-of-(\d{5})\.gguf$", re.IGNORECASE)
_TABLE_MEMO: dict[tuple, Optional[dict[str, Any]]] = {}


def split_files(path: str) -> list[str]:
    """Every file of a split GGUF (`-00001-of-00003.gguf`), in order; [path] for a single file. Missing parts are left out."""
    m = _SPLIT_RE.match(path)
    if not m:
        return [path]
    n = int(m.group(3))
    files = [f"{m.group(1)}-{i:05d}-of-{n:05d}.gguf" for i in range(1, n + 1)]
    return [f for f in files if os.path.exists(f)] or [path]


def lookup_table(path: str) -> Optional[dict[str, Any]]:
    """{name, bytes, file} of the model's lookup table when it has one that llama.cpp would read by row (see above), else None.
    Looks through every file of a split model, last first: converters put the table in the last file, whose header is tiny.
    A file without it costs a full header parse (up to a second of Python), so call this off the UI thread; the answer is
    kept per (file, size, mtime)."""
    files = split_files(path)
    try:
        memo_key = tuple((f, os.path.getsize(f), os.path.getmtime(f)) for f in files)
    except OSError:
        return None
    if memo_key in _TABLE_MEMO:
        return _TABLE_MEMO[memo_key]
    found = None
    for f in reversed(files):
        h = read_header(f)
        sizes = _tensor_bytes(h["tensors"], h["file_size"], h["data_start"])
        for t, n in zip(h["tensors"], sizes):
            base = t["name"].rsplit(".", 1)[0] if t["name"].endswith(".weight") else t["name"]
            if base in LOOKUP_TABLE_TENSORS and n > LOOKUP_TABLE_MIN_BYTES and (found is None or n > found["bytes"]):
                found = {"name": base, "bytes": n, "file": f}
        if found:
            break
    _TABLE_MEMO[memo_key] = found
    return found


def read_header(path: str) -> dict[str, Any]:
    """{version, kv, tensors:[{name, dims, type, offset}], file_size, data_start}.
    Header only. ValueError on anything that is not a sane GGUF v2/v3 file."""
    size = os.path.getsize(path)
    if size < 24:
        raise ValueError("file too small to be a GGUF")
    with open(path, "rb", buffering=1 << 20) as f:
        r = _Reader(f, size)
        if r.read(4) != _MAGIC:
            raise ValueError("not a GGUF file (bad magic)")
        version = r.u32()
        if version not in (2, 3):
            raise ValueError(f"unsupported GGUF version {version}")
        n_tensors, n_kv = r.u64(), r.u64()
        if n_tensors > MAX_TENSORS:
            raise ValueError(f"{n_tensors} tensors exceeds the {MAX_TENSORS} cap")
        if n_kv > MAX_KV:
            raise ValueError(f"{n_kv} metadata entries exceeds the {MAX_KV} cap")
        # Each KV is at least 12 bytes, each tensor info at least 24: a count the
        # file cannot hold is corruption, caught before any loop runs.
        if n_kv * 12 + n_tensors * 24 > size:
            raise ValueError("metadata / tensor counts larger than the file")
        kv: dict[str, Any] = {}
        for _ in range(n_kv):
            key = r.string()
            kv[key] = _read_value(r, r.u32())
        tensors = []
        for _ in range(n_tensors):
            name = r.string()
            n_dims = r.u32()
            if not 1 <= n_dims <= MAX_DIMS:
                raise ValueError(f"tensor {name!r} has {n_dims} dimensions")
            dims = [r.u64() for _ in range(n_dims)]
            ttype, offset = r.u32(), r.u64()
            if any(d == 0 or d > 1 << 40 for d in dims) or math.prod(dims) > 1 << 48:
                raise ValueError(f"tensor {name!r} has impossible dimensions {dims}")
            tensors.append({"name": name, "dims": dims, "type": ttype, "offset": offset})
        align = kv.get("general.alignment")
        align = align if isinstance(align, int) and 0 < align <= 1 << 16 else 32
        data_start = -(-f.tell() // align) * align
    return {"version": version, "kv": kv, "tensors": tensors, "file_size": size, "data_start": data_start}


def _tensor_bytes(tensors: list[dict[str, Any]], file_size: int, data_start: int) -> list[int]:
    """Byte size of each tensor: from its type's block layout, else from the gap to
    the next tensor's offset (the last one runs to the end of the file)."""
    order = sorted(range(len(tensors)), key=lambda i: tensors[i]["offset"])
    gap = {}
    for k, i in enumerate(order):
        end = tensors[order[k + 1]]["offset"] if k + 1 < len(order) else file_size - data_start
        gap[i] = max(0, end - tensors[i]["offset"])
    out = []
    for i, t in enumerate(tensors):
        info = GGML_TYPES.get(t["type"])
        if info:
            _, blck, tsize = info
            out.append(-(-math.prod(t["dims"]) // blck) * tsize)
        else:
            out.append(gap[i])
    return out


def _num(v: Any) -> Optional[int]:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _kv_bytes_per_token(kv: dict[str, Any], arch: str, n_layers: int) -> tuple[int, str]:
    """(bytes per token of f16 KV cache, how it was derived)."""
    heads = kv.get(f"{arch}.attention.head_count")
    kv_heads = kv.get(f"{arch}.attention.head_count_kv", heads)
    emb = _num(kv.get(f"{arch}.embedding_length"))
    klen = _num(kv.get(f"{arch}.attention.key_length"))
    vlen = _num(kv.get(f"{arch}.attention.value_length"))
    if isinstance(heads, list):
        heads = max((h for h in heads if isinstance(h, (int, float))), default=None)
    if kv_heads is None or (not klen and not (emb and heads)):
        return 64 * 1024, "no head counts in the file — assumed 64 KiB/token"
    head_dim_k = klen or emb // int(heads)
    head_dim_v = vlen or head_dim_k
    if isinstance(kv_heads, list):
        per_layer = [int(h) for h in kv_heads if isinstance(h, (int, float))]
        total = sum(h * (head_dim_k + head_dim_v) for h in per_layer) * 2
        return int(total), f"per-layer KV heads, head dim {head_dim_k}, f16"
    layers = n_layers
    interval = _num(kv.get(f"{arch}.full_attention_interval"))
    if interval and interval > 1:      # hybrid linear-attention: only every Nth layer keeps a KV cache
        layers = -(-n_layers // interval)
    return int(layers * int(kv_heads) * (head_dim_k + head_dim_v) * 2), \
        f"{layers} attention layers x {int(kv_heads)} KV heads x dim {head_dim_k}, f16"


def estimate_kv_working_set(
    kv: dict[str, Any],
    arch: str,
    n_layers: int,
    ctx_size: int,
    parallel: int = 1,
    kv_factor: float = 1.0,
    active_requests: int = 1,
) -> dict[str, Any]:
    """Valkey-style KV + hybrid recurrent `S` working-set capacity model (with 30% headroom).

    Combines K/V attention cache footprint across attention layers with hybrid linear-attention
    recurrent state (`S`) estimates when `full_attention_interval > 1` or `ssm.state_size` exists.
    Also recommends `valkey_chunk_mb` <= 32 MiB to prevent IO/event-loop stalls.
    """
    n_layers = max(1, int(n_layers or 1))
    ctx_size = max(1, int(ctx_size or 8192))
    slots = max(1, int(parallel or 1))
    conc = max(1, int(active_requests or slots))
    per_tok_f16, how = _kv_bytes_per_token(kv, arch, n_layers)
    kv_bytes_per_req = int(ctx_size * per_tok_f16 * max(0.05, float(kv_factor)))

    # Hybrid linear-attention / DeltaNet / Mamba recurrent matrix `S` per non-full-attention layer
    interval = _num(kv.get(f"{arch}.full_attention_interval")) or 0
    ssm_inner = _num(kv.get(f"{arch}.ssm.inner_size")) or _num(kv.get(f"{arch}.embedding_length")) or 0
    ssm_state = _num(kv.get(f"{arch}.ssm.state_size")) or 0
    recurrent_layers = max(0, n_layers - (-(-n_layers // interval))) if interval > 1 else 0
    recurrent_per_req = 0
    if recurrent_layers > 0:
        d_state = ssm_state or 128
        d_inner = ssm_inner or 2048
        recurrent_per_req = recurrent_layers * d_inner * d_state * 2  # f16 state matrix S

    single_req_bytes = kv_bytes_per_req + recurrent_per_req
    working_set_bytes = single_req_bytes * conc
    headroom_bytes = int(working_set_bytes * 1.30)  # +30% burst headroom
    # Recommend chunk size <= 32 MiB to avoid large single-key event-loop / Valkey stalls
    raw_chunk_mb = max(4, min(32, int(max(1, single_req_bytes // (1 << 20)) // 4 or 8)))
    return {
        "ctx_size": ctx_size,
        "parallel": slots,
        "active_requests": conc,
        "kv_factor": round(float(kv_factor), 3),
        "per_token_f16_bytes": per_tok_f16,
        "kv_bytes_per_request": kv_bytes_per_req,
        "recurrent_layers": recurrent_layers,
        "recurrent_s_bytes_per_request": recurrent_per_req,
        "single_request_mib": round(single_req_bytes / _MIB, 2),
        "working_set_mib": round(working_set_bytes / _MIB, 2),
        "recommended_ram_mb": max(64, int(math.ceil(headroom_bytes / _MIB))),
        "valkey_chunk_mb": raw_chunk_mb,
        "how": how,
    }


def lmcache_capacity_estimate(path: str, ctx_size: Optional[int] = None,
                              parallel: int = 1, kv_factor: float = 1.0) -> dict[str, Any]:
    """Convenience header-only KV working-set & LMCache RAM capacity calculator."""
    h = read_header(path)
    kv = h["kv"]
    arch = str(kv.get("general.architecture") or "")
    n_layers = _num(kv.get(f"{arch}.block_count")) or 1
    ctx_len = _num(kv.get(f"{arch}.context_length")) or 8192
    ctx = int(ctx_size or min(ctx_len, 8192))
    return estimate_kv_working_set(kv, arch, n_layers, ctx, parallel=parallel, kv_factor=kv_factor)


def summarize(path: str, ctx_size: Optional[int] = None, free_vram_mib: Optional[int] = None,
              kv_factor: float = 1.0, unset_ctx_is_trained: bool = False) -> dict[str, Any]:
    """Facts and a starting config for a GGUF; header only.

    ctx_size    context the KV estimate is for (default min(model context, 8192)).
    free_vram_mib  VRAM to plan against (default: nvidia-smi now, else 12000).
    kv_factor   size of the KV cache relative to f16 (q8_0 is about 0.53, q4_0 about 0.28)."""
    h = read_header(path)
    kv, tensors = h["kv"], h["tensors"]
    arch = str(kv.get("general.architecture") or "")
    sizes = _tensor_bytes(tensors, h["file_size"], h["data_start"])

    n_layers = _num(kv.get(f"{arch}.block_count"))
    ctx_len = _num(kv.get(f"{arch}.context_length"))
    n_exp = _num(kv.get(f"{arch}.expert_count"))
    experts_per_layer: dict[int, int] = {}
    expert_total = dense_total = 0
    quants: dict[str, int] = {}
    mtp_bytes: dict[int, int] = {}  # block index -> bytes of its MTP (nextn) tensors
    for t, b in zip(tensors, sizes):
        qname = GGML_TYPES.get(t["type"], (f"type{t['type']}",))[0]
        quants[qname] = quants.get(qname, 0) + b
        if "nextn" in t["name"]:
            mb = _BLK_RE.match(t["name"])
            if mb:
                mtp_bytes[int(mb.group(1))] = mtp_bytes.get(int(mb.group(1)), 0) + b
        if _EXPERT_RE.search(t["name"]):
            expert_total += b
            m = _BLK_RE.match(t["name"])
            if m:
                experts_per_layer[int(m.group(1))] = experts_per_layer.get(int(m.group(1)), 0) + b
        else:
            dense_total += b

    out: dict[str, Any] = {
        "path": path,
        "gguf_version": h["version"],
        "architecture": arch,
        "name": kv.get("general.name"),
        "n_layers": n_layers,
        "context_length": ctx_len,
        "embedding_length": _num(kv.get(f"{arch}.embedding_length")),
        "expert_count": n_exp,
        "expert_used_count": _num(kv.get(f"{arch}.expert_used_count")),
        "expert_shared_count": _num(kv.get(f"{arch}.expert_shared_count")),
        "has_mtp": any("nextn" in t["name"] or "mtp" in t["name"] for t in tensors),
        "tensor_count": len(tensors),
        "mtp_blocks": {str(k): v for k, v in sorted(mtp_bytes.items())},
        "file_size_bytes": h["file_size"],
        "expert_bytes_total": expert_total,
        "expert_bytes_per_layer": {str(k): v for k, v in sorted(experts_per_layer.items())},
        "dense_bytes": dense_total,
        "quant_bytes": dict(sorted(quants.items(), key=lambda kvp: -kvp[1])),
    }

    out["kv_sizing"] = estimate_kv_working_set(
        kv, arch, n_layers or len(experts_per_layer) or 1,
        ctx_size or ((ctx_len or 8192) if unset_ctx_is_trained else min(ctx_len or 8192, 8192)),
        kv_factor=kv_factor,
    )

    if expert_total and (n_exp or 0) > 1:
        # llama-server loads the trained context for ctx_size 0; the tray estimate keeps the small default
        ctx = ctx_size or ((ctx_len or 8192) if unset_ctx_is_trained else min(ctx_len or 8192, 8192))
        if free_vram_mib is None:
            from llamacpp import vram
            free_vram_mib = vram.free_vram_mib()
            free_src = "nvidia-smi" if free_vram_mib is not None else "assumed"
            free_vram_mib = free_vram_mib if free_vram_mib is not None else 12000
        else:
            free_src = "given"
        per_tok, kv_how = _kv_bytes_per_token(kv, arch, n_layers or len(experts_per_layer))
        dense_mib = dense_total / _MIB
        kv_mib = ctx * per_tok * max(0.05, kv_factor) / _MIB
        headroom = 1500
        budget = free_vram_mib - dense_mib - kv_mib - headroom
        n_moe_layers = len(experts_per_layer) or (n_layers or 0)
        avg_layer = expert_total / max(1, n_moe_layers) / _MIB
        fit = max(0, min(n_moe_layers, int(budget // avg_layer))) if avg_layer > 0 else 0
        cache = max(0, int(budget * 0.7))
        out["suggested"] = {
            "n_cpu_moe": n_moe_layers - fit,
            "n_moe_layers": n_moe_layers,
            "moe_cache_mib": cache,
            "ctx_size": ctx,
            "free_vram_mib": int(free_vram_mib),
            "explanation": (
                f"{free_vram_mib} MiB free ({free_src}) - dense {dense_mib:.0f} - KV {kv_mib:.0f} "
                f"(ctx {ctx}; {kv_how}) - {headroom} headroom = {budget:.0f} MiB for experts. "
                f"At ~{avg_layer:.0f} MiB of experts per layer {fit} of {n_moe_layers} layers fit "
                f"(n_cpu_moe {n_moe_layers - fit}); with all experts on the CPU, cache 70% = {cache} MiB."),
        }
    return out


def format_summary(s: dict[str, Any]) -> str:
    """Plain-text rendering of summarize() for the tray."""
    g = lambda b: f"{b / (1 << 30):.2f} GiB"
    lines = [
        f"{s.get('name') or os.path.basename(s['path'])}  ({s['architecture'] or 'unknown arch'}, GGUF v{s['gguf_version']})",
        f"layers {s['n_layers']}   context {s['context_length']}   embedding {s['embedding_length']}   "
        f"tensors {s['tensor_count']}   MTP/nextn: {'yes' if s['has_mtp'] else 'no'}",
        f"file {g(s['file_size_bytes'])}   dense {g(s['dense_bytes'])}   routed experts {g(s['expert_bytes_total'])}",
    ]
    if s.get("mtp_blocks"):
        lines.append("MTP layer: block " + ", ".join(f"{k} ({v / (1 << 20):.0f} MiB)" for k, v in s["mtp_blocks"].items()) +
                     " - 'MTP layer to CPU' keeps it in RAM (saves that much VRAM, each drafted token is then computed on the CPU)")
    if s.get("expert_count"):
        lines.append(f"experts {s['expert_count']}  used/token {s['expert_used_count']}  shared {s['expert_shared_count'] or 0}")
    lines.append("quant (by bytes): " + ", ".join(f"{k} {g(v)}" for k, v in s["quant_bytes"].items()))
    ks = s.get("kv_sizing")
    if ks:
        lines.append(
            f"KV working set @ ctx {ks['ctx_size']}: {ks['single_request_mib']:.1f} MiB/req "
            f"(recommend lmcache_ram_mb >= {ks['recommended_ram_mb']} MiB w/ 30% headroom, "
            f"chunk <= {ks['valkey_chunk_mb']} MiB)"
        )
    sg = s.get("suggested")
    if sg:
        lines += ["", f"suggested: n_cpu_moe {sg['n_cpu_moe']}   moe_cache_mib {sg['moe_cache_mib']}", sg["explanation"]]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m llamacpp.gguf_info", description="Summarise a GGUF header (read-only).")
    ap.add_argument("path")
    ap.add_argument("--ctx", type=int, default=None, help="context size for the KV estimate")
    ap.add_argument("--free-mib", type=int, default=None, help="free VRAM to plan against (default: nvidia-smi)")
    a = ap.parse_args(argv)
    try:
        print(json.dumps(summarize(a.path, a.ctx, a.free_mib), indent=2))
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
