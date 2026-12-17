"""Detailed comparison of moe_cache_bench run folders (prefill by depth, decode steps by batch size, mixed steps, GPU expert
share, VRAM margin, power, energy per token).

usage: python tools/bench_analyze.py LABEL=RUN_DIR [LABEL=RUN_DIR ...]
       (RUN_DIR = a knob_bench run folder holding run.json and tc_<label>.log)

CPU package power covers the whole machine: compare it only between runs whose `start load` is alike. GPU energy is the
server's alone. See docs/dev/bench-record.md for the run.json fields.
"""
import json, re, glob, statistics as st, sys
runs = [tuple(a.split('=', 1)) for a in sys.argv[1:]]
if not runs:
    sys.exit(__doc__)
def med(xs):
    return st.median(xs) if xs else float('nan')  # a run restored from a slot cache has no long first prefill
def q(xs, p):
    xs = sorted(xs); return xs[min(len(xs)-1, int(p*len(xs)))] if xs else float('nan')
step_re = re.compile(r'decode: step: (\d+) tokens \((\d+) generated\), (\d+) slots busy, draft ([\d.]+) ms, target ([\d.]+) ms, draft ctx ([\d.]+) ms')
pp_re = re.compile(r'task (\d+) \| prompt processing, n_tokens = +(\d+), progress = ([\d.]+), t = +([\d.]+) s')
moe_re = re.compile(r'moe hybrid = ([\d.]+) of the selected experts on the GPU \(([\d.]+) per token on the CPU')
for name, d in runs:
    r = json.load(open(d + '/run.json')); log = open(glob.glob(d + '/tc_*.log')[0], encoding='utf8', errors='replace').read()
    c, res = r['conditions'], r['results']
    print(f'===== {name}  ({r["meta"]["time"]})')
    # prefill: per-task chunk rates, early (<=25% progress) vs late (>=75%)
    tasks = {}
    for m in pp_re.finditer(log):
        tasks.setdefault(int(m.group(1)), []).append((int(m.group(2)), float(m.group(3)), float(m.group(4))))
    early, late, full = [], [], []
    for t, pts in tasks.items():
        if len(pts) < 4: continue
        for (n0, p0, t0), (n1, p1, t1) in zip(pts, pts[1:]):
            if t1 > t0:
                (early if p1 <= 0.25 else late if p0 >= 0.75 else full).append((n1 - n0) / (t1 - t0))
    print(f'  prefill  overall {res["pp_tok_s"]:.0f} t/s | per-slot chunk rate early {med(early):.0f}  mid {med(full):.0f}  late {med(late):.0f} t/s  ({len(tasks)} prompts)')
    # decode: generation-only steps (all busy slots generating, no prompt tokens)
    gen = [tuple(map(float, m.groups())) for m in step_re.finditer(log)]
    g = [s for s in gen if s[1] == s[0] and s[1] > 0]
    pp_steps = [s for s in gen if s[1] < s[0]]
    for lo, hi in ((1, 24), (25, 48), (49, 80)):
        b = [s for s in g if lo <= s[0] <= hi]
        if b:
            tgt = [s[4] for s in b]; dr = [s[3] for s in b]
            print(f'  decode {lo:2d}-{hi:2d} tok: n={len(b):3d} target p50 {q(tgt,.5):6.1f} p90 {q(tgt,.9):6.1f} ms | draft p50 {q(dr,.5):5.1f} ms | ms/token {st.median([s[4]/s[0] for s in b]):5.2f}')
    mixed = [s for s in pp_steps if s[1] > 0]
    if mixed: print(f'  steps with a prompt chunk + generation: n={len(mixed)}, target p50 {q([s[4] for s in mixed],.5):.0f} ms (generating slots wait this long)')
    pc = [s for s in pp_steps]
    print(f'  prompt-chunk steps: n={len(pc)}, tokens p50 {q([s[0] for s in pc],.5):.0f}, target p50 {q([s[4] for s in pc],.5):.0f} ms')
    moe = [(float(a), float(b)) for a, b in moe_re.findall(log)]
    if moe: print(f'  experts on GPU: median {st.median(a for a,_ in moe)*100:.1f} % (range {min(a for a,_ in moe)*100:.1f}-{max(a for a,_ in moe)*100:.1f}), CPU experts per token median {st.median(b for _,b in moe):.1f}')
    # memory and power over time
    sm = r['samples']; vr = [s['vram_mib'] for s in sm]
    peak = max(vr); near = sum(1 for v in vr if v >= peak - 100)
    print(f'  VRAM peak {peak:.0f} MiB (margin to 11,650: {11650-peak:.0f}), within 100 MiB of peak for {near} s; RAM {res["server_ram_mib"]} MiB, free {res["ram_free_mib"]}')
    acc = r['acceptance']; rounds = res['rounds']
    ptok = sum(x.get('prompt_tokens', 0) for x in rounds); gtok = sum(x.get('tokens', 0) for x in rounds)
    gwh = c.get('gpu_power_avg_w', 0) * (sm[-1]['t'] - sm[0]['t']) / 3600 if sm else 0
    print(f'  GPU {c["gpu_power_avg_w"]} W avg, sm {c["gpu_sm_avg_mhz"]} MHz, thermal {c["gpu_thermal_pct"]} %, power-cap {c["gpu_power_cap_pct"]} % of samples, max {c["gpu_temp_max_c"]:.0f} C, util {c["gpu_util_avg_pct"]} %')
    print(f'  CPU pkg {c["cpu_pkg_avg_w"]} W, {c["cpu_pkg_wh"]} Wh, util {c["cpu_util_avg_pct"]} %, start load {c["cpu_load_start_pct"]} %; server CPU {c["server_cpu_s"]:.0f} s')
    if 'cpu_other_s' in c:   # runs from 2026-12-16 on: the CPU split between the bench and other work (bench_record._Sampler)
        pin = (f'; bench cores ({c["cpu_pin_cores"]}) busy {c["cpu_pin_busy_pct"]} %, other work on them {c["cpu_pin_other_pct"]} %'
               if 'cpu_pin_cores' in c else '')
        print(f'  CPU split: other work {c["cpu_other_s"]:.0f} s = {c["cpu_other_avg_cores"]} cores avg ({c["cpu_other_pct_machine"]} % of the machine){pin}')
    span = sm[-1]['t'] - sm[0]['t']
    gpu_wh = sum((b['t'] - a['t']) * a['power_w'] for a, b in zip(sm, sm[1:])) / 3600
    print(f'  sampled {span:.0f} s: GPU {gpu_wh:.2f} Wh; tokens prompt {ptok} gen {gtok}; acceptance {acc["rate"]*100:.1f} % len {acc["mean_len"]:.2f}')
    if ptok + gtok: print(f'  energy per 1k tokens (prompt+gen): GPU {gpu_wh*3600/((ptok+gtok)/1000):.0f} J, CPU {c["cpu_pkg_wh"]*3600/((ptok+gtok)/1000):.0f} J')
