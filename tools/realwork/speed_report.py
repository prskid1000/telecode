"""Speed of a real-work round from llama.log: prompt cost by size, decode speed, stalls.

usage: python tools/realwork/speed_report.py LABEL=LOG[@START_BYTE][:MINUTES] ...
  LOG        a llama.log (a round's saved copy, or data/logs/llama.log)
  START_BYTE where the round starts in that log (rounds.txt llama_log_bytes=...); default 0
  MINUTES    only the first N minutes after the round's first request (same window for every round)

Prints per round: prompt ms/token by prompt size, decode tok/s (3-second windows: mean, p50, p5), and decode speed per
request (its whole generation, so the steps it waited for another slot's prompt count against it).
"""
from __future__ import annotations

import re
import statistics
import sys

RX_TS = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.(\d+) ")
RX_GEN = re.compile(r"id +(\d+) \| task (\d+) \| n_gen = +(\d+), tg = +([\d.]+) t/s, tg_3s = +([\d.]+)")
RX_PE = re.compile(r"prompt eval time = +([\d.]+) ms / +(\d+) tokens")
RX_EV = re.compile(r"\|        eval time = +([\d.]+) ms / +(\d+) tokens")
RX_LAUNCH = re.compile(r"launch_slot_: id +(\d+)")
BUCKETS = [(1, 16), (17, 256), (257, 1024), (1025, 4096), (4097, 10**9)]


def ts(line: str) -> float | None:
    m = RX_TS.match(line)
    if not m:
        return None
    a, b, c, d = (int(x) for x in m.groups())
    # llama.log stamps: minutes.seconds.milliseconds.microseconds since server start
    return a * 60 + b + c / 1e3 + d / 1e6


def report(label: str, spec: str) -> None:
    minutes = None
    if ":" in spec.split("@")[-1] and not re.match(r"^[A-Za-z]:[\\/]", spec.split("@")[-1]):
        spec, minutes = spec.rsplit(":", 1)
        minutes = float(minutes)
    start = 0
    if "@" in spec:
        spec, start = spec.rsplit("@", 1)
        start = int(start)
    with open(spec, "rb") as f:
        f.seek(start)
        lines = f.read().decode("utf-8", "replace").splitlines()
    t0 = None
    pe: list[tuple[float, int]] = []
    gen: list[float] = []
    stamps: list[float] = []
    ev: list[tuple[float, int]] = []
    for ln in lines:
        t = ts(ln)
        if t is None:
            continue
        if t0 is None:
            if not RX_LAUNCH.search(ln):
                continue
            t0 = t
        if minutes is not None and t - t0 > minutes * 60:
            break
        stamps.append(t)
        if (m := RX_EV.search(ln)):
            ev.append((float(m[1]), int(m[2])))
        elif (m := RX_GEN.search(ln)):
            gen.append(float(m[5]))
        elif (m := RX_PE.search(ln)):
            pe.append((float(m[1]), int(m[2])))
    if t0 is None:
        print(f"{label}: no requests")
        return
    span = (stamps[-1] - t0) if stamps else 0
    print(f"== {label}: {span / 60:.1f} min, {len(pe)} requests")
    for lo, hi in BUCKETS:
        v = [(ms, n) for ms, n in pe if lo <= n <= hi]
        if v:
            tot_ms = sum(ms for ms, _ in v)
            print(f"  prompt {lo:>5}-{hi if hi < 10**9 else 'max':<5} n={len(v):3}  {tot_ms / sum(n for _, n in v):6.2f} ms/token"
                  f"  p90 {sorted(ms for ms, _ in v)[int(len(v) * 0.9) - 1 if len(v) > 1 else 0] / 1000:5.1f} s  total {tot_ms / 1000:6.1f} s")
    if gen:
        g = sorted(gen)
        print(f"  decode 3 s windows: mean {statistics.mean(g):5.1f}  p50 {g[len(g) // 2]:5.1f}  p5 {g[int(len(g) * 0.05)]:5.1f} t/s"
              f"  (n={len(g)})")
    ev = [(ms, n) for ms, n in ev if n >= 20]
    if ev:
        r = sorted(n / ms * 1000 for ms, n in ev)
        print(f"  decode per request (>= 20 tokens): {sum(n for _, n in ev) / sum(ms for ms, _ in ev) * 1000:5.1f} t/s weighted,"
              f"  p50 {r[len(r) // 2]:5.1f}  p10 {r[int(len(r) * 0.1)]:5.1f}  min {r[0]:5.1f}  (n={len(r)})")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        label, spec = arg.split("=", 1)
        report(label, spec)
