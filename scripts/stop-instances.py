"""Stop every JiuwenSwarm and gallery instance this checkout started.

    python stop-instances.py --jws <checkout> --gallery <serve-gallery.py> [--list]

An instance is any process started from <checkout>/.venv that runs JiuwenSwarm
(jiuwenswarm-start, python -m jiuwenswarm..., python -m agent_gateway...) or the
gallery script, plus everything those processes started (the web frontend, the
resident worker). Foreground `just dev` runs, detached `just dev debug` runs and
`just gallery` servers are all found this way, including ones whose terminal is gone.
Processes from other checkouts and other Pythons are left alone.

The detached debug service is stopped first with jiuwenswarm-stop, which shuts its
resident worker down cleanly. Whatever is left gets SIGTERM, then SIGKILL after a
grace period. --list only prints what would be stopped.
"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

import psutil

GRACE = 10.0  # seconds between SIGTERM and SIGKILL


def _resolve(arg: str, cwd: str | None) -> str:
    path = Path(arg)
    if not path.is_absolute() and cwd:
        path = Path(cwd) / path
    return os.path.normpath(str(path))


def _is_instance(proc: psutil.Process, venv_bin: str, gallery: str) -> bool:
    try:
        argv = proc.cmdline()
        cwd = proc.cwd()
    except (psutil.Error, OSError):
        return False
    if not argv or not _resolve(argv[0], cwd).startswith(venv_bin + os.sep):
        return False
    rest = argv[1:]
    if any(_resolve(a, cwd) == gallery for a in rest if a.endswith(".py")):
        return True
    for i, arg in enumerate(rest):
        if arg == "-m" and i + 1 < len(rest) and rest[i + 1].split(".")[0] in ("jiuwenswarm", "agent_gateway"):
            return True
        if Path(arg).name.startswith("jiuwenswarm-"):
            return True
    return False


def find(jws: Path, gallery: Path) -> list[psutil.Process]:
    venv_bin = os.path.normpath(str(jws / ".venv" / "bin"))
    gallery_path = os.path.normpath(str(gallery))
    me = psutil.Process()
    skip = {me.pid, *(p.pid for p in me.parents())}
    roots = [p for p in psutil.process_iter() if p.pid not in skip and _is_instance(p, venv_bin, gallery_path)]
    found: dict[int, psutil.Process] = {}
    for proc in roots:
        found[proc.pid] = proc
        try:
            for child in proc.children(recursive=True):
                if child.pid not in skip:
                    found[child.pid] = child
        except psutil.Error:
            pass
    return sorted(found.values(), key=lambda p: p.pid)


def describe(proc: psutil.Process) -> str:
    try:
        return f"{proc.pid:>7}  {' '.join(proc.cmdline())[:160]}"
    except psutil.Error:
        return f"{proc.pid:>7}  (gone)"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jws", type=Path, required=True)
    parser.add_argument("--gallery", type=Path, required=True)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    jws, gallery = args.jws.resolve(), args.gallery.resolve()

    if args.list:
        procs = find(jws, gallery)
        print("\n".join(map(describe, procs)) if procs else "no instances running")
        return 0

    stopper = jws / ".venv" / "bin" / "jiuwenswarm-stop"
    if stopper.is_file():
        # The debug launcher's own stop: graceful, and it also ends the resident worker.
        subprocess.run([str(stopper)], cwd=jws, check=False)

    procs = find(jws, gallery)
    if not procs:
        print("no instances running")
        return 0
    for proc in procs:
        print("stopping", describe(proc).strip())
        try:
            proc.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(procs, timeout=GRACE)
    for proc in alive:
        print("killing ", describe(proc).strip())
        try:
            proc.kill()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(alive, timeout=3)
    if alive:
        print("still running: " + ", ".join(str(p.pid) for p in alive), file=sys.stderr)
        return 1
    print(f"stopped {len(procs)} process(es)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
