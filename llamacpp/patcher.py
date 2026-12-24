"""Build llama.cpp from source with telecode's local patches applied.

Deliberately shaped as *verify a patch against upstream*, not *maintain a fork*.
Every run starts from a clean checkout at a named upstream tag, applies the
series in `patches/llama.cpp/` on top, builds, and overlays the result onto the
same install dir `updater.py` writes to — reusing its `.bak-<ts>` snapshots, so
a custom build is reverted exactly like a bad release.

That shape matters. A permanent fork was tried before and abandoned: the cost
was never the patch, it was keeping it alive across upstream churn. So the
source tree here is disposable, the patches are the artifact, and
a patch failing to apply is the signal that a patch has been upstreamed or
has bit-rotted — not something to paper over.

The one standing trap: `updater.py` overlays release zips onto the same
directory, so **a release update silently replaces a custom build**.
`status()` reports that (`build_is_installed`) by comparing the built binary
against the installed one.

The series (patches/llama.cpp, series.json) is a set of independent patches: each applies alone to the
tag and any subset applies, so the tray can switch each one off. They go in with `git apply --3way`
and the telecode-union merge driver (llamacpp/patch_union.py): two patches that add lines at the
same place both keep theirs; two that change the same lines fail the apply, which is a bug in the
series. `python tools/patch_series.py independent` checks every subset.

A subdirectory is applied as a unit and keyed by relative path (`patch_key`),
so two vendors both numbering from 0001 do not alias each other.
"""
from __future__ import annotations

import hashlib
import threading
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

import config as app_config
from llamacpp import config as cfg
from llamacpp import updater

log = logging.getLogger("telecode.llamacpp.patcher")

UPSTREAM_REPO = "https://github.com/ggml-org/llama.cpp.git"

# Which files an install copies is derived from the build output, never from a
# hardcoded list of executables. llama.cpp puts the actual logic in DLLs
# (llama-server-impl.dll, llama-common.dll, ggml-*.dll) behind a ~10 KB
# launcher exe, so copying only *.exe installs a stub over the release's DLLs
# and none of the patch — while still looking like it worked.
_LIB_SUFFIXES = (".exe", ".dll", ".so", ".dylib")

# Build these, not just llama-server. The release ships ~23 executables that
# all link the same DLLs; leaving them at the old build while replacing the
# DLLs under them produces launchers that load a mismatched library.
_BUILD_TARGETS = ("llama-server", "llama-cli", "llama-bench", "llama-mtmd-cli")

# Files in the install dir that belong to llama.cpp itself, so anything
# matching that our build does NOT produce is stale and must not be left
# beside our DLLs. Deliberately prefix-based: the CUDA runtime the release
# ships (cudart*, cublas*, nv*) is NOT ours to rebuild and must survive.
_OWNED_PREFIXES = ("ggml", "llama", "mtmd", "rpc-server")

Progress = Callable[[str], None]


def _noop(_: str) -> None:
    pass


# ── Paths ────────────────────────────────────────────────────────────

def _settings_dir() -> Path:
    # config._settings_dir() is the one source of truth for where settings.json
    # lives (TELECODE_SETTINGS can relocate it), so patches/ and build/ hang off
    # the same root rather than off cwd.
    return app_config._settings_dir()


def patch_dir() -> Path:
    """Where the patch series lives. Committed to the telecode repo, so it is found next to the code, not next to
    settings.json: a relocated settings file (TELECODE_SETTINGS, e.g. the benches' temp copy) found no patches, and
    with no patches every patch knob of the tray was dropped from argv and the environment (2026-12-11)."""
    return Path(__file__).resolve().parent.parent / "patches" / "llama.cpp"


def patches() -> list[Path]:
    """The series, in apply order.

    Top-level `*.patch` are telecode's own and come first; each subdirectory is
    one vendored upstream fork (`patches/llama.cpp/<vendor>/`, see
    docs/vendor-patches.md), applied as a unit. Vendors are ordered by directory
    name so the series is deterministic rather than filesystem-dependent. Within
    each group, lexicographic — hence the 0001- prefixes.

    Telecode's own patches go first on purpose: they are small and target code a
    vendor fork is unlikely to have moved, so they get the clean tree. A vendor
    that rewrites the same region will then fail its own --check, which names the
    vendor rather than silently winning.
    """
    d = patch_dir()
    if not d.is_dir():
        return []
    own = sorted(d.glob("*.patch"))
    vendored: list[Path] = []
    for sub in sorted(p for p in d.iterdir() if p.is_dir()):
        vendored.extend(sorted(sub.glob("*.patch")))
    return own + vendored


def patch_key(p: Path) -> str:
    """Stable id for a patch: its path relative to `patch_dir()`.

    Deliberately not the basename. Two vendors both numbering from 0001 would
    collide, and `applied_patches()` would then report one vendor's patch as
    applied because the other vendor's same-named patch was.
    """
    try:
        return p.relative_to(patch_dir()).as_posix()
    except ValueError:
        return p.name


def source_dir() -> Path:
    """Checkout location — `llamacpp.custom_build.source_dir`, else ~/Projects/llama.cpp.

    Defaults outside the settings dir on purpose: a checkout is several GB of
    someone else's source, which does not belong next to config, and people
    keep code on a different drive than their dotfiles. Configurable for the
    same reason.
    """
    raw = str(app_config.get_nested("llamacpp.custom_build.source_dir", "") or "").strip()
    if raw:
        return Path(cfg.resolve_path(raw))
    return Path.home() / "Projects" / "llama.cpp"


def build_dir() -> Path:
    return source_dir() / "build-telecode"


# ── Small helpers ────────────────────────────────────────────────────

def _run(cmd: list[str], cwd: Optional[Path], progress: Progress,
         *, timeout: int = 3600, env: Optional[dict[str, str]] = None) -> int:
    """Run a command, streaming stdout+stderr to `progress`. Returns exit code."""
    progress(f"$ {' '.join(cmd)}")
    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd else None,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except FileNotFoundError:
        progress(f"!! not found: {cmd[0]}")
        return 127
    assert proc.stdout is not None
    deadline = time.time() + timeout
    for line in proc.stdout:
        progress(line.rstrip())
        if time.time() > deadline:
            proc.kill()
            progress(f"!! timed out after {timeout}s")
            return 124
    return proc.wait()


