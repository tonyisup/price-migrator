"""Milestone 6: launcher, single instance, quit, idle exit, keep-awake, shortcut, update."""
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from pricemigrate import launcher, server
from pricemigrate import secrets as keychain
from pricemigrate.jobs import Jobs
from pricemigrate.store import Store
from pricemigrate.web.app import create_app
from pricemigrate.web.security import Security


@pytest.fixture(autouse=True)
def data(tmp_path, monkeypatch):
    """Every test gets its own data folder: never the real ~/Library/Application Support."""
    d = tmp_path / "data"
    monkeypatch.setenv("PRICEMIGRATE_DATA_DIR", str(d))
    return d


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, *a):
        self.calls.append(a)
        return True


def start_server_thread(**kw):
    """serve() in a thread (as the launcher would in a process). Returns (thread, ready info)."""
    ready = {}
    event = threading.Event()

    def on_ready(sec, stop):
        ready.update(security=sec, stop=stop)
        event.set()

    kw.setdefault("keep_awake", Recorder())
    t = threading.Thread(target=server.serve, kwargs=dict(on_ready=on_ready, **kw), daemon=True)
    t.start()
    assert event.wait(10), "server didn't start"
    for _ in range(100):  # wait until uvicorn accepts connections
        if launcher.find_running():
            break
        time.sleep(0.05)
    return t, ready


# ---------------------------------------------------------------------------- server lifecycle

def test_idle_rule():
    assert server.idle_expired(0, busy=False, now=7200, limit=7200)
    assert not server.idle_expired(0, busy=False, now=7199, limit=7200)
    assert not server.idle_expired(0, busy=True, now=99999, limit=7200)


def test_one_server_per_data_folder(data):
    data.mkdir()
    fd = server.acquire_lock(data)
    try:
        with pytest.raises(server.AlreadyRunning):
            server.acquire_lock(data)
    finally:
        os.close(fd)
    os.close(server.acquire_lock(data))  # free again once released


def test_serve_is_found_by_the_launcher_and_stops_cleanly(data):
    t, ready = start_server_thread()
    info = launcher.find_running()
    assert info and info["port"] == ready["security"].port and info["token"] == ready["security"].token
    if os.name != "nt":
        assert oct((data / "server.json").stat().st_mode & 0o777) == "0o600"
    assert launcher.probe(dict(info, token="wrong")) is False
    with pytest.raises(server.AlreadyRunning):
        server.serve(keep_awake=Recorder())
    ready["stop"]()
    t.join(10)
    assert not t.is_alive() and not (data / "server.json").exists() and launcher.find_running() is None


def test_idle_server_exits_by_itself(data):
    t, ready = start_server_thread(idle_seconds=0.3)
    t.join(10)
    assert not t.is_alive() and not (data / "server.json").exists()


def test_keep_awake_runs_caffeinate_while_busy(monkeypatch):
    started = []

    class FakeProc:
        def __init__(self, cmd, **kw):
            started.append(cmd)
            self.terminated = False

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(server.subprocess, "Popen", FakeProc)
    awake = server.KeepAwake(pid=4242, command="/usr/bin/caffeinate")
    awake(True)
    awake(True)
    proc = awake.proc
    assert started == [["/usr/bin/caffeinate", "-i", "-w", "4242"]]
    awake(False)
    assert proc.terminated and awake.proc is None
    server.KeepAwake(command="")(True)  # no caffeinate on this system: nothing happens


def test_jobs_report_busy_and_survive_a_broken_callback(tmp_path, fake):
    fake.sub("sub_1", "price_old")
    store = Store(tmp_path / "pm.db")
    seen = []
    jobs = Jobs(store, lambda conn: keychain_free_io(),
                on_busy=lambda busy: seen.append((busy, threading.get_ident())))
    cid = store.add_connection("x", False)
    mid = store.create_migration(cid, {"id": "price_new"}, [{"id": "price_old"}], ["active"])
    jobs.start_preview(mid)
    jobs.wait(5)
    assert [busy for busy, _ in seen] == [True, False]
    assert seen[0][1] == seen[1][1] != threading.get_ident()

    def broken(busy):
        raise RuntimeError("caffeinate went away")
    jobs.on_busy = broken
    jobs.start_preview(mid)
    jobs.wait(5)
    assert jobs.current.state == "done"
    store.close()


def keychain_free_io():
    from pricemigrate.core.stripe_io import StripeIO
    return StripeIO("rk_test_launcherTestKey0123456789")


