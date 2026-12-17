"""What the machine was doing when llama-server stopped answering: one log block, never raises.

2026-12-17: /health went quiet for 41 s while the whole machine stalled (the tray's Qt thread blocked 6-11 s,
`tasklist` later hung for minutes) and nothing said why. The watchdog now logs this snapshot at the first missed
/health and again before it restarts the server, so the next stall explains itself: RAM and commit (paging?), the
server's own memory and page faults, the busiest processes, disk and GPU.

Blocking (a PowerShell and an nvidia-smi call, each with a timeout): call it from an executor. A snapshot that times
out is itself a finding (the machine could not start a process), so that is logged too.
"""
from __future__ import annotations

import subprocess
import sys
from typing import Optional

from llamacpp import ram

_PS = r"""
$ErrorActionPreference = 'SilentlyContinue'
$c = Get-Counter -SampleInterval 1 -MaxSamples 1 -Counter @(
  '\Memory\Pages/sec', '\Memory\Page Faults/sec', '\Memory\Committed Bytes', '\Memory\Commit Limit',
  '\Processor(_Total)\% Processor Time', '\PhysicalDisk(_Total)\% Idle Time', '\PhysicalDisk(_Total)\Avg. Disk Queue Length')
foreach ($s in $c.CounterSamples) { '{0} = {1:N0}' -f ($s.Path -replace '^\\\\[^\\]+\\',''), $s.CookedValue }
$p = Get-Process
'top memory (working set MiB / private MiB):'
$p | Sort-Object WorkingSet64 -Descending | Select-Object -First 6 | ForEach-Object {
  '  {0} {1}: {2:N0} / {3:N0}' -f $_.ProcessName, $_.Id, ($_.WorkingSet64/1MB), ($_.PrivateMemorySize64/1MB) }
'top CPU seconds so far:'
$p | Sort-Object CPU -Descending | Select-Object -First 6 | ForEach-Object {
  '  {0} {1}: {2:N0} s' -f $_.ProcessName, $_.Id, $_.CPU }
"""


def _run(args: list[str], timeout: float) -> str:
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.strip()
    except subprocess.TimeoutExpired:
        return f"(timed out after {timeout:.0f} s: the machine could not run {args[0]} in time)"
    except OSError as exc:
        return f"({args[0]}: {exc})"


def _memory_line(pid: Optional[int]) -> str:
    parts = []
    st = ram.memory_status()
    if st:
        parts.append(f"RAM available {st['avail_mib']:,} of {st['total_mib']:,} MiB, load {st['load']} %, "
                     f"commit {st['commit_used_mib']:,} of {st['commit_limit_mib']:,} MiB")
    if pid:
        pm = ram.process_counters(pid)
        if pm:
            parts.append(f"llama-server {pid}: working set {pm['ws_mib']:,} MiB, private {pm['private_mib']:,} MiB, "
                         f"page faults {pm['faults']:,}")
    return "; ".join(parts) or "(memory unreadable)"


def snapshot(pid: Optional[int]) -> str:
    """A multi-line description of the machine now. Windows gives the full picture; elsewhere the memory line."""
    lines = [_memory_line(pid)]
    if sys.platform == "win32":
        lines.append(_run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _PS], 20.0))
    lines.append("GPU: " + _run(["nvidia-smi", "--query-gpu=memory.used,utilization.gpu,power.draw,clocks.sm,"
                                 "clocks_throttle_reasons.active", "--format=csv,noheader"], 10.0))
    return "\n".join(x for x in lines if x)