def _git(args: list[str], progress: Progress = _noop, **kw) -> int:
    return _run(["git", *args], source_dir(), progress, **kw)


def _git_out(args: list[str]) -> str:
    """Capture git output; empty string on any failure."""
    try:
        kwargs: dict[str, Any] = {"cwd": str(source_dir()), "capture_output": True,
                                  "text": True, "timeout": 30}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000
        res = subprocess.run(["git", *args], **kwargs)
        return (res.stdout or "").strip()
    except Exception:
        return ""


# Digest per (path, size, mtime): installed_patch_info() hashes every installed
# file (~70 files, hundreds of MB) and the tray asks for it from two cards; an
# unchanged file is never hashed twice.
_SHA_CACHE: dict[tuple, str] = {}
_SHA_LOCK = threading.Lock()


def _sha256(p: Path) -> str:
    try:
        st = p.stat()
    except OSError:
        return ""
    key = (str(p), st.st_size, st.st_mtime_ns)
    with _SHA_LOCK:
        hit = _SHA_CACHE.get(key)
    if hit is not None:
        return hit
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    digest = h.hexdigest()
    with _SHA_LOCK:
        _SHA_CACHE[key] = digest
    return digest


def _exe(name: str) -> str:
    return f"{name}.exe" if sys.platform == "win32" else name


def _built_binary() -> Optional[Path]:
    """The freshly built llama-server, wherever this generator put it."""
    for rel in ("bin", "bin/Release", "Release", "."):
        p = build_dir() / rel / _exe("llama-server")
        if p.is_file():
            return p
    return None


# ── Toolchain discovery (Windows needs vcvars for cl.exe on PATH) ─────

def _vswhere() -> Optional[Path]:
    base = os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
    p = Path(base) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    return p if p.is_file() else None


def _vs_install() -> Optional[Path]:
    vw = _vswhere()
    if not vw:
        return None
    try:
        res = subprocess.run(
            [str(vw), "-latest", "-products", "*",
             "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
             "-property", "installationPath"],
            capture_output=True, text=True, timeout=30,
            creationflags=0x08000000,
        )
        out = (res.stdout or "").strip().splitlines()
        return Path(out[0]) if out else None
    except Exception:
        return None


def find_cmake() -> Optional[str]:
    """cmake on PATH, else the one Visual Studio ships."""
    found = shutil.which("cmake")
    if found:
        return found
    vs = _vs_install()
    if vs:
        p = vs / "Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe"
        if p.is_file():
            return str(p)
    return None


def _vcvars() -> Optional[Path]:
    vs = _vs_install()
    if not vs:
        return None
    p = vs / "VC/Auxiliary/Build/vcvars64.bat"
    return p if p.is_file() else None


def _configured_msvc(bdir: Path, vcvars: Path) -> str:
    """The MSVC toolset the build folder was configured with, when it is still installed, else ''.

    vcvars picks the newest toolset, but CMakeCache.txt keeps the cl.exe of the first configure: a Visual Studio update
    then compiles with the old cl against the new STL headers (STL1001), and CUDA 13.3's cudafe++ crashed with MSVC 14.52.
    Same rule as tools/build_llama.ps1.
    """
    try:
        text = (bdir / "CMakeCache.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(r"^CMAKE_CXX_COMPILER:FILEPATH=.*/MSVC/([0-9.]+)/", text, re.M)
    if not m:
        return ""
    ver = m.group(1)
    # vcvars64.bat is <vs>/VC/Auxiliary/Build/vcvars64.bat
    if (vcvars.parents[2] / "Tools" / "MSVC" / ver).is_dir():
        return ver
    log.warning("the llama.cpp build folder was configured with MSVC %s, which is no longer installed", ver)
    return ""


def find_ninja() -> Optional[str]:
    """ninja on PATH, else the one Visual Studio ships.

    Worth the extra lookup: on Windows the build runs inside a vcvars shell
    where ninja *is* on PATH, but this probe runs outside it. Missing it would
    silently fall back to the much slower MSBuild generator.
    """
    found = shutil.which("ninja")
    if found:
        return found
    vs = _vs_install()
    if vs:
        for rel in ("Common7/IDE/CommonExtensions/Microsoft/CMake/Ninja/ninja.exe",):
            p = vs / rel
            if p.is_file():
                return str(p)
    return None


def cuda_toolkit() -> dict[str, Any]:
    """The local CUDA toolkit, and whether it matches the installed runtime.

    install() also copies the toolkit's CUDA runtime DLLs of the build's major; a different major still matters, because the CUDA
    runtime DLLs. The release zips ship a cudart matched to their own variant,
    so a locally built binary linked against a DIFFERENT CUDA major lands next
    to a cudart it cannot use and fails to start. Detect the mismatch before
    the build rather than after the binary is in place.
    """
    out: dict[str, Any] = {"nvcc": shutil.which("nvcc"), "version": "",
                           "major": None, "installed_major": None, "mismatch": False}
    if out["nvcc"]:
        try:
            kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 15}
            if sys.platform == "win32":
                kwargs["creationflags"] = 0x08000000
            res = subprocess.run([out["nvcc"], "--version"], **kwargs)
            m = re.search(r"release (\d+)\.(\d+)", (res.stdout or "") + (res.stderr or ""))
            if m:
                out["version"] = f"{m.group(1)}.{m.group(2)}"
                out["major"] = int(m.group(1))
        except Exception as exc:
            log.debug("nvcc probe failed: %s", exc)
    try:
        out["installed_major"] = updater.cuda_major_of_variant(updater.detect_variant())
    except Exception:
        pass
    if out["major"] and out["installed_major"]:
        out["mismatch"] = out["major"] != out["installed_major"]
    return out


def toolchain() -> dict[str, Any]:
    """What's available to build with — surfaced in the tray before you click."""
    out: dict[str, Any] = {
        "git": shutil.which("git"),
        "cmake": find_cmake(),
        "ninja": find_ninja(),
        "vcvars": str(_vcvars()) if _vcvars() else None,
        "cuda": cuda_toolkit(),
    }
    out["ready"] = bool(out["git"] and out["cmake"] and
                        (sys.platform != "win32" or out["vcvars"]))
    return out


