"""
Jarvis Desktop App - System Tray Application

A cross-platform system tray app for controlling the Jarvis voice assistant.
Supports Windows, Ubuntu (Linux), and macOS.
"""

from __future__ import annotations
import sys
import os
import time

# Fix OpenBLAS threading crash in bundled apps
# Must be set before numpy is imported (via faster-whisper, etc.)
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
os.environ.setdefault('MKL_NUM_THREADS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')
# Hugging Face uses this non-terminal mode to emit actual byte progress.
# Set it before importing tqdm, including in the inherited daemon environment.
os.environ.setdefault('TQDM_POSITION', '-1')

# Suppress pkg_resources deprecation warning from webrtcvad
import warnings
warnings.filterwarnings('ignore', message='pkg_resources is deprecated',
                        category=UserWarning)

# Note: QtWebEngine is not used on macOS bundled apps due to sandbox/bundling issues
# The Memory Viewer opens in the system browser instead (see MemoryViewerWindow)

import subprocess
import signal
import psutil
import threading
import traceback
import weakref
import atexit
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from desktop_app.cuda_recovery import CudaRecoveryAction
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu, QMainWindow, QTextEdit, QVBoxLayout, QHBoxLayout, QWidget, QLabel, QDialog, QPushButton, QProgressBar, QFrame
from PyQt6.QtGui import QIcon, QAction, QFont, QTextCursor, QTextCharFormat, QColor
from PyQt6.QtCore import QTimer, Qt, pyqtSignal, QObject, QThread, QUrl
from desktop_app.qt_worker import KeepAliveWorker

# Global lock file handle (must remain open for the lock to persist)
_lock_file_handle = None
# Byte offset used for the lock region — deliberately beyond where PID content
# lives (bytes 0–~10) so other processes can still read the PID while the lock
# is held.  Windows msvcrt.locking() creates mandatory locks that block ALL
# access (including reads from other handles) on the locked bytes, so locking
# at byte 0 would make the PID unreadable by a second instance.
_LOCK_OFFSET = 1024

# Try to import WebEngine (optional dependency for embedded memory viewer)
try:
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    HAS_WEBENGINE = True
except ImportError:
    HAS_WEBENGINE = False
    QWebEngineView = None

from jarvis.debug import debug_log
from jarvis.config import default_config_path, _default_db_path, OFFERED_CHAT_MODELS, get_supported_model_ids
from desktop_app.diary_dialog import DiaryUpdateDialog
from desktop_app.themes import (
    HUD_COLORS, ORB_PALETTE, apply_application_theme, apply_theme, divider, section_label, window_heading, line_icon, line_icon_svg,
    set_menu_icon, set_role,
)
from desktop_app.repository import issue_report_url
from desktop_app.log_output import LogStream, StartupLogCapture, clean_log, parse_progress
from desktop_app.face_widget import FaceWindow
from desktop_app.ready_sound import play_ready_sound
from desktop_app.tray_notifications import TrayNotifications
from jarvis.desktop_events import DesktopEvent, PREFIX as DESKTOP_EVENT_PREFIX


_LOG_SEPARATOR = "─" * 50

# Orb colour of each tray icon, for when the icon file is missing.
_TRAY_FALLBACK_COLOURS = {
    "icon_idle.png": "slate_mid",
    "icon_listening.png": "cyan",
    "icon_thinking.png": "indigo",
}


_IDLE_ORB_STATES = frozenset({"offline", "starting up", "error", "muted"})


def tray_icon_name(listening: bool, orb_state: str) -> str:
    """The tray icon file for the daemon state: idle, listening, or thinking while a reply is worked out."""
    if not listening or orb_state in _IDLE_ORB_STATES:
        return "icon_idle.png"
    return "icon_thinking.png" if orb_state == "thinking" else "icon_listening.png"


@dataclass
class OllamaRuntimeOwnership:
    """Tracks whether this desktop session launched the local Ollama runtime."""

    started_by_jarvis: bool = False
    launch_method: str = ""
    process: Optional[subprocess.Popen] = None
    stopped: bool = False


@dataclass(frozen=True)
class RuntimeStatusSnapshot:
    """Current desktop runtime state shown in the tray diagnostics dialog."""

    daemon_state: str
    daemon_mode: str
    daemon_pid: Optional[int]
    ollama_needed: bool
    ollama_running: bool
    ollama_version: Optional[str]
    ollama_owner: str
    ollama_launch_method: str
    low_power_mode: bool
    llm_provider: str
    chat_model: str
    embedding_provider: str
    embedding_model: str
    mcp_count: int


class RuntimeStatusSignals(QObject):
    """Carries a collected runtime snapshot back to the GUI thread."""

    ready = pyqtSignal(object)


class UpdateCheckSignals(QObject):
    """Carries an update check's result (status, whether to report "no update") to the GUI thread."""

    checked = pyqtSignal(object, bool)


class ReplyModeSignals(QObject):
    """Carries the daemon's reply-mode state (active mode, allowed modes) to the GUI thread."""

    state = pyqtSignal(str, list)


class AutopilotSignals(QObject):
    """Carries Autopilot's events (``jarvis.autopilot.protocol``) to the GUI thread; ``None`` when the daemon is gone."""

    event = pyqtSignal(object)


class ConfirmIpcSignals(QObject):
    """Carries a daemon subprocess's ``__CONFIRM__:`` lines, with that daemon's relay, to the GUI thread."""

    line_received = pyqtSignal(str, object)


def _should_emit_as_log(line: str) -> bool:
    """Whether a daemon output line belongs in the general log viewer.

    Confirmation requests are kept out of the log because they
    name the action's target (a file, a process, an app). Diary IPC stays: it
    carries progress and token deltas the log window exists to show.
    Reply-mode state events are machine data; the daemon prints its own
    readable line for every switch. The web chat announcement carries the
    server's identity token, which stays between the daemon and the app.
    Autopilot events carry labels naming what is on the user's screen.
    """
    from jarvis.autopilot.protocol import EVENT_PREFIX as AUTOPILOT_EVENT_PREFIX
    from jarvis.daemon import (
        ASSISTANT_STATE_IPC_PREFIX, REPLY_MODE_EVENT_PREFIX, WEB_CHAT_EVENT_PREFIX,
    )
    from jarvis.tools.confirmation_pipe import CONFIRM_IPC_PREFIX

    if line.startswith(REPLY_MODE_EVENT_PREFIX):
        return False
    # Found anywhere: another thread's output can end up in front of them on the same line.
    return (CONFIRM_IPC_PREFIX not in line and WEB_CHAT_EVENT_PREFIX not in line
            and ASSISTANT_STATE_IPC_PREFIX not in line and AUTOPILOT_EVENT_PREFIX not in line)


def autopilot_configured() -> bool:
    """Whether Settings allow Autopilot on this computer."""
    from jarvis.config import load_settings
    try:
        return sys.platform == "win32" and load_settings().autopilot_enabled
    except Exception as exc:
        debug_log(f"autopilot setting unavailable: {type(exc).__name__}", "desktop")
        return False


def _face_state_from_line(line: str):
    """The ``JarvisState`` a subprocess daemon's ``__ASSISTANT_STATE__:`` line carries, or ``None``.

    Found anywhere in the line, since another thread's output can end up in front of it."""
    import re
    from jarvis.daemon import ASSISTANT_STATE_IPC_PREFIX
    from desktop_app.face_widget import JarvisState
    at = line.find(ASSISTANT_STATE_IPC_PREFIX)
    if at < 0:
        return None
    value = re.match(r"[a-z_]*", line[at + len(ASSISTANT_STATE_IPC_PREFIX):]).group(0)
    try:
        return JarvisState(value)
    except ValueError:
        return None


def _web_chat_token_from_line(line: str, preferred_port: int) -> tuple:
    """Only accept the daemon's chosen port for this run's configured loopback listener."""
    import json
    from jarvis.daemon import WEB_CHAT_EVENT_PREFIX
    try:
        event = json.loads(line[len(WEB_CHAT_EVENT_PREFIX):])
        data = event["data"] if event.get("type") == "ready" else {}
        token, port = data.get("token"), data.get("port")
        requested = data.get("requested_port", port)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, None
    if (not isinstance(token, str) or not token or type(port) is not int or not 1024 <= port <= 65535
            or type(requested) is not int or requested != preferred_port):
        return None, None
    return token, port


def _collect_runtime_status_snapshot(
    *,
    is_listening: bool,
    is_bundled: bool,
    daemon_process,
    daemon_thread,
    ollama_runtime_ownership: Optional[OllamaRuntimeOwnership],
    settings_loader=None,
    ollama_checker=None,
) -> RuntimeStatusSnapshot:
    """Collect runtime status without mutating desktop or daemon state."""
    if settings_loader is None:
        from jarvis.config import load_settings as settings_loader
    if ollama_checker is None:
        from desktop_app.setup_wizard import check_ollama_server as ollama_checker

    cfg = None
    try:
        cfg = settings_loader()
        ollama_needed, _chat_on_ollama = _ollama_runtime_flags(cfg)
    except Exception as exc:
        debug_log(f"runtime status config load failed: {exc}", "desktop")
        ollama_needed = True

    try:
        ollama_running, ollama_version = ollama_checker()
    except Exception as exc:
        debug_log(f"runtime status Ollama check failed: {exc}", "desktop")
        ollama_running, ollama_version = False, None

    daemon_pid = None
    if is_listening:
        if daemon_process is not None:
            daemon_pid = getattr(daemon_process, "pid", None)
        elif is_bundled and daemon_thread is not None:
            daemon_pid = os.getpid()

    ownership = ollama_runtime_ownership or OllamaRuntimeOwnership()
    if ownership.started_by_jarvis and not ownership.stopped:
        ollama_owner = "Jarvis"
    elif ollama_running:
        ollama_owner = "External"
    else:
        ollama_owner = "None"

    llm_provider = "unknown"
    chat_model = "unknown"
    embedding_provider = "unknown"
    embedding_model = "unknown"
    low_power_mode = False
    mcp_count = 0
    if cfg is not None:
        llm_provider = str(getattr(cfg, "llm_provider", "") or "unknown")
        chat_model = str(getattr(cfg, "llm_chat_model", "") or "unknown")
        embedding_provider = str(
            getattr(cfg, "embedding_provider", "") or llm_provider or "unknown"
        )
        embedding_model = str(getattr(cfg, "embedding_model", "") or "unknown")
        low_power_mode = getattr(cfg, "low_power_mode", False) is True
        mcps = getattr(cfg, "mcps", {}) or {}
        mcp_count = len(mcps) if isinstance(mcps, dict) else 0

    return RuntimeStatusSnapshot(
        daemon_state="Listening" if is_listening else "Stopped",
        daemon_mode="bundled" if is_bundled else "subprocess",
        daemon_pid=daemon_pid,
        ollama_needed=ollama_needed,
        ollama_running=ollama_running,
        ollama_version=ollama_version,
        ollama_owner=ollama_owner,
        ollama_launch_method=ownership.launch_method or "n/a",
        low_power_mode=low_power_mode,
        llm_provider=llm_provider,
        chat_model=chat_model,
        embedding_provider=embedding_provider,
        embedding_model=embedding_model,
        mcp_count=mcp_count,
    )


def _runtime_status_rows(snapshot: RuntimeStatusSnapshot) -> list[tuple[str, str, str]]:
    """Return ``(section, key, value)`` rows for the runtime status dialog.

    The dialog and the ``_format_runtime_status`` text share these rows, so
    they stay in sync from one source of truth.
    """
    pid = str(snapshot.daemon_pid) if snapshot.daemon_pid is not None else "n/a"
    ollama_running = (
        f"Yes ({snapshot.ollama_version})"
        if snapshot.ollama_running and snapshot.ollama_version
        else "Yes"
        if snapshot.ollama_running
        else "No"
    )
    return [
        ("Assistant", "State", snapshot.daemon_state),
        ("Assistant", "Mode", snapshot.daemon_mode),
        ("Assistant", "PID", pid),
        ("Assistant", "Low Power Mode", "On" if snapshot.low_power_mode else "Off"),
        ("Ollama", "Needed", "Yes" if snapshot.ollama_needed else "No"),
        ("Ollama", "Running", ollama_running),
        ("Ollama", "Owner", snapshot.ollama_owner),
        ("Ollama", "Launch method", snapshot.ollama_launch_method),
        ("Models", "Provider", snapshot.llm_provider),
        ("Models", "Chat", snapshot.chat_model),
        (
            "Models",
            "Embeddings",
            f"{snapshot.embedding_provider} / {snapshot.embedding_model}",
        ),
        ("MCP", "Configured servers", str(snapshot.mcp_count)),
    ]


def _format_runtime_status(snapshot: RuntimeStatusSnapshot) -> str:
    """Format a runtime status snapshot for the tray diagnostics dialog."""
    lines: list[str] = ["Runtime Status", ""]
    current_section = None
    for section, key, value in _runtime_status_rows(snapshot):
        if section != current_section:
            if current_section is not None:
                lines.append("")
            lines.append(section)
            current_section = section
        lines.append(f"  {key}: {value}")
    return "\n".join(lines)


