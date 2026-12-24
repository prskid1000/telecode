"""The bench tools' VRAM guard and their temporary settings copy."""
import json
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import moe_cache_bench as mcb  # noqa: E402


def test_guard_retries_until_the_kill_worked(monkeypatch):
    from llamacpp import vram
    state = {"used": 12000, "kills": 0}

    def kill():
        state["kills"] += 1
        if state["kills"] == 3:
            state["used"] = 500
    monkeypatch.setattr(vram, "used_vram_mib", lambda: state["used"])
    g = mcb._VramPeak(11650)
    g.kill = kill
    g.start()
    end = time.time() + 10
    while state["kills"] < 3 and time.time() < end:
        time.sleep(0.05)
    time.sleep(0.6)
    g.stop()
    assert g.exceeded and state["kills"] == 3


def test_force_stop_ends_a_process():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    mcb.force_stop(p)
    assert p.poll() is not None


def test_settings_copy_has_no_secrets(tmp_path, monkeypatch):
    src = tmp_path / "settings.json"
    src.write_text(json.dumps({"telegram": {"bot_token": "123:abc"}, "voice": {"stt": {"api_key": "k"}},
                               "llamacpp": {"models": {"m": {"path": "D:/x.gguf", "max_tokens": 5}}}}), encoding="utf-8")
    monkeypatch.setenv("TELECODE_SETTINGS", str(src))
    out = mcb._make_settings(Namespace(model="m", set=[], port=1, exe="", no_safe=True, ctx=None, max_threads=8))
    text = Path(out).read_text(encoding="utf-8")
    assert "123:abc" not in text and '"k"' not in text and '"max_tokens": 5' in text


# -- run records --
import bench_index as bi  # noqa: E402
import bench_record as br  # noqa: E402


def _rec(llama_sha: str, commit: str = "abc", stored: str | None = None) -> dict:
    r = {"schema": 1, "meta": {"time": "2026-12-20T10:00:00", "label": "x"}, "config": {"argv": ["exe", "--ctx-size", "1"], "slots": 1},
         "build": {"commit": commit, "dirty": True, "files": {"llama.dll": {"sha256_12": llama_sha}}}}
    r["meta"]["fingerprint"] = stored or br.fingerprint(r["config"], r["build"])
    return r


def test_fingerprint_follows_the_binary_and_old_records_still_count(tmp_path):
    a, b = _rec("aaa"), _rec("bbb")
    assert a["meta"]["fingerprint"] != b["meta"]["fingerprint"]            # same commit, another build
    assert br.fingerprint(a["config"], {**a["build"], "commit": "def"}) == a["meta"]["fingerprint"]
    for name, r in (("old_same", _rec("aaa", stored="commit-form")), ("old_other", _rec("bbb", stored="commit-form"))):
        (tmp_path / name).mkdir()
        (tmp_path / name / "run.json").write_text(json.dumps(r), encoding="utf-8")
    before = (tmp_path / "old_same" / "run.json").read_bytes()
    hits = br.find_repeats(a["meta"]["fingerprint"], str(tmp_path))
    assert len(hits) == 1 and "old_same" in hits[0]
    assert (tmp_path / "old_same" / "run.json").read_bytes() == before


def test_energy_uses_the_sample_times():
    rows = [{"t": 0.0, "power_w": 100}, {"t": 3.0, "power_w": 100}, {"t": 5.0}, {"t": 36.0, "power_w": 100}]
    assert abs(br.energy_wh(rows, "power_w") - 1.0) < 1e-9
    assert br.energy_wh(rows[:1], "power_w") == 0


def test_index_reads_the_recorders_names_and_sched_prof_per_graph(tmp_path):
    r = _rec("aaa")
    r["conditions"] = {"ac": True, "charge_pct": 80, "cpu_load_start_pct": 50}
    (tmp_path / "run.json").write_text(json.dumps(r), encoding="utf-8")
    row = bi.read_run_json(str(tmp_path / "run.json"), str(tmp_path))
    assert (row["cpu_load"], row["cpu_b"], row["charge"]) == (50, "35-70%", 80)
    log = tmp_path / "s.log"
    log.write_text("0.01.000.000 I load_model: loading model 'm.gguf'\n"
                   "0.34.652.047 W sched_prof: 20 graphs of 121 splits (2 on the CPU): 722.98 ms = CPU compute 7.20 + device launch 69.95 + "
                   "waits 15.52 + input copies 629.92 + device tail 0.37 (other 0.01)\n", encoding="utf-8")
    assert bi.parse_log(str(log))["sprof"][0]["total"] == 722.98


def test_vram_guard_survives_a_stale_stop_file_and_reports_lost_readings(tmp_path, monkeypatch, capsys):
    import vram_guard as vg
    stop = tmp_path / "guard.stop"
    stop.write_text("")
    n = {"reads": 0}

    def used():
        n["reads"] += 1
        if n["reads"] > 12:
            stop.write_text("")
        return 100 if n["reads"] == 1 else None
    monkeypatch.setattr(vg, "used_mib", used)
    monkeypatch.setattr(vg.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["vram_guard.py", "--limit-mib", "11650", "--stop-file", str(stop)])
    assert vg.main() == 0
    assert n["reads"] > 10 and "ALARM" in capsys.readouterr().out


def test_spec_bench_uses_the_shared_guard(monkeypatch):
    from llamacpp import vram
    import spec_bench
    monkeypatch.setattr(vram, "used_vram_mib", lambda: 12000)
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    wd = spec_bench._guard(p, 11650)
    try:
        p.wait(timeout=20)
    finally:
        wd.stop()
        p.kill()
    assert wd.exceeded and wd.peak == 12000
