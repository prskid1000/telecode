"""Watch the memory in use on the first NVIDIA GPU (and / or the server's RAM) and kill a process above a limit.

A GPU whose dedicated memory runs full can hard-crash a machine (Windows WDDM), killing a model server costs only a reload.
Run it next to any test that loads a model; it counts the WHOLE GPU (other programs included), like nvidia-smi.
--ram-limit-mib watches the working set of every process named --kill instead (or as well): the owner's 25 GB ceiling for the
server's RAM is a hard limit for tests (e.g. HiDraft's far pages), so a run that passes it is killed, not left to page.

usage: python tools/vram_guard.py --limit-mib 11750 [--ram-limit-mib 25000] [--kill llama-server.exe] [--log guard.log] [--interval 1.0]
                                  [--stop-file guard.stop]
  --limit-mib       kill above this many MiB of GPU memory in use (nvidia-smi MiB; Task Manager shows GiB: 11.5 GiB = 11776 MiB)
  --ram-limit-mib   kill a --kill process whose working set passes this many MiB (Windows: tasklist "Mem Usage")
  --kill        image name to kill (default llama-server.exe)
  --stop-file   the guard ends when this file appears (one left over from an earlier run is removed at the start)
Ten readings in a row without an answer print an alarm: the limit is not being watched then.
"""
import argparse
import os
import shutil
import subprocess
import sys
import time


def used_mib() -> int | None:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        return int(float(out.stdout.strip().splitlines()[0]))
    except Exception:
        return None


def ram_mib(image: str) -> dict[int, int]:
    """working set in MiB per pid of the processes named image (Windows tasklist; elsewhere ps rss)"""
    out = {}
    try:
        if sys.platform == "win32":
            r = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10)
            for line in r.stdout.splitlines():
                f = [x.strip('"') for x in line.split('","')]
                if len(f) >= 5 and f[1].isdigit():
                    out[int(f[1])] = int("".join(c for c in f[4] if c.isdigit()) or 0) // 1024
        else:
            r = subprocess.run(["ps", "-C", image, "-o", "pid=,rss="], capture_output=True, text=True, timeout=10)
            for line in r.stdout.splitlines():
                pid, rss = line.split()
                out[int(pid)] = int(rss) // 1024
    except Exception:
        pass
    return out


def kill_pid(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        subprocess.run(["kill", "-9", str(pid)], capture_output=True)


def kill(image: str) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/IM", image], capture_output=True)
    else:
        subprocess.run(["pkill", "-9", "-f", image], capture_output=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit-mib", type=int, default=0)
    ap.add_argument("--ram-limit-mib", type=int, default=0)
    ap.add_argument("--kill", default="llama-server.exe")
    ap.add_argument("--log", default="")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--stop-file", default="")
    a = ap.parse_args()
    if not a.limit_mib and not a.ram_limit_mib:
        ap.error("give --limit-mib and / or --ram-limit-mib")
    if a.limit_mib and used_mib() is None:
        print("nvidia-smi is not available", file=sys.stderr)
        return 2
    if a.stop_file and os.path.exists(a.stop_file):
        os.remove(a.stop_file)
        print(f"removed a stale stop file: {a.stop_file}", file=sys.stderr, flush=True)
    log = open(a.log, "a", encoding="utf-8") if a.log else None

    def emit(line: str, alarm: bool) -> None:
        if log:
            log.write(line + "\n")
            log.flush()
        elif alarm:
            print(line, flush=True)

    peak = 0
    unread = 0
    ram_peak: dict[int, int] = {}
    while not (a.stop_file and os.path.exists(a.stop_file)):
        if a.limit_mib:
            used = used_mib()
            unread = unread + 1 if used is None else 0
            if unread and unread % 10 == 0:
                msg = f"{time.strftime('%H:%M:%S')} ALARM: no GPU memory reading for {unread} samples, the limit is not being watched"
                emit(msg, True)
                if log:
                    print(msg, flush=True)
            if used is not None:
                peak = max(peak, used)
                line = f"{time.strftime('%H:%M:%S')} used {used} MiB peak {peak} MiB"
                over = used > a.limit_mib
                if over:
                    line += f"  LIMIT {a.limit_mib} passed: killing {a.kill}"
                    kill(a.kill)
                emit(line, over)
        if a.ram_limit_mib:
            for pid, ws in ram_mib(a.kill).items():
                ram_peak[pid] = max(ram_peak.get(pid, 0), ws)
                if ws > a.ram_limit_mib:
                    emit(f"{time.strftime('%H:%M:%S')} RAM pid {pid} {ws} MiB (peak {ram_peak[pid]}) passed {a.ram_limit_mib}: killed", True)
                    kill_pid(pid)
        time.sleep(a.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