class RuntimeStatusDialog(QDialog):
    """Themed diagnostic summary of Jarvis' active runtime.

    Renders the collected snapshot as a HUD panel: section section_labels, aligned
    key/value rows (muted keys, monospace values), and a Close button.
    Snapshot collection stays on the worker thread; this dialog only renders
    the data it is handed.
    """

    def __init__(self, snapshot: RuntimeStatusSnapshot, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Runtime Status")
        apply_theme(self)
        self.setMinimumWidth(440)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        heading, _, _ = window_heading("Runtime Status")
        layout.addWidget(heading)
        layout.addWidget(divider())

        panel = QFrame()
        panel.setObjectName("card")
        panel_layout = QVBoxLayout(panel)
        panel_layout.setSpacing(4)
        current_section = None
        for section, key, value in _runtime_status_rows(snapshot):
            if section != current_section:
                if current_section is not None:
                    panel_layout.addSpacing(10)
                panel_layout.addWidget(section_label(section))
                current_section = section
            row = QHBoxLayout()
            key_label = QLabel(key)
            key_label.setObjectName("key")
            value_label = QLabel(value)
            value_label.setObjectName("value")
            value_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            row.addWidget(key_label)
            row.addStretch(1)
            row.addWidget(value_label)
            panel_layout.addLayout(row)
        layout.addWidget(panel)

        close_btn = QPushButton("Close")
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        button_row.addWidget(close_btn)
        layout.addLayout(button_row)


def _hidden_server_popen_kwargs() -> dict:
    """Popen kwargs that start a background server with a hidden console.

    The server gets its own console with no window, and console helpers it
    spawns (Ollama's GPU-discovery processes) share it. ``DETACHED_PROCESS``
    must not be added: Windows then ignores ``CREATE_NO_WINDOW``, the server
    has no console, and every helper opens a visible terminal window.
    """
    if sys.platform != "win32":
        return {}
    return {"creationflags": subprocess.CREATE_NO_WINDOW}


def _stop_owned_ollama_runtime(
    ownership: Optional[OllamaRuntimeOwnership],
    *,
    timeout_sec: float = 5.0,
    command_runner=subprocess.run,
) -> bool:
    """Stop Ollama only when this desktop session launched it.

    Returns True when a stop command was sent, False when there was no owned
    runtime to stop. This is intentionally conservative: a pre-existing
    user-managed Ollama process is left alone.
    """
    if (
        ownership is None
        or not ownership.started_by_jarvis
        or ownership.stopped
    ):
        return False

    stopped = False
    process = ownership.process

    if ownership.launch_method == "macos_app" and sys.platform == "darwin":
        try:
            result = command_runner(
                ["osascript", "-e", 'tell application "Ollama" to quit'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout_sec,
                check=False,
            )
            stopped = True
            if getattr(result, "returncode", 0) != 0:
                debug_log("Ollama AppleScript quit failed, falling back to TERM", "desktop")
                command_runner(
                    ["pkill", "-TERM", "-x", "Ollama"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout_sec,
                    check=False,
                )
                command_runner(
                    [
                        "pkill",
                        "-TERM",
                        "-f",
                        "/Applications/Ollama.app/Contents/Resources/ollama serve",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout_sec,
                    check=False,
                )
        except Exception as exc:
            debug_log(f"failed to stop owned Ollama.app runtime: {exc}", "desktop")
    elif process is not None:
        try:
            if process.poll() is None:
                if sys.platform == "win32":
                    # Ollama's model runners (llama-server.exe) are children of
                    # the server; ending only the server leaves them running.
                    command_runner(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=timeout_sec,
                        check=False,
                    )
                else:
                    process.terminate()
                stopped = True
                try:
                    process.wait(timeout=timeout_sec)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=timeout_sec)
        except Exception as exc:
            debug_log(f"failed to stop owned Ollama serve process: {exc}", "desktop")

    ownership.stopped = stopped
    if stopped:
        debug_log("owned Ollama runtime stopped", "desktop")
    return stopped


def _trim_extension_modules(logs: str) -> str:
    """Shorten the faulthandler 'Extension modules:' line to a brief summary.

    This line typically consumes 1500-2500 chars of module names that rarely
    help with crash diagnosis.  Replacing it frees space for the critical
    'Fatal Python error' header and current-thread stack trace.
    """
    import re
    # Match "Extension modules: mod1, mod2, ... (total: N)\n"
    m = re.search(
        r'^(Extension modules:) [^\n]+\(total: (\d+)\)\s*$',
        logs, re.MULTILINE,
    )
    if m:
        return logs[:m.start()] + f"{m.group(1)} ({m.group(2)} total — trimmed for brevity)\n" + logs[m.end():]

    # Fallback: line without "(total: N)" — just truncate after first few modules
    m = re.search(
        r'^(Extension modules:) (.{80}).+$',
        logs, re.MULTILINE,
    )
    if m:
        return logs[:m.start()] + f"{m.group(1)} {m.group(2)}... (trimmed)\n" + logs[m.end():]

    return logs


def _extract_fatal_section(logs: str) -> str:
    """Extract a Python or Windows fatal exception header and current thread stack.

    In faulthandler dumps these lines carry the actual crash cause and
    appear between the fatal error line and the first other thread
    (i.e. the first ``Thread 0x`` header after ``Current thread 0x``).
    Returns "" if not found.
    """
    import re
    m = re.search(r'^(?:Fatal Python error|Windows fatal exception): .+$', logs, re.MULTILINE)
    if not m:
        return ""

    start = m.start()

    # Grab everything up to (but not including) the first "Thread 0x" header.
    # "Current thread 0x..." uses a different prefix so won't match here.
    rest = logs[start:]
    first_other_thread = next(re.finditer(r'^Thread 0x', rest, re.MULTILINE), None)
    if first_other_thread:
        end = start + first_other_thread.start()
    else:
        # No other thread header — take up to 500 chars
        end = start + min(500, len(rest))

    return logs[start:end].rstrip() + "\n"


def _snap_to_line_boundary(text: str) -> str:
    """Advance past a partial first line so truncated output starts cleanly."""
    newline_idx = text.find('\n')
    if newline_idx != -1 and newline_idx < 200:
        return text[newline_idx + 1:]
    return text


def _truncate_logs_for_report(logs: str, max_len: int) -> str:
    """Truncate logs keeping init section + recent tail.

    Recent logs are more valuable for debugging, so we preserve the tail.
    The init section (everything up to the last separator line) is kept
    for context (version, platform, configuration info).

    For faulthandler crash dumps, the bulky 'Extension modules:' line is
    trimmed first and the 'Fatal Python error' header + current thread
    stack are preserved as a priority section so the root cause survives
    truncation.
    """
    # Trim the Extension modules line before size check — it wastes ~1700
    # chars of budget on module names that almost never help diagnose a crash.
    if "Extension modules:" in logs:
        logs = _trim_extension_modules(logs)

    if len(logs) <= max_len:
        return logs

    marker = "\n\n... (truncated) ...\n\n"

    # Find the init section: everything up to and including the last separator line
    last_sep = logs.rfind(_LOG_SEPARATOR)
    if last_sep != -1:
        init_end = logs.find('\n', last_sep)
        if init_end == -1:
            init_end = last_sep + len(_LOG_SEPARATOR)
        else:
            init_end += 1  # Include the newline
        init_section = logs[:init_end]
    else:
        # No separator found (e.g. crash logs); skip init preservation
        init_section = ""

    # For faulthandler dumps, extract the fatal error + current thread stack
    # as a second must-keep section (the most diagnostic part of the dump).
    fatal_section = _extract_fatal_section(logs)

    # Cap fatal_section so it never alone exceeds the budget
    fatal_cap = max(0, max_len - len(marker) - 200)  # leave room for tail
    if len(fatal_section) > fatal_cap:
        fatal_section = fatal_section[:fatal_cap].rstrip() + "\n"

    if len(init_section) + len(fatal_section) + len(marker) * 2 >= max_len:
        # Budget too tight — keep fatal section + tail only
        if fatal_section:
            tail_budget = max(0, max_len - len(fatal_section) - len(marker))
            if tail_budget == 0:
                return fatal_section[:max_len]
            tail_part = _snap_to_line_boundary(logs[-tail_budget:])
            return fatal_section + marker + tail_part

        # No fatal section — just keep the tail
        tail_budget = max(0, max_len - len(marker))
        tail_part = _snap_to_line_boundary(logs[-tail_budget:])
        return marker.lstrip() + tail_part

    # Build: init_section + marker + fatal_section + marker + tail
    fixed_parts = init_section + marker + fatal_section
    if fatal_section:
        fixed_parts += marker

    tail_budget = max(0, max_len - len(fixed_parts))
    tail_part = _snap_to_line_boundary(logs[-tail_budget:])

    return fixed_parts + tail_part


def setup_crash_logging():
    """Set up crash logging for the bundled app to capture startup errors."""
    if getattr(sys, 'frozen', False):
        # Running as bundled app - use shared crash path helper
        crash_log, _, _ = get_crash_paths()
        log_file = crash_log
        log_dir = log_file.parent

        try:
            log_dir.mkdir(parents=True, exist_ok=True)

            # Redirect stdout and stderr to log file with line buffering for immediate writes
            # buffering=1 means line-buffered mode (flush on newline)
            log_handle = open(log_file, 'w', encoding='utf-8', buffering=1)
            sys.stdout = log_handle
            sys.stderr = log_handle

            # Enable faulthandler to dump Python traceback on segfaults/aborts
            # This catches SIGSEGV, SIGFPE, SIGABRT, SIGBUS, SIGILL
            import faulthandler
            faulthandler.enable(file=log_handle)

            print(f"=== Jarvis Desktop App Crash Log ===", flush=True)
            print(f"Timestamp: {__import__('datetime').datetime.now()}", flush=True)
            print(f"Platform: {sys.platform}", flush=True)
            print(f"Python: {sys.version}", flush=True)
            print(f"Executable: {sys.executable}", flush=True)
            print(f"Frozen: {getattr(sys, 'frozen', False)}", flush=True)
            print(f"Bundle dir: {getattr(sys, '_MEIPASS', 'N/A')}", flush=True)
            print("=" * 50, flush=True)
            print(f"📁 This log: {log_file}", flush=True)
            if sys.platform == "darwin":
                print(f"📁 System crash reports: ~/Library/Logs/DiagnosticReports/", flush=True)
            elif sys.platform == "win32":
                print(f"📁 Windows Event Viewer: eventvwr.msc → Windows Logs → Application", flush=True)
            print("=" * 50, flush=True)
            print(flush=True)

            return log_file
        except Exception as e:
            # If we can't set up logging, at least try to show a dialog
            return None
    return None


def get_crash_paths() -> tuple[Path, Path, Path]:
    """Get paths for crash log, marker, and previous crash log."""
    from desktop_app.paths import get_log_dir
    log_dir = get_log_dir()

    crash_log = log_dir / "jarvis_desktop_crash.log"
    crash_marker = log_dir / ".crash_marker"
    previous_crash = log_dir / "previous_crash.log"

    return crash_log, crash_marker, previous_crash


def collect_macos_crash_report(
    crash_log_path: Path,
    diagnostics_dir: Optional[Path] = None,
    max_frames: int = 20,
) -> Optional[str]:
    """Collect the macOS native crash report (``.ips``) for a crashed
    session, if one exists.

    "Fatal Python error: Aborted" crashes are C-level aborts whose native
    stack faulthandler cannot capture (it only dumps Python frames). The
    OS still writes a full report to ``~/Library/Logs/DiagnosticReports/``;
    surfacing its exception type and top native frames alongside the Python
    dump makes these crashes diagnosable (#584/#575/#576).

    Returns a short human-readable excerpt (exception type, termination
    indicator, process name and the top native frames of the crashed
    thread), or ``None`` when no report applies: non-macOS platform,
    missing/empty diagnostics directory, no report newer than the crash
    log, or unparseable content.
    """
    if sys.platform != "darwin":
        return None
    try:
        if diagnostics_dir is None:
            diagnostics_dir = Path.home() / "Library" / "Logs" / "DiagnosticReports"
        if not diagnostics_dir.is_dir():
            return None

        app_name = "Jarvis"
        since = crash_log_path.stat().st_mtime if crash_log_path.exists() else 0.0

        candidates = []
        for report in diagnostics_dir.glob(f"{app_name}-*.ips"):
            try:
                if report.stat().st_mtime >= since:
                    candidates.append(report)
            except OSError:
                continue
        if not candidates:
            return None
        newest = max(candidates, key=lambda p: p.stat().st_mtime)

        raw_text = newest.read_text(encoding="utf-8", errors="replace")
        # .ips files are usually two lines (metadata dict, then the JSON
        # payload), but the payload can also span multiple lines when the
        # system pretty-prints it. Try the whole file, then everything after
        # the first (metadata) line, then the last line alone.
        import json as _json
        lines = raw_text.splitlines()
        candidates = [raw_text]
        if lines:
            candidates.append("\n".join(lines[1:]))
            candidates.append(lines[-1])
        data = None
        for candidate in candidates:
            stripped = candidate.strip()
            if not stripped.startswith("{"):
                continue
            try:
                data = _json.loads(stripped)
                break
            except Exception:
                continue
        if not isinstance(data, dict):
            return None

        parts = [f"🧵 Native crash report: {newest.name}"]
        exc = data.get("exception") or {}
        if exc.get("type"):
            parts.append(f"  Exception: {exc['type']}")
        term = data.get("termination") or {}
        if term.get("indicator"):
            parts.append(f"  Termination: {term['indicator']}")

        crashed = None
        for thread in data.get("threads") or []:
            if thread.get("triggered"):
                crashed = thread
                break
        if crashed is None and data.get("threads"):
            crashed = data["threads"][0]
        frames = (crashed or {}).get("frames") or []
        if frames:
            parts.append("  Native frames (crashed thread):")
            for frame in frames[:max_frames]:
                # ``symbol`` is the demangled name; ``symbolLocation`` is a
                # byte offset — never fall back to it for display.
                symbol = frame.get("symbol")
                if not isinstance(symbol, str) or not symbol:
                    symbol = "?"
                parts.append(f"    {symbol}")
        return "\n".join(parts)
    except Exception:
        return None


_NATIVE_STAGES = {
    DesktopEvent.PIPER_RENDERING: "🔊 Piper is rendering its first sentence",
    DesktopEvent.PIPER_AUDIO_READY: "🔊 Piper returned audio",
}


def check_previous_crash() -> Optional[str]:
    """
    Check if previous session crashed and return crash details if so.

    Returns crash log content if previous session crashed, None otherwise.
    """
    try:
        crash_log, crash_marker, previous_crash = get_crash_paths()

        if crash_marker.exists():
            # Previous session didn't exit cleanly
            crash_marker.unlink()

            crash_content = None

            # Check for crash log content
            if crash_log.exists():
                content = crash_log.read_text(encoding='utf-8', errors='replace')
                # A native exit() can bypass Python and faulthandler completely.
                if content.rstrip().endswith(_NATIVE_STAGES[DesktopEvent.PIPER_RENDERING]):
                    content += "\nError: Jarvis stopped before Piper returned audio.\n"
                if any(key in content for key in ('Fatal', 'Windows fatal exception:', 'Error', 'Traceback')):
                    from desktop_app.report_filter import report_safe_log
                    # The bundled app's crash log holds the daemon's output, conversation included.
                    crash_content = report_safe_log(content)
                    # On macOS, append the native .ips stack so the crash
                    # dialog and report-issue body carry the C-level abort
                    # source faulthandler cannot show.
                    native = collect_macos_crash_report(crash_log)
                    if native:
                        crash_content += f"\n{native}\n"
                    # Save to previous_crash for reference
                    previous_crash.write_text(crash_content, encoding='utf-8')

            return crash_content

        return None
    except Exception:
        return None


def mark_session_started():
    """Mark that a session has started (for crash detection)."""
    try:
        _, crash_marker, _ = get_crash_paths()
        crash_marker.touch()
    except Exception:
        pass


def mark_session_clean_exit():
    """Mark that session exited cleanly (remove crash marker)."""
    try:
        _, crash_marker, _ = get_crash_paths()
        crash_marker.unlink(missing_ok=True)
    except Exception:
        pass


TRANSLOCATED_LAUNCH_MESSAGE = (
    "macOS is running Jarvis from a temporary read-only copy because it was opened "
    "outside the Applications folder. Like this, Jarvis can be unstable and cannot "
    "install updates.\n\nQuit, move Jarvis.app into Applications, then open it from there."
)


def _ask_translocated_launch(message: str) -> bool:
    """Ask whether to continue from a translocated copy. True to continue."""
    from PyQt6.QtWidgets import QMessageBox
    msg = QMessageBox()
    msg.setIcon(QMessageBox.Icon.Warning)
    msg.setWindowTitle("Move Jarvis to Applications")
    msg.setText("Jarvis is not running from the Applications folder")
    msg.setInformativeText(message)
    quit_btn = msg.addButton("Quit", QMessageBox.ButtonRole.RejectRole)
    continue_btn = msg.addButton("Continue Anyway", QMessageBox.ButtonRole.AcceptRole)
    msg.setDefaultButton(quit_btn)
    apply_theme(msg)
    msg.exec()
    return msg.clickedButton() is continue_btn


def confirm_launch_location(ask=_ask_translocated_launch) -> bool:
    """Warn a Mac user running a translocated copy. False means quit."""
    from desktop_app.updater import running_translocated
    if not running_translocated():
        return True
    debug_log("Launched from a translocated copy, asking the user", "desktop")
    proceed = ask(TRANSLOCATED_LAUNCH_MESSAGE)
    debug_log(f"Translocated launch: {'continuing' if proceed else 'quitting'}", "desktop")
    return proceed


def show_crash_report_dialog(crash_content: str) -> None:
    """
    Show a dialog offering to submit a crash report to GitHub.

    Args:
        crash_content: The crash log content to include in the report.
    """
    try:
        from PyQt6.QtWidgets import (
            QDialog, QVBoxLayout, QHBoxLayout, QLabel,
            QPushButton, QTextEdit, QCheckBox
        )
        from PyQt6.QtCore import Qt
        import webbrowser
        from jarvis import get_version
        from jarvis.utils.redact import scrub_secrets

        class CrashReportDialog(QDialog):
            def __init__(self, crash_info: str):
                super().__init__()
                # Same redaction Report Issue applies, so the preview shows exactly what the report carries.
                self.crash_info = scrub_secrets(crash_info)
                self.setWindowTitle("Jarvis Crash Report")
                self.setMinimumSize(600, 450)
                apply_theme(self)
                self._setup_ui()

            def _setup_ui(self):
                layout = QVBoxLayout(self)
                layout.setContentsMargins(24, 20, 24, 20)
                layout.setSpacing(12)

                # Header
                heading, header, _ = window_heading("Jarvis crashed in the previous session")
                set_role(header, "title-error")
                header.setWordWrap(True)
                layout.addWidget(heading)

                # Description
                desc = QLabel(
                    "Would you like to report this crash? This helps us fix bugs faster.\n"
                    "The report will open as a GitHub issue (you can review before submitting)."
                )
                desc.setWordWrap(True)
                desc.setObjectName("body")
                layout.addWidget(desc)
                layout.addWidget(divider())

                # Crash log preview
                layout.addWidget(section_label("Crash details, included in the report"))

                self.log_preview = QTextEdit()
                self.log_preview.setObjectName("console")
                self.log_preview.setPlainText(self.crash_info[:3000])  # Limit preview
                self.log_preview.setReadOnly(True)
                self.log_preview.setMaximumHeight(200)
                layout.addWidget(self.log_preview)

                # Privacy note
                privacy = QLabel(
                    "No personal data is collected. You control what's submitted via GitHub."
                )
                privacy.setObjectName("hint")
                privacy.setWordWrap(True)
                layout.addWidget(privacy)

                # Buttons
                btn_layout = QHBoxLayout()
                btn_layout.addStretch()

                dismiss_btn = QPushButton("Dismiss")
                dismiss_btn.clicked.connect(self.reject)
                btn_layout.addWidget(dismiss_btn)

                report_btn = QPushButton("Report on GitHub")
                report_btn.setObjectName("primary")
                report_btn.clicked.connect(self._open_github_issue)
                btn_layout.addWidget(report_btn)

                layout.addLayout(btn_layout)

            def _open_github_issue(self):
                """Open GitHub issue with crash details pre-filled."""
                try:
                    version = get_version()
                except Exception:
                    version = "unknown"

                # Truncate crash info for URL (GitHub has limits)
                # Keep init lines + recent tail (recent logs are most useful for debugging)
                truncated = _truncate_logs_for_report(self.crash_info, 4000)
                # Escape backtick fences so log content can't break out of the code block
                truncated = truncated.replace('```', '`` `')

                title = "Crash Report"
                body = f"""## Crash Report

**Version:** {version}
**Platform:** {sys.platform}

### Crash Log
```
{truncated}
```

### Steps to Reproduce
(Please describe what you were doing when the crash occurred)

1.
2.
3.

### Additional Context
(Any other relevant information)
"""
                # URL encode
                url = issue_report_url(title, body, 'bug,crash')

                webbrowser.open(url)
                self.accept()

        dialog = CrashReportDialog(crash_content)
        dialog.exec()

    except Exception as e:
        debug_log(f"failed to show crash report dialog: {e}", "desktop")


def tested_chat_models_text() -> str:
    """Comma-separated IDs of every chat model the app offers, for the warning dialog."""
    return ", ".join(sorted(OFFERED_CHAT_MODELS))


def check_model_support() -> Optional[str]:
    """
    Check if the configured chat model is one the app offers.

    Returns the model name if it is not, None if it is.
    """
    try:
        from jarvis.config import load_config, DEFAULT_CHAT_MODEL
        config = load_config()
        model = config.get("ollama_chat_model", DEFAULT_CHAT_MODEL)

        # Normalize model name (remove tag if it matches base)
        base_model = model.split(":")[0] if ":" in model else model

        # Check against supported models (also check base name)
        supported_ids = get_supported_model_ids()
        for supported in supported_ids:
            supported_base = supported.split(":")[0]
            if model == supported or base_model == supported_base:
                return None

        debug_log("configured chat model is not one the app offers", "desktop")
        return model
    except Exception:
        return None


def show_unsupported_model_dialog(model_name: str) -> bool:
    """
    Show a dialog warning about unsupported model.

    Args:
        model_name: The name of the unsupported model.

    Returns:
        True if user wants to open setup wizard, False to continue anyway.
    """
    try:
        from PyQt6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton

        class UnsupportedModelDialog(QDialog):
            def __init__(self, model: str):
                super().__init__()
                self.model = model
                self.open_wizard = False
                self.setWindowTitle("Unsupported Model")
                self.setMinimumWidth(500)
                apply_theme(self)
                self._setup_ui()

            def _setup_ui(self):
                layout = QVBoxLayout(self)
                layout.setSpacing(16)
                layout.setContentsMargins(24, 24, 24, 24)

                # Header
                heading, _, _ = window_heading("Using an unofficial model")
                layout.addWidget(heading)
                layout.addWidget(divider())

                # Description
                supported_list = tested_chat_models_text()
                desc = QLabel(
                    f"You're using <b>{self.model}</b> which hasn't been tested with Jarvis.\n\n"
                    f"Tested models: <b>{supported_list}</b>\n\n"
                    "Other models may work but could have issues with tool calling, "
                    "response formatting, or performance."
                )
                desc.setWordWrap(True)
                desc.setObjectName("body")
                desc.setTextFormat(desc.textFormat().RichText)
                layout.addWidget(desc)

                layout.addSpacing(8)

                # Buttons
                btn_layout = QHBoxLayout()
                btn_layout.addStretch()

                continue_btn = QPushButton("Continue Anyway")
                continue_btn.clicked.connect(self.accept)
                btn_layout.addWidget(continue_btn)

                wizard_btn = QPushButton("Open Setup Wizard")
                wizard_btn.setObjectName("primary")
                wizard_btn.clicked.connect(self._open_wizard)
                btn_layout.addWidget(wizard_btn)

                layout.addLayout(btn_layout)
                # The wrapped description needs more height than the layout's minimum reports.
                self.setMinimumHeight(self.heightForWidth(self.minimumWidth()))

            def _open_wizard(self):
                self.open_wizard = True
                self.accept()

        dialog = UnsupportedModelDialog(model_name)
        dialog.exec()
        return dialog.open_wizard

    except Exception as e:
        debug_log(f"failed to show unsupported model dialog: {e}", "desktop")
        return False


def get_lock_file_path() -> Path:
    """Get the path to the single-instance lock file."""
    if sys.platform == "darwin":
        lock_dir = Path.home() / "Library" / "Application Support" / "Jarvis"
    elif sys.platform == "win32":
        lock_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Jarvis"
    else:
        lock_dir = Path.home() / ".jarvis"

    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / "jarvis_desktop.lock"


def get_existing_instance_pid() -> Optional[int]:
    """Read the PID of the existing Jarvis instance from the lock file."""
    lock_file = get_lock_file_path()
    try:
        if lock_file.exists():
            content = lock_file.read_text().strip()
            if content.isdigit():
                return int(content)
    except Exception:
        pass
    return None


# Executables of the helper processes a Jarvis instance runs: the daemon and memory viewer (Python),
# an Ollama it launched and its model runners, the Codex and Claude CLIs, and MCP servers.
_HELPER_PROCESS_STEMS = frozenset({
    "jarvis", "python", "pythonw", "ollama", "ollama app", "llama-server",
    "codex", "claude", "node", "npx", "uv", "uvx",
})


def _is_helper_process(name: str) -> bool:
    """Whether a descendant of an old instance is one of its helpers rather than an app it opened for the user."""
    stem = name.lower()
    if stem.endswith(".exe"):
        stem = stem[:-4]
    return stem in _HELPER_PROCESS_STEMS or stem.startswith("python3")


def _signal_process(proc, action: str) -> None:
    """``terminate`` or ``kill`` a process; one already gone is fine."""
    try:
        getattr(proc, action)()
    except psutil.NoSuchProcess:
        pass


def _signal_helper(proc, action: str) -> None:
    """Like ``_signal_process`` for a helper, whose refusal (e.g. access denied) is logged and skipped."""
    try:
        _signal_process(proc, action)
    except psutil.Error as e:
        debug_log(f"Could not {action} helper process {proc.pid}: {e}", "desktop")


def _wait_for_exit(proc, timeout: float) -> bool:
    """True once the process has exited (or is gone), False when it is still running after ``timeout``."""
    try:
        proc.wait(timeout=timeout)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        return False
    return True


_DAEMON_CHECKOUT = Path(__file__).resolve().parents[2]


def _daemon_record_path() -> Path:
    import hashlib
    from jarvis.config import _config_path

    checkout = hashlib.sha256(os.fsencode(_DAEMON_CHECKOUT)).hexdigest()[:16]
    return _config_path().with_name(f"daemon-{checkout}.json")


def _record_daemon(pid: int) -> None:
    from jarvis.config import _write_json

    if type(pid) is not int:
        return
    try:
        daemon = psutil.Process(pid)
        if daemon.ppid() != os.getpid():
            return
        record = {"pid": pid, "started": daemon.create_time(),
                  "checkout": str(_DAEMON_CHECKOUT), "owner": os.getpid()}
        if _write_json(_daemon_record_path(), record):
            debug_log("Recorded daemon ownership", "desktop")
            return
    except (OSError, psutil.Error):
        pass
    debug_log("Could not record daemon ownership", "desktop")


def _forget_daemon(pid: int) -> None:
    from jarvis.config import _load_json

    if type(pid) is not int:
        return
    try:
        path = _daemon_record_path()
        record = _load_json(path)
        if record.get("pid") == pid and record.get("owner") == os.getpid():
            path.unlink(missing_ok=True)
    except OSError:
        debug_log("Could not remove daemon record", "desktop")


def kill_existing_instance(pid: int) -> bool:
    """
    Terminate an existing Jarvis instance by PID, with the helper processes it started.

    On Windows ``terminate()`` ends the process at once, so its own clean-up
    never runs. Its helper processes (the daemon subprocess, the memory viewer
    server, an Ollama it launched and that Ollama's model runners, the Codex
    and Claude CLIs, MCP servers) are therefore stopped here too. Apps Jarvis
    opened for the user (Word, a browser, a game) are its descendants as well
    but are left running, since they may hold unsaved work; so is an Ollama
    the user started, which is not a descendant. A helper that cannot be
    stopped is skipped. The old session's crash marker is removed, because a
    deliberate close is not a crash.

    Returns True if the process was terminated, False otherwise.
    """
    try:
        process = psutil.Process(pid)
        # Verify it's actually a Jarvis process (safety check)
        proc_name = process.name().lower()
        if "jarvis" not in proc_name and "python" not in proc_name:
            debug_log(f"PID {pid} doesn't look like Jarvis (name: {proc_name}), not killing", "desktop")
            return False

        # Collect the tree first: once the parent is gone its children can no longer be found from it.
        try:
            children = process.children(recursive=True)
        except psutil.Error:
            children = []
        # Never this process or the processes that started it.
        own = {os.getpid()}
        try:
            own.update(parent.pid for parent in psutil.Process(os.getpid()).parents())
        except psutil.Error:
            pass
        helpers = []
        for child in children:
            if child.pid in own:
                continue
            try:
                if _is_helper_process(child.name()):
                    helpers.append(child)
            except psutil.Error:
                continue
        debug_log(
            f"Terminating existing Jarvis instance (PID {pid}), {len(helpers)} helper process(es) "
            f"of {len(children)} descendant(s)", "desktop",
        )

        # The instance itself must stop (an error here fails the takeover); a helper that refuses
        # is logged and skipped.
        _signal_process(process, "terminate")
        for helper in helpers:
            _signal_helper(helper, "terminate")

        # Wait up to 5 seconds for graceful shutdown, then force the stragglers
        if not _wait_for_exit(process, 5):
            debug_log(f"Process {pid} didn't terminate gracefully, force killing", "desktop")
            _signal_process(process, "kill")
            _wait_for_exit(process, 2)
        for helper in helpers:
            try:
                if not _wait_for_exit(helper, 5):
                    debug_log(f"Helper process {helper.pid} didn't terminate gracefully, force killing", "desktop")
                    _signal_helper(helper, "kill")
                    _wait_for_exit(helper, 2)
            except psutil.Error as e:
                debug_log(f"Could not stop helper process {helper.pid}: {e}", "desktop")

        mark_session_clean_exit()
        return True
    except psutil.NoSuchProcess:
        # Process already gone
        return True
    except Exception as e:
        debug_log(f"Failed to kill process {pid}: {e}", "desktop")
        return False


def show_instance_conflict_dialog() -> bool:
    """
    Show a dialog asking the user if they want to kill the existing instance.

    Returns True if the user chose to kill, False to exit.
    Must be called after QApplication is created.
    """
    from PyQt6.QtWidgets import QMessageBox
    from PyQt6.QtGui import QIcon

    msg = QMessageBox()
    msg.setWindowTitle("Jarvis Already Running")
    msg.setText("Another instance of Jarvis is already running.")
    msg.setInformativeText("Would you like to close the existing instance and start a new one?")
    msg.setIcon(QMessageBox.Icon.Question)

    # Add custom buttons
    kill_btn = msg.addButton("Close Existing && Start New", QMessageBox.ButtonRole.AcceptRole)
    exit_btn = msg.addButton("Exit", QMessageBox.ButtonRole.RejectRole)
    msg.setDefaultButton(kill_btn)

    # Apply theme
    from desktop_app.themes import apply_theme
    apply_theme(msg)

    msg.exec()

    return msg.clickedButton() == kill_btn


def _show_instance_takeover_failed_dialog(message: str) -> None:
    """Show a themed error dialog when replacing an existing instance fails."""
    from PyQt6.QtWidgets import QMessageBox
    from desktop_app.themes import apply_theme

    msg = QMessageBox()
    msg.setWindowTitle("Jarvis Could Not Start")
    msg.setText(message)
    msg.setIcon(QMessageBox.Icon.Critical)
    apply_theme(msg)
    msg.exec()


def _retry_acquire_lock(delays: tuple[float, ...] = (0.2, 0.25, 0.3, 0.35, 0.4)) -> bool:
    """Retry acquiring the single-instance lock with short backoff after stopping the old process."""
    import time

    for delay in delays:
        time.sleep(delay)
        if acquire_single_instance_lock():
            return True
    return False


def acquire_single_instance_lock() -> bool:
    """
    Acquire a lock to ensure only one instance of the desktop app runs.

    Returns True if lock acquired (we're the only instance), False otherwise.
    The lock file handle is kept open globally to maintain the lock.
    """
    global _lock_file_handle

    lock_file = get_lock_file_path()

    try:
        # Open in append+read binary mode — does NOT truncate the file.
        # Opening with 'w' would truncate immediately, destroying the existing
        # instance's PID before we even attempt the lock, making it unreadable.
        _lock_file_handle = open(lock_file, 'a+b')

        if sys.platform == "win32":
            # Windows: use msvcrt for file locking.
            # Lock at _LOCK_OFFSET (not byte 0) so the PID content at bytes
            # 0–~10 remains readable by other processes.  msvcrt.locking()
            # creates mandatory locks that block ALL I/O on the locked bytes.
            import msvcrt
            _lock_file_handle.seek(_LOCK_OFFSET)
            try:
                msvcrt.locking(_lock_file_handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                # Lock failed — another instance is running
                _lock_file_handle.close()
                _lock_file_handle = None
                return False
        else:
            # Unix (macOS, Linux): use fcntl for file locking
            import fcntl
            try:
                fcntl.flock(_lock_file_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (IOError, OSError):
                # Lock failed - another instance is running
                _lock_file_handle.close()
                _lock_file_handle = None
                return False

        # Lock acquired — overwrite the file with our PID
        _lock_file_handle.seek(0)
        _lock_file_handle.truncate(0)
        _lock_file_handle.write(str(os.getpid()).encode())
        _lock_file_handle.flush()

        # Register cleanup to release lock on exit
        def release_lock():
            global _lock_file_handle
            if _lock_file_handle:
                try:
                    _lock_file_handle.close()
                except Exception:
                    pass
                _lock_file_handle = None

        atexit.register(release_lock)

        return True

    except Exception as e:
        print(f"Warning: Could not acquire single-instance lock: {e}")
        # On any error, allow the app to run (fail open)
        return True


class LogSignals(QObject):
    """Signals for thread-safe log updates."""
    new_log = pyqtSignal(str)
    daemon_log = pyqtSignal(str, object)


def _publish_daemon_line(signals, line: str, source) -> None:
    if DESKTOP_EVENT_PREFIX not in line:
        signals.new_log.emit(line)
    signals.daemon_log.emit(line, source)


class LogViewerWindow(QMainWindow):
    """Window for viewing Jarvis logs in real-time."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Jarvis Logs")
        self.setGeometry(100, 100, 900, 650)
        self.setMinimumSize(520, 460)

        # Apply theme
        apply_theme(self)

        # Create central widget and layout
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)

        # Header row with title on left, button on right
        header_row = QWidget()
        header_row_layout = QHBoxLayout(header_row)
        header_row_layout.setContentsMargins(0, 0, 0, 0)
        header_row_layout.setSpacing(8)

        # Title and subtitle on the left
        title_section, _, _ = window_heading("Logs", "Timeline of what Jarvis is doing. Downloads stay visible above the log.")

        header_row_layout.addWidget(title_section, 1)

        # Clear button
        clear_btn = QPushButton("Clear")
        clear_btn.setToolTip("Clear all logs")
        clear_btn.clicked.connect(self.clear_logs)
        header_row_layout.addWidget(clear_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        # Report button on the right
        report_btn = QPushButton("Report Issue")
        report_btn.setToolTip("Report a bug or unexpected behavior on GitHub")
        report_btn.clicked.connect(self._report_issue)
        header_row_layout.addWidget(report_btn, alignment=Qt.AlignmentFlag.AlignBottom)

        layout.addWidget(header_row)
        layout.addWidget(divider())

        self.download_card = QWidget()
        self.download_card.setObjectName("download_card")
        self.download_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        download_layout = QVBoxLayout(self.download_card)
        download_layout.setContentsMargins(20, 16, 20, 16)
        download_layout.addWidget(section_label("In progress"))
        self.download_title = QLabel()
        self.download_title.setObjectName("section_title")
        self.download_title.setTextFormat(Qt.TextFormat.PlainText)
        self.download_title.setWordWrap(True)
        self.download_detail = QLabel()
        self.download_detail.setObjectName("muted")
        self.download_detail.setTextFormat(Qt.TextFormat.PlainText)
        self.download_detail.setWordWrap(True)
        self.download_bar = QProgressBar()
        download_layout.addWidget(self.download_title)
        download_layout.addWidget(self.download_bar)
        download_layout.addWidget(self.download_detail)
        layout.addWidget(self.download_card)
        self.download_card.hide()
        self._downloads = {}
        self._download_times = {}
        # Once cleared, the log no longer starts with the start-up section (see report_safe_log).
        self._cleared = False
        self._report_start = 0
        self._last_progress_at = 0.0
        self._progress_detail = ""
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(1000)
        self._progress_timer.timeout.connect(self._refresh_download_status)

        # Create text display for logs with monospace font
        self.log_display = QTextEdit()
        self.log_display.setReadOnly(True)
        mono_font = QFont("JetBrains Mono", 11) if sys.platform == "darwin" else QFont("Consolas", 10)
        mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self.log_display.setFont(mono_font)
        layout.addWidget(self.log_display)

        # Initial message
        self.append_log("📝 Activity log ready\n")

    def append_log(self, text: str) -> None:
        """Keep transfer updates in a card and important events in the timeline."""
        for line in clean_log(text).replace('\r', '\n').splitlines():
            if not line.strip():
                continue
            progress = parse_progress(line)
            if progress:
                previous = self._downloads.get(progress.name)
                self._downloads[progress.name] = progress
                self._download_times[progress.name] = time.monotonic()
                if progress.percent == 100:
                    if previous is None or previous.percent != 100:
                        self._append_event(f"✅ Downloaded {progress.name} · {progress.detail}")
                    # A small metadata file can finish while model weights are
                    # still transferring on another Hub worker.
                    progress = next((p for p in self._downloads.values() if p.percent != 100), progress)
                elif previous is None or previous.percent == 100:
                    self._append_event(f"📥 Downloading {progress.name}")
                self.download_card.show()
                self.download_title.setText(progress.name)
                self.download_bar.setFormat('%p%')
                self.download_bar.setRange(0, 0 if progress.percent is None else 100)
                if progress.percent is not None:
                    self.download_bar.setValue(progress.percent)
                self._progress_detail = progress.detail
                self.download_detail.setText(progress.detail)
                self._last_progress_at = self._download_times[progress.name]
                if progress.percent != 100:
                    self._progress_timer.start()
                else:
                    self._progress_timer.stop()
                    self.download_card.hide()
                continue
            if line.startswith('📥 Checking Whisper model files'):
                self._downloads.clear()
                self._download_times.clear()
                self.download_card.show()
                self.download_title.setText('Preparing Whisper model files')
                self.download_bar.setRange(0, 0)
                self.download_bar.setFormat('%p%')
                self._progress_detail = 'Checking the local cache and model server'
                self.download_detail.setText(self._progress_detail)
                self._last_progress_at = time.monotonic()
                self._progress_timer.start()
            elif line.startswith('🎤 Loading Whisper into memory'):
                self._progress_timer.stop()
                self.download_card.show()
                self.download_title.setText('Preparing speech recognition')
                self.download_bar.setFormat('%p%')
                self.download_bar.setRange(0, 0)
                self._progress_detail = 'Model files ready · loading into memory and warming up'
                self.download_detail.setText(self._progress_detail)
            elif ('MLX Whisper' in line and 'ready (Apple Silicon GPU)' in line
                  or line.strip() == '🎙️  Listening! Try:'):
                self._progress_timer.stop()
                self.download_card.hide()
            if any(message in line for message in (
                'Download failed', 'Download error', 'Failed to initialise MLX Whisper',
                'Daemon exited unexpectedly', 'Daemon stopped',
            )):
                self._progress_timer.stop()
                self._downloads.clear()
                self._download_times.clear()
                if not self.download_card.isHidden():
                    self.download_bar.setRange(0, 100)
                    self.download_bar.setFormat('Interrupted')
                    self.download_detail.setText(self._progress_detail + " · See details below")
            self._append_event(line)

    def append_desktop_startup(self, lines: list[str]) -> None:
        """Show local setup output outside the reportable daemon log."""
        for line in lines:
            self._append_event(line.rstrip("\r\n"))
        self._report_start = len(self.log_display.toPlainText())

    def _append_event(self, line):
        cursor = self.log_display.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        style = QTextCharFormat()
        style.setForeground(QColor(HUD_COLORS['text_muted']))
        cursor.insertText(time.strftime('%H:%M:%S') + '  ', style)
        colour = 'text_primary'
        if '❌' in line or 'Traceback' in line:
            colour = 'error_light'
        elif '⚠' in line:
            colour = 'warning_light'
        elif line.lstrip().startswith(('✓', '✅')):
            colour = 'success_light'
        style.setForeground(QColor(HUD_COLORS[colour]))
        cursor.insertText(line + '\n', style)
        self.log_display.setTextCursor(cursor)
        self.log_display.ensureCursorVisible()

    def refresh_appearance(self, previous):
        """Recolour the existing events without replacing the log, selection or scroll position."""
        document = self.log_display.document()
        mapping = {previous[key]: HUD_COLORS[key] for key in
                   ("text_muted", "text_primary", "error_light", "warning_light", "success_light")}
        block = document.begin()
        changes = []
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                colour = mapping.get(fragment.charFormat().foreground().color().name())
                if colour:
                    changes.append((fragment.position(), fragment.length(), colour))
                it += 1
            block = block.next()
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        for position, length, colour in changes:
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            style = QTextCharFormat()
            style.setForeground(QColor(colour))
            cursor.mergeCharFormat(style)
        cursor.endEditBlock()

    def _refresh_download_status(self):
        elapsed = int(time.monotonic() - self._last_progress_at)
        if elapsed >= 15:
            self.download_detail.setText(
                self._progress_detail + f" · No new progress for {elapsed}s; waiting for the download server"
            )

    def clear_logs(self) -> None:
        """Clear all logs."""
        self.log_display.clear()
        self._cleared = True
        self._report_start = 0
        self._downloads.clear()
        self._download_times.clear()
        self._progress_timer.stop()
        self.download_card.hide()
        self.append_log("🗑️ Logs cleared\n")

    def _report_issue(self) -> None:
        """Open GitHub issue with the report-safe part of the log."""
        from jarvis import get_version
        from desktop_app.report_filter import report_safe_log
        from jarvis.utils.redact import scrub_secrets

        try:
            version = get_version()
        except Exception:
            version = "unknown"

        # The log window shows the conversation; the report carries the start-up section and the shape of the rest.
        report_input = self.log_display.toPlainText()[self._report_start:]
        redacted_logs = report_safe_log(report_input, start_up=not self._cleared)
        if not self.download_card.isHidden():
            percentage = f"{self.download_bar.value()}% · " if self.download_bar.maximum() else ''
            redacted_logs += scrub_secrets(
                f"\n{self.download_title.text()}: {percentage}{self.download_detail.text()}\n")

        # Truncate if too long for URL (GitHub has ~8000 char limit for URLs)
        # Keep init lines + recent tail (recent logs are most useful for debugging)
        redacted_logs = _truncate_logs_for_report(redacted_logs, 5000)
        # Escape backtick fences so log content can't break out of the code block
        redacted_logs = redacted_logs.replace('```', '`` `')

        title = "Bug Report"
        body = f"""## Bug Report

**Version:** {version}
**Platform:** {sys.platform}

### Description
(Please describe what went wrong or what you expected to happen)



### Steps to Reproduce
1.
2.
3.

<details>
<summary>📋 Logs (click to expand)</summary>

Lines after start-up show only their icons, so the conversation stays on this computer.

```
{redacted_logs}
```

</details>

### Additional Context
(Any other relevant information)
"""
        url = issue_report_url(title, body, 'bug')

        webbrowser.open(url)


MEMORY_VIEWER_LOG_NAME = "memory_viewer.log"


def memory_viewer_log_path() -> Path:
    """Where the source-run memory viewer server writes its output."""
    from desktop_app.paths import get_log_dir
    return get_log_dir() / MEMORY_VIEWER_LOG_NAME


def launch_logged_process(cmd: list[str], log_path: Path, *, env=None, creationflags: int = 0) -> subprocess.Popen:
    """Start ``cmd`` with stdout and stderr written to ``log_path`` (replaced on each start)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w", encoding="utf-8", errors="replace") as log_file:
        # The child holds its own handle to the file; ours closes when Popen returns.
        return subprocess.Popen(
            cmd,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
        )


def read_log_tail(log_path: Optional[Path], max_chars: int = 4000) -> str:
    """The last ``max_chars`` characters of a child's log file, or "" when there is none."""
    if log_path is None:
        return ""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:].strip()


def configured_web_chat_port() -> int:
    """The saved preference, before the daemon reports which loopback port it bound."""
    from jarvis.config import get_default_config, load_settings
    try:
        return int(load_settings().web_chat_port)
    except Exception as exc:
        debug_log(f"web chat setting unreadable: {type(exc).__name__}", "desktop")
        return get_default_config()["web_chat_port"]


class _MemoryServerWorker(KeepAliveWorker):
    """Worker thread that starts the memory viewer server and waits for it to answer."""

    check_done = pyqtSignal(bool)

    def __init__(self, start_server):
        super().__init__()
        self._start_server = start_server

    def run(self):
        ready = False
        try:
            ready = self._start_server()
        except Exception as exc:
            debug_log(f"memory viewer start failed: {type(exc).__name__}", "desktop")
        finally:
            # The window waits for this signal, so it is sent whatever happened.
            self.check_done.emit(ready)


class MemoryViewerWindow(QMainWindow):
    """Window for viewing Jarvis memory using embedded web view."""

    MEMORY_VIEWER_PORT = 5050
    START_TIMEOUT_SEC = 10
    _START_FAILED = ("The memory viewer server failed to start. "
                     "Check the console output for details.")

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Jarvis Memory")
        self.setGeometry(150, 150, 1200, 900)

        # Apply theme
        apply_theme(self)

        self._memory_error = None
        self.server_process: Optional[subprocess.Popen] = None
        self.server_log_path: Optional[Path] = None
        self.server_thread: Optional[threading.Thread] = None
        self.is_server_running = False
        # The start runs on a worker thread; these are what it shares with the window.
        self._server_worker: Optional[_MemoryServerWorker] = None
        self._cancel_start = threading.Event()
        self._start_error = self._START_FAILED
        self._loading = False
        self._status_label: Optional[QLabel] = None

        # Create central widget and layout
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)
        layout.setContentsMargins(0, 0, 0, 0)

        # Determine if we should use embedded WebEngine or browser fallback
        # On macOS bundled apps, QtWebEngine crashes due to sandbox/bundling issues
        # so we use the system browser instead. Windows works fine with WebEngine.
        is_macos_bundle = sys.platform == 'darwin' and getattr(sys, 'frozen', False)
        use_webengine = HAS_WEBENGINE and not is_macos_bundle

        web_view_created = False
        if use_webengine:
            # Use embedded web view - URL will be set in showEvent when window is shown
            try:
                self.web_view = QWebEngineView()
                layout.addWidget(self.web_view)
                web_view_created = True
            except Exception as e:
                debug_log(f"failed to create QWebEngineView: {e}", "desktop")
                self.web_view = None

        if not web_view_created:
            # Fallback: show message and open in browser
            self.web_view = None

            fallback_container = QWidget()
            fallback_layout = QVBoxLayout(fallback_container)
            fallback_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            fallback_layout.setSpacing(8)

            icon_label = QLabel()
            icon_label.setPixmap(line_icon("memory", "accent_primary").pixmap(56, 56))
            icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            fallback_layout.addWidget(icon_label)


            title_label = QLabel("Memory Viewer")
            title_label.setObjectName("title")
            title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            fallback_layout.addWidget(title_label)

            if is_macos_bundle:
                fallback_message = "Opening in your default browser..."
            else:
                fallback_message = "PyQt6-WebEngine not installed.\nOpening in your default browser..."

            message_label = QLabel(fallback_message)
            message_label.setObjectName("subtitle")
            message_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            fallback_layout.addWidget(message_label)
            self._status_label = message_label
            self._browser_message = fallback_message

            layout.addWidget(fallback_container)

    def _server_command(self) -> list[str]:
        """Command line of the source-run server child."""
        return [sys.executable, "-m", "desktop_app.memory_viewer", str(self.MEMORY_VIEWER_PORT)]

    def _identity_key(self) -> str:
        """The secret this user's memory viewer server proves it holds (``/api/identity``).

        Kept in the log directory, so a server left over from an earlier run still counts as Jarvis's.
        """
        from desktop_app.paths import get_log_dir
        from jarvis.webchat import identity

        path = get_log_dir() / "memory_viewer.key"
        try:
            key = path.read_text(encoding="ascii").strip()
            if len(key) == 64:
                return key
        except (OSError, UnicodeError):
            pass
        key = identity.new_token()
        try:
            path.write_text(key, encoding="ascii")
        except OSError as exc:
            debug_log(f"memory viewer key not saved: {type(exc).__name__}", "desktop")
        return key

    def _port_owner(self, key: str) -> Optional[str]:
        """Who listens on the port: ``None`` for nobody, else the verdict of the identity check."""
        import http.client
        import socket
        from desktop_app.web_chat_window import FOREIGN, verify_web_chat

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            if sock.connect_ex(('127.0.0.1', self.MEMORY_VIEWER_PORT)) != 0:
                return None
        try:
            return verify_web_chat(self.MEMORY_VIEWER_PORT, key, what="memory viewer")
        except http.client.HTTPException:
            return FOREIGN

    def start_server(self) -> bool:
        """Start the memory viewer Flask server and wait until it answers as Jarvis's own.

        Blocks for as long as the server takes, so the window calls it from a worker thread.
        """
        from desktop_app.web_chat_window import JARVIS

        self._start_error = self._START_FAILED
        print("🧠 Starting memory viewer server...", flush=True)

        try:
            key = self._identity_key()
            owner = self._port_owner(key)
            if owner == JARVIS:
                self.is_server_running = True
                print(f"   ✓ Server already running on port {self.MEMORY_VIEWER_PORT}", flush=True)
                debug_log(f"memory viewer server already running on port {self.MEMORY_VIEWER_PORT}", "desktop")
                return True
            self.is_server_running = False
            if owner is not None:
                self._start_error = (
                    f"Port {self.MEMORY_VIEWER_PORT} is in use by another program, "
                    "so the memory viewer cannot start."
                )
                print(f"   ✗ Port {self.MEMORY_VIEWER_PORT} is in use by another program", flush=True)
                debug_log("memory viewer port is held by another program", "desktop")
                return False
            if self._cancel_start.is_set():
                return False

            # Check if we're running as a frozen/bundled app
            is_frozen = getattr(sys, 'frozen', False)
            print(f"   → Frozen app: {is_frozen}", flush=True)

            if is_frozen:
                # Bundled app: run Flask server in a thread
                try:
                    from desktop_app.memory_viewer import app as flask_app
                except Exception as import_err:
                    debug_log(f"failed to import memory_viewer: {import_err}", "desktop")
                    return False

                flask_app.config["IDENTITY_KEY"] = key

                def run_flask_server():
                    try:
                        from desktop_app.memory_viewer import quiet_request_log
                        quiet_request_log()

                        # Disable Flask's reloader and debug mode
                        flask_app.run(
                            host="127.0.0.1",
                            port=self.MEMORY_VIEWER_PORT,
                            debug=False,
                            use_reloader=False,
                            threaded=True
                        )
                    except Exception as server_err:
                        debug_log(f"memory viewer server error: {server_err}", "desktop")

                if self.server_thread is None or not self.server_thread.is_alive():
                    self.server_thread = threading.Thread(target=run_flask_server, daemon=True)
                    self.server_thread.start()
                    debug_log("memory viewer server started in thread (bundled mode)", "desktop")
            else:
                # Development: start server in subprocess
                python_exe = sys.executable

                # Set up environment with PYTHONPATH for source runs
                env = os.environ.copy()
                src_path = Path(__file__).parent.parent  # Go up to src/
                if "PYTHONPATH" in env:
                    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}"
                else:
                    env["PYTHONPATH"] = str(src_path)

                # Ensure UTF-8 encoding for subprocess (Windows cp1252 can't handle emojis)
                env["PYTHONIOENCODING"] = "utf-8"
                env["JARVIS_MEMORY_VIEWER_KEY"] = key

                # Use creationflags to prevent console window popup on Windows
                creationflags = 0
                if sys.platform == 'win32':
                    creationflags = subprocess.CREATE_NO_WINDOW

                print(f"   → Python: {python_exe}", flush=True)
                print(f"   → PYTHONPATH: {env.get('PYTHONPATH', 'not set')}", flush=True)

                # Output goes to a log file, never a pipe: nothing reads a pipe here, and once
                # its buffer fills the server blocks on its next write and stops answering.
                self.server_log_path = memory_viewer_log_path()
                self.server_process = launch_logged_process(
                    self._server_command(), self.server_log_path,
                    env=env, creationflags=creationflags,
                )
                print(f"   → Subprocess PID: {self.server_process.pid}", flush=True)
                debug_log("memory viewer server started in subprocess (development mode)", "desktop")

            # Wait for server to actually start (with verification)
            import time
            max_wait = self.START_TIMEOUT_SEC
            start_time = time.time()

            print(f"   → Waiting for server (max {max_wait}s)...", flush=True)

            while time.time() - start_time < max_wait and not self._cancel_start.is_set():
                # Check if subprocess died
                if self.server_process and self.server_process.poll() is not None:
                    # Process exited - show what it printed
                    print(f"   ✗ Subprocess exited with code {self.server_process.returncode}", flush=True)
                    output = read_log_tail(self.server_log_path)
                    if output:
                        print(f"   → Output:\n{output}", flush=True)
                    debug_log(f"memory viewer subprocess exited with code {self.server_process.returncode}", "desktop")
                    self.server_process = None
                    return False

                if not self.server_process and self.server_thread and not self.server_thread.is_alive():
                    debug_log("memory viewer server thread ended before it listened", "desktop")
                    return False

                if self._port_owner(key) == JARVIS:
                    self.is_server_running = True
                    print(f"   ✓ Server running on port {self.MEMORY_VIEWER_PORT}", flush=True)
                    debug_log(f"memory viewer server confirmed running on port {self.MEMORY_VIEWER_PORT}", "desktop")
                    return True

                self._cancel_start.wait(0.1)

            # Timeout - server didn't start
            print(f"   ✗ Server failed to start within {max_wait}s", flush=True)
            debug_log(f"memory viewer server failed to start within {max_wait}s", "desktop")
            if self.server_process:
                try:
                    poll_result = self.server_process.poll()
                    print(f"   → Process poll result: {poll_result}", flush=True)
                    self.server_process.terminate()
                    self.server_process.wait(timeout=2)
                except Exception as e:
                    print(f"   → Error stopping server process: {e}", flush=True)
                output = read_log_tail(self.server_log_path)
                if output:
                    print(f"   → Server output:\n{output}", flush=True)
                else:
                    print("   → No output from server process", flush=True)
                self.server_process = None
            return False

        except Exception as e:
            print(f"   ✗ Exception starting server: {e}", flush=True)
            debug_log(f"failed to start memory viewer server: {e}", "desktop")
            return False

    def stop_server(self) -> None:
        """Stop the memory viewer Flask server, ending a start that is still under way."""
        self._cancel_start.set()
        if self._server_worker is not None:
            self._server_worker.wait(15000)
        if self.server_process:
            try:
                self.server_process.terminate()
                self.server_process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.server_process.kill()
                self.server_process.wait()
            except Exception as e:
                debug_log(f"error stopping memory viewer server: {e}", "desktop")
            finally:
                self.server_process = None
                self.is_server_running = False

        # Thread-based server (bundled mode) will stop when app exits (daemon thread)
        if self.server_thread:
            self.server_thread = None
            self.is_server_running = False

    def refresh_appearance(self, previous):
        if self._memory_error is not None:
            self._show_error_page(self._memory_error)
        elif self._loading:
            self._show_loading()
        elif self.web_view:
            from desktop_app.themes import current_appearance
            self.web_view.page().runJavaScript(f"window.applyAppearance?.('{current_appearance()}')")

    def _show_error_page(self, message: str) -> None:
        """Show an error in place of the page."""
        self._memory_error = message
        if self._status_label is not None:
            self._status_label.setText(message)
        if self.web_view:
            error_html = f"""
            <html>
            <head><style>
                body {{ background: {HUD_COLORS['bg_secondary']}; color: {HUD_COLORS['text_primary']}; font-family: system-ui;
                       display: flex; justify-content: center; align-items: center;
                       height: 100vh; margin: 0; }}
                .error {{ text-align: center; padding: 40px; }}
                .icon {{ margin-bottom: 20px; }}
                h1 {{ color: {HUD_COLORS['accent_secondary']}; margin-bottom: 16px; }}
                p {{ color: {HUD_COLORS['text_muted']}; max-width: 400px; line-height: 1.6; }}
            </style></head>
            <body><div class="error">
                <div class="icon">{line_icon_svg("alert", HUD_COLORS["warning_light"], 56)}</div>
                <h1>Connection Failed</h1>
                <p>{message}</p>
            </div></body>
            </html>
            """
            self.web_view.setHtml(error_html)

    def _show_loading(self) -> None:
        """Say the server is starting while a worker thread waits for it."""
        self._loading = True
        message = "Starting the memory viewer..."
        if self._status_label is not None:
            self._status_label.setText(message)
        if self.web_view:
            self.web_view.setHtml(
                f"<html><body style=\"background: {HUD_COLORS['bg_secondary']}; "
                f"color: {HUD_COLORS['text_muted']}; font-family: system-ui; display: flex; "
                "justify-content: center; align-items: center; height: 100vh; margin: 0;\">"
                f"<p>{message}</p></body></html>"
            )

    def showEvent(self, event) -> None:
        """Called when window is shown."""
        super().showEvent(event)

        if self._server_worker is not None:
            debug_log("memory viewer server check already under way", "desktop")
            return
        self._cancel_start.clear()
        self._memory_error = None
        if not self.is_server_running:
            self._show_loading()
        self._server_worker = _MemoryServerWorker(self.start_server)
        self._server_worker.check_done.connect(self._on_server_checked)
        self._server_worker.start()

    def _on_server_checked(self, ready: bool) -> None:
        """Load the page or show why it cannot be loaded (GUI thread)."""
        self._server_worker = None
        self._loading = False
        if self._cancel_start.is_set():
            return
        if not ready:
            debug_log("memory viewer server failed to start", "desktop")
            self._show_error_page(self._start_error)
            return
        if not self.isVisible():
            debug_log("memory viewer closed before its server was ready", "desktop")
            return
        url = f"http://localhost:{self.MEMORY_VIEWER_PORT}"
        if self._status_label is not None:
            self._status_label.setText(self._browser_message)
        if self.web_view:
            # The URL is set here, not in __init__, to avoid a WebEngine crash.
            self.web_view.setUrl(QUrl(url))
        else:
            import webbrowser
            webbrowser.open(url)

    def closeEvent(self, event) -> None:
        """Called when window is closed."""
        # Don't stop the server on close - just hide the window
        # Server will be stopped on app quit
        event.accept()


class DaemonThread(KeepAliveWorker):
    """QThread that runs the Jarvis daemon inside the bundled app.

    Inherits ``KeepAliveWorker`` so the object stays referenced in the
    registry until its OS thread has fully finished: ``_on_daemon_finished``
    clears ``tray.daemon_thread`` from a ``finished``-connected slot, and
    dropping that last reference while the thread is still winding down
    would destroy a running QThread and abort the whole app ("Fatal Python
    error: Aborted" — #584/#575/#576, same class as #509/#407/#239).
    """

    def __init__(self, log_signals):
        super().__init__()
        self.log_signals = log_signals

    def run(self):
        """Run the daemon in this QThread."""
        import sys as sys_module
        old_stdout = sys_module.stdout
        old_stderr = sys_module.stderr

        try:
            def publish(line):
                # The crash file must survive a native exit. Never copy arbitrary
                # daemon output (conversation, paths and IPC) into it.
                if old_stderr is not None and line.startswith(DESKTOP_EVENT_PREFIX):
                    stage = _NATIVE_STAGES.get(line[len(DESKTOP_EVENT_PREFIX):].strip())
                    if stage:
                        try:
                            print(stage, file=old_stderr, flush=True)
                        except OSError:
                            pass
                _publish_daemon_line(self.log_signals, line, self)

            log_writer = LogStream(publish)
            sys_module.stdout = log_writer
            sys_module.stderr = log_writer

            try:
                # Import and run the daemon
                from jarvis.daemon import main as daemon_main
                self.log_signals.new_log.emit("🚀 Jarvis daemon started\n")
                self.log_signals.new_log.emit("📋 Initializing daemon components...\n")

                # Run daemon - this should run the main loop
                daemon_main()

                from jarvis.daemon import is_stop_requested
                if is_stop_requested():
                    self.log_signals.new_log.emit("✅ Daemon stopped gracefully\n")
                else:
                    self.log_signals.new_log.emit("⚠️ Daemon exited unexpectedly\n")
            except KeyboardInterrupt:
                self.log_signals.new_log.emit("⏸️ Daemon interrupted\n")
            except Exception as e:
                error_msg = f"❌ Daemon runtime error: {str(e)}\n{traceback.format_exc()}\n"
                self.log_signals.new_log.emit(error_msg)
                # Also try to log via debug_log (though it might not work)
                try:
                    debug_log(f"daemon thread error: {e}", "desktop")
                except Exception:
                    pass
            finally:
                sys_module.stdout = old_stdout
                sys_module.stderr = old_stderr
        except Exception as e:
            # Outer exception handler for setup errors
            error_msg = f"❌ Daemon setup error: {str(e)}\n{traceback.format_exc()}\n"
            try:
                self.log_signals.new_log.emit(error_msg)
            except Exception:
                # If we can't emit, at least try stdout
                print(error_msg, file=old_stderr)


class JarvisSystemTray:
    """System tray application for Jarvis voice assistant."""

    # The active reply mode shown in the tray and on the badges; follows the daemon's state.
    _reply_mode = "local"
    _awaiting_listener = False

    def __init__(
        self,
        *,
        ollama_runtime_ownership: Optional[OllamaRuntimeOwnership] = None,
    ):
        # Use existing QApplication if available, otherwise create one
        self.app = QApplication.instance()
        if self.app is None:
            self.app = QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        apply_application_theme(self.app)

        # Initialize state
        self.daemon_process: Optional[subprocess.Popen] = None
        self.daemon_thread: Optional[QThread] = None
        self.is_listening = False
        self.is_bundled = getattr(sys, 'frozen', False)
        self._ollama_runtime_ownership = (
            ollama_runtime_ownership or OllamaRuntimeOwnership()
        )

        if not self.is_bundled:
            self.cleanup_orphaned_processes()

        # Create log viewer window (hidden by default)
        self.log_viewer = LogViewerWindow()
        self.log_signals = LogSignals()

        # Create memory viewer window (hidden by default)
        self.memory_viewer = MemoryViewerWindow()

        self.face_window = FaceWindow()

        # Wake screen effect: the edges of every screen breathe with light from the wake word until
        # the conversation ends (see wake_overlay.spec.md).
        from desktop_app.wake_overlay import WakeOverlay, configured_enabled
        self.wake_overlay = WakeOverlay(enabled=configured_enabled())
        self.wake_overlay.start()

        # Pointer ring: a glowing ring round the mouse pointer while gesture snapping is on
        # (see pointer_ring.spec.md).
        from desktop_app import pointer_ring
        self.pointer_ring = pointer_ring.PointerRing(enabled=pointer_ring.configured_enabled())
        self.pointer_ring.start()

        # Autopilot: the frame, Stop button and marks of a running session (see autopilot_overlay.spec.md).
        from desktop_app.autopilot_overlay import AutopilotOverlay
        self.autopilot_overlay = AutopilotOverlay()
        self.autopilot_overlay.request.connect(self._send_autopilot_request)
        self._autopilot_signals = AutopilotSignals()
        self._autopilot_signals.event.connect(self._on_autopilot_event)
        if self.is_bundled:
            from jarvis.autopilot import session as autopilot
            autopilot.set_presenter(self._autopilot_signals.event.emit)

        # Create dictation history window (hidden by default)
        from desktop_app.dictation_history import DictationHistoryWindow
        from jarvis.dictation.history import DictationHistory
        self._dictation_history = DictationHistory()
        self.dictation_history_window = DictationHistoryWindow(history=self._dictation_history)

        # The embedded browser is only created when Open Chat is chosen.
        self.web_chat_window = None
        self._web_chat_port = configured_web_chat_port()
        self._daemon_stop_expected = False
        self._autopilot_stopped = threading.Event()

        # Confirmation dialogues run on the GUI thread. Their answers use the daemon's own stdin.
        self._confirm_ipc_signals = ConfirmIpcSignals()
        self._confirm_ipc_signals.line_received.connect(self._on_confirm_ipc_line)
        self._confirm_relay = None
        # The web chat server's identity token, as announced by a daemon subprocess.
        self._web_chat_token: Optional[str] = None

        # Same bridge for the runtime-status dialog: the snapshot is
        # gathered on a worker thread because it makes a blocking network
        # call, and only the rendering belongs on the GUI thread.
        self._runtime_status_signals = RuntimeStatusSignals()
        self._runtime_status_signals.ready.connect(self._show_runtime_status_dialog)

        # The update check asks GitHub over the network: a worker thread does that, the dialogs run here.
        self._update_signals = UpdateCheckSignals()
        self._update_signals.checked.connect(self._on_update_checked)
        self._update_check_running = False
        self._update_dialog_requested = False

        # Reply mode: the tray submenu, the orb and chat badges follow the daemon's state. In
        # bundled mode the daemon's mode listener calls us directly (on its own thread); in
        # subprocess mode its state lines arrive through the log reader. Both are queued here.
        from desktop_app.reply_mode_menu import configured_state
        self._reply_mode_signals = ReplyModeSignals()
        self._reply_mode_signals.state.connect(self._apply_reply_mode_state)
        self._reply_mode = "local"
        if self.is_bundled:
            from jarvis.bridge import modes as reply_modes
            reply_modes.add_listener(self._reply_mode_signals.state.emit)

        # Log reader threads
        self.log_reader_threads = []

        # Create system tray icon
        self.tray_icon = QSystemTrayIcon()
        self._connect_tray_notifications()
        self.update_icon()

        # Create context menu
        self.create_menu()

        # Set up status checking timer
        self.status_timer = QTimer()
        self.status_timer.timeout.connect(self.check_daemon_status)
        self.status_timer.start(2000)  # Check every 2 seconds

        # The tray icon follows the orb: it shows the thinking icon while a reply is worked out.
        self.icon_timer = QTimer()
        self.icon_timer.timeout.connect(self.update_icon)
        self.icon_timer.start(500)

        # Clicking the orb wakes Jarvis like saying his name; clicking again deactivates
        self.face_window.orb.clicked.connect(self.toggle_jarvis)
        self.face_window.open_chat.connect(self.show_chat)

        # Until a daemon reports its state, show the start-up mode from Settings.
        self._apply_reply_mode_state(*configured_state())

        # Show tray icon
        self.tray_icon.show()

        # Register cleanup on app exit
        self.app.aboutToQuit.connect(self.cleanup_on_exit)

        # The start-up update check contacts GitHub, so it runs only when the user turned it on.
        from desktop_app.updater import startup_check_enabled
        if startup_check_enabled():
            QTimer.singleShot(5000, self.check_for_updates)

        debug_log("desktop app initialized", "desktop")

    def request_reply_mode(self, mode: str) -> None:
        """Ask for a reply-mode switch from the tray. The menu follows the daemon's answer."""
        debug_log(f"tray requested reply mode {mode}", "desktop")
        try:
            if self.is_listening and self.is_bundled:
                from jarvis.daemon import set_reply_mode
                # The switch stops and starts child processes; keep it off the GUI thread.
                threading.Thread(target=set_reply_mode, args=(mode,), daemon=True,
                                 name="tray-reply-mode").start()
            elif self.is_listening and self.daemon_process is not None:
                from desktop_app.reply_mode_menu import request_line
                self.daemon_process.stdin.write(request_line(mode) + "\n")
                self.daemon_process.stdin.flush()
            else:
                # No daemon: the choice becomes the start-up mode, if Settings allow it.
                from desktop_app.reply_mode_menu import configured_state
                from jarvis.config import update_config_values
                _active, allowed = configured_state()
                if mode in allowed:
                    update_config_values({"reply_mode": mode})
                self._apply_reply_mode_state(*configured_state())
        except Exception as exc:
            debug_log(f"tray reply mode request failed: {exc}", "desktop")

    def _apply_reply_mode_state(self, mode: str, enabled: list) -> None:
        """Show ``mode`` in the tray submenu and (GUI thread)."""
        self._reply_mode = mode
        self.reply_mode_menu.set_state(mode, list(enabled))

    def _on_reply_mode_ipc_line(self, line: str) -> None:
        from desktop_app.reply_mode_menu import parse_state_line
        state = parse_state_line(line)
        if state is not None:
            self._reply_mode_signals.state.emit(*state)

    def _on_autopilot_event(self, event: object) -> None:
        """Show an Autopilot event (GUI thread). ``None`` or a daemon that is not running closes the overlay."""
        if isinstance(event, dict) and event.get("type") == "stopped":
            self._autopilot_stopped.set()
            return
        if getattr(self, "_daemon_stop_expected", False):
            # Even EOF can precede process exit. stop_daemon owns the frame until then.
            if isinstance(event, dict) and event.get("type") == "open":
                self._send_autopilot_request({"type": "failed", "session": event["session"]})
            return
        if event is None or not self.is_listening:
            self._close_autopilot_overlay()
        elif isinstance(event, dict) and event.get("type") == "refused":
            self._notifications.autopilot_refused(event["reason"])
        else:
            self.autopilot_overlay.handle(event)
            if isinstance(event, dict) and event.get("type") in ("open", "level", "close"):
                current = self.autopilot_overlay.session()
                if current is None:
                    self.autopilot_menu.set_state()
                elif event["type"] != "close" and current == event["session"]:
                    self.autopilot_menu.set_state(event["level"])

    def _stop_autopilot(self, process) -> bool:
        """Keep the frame up until Control is disabled or its owning daemon exits."""
        from jarvis.autopilot import protocol, session

        stopped = self._autopilot_stopped = threading.Event()
        if self.is_bundled:
            service = session.get_service()
            if service is None:
                return True

            def stop():
                service.close()
                stopped.set()
        else:
            if process is None or not getattr(self, "_autopilot_key", ""):
                return True

            def stop():
                # Only the reader of this daemon's keyed pipe can acknowledge shutdown.
                process.stdin.write(protocol.encode_request({"type": "shutdown"}) + "\n")
                process.stdin.flush()

        def request():
            try:
                stop()
            except Exception as exc:
                debug_log(f"Autopilot shutdown unavailable ({type(exc).__name__})", "desktop")

        threading.Thread(target=request, daemon=True, name="autopilot-shutdown").start()
        if stopped.wait(.6):
            return True
        debug_log("Autopilot shutdown unconfirmed, retaining frame until daemon exit", "desktop")
        return False

    def _close_autopilot_overlay(self) -> None:
        menu = getattr(self, "autopilot_menu", None)
        if menu is not None:
            menu.set_state()
        overlay = getattr(self, "autopilot_overlay", None)
        if overlay is not None:
            overlay.shutdown()

    def _send_autopilot_request(self, request: dict) -> None:
        """Pass an overlay answer, Stop or a tray selection to the daemon."""
        try:
            if self.is_bundled:
                from jarvis.autopilot import session as autopilot
                autopilot.handle_request(request)
            elif self.daemon_process is not None:
                from jarvis.autopilot.protocol import encode_request
                self.daemon_process.stdin.write(encode_request(request) + "\n")
                self.daemon_process.stdin.flush()
        except Exception as exc:
            debug_log(f"autopilot request failed: {type(exc).__name__}", "desktop")

    def request_autopilot_level(self, level: str) -> None:
        """Only an available tray item can ask for a session or a change of level."""
        from desktop_app.autopilot_menu import OFF
        if self.is_listening and self._autopilot_allowed and not self._daemon_stop_expected:
            request = {"type": "stop"} if level == OFF else {"type": "set_level", "level": level}
            self._send_autopilot_request(request)

    def toggle_jarvis(self) -> None:
        """Wake Jarvis as if the wake word were spoken alone, or deactivate him if already woken (orb click)."""
        if not self.is_listening:
            return
        debug_log("orb clicked, toggling jarvis", "desktop")
        try:
            if self.is_bundled:
                from jarvis.daemon import toggle_manual_wake
                toggle_manual_wake()
            elif self.daemon_process is not None:
                from jarvis.daemon import WAKE_IPC_PREFIX
                self.daemon_process.stdin.write(f"{WAKE_IPC_PREFIX}\n")
                self.daemon_process.stdin.flush()
        except Exception as exc:
            debug_log(f"tray wake failed: {exc}", "desktop")

    def cleanup_orphaned_processes(self) -> None:
        """Only a verified daemon whose owning tray has exited can be stopped."""
        from jarvis.config import _read_json_object

        try:
            path = _daemon_record_path()
            record = _read_json_object(path)
            pid, owner = record.get("pid"), record.get("owner")
            if (record.get("checkout") != str(_DAEMON_CHECKOUT)
                    or type(pid) is not int or pid <= 0 or pid == os.getpid()
                    or type(owner) is not int or owner <= 0 or psutil.pid_exists(owner)):
                return
            daemon = psutil.Process(pid)
            if (daemon.create_time() != record.get("started")
                    or Path(daemon.cwd()).resolve() != _DAEMON_CHECKOUT
                    or daemon.cmdline()[1:] != ["-m", "jarvis.main"]):
                return
            # On Windows the original parent PID survives the parent's exit.
            if sys.platform == "win32" and daemon.ppid() != owner:
                return
            helpers = []
            for child in daemon.children(recursive=True):
                try:
                    if child.pid != os.getpid() and _is_helper_process(child.name()):
                        helpers.append(child)
                except psutil.Error:
                    continue
            debug_log(f"Stopping orphaned daemon with {len(helpers)} helpers", "desktop")
            _signal_process(daemon, "terminate")
            for child in helpers:
                _signal_helper(child, "terminate")
            _, alive = psutil.wait_procs([daemon, *helpers], timeout=2)
            for proc in alive:
                _signal_helper(proc, "kill")
            if _read_json_object(path) == record:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, OverflowError, RecursionError, psutil.Error):
            debug_log("Could not verify or stop an orphaned daemon", "desktop")

    def cleanup_on_exit(self) -> None:
        """Cleanup when app is exiting."""
        debug_log("cleaning up on exit", "desktop")
        overlay = getattr(self, "wake_overlay", None)
        if overlay is not None:
            overlay.shutdown()
        ring = getattr(self, "pointer_ring", None)
        if ring is not None:
            ring.shutdown()
        if self.is_listening:
            self.stop_daemon()
        else:
            self._close_autopilot_overlay()
        # Stop memory viewer server
        if hasattr(self, 'memory_viewer'):
            self.memory_viewer.stop_server()
        # Safety net: if daemon process exists but is_listening was False, still clean up
        # (This shouldn't happen in normal operation, but handles edge cases)
        if self.daemon_process:
            try:
                self.daemon_process.terminate()
                try:
                    # Use longer timeout to allow diary update to complete
                    self.daemon_process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    self.daemon_process.kill()
                    self.daemon_process.wait()
                _forget_daemon(self.daemon_process.pid)
            except Exception as e:
                debug_log(f"error during exit cleanup: {e}", "desktop")
        _stop_owned_ollama_runtime(self._ollama_runtime_ownership)

    def create_menu(self) -> None:
        """Create the system tray context menu."""
        from desktop_app import activity_menu
        from desktop_app.autopilot_menu import AutopilotMenu
        from desktop_app.reply_mode_menu import ReplyModeMenu

        self.menu = QMenu()
        apply_theme(self.menu)

        def add_action(menu, label, icon, callback):
            action = QAction(label, menu)
            set_menu_icon(action, icon)
            action.setMenuRole(QAction.MenuRole.NoRole)
            action.triggered.connect(callback)
            menu.addAction(action)
            return action

        def add_submenu(label, icon):
            menu = QMenu(label, self.menu)
            apply_theme(menu)
            set_menu_icon(menu, icon)
            self.menu.addMenu(menu)
            return menu

        self.status_action = QAction(self.menu)
        self.status_action.setEnabled(False)
        self.menu.addAction(self.status_action)
        self.toggle_action = QAction(self.menu)
        self.toggle_action.triggered.connect(self.toggle_listening)
        self.menu.addAction(self.toggle_action)
        self._show_listening_state(self.is_listening)

        self.activity_menu = activity_menu.ActivityMenu(self.menu)
        self.activity_menu.pause_toggled.connect(
            lambda paused: activity_menu.send_request(self, "pause" if paused else "resume"))
        self.menu.addAction(self.activity_menu.pause_action)
        self.menu.aboutToShow.connect(self.activity_menu.refresh_from_settings)
        self.activity_menu.refresh_from_settings()
        self.menu.addSeparator()

        add_action(self.menu, "Open Chat", "chat", self.show_chat)
        self.face_action = add_action(self.menu, "", "orb", self.toggle_face_window)
        self.face_window.visibility_changed.connect(self._label_face_action)
        self._label_face_action(self.face_window.isVisible())

        self.autopilot_menu = AutopilotMenu()
        self.autopilot_menu.level_requested.connect(self.request_autopilot_level)
        self.menu.addMenu(self.autopilot_menu.menu)
        self.autopilot_menu.menu.menuAction().setVisible(False)
        self._autopilot_allowed = False
        self.reply_mode_menu = ReplyModeMenu()
        self.reply_mode_menu.mode_requested.connect(self.request_reply_mode)
        self.menu.addMenu(self.reply_mode_menu.menu)
        self.menu.addSeparator()

        history = add_submenu("History", "memory")
        add_action(history, "Memory", "memory", self.show_memory_viewer)
        add_action(history, "Dictation History", "microphone", self.show_dictation_history)
        add_action(self.menu, "Phone Access…", "phone", self.show_phone_access)
        self.settings_action = add_action(self.menu, "Settings…", "gear", self.show_settings)

        help_menu = add_submenu("Help", "info")
        add_action(help_menu, "Logs", "logs", self.show_log_viewer)
        add_action(help_menu, "Runtime Status", "pulse", self.show_runtime_status)
        add_action(help_menu, "Check for Updates", "refresh",
                   lambda: self.check_for_updates(show_no_update_dialog=True))
        add_action(help_menu, "Setup Wizard", "sliders", self.show_setup_wizard)
        add_action(help_menu, "Open Config Folder", "folder", self.open_config_directory)
        add_action(help_menu, "Open Data Folder", "database", self.open_data_directory)
        self._maybe_add_cuda_recovery_action(help_menu)

        self.menu.addSeparator()
        self.quit_action = add_action(self.menu, "Quit Jarvis", "power", self.quit_app)
        self.tray_icon.setContextMenu(self.menu)

    def _show_listening_state(self, listening: bool) -> None:
        """Label the listening toggle and the status line, with a status dot in the status colour, and offer
        Autopilot while Jarvis runs with it allowed."""
        autopilot = getattr(self, "autopilot_menu", None)
        if autopilot is not None:
            autopilot.menu.menuAction().setVisible(listening and self._autopilot_allowed)
        if listening:
            self.toggle_action.setText("Stop Listening")
            set_menu_icon(self.toggle_action, "stop")
            self.status_action.setText("Listening")
            set_menu_icon(self.status_action, "dot", "success_light")
        else:
            self.toggle_action.setText("Start Listening")
            set_menu_icon(self.toggle_action, "play")
            self.status_action.setText("Stopped")
            set_menu_icon(self.status_action, "dot", "text_muted")

    def _connect_tray_notifications(self) -> None:
        def logs_visible():
            return self.log_viewer.isVisible() and not self.log_viewer.isMinimized()

        self._notifications = TrayNotifications(self.tray_icon, self.show_log_viewer, logs_visible)
        self.log_signals.new_log.connect(self.log_viewer.append_log)
        self.log_signals.daemon_log.connect(self._on_daemon_output, Qt.ConnectionType.QueuedConnection)

    def _on_daemon_output(self, line: str, source) -> None:
        current = self.daemon_thread if self.is_bundled else self.daemon_process
        if source is not current or not self.is_listening or self._daemon_stop_expected:
            return
        _, prefix, code = line.partition(DESKTOP_EVENT_PREFIX)
        if not prefix:
            self._notifications.observe_log(line)
            return
        try:
            event = DesktopEvent(code.strip())
        except ValueError:
            return
        if event == DesktopEvent.LISTENER_READY:
            self._show_listening_state(True)
            self._settings_status("listening")
            if self._awaiting_listener:
                self._awaiting_listener = False
                self.face_window.daemon_status("ready")
                from jarvis.config import read_config_file
                if read_config_file().get("ready_sound_enabled", True) is True:
                    play_ready_sound()
                debug_log("desktop listener ready", "desktop")
            elif getattr(self, "face_window", None) is not None:
                self.face_window.daemon_status("recovered")
            if getattr(self, "tray_icon", None) is not None:
                self.update_icon()
        elif event in (DesktopEvent.MICROPHONE_UNAVAILABLE, DesktopEvent.SPEECH_UNAVAILABLE,
                       DesktopEvent.LISTENER_EXITED):
            self._awaiting_listener = False
            if getattr(self, "face_window", None) is not None:
                self.face_window.daemon_status("unavailable")
            self.status_action.setText("Listening unavailable")
            set_menu_icon(self.status_action, "dot", "warning_light")
            self._settings_status("unavailable")
            if getattr(self, "tray_icon", None) is not None:
                self.update_icon()
        self._notifications.milestone(event)

    def _maybe_add_cuda_recovery_action(self, help_menu: QMenu) -> None:
        """Offer GPU library recovery under Help when available."""
        try:
            from desktop_app.cuda_recovery import cuda_recovery_action
        except Exception as e:
            debug_log(f"cuda recovery import failed: {e}", "desktop")
            return

        # In bundled mode the script lives next to the executable; in dev
        # runs it lives at installer/windows/install_cuda.ps1.
        if getattr(sys, "frozen", False):
            install_root = Path(sys.executable).parent
        else:
            install_root = Path(__file__).resolve().parents[2] / "installer" / "windows"

        action_spec = cuda_recovery_action(install_root=install_root)
        if action_spec is None:
            return

        self.cuda_recovery_action = QAction(action_spec.label, help_menu)
        set_menu_icon(self.cuda_recovery_action, "chip")
        self.cuda_recovery_action.triggered.connect(
            lambda: self._run_cuda_recovery(action_spec)
        )
        help_menu.addAction(self.cuda_recovery_action)

    def _run_cuda_recovery(self, action_spec: "CudaRecoveryAction") -> None:
        """Confirm with the user, then launch the recovery script with UAC."""
        from desktop_app.cuda_recovery import run_action
        from PyQt6.QtWidgets import QMessageBox

        reply = QMessageBox.question(
            None,
            "Reinstall GPU libraries",
            (
                "This will download cuBLAS and cuDNN (~1.1 GB) and install them "
                "into the Jarvis program folder. You'll see a UAC prompt. "
                "Continue?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        ok = run_action(action_spec)
        if not ok:
            QMessageBox.warning(
                None,
                "Reinstall GPU libraries",
                (
                    "Could not launch the installer. If you dismissed the UAC "
                    f"prompt, try again. See the log at\n{action_spec.target_dir / 'install.log'}"
                ),
            )
            return

        QMessageBox.information(
            None,
            "Reinstall GPU libraries",
            (
                "The CUDA installer is running. Once it finishes, restart "
                f"Jarvis to use GPU acceleration. See {action_spec.target_dir / 'install.log'} "
                "for details."
            ),
        )

    def show_setup_wizard(self) -> None:
        """Show the setup wizard window."""
        from desktop_app.setup_wizard import SetupWizard
        from PyQt6.QtWidgets import QWizard

        # Remember if daemon was running before wizard
        was_listening = self.is_listening

        # Stop daemon while setup wizard is open (to allow changes to take effect)
        if was_listening:
            self.stop_daemon()

        # Face should look asleep while wizard is open (daemon isn't running)
        self._set_face_asleep()

        wizard = SetupWizard()
        result = wizard.exec()

        # Restart daemon only when the wizard was completed.
        # Cancelling means the user didn't finalise their setup, so
        # we leave the daemon stopped rather than starting with a
        # potentially incomplete configuration.
        if result == QWizard.DialogCode.Accepted:
            self.start_daemon()

    def _settings_status(self, state: str) -> None:
        self._settings_state = state
        window = getattr(self, "_settings_window", None)
        if window is not None:
            window.set_daemon_state(state)

    def show_settings(self) -> None:
        """Keep live edits and restart decisions in the Settings window."""
        from desktop_app.settings_window import SettingsWindow

        dialog = SettingsWindow(daemon_owner=self, running=self.is_listening)
        dialog.setting_changed.connect(self._apply_settings_now)

        def restart():
            if getattr(self, "_stop_in_progress", False):
                return
            debug_log("Settings requested a daemon start or restart", "desktop")
            if self.is_listening:
                self._settings_status("stopping")
                if self.stop_daemon() is False:
                    return
            self._settings_status("starting")
            self.start_daemon()

        dialog.restart_requested.connect(restart)
        self._settings_window = dialog
        try:
            dialog.exec()
        finally:
            self._settings_window = None

    def _apply_settings_now(self, changed: dict) -> None:
        """Send only key names. No credentials or uncommitted values travel over IPC."""
        from jarvis.config import LIVE_ASSISTANT_KEYS
        if "wake_overlay_enabled" in changed and getattr(self, "wake_overlay", None) is not None:
            self.wake_overlay.set_enabled(changed["wake_overlay_enabled"])
        if "gesture_snap_pointer_ring" in changed and getattr(self, "pointer_ring", None) is not None:
            self.pointer_ring.set_enabled(changed["gesture_snap_pointer_ring"])
        if not self.is_listening:
            return
        if "activity_log_paused" in changed:
            from desktop_app import activity_menu
            activity_menu.send_request(self, "pause" if changed["activity_log_paused"] else "resume")
        keys = sorted(LIVE_ASSISTANT_KEYS.intersection(changed))
        if not keys:
            return
        from jarvis import daemon
        try:
            if self.is_bundled:
                threading.Thread(target=daemon.apply_saved_settings, args=(keys,), daemon=True,
                                 name="settings-reload").start()
            elif self.daemon_process is not None:
                import json
                line = daemon.REPLY_MODE_IPC_PREFIX + json.dumps({"reload": keys})
                self.daemon_process.stdin.write(line + "\n")
                self.daemon_process.stdin.flush()
        except (OSError, ValueError, AttributeError) as exc:
            debug_log(f"settings reload failed: {type(exc).__name__}", "desktop")

    def collect_runtime_status(self) -> RuntimeStatusSnapshot:
        """Collect current runtime state for the tray diagnostics dialog."""
        return _collect_runtime_status_snapshot(
            is_listening=self.is_listening,
            is_bundled=self.is_bundled,
            daemon_process=self.daemon_process,
            daemon_thread=self.daemon_thread,
            ollama_runtime_ownership=self._ollama_runtime_ownership,
        )

    def show_runtime_status(self) -> None:
        """Show a compact diagnostic summary of Jarvis' active runtime.

        The snapshot is collected on a worker thread and delivered back
        through a signal, the same marshalling this app already uses for
        chat events. Collecting it inline would run ``check_ollama_server``
        — a blocking request with a five second timeout — on the Qt main
        thread, freezing every menu in the app at precisely the moment the
        user reached for diagnostics because something looked wrong.
        """
        import threading

        def _collect():
            try:
                snapshot = self.collect_runtime_status()
            except Exception as exc:
                debug_log(f"runtime status collection failed: {exc}", "desktop")
                return
            self._runtime_status_signals.ready.emit(snapshot)

        threading.Thread(
            target=_collect, name="runtime-status", daemon=True,
        ).start()

    def _show_runtime_status_dialog(self, snapshot) -> None:
        """Render the collected snapshot. Runs on the Qt main thread."""
        RuntimeStatusDialog(snapshot).exec()

    def check_for_updates(self, show_no_update_dialog: bool = False) -> None:
        """Check for available updates.

        The request to GitHub runs on a worker thread and its result comes back through
        ``_update_signals``: offline it waits for its timeout, which would freeze the tray on the
        Qt main thread. A check asked for while one is running is skipped.

        Args:
            show_no_update_dialog: If True, shows a dialog even when no update is available.
        """
        import threading
        from desktop_app.updater import UpdateStatus, check_for_updates, is_frozen

        # Only check for updates if running as bundled app
        if not is_frozen():
            if show_no_update_dialog:
                from PyQt6.QtWidgets import QMessageBox
                msg = QMessageBox()
                msg.setIcon(QMessageBox.Icon.Information)
                msg.setWindowTitle("Updates")
                msg.setText("Auto-update is only available in the bundled desktop app.")
                msg.setInformativeText("You're running from source. Use git pull to update.")
                apply_theme(msg)
                msg.exec()
            return

        if self._update_check_running:
            # The running check answers this request too, with a dialog when this one asked for it.
            self._update_dialog_requested = self._update_dialog_requested or show_no_update_dialog
            debug_log("update check already running; joined it", "desktop")
            return
        self._update_check_running = True

        def _check() -> None:
            try:
                status = check_for_updates()
            except Exception as exc:
                status = UpdateStatus(update_available=False, current_version="", current_channel="",
                                      latest_release=None, error=f"{type(exc).__name__}: {exc}")
            self._update_signals.checked.emit(status, show_no_update_dialog)

        try:
            threading.Thread(target=_check, name="update-check", daemon=True).start()
        except RuntimeError as exc:
            self._update_check_running = False
            debug_log(f"update check could not start: {type(exc).__name__}", "desktop")

    def _on_update_checked(self, status, show_no_update_dialog: bool) -> None:
        """Act on an update check's result. Runs on the Qt main thread."""
        from desktop_app.updater import update_install_blocker
        from desktop_app.update_dialog import (
            UpdateAvailableDialog,
            UpdateProgressDialog,
            show_no_update_dialog as show_no_update,
            show_update_blocked_dialog,
            show_update_error_dialog,
        )

        show_no_update_dialog = show_no_update_dialog or self._update_dialog_requested
        self._update_check_running = False
        self._update_dialog_requested = False
        try:
            if status.error:
                debug_log(f"Update check failed: {status.error}", "desktop")
                if show_no_update_dialog:
                    show_update_error_dialog(status.error)
                return

            if status.update_available and status.latest_release:
                # Show update available dialog
                dialog = UpdateAvailableDialog(status)
                if dialog.exec() == QDialog.DialogCode.Accepted:
                    blocker = update_install_blocker()
                    if blocker:
                        show_update_blocked_dialog(blocker)
                        return
                    # User chose to update - create callback to save diary before install
                    def save_session_before_update():
                        """Stop daemon and save diary before update installation."""
                        if self.is_listening:
                            debug_log("Saving session before update...", "updater")
                            self.stop_daemon(show_diary_dialog=True)

                    progress_dialog = UpdateProgressDialog(
                        status.latest_release,
                        pre_install_callback=save_session_before_update,
                    )
                    progress_dialog.show()
                    progress_dialog.start_download()

                    result = progress_dialog.exec()
                    if result == QDialog.DialogCode.Accepted:
                        # Update successful, exit app (diary already saved via pre_install_callback)
                        self.quit_app(skip_diary=True)
            elif show_no_update_dialog:
                show_no_update(status.current_version)

        except Exception as e:
            debug_log(f"Update check error: {e}", "desktop")
            if show_no_update_dialog:
                show_update_error_dialog(str(e))

    def show_launch_windows(self) -> None:
        """Open the face and optionally the log viewer when the app launches."""
        from jarvis.config import read_config_file
        if read_config_file().get("open_logs_on_startup") is True:
            self.show_log_viewer()
        if getattr(self.face_window, "launch_visible", True):
            self.face_window.show()
            self.face_window.raise_()

    def show_log_viewer(self) -> None:
        """Show the log viewer window and bring it to front."""
        if self.log_viewer.isMinimized():
            self.log_viewer.showNormal()
        else:
            self.log_viewer.show()
        self.log_viewer.raise_()
        self.log_viewer.activateWindow()

    def show_memory_viewer(self) -> None:
        """Show the memory viewer window and bring it to front."""
        self.memory_viewer.show()
        self.memory_viewer.raise_()
        self.memory_viewer.activateWindow()

    def show_dictation_history(self) -> None:
        """Show the dictation history window and bring it to front."""
        self.dictation_history_window.show()
        self.dictation_history_window.raise_()
        self.dictation_history_window.activateWindow()

    def show_phone_access(self) -> None:
        """Show the phone access dialog, built from the saved settings each time it opens."""
        from desktop_app.phone_access_dialog import PhoneAccessDialog
        existing = getattr(self, "phone_access_dialog", None)
        if existing is not None and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return
        self.phone_access_dialog = PhoneAccessDialog()
        self.phone_access_dialog.show()
        self.phone_access_dialog.raise_()
        self.phone_access_dialog.activateWindow()

    def show_web_chat(self, port: int) -> None:
        """Show the web chat window (created lazily on first open) on the page the daemon serves."""
        from desktop_app.web_chat_window import WebChatWindow
        if self.web_chat_window is None:
            self.web_chat_window = WebChatWindow(port, "running" if self.is_listening else "stopped",
                                                 identity=self._web_chat_identity)
        else:
            self.web_chat_window.set_daemon_status("running" if self.is_listening else "stopped")
        if not self.web_chat_window.has_embedded_view and self.is_listening:
            url = self.web_chat_window.verified_browser_url()
            if url is not None:
                import webbrowser
                if webbrowser.open(url):
                    return
        self.web_chat_window.show()
        self.web_chat_window.raise_()
        self.web_chat_window.activateWindow()

    def _web_chat_identity(self) -> Optional[str]:
        """Called on the GUI thread before verifying either kind of browser."""
        token = getattr(self, "_web_chat_token", None)
        if getattr(self, "is_bundled", False):
            from jarvis.webchat import runtime
            server = runtime.current()
            if server is None:
                return None
            token = server.identity_token
            self._web_chat_port = getattr(server, "port", self._web_chat_port)
        window = getattr(self, "web_chat_window", None)
        if window is not None and token:
            window.set_server_port(self._web_chat_port)
        return token

    def show_chat(self) -> None:
        """Open the local chat, or show how to start listening when the daemon is down."""
        self.show_web_chat(self._web_chat_port)

    def _set_chat_daemon_status(self, status: str) -> None:
        """Chat follows the process. The orb and Settings wait for the listener."""
        if status != "running":  # the listener reports readiness separately
            self._awaiting_listener = status == "starting"
            self._settings_status(status)
            face = getattr(self, "face_window", None)
            if face is not None:
                face.daemon_status(status)
        relay = getattr(self, "_confirm_relay", None)
        if relay is not None and status != "running":
            # Nobody will hear an answer any more: close the dialogs unanswered (refused).
            relay.close_all()
        if status != "running":
            # The next daemon serves the web chat with a new token.
            self._web_chat_token = None
        web_chat = getattr(self, "web_chat_window", None)
        if web_chat is not None:
            web_chat.set_daemon_status(status)

    def _connect_dictation_history(self, retries_left: int = 3) -> None:
        """Wire dictation engine's result callback to the history window signal.

        Called once after daemon startup so live entries appear immediately.
        Retries up to *retries_left* times (5 s apart) if the engine isn't ready.
        """
        try:
            from jarvis.daemon import get_dictation_engine
            engine = get_dictation_engine()
            if engine is None:
                if retries_left > 0:
                    QTimer.singleShot(
                        5000,
                        lambda: self._connect_dictation_history(retries_left - 1),
                    )
                else:
                    debug_log("dictation engine never became available", "desktop")
                return
            # Share the same DictationHistory instance
            engine.history = self._dictation_history
            # Route new-entry notifications through the Qt signal
            engine.set_on_dictation_result(
                lambda entry: self.dictation_history_window.signals.new_entry.emit(entry)
            )
            debug_log("dictation history connected to UI", "desktop")
        except Exception as e:
            debug_log(f"failed to connect dictation history: {e}", "desktop")

    def _label_face_action(self, visible: bool) -> None:
        self.face_action.setText("Hide Jarvis" if visible else "Show Jarvis")

    def toggle_face_window(self) -> None:
        """Show and raise the face window, or hide it if it is visible."""
        if self.face_window.isMinimized():
            self.face_window.showNormal()
        elif self.face_window.isVisible():
            self.face_window.hide()
            return
        else:
            self.face_window.show()
        self.face_window.raise_()

    def open_directory(self, directory_path: Path, directory_name: str) -> None:
        """Open a directory in the system file manager."""
        try:
            # Ensure directory exists
            directory_path.mkdir(parents=True, exist_ok=True)

            # Open directory based on platform
            if sys.platform == "darwin":  # macOS
                subprocess.Popen(["open", str(directory_path)])
            elif sys.platform == "win32":  # Windows
                os.startfile(str(directory_path))
            else:  # Linux and other Unix-like systems
                subprocess.Popen(["xdg-open", str(directory_path)])

            debug_log(f"opened {directory_name} directory", "desktop")
            self.log_signals.new_log.emit(f"📂 Opened {directory_name} directory\n")
        except Exception as e:
            debug_log(f"failed to open {directory_name} directory: {type(e).__name__}", "desktop")
            self.log_signals.new_log.emit(f"❌ Failed to open {directory_name} directory: {str(e)}\n")
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(None, "Couldn’t open folder", "Open Help > Logs for details.")

    def open_config_directory(self) -> None:
        """Open the configuration directory in the system file manager."""
        config_path = default_config_path()
        config_dir = config_path.parent
        self.open_directory(config_dir, "Config")

    def open_data_directory(self) -> None:
        """Open the data directory (where database is stored) in the system file manager."""
        db_path = Path(_default_db_path())
        data_dir = db_path.parent
        self.open_directory(data_dir, "Data")

    def get_icon_path(self, icon_name: str) -> Path:
        """Get the path to an icon file."""
        # Try to find icons in the package directory
        package_dir = Path(__file__).parent
        icons_dir = package_dir / "desktop_assets"
        icon_path = icons_dir / icon_name

        if icon_path.exists():
            return icon_path

        # Fallback: return a simple colored icon
        return icon_path

    def update_icon(self) -> None:
        """Update the tray icon based on current state."""
        orb_state = "offline"
        if self.is_listening:
            override = getattr(getattr(getattr(self, "face_window", None), "orb", None), "_override", None)
            if override is not None:
                orb_state = override.value
            elif getattr(self, "_awaiting_listener", False):
                orb_state = "starting up"
            else:
                try:
                    from desktop_app.face_widget import get_jarvis_state
                    from desktop_app.orb_widget import orb_state_for
                    orb_state = orb_state_for(get_jarvis_state().state.value).value
                except Exception:
                    orb_state = "idle"
        icon_name = tray_icon_name(self.is_listening, orb_state)
        if icon_name == getattr(self, "_tray_icon_name", None):
            return
        self._tray_icon_name = icon_name

        icon_path = self.get_icon_path(icon_name)

        # If icon file doesn't exist, use a default from system
        if icon_path.exists():
            icon = QIcon(str(icon_path))
        else:
            # Use a simple text-based icon as fallback
            from PyQt6.QtGui import QPixmap, QPainter, QColor, QFont
            pixmap = QPixmap(64, 64)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)

            # Draw a circle in the orb colour of the state
            color = QColor(ORB_PALETTE[_TRAY_FALLBACK_COLOURS[icon_name]])
            painter.setBrush(color)
            painter.setPen(color)
            painter.drawEllipse(4, 4, 56, 56)

            # Draw letter J
            painter.setPen(QColor(ORB_PALETTE["backdrop"]))
            font = QFont("Arial", 32, QFont.Weight.Bold)
            painter.setFont(font)
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "J")

            painter.end()
            icon = QIcon(pixmap)

        self.tray_icon.setIcon(icon)

    def _stop_following_face_state(self) -> None:
        unsubscribe = getattr(self, "_face_state_unsubscribe", None)
        self._face_state_unsubscribe = None
        if unsubscribe is not None:
            unsubscribe()

    def _set_face_asleep(self) -> None:
        """Reset the face to asleep so it doesn't look ready while the daemon is down."""
        self._stop_following_face_state()
        try:
            from desktop_app.face_widget import JarvisState, get_jarvis_state
            get_jarvis_state().set_state(JarvisState.ASLEEP)
        except Exception:
            pass

    def toggle_listening(self) -> None:
        """Toggle the Jarvis daemon on/off."""
        if self.is_listening:
            self.stop_daemon()
        else:
            self.start_daemon()

    def _refresh_web_chat_setting(self) -> None:
        self._web_chat_port = configured_web_chat_port()
        window = getattr(self, "web_chat_window", None)
        if window is not None:
            window.set_server_port(self._web_chat_port)

    def start_daemon(self) -> None:
        """Start the Jarvis daemon, unless the previous one has not ended yet or the app is quitting."""
        previous = getattr(self, "daemon_thread", None)
        if (getattr(self, "_stop_in_progress", False) or getattr(self, "_quit_requested", False)
                or (previous is not None and not previous.isFinished())):
            debug_log("start_daemon ignored: stopping, quitting or the old daemon is still running", "desktop")
            return
        self._daemon_stop_expected = False
        self._notifications.reset_downloads()
        self._settings_baseline = None
        self._refresh_web_chat_setting()
        self._autopilot_allowed = autopilot_configured()
        self._set_chat_daemon_status("starting")
        try:
            if self.is_bundled:
                # When bundled, run daemon in a QThread since Qt components may be used
                from desktop_app.confirmation_dialog import show_desktop_confirmation_dialog
                from jarvis.tools.confirmation import set_dialog_callback
                set_dialog_callback(show_desktop_confirmation_dialog)
                # The daemon runs in this process: the face follows its state directly.
                from desktop_app.face_widget import follow_assistant_state
                self._stop_following_face_state()
                self._face_state_unsubscribe = follow_assistant_state()
                self.daemon_thread = DaemonThread(self.log_signals)
                # Reset UI state on completion. QueuedConnection guarantees the
                # slot runs on the main thread (the finished signal is emitted
                # from the worker's OS thread) and the KeepAliveWorker registry
                # keeps the object alive until that thread has fully exited.
                source = weakref.ref(self.daemon_thread)
                self.daemon_thread.finished.connect(
                    lambda: self._on_daemon_finished(source()) if source() is not None else None,
                    Qt.ConnectionType.QueuedConnection,
                )
                self.daemon_thread.start()

                # Connect dictation engine to history window once daemon is ready
                QTimer.singleShot(3000, self._connect_dictation_history)
            else:
                # When not bundled, use subprocess as before
                python_exe = sys.executable

                # Set up environment with PYTHONPATH for source runs
                env = os.environ.copy()
                src_path = Path(__file__).parent.parent  # Go up to src/
                if "PYTHONPATH" in env:
                    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}"
                else:
                    env["PYTHONPATH"] = str(src_path)
                # Signal the daemon that we own its stdin (chat query-in IPC)
                # so it starts the stdin monitor. Without this the daemon would
                # treat a non-TTY stdin as "no monitor" on non-Windows, and a
                # stray /dev/null wouldn't kill it.
                env["JARVIS_STDIN_IPC"] = "1"
                # Marks this daemon's Autopilot lines, so nothing it merely prints can pass for one.
                import secrets
                from jarvis.autopilot.protocol import KEY_VARIABLE
                self._autopilot_key = env[KEY_VARIABLE] = secrets.token_hex(16)

                # Use creationflags to prevent console window popup on Windows
                # CREATE_NEW_PROCESS_GROUP is needed for CTRL_BREAK_EVENT to work
                creationflags = 0
                if sys.platform == 'win32':
                    creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

                self.daemon_process = subprocess.Popen(
                    [python_exe, "-m", "jarvis.main"],
                    cwd=_DAEMON_CHECKOUT,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.PIPE,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    bufsize=1,
                    env=env,
                    creationflags=creationflags,
                )

                _proc = self.daemon_process
                _record_daemon(_proc.pid)

                def _write_daemon_line(line: str) -> None:
                    _proc.stdin.write(line + "\n")
                    _proc.stdin.flush()

                # Confirmation dialogs this daemon asks for; the answers go to its own stdin.
                from desktop_app.confirmation_dialog import SubprocessConfirmationRelay
                self._confirm_relay = SubprocessConfirmationRelay(_write_daemon_line)
                # Start log reader thread
                log_thread = threading.Thread(
                    target=self._read_daemon_logs,
                    args=(_proc, self._confirm_relay),
                    daemon=True
                )
                log_thread.start()
                self.log_reader_threads.append(log_thread)
                self.log_signals.new_log.emit("🚀 Jarvis daemon started\n")

            self.is_listening = True
            self._show_listening_state(True)
            self.status_action.setText("Starting…")
            set_menu_icon(self.status_action, "dot", "text_muted")
            self.update_icon()
            self._set_chat_daemon_status("running")

            debug_log("daemon started from desktop app", "desktop")

        except Exception as e:
            debug_log(f"failed to start daemon: {e}", "desktop")
            self._set_chat_daemon_status("crashed")
            self.log_signals.new_log.emit(f"❌ Failed to start: {str(e)}\n{traceback.format_exc()}\n")
            self._notifications.problem("start_failed")

    def _on_daemon_finished(self, source=None) -> None:
        """Called when daemon thread finishes."""
        if source is not None and source is not self.daemon_thread:
            return  # a queued completion from the previous run
        try:
            from jarvis.tools.confirmation import set_dialog_callback
            set_dialog_callback(None)
        except Exception:
            pass
        self._close_autopilot_overlay()
        if self.is_listening:
            status = "stopped" if self._daemon_stop_expected else "crashed"
            self._notifications.reset_downloads()
            self.is_listening = False
            self._show_listening_state(False)
            self.update_icon()
            self.daemon_thread = None
            self._set_chat_daemon_status(status)
            self._daemon_stop_expected = False
            # Reset face to asleep so it doesn't look ready while daemon is down
            self._set_face_asleep()
            self._show_configured_reply_mode()
            if status == "crashed":
                debug_log("daemon thread ended unexpectedly", "desktop")
                self._notifications.problem("daemon_exited")

    def _show_configured_reply_mode(self) -> None:
        """With no daemon running, the menu and badges show the start-up mode from Settings."""
        try:
            from desktop_app.reply_mode_menu import configured_state
            self._apply_reply_mode_state(*configured_state())
        except Exception as exc:
            debug_log(f"reply mode state unavailable: {exc}", "desktop")

    def _read_daemon_logs(self, process, relay) -> None:
        """Read logs from daemon subprocess in a background thread.

        The process and confirmation relay belong to this reader for its whole lifetime.
        """
        if not process.stdout:
            return

        from jarvis.autopilot.protocol import EVENT_PREFIX as AUTOPILOT_EVENT_PREFIX, parse_event
        from jarvis.daemon import WEB_CHAT_EVENT_PREFIX
        from jarvis.tools.confirmation_pipe import CONFIRM_IPC_PREFIX

        autopilot_key = getattr(self, "_autopilot_key", "")
        try:
            while True:
                line = process.stdout.readline()
                if not line:
                    signals = getattr(self, "_autopilot_signals", None)
                    if signals is not None and self.daemon_process is process:
                        signals.event.emit(None)
                    # EOF - process has ended
                    debug_log("log reader: EOF reached, daemon stdout closed", "desktop")
                    break
                # Debug: log IPC events specifically
                if "__DIARY__:" in line:
                    debug_log(f"log reader: IPC event read: {line[:80]}...", "desktop")
                # Confirmation and web chat events are found anywhere in the line: output printed by
                # another daemon thread at the same moment can end up in front of them.
                confirm_at = line.find(CONFIRM_IPC_PREFIX)
                web_chat_at = line.find(WEB_CHAT_EVENT_PREFIX)
                autopilot_at = line.find(AUTOPILOT_EVENT_PREFIX + autopilot_key) if autopilot_key else -1
                if confirm_at >= 0:
                    self._confirm_ipc_signals.line_received.emit(line[confirm_at:], relay)
                elif web_chat_at >= 0 and self.daemon_process is process:
                    self._take_web_chat_announcement(line[web_chat_at:])
                elif autopilot_at >= 0 and self.daemon_process is process:
                    event = parse_event(line[autopilot_at:], autopilot_key)
                    if event is not None:
                        if event["type"] == "stopped":
                            # Acknowledge off the GUI thread, which is waiting before pumping events.
                            self._autopilot_stopped.set()
                        else:
                            self._autopilot_signals.event.emit(event)
                face_state = _face_state_from_line(line)
                # Lines still buffered from a daemon that was stopped or replaced must not wake the
                # face the tray has already put to sleep.
                if face_state is not None and self.is_listening and self.daemon_process is process:
                    from desktop_app.face_widget import get_jarvis_state
                    get_jarvis_state().set_state(face_state)
                self._on_reply_mode_ipc_line(line)
                if _should_emit_as_log(line):
                    _publish_daemon_line(self.log_signals, line, process)
        except Exception as e:
            debug_log(f"log reader error: {e}", "desktop")
            self.log_signals.new_log.emit(f"⚠️ Log reader error: {e}\n")

    def _take_web_chat_announcement(self, line: str) -> None:
        """Keep the web chat identity token a daemon announced: the first one of the run, for our port.

        Anything printed later that looks like an announcement (a tool's output, say) is ignored.
        """
        if getattr(self, "_web_chat_token", None) is not None:
            debug_log("web chat identity: a later announcement was ignored", "desktop")
            return
        token, port = _web_chat_token_from_line(line, self._web_chat_port)
        if token is None:
            debug_log("web chat identity: malformed or for another port, ignored", "desktop")
            return
        self._web_chat_port = port
        self._web_chat_token = token
        debug_log("web chat identity received", "desktop")

    def _on_confirm_ipc_line(self, line: str, relay=None) -> None:
        """Show the confirmation dialog a daemon subprocess asked for (Qt main thread)."""
        if relay is None:
            relay = getattr(self, "_confirm_relay", None)
        if relay is None:
            debug_log("confirmation request ignored: no daemon subprocess", "desktop")
            return
        relay.handle_line(line.rstrip("\r\n"))

    def stop_daemon(
        self,
        show_diary_dialog: bool = True,
    ) -> bool:
        """Stop the Jarvis daemon.

        Args:
            show_diary_dialog: If True (and bundled), shows a dialog with live diary update progress.
        """
        # Timeout must be longer than SHUTDOWN_DIARY_TIMEOUT_SEC (45s) in daemon.py
        # to allow the diary update LLM call to complete before force-killing
        shutdown_wait_timeout_sec = 60
        diary_dialog = None

        debug_log(
            f"stop_daemon called: is_bundled={self.is_bundled}, "
            f"daemon_thread={self.daemon_thread}, "
            f"show_diary_dialog={show_diary_dialog}",
            "desktop",
        )
        # The wait below pumps Qt events, so a second Stop or Quit can arrive while it runs.
        if getattr(self, "_stop_in_progress", False):
            debug_log("stop_daemon ignored: a stop is already in progress", "desktop")
            return False
        self._stop_in_progress = True

        # The daemon being stopped. Slots run by the event pump may clear the attributes meanwhile.
        thread = self.daemon_thread
        proc = self.daemon_process
        try:
            self._daemon_stop_expected = True
            stopped = self._stop_autopilot(proc)
            if stopped:
                self._close_autopilot_overlay()
            self._notifications.reset_downloads()
            self._set_chat_daemon_status("stopping")
            if self.is_bundled and thread:
                # When running in a QThread, use the stop flag for graceful shutdown
                # This ensures the daemon's finally block runs (for diary update)
                self.log_signals.new_log.emit("⏸️ Stopping Jarvis daemon...\n")

                # Show diary update dialog for bundled app
                if show_diary_dialog:
                    diary_dialog = DiaryUpdateDialog()

                    # Set up thread-safe callbacks that emit Qt signals
                    # These callbacks run in the daemon thread, so we use signals
                    def on_token(token: str):
                        diary_dialog.signals.token_received.emit(token)

                    def on_status(status: str):
                        diary_dialog.signals.status_changed.emit(status)

                    def on_chunks(chunks: list):
                        # Use signal for thread-safe cross-thread communication
                        diary_dialog.signals.chunks_received.emit(chunks)

                    def on_complete(success: bool):
                        diary_dialog.signals.completed.emit(success)

                    # Set callbacks in daemon before requesting stop
                    from jarvis.daemon import set_diary_update_callbacks, request_stop
                    set_diary_update_callbacks(
                        on_token=on_token,
                        on_status=on_status,
                        on_chunks=on_chunks,
                        on_complete=on_complete,
                    )

                    # Show dialog (non-modal so we can process events)
                    diary_dialog.show()
                    diary_dialog.raise_()
                    diary_dialog.activateWindow()
                    self.app.processEvents()

                    # Request graceful stop
                    request_stop()

                    # Process events while waiting for thread to finish
                    # Note: We avoid QThread.terminate() as it can corrupt state
                    # If the daemon doesn't stop gracefully, it will be killed on process exit
                    start_time = time.time()
                    warned = False
                    while not thread.isFinished():
                        self.app.processEvents()
                        elapsed = time.time() - start_time
                        if elapsed > shutdown_wait_timeout_sec and not warned:
                            self.log_signals.new_log.emit("⚠️ Daemon taking longer than expected...\n")
                            debug_log("daemon thread not responding to stop request", "desktop")
                            warned = True
                        # Keep waiting up to 3x the timeout before giving up
                        if elapsed > shutdown_wait_timeout_sec * 3:
                            self.log_signals.new_log.emit("⚠️ Giving up waiting for daemon\n")
                            break
                        time.sleep(0.05)

                    # Brief delay to show completion state
                    self.app.processEvents()
                    time.sleep(0.5)

                    # Close dialog
                    diary_dialog.close()

                    # Clear callbacks
                    set_diary_update_callbacks()
                else:
                    # No dialog: the wait runs on a worker so the app stays responsive.
                    from jarvis.daemon import request_stop
                    request_stop()

                    def on_slow():
                        self.log_signals.new_log.emit("⚠️ Daemon taking longer than expected...\n")
                        debug_log("daemon thread not responding to stop request", "desktop")

                    _wait_for_daemon_stop_async(thread, shutdown_wait_timeout_sec, on_slow)

                if not thread.isFinished():
                    # Keep ownership until finished arrives. Starting a second
                    # daemon would share the same stop flag and listener.
                    self._settings_status("stop_failed")
                    return False
                self.daemon_thread = None
            elif proc:
                # For subprocess mode, show diary dialog with IPC-based updates
                # The existing log reader thread emits signals; we use a queue to collect lines
                # and process them in the main loop to avoid cross-thread Qt signal issues
                from desktop_app.diary_dialog import DIARY_IPC_PREFIX
                import queue

                log_queue = queue.Queue()
                ipc_received = False

                # Connect to log signals and put lines into queue for main loop processing
                def queue_log_line(line: str):
                    log_queue.put(line)

                log_connection = self.log_signals.new_log.connect(queue_log_line)

                if show_diary_dialog:
                    diary_dialog = DiaryUpdateDialog()
                    diary_dialog.set_status("Shutting down...")
                    diary_dialog.show()
                    diary_dialog.raise_()
                    diary_dialog.activateWindow()
                    self.app.processEvents()

                # Send signal for graceful shutdown. The daemon runs its
                # final diary update in its shutdown block regardless.
                if sys.platform == "win32":
                    # On Windows, signals don't work reliably with CREATE_NO_WINDOW
                    # Close stdin to trigger graceful shutdown in daemon
                    try:
                        if proc.stdin:
                            proc.stdin.close()
                    except Exception:
                        pass
                    # Also try signal as backup
                    try:
                        proc.send_signal(signal.CTRL_BREAK_EVENT)
                    except Exception:
                        pass
                else:
                    proc.send_signal(signal.SIGINT)

                # Wait for process to terminate while processing queued log lines
                start_time = time.time()
                last_status_update = 0

                while True:
                    # Process Qt events to receive signals from log reader thread
                    self.app.processEvents()
                    elapsed = time.time() - start_time

                    # Process all available log lines from queue
                    lines_processed = 0
                    while True:
                        try:
                            line = log_queue.get_nowait()
                            lines_processed += 1
                            # Process IPC events for diary dialog
                            if diary_dialog and DIARY_IPC_PREFIX in line:
                                debug_log(f"IPC event found: {line[:80]}", "desktop")
                                if diary_dialog.process_log_line(line):
                                    ipc_received = True
                        except queue.Empty:
                            break

                    # Check if process has exited
                    if proc.poll() is not None:
                        # Process exited - drain remaining queue items
                        self.app.processEvents()
                        time.sleep(0.1)  # Brief wait for any final signals
                        self.app.processEvents()
                        while True:
                            try:
                                line = log_queue.get_nowait()
                                if diary_dialog and DIARY_IPC_PREFIX in line:
                                    if diary_dialog.process_log_line(line):
                                        ipc_received = True
                            except queue.Empty:
                                break
                        break

                    # Update status periodically if no IPC events received
                    if diary_dialog and not ipc_received and int(elapsed) > last_status_update:
                        last_status_update = int(elapsed)
                        if elapsed < 10:
                            diary_dialog.set_status("Saving diary...")
                        elif elapsed < 30:
                            diary_dialog.set_status("Still saving... (AI is thinking)")
                        else:
                            diary_dialog.set_status(f"Taking longer than expected ({int(elapsed)}s)...")

                    # Check timeout
                    if elapsed > shutdown_wait_timeout_sec:
                        debug_log("subprocess shutdown timeout - killing process", "desktop")
                        proc.kill()
                        proc.wait()
                        break

                    time.sleep(0.02)

                # Disconnect queue handler
                try:
                    self.log_signals.new_log.disconnect(queue_log_line)
                except Exception:
                    pass

                # Close diary dialog
                if diary_dialog:
                    # If no IPC events received (older daemon?), mark complete manually
                    if not ipc_received:
                        diary_dialog.mark_completed(True)
                    self.app.processEvents()
                    time.sleep(0.5)
                    diary_dialog.close()

                _forget_daemon(self.daemon_process.pid)
                self.daemon_process = None

            if not stopped:
                self._close_autopilot_overlay()
            self._daemon_stop_expected = False
            self.is_listening = False
            self._show_listening_state(False)
            self.update_icon()
            self._set_chat_daemon_status("stopped")
            # Reset face to asleep so it doesn't look ready while daemon is down
            self._set_face_asleep()
            self._show_configured_reply_mode()

            self.log_signals.new_log.emit("⏸️ Jarvis daemon stopped\n")
            debug_log("daemon stopped from desktop app", "desktop")
            return True

        except Exception as e:
            self._daemon_stop_expected = False
            self._settings_status("stop_failed")
            debug_log(f"failed to stop daemon: {e}", "desktop")
            self.log_signals.new_log.emit(f"❌ Failed to stop: {str(e)}\n")
            return False
        finally:
            self._stop_in_progress = False
            # Ensure dialog is closed
            if diary_dialog:
                diary_dialog.close()
            # A Quit clicked during the wait runs now that the daemon is dealt with.
            skip_diary = getattr(self, "_quit_after_stop", None)
            if skip_diary is not None:
                self._quit_after_stop = None
                QTimer.singleShot(0, lambda: self.quit_app(skip_diary=skip_diary))

    def check_daemon_status(self) -> None:
        """Check if the daemon process/thread is still running.

        ``stop_daemon`` pumps Qt events while it waits, so this poll can run inside it. A stop the
        user asked for is left to ``stop_daemon``: it is never reported as an unexpected exit.
        """
        if getattr(self, "_daemon_stop_expected", False):
            return
        if self.is_bundled and self.daemon_thread:
            # Check if QThread is still running
            if self.daemon_thread.isFinished() and self.is_listening:
                # Thread has terminated
                self._on_daemon_finished()
        elif self.daemon_process:
            # Check if process is still alive
            poll = self.daemon_process.poll()
            if poll is not None:
                # Process has terminated
                _forget_daemon(self.daemon_process.pid)
                self.daemon_process = None
                self._close_autopilot_overlay()
                if self.is_listening:
                    self._notifications.reset_downloads()
                    self.is_listening = False
                    self._show_listening_state(False)
                    self.update_icon()
                    self._set_chat_daemon_status("crashed")
                    # Reset face to asleep so it doesn't look ready while daemon is down
                    self._set_face_asleep()
                    self._show_configured_reply_mode()

                    self.log_signals.new_log.emit("⚠️ Jarvis daemon exited unexpectedly\n")
                    self._notifications.problem("daemon_exited")
                    debug_log("daemon process ended unexpectedly", "desktop")

    def quit_app(self, skip_diary: bool = False) -> None:
        """Quit the desktop app.

        Args:
            skip_diary: If True, skips the diary dialog during shutdown.
                       Used when quitting for an update to allow faster exit.
        """
        self._quit_requested = True
        if getattr(self, "_stop_in_progress", False):
            # Quitting now would cut the running stop short; it quits when it has finished.
            debug_log("quit deferred until the daemon has stopped", "desktop")
            self._quit_after_stop = skip_diary
            return

        # Stop daemon if running
        if self.is_listening:
            self.stop_daemon(show_diary_dialog=not skip_diary)

        debug_log("desktop app shutting down", "desktop")
        self.tray_icon.hide()
        self.app.quit()

    def run(self) -> int:
        """Run the application event loop."""
        return self.app.exec()