def test_shutdown_stops_a_run_after_the_current_customer(tmp_path, fake):
    for n in range(4):
        fake.sub(f"sub_{n}", "price_old")
    store = Store(tmp_path / "pm.db")
    jobs = Jobs(store, lambda conn: keychain_free_io())
    cid = store.add_connection("x", False)
    mid = store.create_migration(cid, {"id": "price_new"}, [{"id": "price_old"}], ["active"])
    jobs.start_preview(mid)
    jobs.wait(5)
    in_write, release = threading.Event(), threading.Event()

    def hook(endpoint, *a):
        if endpoint == "modify":
            in_write.set()
            release.wait(5)
    fake.hook = hook
    jobs.start_run(mid)
    assert in_write.wait(5)
    stopper = threading.Thread(target=jobs.shutdown, args=(10,))
    stopper.start()
    time.sleep(0.1)
    assert stopper.is_alive()  # waiting for the request in flight
    release.set()
    stopper.join(10)
    assert fake.modified_ids() == ["sub_0"]
    assert store.get_migration(mid)["state"] == "stopped" and store.outcome_counts(mid)["updated"] == 1
    store.close()


# ---------------------------------------------------------------------------- Quit button

@pytest.fixture
def web(tmp_path, memory_keyring):
    store = Store(tmp_path / "pm.db")
    jobs = Jobs(store, keychain.io_for)
    app = create_app(store, jobs, Security(port=8768))
    app.state.request_shutdown = Recorder()
    with TestClient(app, base_url="http://127.0.0.1:8768") as c:
        c.get(f"/auth?token={app.state.security.token}", follow_redirects=False)
        yield app, c
    store.close()


def quit_post(app, c, **data):
    return c.post("/quit", headers={"origin": "http://127.0.0.1:8768"},
                  data={"csrf_token": app.state.security.csrf, **data})


def test_quit_without_a_run(web):
    app, c = web
    assert 'action="/quit"' in c.get("/").text
    r = quit_post(app, c)
    assert r.status_code == 200 and "Price Migrator has quit" in r.text and 'action="/quit"' not in r.text
    assert app.state.request_shutdown.calls == [()]


def test_quit_during_a_run_asks_first(web):
    app, c = web
    store = app.state.store
    mid = store.create_migration(store.add_connection("x", False), {"id": "p2"}, [{"id": "p1"}], ["active"])
    app.state.jobs.current = SimpleNamespace(running=True, kind="run", migration_id=mid, stopping=False,
                                             phase="", total=None, done=0, counts={}, state="running")
    r = quit_post(app, c)
    assert "Quit while customers are being moved?" in r.text and app.state.request_shutdown.calls == []
    r = quit_post(app, c, confirm="yes")
    assert "stops after the customer being changed right now" in r.text
    assert app.state.request_shutdown.calls == [()]


def test_quit_needs_csrf_and_origin(web):
    app, c = web
    assert c.post("/quit", headers={"origin": "http://127.0.0.1:8768"}).status_code == 403
    assert c.post("/quit", data={"csrf_token": app.state.security.csrf}).status_code == 403
    assert app.state.request_shutdown.calls == []


# ---------------------------------------------------------------------------- open

def thread_spawner():
    """A spawn() for ensure_running that starts the server in a thread instead of a process."""
    started = []

    def spawn():
        started.append(start_server_thread())
        return SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    return spawn, started


def http(info, method, path, headers=None, body=None):
    import http.client
    conn = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=5)
    try:
        conn.request(method, path, body=body, headers={"Host": f"127.0.0.1:{info['port']}", **(headers or {})})
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read().decode()
    finally:
        conn.close()


def test_open_starts_once_then_reuses(data):
    spawn, started = thread_spawner()
    browser = Recorder()
    args = SimpleNamespace(no_browser=False)
    assert launcher.cmd_open(args, browser=browser, spawn=spawn) == 0
    assert launcher.cmd_open(args, browser=browser, spawn=lambda: pytest.fail("started a second server")) == 0
    info = launcher.read_info()
    url = f"http://127.0.0.1:{info['port']}/auth?token={info['token']}"
    assert len(started) == 1 and browser.calls == [(url,), (url,)]
    started[0][1]["stop"]()
    started[0][0].join(10)


def test_quit_button_stops_the_real_server(data):
    """Through real uvicorn and the security middleware, as the browser does it."""
    t, _ = start_server_thread()
    info = launcher.find_running()
    status, headers, _ = http(info, "GET", f"/auth?token={info['token']}")
    cookie = headers["set-cookie"].split(";")[0]
    _, _, page = http(info, "GET", "/", {"Cookie": cookie})
    csrf = page.split('name="csrf_token" value="')[1].split('"')[0]
    _, _, bye = http(info, "POST", "/quit", {"Cookie": cookie, "Origin": f"http://127.0.0.1:{info['port']}",
                                             "Content-Type": "application/x-www-form-urlencoded"},
                     f"csrf_token={csrf}")
    assert "Price Migrator has quit" in bye
    t.join(10)
    assert not t.is_alive() and launcher.find_running() is None and not (data / "server.json").exists()


