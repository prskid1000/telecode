"""Cache analysis of a real-session run: python tools/realwork/analyze.py <OUT dir> (reads the copies of the logs in <OUT dir>, else the live ones)

Reads the byte ranges of proxy.log / llama_prefix.jsonl / llama.log that rounds.txt marks for each round.
Per conversation round (proxy prefix line): the cache should serve the previous prompt when break=append;
waste = previous prompt - cached. Each wasteful request is matched to the server's prefix record
(same n_prompt) to say why: lmcache restore / checkpoint / lost tokens / a different slot.
"""
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

LOGS = Path(__file__).resolve().parents[2] / "data" / "logs"
out = Path(sys.argv[1])
PFX = re.compile(r"^(\S+ \S+) .*prefix conv=(\S+) round=(\d+) msgs=(\d+) break=(\S+) cached=(\d+)/(\d+)")


def read_range(name, a, b):
    p = out / name   # the run's own copy: a Telecode or server restart since then began the live log again
    if not p.exists():
        p = LOGS / name
    if not p.exists():
        return ""
    with open(p, "rb") as f:
        f.seek(a)
        return f.read(max(0, b - a)).decode("utf-8", "replace")


def marks(line):
    m = dict(re.findall(r"(\S+\.(?:log|jsonl)) (\d+)", line))
    return {k: int(v) for k, v in m.items()}


rounds = []
lines = (out / "rounds.txt").read_text(encoding="utf-8").splitlines()
starts = {}
for ln in lines:
    parts = ln.split()
    if len(parts) >= 2 and parts[1] == "start":
        starts[parts[0]] = (parts[2], marks(ln))
    elif len(parts) >= 2 and parts[1] == "end" and parts[0] in starts:
        rounds.append((parts[0], starts[parts[0]][0], parts[2], starts[parts[0]][1], marks(ln)))

grand = defaultdict(int)
for name, t0, t1, m0, m1 in rounds:
    proxy = read_range("proxy.log", m0.get("proxy.log", 0), m1.get("proxy.log", 0))
    srv = [json.loads(x) for x in read_range("llama_prefix.jsonl", m0.get("llama_prefix.jsonl", 0),
                                              m1.get("llama_prefix.jsonl", 0)).splitlines() if x.strip().startswith("{")]
    llog = read_range("llama.log", m0.get("llama.log", 0), m1.get("llama.log", 0))
    by_np = defaultdict(list)
    for r in srv:
        by_np[r["n_prompt"]].append(r)

    convs = defaultdict(list)
    for ln in proxy.splitlines():
        m = PFX.match(ln)
        if m:
            convs[m[2]].append(dict(t=m[1], round=int(m[3]), msgs=int(m[4]), brk=m[5], cached=int(m[6]), prompt=int(m[7])))

    n_req = sum(len(v) for v in convs.values())
    tot_prompt = sum(x["prompt"] for v in convs.values() for x in v)
    tot_cached = sum(x["cached"] for v in convs.values() for x in v)
    waste_rows = []
    breaks = defaultdict(int)
    for c, rs in convs.items():
        for i, x in enumerate(rs):
            breaks[x["brk"].split(":")[0] if x["brk"] != "append" else "append"] += 1
            if i == 0 or x["brk"] != "append":
                continue
            prev = rs[i - 1]["prompt"]
            w = prev - x["cached"]
            if w > 512:
                cand = by_np.get(x["prompt"], [])
                why = ""
                if cand:
                    r = cand[0]
                    why = (f"slot {r['slot']} n_cached {r['n_cached']} n_past {r['n_past']} n_lost {r['n_lost']} "
                           f"lmcache {r['lmcache']} ckpt {(r.get('ckpt') or {}).get('n_tokens')} div {r['diverged']}")
                waste_rows.append((w, c, x["round"], prev, x["cached"], x["prompt"], why))
    waste = sum(w for w, *_ in waste_rows)
    asserts = llog.count("GGML_ASSERT")
    shares = len(re.findall(r"prompt-share: slot \d+ copied", llog))
    lm_restore = len(re.findall(r"LMCache: .*restor", llog))
    lend = len(re.findall(r"lends its conversation", llog))
    print(f"== {name} {t0}-{t1}: {len(convs)} conversations, {n_req} requests, prompt {tot_prompt:,} tok, cached {tot_cached:,} "
          f"({100*tot_cached/max(1,tot_prompt):.1f} %), re-read after an append {waste:,} tok in {len(waste_rows)} requests")
    print(f"   breaks: {dict(breaks)} | server: {len(srv)} prompts, prompt-share copies {shares}, LMCache restores {lm_restore}, "
          f"lends {lend}, asserts {asserts}")
    for w, c, rnd, prev, cached, prompt, why in sorted(waste_rows, reverse=True)[:8]:
        print(f"   waste {w:>7,}  conv {c} round {rnd}: previous {prev:,}, cached {cached:,} of {prompt:,} | {why}")
    for k, v in (("requests", n_req), ("prompt", tot_prompt), ("cached", tot_cached), ("waste", waste)):
        grand[k] += v

if (out / "sessions.jsonl").exists():
    ss = [json.loads(x) for x in (out / "sessions.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    print("sessions:", ", ".join(f"{s['label']} {s['s']}s exit {s['exit']}" for s in ss))
print("total:", dict(grand))