def _load_provider_flags() -> tuple[object, bool, bool]:
    """Load provider settings and compute ``(ollama_needed, chat_on_ollama)``."""
    try:
        from jarvis.config import load_settings
        cfg = load_settings()
        ollama_needed, chat_on_ollama = _ollama_runtime_flags(cfg)
        return cfg, ollama_needed, chat_on_ollama
    except Exception:
        return None, True, True


def _ollama_runtime_flags(cfg) -> tuple[bool, bool]:
    """Decide how much of the Ollama startup flow applies given the active
    providers.

    Returns ``(ollama_needed, chat_on_ollama)``:
    - ``ollama_needed`` — the local Ollama server must be up because chat
      and/or embeddings run on it. False only for a pure OpenAI-compatible
      setup (both chat and embeddings remote), where there is nothing local
      to start or verify.
    - ``chat_on_ollama`` — the chat model is an Ollama model, so the
      chat-model verification / unsupported-model checks apply. False when
      chat runs on an OpenAI-compatible server (its model name is not in the
      Ollama catalogue and would be wrongly flagged as unsupported).
    """
    llm_provider = getattr(cfg, "llm_provider", "ollama") or "ollama"
    embed_provider = getattr(cfg, "embedding_provider", "") or llm_provider
    ollama_needed = not (
        llm_provider == "openai_compatible" and embed_provider == "openai_compatible"
    )
    chat_on_ollama = llm_provider != "openai_compatible"
    return ollama_needed, chat_on_ollama


