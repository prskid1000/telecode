"""Benchmark one llama-server configuration: telecode's own argv for a model (plus edits),
a fixed set of greedy prompts, tokens/s out. Used to compare MoE expert-cache settings
and patched builds; it does not touch settings.json or the running telecode.

    python tools/moe_cache_bench.py --model qwen-35b --label base
    python tools/moe_cache_bench.py --model qwen-35b --label cache3g \\
        --exe D:/llama/llama-server.exe --set n_cpu_moe=99 --set moe_cache_mib=3000 \\
        --set moe_cache_cpu_miss=true --extra "--no-warmup"

Prints ONE json line: {label, pp_tok_s, tg_tok_s, runs, outputs_sha256, peak_vram_mib, ready_s, server_ram_mib, ram_free_mib}.
  runs             per-prompt generation tok/s
  outputs_sha256   hash of the generated texts — equal hashes = identical output (greedy, seed 1)
  peak_vram_mib    highest GPU memory in use (nvidia-smi, first GPU, 1 s polling; the whole GPU,
                   not just llama-server) or null when nvidia-smi cannot be read

Gentler than production by default (--no-safe turns all of it off): realtime / high priority and
mlock are dropped, threads are capped at --max-threads, context at 8192 (--ctx overrides). It refuses to
run while any llama-server.exe is already running (a benchmark next to a loaded model measures
nothing and can exhaust memory), and always kills its own server on the way out.
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BENCH_HOST = "127.0.0.1"

PROMPTS = [
    "Write a long detailed essay about the history of the printing press.",
    "Explain how a B-tree works and implement insertion in Python.",
    "Describe the water cycle in detail, then list ten unrelated trivia facts.",
    "Write a Rust function that parses a CSV line with quoted fields, with tests.",
]


def _parse_value(v: str):
    try:
        return json.loads(v)
    except ValueError:
        return v


def _server_running() -> bool:
    """True when any llama-server process exists (Windows: tasklist)."""
    exe = shutil.which("tasklist")
    if not exe:
        return False
    out = subprocess.run([exe, "/FI", "IMAGENAME eq llama-server.exe", "/NH"],
                         capture_output=True, text=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return "llama-server.exe" in (out.stdout or "").lower()


def _port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((BENCH_HOST, port)) == 0


def _blank_secrets(node: object) -> None:
    """Empty every token / key / password string: the copy sits in %TEMP% and no bench needs them."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(v, str) and str(k).lower().endswith(("token", "api_key", "apikey", "secret", "password")):
                node[k] = ""
            else:
                _blank_secrets(v)
    elif isinstance(node, list):
        for v in node:
            _blank_secrets(v)


def force_stop(proc: subprocess.Popen) -> None:
    """End a server we spawned, for good: TerminateProcess first (it needs no helper and cannot time out), then its tree."""
    from process import kill_process_tree
    if proc.poll() is not None:
        return
    try:
        proc.kill()
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        kill_process_tree(proc.pid, force=True)