# ── Status ───────────────────────────────────────────────────────────

def patch_setting_name(p: Path) -> str:
    """Settings-safe name of a patch: `0002-foo.patch` -> `0002-foo`, `vendor/0001-x.patch` -> `vendor__0001-x`."""
    return patch_key(p).removesuffix(".patch").replace("/", "__").replace(".", "_")


def patch_requires(p: Path) -> list[str]:
    """Keys of the patches this one needs, from `Requires:` lines in the text before the first diff."""
    out: list[str] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[:30]:
            if line.startswith("diff --git"):
                break
            if line.startswith("Requires:"):
                for req in line.split(":", 1)[1].split(","):
                    r = req.strip()
                    if r:
                        out.append(r)
    except OSError:
        pass
    return out


def _patch_header(p: Path) -> list[str]:
    """The lines before the first diff of a patch file."""
    out: list[str] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines()[:60]:
            if line.startswith("diff --git") or line.startswith("---"):
                break
            out.append(line)
    except OSError:
        pass
    return out


def patch_title(p: Path) -> str:
    """A short name for the tray: the `Title:` line of our patch headers, else the subject of a git mail patch
    without its area prefix, else the file name."""
    head = _patch_header(p)
    for line in head:
        if line.startswith("Title:"):
            return line.split(":", 1)[1].strip()
    for i, line in enumerate(head):
        if line.startswith("Subject:"):
            subj = line.split("]", 1)[-1].strip()
            if i + 1 < len(head) and head[i + 1].startswith(" "):
                subj += " " + head[i + 1].strip()
            subj = subj.split(" : ", 1)[-1]
            return subj if len(subj) <= 46 else subj[:45].rstrip() + "…"
    return p.stem


def patch_description(p: Path) -> str:
    """What the patch does, in a few sentences, from its header."""
    head = _patch_header(p)
    for i, line in enumerate(head):
        if line.startswith("Subject:"):
            subj = line.split("]", 1)[-1].strip()
            if i + 1 < len(head) and head[i + 1].startswith(" "):
                subj += " " + head[i + 1].strip()
            return subj
    text = " ".join(l.strip() for l in head if l.strip() and not l.startswith(("Title:", "Requires:")))
    if text.startswith("Add-on:"):
        text = text[len("Add-on:"):].strip()
    return text if len(text) <= 420 else text[:419].rstrip() + "…"


_SETTING_PATCH_MEMO: dict[tuple, dict[str, str]] = {}

# settings that reach a patched feature without an argv spec or PATCHED_ENV_KNOBS entry of their own: the flag ("--...") telecode
# derives from them, or the environment variable llamacpp/config.py (or load_bench.env_for) sets from them
_SETTING_PATCH_EXTRA: dict[str, str] = {
    "moe_hybrid": "--moe-hybrid-mib",
    "moe_hybrid_auto": "--moe-hybrid-mib",
    "moe_hybrid_auto_headroom_mib": "--moe-hybrid-mib",
    "lmcache_disk_dir": "--lmcache-disk-dir",
    "cuda_pool_trim_mib": "GGML_CUDA_POOL_TRIM_MIB",
    "async_decode": "LLAMA_SERVER_ASYNC_DECODE",
    "moe_threshold": "GGML_CUDA_MOE_THRESHOLD",
    "layer_drop_range": "LLAMA_PRUNE_LAYERS",
    "prune_layers": "LLAMA_PRUNE_LAYERS",
    "layer_prune_ratio": "LLAMA_KEEP_RATIO",
    "keep_ratio": "LLAMA_KEEP_RATIO",
    "fast_load": "LLAMA_FAST_READ",
    "load_readers": "LLAMA_FAST_READ_THREADS",
    "load_chunk_mb": "LLAMA_FAST_READ_CHUNK_MB",
}


def setting_patch_map() -> dict[str, str]:
    """Model / llamacpp setting key -> the name of the patch file that adds what it controls (the flag the setting becomes in
    llamacpp/argv.py, or the environment variable in llamacpp/config.py PATCHED_ENV_KNOBS). The tray shows a setting only while
    its patch is switched on. Read from the patch files themselves (a flag the patch adds is a `+ {"--flag"` line of its
    common/arg.cpp hunk, a variable a quoted "LLAMA_..." / "GGML_..." name on an added line), cached by the files' sizes and
    times."""
    files = patches()
    key = tuple((f.name, f.stat().st_size, int(f.stat().st_mtime)) for f in files if f.is_file())
    if key in _SETTING_PATCH_MEMO:
        return _SETTING_PATCH_MEMO[key]
    flag_patch: dict[str, str] = {}
    env_patch: dict[str, str] = {}
    for f in files:
        if not f.is_file():
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r'^\+.*?\{"(--[a-z0-9][a-z0-9-]*)"', text, re.M):
            flag_patch.setdefault(m.group(1), f.name)
        # every quoted LLAMA_* / GGML_* name on an added line: getenv("..."), and the helpers that wrap it
        for line in re.findall(r'^\+.*$', text, re.M):
            for name in re.findall(r'"((?:LLAMA|GGML)_[A-Z0-9_]+)"', line):
                env_patch.setdefault(name, f.name)
    out: dict[str, str] = {}
    try:
        from llamacpp import argv as _argv
        specs = list(_argv._GLOBAL_FLAG_SPECS) + list(_argv._MODEL_FLAG_SPECS)
    except Exception:
        specs = []
    for setting, flag, _kind in specs:
        flags = [f for f in (flag if isinstance(flag, (tuple, list)) else (flag,)) if isinstance(f, str)]
        # a pair (--x / --no-x) belongs to a patch only when the patch adds both: --swa-full is upstream, --no-swa-full is not
        if flags and all(f in flag_patch for f in flags):
            out.setdefault(setting, flag_patch[flags[0]])
    for setting, ref in _SETTING_PATCH_EXTRA.items():
        src = flag_patch if ref.startswith("--") else env_patch
        if ref in src:
            out.setdefault(setting, src[ref])
    try:
        from llamacpp.config import PATCHED_ENV_KNOBS
        for setting, var, _kind in PATCHED_ENV_KNOBS:
            if var in env_patch:
                out.setdefault(setting, env_patch[var])
    except Exception:
        pass
    _SETTING_PATCH_MEMO.clear()
    _SETTING_PATCH_MEMO[key] = out
    return out


