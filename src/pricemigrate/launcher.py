"""The `pricemigrate` command (SPEC §10).

    pricemigrate                     same as `pricemigrate open`
    pricemigrate open                start the app in the background if needed, open it in the browser
    pricemigrate quit                stop the app (a run in progress stops after the current customer)
    pricemigrate status              is it running?
    pricemigrate install-shortcut    build "Price Migrator.app" in ~/Applications (macOS)
    pricemigrate update [--from X]   update with uv (the app must not be running)

Everything Mac-specific lives here (and the caffeinate call in server.py).
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from importlib import metadata
from pathlib import Path
from urllib.parse import quote

from .store import data_dir

APP_NAME = "Price Migrator"
SCRIPT_MARKER = "-- Price Migrator launcher (made by pricemigrate install-shortcut)"
START_TIMEOUT = 30
QUIT_TIMEOUT = 240


class LaunchError(Exception):
    """Shown to the user as is."""


# ---------------------------------------------------------------------------- finding the server

def info_path() -> Path:
    return data_dir() / "server.json"


def read_info() -> dict | None:
    try:
        info = json.loads(info_path().read_text())
        return info if {"pid", "port", "token"} <= info.keys() else None
    except (OSError, ValueError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def probe(info: dict, timeout: float = 2.0) -> bool:
    """Is our server answering on that port, with that token? (/auth replies 303 only then.)"""
    conn = http.client.HTTPConnection("127.0.0.1", int(info["port"]), timeout=timeout)
    try:
        conn.request("GET", f"/auth?token={quote(info['token'])}", headers={"Host": f"127.0.0.1:{info['port']}"})
        return conn.getresponse().status == 303
    except OSError:
        return False
    finally:
        conn.close()


def find_running() -> dict | None:
    info = read_info()
    if info and pid_alive(int(info["pid"])) and probe(info):
        return info
    return None


def auth_url(info: dict) -> str:
    return f"http://127.0.0.1:{info['port']}/auth?token={quote(info['token'])}"


@contextlib.contextmanager
def launch_lock():
    """Two clicks on the icon at once must not race to start two servers."""
    fd = os.open(data_dir() / "launch.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        except ImportError:
            pass
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------- starting

def start_background() -> subprocess.Popen:
    """Start the server detached from this terminal (its own session), logging to server.log."""
    log_path = data_dir() / "server.log"
    fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as log:
        return subprocess.Popen([sys.executable, "-I", "-m", "pricemigrate.server", "--background"],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                start_new_session=True, close_fds=True, cwd=str(data_dir()))


def _log_tail(lines: int = 15) -> str:
    try:
        return "\n".join((data_dir() / "server.log").read_text().splitlines()[-lines:])
    except OSError:
        return ""


def ensure_running(spawn=start_background, timeout: float = START_TIMEOUT) -> dict:
    """The running server's info, starting one first if needed."""
    with launch_lock():
        info = find_running()
        if info:
            return info
        stale = read_info()
        if stale and not pid_alive(int(stale["pid"])):
            info_path().unlink(missing_ok=True)
        proc = spawn()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            info = find_running()
            if info and info["pid"] == proc.pid:
                return info
            if proc.poll() is not None:
                info = find_running()  # lost a race with another instance: use that one
                if info:
                    return info
                raise LaunchError(f"Price Migrator stopped while starting.\n{_log_tail()}")
            time.sleep(0.1)
        raise LaunchError(f"Price Migrator didn't start within {timeout:.0f} seconds.\n{_log_tail()}")


def cmd_open(args, browser=webbrowser.open, spawn=start_background) -> int:
    info = ensure_running(spawn=spawn)
    if args.no_browser:
        print(f"Price Migrator is running (port {info['port']}). Run `pricemigrate open` to open it.")
    elif not browser(auth_url(info)):
        print(f"Couldn't open a browser. Open this address:\n  {auth_url(info)}")
    return 0


# ---------------------------------------------------------------------------- quitting, status

def cmd_quit(args) -> int:
    info = find_running()
    if not info:
        print("Price Migrator isn't running.")
        return 0
    pid = int(info["pid"])
    os.kill(pid, signal.SIGTERM)
    print("Quitting Price Migrator. If customers are being moved, it stops after the current one…")
    deadline = time.monotonic() + QUIT_TIMEOUT
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            print("Price Migrator has quit.")
            return 0
        time.sleep(0.2)
    print("Price Migrator is still finishing. Try again in a minute.", file=sys.stderr)
    return 1


def cmd_status(args) -> int:
    info = find_running()
    print(f"Price Migrator is running (port {info['port']})." if info else "Price Migrator isn't running.")
    print(f"Data folder: {data_dir()}")
    print(f"Version: {version()}")
    return 0


def version() -> str:
    try:
        return metadata.version("pricemigrate")
    except metadata.PackageNotFoundError:
        return "unknown"


# ---------------------------------------------------------------------------- shortcut (macOS)

def launcher_command(argv0: str | None = None) -> list[str]:
    """How the shortcut starts the app: the `pricemigrate` command this was run as (e.g.
    ~/.local/bin/pricemigrate right after install, before it is on PATH), else the one on PATH."""
    me = Path(argv0 if argv0 is not None else sys.argv[0])
    if me.name == "pricemigrate" and me.is_file():
        return [str(me.absolute()), "open"]  # not resolved: keep uv's stable shim, not the venv path
    exe = shutil.which("pricemigrate")
    return [exe, "open"] if exe else [sys.executable, "-m", "pricemigrate", "open"]


