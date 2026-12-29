"""Native tray notices for problems and model downloads outside the setup dialogs."""
import re

from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtWidgets import QSystemTrayIcon

from desktop_app.log_output import clean_log, parse_progress
from jarvis.debug import debug_log
from jarvis.desktop_events import DesktopEvent, VOICE_MESSAGES


_PROBLEMS = {
    DesktopEvent.DETECTOR_FALLBACK: "Silero could not load. Jarvis is using WebRTC for speech detection.",
    DesktopEvent.SPEAKER_UNAVAILABLE: "Jarvis could not play the reply. Check your speakers.",
    DesktopEvent.MICROPHONE_UNAVAILABLE: "Jarvis needs a microphone",
    DesktopEvent.SPEECH_UNAVAILABLE: "Speech recognition is unavailable",
    DesktopEvent.LISTENER_EXITED: "Jarvis stopped listening unexpectedly",
    "start_failed": "Jarvis couldn’t start",
    "daemon_exited": "Jarvis stopped unexpectedly",
}
_TRANSFER_MB = 50
_SLOW_TRANSFER_MS = 5000
# The Hub exposes byte progress through tqdm. Verified voice downloads use the same
# progress card, with a fixed model label and a total in MB.
_TOTAL = re.compile(r"^\s*[0-9]+(?:\.[0-9]+)?\s*[kMGT]?B?\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*([kMGT])B?\b")
_MB = {"k": 0.001, "M": 1, "G": 1000, "T": 1000000}


class TrayNotifications(QObject):
    def __init__(self, icon, open_logs, logs_visible):
        super().__init__(icon)
        self._icon = icon
        self._logs_visible = logs_visible
        self._shown_problems = set()
        self._downloading = {}
        self._timers = {}
        self._announced = {}
        self._whisper_preparing = False
        self._chatterbox_preparing = False
        icon.messageClicked.connect(open_logs)

    def reset_downloads(self):
        for group in tuple(self._timers):
            self._finish_download(group)
        self._downloading.clear()
        self._announced.clear()
        self._whisper_preparing = False
        self._chatterbox_preparing = False

    def problem(self, event):
        if event not in self._shown_problems:
            self._shown_problems.add(event)
            if not self._logs_visible():
                self._show(_PROBLEMS[event], "Open Logs for details.", QSystemTrayIcon.MessageIcon.Warning)

    def autopilot_refused(self, reason: str):
        self._show("Autopilot did not start", reason, QSystemTrayIcon.MessageIcon.Warning)

    def milestone(self, event):
        if event in VOICE_MESSAGES and not self._logs_visible():
            self._show("Jarvis", VOICE_MESSAGES[event], QSystemTrayIcon.MessageIcon.Information)
        if event == DesktopEvent.WHISPER_PREPARING:
            self._whisper_preparing = True
        elif event in (DesktopEvent.WHISPER_READY, DesktopEvent.SPEECH_UNAVAILABLE):
            self._whisper_preparing = False
            self._finish_download("whisper", ready=event == DesktopEvent.WHISPER_READY)
        elif event in (DesktopEvent.PIPER_DOWNLOAD_READY, DesktopEvent.PIPER_DOWNLOAD_FAILED):
            self._finish_download("piper", ready=event == DesktopEvent.PIPER_DOWNLOAD_READY)
        elif event in (DesktopEvent.KOKORO_DOWNLOAD_READY, DesktopEvent.KOKORO_DOWNLOAD_FAILED):
            self._finish_download("kokoro", ready=event == DesktopEvent.KOKORO_DOWNLOAD_READY)
        elif event == DesktopEvent.CHATTERBOX_PREPARING:
            self._chatterbox_preparing = True
        elif event in (DesktopEvent.CHATTERBOX_READY, DesktopEvent.CHATTERBOX_UNAVAILABLE):
            self._chatterbox_preparing = False
            self._finish_download("chatterbox", ready=event == DesktopEvent.CHATTERBOX_READY)
        if event in _PROBLEMS:
            self.problem(event)

    def observe_log(self, line):
        progress = parse_progress(clean_log(line))
        if progress is None:
            return
        name = progress.name
        if name == "Piper model":
            group = "piper"
        elif name.startswith("Kokoro ") and name.endswith((".onnx", ".bin")):
            group = "kokoro"
        elif self._chatterbox_preparing and name.endswith((".safetensors", ".pt", ".pth")):
            group = "chatterbox"
        elif self._whisper_preparing and name.endswith((".npz", ".bin", ".safetensors", ".pt", ".pth")):
            group = "whisper"
        else:
            return

        active = self._downloading.setdefault(group, set())
        if progress.percent == 100:
            active.discard(name)
            if not active and group in self._timers:
                self._timers[group].stop()
            return
        if group in self._announced:
            return
        active.add(name)
        total = _TOTAL.match(progress.detail)
        if total and float(total[1]) * _MB[total[2]] >= _TRANSFER_MB:
            self._announce_download(group)
            return
        if group not in self._timers:
            timer = self._timers[group] = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda: self._announce_download(group))
        timer = self._timers[group]
        if not timer.isActive():
            timer.start(_SLOW_TRANSFER_MS)

    def _announce_download(self, group):
        if group in self._timers:
            self._timers[group].stop()
        if group not in self._announced:
            self._announced[group] = not self._logs_visible() and self._show(
                "Jarvis is downloading a model", "Open Logs to see progress.", QSystemTrayIcon.MessageIcon.Information)

    def _finish_download(self, group, *, ready=False):
        timer = self._timers.pop(group, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        self._downloading.pop(group, None)
        announced = self._announced.pop(group, False)
        if ready and announced:
            self._show("Jarvis model is ready", "The download is complete.", QSystemTrayIcon.MessageIcon.Information)

    def _show(self, title, text, icon):
        try:
            if self._icon.supportsMessages():
                self._icon.showMessage(title, text, icon)
                debug_log(f"tray notice sent: {title}", "desktop")
                return True
        except Exception as exc:
            debug_log(f"tray notice unavailable: {type(exc).__name__}", "desktop")
        return False
