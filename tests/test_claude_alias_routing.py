"""Agent-roster strip toggle + claude-* names routed to the loaded model."""
import asyncio

from proxy import server
from proxy import config as proxy_config
from proxy.tool_registry import strip_turn_context

ROSTER = ("Available agent types for the Agent tool:\n"
          "- general-purpose: does things\n"
          "</system-reminder>")


def test_roster_stripped_by_default():
    assert "Available agent types" not in strip_turn_context(ROSTER)


def test_roster_kept_when_toggled_off():
    assert "general-purpose" in strip_turn_context(ROSTER, agents=False)


def _patch(monkeypatch, *, loaded="qwen-a", on=True, registered=("qwen-a", "qwen-b")):
    async def _loaded():
        return loaded
    monkeypatch.setattr(server, "_loaded_model", _loaded)
    monkeypatch.setattr(proxy_config, "claude_alias_to_loaded", lambda: on)
    monkeypatch.setattr(server.llama_cfg, "models",
                        lambda: {k: {} for k in registered})


def test_claude_alias_goes_to_loaded(monkeypatch):
    _patch(monkeypatch)
    for name in ("claude-haiku-4-5-20251001", "claude-sonnet-5", "Claude-opus-5-5"):
        assert asyncio.run(server._claude_alias_to_loaded(name)) == "qwen-a"


def test_non_claude_and_registered_names_untouched(monkeypatch):
    _patch(monkeypatch)
    assert asyncio.run(server._claude_alias_to_loaded("qwen-b")) == ""
    assert asyncio.run(server._claude_alias_to_loaded("gpt-5")) == ""


def test_setting_off(monkeypatch):
    _patch(monkeypatch, on=False)
    assert asyncio.run(server._claude_alias_to_loaded("claude-sonnet-5")) == ""


def test_nothing_loaded_falls_back(monkeypatch):
    _patch(monkeypatch, loaded="")
    assert asyncio.run(server._claude_alias_to_loaded("claude-sonnet-5")) == ""


def test_strip_turn_context_drops_client_tool_search_notes():
    from proxy.tool_registry import strip_turn_context
    text = ("# Environment\n - Platform: win32\n\n"
            "The following deferred tools are now available via ToolSearch. Their schemas are NOT loaded:\nCronCreate\nLSP\n\n"
            "The following skills are available for use with the Skill tool:\n- init: Initialize\n\n"
            "Today's date is 2026-12-08.\n\n"
            "ToolSearch is no longer available. Tools listed earlier as deferred are declared in full: call them directly.\n")
    out = strip_turn_context(text, agents=True, client_tool_search=True)
    assert "deferred tools are now available" not in out and "CronCreate" not in out
    assert "no longer available" not in out
    assert "# Environment" in out and "skills are available" in out and "Today's date is 2026-12-08." in out
    # off: untouched
    assert "CronCreate" in strip_turn_context(text, agents=True)
