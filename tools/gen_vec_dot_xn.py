"""Generate multi-token variants of ggml's AVX2 quantized dot products (ggml/src/ggml-cpu/arch/x86/quants-xn.inc).

MUL_MAT_ID on the CPU (the experts the MoE hybrid leaves in RAM) multiplies each expert row by the few tokens routed to that expert. While
drafts are verified that is 2..7 tokens per expert; ggml-cpu calls the single-row kernel once per (row, token), so the weights are unpacked
(grid lookups, sign masks, nibble splits, scales) again for every token. Upstream's tiled path (ggml-cpu/tiled) takes over from 8 tokens.

The generated kernel ggml_vec_dot_<type>_xn<N> is the upstream single-row AVX2 code with a taint split: every statement that depends on
the activations (y / vy) runs once per token with its own copies of the variables, every statement that only touches the weights runs once.
Each token therefore does exactly the operations of the single-row kernel, in the same order, on the same values: s[t] is bit-identical to
the single-row call with vy[t] (tests/test-vec-dot-x4.cpp proves it per type and token count, with GGML_CPU_VEC_DOT_XN=0 as the reference).

usage: python tools/gen_vec_dot_xn.py [CHECKOUT]     (default build/llama.cpp) - run again after every rebase: the source it copies changes.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

NS = (2, 3, 4, 8)  # token counts generated; the caller takes the largest enabled one that fits, e.g. 7 = 4 + 3, 6 = 4 + 2
# per (type, token count) on/off from measurements: tools/vec_dot_xn_wins.json {"iq3_s_q8_K": [2, 3, 4, 8], ...}; a type missing
# from the file has every count on. Only counts measured faster than the single-row kernel on every run belong in it.
WINS = Path(__file__).resolve().parent / "vec_dot_xn_wins.json"

# (function to copy, generated name, ggml type, block type of x or None when the function declares x itself)
# Every AVX2 single-row kernel of quants.c. For IQ3_S / IQ4_XS group F's leaner row helpers are copied (they are what the single-row
# kernels run).
KERNELS = [
    ("ggml_vec_dot_q1_0_q8_0", "q1_0_q8_0", "GGML_TYPE_Q1_0"),
    ("ggml_vec_dot_q2_0_q8_0", "q2_0_q8_0", "GGML_TYPE_Q2_0"),
    ("ggml_vec_dot_q4_0_q8_0", "q4_0_q8_0", "GGML_TYPE_Q4_0"),
    ("ggml_vec_dot_q4_1_q8_1", "q4_1_q8_1", "GGML_TYPE_Q4_1"),
    ("ggml_vec_dot_mxfp4_q8_0", "mxfp4_q8_0", "GGML_TYPE_MXFP4"),
    ("ggml_vec_dot_nvfp4_q8_0", "nvfp4_q8_0", "GGML_TYPE_NVFP4"),
    ("ggml_vec_dot_q5_0_q8_0", "q5_0_q8_0", "GGML_TYPE_Q5_0"),
    ("ggml_vec_dot_q5_1_q8_1", "q5_1_q8_1", "GGML_TYPE_Q5_1"),
    ("ggml_vec_dot_q8_0_q8_0", "q8_0_q8_0", "GGML_TYPE_Q8_0"),
    ("ggml_vec_dot_tq1_0_q8_K", "tq1_0_q8_K", "GGML_TYPE_TQ1_0"),
    ("ggml_vec_dot_tq2_0_q8_K", "tq2_0_q8_K", "GGML_TYPE_TQ2_0"),
    ("ggml_vec_dot_q2_K_q8_K", "q2_K_q8_K", "GGML_TYPE_Q2_K"),
    ("ggml_vec_dot_q3_K_q8_K", "q3_K_q8_K", "GGML_TYPE_Q3_K"),
    ("ggml_vec_dot_q4_K_q8_K", "q4_K_q8_K", "GGML_TYPE_Q4_K"),
    ("ggml_vec_dot_q5_K_q8_K", "q5_K_q8_K", "GGML_TYPE_Q5_K"),
    ("ggml_vec_dot_q6_K_q8_K", "q6_K_q8_K", "GGML_TYPE_Q6_K"),
    ("ggml_vec_dot_iq2_xxs_q8_K", "iq2_xxs_q8_K", "GGML_TYPE_IQ2_XXS"),
    ("ggml_vec_dot_iq2_xs_q8_K", "iq2_xs_q8_K", "GGML_TYPE_IQ2_XS"),
    ("ggml_vec_dot_iq2_s_q8_K", "iq2_s_q8_K", "GGML_TYPE_IQ2_S"),
    ("ggml_vec_dot_iq3_xxs_q8_K", "iq3_xxs_q8_K", "GGML_TYPE_IQ3_XXS"),
    ("ggml_vec_dot_iq3_s_q8_K_row", "iq3_s_q8_K", "GGML_TYPE_IQ3_S"),
    ("ggml_vec_dot_iq1_s_q8_K", "iq1_s_q8_K", "GGML_TYPE_IQ1_S"),
    ("ggml_vec_dot_iq1_m_q8_K", "iq1_m_q8_K", "GGML_TYPE_IQ1_M"),
    ("ggml_vec_dot_iq4_nl_q8_0", "iq4_nl_q8_0", "GGML_TYPE_IQ4_NL"),
    ("ggml_vec_dot_iq4_xs_q8_K_row", "iq4_xs_q8_K", "GGML_TYPE_IQ4_XS"),
]

IDENT = re.compile(r"(?<![\w.])(?<!->)\b([A-Za-z_]\w*)\b")
KEYWORDS = {
    "const", "static", "unsigned", "signed", "int", "float", "double", "char", "short", "long", "void", "for", "if", "else", "while", "do",
    "return", "sizeof", "struct", "GGML_RESTRICT", "inline", "volatile", "break", "continue", "true", "false", "NULL",
}
ASSIGN = re.compile(r"^\s*\**\s*\(?\s*([A-Za-z_]\w*)\s*\)?\s*(\[[^=]*\])?\s*(\+=|-=|\*=|/=|\|=|&=|\^=|<<=|>>=|=(?!=))")
INCDEC = re.compile(r"(\+\+|--)\s*([A-Za-z_]\w*)|([A-Za-z_]\w*)\s*(\+\+|--)")
CALL_OUT = re.compile(r"^\s*(memcpy|memset|_mm256_storeu_si256|_mm_storeu_si128|_mm256_store_si256|_mm_store_si128|_mm256_storeu_ps)\s*\(\s*\(?[^,]*?&?\s*([A-Za-z_]\w*)")


class Skip(Exception):
    pass


def function_body(src: str, name: str) -> tuple[str, str]:
    """(signature line, body text between the outer braces)."""
    m = re.search(r"^(?:static\s+inline\s+|static\s+)?(?:void|float)\s+" + re.escape(name) + r"\s*\(([^)]*)\)\s*\{", src, re.M)
    if not m:
        raise Skip("function not found")
    i, depth = m.end(), 1
    while depth:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        i += 1
    return m.group(1), src[m.end():i - 1]


def avx2_branch(body: str) -> tuple[str, str, str]:
    """(text before the AVX2 #if, text of the AVX2 branch, text after the chain's #endif: remainder loops and the store of the
    result); the whole body when it has no #if (row helpers)."""
    lines = body.split("\n")
    a = next((k for k, l in enumerate(lines) if re.match(r"\s*#\s*if\s+defined\s*\(?\s*__AVX2__\s*\)?\s*(\|\|.*)?$", l)), None)
    if a is None:
        if re.search(r"^\s*#\s*if", body, re.M) and "__AVX2__" in body:
            raise Skip("AVX2 branch not first")
        return "", body, ""
    depth = 0
    b = None
    for k in range(a + 1, len(lines)):
        l = lines[k]
        if re.match(r"\s*#\s*if", l):
            depth += 1
        elif re.match(r"\s*#\s*(elif|else)", l) and depth == 0 and b is None:
            b = k
        elif re.match(r"\s*#\s*endif", l):
            if depth == 0:
                return "\n".join(lines[:a]), "\n".join(lines[a + 1:(b if b is not None else k)]), "\n".join(lines[k + 1:])
            depth -= 1
    raise Skip("unbalanced preprocessor")