def _make_settings(args: argparse.Namespace) -> str:
    """Temp copy of settings.json with the bench edits applied; returns its path."""
    src = os.environ.get("TELECODE_SETTINGS") or str(ROOT / "settings.json")
    s = json.load(open(src, encoding="utf-8"))
    g = s.setdefault("llamacpp", {})
    m = g.get("models", {}).get(args.model)
    if m is None:
        raise SystemExit(f"model '{args.model}' is not in llamacpp.models")
    for kv in args.set:
        k, _, v = kv.partition("=")
        if not k or not _:
            raise SystemExit(f"--set expects key=value, got '{kv}'")
        m[k] = _parse_value(v)

    g["host"], g["port"], g["api_key"] = BENCH_HOST, args.port, ""
    # the copy lives in a temp folder: paths relative to the settings folder must be made absolute first
    base = Path(src).resolve().parent
    def _abs(p: object) -> object:
        raw = str(p or "").strip()
        return str((base / raw).resolve()) if raw and ("/" in raw or "\\" in raw) and not Path(raw).is_absolute() else p
    g["binary"] = _abs(g.get("binary"))
    if m.get("path"):
        m["path"] = _abs(m["path"])
    if args.exe:
        g["binary"] = os.path.abspath(args.exe)

    if not args.no_safe:
        for key in ("prio", "prio_batch"):
            if int(g.get(key) or 0) > 0:
                g[key] = 0
        if "mlock" in str(g.get("load_mode") or ""):
            g["load_mode"] = "none"
        for key in ("threads", "threads_batch"):
            cur = int(g.get(key) or 0)
            if cur > args.max_threads or (key == "threads" and cur == 0):
                g[key] = args.max_threads
        if args.ctx is None:
            args.ctx = min(int(m.get("ctx_size") or 8192), 8192)
    if args.ctx is not None:
        m["ctx_size"] = args.ctx
        m["ctx_size_spec"] = 0

    _blank_secrets(s)
    folder = tempfile.mkdtemp(prefix="moe_bench_")
    # the server's relative data folders (LMCache, expert state) land in it too: nothing reads them after the run
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    f = os.path.join(folder, "settings.json")
    with open(f, "w", encoding="utf-8") as fh:
        json.dump(s, fh)
    return f


