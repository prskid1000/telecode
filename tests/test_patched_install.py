"""Installing a patched build: a failed copy is undone, an unfinished build is refused, a build is known by its DLLs too."""
from __future__ import annotations

import shutil

import pytest

from llamacpp import argv, patcher, updater


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    built, target = tmp_path / "build" / "bin", tmp_path / "llama"
    built.mkdir(parents=True)
    target.mkdir()
    for name in ("llama-server.exe", "llama.dll"):
        (built / name).write_bytes(b"new " + name.encode())
        (target / name).write_bytes(b"old " + name.encode())
    monkeypatch.setattr(patcher, "build_dir", lambda: tmp_path / "build")
    monkeypatch.setattr(patcher, "_built_binary", lambda: built / "llama-server.exe")
    monkeypatch.setattr(patcher, "build_artifacts", lambda: sorted(built.iterdir()))
    monkeypatch.setattr(patcher, "_cuda_runtime_dlls", lambda: [])
    monkeypatch.setattr(updater, "install_dir", lambda: target)
    monkeypatch.setattr(updater, "installed_version", lambda: "b1")
    return built, target


def test_a_half_copied_file_is_rolled_back(dirs, monkeypatch):
    built, target = dirs
    real = shutil.copy2

    def copy2(src, dst, **k):
        if str(src).startswith(str(built)) and str(src).endswith("llama.dll"):
            (target / "llama.dll").write_bytes(b"ne")   # the disk is full half way
            raise OSError(28, "No space left on device")
        return real(src, dst, **k)
    monkeypatch.setattr(patcher.shutil, "copy2", copy2)
    assert patcher.install()["ok"] is False
    assert (target / "llama.dll").read_bytes() == b"old llama.dll"
    assert (target / "llama-server.exe").read_bytes() == b"old llama-server.exe"


def test_an_unfinished_build_is_not_installed(dirs):
    _built, target = dirs
    patcher._incomplete_path().write_text("x", encoding="utf-8")
    res = patcher.install()
    assert not res["ok"] and "did not finish" in res["error"]
    assert (target / "llama.dll").read_bytes() == b"old llama.dll"


def test_a_build_is_identified_by_its_dlls(dirs):
    built, target = dirs
    for f in built.iterdir():
        shutil.copy2(f, target / f.name)
    files = sorted(built.iterdir())
    assert patcher._same_files(files, target)
    before = argv.build_stamp(str(target / "llama-server.exe"))
    (target / "llama.dll").write_bytes(b"another build, of another size")
    assert not patcher._same_files(files, target)
    assert argv.build_stamp(str(target / "llama-server.exe")) != before
