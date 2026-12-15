"""Step-time summary of the single-phase knob test.

For each run: the steps in which every slot generates (the most slots the run had busy) and the batch holds generated tokens only
(no prompt), grouped by batch size; then per variant (repeats such as r1_base and r6_base pooled).
A step's work depends on its batch size and depth, not on the text, so the ms per step of equal batches compare across runs.
usage: python tools/step_times.py DIR   (the OUT folder of tools/knob_bench.sh: r*_* runs + samples.csv)
"""
import glob
import json
import os
import re
import statistics as st
import sys

STEP = re.compile(r"step: (\d+) tokens \((\d+) generated\), (\d+) slots busy, draft ([\d.]+) ms, target ([\d.]+) ms, "
                  r"draft ctx ([\d.]+) ms, per slot (.*)$")
ACC = re.compile(r"task (\d+) \| draft acceptance = [\d.]+ \(\s*(\d+) accepted /\s*(\d+) generated\), mean len =\s*([\d.]+)")
HERE = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.getcwd()


def summarize(run_dir, ab=None):
    """ab: None = every step; "A" / "B" = only the steps of that variant of an A/B run (step lines of variant B end in "ab 1")"""
    logs = glob.glob(os.path.join(run_dir, "*.log"))
    by_n = {}
    steps = []
    for log in logs:
        for line in open(log, encoding="utf-8", errors="replace"):
            m = STEP.search(line)
            if m and (ab is None or (ab == "B") == m.group(7).rstrip().endswith("ab 1")):
                steps.append(m)
    full = max((int(m.group(3)) for m in steps), default=0)
    for m in steps:
            n, gen, busy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            slots = [s for s in m.group(7).replace(" ab 1", "").split() if s != "-"]
            if busy != full or n != gen or len(slots) != full or not all(s.isdigit() for s in slots):
                continue
            ms = float(m.group(4)) + float(m.group(5)) + float(m.group(6))
            by_n.setdefault(n, []).append(ms)
    # draft acceptance of the bench's own requests (task 0 = warmup): accepted / drafted, and the mean accepted run
    acc = [0, 0, []]
    for log in logs:
        for line in open(log, encoding="utf-8", errors="replace"):
            m = ACC.search(line)
            if m and m.group(1) != "0":
                acc[0] += int(m.group(2)); acc[1] += int(m.group(3)); acc[2].append(float(m.group(4)))
    res = {}
    txt = run_dir + ".txt"
    if os.path.exists(txt):
        try:
            res = json.loads(open(txt, encoding="utf-8").read().strip().splitlines()[-1])
        except Exception:
            pass
    res["_acc"] = acc
    # the standard record (run.json, docs/dev/bench-record.md): power / CPU from its own samples, no samples.csv needed
    rj = os.path.join(run_dir, "run.json")
    if os.path.exists(rj):
        try:
            rows = json.load(open(rj, encoding="utf-8")).get("samples") or []
            if len(rows) >= 2:
                res["_energy"] = {"w": st.mean(r.get("power_w", 0) for r in rows),
                                  "wh": sum(r.get("power_w", 0) for r in rows) * 2 / 3600,
                                  "util": st.mean(r.get("gpu_util", 0) for r in rows),
                                  "temp": max(r.get("temp_c", 0) for r in rows),
                                  "cpu_s": max(r.get("srv_cpu_s", 0) for r in rows)}
                busy = [r for r in rows if r.get("gpu_util", 0) > 50 and "sm_mhz" in r]
                if busy:
                    res["_energy"]["sm"] = st.mean(r["sm_mhz"] for r in busy)
                    res["_energy"]["thermal"] = 100 * st.mean(r.get("gpu_thermal", 0) for r in busy)
                cpu = [r for r in rows if "cpu_pkg_w" in r]
                if cpu:
                    res["_energy"]["cpu_w"] = st.mean(r["cpu_pkg_w"] for r in cpu)
                    res["_energy"]["cpu_wh"] = sum(r["cpu_pkg_w"] for r in cpu) * 2 / 3600
                    res["_energy"]["cpu_util"] = st.mean(r.get("cpu_util_pct", 0) for r in cpu)
        except (ValueError, OSError):
            pass
    return by_n, res


def load_samples():
    """samples.csv (sampler.ps1) grouped by llama-server pid, in the order the servers appeared = run order."""
    path = os.path.join(HERE, "samples.csv")
    groups = []
    if not os.path.exists(path):
        return groups
    cur_pid, cur = None, None
    for line in open(path, encoding="ascii", errors="replace").read().splitlines()[1:]:
        f = line.split(",")
        if len(f) < 7 or not f[6]:
            continue
        try:
            row = {"power": float(f[1]), "util": float(f[2]), "temp": float(f[3]), "cpu_s": float(f[5])}
        except ValueError:
            continue
        if f[6] != cur_pid:
            cur_pid, cur = f[6], []
            groups.append(cur)
        cur.append(row)
    # a server alive for under a minute is no bench run (a --help / flag probe)
    return [g for g in groups if len(g) >= 30]


