"""llamacpp/patch_union.py: the merge driver that lets independent llama.cpp patches add lines at the same place."""
import shutil
import subprocess

import pytest

from llamacpp.patch_union import main, union


def test_insertions_at_one_place_keep_both_sides():
    merged = b"a\n<<<<<<< ours\nx1\n}\n||||||| base\n=======\ny1\n}\n>>>>>>> theirs\nb\n"
    text, left = union(merged)
    assert left == 0
    # both closing braces stay: nothing the two insertions share is taken once
    assert text == b"a\nx1\n}\ny1\n}\nb\n"


def test_changed_lines_stay_a_conflict():
    merged = b"<<<<<<< ours\nx\n||||||| base\nold\n=======\ny\n>>>>>>> theirs\n"
    text, left = union(merged)
    assert left == 1
    assert b"<<<<<<< ours" in text


def test_crlf_kept():
    text, left = union(b"a\r\n<<<<<<< ours\r\nx\r\n||||||| base\r\n=======\r\ny\r\n>>>>>>> theirs\r\nb\r\n")
    assert left == 0 and text == b"a\r\nx\r\ny\r\nb\r\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_driver_on_files(tmp_path):
    base = tmp_path / "base"
    ours = tmp_path / "ours"
    theirs = tmp_path / "theirs"
    base.write_bytes(b"a\nb\nc\n")
    ours.write_bytes(b"a\nb\n    add_opt(common_arg(\n        {\"--x\"},\n    ));\nc\n")
    theirs.write_bytes(b"a\nb\n    add_opt(common_arg(\n        {\"--y\"},\n    ));\nc\n")
    assert main(str(base), str(ours), str(theirs)) == 0
    out = ours.read_bytes()
    assert out.count(b"add_opt(common_arg(") == 2 and b"--x" in out and b"--y" in out
    assert subprocess.run(["git", "--version"], capture_output=True).returncode == 0