def setting_patch_on(setting: str) -> bool:
    """False when `setting` (a llamacpp / model setting key) belongs to a patch (setting_patch_map) that is switched off or
    gone; True for every other setting."""
    name = setting_patch_map().get(setting)
    if name is None:
        return True
    for p in patches():
        if p.name == name:
            return patch_enabled(p)
    return False


def patch_enabled(p: Path) -> bool:
    """Patches are add-ons: `llamacpp.custom_build.patches.<name>: false` leaves one out of the build.

    Absent means on, so a new patch dropped into the series is built until someone opts out."""
    flags = app_config.get_nested("llamacpp.custom_build.patches", {}) or {}
    return bool(flags.get(patch_setting_name(p), True)) if isinstance(flags, dict) else True


def _applied_record() -> Path:
    """What apply_patches() put into the checkout, written after it: {"head": <commit>, "applied": [keys]}."""
    return source_dir() / ".git" / "telecode-applied.json"


def _union_driver_setup(progress: Progress = _noop) -> None:
    """Let `git apply --3way` keep both sides where two patches add lines at the same place (llamacpp/patch_union.py).

    The driver is configured in the checkout's own .git (config + info/attributes), never in a tracked file."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and (exe.parent / "python.exe").is_file():
        exe = exe.parent / "python.exe"
    driver = Path(__file__).with_name("patch_union.py")
    cmd = f'"{exe.as_posix()}" "{driver.as_posix()}" %O %A %B'
    _git(["config", "merge.telecode-union.name", "telecode patch series: keep both insertions"], progress)
    _git(["config", "merge.telecode-union.driver", cmd], progress)
    info = source_dir() / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "attributes").write_text("* merge=telecode-union\n", encoding="utf-8")


def applied_patches() -> list[str]:
    """Patches whose changes are already present in the working tree.

    apply_patches() records what it applied (with the commit it applied to); that record answers while HEAD is still that
    commit. Without one (a tree patched by hand), git is asked to reverse-apply each patch: if that succeeds the patch is in.
    The reverse check can miss a patch whose lines were merged next to another patch's (the series' patches are
    independent and may add at the same place), which is why the record comes first.
    """
    src = source_dir()
    if not (src / ".git").is_dir():
        return []
    all_patches = patches()
    if not all_patches:
        return []

    rec = _applied_record()
    if rec.is_file():
        try:
            data = json.loads(rec.read_text(encoding="utf-8"))
            if data.get("head") and data.get("head") == _git_out(["rev-parse", "HEAD"]):
                keys = set(data.get("applied") or [])
                return [patch_key(p) for p in all_patches if patch_key(p) in keys]
        except Exception:
            pass

    kwargs: dict[str, Any] = {"cwd": str(src), "capture_output": True, "timeout": 60}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000

    applied_set: set[str] = set()

    # Pass 1: Direct reverse-check (topmost patches or non-overlapping patches succeed directly)
    for p in reversed(all_patches):
        key = patch_key(p)
        try:
            res = subprocess.run(["git", "apply", "--reverse", "--check", str(p)], **kwargs)
            if res.returncode == 0:
                applied_set.add(key)
        except Exception:
            continue

    # Pass 2: Closure over requirements (if a patch is present, its prerequisites are in the tree)
    changed = True
    while changed:
        changed = False
        for p in all_patches:
            key = patch_key(p)
            if key in applied_set:
                for req in patch_requires(p):
                    if req not in applied_set:
                        applied_set.add(req)
                        changed = True

    return [patch_key(p) for p in all_patches if patch_key(p) in applied_set]


def status() -> dict[str, Any]:
    src = source_dir()
    built = _built_binary()
    installed = updater.install_dir() / _exe("llama-server")
    st: dict[str, Any] = {
        "source_dir": str(src),
        "source_present": (src / ".git").is_dir(),
        "origin": _git_out(["remote", "get-url", "origin"]),
        "checked_out": _git_out(["describe", "--tags", "--always"]),
        "head": _git_out(["rev-parse", "--short", "HEAD"]),
        "dirty": bool(_git_out(["status", "--porcelain"])),
        "patch_dir": str(patch_dir()),
        "patches": [patch_key(p) for p in patches()],
        "patches_disabled": [patch_key(p) for p in patches() if not patch_enabled(p)],
        "patches_applied": [],
        "build_dir": str(build_dir()),
        "built_binary": str(built) if built else None,
        "installed_binary": str(installed) if installed.is_file() else None,
        "installed_version": updater.installed_version(),
        "build_is_installed": False,
        "installed_patch": installed_patch_info(),
        "toolchain": toolchain(),
    }
    if st["source_present"]:
        st["patches_applied"] = applied_patches()
    # A release update overlays the same directory, so the custom build can be
    # silently replaced. Compare content rather than trusting a flag.
    if built and installed.is_file():
        st["build_is_installed"] = _same_files(build_artifacts(), installed.parent)
    return st


def _same_files(artifacts: list[Path], target: Path) -> bool:
    """Every built file is the installed one, by size and mtime (the install copies the mtime). The launcher exe alone would
    say yes for another build: it does not change when only a DLL does."""
    try:
        for f in artifacts:
            a, b = f.stat(), (target / f.name).stat()
            if a.st_size != b.st_size or abs(a.st_mtime_ns - b.st_mtime_ns) > 1000:
                return False
    except OSError:
        return False
    return bool(artifacts)


# ── Operations ───────────────────────────────────────────────────────

def _normalize_origin(progress: Progress = _noop) -> None:
    """Force `origin` to the main llama.cpp repo.

    A previous origin is preserved as `fork` rather than dropped: this may be
    a checkout someone also pushes PR branches from, and silently destroying
    their push path to make our fetch tidy would be a poor trade.
    """
    cur = _git_out(["remote", "get-url", "origin"])
    if cur == UPSTREAM_REPO:
        return
    if cur:
        if not _git_out(["remote", "get-url", "fork"]):
            _git(["remote", "add", "fork", cur], progress)
            progress(f"previous origin kept as remote 'fork': {cur}")
        _git(["remote", "set-url", "origin", UPSTREAM_REPO], progress)
    else:
        _git(["remote", "add", "origin", UPSTREAM_REPO], progress)
    progress(f"origin -> {UPSTREAM_REPO}")


def fetch_source(tag: str = "", progress: Progress = _noop) -> dict[str, Any]:
    """Clone or update the checkout and hard-reset to `tag`.

    Empty tag = whatever `updater.fetch_latest_release()` considers current, so
    a patched build tracks the same version the release updater would install.
    Always resets: a patched tree is disposable, the patches are the artifact.
    """
    src = source_dir()
    src.parent.mkdir(parents=True, exist_ok=True)

    if not (src / ".git").is_dir():
        progress(f"cloning {UPSTREAM_REPO} -> {src}")
        # Full history is not needed and costs ~1.5 GB; tags are, for checkout.
        # --progress because git prints none of it when stderr is not a TTY,
        # which makes a multi-minute clone look like a hang.
        rc = _run(["git", "clone", "--progress", "--filter=blob:none",
                   UPSTREAM_REPO, str(src)],
                  src.parent, progress, timeout=3600)
        if rc != 0:
            return {"ok": False, "error": f"clone failed (exit {rc})"}
    else:
        # `origin` is always the main repo. A checkout living in a normal
        # projects folder tends to acquire someone's fork as origin, and then
        # "latest upstream release" quietly means "latest tag that fork
        # happens to have" — which is exactly what was happening here.
        _normalize_origin(progress)
        progress("fetching tags from origin")
        if _git(["fetch", "--progress", "--tags", "--force", "origin"],
                progress, timeout=1800) != 0:
            return {"ok": False, "error": f"fetch from {UPSTREAM_REPO} failed"}

    target = tag.strip()
    if not target:
        series_json = patch_dir() / "series.json"
        if series_json.is_file():
            try:
                with open(series_json, "r", encoding="utf-8") as f:
                    target = json.load(f).get("tag", "").strip()
            except Exception:
                pass
    if not target:
        progress("resolving latest release tag")
        try:
            import asyncio
            rel = asyncio.run(updater.fetch_latest_release())
            target = (rel or {}).get("tag_name", "") or ""
        except Exception as exc:
            # Deliberately NOT falling back to origin/master. Master is ahead of
            # the newest release, may not build, and the patch may not apply to
            # it — and the user asked for "latest release", so quietly building
            # something else is worse than stopping. Name a tag to override.
            return {"ok": False,
                    "error": f"could not resolve the latest release tag ({exc}). "
                             f"Set Upstream Tag explicitly to build a known version."}
    if not target:
        return {"ok": False,
                "error": "no release tag resolved; set Upstream Tag explicitly"}
    progress(f"latest release resolves to {target}")

    progress(f"checking out {target}")
    if _git(["checkout", "--force", target], progress) != 0:
        return {"ok": False, "error":
                f"checkout {target} failed — the tag may not exist upstream"}
    _git(["reset", "--hard"], progress)
    _git(["clean", "-fd"], progress)
    try:
        _applied_record().unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True, "tag": target, "head": _git_out(["rev-parse", "--short", "HEAD"])}


def apply_patches(progress: Progress = _noop) -> dict[str, Any]:
    """Apply the series. A --check failure means the patch no longer fits —
    usually because it landed upstream. That's a result, not an error to hide."""
    src = source_dir()
    if not (src / ".git").is_dir():
        return {"ok": False, "error": "no source checkout — fetch first"}

    series = patches()
    if not series:
        return {"ok": True, "applied": [], "note": "no patches in the series"}

    applied: list[str] = []
    skipped: list[str] = []
    failed: list[dict[str, str]] = []
    already = set(applied_patches())
    left_out: set[str] = set()  # switched off in the settings, or depending on one that is
    union_ready = False

    for p in series:
        key = patch_key(p)
        if not patch_enabled(p):
            progress(f"-- {key}: disabled in settings, skipping")
            skipped.append(key)
            left_out.add(key)
            continue
        missing = [r for r in patch_requires(p) if r not in applied and r not in already]
        if missing and all(r in left_out for r in missing):
            # the user turned the required patch off: this one cannot go in either, which is not a failure
            progress(f"-- {key}: needs {', '.join(missing)}, which is disabled in settings, skipping")
            skipped.append(key)
            left_out.add(key)
            continue
        if missing:
            progress(f"!! {key} needs {', '.join(missing)}, which is not applied (disabled or failed) - skipping")
            failed.append({"patch": key, "reason": f"requires {', '.join(missing)}"})
            continue
        if key in already:
            progress(f"-- {key}: already applied, skipping")
            skipped.append(key)
            continue
        progress(f"-- {key}")
        if not union_ready:
            _union_driver_setup(progress)
            union_ready = True
        # --3way: a patch written against the clean tag still goes in after others that added lines next to its own (the
        # union driver keeps both); it also keeps the index in step, which the next --3way apply needs
        if _git(["apply", "--3way", "--whitespace=nowarn", str(p)], progress) != 0:
            progress(f"!! {key} does not apply: upstreamed, bit-rotted, or it changes the same lines as an earlier patch")
            failed.append({"patch": key, "reason": "does not apply"})
            # leave no conflict markers behind: back to the tag, then the patches that went in
            _git(["reset", "--hard"], progress)
            _git(["clean", "-fd"], progress)
            for q in series:
                if patch_key(q) in already or patch_key(q) in applied:
                    _git(["apply", "--3way", "--whitespace=nowarn", str(q)], progress)
            continue
        applied.append(key)

    try:
        _applied_record().write_text(json.dumps({"head": _git_out(["rev-parse", "HEAD"]),
                                                 "applied": sorted(set(applied) | already)}), encoding="utf-8")
    except OSError:
        pass
    return {"ok": not failed, "applied": applied, "skipped": skipped, "failed": failed}


