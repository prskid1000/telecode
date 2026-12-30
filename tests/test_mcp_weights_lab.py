from __future__ import annotations

import json
import pytest

from mcp_server.tools import weights_lab


@pytest.mark.asyncio
async def test_mcp_weights_probe_requires_hypothesis_and_rolls_back(monkeypatch):
    # Reject missing/short hypothesis
    res = json.loads(await weights_lab.weights_probe_edit(
        tensor="blk.0.ffn_down.weight", op="scale", value=0.5, hypothesis="no", prediction="ok"
    ))
    assert res["success"] is False

    calls = []

    async def fake_req(method: str, path: str, *, body=None, params=None):
        calls.append((method, path, body, params))
        if path == "/api/lab/weights/edit":
            raise RuntimeError("boom during edit")
        return {"ok": True}

    monkeypatch.setattr(weights_lab, "_lab_req", fake_req)

    # Even if /edit raises, finally MUST call /restore when keep_after_probe=False!
    with pytest.raises(RuntimeError, match="boom during edit"):
        await weights_lab.weights_probe_edit(
            tensor="blk.0.ffn_down.weight",
            op="scale",
            value=0.9,
            hypothesis="Scaling blk.0 outlier preserves accuracy",
            prediction="Accuracy remains unchanged within noise",
            keep_after_probe=False,
        )
    assert any(p == "/api/lab/weights/restore" for _, p, _, _ in calls)

    # Disabled config blocks mutation
    import config
    monkeypatch.setattr(config, "get_nested", lambda path, default=None: False if path == "mcp_server.allow_live_weight_edits" else default)
    blocked = json.loads(await weights_lab.weights_probe_edit(
        tensor="blk.0.ffn_down.weight",
        op="scale",
        value=0.9,
        hypothesis="Scaling blk.0 outlier preserves accuracy",
        prediction="Accuracy remains unchanged",
    ))
    assert blocked["success"] is False


@pytest.mark.asyncio
async def test_mcp_weights_ablate_direction_hypothesis_and_rollback(monkeypatch):
    bad = json.loads(await weights_lab.weights_ablate_direction(
        hypothesis="short", prediction="ok"
    ))
    assert bad["success"] is False

    calls = []

    async def fake_req(method: str, path: str, *, body=None, params=None):
        calls.append((method, path, body))
        if path == "/api/lab/weights/ablate-pipeline":
            return {"chosen_layer": 3, "ablation": {"tensors_edited": 2}}
        return {"ok": True}

    monkeypatch.setattr(weights_lab, "_lab_req", fake_req)
    out = json.loads(await weights_lab.weights_ablate_direction(
        hypothesis="Orthogonalizing refusal direction removes stock refusals",
        prediction="Refusal probes drop while coding accuracy holds",
        preset="refusal_direction",
        keep_after_probe=False,
    ))
    assert out["rolled_back"] is True
    assert out["result"]["chosen_layer"] == 3
    assert any(p == "/api/lab/weights/restore" for _, p, _ in calls)