def strip_comments(t: str) -> str:
    t = re.sub(r"/\*.*?\*/", " ", t, flags=re.S)
    return re.sub(r"//[^\n]*", "", t)


def expand_local_macros(text: str) -> str:
    """Expand the function-like macros a kernel defines (and #undefs) in its own body, so the taint split sees the statements they
    hold. Object-like macros and macros not undefined in the body are left alone."""
    lines = text.split("\n")
    out: list[str] = []
    macros: dict[str, tuple[list[str], str]] = {}
    k = 0
    while k < len(lines):
        m = re.match(r"\s*#\s*define\s+([A-Za-z_]\w*)\(([^)]*)\)\s*(.*)$", lines[k])
        if m:
            body = m.group(3)
            while body.rstrip().endswith("\\") and k + 1 < len(lines):
                body = body.rstrip()[:-1] + "\n"
                k += 1
                body += lines[k]
            macros[m.group(1)] = ([a.strip() for a in m.group(2).split(",") if a.strip()], body)
            k += 1
            continue
        m = re.match(r"\s*#\s*undef\s+([A-Za-z_]\w*)\s*$", lines[k])
        if m and m.group(1) in macros:
            k += 1
            continue
        out.append(lines[k])
        k += 1
    text = "\n".join(out)
    for name, (params, body) in macros.items():
        while True:
            m = re.search(r"\b" + re.escape(name) + r"\s*\(", text)
            if not m:
                break
            i, depth, args, cur = m.end(), 1, [], ""
            while depth:
                c = text[i]
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
                if c == "," and depth == 1:
                    args.append(cur.strip())
                    cur = ""
                else:
                    cur += c
                i += 1
            args.append(cur.strip())
            if len(args) != len(params):
                raise Skip(f"macro {name}: {len(args)} arguments for {len(params)} parameters")
            exp = body
            for p_, a_ in zip(params, args):
                exp = re.sub(r"\b" + re.escape(p_) + r"\b", lambda _m, a_=a_: f"({a_})" if not re.fullmatch(r"\w+", a_) else a_, exp)
            text = text[:m.start()] + exp + text[i + 1:]
    return text


