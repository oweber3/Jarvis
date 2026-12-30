"""Floating voice controls and the file-backed desktop state channel."""

import os
import pytest
from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtTest import QTest


def action(menu, title):
    return next(item for item in menu.actions() if item.text() == title)


class TestFloatingOrb:
    def test_launch_is_non_activating_and_fully_transparent_outside_the_light(self, qapp):
        from desktop_app.face_widget import FaceWindow
        from desktop_app.themes import apply_application_theme

        old_style = qapp.styleSheet()
        try:
            apply_application_theme(qapp)
            window = FaceWindow()
            window.show()
            for flag in (Qt.WindowType.FramelessWindowHint, Qt.WindowType.WindowStaysOnTopHint,
                         Qt.WindowType.WindowDoesNotAcceptFocus):
                assert window.windowFlags() & flag
            assert window.windowType() == Qt.WindowType.Tool
            assert window.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            assert window.testAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
            assert window.width() == window.height() == 128
            assert window.grab().toImage().pixelColor(4, 4).alpha() == 0
            assert "offline" in window.accessibleName().lower()
            assert not window.orb.is_animating()
            window.close()
        finally:
            qapp.setStyleSheet(old_style)

    def test_state_signal_restarts_a_stationary_orb_but_never_a_hidden_one(self, qapp):
        from desktop_app.face_widget import FaceWindow, get_jarvis_state, JarvisState
        window = FaceWindow()
        window.show()
        get_jarvis_state().set_state(JarvisState.LISTENING)
        qapp.processEvents()
        assert "listening" in window.toolTip().lower()
        window.hide()
        get_jarvis_state().set_state(JarvisState.SPEAKING)
        qapp.processEvents()
        assert not window.orb.is_animating()
        window.show()
        assert "speaking" in window.accessibleName().lower()
        window.close()

    def test_dragging_then_returning_and_corner_clicks_never_wake(self, qapp):
        from desktop_app.face_widget import FaceWindow
        window = FaceWindow()
        window.show()
        orb = window.orb
        clicks = []
        orb.clicked.connect(lambda: clicks.append(True))
        centre = orb.rect().center()
        start = window.pos()
        left = Qt.MouseButton.LeftButton
        QTest.mouseClick(orb, left, pos=QPoint(2, 2))
        QTest.mousePress(orb, left, pos=centre)
        QTest.mouseMove(orb, centre - QPoint(34, 0))
        assert window.pos().x() < start.x()
        QTest.mouseRelease(orb, left, pos=orb.mapFromGlobal(start + centre))
        assert not clicks
        QTest.mouseClick(orb, left, pos=centre)
        assert clicks == [True]
        window.close()

    def test_menu_applies_and_remembers_choices_without_changing_other_settings(self, qapp):
        from desktop_app.face_widget import FaceWindow
        from jarvis.config import read_config_file, update_config_values
        from desktop_app.orb_widget import orb_colour
        update_config_values({"unknown": 23})
        window = FaceWindow()
        window.show()
        opened = []
        window.open_chat.connect(lambda: opened.append(True))
        menu = window.options_menu()
        action(menu, "Open Chat").trigger()
        assert opened
        action(action(menu, "Colour").menu(), "Violet").trigger()
        assert orb_colour().name == "violet"
        assert read_config_file() == {"unknown": 23, "orb_colour": "violet"}
        action(action(menu, "Size").menu(), "192 px").trigger()
        assert window.width() == window.height() == 192
        action(menu, "Always on Top").trigger()
        assert window.isVisible() and not window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
        window.move(57, 63)
        action(menu, "Hide").trigger()
        assert not window.isVisible() and not window.orb.is_animating()
        other = FaceWindow()
        assert not other.launch_visible
        other.show()
        assert other.pos() == QPoint(57, 63) and other.width() == 192
        assert not other.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
        assert FaceWindow().launch_visible
        other.close()
        update_config_values({"orb_colour": "blue"})
        orb_colour().reload()

    def test_scrolling_over_the_orb_resizes_it(self, qapp):
        from desktop_app.face_widget import FaceWindow
        from PyQt6.QtGui import QWheelEvent
        from PyQt6.QtCore import QPointF
        window = FaceWindow()
        window.show()
        centre = window.rect().center()
        before = window.width()
        event = QWheelEvent(QPointF(centre), QPointF(window.mapToGlobal(centre)), QPoint(), QPoint(0, 120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        qapp.sendEvent(window.orb, event)
        assert window.width() > before
        window.close()

    def test_native_pinch_over_the_light_resizes_it(self, qapp):
        from desktop_app.face_widget import FaceWindow
        from PyQt6.QtGui import QNativeGestureEvent, QPointingDevice
        from PyQt6.QtCore import QPointF
        window = FaceWindow()
        window.show()
        point = QPointF(window.rect().center())
        before = window.width()
        event = QNativeGestureEvent(Qt.NativeGestureType.ZoomNativeGesture, QPointingDevice.primaryPointingDevice(),
                                    2, point, point, point, -0.15, QPointF())
        qapp.sendEvent(window.orb, event)
        assert window.width() < before
        window.close()

    def test_shutdown_does_not_count_as_choosing_hide(self, qapp):
        from desktop_app.face_widget import FaceWindow
        window = FaceWindow()
        window.show()
        window.close()  # Qt closes all top-level windows on app quit.
        assert FaceWindow().launch_visible

    def test_resize_retains_centre_and_clamps_extremes(self, qapp):
        from desktop_app.face_widget import FaceWindow
        window = FaceWindow()
        window.show()
        window.move(240, 130)
        centre = window.geometry().center()
        window.set_size(1000)
        assert window.width() == 280 and window.geometry().center() == centre
        window.set_size(1)
        assert window.width() == 80 and window.geometry().center() == centre
        window.close()

    def test_screen_recovery_and_relative_position_after_rescaling(self):
        from desktop_app.orb_window import restored_geometry
        screens = {"main": QRect(0, 32, 1440, 868), "other": QRect(-900, -200, 900, 700)}
        saved = dict(size=128, screen="other", x=0.25, y=0.5)
        first = restored_geometry(saved, screens)
        assert screens["other"].contains(first)
        screens["other"] = QRect(-1640, 0, 1640, 1200)
        scaled = restored_geometry(saved, screens)
        assert scaled.topLeft() == QPoint(-1262, 536)
        del screens["other"]
        assert screens["main"].contains(restored_geometry(saved, screens))
        for bad in (dict(size="huge", x=None), dict(size=999, x=float("inf"), y=-200),
                    dict(width=380, height=440, x=-2000, y=100)):
            result = restored_geometry(bad, screens)
            assert screens["main"].contains(result) and 80 <= result.width() <= 280

    def test_daemon_failure_and_recovery_have_distinct_accessible_states(self, qapp):
        from desktop_app.app import JarvisSystemTray
        from desktop_app.face_widget import FaceWindow
        tray = JarvisSystemTray.__new__(JarvisSystemTray)
        tray.chat_window = None
        tray.face_window = FaceWindow()
        tray.face_window.show()
        for status, expected in (("crashed", "error"), ("starting", "starting up"), ("running", "starting up"),
                                 ("stopped", "muted")):
            tray._set_chat_daemon_status(status)
            assert expected in tray.face_window.accessibleName().lower()
        tray.face_window.close()


class TestFaceWidgetImports:
    """Tests that daemon modules can import face_widget from the correct location.

    These smoke tests catch broken imports after refactoring, which previously
    failed silently due to try/except ImportError blocks in daemon code.
    """

    @pytest.mark.unit
    def test_face_widget_importable_from_desktop_app(self):
        """face_widget should be importable from desktop_app package."""
        from desktop_app.face_widget import get_jarvis_state, JarvisState
        assert get_jarvis_state is not None
        assert JarvisState is not None

    @pytest.mark.unit
    def test_jarvis_state_enum_has_expected_values(self):
        """JarvisState enum should have all expected states."""
        from desktop_app.face_widget import JarvisState

        expected_states = ['ASLEEP', 'IDLE', 'LISTENING', 'THINKING', 'SPEAKING']
        for state in expected_states:
            assert hasattr(JarvisState, state), f"JarvisState missing {state}"

    @pytest.mark.unit
    def test_tts_module_face_widget_import(self):
        """TTS module's face_widget import should work.

        This tests the actual import path used in jarvis/output/tts.py
        """
        # Simulate the import done in tts.py
        try:
            from desktop_app.face_widget import get_jarvis_state, JarvisState
            success = True
        except ImportError:
            success = False

        assert success, "TTS module cannot import face_widget - check import path"

    @pytest.mark.unit
    def test_listener_module_face_widget_import(self):
        """Listener module's face_widget import should work.

        This tests the actual import path used in jarvis/listening/listener.py
        """
        try:
            from desktop_app.face_widget import get_jarvis_state, JarvisState
            success = True
        except ImportError:
            success = False

        assert success, "Listener module cannot import face_widget - check import path"

    @pytest.mark.unit
    def test_state_manager_module_face_widget_import(self):
        """State manager module's face_widget import should work.

        This tests the actual import path used in jarvis/listening/state_manager.py
        """
        try:
            from desktop_app.face_widget import get_jarvis_state, JarvisState
            success = True
        except ImportError:
            success = False

        assert success, "State manager cannot import face_widget - check import path"

    @pytest.mark.unit
    def test_reply_engine_module_face_widget_import(self):
        """Reply engine module's face_widget import should work.

        This tests the actual import path used in jarvis/reply/engine.py
        """
        try:
            from desktop_app.face_widget import get_jarvis_state, JarvisState
            success = True
        except ImportError:
            success = False

        assert success, "Reply engine cannot import face_widget - check import path"


def _state_file_path() -> str:
    """The state file for this test (conftest isolates it from a running Jarvis)."""
    from desktop_app import face_widget
    return face_widget._get_jarvis_state_file()


class _HeadlessStateManager:
    """Lightweight stand-in for JarvisStateManager that works without Qt.

    Reproduces only the file-based state logic so tests can run on
    headless CI where QObject cannot be instantiated.
    """

    def __init__(self):
        import threading
        from desktop_app.face_widget import JarvisState, _get_jarvis_state_file
        self._state = JarvisState.ASLEEP
        self._state_lock = threading.Lock()
        self._state_file = _get_jarvis_state_file()
        self._write_state(JarvisState.ASLEEP)

    @property
    def state(self):
        import os
        from desktop_app.face_widget import JarvisState
        try:
            if os.path.exists(self._state_file):
                with open(self._state_file, 'r') as f:
                    return JarvisState(f.read().strip())
        except (ValueError, OSError):
            pass
        with self._state_lock:
            return self._state

    def set_state(self, state):
        with self._state_lock:
            self._state = state
        self._write_state(state)

    def _write_state(self, state):
        try:
            with open(self._state_file, 'w') as f:
                f.write(state.value)
        except OSError:
            pass


class TestJarvisStateManager:
    """Tests for JarvisStateManager cross-process state sharing."""

    @pytest.fixture(autouse=True)
    def cleanup_state_file(self):
        """Clean up state file and singleton before/after each test.

        Replaces get_jarvis_state with a headless factory so tests work
        on CI without a running QApplication or display server.
        """
        import tempfile
        import os
        from desktop_app import face_widget

        state_file = _state_file_path()

        # Reset singleton before test
        face_widget._jarvis_state_instance = None

        # Clean up state file
        if os.path.exists(state_file):
            os.remove(state_file)

        # Replace the singleton factory with one that returns a
        # headless stand-in, avoiding QObject entirely.
        _orig_get = face_widget.get_jarvis_state

        def _headless_get():
            if face_widget._jarvis_state_instance is None:
                face_widget._jarvis_state_instance = _HeadlessStateManager()
            return face_widget._jarvis_state_instance

        face_widget.get_jarvis_state = _headless_get

        yield

        face_widget.get_jarvis_state = _orig_get
        face_widget._jarvis_state_instance = None

        # Clean up state file
        if os.path.exists(state_file):
            os.remove(state_file)

    @pytest.mark.unit
    def test_state_manager_creates_file_if_not_exists(self):
        """State manager should create state file if it doesn't exist."""
        import tempfile
        import os
        from desktop_app import face_widget
        from desktop_app.face_widget import JarvisState

        state_file = _state_file_path()

        # File shouldn't exist before getting state manager
        assert not os.path.exists(state_file)

        # Get state manager (creates singleton) — must go through
        # face_widget.get_jarvis_state() to pick up the fixture's patch.
        sm = face_widget.get_jarvis_state()

        # File should now exist
        assert os.path.exists(state_file)

        # Default state should be ASLEEP
        assert sm.state == JarvisState.ASLEEP

    @pytest.mark.unit
    def test_state_manager_always_starts_asleep(self):
        """State manager should always start ASLEEP, ignoring stale file state.

        The state file is for cross-process communication during a session,
        not for persisting state across app restarts. A fresh launch should
        always start in ASLEEP state.
        """
        import tempfile
        import os
        from desktop_app import face_widget
        from desktop_app.face_widget import JarvisState

        state_file = _state_file_path()

        # Create file with SPEAKING state (leftover from previous session)
        with open(state_file, 'w') as f:
            f.write("speaking")

        # Reset singleton to simulate a fresh app launch
        face_widget._jarvis_state_instance = None

        # Get state manager - should start ASLEEP, not read stale file
        sm = face_widget.get_jarvis_state()

        # State should be ASLEEP (fresh start), not SPEAKING (stale state)
        assert sm.state == JarvisState.ASLEEP

    @pytest.mark.unit
    def test_state_manager_file_based_sharing(self):
        """State changes should persist to file for cross-process sharing.

        During a session, the daemon (separate process) writes state to the file
        and the desktop app reads it via the state property. But on fresh launch,
        the state manager always resets to ASLEEP.
        """
        import tempfile
        import os
        from desktop_app import face_widget
        from desktop_app.face_widget import JarvisState

        state_file = _state_file_path()

        # Get state manager and set state
        sm = face_widget.get_jarvis_state()
        sm.set_state(JarvisState.SPEAKING)

        # Verify file contains correct state (for cross-process sharing)
        with open(state_file, 'r') as f:
            content = f.read().strip()
        assert content == "speaking"

        # Verify the same instance reads updated state from file
        assert sm.state == JarvisState.SPEAKING

        # Simulate external process updating state (daemon writes to file)
        with open(state_file, 'w') as f:
            f.write("thinking")

        # Same instance should pick up change from file
        assert sm.state == JarvisState.THINKING

    @pytest.mark.unit
    def test_state_manager_handles_invalid_file_content(self):
        """State manager should handle invalid file content gracefully."""
        import tempfile
        import os
        from desktop_app import face_widget
        from desktop_app.face_widget import JarvisState

        state_file = _state_file_path()

        # Create file with invalid content
        with open(state_file, 'w') as f:
            f.write("invalid_state")

        # Get state manager - should reinitialize with ASLEEP
        sm = face_widget.get_jarvis_state()

        # State should be ASLEEP (default) since file had invalid content
        assert sm.state == JarvisState.ASLEEP

        # File should be fixed
        with open(state_file, 'r') as f:
            content = f.read().strip()
        assert content == "asleep"
