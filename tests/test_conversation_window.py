"""The CLIs Telecode starts against the local proxy are told the server's per-conversation room, so they compact
before it runs out (2026-12-17: Claude Code assumed 1M for its model name and never compacted)."""
import llamacpp.config as llama_cfg
from services.engine.adapters import claude, codex


def _models(monkeypatch, m):
    monkeypatch.setattr(llama_cfg, "default_model", lambda: "big")
    monkeypatch.setattr(llama_cfg, "resolve_model", lambda n: "big")
    monkeypatch.setattr(llama_cfg, "model_cfg", lambda n: m)
    monkeypatch.setattr(llama_cfg, "effective_ctx_size", lambda n: int(m.get("ctx_size") or 0))


def test_window_is_context_split_over_slots(monkeypatch):
    _models(monkeypatch, {"ctx_size": 1000000, "parallel": 5})
    assert llama_cfg.conversation_window() == 200000


def test_explicit_conversation_ctx_wins(monkeypatch):
    _models(monkeypatch, {"ctx_size": 1000000, "parallel": 5, "conversation_ctx": 150000})
    assert llama_cfg.conversation_window("anything") == 150000


def test_single_slot_and_unknown(monkeypatch):
    _models(monkeypatch, {"ctx_size": 65536})
    assert llama_cfg.conversation_window() == 65536
    _models(monkeypatch, {})
    assert llama_cfg.conversation_window() == 0


def test_codex_gets_window_and_compact_limit():
    args = codex.local_provider_overrides(1235, 200000)
    assert "model_context_window=200000" in args
    assert "model_auto_compact_token_limit=180000" in args
    assert not any("model_context_window" in a for a in codex.local_provider_overrides(1235))


def test_claude_env_sets_window_unless_already_set():
    assert claude.local_env("m", 1235, 8000, base={}, window=200000)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert claude.local_env("m", 1235, 8000, base={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "90000"},
                            window=200000)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "90000"
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in claude.local_env("m", 1235, 8000, base={})


def test_terminal_tool_pointed_at_proxy_gets_window(monkeypatch):
    import config
    monkeypatch.setattr(config, "proxy_port", lambda: 1235)
    monkeypatch.setattr(llama_cfg, "conversation_window", lambda n="": 200000)
    monkeypatch.setattr(config, "tool_cfg", lambda k: {"env": {
        "local": {"ANTHROPIC_BASE_URL": "http://localhost:1235", "ANTHROPIC_MODEL": "x"},
        "cloud": {"ANTHROPIC_BASE_URL": "", "ANTHROPIC_API_KEY": "k"},
        "own": {"ANTHROPIC_BASE_URL": "http://localhost:1235", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "50000"},
    }[k]})
    assert config.tool_env("local")["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in config.tool_env("cloud")
    assert config.tool_env("own")["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "50000"


def test_agy_env_sets_compact_override_unless_already_set(tmp_path):
    from services.engine.adapters import antigravity
    env = antigravity.local_env(1235, tmp_path, base={}, window=60000)
    assert env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "54000"
    env = antigravity.local_env(1235, tmp_path, base={"AGY_CLI_AUTO_COMPACT_OVERRIDE": "80%"}, window=60000)
    assert env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] == "80%"
    assert "AGY_CLI_AUTO_COMPACT_OVERRIDE" not in antigravity.local_env(1235, tmp_path, base={})
