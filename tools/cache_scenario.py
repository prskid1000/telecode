"""Prompt reuse in agent-like conversations: how many prompt tokens llama-server re-reads versus reuses, the time to first token,
the server RAM, and whether the outputs are exactly reproducible. One llama-server from telecode's own argv for a model (as
tools/moe_cache_bench.py, whose helpers it uses), greedy requests with cache_prompt and per-token top-N probabilities.

    python tools/cache_scenario.py --model qwen-35b --label base
    python tools/cache_scenario.py --model qwen-35b --label ck16 --set ctx_checkpoints=32 --env GGML_SOME_SWITCH=1
    python tools/cache_scenario.py --model qwen-35b --label quick --scenarios continue,compact --system-tokens 6000
    python tools/cache_scenario.py --compare data/bench/cache_scenario/<runA> data/bench/cache_scenario/<runB>

Scenarios (--scenarios a,b,..., default all, always run in this order in one server, so the cache state carries over):
  continue    system+tools block S (--system-tokens) plus history up to --history-tokens, then --turns turns that each append the
              previous answer and a new user message of --turn-tokens. Expect near-full reuse.
  compact     S + a --summary-tokens summary + a new user message (what an agent sends after compaction). Reusable: S.
  toolchange  the continue conversation (after its turns) again, with the LAST tool definition of S changed (S's last
              ~--tool-tokens differ), then one more turn. Reusable: S up to the change.
  rotate      --rotate-convs conversations (more than the slots) of --rotate-tokens each sharing S, --rotate-rounds rounds
              round-robin, each round after the first appends a turn: eviction / restore across slots (LMCache, cache_ram).
  parallel    --parallel-n requests sent at the same time, all S + a different --parallel-tokens user message.

Prompts are source text from the repo (services/, bot/, llamacpp/, sessions/, backends/, voice/, docgraph/ *.py, sorted), sized by
the server's /tokenize, laid out as an OpenAI-style messages list (tools as text inside the system message) and sent as messages
to /v1/chat/completions, as the proxy sends real traffic: the server then knows the message spans and places its checkpoints at
user-message starts. The same messages through /apply-template give the token list for the `reusable` bookkeeping (a warning when
it differs from the server's prompt size by more than 3 tokens). Fallback (--no-template, or no /apply-template): plain tagged text
to /completion, without message spans (compaction-style reuse then cannot work). The texts are drawn in a fixed order
whatever --scenarios selects, so a scenario's prompts are the same in every run with the same sizes and tokenizer.

Per request (results.requests in <out>/run.json): scenario, conv, turn, prompt_tokens (the server's: cache_n + prompt_n),
rendered_tokens (our rendering), reusable (longest common token prefix of the rendering with any prompt sent before, at most
prompt_tokens - 1), cache_n / prompt_n / prompt_ms from the server's timings, waste = prompt_n - (prompt_tokens - reusable)
(tokens re-read although reusable), wall_ms, the text (reasoning, a "---" line, then the content when the server splits out
reasoning; the content alone is what --answers generated appends) and its sha256, and the top-N probabilities of every generated
token. Summary per scenario: totals, mean / max TTFT (prompt_ms) and wall, server RAM peak (working set, sampled every second here; bench_record's samples hold GPU / CPU). outputs_sha256 hashes every text
in order: equal hashes = identical output. Stdout gets one JSON line: the results without the per-request list.

--compare A B: per request, are the texts equal; for the first mismatching one the token position of the first difference and
the largest |delta p(top1)| before it; overall identical / total and the mean |delta p(top1)| over all aligned positions (positions
before each request's first difference). How a lossy change (e.g. 16-bit checkpoints) is judged.

Safety as moe_cache_bench: refuses while any llama-server.exe runs (waits up to --wait seconds first) or the port is taken, holds a
lock file so two copies cannot start servers, binds the server to a kill-on-close Job, kills it above --vram-limit MiB of GPU
memory, and always stops it on the way out. Environment variables of the caller reach the server (variants: set them, or --env).
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import ctypes
import datetime as _dt
import hashlib
import json
import re
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import moe_cache_bench as mcb  # noqa: E402  (helpers: settings copy, server checks, /completion post, VRAM watch)

SCENARIOS = ("continue", "compact", "toolchange", "rotate", "parallel")
CORPUS_DIRS = ("services", "bot", "llamacpp", "sessions", "backends", "voice", "docgraph")
# a running benchmark reads these: never used as prompt text
EXCLUDE = {"proxy/server.py", "proxy/translate.py", "tray/qt_sections.py", "tools/knob_bench.sh"}
RENDER_TOLERANCE = 3  # tokens: server prompt size vs our rendering of the same messages before a warning
LOCK = os.path.join(tempfile.gettempdir(), "telecode_cache_scenario.lock")


# ---------------------------------------------------------------------------------------------------------------- server access

class Server:
    def __init__(self, port: int, use_template: bool) -> None:
        self.port = port
        self.template = use_template and self._template_works()

    def post(self, path: str, body: dict, timeout: int = 7200) -> dict:
        return mcb._post(self.port, path, body, timeout)

    def _template_works(self) -> bool:
        try:
            r = self.post("/apply-template", {"messages": [{"role": "user", "content": "hi"}]}, 30)
            return isinstance(r.get("prompt"), str) and "hi" in r["prompt"]
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def count(self, text: str) -> int:
        """Tokens of a text fragment (no BOS)."""
        return len(self.post("/tokenize", {"content": text, "add_special": False, "parse_special": True}, 300)["tokens"])

    def tokens(self, prompt: str) -> list[int]:
        """A whole prompt as /completion tokenizes it (BOS added, special tokens parsed)."""
        toks = self.post("/tokenize", {"content": prompt, "add_special": True, "parse_special": True}, 300)["tokens"]
        return [t["id"] if isinstance(t, dict) else int(t) for t in toks]

    def render(self, messages: list[dict]) -> str:
        if self.template:
            return self.post("/apply-template", {"messages": messages}, 300)["prompt"]
        parts = [f"<{m['role']}>\n{m['content']}\n</{m['role']}>\n\n" for m in messages]
        return "".join(parts) + "<assistant>\n"


# ---------------------------------------------------------------------------------------------------------------- prompt text

def load_corpus() -> str:
    parts = []
    for d in CORPUS_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py"), key=lambda q: q.relative_to(ROOT).as_posix()):
            rel = p.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or rel in EXCLUDE:
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            except OSError:
                continue
            parts.append(f"# file: {rel}\n{txt.rstrip()}\n\n")
    corpus = "".join(parts)
    if len(corpus) < 10000:
        raise SystemExit("prompt corpus too small: no source files found under " + ", ".join(CORPUS_DIRS))
    return corpus


class TextSource:
    """Consecutive pieces of the corpus (wrapping around), each cut at a line end to about n tokens by the server's tokenizer."""

    def __init__(self, corpus: str, srv: Server) -> None:
        self.corpus, self.srv, self.pos, self.ratio = corpus, srv, 0, 3.0

    def _peek(self, n_chars: int) -> str:
        out, pos = [], self.pos
        while n_chars > 0:
            piece = self.corpus[pos:pos + n_chars]
            out.append(piece)
            n_chars -= len(piece)
            pos = 0
        return "".join(out)

    def take(self, n_tokens: int) -> str:
        n_tokens = max(16, n_tokens)
        want = int(n_tokens * self.ratio * 1.15) + 400
        for _ in range(8):
            text = self._peek(want)
            have = self.srv.count(text)
            if have >= n_tokens:
                break
            want = int(want * n_tokens / max(1, have) * 1.2) + 400
        self.ratio = len(text) / max(1, have)
        cut = int(len(text) * n_tokens / max(1, have))
        for _ in range(4):
            nl = text.rfind("\n", 0, cut)
            piece = text[:nl + 1] if nl > cut * 0.8 else text[:cut]
            got = self.srv.count(piece)
            if abs(got - n_tokens) <= max(8, n_tokens // 50):
                break
            cut = int(cut * n_tokens / max(1, got))
        self.pos = (self.pos + len(piece)) % len(self.corpus)
        return piece


PREAMBLE = ("You are a coding agent working in a local repository. Read code with the tools, change it carefully, and answer "
            "briefly.\n\n# Tools\n\nYou may call one or more of the functions below. Each is described as JSON.\n\n")


def tool_def(i: int, desc: str) -> str:
    return json.dumps({"type": "function", "function": {
        "name": f"repo_tool_{i:02d}", "description": desc,
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "query": {"type": "string"}},
                       "required": ["path"]}}}) + "\n"


