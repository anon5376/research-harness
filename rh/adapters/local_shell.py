"""Local-shell worker. The supervisor starts a detached runner that executes the job's command in its write root
and writes the exit code atomically, so a supervisor restart neither kills the job nor loses its result.

    python3 -I rh/adapters/local_shell.py exec --dir RUN_DIR --cwd CWD [--lock L --max-load X --max-wait S] -- CMD...
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def start(run_dir, cwd, command, heavy=False, lease_cfg=None, python=sys.executable):
    """Start the runner detached (own session) and return its pid."""
    run_dir, cwd = Path(run_dir), Path(cwd)
    run_dir.mkdir(parents=True, exist_ok=True)
    cwd.mkdir(parents=True, exist_ok=True)
    for stale in ("exit", "exit.tmp"):
        (run_dir / stale).unlink(missing_ok=True)
    argv = [python, "-I", str(Path(__file__).resolve()), "exec", "--dir", str(run_dir), "--cwd", str(cwd)]
    if heavy:
        lc = lease_cfg or {}
        argv += ["--lock", str(lc["lock"]), "--max-load", str(lc.get("max_load", 10.0)),
                 "--max-wait", str(lc.get("max_wait", 600))]
    argv += ["--", *command]
    detached = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
                if os.name == "nt" else {"start_new_session": True})
    with open(run_dir / "out.log", "ab") as log:
        p = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             **detached)
    (run_dir / "runner.json").write_text(json.dumps({"pid": p.pid, "argv": command}), encoding="utf-8")
    return p.pid


def poll(run_dir, pid):
    """Read a saved exit, or report running, orphaned (POSIX group still working), or vanished."""
    f = Path(run_dir) / "exit"
    if f.is_file():
        return {"state": "exited", "exit": int(f.read_text(encoding="utf-8").strip())}
    if _alive(pid):
        return {"state": "running"}
    if not f.is_file():
        if os.name != "nt" and pid and pid > 0 and not _group_stopped(pid, 0):
            return {"state": "orphaned"}
        return {"state": "vanished"}
    return {"state": "exited", "exit": int(f.read_text(encoding="utf-8").strip())}


def tail(run_dir, lines=5):
    p = Path(run_dir) / "out.log"
    return p.read_text(errors="replace", encoding="utf-8").splitlines()[-lines:] if p.is_file() else []


def read_log(run_dir, tail_lines=None):
    """Return all lines (or the last `tail_lines`) from out.log."""
    p = Path(run_dir) / "out.log"
    if not p.is_file():
        return []
    lines = p.read_text(errors="replace", encoding="utf-8").splitlines()
    return lines[-tail_lines:] if tail_lines and tail_lines > 0 else lines


@contextmanager
def control_lock(run_dir):
    """Serialize a kill and its receipt with collection of the same local run."""
    from rh import oslock

    run_dir.mkdir(parents=True, exist_ok=True)
    fd = oslock.try_lock(run_dir / "control.lock")
    try:
        yield
    finally:
        oslock.unlock(fd)


def terminate(run_dir, pid, grace=2.0):
    """Stop a live local command. Only the runner publishes a command exit record."""
    exit_file = Path(run_dir) / "exit"
    if not pid or pid < 0 or exit_file.is_file() or not _alive(pid):
        return {"killed": False, "was_alive": False}
    if os.name == "nt":
        result = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        if result.returncode:
            raise OSError(f"taskkill failed for runner {pid} (exit {result.returncode})")
        exit_code = -9
    else:
        exit_code = None
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 1.0)):
            try:
                os.killpg(pid, sig)
            except ProcessLookupError:
                break
            exit_code = -int(sig)
            if _group_stopped(pid, wait):
                break
        else:
            raise OSError(f"process group {pid} is still active after SIGKILL")
        if exit_code is None:
            return {"killed": False, "was_alive": False}
    # A natural exit published during the signal race still belongs to the command.
    if exit_file.is_file():
        return {"killed": False, "was_alive": True}
    return {"killed": True, "was_alive": True, "exit": exit_code}


def _group_stopped(pid, timeout):
    """Wait up to timeout seconds for every member of a POSIX group to stop executing."""
    deadline = time.monotonic() + timeout
    while True:
        # A group's leader can exit before its workers. Read membership without signalling a stale group.
        try:
            rows = subprocess.check_output(["ps", "-A", "-o", "pgid=,stat="], encoding="utf-8", timeout=2)
        except subprocess.SubprocessError as error:
            raise OSError(f"could not check process group {pid}") from error
        members = (line.split() for line in rows.splitlines() if line.strip())
        if not any(group == str(pid) and not state.startswith("Z") for group, state in members):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(remaining, 0.1))


def _alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        return _windows_alive(pid)
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)  # reap our own child if it exited
        if done == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _windows_alive(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.WinError(ctypes.get_last_error())
        if error.winerror == 87:  # no such process
            return False
        if error.winerror == 5:  # protected process: do not declare it dead
            return True
        raise error
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value == 259  # STILL_ACTIVE
    finally:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def _exec(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="local_shell exec")
    ap.add_argument("--dir", required=True)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--lock")
    ap.add_argument("--max-load", type=float, default=10.0)
    ap.add_argument("--max-wait", type=float, default=600)
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if a.lock:
        sys.path.insert(0, str(_ROOT))
        from rh import lease
        code = _run_in(a.cwd, lambda: lease.run(cmd, "local-shell", lock_path=Path(a.lock), max_load=a.max_load,
                                                 max_wait=a.max_wait))
    else:
        code = _run_in(a.cwd, lambda: subprocess.run(cmd).returncode)
    tmp = Path(a.dir) / "exit.tmp"
    tmp.write_text(str(code), encoding="utf-8")
    tmp.replace(Path(a.dir) / "exit")
    return 0


def _run_in(cwd, fn):
    os.chdir(cwd)
    try:
        return fn()
    except FileNotFoundError:
        return 127


if __name__ == "__main__":
    if sys.argv[1:2] == ["exec"]:
        sys.exit(_exec(sys.argv[2:]))
    sys.exit("usage: local_shell.py exec --dir D --cwd C [--lock L ...] -- CMD...")
