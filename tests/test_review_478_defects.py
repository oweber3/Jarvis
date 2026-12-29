"""Shutdown, IPC log filtering and non-blocking runtime status."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest


pytestmark = pytest.mark.unit


class TestShutdownWaitsForAnInFlightChatWorker:
    """The guard rejects new submissions once stop is requested, but a
    worker that started a moment earlier is still inside
    ``run_reply_engine`` with the database open."""

    def test_shutdown_acquires_the_query_lock_before_closing(self):
        from jarvis import daemon

        assert daemon.wait_for_chat_worker(timeout_sec=0.1) is True

    def test_shutdown_gives_up_rather_than_hanging_forever(self):
        from jarvis import daemon

        daemon._chat_query_lock.acquire()
        try:
            assert daemon.wait_for_chat_worker(timeout_sec=0.05) is False
        finally:
            daemon._chat_query_lock.release()

    def test_the_lock_is_released_again_after_a_successful_wait(self):
        from jarvis import daemon

        assert daemon.wait_for_chat_worker(timeout_sec=0.1) is True
        # A second call must still succeed: the wait must not leave the
        # lock held, or the next chat submission would block for ever.
        assert daemon.wait_for_chat_worker(timeout_sec=0.1) is True


# ── 3. The reply must not be rendered in the general log ──────────────


class TestPrivateEventsStayOutOfTheLogViewer:
    def test_a_server_announcement_is_not_emitted_as_a_log_line(self):
        from desktop_app.app import _should_emit_as_log
        assert not _should_emit_as_log('__WEB_CHAT__:{"type":"ready"}')

    def test_an_ordinary_log_line_still_reaches_the_viewer(self):
        from desktop_app.app import _should_emit_as_log

        assert _should_emit_as_log("🎙️ Listening!") is True

    def test_a_diary_line_still_reaches_the_viewer(self):
        """Diary IPC carries progress and token deltas the log window is
        meant to show; only the chat channel is being carved out."""
        from desktop_app.app import _should_emit_as_log

        assert _should_emit_as_log('__DIARY__:{"type":"status"}') is True


# ── 4. The tray must not block on a socket ────────────────────────────


class TestRuntimeStatusDoesNotBlockTheTray:
    """`check_ollama_server` is a blocking request with a five second
    timeout. Run on the Qt main thread it stalls every menu in the app,
    which is exactly when the user reaches for diagnostics."""

    def test_the_snapshot_is_collected_off_the_main_thread(self):
        """``show_runtime_status`` must collect the snapshot on a worker
        thread and deliver it through the ``ready`` signal. Regression pin:
        if collection were inlined on the calling (Qt main) thread, the
        blocking ``check_ollama_server`` request would freeze the tray menu.
        """
        from desktop_app import app as app_module

        collected_on = {}

        def _slow_checker():
            collected_on["thread"] = threading.current_thread().name
            return True, "0.1.0"

        ready = Mock()
        tray = SimpleNamespace(
            is_listening=False,
            is_bundled=False,
            daemon_process=None,
            daemon_thread=None,
            _ollama_runtime_ownership=None,
            _runtime_status_signals=SimpleNamespace(ready=ready),
        )
        tray.collect_runtime_status = (
            lambda: app_module._collect_runtime_status_snapshot(
                is_listening=False,
                is_bundled=False,
                daemon_process=None,
                daemon_thread=None,
                ollama_runtime_ownership=None,
                settings_loader=lambda: MagicMock(),
                ollama_checker=_slow_checker,
            )
        )

        app_module.JarvisSystemTray.show_runtime_status(tray)

        deadline = time.time() + 5.0
        while time.time() < deadline and not ready.emit.called:
            time.sleep(0.01)
        assert ready.emit.called, "the runtime-status worker never delivered its snapshot"
        assert collected_on["thread"] != threading.current_thread().name, (
            "the snapshot must be collected on a worker thread, not the "
            "calling (Qt main) thread"
        )

    def test_the_settings_are_loaded_once_per_snapshot(self):
        """Two loads meant two file reads and two validations on the
        thread the user is waiting on."""
        from desktop_app import app as app_module

        calls = []

        def _loader():
            calls.append(1)
            return MagicMock()

        app_module._collect_runtime_status_snapshot(
            is_listening=False,
            is_bundled=False,
            daemon_process=None,
            daemon_thread=None,
            ollama_runtime_ownership=None,
            settings_loader=_loader,
            ollama_checker=lambda: (True, "0.1.0"),
        )

        assert len(calls) == 1
