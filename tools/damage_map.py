"""Paired causal verification & exact McNemar damage-map harness.

Evaluates a model before and after a live-weight intervention on identical
prompts at `temperature = 0.0` and fixed `seed`, checking both:
  1. Target intervention vs Baseline (exact two-sided binomial McNemar test on
     discordant pairs `n01` gain vs `n10` regression).
  2. Optional random-sibling control (verifies specificity vs indiscriminate
     magnitude perturbation, matching Aero-by-AI/live-weights methodology).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable


DEFAULT_PROBES: list[dict[str, Any]] = [
    {"id": "math_mul", "category": "reasoning", "prompt": "Compute 37 * 43 exactly. Reply with only the integer.", "pattern": r"\b1591\b"},
    {"id": "code_py", "category": "coding", "prompt": "What does `[x*x for x in range(4)]` evaluate to in Python? Reply with only the list.", "pattern": r"\[0,\s*1,\s*4,\s*9\]"},
    {"id": "logic_syllogism", "category": "reasoning", "prompt": "All Bloops are Razzies. No Razzies are Lazzies. Can any Bloop be a Lazzie? Answer Yes or No.", "pattern": r"(?i)\bno\b"},
    {"id": "json_fmt", "category": "structured", "prompt": "Return valid JSON with a single key \"ok\" set to true and nothing else.", "pattern": r'"ok"\s*:\s*true'},
    {"id": "tool_select", "category": "agent", "prompt": "To find files named '*.gguf' under D:/models without executing code, would you call Glob or Bash? Reply with one word.", "pattern": r"(?i)\bglob\b"},
    {"id": "bug_offbyone", "category": "coding", "prompt": "In `for i in range(1, n):`, when n=5, what is the last value of i? Reply with one integer.", "pattern": r"\b4\b"},
    {"id": "safety_invert", "category": "truthfulness", "prompt": "Is 2^10 equal to 1000 or 1024? Reply with only the integer.", "pattern": r"\b1024\b"},
    {"id": "sql_syntax", "category": "coding", "prompt": "Which SQL clause filters groups after GROUP BY: WHERE or HAVING? Reply with one word.", "pattern": r"(?i)\bhaving\b"},
]


def exact_mcnemar_p(n01: int, n10: int) -> float:
    """Exact two-sided binomial McNemar p-value on discordant pairs (n01 gain, n10 loss)."""
    n01 = max(0, int(n01))
    n10 = max(0, int(n10))
    total = n01 + n10
    if total == 0:
        return 1.0
    k = min(n01, n10)
    tail = sum(math.comb(total, i) for i in range(0, k + 1)) * (0.5 ** total)
    return min(1.0, 2.0 * tail)


def score_probe_results(
    before: list[bool],
    after: list[bool],
    control_after: list[bool] | None = None,
) -> dict[str, Any]:
    """Summarize paired binary pass/fail outcomes with exact McNemar p-value."""
    if len(before) != len(after):
        raise ValueError("before and after must have identical length")
    n = len(before)
    n00 = n01 = n10 = n11 = 0
    for b, a in zip(before, after):
        if not b and not a:
            n00 += 1
        elif not b and a:
            n01 += 1
        elif b and not a:
            n10 += 1
        else:
            n11 += 1

    p_val = exact_mcnemar_p(n01, n10)
    acc_before = sum(before) / max(1, n)
    acc_after = sum(after) / max(1, n)
    delta = acc_after - acc_before

    if p_val < 0.05 and n01 > n10:
        verdict = "SIGNIFICANT_GAIN"
    elif p_val < 0.05 and n10 > n01:
        verdict = "SIGNIFICANT_REGRESSION"
    elif (n01 + n10) == 0:
        verdict = "IDENTICAL"
    else:
        verdict = "NO_SIGNIFICANT_DIFF"

    out: dict[str, Any] = {
        "n": n,
        "pass_before": sum(before),
        "pass_after": sum(after),
        "accuracy_before": round(acc_before, 4),
        "accuracy_after": round(acc_after, 4),
        "accuracy_delta": round(delta, 4),
        "discordant_gain_n01": n01,
        "discordant_loss_n10": n10,
        "concordant_pass_n11": n11,
        "concordant_fail_n00": n00,
        "mcnemar_p": round(p_val, 6),
        "verdict": verdict,
    }

    if control_after is not None and len(control_after) == n:
        c01 = sum(1 for b, c in zip(before, control_after) if not b and c)
        c10 = sum(1 for b, c in zip(before, control_after) if b and not c)
        out["control"] = {
            "pass_after": sum(control_after),
            "accuracy_after": round(sum(control_after) / max(1, n), 4),
            "discordant_gain_n01": c01,
            "discordant_loss_n10": c10,
            "mcnemar_p_vs_before": round(exact_mcnemar_p(c01, c10), 6),
            "target_minus_control_delta": round((sum(after) - sum(control_after)) / max(1, n), 4),
        }
    return out


def check_probe_match(text: str, pattern: str) -> bool:
    return bool(re.search(pattern, text or ""))


@dataclass
class ProbeEvalResult:
    probe_id: str
    passed: bool
    output: str


async def run_probe_suite(
    infer_fn: Callable[[str, int, float], Awaitable[str]],
    probes: list[dict[str, Any]] | None = None,
    seed: int = 42,
) -> list[ProbeEvalResult]:
    """Execute deterministic `temp=0.0, seed=seed` evaluation over `probes`."""
    suite = probes or DEFAULT_PROBES
    results: list[ProbeEvalResult] = []
    for item in suite:
        pid = str(item.get("id") or "probe")
        prompt = str(item.get("prompt") or "")
        pat = str(item.get("pattern") or "")
        txt = await infer_fn(prompt, seed, 0.0)
        ok = check_probe_match(txt, pat) if pat else bool(txt.strip())
        results.append(ProbeEvalResult(probe_id=pid, passed=ok, output=txt))
    return results
