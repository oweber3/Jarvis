"""
Tests for desktop_app.py functionality.

Tests crash detection, model support checking, and other utility functions.
Note: GUI components are not tested here - only the underlying logic.
"""

import os
import pytest
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock


class TestEntryPointImports:
    """Guardrails for the PyInstaller entry point (src/desktop_app/app.py).

    PyInstaller freezes app.py as __main__ with no parent package, so any
    relative import (`from .foo import ...`) raises ImportError at launch
    and the bundled app exits silently. Regression guard for the #242 bug
    where `from .paths import get_log_dir` inside get_crash_paths() broke
    every macOS launch.
    """

    def test_app_py_has_no_relative_imports(self):
        """app.py is the frozen entry point — must use absolute imports only."""
        import ast
        from pathlib import Path

        app_py = Path(__file__).parent.parent / "src" / "desktop_app" / "app.py"
        tree = ast.parse(app_py.read_text(encoding="utf-8"))

        relative_imports = [
            f"line {node.lineno}: from {'.' * node.level}{node.module or ''} import ..."
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.level > 0
        ]

        assert not relative_imports, (
            "app.py is the PyInstaller entry point and runs as __main__ with "
            "no package context. Relative imports will raise ImportError at "
            "launch. Use `from desktop_app.X import ...` instead.\n"
            "Offenders:\n  " + "\n  ".join(relative_imports)
        )


class TestOllamaRuntimeFlags:
    """The desktop startup must only launch/verify Ollama when a local
    provider actually uses it. A pure OpenAI-compatible setup should skip
    the Ollama server-start and model-verification entirely."""

    def _flags(self, **provider):
        from types import SimpleNamespace
        from desktop_app.app import _ollama_runtime_flags
        return _ollama_runtime_flags(SimpleNamespace(**provider))

    def test_default_ollama_needs_everything(self):
        needed, chat_on_ollama = self._flags(llm_provider="ollama", embedding_provider="")
        assert needed is True
        assert chat_on_ollama is True

    def test_pure_openai_compatible_skips_ollama(self):
        """Chat and embeddings both remote: no local server, no model checks."""
        needed, chat_on_ollama = self._flags(
            llm_provider="openai_compatible", embedding_provider="")
        assert needed is False
        assert chat_on_ollama is False

    def test_openai_chat_with_ollama_embeddings_still_needs_server(self):
        """Chat remote but embeddings on Ollama: the server must be up, but
        the chat-model verification does not apply (the chat model isn't an
        Ollama model)."""
        needed, chat_on_ollama = self._flags(
            llm_provider="openai_compatible", embedding_provider="ollama")
        assert needed is True
        assert chat_on_ollama is False

    def test_ollama_chat_with_openai_embeddings_needs_server_and_chat_check(self):
        needed, chat_on_ollama = self._flags(
            llm_provider="ollama", embedding_provider="openai_compatible")
        assert needed is True
        assert chat_on_ollama is True

    def test_missing_attrs_default_to_ollama(self):
        """A cfg-like object without provider attrs defaults to the Ollama
        path (fail-safe — never skip Ollama setup by accident)."""
        from types import SimpleNamespace
        from desktop_app.app import _ollama_runtime_flags
        needed, chat_on_ollama = _ollama_runtime_flags(SimpleNamespace())
        assert needed is True
        assert chat_on_ollama is True


class TestOpenAICompatStartupCheck:
    """At startup Jarvis can't launch a third-party LLM server, so it must
    check reachability and warn the user early rather than failing silently
    on the first request."""

    @pytest.mark.parametrize("open_wizard", [False, True])
    @pytest.mark.parametrize("wizard_accepted", [False, True])
    def test_splash_hidden_during_warning_and_wizard(
        self, qapp, monkeypatch, open_wizard, wizard_accepted
    ):
        from types import SimpleNamespace
        from PyQt6.QtWidgets import QMessageBox, QWidget
        from desktop_app import app as app_mod

        splash = QWidget()
        splash.show()
        qapp.processEvents()
        visited = []

        def show_warning(dialog):
            assert not splash.isVisible()
            visited.append("warning")
            return 0

        def run_wizard():
            assert not splash.isVisible()
            visited.append("wizard")
            return wizard_accepted

        monkeypatch.setattr(QMessageBox, "exec", show_warning)
        monkeypatch.setattr(QMessageBox, "clickedButton", lambda dialog: next(
            button for button in dialog.buttons()
            if (dialog.buttonRole(button) == QMessageBox.ButtonRole.ActionRole) == open_wizard
        ))
        monkeypatch.setattr(app_mod, "_run_setup_wizard", run_wizard)
        try:
            app_mod._show_openai_unreachable_dialog(
                SimpleNamespace(llm_base_url="http://localhost:1234/v1"), splash
            )
            assert visited == (["warning", "wizard"] if open_wizard else ["warning"])
            assert splash.isVisible()
        finally:
            splash.close()

    def test_reachable_when_models_listed(self):
        from types import SimpleNamespace
        from desktop_app.app import _check_openai_compat_reachable
        cfg = SimpleNamespace(
            llm_provider="openai_compatible", llm_base_url="http://x/v1",
            llm_api_key="", llm_chat_model="m", embedding_provider="")

        class _Backend:
            def list_models(self, timeout_sec=4.0):
                return ["m-chat"]

        with patch("jarvis.llm.get_llm_backend", return_value=_Backend()):
            assert _check_openai_compat_reachable(cfg) is True

    def test_unreachable_when_listing_empty_or_raises(self):
        from types import SimpleNamespace
        from desktop_app.app import _check_openai_compat_reachable
        cfg = SimpleNamespace(llm_provider="openai_compatible", llm_base_url="http://x/v1")

        class _Empty:
            def list_models(self, timeout_sec=4.0):
                return []

        with patch("jarvis.llm.get_llm_backend", return_value=_Empty()):
            assert _check_openai_compat_reachable(cfg) is False

        with patch("jarvis.llm.get_llm_backend", side_effect=RuntimeError("boom")):
            assert _check_openai_compat_reachable(cfg) is False

    def test_unreachable_message_names_url_not_key(self):
        """The unreachable dialog message mentions the URL but never the API key."""
        from types import SimpleNamespace
        from desktop_app.app import _build_unreachable_message
        cfg = SimpleNamespace(llm_base_url="http://localhost:1234/v1", llm_api_key="sk-secret")
        msg = _build_unreachable_message(cfg)
        assert "http://localhost:1234/v1" in msg
        assert "sk-secret" not in msg
        assert "Setup Wizard" in msg


class TestOllamaRuntimeOwnership:
    """Jarvis only stops Ollama when this desktop session launched it."""

    class FakeProcess:
        def __init__(self):
            self.terminated = False
            self.killed = False
            self.waited_timeout = None

        def poll(self):
            return 0 if self.terminated or self.killed else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            self.waited_timeout = timeout
            return 0

        def kill(self):
            self.killed = True

    def test_stop_owned_runtime_noops_when_not_started_by_jarvis(self):
        from desktop_app.app import (
            OllamaRuntimeOwnership,
            _stop_owned_ollama_runtime,
        )

        process = self.FakeProcess()
        ownership = OllamaRuntimeOwnership(
            started_by_jarvis=False,
            launch_method="serve",
            process=process,
        )

        stopped = _stop_owned_ollama_runtime(ownership)

        assert stopped is False
        assert process.terminated is False
        assert ownership.stopped is False

    def test_stop_owned_runtime_terminates_direct_serve_process(self):
        from desktop_app.app import (
            OllamaRuntimeOwnership,
            _stop_owned_ollama_runtime,
        )

        process = self.FakeProcess()
        ownership = OllamaRuntimeOwnership(
            started_by_jarvis=True,
            launch_method="serve",
            process=process,
        )

        with patch("sys.platform", "linux"):
            stopped = _stop_owned_ollama_runtime(ownership, timeout_sec=2)

        assert stopped is True
        assert process.terminated is True
        assert process.killed is False
        assert process.waited_timeout == 2
        assert ownership.stopped is True

    def test_stop_owned_runtime_ends_whole_process_tree_on_windows(self):
        """Ollama's model runners are children of the server; ending only the
        server orphans them, so the whole tree must be ended."""
        from desktop_app.app import (
            OllamaRuntimeOwnership,
            _stop_owned_ollama_runtime,
        )

        commands = []

        def runner(command, **_kwargs):
            commands.append(command)
            return MagicMock(returncode=0)

        process = self.FakeProcess()
        process.pid = 4242
        ownership = OllamaRuntimeOwnership(
            started_by_jarvis=True,
            launch_method="serve",
            process=process,
        )

        with patch("sys.platform", "win32"):
            stopped = _stop_owned_ollama_runtime(
                ownership, timeout_sec=2, command_runner=runner
            )

        assert stopped is True
        assert ownership.stopped is True
        assert len(commands) == 1
        assert commands[0][0].lower().endswith("taskkill")
        assert "4242" in commands[0]
        assert "/T" in commands[0]

    def test_stop_owned_runtime_quits_macos_app_when_owned(self):
        from desktop_app.app import (
            OllamaRuntimeOwnership,
            _stop_owned_ollama_runtime,
        )

        commands = []

        def runner(command, **_kwargs):
            commands.append(command)
            return MagicMock(returncode=0)

        ownership = OllamaRuntimeOwnership(
            started_by_jarvis=True,
            launch_method="macos_app",
            process=None,
        )

        with patch("sys.platform", "darwin"):
            stopped = _stop_owned_ollama_runtime(
                ownership,
                command_runner=runner,
            )

        assert stopped is True
        assert ownership.stopped is True
        assert commands == [["osascript", "-e", 'tell application "Ollama" to quit']]

    def test_cleanup_on_exit_stops_owned_ollama_runtime(self):
        from desktop_app.app import JarvisSystemTray, OllamaRuntimeOwnership

        stopped = []
        tray = JarvisSystemTray.__new__(JarvisSystemTray)
        tray.is_listening = False
        tray.daemon_process = None
        tray._ollama_runtime_ownership = OllamaRuntimeOwnership(
            started_by_jarvis=True,
            launch_method="serve",
        )
        tray.memory_viewer = MagicMock()

        with patch(
            "desktop_app.app._stop_owned_ollama_runtime",
            side_effect=lambda ownership: stopped.append(ownership) or True,
        ):
            tray.cleanup_on_exit()

        assert stopped == [tray._ollama_runtime_ownership]