def test_open_clears_a_stale_server_file(data):
    data.mkdir()
    (data / "server.json").write_text('{"pid": 999999, "port": 1, "token": "old"}')
    spawn, started = thread_spawner()
    info = launcher.ensure_running(spawn=spawn)
    assert info["pid"] == os.getpid() and info["token"] != "old" and len(started) == 1
    started[0][1]["stop"]()
    started[0][0].join(10)


def test_open_reports_a_server_that_dies_on_start(data):
    data.mkdir()
    (data / "server.log").write_text("Traceback...\nOSError: boom\n")
    dead = SimpleNamespace(pid=999999, poll=lambda: 1)
    with pytest.raises(launcher.LaunchError, match="stopped while starting(.|\n)*OSError: boom"):
        launcher.ensure_running(spawn=lambda: dead, timeout=2)


def test_open_times_out(data):
    alive_but_silent = SimpleNamespace(pid=999999, poll=lambda: None)
    with pytest.raises(launcher.LaunchError, match="didn't start within 1 seconds"):
        launcher.ensure_running(spawn=lambda: alive_but_silent, timeout=1)


def test_background_command_is_isolated_and_detached(data, monkeypatch):
    seen = {}

    def fake_popen(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return SimpleNamespace(pid=1)
    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    launcher.start_background()
    assert seen["cmd"] == [sys.executable, "-I", "-m", "pricemigrate.server", "--background"]
    assert seen["stdin"] == subprocess.DEVNULL
    if os.name == "nt":
        assert seen["creationflags"] == subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert seen["start_new_session"]
        assert oct((data / "server.log").stat().st_mode & 0o777) == "0o600"


def test_quit_and_status_when_not_running(capsys):
    assert launcher.cmd_quit(SimpleNamespace()) == 0
    assert launcher.cmd_status(SimpleNamespace()) == 0
    out = capsys.readouterr().out
    assert out.count("isn't running") == 2 and "Version:" in out


def test_main_defaults_to_open(monkeypatch):
    called = []
    monkeypatch.setitem(launcher.COMMANDS, None, lambda args: called.append(args.no_browser) or 0)
    assert launcher.main([]) == 0 and called == [False]


def test_main_prints_launch_errors(monkeypatch, capsys):
    def fail(args):
        raise launcher.LaunchError("Nope.")
    monkeypatch.setitem(launcher.COMMANDS, "status", fail)
    assert launcher.main(["status"]) == 1 and "Nope." in capsys.readouterr().err


# ---------------------------------------------------------------------------- shortcut

def test_applescript_escapes_the_command():
    script = launcher.applescript(["/Users/a b/.local/bin/pricemigrate", "open"])
    assert script.startswith(launcher.SCRIPT_MARKER)
    assert "do shell script \"'/Users/a b/.local/bin/pricemigrate' open >/dev/null\"" in script
    tricky = launcher.applescript(['/x/"q"\\', "open"])
    assert '\\"' in tricky and '\\\\' in tricky


@pytest.mark.skipif(sys.platform != "darwin", reason="osacompile is macOS only")
def test_build_shortcut_for_real(tmp_path):
    app = launcher.build_shortcut(tmp_path, command=["/Users/a b/bin/pricemigrate", "open"])
    assert app.name == "Price Migrator.app" and (app / "Contents" / "Info.plist").exists()
    assert launcher.is_our_app(app)
    assert subprocess.run(["codesign", "--verify", str(app)], capture_output=True).returncode == 0
    assert launcher.build_shortcut(tmp_path) == app  # rebuilding replaces our own app
    foreign = tmp_path / "other"
    (foreign / "Price Migrator.app" / "Contents").mkdir(parents=True)
    with pytest.raises(launcher.LaunchError, match="wasn't made by Price Migrator"):
        launcher.build_shortcut(foreign)
    assert launcher.build_shortcut(foreign, force=True).exists()


@pytest.mark.skipif(os.name == "nt", reason="Dock is macOS only")
def test_install_shortcut_dock_choice(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "build_shortcut", lambda dest, force=False: tmp_path / "Price Migrator.app")
    monkeypatch.setattr(launcher, "in_dock", lambda app: False)
    added = []
    monkeypatch.setattr(launcher, "add_to_dock", added.append)
    args = SimpleNamespace(dest=str(tmp_path), force=False, dock=False)
    launcher.cmd_install_shortcut(args, ask=lambda q: pytest.fail("asked"))
    assert added == []
    args.dock = True
    launcher.cmd_install_shortcut(args)
    assert len(added) == 1


# ---------------------------------------------------------------------------- update

def test_update_commands():
    assert launcher.update_command("uv", None) == ["uv", "tool", "upgrade", "pricemigrate"]
    assert launcher.update_command("uv", "/d/pricemigrate-0.2.0-py3-none-any.whl") == [
        "uv", "tool", "install", "--force", "/d/pricemigrate-0.2.0-py3-none-any.whl"]


def test_update_refuses_while_running(monkeypatch):
    monkeypatch.setattr(launcher, "find_running", lambda: {"pid": 1, "port": 2, "token": "t"})
    with pytest.raises(launcher.LaunchError, match="Quit Price Migrator first"):
        launcher.cmd_update(SimpleNamespace(source=None), run=lambda cmd: pytest.fail("ran"))


@pytest.mark.skipif(os.name == "nt", reason="Windows updates run outside the tool")
def test_update_runs_uv(monkeypatch, capsys):
    monkeypatch.setattr(launcher, "find_uv", lambda: "/bin/uv")
    ran = []
    ok = launcher.cmd_update(SimpleNamespace(source="x.whl"), run=lambda cmd: ran.append(cmd) or SimpleNamespace(returncode=0))
    assert ok == 0 and ran == [["/bin/uv", "tool", "install", "--force", "x.whl"]] and "Updated" in capsys.readouterr().out
    assert launcher.cmd_update(SimpleNamespace(source=None), run=lambda cmd: SimpleNamespace(returncode=2)) == 2


def test_shortcut_uses_the_command_it_was_run_as(tmp_path, monkeypatch):
    shim = tmp_path / "bin" / "pricemigrate"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh\n")
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)  # not on PATH yet
    assert launcher.launcher_command(str(shim)) == [str(shim), "open"]
    assert launcher.launcher_command("/nowhere/python") == [sys.executable, "-m", "pricemigrate", "open"]


