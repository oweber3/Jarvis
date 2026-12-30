"""The tray keeps startup logs and surfaces only actionable problems or long downloads."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def tray(qapp, monkeypatch):
    from PyQt6.QtWidgets import QSystemTrayIcon
    from desktop_app.app import FaceWindow, JarvisSystemTray, LogSignals, LogViewerWindow

    class TrayIcon(QSystemTrayIcon):
        def showMessage(self, title, message, icon):
            self.messages.append((title, message))

    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.tray_icon = TrayIcon()
    tray.tray_icon.messages = []
    monkeypatch.setattr(tray.tray_icon, "supportsMessages", lambda: True)
    tray.log_viewer = LogViewerWindow()
    tray.face_window = FaceWindow()
    tray.log_signals = LogSignals()
    tray.is_listening = True
    tray.is_bundled = False
    tray.daemon_process = SimpleNamespace()
    tray.daemon_thread = None
    tray._daemon_stop_expected = False
    tray.status_action = MagicMock()
    tray.toggle_action = MagicMock()
    tray._connect_tray_notifications()
    yield tray
    tray.face_window.close()
    tray.log_viewer.close()


def emit(tray, *lines):
    from desktop_app.app import _publish_daemon_line

    for line in lines:
        _publish_daemon_line(tray.log_signals, line + "\n", tray.daemon_process)
    from PyQt6.QtWidgets import QApplication
    QApplication.processEvents()


def test_autopilot_refusal_shows_the_reason_without_an_overlay(tray):
    reason = "The API connection is not set up in Settings."
    tray._on_autopilot_event({"type": "refused", "reason": reason})
    assert tray.tray_icon.messages == [("Autopilot did not start", reason)]


@pytest.mark.parametrize("enabled", [False, True])
def test_logs_visibility_setting_and_startup_history(tray, enabled):
    from jarvis.config import update_config_values

    if enabled:
        update_config_values({"open_logs_on_startup": True})
    emit(tray, "Initialising assistant", "Recogniser ready")
    tray.show_launch_windows()
    assert tray.face_window.isVisible()
    assert tray.log_viewer.isVisible() is enabled
    tray.show_log_viewer()
    assert "Initialising assistant" in tray.log_viewer.log_display.toPlainText()
    assert "Recogniser ready" in tray.log_viewer.log_display.toPlainText()


def test_startup_setting_saves_and_reopens(qapp, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox
    from desktop_app import settings_window
    from jarvis.config import default_config_path, read_config_file

    monkeypatch.setattr(settings_window, "default_config_path", default_config_path)
    monkeypatch.setattr(QMessageBox, "information", lambda *args: None)
    window = settings_window.SettingsWindow()
    option = window._widgets["open_logs_on_startup"]
    assert not option.isChecked()
    option.setChecked(True)
    assert read_config_file()["open_logs_on_startup"] is True
    reopened = settings_window.SettingsWindow()
    assert reopened._widgets["open_logs_on_startup"].isChecked()
    reopened.close()


def test_actionable_voice_failure_notifies_once_and_click_shows_logs(tray):
    emit(tray, "Optional feature unavailable: secret-name",
         "Audio system error: secret-file", "__DESKTOP_EVENT__:microphone_unavailable",
         "__DESKTOP_EVENT__:microphone_unavailable", "__DESKTOP_EVENT__:invalid-secret")
    assert tray.tray_icon.messages == [("Jarvis needs a microphone", "Open Logs for details.")]
    assert tray.status_action.setText.call_args.args == ("Listening unavailable",)
    assert not tray.log_viewer.isVisible()
    tray.tray_icon.messageClicked.emit()
    assert tray.log_viewer.isVisible()
    assert "Audio system error" in tray.log_viewer.log_display.toPlainText()
    assert "__DESKTOP_EVENT__:" not in tray.log_viewer.log_display.toPlainText()


def test_notification_uses_current_daemon_and_ignores_expected_stop(tray):
    old = object()
    tray.log_signals.daemon_log.emit("__DESKTOP_EVENT__:speech_unavailable\n", old)
    emit(tray, "Failed to load Whisper model, trying a fallback")
    assert tray.tray_icon.messages == []
    tray._daemon_stop_expected = True
    emit(tray, "__DESKTOP_EVENT__:speech_unavailable")
    assert tray.tray_icon.messages == []
    tray._daemon_stop_expected = False
    emit(tray, "__DESKTOP_EVENT__:speech_unavailable")
    assert tray.tray_icon.messages == [("Speech recognition is unavailable", "Open Logs for details.")]


def test_large_whisper_download_has_one_start_and_one_ready_notice(tray):
    emit(tray, "__DESKTOP_EVENT__:whisper_preparing", "personal-name.npz: 5%|x| 5M/100M [00:01<00:20, 5MB/s]",
         "personal-name.npz: 10%|xx| 10M/100M [00:02<00:20, 5MB/s]",
         "config.json: 100%|xx| 1k/1k [00:00<00:00, 5kB/s]")
    assert tray.tray_icon.messages == [("Jarvis is downloading a model", "Open Logs to see progress.")]
    assert not tray.log_viewer.download_card.isHidden()
    tray.tray_icon.messageClicked.emit()
    assert tray.log_viewer.isVisible() and tray.log_viewer.download_card.isVisible()
    emit(tray, "personal-name.npz: 100%|xx| 100M/100M [00:20<00:00, 5MB/s]")
    assert len(tray.tray_icon.messages) == 1
    emit(tray, "__DESKTOP_EVENT__:whisper_ready", "__DESKTOP_EVENT__:whisper_ready",
         "__DESKTOP_EVENT__:listener_ready")
    assert tray.tray_icon.messages[-1] == ("Jarvis model is ready", "The download is complete.")
    assert len(tray.tray_icon.messages) == 2
    assert tray.status_action.setText.call_args.args == ("Listening",)


def test_quick_small_download_and_failed_large_download_do_not_announce_ready(tray):
    emit(tray, "__DESKTOP_EVENT__:whisper_preparing", "weights.bin: 10%|x| 100k/1M [00:00<00:02, 5MB/s]",
         "weights.bin: 100%|x| 1M/1M [00:01<00:00, 5MB/s]", "__DESKTOP_EVENT__:whisper_ready")
    assert not tray.tray_icon.messages
    emit(tray, "__DESKTOP_EVENT__:whisper_preparing", "weights.npz: 10%|x| 100M/1G [00:01<00:20, 5MB/s]", "__DESKTOP_EVENT__:speech_unavailable")
    assert [title for title, message in tray.tray_icon.messages] == [
        "Jarvis is downloading a model", "Speech recognition is unavailable",
    ]


@pytest.mark.parametrize(("name", "event", "ready"), [
    ("Piper model", "piper_download_ready", True),
    ("Kokoro model.onnx", "kokoro_download_ready", True),
    ("Kokoro model.onnx", "kokoro_download_failed", False),
])
def test_optional_voice_download_notices(tray, name, event, ready):
    emit(tray, f"📥 {name}: 0%|| 0.0/100.0 MB · 8.0 MB/s",
         f"📥 {name}: 50%|| 50.0/100.0 MB · 8.0 MB/s")
    assert tray.tray_icon.messages == [("Jarvis is downloading a model", "Open Logs to see progress.")]
    emit(tray, f"__DESKTOP_EVENT__:{event}", f"__DESKTOP_EVENT__:{event}")
    notices = [("Jarvis model is ready", "The download is complete.")] if ready else []
    assert tray.tray_icon.messages[1:] == notices


def test_chatterbox_download_tracks_hub_progress_during_its_model_load(tray):
    emit(tray, "__DESKTOP_EVENT__:chatterbox_preparing",
         "voice.safetensors: 0%|x| 0B/1G [00:00<00:20, 1MB/s]",
         "voice.safetensors: 50%|x| 500M/1G [00:10<00:10, 1MB/s]",
         "__DESKTOP_EVENT__:chatterbox_ready")
    assert tray.tray_icon.messages == [
        ("Jarvis is downloading a model", "Open Logs to see progress."),
        ("Jarvis model is ready", "The download is complete."),
    ]


@pytest.mark.parametrize(("devices", "event"), [
    ([], "microphone_unavailable"),
    ([{"max_input_channels": 1}], "speech_unavailable"),
])
def test_listener_publishes_the_terminal_reason(monkeypatch, capsys, devices, event):
    from jarvis.listening import listener

    voice = listener.VoiceListener.__new__(listener.VoiceListener)
    voice._init_startup_signals()
    voice._finish_judge = lambda: None
    voice._transcription_worker_thread = None
    voice.cfg = SimpleNamespace(voice_device=None)
    # The real startup path receives fake devices and an unavailable model loader.
    monkeypatch.setattr(listener, "sd", SimpleNamespace(query_devices=lambda: devices))
    monkeypatch.setattr(listener, "resolve_input_device", lambda *args: {})
    monkeypatch.setattr(listener.sys, "platform", "linux")
    monkeypatch.setattr(voice, "_start_llm_warmup", lambda: [])
    monkeypatch.setattr(voice, "_start_speech_detector", lambda: None)
    monkeypatch.setattr(voice, "_determine_whisper_backend", lambda: "faster-whisper")
    monkeypatch.setattr(listener, "_faster_whisper_model_class", lambda: None)
    monkeypatch.setenv("JARVIS_STDIN_IPC", "1")
    voice.run()
    statuses = [line for line in capsys.readouterr().out.splitlines() if line.startswith("__DESKTOP_EVENT__:")]
    assert statuses[-1] == f"__DESKTOP_EVENT__:{event}"


def test_failed_daemon_launch_notifies_without_exposing_error(tray, monkeypatch):
    tray._refresh_web_chat_setting = MagicMock()
    tray._set_chat_daemon_status = MagicMock()

    def fail(*args, **kwargs):
        raise OSError("private launch details")

    monkeypatch.setattr("desktop_app.app.subprocess.Popen", fail)
    tray.start_daemon()
    tray.start_daemon()
    assert tray.tray_icon.messages == [("Jarvis couldn’t start", "Open Logs for details.")]
    assert "private launch details" in tray.log_viewer.log_display.toPlainText()


def test_slow_download_without_a_total_gets_notice_while_stalled(tray, monkeypatch):
    from PyQt6.QtTest import QTest

    delay = 20
    monkeypatch.setattr("desktop_app.tray_notifications._SLOW_TRANSFER_MS", delay)
    emit(tray, "__DESKTOP_EVENT__:whisper_preparing", "weights.npz: 10 MB [00:01, 1 MB/s]")
    assert not tray.tray_icon.messages
    QTest.qWait(3 * delay)
    assert tray.tray_icon.messages == [("Jarvis is downloading a model", "Open Logs to see progress.")]


@pytest.mark.parametrize("supported", [False, True])
def test_notice_delivery_failure_does_not_interrupt_log_capture(tray, monkeypatch, supported):
    monkeypatch.setattr(tray.tray_icon, "supportsMessages", lambda: supported)

    def fail(*args):
        raise RuntimeError("Notifications disabled")

    monkeypatch.setattr(tray.tray_icon, "showMessage", fail)
    emit(tray, "__DESKTOP_EVENT__:microphone_unavailable", "Still capturing logs")
    assert "Still capturing logs" in tray.log_viewer.log_display.toPlainText()
    assert not tray.log_viewer.isVisible()


@pytest.mark.parametrize("bundled", [False, True])
def test_unexpected_exit_reports_one_generic_notice(tray, bundled):
    tray.is_bundled = bundled
    tray.update_icon = MagicMock()
    tray._set_chat_daemon_status = MagicMock()
    tray._set_face_asleep = MagicMock()
    tray._show_configured_reply_mode = MagicMock()
    if bundled:
        tray.daemon_thread = SimpleNamespace(isFinished=lambda: True)
        tray.daemon_process = None
        tray._on_daemon_finished()  # normal queued completion, before the poll
    else:
        tray.daemon_process = SimpleNamespace(pid=1234, poll=lambda: 7)

    tray.check_daemon_status()
    tray.check_daemon_status()
    assert not tray.is_listening
    assert tray.tray_icon.messages == [("Jarvis stopped unexpectedly", "Open Logs for details.")]


def test_pre_daemon_capture_tees_to_console_and_keeps_lines(capsys):
    from desktop_app.log_output import StartupLogCapture
    import sys

    capture = StartupLogCapture()
    capture.start()
    try:
        print("Checking models")
        sys.stderr.write("Startup details")
    finally:
        capture.stop()
    assert "Checking models" in capsys.readouterr().out
    assert capture.lines == ["Checking models\n", "Startup details\n"]


def test_splash_details_are_visible_locally_and_excluded_from_issue_report(tray, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    opened = []
    monkeypatch.setattr("desktop_app.app.webbrowser.open", opened.append)
    tray.log_viewer.append_desktop_startup(["Checking personal setup path\n"])
    emit(tray, "Initialising assistant")
    assert "personal setup path" in tray.log_viewer.log_display.toPlainText()
    tray.log_viewer._report_issue()
    body = parse_qs(urlsplit(opened[0]).query)["body"][0]
    assert "Initialising assistant" in body
    assert "personal setup path" not in body


def test_the_quiet_launch_restores_a_hidden_orb(tray):
    tray.face_window.launch_visible = False
    tray.show_launch_windows()
    assert not tray.face_window.isVisible()


def test_voice_wait_is_visible_without_opening_logs(tray):
    emit(tray, "__DESKTOP_EVENT__:waiting_codex")
    assert "Codex" in str(tray.tray_icon.messages)
    assert not tray.log_viewer.isVisible()