def build(progress: Progress = _noop, *, cuda: Optional[bool] = None,
          jobs: int = 0) -> dict[str, Any]:
    """Configure + build. CUDA defaults to whatever variant the updater would
    have installed, so a patched build matches the release it replaces."""
    src = source_dir()
    if not src.is_dir():
        return {"ok": False, "error": "no source checkout — fetch first"}
    tc = toolchain()
    if not tc["ready"]:
        return {"ok": False, "error": f"toolchain incomplete: {tc}"}

    if cuda is None:
        # Absent key means ON. A CPU-only build silently installed over a CUDA
        # release is a large, hard-to-notice regression, so the safe default is
        # the expensive one; the updater's variant only decides when there is
        # no GPU to build for at all.
        cfg_cuda = app_config.get_nested("llamacpp.custom_build.cuda", None)
        if cfg_cuda is None:
            cuda = True
        else:
            cuda = bool(cfg_cuda)
    if not jobs:
        jobs = max(1, (os.cpu_count() or 4) - 2)

    bdir = build_dir()
    cmake = tc["cmake"]
    gen = ["-G", "Ninja"] if tc["ninja"] else []
    cfg_args = [
        cmake, "-B", str(bdir), "-S", str(src), *gen,
        "-DCMAKE_BUILD_TYPE=Release",
        f"-DGGML_CUDA={'ON' if cuda else 'OFF'}",
        "-DLLAMA_BUILD_TESTS=OFF",
        "-DLLAMA_BUILD_EXAMPLES=OFF",
    ]
    # the checkout is shallow, so llama.cpp's own build number (git rev-list --count) would be the
    # few commits fetched ("b68"); take it from the release tag the checkout sits on instead
    tag = _git_out(["describe", "--tags", "--exact-match", "HEAD"]).strip()
    if tag[:1] == "b" and tag[1:].isdigit():
        cfg_args.append(f"-DLLAMA_BUILD_NUMBER={tag[1:]}")
    if cuda:
        cu = tc["cuda"]
        if not cu["nvcc"]:
            return {"ok": False, "error": "GGML_CUDA is on but no nvcc on PATH — "
                                          "install the CUDA toolkit, or turn CUDA off"}
        if cu["mismatch"]:
            return {"ok": False, "error":
                    f"CUDA toolkit {cu['version']} would link against cudart "
                    f"{cu['major']}, but the installed llama.cpp is a CUDA "
                    f"{cu['installed_major']} build and ships that runtime. Installing "
                    f"the result would produce a binary that cannot start. Install a "
                    f"matching toolkit, or turn CUDA off."}
        # Build only for the GPU that is actually here. The release zips are fat
        # binaries covering every arch; we are not shipping this one anywhere, so
        # native is both faster to compile and smaller.
        cfg_args.append("-DCMAKE_CUDA_ARCHITECTURES=native")
        progress(f"CUDA toolkit {cu['version']} (arch: native)")
    build_args = [cmake, "--build", str(bdir), "--config", "Release",
                  "--target", *_BUILD_TARGETS, "-j", str(jobs)]

    # nvcc and cl write their intermediates (tmpxft_*.ii, *.cudafe1.gpu: up to
    # ~2 GB per CUDA source) to %TMP%. On the system drive that was ~10 GB of
    # SSD writes a day during build loops, plus System Restore copies of the
    # churn. Keep them next to the build output instead; emptied per build in
    # case a killed compiler left files behind.
    build_tmp = bdir / "tmp"
    shutil.rmtree(build_tmp, ignore_errors=True)
    build_tmp.mkdir(parents=True, exist_ok=True)

    _incomplete_path().write_text(time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="utf-8")
    if sys.platform == "win32":
        # cl.exe only exists on PATH inside a vcvars shell, so the whole
        # configure+build has to run in one cmd. Assert VSCMD_VER — a silently
        # failed vcvars otherwise looks like "no CMAKE_CXX_COMPILER".
        bat = bdir.parent / "telecode-build.bat"
        bat.parent.mkdir(parents=True, exist_ok=True)
        ver = _configured_msvc(bdir, Path(tc["vcvars"]))
        vcvars_args = f" -vcvars_ver={ver}" if ver else ""
        if ver:
            progress(f"MSVC toolset {ver} (the one the build folder was configured with)")
        lines = [
            "@echo off",
            f'call "{tc["vcvars"]}"{vcvars_args} >nul',
            'if "%VSCMD_VER%"=="" ( echo VCVARS_FAILED & exit /b 90 )',
            "echo VSCMD_VER=%VSCMD_VER%",
            f'set "TMP={build_tmp}"',
            f'set "TEMP={build_tmp}"',
            " ".join(f'"{a}"' if " " in a else a for a in cfg_args),
            "if errorlevel 1 ( echo CONFIGURE_FAILED & exit /b 91 )",
            " ".join(f'"{a}"' if " " in a else a for a in build_args),
            "if errorlevel 1 ( echo BUILD_FAILED & exit /b 92 )",
            "echo BUILD_OK",
        ]
        bat.write_text("\r\n".join(lines) + "\r\n", encoding="ascii")
        rc = _run(["cmd", "/c", str(bat)], src, progress, timeout=7200)
    else:
        env = dict(os.environ, TMPDIR=str(build_tmp))
        rc = _run(cfg_args, src, progress, timeout=1800, env=env)
        if rc == 0:
            rc = _run(build_args, src, progress, timeout=7200, env=env)

    if rc != 0:
        return {"ok": False, "error": f"build failed (exit {rc})"}
    built = _built_binary()
    if not built:
        return {"ok": False, "error": "build reported success but no llama-server was produced"}
    _incomplete_path().unlink(missing_ok=True)
    progress(f"built {built}")
    return {"ok": True, "binary": str(built), "cuda": cuda}


