"""TeleDesign canvas: several documents per project, the JSON mirror, script-node files, and the
host half of theme axes / slots / shader + mesh fills (patches/open-pencil/0013-0018).

The editor half is tested in open-pencil's own suite (tests/engine/app/telecode/*) and end to end
against the real editor in headless Edge (see the report); here the Python half runs against a
temporary settings dir. Nothing touches the real data/ or settings, no CLI turn, no local model.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import pytest

import config

REPO = Path(__file__).resolve().parents[1]
FIG = b"PK\x03\x04" + b"\x00" * 64          # store.save_canvas only checks the ZIP magic


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def td(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_settings_dir", lambda: tmp_path)
    overrides = {
        "design.preview_port": _free_port(),
        "proxy.port": _free_port(),
        "design.editor.disabled_tools": [],
        "design.editor.allow_eval": False,
    }
    orig = config.get_nested

    def get_nested(path, default=None):
        return overrides[path] if path in overrides else orig(path, default)
    monkeypatch.setattr(config, "get_nested", get_nested)
    from services.design import editor_bridge, store
    monkeypatch.setattr(editor_bridge, "open_doc", lambda pid: None)
    return store


def _project(store, title="Docs"):
    rec = store.create_project({"title": title})
    return rec["id"], store.project_dir(rec["id"])


def _run_app(coro_fn):
    # on the configured port: writes from a page of any other origin are refused
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from proxy import api_design, api_design_editor

    async def main():
        app = web.Application()
        api_design.register_routes(app)
        api_design_editor.register_routes(app)
        async with TestClient(TestServer(app, port=config.get_nested("proxy.port"))) as client:
            return await coro_fn(client)
    return asyncio.run(main())


# ── store: documents ─────────────────────────────────────────────────────

def test_new_project_has_one_default_document(td):
    pid, d = _project(td)
    listing = td.list_docs(pid)
    assert listing["default"] == "main"
    assert [(x["id"], x["default"], x["has_canvas"], x["mirror"]) for x in listing["docs"]] == [
        ("main", True, False, None)]
    assert td.get_canvas(pid) is None
    assert not td.has_canvas(d)


def test_legacy_doc_fig_moves_to_docs_main(td):
    pid, d = _project(td)
    (d / "doc.fig").write_bytes(FIG)
    assert td.has_canvas(d)                         # legacy layout still counts before migration
    listing = td.list_docs(pid)
    assert not (d / "doc.fig").exists()
    assert (d / "docs" / "main.fig").read_bytes() == FIG
    assert listing["default"] == "main" and listing["docs"][0]["has_canvas"] is True
    idx = json.loads((d / "docs" / "canvases.json").read_text(encoding="utf-8"))
    assert idx["default"] == "main" and [x["id"] for x in idx["docs"]] == ["main"]
    assert td.get_canvas(pid) == FIG and td.get_canvas(pid, "main") == FIG
    # A restored doc.fig (an old version) is migrated again, onto the default document.
    (d / "doc.fig").write_bytes(FIG + b"v2")
    td.list_docs(pid)
    assert (d / "docs" / "main.fig").read_bytes() == FIG + b"v2" and not (d / "doc.fig").exists()


def test_orphan_fig_without_index_entry_is_adopted(td):
    pid, d = _project(td)
    assert td.save_canvas(pid, FIG)                            # writes docs/main.fig and the index
    (d / "docs" / "wire-frames.fig").write_bytes(FIG)
    ids = [x["id"] for x in td.list_docs(pid)["docs"]]
    assert ids == ["main", "wire-frames"]
    (d / "docs" / "Bad Name.fig").write_bytes(FIG)             # not a valid id: ignored
    assert [x["id"] for x in td.list_docs(pid)["docs"]] == ["main", "wire-frames"]


def test_create_copy_rename_default_delete(td):
    pid, d = _project(td)
    assert td.save_canvas(pid, FIG)                            # default document
    a = td.create_doc(pid, "  Wire   frames ")
    assert a["id"] == "wire-frames" and a["name"] == "Wire frames" and a["has_canvas"] is False
    b = td.create_doc(pid, "Wire frames", copy_from="main")
    assert b["id"] == "wire-frames-2" and b["has_canvas"] is True
    assert (d / "docs" / "wire-frames-2.fig").read_bytes() == FIG
    assert td.create_doc(pid, "x", copy_from="nope") is None
    assert td.update_doc(pid, "wire-frames", {"name": "Wires", "default": True})["default"] is True
    assert td.list_docs(pid)["default"] == "wire-frames"
    assert td.get_canvas(pid) is None                         # the new default has no canvas yet
    assert td.save_canvas(pid, FIG + b"w")                     # writes the default: wire-frames
    assert td.get_canvas(pid, "wire-frames") == FIG + b"w" and td.get_canvas(pid, "main") == FIG
    assert td.update_doc(pid, "nope", {"name": "x"}) is None
    td.save_canvas_mirror(pid, "wire-frames", b'{"a": 1}')
    listing = td.delete_doc(pid, "wire-frames")
    assert [x["id"] for x in listing["docs"]] == ["main", "wire-frames-2"]
    assert listing["default"] == "main"                       # the deleted default moves on
    assert not (d / "docs" / "wire-frames.fig").exists() and not (d / "docs" / "wire-frames.fig.json").exists()
    assert td.delete_doc(pid, "wire-frames-2")
    assert td.delete_doc(pid, "main") is None                 # never the last one


def test_save_canvas_validates(td):
    pid, _ = _project(td)
    assert not td.save_canvas(pid, b"not a zip")
    assert not td.save_canvas(pid, FIG, "nope")               # unknown document
    assert not td.save_canvas(pid, FIG, "../x")
    assert td.get_canvas(pid, "../x") is None
    assert not td.save_canvas("0" * 32, FIG)


def test_doc_limit(td, monkeypatch):
    pid, _ = _project(td)
    monkeypatch.setattr(td, "MAX_DOCS", 3)
    assert td.create_doc(pid, "a") and td.create_doc(pid, "b")
    assert td.create_doc(pid, "c") is None


def test_canvas_paths_and_helpers(td):
    assert td.is_canvas_path("doc.fig") and td.is_canvas_path("docs/main.fig")
    assert not td.is_canvas_path("docs/sub/x.fig") and not td.is_canvas_path("docs/main.fig.json")
    assert not td.is_canvas_path("other/main.fig")
    assert td.valid_doc_id("main") and td.valid_doc_id("a-1") and not td.valid_doc_id("-a")
    assert not td.valid_doc_id("A") and not td.valid_doc_id("x" * 41) and not td.valid_doc_id(None)
    assert td.canvas_rel("main") == "docs/main.fig"


# ── store: JSON mirror ───────────────────────────────────────────────────

def test_mirror_is_canonical_and_idempotent(td):
    pid, d = _project(td)
    rel = td.save_canvas_mirror(pid, None, json.dumps({"b": [1, {"z": 1, "a": 2}], "a": "é"}).encode())
    assert rel == "docs/main.fig.json"
    text = (d / rel).read_text(encoding="utf-8")
    assert text == td.canonical_json({"a": "é", "b": [1, {"a": 2, "z": 1}]})
    assert text.index('"a"') < text.index('"b"') and text.endswith("}\n") and "\r" not in text
    mtime = (d / rel).stat().st_mtime_ns
    assert td.save_canvas_mirror(pid, "main", json.dumps({"a": "é", "b": [1, {"a": 2, "z": 1}]}).encode()) == rel
    assert (d / rel).stat().st_mtime_ns == mtime               # same content: not rewritten
    assert td.get_canvas_mirror(pid) == text
    assert td.save_canvas_mirror(pid, None, b"[1, 2]") is None      # not an object
    assert td.save_canvas_mirror(pid, None, b"{nope") is None
    assert td.save_canvas_mirror(pid, "nope", b"{}") is None
    assert td.list_docs(pid)["docs"][0]["mirror"] == rel


# ── canvas files are written by their own routes only ────────────────────

def test_generic_file_writes_cannot_touch_canvas_documents(td):
    from services.design import files as dfiles
    for rel in ("doc.fig", "docs/main.fig", "docs/main.fig.json", "docs/canvases.json"):
        assert not dfiles.writable(rel), rel
    assert dfiles.writable("docs/notes.md") and dfiles.writable("scripts/bars.js")
    pid, d = _project(td)
    assert not dfiles.write_file(pid, "docs/main.fig", FIG)
    assert not (d / "docs" / "main.fig").exists()


def test_share_snapshots_leave_canvas_documents_out(td):
    from services.design import share
    for rel in ("doc.fig", "docs/main.fig", "docs/wires.fig.json", "docs/canvases.json", "boards.json"):
        assert share._excluded(rel), rel
    assert not share._excluded("docs/notes.md") and not share._excluded("index.html")


def test_prompt_canvas_summary_names_documents(td):
    from services.design import prompt_builder
    pid, d = _project(td)
    assert "docs/*.fig" not in prompt_builder.canvas_summary(d)
    td.save_canvas(pid, FIG)
    assert "telecode_doc_list" in prompt_builder.canvas_summary(d)


# ── REST ─────────────────────────────────────────────────────────────────

def test_docs_routes(td, monkeypatch):
    pid, d = _project(td)
    from services.design import editor_bridge
    base = f"/api/design/projects/{pid}/docs"

    async def go(c):
        r = await (await c.get(base)).json()
        assert r["default"] == "main" and r["open"] is None and len(r["docs"]) == 1
        r = await c.post(base, json={"name": "Wireframes"})
        assert r.status == 200 and (await r.json())["doc"]["id"] == "wireframes"
        assert (await c.post(base, json={"copy_from": "../x"})).status == 400
        assert (await c.post(base, json={"copy_from": "nope"})).status == 400
        r = await (await c.patch(base + "/wireframes", json={"name": "Wires", "default": True})).json()
        assert r["doc"]["name"] == "Wires" and r["doc"]["default"] is True
        assert (await c.patch(base + "/nope", json={"name": "x"})).status == 404

        # .fig bytes: octet-stream only (not CORS-simple), ZIP magic, known document.
        assert (await c.put(base + "/wireframes/canvas", data=FIG,
                            headers={"Content-Type": "text/plain"})).status == 415
        assert (await c.put(base + "/wireframes/canvas", data=b"junk",
                            headers={"Content-Type": "application/octet-stream"})).status == 400
        assert (await c.put(base + "/nope/canvas", data=FIG,
                            headers={"Content-Type": "application/octet-stream"})).status == 400
        assert (await c.get(base + "/wireframes/canvas")).status == 404
        assert (await c.put(base + "/wireframes/canvas", data=FIG,
                            headers={"Content-Type": "application/octet-stream"})).status == 200
        r = await c.get(base + "/wireframes/canvas")
        assert r.status == 200 and await r.read() == FIG
        r = await c.get(f"/api/design/projects/{pid}/canvas")        # legacy route = the default document
        assert r.status == 200 and await r.read() == FIG
        assert (await c.get(base + "/main/canvas")).status == 404       # main was never saved

        # Mirror: JSON object only, canonical on disk, readable back.
        assert (await c.put(base + "/wireframes/canvas.json", data=b"[1]",
                            headers={"Content-Type": "application/json"})).status == 400
        assert (await c.put(base + "/wireframes/canvas.json", data=b'{"b":1,"a":2}',
                            headers={"Content-Type": "text/plain"})).status == 415
        r = await (await c.put(base + "/wireframes/canvas.json", data=b'{"b":1,"a":2}',
                               headers={"Content-Type": "application/json"})).json()
        assert r["path"] == "docs/wireframes.fig.json"
        r = await c.get(base + "/wireframes/canvas.json")
        assert r.status == 200 and (await r.text()).startswith('{\n "a": 2')
        assert (await c.get(base + "/main/canvas.json")).status == 404

        # Editor status: the document asked about, and the one actually open.
        st = (await (await c.get(f"/api/design/projects/{pid}/editor?doc=wireframes")).json())["editor"]
        assert st["doc_id"] == "wireframes" and st["has_canvas"] is True and st["open_doc"] is None
        assert (await c.get(f"/api/design/projects/{pid}/editor?doc=nope")).status == 404

        # Delete: never the open document, never the last one.
        monkeypatch.setattr(editor_bridge, "open_doc", lambda p: "main")
        assert (await c.delete(base + "/main")).status == 409
        monkeypatch.setattr(editor_bridge, "open_doc", lambda p: None)
        r = await (await c.delete(base + "/main")).json()
        assert [x["id"] for x in r["docs"]] == ["wireframes"]
        assert (await c.delete(base + "/wireframes")).status == 400
    _run_app(go)
    assert (d / "docs" / "wireframes.fig").read_bytes() == FIG


def test_script_files_route(td):
    pid, d = _project(td)
    (d / "scripts").mkdir()
    (d / "scripts" / "bars.js").write_text("// @input n: number = 3\nreturn []\n", encoding="utf-8")
    base = f"/api/design/projects/{pid}/editor/scripts"

    async def go(c):
        assert (await c.get(base)).status == 400
        r = await (await c.get(base + "?path=scripts/bars.js&path=missing.js&path=../x.js&path=notes.md&text=1")).json()
        f = r["files"]
        assert f["scripts/bars.js"]["exists"] and f["scripts/bars.js"]["text"].startswith("// @input")
        assert len(f["scripts/bars.js"]["sha256"]) == 64
        assert f["missing.js"]["exists"] is False
        assert f["../x.js"]["error"] and f["notes.md"]["error"]
        r = await (await c.get(base + "?path=scripts/bars.js")).json()
        assert "text" not in r["files"]["scripts/bars.js"]
        assert (await c.get(f"/api/design/projects/{'0' * 32}/editor/scripts?path=a.js")).status == 404
    _run_app(go)


def test_local_doc_tools_through_editor_call(td):
    """telecode_doc_list / telecode_doc_create are answered by the proxy (no page needed)."""
    pid, _ = _project(td)

    async def go(c):
        url = f"/api/design/projects/{pid}/editor/call"
        r = await (await c.post(url, json={"tool": "telecode_doc_list"})).json()
        assert r["ok"] and r["result"]["default"] == "main" and r["result"]["open"] is None
        r = await (await c.post(url, json={"tool": "telecode_doc_create", "args": {"name": "Flows"}})).json()
        assert r["ok"] and r["result"]["doc"]["id"] == "flows"
        r = await c.post(url, json={"tool": "telecode_doc_create", "args": {"copy_from": "../etc"}})
        assert r.status == 400
        r = await c.post(url, json={"tool": "telecode_doc_open", "args": {"doc": "nope"}})
        assert r.status == 400 and "Unknown document" in (await r.json())["error"]
    _run_app(go)
    assert [x["id"] for x in td.list_docs(pid)["docs"]] == ["main", "flows"]


def test_open_document_waits_for_the_page_to_come_back(td, monkeypatch):
    from services.design import editor_bridge as eb
    pid, _ = _project(td)
    td.create_doc(pid, "Flows")
    monkeypatch.setattr(eb, "open_doc", lambda p: eb._pages[p].doc if p in eb._pages else None)
    sent = []

    class WS:
        closed = False

    async def fake_request(p, command, args, timeout=None):
        sent.append((command, dict(args)))
        # The page acknowledges and reloads on the other document: a new registration.
        async def reload():
            await asyncio.sleep(0.05)
            eb._pages[p] = eb._Page(WS(), p, "test", args["doc"])
        asyncio.ensure_future(reload())
        return {"ok": True}
    monkeypatch.setattr(eb, "request", fake_request)
    monkeypatch.setattr(eb, "_publish_docs", lambda *a, **k: None)
    eb._pages[pid] = eb._Page(WS(), pid, "test", "main")
    try:
        r = asyncio.run(eb.open_document(pid, "flows", timeout=5))
        assert r["result"] == {"open": "flows", "switched": True}
        assert sent == [("telecode_doc_open", {"doc": "flows"})]
        assert asyncio.run(eb.open_document(pid, "flows"))["result"]["switched"] is False
        with pytest.raises(eb.EditorBridgeError):
            asyncio.run(eb.open_document(pid, "nope"))
    finally:
        eb._pages.pop(pid, None)


def test_layer_issues_name_the_open_document():
    from services.design import editor_bridge as eb
    f = {"category": "parent-overflow", "severity": "critical", "nodeA": {"id": "1:2"}, "nodeB": {}}
    assert eb.layer_issue({"name": "P"}, f, "docs/flows.fig")["file"] == "docs/flows.fig"


# ── editor build: descriptors, patches, prompts, shell ───────────────────

NEW_TOOLS = {
    "telecode_doc_list": "local", "telecode_doc_create": "local", "telecode_doc_open": "telecode_doc_open",
    "telecode_script_create": None, "telecode_script_set": None, "telecode_script_run": None,
    "telecode_script_list": None, "telecode_script_convert": None,
    "telecode_theme_get": None, "telecode_theme_set": None, "telecode_theme_active": None,
    "telecode_slot_create": None, "telecode_slot_list": None, "telecode_slot_fill": None, "telecode_slot_reset": None,
    "telecode_slot_suggest": None, "telecode_slot_prefer": None, "telecode_slot_remove": None,
    "telecode_fill_set": None, "telecode_fill_list": None, "telecode_fill_remove": None, "telecode_fill_presets": None,
    "telecode_fill_uniforms": None, "telecode_fill_mesh_edit": None,
}


def test_editor_tools_json_carries_the_canvas_feature_tools():
    data = json.loads((REPO / "services" / "design" / "editor_tools.json").read_text(encoding="utf-8"))
    by = {t["name"]: t for t in data["tools"]}
    for name, command in NEW_TOOLS.items():
        assert name in by, name
        assert by[name]["command"] == (command or name), name
    assert by["telecode_fill_set"]["input_schema"]["required"] == ["node_id", "kind"]
    assert set(by["telecode_slot_fill"]["input_schema"]["properties"]) >= {"instance_id", "slot", "jsx", "node_ids", "component_id"}
    assert by["telecode_theme_set"]["effect"] == "write" and by["telecode_theme_get"]["effect"] == "read"
    fill_set = by["telecode_fill_set"]["input_schema"]["properties"]
    assert {"source", "lang", "glsl", "sksl"} <= set(fill_set)
    assert set(by["telecode_fill_mesh_edit"]["input_schema"]["properties"]) >= {"node_id", "index", "phase", "points"}
    assert "preferred" in by["telecode_slot_create"]["input_schema"]["properties"]


def test_patch_series_carries_0013_to_0024():
    names = sorted(p.name for p in (REPO / "patches" / "open-pencil").glob("*.patch"))
    assert [n[:4] for n in names] == [f"{i:04d}" for i in range(1, 25)]
    tail = "\n".join(names[12:])
    for word in ("several-canvas-documents", "JSON-mirror", "script-nodes", "theme-axes", "slots", "mesh-gradient",
                 "shader-fill-inputs-GLSL", "per-instance-slot-content", "slots-edited-in-place", "save-before-leaving"):
        assert word in tail, word
    for p in names[12:]:
        raw = (REPO / "patches" / "open-pencil" / p).read_bytes()
        assert b"\r\n" not in raw, f"{p} has CRLF line endings (git apply needs them byte-exact)"


def test_check_mode_applies_the_series_cumulatively(monkeypatch, tmp_path):
    """--check must apply each patch after checking it: later patches edit files earlier ones add."""
    import tools.build_open_pencil as bop
    p1, p2 = tmp_path / "0001-a.patch", tmp_path / "0002-b.patch"
    p1.write_text("x", encoding="utf-8")
    p2.write_text("y", encoding="utf-8")
    monkeypatch.setattr(bop, "patches", lambda: [p1, p2])
    monkeypatch.setattr(bop, "_which", lambda name: name)
    calls = []

    class Res:
        returncode = 0
        stdout = stderr = ""

    def fake_run(cmd, cwd=None, **kw):
        calls.append(cmd[1:3])
        return Res()
    monkeypatch.setattr(bop, "_run", fake_run)
    info = bop.apply_patches(tmp_path, check_only=True)
    assert all(p["applies"] for p in info)
    assert calls == [["apply", "--check"], ["apply", "--whitespace=nowarn"]] * 2


def test_prompts_document_the_canvas_feature_tools():
    text = (REPO / "services" / "design" / "prompts" / "canvas.md").read_text(encoding="utf-8")
    for name in ("telecode_doc_list", "telecode_doc_create", "telecode_doc_open", "telecode_script_create",
                 "telecode_theme_set", "telecode_slot_create", "telecode_slot_fill", "telecode_fill_set",
                 "telecode_fill_presets"):
        assert name in text, name
    assert "doc.fig" not in text


def test_shell_wires_the_canvas_extras():
    app = REPO / "proxy" / "static" / "design" / "app"
    canvas = (app / "canvas.js").read_text(encoding="utf-8")
    extras = (app / "canvas_extras.js").read_text(encoding="utf-8")
    assert 'from "./canvas_extras.js"' in canvas and "extras.onSelection(selNodes)" in canvas
    for tool in ("telecode_theme_get", "telecode_theme_set", "telecode_theme_active", "telecode_slot_list",
                 "telecode_slot_create", "telecode_slot_fill", "telecode_slot_reset", "telecode_slot_suggest",
                 "telecode_slot_prefer", "telecode_slot_remove", "telecode_fill_set", "telecode_fill_list",
                 "telecode_fill_remove", "telecode_fill_presets", "telecode_fill_uniforms", "telecode_fill_mesh_edit"):
        assert tool in extras, tool
    # Overlays: hatched empty slots, mesh point handles; generated uniform controls.
    for marker in ("td-editor:slots", "td-slot-hatch", "td-mesh-dot", 'type: "range"', 'type: "color"', 'class: "pad"'):
        assert marker in extras, marker
    assert "extras.onMessage(d.type, p)" in canvas
    ws = (app / "workspace.js").read_text(encoding="utf-8")
    assert "isInternal" in ws and "docs/canvases.json" in ws


def test_a_page_with_an_old_canvas_cannot_overwrite_a_restored_one(td):
    pid, d = _project(td)
    url = f"/api/design/projects/{pid}/docs/main/canvas"
    octet = {"Content-Type": "application/octet-stream"}
    from services.design import versions

    async def go(client):
        async def put(data, base=None):
            r = await client.put(url, data=data, headers={**octet, **({"X-Canvas-Base": base} if base else {})})
            return r.status, r.headers.get("X-Canvas-Rev")
        td.list_docs(pid)
        status, first = await put(FIG, "none")
        assert status == 200 and first
        v1, _ = versions.snapshot(pid, "user")
        status, second = await put(FIG + b"2", first)
        assert status == 200 and second != first
        assert (await client.get(url)).headers["X-Canvas-Rev"] == second
        # The answer to a save got lost: the same bytes again are fine.
        assert await put(FIG + b"2", first) == (200, second)
        r = await client.post(f"/api/design/projects/{pid}/versions/{v1['v']}/restore", json={})
        assert r.status == 200
        assert td.get_canvas(pid, "main") == FIG
        assert (await put(FIG + b"3", second))[0] == 409
        assert (await put(FIG + b"3", "none"))[0] == 409
        assert td.get_canvas(pid, "main") == FIG
        assert (await put(FIG + b"3", first))[0] == 200        # based on the restored canvas
        assert (await put(FIG + b"4"))[0] == 200               # no base: the user chose to replace it
        r = await client.put(f"/api/design/projects/{pid}/canvas", data=FIG, headers={**octet, "X-Canvas-Base": first})
        assert r.status == 409
    _run_app(go)
    # The canvas that was never a version is in the history, from just before the restore.
    kept = [versions.file_at(pid, r["v"], "docs/main.fig") for r in versions._read_manifest(d)["versions"]]
    assert FIG + b"2" in kept


def test_bridge_close_codes_tell_the_page_what_to_do(td):
    """4401 = read the token again, 4409 = another page took over (the editor acts on both)."""
    from services.design import editor_bridge as eb
    pid, _ = _project(td)
    url = f"/api/design/editor-bridge?project={pid}"

    async def register(client, token):
        ws = await client.ws_connect(url)
        assert (await ws.receive_json())["type"] == "register"
        await ws.send_json({"type": "register", "token": token})
        return ws

    async def closed(ws):
        await asyncio.wait_for(ws.receive(), 5)
        return ws.close_code

    async def attached():
        for _ in range(100):
            if eb.status(pid)["connected"]:
                return
            await asyncio.sleep(0.02)
        raise AssertionError("page never registered")

    async def go(client):
        refused = await register(client, "stale")
        assert await closed(refused) == eb.CLOSE_BAD_TOKEN == 4401
        assert not eb.status(pid)["connected"]
        first = await register(client, eb.token())
        await attached()
        second = await register(client, eb.token())
        assert await closed(first) == eb.CLOSE_REPLACED == 4409
        assert eb.status(pid)["connected"]
        await second.close()

    _run_app(go)


def test_restore_stops_when_the_open_canvas_cannot_be_saved(td, monkeypatch):
    from services.design import editor_bridge as eb, events, versions
    pid, d = _project(td)
    td.list_docs(pid)
    td.save_canvas(pid, FIG, "main")
    (d / "a.html").write_text("one", encoding="utf-8")
    v1, _ = versions.snapshot(pid, "user")
    td.save_canvas(pid, FIG + b"2", "main")
    (d / "a.html").write_text("two", encoding="utf-8")
    why, published = ["no answer"], []

    async def save_open(_pid):
        return why[0]
    monkeypatch.setattr(eb, "open_doc", lambda _pid: "main")
    monkeypatch.setattr(eb, "save_open", save_open)
    monkeypatch.setattr(events, "publish", lambda _pid, kind, data: published.append((kind, data)))

    async def go(client):
        url = f"/api/design/projects/{pid}/versions/{v1['v']}/restore"
        r = await client.post(url, json={})
        assert r.status == 409
        body = await r.json()
        assert body["code"] == "canvas_unsaved" and "no answer" in body["error"]
        assert td.get_canvas(pid, "main") == FIG + b"2" and not published
        # The canvas is not part of this one.
        assert (await client.post(url, json={"paths": ["a.html"]})).status == 200
        assert (d / "a.html").read_text(encoding="utf-8") == "one"
        assert published.pop()[1]["changed"] == ["a.html"]
        assert (await client.post(url, json={"paths": ["docs/main.fig"]})).status == 409
        assert (await client.post(url, json={"force": True})).status == 200
        assert td.get_canvas(pid, "main") == FIG
        assert "docs/main.fig" in published.pop()[1]["changed"]
        # Nothing to restore any more: nobody is told that files changed.
        why[0] = None
        r = await client.post(url, json={})
        assert r.status == 200 and (await r.json())["version"]["changed"] == []
        assert published.pop()[1]["changed"] == []
    _run_app(go)


def test_a_canvas_saved_just_before_a_restore_is_in_the_history(td, monkeypatch):
    """A save landing between the "Before restoring" snapshot and the replaced files gets a version of its own."""
    from services.design import versions
    pid, d = _project(td)
    td.list_docs(pid)
    td.save_canvas(pid, FIG, "main")
    v1, _ = versions.snapshot(pid, "user")
    td.save_canvas(pid, FIG + b"2", "main")
    real, calls = versions.snapshot, []

    def snapshot(*a, **k):
        out = real(*a, **k)
        calls.append(k.get("prompt"))
        if len(calls) == 1:
            assert td.save_canvas(pid, FIG + b"3", "main", base=td.canvas_rev(FIG + b"2"))
        return out
    monkeypatch.setattr(versions, "snapshot", snapshot)
    rec = versions.restore(pid, v1["v"])
    before = f"Before restoring v{v1['v']}"
    assert calls == [before, before, f"Restored v{v1['v']}"]
    assert rec["origin"] == "restore" and "docs/main.fig" in rec["changed"]
    assert td.get_canvas(pid, "main") == FIG
    kept = [versions.file_at(pid, r["v"], "docs/main.fig") for r in versions.list_versions(pid)]
    assert FIG + b"2" in kept and FIG + b"3" in kept
    with pytest.raises(td.CanvasConflict):
        td.save_canvas(pid, FIG + b"4", "main", base=td.canvas_rev(FIG + b"3"))


def test_a_restore_does_not_hold_the_store_lock_while_it_takes_snapshots(td, monkeypatch):
    """Async handlers take that lock on the event loop: held through a snapshot, it stalls the proxy."""
    import threading
    from services.design import versions
    pid, d = _project(td)
    td.list_docs(pid)
    td.save_canvas(pid, FIG, "main")
    (d / "a.html").write_text("one", encoding="utf-8")
    v1, _ = versions.snapshot(pid, "user")
    (d / "a.html").write_text("two", encoding="utf-8")
    td.save_canvas(pid, FIG + b"2", "main")
    real, free = versions.snapshot, []

    def snapshot(*a, **k):
        def probe():
            got = td._lock.acquire(timeout=0.5)
            free.append(got)
            if got:
                td._lock.release()
        t = threading.Thread(target=probe)
        t.start()
        t.join()
        return real(*a, **k)
    monkeypatch.setattr(versions, "snapshot", snapshot)
    versions.restore(pid, v1["v"])
    assert free == [True, True]                              # before and after, nothing in between
    assert (d / "a.html").read_text(encoding="utf-8") == "one" and td.get_canvas(pid, "main") == FIG


NAV_TEST = """
import { createNavigator, waitForAnswer } from %s;
import assert from "node:assert/strict";
const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));
function shell(opened) {
  const log = [];
  let pending = null;
  const ws = {
    openedProject: () => opened,
    leaveStage: () => { if (!pending) { log.push("save"); pending = {}; pending.promise = new Promise((r) => { pending.end = (v) => { pending = null; r(v); }; }); } return pending.promise; },
    stageSettled: () => pending ? pending.promise : Promise.resolve(null),
    drawStage: () => log.push("draw"),
  };
  const go = createNavigator({ stage: async () => ws, stay: (here, push) => log.push(`stay here=${here} push=${push}`), open: async (nav) => { log.push("open " + (nav.id || nav.route)); } });
  return { go, log, end: (v) => pending.end(v) };
}
const home = { route: "home" }, P = { route: "project", id: "P" }, Q = { route: "project", id: "Q" };
// Back, then Forward while the canvas saves: the project stays, its stage is drawn again.
let s = shell("P"); let all = [s.go(home), s.go(P)]; await tick(); s.end(true); await Promise.all(all);
assert.deepEqual(s.log, ["save", "draw"]);
// The same, but the canvas could not be saved and the user stays: nothing is redrawn.
s = shell("P"); all = [s.go(home), s.go(P)]; await tick(); s.end(false); await Promise.all(all);
assert.deepEqual(s.log, ["save", "stay here=true push=false"]);
// Only the newest of several is opened, after one save.
s = shell("P"); all = [s.go(home, true), s.go(Q, true)]; await tick(); assert.deepEqual(s.log, ["save"]); s.end(true); await Promise.all(all);
assert.deepEqual(s.log, ["save", "open Q"]);
s = shell("P"); all = [s.go(home, true)]; await tick(); s.end(false); await Promise.all(all);
assert.deepEqual(s.log, ["save", "stay here=false push=true"]);
// Back, then a link while the canvas saves, and the user stays: Back had already changed the address.
s = shell("P"); all = [s.go(home), s.go(home, true)]; await tick(); s.end(false); await Promise.all(all);
assert.deepEqual(s.log, ["save", "stay here=false push=false"]);
all = [s.go(home, true)]; await tick(); s.end(false); await Promise.all(all);
assert.equal(s.log.at(-1), "stay here=false push=true");
// Already there and nothing under way: nothing happens.
s = shell("P"); await s.go(P); assert.deepEqual(s.log, []);
// Waiting for the editor ends with its answer, with its page, or in time.
let gone = false;
let w = waitForAnswer({ gone: () => gone, ms: 5000, every: 5 }); w.answer({ ok: false, message: "x" });
assert.deepEqual(await w.promise, { ok: false, message: "x" });
w = waitForAnswer({ gone: () => gone, ms: 5000, every: 5 }); gone = true; assert.deepEqual(await w.promise, { ok: true });
w = waitForAnswer({ gone: () => false, ms: 20, every: 5 }); assert.equal((await w.promise).ok, false);
console.log("nav ok");
"""


def test_overlapping_navigations_in_the_shell(td, tmp_path):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    nav = REPO / "proxy" / "static" / "design" / "app" / "nav.js"
    copy = tmp_path / "nav.mjs"                              # .mjs: no package.json says "module" here
    copy.write_text(nav.read_text(encoding="utf-8"), encoding="utf-8")
    script = tmp_path / "test.mjs"
    script.write_text(NAV_TEST % json.dumps(copy.as_uri()), encoding="utf-8")
    out = subprocess.run([node, str(script)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0 and "nav ok" in out.stdout, out.stderr


def test_the_shell_stops_waiting_when_the_canvas_page_goes():
    app = REPO / "proxy" / "static" / "design" / "app"
    canvas = (app / "canvas.js").read_text(encoding="utf-8")
    gone = canvas[canvas.index("const pageGone"):][:250]
    assert "if (e.persisted) return;" in gone              # the back/forward cache: the page comes back as it was
    assert "ready = false" in gone and "leaving?.answer({ ok: true })" in gone
    assert 'addEventListener("pagehide", pageGone)' in canvas and canvas.count("watchPage") == 3
    assert "createNavigator" in (app / "main.js").read_text(encoding="utf-8")


def test_a_save_between_hash_and_copy_is_stored_under_its_own_hash(td, monkeypatch):
    from services.design import versions
    pid, d = _project(td)
    (d / "a.html").write_text("one", encoding="utf-8")
    real = versions._hash_file

    def hash_file(p):
        sha = real(p)
        if p.name == "a.html":
            p.write_text("two", encoding="utf-8")
        return sha
    monkeypatch.setattr(versions, "_hash_file", hash_file)
    rec, _ = versions.snapshot(pid, "user")
    assert versions.file_at(pid, rec["v"], "a.html") == b"two"
    assert versions.hashlib.sha256(b"two").hexdigest() == rec["files"]["a.html"]


def test_a_version_can_be_taken_on_request(td):
    from services.design import versions
    pid, d = _project(td)
    td.list_docs(pid)
    td.save_canvas(pid, FIG, "main")

    async def go(client):
        url = f"/api/design/projects/{pid}/versions"
        v = (await (await client.post(url, json={"prompt": "Before restoring unsaved canvas edits"})).json())["version"]
        assert versions.file_at(pid, v, "docs/main.fig") == FIG
        assert versions.get_version(pid, v)["prompt"] == "Before restoring unsaved canvas edits"
        assert (await (await client.post(url, json={})).json())["version"] is None
        assert (await client.post(url, json={}, headers={"Origin": "http://evil.example"})).status == 403
        assert (await client.post(f"/api/design/projects/{'0' * 32}/versions", json={})).status == 404
    _run_app(go)


def test_save_open_says_why(td, monkeypatch):
    from services.design import editor_bridge as eb
    assert asyncio.run(eb.save_open("x")) is None            # no page attached: nothing is unsaved
    monkeypatch.setattr(eb, "open_doc", lambda _pid: "main")

    async def request(*_a, **_k):
        raise eb.EditorBridgeError("The canvas could not be saved")
    monkeypatch.setattr(eb, "request", request)
    assert asyncio.run(eb.save_open("x")) == "The canvas could not be saved"


STAGE_TEST = r"""
const [,, puppeteerDir, chrome, base, a, b] = process.argv;
const puppeteer = require(puppeteerDir);
(async () => {
  const br = await puppeteer.launch({ executablePath: chrome, headless: true, args: ["--no-first-run"] });
  try {
    const page = await br.newPage();
    await page.setRequestInterception(true);
    // the view's module comes last: everything else about opening the project is over by then
    page.on("request", (r) => setTimeout(() => r.continue().catch(() => {}), /\/(preview|code|canvas)\.js/.test(r.url()) ? 700 : 0));
    const drawn = async (what) => {
      try { await page.waitForFunction(() => document.querySelector(".stage-body")?.childElementCount > 0, { timeout: 8000 }); }
      catch { throw new Error("empty stage: " + what); }
    };
    for (const view of ["preview", "code", "canvas"]) {
      await page.goto(`${base}/design?project=${a}&view=${view}`, { waitUntil: "domcontentloaded" });
      await drawn("first open, " + view);
    }
    await page.goto(`${base}/design?project=${a}&view=code`, { waitUntil: "domcontentloaded" });
    await drawn("code");
    const go = (id) => page.evaluate((id) => { history.pushState(null, "", `/design?project=${id}&view=code`); dispatchEvent(new PopStateEvent("popstate")); }, id);
    await go(b);
    await page.waitForFunction(() => !document.querySelector(".stage-body")?.childElementCount, { timeout: 3000 }).catch(() => {});
    await drawn("another project");
    console.log("browser ok");
  } finally { await br.close(); }
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _browser(tmp_path, source):
    """(node, script, puppeteer, chrome) for a test in a headless Chrome; skips without them."""
    import os
    import shutil
    from pathlib import Path
    node = shutil.which("node")
    pup = Path(os.environ.get("TELECODE_PUPPETEER") or REPO / "tools" / "realwork" / "scorer" / "node_modules" / "puppeteer-core")
    chrome = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
    if not node or not pup.exists() or not chrome.exists():
        pytest.skip("needs node, puppeteer-core and Chrome")
    script = tmp_path / "browser.cjs"
    script.write_text(source, encoding="utf-8")
    return [node, str(script), str(pup), str(chrome)]


async def _browse(client, cmd, *args):
    proc = await asyncio.create_subprocess_exec(*cmd, str(client.make_url("")).rstrip("/"), *args,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), 90)
    assert proc.returncode == 0 and b"browser ok" in out, out.decode("utf-8", "replace")


def test_an_opened_project_always_shows_its_view(td, tmp_path):
    cmd = _browser(tmp_path, STAGE_TEST)
    ids = []
    for title in ("A", "B"):
        pid, d = _project(td, title)
        (d / "a.html").write_text("<p>hello</p>", encoding="utf-8")
        ids.append(pid)
    _run_app(lambda client: _browse(client, cmd, *ids))


SHELL_TEST = r"""
const [,, puppeteerDir, chrome, base, a, b] = process.argv;
const puppeteer = require(puppeteerDir);
const assert = require("node:assert/strict");
(async () => {
  const br = await puppeteer.launch({ executablePath: chrome, headless: true, args: ["--no-first-run", "--enable-unsafe-swiftshader"] });
  try {
    const page = await br.newPage();
    const state = (fn, ...args) => page.evaluate(`(async () => { const m = await import("/design/app/state.js"); return (${fn})(m, ...${JSON.stringify(args)}); })()`);
    const go = (id) => page.evaluate((id) => { history.pushState(null, "", `/design?project=${id}&view=code`); dispatchEvent(new PopStateEvent("popstate")); }, id);
    // Version 1 of one project is not version 1 of another.
    await page.goto(`${base}/design?project=${a}&view=code`, { waitUntil: "domcontentloaded" });
    await page.waitForFunction(() => document.title.startsWith("A"));
    assert.deepEqual(Object.keys(await state(async (m) => m.versionFiles(1))).filter((f) => f.endsWith(".html")), ["a.html"]);
    await go(b);
    await page.waitForFunction((b) => document.title.startsWith("B"), {}, b);
    assert.deepEqual(Object.keys(await state(async (m) => m.versionFiles(1))).filter((f) => f.endsWith(".html")), ["b.html"]);
    // A board that came from elsewhere survives placing one here.
    await page.goto(`${base}/design?project=${a}&node=0:3`, { waitUntil: "domcontentloaded" });
    const place = await page.waitForFunction(() => [...document.querySelectorAll(".stagebar button, .stage button")].find((x) => /^Place 1 page/.test(x.textContent.trim()) && !x.classList.contains("hidden")), { timeout: 40000 });
    await page.evaluate((a) => fetch(`/api/design/projects/${a}/boards`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ boards: { agent: { src: "other.html", width: 10, height: 10 } } }) }), a);
    await place.evaluate((x) => x.click());
    const boards = () => page.evaluate(async (a) => (await (await fetch(`/api/design/projects/${a}/boards`)).json()).boards, a);
    for (let i = 0; i < 100 && Object.keys(await boards()).length < 2; i++) await new Promise((r) => setTimeout(r, 100));
    assert.deepEqual(Object.values(await boards()).map((x) => x.src).sort(), ["a.html", "other.html"]);
    assert.ok(!new URL(page.url()).searchParams.has("node"), page.url());
    console.log("browser ok");
  } finally { await br.close(); }
})().catch((e) => { console.error(e); process.exit(1); });
"""


def test_versions_and_boards_are_not_mixed_up(td, tmp_path):
    from services.design import versions
    cmd = _browser(tmp_path, SHELL_TEST)
    ids = []
    for title in ("A", "B"):
        pid, d = _project(td, title)
        (d / f"{title.lower()}.html").write_text("<p>hello</p>", encoding="utf-8")
        assert versions.snapshot(pid, "user")[0]["v"] == 1
        ids.append(pid)
    _run_app(lambda client: _browse(client, cmd, *ids))