def applescript(command: list[str]) -> str:
    """The shortcut's script. AppleScript strings: escape backslashes and quotes."""
    shell = " ".join(shlex.quote(c) for c in command)
    shell = shell.replace("\\", "\\\\").replace('"', '\\"')
    return f"""{SCRIPT_MARKER}
try
    do shell script "{shell} >/dev/null"
on error errorMessage
    display dialog "{APP_NAME} couldn't start." & return & return & errorMessage buttons {{"OK"}} default button "OK" with icon stop
end try
"""


def is_our_app(app: Path) -> bool:
    script = app / "Contents" / "Resources" / "Scripts" / "main.scpt"
    if not script.exists():
        return False
    out = subprocess.run(["osadecompile", str(script)], capture_output=True, text=True)
    return out.returncode == 0 and SCRIPT_MARKER in out.stdout


def build_shortcut(dest_dir: Path, command: list[str] | None = None, force: bool = False) -> Path:
    if sys.platform != "darwin" or not shutil.which("osacompile"):
        raise LaunchError("The shortcut can only be built on a Mac.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    app = dest_dir / f"{APP_NAME}.app"
    if app.exists():
        if not (force or is_our_app(app)):
            raise LaunchError(f"{app} already exists and wasn't made by Price Migrator. Move it away first.")
        shutil.rmtree(app)
    result = subprocess.run(["osacompile", "-o", str(app), "-e", applescript(command or launcher_command())],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise LaunchError(f"Building the shortcut failed: {result.stderr.strip()}")
    return app


def in_dock(app: Path) -> bool:
    out = subprocess.run(["defaults", "read", "com.apple.dock", "persistent-apps"], capture_output=True, text=True)
    return quote(str(app)) in out.stdout or str(app) in out.stdout


def add_to_dock(app: Path) -> None:
    url = app.resolve().as_uri() + "/"
    tile = ("<dict><key>tile-data</key><dict><key>file-data</key><dict>"
            f"<key>_CFURLString</key><string>{url}</string><key>_CFURLStringType</key><integer>15</integer>"
            "</dict></dict></dict>")
    subprocess.run(["defaults", "write", "com.apple.dock", "persistent-apps", "-array-add", tile], check=True)
    subprocess.run(["killall", "Dock"], check=False)


def cmd_install_shortcut(args, ask=input) -> int:
    app = build_shortcut(Path(args.dest).expanduser(), force=args.force)
    print(f"Made {app}")
    dock = args.dock
    if dock is None and sys.stdin.isatty() and not in_dock(app):
        dock = ask("Add it to the Dock? [y/N] ").strip().lower() in ("y", "yes")
    if dock and not in_dock(app):
        add_to_dock(app)
        print("Added to the Dock.")
    return 0


# ---------------------------------------------------------------------------- update

def find_uv() -> str:
    uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    if not Path(uv).exists():
        raise LaunchError("uv isn't installed. Install it with: curl -LsSf https://astral.sh/uv/install.sh | sh")
    return uv


def update_command(uv: str, source: str | None) -> list[str]:
    if source:
        return [uv, "tool", "install", "--force", source]
    return [uv, "tool", "upgrade", "pricemigrate"]


def cmd_update(args, run=subprocess.run) -> int:
    if find_running():
        raise LaunchError("Quit Price Migrator first (its Quit button, or `pricemigrate quit`), then update.")
    before = version()
    result = run(update_command(find_uv(), args.source))
    if result.returncode != 0:
        print("The update didn't finish. Nothing else was changed.", file=sys.stderr)
        return result.returncode
    print(f"Updated (was {before}). Open Price Migrator again to use the new version.")
    return 0


# ---------------------------------------------------------------------------- CLI

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pricemigrate", description="Move Stripe subscriptions to a new price.")
    p.add_argument("--version", action="version", version=f"%(prog)s {version()}")
    sub = p.add_subparsers(dest="command")
    o = sub.add_parser("open", help="start Price Migrator if needed and open it in the browser")
    o.add_argument("--no-browser", action="store_true", help="only start it")
    sub.add_parser("quit", help="stop Price Migrator")
    sub.add_parser("status", help="is Price Migrator running?")
    s = sub.add_parser("install-shortcut", help='make "Price Migrator.app" (macOS)')
    s.add_argument("--dest", default="~/Applications", help="folder for the app (default ~/Applications)")
    s.add_argument("--force", action="store_true", help="replace an existing app of the same name")
    s.add_argument("--dock", dest="dock", action="store_true", default=None, help="add it to the Dock")
    s.add_argument("--no-dock", dest="dock", action="store_false", help="don't ask about the Dock")
    u = sub.add_parser("update", help="update Price Migrator with uv")
    u.add_argument("--from", dest="source", help="a wheel file or URL to install instead of upgrading")
    return p


COMMANDS = {None: cmd_open, "open": cmd_open, "quit": cmd_quit, "status": cmd_status,
            "install-shortcut": cmd_install_shortcut, "update": cmd_update}


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command is None:
        args.no_browser = False
    try:
        return COMMANDS[args.command](args)
    except LaunchError as e:
        print(e, file=sys.stderr)
        return 1


def entry() -> None:
    sys.exit(main())