MARKER = ".telecode-patched.json"


def _marker_path() -> Path:
    return updater.install_dir() / MARKER


def installed_patch_info() -> dict[str, Any]:
    """What the *installed* binary is, patch-wise.

    A build number cannot answer this — a patched b10775 and a stock b10775
    report the same version. So install() records the sha256 of what it wrote,
    and this compares it against the binary that is actually there now. That
    comparison is the whole point: the release updater overlays the same
    directory and would otherwise leave a stale marker claiming "patched" over
    a stock binary it just installed.
    """
    binp = updater.install_dir() / _exe("llama-server")
    out: dict[str, Any] = {"patched": False, "patches": [], "tag": "", "reason": ""}
    if not binp.is_file():
        out["reason"] = "no installed binary"
        return out
    mp = _marker_path()
    if not mp.is_file():
        out["reason"] = "stock (no patch marker)"
        return out
    try:
        rec = json.loads(mp.read_text(encoding="utf-8"))
    except Exception:
        out["reason"] = "unreadable marker"
        return out
    files = rec.get("files") or {}
    if not files:
        out["reason"] = "stock (marker predates per-file verification)"
        return out
    for name, digest in files.items():
        f = updater.install_dir() / name
        if not f.is_file() or _sha256(f) != digest:
            # One replaced file is enough: a release update overlays the whole
            # directory, and a partially-overwritten install is not "patched".
            out["reason"] = f"stock ({name} replaced since it was patched)"
            return out
    # A short, stable identity for exactly these binaries. Derived from the
    # per-file digests rather than the git commit, because the commit does not
    # change when the patch series does — two builds at the same tag with
    # different patches applied would otherwise be indistinguishable. Naming
    # the patches instead does not scale: a vendored fork is ten of them, and
    # the list is longer than the card.
    payload = "\n".join(f"{n}:{d}" for n, d in sorted(files.items()))
    out["build_id"] = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    out.update(patched=True, patches=rec.get("patches") or [],
               tag=rec.get("tag") or "", commit=rec.get("commit") or "",
               reason="")
    return out


