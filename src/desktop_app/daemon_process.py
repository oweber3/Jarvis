"""The daemon subprocess of a source run: starting it, recording who owns it, and stopping an orphan.

Light enough for the launcher to start the daemon before it imports any window (``launcher.py``).
"""
from __future__ import annotations

import os
import queue
import secrets
import subprocess
import sys
import threading
from pathlib import Path
from typing import NamedTuple

import psutil

from jarvis.debug import debug_log
from jarvis.desktop_events import PREFIX, DesktopEvent

# Executables of the helper processes a Jarvis instance runs: the daemon and memory viewer (Python),
# an Ollama it launched and its model runners, the Codex and Claude CLIs, and MCP servers.
_HELPER_PROCESS_STEMS = frozenset({
    "jarvis", "python", "pythonw", "ollama", "ollama app", "llama-server",
    "codex", "claude", "node", "npx", "uv", "uvx",
})


def is_helper_process(name: str) -> bool:
    """Whether a descendant of an old instance is one of its helpers rather than an app it opened for the user."""
    stem = name.lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    return stem in _HELPER_PROCESS_STEMS or stem.startswith("python3")


def signal_process(proc, action: str) -> None:
    """``terminate`` or ``kill`` a process; one already gone is fine."""
    try:
        getattr(proc, action)()
    except psutil.NoSuchProcess:
        pass


def signal_helper(proc, action: str) -> None:
    """Like ``signal_process`` for a helper, whose refusal (e.g. access denied) is logged and skipped."""
    try:
        signal_process(proc, action)
    except psutil.Error as e:
        debug_log(f"Could not {action} helper process {proc.pid}: {e}", "desktop")


def wait_for_exit(proc, timeout: float) -> bool:
    """True once the process has exited (or is gone), False when it is still running after ``timeout``."""
    try:
        proc.wait(timeout=timeout)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        return False
    return True


CHECKOUT = Path(__file__).resolve().parents[2]


def record_path() -> Path:
    import hashlib
    from jarvis.config import _config_path

    checkout = hashlib.sha256(os.fsencode(CHECKOUT)).hexdigest()[:16]
    return _config_path().with_name(f"daemon-{checkout}.json")


def record_daemon(pid: int) -> None:
    from jarvis.config import _write_json

    if type(pid) is not int:
        return
    try:
        daemon = psutil.Process(pid)
        if daemon.ppid() != os.getpid():
            return
        record = {"pid": pid, "started": daemon.create_time(),
                  "checkout": str(CHECKOUT), "owner": os.getpid()}
        if _write_json(record_path(), record):
            debug_log("Recorded daemon ownership", "desktop")
            return
    except (OSError, psutil.Error):
        pass
    debug_log("Could not record daemon ownership", "desktop")


def forget_daemon(pid: int) -> None:
    from jarvis.config import _load_json

    if type(pid) is not int:
        return
    try:
        path = record_path()
        record = _load_json(path)
        if record.get("pid") == pid and record.get("owner") == os.getpid():
            path.unlink(missing_ok=True)
    except OSError:
        debug_log("Could not remove daemon record", "desktop")


def _helpers_of(daemon: psutil.Process) -> list[psutil.Process]:
    helpers = []
    for child in daemon.children(recursive=True):
        try:
            if child.pid != os.getpid() and is_helper_process(child.name()):
                helpers.append(child)
        except psutil.Error:
            continue
    return helpers


