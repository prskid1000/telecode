"""Speculative-decoding benchmark on telecode's own llama-server command line.

For each configuration (a model + setting overrides), the server is planned first (llama-server's own memory plan, as telecode's
preflight does) and skipped when plan + CUDA runtime + what is already on the GPU would pass --vram-max; then it is started, a
VRAM watchdog kills it above --vram-kill, and four chat tasks run:

  write   fresh prose (no repetition to copy from)
  code    a fresh implementation
  edit    return a ~1.2k-token source file with one rename (most of the output copies the prompt: n-gram / suffix drafting territory)
  deep    a question over ~24k tokens of mixed source files (decode speed with a long context, and prefill speed)

Prints one JSON line per configuration and appends it to --out; each configuration also gets a folder next to it
(<out without .jsonl>/<label>/) with the server log and the standard run.json (docs/dev/bench-record.md). Run with telecode's venv python (llamacpp imports need its deps).

usage: telecode-venv/Scripts/python.exe tools/spec_bench.py --config CASES.json [--out data/bench/spec.jsonl] [--only LABEL,...]
CASES.json: [{"label": "27b-mtp2", "model": "qwen3.8-27b", "set": {"draft_n": 2}}, ...]
  optional per case: "exe" (another llama-server), "extra" (more args, a list), "env" (more environment), "known_peak_mib"
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from llamacpp import argv as A  # noqa: E402
from llamacpp import auto_cache, preflight, vram  # noqa: E402
from llamacpp import config as cfg  # noqa: E402

PORT = 18089
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

EDIT_FILE = ROOT / "llamacpp" / "ram.py"
DEEP_FILES = ["llamacpp/vram.py", "llamacpp/ram.py", "llamacpp/preflight.py", "llamacpp/auto_cache.py", "llamacpp/argv.py",
              "llamacpp/updater.py", "llamacpp/load_bench.py", "llamacpp/flag_audit.py"]


def _tasks() -> list[dict]:
    edit_src = EDIT_FILE.read_text(encoding="utf-8")
    deep, n = [], 0
    for f in DEEP_FILES:
        t = (ROOT / f).read_text(encoding="utf-8", errors="replace")
        deep.append(f"=== {f} ===\n{t}")
        n += len(t)
        if n > 90_000:  # about 24k tokens
            break
    return [
        {"name": "write", "n": 400, "msg": "Write a detailed essay about the history of the printing press and its effect on science."},
        {"name": "code", "n": 400, "msg": "Implement an LRU cache class in Python with O(1) get and put, then write five pytest tests for it."},
        {"name": "edit", "n": 1000, "msg": "Return the complete Python file below unchanged, except rename every occurrence of the identifier "
                                          "`available` to `avail_now`. Output only the code, no explanation.\n\n```python\n" + edit_src + "\n```",
         "prefill": "```python\n"},
        {"name": "deep", "n": 300, "msg": "\n\n".join(deep) + "\n\nIn about 200 words: which of these files decide how much GPU memory a "
                                                              "llama-server start may use, and how do they work together?"},
    ]


def _post(path: str, body: dict, timeout: float = 900.0) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _healthy() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, creationflags=CREATE_NO_WINDOW)


class Watchdog(threading.Thread):
    def __init__(self, pid: int, limit: int):
        super().__init__(daemon=True)
        self.pid, self.limit, self.peak, self.killed, self.stop = pid, limit, 0, False, threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            used = vram.used_vram_mib() or 0
            self.peak = max(self.peak, used)
            if self.limit and used > self.limit:
                self.killed = True
                _kill_tree(self.pid)
                return
            time.sleep(0.25)


def _argv(model: str, overrides: dict) -> list[str]:
    ov = dict(overrides)
    if auto_cache.enabled(model):
        planned = auto_cache.plan(model) or {}
        for k, v in planned.items():
            ov.setdefault(k, v)
    a = A.build_argv(model, ov)
    a[0] = str(cfg.resolve_path(a[0])) if not os.path.isabs(a[0]) else a[0]
    if "--port" in a:
        a[a.index("--port") + 1] = str(PORT)
    else:
        a += ["--port", str(PORT)]
    return a


def run_case(case: dict, vram_max: int, vram_kill: int, tasks: list[dict], run_dir: Path | None = None) -> dict:
    model, label = case["model"], case["label"]
    res: dict = {"label": label, "model": model, "set": case.get("set", {}), "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    argv = _argv(model, case.get("set", {}))
    if case.get("exe"):          # another build (a scratch tree) on the same command line
        argv[0] = case["exe"]
    argv += [str(x) for x in case.get("extra", [])]
    res["argv"] = " ".join(argv[1:])
    env = {**cfg.spawn_env(model), **{k: str(v) for k, v in (case.get("env") or {}).items()}}
    plan = preflight.planned_mib(list(argv), env)
    base = vram.used_vram_mib() or 0
    overhead = cfg.preflight_overhead_mib()
    if plan is None:
        # --fit off (the 27B with override_tensor) prints no plan: only a configuration with a measured peak runs
        known = case.get("known_peak_mib")
        if not known:
            res["error"] = "no memory plan and no known_peak_mib"
            return res
        plan = {"total": int(known) - overhead}
    need = plan["total"] + overhead + base
    res["plan_mib"], res["need_mib"] = plan["total"], need
    if need > vram_max:
        res["error"] = f"skipped: plans {need} MiB > {vram_max}"
        return res
    # the run folder: server log + run.json (tools/bench_record.py, docs/dev/bench-record.md)
    run_dir = run_dir or (ROOT / "data" / "bench" / "spec" / label)
    run_dir.mkdir(parents=True, exist_ok=True)
    import bench_record
    rec = bench_record.Recorder("spec_bench", sys.argv[1:], str(run_dir), label, variant=label)
    rec.set_build(argv[0])
    rec.set_config(model=model, argv=argv, env=env, sets=case.get("set", {}), extra=case.get("extra", []),
                   sampling="temperature 0.6 / top_p 0.95 / top_k 20", tasks=[t["name"] for t in tasks], slots=1)
    log_path = run_dir / f"tc_{label}.log"
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env, creationflags=CREATE_NO_WINDOW)
    rec.start_samples(proc.pid)
    wd = Watchdog(proc.pid, vram_kill)
    wd.start()
    try:
        t0 = time.time()
        while not _healthy():
            if proc.poll() is not None or wd.killed:
                res["error"] = "killed by the VRAM watchdog" if wd.killed else f"server exited ({proc.returncode})"
                return res
            if time.time() - t0 > 600:
                res["error"] = "startup timeout"
                return res
            time.sleep(1)
        res["load_s"] = round(time.time() - t0, 1)
        sampling = {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "min_p": 0.0, "seed": 1234,
                    "chat_template_kwargs": {"enable_thinking": False}}
        for t in tasks:
            msgs = [{"role": "user", "content": t["msg"]}]
            if t.get("prefill"):
                # the reply starts inside the code block, so every configuration copies the same file (a fair n-gram / suffix test)
                msgs.append({"role": "assistant", "content": t["prefill"]})
            body = {"messages": msgs, "max_tokens": t["n"], **sampling}
            r = _post("/v1/chat/completions", body)
            tm = r.get("timings", {})
            res[t["name"]] = {
                "tg": round(tm.get("predicted_per_second", 0.0), 2),
                "pp": round(tm.get("prompt_per_second", 0.0), 1),
                "n": tm.get("predicted_n"),
                "prompt_n": tm.get("prompt_n"),
                "draft": tm.get("draft_n"),
                "accepted": tm.get("draft_n_accepted"),
            }
            if wd.killed:
                res["error"] = "killed by the VRAM watchdog"
                break
    except Exception as exc:  # noqa: BLE001
        res["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        wd.stop.set()
        _kill_tree(proc.pid)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        log.close()
        res["peak_vram_mib"] = wd.peak
        try:
            rec.finish(res, str(log_path))
        except Exception as e:  # the record must never cost the run its result line
            print(f"(run.json not written: {e})", file=sys.stderr)
        time.sleep(3)
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", default=str(ROOT / "data" / "bench" / "spec.jsonl"))
    ap.add_argument("--only", default="")
    ap.add_argument("--vram-max", type=int, default=11400, help="skip a configuration whose plan + runtime + GPU in use passes this (MiB)")
    ap.add_argument("--vram-kill", type=int, default=11650, help="kill the server above this GPU memory in use (MiB)")
    a = ap.parse_args()
    cases = json.loads(Path(a.config).read_text(encoding="utf-8"))
    only = {x for x in a.only.split(",") if x}
    tasks = _tasks()
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    for c in cases:
        if only and c["label"] not in only:
            continue
        r = run_case(c, a.vram_max, a.vram_kill, tasks, Path(a.out).with_suffix("") / c["label"])
        line = json.dumps(r)
        print(line, flush=True)
        with open(a.out, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
