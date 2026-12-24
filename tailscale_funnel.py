"""Tailscale Funnel: a public HTTPS address for the proxy (and the MCP server when it is on).

Off unless `proxy.tailscale_funnel` is true: the proxy has no login, so whoever finds the address can use the models and
the whole /api surface (agents, tasks, files). `tailscale funnel --bg` lives in the Tailscale service and outlasts
Telecode, so it is turned off explicitly: when the setting goes off, when Telecode quits, and at a start with the
setting off (left over from a crash or an older version). Every call blocks on the CLI: never on the Qt thread.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys

import config

log = logging.getLogger("telecode.funnel")


def enabled() -> bool:
    return config.get_nested("proxy.tailscale_funnel", False) is True


def _run(*args: str, timeout: float = 10.0) -> subprocess.CompletedProcess:
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
    return subprocess.run(["tailscale", *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **kw)


def _routes() -> list[tuple[int, int, str]]:
    """(public https port, local port, label); at the root, so paths like /v1/messages arrive unchanged."""
    out = []
    if config.get_nested("proxy.enabled", False):
        out.append((443, int(config.get_nested("proxy.port", 1235)), "proxy"))
    if config.get_nested("mcp_server.enabled", False):
        out.append((8443, int(config.get_nested("mcp_server.port", 1236)), "mcp"))
    return out


def start() -> None:
    if not shutil.which("tailscale"):
        log.warning("Tailscale not found on PATH: no public HTTPS address")
        return
    for https_port, local_port, label in _routes():
        try:
            r = _run("funnel", "--bg", "--https", str(https_port), str(local_port))
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("Tailscale Funnel (%s) not started: %s", label, exc)
            continue
        if r.returncode == 0:
            log.warning("Tailscale Funnel on: the %s (port %d) is reachable from the internet, without a login", label, local_port)
        else:
            log.warning("Tailscale Funnel (%s) not started: %s", label, (r.stderr or r.stdout).strip()[:300])


def public_ports() -> list[int]:
    """The public https ports that lead to our proxy or MCP server now. A funnel to anything else is not ours."""
    ours = {int(config.get_nested("proxy.port", 1235)), int(config.get_nested("mcp_server.port", 1236))}
    conf = json.loads(_run("serve", "status", "--json").stdout or "{}") or {}
    found = []
    for host, on in (conf.get("AllowFunnel") or {}).items():
        handlers = ((conf.get("Web") or {}).get(host) or {}).get("Handlers") or {}
        targets = {str(h.get("Proxy") or "").rstrip("/").rsplit(":", 1)[-1] for h in handlers.values()}
        if on and targets & {str(p) for p in ours}:
            found.append(int(host.rsplit(":", 1)[-1]))
    return found


def stop() -> None:
    if not shutil.which("tailscale"):
        return
    try:
        for port in public_ports():
            r = _run("funnel", f"--https={port}", "off")
            if r.returncode == 0:
                log.info("Tailscale Funnel off (https %d)", port)
            else:
                log.error("Tailscale Funnel on https %d could not be turned off: %s", port, (r.stderr or r.stdout).strip()[:300])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.error("Tailscale Funnel state unknown, it may still be on: %s", exc)


def apply() -> None:
    """Make the funnel match the setting."""
    start() if enabled() else stop()
