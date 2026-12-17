"""tray/setting_tags.py: every tagged key is a real tray setting, every LOSSY key is marked lossy in the catalogue."""
from __future__ import annotations

import re
from pathlib import Path

from tray import setting_tags as st

ROOT = Path(__file__).resolve().parents[1]


def _tray_source() -> str:
    return "".join((ROOT / "tray" / f).read_text(encoding="utf-8") for f in ("qt_sections.py", "qt_sampling_matrix.py"))


def test_every_tagged_key_is_a_tray_setting():
    src = _tray_source()
    missing = [k for k in st.SETTING_TAGS
               if not re.search(rf'[."]{re.escape(k)}["\.]', src)]
    assert not missing, f"tagged keys with no tray row: {missing}"


def test_lossy_keys_are_lossy_in_catalogue():
    lines = (ROOT / "docs" / "llama-feature-catalog.md").read_text(encoding="utf-8").splitlines()
    for key, tags in st.SETTING_TAGS.items():
        if not any(t is st.LOSSY for t, _ in tags):
            continue
        flag = "--" + key.replace("_", "-")
        rows = [ln for ln in lines if ln.startswith("|") and (f"`{key}`" in ln or key + "`" in ln or flag in ln)]
        assert rows, f"{key}: no catalogue row"
        assert any("lossy" in ln.lower() for ln in rows), f"{key}: catalogue row does not say lossy"


def test_setting_key_and_scope():
    assert st.setting_key(r"llamacpp.models.qwen4\.35b.moe_threshold") == "moe_threshold"
    assert st.setting_key("llamacpp.inference.thinking_budget.enabled") == "thinking_budget"
    assert st.is_lossy(r"llamacpp.models.a\.b.moe_hybrid_cache_bias")
    assert not st.is_lossy("llamacpp.models.m.moe_hybrid_mib")
    assert st.tags_for("cache_ram")                       # bare key (cache matrix)
    assert st.tags_for("proxy.ctx_size") == ()            # only llama.cpp settings carry badges
    assert st.tags_for("llamacpp.models.m.temperature") == ()
