"""The public address is opt-in, and turned off when it is a leftover."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import tailscale_funnel as tf


@pytest.fixture
def cli(monkeypatch):
    t = SimpleNamespace(calls=[], settings={"proxy.enabled": True, "proxy.port": 1235}, serve={})
    monkeypatch.setattr(tf.config, "get_nested", lambda k, d=None: t.settings.get(k, d))
    monkeypatch.setattr(tf.shutil, "which", lambda _n: "tailscale")

    def run(*args, timeout=10.0):
        t.calls.append(args)
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(t.serve) if args[0] == "serve" else "")
    monkeypatch.setattr(tf, "_run", run)
    return t


def _funnel(port, target, on=True):
    host = f"pc.example.ts.net:{port}"
    return {"AllowFunnel": {host: on}, "Web": {host: {"Handlers": {"/": {"Proxy": target}}}}}


def test_nothing_is_public_unless_asked_for(cli):
    tf.apply()
    assert cli.calls == [("serve", "status", "--json")]
    cli.settings["proxy.tailscale_funnel"] = "yes"            # only a real true
    assert not tf.enabled()


def test_a_leftover_funnel_to_the_proxy_is_turned_off(cli):
    cli.serve = _funnel(443, "http://127.0.0.1:1235")
    tf.apply()
    assert cli.calls[-1] == ("funnel", "--https=443", "off")


@pytest.mark.parametrize("serve", [_funnel(443, "http://127.0.0.1:9000"), _funnel(443, "http://127.0.0.1:1235", on=False), None])
def test_other_funnels_and_private_shares_are_left_alone(cli, serve):
    cli.serve = serve
    tf.apply()
    assert not any(c[0] == "funnel" for c in cli.calls)


def test_on_starts_the_proxy_and_mcp_only_when_they_run(cli):
    cli.settings["proxy.tailscale_funnel"] = True
    tf.apply()
    assert cli.calls == [("funnel", "--bg", "--https", "443", "1235")]