def user_msg(text: str) -> dict:
    return {"role": "user", "content": "Continue with the next part of the code base and tell me what it does.\n\n```\n" + text + "```"}


def asst_msg(text: str) -> dict:
    return {"role": "assistant", "content": text if text.strip() else "(no answer)"}


class Plan:
    """Every text of every scenario, drawn up front in one fixed order (independent of --scenarios)."""

    @staticmethod
    def _make_system(a: argparse.Namespace, srv: Server, src: TextSource, prefix: str = "") -> tuple[str, list[str], int, int]:
        preamble = prefix + PREAMBLE
        tools, total, last_n = [], srv.count(preamble), 0
        while total < a.system_tokens:
            last_n = min(a.tool_tokens, max(64, a.system_tokens - total))
            t = tool_def(len(tools), src.take(last_n))
            tools.append(t)
            total += srv.count(t)
        text = preamble + "".join(tools)
        return text, tools, last_n, srv.count(text)

    def __init__(self, a: argparse.Namespace, srv: Server, src: TextSource) -> None:
        # S: preamble + tool definitions of about --tool-tokens each until --system-tokens
        self.system, tools, last_n, self.system_tokens = self._make_system(a, srv, src)
        # the last tool's description replaced by different text of the same size: S differs in its last ~--tool-tokens
        self.system_changed = PREAMBLE + "".join(tools[:-1]) + tool_def(len(tools) - 1, src.take(last_n))
        self.n_tools = len(tools)
        sys_m = {"role": "system", "content": self.system}

        # continue: history to --history-tokens, ending on a user message
        hist = [] if a.no_system else [sys_m]  # --no-system: the first user message starts right after the template header
        while True:
            hist.append(user_msg(src.take(a.turn_tokens)))
            if len(srv.tokens(srv.render(hist))) >= a.history_tokens - a.turn_tokens // 2:
                break
            hist.append(asst_msg("Here is my reading of it:\n\n" + src.take(a.turn_tokens)))
        self.history = hist
        self.continue_turns = [user_msg(src.take(a.turn_tokens)) for _ in range(a.turns)]
        # compact
        self.summary = src.take(a.summary_tokens)
        self.compact_ask = src.take(a.turn_tokens)
        # toolchange: one more turn after the replay
        self.toolchange_turn = user_msg(src.take(a.turn_tokens))
        # rotate: private start of each conversation sized so the whole first prompt is about --rotate-tokens
        base = len(srv.tokens(srv.render([sys_m, user_msg("")])))
        private = max(200, a.rotate_tokens - base)
        self.rotate_first = [user_msg(src.take(private)) for _ in range(a.rotate_convs)]
        self.rotate_turns = [[user_msg(src.take(a.turn_tokens)) for _ in range(max(0, a.rotate_rounds - 1))]
                             for _ in range(a.rotate_convs)]
        # parallel
        if a.parallel_group_size > 0:
            n_groups = max(1, (a.parallel_n + a.parallel_group_size - 1) // a.parallel_group_size)
            self.parallel_systems = [
                {"role": "system", "content": self._make_system(a, srv, src, f"# Session Group {g}\n")[0]}
                for g in range(n_groups)
            ]
            self.parallel = [
                user_msg(f"# Request p{k} (group {k % n_groups})\n" + src.take(a.parallel_tokens))
                for k in range(a.parallel_n)
            ]
        else:
            self.parallel_systems = []
            self.parallel = [user_msg(src.take(a.parallel_tokens)) for _ in range(a.parallel_n)]


# ---------------------------------------------------------------------------------------------------------------- measuring

def lcp(a: list[int], b: list[int]) -> int:
    n = min(len(a), len(b))
    if a[:n] == b[:n]:
        return n
    lo, hi = 0, n  # a[:lo] == b[:lo], a[:hi] != b[:hi]
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid
    return lo


def top_list(entries: list[dict]) -> list[dict]:
    """Per generated token: id, text and the top-N [id, token, prob] (pre-sampling). Takes /completion's
    completion_probabilities (old and new shapes) or a chat completion's choices[0].logprobs.content."""
    out = []
    for e in entries or []:
        tops = e.get("top_logprobs") or e.get("top_probs") or e.get("probs") or []
        top = []
        for t in tops:
            p = t.get("prob")
            if p is None and t.get("logprob") is not None:
                p = math.exp(t["logprob"])
            top.append([t.get("id"), t.get("token", t.get("tok_str")), p])
        out.append({"id": e.get("id"), "token": e.get("token", e.get("content")), "top": top})
    return out


class RamSampler(threading.Thread):
    """Server working set every second, tagged with the scenario running at the time."""

    def __init__(self, pid: int) -> None:
        super().__init__(daemon=True)
        self.pid, self.rows, self.scenario = pid, [], ""
        self._stop_evt = threading.Event()

    def read(self) -> int | None:
        from llamacpp import ram
        return ram.process_mib(self.pid)

    def run(self) -> None:
        t0 = time.time()
        while not self._stop_evt.is_set():
            mib = self.read()
            if mib is not None:
                self.rows.append({"t": round(time.time() - t0, 1), "scenario": self.scenario, "ram_mib": mib})
            self._stop_evt.wait(1.0)

    def stop(self) -> None:
        self._stop_evt.set()


class Runner:
    def __init__(self, a: argparse.Namespace, srv: Server, ram_sampler: RamSampler | None) -> None:
        self.a, self.srv, self.ram = a, srv, ram_sampler
        self.sent: list[list[int]] = []
        self.requests: list[dict] = []

    def _reusable(self, toks: list[int]) -> int:
        best = max((lcp(toks, p) for p in self.sent), default=0)
        return min(best, max(0, len(toks) - 1))

    def _complete(self, messages: list[dict], prompt: str) -> dict:
        """One greedy request, normalised to {content, reasoning, timings, id_slot, probs}. With the chat template: POST
        /v1/chat/completions with the messages themselves, so the server gets message spans (its checkpoints at user-message
        starts, as for real proxy traffic); `prompt` (the same messages through /apply-template) is bookkeeping only. Plain
        text (--no-template, or no /apply-template): /completion with the rendered prompt."""
        samp = ({"temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0} if self.a.sampling == "agent"
                else {"temperature": 0, "top_k": 1})
        common = {**samp, "seed": self.a.seed, "cache_prompt": not self.a.no_cache, "stream": False}
        if self.srv.template:
            r = self.srv.post("/v1/chat/completions", {"messages": messages, "max_tokens": self.a.n_predict, **common,
                                                       "logprobs": True, "top_logprobs": self.a.n_probs})
            ch = (r.get("choices") or [{}])[0]
            msg = ch.get("message") or {}
            return {"content": msg.get("content") or "", "reasoning": msg.get("reasoning_content") or "",
                    "timings": r.get("timings") or {}, "id_slot": r.get("id_slot"),
                    "probs": top_list((ch.get("logprobs") or {}).get("content") or [])}
        r = self.srv.post("/completion", {"prompt": prompt, "n_predict": self.a.n_predict, **common, "n_probs": self.a.n_probs})
        return {"content": r.get("content") or "", "reasoning": "", "timings": r.get("timings") or {},
                "id_slot": r.get("id_slot"), "probs": top_list(r.get("completion_probabilities") or [])}

    def _record(self, scenario: str, conv: str, turn: int, prompt: str, toks: list[int], reusable: int, r: dict,
                wall_ms: float) -> dict:
        tm = r["timings"]
        cache_n, prompt_n = int(tm.get("cache_n") or 0), int(tm.get("prompt_n") or 0)
        # the server's own prompt size is the reference; our rendering of the same messages only gives `reusable`
        size = cache_n + prompt_n if (cache_n + prompt_n) > 0 else len(toks)
        reusable = min(reusable, max(0, size - 1))
        text = (r["reasoning"] + "\n---\n" + r["content"]) if r["reasoning"] else r["content"]
        rec = {"scenario": scenario, "conv": conv, "turn": turn, "prompt_tokens": size, "rendered_tokens": len(toks),
               "reusable": reusable, "cache_n": cache_n, "prompt_n": prompt_n, "server_prompt_tokens": cache_n + prompt_n,
               "waste": prompt_n - (size - reusable), "prompt_ms": round(float(tm.get("prompt_ms") or 0), 1),
               "wall_ms": round(wall_ms, 1), "predicted_n": tm.get("predicted_n"), "id_slot": r.get("id_slot"),
               "ram_mib": self.ram.read() if self.ram else None,
               "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
               "content": r["content"], "text": text, "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
               "probs": r["probs"]}
        self.requests.append(rec)
        print(f"  {scenario:10s} {conv:9s} t{turn}  prompt {size:6d}  reusable {reusable:6d}  cache_n {cache_n:6d}  "
              f"prompt_n {prompt_n:6d}  waste {rec['waste']:6d}  ttft {rec['prompt_ms']:8.0f} ms  wall {rec['wall_ms']:8.0f} ms",
              file=sys.stderr, flush=True)
        if abs(size - len(toks)) > RENDER_TOLERANCE:
            print(f"  WARNING: the server read {size} prompt tokens, our /apply-template rendering has {len(toks)}: "
                  "`reusable` may be off for this request", file=sys.stderr, flush=True)
        return rec

    def send(self, scenario: str, conv: str, turn: int, messages: list[dict]) -> dict:
        prompt = self.srv.render(messages)
        toks = self.srv.tokens(prompt)
        reusable = self._reusable(toks)
        t0 = time.perf_counter()
        r = self._complete(messages, prompt)
        wall = (time.perf_counter() - t0) * 1000
        self.sent.append(toks)
        return self._record(scenario, conv, turn, prompt, toks, reusable, r, wall)

    def send_parallel(self, scenario: str, items: list[tuple[str, int, list[dict]]], prefetch: bool = False) -> list[dict]:
        prepared = []
        for conv, turn, messages in items:
            prompt = self.srv.render(messages)
            toks = self.srv.tokens(prompt)
            prepared.append((conv, turn, prompt, toks, self._reusable(toks), messages))  # against what was sent before the batch
        barrier = threading.Barrier(len(prepared))

        def go(p: tuple) -> tuple[dict, float]:
            barrier.wait()
            t0 = time.perf_counter()
            if prefetch:  # as the proxy does for a request that waits for a slot
                got_pf = self.srv.post("/lmcache/prefetch", {"tokens": p[3]})
                print(f"  prefetch {p[0]}: {got_pf.get('prefetched')}", file=sys.stderr, flush=True)
            r = self._complete(p[5], p[2])
            return r, (time.perf_counter() - t0) * 1000

        with cf.ThreadPoolExecutor(len(prepared)) as ex:
            got = list(ex.map(go, prepared))
        out = []
        for (conv, turn, prompt, toks, reusable, _m), (r, wall) in zip(prepared, got):
            self.sent.append(toks)
            out.append(self._record(scenario, conv, turn, prompt, toks, reusable, r, wall))
        return out

    def answer(self, rec: dict | None) -> dict:
        if self.a.answers == "fixed" or rec is None:
            return asst_msg("I have read it and will continue.")
        return asst_msg(rec.get("content", rec["text"]))


def run_scenarios(a: argparse.Namespace, plan: Plan, run: Runner, ram_sampler: RamSampler | None,
                  marks: LogMarks | None = None) -> None:
    sys_m = {"role": "system", "content": plan.system}
    state: dict = {"continue": None}

    def continue_messages(answers: list[dict | None]) -> list[dict]:
        msgs = list(plan.history)
        for i, turn in enumerate(plan.continue_turns[:len(answers)]):
            msgs += [run.answer(answers[i]), turn]
        return msgs

    for sc in SCENARIOS:
        if sc not in a.scenarios:
            continue
        if ram_sampler:
            ram_sampler.scenario = sc
        print(f"scenario {sc}", file=sys.stderr, flush=True)
        if marks:
            marks.start(sc)
        if sc == "continue":
            recs = [run.send(sc, "c0", 0, list(plan.history))]
            for t in range(1, a.turns + 1):
                recs.append(run.send(sc, "c0", t, continue_messages(recs[:t])))
            state["continue"] = recs
        elif sc == "compact":
            content = ("This session is being continued from a previous conversation that ran out of context. Summary:\n\n"
                       + plan.summary + "\n\nNext request:\n\n" + plan.compact_ask)
            run.send(sc, "k0", 0, [sys_m, {"role": "user", "content": content}])
        elif sc == "toolchange":
            answers = state["continue"] or [None] * (a.turns + 1)
            msgs = continue_messages(answers[:a.turns])
            msgs[0] = {"role": "system", "content": plan.system_changed}
            r0 = run.send(sc, "c0'", 0, msgs)
            run.send(sc, "c0'", 1, msgs + [run.answer(r0), plan.toolchange_turn])
        elif sc == "rotate":
            convs = [[sys_m, plan.rotate_first[k]] for k in range(a.rotate_convs)]
            last: list[dict | None] = [None] * a.rotate_convs
            for rnd in range(a.rotate_rounds):
                if rnd > 0 and a.rotate_burst:
                    for k in range(a.rotate_convs):
                        convs[k] += [run.answer(last[k]), plan.rotate_turns[k][rnd - 1]]
                    last = run.send_parallel(sc, [(f"r{k}", rnd, convs[k]) for k in range(a.rotate_convs)], prefetch=True)
                    continue
                for k in range(a.rotate_convs):
                    if rnd > 0:
                        convs[k] += [run.answer(last[k]), plan.rotate_turns[k][rnd - 1]]
                    last[k] = run.send(sc, f"r{k}", rnd, convs[k])
        elif sc == "parallel":
            if plan.parallel_systems:
                n_groups = len(plan.parallel_systems)
                items = [(f"p{k}_g{k % n_groups}", 0, [plan.parallel_systems[k % n_groups], plan.parallel[k]])
                         for k in range(a.parallel_n)]
            else:
                items = [(f"p{k}", 0, [sys_m, plan.parallel[k]]) for k in range(a.parallel_n)]
            run.send_parallel(sc, items)
        if marks:
            marks.end(sc)


_SLOT_RE = re.compile(r"\bid\s+(\d+)\s*\|")
_MIB_RE = re.compile(r"size = ([\d.]+) MiB")
_LOG_EVENTS = (  # (key, substring) counted per scenario from the server log; trace lines need -lv 4 (on unless --no-trace)
    ("ckpt_created", "created context checkpoint "),
    ("ckpt_restored", "restored context checkpoint ("),
    ("ckpt_erased_old", "erasing old context checkpoint"),
    ("ckpt_erased_close", "erasing context checkpoint too close"),
    ("ckpt_superseded", "superseding context checkpoint"),
    ("ckpt_invalidated", "erased invalidated context checkpoint"),
    ("gen_ckpt_created", "created generation checkpoint"),
    ("lmc_saves", "LMCache: saved "),
    ("lmc_restores", "LMCache: restored an entry"),
    ("lmc_restore_fail", "LMCache: could not restore"),
    ("lmc_lends", " lends its conversation"),
    ("lmc_disk_writes", "LMCache: wrote "),
)


def log_events(text: str) -> dict:
    """Checkpoint and LMCache activity in one stretch of the server log: counts, MiB created / erased, the most checkpoints
    any slot held at once (ckpt_held_max) and that times the checkpoint size (ckpt_held_mib_max, per slot and summed over
    slots), and LMCache tokens / MiB saved and tokens restored."""
    ev: dict = {k: 0 for k, _ in _LOG_EVENTS}
    ev.update(ckpt_created_mib=0.0, ckpt_erased_mib=0.0, lmc_saved_tokens=0, lmc_saved_mib=0.0, lmc_restored_tokens=0,
              lmc_resumed_tokens=0)
    held: dict[int, int] = {}
    size = 0.0
    for line in text.splitlines():
        for k, sub in _LOG_EVENTS:
            if sub not in line:
                continue
            ev[k] += 1
            m = _MIB_RE.search(line)
            mib = float(m.group(1)) if m else 0.0
            if k == "ckpt_created":
                ev["ckpt_created_mib"] += mib
                size = max(size, mib)
                c = re.search(r"checkpoint (\d+) of", line)
                sl = _SLOT_RE.search(line)
                if c and sl:
                    held[int(sl.group(1))] = max(held.get(int(sl.group(1)), 0), int(c.group(1)))
            elif k in ("ckpt_erased_old", "ckpt_erased_close", "ckpt_invalidated"):
                ev["ckpt_erased_mib"] += mib
            elif k == "lmc_saves":
                m2 = re.search(r"saved (\d+) tokens, ([\d.]+) MiB, draft ([\d.]+) MiB", line)
                if m2:
                    ev["lmc_saved_tokens"] += int(m2.group(1))
                    ev["lmc_saved_mib"] += float(m2.group(2)) + float(m2.group(3))
            elif k == "lmc_restores":
                m2 = re.search(r"entry of (\d+) tokens.*resuming at (\d+)", line)
                if m2:
                    ev["lmc_restored_tokens"] += int(m2.group(1))
                    ev["lmc_resumed_tokens"] += int(m2.group(2))
            break
    ev["ckpt_size_mib"] = round(size, 1)
    ev["ckpt_held_max"] = max(held.values(), default=0)
    ev["ckpt_held_mib_max"] = round(sum(held.values()) * size, 1)
    for k in ("ckpt_created_mib", "ckpt_erased_mib", "lmc_saved_mib"):
        ev[k] = round(ev[k], 1)
    return ev


class LogMarks:
    """Byte offsets of the server log at each scenario's start / end (read through a handle, so the size is current)."""

    def __init__(self, path: str) -> None:
        self.path, self.spans = path, {}

    def _size(self) -> int:
        time.sleep(0.5)  # the server's log thread writes behind
        with open(self.path, "rb") as f:
            return f.seek(0, 2)

    def start(self, sc: str) -> None:
        self.spans[sc] = [self._size(), None]

    def end(self, sc: str) -> None:
        if sc in self.spans:
            self.spans[sc][1] = self._size()

    def events(self) -> dict:
        out = {}
        with open(self.path, "rb") as f:
            for sc, (a, b) in self.spans.items():
                f.seek(a)
                out[sc] = log_events(f.read((b if b is not None else 1 << 40) - a).decode("utf-8", "replace"))
        return out


def summarize(requests: list[dict], ram_rows: list[dict], events: dict | None = None) -> dict:
    out = {}
    for sc in SCENARIOS:
        rs = [r for r in requests if r["scenario"] == sc]
        if not rs:
            continue
        ttft = [r["prompt_ms"] for r in rs]
        wall = [r["wall_ms"] for r in rs]
        ram_sc = [x["ram_mib"] for x in ram_rows if x["scenario"] == sc] + [r["ram_mib"] for r in rs if r.get("ram_mib")]
        out[sc] = {"requests": len(rs), "prompt_tokens": sum(r["prompt_tokens"] for r in rs),
                   "reusable": sum(r["reusable"] for r in rs), "reused": sum(r["cache_n"] for r in rs),
                   "prompt_n": sum(r["prompt_n"] for r in rs), "waste": sum(r["waste"] for r in rs),
                   "ttft_mean_ms": round(sum(ttft) / len(ttft), 1), "ttft_max_ms": max(ttft),
                   "wall_mean_ms": round(sum(wall) / len(wall), 1), "wall_max_ms": max(wall),
                   "ram_peak_mib": max(ram_sc) if ram_sc else None,
                   "render_mismatches": sum(1 for r in rs
                                            if abs(r["prompt_tokens"] - r.get("rendered_tokens", r["prompt_tokens"])) > RENDER_TOLERANCE)}
        if events and sc in events:
            out[sc]["log"] = events[sc]
    return out


def print_summary(summary: dict) -> None:
    print(f"{'scenario':10s} {'req':>3s} {'prompt':>8s} {'reusable':>8s} {'reused':>8s} {'waste':>7s} {'ttft avg':>9s} "
          f"{'ttft max':>9s} {'RAM peak':>9s}", file=sys.stderr)
    for sc, s in summary.items():
        print(f"{sc:10s} {s['requests']:3d} {s['prompt_tokens']:8d} {s['reusable']:8d} {s['reused']:8d} {s['waste']:7d} "
              f"{s['ttft_mean_ms']:9.0f} {s['ttft_max_ms']:9.0f} {str(s['ram_peak_mib']):>9s}", file=sys.stderr)
    if any("log" in s for s in summary.values()):
        print(f"{'scenario':10s} {'ck made':>7s} {'ck MiB':>8s} {'restored':>8s} {'erased':>6s} {'held max':>8s} {'held MiB':>8s} "
              f"{'lmc save':>8s} {'save MiB':>8s} {'lmc rest':>8s} {'lends':>5s}", file=sys.stderr)
        for sc, s in summary.items():
            e = s.get("log")
            if e:
                er = e["ckpt_erased_old"] + e["ckpt_erased_close"] + e["ckpt_superseded"] + e["ckpt_invalidated"]
                print(f"{sc:10s} {e['ckpt_created']:7d} {e['ckpt_created_mib']:8.0f} {e['ckpt_restored']:8d} {er:6d} "
                      f"{e['ckpt_held_max']:8d} {e['ckpt_held_mib_max']:8.0f} {e['lmc_saves']:8d} {e['lmc_saved_mib']:8.0f} "
                      f"{e['lmc_restores']:8d} {e['lmc_lends']:5d}", file=sys.stderr)


# ---------------------------------------------------------------------------------------------------------------- compare mode

def _requests_of(run_dir: str) -> list[dict]:
    p = os.path.join(run_dir, "run.json")
    try:
        rec = json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"cannot read {p}: {e}")
    reqs = (rec.get("results") or {}).get("requests")
    if not isinstance(reqs, list):
        raise SystemExit(f"{p} has no results.requests (not a cache_scenario run?)")
    return reqs


def _p1(entry: dict) -> float | None:
    top = entry.get("top") or []
    return float(top[0][2]) if top and top[0][2] is not None else None


def compare(dir_a: str, dir_b: str) -> int:
    ra, rb = _requests_of(dir_a), _requests_of(dir_b)
    if len(ra) != len(rb):
        print(f"note: {len(ra)} requests in A, {len(rb)} in B; comparing the first {min(len(ra), len(rb))}")
    identical, total, deltas, first_shown = 0, 0, [], False
    print(f"{'#':>3s} {'scenario':10s} {'conv':6s} {'turn':>4s}  {'text':5s} {'prompt':7s} {'aligned':>7s} {'max|dp1|':>9s}")
    for i, (a, b) in enumerate(zip(ra, rb)):
        total += 1
        key_a, key_b = (a["scenario"], a["conv"], a["turn"]), (b["scenario"], b["conv"], b["turn"])
        same = a.get("text_sha256") == b.get("text_sha256")
        identical += same
        pa, pb = a.get("probs") or [], b.get("probs") or []
        ids_a = [e.get("id") if e.get("id") is not None else e.get("token") for e in pa]
        ids_b = [e.get("id") if e.get("id") is not None else e.get("token") for e in pb]
        n = min(len(ids_a), len(ids_b))
        first = next((k for k in range(n) if ids_a[k] != ids_b[k]), None)
        if first is None and not same:
            first = n  # same ids as far as both go, but one is longer / the texts differ
        upto = n if first is None else first
        local = []
        for k in range(upto):
            x, y = _p1(pa[k]), _p1(pb[k])
            if x is not None and y is not None:
                local.append(abs(x - y))
        deltas += local
        prompt_same = a.get("prompt_sha256") == b.get("prompt_sha256")
        mx = max(local) if local else 0.0
        print(f"{i:3d} {a['scenario']:10s} {str(a['conv']):6s} {a['turn']:4d}  {'same' if same else 'DIFF':5s} "
              f"{'same' if prompt_same else 'differs':7s} {upto:7d} {mx:9.2e}" + ("" if key_a == key_b else f"  (B is {key_b})"))
        if not same and not first_shown:
            first_shown = True
            print(f"    first mismatch: request {i}, first different token at position {first}"
                  + (" (the prompts differ too: an earlier answer diverged)" if not prompt_same else ""))
            print(f"    max |delta p(top1)| over the {upto} matching positions before it: {mx:.3e}")
            if first is not None and first < n:
                fa = [(t[1], round(t[2], 4)) for t in (pa[first].get("top") or [])[:2] if t[2] is not None]
                fb = [(t[1], round(t[2], 4)) for t in (pb[first].get("top") or [])[:2] if t[2] is not None]
                print(f"    top-2 there: A {fa}  B {fb}")
    mean = sum(deltas) / len(deltas) if deltas else 0.0
    print(f"identical: {identical} / {total}")
    print(f"mean |delta p(top1)| over {len(deltas)} aligned positions: {mean:.3e}  (max {max(deltas) if deltas else 0.0:.3e})")
    return 0


# ---------------------------------------------------------------------------------------------------------------- lock / main

def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _take_lock() -> bool:
    for _ in range(2):
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                pid = int(open(LOCK, encoding="ascii").read().strip() or 0)
            except (OSError, ValueError):
                pid = 0
            if _pid_alive(pid):
                return False
            try:
                os.remove(LOCK)  # stale: its owner is gone
            except OSError:
                return False
    return False


def _drop_lock() -> None:
    try:
        if open(LOCK, encoding="ascii").read().strip() == str(os.getpid()):
            os.remove(LOCK)
    except (OSError, ValueError):
        pass


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="see the top of tools/cache_scenario.py for the scenarios and the record")
    ap.add_argument("--compare", nargs=2, metavar=("DIR_A", "DIR_B"), help="compare two runs' run.json (no server)")
    ap.add_argument("--model", help="model name in llamacpp.models")
    ap.add_argument("--exe", default="", help="llama-server binary (default: llamacpp.binary)")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="model key edit before argv is built (repeatable)")
    ap.add_argument("--env", action="append", default=[], metavar="KEY=VALUE",
                    help="environment variable for the server (repeatable; the caller's own environment is passed on too)")
    ap.add_argument("--extra", default="", help="extra llama-server args, one quoted string")
    ap.add_argument("--no-trace", action="store_true",
                    help="no -lv 4: the checkpoint counts (created / restored / erased) are trace-level lines and go missing")
    ap.add_argument("--ctx", type=int, default=1000000, help="context size (all slots together)")
    ap.add_argument("--slots", type=int, default=5, help="server slots (model key parallel; a --set parallel=N wins)")
    ap.add_argument("--vram-limit", type=int, default=11650, help="kill the server above this many MiB of GPU memory in use (0 = off)")
    ap.add_argument("--ready-timeout", type=int, default=400, help="seconds to wait for /health")
    ap.add_argument("--wait", type=int, default=60, help="seconds to wait for another llama-server to exit before refusing")
    ap.add_argument("--port", type=int, default=18096)
    ap.add_argument("--max-threads", type=int, default=8, help="thread cap in safe mode")
    ap.add_argument("--no-safe", action="store_true", help="keep priority, mlock and threads as configured (as moe_cache_bench)")
    ap.add_argument("--label", default="run")
    ap.add_argument("--out", default="", help="run folder (default: data/bench/cache_scenario/<time>-<label>)")
    ap.add_argument("--no-repeat", action="store_true", help="exit (code 3) when a run.json under data/bench has this fingerprint")
    ap.add_argument("--scenarios", default=",".join(SCENARIOS), help="comma list of " + ", ".join(SCENARIOS))
    ap.add_argument("--system-tokens", type=int, default=18000, help="size of the system+tools block S")
    ap.add_argument("--tool-tokens", type=int, default=1000, help="size of one tool definition in S")
    ap.add_argument("--history-tokens", type=int, default=30000, help="continue: first prompt size (S + history)")
    ap.add_argument("--turns", type=int, default=3, help="continue: turns after the first request")
    ap.add_argument("--turn-tokens", type=int, default=1000, help="size of a new user message (every scenario)")
    ap.add_argument("--summary-tokens", type=int, default=2000, help="compact: size of the summary")
    ap.add_argument("--rotate-convs", type=int, default=8, help="rotate: conversations (more than the slots)")
    ap.add_argument("--rotate-tokens", type=int, default=20000, help="rotate: first prompt size of each conversation")
    ap.add_argument("--sampling", choices=("greedy", "agent"), default="greedy",
                    help="greedy (temperature 0: repeatable, for --compare) or agent (temperature 1.0, top_p 0.95, top_k 20, as Claude "
                         "Code's requests: real draft acceptance and block verification)")
    ap.add_argument("--rotate-burst", action="store_true",
                    help="rotate: from the second round on, all conversations return at once (more requests than slots), each "
                         "announced to /lmcache/prefetch first")
    ap.add_argument("--rotate-rounds", type=int, default=2, help="rotate: round-robin rounds")
    ap.add_argument("--parallel-n", type=int, default=5, help="parallel: requests sent at once")
    ap.add_argument("--parallel-tokens", type=int, default=1000, help="parallel: size of each user message")
    ap.add_argument("--parallel-group-size", type=int, default=0,
                    help="parallel: if > 0, requests share a ~--system-tokens prefix in groups of this size (k %% n_groups)")
    ap.add_argument("--n-predict", type=int, default=32)
    ap.add_argument("--n-probs", type=int, default=5, help="top-N probabilities per generated token")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--no-system", action="store_true",
                    help="continue: no system message, so the first user message starts where the warm-up's does (exactness test of a checkpoint restore)")
    ap.add_argument("--no-cache", action="store_true",
                    help="cache_prompt false on every request: each prompt is read in full, the reference for --compare (exactness)")
    ap.add_argument("--answers", choices=("generated", "fixed"), default="generated",
                    help="assistant turns appended to a conversation: the model's own answer (as an agent does) or a fixed text "
                         "(prompts then never depend on the outputs)")
    ap.add_argument("--no-template", action="store_true",
                    help="old path: plain tagged text to /completion (no message spans) instead of messages to /v1/chat/completions")
    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    if args.compare:
        return compare(*args.compare)
    if not args.model:
        ap.error("--model is required (or --compare DIR_A DIR_B)")
    args.scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    bad = [s for s in args.scenarios if s not in SCENARIOS]
    if bad:
        ap.error(f"unknown scenario(s): {', '.join(bad)}")
    for kv in args.env:
        k, eq, v = kv.partition("=")
        if not k or not eq:
            ap.error(f"--env expects KEY=VALUE, got '{kv}'")
        os.environ[k] = v
    if not args.out:
        args.out = str(ROOT / "data" / "bench" / "cache_scenario" / f"{_dt.datetime.now():%Y%m%d-%H%M%S}-{args.label}")

    if not _take_lock():
        print(json.dumps({"label": args.label, "error": f"another cache_scenario run holds {LOCK}"}))
        return 2
    try:
        return _run(args)
    finally:
        _drop_lock()


