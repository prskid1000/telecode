"""MCP tools for read-only GGUF/routing inspection and hypothesis-gated live-weight probing."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import aiohttp

from mcp_server.app import mcp_app


def _proxy_base() -> str:
    try:
        import config
        port = int(config.get_nested("proxy.port", 1235) or 1235)
    except Exception:
        port = 1235
    return f"http://127.0.0.1:{port}"


def _edits_allowed() -> bool:
    try:
        import config
        return bool(config.get_nested("mcp_server.allow_live_weight_edits", True))
    except Exception:
        return True


async def _lab_req(method: str, path: str, *, body: Any = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
    url = f"{_proxy_base()}{path}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as s:
        async with s.request(method, url, json=body, params=params) as resp:
            txt = await resp.text()
            try:
                return json.loads(txt)
            except ValueError:
                return {"status": resp.status, "raw": txt}


@mcp_app.tool()
async def gguf_inspect(path: str, ctx_size: int = 8192, parallel: int = 1) -> str:
    """Read-only GGUF header inspection + KV working-set capacity estimate."""
    from llamacpp import gguf_info
    s = await asyncio.to_thread(gguf_info.summarize, path, ctx_size or None)
    cap = await asyncio.to_thread(gguf_info.lmcache_capacity_estimate, path, ctx_size, parallel)
    return json.dumps({"summary": s, "kv_sizing": cap}, indent=2)


@mcp_app.tool()
async def gguf_scan_moe(path: str, layer_start: Optional[int] = None, layer_end: Optional[int] = None, top_n: int = 15) -> str:
    """Read-only scan of a GGUF for Super Weight outliers, dead MoE experts, and bit-sensitive tensors."""
    from tools.moe_scanner import scan_gguf
    rep = await asyncio.to_thread(scan_gguf, path, layer_start=layer_start, layer_end=layer_end, top_n=top_n)
    return json.dumps(rep, indent=2)


@mcp_app.tool()
async def gguf_diff_models(path_a: str, path_b: str, compare_data: bool = False) -> str:
    """Read-only comparison of two GGUF models (KV metadata, tensor shapes, optional data SHA & L2 delta)."""
    from tools.gguf_diff import diff_ggufs
    rep = await asyncio.to_thread(diff_ggufs, path_a, path_b, compare_data=compare_data)
    return json.dumps(rep, indent=2)


@mcp_app.tool()
async def routing_diag_read() -> str:
    """Read live MoE expert routing & QSA indexer diagnostics from `/api/lab/routing`."""
    return json.dumps(await _lab_req("GET", "/api/lab/routing"), indent=2)


@mcp_app.tool()
async def live_weights_inspect(tensor: str = "", block: int = 0) -> str:
    """Read-only inspection of live tensor list (when tensor=='') or stats+timeline (when tensor is set)."""
    if not tensor:
        return json.dumps(await _lab_req("GET", "/api/lab/weights/tensors"), indent=2)
    stats = await _lab_req("GET", "/api/lab/weights/stats", params={"t": tensor, "block": str(block)})
    return json.dumps(stats, indent=2)


@mcp_app.tool()
async def weights_probe_edit(
    tensor: str,
    op: str,
    value: float,
    hypothesis: str,
    prediction: str,
    scope: str = "block",
    row: int = 0,
    block: int = 0,
    seed: int = 42,
    keep_after_probe: bool = False,
) -> str:
    """Hypothesis-gated live-weight probe on the running llama-server.

    Requires an explicit falsifiable `hypothesis` and `prediction`, validates
    stats before & after, and rolls back automatically in `finally` unless
    `keep_after_probe=True`.
    """
    if not _edits_allowed():
        return json.dumps({"success": False, "error": "mcp_server.allow_live_weight_edits is disabled"})
    if len((hypothesis or "").strip()) < 8 or len((prediction or "").strip()) < 6:
        return json.dumps({"success": False, "error": "hypothesis and prediction are required before mutating weights"})

    before = await _lab_req("GET", "/api/lab/weights/stats", params={"t": tensor, "block": str(block)})
    edit_res: dict[str, Any] = {}
    after: dict[str, Any] = {}
    rolled_back = False
    try:
        edit_res = await _lab_req("POST", "/api/lab/weights/edit", body={
            "t": tensor,
            "op": op,
            "scope": scope,
            "row": row,
            "block": block,
            "value": value,
            "seed": seed,
            "hypothesis": f"{hypothesis} | expected: {prediction}",
        })
        after = await _lab_req("GET", "/api/lab/weights/stats", params={"t": tensor, "block": str(block)})
    finally:
        if not keep_after_probe:
            await _lab_req("POST", "/api/lab/weights/restore", body={})
            rolled_back = True

    return json.dumps({
        "hypothesis": hypothesis,
        "prediction": prediction,
        "edit": edit_res,
        "before_stats": before,
        "after_stats": after,
        "rolled_back": rolled_back,
    }, indent=2)


@mcp_app.tool()
async def weights_ablate_direction(
    hypothesis: str,
    prediction: str,
    preset: str = "refusal_direction",
    alpha: float = 1.0,
    preserve_norm: bool = True,
    keep_after_probe: bool = False,
) -> str:
    """Hypothesis-gated contrast direction extraction & rank-1 projection pipeline."""
    if not _edits_allowed():
        return json.dumps({"success": False, "error": "mcp_server.allow_live_weight_edits is disabled"})
    if len((hypothesis or "").strip()) < 8 or len((prediction or "").strip()) < 6:
        return json.dumps({"success": False, "error": "hypothesis and prediction are required before mutating weights"})

    res: dict[str, Any] = {}
    rolled_back = False
    try:
        res = await _lab_req("POST", "/api/lab/weights/ablate-pipeline", body={
            "preset": preset,
            "alpha": alpha,
            "preserve_norm": preserve_norm,
            "hypothesis": f"{hypothesis} | expected: {prediction}",
        })
    finally:
        if not keep_after_probe:
            await _lab_req("POST", "/api/lab/weights/restore", body={})
            rolled_back = True
    return json.dumps({"hypothesis": hypothesis, "prediction": prediction, "result": res, "rolled_back": rolled_back}, indent=2)


@mcp_app.tool()
async def harness_evolve_inspect(target: str = "") -> str:
    """Read DGM prompt/skill/tool-rule evolution archive tree or list evolved targets."""
    return json.dumps(
        await _lab_req("GET", "/api/lab/evolve/archive", params={"target": target} if target else None),
        indent=2,
    )


@mcp_app.tool()
async def harness_evolve_test(
    target: str,
    kind: str = "skill",
    candidate_text: str = "",
    note: str = "",
    auto_promote: bool = True,
) -> str:
    """Test a candidate skill/prompt/tool-rule mutation against parent on temp=0 verifiable replay."""
    res = await _lab_req("POST", "/api/lab/evolve/propose", body={
        "target": target,
        "kind": kind,
        "candidate_text": candidate_text,
        "note": note,
        "auto_promote": auto_promote,
    })
    return json.dumps(res, indent=2)


@mcp_app.tool()
async def harness_evolve_rollback(target: str, node_id: str) -> str:
    """Roll back a skill/prompt/tool-rule target to an earlier DGM archive node ID."""
    return json.dumps(
        await _lab_req("POST", "/api/lab/evolve/rollback", body={"target": target, "node_id": node_id}),
        indent=2,
    )


@mcp_app.tool()
async def lab_datasets_manage(
    action: str = "list",
    dataset_id: str = "",
    content: str = "",
    fmt: str = "csv",
    name: str = "",
) -> str:
    """Manage TeleLab contrast datasets (`list`, `get`, `import`, `export`, `delete`)."""
    act = (action or "list").strip().lower()
    if act == "list":
        return json.dumps(await _lab_req("GET", "/api/lab/datasets"), indent=2)
    if act == "get":
        return json.dumps(await _lab_req("GET", f"/api/lab/datasets/{dataset_id}"), indent=2)
    if act == "import":
        return json.dumps(
            await _lab_req("POST", "/api/lab/datasets/import", body={"dataset_id": dataset_id, "content": content, "format": fmt, "name": name}),
            indent=2,
        )
    if act == "export":
        return json.dumps(await _lab_req("GET", f"/api/lab/datasets/{dataset_id}/export", params={"format": fmt}), indent=2)
    if act == "delete":
        return json.dumps(await _lab_req("DELETE", f"/api/lab/datasets/{dataset_id}"), indent=2)
    return json.dumps({"success": False, "error": f"Unknown dataset action: {action}"})


@mcp_app.tool()
async def lab_test_suite_run(
    action: str = "run",
    suite_id: str = "",
    mode: str = "current",
    content: str = "",
    fmt: str = "csv",
) -> str:
    """Manage or run TeleLab verification test suites (`list`, `get`, `import`, `run`, `delete`)."""
    act = (action or "run").strip().lower()
    if act == "list":
        return json.dumps(await _lab_req("GET", "/api/lab/tests"), indent=2)
    if act == "get":
        return json.dumps(await _lab_req("GET", f"/api/lab/tests/{suite_id}"), indent=2)
    if act == "import":
        return json.dumps(
            await _lab_req("POST", "/api/lab/tests/import", body={"suite_id": suite_id, "content": content, "format": fmt}),
            indent=2,
        )
    if act == "run":
        return json.dumps(await _lab_req("POST", "/api/lab/tests/run", body={"suite_id": suite_id, "mode": mode}), indent=2)
    if act == "delete":
        return json.dumps(await _lab_req("DELETE", f"/api/lab/tests/{suite_id}"), indent=2)
    return json.dumps({"success": False, "error": f"Unknown test suite action: {action}"})


@mcp_app.tool()
async def lab_stack_manage(
    action: str = "list",
    stack_id: str = "",
    model: str = "",
    adapters: Optional[list[Any]] = None,
    control_vectors: Optional[list[Any]] = None,
    path_override: str = "",
    layer_drop_range: str = "",
    description: str = "",
) -> str:
    """List, preview, save, delete, or enable TeleLab Stacks (`adapters`, `control_vectors`, `path_override`, `layer_drop_range`)."""
    act = (action or "list").strip().lower()
    if act == "list":
        return json.dumps(await _lab_req("GET", "/api/lab/stacks"), indent=2)
    if act == "preview":
        return json.dumps(await _lab_req("GET", f"/api/lab/stacks/{stack_id}/preview", params={"model": model} if model else None), indent=2)
    if act == "save":
        return json.dumps(
            await _lab_req("POST", "/api/lab/stacks", body={
                "stack_id": stack_id,
                "model": model,
                "adapters": adapters or [],
                "control_vectors": control_vectors or [],
                "path_override": path_override,
                "layer_drop_range": layer_drop_range,
                "description": description,
            }),
            indent=2,
        )
    if act == "assign":
        return json.dumps(await _lab_req("POST", "/api/lab/stacks/assign", body={"model": model, "telelab_stack": stack_id}), indent=2)
    if act == "delete":
        return json.dumps(await _lab_req("DELETE", f"/api/lab/stacks/{stack_id}"), indent=2)
    return json.dumps({"success": False, "error": f"Unknown stack action: {action}"})
