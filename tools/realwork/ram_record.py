"""Record what llama-server's RAM is made of during a realwork round, every 30 s, next to what could explain it.

usage: python tools/realwork/ram_record.py <out.jsonl> [llama.log] [--every 30]
One JSON line per sample (null = not measured: server not running yet, or the query failed): working set, private working set, file-mapped part (ws - private, the model's mmapped
weights), free system RAM, tokens held per slot (last n_tokens seen per slot id in llama.log), LMCache saves (count,
MiB), context-checkpoint evictions and prompt-share copies since the recorder started.
Prints a line (a Monitor event) when the working set passes another whole GB above 24 GB and when free RAM < 4 GB.
Afterwards: fit private MiB against total tokens held; the slope is the per-token cost (KV in RAM), the intercept the
fixed part (weights in private buffers, compute buffers, LMCache fill).
"""
import json
import os
import re
import subprocess
import sys
import time

PS = ("$f=[math]::Round((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1KB);"
      "$p=Get-Process llama-server -EA SilentlyContinue; if($p){"
      "$cs=(Get-Counter '\\Process(llama-server)\\Working Set - Private','\\Process(llama-server)\\Page Faults/sec').CounterSamples;"
      "[string]([math]::Round($p.WorkingSet64/1MB))+' '+[math]::Round($cs[0].CookedValue/1MB)+' '+$f"
      "+' '+[math]::Round($cs[1].CookedValue)}else{'- - '+$f+' -'}")

RE_TOK = [re.compile(r"id +(\d+) \| task \d+ \|.*?n_tokens = +(\d+)"),
          re.compile(r"release: id +(\d+) .*n_tokens = (\d+)")]
RE_PROMPT = re.compile(r"id +(\d+) \| task \d+ \| .*?n_past = +(\d+)")
RE_LMC = re.compile(r"LMCache: saved (\d+) tokens, ([\d.]+) MiB")


def mem():
    """(ws, private, free, faults) in MiB / faults per s; None where unknown (server not running, or the
    query failed). Free RAM is measured whether or not the server runs."""
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", PS], capture_output=True, text=True,
                             timeout=25).stdout.split()
        v = [int(x) if x.lstrip("-").isdigit() else None for x in out[:4]]
        return v + [None] * (4 - len(v))
    except Exception:
        return [None] * 4


def main():
    out = sys.argv[1]
    log = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else "data/logs/llama.log"
    every = int(sys.argv[sys.argv.index("--every") + 1]) if "--every" in sys.argv else 30
    pos = 0
    tokens, lmc_n, lmc_mib, evict, share = {}, 0, 0.0, 0, 0
    last_gb = 23
    while True:
        try:
            size = os.path.getsize(log)
            if size < pos:  # server restarted, new log
                pos, tokens = 0, {}
            with open(log, "rb") as fh:
                fh.seek(pos)
                chunk = fh.read().decode("utf-8", "replace")
                pos = size
            for ln in chunk.splitlines():
                for rx in RE_TOK + [RE_PROMPT]:
                    m = rx.search(ln)
                    if m:
                        tokens[m[1]] = int(m[2])
                        break
                m = RE_LMC.search(ln)
                if m:
                    lmc_n += 1
                    lmc_mib += float(m[2])
                if "evicting context checkpoint" in ln:
                    evict += 1
                if ("prompt-share: slot" in ln and " copied " in ln) or "copy_seq" in ln:
                    share += 1
        except OSError:
            pass
        ws, priv, free, faults = mem()
        rec = {"t": time.strftime("%H:%M:%S"), "ws_mib": ws, "private_mib": priv, "mapped_mib": ws - priv if ws is not None and priv is not None else None,
               "free_mib": free, "page_faults_per_s": faults, "tokens": dict(sorted(tokens.items())), "tokens_total": sum(tokens.values()),
               "lmcache_saves": lmc_n, "lmcache_saved_mib": round(lmc_mib, 1), "ckpt_evictions": evict,
               "prompt_shares": share}
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        if ws is None:
            print("llama-server not running (or memory query failed)", flush=True)
        elif ws // 1024 > last_gb:
            last_gb = ws // 1024
            print(f"{rec['t']} llama-server RAM {ws} MiB (private {priv}, mapped {rec['mapped_mib']}), "
                  f"tokens held {rec['tokens_total']}, LMCache saved {lmc_mib:.0f} MiB, free {free} MiB", flush=True)
        if free is not None and free < 4000:
            print(f"LOW FREE RAM: {free} MiB", flush=True)
        time.sleep(every)


if __name__ == "__main__":
    main()
