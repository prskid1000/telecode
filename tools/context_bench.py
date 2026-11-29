"""Benchmark llama.cpp prefill and decode speeds at 50% and 100% (near-full) context capacity.

Measures sustained decode speed over a 1024-token generation window while
faithfully using Telecode's production argv (P-core masks, mlock, priority,
head-subset, ubatch, VMM flags).

Usage:
    python tools/context_bench.py [--model qwen3.8-27b | qwen3.6-35b-a3b | all]
                                  [--fractions 0.0,0.5,0.98]
                                  [--n-predict 1024]
                                  [--port 8088]
                                  [--out data/bench/context-bench.json]
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from llamacpp.argv import build_argv


def get_vram_mib() -> int:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return 0
    try:
        res = subprocess.run(
            [exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return int(res.stdout.strip())
    except Exception:
        return 0


def kill_existing_servers() -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/IM", "llama-server.exe"], capture_output=True)
    else:
        subprocess.run(["pkill", "-9", "-f", "llama-server"], capture_output=True)
    time.sleep(1)


def get_exact_prompt(port: int, target_tokens: int, max_allowed: int) -> str:
    """Generate prompt and ensure it does not exceed max_allowed tokens using /tokenize."""
    if target_tokens <= 50:
        return "Explain in detail the concept of gradient descent and why learning rate matters in machine learning optimization:"

    sentence = "Modern deep learning architectures utilize transformer layers with multi-head attention and multi-layer perceptrons for sequence modeling. "
    # Calibrated: 1 sentence ~ 21 tokens
    repeats = max(1, target_tokens // 21)
    suffix = "\n\nTask: Based on the preceding text, explain key attention dynamics and describe transformer memory hierarchies in extreme technical detail:\n\nSummary:"
    
    text = (sentence * repeats) + suffix
    
    # Try querying /tokenize to check exact length
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/tokenize",
            data=json.dumps({"content": text}).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            tok_count = len(data.get("tokens", []))
            
            # If over max_allowed, trim repeats
            while tok_count > max_allowed and repeats > 10:
                diff = tok_count - max_allowed + 50
                reduce_reps = max(1, int(diff / 21) + 1)
                repeats = max(10, repeats - reduce_reps)
                text = (sentence * repeats) + suffix
                
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/tokenize",
                    data=json.dumps({"content": text}).encode("utf-8"),
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req2, timeout=15) as resp2:
                    data2 = json.loads(resp2.read().decode("utf-8"))
                    tok_count = len(data2.get("tokens", []))
    except Exception:
        # Fallback heuristic if /tokenize unavailable
        if repeats * 21 > max_allowed:
            repeats = max(10, int(max_allowed / 21) - 10)
            text = (sentence * repeats) + suffix

    return text


def benchmark_model(model_name: str, fractions: list[float], n_predict: int = 1024, port: int = 8088) -> dict:
    print("\n" + "=" * 75, flush=True)
    print(f"BENCHMARKING MODEL: {model_name} (Decoding {n_predict} tokens)", flush=True)
    print("=" * 75, flush=True)

    kill_existing_servers()

    argv = build_argv(model_name)
    # Redirect port
    for i, arg in enumerate(argv):
        if arg == "--port" and i + 1 < len(argv):
            argv[i + 1] = str(port)

    # Detect ctx_size from argv
    ctx_size = 0
    for i, arg in enumerate(argv):
        if arg in ("--ctx-size", "-c") and i + 1 < len(argv):
            ctx_size = int(argv[i + 1])
            break

    print(f"Allocated Context Size: {ctx_size:,} tokens")
    print(f"Command:\n  {' '.join(argv)}\n")

    env = os.environ.copy()
    env["GGML_CUDA_DISABLE_VMM"] = "1"

    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    results = []

    try:
        # Wait for server health
        ready = False
        print("Waiting for server startup...", end="", flush=True)
        for _ in range(120):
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
            print("ERROR: Server failed to reach ready state within 120s.")
            return {"model": model_name, "ctx_size": ctx_size, "error": "timeout_startup", "steps": []}

        init_vram = get_vram_mib()
        print(f"Server is Ready! Base VRAM: {init_vram} MiB")

        for frac in fractions:
            max_allowed = ctx_size - n_predict - 128
            if frac <= 0.01:
                target_tokens = 20
                label = "Short Context (~20 tokens)"
            else:
                target_tokens = min(int(ctx_size * frac), max_allowed)
                pct = int(frac * 100)
                label = f"{pct}% Full Context (~{target_tokens:,} tokens in KV cache)"

            print(f"\n--- Testing {label} ---")
            prompt = get_exact_prompt(port, target_tokens, max_allowed)
            payload = json.dumps({
                "prompt": prompt,
                "n_predict": n_predict,
                "temperature": 0.7,
                "ignore_eos": True
            }).encode("utf-8")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/completion",
                data=payload,
                headers={"Content-Type": "application/json"}
            )

            # Timeout: 180s base + 1s per 250 tokens
            step_timeout = max(180, int(target_tokens / 250) + 180)
            print(f"Sending request (timeout cap: {step_timeout}s)...")
            t0 = time.time()

            try:
                with urllib.request.urlopen(req, timeout=step_timeout) as resp:
                    elapsed = time.time() - t0
                    data = json.loads(resp.read().decode("utf-8"))
                    timings = data.get("timings", {})
                    p_eval = timings.get("prompt_per_second", 0)
                    decode = timings.get("predicted_per_second", 0)
                    p_n = timings.get("prompt_n", 0)
                    pred_n = timings.get("predicted_n", 0)
                    vram = get_vram_mib()

                    actual_pct = (p_n / ctx_size) * 100

                    print(f"  KV Cache Fill:  {actual_pct:.1f}% ({p_n:,} / {ctx_size:,} tokens)", flush=True)
                    print(f"  Prefill Speed:  {p_eval:.2f} tok/s", flush=True)
                    print(f"  Decode Tokens:  {pred_n} tokens", flush=True)
                    print(f"  Decode Speed:   {decode:.2f} tok/s", flush=True)
                    print(f"  Peak Live VRAM: {vram} MiB", flush=True)
                    print(f"  Total Duration: {elapsed:.2f}s", flush=True)

                    results.append({
                        "fraction": frac,
                        "prompt_tokens": p_n,
                        "context_pct": round(actual_pct, 1),
                        "prefill_tok_s": round(p_eval, 2),
                        "decode_tokens": pred_n,
                        "decode_tok_s": round(decode, 2),
                        "vram_mib": vram,
                        "elapsed_sec": round(elapsed, 2),
                    })
            except Exception as e:
                print(f"  ERROR evaluating {label}: {e}")
                results.append({
                    "fraction": frac,
                    "target_tokens": target_tokens,
                    "error": str(e),
                    "vram_mib": get_vram_mib()
                })
                break

        return {
            "model": model_name,
            "ctx_size": ctx_size,
            "base_vram_mib": init_vram,
            "steps": results
        }

    finally:
        print("\nTerminating llama-server...")
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        print(f"Cleaned up. GPU VRAM now: {get_vram_mib()} MiB")


def main():
    parser = argparse.ArgumentParser(description="Deep context scaling benchmark for llama-server")
    parser.add_argument("--model", default="all", choices=["qwen3.8-27b", "qwen3.6-35b-a3b", "all"], help="Model to benchmark")
    parser.add_argument("--fractions", default="0.0,0.5,0.98", help="Comma-separated fraction of context (e.g. 0.0,0.5,0.98 for 0 percent, 50 percent, 98 percent)")
    parser.add_argument("--n-predict", type=int, default=1024, help="Tokens to generate during decode phase")
    parser.add_argument("--port", type=int, default=8088, help="Server port")
    parser.add_argument("--out", default="", help="Optional JSON output file path")
    args = parser.parse_args()

    models = ["qwen3.8-27b", "qwen3.6-35b-a3b"] if args.model == "all" else [args.model]
    fractions = [float(f.strip()) for f in args.fractions.split(",") if f.strip()]

    all_reports = []

    for m in models:
        report = benchmark_model(m, fractions=fractions, n_predict=args.n_predict, port=args.port)
        all_reports.append(report)

    print("\n" + "=" * 80)
    print(f"FINAL SUMMARY REPORT: {args.n_predict} TOKENS DECODE AT 50% AND 100% CONTEXT")
    print("=" * 80)
    for rep in all_reports:
        print(f"\nModel: {rep['model']} (Allocated Context: {rep['ctx_size']:,} tokens, Base VRAM: {rep.get('base_vram_mib', 0)} MiB)")
        print(f"{'Fill Level':<18} | {'Tokens in KV':<14} | {'Prefill tok/s':<14} | {'Decode tok/s':<14} | {'VRAM (MiB)':<10} | {'Time (s)':<8}")
        print("-" * 88)
        for s in rep.get("steps", []):
            if "error" in s:
                print(f"Target ~{s.get('target_tokens', 0):<8} | ERROR: {s['error']}")
            else:
                pct_str = f"{s['context_pct']}% full"
                print(f"{pct_str:<18} | {s['prompt_tokens']:<14,d} | {s['prefill_tok_s']:<14.2f} | {s['decode_tok_s']:<14.2f} | {s['vram_mib']:<10} | {s['elapsed_sec']:<8.2f}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(all_reports, f, indent=2)
        print(f"\nReport written to: {out_path}")


if __name__ == "__main__":
    main()
