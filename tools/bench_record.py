"""The standard per-run record of every llama.cpp benchmark: run.json in the run's output folder (schema: docs/dev/bench-record.md).

Every bench tool builds one Recorder, fills it as the run goes and calls finish(); the record holds what the run was (tool, arguments,
build, model, the exact llama-server command line, the environment overrides), the conditions it ran under (AC / battery, GPU power
cap, CPU load at the start), its results, the step times and profiler summaries parsed from the server log, and GPU / server-CPU
samples every 2 s taken in-process (no separate sampler to start). tools/bench_index.py and tools/step_times.py read it first.

    rec = Recorder("moe_cache_bench", sys.argv[1:], out_dir, label)
    rec.set_build(exe); rec.set_config(model=..., argv=cmd, env=env, slots=5, depth=150000, sampling="agent")
    rec.start_samples(server_pid)
    ...
    rec.finish(results_dict, server_log_path)
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import glob
import hashlib
import json
import os
import re
import shutil
import statistics as st
import subprocess
import sys
import threading
import time
from pathlib import Path

SCHEMA = 1
ROOT = Path(__file__).resolve().parent.parent
ENV_PREFIXES = ("GGML_", "LLAMA_", "CUDA_")

STEP = re.compile(r"step: (\d+) tokens \((\d+) generated\), (\d+) slots busy, draft ([\d.]+) ms, target ([\d.]+) ms, "
                  r"draft ctx ([\d.]+) ms, per slot (.*)$")
ACC = re.compile(r"task (\d+) \| draft acceptance = [\d.]+ \(\s*(\d+) accepted /\s*(\d+) generated\), mean len =\s*([\d.]+)")
SCHED = re.compile(r"sched_prof: \d+ graphs of (\d+) splits \((\d+) on the CPU\): ([\d.]+) ms = CPU compute ([\d.]+) \+ device launch ([\d.]+) \+ "
                   r"waits ([\d.]+) \+ input copies ([\d.]+) \+ device tail ([\d.]+)")
GRAPH = re.compile(r"cuda graph stats, (\d+) computes:(.*)$")
GRAPH_KIND = re.compile(r" (\w+) (\d+) \(([\d.]+) ms")
PATH = re.compile(r"kv-host path: ([a-z]+[^,]*), cells (\d+), row entries (\d+), ([\d.]+) MiB")
OPPROF = re.compile(r"cuda op profile: (\d+) graphs ([\d.]+) ms:(.*)$")
OP = re.compile(r" (\S+?)\[[^\]]*\] ([\d.]+)/(\d+)")


def _run(cmd: list[str], timeout: float = 10) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def _bind_to_us(proc: subprocess.Popen) -> None:
    """End this helper process with the bench, also when the bench is killed."""
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from process import bind_to_lifetime_job
        bind_to_lifetime_job(proc.pid, proc)
    except Exception:
        pass


def _ps(expr: str) -> str:
    return _run(["powershell", "-NoProfile", "-Command", expr], 20).strip() if sys.platform == "win32" else ""


def conditions() -> dict:
    """AC / battery, charge, CPU load now, the GPU's power cap and clocks (the power mode shows as the cap: quiet 45 W, full 140 W)."""
    c: dict = {}
    if sys.platform == "win32":
        out = _ps("$b = Get-CimInstance Win32_Battery; $p = (Get-CimInstance Win32_Processor).LoadPercentage; "
                  "\"$($b.BatteryStatus),$($b.EstimatedChargeRemaining),$p\"")
        f = out.split(",")
        if len(f) == 3:
            c["ac"] = f[0] == "2" if f[0] else None
            c["charge_pct"] = int(f[1]) if f[1].isdigit() else None
            c["cpu_load_start_pct"] = int(f[2]) if f[2].isdigit() else None
    smi = shutil.which("nvidia-smi")
    if smi:
        q = _run([smi, "--query-gpu=name,power.limit,enforced.power.limit,power.draw,clocks.max.sm,memory.used,driver_version",
                  "--format=csv,noheader,nounits"]).strip().splitlines()
        if q:
            f = [x.strip() for x in q[0].split(",")]
            keys = ["gpu", "gpu_power_limit_w", "gpu_power_cap_w", "gpu_power_idle_w", "gpu_sm_max_mhz", "gpu_mem_used_start_mib", "driver"]
            for k, v in zip(keys, f):
                try:
                    c[k] = float(v) if k not in ("gpu", "driver") else v
                except ValueError:
                    c[k] = v
    # the heaviest other processes right now (load on the machine that is not the bench)
    if sys.platform == "win32":
        top = _ps("Get-Process | Sort-Object CPU -Descending | Select-Object -First 6 Name,Id,@{n='cpu_s';e={[int]$_.CPU}} | "
                  "ConvertTo-Json -Compress")
        try:
            c["top_processes"] = json.loads(top) if top else []
        except ValueError:
            pass
    return c


