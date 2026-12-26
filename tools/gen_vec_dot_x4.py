"""Generate four-row variants of ggml's AVX2 quantized dot products (ggml/src/ggml-cpu/arch/x86/quants-x4.inc).

MUL_MAT_ID on the CPU (the missed experts of the MoE hybrid) multiplies many weight rows by ONE activation vector. A four-row kernel walks the
activation once per block for four rows, so its bytes stay in registers / L1 and the four rows run as independent chains.

The generated function is the upstream single-row AVX2 code, copied: per block of the main loop the body runs for row 0, 1, 2, 3, each with its
own accumulators. Every row therefore does exactly the operations of the single-row kernel in the same order: results are bit-identical
(tests/test-vec-dot-x4.cpp proves it per type). The hand-written IQ4_XS / IQ3_S kernels in quants.c take precedence in the dispatch table.

usage: python tools/gen_vec_dot_x4.py [CHECKOUT]     (default build/llama.cpp) - run again after every rebase: the source it copies changes.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

# (function suffix, ggml type)
# Only the types measured faster than the single-row kernel on BOTH runs of tests/test-vec-dot-x4 --bench (1 thread pinned to a P-core,
# and 8 threads on the P-cores; Core Ultra 9 275HX, 2026-12-04). Every other type was slower with four rows (K quants 10-30%): the
# single-row kernels are limited by instructions per weight, not by the activation loads, and four rows of state do not fit 16 registers.
# Before adding a type back, run the bench both ways.
KERNELS = [
    ("q4_0_q8_0", "GGML_TYPE_Q4_0"), ("q4_1_q8_1", "GGML_TYPE_Q4_1"), ("q5_0_q8_0", "GGML_TYPE_Q5_0"),
]
# hand-written in quants.c (IQ4_XS, IQ3_S, IQ3_XXS, IQ2_S, IQ2_XXS: shared-activation four-row loops)
HAND = [("iq4_xs_q8_K", "GGML_TYPE_IQ4_XS"), ("iq3_s_q8_K", "GGML_TYPE_IQ3_S"), ("iq3_xxs_q8_K", "GGML_TYPE_IQ3_XXS"), ("iq2_s_q8_K", "GGML_TYPE_IQ2_S"), ("iq2_xxs_q8_K", "GGML_TYPE_IQ2_XXS")]

LOOP_VARS = {"i", "ib", "ibl"}
DECL = re.compile(r"^\s+(?:static\s+)?(?:const\s+)?(?:unsigned\s+)?\w+(?:\s+GGML_RESTRICT)?[\s\*]+(\w+)\s*(\[[^\]]*\])?\s*(=|;)")
X_DECL = re.compile(r"^\s+const\s+(block_\w+)\s*\*\s*(?:GGML_RESTRICT\s+)?x\s*=\s*vx\s*;")


class Skip(Exception):
    pass


def function_lines(src: list[str], name: str) -> list[str]:
    start = next((i for i, l in enumerate(src) if l.startswith(f"void ggml_vec_dot_{name}(")), None)
    if start is None:
        raise Skip("function not found")
    end = next(i for i in range(start + 1, len(src)) if src[i] == "}")
    return src[start + 1:end]


def split_avx2(body: list[str]) -> tuple[list[str], list[str], list[str]]:
    """(lines before the #if, the AVX2 branch, lines after the chain's #endif)."""
    a = next((i for i, l in enumerate(body) if re.match(r"#if\s+defined\s*\(?\s*__AVX2__", l)), None)
    if a is None:
        raise Skip("no AVX2 branch")
    depth, b, e = 0, None, None
    for i in range(a + 1, len(body)):
        l = body[i]
        if re.match(r"#\s*if", l):
            depth += 1
        elif depth == 0 and re.match(r"#\s*(elif|else)", l) and b is None:
            b = i
        elif re.match(r"#\s*endif", l):
            if depth == 0:
                e = i
                break
            depth -= 1
    if e is None:
        raise Skip("unbalanced preprocessor")
    return body[:a], body[a + 1:(b if b is not None else e)], body[e + 1:]


def split_loop(sec: list[str]) -> tuple[list[str], str, list[str], list[str]]:
    """(lines before the main loop, its header line, its body, lines after it)."""
    a = next((i for i, l in enumerate(sec) if re.match(r"    for\s*\(.*\{\s*$", l)), None)
    if a is None:
        raise Skip("no main loop")
    depth = 0
    for i in range(a, len(sec)):
        depth += sec[i].count("{") - sec[i].count("}")
        if depth == 0:
            return sec[:a], sec[a], sec[a + 1:i], sec[i + 1:]
    raise Skip("unbalanced loop")


def clean(lines: list[str]) -> list[str]:
    out = []
    for l in lines:
        if re.match(r"\s*UNUSED\(", l) or re.match(r"\s*assert\(nrc == 1\)", l) or X_DECL.match(l):
            continue
        out.append(l)
    return out


def generate(src: list[str], name: str) -> str:
    body = function_lines(src, name)
    head, sec, tail = split_avx2(body)
    xtype = next((m.group(1) for l in head + sec if (m := X_DECL.match(l))), None)
    if xtype is None:
        raise Skip("no block type for x")
    pre, loop_head, loop_body, post = split_loop(sec)
    text_all = "\n".join(loop_body + post + tail)
    for bad in ("continue;", "return;", "goto "):
        if bad in text_all:
            raise Skip(f"control flow ({bad.strip()})")

    # state = declared before the loop, assigned in or after it: one copy per row
    decl_lines = clean(head) + clean(pre)
    state = []
    for l in decl_lines:
        m = DECL.match(l)
        if not m or m.group(1) in LOOP_VARS or m.group(1) in ("x", "y", "nb"):
            continue
        v = m.group(1)
        if re.search(rf"(?<![\w.>])\b{v}\b\s*(\[[^\]]*\]\s*)?(\+=|-=|\*=|=(?!=))", text_all):
            if m.group(2):
                raise Skip(f"array state {v}")
            state.append(v)
    if not state:
        raise Skip("no accumulator found")
    # a declaration that refers to a per-row variable (a pointer alias into it) is per row too
    changed = True
    while changed:
        changed = False
        for l in decl_lines:
            m = DECL.match(l)
            if not m or m.group(1) in state or "=" not in l:
                continue
            rhs = l.split("=", 1)[1]
            if any(re.search(r"\b" + re.escape(sv) + r"\b", rhs) for sv in state):
                state.append(m.group(1))
                changed = True
    pat = re.compile(r"\b(" + "|".join(map(re.escape, state)) + r")\b")

    def row(lines: list[str], r: int, out_s: bool = False) -> list[str]:
        res = []
        for l in lines:
            l = pat.sub(lambda m: f"{m.group(1)}__{r}", l)
            if out_s:
                l = re.sub(r"\*s\b", f"s[{r}]", l)
            res.append(l)
        return res

    o: list[str] = []
    o.append(f"static void ggml_vec_dot_{name}_x4(int n, float * GGML_RESTRICT s, const void * GGML_RESTRICT vx, size_t bx, const void * GGML_RESTRICT vy) {{")
    for r in range(4):
        o.append(f"    const {xtype} * GGML_RESTRICT x4r{r} = (const {xtype} *) ((const char *) vx + {r}*bx);")
    for l in decl_lines:
        m = DECL.match(l)
        if m and m.group(1) in state:
            if not l.rstrip().endswith(";"):
                raise Skip(f"multi-line state declaration {m.group(1)}")
            for r in range(4):
                o += row([l], r)
        else:
            o.append(l)
    o.append(loop_head)
    for r in range(4):
        o.append(f"        {{ const {xtype} * GGML_RESTRICT x = x4r{r};")
        o += row(loop_body, r)
        o.append("        }")
    o.append("    }")
    uses_loop_var = any(re.search(r"\b(ib|i)\b", l) for l in tail)
    for r in range(4):
        o.append(f"    {{ const {xtype} * GGML_RESTRICT x = x4r{r}; (void) x;")
        if uses_loop_var and re.search(r"\bint ib\b", "\n".join(decl_lines)):
            o.append("        const int ib_x4_keep = ib;")
        o += row(clean(post), r, out_s=True)
        o += row(clean(tail), r, out_s=True)
        if uses_loop_var and re.search(r"\bint ib\b", "\n".join(decl_lines)):
            o.append("        ib = ib_x4_keep;")
        o.append("    }")
    o.append("}")
    return "\n".join(o) + "\n"


def main() -> int:
    repo = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "build" / "llama.cpp"
    qc = repo / "ggml/src/ggml-cpu/arch/x86/quants.c"
    src = qc.read_bytes().replace(b"\r\n", b"\n").decode("utf-8").split("\n")
    out = [
        "// GENERATED by telecode tools/gen_vec_dot_x4.py from the single-row AVX2 kernels of quants.c - do not edit, regenerate.",
        "// Four weight rows (vx, vx + bx, vx + 2*bx, vx + 3*bx) against one activation vector; s[r] is bit-identical to the single-row call.",
        "// Included at the end of quants.c (it uses that file's static helpers).",
        "",
        "#if defined(__AVX2__)",
        "",
    ]
    done, skipped = [], []
    for name, typ in KERNELS:
        try:
            out.append(generate(src, name))
            done.append((name, typ))
        except Skip as e:
            skipped.append((name, str(e)))
    out.append("ggml_vec_dot_x4_t ggml_cpu_get_vec_dot_x4(enum ggml_type type) {")
    out.append("    // GGML_CPU_VEC_DOT_X4=0 turns the four-row kernels off (the bit-identity test compares both ways)")
    out.append("    static int enabled = -1;")
    out.append("    if (enabled < 0) {")
    out.append("        const char * e = getenv(\"GGML_CPU_VEC_DOT_X4\");")
    out.append("        enabled = (e != NULL && e[0] == '0') ? 0 : 1;")
    out.append("    }")
    out.append("    if (!enabled) {")
    out.append("        return NULL;")
    out.append("    }")
    out.append("    switch (type) {")
    for name, typ in HAND + done:
        out.append(f"        case {typ}: return ggml_vec_dot_{name}_x4;")
    out.append("        default: return NULL;")
    out.append("    }")
    out.append("}")
    out.append("")
    out.append("#endif // __AVX2__")
    out.append("")
    dst = repo / "ggml/src/ggml-cpu/arch/x86/quants-x4.inc"
    dst.write_bytes("\n".join(out).encode("utf-8"))
    print(f"wrote {dst}: {len(done)} generated + {len(HAND)} hand-written")
    for name, why in skipped:
        print(f"  SKIPPED {name}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