def items(text: str) -> list[tuple[str, str]]:
    """Split C into ('pp', line) / ('open', header) / ('close', '') / ('stmt', text)."""
    out: list[tuple[str, str]] = []
    cur = ""
    par = 0
    init = 0  # brace depth inside an initializer (= { ... })
    lines = text.split("\n")
    k = 0
    while k < len(lines):
        line = lines[k]
        if not cur.strip() and re.match(r"\s*#", line):
            pp = line
            while pp.rstrip().endswith("\\") and k + 1 < len(lines):
                k += 1
                pp += "\n" + lines[k]
            out.append(("pp", pp.strip()))
            k += 1
            continue
        for c in line + "\n":
            if c == "(":
                par += 1
            elif c == ")":
                par -= 1
            if par == 0 and init == 0 and c == "{":
                if re.search(r"=\s*$", cur):
                    init = 1
                    cur += c
                    continue
                out.append(("open", cur.strip()))
                cur = ""
                continue
            if init:
                if c == "{":
                    init += 1
                elif c == "}":
                    init -= 1
                cur += c
                continue
            if par == 0 and c == "}":
                if cur.strip():
                    raise Skip("statement without ;")
                out.append(("close", ""))
                cur = ""
                continue
            if par == 0 and c == ";":
                out.append(("stmt", (cur + ";").strip()))
                cur = ""
                continue
            cur += c
        k += 1
    if cur.strip():
        raise Skip("trailing text")
    return out


def idents(t: str) -> set[str]:
    t = re.sub(r'"[^"]*"', "", t)
    return {m.group(1) for m in IDENT.finditer(t)} - KEYWORDS


