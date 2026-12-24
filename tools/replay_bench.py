"""Realistic transcript-replay benchmark for local models and Telecode proxy.

Ported from D:\\Codebase\\.claude's localbench workflow into standalone Telecode tooling
(zero kitlib/bossy dependencies), upgraded with:
  - Concurrent multi-slot execution (--slots / --concurrency N) without manual sharding
  - Direct HTTP streaming against Telecode proxy (:1235) or llama-server (plus optional claude CLI)
  - Optional --managed llama-server launch with Recorder (tools/bench_record.py) + VRAM limit guard
  - Multi-turn conversation replay (--replay-mode multiturn) in addition to single-turn shadow replay
  - 100% compatibility with existing local-bench sets (e.g. D:\\Codebase\\.claude\\.state\\local-bench)

Usage:
  python tools/replay_bench.py build   --set dev --roles checky,watchy -n 4
  python tools/replay_bench.py curate  --set standard-200 --curate 200
  python tools/replay_bench.py degrade --degrade standard-200 --set bad-prompt -n 3
  python tools/replay_bench.py run     --set standard-200 --model qwen4-35b-a3b --slots 5
  python tools/replay_bench.py score   --set standard-200 --model qwen4-35b-a3b
  python tools/replay_bench.py report  --set standard-200 --model qwen4-35b-a3b --by-tier
  python tools/replay_bench.py baseline / diff --set standard-200 --model qwen4-35b-a3b
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as _dt
import hashlib
import http.client
import json
import os
import os.path as osp
from pathlib import Path
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CUT_RES = 2500
CUT_CMD = 1500
CUT_ALL = 60000
MODES = ("vague", "noformat", "noisy")
NOISE = [
    "2026-01-01T00:00:00Z INFO heartbeat ok",
    "WARN retry 1/3 after timeout (ignored)",
    "DEBUG cache hit ratio 0.93",
    "INFO gc pause 12ms",
]
STEPS_AT = "=== STEP INSTRUCTIONS (already carried out) ===\n"
CALLS_AT = "\n\n=== TOOL CALLS ALREADY RUN (in order) ===\n"
SCHEMA_AT = "\n\n=== JSON SCHEMA OF THE ANSWER"

PREFIX = (
    "SHADOW TASK. No tools exist in this session: never call a tool, never search for one; every command below has already run.\n"
    "Below: the instructions a workflow step gave an agent, then every tool call that agent made, in order, with its output "
    "(long outputs cut). Your job: write the final answer that step returns, judged from those outputs, as ONE JSON object "
    "matching the schema at the end. Reply with the JSON object only: no prose, no code fence.\n\n"
    "=== STEP INSTRUCTIONS (already carried out) ===\n"
)

ITEM_KEYS = ("id", "code", "file", "path", "check", "ref", "name", "title", "key", "task")
DEFAULT_BENCH_ROOT = ROOT / "data" / "bench" / "replay"
ANALYSIS_RE = re.compile(r"triage|review|revy|rechy|briefy|decide|debate|spec|brief|plan|watchy|audit|verify|dispute|question|compare|learn|retro")


# ---------------------------------------------------------------------------------------------------------------- Store helpers

def sanitize_name(name: str) -> str:
    return re.sub(r"[^\w.~-]", "_", str(name))


def bench_dir(bench_root: Path, st: str, model: str | None = None, create: bool = False) -> Path:
    p = bench_root / sanitize_name(st)
    if model:
        p = p / sanitize_name(model)
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def rjson(p: str | Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def wjson(p: str | Path, v) -> None:
    path = Path(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def is_frozen(bench_root: Path, st: str) -> bool:
    return bool((rjson(bench_dir(bench_root, st) / "set.json", {}) or {}).get("frozen"))


def build_refusal(a: argparse.Namespace, bench_root: Path, st: str) -> str | None:
    td = bench_dir(bench_root, st) / "tasks"
    if is_frozen(bench_root, st) and not (a.force and a.unfreeze):
        return f"build: set {st} is frozen: pass --force --unfreeze to rebuild it, or pick another --set"
    if td.is_dir() and any(td.iterdir()) and not a.force and not (a.add and a.verb == "build"):
        return f"build: set {st} already has tasks ({td}): pass --force to rebuild or --add to append"
    return None


def tasks_of(bench_root: Path, st: str, ids: list[str] | None = None, roles: list[str] | None = None) -> tuple[Path, list[str]]:
    td = bench_dir(bench_root, st) / "tasks"
    found = sorted(p.name for p in td.iterdir() if p.is_dir()) if td.is_dir() else []
    if ids:
        want = set(ids)
        found = [i for i in found if i in want]
    if roles:
        want_r = set(roles)
        found = [i for i in found if (rjson(td / i / "meta.json", {}) or {}).get("role") in want_r]
    return td, found


# ---------------------------------------------------------------------------------------------------------------- Reply parsing & scoring

def json_object(t: str) -> dict | None:
    """Extract the largest balanced JSON object substring from text t, or None."""
    dec, best, span = json.JSONDecoder(strict=False), None, -1
    for m in re.finditer(r"\{", t or ""):
        try:
            v, end = dec.raw_decode(t, m.start())
        except ValueError:
            continue
        if isinstance(v, dict) and v and end - m.start() > span:
            best, span = v, end - m.start()
    return best


def parse_reply(t: str) -> dict:
    """Parse structured JSON reply from raw model output (handling fences or embedded objects)."""
    t = (t or "").strip()
    tool_rx = r'<tool_call>|<function=|"tool_calls"|"name"\s*:\s*"(Bash|PowerShell|Read|Grep|Glob|Edit|Write|ToolSearch|shell)"'
    out = {"strict": None, "repairable": None, "lenient": None, "toolText": bool(re.search(tool_rx, t))}
    try:
        v = json.loads(t)
        if isinstance(v, dict):
            out["strict"] = v
    except ValueError:
        pass
    body = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        v = json.loads(body, strict=False)
        if isinstance(v, dict):
            out["repairable"] = v
    except ValueError:
        pass
    out["lenient"] = json_object(t)
    return out


def valid(v, s: dict) -> bool:
    """Validate decoded benchmark answer v against JSON schema fragment s."""
    t = s.get("type")
    if t == "object":
        return (
            isinstance(v, dict)
            and all(k in v for k in s.get("required", []))
            and all(valid(v[k], ps) for k, ps in (s.get("properties") or {}).items() if k in v)
        )
    if t == "array":
        return isinstance(v, list) and all(valid(x, s.get("items") or {}) for x in v)
    return {
        "string": lambda: isinstance(v, str),
        "boolean": lambda: isinstance(v, bool),
        "number": lambda: isinstance(v, (int, float)) and not isinstance(v, bool),
    }.get(t, lambda: True)()


def derive_schema(v: dict) -> dict:
    names = {bool: "boolean", int: "number", float: "number", str: "string", list: "array", dict: "object"}
    return {
        "type": "object",
        "properties": {k: ({"type": names[type(x)]} if type(x) in names else {}) for k, x in v.items()},
        "required": list(v),
    }


def deep_schema(v):
    names = {bool: "boolean", int: "number", float: "number", str: "string"}
    if isinstance(v, dict):
        return {"type": "object", "properties": {k: deep_schema(x) for k, x in v.items()}, "required": list(v)}
    if isinstance(v, list):
        d = next((x for x in v if isinstance(x, dict)), None)
        return {"type": "array", "items": deep_schema(d)} if d else {"type": "array"}
    return {"type": names[type(v)]} if type(v) in names else {}


CONTRACT_SYSTEM = (
    "Your whole reply is ONE JSON object: no analysis, no reasoning, no prose before or after, no code fence."
)


def contract_tail_of(td: Path, tid: str) -> str:
    cloud = rjson(td / tid / "cloud.json", {}) or {}
    return (
        "Shape of the answer (every key required, values copied from the tool outputs, list items with the keys shown):\n"
        + json.dumps(deep_schema(cloud), ensure_ascii=False)
        + "\n"
    )


def contract_of(td: Path, tid: str) -> str:
    return f"{CONTRACT_SYSTEM} {contract_tail_of(td, tid)}"


def _append_contract_tail(messages: list[dict], tail: str) -> list[dict]:
    """Attach per-task JSON contract at the tail of the final user message so shared system/prompt prefixes stay reusable."""
    if not tail:
        return messages
    msgs = [dict(m) for m in messages]
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            c = msgs[i].get("content")
            if isinstance(c, list):
                msgs[i]["content"] = list(c) + [{"type": "text", "text": "\n" + tail}]
            else:
                msgs[i]["content"] = (str(c or "") + "\n\n" + tail).lstrip("\n")
            return msgs
    msgs.append({"role": "user", "content": tail})
    return msgs


def facts(text: str) -> set[str]:
    t = str(text)
    fs = set(re.findall(r"https?://\S+?(?=[\s)\]`'\",;]|$)", t)) | set(re.findall(r"\b\d+/\d+\b", t))
    lead = re.match(r"\s*([A-Z][A-Z_]{3,})\b", t)
    return {f.rstrip(".") for f in fs | ({lead.group(1)} if lead else set())}


def salient(text: str) -> set[str]:
    ws = (w.rstrip(".:!-") for w in re.findall(r"[\w./:#!-]+", str(text).lower()))
    return {w for w in ws if len(w) >= 5 or re.search(r"\d|[._/:#!]", w)}


def recall(c: str, l: str) -> float:
    cs, ls = salient(c), salient(l)
    if not cs:
        return float(" ".join(str(c).lower().split()) == " ".join(str(l).lower().split()))
    return 0.0 if len(ls) > 4 * max(4, len(cs)) else len(cs & ls) / len(cs)


def is_enum(s: str) -> bool:
    return len(s) <= 300 and not re.search(r"\s", s.strip())


def item_key(x) -> str | None:
    if not isinstance(x, dict):
        return None
    for k in ITEM_KEYS:
        if x.get(k) not in (None, ""):
            return str(x[k]).strip().lower()
    return None


def make_judge(model: str, cache_path: Path, url: str = ""):
    """Cached semantic judge via local claude CLI or OpenAI chat endpoint."""
    cache = rjson(cache_path, {}) or {}
    ask_tpl = (
        "Reference text:\n<<<\n%s\n>>>\n\nCandidate text:\n<<<\n%s\n>>>\n\n"
        "Does the candidate state the same facts as the reference, with no contradiction and nothing invented? "
        "Wording, order and level of detail may differ; a missing minor detail is fine; a missing or wrong key fact "
        '(id, number, name, decision, state) is not. Reply with ONE JSON object only: {"same": true or false, "reason": "<one sentence>"}'
    )

    def judge(c: str, l: str) -> bool | None:
        key = sha(c + "\0" + l)
        if key in cache:
            return cache[key]["same"]
        raw = ""
        try:
            if url:
                raw, _ = _http_chat(url.rstrip("/"), model, [{"role": "user", "content": ask_tpl % (c[:3000], l[:3000])}], "", timeout=180)
            else:
                exe = shutil.which("claude") or "claude"
                pr = subprocess.run(
                    [exe, "-p", "--model", model, "--tools=", "--strict-mcp-config", "--no-session-persistence"],
                    input=ask_tpl % (c[:3000], l[:3000]),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                )
                raw = pr.stdout
            d = json_object(raw)
        except (OSError, subprocess.SubprocessError, http.client.HTTPException, RuntimeError):  # RuntimeError: the judge's stream failed
            d = None
        if not isinstance(d, dict) or not isinstance(d.get("same"), bool):
            return None
        cache[key] = {"same": d["same"], "reason": str(d.get("reason", ""))[:300], "judge": model, "ref": c[:240], "cand": l[:240]}
        wjson(cache_path, cache)
        return d["same"]

    return judge


def text_same(c: str, l: str, judge_fn=None) -> bool:
    if not str(l or "").strip():
        return False
    r = recall(c, l)
    if r >= 0.8 or judge_fn is None:
        return r >= 0.5
    v = judge_fn(str(c), str(l))
    return r >= 0.5 if v is None else v


def same_value(c, l, judge_fn=None) -> bool:
    if isinstance(c, bool):
        return l is c or str(l).lower() == str(c).lower()
    if isinstance(c, (int, float)):
        try:
            return not isinstance(l, bool) and float(l) == c
        except (TypeError, ValueError):
            return False
    if c is None:
        return l in (None, "", [], {})
    if isinstance(c, str):
        return c.strip().lower() == str(l if l is not None else "").strip().lower() if is_enum(c) else text_same(c, l, judge_fn)
    if isinstance(c, dict):
        return isinstance(l, dict) and compare(c, l, judge_fn)[0]
    if isinstance(c, list):
        return list_match(c, l if isinstance(l, list) else [], judge_fn)[0]
    return c == l


def list_match(c: list, l: list, judge_fn=None) -> tuple[bool, str]:
    if not c:
        return not l, f"items: {len(l)} where none"
    vals = lambda x: " ".join(map(str, x.values())) if isinstance(x, dict) else str(x)
    used, hit = set(), 0
    for ci in c:
        k = item_key(ci)
        if isinstance(ci, dict):
            cands = [
                j
                for j, li in enumerate(l)
                if j not in used and isinstance(li, dict) and (item_key(li) == k if k is not None else recall(vals(ci), vals(li)) >= 0.5)
            ]
            j = max(cands, key=lambda j: sum(same_value(v, l[j].get(f), judge_fn) for f, v in ci.items()), default=None)
            ok = j is not None and compare(ci, l[j], judge_fn)[0]
        else:
            j = next((j for j, li in enumerate(l) if j not in used and same_value(ci, li, judge_fn)), None)
            ok = j is not None
        if j is not None and ok:
            used.add(j)
            hit += 1
    extra = len(l) - len(used)
    return hit / len(c) >= 0.6 and extra <= max(1, len(c) // 2), f"items {hit}/{len(c)}" + (f" +{extra} extra" if extra else "")


def compare(cloud: dict, loc: dict, judge_fn=None) -> tuple[bool, str]:
    if not cloud:
        return not loc, "fields 0/0"
    loc = loc if isinstance(loc, dict) else {}
    bad = [k for k, v in cloud.items() if not same_value(v, loc.get(k), judge_fn)]
    gate = [k for k in bad if isinstance(cloud[k], bool) or (isinstance(cloud[k], str) and is_enum(cloud[k]))]
    return not gate and (len(cloud) - len(bad)) / len(cloud) >= 0.7, f"fields {len(cloud) - len(bad)}/{len(cloud)}" + (
        f" differ {bad[:5]}" if bad else ""
    )


def outcome(loc: dict, cloud: dict, judge_fn=None) -> tuple[bool, str]:
    if set(cloud) == {"ok", "output"}:
        if loc.get("ok") != cloud.get("ok"):
            return False, f"ok {loc.get('ok')} vs {cloud.get('ok')}"
        cf = facts(cloud.get("output", ""))
        # whole counts and URLs only: "1/2 passed" is not in "11/20 failed"
        hit = {f for f in cf if re.search((r"(?<!\w)" + re.escape(f) + r"(?!\w)") if re.search(r"\d|://", f) else re.escape(f),
                                          str(loc.get("output", "")))}
        if not cf:
            return True, "ok same; no URL, count or status word to compare"
        return len(hit) / len(cf) >= 0.8, f"facts {len(hit)}/{len(cf)}" + (f" missing {sorted(cf - hit)[:4]}" if cf - hit else "")
    if "reclassify" in cloud and "newDefects" in cloud:
        ids = lambda o, k: sorted(str(x.get("id")) for x in o.get("reclassify") or [] if isinstance(x, dict) and x.get(k))
        same = (
            ids(loc, "defect") == ids(cloud, "defect")
            and ids(loc, "notExercised") == ids(cloud, "notExercised")
            and len(loc.get("newDefects") or []) == len(cloud.get("newDefects") or [])
        )
        return same, f"defect {ids(loc, 'defect')} vs {ids(cloud, 'defect')}; newDefects {len(loc.get('newDefects') or [])} vs {len(cloud.get('newDefects') or [])}"
    if set(cloud) == {"commit"}:
        if "commit" in loc:
            subj, body = str(loc["commit"]).strip().split("\n")[0], str(loc["commit"])
            ltype = re.split(r"[(:!]", subj)[0]
        else:
            subj = f"{loc.get('type')}({loc.get('scope')}): {loc.get('change')}"
            body = subj + " " + " ".join(f"{c.get('text', '')} {c.get('technical', '')}" for c in loc.get("changes") or [] if isinstance(c, dict))
            ltype = loc.get("type")
        ctype = re.split(r"[(:!]", cloud["commit"].strip())[0]
        rc = recall(cloud["commit"], body)
        return (
            ltype == ctype and len(subj) <= 72 and (rc >= 0.4 or (judge_fn is not None and text_same(cloud["commit"], body, judge_fn))),
            f"type {ltype} vs {ctype}; subject {len(subj)} ch; facts {round(rc * 100)}%",
        )
    return compare(cloud, loc, judge_fn)


# ---------------------------------------------------------------------------------------------------------------- Transcript parsing & dataset construction

def transcript_roots(arg: str = "") -> list[Path]:
    if arg:
        return [Path(arg)]
    base = Path.home() / ".claude" / "projects"
    return [base] if base.is_dir() else []


def cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n // 2] + f"\n[... {len(s) - n} chars cut ...]\n" + s[-n // 2 :]


def _extract_model_hint(ln: str) -> str:
    mm = re.search(r"exact model ID is (?:claude-)?([a-z0-9._-]+)", ln, re.I)
    if mm:
        return mm.group(1)
    mm2 = re.search(r'"model"\s*:\s*"([^"]+)"', ln)
    return mm2.group(1) if mm2 else ""


def tier_of(model: str) -> str:
    m = str(model or "").lower()
    if any(t in m for t in ("opus", "strong", "pro")):
        return "strong"
    if any(t in m for t in ("sonnet", "balanced")):
        return "balanced"
    if any(t in m for t in ("haiku", "fast", "flash", "mini")):
        return "fast"
    return "other"


def read_transcript(path: str | Path) -> tuple[str, list[tuple[str, object, str]], dict | None, str]:
    pend, seq, final, model, prompt, last_text = {}, [], None, "", "", ""
    with open(path, encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            if not model:
                model = _extract_model_hint(ln)
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if not model and isinstance(e.get("message"), dict) and e["message"].get("model"):
                model = str(e["message"]["model"])
            c = (e.get("message") or {}).get("content")
            if e.get("type") == "user" and not prompt:
                prompt = c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [] if isinstance(x, dict) and x.get("type") == "text")
            for x in c if isinstance(c, list) else []:
                if x.get("type") == "text" and e.get("type") == "assistant" and x.get("text", "").strip():
                    last_text = x["text"]
                elif x.get("type") == "tool_use":
                    if x.get("name") == "StructuredOutput":
                        final = x.get("input")
                    else:
                        pend[x["id"]] = (x.get("name"), x.get("input"))
                elif x.get("type") == "tool_result" and x.get("tool_use_id") in pend:
                    cc = x.get("content")
                    s = cc if isinstance(cc, str) else "\n".join(str(y.get("text", "")) for y in cc if isinstance(y, dict)) if isinstance(cc, list) else str(cc)
                    nm, inp = pend.pop(x["tool_use_id"])
                    seq.append((nm, inp, s))
    if final is None:
        final = json_object(last_text)
    return prompt, seq, final, model


def replay(seq: list[tuple[str, object, str]]) -> str:
    parts = [
        f"[{i}] {nm}: {cut(str(inp.get('command') if isinstance(inp, dict) and 'command' in inp else json.dumps(inp, ensure_ascii=False)), CUT_CMD)}\n"
        f"output:\n{cut(res, CUT_RES)}\n"
        for i, (nm, inp, res) in enumerate(seq, 1)
    ]
    while len("\n".join(parts)) > CUT_ALL and len(parts) > 3:
        parts.pop(1)
    return "\n".join(parts)


def build_turns(prompt: str, seq: list[tuple[str, object, str]], schema: dict) -> list[dict]:
    """Build multi-turn chat sequence capturing progressive tool observations for prefix-cache replay."""
    msgs: list[dict] = [{"role": "user", "content": prompt[:20000]}]
    budget = CUT_ALL
    for i, (nm, inp, res) in enumerate(seq, 1):
        call_txt = str(inp.get("command") if isinstance(inp, dict) and "command" in inp else json.dumps(inp, ensure_ascii=False))
        step_out = f"[{i}] Tool `{nm}` result:\n{cut(res, CUT_RES)}"
        if budget - len(call_txt) - len(step_out) < 0 and i > 1:
            break
        budget -= len(call_txt) + len(step_out)
        msgs.append({"role": "assistant", "content": f"Running {nm}: {cut(call_txt, CUT_CMD)}"})
        msgs.append({"role": "user", "content": step_out})
    msgs.append(
        {
            "role": "user",
            "content": f"Now produce the final structured JSON object matching this schema (reply with JSON only):\n{json.dumps(schema)}",
        }
    )
    return msgs


def role_of(meta: dict, path: str) -> str:
    t = str(meta.get("agentType") or "agent")
    norm = path.replace("\\", "/")
    if "/workflows/" in norm:
        desc = re.split(r"[:@ ]", str(meta.get("description") or ""))[0]
        return f"{t}:{desc}" if desc else t
    desc = str(meta.get("description") or "").strip()
    if desc and t == "general-purpose":
        head = re.split(r"[:@ ]", desc)[0].lower()
        if head and len(head) <= 20:
            return head
    return t


def kind_of(prompt: str) -> str:
    head = (prompt or "")[:1500]
    if re.search(r"\brole[: ]+lead\b", head, re.I):
        return "lead"
    for m in re.finditer(r"(?im)(?:^|[.,;]\s*)kind[: ]+([a-z][\w-]*)\b(?!\s*/)", head):
        if m.group(1).lower() not in ("of", "the", "a", "an", "this", "that"):
            return m.group(1).lower()
    return ""


def role_matches(want: list[str], role: str) -> bool:
    if not want:
        return True
    base = role.split(":")[0].split("@")[0]
    return any(role == w or base == w or role.startswith(w + "@") or role.startswith(w + ":") for w in want)


def _iter_transcripts(roots: list[Path], since_ts: float) -> list[tuple[float, Path, Path]]:
    found: list[tuple[float, Path, Path]] = []
    for root in roots:
        if not root.exists():
            continue
        for dp, _, fs in os.walk(root):
            for f in fs:
                if f.endswith(".meta.json"):
                    mp = Path(dp) / f
                    jp = Path(dp) / (f[: -len(".meta.json")] + ".jsonl")
                    if jp.exists() and jp.stat().st_mtime >= since_ts:
                        found.append((jp.stat().st_mtime, mp, jp))
    return sorted(found, key=lambda x: x[0], reverse=True)


def _write_task(td: Path, tid: str, role: str, tier: str, desc: str | None, js: Path, prompt: str, seq, final: dict, extra_meta: dict | None = None) -> None:
    sch = derive_schema(final)
    body = PREFIX + prompt[:20000] + CALLS_AT + replay(seq) + f"{SCHEMA_AT} OF THE ANSWER (reply with the JSON object only) ===\n{json.dumps(sch)}\n"
    tdir = td / tid
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "prompt.md").write_text(body, encoding="utf-8")
    wjson(tdir / "turns.json", build_turns(prompt, seq, sch))
    wjson(tdir / "schema.json", sch)
    wjson(tdir / "cloud.json", final)
    meta = {
        "id": tid,
        "role": role,
        "tier": tier,
        "cloudTier": tier_of(tier),
        "label": desc,
        "transcript": str(js),
        "calls": len(seq),
        "promptSha": sha(body),
    }
    if extra_meta:
        meta.update(extra_meta)
    wjson(tdir / "meta.json", meta)


def cmd_build(a: argparse.Namespace, bench_root: Path) -> int:
    roots = transcript_roots(a.transcripts)
    if not roots:
        print(f"build: no transcript root found (pass --transcripts DIR)")
        return 1
    ref = build_refusal(a, bench_root, a.set)
    if ref:
        print(ref)
        return 1
    since = _dt.datetime.strptime(a.since, "%Y-%m-%d").timestamp() if a.since else time.time() - 30 * 86400
    sd = bench_dir(bench_root, a.set, create=True)
    td = sd / "tasks"
    have, used, made, seen = {}, set(), {}, set()
    if a.add and td.is_dir():
        for tdir in td.iterdir():
            om = rjson(tdir / "meta.json", {}) or {}
            used.add(om.get("transcript"))
            r = om.get("role") or ""
            have[r] = have.get(r, 0) + 1
    elif not a.add and sd.is_dir():
        for e in sd.iterdir():
            shutil.rmtree(e) if e.is_dir() else e.unlink()

    slugs: dict[str, int] = dict(have)
    for _, mp, jp in _iter_transcripts(roots, since):
        m = rjson(mp, {}) or {}
        role = role_of(m, str(jp))
        prompt, seq, final, model = read_transcript(jp)
        if ":" not in role and kind_of(prompt):
            role = f"{role}@{kind_of(prompt)}"
        if not role_matches(a.roles, role):
            continue
        if have.get(role, 0) + made.get(role, 0) >= a.n or str(jp) in used:
            continue
        if not isinstance(final, dict) or not final or not seq or prompt[:3000] in seen:
            continue
        seen.add(prompt[:3000])
        made[role] = made.get(role, 0) + 1
        slug = re.sub(r"[^a-z0-9]+", "-", role.lower()).strip("-") or "task"
        slugs[slug] = slugs.get(slug, 0) + 1
        tid = f"{slug}-{slugs[slug]}"
        while (td / tid).exists():
            slugs[slug] += 1
            tid = f"{slug}-{slugs[slug]}"
        _write_task(td, tid, role, model, m.get("description"), jp, prompt, seq, final)
    wjson(sd / "set.json", {"frozen": False, "built": _dt.datetime.now().isoformat(timespec="seconds"), "tasks": sum(made.values()) + sum(have.values())})
    print(f"build {a.set}: {sum(made.values())} task(s) in {sd}: " + (", ".join(f"{k} {v}" for k, v in sorted(made.items())) or "none"))
    return 0 if (made or a.add) else 1


def _spread(items: list, k: int) -> list:
    if k <= 0 or not items:
        return []
    if len(items) <= k:
        return list(items)
    if k == 1:
        return [items[len(items) // 2]]
    return [items[round(i * (len(items) - 1) / (k - 1))] for i in range(k)]


def cmd_curate(a: argparse.Namespace, bench_root: Path) -> int:
    roots = transcript_roots(a.transcripts)
    if not roots:
        print("curate: no transcript root found (pass --transcripts DIR)")
        return 1
    ref = build_refusal(a, bench_root, a.set)
    if ref:
        print(ref)
        return 1
    cands = []
    for _, mp, jp in _iter_transcripts(roots, 0.0):
        m = rjson(mp, {}) or {}
        role = role_of(m, str(jp))
        prompt, seq, final, model = read_transcript(jp)
        if ":" not in role and kind_of(prompt):
            role = f"{role}@{kind_of(prompt)}"
        if not role_matches(a.roles, role):
            continue
        if not isinstance(final, dict) or not final or not seq:
            continue
        cands.append({"jp": jp, "meta": m, "role": role, "prompt": prompt, "seq": seq, "final": final, "model": model, "calls": len(seq)})
    by_role: dict[str, list[dict]] = {}
    for c in cands:
        by_role.setdefault(c["role"], []).append(c)

    sd = bench_dir(bench_root, a.set, create=True)
    for e in sd.iterdir():
        shutil.rmtree(e) if e.is_dir() else e.unlink()
    td = sd / "tasks"
    target = max(1, int(a.curate))
    roles_sorted = sorted(by_role, key=lambda r: len(by_role[r]), reverse=True)
    per_role = {r: 0 for r in roles_sorted}
    rem = target
    while rem > 0 and any(per_role[r] < len(by_role[r]) for r in roles_sorted):
        progressed = False
        for r in roles_sorted:
            if rem > 0 and per_role[r] < len(by_role[r]):
                per_role[r] += 1
                rem -= 1
                progressed = True
        if not progressed:
            break

    total = 0
    seen_p = set()
    tier_counts: dict[str, int] = {}
    for r in roles_sorted:
        pool = sorted(by_role[r], key=lambda x: x["calls"])
        cs = [x["calls"] for x in pool] or [0]
        cuts = (cs[len(cs) // 3], cs[2 * len(cs) // 3])
        picked = _spread(pool, per_role[r])
        slug = re.sub(r"[^a-z0-9]+", "-", r.lower()).strip("-") or "task"
        idx = 0
        for item in picked:
            if item["prompt"][:3000] in seen_p:
                continue
            seen_p.add(item["prompt"][:3000])
            idx += 1
            tid = f"{slug}-{idx}"
            lvl = "easy" if item["calls"] <= cuts[0] else ("typical" if item["calls"] <= cuts[1] else "hard")
            ct = tier_of(item["model"])
            tier_counts[ct] = tier_counts.get(ct, 0) + 1
            _write_task(
                td,
                tid,
                r,
                item["model"],
                item["meta"].get("description"),
                item["jp"],
                item["prompt"],
                item["seq"],
                item["final"],
                {"level": lvl, "kind": "analysis" if ANALYSIS_RE.search(r) else "step"},
            )
            total += 1
    wjson(
        sd / "set.json",
        {
            "frozen": True,
            "built": _dt.datetime.now().isoformat(timespec="seconds"),
            "target": target,
            "tasks": total,
            "tiers": tier_counts,
        },
    )
    print(f"curate {a.set}: {total} frozen tasks across {len(roles_sorted)} roles ({tier_counts})")
    return 0 if total else 1


def degrade_prompt(body: str, mode: str) -> str:
    pre, rest = body.split(STEPS_AT, 1)
    steps, rest = rest.split(CALLS_AT, 1)
    calls, _, schema = rest.partition(SCHEMA_AT)
    pre = pre.replace("as ONE JSON object matching the schema at the end. Reply with the JSON object only: no prose, no code fence.", "as JSON.")
    if mode == "vague":
        steps = steps[:400]
    elif mode == "noisy":
        steps = "\n".join(ln for ln in steps.splitlines() if not re.match(r"\s*(\d+[.)]|[-*]) ", ln))
        calls = "\n".join(NOISE) + "\n" + calls + "\n" + "\n".join(reversed(NOISE))
    out = pre + STEPS_AT + steps + CALLS_AT + calls + "\n"
    return out if mode == "noformat" else out + SCHEMA_AT + schema


def cmd_degrade(a: argparse.Namespace, bench_root: Path) -> int:
    src = bench_dir(bench_root, a.degrade) / "tasks"
    dst = bench_dir(bench_root, a.set, create=True) / "tasks"
    if not src.is_dir():
        print(f"degrade: missing source set {a.degrade} at {src}")
        return 1
    if a.set == a.degrade:
        print("degrade: --set must differ from --degrade")
        return 2
    ref = build_refusal(a, bench_root, a.set)
    if ref:
        print(ref)
        return 1
    shutil.rmtree(dst, ignore_errors=True)
    per, made = {}, 0
    for tdir in sorted(src.iterdir()):
        if not tdir.is_dir():
            continue
        m = rjson(tdir / "meta.json", {}) or {}
        role = m.get("role") or tdir.name
        if (a.roles and not role_matches(a.roles, role)) or per.get(role, 0) >= min(a.n, 3):
            continue
        try:
            raw = (tdir / "prompt.md").read_text(encoding="utf-8")
            mode = a.degrade_mode if a.degrade_mode in MODES else MODES[per.get(role, 0) % 3]
            body = degrade_prompt(raw, mode)
        except (OSError, ValueError):
            continue
        per[role] = per.get(role, 0) + 1
        nid = f"{tdir.name}-{mode}"
        odir = dst / nid
        odir.mkdir(parents=True, exist_ok=True)
        (odir / "prompt.md").write_text(body, encoding="utf-8")
        for f in ("schema.json", "cloud.json"):
            if (tdir / f).exists():
                shutil.copy2(tdir / f, odir / f)
        wjson(odir / "meta.json", dict(m, id=nid, degrade=mode, source=f"{a.degrade}/{tdir.name}", promptSha=sha(body)))
        made += 1
    wjson(dst.parent / "set.json", {"frozen": False, "degradedFrom": a.degrade, "tasks": made})
    print(f"degrade {a.set}: {made} degraded task(s) from {a.degrade}")
    return 0 if made else 1


# ---------------------------------------------------------------------------------------------------------------- Transport / Runner

def _http_chat(
    base_url: str,
    model: str,
    messages: list[dict],
    system_prompt: str = "",
    max_tokens: int = 2048,
    timeout: int = 600,
    response_format: dict | None = None,
) -> tuple[str, dict]:
    """Stream OpenAI /v1/chat/completions and measure it.

    ttft_ms is the first generated token, thinking included; ttft_visible_ms the first token of the answer. prompt_tokens is
    the whole prompt, cached_tokens the part of it that was not read again. tg_tok_s is the server's own number, else all
    generated tokens over the time from the first one; None when the reply came in one piece."""
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        if not url.endswith("/v1"):
            url += "/v1"
        url += "/chat/completions"
    all_msgs = ([{"role": "system", "content": system_prompt}] if system_prompt else []) + list(messages)
    payload = {
        "model": model,
        "messages": all_msgs,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
        "cache_prompt": True,
    }
    if response_format:
        payload["response_format"] = response_format
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "telecode-replay-bench"},
        method="POST",
    )
    t0 = time.perf_counter()
    t_first: float | None = None
    t_visible: float | None = None
    n_deltas = 0
    chunks: list[str] = []
    usage: dict = {}
    timings: dict = {}
    finish_reason = None
    done = False
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw_ln in resp:
            ln = raw_ln.decode("utf-8", errors="replace").strip()
            if not ln.startswith("data:"):
                continue
            body = ln[5:].strip()
            if body == "[DONE]":
                done = True
                break
            try:
                ev = json.loads(body)
            except ValueError:
                continue
            if ev.get("error"):  # a server failure, not an answer to score
                raise RuntimeError(f"server error mid-stream: {json.dumps(ev['error'])[:300]}")
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
            if isinstance(ev.get("timings"), dict):
                timings = ev["timings"]
            for ch in ev.get("choices") or []:
                finish_reason = ch.get("finish_reason") or finish_reason
                d = ch.get("delta") or {}
                delta = d.get("content") or ""
                if delta or d.get("reasoning_content") or d.get("reasoning") or d.get("tool_calls"):
                    n_deltas += 1
                    if t_first is None:
                        t_first = time.perf_counter()
                if delta:
                    if t_visible is None:
                        t_visible = time.perf_counter()
                    chunks.append(delta)
    t_end = time.perf_counter()
    if not done:
        raise RuntimeError("the stream ended without [DONE] (server stopped or connection cut)")
    text = "".join(chunks)
    ttft_ms = round(((t_first or t_end) - t0) * 1000.0, 1)
    gen_s = t_end - t_first if t_first is not None and n_deltas > 1 else 0.0
    out_tok = int(timings.get("predicted_n") or usage.get("completion_tokens") or 0)
    cached_tok = int(timings.get("cache_n") or (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
    # timings.prompt_n counts only the tokens read, usage.prompt_tokens all of them
    prompt_tok = int(usage.get("prompt_tokens") or (int(timings.get("prompt_n") or 0) + cached_tok))
    tg_tok_s = round(timings["predicted_per_second"], 2) if timings.get("predicted_per_second") else (
        round(out_tok / gen_s, 2) if out_tok and gen_s > 0 else None
    )
    meta = {
        "ttft_ms": ttft_ms,
        "ttft_visible_ms": round((t_visible - t0) * 1000.0, 1) if t_visible is not None else None,
        "wall_s": round(t_end - t0, 2),
        "prompt_tokens": prompt_tok,
        "cached_tokens": cached_tok,
        "completion_tokens": out_tok,
        "tg_tok_s": tg_tok_s,
        "finish_reason": finish_reason,
    }
    return text, meta


def _claude_run(model: str, prompt_path: Path, cwd: Path, contract_text: str, timeout: int) -> tuple[str | int, bytes, bytes, float]:
    exe = shutil.which("claude") or "claude"
    with tempfile.TemporaryDirectory(prefix="rb_sys_") as tmpd:
        rest = [exe, "-p", "--model", model, "--tools=", "--strict-mcp-config", "--no-session-persistence", "--output-format", "json"]
        if contract_text:
            cp = Path(tmpd) / "contract.md"
            cp.write_text(contract_text, encoding="utf-8")
            rest += ["--append-system-prompt-file", str(cp)]
        t0 = time.perf_counter()
        pr = subprocess.Popen(rest, cwd=str(cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        prompt_bytes = prompt_path.read_bytes()
        try:
            out, err = pr.communicate(input=prompt_bytes, timeout=timeout)
            rc: str | int = pr.returncode
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pr.pid)], capture_output=True)
            else:
                os.killpg(pr.pid, signal.SIGKILL)
            try:
                out, err = pr.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                out, err = b"", b""
            rc = "timeout"
        return rc, out or b"", err or b"", round(time.perf_counter() - t0, 2)


RECORDS = "records"   # <model>/records/<time>/: run.json and the server log of each --managed run
METRICS = 2           # results.json rows: 2 = ttft_ms / tg_tok_s / prompt_tokens as _http_chat defines them; none = before 2026-12-24


def _start_managed_server(a: argparse.Namespace, out_dir: Path):
    import bench_record
    import moe_cache_bench as mcb

    if mcb._server_running():
        raise SystemExit("run --managed: llama-server.exe is already running; stop it or target --url http://127.0.0.1:1235")
    if mcb._port_in_use(a.port):
        raise SystemExit(f"run --managed: port {a.port} is already in use")
    ns = argparse.Namespace(model=a.model, set=[f"parallel={a.slots}"] + list(a.set_kv), port=a.port, exe="",
                            no_safe=a.no_safe, max_threads=8, ctx=a.ctx or None)
    if "config" in sys.modules:
        raise SystemExit("run --managed: config is already loaded with the live settings")
    os.environ["TELECODE_SETTINGS"] = mcb._make_settings(ns)
    from llamacpp import argv as A  # only now: config reads the settings path when it is imported
    from llamacpp import config as lcfg
    from process import bind_to_lifetime_job
    cmd = A.build_argv(a.model)
    cmd[0] = shutil.which(cmd[0]) or cmd[0]
    if a.extra:
        cmd += [x.strip('"') for x in shlex.split(a.extra, posix=(os.name != "nt"))]
    log_path = out_dir / f"tc_replay_{sanitize_name(a.set)}.log"
    out_dir.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
    rec = bench_record.Recorder("replay_bench", sys.argv[1:], str(out_dir), f"{a.set}_{a.model}")

    def failed(why: str) -> SystemExit:
        peak.stop()
        mcb.force_stop(proc)
        rec.finish({"error": why, "peak_vram_mib": peak.peak}, str(log_path))
        log_fh.close()
        return SystemExit(why)

    rec.set_build(cmd[0])
    child_env = lcfg.spawn_env(a.model)
    rec.set_config(
        model=a.model,
        model_file=next((cmd[i + 1] for i, x in enumerate(cmd[:-1]) if x in ("--model", "-m")), ""),
        argv=cmd,
        env=child_env if child_env is not None else dict(os.environ),
        slots=a.slots,
        depth=a.ctx,
        prompts=None,
        n_predict=a.max_tokens,
        sampling="greedy",
        sets=a.set_kv,
        extra=a.extra,
    )
    peak = mcb._VramPeak(a.vram_limit)
    proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, env=child_env)
    peak.kill = lambda: mcb.force_stop(proc)
    peak.start()
    bind_to_lifetime_job(proc.pid)
    rec.start_samples(proc.pid)
    t_wait0 = time.monotonic()
    while time.monotonic() - t_wait0 < a.ready_timeout:
        if proc.poll() is not None:
            raise failed(f"llama-server exited early ({proc.returncode}); see {log_path}")
        if peak.exceeded:
            raise failed(f"VRAM limit tripped ({peak.peak} MiB)")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{a.port}/health", timeout=2) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.5)
    else:
        raise failed(f"llama-server ready timeout after {a.ready_timeout}s")

    def cleanup(summary_dict: dict):
        peak.stop()
        peak.join(timeout=2)
        summary_dict["peak_vram_mib"] = peak.peak
        if peak.exceeded:
            summary_dict["error"] = f"stopped by the VRAM guard ({peak.peak} MiB)"
            print(f"run --managed: {summary_dict['error']}", file=sys.stderr)
        run_json_path = rec.finish(summary_dict, str(log_path))
        mcb.force_stop(proc)
        log_fh.close()
        return run_json_path

    return f"http://127.0.0.1:{a.port}", cleanup


def cmd_run(a: argparse.Namespace, bench_root: Path) -> int:
    td, ids = tasks_of(bench_root, a.set, a.ids, a.roles)
    if not ids:
        print(f"run: no tasks matching filters in {td}")
        return 1
    model_key = a.model_label or a.model
    real_model = model_key.split("~")[0]
    use_contract = model_key.endswith("~contract") or a.contract
    md = bench_dir(bench_root, a.set, model_key, create=True)
    res_p = md / "results.json"
    res = rjson(res_p, {}) or {}
    (md / "runs").mkdir(parents=True, exist_ok=True)

    url = a.url
    managed_cleanup = None
    if a.managed:
        # its own folder per run: run.json and the server log of the last run are kept
        url, managed_cleanup = _start_managed_server(a, md / RECORDS / f"{_dt.datetime.now():%Y%m%d_%H%M%S}")
    elif a.target == "http" and not url:
        url = "http://127.0.0.1:1235"

    # everything that changes what a run measures: a cached result of other options is not this run's result
    opts = sha(json.dumps([a.target, a.url, bool(a.managed), a.replay_mode, bool(getattr(a, "response_format", False)), a.max_tokens,
                           a.slots, a.ctx, sorted(a.set_kv or []), a.extra], default=str))
    untracked = 0
    todo: list[str] = []
    for tid in ids:
        psha = (rjson(td / tid / "meta.json", {}) or {}).get("promptSha")
        con = contract_of(td, tid) if use_contract else ""
        csha = sha(con)
        if not a.force and (res.get(tid) or {}).get("rc") == "0" and res[tid].get("promptSha") == psha and res[tid].get("contract") == csha:
            if "opts" not in res[tid]:
                untracked += 1  # older than option tracking: kept, never overwritten without --force
                continue
            if res[tid]["opts"] == opts:
                continue
        todo.append(tid)
    if untracked:
        print(f"run {a.set}/{model_key}: WARNING {untracked} cached result(s) do not say which options they ran with; "
              "--force re-runs them, or use another --model-label", file=sys.stderr)

    if not todo:
        print(f"run {a.set}/{model_key}: all {len(ids)} matching task(s) already cached (--force to re-run)")
        if managed_cleanup:
            managed_cleanup({"cached": len(ids), "ran": 0})
        return 0

    print(f"run {a.set}/{model_key}: {len(todo)}/{len(ids)} task(s), target={a.target}, mode={a.replay_mode}, slots={a.slots}", flush=True)

    def run_one(tid: str) -> tuple[str, dict]:
        meta = rjson(td / tid / "meta.json", {}) or {}
        psha = meta.get("promptSha")
        con = contract_of(td, tid) if use_contract else ""
        csha = sha(con)
        run_json = md / "runs" / f"{tid}.json"
        err_file = md / "runs" / f"{tid}.err"

        if a.target == "claude":
            rc, out, err, sec = _claude_run(real_model, td / tid / "prompt.md", td / tid, con, a.timeoutsec)
            run_json.write_bytes(out)
            err_file.write_bytes(err)
            rec = {
                "id": tid,
                "rc": str(rc),
                "sec": sec,
                "at": _dt.datetime.now().isoformat(timespec="seconds"),
                "client": "claude",
                "opts": opts,
                "promptSha": psha,
                "contract": csha,
            }
            return tid, rec

        # Direct HTTP OpenAI-compatible path (supports shadow single-turn & realistic multiturn progression)
        turns_file = td / tid / "turns.json"
        if a.replay_mode == "multiturn" and turns_file.exists():
            final_msgs = rjson(turns_file, []) or []
        else:
            final_msgs = [{"role": "user", "content": (td / tid / "prompt.md").read_text(encoding="utf-8")}]

        try:
            rf = None
            if getattr(a, "response_format", False):
                cloud = rjson(td / tid / "cloud.json", {}) or {}
                if isinstance(cloud, dict) and cloud:
                    rf = {"type": "json_schema", "json_schema": {"name": "response", "strict": True, "schema": deep_schema(cloud)}}
            sys_prompt = CONTRACT_SYSTEM if use_contract else ""
            send_msgs = _append_contract_tail(final_msgs, contract_tail_of(td, tid)) if use_contract else final_msgs
            text, stats = _http_chat(url, real_model, send_msgs, system_prompt=sys_prompt, max_tokens=a.max_tokens, timeout=a.timeoutsec, response_format=rf)
            wjson(run_json, {"result": text, "metrics": stats})
            err_file.write_text("", encoding="utf-8")
            rec = {
                "id": tid,
                "rc": "0",
                "sec": stats["wall_s"],
                "metrics": METRICS,
                "ttft_ms": stats["ttft_ms"],
                "ttft_visible_ms": stats["ttft_visible_ms"],
                "finish_reason": stats["finish_reason"],
                "tg_tok_s": stats["tg_tok_s"],
                "prompt_tokens": stats["prompt_tokens"],
                "cached_tokens": stats["cached_tokens"],
                "completion_tokens": stats["completion_tokens"],
                "at": _dt.datetime.now().isoformat(timespec="seconds"),
                "client": f"http:{a.replay_mode}",
                "opts": opts,
                "promptSha": psha,
                "contract": csha,
            }
        except Exception as exc:
            err_file.write_text(str(exc), encoding="utf-8")
            wjson(run_json, {"result": "", "error": str(exc)})
            rec = {
                "id": tid,
                "rc": "timeout" if "timed out" in str(exc).lower() else "1",
                "sec": 0.0,
                "at": _dt.datetime.now().isoformat(timespec="seconds"),
                "client": f"http:{a.replay_mode}",
                "opts": opts,
                "promptSha": psha,
                "contract": csha,
            }
        return tid, rec

    guard_tripped = False
    try:
        workers = max(1, int(a.slots))
        if workers == 1:
            for tid in todo:
                _, rec = run_one(tid)
                res[tid] = rec
                wjson(res_p, res)
                extra = f", ttft={rec.get('ttft_ms')}ms, tg={rec.get('tg_tok_s')}t/s" if "ttft_ms" in rec else ""
                print(f"run {tid}: rc {rec['rc']}, {rec['sec']} s{extra}", flush=True)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(run_one, tid): tid for tid in todo}
                for fut in as_completed(futs):
                    tid, rec = fut.result()
                    res[tid] = rec
                    wjson(res_p, res)
                    extra = f", ttft={rec.get('ttft_ms')}ms, tg={rec.get('tg_tok_s')}t/s" if "ttft_ms" in rec else ""
                    print(f"run {tid}: rc {rec['rc']}, {rec['sec']} s{extra}", flush=True)
    finally:
        if managed_cleanup:
            summary_payload = {"set": a.set, "model": model_key, "ran": len(todo), "results_file": str(res_p)}
            rj = managed_cleanup(summary_payload)
            print(f"recorder wrote {rj}", flush=True)
            guard_tripped = bool(summary_payload.get("error"))
    return 1 if guard_tripped else 0


def reply_of(path: Path) -> str:
    if not path.exists():
        return ""
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    for ln in reversed(raw.splitlines()):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and "result" in d:
            return str(d.get("result") or "")
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and "result" in obj:
            return str(obj.get("result") or "")
    except ValueError:
        pass
    return raw


# ---------------------------------------------------------------------------------------------------------------- Score / Report / Diff

def cmd_score(a: argparse.Namespace, bench_root: Path) -> int:
    td, ids = tasks_of(bench_root, a.set, a.ids, a.roles)
    model_key = a.model_label or a.model
    md = bench_dir(bench_root, a.set, model_key)
    judge_fn = make_judge(a.judge, md / "judge.json", a.judge_url) if a.judge and a.judge != "off" else None
    res = rjson(md / "results.json", {}) or {}
    sc_p = md / "score.json"
    sc = {k: v for k, v in (rjson(sc_p, {}) or {}).items() if (td / k).is_dir()}
    for tid in ids:
        r = res.get(tid)
        meta = rjson(td / tid / "meta.json", {}) or {}
        if not r or r.get("promptSha") != meta.get("promptSha"):
            sc.pop(tid, None)
            continue
        schema = rjson(td / tid / "schema.json", {}) or {}
        cloud = rjson(td / tid / "cloud.json", {}) or {}
        jf = judge_fn if meta.get("scoring") in (None, "judge") else None
        rp = parse_reply(reply_of(md / "runs" / f"{tid}.json"))
        best = next((rp[k] for k in ("strict", "repairable", "lenient") if isinstance(rp[k], dict)), None)
        sv = best is not None and valid(best, schema)
        oc, why = outcome(best, cloud, jf) if sv else (False, "tool-call-text" if rp["toolText"] else "no schema-valid JSON")
        if r["rc"] not in ("0", "timeout"):
            err_tail = (md / "runs" / f"{tid}.err").read_text(encoding="utf-8", errors="replace")[-160:].strip() if (md / "runs" / f"{tid}.err").exists() else ""
            oc, why = None, f"infra: rc {r['rc']} ({err_tail})"
        entry = {
            "id": tid,
            "role": meta.get("role"),
            "tier": meta.get("tier"),
            "cloudTier": meta.get("cloudTier") or tier_of(meta.get("tier")),
            "rc": r["rc"],
            "sec": r["sec"],
            "metrics": r.get("metrics"),
            "finish_reason": r.get("finish_reason"),
            "ttft_ms": r.get("ttft_ms"),
            "tg_tok_s": r.get("tg_tok_s"),
            "prompt_tokens": r.get("prompt_tokens"),
            "cached_tokens": r.get("cached_tokens"),
            "strict": isinstance(rp["strict"], dict),
            "repairable": isinstance(rp["repairable"], dict),
            "lenient": isinstance(rp["lenient"], dict),
            "toolText": rp["toolText"],
            "schema": sv,
            "outcome": oc,
            "accepted": bool(isinstance(rp["strict"], dict) and sv and oc),
            "why": why,
        }
        sc[tid] = entry
    wjson(sc_p, sc)
    print(f"score {a.set}/{model_key}: {len(sc)} scored, {sum(s['accepted'] for s in sc.values())} accepted ({sc_p})")
    return 0


def summarize_scores(sc: dict) -> list[dict]:
    roles: dict[str, list[dict]] = {}
    for s in sc.values():
        roles.setdefault(str(s.get("role") or "?"), []).append(s)
    rows = []
    for role, ss in sorted(roles.items()):
        secs = sorted(float(s["sec"]) for s in ss if s["rc"] == "0")
        ttfts = sorted(float(s["ttft_ms"]) for s in ss if s["rc"] == "0" and s.get("ttft_ms") is not None)
        tgs = sorted(float(s["tg_tok_s"]) for s in ss if s["rc"] == "0" and s.get("tg_tok_s") is not None)
        infra = sum(s["rc"] not in ("0", "timeout") for s in ss)
        rated = len(ss) - infra
        rows.append(
            {
                "role": role,
                "tier": "/".join(sorted({str(s.get("tier") or "?") for s in ss})),
                "n": len(ss),
                "accepted": sum(s["accepted"] for s in ss),
                "rate": round(100 * sum(s["accepted"] for s in ss) / rated) if rated else None,
                "infra": infra,
                "badJson": sum(not s["strict"] for s in ss if s["rc"] == "0"),
                "repairable": sum(s["repairable"] and not s["strict"] for s in ss),
                "toolText": sum(s["toolText"] for s in ss),
                "truncated": sum(s.get("finish_reason") == "length" for s in ss),
                "timeouts": sum(s["rc"] == "timeout" for s in ss),
                "p50": round(statistics.median(secs), 1) if secs else None,
                "p90": round(secs[min(len(secs) - 1, round(0.9 * (len(secs) - 1)))], 1) if secs else None,
                "ttft_p50_ms": round(statistics.median(ttfts), 0) if ttfts else None,
                "tg_p50": round(statistics.median(tgs), 1) if tgs else None,
            }
        )
    return rows


def warn_old_metrics(name: str, sc: dict) -> None:
    old = sum(s.get("ttft_ms") is not None and s.get("metrics") != METRICS for s in sc.values())
    if old:
        print(f"note: {old} result(s) of {name} have the older ttft / tg numbers (thinking counted into ttft, or its tokens into a "
              "shorter time); they do not compare with newer runs. Accuracy is not affected")


def pct(rate: int | None) -> str:
    return "-" if rate is None else f"{rate}%"


def cmd_report(a: argparse.Namespace, bench_root: Path) -> int:
    model_key = a.model_label or a.model
    sc = rjson(bench_dir(bench_root, a.set, model_key) / "score.json", {}) or {}
    if not sc:
        print(f"report: no score for {a.set}/{model_key} (run score first)")
        return 1
    rows = summarize_scores(sc)
    if a.bytier:
        td = bench_dir(bench_root, a.set) / "tasks"
        by: dict[str, dict[str, list[int]]] = {}
        for tid, s in sc.items():
            if s["rc"] not in ("0", "timeout"):
                continue
            m = rjson(td / tid / "meta.json", {}) or {}
            t = s.get("cloudTier") or m.get("cloudTier") or tier_of(m.get("tier"))
            r = str(m.get("role") or s.get("role"))
            e = by.setdefault(t, {}).setdefault(r, [0, 0])
            e[0] += int(bool(s["accepted"]))
            e[1] += 1
        out_rows = []
        for t, rs in sorted(by.items()):
            acc, n = sum(x[0] for x in rs.values()), sum(x[1] for x in rs.values())
            out_rows.append({"tier": t, "n": n, "accepted": acc, "rate": round(100 * acc / n) if n else None, "roles": len(rs)})
        if a.json:
            print(json.dumps({"set": a.set, "model": model_key, "tiers": out_rows}))
            return 0
        print(f"{a.set} on {model_key} by recorded cloud tier:")
        for r in out_rows:
            print(f"  {r['tier']:10} {r['accepted']:3}/{r['n']:<3} {pct(r['rate']):>5} ({r['roles']} roles)")
        return 0
    if a.json:
        print(json.dumps(rows))
        return 0
    tot_ok = sum(r["accepted"] for r in rows)
    tot_rated = sum(r["n"] - r["infra"] for r in rows)
    tot_inf = sum(r["infra"] for r in rows)
    cut = sum(r["truncated"] for r in rows)
    print(f"{a.set} on {model_key}: {tot_ok}/{tot_rated} accepted ({tot_inf} infra)" + (f", {cut} cut off by --max-tokens" if cut else ""))
    warn_old_metrics(model_key, sc)
    print(f"{'role':24} {'n':>3} {'accept':>7} {'p50 s':>7} {'p90 s':>7} {'ttft_p50':>9} {'tg_p50':>7} {'badJSON':>8} {'repair':>7} {'toolTxt':>8} {'infra':>6}")
    for r in rows:
        tt = f"{int(r['ttft_p50_ms'])}ms" if r["ttft_p50_ms"] is not None else "-"
        tg = str(r["tg_p50"]) if r["tg_p50"] is not None else "-"
        print(
            f"{r['role']:24} {r['n']:3} {pct(r['rate']):>7} {str(r['p50']):>7} {str(r['p90']):>7} "
            f"{tt:>9} {tg:>7} {r['badJson']:8} {r['repairable']:7} {r['toolText']:8} {r['infra']:6}"
        )
    return 0


def last_baseline(bench_root: Path, st: str, model_key: str) -> str:
    sd = bench_dir(bench_root, st)
    if not sd.is_dir():
        return ""
    hits = [
        p.name
        for p in sd.iterdir()
        if p.is_dir() and re.fullmatch(re.escape(sanitize_name(model_key)) + r"_\d{4}(\d{4})?", p.name) and (p / "score.json").exists()
    ]
    return max(hits, key=lambda n: (sd / n / "score.json").stat().st_mtime, default="")


def cmd_baseline(a: argparse.Namespace, bench_root: Path) -> int:
    model_key = a.model_label or a.model
    src = bench_dir(bench_root, a.set, model_key)
    if not (src / "score.json").exists():
        print(f"baseline: no score for {a.set}/{model_key}")
        return 1
    name = f"{sanitize_name(model_key)}_{_dt.date.today():%m%d}"
    dst = bench_dir(bench_root, a.set, name)
    if dst.exists() and not a.force:
        print(f"baseline: {a.set}/{name} exists (pass --force to replace)")
        return 1
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(RECORDS))
    n = len(rjson(dst / "score.json", {}) or {})
    print(f"baseline {a.set}/{name}: {n} scored id(s) saved ({dst})")
    return 0


def cmd_diff(a: argparse.Namespace, bench_root: Path) -> int:
    model_key = a.model_label or a.model
    against = a.against or last_baseline(bench_root, a.set, model_key)
    if not against:
        print(f"diff: no baseline found for {model_key} in {a.set}")
        return 1
    s1 = rjson(bench_dir(bench_root, a.set, model_key) / "score.json", {}) or {}
    s2 = rjson(bench_dir(bench_root, a.set, against) / "score.json", {}) or {}
    if not s1 or not s2:
        print(f"diff: missing score ({model_key}: {len(s1)}, {against}: {len(s2)})")
        return 1
    judged = lambda s: s["outcome"] is not None and s["rc"] in ("0", "timeout")
    shared = set(s1) & set(s2)
    both = sorted(i for i in shared if judged(s1[i]) and judged(s2[i]))  # an infra failure on one side drops the task on both
    r1 = {r["role"]: r for r in summarize_scores({i: s1[i] for i in both})}
    r2 = {r["role"]: r for r in summarize_scores({i: s2[i] for i in both})}
    flips = [(i, s1[i]["accepted"], s2[i]["accepted"]) for i in both if s1[i]["accepted"] != s2[i]["accepted"]]
    if a.json:
        print(json.dumps({"roles": [{"role": k, model_key: r1[k], against: r2.get(k)} for k in r1], "flips": flips}))
        return 0
    print(f"{'role':24} {model_key[:18]:>18} {against[:18]:>18}   (accept %, p50 s; {len(both)} ids"
          + (f", {len(shared) - len(both)} left out: not rated on both sides" if len(shared) > len(both) else "") + ")")
    for k in r1:
        x, y = r1[k], r2.get(k) or {}
        print(f"{k:24} {pct(x['rate']) + ' ' + str(x['p50']):>18} {pct(y.get('rate')) + ' ' + str(y.get('p50')):>18}")
    warn_old_metrics(model_key, s1)
    warn_old_metrics(against, s2)
    for i, x, y in flips:
        print(f"  flip {i}: {model_key} {'accepted' if x else 'rejected'}, {against} {'accepted' if y else 'rejected'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Telecode transcript-replay benchmark (real agent accuracy + multi-slot throughput)")
    ap.add_argument("verb", choices=["build", "curate", "degrade", "run", "score", "report", "baseline", "diff"])
    ap.add_argument("--bench-dir", default=str(DEFAULT_BENCH_ROOT), help="Root holding <set>/tasks (e.g. data/bench/replay or .state/local-bench)")
    ap.add_argument("--set", default="standard-200", help="Task set name")
    ap.add_argument("--model", default="", help="Model id (served id or telecode model id with --managed)")
    ap.add_argument("--model-label", default="", help="Separate store subdir name (e.g. qwen4~contract)")
    ap.add_argument("--against", default="", help="Baseline model dir name for diff")
    ap.add_argument("--roles", default="", help="Comma-separated role prefixes")
    ap.add_argument("--ids", default="", help="Comma-separated task IDs")
    ap.add_argument("-n", "--n", type=int, default=4, help="Tasks per role for build/degrade")
    ap.add_argument("--curate", type=int, default=200, help="Target count for curate")
    ap.add_argument("--since", default="", help="Filter transcripts modified on/after YYYY-MM-DD")
    ap.add_argument("--transcripts", default="", help="Root containing Claude Code *.jsonl transcripts (default ~/.claude/projects)")
    ap.add_argument("--degrade", default="", help="Source set for degrade")
    ap.add_argument("--degrade-mode", default="", help="Degrade mode: vague, noformat, noisy, or empty to rotate")
    ap.add_argument("--target", choices=["http", "claude"], default="http", help="Execution backend")
    ap.add_argument("--url", default="", help="Proxy or llama-server base URL (default http://127.0.0.1:1235 when --target http)")
    ap.add_argument("--replay-mode", choices=["shadow", "multiturn"], default="shadow", help="Single-turn shadow replay or multi-turn progression")
    ap.add_argument("--slots", type=int, default=1, help="Concurrent worker slots")
    ap.add_argument("--contract", action="store_true", help="Pass deep JSON schema contract as system prompt")
    ap.add_argument("--response-format", dest="response_format", action="store_true", help="Send JSON schema response_format for structured output enforcement (HTTP)")
    ap.add_argument("--managed", action="store_true", help="Launch & record llama-server via telecode config + VRAM guard")
    ap.add_argument("--ctx", type=int, default=0, help="Context size override for --managed")
    ap.add_argument("--set-kv", action="append", default=[], metavar="K=V", help="Telecode model setting override for --managed")
    ap.add_argument("--extra", default="", help="Extra llama-server CLI args for --managed")
    ap.add_argument("--port", type=int, default=18098, help="Port for --managed llama-server")
    ap.add_argument("--vram-limit", type=int, default=11650, help="VRAM kill ceiling in MiB for --managed")
    ap.add_argument("--no-safe", action="store_true", help="Disable Telecode safe-mode clamps in --managed")
    ap.add_argument("--ready-timeout", type=int, default=300, help="Server startup timeout in seconds")
    ap.add_argument("--max-tokens", type=int, default=2048, help="Max output tokens for HTTP requests")
    ap.add_argument("--timeoutsec", type=int, default=600, help="Per-task request timeout in seconds")
    ap.add_argument("--judge", default="", help="Semantic judge model id (or 'off')")
    ap.add_argument("--judge-url", default="", help="HTTP base URL for judge model (default uses claude CLI)")
    ap.add_argument("--by-tier", dest="bytier", action="store_true", help="Break down report by recorded cloud tier")
    ap.add_argument("--add", action="store_true", help="Append missing tasks cleanly into existing set")
    ap.add_argument("--force", action="store_true", help="Re-run cached tasks or overwrite set/baseline")
    ap.add_argument("--unfreeze", action="store_true", help="Allow rebuilding a frozen set with --force")
    ap.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    a.roles = [x for x in re.split(r"[,\s]+", a.roles) if x]
    a.ids = [x for x in re.split(r"[,\s]+", a.ids) if x]
    bench_root = Path(a.bench_dir)
    if a.verb in ("run", "score", "report", "diff", "baseline") and not (a.model or a.model_label):
        print(f"{a.verb}: --model is required")
        return 2
    if a.ids and a.verb == "run":
        a.force = True
    return {
        "build": cmd_build,
        "curate": cmd_curate,
        "degrade": cmd_degrade,
        "run": cmd_run,
        "score": cmd_score,
        "report": cmd_report,
        "baseline": cmd_baseline,
        "diff": cmd_diff,
    }[a.verb](a, bench_root)


if __name__ == "__main__":
    sys.exit(main())