def _post(port: int, path: str, body: dict, timeout: int = 900) -> dict:
    req = urllib.request.Request(f"http://{BENCH_HOST}:{port}{path}", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


# the argv values a saved slot depends on: another model, context or K/V layout cannot restore it
_STATE_FLAGS = ("--model", "-m", "--ctx-size", "-c", "--cache-type-k", "-ctk", "--cache-type-v", "-ctv", "--parallel", "-np",
                "--model-draft", "-md", "--spec-type")


def _slot_key(cmd: list[str], text: str) -> str:
    vals = [(a, cmd[i + 1]) for i, a in enumerate(cmd[:-1]) if a in _STATE_FLAGS]
    vals += [(a, "") for a in cmd if a in ("--kv-unified", "-kvu", "--swa-full")]
    return hashlib.sha256(json.dumps([vals, text]).encode("utf-8")).hexdigest()[:16]


def _slot_prime(port: int, cache_dir: str, cmd: list[str], slot: int, text: str, tail: int) -> dict:
    """Restore slot `slot` from the cache, or read the filler into it once (no token generated) and save it.
    The saved state stops `tail` tokens short of the filler's end, cut on token ids (so it is an exact prefix of every
    measured prompt): the first round still reads a `tail`-token chunk at depth, as a run without the cache does when
    it reads its second prompt, and every prompt only appends to the restored state."""
    fn = f"{_slot_key(cmd, text + f'|tail={tail}')}_s{slot}.bin"
    t = time.time()
    if os.path.exists(os.path.join(cache_dir, fn)):
        r = _post(port, f"/slots/{slot}?action=restore", {"filename": fn}, timeout=1800)
        return {"slot": slot, "restored": True, "n": r.get("n_restored"), "s": round(time.time() - t, 1)}
    toks = _post(port, "/tokenize", {"content": text})["tokens"]
    toks = toks[:max(1, len(toks) - tail)]
    _post(port, "/completion", {"prompt": toks, "n_predict": 0, "temperature": 0, "cache_prompt": True, "id_slot": slot}, 7200)
    r = _post(port, f"/slots/{slot}?action=save", {"filename": fn}, timeout=1800)
    return {"slot": slot, "restored": False, "n": r.get("n_saved"), "s": round(time.time() - t, 1)}


class _VramPeak(threading.Thread):
    """Polls GPU memory in use four times a second, keeps the maximum, and kills the server above the limit."""

    def __init__(self, limit_mib: int = 0) -> None:
        super().__init__(daemon=True)
        self.peak: int | None = None
        self.limit_mib = limit_mib
        self.exceeded = False
        self.kill = None  # called to stop the server being measured (set once it runs)
        self._stop_evt = threading.Event()

    def run(self) -> None:
        from llamacpp import vram
        unreadable = 0
        while not self._stop_evt.is_set():
            used = vram.used_vram_mib()
            if used is None and self.limit_mib > 0 and self.peak is not None:
                # it was readable before: after ~10 s without a reading the limit is not being watched any more
                unreadable += 1
                if unreadable >= 40:
                    print("VRAM guard: GPU memory cannot be read any more, stopping the server", file=sys.stderr)
                    self.exceeded = True
                    if self.kill is not None:
                        self.kill()
            else:
                unreadable = 0
            if used is not None and (self.peak is None or used > self.peak):
                self.peak = used
            if used is not None and self.limit_mib > 0 and used > self.limit_mib:
                # this laptop hard-crashes when the GPU memory runs full: stop the server before that, and keep trying
                # until the memory is back (a kill can fail or time out on a loaded machine)
                self.exceeded = True
                if self.kill is not None:
                    self.kill()
            self._stop_evt.wait(0.25)

    def stop(self) -> None:
        self._stop_evt.set()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--model", required=True, help="model name in llamacpp.models")
    ap.add_argument("--exe", default="", help="llama-server binary (default: llamacpp.binary)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="model key edit before argv is built (repeatable), e.g. n_cpu_moe=99")
    ap.add_argument("--extra", default="", help="extra llama-server args, one quoted string")
    ap.add_argument("--vram-limit", type=int, default=11600, help="kill the server when the GPU memory in use passes this many MiB (0 = off)")
    ap.add_argument("--probs", type=int, default=0, help="also record the top-N token probabilities of every generated token (tc_<label>_probs.json)")
    ap.add_argument("--cache-prompt", action="store_true",
                    help="let the server reuse the cached prefix between the prompts (long --pad: one prefill, then decode at that context)")
    ap.add_argument("--pad-file", action="append", default=[], metavar="PATH",
                    help="real text as the filler instead of --pad's one repeated sentence (repeatable, read in order): a long prompt "
                         "whose parts differ, as a real conversation's do; --pad-chars cuts it")
    ap.add_argument("--pad-chars", type=int, default=0, help="keep this many characters of the --pad-file text (0 = all)")
    ap.add_argument("--pad-tokens", type=int, default=0,
                    help="cut the filler to about this many tokens (counted by the server's /tokenize)")
    ap.add_argument("--slots", type=int, default=1,
                    help="send every prompt to this many slots at once (id_slot 0..N-1), each with its own filler (the text "
                         "rotated, so no prefix is shared): the load of N parallel conversations. Adds slot_runs and wall_tok_s")
    ap.add_argument("--gen-during-prefill", type=float, default=0, metavar="SECONDS",
                    help="slot 0 generates --n-predict tokens (ignore_eos); SECONDS later slot 1 sends the filler as a long prompt. "
                         "Reports slot 0's decode speed while slot 1's prompt is read (needs parallel >= 2)")
    ap.add_argument("--chat", action="store_true",
                    help="send the prompts as chat turns (/v1/chat/completions): the model's own template, so thinking and the "
                         "answer are both generated; the output kept is the reasoning plus the content")
    ap.add_argument("--pad", type=int, default=0, help="prepend this many filler sentences (about 12 tokens each) so prompts reach the prompt-batch paths")
    ap.add_argument("--prompts", type=int, default=len(PROMPTS), help="how many prompts to run (cycles the 4 built-in)")
    ap.add_argument("--no-repeat", action="store_true",
                    help="exit (code 3) when a run.json under data/bench already has this run's fingerprint")
    ap.add_argument("--ab", type=int, default=0, metavar="N",
                    help="with --slots > 1: after the --prompts rounds, N pairs of rounds in one loaded server, A B B A ..., every request of a "
                         "round sending \"ab\": 0 / 1 (variant B = the environment in GGML_AB, ggml-ab.h of the patched build). The prefix "
                         "stays cached (--cache-prompt), so a pair costs two decode rounds, not two loads and prefills. Adds ab_rounds / ab")
    ap.add_argument("--slot-cache", default="", metavar="DIR",
                    help="save every slot's state after its first prefill of the filler (llama-server --slot-save-path DIR) and "
                         "restore it in later runs instead of reading the filler again: a 5 x 150k run skips its ~6 min prefill. "
                         "The key covers the filler, model, context, K/V settings and --slot-cache-tail. The long first prefill is not "
                         "measured in a restored run, and its rounds differ from a run without the cache (round 1 reads the tail chunk, "
                         "later rounds almost nothing): compare cache runs only with cache runs")
    ap.add_argument("--slot-cache-tail", type=int, default=4096, metavar="TOKENS",
                    help="with --slot-cache: the saved state stops this many tokens before the filler's end, so the first round "
                         "reads a chunk of that size at depth (the prompt-chunk figure knob_bench reports); 0 = save at the end")
    ap.add_argument("--n-predict", type=int, default=192)
    ap.add_argument("--sampling", choices=("greedy", "agent"), default="greedy",
                    help="every measured request (one slot, --slots, --chat): greedy (temperature 0, top_k 1: repeatable output, drafts almost always accepted) or agent "
                         "(temperature 1.0, top_p 0.95, top_k 20, as Claude Code's requests through the proxy: real draft acceptance)")
    ap.add_argument("--label", default="run")
    ap.add_argument("--out", default=str(ROOT / "data" / "logs" / "moe_bench"), help="directory for the log and outputs")
    ap.add_argument("--max-threads", type=int, default=8, help="thread cap in safe mode")
    ap.add_argument("--ctx", type=int, default=None, help="context size (safe mode default: min(model ctx, 8192))")
    ap.add_argument("--no-safe", action="store_true", help="keep priority, mlock, threads and context as configured")
    ap.add_argument("--port", type=int, default=18096)
    ap.add_argument("--ready-timeout", type=int, default=400, help="seconds to wait for /health")
    args = ap.parse_args()

    # BENCH_PRINT_CMD only builds and prints the command line (vram_plan.py uses it); it never
    # spawns, so the "already running" guards below must not block it.
    if not os.environ.get("BENCH_PRINT_CMD"):
        # the previous run's server may still be exiting (back-to-back runs): give it a minute
        for _ in range(30):
            if not _server_running():
                break
            time.sleep(2)
        if _server_running():
            print(json.dumps({"label": args.label, "error": "a llama-server.exe is already running; stop it first"}))
            return 2
        if _port_in_use(args.port):
            print(json.dumps({"label": args.label, "error": f"port {args.port} is already in use"}))
            return 2

    os.environ["TELECODE_SETTINGS"] = _make_settings(args)
    sys.path.insert(0, str(ROOT))
    from llamacpp import argv as A
    from llamacpp import config as lcfg
    from process import kill_process_tree

    cmd = A.build_argv(args.model)
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    if args.extra:
        cmd += [a.strip('"') for a in shlex.split(args.extra, posix=(os.name != "nt"))]

    if args.slot_cache:
        os.makedirs(args.slot_cache, exist_ok=True)
        cmd += ["--slot-save-path", os.path.abspath(args.slot_cache)]

    if os.environ.get("BENCH_PRINT_CMD"):
        print(json.dumps(cmd))
        return 0
    os.makedirs(args.out, exist_ok=True)
    log = open(os.path.join(args.out, f"tc_{args.label}.log"), "w")
    peak = _VramPeak(args.vram_limit)
    proc = None
    # the standard run record (tools/bench_record.py, docs/dev/bench-record.md): run.json next to the server log
    import bench_record
    rec = bench_record.Recorder("moe_cache_bench", sys.argv[1:], args.out, args.label)
    rec.set_build(cmd[0])
    child_env = lcfg.spawn_env(args.model)
    rec.set_config(model=args.model, model_file=next((cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a in ("--model", "-m")), ""),
                   argv=cmd, env=child_env if child_env is not None else dict(os.environ), slots=args.slots,
                   depth=args.pad_tokens or None, prompts=args.prompts, n_predict=args.n_predict, sampling=args.sampling,
                   sets=args.set, extra=args.extra, ab_pairs=getattr(args, "ab", 0))
    # the same build, argv, env and workload measured before: say so (a deliberate repeat, e.g. base A base, is fine),
    # and stop when --no-repeat asks for it
    repeats = rec.check_repeats()
    if repeats:
        print(f"note: this configuration was measured before: {'; '.join(repeats[:3])}" + (" ..." if len(repeats) > 3 else ""),
              file=sys.stderr)
        if args.no_repeat:
            print("--no-repeat: not running it again", file=sys.stderr)
            sys.exit(3)

    def _emit(summary: dict) -> None:
        print(json.dumps(summary))
        try:
            log.flush()
            rec.finish(summary, log.name)
        except Exception as e:  # the record must never cost the run its result line
            print(f"(run.json not written: {e})", file=sys.stderr)

    try:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env=child_env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        rec.start_samples(proc.pid)
        # forced: nothing graceful ends a windowless llama-server (a run once went on to 11,895 MiB past the limit)
        peak.kill = lambda: force_stop(proc)
        peak.start()
        t0 = time.time()
        while True:
            if proc.poll() is not None:
                why = "over the VRAM limit (killed by the guard); " if peak.exceeded else ""
                _emit(({"label": args.label, "error": why + f"server exited ({proc.returncode}); see {log.name}",
                        "peak_vram_mib": peak.peak}))
                return 1
            if time.time() - t0 > args.ready_timeout:
                _emit(({"label": args.label, "error": "NOT READY"}))
                return 1
            try:
                url = f"http://{BENCH_HOST}:{args.port}/health"
                if json.load(urllib.request.urlopen(url, timeout=2)).get("status") == "ok":
                    break
            except Exception:
                pass
            time.sleep(2)

        ready_s = round(time.time() - t0, 1)
        from llamacpp import ram
        filler = "The archive keeps a ledger of shipments, one line per crate. " * args.pad
        if args.pad_file:
            filler = "".join(open(f, encoding="utf-8", errors="replace").read() + "\n" for f in args.pad_file)
            filler = (filler[:args.pad_chars] if args.pad_chars > 0 else filler) + "\n\n"
        if args.pad_tokens > 0:
            n_tok = len(_post(args.port, "/tokenize", {"content": filler})["tokens"])
            filler = filler[:int(len(filler) * min(1.0, args.pad_tokens / max(1, n_tok)))] + "\n\n"
        outs, tg, pp, probs, pn = [], [], [], [], []
        if args.gen_during_prefill:
            # slot 0 answers a short prompt; once it is generating, slot 1 sends the long filler prompt: how fast does slot 0 keep
            # generating while slot 1's prompt is read (--prompt-defer-steps), and how fast is that prompt read
            import concurrent.futures as cf
            _post(args.port, "/completion", {"prompt": PROMPTS[0], "n_predict": 16, "temperature": 0})
            rows = []
            for i in range(max(1, args.prompts)):
                with cf.ThreadPoolExecutor(2) as ex:
                    t1 = time.time()
                    fa = ex.submit(_post, args.port, "/completion",
                                   {"prompt": PROMPTS[i % len(PROMPTS)], "n_predict": args.n_predict, "temperature": 0, "top_k": 1,
                                    "seed": 1, "cache_prompt": False, "id_slot": 0, "ignore_eos": True}, 7200)
                    time.sleep(args.gen_during_prefill)
                    fb = ex.submit(_post, args.port, "/completion",
                                   {"prompt": f"Conversation {i + 2}.\n" + filler + PROMPTS[(i + 1) % len(PROMPTS)], "n_predict": 16,
                                    "temperature": 0, "top_k": 1, "seed": 1, "cache_prompt": False, "id_slot": 1}, 7200)
                    ra, rb = fa.result(), fb.result()
                rows.append({"gen_tok_s": round(ra["timings"]["predicted_per_second"], 1), "gen_n": ra["timings"]["predicted_n"],
                             "gen_s": round(ra["timings"]["predicted_ms"] / 1000, 1),
                             "prefill_tok_s": round(rb["timings"]["prompt_per_second"], 1), "prefill_n": rb["timings"]["prompt_n"],
                             "prefill_s": round(rb["timings"]["prompt_ms"] / 1000, 1), "wall_s": round(time.time() - t1, 1)})
                outs.append(ra["content"])
            with open(os.path.join(args.out, f"tc_{args.label}.json"), "w", encoding="utf-8") as fh:
                json.dump(outs, fh)
            _emit(({"label": args.label, "gen_during_prefill": rows, "peak_vram_mib": peak.peak, "ready_s": ready_s,
                              "server_ram_mib": ram.process_mib(proc.pid), "ram_free_mib": ram.available_mib()}))
            return 0
        # agent sampling for every measured request (one slot too); the warm-ups stay greedy
        samp = ({"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0} if args.sampling == "agent"
                else {"temperature": 0, "top_k": 1})
        if args.slots > 1:
            import concurrent.futures as cf
            _post(args.port, "/completion", {"prompt": PROMPTS[0], "n_predict": 16, "temperature": 0})
            cut = [len(filler) * k // args.slots for k in range(args.slots)]
            fills = [f"Conversation {k + 1}.\n" + filler[cut[k]:] + filler[:cut[k]] for k in range(args.slots)]
            slot_runs, wall = [], []
            primed = [_slot_prime(args.port, args.slot_cache, cmd, k, fills[k], args.slot_cache_tail) for k in range(args.slots)] if args.slot_cache else []

            def one(k: int, i: int, ab: int = 0) -> dict:
                return _post(args.port, "/completion",
                             {"prompt": fills[k] + PROMPTS[(i + k) % len(PROMPTS)], "n_predict": args.n_predict, **samp,
                              "seed": 1, "cache_prompt": bool(args.cache_prompt), "id_slot": k, **({"ab": ab} if ab else {})}, timeout=7200)

            with cf.ThreadPoolExecutor(args.slots) as ex:
                for i in range(max(1, args.prompts)):
                    t1 = time.time()
                    rs = list(ex.map(lambda k: one(k, i), range(args.slots)))
                    dt = time.time() - t1
                    outs += [r["content"] for r in rs]
                    slot_runs.append([round(r["timings"]["predicted_per_second"], 1) for r in rs])
                    tg.append(sum(r["timings"]["predicted_per_second"] for r in rs) / len(rs))
                    pp.append(sum(r["timings"]["prompt_per_second"] for r in rs) / len(rs))
                    wall.append({"s": round(dt, 1), "prompt_tokens": sum(r["timings"]["prompt_n"] for r in rs),
                                 "tokens": sum(r["timings"]["predicted_n"] for r in rs),
                                 "wall_tok_s": round(sum(r["timings"]["predicted_n"] for r in rs) / dt, 1)})
                ab_rounds = []
                for j in range(2 * max(0, args.ab)):
                    v = (0, 1, 1, 0)[j % 4]
                    # A B B A and the prompt rotation both repeat every 4 rounds: shift by 2 after each four, so that over
                    # 4 pairs both variants see every prompt equally often
                    i = max(1, args.prompts) + j + 2 * (j // 4)
                    t1 = time.time()
                    rs = list(ex.map(lambda k: one(k, i, v), range(args.slots)))
                    dt = time.time() - t1
                    ab_rounds.append({"v": "AB"[v], "s": round(dt, 1), "tokens": sum(r["timings"]["predicted_n"] for r in rs),
                                      "wall_tok_s": round(sum(r["timings"]["predicted_n"] for r in rs) / dt, 1),
                                      "tg_tok_s": round(sum(r["timings"]["predicted_per_second"] for r in rs) / len(rs), 2)})
            with open(os.path.join(args.out, f"tc_{args.label}.json"), "w", encoding="utf-8") as fh:
                json.dump(outs, fh)
            ab = {}
            if args.ab:
                import statistics
                for v in "AB":
                    w = [r["wall_tok_s"] for r in ab_rounds if r["v"] == v]
                    ab[v] = {"wall_tok_s_median": statistics.median(w), "rounds": w}
            _emit(({"label": args.label, "pp_tok_s": round(sum(pp) / len(pp), 1), "tg_tok_s": round(sum(tg) / len(tg), 2),
                              "slot_runs": slot_runs, "rounds": wall, **({"slot_cache": primed} if primed else {}), "peak_vram_mib": peak.peak, "ready_s": ready_s,
                              # several slots decode in batches whose make-up follows timing, so equal hashes are likely only
                              # with one slot; compare per slot in tc_<label>.json
                              "outputs_sha256": hashlib.sha256(json.dumps(outs).encode("utf-8")).hexdigest(),
                              "server_ram_mib": ram.process_mib(proc.pid), "ram_free_mib": ram.available_mib(),
                              **({"ab_rounds": ab_rounds, "ab": ab} if args.ab else {})}))
            return 0
        primed = []
        if args.slot_cache:
            primed = [_slot_prime(args.port, args.slot_cache, cmd, 0, filler, args.slot_cache_tail)]
        else:
            _post(args.port, "/completion", {"prompt": filler + PROMPTS[0], "n_predict": 16, "temperature": 0, "cache_prompt": bool(args.cache_prompt)})
        for i in range(max(1, args.prompts)):
            if args.chat:
                r = _post(args.port, "/v1/chat/completions",
                          {"messages": [{"role": "user", "content": filler + PROMPTS[i % len(PROMPTS)]}], "max_tokens": args.n_predict,
                           **samp, "seed": 1, "cache_prompt": bool(args.cache_prompt)})
                msg = r["choices"][0]["message"]
                outs.append((msg.get("reasoning_content") or "") + "\n---\n" + (msg.get("content") or ""))
                probs.append(None)
                tg.append(r["timings"]["predicted_per_second"])
                pp.append(r["timings"]["prompt_per_second"])
                continue
            r = _post(args.port, "/completion",
                      {"prompt": filler + PROMPTS[i % len(PROMPTS)], "n_predict": args.n_predict, **samp, "seed": 1, "cache_prompt": bool(args.cache_prompt), **({"n_probs": args.probs} if args.probs else {})})
            outs.append(r["content"])
            pn.append(r["timings"].get("prompt_n"))
            probs.append(r.get("completion_probabilities"))
            tg.append(r["timings"]["predicted_per_second"])
            pp.append(r["timings"]["prompt_per_second"])
        with open(os.path.join(args.out, f"tc_{args.label}.json"), "w", encoding="utf-8") as fh:
            json.dump(outs, fh)
        if args.probs:
            with open(os.path.join(args.out, f"tc_{args.label}_probs.json"), "w", encoding="utf-8") as fh:
                json.dump(probs, fh)
        _emit(({
            "label": args.label,
            "pp_tok_s": round(sum(pp) / len(pp), 1),
            "tg_tok_s": round(sum(tg) / len(tg), 2),
            "runs": [round(x, 1) for x in tg],
            "outputs_sha256": hashlib.sha256(json.dumps(outs).encode("utf-8")).hexdigest(),
            "prompt_n": pn,
            **({"slot_cache": primed} if primed else {}),
            "peak_vram_mib": peak.peak,
            "ready_s": ready_s,
            "server_ram_mib": ram.process_mib(proc.pid),
            "ram_free_mib": ram.available_mib(),
        }))
        return 0
    except (OSError, ValueError) as e:
        # the server went away mid-run (the VRAM limit killed it, or it crashed): keep the record, say why
        over = peak.exceeded
        _emit({"label": args.label, "error": ("over the VRAM limit: " if over else "server lost: ") + f"{type(e).__name__}: {e}",
               "peak_vram_mib": peak.peak})
        return 1
    finally:
        peak.stop()
        if proc is not None and proc.poll() is None:
            kill_process_tree(proc.pid, force=False)
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                kill_process_tree(proc.pid, force=True)
                proc.kill()
        log.close()


if __name__ == "__main__":
    sys.exit(main())