def declared(stmt: str) -> list[str]:
    """Names a declaration statement declares (empty for non-declarations)."""
    s = stmt.rstrip(";").strip()
    s = re.sub(r"^(static\s+|const\s+)+", "", s)
    m = re.match(r"^((?:unsigned\s+|signed\s+)?[A-Za-z_]\w*)((?:\s*\*\s*|\s+)(?:const\s+|GGML_RESTRICT\s+)*)+", s)
    if not m or m.group(1) in ("return",) or re.match(r"^[A-Za-z_]\w*\s*(\[|=|\+|-|\*=|\(|\.)", s):
        return []
    rest = s[m.end():]
    names = []
    depth = 0
    part = ""
    for c in rest + ",":
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        if c == "," and depth == 0:
            mm = re.match(r"\s*\**\s*(?:const\s+|GGML_RESTRICT\s+)*([A-Za-z_]\w*)", part)
            if mm:
                names.append(mm.group(1))
            part = ""
            continue
        part += c
    return names


def writes(stmt: str) -> set[str]:
    w = set(declared(stmt))
    if not w:
        m = ASSIGN.match(stmt)
        if m:
            w.add(m.group(1))
        m = CALL_OUT.match(stmt)
        if m:
            w.add(m.group(2))
    for m in INCDEC.finditer(stmt):
        w.add(m.group(2) or m.group(3))
    return w


def generate(src: str, fn: str, name: str, n_tok: int) -> str:
    params, body = function_body(src, fn)
    body = expand_local_macros(strip_comments(body))
    is_row = fn.endswith("_row")
    head, sec, tail = avx2_branch(body)
    its = items(head) + [("pp", "/*avx2*/")] + items(sec) + items(tail)
    # drop the single-row bookkeeping
    keep = []
    for kind, t in its:
        if kind == "stmt" and (re.match(r"(UNUSED|assert|GGML_UNUSED)\s*\(", t)):
            continue
        keep.append((kind, t))
    its = [x for x in keep if x != ("pp", "/*avx2*/")]
    for kind, t in its:
        if kind == "stmt" and re.search(r"\b(goto|continue)\b", t):
            raise Skip("control flow")

    tainted = {"y", "vy", "s"}
    changed = True
    while changed:
        changed = False
        for kind, t in its:
            if kind == "stmt":
                ids = idents(t)
                w = writes(t)
                if (ids | w) & tainted and not w <= tainted:
                    tainted |= w
                    changed = True
    # control flow must not depend on the activations
    for kind, t in its:
        if kind == "open" and idents(t) & tainted:
            raise Skip(f"activation-dependent control: {t[:60]}")
        if kind == "stmt" and t.startswith("return") and not is_row:
            raise Skip("early return")
    pat = re.compile(r"(?<![\w.])(?<!->)\b(" + "|".join(sorted(map(re.escape, tainted), key=len, reverse=True)) + r")\b")

    def per_token(t: str, k: int) -> str:
        if is_row and t.startswith("return"):
            t = "*s = " + t[len("return"):].strip()
        return pat.sub(lambda m: f"{m.group(1)}__t{k}", t)

    xtype = None
    if is_row:
        mx = re.search(r"const\s+(block_\w+)\s*\*\s*(?:GGML_RESTRICT\s+)?x\b", params)
        if not mx:
            raise Skip("row helper without x")
        xtype = mx.group(1)

    o: list[str] = []
    o.append(f"static void ggml_vec_dot_{name}_xn{n_tok}(int n, float * GGML_RESTRICT s, const void * GGML_RESTRICT vx, const void * const * GGML_RESTRICT vy) {{")
    for k in range(n_tok):
        o.append(f"    float * GGML_RESTRICT s__t{k} = s + {k};")
    if is_row:
        o.append("    const int nb = n / QK_K;")
        o.append(f"    const {xtype} * GGML_RESTRICT x = (const {xtype} *) vx;")
        for k in range(n_tok):
            o.append(f"    const block_q8_K * GGML_RESTRICT y__t{k} = (const block_q8_K *) vy[{k}];")
    else:
        for k in range(n_tok):
            o.append(f"    const void * GGML_RESTRICT vy__t{k} = vy[{k}];")
    o.append("    (void) n;")
    ind = 1
    for kind, t in its:
        pad = "    " * ind
        if kind == "pp":
            o.append(t)
        elif kind == "open":
            o.append(pad + (t + " {" if t else "{"))
            ind += 1
        elif kind == "close":
            ind -= 1
            o.append("    " * ind + "}")
        else:
            ids = idents(t) | writes(t)
            if ids & tainted:
                for k in range(n_tok):
                    o.append(pad + per_token(t, k))
            else:
                o.append(pad + t)
    o.append("}")
    if ind != 1:
        raise Skip("unbalanced braces")
    return "\n".join(o) + "\n"


