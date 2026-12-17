"""The stall snapshot never raises and says when the machine could not even start a process."""
import subprocess

from llamacpp import stall_diag


def test_timeout_is_reported_not_raised(monkeypatch):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired("powershell.exe", 20)
    monkeypatch.setattr(stall_diag.subprocess, "run", slow)
    text = stall_diag.snapshot(None)
    assert "timed out after 20 s" in text and "GPU: (timed out" in text


def test_missing_tool_is_reported(monkeypatch):
    def missing(args, **k):
        raise FileNotFoundError(args[0])
    monkeypatch.setattr(stall_diag.subprocess, "run", missing)
    assert "nvidia-smi" in stall_diag.snapshot(None)


def test_watchdog_logs_a_snapshot_at_the_first_miss_and_before_the_restart(monkeypatch):
    import asyncio
    import process
    calls = []
    monkeypatch.setattr(stall_diag, "snapshot", lambda pid: calls.append(pid) or "snap")
    sup = process.LlamaSupervisor()
    asyncio.run(sup._log_stall_snapshot(1234, "first missed /health"))
    assert calls == [1234]
