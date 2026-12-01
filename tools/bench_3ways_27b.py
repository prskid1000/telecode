import os
import sys
import time
import json
import shutil
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

def get_vram_mib() -> int:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return 0
    try:
        res = subprocess.run(
            [exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, check=True
        )
        return int(res.stdout.strip().split("\n")[0])
    except Exception:
        return 0

def kill_servers():
    subprocess.run(["powershell", "-Command", "Stop-Process -Name 'llama-server' -Force -ErrorAction SilentlyContinue"], capture_output=True)
    time.sleep(2)

def run_test(name: str, extra_args: list[str], ctx_size: int, n_predict: int = 512, port: int = 8089) -> dict:
    print(f"\n{'='*75}\nSTARTING TEST: {name}\n{'='*75}", flush=True)
    kill_servers()

    base_cmd = [
        "llama/llama-server.exe",
        "-m", "D:/.models/qwen3.8/Qwen3.8-27B-GSQ-RCO-IQ3_XXS-mtp.gguf",
        "--port", str(port),
        "-c", str(ctx_size),
        "-ngl", "99",
        "-ot", "^token_embd\\.weight=CPU,^output\\.weight=CPU",
        "-fa", "on",
        "-ctk", "q4_0",
        "-ctv", "q4_0",
        "-b", "2048",
        "-ub", "512",
        "--parallel", "1",
        "--kv-unified",
        "--head-subset", "32768",
        "--head-subset-ids", str(ROOT / "data" / "head-ids.txt"),
        "--load-mode", "mlock",
        "--backend-sampling"
    ]

    cmd = base_cmd + extra_args
    print("Command:\n  " + " ".join(cmd), flush=True)

    env = os.environ.copy()
    env["GGML_CUDA_DISABLE_VMM"] = "1"

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    res = {"name": name, "ctx_size": ctx_size, "error": None}

    try:
        ready = False
        print("Waiting for server startup...", end="", flush=True)
        for _ in range(90):
            time.sleep(1)
            print(".", end="", flush=True)
            try:
                r = urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
                if r.status == 200:
                    ready = True
                    break
            except Exception:
                pass
        print()

        if not ready:
            res["error"] = "startup_timeout"
            return res

        base_vram = get_vram_mib()
        print(f"Server ready! Idle VRAM: {base_vram} MiB", flush=True)

        prompt = (
            "<|im_start|>system\nYou are an expert software engineer.<|im_end|>\n"
            "<|im_start|>user\n"
            "Write a complete, highly optimized Python implementation of an asynchronous token bucket rate limiter "
            "using asyncio and thread-safe primitives. Include docstrings, error handling, sliding burst replenishment, "
            "and unit tests with pytest.\n"
            "<|im_end|>\n<|im_start|>assistant\n<think>\n"
        )

        body = json.dumps({
            "prompt": prompt,
            "n_predict": n_predict,
            "temperature": 0.7,
            "ignore_eos": True,
            "stream": False
        }).encode("utf-8")

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/completion",
            data=body,
            headers={"Content-Type": "application/json"}
        )

        print(f"Generating {n_predict} tokens...", flush=True)
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        elapsed = time.time() - t0

        peak_vram = get_vram_mib()
        timings = data.get("timings", {})

        res["base_vram_mib"] = base_vram
        res["peak_vram_mib"] = peak_vram
        res["prompt_tokens"] = timings.get("prompt_n", 0)
        res["prefill_tok_s"] = round(timings.get("prompt_per_second", 0), 2)
        res["decode_tokens"] = timings.get("predicted_n", 0)
        res["decode_tok_s"] = round(timings.get("predicted_per_second", 0), 2)
        res["elapsed_sec"] = round(elapsed, 2)

        print(f"Results for {name}:", flush=True)
        print(f"  Prefill:   {res['prefill_tok_s']} tok/s ({res['prompt_tokens']} tokens)", flush=True)
        print(f"  Decode:    {res['decode_tok_s']} tok/s ({res['decode_tokens']} tokens)", flush=True)
        print(f"  Peak VRAM: {peak_vram} MiB", flush=True)
        print(f"  Duration:  {res['elapsed_sec']}s", flush=True)

    except Exception as e:
        res["error"] = str(e)
        print(f"Error during {name}: {e}", flush=True)
    finally:
        proc.kill()
        kill_servers()

    return res

def main():
    results = []

    # 1. Pure Autoregressive (100k, spec_type=none)
    r1 = run_test(
        name="1. Pure Autoregressive (100k, spec_type=none)",
        extra_args=["--spec-type", "none"],
        ctx_size=100000,
        n_predict=512
    )
    results.append(r1)

    # 2. Optimized N-Gram (100k, spec_type=ngram-mod)
    r2 = run_test(
        name="2. Optimized N-Gram (100k, spec_type=ngram-mod)",
        extra_args=[
            "--spec-type", "ngram-mod",
            "--spec-ngram-mod-n-min", "1",
            "--spec-ngram-mod-n-max", "3",
            "--spec-ngram-mod-n-match", "4"
        ],
        ctx_size=100000,
        n_predict=512
    )
    results.append(r2)

    # 3. MTP Drafter (64k, spec_type=draft-mtp)
    r3 = run_test(
        name="3. MTP Drafter (64k, spec_type=draft-mtp)",
        extra_args=[
            "--spec-type", "draft-mtp",
            "--spec-draft-n-max", "2",
            "--spec-draft-n-ubatch", "64",
            "--spec-draft-head-subset", "32768",
            "--spec-draft-head-subset-ids", str(ROOT / "data" / "head-ids.txt")
        ],
        ctx_size=65536,
        n_predict=512
    )
    results.append(r3)

    out_file = ROOT / "data" / "bench" / "compare-3ways-27b.json"
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"\nAll tests completed! Saved to {out_file}", flush=True)

if __name__ == "__main__":
    main()