def test_cli_quit_uses_authenticated_shutdown(data, monkeypatch):
    t, ready = start_server_thread()
    try:
        monkeypatch.setattr(os, "kill", lambda *args: pytest.fail("must never signal a PID"))
        assert launcher.main(["status"]) == 0
        assert launcher.main(["quit"]) == 0
        assert not (data / "server.json").exists()
    finally:
        ready["stop"]()
        t.join(10)
    assert not t.is_alive()


def test_redirector_pid_does_not_have_to_match_server(monkeypatch):
    replies = iter([None, {"pid": 123}])
    monkeypatch.setattr(launcher, "find_running", lambda: next(replies))
    assert launcher.ensure_running(spawn=lambda: SimpleNamespace(pid=456)) == {"pid": 123}


def test_windows_sleep_request_and_release(monkeypatch):
    from pricemigrate import windows
    seen = []

    def record(flags):
        seen.append(flags.value)
        return 1

    kernel = SimpleNamespace(SetThreadExecutionState=record)
    monkeypatch.setattr(windows.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    windows.keep_awake(True)
    windows.keep_awake(False)
    assert seen == [0x80000001, 0x80000000]


def test_windows_shortcut_keeps_paths_out_of_script(tmp_path, monkeypatch):
    from pricemigrate import windows
    folder = tmp_path / "A & B's $home"
    pythonw = tmp_path / "pythonw.exe"
    pythonw.touch()
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    monkeypatch.setenv("SystemRoot", str(tmp_path))

    def run(cmd, **kwargs):
        assert str(folder) not in cmd[-1]
        assert kwargs["env"]["PM_DEST"] == str(folder)
        assert kwargs["env"]["PM_PYTHON"] == str(pythonw)
        assert kwargs["env"]["PM_FORCE"] == "0"
        return SimpleNamespace(returncode=0, stdout=str(folder / "Price Migrator.lnk"))

    monkeypatch.setattr(subprocess, "run", run)
    assert windows.install_shortcut(folder, False) == folder / "Price Migrator.lnk"


@pytest.mark.skipif(os.name != "nt", reason="requires Windows Shell")
def test_real_windows_shortcut(tmp_path):
    dest = tmp_path / "A & B's folder"
    args = ["install-shortcut", "--dest", str(dest)]
    assert launcher.main(args) == 0
    assert (dest / "Price Migrator.lnk").is_file()
    assert launcher.main(args) == 0


@pytest.mark.skipif(os.name != "nt", reason="requires Windows Credential Manager")
def test_windows_credentials_are_local_and_independent(monkeypatch):
    import uuid
    from pricemigrate import windows
    monkeypatch.setattr(keychain, "SERVICE", f"PriceMigrate-test-{uuid.uuid4()}")
    try:
        keychain.set_key("1", "first")
        keychain.set_key("2", "second")
        keychain.set_key("1", "replacement")
        assert keychain.get_key("1") == "replacement"
        assert keychain.get_key("2") == "second"
        keychain.delete_key("1")
        with pytest.raises(keychain.MissingKey):
            keychain.get_key("1")
    finally:
        keychain.delete_key("1")
        keychain.delete_key("2")
    windows.keep_awake(True)
    windows.keep_awake(False)
