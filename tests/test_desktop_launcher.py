"""What happens before the desktop's windows load, and what happens once Jarvis is already listening.

A small script stands in for the daemon: no Jarvis, microphone or model is started.
See ``desktop_app.spec.md``, Startup Flow.
"""
import io
import json
import subprocess
import sys
import threading
import time

import psutil
import pytest

import startup_fakes
from desktop_app import app as app_mod, daemon_process, instance_lock, launcher, startup_card
from desktop_app.daemon_process import DaemonOutput, DaemonProcess
from jarvis.config import update_config_values
from jarvis.desktop_events import PREFIX, DesktopEvent

DAEMON = """
import sys, time
print("__DESKTOP_EVENT__:listener_hearing", flush=True)
for n in range(3000): print("line", n, "x" * 40, flush=True)
print("done", flush=True)
sys.stdin.read()
"""


def lines_of(output):
    return list(iter(output.readline, ""))


class TestDaemonOutput:
    def test_lines_from_before_anyone_read_are_kept_in_order(self):
        output = DaemonOutput(io.StringIO("one\ntwo\nthree\n"))
        assert lines_of(output) == ["one\n", "two\n", "three\n"]
        assert output.readline() == ""

    def test_milestones_are_known_without_reading_the_lines(self):
        output = DaemonOutput(io.StringIO(f"hello\n{PREFIX}listener_hearing\n{PREFIX}unheard_of\n"))
        lines_of(output)
        assert output.milestones == [DesktopEvent.LISTENER_HEARING]

    def test_a_daemon_nobody_reads_yet_is_not_held_up(self):
        process = subprocess.Popen([sys.executable, "-c", DAEMON], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   text=True)
        try:
            output = DaemonOutput(process.stdout)
            deadline = time.monotonic() + 20
            while output._lines.qsize() < 3002 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert output._lines.qsize() == 3002  # far more than a pipe holds
            process.stdin.close()
            assert lines_of(output)[-1] == "done\n"
        finally:
            process.kill()
            process.wait(5)


@pytest.fixture
def machine(qapp, monkeypatch, tmp_path):
    """The launcher with a fake daemon, card and app. ``order`` is what happened, in order."""
    class Machine:
        order, app_error, early, exits, stopped = [], None, None, 0, False

    m = Machine()
    m.order = []

    class Process:
        pid = 4242
        stdout = DaemonOutput(io.StringIO(""))

        def terminate(self):
            m.stopped = True

        def wait(self, timeout=None):
            return 0

    def start():
        m.order.append("daemon")
        return DaemonProcess(Process(), "key")

    class Card(startup_fakes.Card):
        def __init__(self): m.order.append("card")
        def follow(self, _milestones): pass

    def run(early=None):
        m.order.append("app")
        m.early = early
        if m.app_error:
            raise m.app_error
        if early is not None and m.take:
            early.take_daemon()
        return 0

    m.take = True
    update_config_values({"reply_mode": "codex"})
    monkeypatch.setattr(launcher.sys, "argv", ["jarvis"])
    monkeypatch.setattr(instance_lock, "get_lock_file_path", lambda: tmp_path / "jarvis.lock")
    monkeypatch.setattr(instance_lock, "_lock_file_handle", None)
    monkeypatch.setattr(daemon_process, "start_daemon_process", start)
    monkeypatch.setattr(daemon_process, "stop_orphan", lambda: m.order.append("orphan"))
    monkeypatch.setattr(startup_card, "StartupCard", Card)
    monkeypatch.setattr("desktop_app.themes.apply_application_theme", lambda _app: None)
    monkeypatch.setattr(app_mod, "main", run)
    yield m
    if instance_lock._lock_file_handle:
        instance_lock._lock_file_handle.close()


def test_the_voice_engine_starts_before_the_card_and_the_windows(machine):
    assert launcher.main() == 0
    assert machine.order == ["orphan", "daemon", "card", "app"]
    assert not machine.stopped


@pytest.mark.parametrize("settings", ["none", "pending"])
def test_first_time_setup_comes_before_the_voice_engine(machine, settings):
    from jarvis.config import default_config_path
    if settings == "none":
        default_config_path().unlink()
    else:
        update_config_values({"first_setup_pending": True})
    launcher.main()
    assert machine.order == ["card", "app"]


def test_a_second_instance_starts_nothing(machine):
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; from desktop_app import instance_lock as l; from pathlib import Path\n"
         f"l.get_lock_file_path = lambda: Path({str(instance_lock.get_lock_file_path())!r})\n"
         "print(l.acquire_single_instance_lock(), flush=True); sys.stdin.read()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**__import__("os").environ, "PYTHONPATH": str(daemon_process.CHECKOUT / "src")})
    try:
        assert holder.stdout.readline().strip() == "True"
        launcher.main()
        assert machine.order == ["app"] and machine.early is None
    finally:
        holder.stdin.close()
        holder.wait(10)


@pytest.mark.parametrize("flag", ["--smoke-test", "--check-bundle"])
def test_checks_of_the_build_go_straight_to_the_app(machine, monkeypatch, flag):
    monkeypatch.setattr(launcher.sys, "argv", ["jarvis", flag])
    launcher.main()
    assert machine.order == ["app"]


@pytest.mark.parametrize("ending", ["never took it", "failed"])
def test_an_early_daemon_nobody_took_over_is_stopped(machine, ending):
    if ending == "failed":
        machine.app_error = RuntimeError("no windows")
        with pytest.raises(RuntimeError):
            launcher.main()
    else:
        machine.take = False
        launcher.main()
    assert machine.stopped


def test_an_unused_daemon_takes_its_helpers_with_it():
    """The daemon starts Codex and tool servers of its own, which nobody else would stop."""
    parent = "import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', 'input()'], " \
             "stdin=subprocess.PIPE); print(c.pid, flush=True); sys.stdin.read()"
    process = subprocess.Popen([sys.executable, "-c", parent], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    helper = psutil.Process(int(process.stdout.readline()))
    try:
        daemon_process.abandon(DaemonProcess(process, "key"))
        assert process.poll() is not None
        assert daemon_process.wait_for_exit(helper, 5)
    finally:
        for left in (process, helper):
            daemon_process.signal_process(left, "kill")


def test_a_daemon_that_cannot_start_early_is_left_to_the_tray(machine, monkeypatch):
    monkeypatch.setattr(daemon_process, "start_daemon_process", lambda: (_ for _ in ()).throw(OSError("no")))
    assert launcher.main() == 0
    assert machine.early.daemon is None


def test_importing_the_package_loads_no_windows():
    code = "import sys, desktop_app, desktop_app.launcher; print('PyQt6' in sys.modules, 'numpy' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         env={**__import__("os").environ, "PYTHONPATH": str(daemon_process.CHECKOUT / "src")})
    assert out.stdout.split() == ["False", "False"], out.stderr
