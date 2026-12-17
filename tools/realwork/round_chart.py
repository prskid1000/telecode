"""Chart a realwork round: generation speed per slot, server RAM and GPU memory over time (static SVG -> PNG).

usage: python tools/realwork/round_chart.py <round dir> <llama.log> <log start HH:MM:SS> [monitor output ...]
  round dir   holds ram.jsonl (tools/realwork/ram_record.py) and gets chart.svg / chart.html
  llama.log   timestamps there are minutes.seconds.ms since the server started at <log start>
  monitor output  optional mon.py outputs (one line a minute, "GPU <n> MiB"), given as FILE@HH:MM:SS of its first line
Render chart.html to PNG with tools/realwork/scorer/shot.js.
"""
import json
import os
import re
import sys
from collections import defaultdict

SLOT_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]  # default categorical slots 1-5 (validated)
INK, MUTED, GRID, SURFACE = "#1f2328", "#59636e", "#e6e8eb", "#ffffff"


def hms(s):
    h, m, sec = (s.split(":") + ["0"])[:3]
    return int(h) * 3600 + int(m) * 60 + float(sec)


def clock(t):
    t = int(round(t))
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}"


def speeds(log, t0):
    rx = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.\d+ I slot print_timing: id +(\d+) \|.*tg_3s = +([\d.]+)")
    per = defaultdict(lambda: defaultdict(list))
    for ln in open(log, encoding="utf-8", errors="replace"):
        m = rx.match(ln)
        if m:
            t = t0 + int(m[1]) * 60 + int(m[2]) + int(m[3]) / 1000
            per[int(m[4])][int(t // 60) * 60].append(float(m[5]))
    return {s: sorted((k, sum(v) / len(v)) for k, v in d.items()) for s, d in per.items()}


def ram(rdir):
    pts = []
    for ln in open(os.path.join(rdir, "ram.jsonl"), encoding="utf-8"):
        r = json.loads(ln)
        if r["ws_mib"]:
            pts.append((hms(r["t"]), r["ws_mib"] / 1024, r["private_mib"] / 1024))
    return sorted(set(pts))


def vram(specs):
    pts = []
    for spec in specs:
        f, start = spec.rsplit("@", 1)
        t = hms(start)
        for ln in open(f, encoding="utf-8", errors="replace"):
            m = re.search(r"GPU (\d+) MiB", ln)
            if m:
                pts.append((t, int(m[1])))
                t += 60
    return pts


class Panel:
    def __init__(self, x, y, w, h, tmin, tmax, vmin, vmax, title, unit, ticks):
        self.x, self.y, self.w, self.h = x, y, w, h
        self.tmin, self.tmax, self.vmin, self.vmax = tmin, tmax, vmin, vmax
        self.title, self.unit, self.ticks = title, unit, ticks

    def px(self, t):
        return self.x + (t - self.tmin) / (self.tmax - self.tmin) * self.w

    def py(self, v):
        return self.y + self.h - (v - self.vmin) / (self.vmax - self.vmin) * self.h

    def frame(self, xticks):
        o = [f'<text x="{self.x}" y="{self.y - 14}" font-size="15" font-weight="600" fill="{INK}">{self.title}</text>']
        for v in self.ticks:
            yy = self.py(v)
            o.append(f'<line x1="{self.x}" x2="{self.x + self.w}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="{GRID}"/>')
            o.append(f'<text x="{self.x - 8}" y="{yy + 4:.1f}" font-size="12" fill="{MUTED}" text-anchor="end">'
                     f'{v:g}{self.unit}</text>')
        for t in xticks:
            xx = self.px(t)
            o.append(f'<text x="{xx:.1f}" y="{self.y + self.h + 18}" font-size="12" fill="{MUTED}" '
                     f'text-anchor="middle">{clock(t)}</text>')
        return o

    def line(self, pts, color, width=2, dash=None):
        if len(pts) < 2:
            return []
        d = " ".join(f"{'M' if i == 0 else 'L'}{self.px(t):.1f},{self.py(v):.1f}" for i, (t, v) in enumerate(pts))
        da = f' stroke-dasharray="{dash}"' if dash else ""
        return [f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}" stroke-linejoin="round" '
                f'stroke-linecap="round"{da}/>']

    def label(self, t, v, text, color=INK, dy=-6, anchor="end"):
        return [f'<text x="{self.px(t):.1f}" y="{self.py(v) + dy:.1f}" font-size="12" fill="{color}" '
                f'text-anchor="{anchor}">{text}</text>']


def main():
    rdir, log, start = sys.argv[1], sys.argv[2], hms(sys.argv[3])
    sp = speeds(log, start)
    rm = ram(rdir)
    vr = vram(sys.argv[4:])
    ts = [t for s in sp.values() for t, _ in s] + [t for t, *_ in rm] + [t for t, _ in vr]
    tmin, tmax = min(ts), max(ts)
    xticks = list(range(int(tmin // 600 + 1) * 600, int(tmax) + 1, 600))
    W, L, PW = 1200, 90, 1010
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="1080" font-family="Segoe UI, Arial, sans-serif">',
           f'<rect width="{W}" height="1080" fill="{SURFACE}"/>',
           f'<text x="{L}" y="34" font-size="20" font-weight="700" fill="{INK}">voxelworld round, 5 parallel Claude Code '
           f'sessions through Telecode</text>',
           f'<text x="{L}" y="56" font-size="13" fill="{MUTED}">Generation speed is the mean of llama-server\'s 3-second '
           f'windows per minute, per slot, while that slot generates. Shared CPU: other work on the machine varies.</text>']

    vmax = max([v for s in sp.values() for _, v in s] + [10])
    top = min(80, (int(vmax * 1.05) // 10 + 1) * 10)
    p = Panel(L, 110, PW, 330, tmin, tmax, 0, top, "Generation speed per slot (tok/s)", "", list(range(0, top + 1, 10)))
    out += p.frame(xticks)
    for s in sorted(sp):
        out += p.line([(t, min(v, top)) for t, v in sp[s]], SLOT_COLORS[s % 5], 1.5)
    # legend
    for i, s in enumerate(sorted(sp)):
        lx = L + 330 + i * 110
        out.append(f'<rect x="{lx}" y="{86}" width="14" height="4" rx="2" fill="{SLOT_COLORS[s % 5]}"/>')
        out.append(f'<text x="{lx + 20}" y="{92}" font-size="12" fill="{INK}">slot {s}</text>')
    if vmax > top:
        out.append(f'<text x="{L + PW}" y="{p.y - 14}" font-size="12" fill="{MUTED}" text-anchor="end">'
                   f'brief drafting peaks above {top} tok/s clipped</text>')

    if rm:
        lo = min(min(w, pr) for _, w, pr in rm)
        lo = max(0, int(lo) - 1)
        p2 = Panel(L, 520, PW, 220, tmin, tmax, lo, 26, "llama-server RAM (GB)", "", list(range(lo, 27, 1 if 26 - lo <= 8 else 2)))
        out += p2.frame(xticks)
        out += p2.line([(tmin, 25), (tmax, 25)], MUTED, 1, "4 4")
        out += p2.label(tmax, 25, "25 GB ceiling", MUTED)
        out += p2.line([(t, w) for t, w, _ in rm], SLOT_COLORS[0])
        out += p2.line([(t, pr) for t, _, pr in rm], SLOT_COLORS[2])
        t, w, pr = rm[-1]
        out += p2.label(t, w, f"working set {w:.1f}", INK, -8)
        out += p2.label(t, pr, f"private {pr:.1f}", INK, 16)
        out.append(f'<text x="{L}" y="{p2.y + p2.h + 40}" font-size="12" fill="{MUTED}">Recorded from '
                   f'{clock(rm[0][0])} (recorder started mid-round). Working set minus private = model file pages mapped '
                   f'into memory (reclaimable).</text>')

    if vr:
        p3 = Panel(L, 830, PW, 180, tmin, tmax, 10000, 11800, "GPU memory, whole GPU (MiB)", "",
                   [10000, 10400, 10800, 11200, 11600])
        out += p3.frame(xticks)
        out += p3.line([(tmin, 11650), (tmax, 11650)], MUTED, 1, "4 4")
        out += p3.label(tmax, 11650, "11,650 limit", MUTED)
        out += p3.line(vr, SLOT_COLORS[1])
        t, v = vr[-1]
        out += p3.label(t, v, f"{v:,} MiB", INK, 18)
        out.append(f'<text x="{L}" y="{p3.y + p3.h + 40}" font-size="12" fill="{MUTED}">Sampled once a minute by the '
                   f'round monitor; gap = monitor restart.</text>')
    out.append("</svg>")
    svg = "\n".join(out)
    open(os.path.join(rdir, "chart.svg"), "w", encoding="utf-8").write(svg)
    open(os.path.join(rdir, "chart.html"), "w", encoding="utf-8").write(
        f"<!doctype html><html><body style='margin:0'>{svg}</body></html>")
    print(os.path.join(rdir, "chart.html"))


if __name__ == "__main__":
    main()