def stop_orphan() -> None:
    """Stop the daemon of a tray that has exited. Only a verified daemon can be stopped."""
    from jarvis.config import _read_json_object

    try:
        path = record_path()
        record = _read_json_object(path)
        pid, owner = record.get("pid"), record.get("owner")
        if (record.get("checkout") != str(CHECKOUT)
                or type(pid) is not int or pid <= 0 or pid == os.getpid()
                or type(owner) is not int or owner <= 0 or psutil.pid_exists(owner)):
            return
        daemon = psutil.Process(pid)
        if (daemon.create_time() != record.get("started")
                or Path(daemon.cwd()).resolve() != CHECKOUT
                or daemon.cmdline()[1:] != ["-m", "jarvis.main"]):
            return
        # On Windows the original parent PID survives the parent's exit.
        if sys.platform == "win32" and daemon.ppid() != owner:
            return
        helpers = _helpers_of(daemon)
        debug_log(f"Stopping orphaned daemon with {len(helpers)} helpers", "desktop")
        signal_process(daemon, "terminate")
        for child in helpers:
            signal_helper(child, "terminate")
        _, alive = psutil.wait_procs([daemon, *helpers], timeout=2)
        for proc in alive:
            signal_helper(proc, "kill")
        if _read_json_object(path) == record:
            path.unlink(missing_ok=True)
    except (OSError, ValueError, OverflowError, RecursionError, psutil.Error):
        debug_log("Could not verify or stop an orphaned daemon", "desktop")


_MILESTONES = frozenset(event.value for event in DesktopEvent)


class DaemonOutput:
    """A daemon's output, read as it is written and kept until someone asks for it.

    The pipe holds a few kilobytes. A daemon nobody reads yet would stop at its next line once that is full.
    """

    def __init__(self, stream):
        self._stream = stream
        self.milestones: list[DesktopEvent] = []  # reached so far, whether or not anyone has read the lines
        self._lines: queue.SimpleQueue = queue.SimpleQueue()
        threading.Thread(target=self._pump, name="daemon-output", daemon=True).start()

    def _pump(self) -> None:
        try:
            for line in iter(self._stream.readline, ""):
                self._lines.put(line)
                _, found, code = line.partition(PREFIX)
                if found and code.strip() in _MILESTONES:
                    self.milestones.append(DesktopEvent(code.strip()))
        except (OSError, ValueError) as exc:
            debug_log(f"daemon output ended early ({type(exc).__name__})", "desktop")
        self._lines.put("")

    def readline(self) -> str:
        """The next line, waiting for it. Empty once the daemon has closed its output."""
        line = self._lines.get()
        if not line:
            self._lines.put("")
        return line

    def close(self) -> None:
        self._stream.close()


class DaemonProcess(NamedTuple):
    process: subprocess.Popen
    autopilot_key: str  # marks this daemon's Autopilot lines, so nothing it merely prints can pass for one


def start_daemon_process() -> DaemonProcess:
    from jarvis.autopilot.protocol import KEY_VARIABLE

    env = os.environ.copy()
    source = str(CHECKOUT / "src")
    env["PYTHONPATH"] = f"{source}{os.pathsep}{env['PYTHONPATH']}" if "PYTHONPATH" in env else source
    # Tells the daemon that its stdin belongs to the desktop app, so it reads requests from it.
    env["JARVIS_STDIN_IPC"] = "1"
    key = env[KEY_VARIABLE] = secrets.token_hex(16)
    flags = 0
    if sys.platform == "win32":
        # No console window, and a process group of its own so CTRL_BREAK_EVENT reaches it.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [sys.executable, "-m", "jarvis.main"], cwd=CHECKOUT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
        creationflags=flags,
    )
    process.stdout = DaemonOutput(process.stdout)
    record_daemon(process.pid)
    return DaemonProcess(process, key)


def abandon(daemon: DaemonProcess) -> None:
    """Stop a daemon nobody took over, with the helpers it has already started."""
    debug_log("stopping a daemon that was started early and never used", "desktop")
    helpers = []
    try:
        running = psutil.Process(daemon.process.pid)
        if running.ppid() == os.getpid():
            helpers = _helpers_of(running)
    except psutil.Error:
        pass
    daemon.process.terminate()
    for helper in helpers:
        signal_helper(helper, "terminate")
    try:
        daemon.process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        daemon.process.kill()
    for helper in psutil.wait_procs(helpers, timeout=2)[1]:
        signal_helper(helper, "kill")
    forget_daemon(daemon.process.pid)