def build_patched(progress: Progress = _noop, *, tag: str = "") -> dict[str, Any]:
    """fetch -> apply -> build, as one action.

    Split into three buttons originally; that exposed an ordering the user has
    no reason to care about, and every intermediate state is either useless or
    a bug. Failures still stop at the step that failed and say which.
    """
    progress("== fetch / reset source")
    res = fetch_source(tag, progress)
    if not res.get("ok"):
        return {"ok": False, "step": "fetch", "error": res.get("error")}

    progress("== apply patches")
    ap = apply_patches(progress)
    if not ap.get("ok"):
        return {"ok": False, "step": "apply", "error": "one or more patches did not apply",
                "failed": ap.get("failed") or []}

    progress("== build")
    bd = build(progress)
    if not bd.get("ok"):
        return {"ok": False, "step": "build", "error": bd.get("error")}

    return {"ok": True, "tag": res.get("tag"), "head": res.get("head"),
            "applied": ap.get("applied") or [], "skipped": ap.get("skipped") or [],
            "binary": bd.get("binary"), "cuda": bd.get("cuda")}


def build_artifacts() -> list[Path]:
    """Every binary the build produced, next to llama-server."""
    built = _built_binary()
    if not built:
        return []
    out: list[Path] = []
    for f in sorted(built.parent.iterdir()):
        if not f.is_file():
            continue
        if sys.platform == "win32":
            if f.suffix.lower() in (".exe", ".dll"):
                out.append(f)
        elif f.suffix.lower() in ("", ".so", ".dylib") or ".so." in f.name:
            out.append(f)
    return out


def _probe_commit(binary: Path) -> str:
    """The commit `<binary> --version` reports, or '' if it will not run."""
    try:
        kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": 30}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000
        res = subprocess.run([str(binary), "--version"], **kwargs)
        m = re.search(r"commit\s+([0-9a-f]{7,40})",
                      (res.stdout or "") + (res.stderr or ""))
        return m.group(1) if m else ""
    except Exception:
        return ""


def _cuda_runtime_dlls() -> list[Path]:
    """The toolkit's cudart / cublas DLLs of the CUDA major the build links against.

    The built kernels need a runtime at least as new as the toolkit that compiled them; a folder that still holds the
    runtime of an older release of the same major fails at the first kernel launch ("shared object initialization failed").
    """
    if sys.platform != "win32":
        return []
    tk = cuda_toolkit()
    if not tk.get("nvcc") or not tk.get("major"):
        return []
    bin_dir = Path(tk["nvcc"]).resolve().parent
    for d in (bin_dir / "x64", bin_dir):
        found = [f for pat in ("cudart64_*.dll", "cublas64_*.dll", "cublasLt64_*.dll") for f in d.glob(pat)
                 if f.stem.split("_")[-1] == str(tk["major"])]
        if found:
            return found
    return []


def _incomplete_path() -> Path:
    """Exists from the start of a build until it succeeds."""
    return build_dir() / ".telecode-build-incomplete"


