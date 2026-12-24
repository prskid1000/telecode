"""Maintain a patch series for a third-party checkout (patches/llama.cpp): regenerate it from the working tree, prove it applies, try a newer upstream tag.

The patches are the artifact, the checkout is disposable. Work in the checkout (edit the files, build, test), then `regen` rewrites the patch files
from the working tree and `verify` proves that the series, applied in order to a CLEAN `git archive HEAD`, gives exactly the working tree again.

usage: python tools/patch_series.py regen   [SERIES_DIR]
       python tools/patch_series.py verify  [SERIES_DIR]
       python tools/patch_series.py upgrade-check TAG [SERIES_DIR]
       python tools/patch_series.py independent [SERIES_DIR]
  SERIES_DIR  default patches/llama.cpp (it holds series.json and the .patch files)
  regen          rewrite every patch that has "paths" from the working tree (git diff of those paths), keeping or setting its header
  verify         apply all in order to a clean worktree of series.json "tag", as the patcher applies them, and compare every changed or
                 untracked file with the working tree
  upgrade-check  fetch TAG, apply the series in order to a clean copy of it in a temp folder and say which patch fails and on which file
                 (the working tree is not touched; to really move: git checkout TAG, apply the patches, fix the rejected hunks by hand, regen)
  independent    every non-empty subset of the series applies, in series order, to a clean worktree of series.json "tag" with
                 `git apply --3way` and the telecode-union merge driver (llamacpp/patch_union.py), as the patcher applies it

series.json
  {
    "repo": "build/llama.cpp",                         the checkout, relative to the repo root
    "new_files": ["src/new_file.cpp"],                 files that are new in the series and untracked (git add -N is run on them)
    "patches": [
      {"file": "0001-....patch", "exact": true},       a patch that is taken as it is (somebody else's diff, an upstream PR): the tool never rewrites it,
                                                         it is reversed before the others are regenerated and applied again after, so it does not leak into them
      {"file": "0002-....patch", "paths": ["ggml"], "header": "keep"},   rewritten from `git diff -- ggml`; the header (text before the first diff) is kept
      {"file": "0003-....patch", "paths": ["src/a.cpp", "src/b.h"], "header": "Title: ...\\nRequires: 0002-....patch\\n\\n"}
    ]
  }
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = ROOT / "patches" / "llama.cpp"


def run(args: list[str], cwd: Path, check: bool = False) -> subprocess.CompletedProcess:
    r = subprocess.run(args, cwd=str(cwd), capture_output=True)
    if check and r.returncode != 0:
        raise SystemExit(f"{' '.join(args)} failed: {r.stderr.decode('utf-8', 'replace')[:400]}")
    return r


def load(series_dir: Path) -> tuple[dict, Path]:
    spec = json.loads((series_dir / "series.json").read_text(encoding="utf-8"))
    return spec, ROOT / spec["repo"]


def header_of(path: Path) -> str:
    s = path.read_bytes().decode("utf-8")
    i = s.find("diff --git")
    return s[:i] if i >= 0 else ""


def apply(repo: Path, patch: Path, reverse: bool = False, check: bool = False, cwd: Path | None = None):
    args = ["git", "apply", "--whitespace=nowarn", "--ignore-whitespace"]
    if reverse:
        args.append("--reverse")
    if check:
        args.append("--check")
    return run(args + [str(patch)], cwd or repo)


def regen(series_dir: Path) -> int:
    spec, repo = load(series_dir)
    # `git diff -- paths` takes every change in a file, so two regenerated patches sharing a path would both carry the other's hunks,
    # and applying the second would add them again (duplicated declarations): such a patch must be "exact"
    owner: dict[str, str] = {}
    for p in spec["patches"]:
        for path in p.get("paths", []) if not p.get("exact") else []:
            if path in owner:
                raise SystemExit(f"{p['file']} and {owner[path]} are both regenerated from {path}: mark one of them \"exact\"")
            owner[path] = p["file"]
    if spec.get("new_files"):
        run(["git", "add", "-N", *spec["new_files"]], repo)
    exact = [series_dir / p["file"] for p in spec["patches"] if p.get("exact")]
    taken: list[Path] = []
    for f in reversed(exact):  # out of the tree while the others are regenerated
        r = apply(repo, f, reverse=True)
        if r.returncode != 0:
            # put back the ones already taken out, so a failed regen leaves the tree as it was
            for g in reversed(taken):
                apply(repo, g)
            raise SystemExit(f"cannot take {f.name} out of the tree (the tree is unchanged): {r.stderr.decode('utf-8', 'replace')[:300]}")
        taken.append(f)
    try:
        for p in spec["patches"]:
            if p.get("exact"):
                continue
            f = series_dir / p["file"]
            header = header_of(f) if p.get("header", "keep") == "keep" else p["header"]
            diff = run(["git", "diff", "--", *p["paths"]], repo).stdout.decode("utf-8")
            f.write_bytes((header + diff).encode("utf-8"))
            print(f"{f.name}: {diff.count(chr(10))} lines of diff")
    finally:
        for f in exact:
            r = apply(repo, f)
            if r.returncode != 0:
                raise SystemExit(f"cannot put {f.name} back: {r.stderr.decode('utf-8', 'replace')[:300]}")
    return verify(series_dir)


def clean_copy(repo: Path, rev: str) -> Path:
    d = Path(tempfile.mkdtemp(prefix="series_"))
    tar = d / "tree.tar"
    run(["git", "archive", rev, "-o", str(tar)], repo, check=True)
    w = d / "tree"
    w.mkdir()
    subprocess.run(["tar", "-xf", str(tar), "-C", str(w)], check=True)
    return w


def scratch_worktree(repo: Path, rev: str) -> Path:
    """A clean detached worktree of `rev` in a temp folder, with the telecode-union merge driver set up as the patcher does."""
    w = Path(tempfile.mkdtemp(prefix="series_wt_")) / "wt"
    run(["git", "worktree", "add", "-q", "--detach", str(w), rev], repo, check=True)
    driver = (ROOT / "llamacpp" / "patch_union.py").as_posix()
    exe = Path(sys.executable).as_posix()
    run(["git", "config", "merge.telecode-union.driver", f'"{exe}" "{driver}" %O %A %B'], w, check=True)
    info = Path(run(["git", "rev-parse", "--git-path", "info"], w, check=True).stdout.decode().strip())
    info = info if info.is_absolute() else w / info
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text("* merge=telecode-union\n", encoding="utf-8")
    return w


def drop_worktree(repo: Path, w: Path) -> None:
    run(["git", "worktree", "remove", "--force", str(w)], repo)
    shutil.rmtree(w.parent, ignore_errors=True)


def apply3(w: Path, patch: Path) -> str:
    """Apply as the patcher does; "" or the last line of the error."""
    r = run(["git", "apply", "--3way", "--whitespace=nowarn", str(patch)], w)
    return "" if r.returncode == 0 else (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["failed"])[-1][:200]


def verify(series_dir: Path) -> int:
    """The whole series on a clean tree gives exactly the working tree: every changed and every untracked file is compared."""
    spec, repo = load(series_dir)
    w = scratch_worktree(repo, spec.get("tag") or "HEAD")
    ok = True
    try:
        for p in spec["patches"]:
            err = apply3(w, series_dir / p["file"])
            print(f"clean checkout + {p['file']}: {'FAILED ' + err if err else 'OK'}")
            ok &= not err
        if ok:
            def names(cwd: Path, *args: str) -> set[str]:
                return set(run(["git", *args], cwd, check=True).stdout.decode("utf-8").splitlines())
            files = sorted(names(w, "diff", "HEAD", "--name-only") | names(repo, "diff", "HEAD", "--name-only")
                           | names(repo, "ls-files", "--others", "--exclude-standard"))

            def text(root: Path, n: str) -> bytes | None:
                f = root / n
                return f.read_bytes().replace(b"\r\n", b"\n") if f.is_file() else None
            bad = [n for n in files if text(w, n) != text(repo, n)]
            print(f"files compared: {len(files)}; different from the working tree: {bad}")
            ok &= not bad
    finally:
        drop_worktree(repo, w)
    return 0 if ok else 1


def upgrade_check(series_dir: Path, tag: str) -> int:
    spec, repo = load(series_dir)
    run(["git", "fetch", "-q", "origin", "tag", tag, "--no-tags"], repo)
    w = clean_copy(repo, tag)
    ok = True
    try:
        for p in spec["patches"]:
            f = series_dir / p["file"]
            r = apply(repo, f, cwd=w)
            if r.returncode == 0:
                print(f"OK    {f.name}")
            else:
                ok = False
                print(f"FAIL  {f.name}\n      " + "\n      ".join(r.stderr.decode("utf-8", "replace").strip().splitlines()[:4]))
    finally:
        shutil.rmtree(w.parent, ignore_errors=True)
    print("a patch that fails here (and everything after it that needs it) must be fixed by hand on the new tag")
    return 0 if ok else 1


def independent(series_dir: Path, jobs: int = 4) -> int:
    """Every subset, shared out over `jobs` worktrees."""
    spec, repo = load(series_dir)
    files = [series_dir / p["file"] for p in spec["patches"]]
    tag = spec.get("tag") or "HEAD"
    masks = list(range(1, 1 << len(files)))
    trees: list[Path] = []

    def work(i: int) -> list[str]:
        w, fails = trees[i], []
        for mask in masks[i::jobs]:
            run(["git", "reset", "-q", "--hard", tag], w, check=True)
            run(["git", "clean", "-qfd"], w)
            picked = [f for k, f in enumerate(files) if mask >> k & 1]
            for f in picked:
                err = apply3(w, f)
                if err:
                    fails.append(f"FAIL {' + '.join(x.name[:4] for x in picked)} at {f.name}: {err}")
                    break
        return fails

    try:
        for _ in range(jobs):  # one after the other: they share the checkout's git folder
            trees.append(scratch_worktree(repo, tag))
        with ThreadPoolExecutor(jobs) as pool:
            fails = [line for part in pool.map(work, range(jobs)) for line in part]
        print("\n".join([*fails, f"{len(masks)} subsets, {len(fails)} failed"]))
    finally:
        for w in trees:
            drop_worktree(repo, w)
    return 0 if not fails else 1


def main() -> int:
    a = sys.argv[1:]
    if a and a[0] == "independent":
        return independent(Path(a[1]) if len(a) > 1 else DEFAULT_DIR)
    if not a or a[0] not in ("regen", "verify", "upgrade-check"):
        print(__doc__)
        return 2
    if a[0] == "upgrade-check":
        if len(a) < 2:
            print("upgrade-check needs a tag, e.g. b11641")
            return 2
        return upgrade_check(Path(a[2]) if len(a) > 2 else DEFAULT_DIR, a[1])
    series_dir = Path(a[1]) if len(a) > 1 else DEFAULT_DIR
    return regen(series_dir) if a[0] == "regen" else verify(series_dir)


if __name__ == "__main__":
    sys.exit(main())
