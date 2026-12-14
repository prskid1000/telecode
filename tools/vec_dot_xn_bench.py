"""Measure the CPU multi-token dot products (patch 0007, `quants-xn.inc`) and write tools/vec_dot_xn_wins.json.

Runs llama.cpp's `test-vec-dot-x4 --bench THREADS TOKENS` (a CPU build of the patched tree) and scores it:
  - 2..8 tokens per expert, xn on vs off (GGML_CPU_VEC_DOT_XN=1/0), ROUNDS alternating rounds: a token count is a win for a type
    when xn is faster in every round (2..4) or by 5 % or more at 8 against the single-row path with upstream's tiled path off;
  - 16 / 32 / 64 tokens, tiled (GGML_CPU_XN_TILED_FROM=8, upstream's crossover) vs xn (crossover pushed out of reach): `_tiled_from`
    per type = the first count where tiled was not 3 % faster than xn, 9 = only 8 itself; types tiled does not handle are left out.
The json is what tools/gen_vec_dot_xn.py reads (`python tools/gen_vec_dot_xn.py` regenerates quants-xn.inc from it).

usage: python tools/vec_dot_xn_bench.py --exe D:/q9/build-cpu/bin/test-vec-dot-x4.exe [--threads 8] [--rounds 3] [--out DIR]
                                       [--write tools/vec_dot_xn_wins.json] [--score-only]
Run it on a quiet machine with nothing else loaded (a kernel bench measures microseconds; it does not load a model).
"""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
COUNTS = ("2", "3", "4", "5", "6", "7", "8", "8nt")
LINE = re.compile(r"(\S+)\s+([\d.]+) us\s+([\d.]+) us/token")


def bench(exe: str, threads: int, tokens: int, env: dict, path: str) -> None:
    e = dict(os.environ)
    e.update(env)
    with open(path, "w", encoding="utf-8") as f:
        subprocess.run([exe, "--bench", str(threads), str(tokens)], stdout=f, stderr=subprocess.STDOUT, env=e, check=False)


def read(path: str) -> dict:
    d = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            m = LINE.match(line)
            if m:
                d[m.group(1).lower()] = float(m.group(3))
    return d


def run(a) -> None:
    for r in range(1, a.rounds + 1):
        for t in COUNTS[:-1]:
            for m in (0, 1):
                bench(a.exe, a.threads, int(t), {"GGML_CPU_VEC_DOT_XN": str(m)}, f"{a.out}/r{r}_t{t}_m{m}.txt")
        for m in (0, 1):
            bench(a.exe, a.threads, 8, {"GGML_CPU_TILED_MM": "0", "GGML_CPU_VEC_DOT_XN": str(m)}, f"{a.out}/r{r}_t8nt_m{m}.txt")
        print(f"round {r} done", flush=True)
    for t in (16, 32, 64):
        bench(a.exe, a.threads, t, {"GGML_CPU_XN_TILED_FROM": "8"}, f"{a.out}/x_t{t}_tiled.txt")
        bench(a.exe, a.threads, t, {"GGML_CPU_XN_TILED_FROM": "100000"}, f"{a.out}/x_t{t}_xn.txt")


def score(a) -> dict:
    rounds = range(1, a.rounds + 1)
    R, types = {}, set()
    for r in rounds:
        for t in COUNTS:
            for m in (0, 1):
                R[r, t, m] = read(f"{a.out}/r{r}_t{t}_m{m}.txt")
                types |= set(R[r, t, m])
    wins = {}
    print(f"{'type':10}" + "".join(f"{t:>14}" for t in COUNTS) + "   (xn / single-row time, median of rounds; * = faster every round)")
    for ty in sorted(types):
        row = f"{ty:10}"
        for t in COUNTS:
            rat = [R[r, t, 1].get(ty, 9e9) / R[r, t, 0][ty] for r in rounds if ty in R[r, t, 0]]
            if not rat:
                row += f"{'-':>14}"
                continue
            allwin = len(rat) == a.rounds and all(x < 1 for x in rat)
            row += f"{sorted(rat)[len(rat) // 2]:>12.2f}{'*' if allwin else ' ':>2}"
            if t in ("2", "3", "4") and allwin:
                wins.setdefault(ty, []).append(int(t))
            # 8: against the single-row path with tiled off (with tiled on, the K / IQ types never reach xn at 8)
            if t == "8nt" and max(rat) < 0.95:
                wins.setdefault(ty, []).append(8)
        print(row)
    spec = importlib.util.spec_from_file_location("gen_vec_dot_xn", os.path.join(HERE, "gen_vec_dot_xn.py"))
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    out = {}
    for _, name, _t in g.KERNELS:
        ty = name.rsplit("_q8", 1)[0].lower()
        if ty in types:
            out[name] = sorted(wins.get(ty, []))
    X = {t: (read(f"{a.out}/x_t{t}_tiled.txt"), read(f"{a.out}/x_t{t}_xn.txt")) for t in (16, 32, 64)}
    tf = {}
    for _, name, _t in g.KERNELS:
        ty = name.rsplit("_q8", 1)[0].lower()
        if 8 not in out.get(name, []) or not all(ty in X[t][0] and ty in X[t][1] for t in (16, 32, 64)):
            continue
        if all(abs(X[t][1][ty] / X[t][0][ty] - 1) < 0.03 for t in (16, 32, 64)):
            continue  # the same either way: tiled does not take the type
        n = 9
        for t in (16, 32, 64):
            if X[t][1][ty] / X[t][0][ty] < 0.97:
                n = t + 1
            else:
                break
        tf[name] = n
    out["_tiled_from"] = tf
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exe", default="")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--out", default=os.path.join(os.environ.get("TEMP", "/tmp"), "vec_dot_xn_bench"))
    ap.add_argument("--write", default="")
    ap.add_argument("--score-only", action="store_true", help="score the files already in --out")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    import bench_record  # the standard run record (docs/dev/bench-record.md): <out>/run.json
    rec = bench_record.Recorder("vec_dot_xn_bench", sys.argv[1:], a.out, "vec_dot_xn")
    if not a.score_only:
        if not a.exe or not os.path.exists(a.exe):
            ap.error("--exe test-vec-dot-x4 binary is required")
        rec.set_build(a.exe)
        rec.set_config(threads=a.threads, rounds=a.rounds, env=dict(os.environ))
        run(a)
    out = score(a)
    if not a.score_only:
        rec.finish({"wins": out})
    print(json.dumps(out))
    if a.write:
        open(a.write, "w", encoding="utf-8", newline="\n").write(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