def install(progress: Progress = _noop) -> dict[str, Any]:
    """Overlay the built binaries onto the install dir, snapshotting what they
    replace into `.bak-<ts>/` — the same mechanism release installs use, so the
    tray's existing Restore works on a custom build too."""
    built = _built_binary()
    if not built:
        return {"ok": False, "error": "nothing built yet"}

    if _incomplete_path().is_file():
        return {"ok": False, "error": "the last build did not finish, so the build folder can hold files of two builds. "
                                      "Build again, then install."}

    target = updater.install_dir()
    if not target.is_dir():
        return {"ok": False, "error": f"install dir does not exist: {target}"}

    # Probe BEFORE anything is copied. This labels the backup with the version
    # being replaced, which is what Version Manager shows next to it; reading it
    # afterwards would stamp every backup with the version that just replaced it.
    outgoing_version = updater.installed_version() or "unknown"

    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = target / f".bak-{ts}"
    backup.mkdir(parents=True, exist_ok=True)

    artifacts = build_artifacts()
    if not artifacts:
        shutil.rmtree(backup, ignore_errors=True)
        return {"ok": False, "error": "no artifacts found next to the built binary"}
    artifacts = artifacts + [f for f in _cuda_runtime_dlls() if f.name.lower() not in {a.name.lower() for a in artifacts}]

    # Everything llama.cpp-owned that our build does not produce is stale the
    # moment our DLLs land: a b10775 ggml-base.dll enumerates the backend DLLs
    # sitting next to it, and the release ships 15 ggml-cpu-* variants we do
    # not rebuild. Loading one of those into our base is an ABI mismatch that
    # `--version` cannot catch, because that path never loads a CPU backend.
    # Move them into the backup rather than leave them: a stale binary that
    # crashes at model load is worse than a missing one, and Restore (or
    # Update Now) brings the whole release back.
    ours = {f.name.lower() for f in artifacts}
    stale: list[Path] = []
    for f in target.iterdir():
        if not f.is_file() or f.suffix.lower() not in _LIB_SUFFIXES:
            continue
        n = f.name.lower()
        if n in ours or not n.startswith(_OWNED_PREFIXES):
            continue
        stale.append(f)

    copied: list[str] = []
    quarantined: list[str] = []
    digests: dict[str, str] = {}

    def _rollback(reason: str) -> None:
        log.warning("patched install rolled back (%s): restoring %d copied + "
                    "%d quarantined file(s)", reason, len(copied), len(quarantined))
        progress(f"!! {reason} — rolling back {len(copied)} file(s)")
        # The lock that stopped the install can still be held while we undo it (seen 2026-12-04: a `--help` probe of the
        # binary held its DLLs for a moment). A rollback that raises leaves two builds mixed in one folder, so each file
        # is retried, and when one still cannot be put back the backup is KEPT: it is the only copy of the old build.
        left: list[str] = []
        for name in copied + quarantined:
            b = backup / name
            for attempt in range(20):
                try:
                    if b.is_file():
                        shutil.copy2(b, target / name)
                    elif name in copied:
                        (target / name).unlink(missing_ok=True)
                    break
                except PermissionError:
                    time.sleep(0.5)
            else:
                left.append(name)
        if left:
            log.error("patched install rollback incomplete, %d file(s) still locked: %s. The old build is in %s: "
                      "use Version Manager -> Restore on it.", len(left), ", ".join(left), backup.name)
            progress(f"!! rollback incomplete ({', '.join(left)} locked): restore {backup.name} from Version Manager")
            return
        shutil.rmtree(backup, ignore_errors=True)

    try:
        for f in stale:
            shutil.copy2(f, backup / f.name)
            f.unlink()
            quarantined.append(f.name)
        if quarantined:
            log.info("patched install: quarantined %d stale file(s) into %s: %s",
                     len(quarantined), backup.name, ", ".join(quarantined))
            progress(f"moved {len(quarantined)} stale file(s) into the backup: "
                     + ", ".join(quarantined[:6])
                     + ("…" if len(quarantined) > 6 else ""))
        for f in artifacts:
            d = target / f.name
            if d.is_file():
                shutil.copy2(d, backup / f.name)
            copied.append(f.name)  # before the copy: one that fails half way must be rolled back too
            shutil.copy2(f, d)
            digests[f.name] = _sha256(d)
    except PermissionError as exc:
        # Windows will not let you overwrite a loaded exe or DLL. Failing
        # halfway leaves a mix of two builds, which is worse than not starting,
        # so undo everything and say what to do.
        _rollback(f"{exc.filename or 'a file'} is locked")
        return {"ok": False, "error":
                "llama-server is running — Windows locks its exe and DLLs. "
                "Stop it (tray: llama.cpp -> Stop, or let it idle-unload) and "
                "install again. Nothing was changed."}
    except OSError as exc:
        _rollback(f"copy failed: {exc}")
        return {"ok": False, "error": f"install failed: {exc}. Nothing was changed."}

    log.info("patched install: replaced %d file(s) in %s; originals in %s",
             len(copied), target, backup.name)
    progress(f"installed {len(copied)} files: " + ", ".join(copied))

    # Verify by running it. The failure this catches is specific and was real:
    # a launcher exe from one build sitting on another build's DLLs starts,
    # prints a version, and reports the OLD commit — so "it ran" proves nothing
    # and only the commit does.
    want = _git_out(["rev-parse", "HEAD"])
    got = _probe_commit(target / _exe("llama-server"))
    if not got or not (want.startswith(got) or got.startswith(want[:len(got)])):
        _rollback(f"installed binary reports commit {got or '(would not run)'}, "
                  f"expected {want[:9]}")
        return {"ok": False, "error":
                f"install verification failed: the installed binary reports "
                f"commit {got or '(it would not run)'}, not {want[:9]}. "
                f"Rolled back."}
    progress(f"verified: installed binary reports commit {got}")

    # Same marker updater.restore_backup() reads, so this is listed and restored
    # exactly like a release backup — a custom build is undone by Version
    # Manager -> Restore, no separate mechanism. Kept on success on purpose:
    # it is the undo path, not scratch. Only a FAILED install removes it,
    # because then nothing was changed and it would describe nothing.
    try:
        (backup / ".telecode-version").write_text(outgoing_version, encoding="utf-8")
    except OSError:
        pass

    # Record what we wrote so installed_patch_info() can tell a patched binary
    # from a stock one of the same build number.
    try:
        _marker_path().write_text(json.dumps({
            "tag": _git_out(["describe", "--tags", "--always"]),
            "head": _git_out(["rev-parse", "--short", "HEAD"]),
            "patches": applied_patches(),
            "commit": got,
            "files": digests,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }, indent=2), encoding="utf-8")
    except OSError as exc:
        progress(f"!! could not write {MARKER}: {exc}")

    log.info("patched install complete: b%s (%s), backup kept at %s — "
             "Version Manager -> Restore reverses this",
             _git_out(["describe", "--tags", "--always"]), got, backup)
    # Validate the new build against telecode's emitted flags (logged to
    # cli_audit.log). Reported, never acted on: Version Manager -> Restore is
    # the undo if it found problems.
    audit: dict[str, Any] = {}
    try:
        from llamacpp import flag_audit
        audit = flag_audit.audit_after_install(str(target / _exe("llama-server")))
        progress(f"{'' if audit.get('ok') else '!! '}{audit.get('summary', '')}")
    except Exception as exc:
        progress(f"!! post-install flag audit skipped: {exc}")
    return {"ok": True, "installed": copied, "quarantined": quarantined,
            "backup": str(backup), "audit": audit}