class TestRuntimeStatusSnapshot:
    """The tray runtime status reports Jarvis, Ollama, and config state."""

    def _settings(self, **overrides):
        values = {
            "llm_provider": "ollama",
            "embedding_provider": "",
            "llm_chat_model": "gemma4:e2b",
            "embedding_model": "nomic-embed-text",
            "low_power_mode": False,
            "mcps": {"github": {}, "browser": {}},
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_collect_snapshot_reports_subprocess_and_owned_ollama(self):
        from desktop_app.app import (
            OllamaRuntimeOwnership,
            _collect_runtime_status_snapshot,
        )

        process = MagicMock()
        process.pid = 12345
        process.poll.return_value = None

        snapshot = _collect_runtime_status_snapshot(
            is_listening=True,
            is_bundled=False,
            daemon_process=process,
            daemon_thread=None,
            ollama_runtime_ownership=OllamaRuntimeOwnership(
                started_by_jarvis=True,
                launch_method="serve",
            ),
            settings_loader=lambda: self._settings(),
            ollama_checker=lambda: (True, "0.9.1"),
        )

        assert snapshot.daemon_state == "Listening"
        assert snapshot.daemon_mode == "subprocess"
        assert snapshot.daemon_pid == 12345
        assert snapshot.ollama_needed is True
        assert snapshot.ollama_running is True
        assert snapshot.ollama_version == "0.9.1"
        assert snapshot.ollama_owner == "Jarvis"
        assert snapshot.low_power_mode is False
        assert snapshot.mcp_count == 2

    def test_collect_snapshot_reports_low_power_mode(self):
        from desktop_app.app import _collect_runtime_status_snapshot

        snapshot = _collect_runtime_status_snapshot(
            is_listening=True,
            is_bundled=True,
            daemon_process=None,
            daemon_thread=object(),
            ollama_runtime_ownership=None,
            settings_loader=lambda: self._settings(low_power_mode=True),
            ollama_checker=lambda: (False, None),
        )

        assert snapshot.low_power_mode is True

    def test_collect_snapshot_fails_open_when_checks_error(self):
        from desktop_app.app import _collect_runtime_status_snapshot

        snapshot = _collect_runtime_status_snapshot(
            is_listening=False,
            is_bundled=True,
            daemon_process=None,
            daemon_thread=None,
            ollama_runtime_ownership=None,
            settings_loader=lambda: (_ for _ in ()).throw(RuntimeError("bad config")),
            ollama_checker=lambda: (_ for _ in ()).throw(RuntimeError("down")),
        )

        assert snapshot.daemon_state == "Stopped"
        assert snapshot.daemon_mode == "bundled"
        assert snapshot.daemon_pid is None
        assert snapshot.ollama_needed is True
        assert snapshot.ollama_running is False
        assert snapshot.ollama_version is None
        assert snapshot.low_power_mode is False
        assert snapshot.chat_model == "unknown"
        assert snapshot.mcp_count == 0

    def test_format_runtime_status_is_scannable(self):
        from desktop_app.app import RuntimeStatusSnapshot, _format_runtime_status

        text = _format_runtime_status(
            RuntimeStatusSnapshot(
                daemon_state="Listening",
                daemon_mode="subprocess",
                daemon_pid=12345,
                ollama_needed=True,
                ollama_running=True,
                ollama_version="0.9.1",
                ollama_owner="Jarvis",
                ollama_launch_method="serve",
                low_power_mode=True,
                llm_provider="ollama",
                chat_model="gemma4:e2b",
                embedding_provider="ollama",
                embedding_model="nomic-embed-text",
                mcp_count=2,
            )
        )

        assert text.startswith("Runtime Status")
        assert "\nAssistant\n  State: Listening" in text
        assert "  Low Power Mode: On" in text
        assert "\nOllama\n  Needed: Yes\n  Running: Yes (0.9.1)" in text
        assert "\nMCP\n  Configured servers: 2" in text


class TestGetCrashPaths:
    """Tests for get_crash_paths() function."""

    def test_returns_three_paths(self):
        """get_crash_paths() should return a tuple of 3 paths."""
        from desktop_app import get_crash_paths

        result = get_crash_paths()
        assert isinstance(result, tuple)
        assert len(result) == 3

    def test_all_paths_are_path_objects(self):
        """All returned paths should be Path objects."""
        from desktop_app import get_crash_paths

        crash_log, crash_marker, previous_crash = get_crash_paths()
        assert isinstance(crash_log, Path)
        assert isinstance(crash_marker, Path)
        assert isinstance(previous_crash, Path)

    def test_paths_have_expected_names(self):
        """Paths should have the expected filenames."""
        from desktop_app import get_crash_paths

        crash_log, crash_marker, previous_crash = get_crash_paths()
        assert crash_log.name == "jarvis_desktop_crash.log"
        assert crash_marker.name == ".crash_marker"
        assert previous_crash.name == "previous_crash.log"

    def test_paths_share_same_parent_directory(self):
        """All crash paths should be in the same directory."""
        from desktop_app import get_crash_paths

        crash_log, crash_marker, previous_crash = get_crash_paths()
        assert crash_log.parent == crash_marker.parent == previous_crash.parent

    @patch("sys.platform", "darwin")
    def test_macos_uses_library_logs(self):
        """On macOS, should use ~/Library/Logs/Jarvis."""
        # Note: This is tricky because the function reads sys.platform at runtime
        from desktop_app import get_crash_paths

        crash_log, _, _ = get_crash_paths()
        if sys.platform == "darwin":
            assert "Library" in str(crash_log) or "Logs" in str(crash_log)


class TestCrashMarkerFunctions:
    """Tests for mark_session_started() and mark_session_clean_exit()."""

    def test_mark_session_started_creates_marker(self):
        """mark_session_started() should create the crash marker file."""
        from desktop_app import get_crash_paths, mark_session_started, mark_session_clean_exit

        _, crash_marker, _ = get_crash_paths()

        # Clean up first
        crash_marker.unlink(missing_ok=True)
        assert not crash_marker.exists()

        # Start session
        mark_session_started()
        assert crash_marker.exists()

        # Clean up
        mark_session_clean_exit()

    def test_mark_session_clean_exit_removes_marker(self):
        """mark_session_clean_exit() should remove the crash marker file."""
        from desktop_app import get_crash_paths, mark_session_started, mark_session_clean_exit

        _, crash_marker, _ = get_crash_paths()

        # Create marker
        mark_session_started()
        assert crash_marker.exists()

        # Clean exit
        mark_session_clean_exit()
        assert not crash_marker.exists()

    def test_mark_session_clean_exit_handles_missing_marker(self):
        """mark_session_clean_exit() should not error if marker doesn't exist."""
        from desktop_app import get_crash_paths, mark_session_clean_exit

        _, crash_marker, _ = get_crash_paths()
        crash_marker.unlink(missing_ok=True)

        # Should not raise
        mark_session_clean_exit()


class TestCheckPreviousCrash:
    """Tests for check_previous_crash() function."""

    @pytest.fixture(autouse=True)
    def _sandbox_crash_paths(self, tmp_path, monkeypatch):
        """Point crash log/marker paths at a temp dir.

        The real log dir (LOCALAPPDATA\\Jarvis) belongs to a running Jarvis
        instance; tests must never write to, rename, or delete files there
        (they are locked while the app runs).
        """
        from desktop_app.paths import get_log_dir

        log_dir = tmp_path / "jarvis_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(
            "desktop_app.paths.get_log_dir",
            lambda: log_dir,
        )

    def test_returns_none_when_no_marker(self):
        """check_previous_crash() should return None if no crash marker exists."""
        from desktop_app import get_crash_paths, check_previous_crash, mark_session_clean_exit

        # Ensure clean state
        mark_session_clean_exit()

        result = check_previous_crash()
        assert result is None

    def test_returns_none_when_marker_but_no_crash_log(self):
        """check_previous_crash() should return None if marker exists but no crash content."""
        from desktop_app import get_crash_paths, check_previous_crash, mark_session_started

        crash_log, crash_marker, _ = get_crash_paths()

        # Create marker but empty/missing crash log
        mark_session_started()
        crash_log.unlink(missing_ok=True)

        result = check_previous_crash()
        # Marker should be removed even if no crash content
        assert not crash_marker.exists()

    def test_returns_content_when_crash_detected(self):
        """check_previous_crash() should return crash content when crash is detected."""
        from desktop_app import get_crash_paths, check_previous_crash

        crash_log, crash_marker, previous_crash = get_crash_paths()

        # Simulate a crash: marker exists and crash log has error content
        crash_marker.touch()
        crash_content = "Fatal error: Something went wrong\nTraceback (most recent call last):\n  File test.py"
        crash_log.write_text(crash_content, encoding='utf-8')

        result = check_previous_crash()

        # Should return the crash content
        assert result is not None
        assert "Fatal" in result or "Traceback" in result

        # Marker should be removed
        assert not crash_marker.exists()

        # Previous crash should be saved
        assert previous_crash.exists()

        # Clean up
        crash_log.unlink(missing_ok=True)
        previous_crash.unlink(missing_ok=True)

    def test_windows_native_exception_survives_restart_and_report_truncation(self):
        from desktop_app.app import check_previous_crash, get_crash_paths, _truncate_logs_for_report

        log, marker, previous = get_crash_paths()
        marker.touch()
        header = "Windows fatal exception: access violation"
        frame = '  File "jarvis/output/tts.py", line 937, in _chunks'
        log.write_text(f"{header}\n\nCurrent thread 0x1234 (most recent call first):\n{frame}\n"
                       + "Thread 0x4321 (most recent call first):\n" * 120, encoding="utf-8")
        report = check_previous_crash()
        assert report and previous.read_text(encoding="utf-8") == report
        short = _truncate_logs_for_report(report, 1000)
        assert header in short and frame in short

    def test_an_abrupt_native_exit_preserves_the_last_stage_without_the_sentence(self, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import Mock
        import sys
        from desktop_app.app import DaemonThread, check_previous_crash, get_crash_paths
        from jarvis import daemon
        from jarvis.output.tts import PiperTTS

        log, marker, previous = get_crash_paths()
        marker.touch()
        def speak():
            engine = PiperTTS(enabled=True)
            engine._initialized = True
            engine._voice = Mock()
            engine._voice.synthesize.side_effect = RuntimeError("native call interrupted")
            print("private sentence")
            engine.render("private sentence")

        monkeypatch.setattr(daemon, "main", speak)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        with log.open("w", encoding="utf-8") as stream:
            monkeypatch.setattr(sys, "stderr", stream)
            DaemonThread(SimpleNamespace(new_log=Mock(), daemon_log=Mock())).run()
        check_previous_crash()
        saved = previous.read_text(encoding="utf-8")
        assert "Piper" in saved and "private sentence" not in saved

    def test_ignores_normal_log_content(self):
        """check_previous_crash() should ignore logs without error indicators."""
        from desktop_app import get_crash_paths, check_previous_crash

        crash_log, crash_marker, _ = get_crash_paths()

        # Create marker with normal (non-crash) log content
        crash_marker.touch()
        crash_log.write_text("Normal startup log\nEverything is fine", encoding='utf-8')

        result = check_previous_crash()

        # Should return None since no crash indicators
        assert result is None

        # Marker should still be removed
        assert not crash_marker.exists()

        # Clean up
        crash_log.unlink(missing_ok=True)


class TestCheckModelSupport:
    """Tests for check_model_support() function."""

    @patch("jarvis.config.load_config")
    def test_returns_none_for_supported_model(self, mock_load_config):
        """check_model_support() should return None for supported models."""
        from desktop_app import check_model_support
        from jarvis.config import DEFAULT_CHAT_MODEL

        mock_load_config.return_value = {"ollama_chat_model": DEFAULT_CHAT_MODEL}

        result = check_model_support()
        assert result is None

    @patch("jarvis.config.load_config")
    def test_returns_model_name_for_unsupported_model(self, mock_load_config):
        """check_model_support() should return model name for unsupported models."""
        from desktop_app import check_model_support

        mock_load_config.return_value = {"ollama_chat_model": "some-unsupported-model:7b"}

        result = check_model_support()
        assert result == "some-unsupported-model:7b"

    @patch("jarvis.config.load_config")
    def test_matches_base_model_name(self, mock_load_config):
        """check_model_support() should match base model names without tags."""
        from desktop_app import check_model_support
        from jarvis.config import SUPPORTED_CHAT_MODELS

        # Get a supported model and use just its base name
        supported_model = next(iter(SUPPORTED_CHAT_MODELS.keys()))
        base_name = supported_model.split(":")[0]

        mock_load_config.return_value = {"ollama_chat_model": base_name}

        result = check_model_support()
        assert result is None  # Should be recognized as supported

    @patch("jarvis.config.load_config")
    def test_handles_config_error_gracefully(self, mock_load_config):
        """check_model_support() should return None on config errors."""
        from desktop_app import check_model_support

        mock_load_config.side_effect = Exception("Config error")

        result = check_model_support()
        assert result is None

    @patch("jarvis.config.load_config")
    def test_uses_default_when_not_configured(self, mock_load_config):
        """check_model_support() should use default model when not in config."""
        from desktop_app import check_model_support

        mock_load_config.return_value = {}  # No ollama_chat_model key

        result = check_model_support()
        # Default model is supported, so should return None
        assert result is None


class TestUnsupportedModelStartup:
    """The unsupported-model warning never stops Jarvis starting."""

    @pytest.mark.parametrize("open_wizard", [False, True])
    @pytest.mark.parametrize("wizard_accepted", [False, True])
    def test_start_up_continues_whatever_the_user_picks(
        self, qapp, monkeypatch, open_wizard, wizard_accepted
    ):
        from PyQt6.QtWidgets import QWidget
        from desktop_app import app as app_mod

        splash = QWidget()
        splash.show()
        qapp.processEvents()
        visited = []

        def show_dialog(model):
            assert not splash.isVisible()
            visited.append("warning")
            return open_wizard

        def run_wizard():
            assert not splash.isVisible()
            visited.append("wizard")
            return wizard_accepted

        monkeypatch.setattr(app_mod, "check_model_support", lambda: "mystery-model:7b")
        monkeypatch.setattr(app_mod, "show_unsupported_model_dialog", show_dialog)
        monkeypatch.setattr(app_mod, "_run_setup_wizard", run_wizard)
        try:
            app_mod._warn_if_unsupported_model(splash)
            assert visited == (["warning", "wizard"] if open_wizard else ["warning"])
            assert splash.isVisible(), "start-up resumes after the warning"
        finally:
            splash.close()

    def test_offered_model_shows_no_warning(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QWidget
        from desktop_app import app as app_mod

        splash = QWidget()
        shown = []
        monkeypatch.setattr(app_mod, "check_model_support", lambda: None)
        monkeypatch.setattr(app_mod, "show_unsupported_model_dialog", lambda m: shown.append(m))
        app_mod._warn_if_unsupported_model(splash)
        assert shown == []


class TestModelSupportIntegration:
    """Integration tests for model support checking."""

    def test_all_supported_models_pass_check(self):
        """All models in SUPPORTED_CHAT_MODELS should pass the support check."""
        from desktop_app import check_model_support
        from jarvis.config import SUPPORTED_CHAT_MODELS

        for model_id in SUPPORTED_CHAT_MODELS:
            with patch("jarvis.config.load_config") as mock_config:
                mock_config.return_value = {"ollama_chat_model": model_id}
                result = check_model_support()
                assert result is None, f"Model {model_id} should be supported"

    @pytest.mark.parametrize("key", ["ollama_chat_model", "fast_model", "tool_model"])
    def test_every_model_settings_offers_passes_check(self, key):
        """A model picked from a Settings model list never triggers the start-up warning."""
        from desktop_app import check_model_support
        from desktop_app.settings_window import FIELD_METADATA

        field = next(f for f in FIELD_METADATA if f.key == key)
        offered = [value for value, _ in field.choices if value]
        assert offered
        for model_id in offered:
            with patch("jarvis.config.load_config") as mock_config:
                mock_config.return_value = {"ollama_chat_model": model_id}
                assert check_model_support() is None, f"{model_id} is offered in Settings but flagged"

    def test_unsupported_model_dialog_names_every_offered_model(self):
        """The warning's list of tested models matches what Settings offers."""
        from desktop_app.app import tested_chat_models_text
        from desktop_app.settings_window import FIELD_METADATA

        field = next(f for f in FIELD_METADATA if f.key == "ollama_chat_model")
        text = tested_chat_models_text()
        for model_id, _ in field.choices:
            assert model_id in text


class TestLogViewerReportIssue:
    """Tests for report issue URL generation logic.

    Note: We test the URL generation logic directly rather than through the
    LogViewerWindow class because Qt GUI components require a display server
    and block in test environments.
    """

    def test_report_issue_url_generation(self):
        """Report issue should generate correct GitHub issue URL with redacted content."""
        import urllib.parse
        import webbrowser
        from jarvis import get_version
        from jarvis.utils.redact import redact

        # Simulate what _report_issue does
        log_content = (
            "Starting Jarvis...\n"
            "API token: sk-secret-key-12345\n"
            "User email: user@example.com\n"
            "Error: Something went wrong\n"
        )

        # Apply same redaction as the actual method
        redacted_logs = redact(log_content, max_len=6000)

        try:
            version = get_version()
        except Exception:
            version = "unknown"

        # Build URL same as the actual method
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

```
{redacted_logs}
```

</details>

### Additional Context
(Any other relevant information)
"""
        from desktop_app.repository import GITHUB_REPO, issue_report_url
        url = issue_report_url(title, body, 'bug')

        # Parse and verify
        assert url.startswith(f"https://github.com/{GITHUB_REPO}/issues/new?")
        parsed = urllib.parse.urlparse(url)
        params_parsed = urllib.parse.parse_qs(parsed.query)

        # Check title and labels
        assert params_parsed['title'][0] == "Bug Report"
        assert params_parsed['labels'][0] == "bug"

        # Check body contains expected sections
        body_decoded = params_parsed['body'][0]
        assert "## Bug Report" in body_decoded
        assert "### Description" in body_decoded
        assert "### Steps to Reproduce" in body_decoded
        assert "<details>" in body_decoded
        assert "📋 Logs (click to expand)" in body_decoded

        # Check that sensitive data was redacted
        assert "user@example.com" not in body_decoded
        assert "[REDACTED_EMAIL]" in body_decoded

    def test_report_issue_truncates_long_logs(self):
        """Report issue should truncate long logs, keeping init section + tail."""
        from desktop_app.app import _truncate_logs_for_report, _LOG_SEPARATOR

        # Simulate realistic log: header + separator + init + separator + operational logs
        init_block = (
            "🚀 Jarvis Log Viewer Ready\n"
            f"{_LOG_SEPARATOR}\n"
            "\n"
            "✓ Daemon started\n"
            "🧠 Using chat model: llama3.2\n"
            "🎤 Using whisper model: large-v3-turbo\n"
            "📡 No MCP servers configured\n"
            "💾 Initializing dialogue memory...\n"
            "✓ Dialogue memory initialized\n"
            "📍 Location services disabled\n"
            "🔊 Initializing TTS engine (piper)...\n"
            "✓ TTS engine started\n"
            "🎤 Initializing voice listener...\n"
            "✓ Voice listener thread started\n"
            f"{_LOG_SEPARATOR}\n"
        )
        operational = "\n".join([f"[2024-01-{i:02d}] Processing request {i}" for i in range(1, 500)])
        long_content = init_block + operational

        result = _truncate_logs_for_report(long_content, 5000)

        # Verify truncation happened and fits within budget
        assert len(result) <= 5000
        assert "... (truncated) ..." in result

        # Verify init section is preserved (up to last separator)
        assert "Jarvis Log Viewer Ready" in result
        assert "Using chat model" in result
        assert "Voice listener thread started" in result

        # Verify recent/tail lines are preserved (end of log)
        assert "Processing request 499" in result

    def test_report_issue_truncation_preserves_tail(self):
        """Truncation should keep recent logs, not early logs."""
        from desktop_app.app import _truncate_logs_for_report, _LOG_SEPARATOR

        init_block = f"Header\n{_LOG_SEPARATOR}\n"
        lines = [f"line {i}: {'x' * 40}" for i in range(200)]
        long_content = init_block + "\n".join(lines)

        result = _truncate_logs_for_report(long_content, 3000)

        # Last line should be preserved (most recent)
        assert "line 199" in result
        # Init section should be preserved
        assert "Header" in result
        assert _LOG_SEPARATOR in result
        # Middle lines should be truncated
        assert "line 50" not in result

    def test_report_issue_no_truncation_when_short(self):
        """Short logs should not be truncated."""
        from desktop_app.app import _truncate_logs_for_report

        short_content = "line 1\nline 2\nline 3"
        result = _truncate_logs_for_report(short_content, 5000)
        assert result == short_content
        assert "truncated" not in result

    def test_report_issue_truncation_no_separator(self):
        """Without a separator, truncation should just keep the tail."""
        from desktop_app.app import _truncate_logs_for_report

        # No separator (e.g. crash logs)
        lines = [f"line {i}: content" for i in range(500)]
        long_content = "\n".join(lines)

        result = _truncate_logs_for_report(long_content, 3000)

        assert len(result) <= 3000
        # Tail (recent lines) should be preserved
        assert "line 499" in result
        # Early lines should be truncated
        assert "line 0:" not in result

    def test_faulthandler_dump_preserves_fatal_error_line(self):
        """Faulthandler crash dumps should preserve 'Fatal Python error' and current thread."""
        from desktop_app.app import _truncate_logs_for_report, _LOG_SEPARATOR

        # Simulate realistic crash log: init section + separator + faulthandler dump
        init_block = (
            "=== Jarvis Desktop App Crash Log ===\n"
            "Timestamp: 2026-04-13\n"
            "Platform: win32\n"
            "==================================================\n"
            "\nStarting Jarvis Desktop App...\n"
            "Creating QApplication...\n"
            "🚀 Jarvis daemon started\n"
            f"{_LOG_SEPARATOR}\n"
        )
        # Faulthandler dump: Fatal error + current thread + many other threads + extension modules
        fatal_line = "Fatal Python error: Segmentation fault\n"
        current_thread = (
            "\nCurrent thread 0x00007c54 (most recent call first):\n"
            "  File \"some_module.py\", line 42 in critical_function\n"
            "  File \"app.py\", line 100 in main\n"
        )
        other_threads = "\n".join([
            f"\nThread 0x0000{i:04x} (most recent call first):\n"
            f"  File \"threading.py\", line 331 in wait\n"
            f"  File \"module_{i}.py\", line {i * 10} in some_func\n"
            f"  File \"threading.py\", line 1045 in _bootstrap_inner\n"
            f"  File \"threading.py\", line 1002 in _bootstrap\n"
            for i in range(20)
        ])
        # Large extension modules list (~1700 chars)
        ext_modules = "Extension modules: " + ", ".join([f"mod_{i}.sub_{i}" for i in range(120)]) + " (total: 120)\n"

        crash_log = init_block + fatal_line + current_thread + other_threads + ext_modules

        result = _truncate_logs_for_report(crash_log, 4000)

        assert len(result) <= 4000
        # Critical: the Fatal error line and current thread MUST be preserved
        assert "Fatal Python error: Segmentation fault" in result
        assert "critical_function" in result
        # Init section should be preserved
        assert "Jarvis Desktop App Crash Log" in result
        # Extension modules should be summarised, not fully listed
        assert "mod_119.sub_119" not in result

    def test_faulthandler_extension_modules_trimmed(self):
        """Extension modules line in faulthandler dumps should be shortened."""
        from desktop_app.app import _truncate_logs_for_report

        # Short log with a huge Extension modules line — should be trimmed even if total is within budget
        fatal = "Fatal Python error: Aborted\n\nCurrent thread 0x1234:\n  File \"x.py\", line 1\n\n"
        ext_modules = "Extension modules: " + ", ".join([f"mod_{i}" for i in range(100)]) + " (total: 100)\n"
        log = fatal + ext_modules

        result = _truncate_logs_for_report(log, 4000)

        # Fatal error should be preserved
        assert "Fatal Python error: Aborted" in result
        # The full module list should be trimmed
        assert "mod_99" not in result
        # But summary count should remain
        assert "100" in result

    def test_faulthandler_budget_too_tight_caps_fatal_section(self):
        """When fatal section exceeds the budget, output must still respect max_len."""
        from desktop_app.app import _truncate_logs_for_report, _LOG_SEPARATOR

        # Simulate a deep recursion crash: huge fatal section (~5000 chars)
        init_block = f"Header\n{_LOG_SEPARATOR}\n"
        fatal_line = "Fatal Python error: maximum recursion depth exceeded\n"
        deep_stack = "\n".join(
            [f"  File \"module.py\", line {i} in func_{i}" for i in range(300)]
        )
        current_thread = f"\nCurrent thread 0x1234 (most recent call first):\n{deep_stack}\n"
        other_thread = "\nThread 0x5678 (most recent call first):\n  File \"t.py\", line 1\n"
        crash_log = init_block + fatal_line + current_thread + other_thread

        result = _truncate_logs_for_report(crash_log, 2000)

        # Must never exceed the budget
        assert len(result) <= 2000
        # The fatal error line itself should still be present
        assert "Fatal Python error: maximum recursion depth exceeded" in result

    def test_faulthandler_fatal_without_thread_headers(self):
        """Fatal error without any 'Thread 0x' headers should extract up to 500 chars."""
        from desktop_app.app import _extract_fatal_section

        fatal = "Fatal Python error: Aborted\n\nCurrent thread 0x1234 (most recent call first):\n  File \"x.py\", line 1 in main\n"
        result = _extract_fatal_section(fatal)

        assert "Fatal Python error: Aborted" in result
        assert "main" in result

    def test_faulthandler_extension_modules_without_total(self):
        """Extension modules line without '(total: N)' should use the fallback trim."""
        from desktop_app.app import _trim_extension_modules

        # No "(total: N)" suffix — should trigger the fallback regex
        ext_line = "Extension modules: " + ", ".join([f"mod_{i}" for i in range(100)]) + "\n"
        log = "Some log content\n" + ext_line

        result = _trim_extension_modules(log)

        # Should be trimmed (much shorter than original)
        assert len(result) < len(log)
        assert "... (trimmed)" in result
        # Should keep the first ~80 chars of modules
        assert "mod_0" in result
        # Should not contain later modules
        assert "mod_99" not in result

    def test_redaction_handles_multiple_sensitive_patterns(self):
        """Redaction should handle multiple types of sensitive data."""
        from jarvis.utils.redact import redact

        log_content = (
            "Config loaded:\n"
            "  email: admin@company.com\n"
            "  jwt_value: eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.test\n"
            "  password: secret123\n"
            "  hash: a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4\n"
        )

        redacted = redact(log_content)

        # Email should be redacted
        assert "admin@company.com" not in redacted
        assert "[REDACTED_EMAIL]" in redacted

        # JWT should be redacted (when not preceded by token=)
        assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in redacted
        assert "[REDACTED_JWT]" in redacted

        # Password assignment should be redacted
        assert "secret123" not in redacted
        assert "[REDACTED]" in redacted

        # Long hex string should be redacted
        assert "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4" not in redacted
        assert "[REDACTED_HEX]" in redacted


class TestDiaryIPCProtocol:
    """Tests for diary dialog IPC protocol parsing.

    Note: Qt tests require a QApplication which may conflict with pytest fixtures.
    These tests focus on the IPC protocol parsing logic.
    """

    def test_diary_ipc_prefix_constant(self):
        """Diary IPC prefix should be a valid string constant."""
        from desktop_app.diary_dialog import DIARY_IPC_PREFIX

        assert isinstance(DIARY_IPC_PREFIX, str)
        assert len(DIARY_IPC_PREFIX) > 0
        # Prefix should be unique enough to not conflict with normal log lines
        assert DIARY_IPC_PREFIX == "__DIARY__:"

    def test_ipc_event_format_is_parseable(self):
        """IPC event format should be valid JSON after prefix."""
        import json
        from desktop_app.diary_dialog import DIARY_IPC_PREFIX

        # Test various event types
        events = [
            {"type": "chunks", "data": ["chunk1", "chunk2"]},
            {"type": "token", "data": "hello"},
            {"type": "status", "data": "Writing..."},
            {"type": "complete", "data": True},
        ]

        for event in events:
            line = f"{DIARY_IPC_PREFIX}{json.dumps(event)}"
            # Should be parseable
            assert line.startswith(DIARY_IPC_PREFIX)
            json_str = line[len(DIARY_IPC_PREFIX):]
            parsed = json.loads(json_str)
            assert parsed == event

    def test_normal_log_lines_dont_match_prefix(self):
        """Normal daemon log lines should not start with IPC prefix."""
        from desktop_app.diary_dialog import DIARY_IPC_PREFIX

        # Common log patterns that should NOT be intercepted
        normal_logs = [
            "Starting Jarvis daemon...",
            "✓ Daemon started",
            "📝 Updating diary...",
            "🔄 Daemon shutting down...",
            "✅ Diary update complete",
            "",
            "DEBUG: some message",
        ]

        for log in normal_logs:
            assert not log.startswith(DIARY_IPC_PREFIX), f"Log line should not match prefix: {log}"


class TestDaemonExitLogMessage:
    """Tests for the DaemonThread exit log message logic.

    Verifies that a graceful stop (via request_stop) emits a success message,
    while an unexpected exit emits a warning message. Tests the guard logic
    directly to avoid importing the daemon module (which has heavy side effects).
    """

    def _simulate_exit_log(self, stop_requested):
        """Replicate the DaemonThread.run() exit log logic."""
        emitted = []

        def mock_emit(msg):
            emitted.append(msg)

        # Replicate the logic from app.py DaemonThread.run()
        if stop_requested:
            mock_emit("✅ Daemon stopped gracefully\n")
        else:
            mock_emit("⚠️ Daemon exited unexpectedly\n")

        return emitted

    def test_graceful_stop_emits_success_message(self):
        """When is_stop_requested() is True, should emit graceful stop message."""
        emitted = self._simulate_exit_log(stop_requested=True)

        assert len(emitted) == 1
        assert "gracefully" in emitted[0]
        assert "✅" in emitted[0]

    def test_unexpected_exit_emits_warning_message(self):
        """When is_stop_requested() is False, should emit unexpected exit message."""
        emitted = self._simulate_exit_log(stop_requested=False)

        assert len(emitted) == 1
        assert "unexpectedly" in emitted[0]
        assert "⚠️" in emitted[0]

    def test_graceful_stop_does_not_emit_warning(self):
        """Graceful stop should not contain 'unexpected' wording."""
        emitted = self._simulate_exit_log(stop_requested=True)
        assert "unexpected" not in emitted[0].lower()

    def test_unexpected_exit_does_not_emit_success(self):
        """Unexpected exit should not contain 'gracefully' wording."""
        emitted = self._simulate_exit_log(stop_requested=False)
        assert "gracefully" not in emitted[0].lower()


class TestSingleInstanceLock:
    """Tests for the single-instance locking mechanism.

    Focuses on the regression where 'w' mode truncated the lock file before
    the lock attempt, destroying the existing instance's PID.
    """

    def test_get_existing_instance_pid_reads_pid(self, tmp_path):
        """get_existing_instance_pid() should return the PID stored in the lock file."""
        from desktop_app.app import get_existing_instance_pid

        lock_file = tmp_path / "jarvis_desktop.lock"
        lock_file.write_bytes(b"12345")

        with patch("desktop_app.app.get_lock_file_path", return_value=lock_file):
            pid = get_existing_instance_pid()

        assert pid == 12345

    def test_get_existing_instance_pid_returns_none_when_empty(self, tmp_path):
        """get_existing_instance_pid() should return None for an empty lock file."""
        from desktop_app.app import get_existing_instance_pid

        lock_file = tmp_path / "jarvis_desktop.lock"
        lock_file.write_bytes(b"")

        with patch("desktop_app.app.get_lock_file_path", return_value=lock_file):
            pid = get_existing_instance_pid()

        assert pid is None

    def test_get_existing_instance_pid_returns_none_when_missing(self, tmp_path):
        """get_existing_instance_pid() should return None when the lock file is absent."""
        from desktop_app.app import get_existing_instance_pid

        lock_file = tmp_path / "jarvis_desktop.lock"

        with patch("desktop_app.app.get_lock_file_path", return_value=lock_file):
            pid = get_existing_instance_pid()

        assert pid is None

    def test_lock_file_not_truncated_on_failed_lock_attempt(self, tmp_path):
        """The existing PID must still be readable after a failed lock attempt.

        This is the core regression: opening with 'w' truncated the file before
        the lock call, so get_existing_instance_pid() returned None and the
        'close existing' flow broke with "Could not find existing instance PID."
        """
        from desktop_app.app import get_existing_instance_pid

        lock_file = tmp_path / "jarvis_desktop.lock"
        existing_pid = 99999
        lock_file.write_bytes(str(existing_pid).encode())

        # Simulate a failed lock attempt by opening the file in append+read binary
        # mode (the fixed mode) and then locking failure — the file must be intact.
        fh = open(lock_file, 'a+b')
        try:
            # Verify the file still has the original PID content after being
            # opened non-destructively.
            fh.seek(0)
            content = fh.read().decode().strip()
            assert content == str(existing_pid), (
                f"Lock file was truncated on open — PID {existing_pid} was lost. "
                "This reproduces the bug where 'w' mode destroyed the PID before "
                "the lock attempt completed."
            )
        finally:
            fh.close()

        with patch("desktop_app.app.get_lock_file_path", return_value=lock_file):
            pid = get_existing_instance_pid()

        assert pid == existing_pid, (
            "get_existing_instance_pid() should still return the existing PID "
            "after a failed lock attempt."
        )

    def test_acquire_lock_writes_current_pid(self, tmp_path):
        """acquire_single_instance_lock() should write the current process PID."""
        import desktop_app.app as app_module

        lock_file = tmp_path / "jarvis_desktop.lock"
        original_handle = app_module._lock_file_handle

        try:
            with patch("desktop_app.app.get_lock_file_path", return_value=lock_file):
                result = app_module.acquire_single_instance_lock()

            assert result is True
            # PID should be readable from a separate handle because the lock
            # is at _LOCK_OFFSET, not at byte 0.
            content = lock_file.read_text().strip()
            assert content == str(os.getpid()), (
                f"Lock file should contain current PID {os.getpid()}, got {content!r}"
            )
        finally:
            # Release lock so the file handle is closed
            if app_module._lock_file_handle and app_module._lock_file_handle is not original_handle:
                try:
                    app_module._lock_file_handle.close()
                except Exception:
                    pass
                app_module._lock_file_handle = original_handle

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows-specific lock test")
    def test_lock_blocks_second_process_and_pid_readable(self, tmp_path):
        """On Windows, the lock must block a second process while keeping the PID readable."""
        import desktop_app.app as app_module
        import subprocess

        lock_file = tmp_path / "jarvis_desktop.lock"
        original_handle = app_module._lock_file_handle

        try:
            with patch("desktop_app.app.get_lock_file_path", return_value=lock_file):
                result = app_module.acquire_single_instance_lock()
            assert result is True

            # Child process: try to acquire the same lock and read the PID
            child_code = '''
import msvcrt, sys
LOCK_OFFSET = 1024
lock_path = r"""''' + str(lock_file) + '''"""
fh = open(lock_path, "a+b")
fh.seek(LOCK_OFFSET)
try:
    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    print("LOCK_ACQUIRED")
except OSError:
    print("LOCK_BLOCKED")
fh.close()
try:
    pid = open(lock_path).read().strip()
    print("PID_READ=" + pid)
except Exception as e:
    print("PID_FAILED=" + str(e))
'''
            proc = subprocess.run(
                [sys.executable, "-c", child_code],
                capture_output=True, text=True, timeout=10,
            )
            lines = proc.stdout.strip().splitlines()
            assert "LOCK_BLOCKED" in lines, (
                f"Child should have been blocked from acquiring lock, got: {lines}"
            )
            pid_line = [l for l in lines if l.startswith("PID_READ=")]
            assert pid_line, f"Child should have read the PID, got: {lines}"
            assert pid_line[0] == f"PID_READ={os.getpid()}"
        finally:
            if app_module._lock_file_handle and app_module._lock_file_handle is not original_handle:
                try:
                    app_module._lock_file_handle.close()
                except Exception:
                    pass
                app_module._lock_file_handle = original_handle


class TestCudaRecoveryAction:
    """The tray exposes a 'Reinstall GPU libraries' action when the user has an
    NVIDIA GPU but the runtime CUDA probe failed. The recovery flow is the only
    way to retry the CUDA download from the user's perspective: the original
    Inno Setup task only fires once, and the marker file used to prevent
    re-runs even after a half-successful install.

    These tests cover the platform-gating logic and the command-line shape so
    we can change the implementation without breaking the contract.
    """

    def test_action_hidden_off_windows(self):
        from desktop_app.cuda_recovery import cuda_recovery_action

        with patch("sys.platform", "darwin"):
            assert cuda_recovery_action(install_root=Path("/fake")) is None

        with patch("sys.platform", "linux"):
            assert cuda_recovery_action(install_root=Path("/fake")) is None

    def test_action_hidden_when_no_nvidia_gpu(self, tmp_path):
        from desktop_app.cuda_recovery import cuda_recovery_action

        # No nvcuda.dll, no NVIDIA driver -> no point offering the action.
        with patch("sys.platform", "win32"), patch(
            "desktop_app.cuda_recovery._has_nvidia_driver", return_value=False
        ):
            assert cuda_recovery_action(install_root=tmp_path) is None

    def test_action_hidden_when_install_script_missing(self, tmp_path):
        from desktop_app.cuda_recovery import cuda_recovery_action

        # On dev machines (running from source) the Inno Setup-bundled script
        # does not exist; the menu action would be a dead button.
        with patch("sys.platform", "win32"), patch(
            "desktop_app.cuda_recovery._has_nvidia_driver", return_value=True
        ):
            assert cuda_recovery_action(install_root=tmp_path) is None

    def test_action_present_when_windows_gpu_and_script_exist(self, tmp_path):
        from desktop_app.cuda_recovery import cuda_recovery_action

        script = tmp_path / "install_cuda.ps1"
        script.write_text("# placeholder\n", encoding="utf-8")

        with patch("sys.platform", "win32"), patch(
            "desktop_app.cuda_recovery._has_nvidia_driver", return_value=True
        ):
            action = cuda_recovery_action(install_root=tmp_path)

        assert action is not None
        assert action.script_path == script
        assert action.target_dir == tmp_path / "cuda"
        assert "Reinstall GPU libraries" in action.label
        # Command is what gets handed to ShellExecute / subprocess; the test
        # pins the structure so we don't accidentally drop -ExecutionPolicy
        # Bypass and silently fail under restricted policies.
        assert action.executable.lower().endswith("powershell.exe")
        assert "-ExecutionPolicy" in action.arguments
        assert "Bypass" in action.arguments
        assert "-File" in action.arguments
        assert str(script) in action.arguments
        assert str(tmp_path / "cuda") in action.arguments
        assert "-LogPath" in action.arguments

    def test_quote_arg_handles_trailing_backslash(self):
        """Trailing backslashes inside quoted args must not eat the closing quote.

        Windows argv parsing collapses 2n backslashes before a `"` into n
        backslashes plus a string terminator, so a path like
        `C:\\Program Files\\Jarvis\\` quoted naively becomes
        `"C:\\Program Files\\Jarvis\\"` which CommandLineToArgvW reads as
        `C:\\Program Files\\Jarvis"` — quote eaten, next arg fused on. The
        canonical fix is to double trailing backslashes.
        """
        from desktop_app.cuda_recovery import _quote_arg

        # Trailing backslash + space gets doubled inside the quotes.
        result = _quote_arg(r"C:\Program Files\Jarvis\\")
        assert result.endswith('\\\\\\\\"'), (
            f"trailing backslashes must be doubled before the closing quote; got {result!r}"
        )
        # An embedded quote escapes correctly.
        assert _quote_arg('a"b') == '"a\\"b"'
        # Plain paths with spaces get the simple quoted form.
        assert _quote_arg(r"C:\Users\me\file") == r"C:\Users\me\file"
        assert _quote_arg(r"C:\Program Files\App") == r'"C:\Program Files\App"'
        # Empty string round-trips to "" so ShellExecute doesn't drop the slot.
        assert _quote_arg("") == '""'

    def test_run_uses_elevation_on_windows(self, tmp_path):
        """The script writes into Program Files; without elevation it silently
        no-ops. Make sure the run path requests UAC explicitly."""
        from desktop_app.cuda_recovery import CudaRecoveryAction, run_action

        action = CudaRecoveryAction(
            label="Reinstall GPU libraries",
            script_path=tmp_path / "install_cuda.ps1",
            target_dir=tmp_path / "cuda",
            executable=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            arguments=[
                "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(tmp_path / "install_cuda.ps1"),
                "-TargetDir", str(tmp_path / "cuda"),
                "-LogPath", str(tmp_path / "cuda" / "install.log"),
            ],
        )
        action.script_path.write_text("# placeholder\n", encoding="utf-8")

        captured = {}

        def fake_shell_execute(hwnd, verb, file, params, directory, show):
            captured["verb"] = verb
            captured["file"] = file
            captured["params"] = params
            return 42  # ShellExecuteW returns >32 on success

        with patch("sys.platform", "win32"), patch(
            "desktop_app.cuda_recovery._shell_execute", side_effect=fake_shell_execute
        ):
            run_action(action)

        assert captured.get("verb") == "runas", (
            "must request UAC elevation; install_cuda.ps1 writes to Program Files"
        )
        assert captured["file"].lower().endswith("powershell.exe")
        # The argument string should reference the script and the target dir.
        assert "install_cuda.ps1" in captured["params"]
        assert "-LogPath" in captured["params"]


class TestMemoryViewerModulePath:
    """Tests to verify memory viewer module references are valid.

    These tests catch issues like wrong module paths in subprocess calls
    without requiring actual GUI/server components.
    """

    def test_memory_viewer_module_is_importable(self):
        """The module used for subprocess mode should be importable."""
        import importlib

        pytest.importorskip("flask")

        # This is the module path used in MemoryViewerWindow.start_server()
        # If this fails, the subprocess command will fail at runtime
        module = importlib.import_module("desktop_app.memory_viewer")
        assert hasattr(module, "app"), "memory_viewer should have Flask 'app' attribute"
        assert hasattr(module, "main"), "memory_viewer should have 'main' function"

    def test_memory_viewer_subprocess_module_runs(self):
        """The module should be runnable with python -m (with correct PYTHONPATH)."""
        pytest.importorskip("flask")

        # Set PYTHONPATH the same way start_server() does
        src_path = Path(__file__).parent.parent / "src"
        env = os.environ.copy()
        env["PYTHONPATH"] = str(src_path)

        # Test that the module can at least be imported in subprocess
        result = subprocess.run(
            [sys.executable, "-c", "import desktop_app.memory_viewer"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        assert result.returncode == 0, f"Module import failed: {result.stderr}"

    def test_memory_viewer_module_path_matches_code(self):
        """Verify the module path in start_server matches the actual location."""
        import re
        from pathlib import Path

        # Read the actual code to find the module path used
        app_py = Path(__file__).parent.parent / "src" / "desktop_app" / "app.py"
        content = app_py.read_text(encoding="utf-8")

        # Find the subprocess module path
        match = re.search(r'"-m",\s*"([^"]+)"', content)
        assert match, "Could not find subprocess module path in app.py"

        module_path = match.group(1)
        assert module_path == "desktop_app.memory_viewer", (
            f"Module path should be 'desktop_app.memory_viewer', found '{module_path}'"
        )


class TestDaemonSmokeTest:
    """Tests for the --smoke-test flag on the daemon entry point."""

    def test_smoke_test_prints_marker_and_returns(self):
        """daemon.main(smoke_test=True) prints SMOKE_TEST_INIT_OK and returns."""
        from unittest.mock import patch, MagicMock
        import io

        # Mock all heavy dependencies so the smoke test path runs without
        # needing a real database, Whisper model, TTS engine, etc.
        with patch("jarvis.daemon.load_settings") as mock_load, \
             patch("jarvis.daemon.Database") as mock_db, \
             patch("jarvis.daemon.start_mcp_discovery"), \
             patch("jarvis.daemon.DialogueMemory") as mock_dm, \
             patch("jarvis.daemon.get_location_context", return_value="Location: Test"), \
             patch("jarvis.daemon.create_tts_engine") as mock_tts, \
             patch("jarvis.daemon.VoiceListener") as mock_vl, \
             patch("jarvis.memory.graph.GraphMemoryStore") as mock_graph:

            from tests.conftest import MockConfig
            mock_load.return_value = MockConfig(db_path=":memory:")

            mock_db_instance = MagicMock()
            mock_db.return_value = mock_db_instance

            mock_dm_instance = MagicMock()
            mock_dm.return_value = mock_dm_instance

            mock_tts_instance = MagicMock()
            mock_tts_instance.enabled = False
            mock_tts.return_value = mock_tts_instance

            mock_vl_instance = MagicMock()
            mock_vl.return_value = mock_vl_instance

            mock_graph_instance = MagicMock()
            mock_graph_instance.migrate_legacy_shape.return_value = False
            mock_graph.return_value = mock_graph_instance

            # Capture stdout
            captured = io.StringIO()
            with patch("sys.stdout", captured):
                from jarvis.daemon import main
                main(smoke_test=True)

            output = captured.getvalue()
            assert "SMOKE_TEST_INIT_OK" in output, (
                f"Expected SMOKE_TEST_INIT_OK marker in output, got:\n{output}"
            )
            # Verify cleanup happened
            mock_db_instance.close.assert_called_once()

    def test_normal_mode_does_not_print_marker(self):
        """daemon.main(smoke_test=False) does NOT print SMOKE_TEST_INIT_OK."""
        # This test verifies the smoke test marker is exclusive to smoke_test mode.
        # We mock enough to reach the branching point but the main loop would
        # block forever, so we raise an exception right before it.
        from unittest.mock import patch, MagicMock
        import io

        class StopBeforeMainLoop(Exception):
            pass

        with patch("jarvis.daemon.load_settings") as mock_load, \
             patch("jarvis.daemon.Database") as mock_db, \
             patch("jarvis.daemon.start_mcp_discovery"), \
             patch("jarvis.webchat.runtime.start", return_value=None), \
             patch("jarvis.daemon.DialogueMemory") as mock_dm, \
             patch("jarvis.daemon.get_location_context", return_value="Location: Test"), \
             patch("jarvis.daemon.create_tts_engine") as mock_tts, \
             patch("jarvis.daemon.VoiceListener") as mock_vl, \
             patch("jarvis.memory.graph.GraphMemoryStore") as mock_graph, \
             patch("jarvis.daemon._wait_for_stop", side_effect=StopBeforeMainLoop()):

            from tests.conftest import MockConfig
            mock_load.return_value = MockConfig(db_path=":memory:")

            mock_db_instance = MagicMock()
            mock_db.return_value = mock_db_instance

            mock_dm_instance = MagicMock()
            mock_dm.return_value = mock_dm_instance

            mock_tts_instance = MagicMock()
            mock_tts_instance.enabled = False
            mock_tts.return_value = mock_tts_instance

            mock_vl_instance = MagicMock()
            mock_vl.return_value = mock_vl_instance

            mock_graph_instance = MagicMock()
            mock_graph_instance.migrate_legacy_shape.return_value = False
            mock_graph.return_value = mock_graph_instance

            captured = io.StringIO()
            with patch("sys.stdout", captured):
                from jarvis.daemon import main
                try:
                    main(smoke_test=False)
                except StopBeforeMainLoop:
                    pass

            output = captured.getvalue()
            assert "SMOKE_TEST_INIT_OK" not in output, (
                "SMOKE_TEST_INIT_OK should not appear in normal mode"
            )
            assert "✓ Daemon started" in output, (
                f"Expected normal startup output, got:\n{output}"
            )


class TestDesktopSmokeTest:
    """Tests for the --smoke-test flag on the desktop app entry point."""

    def test_smoke_test_main_calls_daemon_with_smoke_flag(self):
        """_smoke_test_main() calls daemon_main(smoke_test=True)."""
        from unittest.mock import patch, MagicMock

        mock_qapp = MagicMock()
        mock_qapp.instance.return_value = mock_qapp

        with patch("PyQt6.QtWidgets.QApplication", mock_qapp), \
             patch("jarvis.daemon.main") as mock_daemon_main:

            from desktop_app.app import _smoke_test_main
            result = _smoke_test_main()

            mock_daemon_main.assert_called_once_with(smoke_test=True)
            assert result == 0

    def test_smoke_test_main_prints_pass_on_success(self):
        """_smoke_test_main() prints SMOKE_TEST_PASSED when daemon succeeds."""
        from unittest.mock import patch, MagicMock
        import io

        mock_qapp = MagicMock()
        mock_qapp.instance.return_value = mock_qapp

        with patch("PyQt6.QtWidgets.QApplication", mock_qapp), \
             patch("jarvis.daemon.main") as mock_daemon_main:

            mock_daemon_main.return_value = None

            captured = io.StringIO()
            with patch("sys.stdout", captured):
                from desktop_app.app import _smoke_test_main
                result = _smoke_test_main()

            output = captured.getvalue()
            assert "SMOKE_TEST_PASSED" in output, (
                f"Expected SMOKE_TEST_PASSED in output, got:\n{output}"
            )
            assert result == 0

    def test_smoke_test_main_returns_1_on_daemon_failure(self):
        """_smoke_test_main() returns 1 when daemon_main raises."""
        from unittest.mock import patch, MagicMock

        mock_qapp = MagicMock()
        mock_qapp.instance.return_value = mock_qapp

        with patch("PyQt6.QtWidgets.QApplication", mock_qapp), \
             patch("jarvis.daemon.main", side_effect=RuntimeError("Simulated init failure")):

            from desktop_app.app import _smoke_test_main
            result = _smoke_test_main()

            assert result == 1, f"Expected exit code 1 on failure, got {result}"

    def test_main_routes_smoke_test_flag(self):
        """main() detects --smoke-test and calls _smoke_test_main()."""
        from unittest.mock import patch

        # The smoke test flag detection is a simple string check in sys.argv.
        # We test it by patching _smoke_test_main to verify it is called.
        with patch("desktop_app.app.sys.argv", ["Jarvis.exe", "--smoke-test"]), \
             patch("desktop_app.app._smoke_test_main", return_value=42) as mock_smoke:

            from desktop_app.app import main
            result = main()

            mock_smoke.assert_called_once()
            assert result == 42  # return value propagated from _smoke_test_main


@pytest.mark.unit
class TestRuntimeStatusDialog:
    """The runtime-status dialog renders the snapshot as a structured,
    themed dialog rather than a plain text blob."""

    def _snapshot(self):
        from desktop_app.app import RuntimeStatusSnapshot

        return RuntimeStatusSnapshot(
            daemon_state="Listening",
            daemon_mode="subprocess",
            daemon_pid=12345,
            ollama_needed=True,
            ollama_running=True,
            ollama_version="0.9.1",
            ollama_owner="Jarvis",
            ollama_launch_method="serve",
            low_power_mode=True,
            llm_provider="ollama",
            chat_model="gemma4:e2b",
            embedding_provider="ollama",
            embedding_model="nomic-embed-text",
            mcp_count=2,
        )

    def test_rows_cover_every_snapshot_field(self):
        from desktop_app.app import _runtime_status_rows

        snapshot = self._snapshot()
        rows = _runtime_status_rows(snapshot)

        by_key = {key: value for _section, key, value in rows}
        assert by_key["State"] == "Listening"
        assert by_key["Mode"] == "subprocess"
        assert by_key["PID"] == "12345"
        assert by_key["Low Power Mode"] == "On"
        assert by_key["Running"] == "Yes (0.9.1)"
        assert by_key["Owner"] == "Jarvis"
        assert by_key["Chat"] == "gemma4:e2b"
        assert by_key["Embeddings"] == "ollama / nomic-embed-text"
        assert by_key["Configured servers"] == "2"
        sections = [section for section, _key, _value in rows]
        assert sections == ["Assistant"] * 4 + ["Ollama"] * 4 + ["Models"] * 3 + ["MCP"] * 1

    def test_format_keeps_the_scannable_text_layout(self):
        """The text formatter keeps a section header line followed by indented key/value rows."""
        from desktop_app.app import _format_runtime_status

        text = _format_runtime_status(self._snapshot())
        assert text.startswith("Runtime Status")
        assert "\nAssistant\n  State: Listening" in text
        assert "  Low Power Mode: On" in text
        assert "\nOllama\n  Needed: Yes\n  Running: Yes (0.9.1)" in text
        assert "\nMCP\n  Configured servers: 2" in text

    def test_dialog_renders_sections_and_values(self, qapp):
        from desktop_app.app import RuntimeStatusDialog
        from PyQt6.QtWidgets import QLabel, QPushButton

        dialog = RuntimeStatusDialog(self._snapshot())

        texts = [lbl.text() for lbl in dialog.findChildren(QLabel)]
        assert "Runtime Status" in texts
        assert "Assistant" in texts
        assert "Ollama" in texts
        assert "Models" in texts
        assert "MCP" in texts
        assert "gemma4:e2b" in texts
        assert "Yes (0.9.1)" in texts

        # The dialog must be closable via its Close button.
        close_btn = [
            b for b in dialog.findChildren(QPushButton) if b.text() == "Close"
        ]
        assert close_btn, "dialog must expose a Close button"


class TestListeningWindowVisibility:
    """Starting or stopping the assistant must never change the visibility
    of the log viewer or the face window.

    The launch hook owns the initial visibility. The tray offers Help > Logs
    and Show Jarvis / Hide Jarvis. The diary dialog leaves those windows alone.
    """

    def _tray_for_start(self, monkeypatch):
        import desktop_app.app as app_mod

        tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
        tray.is_bundled = False
        tray.daemon_process = None
        tray.daemon_thread = None
        tray.is_listening = False
        tray.log_viewer = MagicMock()
        tray.face_window = MagicMock()
        tray.memory_viewer = MagicMock()
        tray.log_reader_threads = []
        tray.log_signals = MagicMock()
        tray.tray_icon = MagicMock()
        tray._notifications = MagicMock()
        tray.toggle_action = MagicMock()
        tray.status_action = MagicMock()
        tray.app = MagicMock()
        tray.update_icon = MagicMock()
        tray._set_chat_daemon_status = MagicMock()
        tray._daemon_stop_expected = False

        fake_proc = MagicMock()
        fake_proc.pid = 4242
        fake_proc.stdout = MagicMock()
        fake_proc.stdin = MagicMock()
        monkeypatch.setattr(
            app_mod.subprocess, "Popen", MagicMock(return_value=fake_proc)
        )
        # No real reader thread in a unit test.
        monkeypatch.setattr(app_mod.threading, "Thread", MagicMock())
        return tray

    def test_start_daemon_does_not_show_log_viewer(self, qapp, monkeypatch):
        tray = self._tray_for_start(monkeypatch)
        tray.start_daemon()
        assert tray.is_listening is True
        tray.log_viewer.show.assert_not_called()
        tray.log_viewer.raise_.assert_not_called()
        tray.log_viewer.activateWindow.assert_not_called()

    def test_start_daemon_does_not_show_face_window(self, qapp, monkeypatch):
        tray = self._tray_for_start(monkeypatch)
        tray.start_daemon()
        assert tray.is_listening is True
        tray.face_window.show.assert_not_called()
        tray.face_window.raise_.assert_not_called()

    def _tray_for_stop_bundled(self, monkeypatch):
        import desktop_app.app as app_mod

        tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
        tray.is_bundled = True
        tray.is_listening = True
        tray.daemon_process = None
        tray.daemon_thread = MagicMock()
        tray.daemon_thread.isFinished.return_value = True
        tray.log_viewer = MagicMock()
        tray.face_window = MagicMock()
        tray.log_signals = MagicMock()
        tray.tray_icon = MagicMock()
        tray._notifications = MagicMock()
        tray.toggle_action = MagicMock()
        tray.status_action = MagicMock()
        tray.app = MagicMock()
        tray.update_icon = MagicMock()
        tray._set_chat_daemon_status = MagicMock()
        tray._daemon_stop_expected = False

        fake_dialog = MagicMock()
        monkeypatch.setattr(app_mod, "DiaryUpdateDialog", MagicMock(return_value=fake_dialog))
        monkeypatch.setattr("jarvis.daemon.set_diary_update_callbacks", MagicMock())
        monkeypatch.setattr("jarvis.daemon.request_stop", MagicMock())
        monkeypatch.setattr(app_mod.time, "sleep", MagicMock())
        return tray, fake_dialog

    def test_stop_daemon_bundled_does_not_hide_windows(self, qapp, monkeypatch):
        tray, fake_dialog = self._tray_for_stop_bundled(monkeypatch)
        tray.stop_daemon(show_diary_dialog=True)
        assert tray.is_listening is False
        # The diary dialog still appears...
        fake_dialog.show.assert_called_once()
        # ...but the log/face windows keep their current visibility.
        tray.face_window.hide.assert_not_called()
        tray.log_viewer.hide.assert_not_called()

    def _tray_for_stop_subprocess(self, monkeypatch):
        import desktop_app.app as app_mod

        tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
        tray.is_bundled = False
        tray.is_listening = True
        tray.daemon_thread = None
        tray.log_viewer = MagicMock()
        tray.face_window = MagicMock()
        tray.log_signals = MagicMock()
        tray.tray_icon = MagicMock()
        tray._notifications = MagicMock()
        tray.toggle_action = MagicMock()
        tray.status_action = MagicMock()
        tray.app = MagicMock()
        tray.update_icon = MagicMock()
        tray._set_chat_daemon_status = MagicMock()
        tray._daemon_stop_expected = False

        fake_proc = MagicMock()
        fake_proc.poll.return_value = 0  # process already exited
        fake_proc.stdin = MagicMock()
        tray.daemon_process = fake_proc

        fake_dialog = MagicMock()
        monkeypatch.setattr(app_mod, "DiaryUpdateDialog", MagicMock(return_value=fake_dialog))
        monkeypatch.setattr(app_mod.time, "sleep", MagicMock())
        return tray, fake_dialog

    def _patch_face_state(self, monkeypatch):
        """Monkeypatch get_jarvis_state with a mock state manager.

        The face reset goes through the module-level singleton factory
        (not the tray's face_window widget), so tests assert on the state
        manager that factory returns.
        """
        import desktop_app.face_widget as face_widget_mod
        from desktop_app.face_widget import JarvisState

        fake_state = MagicMock()
        monkeypatch.setattr(
            face_widget_mod,
            "get_jarvis_state",
            MagicMock(return_value=fake_state),
        )
        return fake_state, JarvisState

    def test_stop_daemon_bundled_puts_face_asleep(self, qapp, monkeypatch):
        """Stopping via the tray toggle puts the face back to sleep (bundled)."""
        tray, fake_dialog = self._tray_for_stop_bundled(monkeypatch)
        fake_state, JarvisState = self._patch_face_state(monkeypatch)
        tray.stop_daemon(show_diary_dialog=True)
        assert tray.is_listening is False
        fake_state.set_state.assert_called_once_with(JarvisState.ASLEEP)

    def test_stop_daemon_subprocess_puts_face_asleep(self, qapp, monkeypatch):
        """Stopping via the tray toggle puts the face back to sleep (subprocess)."""
        tray, fake_dialog = self._tray_for_stop_subprocess(monkeypatch)
        fake_state, JarvisState = self._patch_face_state(monkeypatch)
        tray.stop_daemon(show_diary_dialog=True)
        assert tray.is_listening is False
        fake_state.set_state.assert_called_once_with(JarvisState.ASLEEP)

    def test_check_daemon_status_subprocess_crash_puts_face_asleep(self, qapp, monkeypatch):
        """An unexpected subprocess exit also puts the face back to sleep."""
        import desktop_app.app as app_mod

        tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
        tray.is_bundled = False
        tray.is_listening = True
        tray.daemon_thread = None
        fake_proc = MagicMock()
        fake_proc.poll.return_value = 1  # process exited with an error
        tray.daemon_process = fake_proc
        tray.log_viewer = MagicMock()
        tray.face_window = MagicMock()
        tray.log_signals = MagicMock()
        tray.tray_icon = MagicMock()
        tray._notifications = MagicMock()
        tray.toggle_action = MagicMock()
        tray.status_action = MagicMock()
        tray.update_icon = MagicMock()
        tray._set_chat_daemon_status = MagicMock()

        fake_state, JarvisState = self._patch_face_state(monkeypatch)
        tray.check_daemon_status()
        assert tray.is_listening is False
        fake_state.set_state.assert_called_once_with(JarvisState.ASLEEP)

    def test_stop_daemon_subprocess_does_not_hide_windows(self, qapp, monkeypatch):
        tray, fake_dialog = self._tray_for_stop_subprocess(monkeypatch)
        tray.stop_daemon(show_diary_dialog=True)
        assert tray.is_listening is False
        # The diary dialog still appears...
        fake_dialog.show.assert_called_once()
        # ...but the log/face windows keep their current visibility.
        tray.face_window.hide.assert_not_called()
        tray.log_viewer.hide.assert_not_called()

    def test_launch_flow_wires_launch_windows_after_daemon_start(self):
        """main() still auto-opens the windows on launch, but through the
        launch hook rather than inside start_daemon (which stays
        visibility-neutral)."""
        import inspect
        from desktop_app.app import main

        source = inspect.getsource(main)
        show_idx = source.index("show_launch_windows")
        start_idx = source.index("start_daemon")
        assert show_idx > start_idx, (
            "the launch windows must open after the daemon auto-start"
        )


@pytest.fixture
def existing_install():
    """A settings file means ``main()`` does not open first-time setup."""
    from jarvis.config import default_config_path

    default_config_path().write_text("{}", encoding="utf-8")


@pytest.mark.usefixtures("existing_install")
class TestStartupWizardProviderSwitch:
    """Switching to an OpenAI-compatible server in the Setup Wizard during startup
    must reload provider flags so Jarvis starts instead of exiting."""

    def test_switching_to_openai_compat_after_ollama_timeout_starts_jarvis(
        self, qapp, monkeypatch
    ):
        import desktop_app.app as app_mod
        import desktop_app.setup_wizard as wiz
        import desktop_app.splash_screen as splash_mod
        import desktop_app.updater as updater
        import jarvis.config as config_mod
        import time

        state = {"provider": "ollama"}
        events = []

        def fake_load_settings():
            if state["provider"] == "openai_compatible":
                return SimpleNamespace(
                    llm_provider="openai_compatible",
                    embedding_provider="openai_compatible",
                    llm_base_url="http://127.0.0.1:1234/v1",
                    llm_chat_model="local-model",
                )
            return SimpleNamespace(
                llm_provider="ollama",
                embedding_provider="",
                llm_base_url="http://127.0.0.1:11434",
                ollama_chat_model="gemma4:e2b",
            )

        def fake_wizard():
            events.append("wizard")
            state["provider"] = "openai_compatible"
            return True

        class FakeSplash:
            def show(self): pass
            def hide(self): pass
            def isVisible(self): return True
            def set_status(self, _text): pass
            def close_splash(self): events.append("close_splash")

        class FakeTray:
            def __init__(self, ollama_runtime_ownership=None):
                events.append("tray_created")
                self.log_viewer = SimpleNamespace(append_desktop_startup=lambda _lines: None)

            def start_daemon(self):
                events.append("start_daemon")

            def show_launch_windows(self):
                events.append("show_launch_windows")

            def run(self):
                events.append("run")
                return 0

        class FakeProcess:
            pid = 99999
            returncode = None
            def poll(self): return None

        fake_clock = [0.0]
        def fake_sleep(dt):
            fake_clock[0] += 15.0  # finish the 15 s wait immediately

        monkeypatch.setattr(app_mod.sys, "argv", ["jarvis"])
        monkeypatch.setattr(app_mod, "acquire_single_instance_lock", lambda: True)
        monkeypatch.setattr(app_mod, "check_previous_crash", lambda: None)
        monkeypatch.setattr(app_mod, "setup_crash_logging", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_started", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_clean_exit", lambda: None)
        monkeypatch.setattr(app_mod, "apply_application_theme", lambda _app: None)
        monkeypatch.setattr(app_mod, "confirm_launch_location", lambda: True)
        monkeypatch.setattr(updater, "reconcile_pending_update", lambda: None)
        monkeypatch.setattr(splash_mod, "SplashScreen", FakeSplash)
        monkeypatch.setattr(wiz, "should_show_setup_wizard", lambda: False)
        monkeypatch.setattr(wiz, "check_ollama_cli", lambda: (True, "ollama"))
        monkeypatch.setattr(wiz, "check_ollama_server", lambda **_: (False, None))
        monkeypatch.setattr(wiz, "get_required_models", lambda: ["gemma4:e2b"])
        monkeypatch.setattr(wiz, "check_installed_models", lambda _p=None: [])
        monkeypatch.setattr(wiz, "resolve_ollama_path", lambda: "ollama")
        monkeypatch.setattr(config_mod, "load_settings", fake_load_settings)
        monkeypatch.setattr(app_mod.subprocess, "Popen", lambda *a, **k: FakeProcess())
        monkeypatch.setattr(time, "sleep", fake_sleep)
        monkeypatch.setattr(app_mod, "_run_setup_wizard", fake_wizard)
        monkeypatch.setattr(app_mod, "_warn_if_unsupported_model", lambda _s, _setup: events.append("unsupported_check") or False)
        monkeypatch.setattr(app_mod, "JarvisSystemTray", FakeTray)

        rc = app_mod.main()

        assert rc == 0
        assert "wizard" in events
        assert "tray_created" in events
        assert "start_daemon" in events
        assert "run" in events
        assert "unsupported_check" not in events

    def test_switching_to_openai_compat_in_missing_models_wizard_skips_ollama_checks(
        self, qapp, monkeypatch
    ):
        import desktop_app.app as app_mod
        import desktop_app.setup_wizard as wiz
        import desktop_app.splash_screen as splash_mod
        import desktop_app.updater as updater
        import jarvis.config as config_mod

        state = {"provider": "ollama"}
        events = []

        def fake_load_settings():
            if state["provider"] == "openai_compatible":
                return SimpleNamespace(
                    llm_provider="openai_compatible",
                    embedding_provider="openai_compatible",
                    llm_base_url="http://127.0.0.1:1234/v1",
                    llm_chat_model="local-model",
                )
            return SimpleNamespace(
                llm_provider="ollama",
                embedding_provider="",
                llm_base_url="http://127.0.0.1:11434",
                ollama_chat_model="gemma4:e2b",
            )

        def fake_wizard():
            events.append("wizard")
            state["provider"] = "openai_compatible"
            return True

        class FakeSplash:
            def show(self): pass
            def hide(self): pass
            def isVisible(self): return True
            def set_status(self, _text): pass
            def close_splash(self): events.append("close_splash")

        class FakeTray:
            def __init__(self, ollama_runtime_ownership=None):
                events.append("tray_created")
                self.log_viewer = SimpleNamespace(append_desktop_startup=lambda _lines: None)

            def start_daemon(self):
                events.append("start_daemon")

            def show_launch_windows(self): pass
            def run(self): return 0

        monkeypatch.setattr(app_mod.sys, "argv", ["jarvis"])
        monkeypatch.setattr(app_mod, "acquire_single_instance_lock", lambda: True)
        monkeypatch.setattr(app_mod, "check_previous_crash", lambda: None)
        monkeypatch.setattr(app_mod, "setup_crash_logging", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_started", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_clean_exit", lambda: None)
        monkeypatch.setattr(app_mod, "apply_application_theme", lambda _app: None)
        monkeypatch.setattr(app_mod, "confirm_launch_location", lambda: True)
        monkeypatch.setattr(updater, "reconcile_pending_update", lambda: None)
        monkeypatch.setattr(splash_mod, "SplashScreen", FakeSplash)
        monkeypatch.setattr(wiz, "should_show_setup_wizard", lambda: False)
        monkeypatch.setattr(wiz, "check_ollama_server", lambda **_: (True, "0.5.0"))
        monkeypatch.setattr(wiz, "get_required_models", lambda: ["gemma4:e2b"])
        monkeypatch.setattr(wiz, "check_installed_models", lambda _p=None: [])
        monkeypatch.setattr(wiz, "resolve_ollama_path", lambda: "ollama")
        monkeypatch.setattr(config_mod, "load_settings", fake_load_settings)
        monkeypatch.setattr(app_mod, "_run_setup_wizard", fake_wizard)
        monkeypatch.setattr(app_mod, "_warn_if_unsupported_model", lambda _s, _setup: events.append("unsupported_check") or False)
        monkeypatch.setattr(app_mod, "JarvisSystemTray", FakeTray)

        rc = app_mod.main()

        assert rc == 0
        assert "wizard" in events
        assert "start_daemon" in events
        assert "unsupported_check" not in events


@pytest.mark.usefixtures("existing_install")
class TestStartupVramCheck:
    """The startup VRAM fallback must read ollama_chat_model from _provider_cfg, not an undefined cfg."""

    def test_vram_check_uses_provider_cfg_ollama_chat_model_fallback(self, qapp, monkeypatch):
        import desktop_app.app as app_mod
        import desktop_app.setup_wizard as wiz
        import desktop_app.splash_screen as splash_mod
        import desktop_app.updater as updater
        import jarvis.config as config_mod
        import jarvis.utils.vram as vram_mod

        seen = []

        class FakeSplash:
            def show(self): pass
            def hide(self): pass
            def isVisible(self): return True
            def set_status(self, _text): pass
            def close_splash(self): pass

        class FakeTray:
            def __init__(self, ollama_runtime_ownership=None):
                self.log_viewer = SimpleNamespace(append_desktop_startup=lambda _lines: None)

            def start_daemon(self): pass
            def show_launch_windows(self): pass
            def run(self): return 0

        monkeypatch.setattr(app_mod.sys, "argv", ["jarvis"])
        monkeypatch.setattr(app_mod, "acquire_single_instance_lock", lambda: True)
        monkeypatch.setattr(app_mod, "check_previous_crash", lambda: None)
        monkeypatch.setattr(app_mod, "setup_crash_logging", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_started", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_clean_exit", lambda: None)
        monkeypatch.setattr(app_mod, "apply_application_theme", lambda _app: None)
        monkeypatch.setattr(app_mod, "confirm_launch_location", lambda: True)
        monkeypatch.setattr(updater, "reconcile_pending_update", lambda: None)
        monkeypatch.setattr(splash_mod, "SplashScreen", FakeSplash)
        monkeypatch.setattr(wiz, "should_show_setup_wizard", lambda: False)
        monkeypatch.setattr(wiz, "check_ollama_server", lambda **_: (True, "0.5.0"))
        monkeypatch.setattr(wiz, "get_required_models", lambda: ["qwen3.5:27b"])
        monkeypatch.setattr(wiz, "check_installed_models", lambda _p=None: ["qwen3.5:27b"])
        monkeypatch.setattr(wiz, "resolve_ollama_path", lambda: "ollama")
        monkeypatch.setattr(
            config_mod,
            "load_settings",
            lambda: SimpleNamespace(
                llm_provider="ollama",
                embedding_provider="",
                llm_chat_model="",
                ollama_chat_model="qwen3.5:27b",
            ),
        )
        monkeypatch.setattr(vram_mod, "detect_total_vram_mb", lambda: 4096)
        monkeypatch.setattr(
            vram_mod,
            "format_vram_warning",
            lambda mb, model: seen.append((mb, model)) or "Low VRAM",
        )
        monkeypatch.setattr(app_mod, "_warn_if_unsupported_model", lambda _s, _setup: False)
        monkeypatch.setattr(app_mod, "JarvisSystemTray", FakeTray)

        assert app_mod.main() == 0
        assert seen == [(4096, "qwen3.5:27b")]


class TestSingleInstanceTakeover:
    """Failed takeover after choosing Close Existing & Start New must report an error dialog."""

    @pytest.mark.parametrize("pid,killed,lock_attempts", [
        (4321, True, 0),
        (4321, False, 0),
        (None, False, 0),
    ])
    def test_takeover_failure_shows_critical_dialog_and_returns_one(
        self, qapp, monkeypatch, pid, killed, lock_attempts
    ):
        import time
        from PyQt6.QtWidgets import QApplication, QMessageBox
        import desktop_app.app as app_mod

        calls = {"lock": 0, "dialogs": []}

        def fake_lock():
            calls["lock"] += 1
            return False

        def fake_exec(msg):
            calls["dialogs"].append((msg.windowTitle(), msg.text()))
            return 0

        monkeypatch.setattr(app_mod.sys, "argv", ["jarvis"])
        monkeypatch.setattr(app_mod, "acquire_single_instance_lock", fake_lock)
        monkeypatch.setattr(app_mod, "show_instance_conflict_dialog", lambda: True)
        monkeypatch.setattr(app_mod, "get_existing_instance_pid", lambda: pid)
        monkeypatch.setattr(app_mod, "kill_existing_instance", lambda _pid: killed)
        monkeypatch.setattr(time, "sleep", lambda _s: None)
        monkeypatch.setattr(QMessageBox, "exec", fake_exec)

        assert app_mod.main() == 1
        assert len(calls["dialogs"]) == 1
        assert calls["dialogs"][0][1]
        if pid is not None and killed:
            assert calls["lock"] >= 3  # initial attempt + retries with backoff

    def test_takeover_retries_lock_and_proceeds_when_released_on_second_try(
        self, qapp, monkeypatch
    ):
        import time
        import desktop_app.app as app_mod

        attempts = [0]

        def fake_lock():
            attempts[0] += 1
            return attempts[0] >= 2

        monkeypatch.setattr(app_mod, "acquire_single_instance_lock", fake_lock)
        monkeypatch.setattr(time, "sleep", lambda _s: None)
        assert app_mod._retry_acquire_lock() is True
        assert attempts[0] == 2


@pytest.mark.usefixtures("existing_install")
class TestSplashChecksOffGuiThread:
    """Ollama waiting and model listing must run off the Qt main thread so the splash stays alive."""

    def test_ollama_wait_and_model_checks_run_off_main_thread(self, qapp, monkeypatch):
        import threading
        import time
        import desktop_app.app as app_mod
        import desktop_app.setup_wizard as wiz
        import desktop_app.splash_screen as splash_mod
        import desktop_app.updater as updater
        import jarvis.config as config_mod

        main_thread = threading.current_thread().name
        threads = {"server": [], "models": []}
        poll_count = [0]

        def fake_server(**_):
            threads["server"].append(threading.current_thread().name)
            poll_count[0] += 1
            return (poll_count[0] >= 2, "0.5.0" if poll_count[0] >= 2 else None)

        def fake_models(_path=None):
            threads["models"].append(threading.current_thread().name)
            return ["gemma4:e2b"]

        class FakeSplash:
            def show(self): pass
            def hide(self): pass
            def isVisible(self): return True
            def set_status(self, _text): pass
            def close_splash(self): pass

        class FakeTray:
            def __init__(self, ollama_runtime_ownership=None):
                self.log_viewer = SimpleNamespace(append_desktop_startup=lambda _lines: None)

            def start_daemon(self): pass
            def show_launch_windows(self): pass
            def run(self): return 0

        class FakeProcess:
            pid = 99999
            returncode = None
            def poll(self): return None

        monkeypatch.setattr(app_mod.sys, "argv", ["jarvis"])
        monkeypatch.setattr(app_mod, "acquire_single_instance_lock", lambda: True)
        monkeypatch.setattr(app_mod, "check_previous_crash", lambda: None)
        monkeypatch.setattr(app_mod, "setup_crash_logging", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_started", lambda: None)
        monkeypatch.setattr(app_mod, "mark_session_clean_exit", lambda: None)
        monkeypatch.setattr(app_mod, "apply_application_theme", lambda _app: None)
        monkeypatch.setattr(app_mod, "confirm_launch_location", lambda: True)
        monkeypatch.setattr(updater, "reconcile_pending_update", lambda: None)
        monkeypatch.setattr(splash_mod, "SplashScreen", FakeSplash)
        monkeypatch.setattr(wiz, "should_show_setup_wizard", lambda: False)
        monkeypatch.setattr(wiz, "check_ollama_cli", lambda: (True, "ollama"))
        monkeypatch.setattr(wiz, "check_ollama_server", fake_server)
        monkeypatch.setattr(wiz, "get_required_models", lambda: ["gemma4:e2b"])
        monkeypatch.setattr(wiz, "check_installed_models", fake_models)
        monkeypatch.setattr(wiz, "resolve_ollama_path", lambda: "ollama")
        monkeypatch.setattr(
            config_mod,
            "load_settings",
            lambda: SimpleNamespace(
                llm_provider="ollama", embedding_provider="",
                llm_base_url="http://127.0.0.1:11434", ollama_chat_model="gemma4:e2b",
            ),
        )
        monkeypatch.setattr(app_mod.subprocess, "Popen", lambda *a, **k: FakeProcess())
        monkeypatch.setattr(time, "sleep", lambda _s: None)
        monkeypatch.setattr(app_mod, "_warn_if_unsupported_model", lambda _s, _setup: False)
        monkeypatch.setattr(app_mod, "JarvisSystemTray", FakeTray)

        assert app_mod.main() == 0
        assert len(threads["server"]) >= 2
        assert all(name != main_thread for name in threads["server"])
        assert len(threads["models"]) == 1
        assert threads["models"][0] != main_thread

    def test_ollama_wait_and_model_workers_inherit_keep_alive(self):
        from desktop_app.app import ModelCheckWorker, OllamaWaitWorker
        from desktop_app.qt_worker import KeepAliveWorker

        assert issubclass(OllamaWaitWorker, KeepAliveWorker)
        assert issubclass(ModelCheckWorker, KeepAliveWorker)


def test_startup_continues_when_the_model_check_fails(qapp, monkeypatch):
    from desktop_app import app as app_module, setup_wizard

    def broken():
        raise RuntimeError("no config")

    monkeypatch.setattr(setup_wizard, "get_required_models", broken)
    worker, results = app_module.ModelCheckWorker(), []
    worker.check_done.connect(lambda *found: results.append(found))
    worker.run()
    assert results == [([], [])]


def test_waiting_for_an_ollama_that_never_answers_keeps_to_its_deadline(qapp, monkeypatch):
    import time
    from desktop_app import app as app_module, setup_wizard

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def unanswered(timeout=5.0):
        clock[0] += timeout
        return False, None

    monkeypatch.setattr(setup_wizard, "check_ollama_server", unanswered)
    worker, results = app_module.OllamaWaitWorker(max_wait=15.0), []
    worker.check_done.connect(lambda *found: results.append(found))
    worker.run()
    assert results == [(False, None)]
    assert clock[0] - 100.0 <= 15.5
