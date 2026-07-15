"""Kairos server supervisor — single-instance, auto-restart.

Keeps exactly ONE uvicorn serving :8000. Robust against duplicate launches:
a socket bound to 127.0.0.1:47832 acts as a process-wide mutex, so a second
supervisor exits immediately instead of racing the first to spawn uvicorn (that
race made the loser exit code 1 and flap — 2026-07-11). The socket is released
by the OS the instant the process dies, so there is never a stale lock to clear.

Launched by server_service.bat (KairosServer scheduled task). Safe to double-run:
extra instances detect the mutex and exit 0.
"""
import os
import socket
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
MUTEX_PORT = 47832        # server-supervisor singleton (relay uses 47831)
APP_PORT = 8000
LOG_FILE = os.path.join(BASE, "server_supervisor.log")

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def acquire_singleton():
    """Bind the mutex port. Returns the held socket, or None if already taken."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", MUTEX_PORT))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def app_port_serving() -> bool:
    """True if something already LISTENs on :8000 (a server we should defer to)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", APP_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def main() -> int:
    lock = acquire_singleton()   # noqa: F841 — held for process lifetime
    if lock is None:
        log("Another server supervisor is already running — exiting this one.")
        return 0

    log(f"Supervisor starting (singleton acquired; PY={sys.executable})")
    while True:
        if app_port_serving():
            # Someone already serves :8000 (e.g. a manual run) — wait, don't fight.
            time.sleep(30)
            continue
        log("Launching uvicorn ...")
        start = time.time()
        try:
            rc = subprocess.call(
                [sys.executable, "-m", "uvicorn", "main:app",
                 "--host", "0.0.0.0", "--port", str(APP_PORT)],
                cwd=BASE,
            )
        except Exception as exc:
            log(f"Failed to launch uvicorn: {exc}")
            rc = -1
        ran_for = time.time() - start
        # A fast exit (<8s) means it never really came up — usually a port grabbed
        # by another server between our check and launch. Back off longer so we
        # don't hammer; a genuine long-run crash restarts quickly.
        backoff = 30 if ran_for < 8 else 10
        log(f"Server exited (code {rc}) after {ran_for:.0f}s. Restarting in {backoff}s ...")
        time.sleep(backoff)


if __name__ == "__main__":
    raise SystemExit(main())