def _check_openai_compat_reachable(cfg, timeout_sec: float = 4.0) -> bool:
    """True when the configured OpenAI-compatible server answers its model
    listing. Used at startup to warn the user early if their local server
    isn't running, since (unlike Ollama) Jarvis cannot start it for them."""
    try:
        from jarvis.llm import get_llm_backend
        return bool(get_llm_backend(cfg).list_models(timeout_sec=timeout_sec))
    except Exception:
        return False


def _build_unreachable_message(cfg, offer_wizard: bool = True) -> str:
    """Build the message text for the unreachable server dialog,
    without Qt dependencies so tests can verify it directly."""
    base = (getattr(cfg, "llm_base_url", "") or "").strip() or "your configured server"
    remedy = (
        "You can open the Setup Wizard to change your server, or close and adjust Settings later"
        if offer_wizard else "You can close this and adjust Settings"
    )
    return (
        f"Jarvis couldn't reach a ready LLM server at {base}.\n\n"
        "Make sure your local server (for example LM Studio, Ollama, llama.cpp, "
        "vLLM) is running with a model loaded, and Jarvis will connect "
        "automatically.\n\n"
        f"{remedy} via the tray menu \u2192 Settings \u2192 AI Models."
    )


def _show_openai_unreachable_dialog(cfg, splash: QWidget, setup: Optional[_LaunchSetup] = None) -> None:
    """Suspend the startup splash while the warning or setup wizard is open."""
    from PyQt6.QtWidgets import QMessageBox

    setup = setup or _LaunchSetup()
    offer_wizard = not setup.opened
    dialog = QMessageBox()
    dialog.setWindowTitle("Jarvis")
    dialog.setText(_build_unreachable_message(cfg, offer_wizard))
    dialog.setIcon(QMessageBox.Icon.Warning)
    open_wizard_btn = (dialog.addButton("Open Setup Wizard", QMessageBox.ButtonRole.ActionRole)
                       if offer_wizard else None)
    dialog.addButton("Close", QMessageBox.ButtonRole.RejectRole)
    splash_was_visible = splash.isVisible()
    splash.hide()
    QApplication.processEvents()
    debug_log("startup splash hidden for server recovery dialog", "startup")
    try:
        dialog.exec()
        if open_wizard_btn is not None and dialog.clickedButton() == open_wizard_btn:
            setup.run()
    finally:
        splash.setVisible(splash_was_visible)


