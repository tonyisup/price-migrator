"""The `pricemigrate` command (SPEC §10).

    pricemigrate                     same as `pricemigrate open`
    pricemigrate open                start the app in the background if needed, open it in the browser
    pricemigrate quit                stop the app (a run in progress stops after the current customer)
    pricemigrate status              is it running?
    pricemigrate install-shortcut    create a Start menu or Applications shortcut
    pricemigrate update [--from X]   update with uv (the app must not be running)
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import webbrowser
from importlib import metadata
from pathlib import Path
from urllib.parse import quote

from .locking import acquire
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
        if (isinstance(info, dict) and isinstance(info.get("pid"), int)
                and isinstance(info.get("port"), int) and 0 < info["port"] <= 65535
                and isinstance(info.get("token"), str) and info["token"]):
            return info
        return None
    except (OSError, ValueError):
        return None


def probe(info: dict, timeout: float = 2.0) -> bool:
    """Is our server answering on that port, with that token? (/auth replies 303 only then.)"""
    conn = http.client.HTTPConnection("127.0.0.1", int(info["port"]), timeout=timeout)
    try:
        conn.request("GET", f"/auth?token={quote(info['token'])}", headers={"Host": f"127.0.0.1:{info['port']}"})
        return conn.getresponse().status == 303
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def find_running() -> dict | None:
    info = read_info()
    if info and probe(info):
        return info
    return None


def auth_url(info: dict) -> str:
    return f"http://127.0.0.1:{info['port']}/auth?token={quote(info['token'])}"


@contextlib.contextmanager
def launch_lock():
    """Two clicks on the icon at once must not race to start two servers."""
    try:
        fd = acquire(data_dir() / "launch.lock", START_TIMEOUT)
    except BlockingIOError:
        raise LaunchError("Another launch is still starting. Try again in a moment.") from None
    try:
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------- starting

def start_background() -> subprocess.Popen:
    """Start the server detached from this terminal (its own session), logging to server.log."""
    log_path = data_dir() / "server.log"
    fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if sys.platform == "win32" else {"start_new_session": True})
    with os.fdopen(fd, "w") as log:
        return subprocess.Popen([sys.executable, "-I", "-m", "pricemigrate.server", "--background"],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                close_fds=True, cwd=str(data_dir()), **options)


def _log_tail(lines: int = 15) -> str:
    try:
        return "\n".join((data_dir() / "server.log").read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def ensure_running(spawn=start_background, timeout: float = START_TIMEOUT) -> dict:
    """The running server's info, starting one first if needed."""
    with launch_lock():
        info = find_running()
        if info:
            return info
        # Only the server holding server.lock may replace stale launch information.
        proc = spawn()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            info = find_running()
            # A Windows venv redirector can have a different PID from its Python child.
            if info:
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
        if sys.stdout is None:
            raise LaunchError("Could not open your browser. Check your default browser settings.")
        print(f"Couldn't open a browser. Open this address:\n  {auth_url(info)}")
    return 0


# ---------------------------------------------------------------------------- quitting, status

def cmd_quit(args) -> int:
    info = find_running()
    if not info:
        print("Price Migrator isn't running.")
        return 0
    # Use the same authenticated, graceful shutdown as the browser. Never signal a PID
    # from disk (even os.kill(pid, 0) can terminate a process on Windows).
    if not isinstance(info.get("csrf"), str):
        raise LaunchError("An older version is running. Use its Quit button first.")
    origin = f"http://127.0.0.1:{info['port']}"
    conn = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=5)
    try:
        conn.request("GET", f"/auth?token={quote(info['token'])}")
        response = conn.getresponse()
        cookie = response.getheader("Set-Cookie", "").partition(";")[0]
        response.read()
        if response.status != 303 or not cookie:
            raise LaunchError("Could not sign in to quit. Use the app's Quit button.")
        conn.request("POST", "/quit", body="confirm=yes", headers={
            "Cookie": cookie, "Origin": origin, "X-CSRF-Token": info["csrf"],
            "Content-Type": "application/x-www-form-urlencoded",
        })
        response = conn.getresponse()
        response.read()
        if response.status != 200:
            raise LaunchError("Quit was refused. Use the app's Quit button.")
    except (OSError, http.client.HTTPException) as exc:
        raise LaunchError("Lost contact with Price Migrator. Check its status.") from exc
    finally:
        conn.close()
    print("Quitting Price Migrator. If customers are being moved, it stops after the current one...")
    deadline = time.monotonic() + QUIT_TIMEOUT
    while time.monotonic() < deadline:
        if read_info() != info:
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
    dest = Path(args.dest).expanduser() if args.dest else None
    if sys.platform == "win32":
        from .windows import install_shortcut
        if args.dock:
            raise LaunchError("The Dock is only available on macOS.")
        print(f"Made {install_shortcut(dest, args.force)}")
        return 0
    app = build_shortcut(dest or Path.home() / "Applications", force=args.force)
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
    name = "uv.exe" if sys.platform == "win32" else "uv"
    uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / name)
    if not Path(uv).exists():
        raise LaunchError("Install uv from https://docs.astral.sh/uv/ first.")
    return uv


def update_command(uv: str, source: str | None) -> list[str]:
    if source:
        return [uv, "tool", "install", "--force", source]
    return [uv, "tool", "upgrade", "pricemigrate"]


def cmd_update(args, run=subprocess.run) -> int:
    if find_running():
        raise LaunchError("Quit Price Migrator first (its Quit button, or `pricemigrate quit`), then update.")
    if sys.platform == "win32":
        # The running tool can lock its own executable and Python DLLs.
        command = update_command(find_uv(), args.source)
        quoted = " ".join("'" + arg.replace("'", "''") + "'" for arg in command)
        raise LaunchError(f"Run this directly in PowerShell to update on Windows:\n& {quoted}")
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
    s = sub.add_parser("install-shortcut", help='create a Start menu or Applications shortcut')
    s.add_argument("--dest", help="override the shortcut folder")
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
    except (LaunchError, OSError) as e:
        if sys.platform == "win32" and sys.stderr is None:
            from .windows import show_error
            show_error(str(e))
        else:
            print(e, file=sys.stderr)
        return 1


def entry() -> None:
    sys.exit(main())
