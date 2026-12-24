"""One table of every llama.cpp benchmark run under data/bench (read-only there except for the two index files it writes).

Inputs, per run (newest format first):
  run.json                    the standard per-run record (tools/bench_record.py, docs/dev/bench-record.md): read directly, the log only
                              fills what it lacks
  tc_<label>.log              llama-server log of a tools/moe_cache_bench.py run: model, slots, per-request timings, draft acceptance,
                              step trace ("decode: step: ..."), sched_prof / cuda op profile / cuda graph stats / kv-host path lines
  <dir>.txt / <label>.txt     the bench's stdout, LAST line = its JSON summary (pp_tok_s, tg_tok_s, rounds, peak_vram_mib, ...)
  batch lines                 *.txt next to the OUT dir: "run N <variant> exit RC [bat=.. charge=.. cpu=..] env [...]: {json}"
                              (tools/knob_bench.sh) or "<label> rc=RC [bat=.. charge=.. cpu=..] {json}" (per-day scripts): exit code,
                              AC (bat=2 = on AC), charge, CPU load % at the start, environment
  samples.csv / sampler.csv   tools/bench_sampler.ps1 (or the older sampler): GPU W / util / temp, server CPU; matched to a run by time
                              (log mtime = end, last log timestamp = duration) and server pid; servers alive under 60 s are probes
  *.sh in the run's folder    run lines ("run <label> <slots> <pad> ... <sampling> ...") give sampling / env / --set edits
  spec-*.jsonl, *context-bench*.json, compare-3ways-*.json   tools/spec_bench.py / tools/context_bench.py rows
Step times follow tools/step_times.py: steps in which every busy slot generates (the most slots the run had busy) and the batch holds
generated tokens only, ms = draft + target + draft ctx, median per batch size.

Outputs: <root>/index.jsonl (one object per run), <root>/index.csv (main columns), and a printed summary grouped by
model, slots, depth (4k = under 10k, 16-32k, 60k, 150k+), power (average GPU W: quiet < 60, 60-110, full > 110) and CPU load at the start
(< 35, 35-70, > 70 %): runs, median decode tok/s (tg = mean per request, r2 = round-2 aggregate), small steps (<= 24 tokens) ms, prefill
tok/s, VRAM, server RAM. Malformed files are reported and skipped.

usage: python tools/bench_index.py [--root data/bench] [--since 2026-11-30] [--group model,slots,depth,power,cpu] [--where key=value ...]
       [--no-write] [--list]   (--where / --since filter the printed summary only; the index files always hold every run.
       --where also takes key~text (substring) and key>=N / key<=N; keys are index columns or the buckets depth_b, power_b, cpu_b)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import json
import os
import re
import shlex
import statistics as st
import sys
from collections import Counter, defaultdict

from bench_record import energy_wh

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --- server log patterns (STEP / ACC as in tools/step_times.py) -----------------------------------------------------------------------
STEP = re.compile(r"step: (\d+) tokens \((\d+) generated\), (\d+) slots busy, draft ([\d.]+) ms, target ([\d.]+) ms, "
                  r"draft ctx ([\d.]+) ms, per slot (.*)$")
ACC = re.compile(r"task (\d+) \| draft acceptance = [\d.]+ \(\s*(\d+) accepted /\s*(\d+) generated\), mean len =\s*([\d.]+)")
TS = re.compile(r"^(\d+)\.(\d\d)\.(\d{3})\.(\d{3}) ")
TIMING = re.compile(r"id\s+(\d+) \| task (\d+) \|\s+(prompt eval|eval) time =\s*([\d.]+) ms /\s*(\d+) tokens \(.*?([\d.]+) tokens per second\)")
MODEL = re.compile(r"load_model: loading model '([^']+)'")
DRAFT = re.compile(r"loading draft model '([^']+)'")
SLOTS = re.compile(r"n_slots = (\d+), n_ctx_slot = (\d+)")
SPEC = re.compile(r"adding speculative implementation '([^']+)'")
SPEC_N = re.compile(r"- n_max=(\d+), n_min=(\d+)")
THREADS = re.compile(r"system_info: n_threads = (\d+) \(n_threads_batch = (\d+)\)")
LMCACHE = re.compile(r"LMCache on: chunk (\d+) tokens, RAM (\d+) MiB")
HYBRID = re.compile(r"moe hybrid = ([\d.]+) of the selected experts on the GPU")
SPROF = re.compile(r"sched_prof: (\d+) graphs of (\d+) splits \((\d+) on the CPU\): ([\d.]+) ms = (.*)$")
SPROF_PART = re.compile(r"([A-Za-z][A-Za-z ]*?) ([\d.]+)")
OPPROF = re.compile(r"cuda op profile: (\d+) graphs ([\d.]+) ms: (.*)$")
OP_ITEM = re.compile(r"(\S+?)\[[^\]]*\] ([\d.]+)/(\d+)")
GSTATS = re.compile(r"cuda graph stats, (\d+) computes: (.*)$")
GSTAT_ITEM = re.compile(r"(\w+) (\d+) \(")
KVHOST = re.compile(r"kv-host path: (\w+), cells (\d+), row entries (\d+), ([\d.]+) MiB")
FATAL = re.compile(r"GGML_ASSERT|CUDA error|out of memory|Exception|exception|abort|failed to load model", re.I)
# batch lines
KNOB_LINE = re.compile(r"^run (\d+) (\S+) exit (-?\d+)(?: \[([^\]]*)\])?(?: env \[([^\]]*)\])?: ?(.*)$")
DAY_LINE = re.compile(r"^(\S+) rc=(-?\d+)(?: \[([^\]]*)\])? ?(.*)$")
STATE = re.compile(r"(\w+)=(-?\d+)")

PROBE_SAMPLES = 5           # 2 s samples. step_times.py drops servers alive under a minute (it matches by order); runs are matched
                            # here by time, so a probe (--help, no log) never overlaps one and short real runs (1 slot x 4k) are kept
SAMPLING_OPTION_DATE = dt.datetime(2026, 12, 12, 3, 0)  # moe_cache_bench.py had no --sampling before: greedy only


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def med(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return st.median(xs) if xs else None


def rnd(x, n=1):
    return round(x, n) if isinstance(x, (int, float)) else x


def short_model(path):
    if not path:
        return None
    b = re.split(r"[\\/]", str(path))[-1]
    b = re.sub(r"-\d{5}-of-\d{5}", "", b)
    return re.sub(r"\.gguf$", "", b)


# --- server log ------------------------------------------------------------------------------------------------------------------------
def parse_log(path: str) -> dict | None:
    """Everything the bench needs from one llama-server log; None when it is no llama-server log."""
    r = {"tasks": {}, "acc": [0, 0, []], "steps": [], "spec": [], "errors": [], "sprof": [], "ops": defaultdict(float),
         "op_ms": 0.0, "gstats": Counter(), "kvhost": Counter(), "kvhost_mib": [], "hybrid": []}
    last_ts = None
    server = False
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = TS.match(line)
            if m:
                last_ts = int(m.group(1)) * 60 + int(m.group(2)) + int(m.group(3)) / 1e3
            if "decode: step:" in line:
                m = STEP.search(line)
                if m:
                    r["steps"].append(m.groups())
                continue
            if "print_timing" in line:
                server = True
                m = TIMING.search(line)
                if m:
                    t = r["tasks"].setdefault(int(m.group(2)), {"slot": int(m.group(1))})
                    k = "p" if m.group(3) == "prompt eval" else "e"
                    t[k + "_n"], t[k + "_tps"], t[k + "_ms"] = int(m.group(5)), float(m.group(6)), float(m.group(4))
                    continue
                m = ACC.search(line)
                if m:
                    if m.group(1) != "0":
                        r["acc"][0] += int(m.group(2)); r["acc"][1] += int(m.group(3)); r["acc"][2].append(float(m.group(4)))
                    continue
                m = HYBRID.search(line)
                if m:
                    r["hybrid"].append(float(m.group(1)))
                continue
            if "sched_prof:" in line:
                m = SPROF.search(line)
                if m:
                    parts = {k.strip(): float(v) for k, v in SPROF_PART.findall(m.group(5).replace("(", "+ ").replace(")", ""))}
                    parts["total"] = float(m.group(4))   # the line's times are per graph already
                    r["sprof"].append(parts)
                continue
            if "cuda op profile:" in line:
                m = OPPROF.search(line)
                if m:
                    r["op_ms"] += float(m.group(2))
                    for name, ms, _ in OP_ITEM.findall(m.group(3)):
                        r["ops"][name] += float(ms)
                continue
            if "cuda graph stats" in line:
                m = GSTATS.search(line)
                if m:
                    for k, v in GSTAT_ITEM.findall(m.group(2)):
                        r["gstats"][k] += int(v)
                continue
            if "kv-host path:" in line:
                m = KVHOST.search(line)
                if m:
                    r["kvhost"][m.group(1)] += 1
                    r["kvhost_mib"].append(float(m.group(4)))
                continue
            for key, rx in (("model", MODEL), ("draft_model", DRAFT)):
                if key not in r:
                    m = rx.search(line)
                    if m:
                        r[key] = m.group(1)
                        server = True
            m = SLOTS.search(line)
            if m:
                r["slots_cfg"], r["ctx_slot"] = int(m.group(1)), int(m.group(2))
                server = True
            m = SPEC.search(line)
            if m:
                r["spec"].append(m.group(1))
            m = SPEC_N.search(line)
            if m and "draft_n" not in r:
                r["draft_n"] = int(m.group(1))
            m = THREADS.search(line)
            if m:
                r["threads"] = f"{m.group(1)}/{m.group(2)}"
            m = LMCACHE.search(line)
            if m:
                r["lmcache_mib"] = int(m.group(2))
            if "llama_server" in line or "server_run" in line:
                server = True
            if (" E " in line[:20] or not TS.match(line)) and FATAL.search(line) and "this warning is normal" not in line:
                if len(r["errors"]) < 3:
                    r["errors"].append(re.sub(r"^[\d.]+ \w ", "", line.strip())[:200])
    if not server:
        return None
    r["duration_s"] = last_ts
    return r


def step_medians(steps, ab=None):
    """step_times.summarize(): steps in which every busy slot generates and the batch is generated tokens only."""
    sel = [s for s in steps if ab is None or (ab == "B") == s[6].rstrip().endswith("ab 1")]
    full = max((int(s[2]) for s in sel), default=0)
    by_n = defaultdict(list)
    for s in sel:
        n, gen, busy = int(s[0]), int(s[1]), int(s[2])
        slots = [x for x in s[6].replace(" ab 1", "").split() if x != "-"]
        if busy != full or n != gen or len(slots) != full or not all(x.isdigit() for x in slots):
            continue
        by_n[n].append(float(s[3]) + float(s[4]) + float(s[5]))
    small = [x for n, v in by_n.items() if n <= 24 for x in v]
    return ({str(n): round(st.median(v), 1) for n, v in sorted(by_n.items())},
            {str(n): len(v) for n, v in sorted(by_n.items())},
            round(st.median(small), 1) if small else None, full)


def log_fields(lg: dict, label: str) -> dict:
    """Row fields derived from a parsed log."""
    out = {"model": short_model(lg.get("model")), "draft_model": short_model(lg.get("draft_model")),
           "slots_cfg": lg.get("slots_cfg"), "ctx_slot": lg.get("ctx_slot"), "threads": lg.get("threads"),
           "spec": "+".join(dict.fromkeys(lg["spec"])) or None, "draft_n": lg.get("draft_n"), "lmcache_mib": lg.get("lmcache_mib"),
           "duration_s": rnd(lg.get("duration_s"))}
    tasks = lg["tasks"]
    first = min(tasks) if tasks else None
    real = {k: t for k, t in tasks.items() if k != first and k != 0 and "e_n" in t}
    if real:
        out["log_pp_tok_s"] = rnd(st.mean(t["p_tps"] for t in real.values() if "p_tps" in t), 1) if any("p_tps" in t for t in real.values()) else None
        out["log_tg_tok_s"] = rnd(st.mean(t["e_tps"] for t in real.values()), 2)
        out["log_gen_tokens"] = sum(t["e_n"] for t in real.values())
        out["log_slots_used"] = len({t["slot"] for t in real.values()})
    if tasks:
        out["max_prompt_tokens"] = max(t.get("p_n", 0) for t in tasks.values())
    a = lg["acc"]
    if a[1]:
        out["acceptance"] = round(a[0] / a[1], 3)
        out["mean_len"] = round(st.mean(a[2]), 2)
    if lg["steps"]:
        ab = "_ab_" in label or any(s[6].rstrip().endswith("ab 1") for s in lg["steps"][:5000])
        out["steps_ms"], out["steps_count"], out["small_step_ms"], out["busy_max"] = step_medians(lg["steps"], "A" if ab else None)
        if ab:
            out["steps_ms_B"], _, out["small_step_ms_B"], _ = step_medians(lg["steps"], "B")
    if lg["hybrid"]:
        out["moe_hybrid_gpu"] = round(st.mean(lg["hybrid"]), 3)
    if lg["sprof"]:
        keys = {k for p in lg["sprof"] for k in p}
        out["sched_prof_ms_per_graph"] = {k: round(st.mean(p.get(k, 0.0) for p in lg["sprof"]), 2) for k in sorted(keys)}
    if lg["ops"]:
        tot = sum(lg["ops"].values()) or 1
        out["top_gpu_ops"] = [f"{k} {v / tot:.0%}" for k, v in sorted(lg["ops"].items(), key=lambda kv: -kv[1])[:6]]
    if lg["gstats"]:
        out["cuda_graph_stats"] = dict(lg["gstats"])
    if lg["kvhost"]:
        out["kv_host_path"] = {**dict(lg["kvhost"]), "mean_mib": round(st.mean(lg["kvhost_mib"]), 1)}
    if lg["errors"]:
        out["log_errors"] = lg["errors"]
    return out


# --- summary JSON, batch lines, shell scripts --------------------------------------------------------------------------------------
def last_json(path: str):
    try:
        lines = [l for l in open(path, encoding="utf-8", errors="replace").read().strip().splitlines() if l.strip()]
    except OSError:
        return None
    for l in reversed(lines[-3:]):
        l = l.strip()
        if l.startswith("{"):
            try:
                return json.loads(l)
            except ValueError:
                return None
    return None


def parse_state(s: str | None) -> dict:
    return {k: int(v) for k, v in STATE.findall(s or "")}


_batch_cache: dict = {}


def batch_lines(folder: str) -> dict:
    """{abs run dir: {rc, state, env, json}} from the *.txt files of one folder."""
    if folder in _batch_cache:
        return _batch_cache[folder]
    found = {}
    for f in glob.glob(os.path.join(folder, "*.txt")):
        try:
            if os.path.getsize(f) > 4_000_000:
                continue
            text = open(f, encoding="utf-8", errors="replace").read().splitlines()
        except OSError as e:
            warn(f"{f}: {e}")
            continue
        stem = os.path.splitext(os.path.basename(f))[0]
        for line in text:
            m = KNOB_LINE.match(line)
            if m:
                name = f"r{m.group(1)}_{m.group(2)}"
                cands = [os.path.join(folder, name), os.path.join(folder, stem, name)]
                info = {"rc": int(m.group(3)), "state": parse_state(m.group(4)), "env": (m.group(5) or "").strip() or None,
                        "tail": m.group(6), "file": f}
            else:
                m = DAY_LINE.match(line)
                if not m or "/" in m.group(1) or "\\" in m.group(1):
                    continue
                cands = [os.path.join(folder, m.group(1))]
                info = {"rc": int(m.group(2)), "state": parse_state(m.group(3)), "env": None, "tail": m.group(4), "file": f}
            for c in cands:
                if os.path.isdir(c):
                    c = os.path.normcase(os.path.abspath(c))
                    if c not in found or (info["state"] and not found[c]["state"]):
                        found[c] = info
    _batch_cache[folder] = found
    return found


_sh_cache: dict = {}
RUN_SIG = re.compile(r"^\s*run\(\)\s*\{\s*#\s*(.+)$")
SHVAR = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=\"([^\"]*)\"")
CASE = re.compile(r"^\s*([A-Za-z0-9+_-]+)\)\s*echo\s+\"([^\"]*)\"\s*;;")


def sh_info(folder: str) -> dict:
    """Run lines, case tables, shell variables and literal options of the *.sh files of one folder."""
    if folder in _sh_cache:
        return _sh_cache[folder]
    info = {"runs": [], "cases": {}, "vars": {}, "sampling": set(), "slots": set(), "pad": set(), "agent_comment": False}
    for f in glob.glob(os.path.join(folder, "*.sh")):
        try:
            lines = open(f, encoding="utf-8", errors="replace").read().splitlines()
        except OSError:
            continue
        sig = None
        own = {"sampling": set(), "slots": set(), "pad": set()}     # literal options of this file (a run line uses only its own file's)
        for line in lines:
            if line.lstrip().startswith("#") and "agent sampling" in line:
                info["agent_comment"] = True
            m = RUN_SIG.match(line)
            if m:
                sig = m.group(1).replace("...", "").split()
                continue
            m = SHVAR.match(line)
            if m:
                info["vars"][m.group(1)] = m.group(2)
            m = CASE.match(line)
            if m:
                info["cases"][m.group(1)] = m.group(2)
            if "moe_cache_bench.py" in line:
                for opt, key in (("--sampling", "sampling"), ("--slots", "slots"), ("--pad-tokens", "pad")):
                    m = re.search(re.escape(opt) + r"\s+([A-Za-z0-9]+)\b", line)
                    if m:
                        info[key].add(m.group(1))
                        own[key].add(m.group(1))
            if sig and re.match(r"^\s*(?:for .*do\s+)?run\s+\S", line):
                body = re.sub(r"^\s*(?:for .*?do\s+)?run\s+", "", line)
                body = re.sub(r";\s*(done|echo).*$", "", body)
                try:
                    args = shlex.split(body, comments=True)
                except ValueError:
                    continue
                if args:
                    info["runs"].append((sig, args, own))
    _sh_cache[folder] = info
    return info


def _template_rx(tpl: str):
    parts, names = [], []
    for tok in re.split(r"(\$\(\([^)]*\)\)|\$\{?\w+\}?)", tpl):
        if tok.startswith("$"):
            nm = re.sub(r"[${}()]", "", tok).split("=")[0]
            names.append(nm)
            parts.append("([^_]+)")
        else:
            parts.append(re.escape(tok))
    return re.compile("^" + "".join(parts) + "$"), names


def _expand(word: str, env: dict) -> str:
    return re.sub(r"\$\{?(\w+)\}?", lambda m: env.get(m.group(1), m.group(0)), word)


def script_hints(run_dir: str, label: str) -> dict:
    """sampling / slots / pad / env / --set edits of a run from the shell script that started it (when it can be told)."""
    out = {}
    folder = os.path.dirname(run_dir)
    for where in (run_dir, folder):
        sh = sh_info(where)
        for sig, args, own in sh["runs"]:
            rx, names = _template_rx(args[0])
            m = rx.match(label)
            if not m:
                continue
            env = {**sh["vars"], **dict(zip(names, m.groups()))}
            named = dict(zip(sig, [_expand(a, env) for a in args]))
            for k in ("slots", "pad", "sampling"):
                if k in named and "$" not in named[k]:
                    out[k] = named[k]
            if named.get("env") and named["env"] not in ("X=1",):
                out["env"] = named["env"]
            extra = [_expand(a, env) for a in args[len(sig) - 1:]] if sig[-1] == "sets" else []
            if "variant" in named and named["variant"] in sh["cases"]:
                vdef = _expand(sh["cases"][named["variant"]], env)
                out["script_variant"] = f"{named['variant']}: {vdef}"
                extra = [x for x in vdef.split("|") if "--set" in x or "=" in x] + extra
            if extra:
                out["sets"] = " ".join(x.strip() for x in extra if x.strip())
            for k in ("sampling", "slots", "pad"):
                if k not in out and len(own[k]) == 1:
                    out[k] = next(iter(own[k]))
            out["src"] = "script run line"
            return out
        for k in ("sampling", "slots", "pad"):
            if len(sh[k]) == 1 and k not in out:
                out[k] = next(iter(sh[k]))
        if "sampling" not in out and sh["agent_comment"]:
            out["sampling"] = "agent"
        if out:
            out["src"] = "script options"
            return out
    return out


_doc_hints = None


def doc_sampling(rel_dir: str):
    """Sampling a doc states for a bench folder: a docs/*.md line naming data/bench/<folder> and "agent sampling" or "greedy"."""
    global _doc_hints
    if _doc_hints is None:
        _doc_hints = {}
        for f in glob.glob(os.path.join(ROOT, "docs", "**", "*.md"), recursive=True):
            try:
                for line in open(f, encoding="utf-8", errors="replace"):
                    for d in re.findall(r"data/bench/([\w/-]+)", line):
                        mode = "agent" if "agent sampling" in line.lower() else "greedy" if "greedy" in line.lower() else None
                        if mode:
                            _doc_hints.setdefault(d.rstrip("/"), mode)
            except OSError:
                continue
    parts = rel_dir.split("/")
    for i in range(len(parts), 0, -1):
        hit = _doc_hints.get("/".join(parts[:i]))
        if hit:
            return hit
    return None


_knob_tables = None


def knob_tables() -> dict:
    """variant name -> flags, from tools/knob_bench.sh sets() / envs() (their current meaning)."""
    global _knob_tables
    if _knob_tables is None:
        _knob_tables = {}
        try:
            for line in open(os.path.join(ROOT, "tools", "knob_bench.sh"), encoding="utf-8"):
                m = re.match(r"^\s*([a-z0-9]+)\)\s+echo\s+\"([^\"]*)\"", line)
                if m and m.group(1) not in _knob_tables:
                    _knob_tables[m.group(1)] = m.group(2)
        except OSError as e:
            warn(f"knob_bench.sh: {e}")
    return _knob_tables


# --- samples ------------------------------------------------------------------------------------------------------------------------
_samples_cache: dict = {}


def load_samples(path: str) -> list:
    """Server groups [{pid, t0, t1, rows, cpu_before}] of one samples.csv (bench_sampler.ps1) or sampler.csv (older sampler)."""
    if path in _samples_cache:
        return _samples_cache[path]
    groups, cur, prev_cpu = [], None, None
    try:
        rows = list(csv.reader(open(path, encoding="ascii", errors="replace")))
    except OSError as e:
        warn(f"{path}: {e}")
        rows = []
    if rows:
        head = rows[0]
        new = head[:2] == ["time", "power_w"]
        old = head[:2] == ["t", "cpu_total_pct"]
        if not (new or old):
            warn(f"{path}: unknown header {head[:3]}, skipped")
            rows = []
        last_t = None
        for f in rows[1:]:
            try:
                if new:
                    if len(f) < 7:
                        continue
                    t = dt.datetime.fromisoformat(f[0]).timestamp()
                    pid = f[6]
                    row = {"t": t, "w": float(f[1]), "util": float(f[2]), "temp": float(f[3]),
                           "cpu_s": float(f[5]) if f[5] else None}
                    total = None
                else:
                    if len(f) < 7:
                        continue
                    t = float(f[0])
                    pid = f[6]
                    total = float(f[1]) if f[1] else None
                    row = {"t": t, "w": float(f[3]), "util": float(f[4]), "temp": None,
                           "cpu_pct": float(f[2]) if f[2] else None, "dt": (t - last_t) if last_t else 2.0}
                last_t = t
            except ValueError:
                continue
            if not pid:
                cur = None
                if not new:
                    prev_cpu = total
                continue
            if cur is None or cur["pid"] != pid:
                cur = {"pid": pid, "rows": [], "cpu_before": prev_cpu}
                groups.append(cur)
            cur["rows"].append(row)
    out = []
    for g in groups:
        if len(g["rows"]) < PROBE_SAMPLES:
            continue
        g["t0"], g["t1"] = g["rows"][0]["t"], g["rows"][-1]["t"]
        out.append(g)
    _samples_cache[path] = out
    return out


def sample_fields(run_dir: str, t_end: float, dur: float | None, gen_tokens) -> dict:
    """GPU power / util / temp and server CPU of the sampler group that overlaps the run most."""
    if not dur:
        return {}
    t0 = t_end - dur
    best, best_ov = None, 0.0
    d = run_dir
    for _ in range(3):
        for name in ("samples.csv", "sampler.csv"):
            p = os.path.join(d, name)
            if os.path.exists(p):
                for g in load_samples(p):
                    ov = min(g["t1"], t_end) - max(g["t0"], t0)
                    if ov > best_ov:
                        best, best_ov = (g, p), ov
        d = os.path.dirname(d)
    if not best or best_ov < 0.5 * min(dur, best[0]["t1"] - best[0]["t0"]):
        return {}
    g, p = best
    rows = g["rows"]
    out = {"gpu_w": rnd(st.mean(r["w"] for r in rows)), "gpu_wh": rnd(energy_wh(rows, "w"), 2),
           "gpu_util": rnd(st.mean(r["util"] for r in rows)), "samples_file": os.path.relpath(p, ROOT).replace("\\", "/")}
    temps = [r["temp"] for r in rows if r.get("temp") is not None]
    if temps:
        out["gpu_temp_max"] = rnd(max(temps))
    cpu = [r["cpu_s"] for r in rows if r.get("cpu_s") is not None]
    if cpu:
        out["srv_cpu_s"] = rnd(max(cpu))
    elif any(r.get("cpu_pct") is not None for r in rows):
        out["srv_cpu_s"] = rnd(sum((r.get("cpu_pct") or 0) / 100 * min(r["dt"], 10) for r in rows))   # older sampler: % of one core
    if out.get("srv_cpu_s") and gen_tokens:
        out["cpu_s_per_tok"] = round(out["srv_cpu_s"] / gen_tokens, 3)
    if g.get("cpu_before") is not None:
        out["cpu_load_sampler"] = rnd(g["cpu_before"], 0)
    return out


# --- one run ------------------------------------------------------------------------------------------------------------------------
def apply_summary(row: dict, res: dict) -> None:
    for k in ("pp_tok_s", "tg_tok_s", "peak_vram_mib", "server_ram_mib", "ram_free_mib", "ready_s", "outputs_sha256"):
        if res.get(k) is not None:
            row[k] = res[k]
    rounds = res.get("rounds") or []
    if rounds:
        row["rounds"] = rounds
        row["wall1_tok_s"] = rounds[0].get("wall_tok_s")
        if len(rounds) > 1:
            row["wall2_tok_s"] = rounds[1].get("wall_tok_s")
        row["gen_tokens"] = sum(r.get("tokens", 0) for r in rounds)
    if res.get("slot_runs"):
        row["slot_runs"] = res["slot_runs"]
    if res.get("runs"):
        row["runs"] = res["runs"]
    for k in ("ab", "gen_during_prefill"):
        if res.get(k):
            row[k] = res[k]
    if res.get("error"):
        row["error"] = res["error"]


def finish_row(row: dict) -> None:
    """Derived columns: slots, depth, buckets."""
    slots = row.get("slots")
    if not slots:
        if row.get("slot_runs"):
            slots = len(row["slot_runs"][0])
        elif row.get("busy_max"):
            slots = row["busy_max"]
        elif row.get("log_slots_used"):
            slots = row["log_slots_used"]
        row["slots"] = slots
    if not row.get("depth"):
        rounds = row.get("rounds") or []
        if rounds and rounds[0].get("prompt_tokens") and slots:
            row["depth"] = int(rounds[0]["prompt_tokens"] / slots)
        elif row.get("pad_hint"):
            row["depth"] = int(row["pad_hint"])
        elif row.get("max_prompt_tokens"):
            row["depth"] = row["max_prompt_tokens"]
        else:
            m = re.search(r"(\d+)k\b", row.get("label") or "")
            row["depth"] = int(m.group(1)) * 1000 if m else None
    if row.get("pp_tok_s") is None and row.get("log_pp_tok_s") is not None:
        row["pp_tok_s"], row["results_src"] = row["log_pp_tok_s"], row.get("results_src") or "log"
    if row.get("tg_tok_s") is None and row.get("log_tg_tok_s") is not None:
        row["tg_tok_s"], row["results_src"] = row["log_tg_tok_s"], row.get("results_src") or "log"
    if not row.get("gen_tokens") and row.get("log_gen_tokens"):
        row["gen_tokens"] = row["log_gen_tokens"]
    d = row.get("depth")
    row["depth_b"] = (None if d is None else "4k" if d < 10_000 else "16-32k" if d < 45_000 else "60k" if d < 100_000 else "150k+")
    w = row.get("gpu_w")
    row["power_b"] = None if w is None else "quiet<60W" if w < 60 else "60-110W" if w <= 110 else "full>110W"
    c = row.get("cpu_load")
    row["cpu_b"] = None if c is None else "<35%" if c < 35 else "35-70%" if c <= 70 else ">70%"


def read_run_json(path: str, root: str) -> dict:
    """A run with the standard record (tools/bench_record.py, docs/dev/bench-record.md)."""
    j = json.load(open(path, encoding="utf-8"))
    if not isinstance(j, dict) or "schema" not in j:
        raise ValueError("no 'schema' key")
    meta, build, cfg = j.get("meta") or {}, j.get("build") or {}, j.get("config") or {}
    cond, res = j.get("conditions") or {}, j.get("results") or {}
    run_dir = os.path.dirname(path)
    row = {"dir": os.path.relpath(run_dir, root).replace("\\", "/"), "label": meta.get("label") or os.path.basename(run_dir),
           "source": "run.json", "tool": meta.get("tool"), "time": meta.get("time"), "variant": meta.get("variant"),
           "ab": meta.get("ab"), "model": short_model(cfg.get("model")), "slots": cfg.get("slots"), "depth": cfg.get("depth"),
           "sampling": cfg.get("sampling"), "sampling_src": "run.json" if cfg.get("sampling") else None,
           "argv": cfg.get("argv"), "env": cfg.get("env"), "build": build or None,
           "ac": cond.get("ac"), "charge": cond.get("charge_pct"), "cpu_load": cond.get("cpu_load_start_pct"),
           "power_mode": cond.get("power_mode"), "gpu_power_cap_w": cond.get("gpu_power_cap_w"), "results_src": "run.json"}
    apply_summary(row, res)
    acc = res.get("acceptance")
    if isinstance(acc, dict):
        row["acceptance"], row["mean_len"] = acc.get("rate", acc.get("acceptance")), acc.get("mean_len")
    elif isinstance(acc, (int, float)):
        row["acceptance"] = acc
    steps = j.get("steps")
    if isinstance(steps, dict) and steps:
        by_n = steps.get("by_n", steps) if isinstance(steps.get("by_n", steps), dict) else {}
        if all(isinstance(v, (int, float)) for v in by_n.values()):
            row["steps_ms"] = {str(k): v for k, v in by_n.items()}
        row["steps_record"] = steps
    if j.get("profile"):
        row["profile"] = j["profile"]
    samples = j.get("samples")
    if isinstance(samples, list) and samples and isinstance(samples[0], dict):
        ws = [s.get("power_w") for s in samples if isinstance(s.get("power_w"), (int, float))]
        if ws:
            row["gpu_w"] = rnd(st.mean(ws))
            row["gpu_wh"] = rnd(energy_wh(samples, "power_w"), 2)
        us = [s.get("gpu_util") for s in samples if isinstance(s.get("gpu_util"), (int, float))]
        if us:
            row["gpu_util"] = rnd(st.mean(us))
        ts = [s.get("temp_c") for s in samples if isinstance(s.get("temp_c"), (int, float))]
        if ts:
            row["gpu_temp_max"] = max(ts)
        cs = [s.get("srv_cpu_s") for s in samples if isinstance(s.get("srv_cpu_s"), (int, float))]
        if cs:
            row["srv_cpu_s"] = max(cs)
    # the log fills what the record lacks (step medians, profilers, acceptance)
    logs = glob.glob(os.path.join(run_dir, "*.log"))
    if logs:
        lg = parse_log(logs[0])
        if lg:
            for k, v in log_fields(lg, row["label"]).items():
                if row.get(k) is None:
                    row[k] = v
    if row.get("srv_cpu_s") and row.get("gen_tokens") and not row.get("cpu_s_per_tok"):
        row["cpu_s_per_tok"] = round(row["srv_cpu_s"] / row["gen_tokens"], 3)
    finish_row(row)
    return row


def legacy_run(log: str, root: str, n_logs_in_dir: int):
    """(row, None) or (None, skip reason) for one llama-server log of the older layouts."""
    lg = parse_log(log)
    if lg is None:
        return None, "not a llama-server log"
    run_dir = os.path.dirname(log)
    stem = os.path.splitext(os.path.basename(log))[0]
    bench_label = re.sub(r"^(tc|ocr)_", "", stem)
    if n_logs_in_dir == 1:
        label = os.path.basename(run_dir)
        rel = os.path.relpath(run_dir, root)
    else:
        label = bench_label
        rel = os.path.relpath(log, root)
    mtime = os.path.getmtime(log)
    row = {"dir": rel.replace("\\", "/"), "label": label, "source": "moe_cache_bench" if stem.startswith("tc_") else "server_log",
           "time": dt.datetime.fromtimestamp(mtime).isoformat(timespec="seconds")}
    m = re.match(r"^r(\d+)_(.+)$", label)
    row["variant"] = m.group(2) if m else bench_label
    row.update(log_fields(lg, label))
    # summary json: <dir>.txt (knob runs), <parent>/<label>.txt, then the batch line
    res = None
    cands = ([run_dir + ".txt"] if n_logs_in_dir == 1 else []) + [os.path.join(os.path.dirname(run_dir), bench_label + ".txt"),
                                                                   os.path.join(run_dir, bench_label + ".txt")]
    for c in cands:
        if os.path.exists(c):
            res = last_json(c)
            if res is not None:
                row["results_src"] = "summary " + os.path.relpath(c, root).replace("\\", "/")
                break
    key = os.path.normcase(os.path.abspath(run_dir))
    batch = None
    if n_logs_in_dir == 1:
        for folder in (os.path.dirname(run_dir), os.path.dirname(os.path.dirname(run_dir))):
            batch = batch_lines(folder).get(key)
            if batch:
                break
    if batch:
        row["rc"] = batch["rc"]
        s = batch["state"]
        if s:
            row["ac"] = s.get("bat") == 2 if "bat" in s else None
            row["charge"], row["cpu_load"] = s.get("charge"), s.get("cpu")
        if batch["env"]:
            row["env"] = batch["env"]
        if res is None and batch["tail"].startswith("{"):
            try:
                res = json.loads(batch["tail"])
                row["results_src"] = "batch line"
            except ValueError:
                pass
        if res is None and batch["rc"] != 0:
            row["error"] = f"rc={batch['rc']}: {batch['tail']}"[:200]
    if res:
        apply_summary(row, res)
    # flags: knob variant table, script run lines, the server's own speculative setup
    flags = []
    parts = row["variant"].split("_ab_")[0].split("+")
    kt = knob_tables()
    if m and all(p in kt for p in parts):
        flags += [kt[p] for p in parts if kt[p]]
    hints = script_hints(run_dir, label if n_logs_in_dir == 1 else bench_label)
    if hints.get("sets"):
        flags.append(hints["sets"])
    if hints.get("env") and not row.get("env"):
        row["env"] = hints["env"]
    row["flags"] = " ".join(flags) or None
    if hints.get("script_variant"):
        row["script_variant"] = hints["script_variant"]
    if hints.get("slots"):
        row["slots"] = int(hints["slots"])
    if hints.get("pad"):
        row["pad_hint"] = int(hints["pad"])
    if hints.get("sampling"):
        row["sampling"], row["sampling_src"] = hints["sampling"], hints["src"]
    elif doc_sampling(row["dir"]):
        row["sampling"], row["sampling_src"] = doc_sampling(row["dir"]), "docs"
    elif dt.datetime.fromtimestamp(mtime) < SAMPLING_OPTION_DATE and row["source"] == "moe_cache_bench":
        row["sampling"], row["sampling_src"] = "greedy", "date (before --sampling existed)"
    finish_row(row)
    row.update(sample_fields(run_dir, mtime, lg.get("duration_s"), row.get("gen_tokens")))
    if row.get("cpu_load") is None and row.get("cpu_load_sampler") is not None:
        row["cpu_load"] = row["cpu_load_sampler"]
    finish_row(row)
    if row.get("tg_tok_s") is None and row.get("pp_tok_s") is None and not row.get("gen_during_prefill"):
        why = row.get("error") or (lg["errors"][0] if lg["errors"] else None)
        return None, ("failed: " + why[:90]) if why else "no completed request in the log"
    if not row.get("error") and lg["errors"] and not res:
        row["error"] = lg["errors"][0]
    return row, None


# --- other result files --------------------------------------------------------------------------------------------------------------
def spec_rows(path: str, root: str):
    rows, skips = [], []
    for i, line in enumerate(open(path, encoding="utf-8", errors="replace"), 1):
        if not line.strip():
            continue
        try:
            j = json.loads(line)
        except ValueError as e:
            skips.append((f"{os.path.relpath(path, root)}:{i}".replace("\\", "/"), f"malformed json ({e.msg})"))
            continue
        where = f"{os.path.relpath(path, root)}:{i}".replace("\\", "/")
        tasks = {k: v for k, v in j.items() if isinstance(v, dict) and "tg" in v}
        if not tasks:
            skips.append((where, "spec_bench: " + str(j.get("error") or "no task results")[:60]))
            continue
        m = re.search(r"--model (\S+)", j.get("argv") or "")
        drafted = sum(t.get("draft") or 0 for t in tasks.values())
        row = {"dir": where, "label": j.get("label"), "source": "spec_bench", "time": (j.get("time") or "").replace(" ", "T"),
               "variant": j.get("label"), "model": short_model(m.group(1)) if m else j.get("model"), "slots": 1,
               "depth": (tasks.get("deep") or {}).get("prompt_n"), "sampling": "t0.6", "sampling_src": "spec_bench.py",
               "flags": " ".join(f"{k}={v}" for k, v in (j.get("set") or {}).items()) or None,
               "tg_tok_s": rnd(st.mean(t["tg"] for t in tasks.values()), 2), "pp_tok_s": (tasks.get("deep") or {}).get("pp"),
               "peak_vram_mib": j.get("peak_vram_mib"), "tasks": tasks, "results_src": "spec_bench (tg = mean of the tasks, pp = deep)",
               "acceptance": round(sum(t.get("accepted") or 0 for t in tasks.values()) / drafted, 3) if drafted else None,
               "argv": j.get("argv"), "error": j.get("error")}
        finish_row(row)
        rows.append(row)
    return rows, skips


def context_rows(path: str, root: str):
    data = json.load(open(path, encoding="utf-8"))
    rows, skips = [], []
    t = dt.datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds")
    rel = os.path.relpath(path, root).replace("\\", "/")
    for e in data:
        if "steps" in e:      # context_bench.py
            for s in e["steps"]:
                if s.get("decode_tok_s") is None:
                    skips.append((rel, "context_bench: " + str(s.get("error") or "no result")[:60]))
                    continue
                row = {"dir": rel, "label": f"{e.get('model')}@{s.get('fraction')}", "source": "context_bench", "time": t,
                       "model": e.get("model"), "slots": 1, "depth": s.get("prompt_tokens"), "ctx_slot": e.get("ctx_size"),
                       "pp_tok_s": s.get("prefill_tok_s"), "tg_tok_s": s.get("decode_tok_s"), "peak_vram_mib": s.get("vram_mib"),
                       "results_src": "context_bench.py"}
                finish_row(row)
                rows.append(row)
        elif "decode_tok_s" in e or "error" in e:   # compare-3ways (same fields, one config per entry)
            if e.get("decode_tok_s") is None:
                skips.append((rel, "compare: " + str(e.get("error") or "no result")[:60]))
                continue
            row = {"dir": rel, "label": e.get("name"), "source": "compare", "time": t, "model": None, "slots": 1,
                   "depth": e.get("prompt_tokens"), "ctx_slot": e.get("ctx_size"), "pp_tok_s": e.get("prefill_tok_s"),
                   "tg_tok_s": e.get("decode_tok_s"), "peak_vram_mib": e.get("peak_vram_mib"), "results_src": "json"}
            finish_row(row)
            rows.append(row)
        else:
            skips.append((rel, "unknown entry structure"))
    return rows, skips


# --- driver -------------------------------------------------------------------------------------------------------------------------
def collect(root: str):
    rows, skips, not_parsed = [], [], []
    record_dirs = set()
    for p in glob.glob(os.path.join(root, "**", "run.json"), recursive=True):
        try:
            rows.append(read_run_json(p, root))
            record_dirs.add(os.path.normcase(os.path.dirname(os.path.abspath(p))))
        except Exception as e:  # noqa: BLE001 - a malformed record is reported, never fatal
            skips.append((os.path.relpath(p, root).replace("\\", "/"), f"malformed run.json ({type(e).__name__}: {e})"[:120]))
    logs = sorted(glob.glob(os.path.join(root, "**", "*.log"), recursive=True))
    per_dir = Counter(os.path.dirname(l) for l in logs)
    for log in logs:
        if os.path.normcase(os.path.dirname(os.path.abspath(log))) in record_dirs:
            continue
        try:
            row, why = legacy_run(log, root, per_dir[os.path.dirname(log)])
        except Exception as e:  # noqa: BLE001
            row, why = None, f"parse error ({type(e).__name__}: {e})"[:120]
        if row:
            rows.append(row)
        else:
            skips.append((os.path.relpath(log, root).replace("\\", "/"), why))
    for p in sorted(glob.glob(os.path.join(root, "**", "*.json*"), recursive=True)):
        b = os.path.basename(p)
        rel = os.path.relpath(p, root).replace("\\", "/")
        if b in ("run.json", "index.jsonl") or b.startswith("tc_"):
            continue
        try:
            if b.endswith(".jsonl"):
                r, s = spec_rows(p, root)
            elif "context-bench" in b or b.startswith("compare-"):
                r, s = context_rows(p, root)
            elif b.startswith("spec-cases"):
                not_parsed.append((rel, "case list (input of spec_bench.py), no results"))
                continue
            elif b.startswith("ocr_"):
                not_parsed.append((rel, "OCR answers of ocr_bench.py (accuracy, no speed); its server log is indexed"))
                continue
            else:
                not_parsed.append((rel, "unknown structure"))
                continue
        except Exception as e:  # noqa: BLE001
            skips.append((rel, f"malformed ({type(e).__name__}: {e})"[:120]))
            continue
        rows += r
        skips += s
    rows.sort(key=lambda r: r.get("time") or "")
    return rows, skips, not_parsed


CSV_COLS = ["time", "dir", "label", "source", "variant", "model", "draft_model", "spec", "draft_n", "slots", "depth", "sampling", "flags", "env",
            "rc", "error", "pp_tok_s", "tg_tok_s", "wall1_tok_s", "wall2_tok_s", "small_step_ms", "steps_ms", "acceptance", "mean_len",
            "peak_vram_mib", "server_ram_mib", "outputs_sha256", "cpu_load", "ac", "charge", "gpu_w", "gpu_util", "gpu_temp_max",
            "srv_cpu_s", "cpu_s_per_tok", "moe_hybrid_gpu", "sched_prof_ms_per_graph", "top_gpu_ops", "results_src", "sampling_src"]


def write_index(rows, root):
    with open(os.path.join(root, "index.jsonl"), "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(os.path.join(root, "index.csv"), "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLS)
        for r in rows:
            w.writerow(["" if r.get(c) is None else json.dumps(r[c]) if isinstance(r.get(c), (dict, list)) else r[c] for c in CSV_COLS])


GROUP_KEYS = {"depth": "depth_b", "power": "power_b", "cpu": "cpu_b"}
RAW_KEYS = {"depth": "depth", "power": "gpu_w", "cpu": "cpu_load"}     # what >= / <= compare for those names


def match_where(row, cond):
    m = re.match(r"^(\w+)\s*(>=|<=|~|=)\s*(.*)$", cond)
    if not m:
        raise SystemExit(f"--where expects key=value / key~text / key>=N / key<=N, got '{cond}'")
    k, op, v = m.groups()
    val = row.get(RAW_KEYS.get(k, k) if op in (">=", "<=") else GROUP_KEYS.get(k, k))
    if op in (">=", "<="):
        try:
            return val is not None and (float(val) >= float(v) if op == ">=" else float(val) <= float(v))
        except (TypeError, ValueError):
            return False
    s = "" if val is None else str(val)
    return v.lower() in s.lower() if op == "~" else s == v


def summary(rows, group):
    keys = [GROUP_KEYS.get(g, g) for g in group]
    groups = defaultdict(list)
    for r in rows:
        groups[tuple("?" if r.get(k) is None else str(r.get(k)) for k in keys)].append(r)
    hdr = group + ["runs", "tg t/s", "r2 t/s", "step<=24 ms", "pp t/s", "VRAM", "RAM"]
    table = []
    for gk in sorted(groups):
        rs = groups[gk]
        f = lambda k, n=1: "-" if med([r.get(k) for r in rs]) is None else f"{med([r.get(k) for r in rs]):.{n}f}"  # noqa: E731
        table.append(list(gk) + [str(len(rs)), f("tg_tok_s"), f("wall2_tok_s"), f("small_step_ms"), f("pp_tok_s", 0),
                                 f("peak_vram_mib", 0), f("server_ram_mib", 0)])
    widths = [max(len(str(x)) for x in col) for col in zip(hdr, *table)]
    print("  ".join(h.ljust(w) for h, w in zip(hdr, widths)))
    for t in table:
        print("  ".join(str(x).ljust(w) for x, w in zip(t, widths)))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=os.path.join(ROOT, "data", "bench"))
    ap.add_argument("--since", default="", help="only runs from this date (YYYY-MM-DD) in the summary")
    ap.add_argument("--group", default="model,slots,depth,power,cpu", help="summary grouping: index keys or depth / power / cpu")
    ap.add_argument("--where", action="append", default=[], help="key=value, key~text, key>=N, key<=N (repeatable)")
    ap.add_argument("--no-write", action="store_true", help="do not write index.jsonl / index.csv")
    ap.add_argument("--list", action="store_true", help="also list every skipped file and its reason")
    a = ap.parse_args()
    root = os.path.abspath(a.root)
    if not os.path.isdir(root):
        print(f"no such folder: {root}", file=sys.stderr)
        return 2
    rows, skips, not_parsed = collect(root)
    if not a.no_write:
        write_index(rows, root)
    print(f"indexed {len(rows)} runs, skipped {len(skips)}" + ("" if a.no_write else f" -> {os.path.join(root, 'index.jsonl')} / index.csv"))
    reasons = Counter(re.sub(r"\d+", "N", why) for _, why in skips)
    for why, n in reasons.most_common():
        print(f"  {n:4}  {why}")
    for p, why in not_parsed:
        print(f"  not parsed: {p}: {why}")
    if a.list:
        for p, why in skips:
            print(f"  skip {p}: {why}")
    sel = [r for r in rows if (not a.since or (r.get("time") or "") >= a.since) and all(match_where(r, w) for w in a.where)]
    print(f"\nsummary of {len(sel)} runs (medians; tg = mean per request, r2 = round 2 all slots; ? = not recorded)")
    summary(sel, [g.strip() for g in a.group.split(",") if g.strip()])
    return 0


if __name__ == "__main__":
    sys.exit(main())