def build_info(exe: str) -> dict:
    """The binary that ran: path, the DLLs' times and short hashes, and the source commit when it was built from a git tree."""
    b: dict = {"exe": os.path.abspath(exe) if exe else ""}
    d = os.path.dirname(b["exe"])
    files = {}
    for name in ("llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "ggml-cuda.dll", "ggml-cpu.dll", "ggml-base.dll"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 22), b""):
                    h.update(chunk)
            files[name] = {"mtime": _dt.datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec="seconds"),
                           "sha256_12": h.hexdigest()[:12]}
    b["files"] = files
    # a scratch tree (D:/q9rb/build-cuda/bin, D:/q9rb/bench-*) or the patcher's source: the commit and whether it had local edits
    for up in (d, os.path.dirname(d), os.path.dirname(os.path.dirname(d))):
        if os.path.isdir(os.path.join(up, ".git")) or os.path.isfile(os.path.join(up, ".git")):
            b["source"] = up
            b["commit"] = _run(["git", "-C", up, "rev-parse", "--short=12", "HEAD"]).strip()
            b["branch"] = _run(["git", "-C", up, "branch", "--show-current"]).strip()
            b["dirty"] = bool(_run(["git", "-C", up, "status", "--porcelain", "--untracked-files=no"]).strip())
            break
    try:
        b["series_tag"] = json.load(open(ROOT / "patches" / "llama.cpp" / "series.json", encoding="utf-8")).get("tag")
    except Exception:
        pass
    return b


_VOLATILE = {"--port", "--host", "--moe-hybrid-state", "--slot-save-path", "--prefix-log", "--log-file"}


def fingerprint(cfg: dict, build: dict | None) -> str:
    """What decides a result, hashed: the model file, the llama-server arguments without ports and per-run temp paths, the environment
    overrides, slots, depth, prompts, n_predict, sampling, A/B pairs, and the build: the hashes of its binaries (the commit only when a
    record has none: a patched tree keeps one commit through every rebuild). Two runs with the same fingerprint measured the same thing;
    find_repeats() finds earlier ones before a run repeats them."""
    argv = list(cfg.get("argv") or [])[1:]
    keep, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        if a in _VOLATILE:
            skip = True
            continue
        keep.append(a)
    b = build or {}
    ident = {"model_file": os.path.basename(str(cfg.get("model_file") or "")), "argv": keep,
             "env": {k: v for k, v in (cfg.get("env") or {}).items() if k not in ("GGML_AB_PTR",)},
             **{k: cfg.get(k) for k in ("slots", "depth", "prompts", "n_predict", "sampling", "ab_pairs", "tasks")},
             "build": sorted((k, v.get("sha256_12")) for k, v in (b.get("files") or {}).items()) or [b.get("commit"), b.get("dirty")]}
    return hashlib.sha256(json.dumps(ident, sort_keys=True, default=str).encode()).hexdigest()[:16]


def env_overrides(env: dict | None = None) -> dict:
    e = env if env is not None else dict(os.environ)
    return {k: v for k, v in sorted(e.items()) if k.startswith(ENV_PREFIXES) and not k.startswith("CUDA_PATH")}


