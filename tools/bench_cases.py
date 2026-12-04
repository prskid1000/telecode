"""Run a list of moe_cache_bench.py configurations one after another (one llama-server at a time) and print a table.

A thin loop over tools/moe_cache_bench.py for tuning a model profile: every case is the model's own telecode command line plus `--set`
edits, same greedy prompts, so the output hash tells whether a case changed the text. It waits until no llama-server is left before the
next case (the bench refuses to start beside one), and stops when a case passes the VRAM limit.

usage: python tools/bench_cases.py MODEL OUT_DIR [--ctx N] [--n-predict N] [--pad N] [--vram-limit MIB] [--repeat K] -- label:key=v,key=v ...
  a case with no edits is `label:`; `extra=...` passes extra llama-server args for that case (use + for spaces)
example: python tools/bench_cases.py qwen4-35b-a3b data/bench --ctx 200000 -- base: nospec:spec_type= one:parallel=1,moe_hybrid_mib=6144
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def server_running() -> bool:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq llama-server.exe"], capture_output=True, text=True).stdout
    return "llama-server.exe" in out


def wait_no_server(timeout: float = 90.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not server_running():
            return True
        time.sleep(1.0)
    return False


def main() -> int:
    argv = sys.argv[1:]
    cases = []
    if "--" in argv:
        i = argv.index("--")
        argv, cases = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser()
    ap.add_argument("model")
    ap.add_argument("out")
    ap.add_argument("--ctx", type=int, default=0)
    ap.add_argument("--n-predict", type=int, default=400)
    ap.add_argument("--pad", type=int, default=250)
    ap.add_argument("--prompts", type=int, default=4)
    ap.add_argument("--vram-limit", type=int, default=11650)
    ap.add_argument("--repeat", type=int, default=1)
    a = ap.parse_args(argv)
    if not cases:
        print(__doc__)
        return 2

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    results = out / "cases.jsonl"
    rows = []
    for rep in range(a.repeat):
        for case in cases:
            label, _, edits = case.partition(":")
            if a.repeat > 1:
                label = f"{label}_r{rep + 1}"
            cmd = [sys.executable, str(ROOT / "tools" / "moe_cache_bench.py"), "--model", a.model, "--no-safe",
                   "--vram-limit", str(a.vram_limit), "--pad", str(a.pad), "--prompts", str(a.prompts),
                   "--n-predict", str(a.n_predict), "--label", label, "--out", str(out)]
            if a.ctx:
                cmd += ["--ctx", str(a.ctx)]
            for e in filter(None, edits.split(",")):
                if e.startswith("extra="):
                    cmd += ["--extra", e[6:].replace("+", " ")]
                else:
                    cmd += ["--set", e.replace(";", ",")]
            if not wait_no_server():
                print("a llama-server is still running, stopping")
                return 1
            r = subprocess.run(cmd, capture_output=True, text=True)
            line = (r.stdout.strip().splitlines() or ["{}"])[-1]
            try:
                d = json.loads(line)
            except ValueError:
                d = {"label": label, "error": (r.stdout + r.stderr)[-300:]}
            d["case"] = case
            rows.append(d)
            with results.open("a", encoding="utf-8") as f:
                f.write(json.dumps(d) + "\n")
            runs = " ".join(f"{x:6.1f}" for x in d.get("runs", []))
            print(f"{label:16s} pp {d.get('pp_tok_s', 0):7.1f}  tg {d.get('tg_tok_s', 0):6.2f}  [{runs}]  vram {d.get('peak_vram_mib', 0)}  ram {d.get('server_ram_mib', 0)} free {d.get('ram_free_mib', 0)}  load {d.get('ready_s', 0)}s"
                  f"  {str(d.get('outputs_sha256', ''))[:8]}  {d.get('error', '')}", flush=True)
            if d.get("peak_vram_mib", 0) > a.vram_limit:
                print("VRAM limit passed, stopping")
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
