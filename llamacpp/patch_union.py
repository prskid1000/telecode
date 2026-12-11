"""git merge driver for the llama.cpp patch series (llamacpp/patcher.py sets it up in the source checkout).

The patches are independent: each applies alone to the upstream tag, and any of them can be left out. Where two of them add
lines at the same place (a field in a params struct, a command line option, a hook in the same function), `git apply --3way`
meets a conflict whose base side is empty. This driver keeps both insertions there, the already applied one first. A conflict
where both sides changed existing lines stays a conflict, and the apply fails.

It runs `git merge-file --diff3`: in that style git does not refine a conflict into smaller ones (lines the two insertions
happen to share, a closing brace, an `add_opt(common_arg(` line, would otherwise be taken once and drop out of one side).

usage (git config): merge.telecode-union.driver = "<python>" "<this file>" %O %A %B
"""
from __future__ import annotations

import subprocess
import sys


def union(merged: bytes) -> tuple[bytes, int]:
    """Resolve the diff3 conflicts of `merged` whose base part is empty to ours + theirs. Returns the text and the number of
    conflicts left."""
    nl = b"\r\n" if b"\r\n" in merged else b"\n"
    lines = merged.split(nl)
    out: list[bytes] = []
    left = 0
    i = 0
    while i < len(lines):
        if not lines[i].startswith(b"<<<<<<< "):
            out.append(lines[i])
            i += 1
            continue
        start = i
        ours: list[bytes] = []
        base: list[bytes] = []
        theirs: list[bytes] = []
        i += 1
        while i < len(lines) and not lines[i].startswith(b"||||||| "):
            ours.append(lines[i])
            i += 1
        i += 1
        while i < len(lines) and not lines[i].startswith(b"======="):
            base.append(lines[i])
            i += 1
        i += 1
        while i < len(lines) and not lines[i].startswith(b">>>>>>> "):
            theirs.append(lines[i])
            i += 1
        i += 1
        if base or i > len(lines):
            left += 1
            out.extend(lines[start:i])
        else:
            out.extend(ours + theirs)
    return nl.join(out), left


def main(base: str, ours: str, theirs: str) -> int:
    r = subprocess.run(["git", "merge-file", "-p", "--diff3", "-L", "ours", "-L", "base", "-L", "theirs", ours, base, theirs],
                       capture_output=True)
    if r.returncode < 0 or r.returncode > 127:
        sys.stderr.write(r.stderr.decode(errors="replace"))
        return 1
    text, left = union(r.stdout)
    with open(ours, "wb") as f:
        f.write(text)
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3]))
