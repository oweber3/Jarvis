"""Only the dummy package in the temporary checkout is ever launched or signalled."""
import json
import os
import subprocess
import sys

import psutil
import pytest

from desktop_app import daemon_process


@pytest.fixture
def dummy(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    package = checkout / "jarvis"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "main.py").write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdout=subprocess.DEVNULL)\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "jarvis.main"], cwd=checkout, stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(checkout)}, text=True,
    )
    daemon = psutil.Process(process.pid)
    child = None
    try:
        child = psutil.Process(int(process.stdout.readline()))
        # Restrict even the old command-line sweep to the dummy daemon.
        daemon.info = {"cmdline": daemon.cmdline()}
        monkeypatch.setattr(daemon_process.psutil, "process_iter", lambda *args: iter([daemon]))
        monkeypatch.setattr(daemon_process, "CHECKOUT", checkout, raising=False)
        path = tmp_path / "daemon.json"
        monkeypatch.setattr(daemon_process, "record_path", lambda: path, raising=False)
        yield daemon, child, checkout, path
    finally:
        for proc in (child, daemon):
            if proc is not None and proc.is_running():
                proc.kill()
        process.wait(timeout=5)
        process.stdout.close()


@pytest.mark.parametrize("case", ["missing", "damaged", "partial", "other", "wrong_cwd", "reused", "live"])
def test_cleanup_leaves_unverified_daemon_alone(dummy, case, monkeypatch):
    daemon, child, checkout, path = dummy
    record = {"pid": daemon.pid, "started": daemon.create_time(), "checkout": str(checkout),
              "owner": os.getpid()}
    if case != "live":
        _simulate_owner_exit(monkeypatch)
    if case == "other":
        record["checkout"] = str(checkout.parent)
    if case == "wrong_cwd":
        monkeypatch.setattr(daemon_process, "CHECKOUT", checkout.parent)
        record["checkout"] = str(checkout.parent)
    if case == "reused":
        record["started"] -= 1
    if case == "partial":
        del record["owner"]
    if case != "missing":
        path.write_text("{" if case == "damaged" else json.dumps(record))
    daemon_process.stop_orphan()
    assert daemon.is_running() and child.is_running()


def _simulate_owner_exit(monkeypatch):
    exists = psutil.pid_exists
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid != os.getpid() and exists(pid))


def test_recorded_orphan_and_child_are_stopped(dummy, monkeypatch):
    daemon, child, checkout, path = dummy
    daemon_process.record_daemon(daemon.pid)
    record = json.loads(path.read_text())
    assert record["checkout"] == str(checkout)
    _simulate_owner_exit(monkeypatch)
    daemon_process.stop_orphan()
    assert not daemon.is_running() and not child.is_running()
    assert not path.exists()


def test_exit_only_retires_the_matching_daemon_record(dummy):
    daemon, child, _, path = dummy
    daemon_process.record_daemon(daemon.pid)
    daemon_process.forget_daemon(child.pid)
    assert path.exists()
    daemon_process.forget_daemon(daemon.pid)
    assert not path.exists()