def _warn_if_unsupported_model(splash: QWidget, setup: Optional[_LaunchSetup] = None) -> bool:
    """Warn about a chat model the app does not offer, then let start-up continue.

    The splash is hidden while the warning and any setup wizard opened from it
    are up. Start-up continues whether the wizard is accepted or cancelled: the
    warning is advice, and the configured model still runs. Returns True when
    the warning was shown.
    """
    unsupported_model = check_model_support()
    if not unsupported_model:
        return False
    splash_was_visible = splash.isVisible()
    splash.hide()
    QApplication.processEvents()
    print(f"⚠️ Unsupported model detected: {unsupported_model}", flush=True)
    try:
        if show_unsupported_model_dialog(unsupported_model):
            print("🔧 Opening setup wizard to change model...", flush=True)
            if not (setup or _LaunchSetup()).run():
                print("   ↩️ Setup wizard cancelled, continuing with the configured model", flush=True)
                debug_log("unsupported-model wizard cancelled; start-up continues", "startup")
    finally:
        splash.setVisible(splash_was_visible)
    return True


def _run_setup_wizard() -> Optional[bool]:
    """Create and show the SetupWizard modally.

    Returns True if accepted, False if the person left it, and None if it could not be opened.
    """
    try:
        from desktop_app.setup_wizard import SetupWizard
        wizard = SetupWizard()
        wizard.show()
        wizard.raise_()
        wizard.activateWindow()
        return wizard.exec() == wizard.DialogCode.Accepted
    except Exception as e:
        print(f"  ❌ Failed to create setup wizard: {e}", flush=True)
        debug_log(f"setup wizard could not be opened ({type(e).__name__})", "startup")
        return None