def _run(args: argparse.Namespace) -> int:
    for _ in range(max(1, args.wait // 2)):
        if not mcb._server_running():
            break
        time.sleep(2)
    if mcb._server_running():
        print(json.dumps({"label": args.label, "error": "a llama-server.exe is already running; stop it first"}))
        return 2
    if mcb._port_in_use(args.port):
        print(json.dumps({"label": args.label, "error": f"port {args.port} is already in use"}))
        return 2

    # moe_cache_bench's settings copy: model edits, bench host / port, safe mode; slots go in first so a --set parallel wins
    ns = argparse.Namespace(model=args.model, set=[f"parallel={args.slots}"] + list(args.set), port=args.port, exe=args.exe,
                            no_safe=args.no_safe, max_threads=args.max_threads, ctx=args.ctx)
    os.environ["TELECODE_SETTINGS"] = mcb._make_settings(ns)
    sys.path.insert(0, str(ROOT))
    from llamacpp import argv as A
    from llamacpp import config as lcfg
    from llamacpp import ram
    from process import bind_to_lifetime_job, kill_process_tree

    cmd = A.build_argv(args.model)
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    if args.extra:
        cmd += [x.strip('"') for x in shlex.split(args.extra, posix=(os.name != "nt"))]
    if not args.no_trace and not any(x in ("-lv", "--verbosity", "--log-verbosity") for x in cmd):
        cmd += ["-lv", "4"]
    if os.environ.get("BENCH_PRINT_CMD"):
        print(json.dumps(cmd))
        return 0

    os.makedirs(args.out, exist_ok=True)
    log = open(os.path.join(args.out, f"tc_{args.label}.log"), "w")
    import bench_record
    rec = bench_record.Recorder("cache_scenario", sys.argv[1:], args.out, args.label)
    rec.set_build(cmd[0])
    child_env = lcfg.spawn_env(args.model)
    workload = {k: getattr(args, k) for k in ("scenarios", "system_tokens", "tool_tokens", "history_tokens", "turns", "turn_tokens",
                                              "summary_tokens", "rotate_convs", "rotate_tokens", "rotate_rounds", "rotate_burst", "parallel_n",
                                              "parallel_tokens", "parallel_group_size", "n_probs", "seed", "sampling", "answers", "no_template", "no_cache", "no_system")}
    rec.set_config(model=args.model, model_file=next((cmd[i + 1] for i, x in enumerate(cmd[:-1]) if x in ("--model", "-m")), ""),
                   argv=cmd, env=child_env if child_env is not None else dict(os.environ), slots=args.slots,
                   depth=args.system_tokens, prompts=None, n_predict=args.n_predict, sampling=args.sampling, sets=args.set,
                   extra=args.extra, ab_pairs=0, tasks=workload)
    repeats = rec.check_repeats()
    if repeats:
        print(f"note: this configuration was measured before: {'; '.join(repeats[:3])}" + (" ..." if len(repeats) > 3 else ""),
              file=sys.stderr)
        if args.no_repeat:
            print("--no-repeat: not running it again", file=sys.stderr)
            log.close()
            return 3

    peak = mcb._VramPeak(args.vram_limit)
    proc = None
    ram_sampler: RamSampler | None = None
    run: Runner | None = None
    marks: LogMarks | None = None
    meta: dict = {}

    def emit(results: dict) -> None:
        full = dict(results)
        if run is not None:
            full["requests"] = run.requests
        if ram_sampler is not None:
            full["ram_samples"] = ram_sampler.rows
        print(json.dumps(results))
        try:
            log.flush()
            rec.finish(full, log.name)
        except Exception as e:  # the record must never cost the run its result line
            print(f"(run.json not written: {e})", file=sys.stderr)

    try:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=child_env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        bind_to_lifetime_job(proc.pid, proc)  # a hard exit of this script takes the server with it
        rec.start_samples(proc.pid)
        peak.kill = lambda: mcb.force_stop(proc)
        peak.start()
        t0 = time.time()
        while True:
            if proc.poll() is not None:
                emit({"label": args.label, "error": f"server exited ({proc.returncode}); see {log.name}"})
                return 1
            if time.time() - t0 > args.ready_timeout:
                emit({"label": args.label, "error": "NOT READY"})
                return 1
            try:
                if json.load(urllib.request.urlopen(f"http://{mcb.BENCH_HOST}:{args.port}/health", timeout=2)).get("status") == "ok":
                    break
            except Exception:
                pass
            time.sleep(2)
        ready_s = round(time.time() - t0, 1)

        srv = Server(args.port, not args.no_template)
        print(f"ready in {ready_s} s; requests via {'/v1/chat/completions (messages; /apply-template for bookkeeping)' if srv.template else '/completion (plain text)'}; building prompts",
              file=sys.stderr, flush=True)
        plan = Plan(args, srv, TextSource(load_corpus(), srv))
        meta = {"template": srv.template, "system_tokens": plan.system_tokens, "tools": plan.n_tools,
                "history_messages": len(plan.history)}
        ram_sampler = RamSampler(proc.pid)
        ram_sampler.start()
        run = Runner(args, srv, ram_sampler)
        # warm-up (not recorded): first graphs / allocations out of the measured requests
        warm_m = [{"role": "user", "content": "Say hello."}]
        warm = srv.render(warm_m)
        run._complete(warm_m, warm)
        run.sent.append(srv.tokens(warm))

        marks = LogMarks(log.name)
        run_scenarios(args, plan, run, ram_sampler, marks)
        ram_sampler.stop()
        log.flush()
        summary = summarize(run.requests, ram_sampler.rows, marks.events())
        print_summary(summary)
        texts = [r["text"] for r in run.requests]
        emit({"label": args.label, **meta, "scenarios": summary, "requests_n": len(run.requests),
              "outputs_sha256": hashlib.sha256(json.dumps(texts).encode("utf-8")).hexdigest(),
              "peak_vram_mib": peak.peak, "ready_s": ready_s,
              "server_ram_peak_mib": max((x["ram_mib"] for x in ram_sampler.rows), default=None),
              "server_ram_mib": ram.process_mib(proc.pid), "ram_free_mib": ram.available_mib()})
        return 0
    except (OSError, ValueError, KeyError) as e:
        # the server went away mid-run (the VRAM limit killed it, or it crashed): keep the record, say why
        if ram_sampler is not None:
            ram_sampler.stop()
        emit({"label": args.label, **meta, "error": ("over the VRAM limit: " if peak.exceeded else "server lost: ")
              + f"{type(e).__name__}: {e}", "peak_vram_mib": peak.peak,
              "scenarios": summarize(run.requests, ram_sampler.rows if ram_sampler else [],
                                     marks.events() if marks else None) if run else {}})
        return 1
    finally:
        peak.stop()
        if ram_sampler is not None:
            ram_sampler.stop()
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
