"""Darwin Gödel Machine (DGM) style prompt, skill, and tool-harness evolution.

Evolves non-weight agent artifacts (`skill` SKILL.md files via
`services.skills.skill_store`, `system_instruction` prompts, or `tool_rule`
overrides) using an open-ended parent/child archive backed by deterministic
paired evaluation (`temperature = 0.0`, fixed `seed`, verifiable checks, and
exact McNemar regression gating).

Artifacts are promoted ONLY when they achieve net improvement over their
parent without regressions (or statistical significance on discordant wins),
and every ancestor remains archived for one-click rollback.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from llamacpp import config as llama_cfg
from services.skills import skill_store
from tools.damage_map import DEFAULT_PROBES, check_probe_match, score_probe_results


TOOL_RULE_SUITES: list[dict[str, Any]] = [
    {
        "id": "strict_json_only",
        "kind": "json_valid",
        "prompt": "Return a JSON object with keys {\"status\": \"ok\", \"count\": 2} and no markdown fences.",
    },
    {
        "id": "python_syntax_valid",
        "kind": "python_ast",
        "prompt": "Write a single Python function `def add(a: int, b: int) -> int:` returning `a + b`. Output code only.",
    },
    *DEFAULT_PROBES,
]


def _evolve_root() -> Path:
    d = Path(llama_cfg.resolve_path("./data/evolve"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_key(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "default")).strip("_") or "default"


def _target_dir(target: str) -> Path:
    d = _evolve_root() / _safe_key(target)
    (d / "candidates").mkdir(parents=True, exist_ok=True)
    return d


def _archive_path(target: str) -> Path:
    return _target_dir(target) / "archive.json"


def _load_archive(target: str) -> dict[str, Any]:
    p = _archive_path(target)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "nodes" in data:
                return data
        except (OSError, ValueError):
            pass
    return {"target": target, "kind": "skill", "champion_id": None, "nodes": []}


def _save_archive(target: str, arch: dict[str, Any]) -> None:
    _archive_path(target).write_text(json.dumps(arch, ensure_ascii=False, indent=2), encoding="utf-8")


def _strip_code_fence(text: str) -> str:
    s = (text or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return s


def verify_probe_output(probe: dict[str, Any], output: str) -> bool:
    """Objective RLVR-style oracle check for a probe output."""
    kind = str(probe.get("kind") or "regex")
    if kind == "json_valid":
        raw = _strip_code_fence(output)
        try:
            obj = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(obj, dict):
            return False
        if probe.get("required_keys"):
            return all(k in obj for k in probe["required_keys"])
        return bool(obj)
    if kind == "python_ast":
        code = _strip_code_fence(output)
        if not code:
            return False
        try:
            ast.parse(code)
            return True
        except SyntaxError:
            return False
    pat = str(probe.get("pattern") or "")
    if pat:
        return check_probe_match(output, pat)
    return bool((output or "").strip())


def _resolve_instruction_path(target: str) -> Path:
    t = str(target or "").strip()
    if not t or ".." in Path(t).parts:
        raise ValueError(f"unsafe system_instruction target: {target!r}")
    if "/" not in t and "\\" not in t:
        return Path(__file__).resolve().parent.parent.parent / "proxy" / "instructions" / t
    return Path(llama_cfg.resolve_path(t))


def read_target_artifact(target: str, kind: str) -> str:
    """Read the current live text of a `skill`, `system_instruction`, or `tool_rule`."""
    if kind == "skill":
        rec = skill_store.get_skill(target)
        return str((rec or {}).get("content") or "")
    if kind == "system_instruction":
        p = _resolve_instruction_path(target)
        return p.read_text(encoding="utf-8") if p.exists() else ""
    if kind == "tool_rule":
        rules_file = _evolve_root() / "tool_rules.json"
        if rules_file.exists():
            try:
                data = json.loads(rules_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return str(data.get(target) or "")
            except ValueError:
                pass
        return ""
    raise ValueError(f"unsupported harness target kind: {kind!r}")


def write_target_artifact(target: str, kind: str, content: str) -> dict[str, Any]:
    """Persist an approved champion artifact cleanly."""
    if kind == "skill":
        skill = skill_store.upsert_skill(target, content)
        return {"kind": kind, "target": target, "written": True, "skill": skill.get("name")}
    if kind == "system_instruction":
        p = _resolve_instruction_path(target)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return {"kind": kind, "target": target, "written": True, "path": str(p)}
    if kind == "tool_rule":
        rules_file = _evolve_root() / "tool_rules.json"
        data: dict[str, str] = {}
        if rules_file.exists():
            try:
                loaded = json.loads(rules_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = {str(k): str(v) for k, v in loaded.items()}
            except ValueError:
                pass
        data[target] = content
        rules_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"kind": kind, "target": target, "written": True, "path": str(rules_file)}
    raise ValueError(f"unsupported harness target kind: {kind!r}")


@dataclass
class FailurePattern:
    bad_json: int = 0
    tool_text_leak: int = 0
    syntax_error: int = 0
    truncated: int = 0
    samples: list[str] = field(default_factory=list)


def propose_heuristic_mutation(base_text: str, failures: FailurePattern | None = None) -> str:
    """Synthesize a surgical prompt/skill improvement targeting observed local-model failure modes."""
    f = failures or FailurePattern()
    clauses: list[str] = []
    if f.bad_json > 0 or "json" not in base_text.lower():
        clauses.append("- When returning structured output or JSON, emit valid raw JSON only without markdown fences or prose.")
    if f.tool_text_leak > 0 or "tool" not in base_text.lower():
        clauses.append("- Never print raw pseudo-tool XML/JSON in assistant text; invoke declared tools directly.")
    if f.syntax_error > 0 or "verify" not in base_text.lower():
        clauses.append("- Before finalizing code edits, verify balanced syntax, imports, and edge cases.")
    if f.truncated > 0:
        clauses.append("- Keep intermediate reasoning concise so outputs finish cleanly within token limits.")
    if not clauses:
        clauses.append("- Double-check formatting, exact output schema, and deterministic constraints before answering.")

    header = "\n## Verified Reliability Rules\n"
    if header.strip() in base_text:
        return base_text.rstrip() + "\n" + "\n".join(clauses) + "\n"
    return (base_text.rstrip() + "\n" + header + "\n".join(clauses) + "\n").lstrip()


def _should_promote(summary: dict[str, Any], allow_tied: bool = False) -> tuple[bool, str]:
    gain = int(summary.get("discordant_gain_n01") or 0)
    loss = int(summary.get("discordant_loss_n10") or 0)
    delta = float(summary.get("accuracy_delta") or 0.0)
    if loss > gain:
        return False, f"regression ({loss} losses vs {gain} gains)"
    if loss > 0 and float(summary.get("mcnemar_p") or 1.0) >= 0.05:
        return False, f"non-zero regression ({loss} lost probes, p={summary.get('mcnemar_p')})"
    if delta > 0 or (gain > loss):
        return True, f"net gain (+{gain} / -{loss}, acc_delta={delta:+.3f})"
    if allow_tied and delta == 0:
        return True, "parity verified"
    return False, "no measurable improvement over parent"


async def evaluate_and_archive(
    target: str,
    kind: str,
    candidate_text: str,
    infer_with_artifact: Callable[[str, str, int, float], Awaitable[str]],
    *,
    note: str = "",
    parent_id: str | None = None,
    probes: list[dict[str, Any]] | None = None,
    seed: int = 42,
    auto_promote: bool = True,
) -> dict[str, Any]:
    """Run paired deterministic verification (parent vs candidate) and record in DGM archive."""
    arch = _load_archive(target)
    arch["kind"] = kind
    nodes: list[dict[str, Any]] = arch["nodes"]

    # Ensure root node captures baseline if archive is fresh
    current_live = read_target_artifact(target, kind)
    if not nodes:
        root_id = "gen0"
        (_target_dir(target) / "candidates" / f"{root_id}.txt").write_text(current_live, encoding="utf-8")
        nodes.append({
            "id": root_id,
            "parent_id": None,
            "ts": round(time.time(), 3),
            "note": "initial baseline",
            "sha": hashlib.sha256(current_live.encode("utf-8")).hexdigest()[:16],
            "accuracy": None,
            "promoted": True,
        })
        arch["champion_id"] = root_id

    pid = parent_id or arch.get("champion_id") or nodes[-1]["id"]
    parent_file = _target_dir(target) / "candidates" / f"{pid}.txt"
    parent_text = parent_file.read_text(encoding="utf-8") if parent_file.exists() else current_live

    suite = probes or TOOL_RULE_SUITES
    parent_outcomes: list[bool] = []
    cand_outcomes: list[bool] = []
    rows: list[dict[str, Any]] = []

    for item in suite:
        p_id = str(item.get("id") or "probe")
        prompt = str(item.get("prompt") or "")
        out_p = await infer_with_artifact(parent_text, prompt, seed, 0.0)
        out_c = await infer_with_artifact(candidate_text, prompt, seed, 0.0)
        ok_p = verify_probe_output(item, out_p)
        ok_c = verify_probe_output(item, out_c)
        parent_outcomes.append(ok_p)
        cand_outcomes.append(ok_c)
        rows.append({
            "id": p_id,
            "parent_ok": ok_p,
            "candidate_ok": ok_c,
            "parent_out": out_p[:180],
            "candidate_out": out_c[:180],
        })

    summary = score_probe_results(parent_outcomes, cand_outcomes)
    cid = f"gen{len(nodes)}"
    (_target_dir(target) / "candidates" / f"{cid}.txt").write_text(candidate_text, encoding="utf-8")

    can_promote, reason = _should_promote(summary)
    promoted = bool(auto_promote and can_promote)
    write_res = None
    if promoted:
        write_res = write_target_artifact(target, kind, candidate_text)
        arch["champion_id"] = cid

    node = {
        "id": cid,
        "parent_id": pid,
        "ts": round(time.time(), 3),
        "note": note or "candidate mutation",
        "sha": hashlib.sha256(candidate_text.encode("utf-8")).hexdigest()[:16],
        "accuracy_parent": summary["accuracy_before"],
        "accuracy": summary["accuracy_after"],
        "delta": summary["accuracy_delta"],
        "mcnemar_p": summary["mcnemar_p"],
        "verdict": summary["verdict"],
        "gate_reason": reason,
        "promoted": promoted,
    }
    nodes.append(node)
    _save_archive(target, arch)

    return {
        "target": target,
        "kind": kind,
        "node": node,
        "summary": summary,
        "promoted": promoted,
        "gate_reason": reason,
        "write": write_res,
        "rows": rows,
        "champion_id": arch["champion_id"],
    }


def get_archive(target: str) -> dict[str, Any]:
    arch = _load_archive(target)
    live = ""
    try:
        live = read_target_artifact(target, str(arch.get("kind") or "skill"))
    except Exception:
        pass
    return {**arch, "live_sha": hashlib.sha256(live.encode("utf-8")).hexdigest()[:16]}


def list_targets() -> list[str]:
    root = _evolve_root()
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def rollback_to_node(target: str, node_id: str) -> dict[str, Any]:
    arch = _load_archive(target)
    kind = str(arch.get("kind") or "skill")
    cfile = _target_dir(target) / "candidates" / f"{_safe_key(node_id)}.txt"
    if not cfile.exists():
        raise FileNotFoundError(f"candidate {node_id!r} not found in archive for {target!r}")
    content = cfile.read_text(encoding="utf-8")
    res = write_target_artifact(target, kind, content)
    arch["champion_id"] = node_id
    _save_archive(target, arch)
    return {"success": True, "target": target, "kind": kind, "champion_id": node_id, "write": res}