def _mark_new_install() -> None:
    """Remember a first launch, so setup is offered even on a computer that is already ready.

    A new install has neither a settings file nor a memory database. Call before anything
    creates either. A file that cannot be examined counts as existing.
    """
    try:
        from jarvis.config import _config_path, get_default_config, update_config_values
        for path in (_config_path(), Path(get_default_config()["db_path"]).expanduser()):
            try:
                path.stat()
                return
            except FileNotFoundError:
                continue
        if update_config_values({"first_setup_pending": True}):
            debug_log("new install: first-time setup is pending", "startup")
        else:
            debug_log("new install, but first-time setup could not be recorded as pending", "startup")
    except Exception as exc:
        debug_log(f"new install check skipped ({type(exc).__name__})", "startup")


def _setup_needed(force_server_check: bool = False) -> bool:
    """Whether a technical requirement is missing, asked without blocking the GUI thread."""
    from PyQt6.QtCore import QEventLoop
    needed = [True]
    worker = SetupCheckWorker(force_server_check)
    worker.check_done.connect(lambda result: needed.__setitem__(0, result))
    # Connect both slots before starting, or a quick answer could be missed and never end the loop.
    loop = QEventLoop()
    worker.check_done.connect(loop.quit)
    worker.start()
    loop.exec()
    return needed[0]


