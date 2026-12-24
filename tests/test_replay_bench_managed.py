"""tools/replay_bench.py: the --managed run uses the bench settings, and `build --add` appends."""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/tools")
import replay_bench as rb, moe_cache_bench as mcb, bench_record
from pathlib import Path
settings = Path(sys.argv[2]) / "settings.json"
settings.write_text(json.dumps({"llamacpp": {"port": 18098, "models": {"m": {"path": "x.gguf"}}}}))
mcb._server_running = lambda: False
mcb._port_in_use = lambda p: False
mcb._make_settings = lambda ns: str(settings)
def stop(*a, **k):
    import config
    print(json.dumps({"settings": str(config._settings_dir()), "same": Path(config._settings_dir()) == settings.parent}))
    raise SystemExit(0)
bench_record.Recorder = stop
import argparse
rb._start_managed_server(argparse.Namespace(port=18098, model="m", slots=3, set_kv=[], no_safe=False, ctx=40000, extra="", set="s"), Path(sys.argv[2]))
"""


def test_managed_run_reads_the_bench_settings(tmp_path):
    r = subprocess.run([sys.executable, "-X", "utf8", "-c", SCRIPT, str(ROOT), str(tmp_path)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout.strip().splitlines()[-1])["same"]


def test_add_appends_to_a_set_with_tasks(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    import argparse
    import replay_bench as rb
    (rb.bench_dir(tmp_path, "s") / "tasks" / "t1").mkdir(parents=True)

    def ask(verb, add):
        return rb.build_refusal(argparse.Namespace(verb=verb, add=add, force=False, unfreeze=False, curate=200, degrade=""), tmp_path, "s")
    assert ask("build", True) is None
    assert ask("build", False) and ask("curate", True)