def _cpu_seconds(pid: int) -> float | None:
    if sys.platform != "win32":
        try:
            with open(f"/proc/{pid}/stat") as fh:
                f = fh.read().split(")")[-1].split()
            return (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")
        except Exception:
            return None
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        ft = [ctypes.c_ulonglong() for _ in range(4)]
        if not k32.GetProcessTimes(h, *[ctypes.byref(x) for x in ft]):
            return None
        return (ft[2].value + ft[3].value) / 1e7
    finally:
        k32.CloseHandle(h)


# Windows performance counters read by one long-lived typeperf (no admin needed): Intel RAPL package / core power in mW, system-wide CPU
# load and the clock relative to base (% Processor Performance, 100 = base clock). DRAM reads 0 on this laptop, so it is not recorded.
_CPU_COUNTERS = (("cpu_pkg_w", r"\Energy Meter(RAPL_Package0_PKG)\Power", 1e-3),
                 ("cpu_cores_w", r"\Energy Meter(RAPL_Package0_PP0)\Power", 1e-3),
                 ("cpu_util_pct", r"\Processor Information(_Total)\% Processor Utility", 1.0),
                 ("cpu_perf_pct", r"\Processor Information(_Total)\% Processor Performance", 1.0))


def energy_wh(rows: list[dict], key: str, t: str = "t") -> float:
    """Energy in Wh of a power column (W), from the samples' own times: they come a little more than `every` seconds apart."""
    pts = [(r[t], r[key]) for r in rows if isinstance(r.get(key), (int, float)) and isinstance(r.get(t), (int, float))]
    return sum((t1 - t0) * (w0 + w1) / 2 for (t0, w0), (t1, w1) in zip(pts, pts[1:])) / 3600


class _CpuMeter(threading.Thread):
    """The latest CPU power / load sample, from `typeperf -si 1` running for the whole run; empty where it cannot run."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.latest: dict = {}
        self.proc = None
        exe = shutil.which("typeperf") if sys.platform == "win32" else None
        if exe:
            try:
                self.proc = subprocess.Popen([exe, *[c for _, c, _ in _CPU_COUNTERS], "-si", "1"], stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, text=True, creationflags=0x08000000)  # CREATE_NO_WINDOW
                _bind_to_us(self.proc)
            except OSError:
                self.proc = None

    def run(self) -> None:
        if self.proc is None or self.proc.stdout is None:
            return
        for line in self.proc.stdout:
            f = [x.strip('"') for x in line.strip().split('","')]
            if len(f) != len(_CPU_COUNTERS) + 1 or not f[0][:1].isdigit():
                continue   # the header, or a line typeperf could not fill
            try:
                self.latest = {k: round(float(v) * scale, 1) for (k, _, scale), v in zip(_CPU_COUNTERS, f[1:])}
            except ValueError:
                pass

    def stop(self) -> None:
        if self.proc is not None:
            try:
                self.proc.kill()
            except OSError:
                pass


def _per_cpu_busy() -> list[float] | None:
    """Busy seconds of every logical CPU since boot (all processes), or None where it cannot be read."""
    if sys.platform != "win32":
        try:
            out = []
            with open("/proc/stat") as fh:
                for line in fh:
                    if line.startswith("cpu") and line[3:4].isdigit():
                        f = [int(x) for x in line.split()[1:]]
                        out.append((sum(f) - f[3] - (f[4] if len(f) > 4 else 0)) / os.sysconf("SC_CLK_TCK"))  # minus idle, iowait
            return out or None
        except Exception:
            return None

    class _PPI(ctypes.Structure):   # SYSTEM_PROCESSOR_PERFORMANCE_INFORMATION; KernelTime includes IdleTime
        _fields_ = [("idle", ctypes.c_longlong), ("kernel", ctypes.c_longlong), ("user", ctypes.c_longlong),
                    ("dpc", ctypes.c_longlong), ("intr", ctypes.c_longlong), ("intr_count", ctypes.c_ulong)]
    try:
        n = os.cpu_count() or 1
        buf = (_PPI * n)()
        ret = ctypes.c_ulong()
        if ctypes.windll.ntdll.NtQuerySystemInformation(8, ctypes.byref(buf), ctypes.sizeof(buf), ctypes.byref(ret)) != 0:
            return None
        return [(c.kernel + c.user - c.idle) / 1e7 for c in buf[:ret.value // ctypes.sizeof(_PPI)]]
    except Exception:
        return None


def _cpu_mask_cores(argv: list) -> list[int]:
    """The logical CPUs of llama-server's --cpu-mask (hex), [] when it has none."""
    for i, a in enumerate(argv[:-1]):
        if a == "--cpu-mask":
            try:
                m = int(str(argv[i + 1]).lower().removeprefix("0x"), 16)
            except ValueError:
                return []
            return [b for b in range(m.bit_length()) if m >> b & 1]
    return []


class _Sampler(threading.Thread):
    """Every `every` s: GPU (nvidia-smi), CPU power / load (typeperf), the server's own CPU seconds (srv_cpu_s) and the CPU seconds of
    the whole machine (all_cpu_s) and of the server's pinned cores (pin_cpu_s), all cumulative from the first sample. Other work on the
    machine = all_cpu_s - srv_cpu_s; other work on the bench's own cores ~ pin_cpu_s - srv_cpu_s (a lower bound: server threads outside
    the mask, e.g. HTTP and driver threads, count as the server's)."""

    def __init__(self, pid: int, every: float = 2.0, pin: list[int] | None = None) -> None:
        super().__init__(daemon=True)
        self.pid, self.every, self.rows = pid, every, []
        self.pin = list(pin or [])
        self.busy0 = _per_cpu_busy()
        self._stop = threading.Event()
        self.smi = shutil.which("nvidia-smi")
        self.cpu = _CpuMeter()
        self.cpu.start()

    def run(self) -> None:
        t0 = time.time()
        while not self._stop.is_set():
            row = {"t": round(time.time() - t0, 1)}
            if self.smi:
                q = _run([self.smi, "--query-gpu=power.draw,utilization.gpu,temperature.gpu,clocks.sm,memory.used,"
                          "clocks_event_reasons.hw_thermal_slowdown,clocks_event_reasons.sw_thermal_slowdown,clocks_event_reasons.sw_power_cap",
                          "--format=csv,noheader,nounits"], 5).strip().split(",")
                if len(q) == 8:
                    try:
                        row.update(power_w=float(q[0]), gpu_util=float(q[1]), temp_c=float(q[2]), sm_mhz=float(q[3]), vram_mib=float(q[4]))
                        # the clock held back by heat (hardware or driver) / by the power limit at this sample
                        row.update(gpu_thermal=int(q[5].strip() == "Active" or q[6].strip() == "Active"), gpu_power_cap=int(q[7].strip() == "Active"))  # the others read "Not Active"
                    except ValueError:
                        pass
            row.update(self.cpu.latest)
            cs = _cpu_seconds(self.pid)
            if cs is not None:
                row["srv_cpu_s"] = round(cs, 2)
            busy = _per_cpu_busy()
            if busy and self.busy0 and len(busy) == len(self.busy0):
                d = [b - b0 for b, b0 in zip(busy, self.busy0)]
                row["all_cpu_s"] = round(sum(d), 2)
                if self.pin:
                    row["pin_cpu_s"] = round(sum(d[c] for c in self.pin if c < len(d)), 2)
            self.rows.append(row)
            self._stop.wait(self.every)

    def stop(self) -> None:
        self._stop.set()
        self.cpu.stop()


def parse_log(path: str) -> dict:
    """Step times (every busy slot generating, by batch size; split A / B when the run was an in-server A/B), acceptance, and the
    profiler lines present (sched_prof, cuda graph stats, kv-host path, cuda op profile) summarised."""
    out: dict = {}
    if not path or not os.path.exists(path):
        return out
    steps, acc, sched, graphs, paths, ops = [], [0, 0, []], [], {}, {}, {}
    n_op = 0
    for line in open(path, encoding="utf-8", errors="replace"):
        m = STEP.search(line)
        if m:
            steps.append(m)
            continue
        m = ACC.search(line)
        if m and m.group(1) != "0":
            acc[0] += int(m.group(2)); acc[1] += int(m.group(3)); acc[2].append(float(m.group(4)))
            continue
        m = SCHED.search(line)
        if m:
            sched.append((int(m.group(1)), [float(m.group(i)) for i in range(3, 9)]))
            continue
        m = GRAPH.search(line)
        if m:
            for k, n, ms in GRAPH_KIND.findall(m.group(2)):
                g = graphs.setdefault(k, [0, 0.0])
                g[0] += int(n); g[1] += int(n) * float(ms)
            continue
        m = PATH.search(line)
        if m:
            p = paths.setdefault(m.group(1), [0, 0.0])
            p[0] += 1; p[1] += float(m.group(4))
            continue
        m = OPPROF.search(line)
        if m and float(m.group(2)) <= 400:   # decode prints; prompt batches are far larger
            n_op += 1
            for name, ms, _ in OP.findall(m.group(3)):
                ops[name] = ops.get(name, 0.0) + float(ms)
    full = max((int(s.group(3)) for s in steps), default=0)
    by: dict = {}
    for s in steps:
        n, gen, busy = int(s.group(1)), int(s.group(2)), int(s.group(3))
        per = s.group(7)
        v = "B" if per.rstrip().endswith("ab 1") else "A"
        cells = [c for c in per.replace(" ab 1", "").split() if c != "-"]
        if busy != full or n != gen or len(cells) != full or not all(c.isdigit() for c in cells):
            continue
        by.setdefault(v, {}).setdefault(n, []).append(float(s.group(4)) + float(s.group(5)) + float(s.group(6)))
    out["steps"] = {"busy_slots": full, "by_variant": {
        v: {str(n): {"median_ms": round(st.median(x), 2), "n": len(x)} for n, x in sorted(d.items())} for v, d in by.items()}}
    for v, d in by.items():
        small = [x for n, xs in d.items() if n <= 24 for x in xs]
        if small:
            out["steps"].setdefault("small_steps_median_ms", {})[v] = round(st.median(small), 2)
    if acc[1]:
        out["acceptance"] = {"accepted": acc[0], "drafted": acc[1], "rate": round(acc[0] / acc[1], 4),
                             "mean_len": round(st.mean(acc[2]), 2)}
    if sched:
        prof: dict = {}
        for splits, v in sched:
            prof.setdefault(splits, []).append(v)
        out["sched_prof"] = {str(k): dict(zip(["wall_ms", "cpu_ms", "launch_ms", "waits_ms", "copies_ms", "tail_ms"],
                                              [round(st.median(c), 2) for c in zip(*v)]), n=len(v)) for k, v in prof.items()}
    if graphs:
        out["cuda_graphs"] = {k: {"count": n, "avg_ms": round(t / n, 3)} for k, (n, t) in graphs.items() if n}
    if paths:
        out["kv_host_paths"] = {k: {"count": n, "avg_mib": round(t / n, 2)} for k, (n, t) in paths.items()}
    if n_op:
        out["gpu_ops_decode_ms"] = {k: round(v / n_op, 3) for k, v in sorted(ops.items(), key=lambda kv: -kv[1])[:30]}
    return out


class Recorder:
    def __init__(self, tool: str, args: list[str], out_dir: str, label: str, variant: str = "") -> None:
        self.out_dir, self.sampler = out_dir, None
        self.rec: dict = {"schema": SCHEMA,
                          "meta": {"time": _dt.datetime.now().isoformat(timespec="seconds"), "tool": tool, "args": list(args),
                                   "label": label, "variant": variant or os.environ.get("BENCH_VARIANT", ""),
                                   "ab_env": os.environ.get("GGML_AB", "")},
                          "conditions": conditions()}

    def set_build(self, exe: str) -> None:
        self.rec["build"] = build_info(exe)

    def set_config(self, **kw) -> None:
        cfg = dict(kw)
        if "env" in cfg:
            cfg["env"] = env_overrides(cfg["env"])
        self.rec["config"] = cfg

    def check_repeats(self, root: str = "data/bench") -> list[str]:
        """Earlier runs with this run's fingerprint, also kept in meta.repeats. Call after set_build and set_config."""
        fp = fingerprint(self.rec.get("config") or {}, self.rec.get("build"))
        own = os.path.normcase(os.path.normpath(self.out_dir)) + " "
        hits = [h for h in find_repeats(fp, root) if not os.path.normcase(h).startswith(own)]
        self.rec["meta"]["repeats"] = hits
        return hits

    def start_samples(self, pid: int) -> None:
        self.sampler = _Sampler(pid, pin=_cpu_mask_cores(list((self.rec.get("config") or {}).get("argv") or [])))
        self.sampler.start()

    def finish(self, results: dict, log_path: str = "") -> str:
        if self.sampler:
            self.sampler.stop()
            rows = self.sampler.rows
            self.rec["samples"] = rows
            pw = [r["power_w"] for r in rows if "power_w" in r]
            if pw:
                self.rec["conditions"]["gpu_power_avg_w"] = round(st.mean(pw), 1)
                self.rec["conditions"]["gpu_util_avg_pct"] = round(st.mean(r.get("gpu_util", 0) for r in rows), 1)
                self.rec["conditions"]["gpu_temp_max_c"] = max(r.get("temp_c", 0) for r in rows)
                # while the GPU works (util > 50 %): the average SM clock and the share of samples held back by heat / the power limit
                busy = [r for r in rows if r.get("gpu_util", 0) > 50 and "sm_mhz" in r]
                if busy:
                    self.rec["conditions"]["gpu_sm_avg_mhz"] = round(st.mean(r["sm_mhz"] for r in busy))
                    self.rec["conditions"]["gpu_thermal_pct"] = round(100 * st.mean(r.get("gpu_thermal", 0) for r in busy), 1)
                    self.rec["conditions"]["gpu_power_cap_pct"] = round(100 * st.mean(r.get("gpu_power_cap", 0) for r in busy), 1)
            cpw = [r["cpu_pkg_w"] for r in rows if "cpu_pkg_w" in r]
            if cpw:
                self.rec["conditions"]["cpu_pkg_avg_w"] = round(st.mean(cpw), 1)
                self.rec["conditions"]["cpu_pkg_wh"] = round(energy_wh(rows, "cpu_pkg_w"), 2)
                self.rec["conditions"]["cpu_cores_avg_w"] = round(st.mean(r.get("cpu_cores_w", 0) for r in rows if "cpu_pkg_w" in r), 1)
                self.rec["conditions"]["cpu_util_avg_pct"] = round(st.mean(r.get("cpu_util_pct", 0) for r in rows if "cpu_pkg_w" in r), 1)
                self.rec["conditions"]["cpu_perf_avg_pct"] = round(st.mean(r.get("cpu_perf_pct", 0) for r in rows if "cpu_pkg_w" in r), 1)
            cs = [r["srv_cpu_s"] for r in rows if "srv_cpu_s" in r]
            if cs:
                self.rec["conditions"]["server_cpu_s"] = cs[-1]
            # CPU split: the bench's server vs other work on the machine, and other work on the server's own pinned cores
            last = next((r for r in reversed(rows) if "all_cpu_s" in r and "srv_cpu_s" in r), None)
            if last and last["t"] > 0:
                c, n = self.rec["conditions"], os.cpu_count() or 1
                srv0 = next((r["srv_cpu_s"] for r in rows if "srv_cpu_s" in r), 0.0)
                srv = last["srv_cpu_s"] - srv0
                c["cpu_all_s"], c["cpu_other_s"] = last["all_cpu_s"], round(max(0.0, last["all_cpu_s"] - srv), 1)
                c["cpu_other_avg_cores"] = round(c["cpu_other_s"] / last["t"], 2)          # other work, in busy cores on average
                c["cpu_other_pct_machine"] = round(100 * c["cpu_other_s"] / (last["t"] * n), 1)
                if "pin_cpu_s" in last and self.sampler.pin:
                    k = len(self.sampler.pin)
                    c["cpu_pin_cores"] = k
                    c["cpu_pin_busy_pct"] = round(100 * last["pin_cpu_s"] / (last["t"] * k), 1)
                    c["cpu_pin_other_pct"] = round(100 * max(0.0, last["pin_cpu_s"] - srv) / (last["t"] * k), 1)
        self.rec["results"] = results
        self.rec.update(parse_log(log_path))
        self.rec["meta"]["end"] = _dt.datetime.now().isoformat(timespec="seconds")
        self.rec["meta"]["fingerprint"] = fingerprint(self.rec.get("config") or {}, self.rec.get("build"))
        os.makedirs(self.out_dir, exist_ok=True)
        path = os.path.join(self.out_dir, "run.json")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(self.rec, fh, indent=1)
        return path


def find_repeats(fp: str, root: str = "data/bench") -> list[str]:
    """Run folders under root whose run.json has this fingerprint: the same build, argv, env and workload measured before. It is
    computed again from each record: the one stored by runs before 2026-12-24 names the commit, not the binary."""
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        if "run.json" in files:
            try:
                with open(os.path.join(dirpath, "run.json"), encoding="utf-8") as fh:
                    rec = json.load(fh)
                meta = rec.get("meta") or {}
                got = fingerprint(rec["config"], rec.get("build")) if rec.get("config") else meta.get("fingerprint")
            except (OSError, ValueError, AttributeError, TypeError):
                continue
            if got == fp:
                hits.append(f"{os.path.normpath(dirpath)} ({meta.get('time', '?')})")
    return sorted(hits)


def load(run_dir: str) -> dict | None:
    """The record of a run folder, or None for runs older than the standard (tools/bench_index.py parses those)."""
    p = os.path.join(run_dir, "run.json")
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding="utf-8"))
        except ValueError:
            return None
    return None


if __name__ == "__main__":
    # python tools/bench_record.py RUN_DIR [LOG]: (re)parse a server log into the steps / profiler blocks, for a quick look
    d = sys.argv[1] if len(sys.argv) > 1 else "."
    logs = sys.argv[2:] or glob.glob(os.path.join(d, "*.log"))
    for lg in logs:
        print(lg, json.dumps(parse_log(lg), indent=1)[:4000])