class _LaunchSetup:
    """The setup wizard during one launch, which opens it at most once."""

    def __init__(self):
        self.opened = False

    def run(self) -> Optional[bool]:
        """Open the wizard, returning what ``_run_setup_wizard`` does."""
        self.opened = True
        return _run_setup_wizard()

    def run_required(self, force_server_check: bool = False) -> bool:
        """Open the wizard because something Jarvis needs is missing. False means do not start.

        Leaving first-time setup is not leaving Jarvis once everything it needs is there.
        """
        result = self.run()
        if result:
            return True
        from desktop_app.setup_wizard import finish_first_setup, first_setup_pending
        if not first_setup_pending() or _setup_needed(force_server_check):
            return False
        if result is False:
            finish_first_setup()
        debug_log("first-time setup left with everything needed in place", "startup")
        return True


def _smoke_test_main() -> int:
    """Smoke-test entry point for CI: verify Qt + daemon initialise without crashing.

    Creates a minimal QApplication, runs the daemon init, and exits.
    Returns 0 on success, 1 on failure.
    """
    import multiprocessing
    multiprocessing.freeze_support()

    # Ensure stdout/stderr use UTF-8.  PyInstaller GUI-subsystem executables
    # (console=False) can attach an ANSI-code-page stdout (Windows) or even
    # None when there is no console at all; the daemon prints emoji
    # (✅, ✓, 🧠…), so a non-UTF-8 stream raises UnicodeEncodeError (or
    # AttributeError when stdout is None) and the smoke test exits 1 before
    # ever reaching the daemon.  Wrap in UTF-8 when a binary buffer is
    # available and fall back to a sink so prints can never crash the test.
    # Only wrap the real console streams: pytest swaps in its own capture
    # objects that must not be re-wrapped (wrapping them detaches and
    # closes their buffers, corrupting output capture for the process).
    try:
        import io
        for _stream_name in ("stdout", "stderr"):
            _stream = getattr(sys, _stream_name)
            _real = getattr(sys, "__" + _stream_name, None)
            if _stream is None:
                setattr(sys, _stream_name, io.StringIO())
            elif (getattr(sys, "frozen", False) or sys.platform == "win32") \
                    and (getattr(sys, "frozen", False) or _stream is _real) \
                    and hasattr(_stream, "buffer") and hasattr(_stream.buffer, "write"):
                setattr(sys, _stream_name, io.TextIOWrapper(
                    _stream.buffer, encoding="utf-8", errors="replace"))
    except Exception:
        pass

    # The smoke test never renders UI, so force Qt's offscreen platform on
    # Linux regardless of whether xvfb supplies a $DISPLAY.  This keeps the
    # CI gate focused on "does the bundle start / do imports resolve" instead
    # of depending on the xcb platform plugin and its X11 system libraries.
    if sys.platform == 'linux':
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

    try:
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
    except Exception as exc:
        print(f"❌ Qt initialisation failed: {exc}", flush=True)
        traceback.print_exc()
        return 1

    print("✅ Qt initialised successfully", flush=True)

    try:
        # Import inside the try so a missing/broken bundled dependency
        # (e.g. a faster_whisper / ctranslate2 native lib) surfaces as a
        # clean "Daemon initialisation failed" instead of an uncaught
        # traceback with a mysterious exit code 1.
        from jarvis.daemon import main as daemon_main
        daemon_main(smoke_test=True)
    except Exception as exc:
        print(f"❌ Daemon initialisation failed: {exc}", flush=True)
        traceback.print_exc()
        return 1

    print("SMOKE_TEST_PASSED", flush=True)
    return 0


class SetupCheckWorker(KeepAliveWorker):
    """Worker thread to check setup status without blocking the UI.

    Inherits ``KeepAliveWorker`` so dropping the local reference after the
    check completes can never destroy a running QThread ("Fatal Python
    error: Aborted" — #584/#575/#576). The completion signal is named
    ``check_done`` so it does not shadow QThread's built-in ``finished``.
    """

    check_done = pyqtSignal(bool)  # Emits True if setup wizard needed

    def __init__(self, force_server_check: bool = False):
        super().__init__()
        self.force_server_check = force_server_check

    def run(self):
        try:
            # Lazy import: app.py keeps setup_wizard loading deferred past
            # crash-logging setup, so resolve it from the worker thread.
            from desktop_app.setup_wizard import should_show_setup_wizard
            result = (should_show_setup_wizard(force_server_check=True) if self.force_server_check
                      else should_show_setup_wizard())
            self.check_done.emit(result)
        except Exception as e:
            print(f"  ❌ Setup check failed: {e}", flush=True)
            # On error, show wizard to let user fix issues
            self.check_done.emit(True)


class _LLMReachWorker(KeepAliveWorker):
    """Worker thread that probes the configured OpenAI-compatible server.

    Emits via ``check_done`` — never by shadowing QThread's built-in
    ``finished`` (the keep-alive registry relies on ``finished`` to know
    when releasing the worker is safe).
    """

    check_done = pyqtSignal(bool)

    def __init__(self, provider_cfg):
        super().__init__()
        self.provider_cfg = provider_cfg

    def run(self):
        self.check_done.emit(_check_openai_compat_reachable(self.provider_cfg))


class ServerCheckWorker(KeepAliveWorker):
    """Worker thread to check Ollama server status without blocking the UI."""

    # Named check_done so it does not shadow QThread's built-in finished.
    check_done = pyqtSignal(bool, object)  # Emits (is_running, version)

    def run(self):
        try:
            # Lazy import: resolves the Ollama helpers from the worker thread.
            from desktop_app.setup_wizard import check_ollama_server
            running, ver = check_ollama_server()
            self.check_done.emit(running, ver)
        except Exception as e:
            print(f"  ❌ Server check failed: {e}", flush=True)
            self.check_done.emit(False, None)


class OllamaWaitWorker(KeepAliveWorker):
    """Worker thread that polls Ollama until it answers or the timeout expires."""

    progress = pyqtSignal(int)
    check_done = pyqtSignal(bool, object)

    def __init__(self, max_wait: float = 15.0, wait_interval: float = 0.5):
        super().__init__()
        self.max_wait = max_wait
        self.wait_interval = wait_interval

    def run(self):
        import time
        from desktop_app.setup_wizard import check_ollama_server

        started = time.monotonic()
        running, ver = False, None
        while not running and (left := self.max_wait - (time.monotonic() - started)) > 0:
            time.sleep(min(self.wait_interval, left))
            # A server that accepts connections without answering must not outlast the deadline.
            left = self.max_wait - (time.monotonic() - started)
            try:
                running, ver = check_ollama_server(timeout=min(5.0, max(0.5, left)))
            except Exception:
                running, ver = False, None
            if not running:
                self.progress.emit(int(time.monotonic() - started))
        self.check_done.emit(running, ver)


class ModelCheckWorker(KeepAliveWorker):
    """Worker thread that reads required and installed Ollama models off the GUI thread."""

    check_done = pyqtSignal(list, list)

    def run(self):
        from desktop_app.setup_wizard import (
            check_installed_models,
            get_required_models,
            resolve_ollama_path,
        )
        required, installed = [], []
        try:
            required = get_required_models()
            installed = check_installed_models(resolve_ollama_path())
        except Exception as e:
            # Startup waits for this signal, so a failed check must still answer.
            debug_log(f"model check failed: {type(e).__name__}", "desktop")
            required = []
        self.check_done.emit(required, installed)