def energy(group):
    """average W, Wh (2 s samples), average GPU util %, max temp, server CPU seconds"""
    if not group:
        return None
    w = st.mean(r["power"] for r in group)
    return {"w": w, "wh": sum(r["power"] for r in group) * 2 / 3600, "util": st.mean(r["util"] for r in group),
            "temp": max(r["temp"] for r in group), "cpu_s": max(r["cpu_s"] for r in group)}


def main():
    runs = sorted((d for d in glob.glob(os.path.join(HERE, "r*_*")) if os.path.isdir(d)),
                                  key=lambda d: int(os.path.basename(d)[1:].split("_")[0]))
    rows = []
    for r in runs:
        name = os.path.basename(r)
        if "_ab_" in name:   # an A/B run: its steps as two rows (the run's totals belong to both)
            rows += [(name.replace("_ab_", "_A_vs_") + ":A", *summarize(r, "A")), (name.replace("_ab_", "_A_vs_") + ":B", *summarize(r, "B"))]
        else:
            rows.append((name, *summarize(r)))
    groups = load_samples()
    print("power / CPU (run 1 is partly covered: the sampler started during it)")
    for i, (name, _, res) in enumerate(rows):
        e = res.get("_energy") or energy(groups[i] if i < len(groups) else None)
        if e:
            tok = sum(r.get("tokens", 0) for r in res.get("rounds", [])) or 1
            print(f"  {name:12} {e['w']:5.1f} W avg  {e['wh']:5.2f} Wh  gpu {e['util']:4.0f}%  max {e['temp']:3.0f} C  "
                  f"server CPU {e['cpu_s']:7.0f} s ({e['cpu_s'] / tok:5.2f} s per generated token)"
                  + (f"  sm {e['sm']:5.0f} MHz thermal {e.get('thermal', 0):3.0f}%" if "sm" in e else "")
                  + (f"  CPU pkg {e['cpu_w']:5.1f} W {e['cpu_wh']:5.2f} Wh load {e['cpu_util']:3.0f}%" if "cpu_w" in e else ""))
    # the batch sizes every run has enough of: compare at those
    common = None
    for _, by_n, _ in rows:
        ok = {n for n, v in by_n.items() if len(v) >= 5}
        common = ok if common is None else common & ok
    common = sorted(common or [])
    print("batch sizes compared:", common)
    for name, by_n, res in rows:
        steps = sum(len(v) for v in by_n.values())
        cells = []
        for n in common:
            med = st.median(by_n[n])
            cells.append(f"n={n}: {med:6.1f} ms")
        pp = res.get("pp_tok_s", "-")
        vram = res.get("peak_vram_mib", "-")
        ram = res.get("server_ram_mib", "-")
        # the last round: every slot decodes at depth; spread = slowest / fastest slot
        sr = (res.get("slot_runs") or [[]])[-1]
        spread = f"slots {min(sr):5.1f}..{max(sr):5.1f} med {st.median(sr):5.1f}" if sr else "slots -"
        a = res.get("_acc") or [0, 0, []]
        accs = f"accept {a[0] / a[1]:4.0%} len {st.mean(a[2]):4.1f}" if a[1] else "accept -"
        r2 = (res.get("rounds") or [{}])[-1].get("wall_tok_s", "-")
        print(f"{name:12} pp {pp:>7}  round2 {r2:>5} t/s  {accs}  vram {vram:>6}  ram {ram:>6}  {spread}  steps {steps:4}  "
              + "  ".join(cells))
    # per variant: the runs of one name pooled (rN_<variant>), median ms per batch size and of the small steps (<= 24 tokens)
    by_v = {}
    for name, by_n, _ in rows:
        by_n_all = by_v.setdefault(name.split("_", 1)[1], {})
        for n, ms in by_n.items():
            by_n_all.setdefault(n, []).extend(ms)
    print("per variant (runs pooled):")
    for v, by_n in by_v.items():
        small = [x for n, ms in by_n.items() if n <= 24 for x in ms]
        cells = [f"n={n}: {st.median(by_n[n]):6.1f}" for n in common if n in by_n]
        s24 = f"{st.median(small):6.1f} ms (n={len(small)})" if small else "-"
        print(f"  {v:16} steps <= 24 tokens {s24}   " + "  ".join(cells))


if __name__ == "__main__":
    main()