def main() -> int:
    repo = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "build" / "llama.cpp"
    qc = repo / "ggml/src/ggml-cpu/arch/x86/quants.c"
    src = qc.read_bytes().replace(b"\r\n", b"\n").decode("utf-8")
    out = [
        "// GENERATED by telecode tools/gen_vec_dot_xn.py from the single-row AVX2 kernels of quants.c - do not edit, regenerate.",
        "// One weight row (vx) against N activation vectors vy[0..N-1]; s[t] is bit-identical to the single-row call with vy[t]:",
        "// statements on the activations run once per token, statements only on the weights run once.",
        "// Included at the end of quants.c (it uses that file's static helpers and tables).",
        "",
        "#if defined(__AVX2__)",
        "",
    ]
    done, skipped = [], []
    for fn, name, typ in KERNELS:
        try:
            gens = [generate(src, fn, name, n) for n in NS]
            out += gens
            done.append((name, typ))
        except Skip as e:
            skipped.append((name, str(e)))
    out.append("ggml_vec_dot_xn_t ggml_cpu_get_vec_dot_xn(enum ggml_type type, int n_tok) {")
    out.append("    // GGML_CPU_VEC_DOT_XN=0 turns the multi-token kernels off (the bit-identity test compares both ways)")
    out.append("    static int enabled = -1;")
    out.append("    if (enabled < 0) {")
    out.append("        const char * e = getenv(\"GGML_CPU_VEC_DOT_XN\");")
    out.append("        enabled = (e != NULL && e[0] == '0') ? 0 : 1;")
    out.append("    }")
    out.append("    if (!enabled) {")
    out.append("        return NULL;")
    out.append("    }")
    out.append("    switch (type) {")
    import json
    wins = json.loads(WINS.read_text(encoding="utf-8")) if WINS.exists() else {}
    wins_k = {k: v for k, v in wins.items() if not k.startswith("_")}
    for name, typ in done:
        on = [n for n in NS if name not in wins_k or n in wins_k[name]]
        if not on:
            continue
        out.append(f"        case {typ}: return " + " : ".join(f"n_tok == {n} ? ggml_vec_dot_{name}_xn{n}" for n in on) + " : NULL;")
    out.append("        default: return NULL;")
    out.append("    }")
    out.append("}")
    out.append("")
    # upstream's tiled path takes every expert with 8+ tokens; below the measured crossover the kernels above are faster
    tf = wins.get("_tiled_from", {})
    out.append("// tokens per expert from which upstream's tiled path (ggml-cpu/tiled) is taken; below it the kernels above run. The crossover")
    out.append("// per type is measured (tools/vec_dot_xn_wins.json \"_tiled_from\"); 8 = upstream. GGML_CPU_XN_TILED_FROM=N sets N for every type.")
    out.append("int ggml_cpu_xn_tiled_from(enum ggml_type type) {")
    out.append("    static int forced = -1;")
    out.append("    if (forced < 0) {")
    out.append("        const char * e = getenv(\"GGML_CPU_XN_TILED_FROM\");")
    out.append("        forced = e != NULL ? atoi(e) : 0;")
    out.append("    }")
    out.append("    if (ggml_cpu_get_vec_dot_xn(type, 8) == NULL) {")
    out.append("        return 8;")
    out.append("    }")
    out.append("    if (forced > 0) {")
    out.append("        return forced;")
    out.append("    }")
    out.append("    switch (type) {")
    for name, typ in done:
        if name in tf and int(tf[name]) != 8:
            out.append(f"        case {typ}: return {int(tf[name])};")
    out.append("        default: return 8;")
    out.append("    }")
    out.append("}")
    out.append("")
    out.append("#endif // __AVX2__")
    out.append("")
    dst = repo / "ggml/src/ggml-cpu/arch/x86/quants-xn.inc"
    dst.write_bytes("\n".join(out).encode("utf-8"))
    print(f"wrote {dst}: {len(done)} types x N={NS}")
    for name, why in skipped:
        print(f"  SKIPPED {name}: {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