class _DaemonStopWorker(KeepAliveWorker):
    """Worker thread that waits for the bundled daemon's thread to end after a stop request."""

    slow = pyqtSignal()
    check_done = pyqtSignal()

    def __init__(self, thread, timeout_sec: int):
        super().__init__()
        self._thread = thread
        self._timeout_ms = timeout_sec * 1000

    def run(self):
        try:
            # Never QThread.terminate(): it can corrupt state. Three times the timeout in all.
            if not self._thread.wait(self._timeout_ms):
                self.slow.emit()
                self._thread.wait(self._timeout_ms * 2)
        except Exception as exc:
            debug_log(f"waiting for the daemon failed: {type(exc).__name__}", "desktop")
        finally:
            # The stop waits for this signal, so it is sent whatever happened.
            self.check_done.emit()


def _wait_for_daemon_stop_async(thread, timeout_sec: int, on_slow) -> None:
    """Run ``_DaemonStopWorker`` while keeping the Qt event loop responsive."""
    from PyQt6.QtCore import QEventLoop

    worker = _DaemonStopWorker(thread, timeout_sec)
    loop = QEventLoop()
    worker.slow.connect(on_slow)
    worker.check_done.connect(loop.quit)
    worker.start()
    loop.exec()
    # A loop refuses to run while Qt is exiting; callers still need the daemon to have ended.
    worker.wait()


def _check_ollama_server_async() -> tuple[bool, object]:
    """Run ``ServerCheckWorker`` while keeping the Qt event loop responsive."""
    from PyQt6.QtCore import QEventLoop

    result = [False, None]
    worker = ServerCheckWorker()
    worker.check_done.connect(lambda running, ver: result.__setitem__(slice(None), [running, ver]))
    loop = QEventLoop()
    worker.check_done.connect(loop.quit)
    worker.start()
    loop.exec()
    return result[0], result[1]


def _wait_for_ollama_async(splash, max_wait: float = 15.0, wait_interval: float = 0.5) -> tuple[bool, object]:
    """Wait for Ollama off the GUI thread so the splash keeps animating."""
    from PyQt6.QtCore import QEventLoop

    result = [False, None]
    worker = OllamaWaitWorker(max_wait=max_wait, wait_interval=wait_interval)
    worker.progress.connect(lambda secs: splash.set_status(f"Waiting for Ollama to start... ({secs}s)"))
    worker.check_done.connect(lambda running, ver: result.__setitem__(slice(None), [running, ver]))
    loop = QEventLoop()
    worker.check_done.connect(loop.quit)
    worker.start()
    loop.exec()
    return result[0], result[1]


def _check_models_async() -> tuple[list, list]:
    """Run ``ModelCheckWorker`` while keeping the Qt event loop responsive."""
    from PyQt6.QtCore import QEventLoop

    result = [[], []]
    worker = ModelCheckWorker()
    worker.check_done.connect(lambda req, inst: result.__setitem__(slice(None), [req, inst]))
    loop = QEventLoop()
    worker.check_done.connect(loop.quit)
    worker.start()
    loop.exec()
    return result[0], result[1]


def main() -> int:
    """Main entry point for the desktop app."""
    if sys.argv[1:] == ["--check-bundle"]:
        from desktop_app.bundle_check import run
        return run(Path.cwd() / "bundle-check.log")

    # Smoke-test fast path: runs before any UI, crash logging, or setup checks.
    if "--smoke-test" in set(sys.argv[1:]):
        return _smoke_test_main()

    # Fix Windows console encoding for Unicode/emoji characters
    # Only for non-frozen apps - frozen apps redirect stdout to crash log
    # Only wrap the real console streams (sys.__stdout__/sys.__stderr__):
    # test harnesses replace sys.stdout with capture objects whose buffers
    # must not be detached.
    if sys.platform == 'win32' and not getattr(sys, 'frozen', False):
        try:
            import io
            if (sys.stdout is sys.__stdout__ and hasattr(sys.stdout, 'buffer')
                    and hasattr(sys.stdout.buffer, 'write')):
                sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
            if (sys.stderr is sys.__stderr__ and hasattr(sys.stderr, 'buffer')
                    and hasattr(sys.stderr.buffer, 'write')):
                sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
        except Exception:
            pass

    # Required for PyInstaller: must be called before any multiprocessing
    # Without this, bundled apps can spawn infinite copies of themselves
    import multiprocessing
    multiprocessing.freeze_support()

    # Single-instance check
    # This prevents multiple tray icons and log windows from spawning
    if not acquire_single_instance_lock():
        print("⚠️ Another instance of Jarvis Desktop is already running.", flush=True)

        # Create a minimal QApplication for the dialog
        from PyQt6.QtWidgets import QApplication
        temp_app = QApplication.instance()
        created_temp_app = temp_app is None
        if created_temp_app:
            temp_app = QApplication(sys.argv)

        if show_instance_conflict_dialog():
            # User wants to kill the existing instance
            existing_pid = get_existing_instance_pid()
            if existing_pid:
                print(f"🔄 Closing existing instance (PID {existing_pid})...", flush=True)
                if kill_existing_instance(existing_pid):
                    if _retry_acquire_lock():
                        print("✅ Lock acquired, starting new instance...", flush=True)
                        # Clean up temp app - we'll create the real one below
                        if created_temp_app:
                            temp_app.quit()
                            del temp_app
                    else:
                        print("❌ Failed to acquire lock after killing existing instance.", flush=True)
                        _show_instance_takeover_failed_dialog(
                            "Jarvis closed the previous instance, but could not start because "
                            "the lock file is still in use. Please try again in a moment."
                        )
                        return 1
                else:
                    print("❌ Failed to close existing instance.", flush=True)
                    _show_instance_takeover_failed_dialog(
                        "Jarvis could not close the existing instance. "
                        "Please close it from Task Manager and try again."
                    )
                    return 1
            else:
                print("❌ Could not find existing instance PID.", flush=True)
                _show_instance_takeover_failed_dialog(
                    "Another instance of Jarvis is running, but Jarvis could not find it "
                    "to close it. Please close it and try again."
                )
                return 1
        else:
            # User chose to exit
            print("👋 Exiting.", flush=True)
            return 0

    # Before anything can create the settings file or the memory database.
    _mark_new_install()

    # Check for previous crash BEFORE setting up new crash logging
    # This way we can read the old crash log before it's overwritten
    previous_crash = check_previous_crash()

    # Set up crash logging for bundled apps
    crash_log_file = setup_crash_logging()

    # Mark that this session has started (for crash detection on next launch)
    mark_session_started()

    # Register clean exit handler
    atexit.register(mark_session_clean_exit)

    # Set up signal handlers for clean shutdown
    import signal
    tray_instance = None

    def signal_handler(signum, frame):
        """Handle termination signals."""
        print(f"Received signal {signum}, shutting down...", flush=True)
        if tray_instance:
            tray_instance.cleanup_on_exit()
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    startup_logs = StartupLogCapture()
    startup_logs.start()
    try:
        print("🚀 Starting Jarvis Desktop App...", flush=True)
        print(f"  🐍 Python executable: {sys.executable}", flush=True)
        print(f"  📂 Working directory: {os.getcwd()}", flush=True)
        print(f"  📄 App module: {__file__}", flush=True)
        print(flush=True)
        print("Creating QApplication...", flush=True)
        from PyQt6.QtWidgets import QApplication
        from PyQt6.QtCore import QTimer
        print("QApplication imported successfully", flush=True)

        # Create QApplication first (needed for wizard and splash)
        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)

        apply_application_theme(app)
        if not confirm_launch_location():
            print("🚪 Quitting so Jarvis can be moved into Applications", flush=True)
            return 0

        # Show crash report dialog if previous session crashed
        if previous_crash:
            print("⚠️ Previous session crashed, showing crash report dialog...", flush=True)
            show_crash_report_dialog(previous_crash)

        from desktop_app.updater import reconcile_pending_update
        pending_update_error = reconcile_pending_update()
        if pending_update_error:
            print(f"⚠️ Last update did not finish: {pending_update_error}", flush=True)
            from desktop_app.update_dialog import show_update_failed_dialog
            show_update_failed_dialog(pending_update_error)

        # Show splash screen during startup
        from desktop_app.splash_screen import SplashScreen
        splash = SplashScreen()
        splash.show()
        splash.set_status("Initializing...")
        app.processEvents()

        # Check if setup wizard is needed
        splash.set_status("Checking setup status...")
        print("Checking Ollama setup status...", flush=True)
        print("  Loading setup wizard module...", flush=True)
        try:
            from desktop_app.setup_wizard import (
                check_ollama_server, check_ollama_cli,
                get_required_models, check_installed_models,
                resolve_ollama_path,
            )
            print("  Setup wizard module loaded successfully", flush=True)
        except Exception as e:
            print(f"  ❌ Failed to load setup wizard: {e}", flush=True)
            traceback.print_exc()
            raise

        from PyQt6.QtCore import QEventLoop

        setup = _LaunchSetup()

        # The check runs off the GUI thread to keep the splash animation alive.
        if _setup_needed():
            splash.hide()
            app.processEvents()
            print("🔧 Setup required - launching setup wizard...", flush=True)
            if not setup.run_required(force_server_check=True):
                print("Setup wizard cancelled - exiting", flush=True)
                return 0
            print("✅ Setup wizard completed successfully", flush=True)
            splash.show()
            splash.set_status("Setup complete!")
            app.processEvents()
        else:
            print("✅ Ollama setup looks good", flush=True)

        # Local-runtime readiness. A pure OpenAI-compatible setup needs no
        # local Ollama server to start or models to pull, so skip the whole
        # block. When chat runs on Ollama we verify the chat model; when only
        # embeddings run on Ollama we just make sure the server is up.
        _provider_cfg, _ollama_needed, _chat_on_ollama = _load_provider_flags()

        if not _ollama_needed:
            print("🔌 OpenAI-compatible provider configured: skipping Ollama startup checks", flush=True)

            # We can't start a third-party server the way we start Ollama, so
            # check it is reachable and warn early if it isn't — otherwise the
            # user only finds out when their first request silently fails.
            splash.set_status("Checking your LLM server...")
            app.processEvents()

            _reach = [True]
            _reach_worker = _LLMReachWorker(_provider_cfg)
            _reach_worker.check_done.connect(lambda ok: _reach.__setitem__(0, ok))
            _reach_loop = QEventLoop()
            _reach_worker.check_done.connect(_reach_loop.quit)
            _reach_worker.start()
            _reach_loop.exec()

            if not _reach[0]:
                print("⚠️ LLM server not reachable at startup", flush=True)
                _show_openai_unreachable_dialog(_provider_cfg, splash, setup)
                _provider_cfg, _ollama_needed, _chat_on_ollama = _load_provider_flags()

        # Default ownership: not started by us. Re-assigned below if Jarvis
        # launches its own Ollama server process.
        ollama_runtime_ownership = OllamaRuntimeOwnership()

        if _ollama_needed:
            # Even if setup was completed before, verify Ollama server is actually running
            # This handles the case where user reinstalls or Ollama service isn't auto-started
            splash.set_status("Checking Ollama server...")
            app.processEvents()

            # Run server check in background thread to keep splash animation alive
            is_running, version = _check_ollama_server_async()

            if not is_running:
                print("⚠️ Ollama server not running, attempting to start...", flush=True)
                splash.set_status("Starting Ollama server...")
                app.processEvents()

                # Get ollama path
                cli_installed, ollama_path = check_ollama_cli()
                if not cli_installed:
                    ollama_path = "ollama"
                    print(f"  ⚠️ Ollama CLI not found in standard paths, trying '{ollama_path}' from PATH", flush=True)
                else:
                    print(f"  📍 Found Ollama at: {ollama_path}", flush=True)

                # Try to start Ollama server
                ollama_process = None
                ollama_launch_method = ""
                try:
                    if sys.platform == "darwin":
                        # On macOS, try to open the Ollama app first
                        try:
                            print("  🍎 Trying to open Ollama.app...", flush=True)
                            ollama_process = subprocess.Popen(
                                ["open", "-a", "Ollama"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL
                            )
                            ollama_launch_method = "macos_app"
                        except Exception as e:
                            # Fall back to running serve command
                            print(f"  ⚠️ Ollama.app not found ({e}), trying serve command...", flush=True)
                            ollama_process = subprocess.Popen(
                                [ollama_path, "serve"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                start_new_session=True
                            )
                            ollama_launch_method = "serve"
                    elif sys.platform == "win32":
                        # On Windows, hide the console window
                        print(f"  🪟 Starting Ollama server: {ollama_path} serve", flush=True)
                        ollama_process = subprocess.Popen(
                            [ollama_path, "serve"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            **_hidden_server_popen_kwargs(),
                        )
                        ollama_launch_method = "serve"
                    else:
                        # On Linux and other platforms
                        print(f"  🐧 Starting Ollama server: {ollama_path} serve", flush=True)
                        ollama_process = subprocess.Popen(
                            [ollama_path, "serve"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True
                        )
                        ollama_launch_method = "serve"

                    ollama_runtime_ownership = OllamaRuntimeOwnership(
                        started_by_jarvis=True,
                        launch_method=ollama_launch_method,
                        process=ollama_process,
                    )
                    debug_log(
                        f"Ollama runtime launched by desktop app via {ollama_launch_method}",
                        "desktop",
                    )

                    # Verify the process started
                    if (
                        ollama_process
                        and ollama_launch_method != "macos_app"
                        and ollama_process.poll() is not None
                    ):
                        print(f"  ❌ Ollama process exited immediately with code {ollama_process.returncode}", flush=True)
                    elif ollama_launch_method == "macos_app":
                        print("  ✅ Ollama.app launch requested", flush=True)
                    else:
                        print(f"  ✅ Ollama process started (PID: {ollama_process.pid if ollama_process else 'unknown'})", flush=True)

                    # Wait for Ollama to start (up to 15 seconds) off the GUI thread
                    splash.set_status("Waiting for Ollama to start...")
                    app.processEvents()

                    is_running, version = _wait_for_ollama_async(splash, max_wait=15.0, wait_interval=0.5)
                    if is_running:
                        print(f"✅ Ollama server started (version {version})", flush=True)
                    elif setup.opened:
                        print("⚠️ Ollama server failed to start; setup has already run, continuing", flush=True)
                        debug_log("server still down after setup: not opening it again", "startup")
                    else:
                        print("⚠️ Ollama server failed to start within timeout", flush=True)
                        splash.hide()
                        app.processEvents()
                        if not setup.run_required(force_server_check=True):
                            print("Setup wizard cancelled - exiting", flush=True)
                            return 0
                        _provider_cfg, _ollama_needed, _chat_on_ollama = _load_provider_flags()
                        if not _ollama_needed:
                            print("🔌 OpenAI-compatible provider configured: skipping Ollama check", flush=True)
                            splash.show()
                            splash.set_status("Provider configured!")
                            app.processEvents()
                        else:
                            # Re-check after the wizard in case the user fixed
                            # the issue (e.g. started Ollama manually).
                            is_running, version = _check_ollama_server_async()
                            if not is_running:
                                print("⚠️ Server still unreachable after setup wizard", flush=True)
                                return 0
                            print(f"✅ Ollama server is running (version {version})", flush=True)
                            splash.show()
                            splash.set_status("Ollama configured!")
                            app.processEvents()
                except Exception as e:
                    print(f"⚠️ Failed to start Ollama: {e}", flush=True)
                    # Continue anyway - user may start Ollama manually
            else:
                print(f"✅ Ollama server is running (version {version})", flush=True)

        if _ollama_needed:
            # Verify the required Ollama models are present. get_required_models()
            # is provider-aware: it lists only models that actually run on Ollama
            # (chat + judge when chat is local; the embed model when embeddings
            # are local), so this covers the chat-on-Ollama path and the advanced
            # "remote chat + local embeddings" split alike.
            splash.set_status("Verifying required models...")
            app.processEvents()

            required_models, installed_models = _check_models_async()

            # Normalize model names for comparison (remove :latest suffix)
            def normalize_model(name: str) -> str:
                return name.split(":")[0] if ":" in name and name.endswith(":latest") else name

            installed_normalized = {normalize_model(m) for m in installed_models}
            missing_models = [
                m for m in required_models
                if normalize_model(m) not in installed_normalized and m not in installed_models
            ]

            if missing_models and _chat_on_ollama and setup.opened:
                print(f"⚠️ Missing required models: {missing_models}", flush=True)
                print("   ↩️ Setup has already run; install them from Help > Setup Wizard", flush=True)
                debug_log("models still missing after setup: not opening it again", "startup")
            elif missing_models and _chat_on_ollama:
                splash.hide()
                app.processEvents()
                print(f"⚠️ Missing required models: {missing_models}", flush=True)
                print("🔧 Opening setup wizard to install missing models...", flush=True)
                if not setup.run_required(force_server_check=True):
                    print("Setup wizard cancelled - exiting", flush=True)
                    return 0
                _provider_cfg, _ollama_needed, _chat_on_ollama = _load_provider_flags()
                print("✅ Model installation complete" if _chat_on_ollama else "🔌 Provider setup complete", flush=True)
                splash.show()
                splash.set_status("Models installed!" if _chat_on_ollama else "Provider configured!")
                app.processEvents()
            elif missing_models:
                # Only embeddings run on Ollama (chat is remote), so the
                # chat-model wizard does not apply. The embedding model is a
                # fixed name; surface a clear, non-blocking instruction rather
                # than silently degrading — memory search falls back to keyword
                # matching until the model is pulled.
                pull_cmd = "; ".join(f"ollama pull {m}" for m in missing_models)
                print(
                    f"⚠️ Ollama embedding model(s) not installed: {missing_models}. "
                    f"Memory search will use keyword matching until you run: {pull_cmd}",
                    flush=True,
                )
            else:
                print("✅ All required models are installed", flush=True)

        # VRAM check: warn if the configured chat model exceeds available GPU memory.
        # Runs on Windows (DXGI) and any platform with nvidia-smi.
        if _chat_on_ollama:
            try:
                from jarvis.utils.vram import detect_total_vram_mb, format_vram_warning
                _vram_mb = detect_total_vram_mb()
                if _vram_mb is not None:
                    _chat_model = getattr(_provider_cfg, "llm_chat_model", "") if _provider_cfg else ""
                    if not _chat_model:
                        _chat_model = getattr(_provider_cfg, "ollama_chat_model", "gemma4:e2b")
                    _warn = format_vram_warning(_vram_mb, _chat_model)
                    if _warn:
                        print(f"  {_warn}", flush=True)
                        splash.set_status("Low VRAM detected: consider a smaller model")
                        app.processEvents()
            except Exception as exc:
                debug_log(f"Startup VRAM check failed: {exc}", "vram")

        # A wizard already shown this launch is where the model was just chosen.
        if _chat_on_ollama and not setup.opened:
            # Check if the user is on an unsupported chat model. Only meaningful
            # on the Ollama path — an OpenAI-compatible model name is not in the
            # Ollama catalogue and must not be flagged here.
            splash.set_status("Checking model compatibility...")
            if _warn_if_unsupported_model(splash, setup):
                splash.set_status("Model check complete!")
                app.processEvents()

        from desktop_app.setup_wizard import finish_first_setup, first_setup_pending
        if not setup.opened and first_setup_pending():
            # Everything Jarvis needs is here, so leaving this starts Jarvis as usual.
            splash.hide()
            app.processEvents()
            print("👋 Opening first-time setup...", flush=True)
            if setup.run() is False:
                finish_first_setup()
                print("   ↩️ Setup left; it stays available under Help > Setup Wizard", flush=True)
            splash.show()
            app.processEvents()

        splash.set_status("Loading Jarvis...")
        print("Initializing JarvisSystemTray...", flush=True)
        tray_instance = JarvisSystemTray(
            ollama_runtime_ownership=ollama_runtime_ownership,
        )
        print("JarvisSystemTray initialized successfully", flush=True)

        # Always auto-start listening
        splash.set_status("Starting voice assistant...")
        print("🚀 Auto-starting Jarvis listener...", flush=True)
        startup_logs.stop()
        tray_instance.log_viewer.append_desktop_startup(startup_logs.lines)
        startup_logs.lines.clear()
        tray_instance.start_daemon()

        # Close splash screen
        splash.close_splash()

        tray_instance.show_launch_windows()

        print("Starting event loop...", flush=True)
        return tray_instance.run()
    except Exception as e:
        error_msg = f"desktop app fatal error: {e}\n{traceback.format_exc()}"
        print(error_msg, flush=True)
        debug_log(error_msg, "desktop")

        # Try to show an error dialog if possible
        try:
            from PyQt6.QtWidgets import QApplication, QMessageBox
            if not QApplication.instance():
                app = QApplication(sys.argv)

            msg = QMessageBox()
            msg.setIcon(QMessageBox.Icon.Critical)
            msg.setWindowTitle("Jarvis Desktop App Error")
            msg.setText("Failed to start Jarvis Desktop App")
            msg.setDetailedText(str(e) + "\n\n" + traceback.format_exc())
            if crash_log_file:
                msg.setInformativeText(f"Check log file at:\n{crash_log_file}")
            msg.exec()
        except Exception:
            # Can't show dialog, error is already logged
            pass

        return 1
    finally:
        startup_logs.stop()


if __name__ == "__main__":
    # Required for PyInstaller to handle multiprocessing correctly
    # Without this, bundled apps spawn infinite copies of themselves
    import multiprocessing
    multiprocessing.freeze_support()
    sys.exit(main())
