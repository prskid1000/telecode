"""Tests for tools/replay_bench.py: parsing, schema/outcome grading, transcript curation/degrade, and concurrent HTTP replay."""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

import replay_bench as rb  # noqa: E402


def _write_synth_transcript(
    root: Path,
    name: str,
    *,
    role: str = "reviewer",
    model_hint: str = "claude-sonnet-4-6",
    prompt: str = "Review src/app.py cleanly.",
    final_obj: dict | None = None,
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    final_obj = final_obj or {
        "verdict": "pass",
        "summary": "Checked src/app.py handler latency and pool cap 64.",
        "issues": [{"file": "src/app.py", "line": 42, "note": "no regression"}],
    }
    (root / f"{name}.meta.json").write_text(
        json.dumps({"agentType": "general-purpose", "description": f"{role}: inspect files"}),
        encoding="utf-8",
    )
    lines = [
        {"type": "user", "message": {"role": "user", "content": f"Note: exact model ID is {model_hint}.\n{prompt}"}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": model_hint,
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "src/app.py"}},
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "def handle():\n    return 200\n"}],
            },
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "model": model_hint,
                "content": [{"type": "text", "text": json.dumps(final_obj)}],
            },
        },
    ]
    (root / f"{name}.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def test_parse_reply_strict_repairable_lenient_and_tool_text():
    strict = rb.parse_reply('{"ok": true, "count": 2}')
    assert strict["strict"] == {"ok": True, "count": 2}
    assert strict["toolText"] is False

    rep = rb.parse_reply('```json\n{"ok": true, "items": [1, 2]}\n```')
    assert rep["strict"] is None
    assert rep["repairable"] == {"ok": True, "items": [1, 2]}

    lenient = rb.parse_reply('Here is JSON: {"ok": true, "items": [1]} trailing prose')
    assert lenient["strict"] is None
    assert lenient["repairable"] is None
    assert lenient["lenient"] == {"ok": True, "items": [1]}

    tt = rb.parse_reply("<function=Read>path</function>")
    assert tt["toolText"] is True
    assert tt["strict"] is None


def test_schema_derivation_validation_and_contract(tmp_path: Path):
    sample = {
        "verdict": "pass",
        "score": 9.5,
        "ok": True,
        "items": [{"file": "a.py", "line": 10}],
    }
    sch = rb.derive_schema(sample)
    assert rb.valid({"verdict": "warn", "score": 3, "ok": False, "items": []}, sch)
    assert not rb.valid({"verdict": "warn", "score": "bad", "ok": False, "items": []}, sch)
    assert not rb.valid({"verdict": "warn", "score": 3, "ok": False}, sch)

    td = tmp_path / "tasks"
    tdir = td / "t1"
    tdir.mkdir(parents=True)
    deep = rb.deep_schema(sample)
    assert deep["properties"]["items"]["items"]["properties"]["line"] == {"type": "number"}
    (tdir / "schema.json").write_text(json.dumps(sch), encoding="utf-8")
    (tdir / "cloud.json").write_text(json.dumps(sample), encoding="utf-8")
    contract = rb.contract_of(td, "t1")
    assert '"line": {"type": "number"}' in contract


def test_outcome_modes():
    ok, _ = rb.outcome(
        {"ok": True, "output": "Server http://127.0.0.1:1235 ready with 42 tokens pass"},
        {"ok": True, "output": "http://127.0.0.1:1235 has 42 tokens pass"},
    )
    assert ok
    ok_fail, why = rb.outcome({"ok": False, "output": "down"}, {"ok": True, "output": "up"})
    assert not ok_fail and "ok" in why

    re_ok, _ = rb.outcome(
        {"reclassify": [{"id": "D1", "defect": True}, {"id": "D2", "notExercised": True}], "newDefects": []},
        {"reclassify": [{"id": "D1", "defect": True}, {"id": "D2", "notExercised": True}], "newDefects": []},
    )
    assert re_ok

    cm_ok, _ = rb.outcome(
        {"commit": "feat(cache): add GDSF eviction in server-lmcache"},
        {"commit": "feat(cache): implement GDSF eviction inside server-lmcache.cpp"},
    )
    assert cm_ok
    cm_fail, _ = rb.outcome(
        {"commit": "fix(cache): " + ("x" * 80)},
        {"commit": "feat(cache): short subject"},
    )
    assert not cm_fail

    cmp_ok, _ = rb.outcome(
        {
            "verdict": "pass",
            "issues": [{"file": "src/a.py", "summary": "missing bound 64"}, {"file": "src/b.py", "summary": "timeout 30"}],
        },
        {
            "verdict": "pass",
            "issues": [{"file": "src/a.py", "summary": "bound 64 missing"}, {"file": "src/b.py", "summary": "30 timeout"}],
        },
    )
    assert cmp_ok
    cmp_bad, _ = rb.outcome({"verdict": "fail", "issues": []}, {"verdict": "pass", "issues": []})
    assert not cmp_bad


def test_curate_freeze_and_degrade(tmp_path: Path):
    tr_root = tmp_path / "transcripts"
    for i, tier in enumerate(("claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5", "claude-opus-4-6")):
        _write_synth_transcript(
            tr_root,
            f"t_{i}",
            role=f"role{i}",
            model_hint=tier,
            prompt=f"Inspect task {i}. Reply with ONLY one JSON object matching this schema.",
            final_obj={"verdict": "pass", "id": i, "summary": f"Handled item {i} cleanly"},
        )

    bench_root = tmp_path / "bench"
    rc = rb.main([
        "curate",
        "--bench-dir", str(bench_root),
        "--set", "curated-test",
        "--curate", "4",
        "--transcripts", str(tr_root),
    ])
    assert rc == 0
    sdir = bench_root / "curated-test"
    sdata = json.loads((sdir / "set.json").read_text(encoding="utf-8"))
    assert sdata["frozen"] is True
    assert sdata["tasks"] == 4
    task_dirs = sorted(p.name for p in (sdir / "tasks").iterdir() if p.is_dir())
    assert len(task_dirs) == 4

    # Frozen set blocks accidental rebuild without --force --unfreeze.
    assert rb.main([
        "curate",
        "--bench-dir", str(bench_root),
        "--set", "curated-test",
        "--curate", "4",
        "--transcripts", str(tr_root),
        "--force",
    ]) == 1

    # Confirm turns.json & meta.json exist.
    first_tid = task_dirs[0]
    turns = json.loads((sdir / "tasks" / first_tid / "turns.json").read_text(encoding="utf-8"))
    assert len(turns) >= 4
    assert turns[-1]["role"] == "user"

    # Degrade produces prompt without the JSON schema section in noformat mode.
    rc_deg = rb.main([
        "degrade",
        "--bench-dir", str(bench_root),
        "--degrade", "curated-test",
        "--set", "degraded-noformat",
        "--degrade-mode", "noformat",
        "-n", "4",
    ])
    assert rc_deg == 0
    deg_dirs = sorted(p.name for p in (bench_root / "degraded-noformat" / "tasks").iterdir() if p.is_dir())
    assert len(deg_dirs) == 4
    deg_prompt = (bench_root / "degraded-noformat" / "tasks" / deg_dirs[0] / "prompt.md").read_text(encoding="utf-8")
    assert "=== JSON SCHEMA" not in deg_prompt


def test_http_concurrent_run_score_report_baseline_diff_and_judge(tmp_path: Path):
    bench_root = tmp_path / "bench"
    td = bench_root / "s1" / "tasks"
    for i in range(4):
        tdir = td / f"task-{i}"
        tdir.mkdir(parents=True)
        cloud = {"verdict": "pass", "detail": f"checked module {i} limit 64"}
        sch = rb.derive_schema(cloud)
        body = f"{rb.PREFIX}Check module {i}.{rb.CALLS_AT}[1] Read\n{rb.SCHEMA_AT} ===\n{json.dumps(sch)}\n"
        (tdir / "prompt.md").write_text(body, encoding="utf-8")
        (tdir / "turns.json").write_text(json.dumps([
            {"role": "user", "content": f"Check module {i}."},
            {"role": "assistant", "content": "Running Read: module.py"},
            {"role": "user", "content": "[1] Tool `Read` result:\nok"},
            {"role": "user", "content": f"Reply JSON: {json.dumps(sch)}"},
        ]), encoding="utf-8")
        (tdir / "schema.json").write_text(json.dumps(sch), encoding="utf-8")
        (tdir / "cloud.json").write_text(json.dumps(cloud), encoding="utf-8")
        (tdir / "meta.json").write_text(json.dumps({
            "id": f"task-{i}",
            "role": "reviewer",
            "tier": "claude-sonnet-4-6",
            "cloudTier": "balanced",
            "promptSha": rb.sha(body),
            "deepSchema": rb.deep_schema(cloud),
        }), encoding="utf-8")
    (bench_root / "s1" / "set.json").write_text(json.dumps({"set": "s1", "tasks": [f"task-{i}" for i in range(4)]}), encoding="utf-8")

    state_lock = threading.Lock()
    state = {"active": 0, "max_active": 0, "saw_system": False, "system_values": set(), "schema_at_tail": True, "saw_multiturn": False, "saw_response_format": False, "judge_calls": 0, "fail_task3": False}

    class MockHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages") or []
            user_txt = "\n".join(str(m.get("content") or "") for m in msgs)

            if "Does the candidate state the same facts" in user_txt:
                with state_lock:
                    state["judge_calls"] += 1
                reply_txt = json.dumps({"same": True, "reason": "semantic match"})
                self._send_sse(reply_txt)
                return

            with state_lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
                if msgs and msgs[0].get("role") == "system":
                    state["saw_system"] = True
                    state["system_values"].add(str(msgs[0].get("content") or ""))
                if not (msgs and "Shape of the answer" in str(msgs[-1].get("content") or "")):
                    state["schema_at_tail"] = False
                if len(msgs) >= 3:
                    state["saw_multiturn"] = True
                if isinstance(body.get("response_format"), dict) and body["response_format"].get("type") == "json_schema":
                    state["saw_response_format"] = True
                fail3 = state["fail_task3"]

            time.sleep(0.05)
            try:
                m_idx = 0
                for idx in range(4):
                    if f"module {idx}" in user_txt:
                        m_idx = idx
                        break
                if fail3 and m_idx == 3:
                    out_obj = {"verdict": "fail", "detail": "broken"}
                else:
                    out_obj = {"verdict": "pass", "detail": f"checked module {m_idx} limit 64"}
                self._send_sse(json.dumps(out_obj))
            finally:
                with state_lock:
                    state["active"] -= 1

        def _send_sse(self, text: str):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            mid = len(text) // 2
            chunks = [
                {"choices": [{"delta": {"content": text[:mid]}}]},
                {"choices": [{"delta": {"content": text[mid:]}}]},
                {
                    "choices": [{"delta": {}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 24, "prompt_tokens_details": {"cached_tokens": 96}},
                    "timings": {"prompt_n": 24, "cache_n": 96, "predicted_n": 24, "predicted_per_second": 88.5},
                },
            ]
            for ev in chunks:
                self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base_url = f"http://127.0.0.1:{port}/v1"

        # 1. Concurrent shadow + contract run
        assert rb.main([
            "run",
            "--bench-dir", str(bench_root),
            "--set", "s1",
            "--model", "qwen4-test",
            "--model-label", "qwen4~contract",
            "--target", "http",
            "--url", base_url,
            "--slots", "3",
        ]) == 0
        assert state["max_active"] >= 2
        assert state["saw_system"] is True
        assert len(state["system_values"]) == 1  # shared system prefix identical across tasks
        assert state["schema_at_tail"] is True

        # 2. Score & JSON reports
        assert rb.main(["score", "--bench-dir", str(bench_root), "--set", "s1", "--model-label", "qwen4~contract"]) == 0
        assert rb.main(["report", "--bench-dir", str(bench_root), "--set", "s1", "--model-label", "qwen4~contract", "--json"]) == 0
        assert rb.main(["report", "--bench-dir", str(bench_root), "--set", "s1", "--model-label", "qwen4~contract", "--by-tier", "--json"]) == 0
        sc = json.loads((bench_root / "s1" / "qwen4~contract" / "score.json").read_text(encoding="utf-8"))
        assert len(sc) == 4
        assert all(v["accepted"] for v in sc.values())
        assert sc["task-0"]["tg_tok_s"] == 88.5
        assert sc["task-0"]["cached_tokens"] == 96

        # 3. Baseline + failing run in multiturn mode + diff
        assert rb.main(["baseline", "--bench-dir", str(bench_root), "--set", "s1", "--model-label", "qwen4~contract"]) == 0
        with state_lock:
            state["fail_task3"] = True
        assert rb.main([
            "run",
            "--bench-dir", str(bench_root),
            "--set", "s1",
            "--model", "qwen4-test",
            "--model-label", "qwen4-mt",
            "--target", "http",
            "--url", base_url,
            "--replay-mode", "multiturn",
            "--slots", "2",
            "--response-format",
        ]) == 0
        assert state["saw_multiturn"] is True
        assert state["saw_response_format"] is True
        assert rb.main(["score", "--bench-dir", str(bench_root), "--set", "s1", "--model-label", "qwen4-mt"]) == 0
        base_name = rb.last_baseline(bench_root, "s1", "qwen4~contract")
        assert base_name
        assert rb.main(["diff", "--bench-dir", str(bench_root), "--set", "s1", "--model-label", "qwen4-mt", "--against", base_name, "--json"]) == 0
        sc_mt = json.loads((bench_root / "s1" / "qwen4-mt" / "score.json").read_text(encoding="utf-8"))
        assert sc_mt["task-3"]["accepted"] is False

        # 4. Semantic judge caching via HTTP
        jcache = tmp_path / "judge.json"
        judge_fn = rb.make_judge("judge-model", jcache, base_url)
        assert judge_fn("reference text", "candidate text") is True
        assert judge_fn("reference text", "candidate text") is True
        assert state["judge_calls"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


class _Sse:
    """A canned SSE reply for urlopen: strings are data lines, numbers are pauses in seconds."""

    def __init__(self, *steps):
        self.steps = steps

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for s in self.steps:
            if isinstance(s, (int, float)):
                time.sleep(s)
            else:
                yield ("data: " + (s if isinstance(s, str) else json.dumps(s)) + "\n").encode()


def _d(**delta):
    return {"choices": [{"delta": delta}]}


def test_metrics_count_thinking_as_generation_and_the_whole_prompt(monkeypatch):
    usage = {"choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 40, "prompt_tokens_details": {"cached_tokens": 900}}}
    reply = _Sse(_d(reasoning_content="hm"), 0.4, _d(content="{"), _d(content="}"), usage, "[DONE]")
    monkeypatch.setattr(rb.urllib.request, "urlopen", lambda *a, **k: reply)
    text, m = rb._http_chat("http://x", "m", [])
    assert text == "{}" and m["ttft_ms"] < 300 < m["ttft_visible_ms"]
    assert m["tg_tok_s"] <= 100                     # 40 tokens over >= 0.4 s, not over the visible part
    assert (m["prompt_tokens"], m["cached_tokens"]) == (1000, 900)

    timed = {"choices": [], "timings": {"prompt_n": 4, "cache_n": 996, "predicted_n": 2, "predicted_per_second": 20.0}}
    monkeypatch.setattr(rb.urllib.request, "urlopen", lambda *a, **k: _Sse(_d(content="a"), timed, "[DONE]"))
    _, m = rb._http_chat("http://x", "m", [])
    assert (m["prompt_tokens"], m["cached_tokens"], m["tg_tok_s"]) == (1000, 996, 20.0)

    # everything in one piece: there is no rate to measure
    monkeypatch.setattr(rb.urllib.request, "urlopen", lambda *a, **k: _Sse(_d(content="a"), usage, "[DONE]"))
    assert rb._http_chat("http://x", "m", [])[1]["tg_tok_s"] is None


def test_a_count_inside_another_count_is_no_match():
    cloud = {"ok": True, "output": "1/2 passed"}
    assert not rb.outcome({"ok": True, "output": "11/20 failed"}, cloud)[0]
    assert rb.outcome({"ok": True, "output": "ran it: 1/2 passed."}, cloud)[0]
    url = {"ok": True, "output": "http://127.0.0.1:1235"}
    assert rb.outcome({"ok": True, "output": "up at http://127.0.0.1:1235/health"}, url)[0]
    assert not rb.outcome({"ok": True, "output": "up at http://127.0.0.1:12350"}, url)[0]


def _scored(root: Path, model: str, rows: dict) -> None:
    d = rb.bench_dir(root, "s", model, create=True)
    (d / "score.json").write_text(json.dumps({i: {
        "id": i, "role": "r", "tier": "t", "rc": rc, "sec": 1.0, "strict": True, "repairable": True, "toolText": False,
        "outcome": None if rc not in ("0", "timeout") else ok, "accepted": ok, "ttft_ms": 5.0} for i, (rc, ok) in rows.items()}), encoding="utf-8")


def test_diff_compares_only_tasks_rated_on_both_sides(tmp_path, capsys):
    _scored(tmp_path, "new", {"a": ("0", True), "b": ("1", False)})
    _scored(tmp_path, "base", {"a": ("0", True), "b": ("0", False)})
    assert rb.main(["diff", "--bench-dir", str(tmp_path), "--set", "s", "--model", "new", "--against", "base"]) == 0
    out = capsys.readouterr().out
    assert "1 ids, 1 left out" in out and out.count("100% ") == 2
    assert "older ttft / tg numbers" in out          # rows without a metrics version


def test_managed_runs_keep_their_own_folder_and_report_the_guard(tmp_path, monkeypatch):
    t = tmp_path / "s" / "tasks" / "t1"
    t.mkdir(parents=True)
    (t / "prompt.md").write_text("q", encoding="utf-8")
    (t / "meta.json").write_text(json.dumps({"role": "r", "promptSha": "p"}), encoding="utf-8")
    seen = []

    def start(a, out_dir):
        seen.append(out_dir)

        def cleanup(summary):
            summary["error"] = "stopped by the VRAM guard"
            return out_dir / "run.json"
        return "http://x", cleanup
    monkeypatch.setattr(rb, "_start_managed_server", start)
    monkeypatch.setattr(rb, "_http_chat", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("cut")))
    assert rb.main(["run", "--bench-dir", str(tmp_path), "--set", "s", "--model", "m", "--managed"]) == 1
    assert seen[0].parent.name == rb.RECORDS and seen[0].parent.parent == rb.bench_dir(tmp_path, "s", "m")
