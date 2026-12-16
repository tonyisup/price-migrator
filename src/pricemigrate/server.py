"""Run the web server: 127.0.0.1 only, a random free port, a per-launch token.

`pricemigrate open` (launcher.py) starts it in the background with `--background`.
`python -m pricemigrate.server` starts it in the foreground and prints the sign-in URL
(for development).

One instance per data directory (a lock file). It exits after IDLE_SECONDS without a request
or a job. However it exits (Quit button, `pricemigrate quit`, Ctrl-C, idle), a run in progress
first stops after the subscription in flight.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

import uvicorn

from . import secrets as keychain
from .jobs import Jobs
from .locking import acquire
from .store import Store, data_dir, default_db_path
from .web.app import create_app
from .web.security import Security

IDLE_SECONDS = 2 * 60 * 60
SHUTDOWN_WAIT = 180  # seconds a stopping run may take to finish its request in flight (retries included)
log = logging.getLogger("pricemigrate")


class AlreadyRunning(Exception):
    """Another Price Migrator server is using this data directory."""


def server_json_path() -> Path:
    return data_dir() / "server.json"


def write_server_json(path: Path, security: Security) -> None:
    """Launcher credentials in the private user data directory."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"pid": os.getpid(), "port": security.port, "token": security.token, "csrf": security.csrf}, f)
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def remove_server_json(path: Path) -> None:
    try:
        if json.loads(path.read_text()).get("pid") == os.getpid():
            path.unlink()
    except (OSError, ValueError):
        pass


def bind_localhost(port: int = 0) -> socket.socket:
    """Bind 127.0.0.1 ourselves (never 0.0.0.0) and hand the socket to uvicorn: no port race."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(64)
    return sock


def acquire_lock(directory: Path) -> int:
    """Hold an exclusive lock on <data dir>/server.lock for the server's lifetime."""
    try:
        return acquire(directory / "server.lock")
    except BlockingIOError:
        raise AlreadyRunning("Price Migrator is already running.") from None


def idle_expired(last_activity: float, busy: bool, now: float, limit: float) -> bool:
    return not busy and now - last_activity >= limit


class KeepAwake:
    """Request idle sleep prevention for the lifetime of a job."""

    def __init__(self, pid: int | None = None, command: str | None = None):
        self.windows = sys.platform == "win32" and command is None
        self.pid = pid or os.getpid()
        self.command = command if command is not None else shutil.which("caffeinate")
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def __call__(self, busy: bool) -> None:
        if self.windows:
            from .windows import keep_awake
            keep_awake(busy)
            return
        with self._lock:
            if busy and self.proc is None and self.command:
                self.proc = subprocess.Popen([self.command, "-i", "-w", str(self.pid)],
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
            elif not busy and self.proc is not None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                self.proc = None


def _watch_idle(server: uvicorn.Server, security: Security, jobs: Jobs, limit: float) -> None:
    step = max(0.05, min(30.0, limit / 4))
    while not server.should_exit:
        time.sleep(step)
        if jobs.busy:
            security.last_activity = time.monotonic()  # idle time counts from the end of a job
        elif idle_expired(security.last_activity, jobs.busy, time.monotonic(), limit):
            log.warning("No activity for %d minutes: exiting.", limit // 60)
            server.should_exit = True


def serve(db_path: Path | None = None, port: int = 0, on_ready: Callable | None = None,
          idle_seconds: float = IDLE_SECONDS, keep_awake: Callable[[bool], None] | None = None) -> None:
    """Run until asked to stop. on_ready(security, request_shutdown) is called once listening."""
    directory = data_dir()
    lock = acquire_lock(directory)
    store = Store(db_path or default_db_path())
    try:
        store.recover()  # anything left previewing/running by a crash
        sock = bind_localhost(port)
        security = Security(port=sock.getsockname()[1])
        awake = keep_awake or KeepAwake()
        jobs = Jobs(store, keychain.io_for, on_busy=awake)
        app = create_app(store, jobs, security)
        config = uvicorn.Config(app, log_level="warning", access_log=False,  # the auth URL holds the token
                                proxy_headers=False, server_header=False, date_header=False)
        server = uvicorn.Server(config)

        def request_shutdown() -> None:
            jobs.stop()  # a run stops after the current subscription; the rest waits in the finally below
            server.should_exit = True

        app.state.request_shutdown = request_shutdown
        info = server_json_path()
        write_server_json(info, security)
        threading.Thread(target=_watch_idle, args=(server, security, jobs, idle_seconds),
                         name="idle-watch", daemon=True).start()
        if on_ready:
            on_ready(security, request_shutdown)
        if threading.current_thread() is threading.main_thread():
            # uvicorn re-raises SIGTERM after shutting down; make that a normal exit so cleanup runs.
            signal.signal(signal.SIGTERM, _exit_normally)
        try:
            server.run(sockets=[sock])
        finally:
            jobs.shutdown(SHUTDOWN_WAIT)
            if sys.platform != "win32":  # Windows releases sleep requests when the worker exits.
                awake(False)
            remove_server_json(info)
    finally:
        store.close()
        os.close(lock)


def _exit_normally(signum, frame) -> None:
    raise SystemExit(0)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m pricemigrate.server")
    parser.add_argument("--background", action="store_true",
                        help="started by `pricemigrate open`: don't print the sign-in URL")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    on_ready = None if args.background else (
        lambda sec, _stop: print(f"Price Migrator is running. Open:\n  {sec.auth_url}", flush=True))
    try:
        serve(on_ready=on_ready)
    except AlreadyRunning as e:
        print(f"{e} Use `pricemigrate open` to open it.", file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
