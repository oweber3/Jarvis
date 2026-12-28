"""Behavioural tests for the Guide autopilot overlay (layout, mixed DPI, model, controller, privacy)."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# ------------------------------------------------------------- contrast / look


class TestLookAndAccessibility:
    def test_pill_and_label_colours_meet_wcag_aa_contrast(self):
        from desktop_app.autopilot_overlay import (
            LABEL_BG_COLOUR,
            LABEL_TEXT_COLOUR,
            LEVEL_TEXT_COLOUR,
            PHASE_TEXT_COLOUR,
            STOP_BG_COLOUR,
            STOP_HOVER_COLOUR,
            STOP_TEXT_COLOUR,
            SURFACE_COLOUR,
            contrast_ratio,
        )

        pairs = [
            ("level", LEVEL_TEXT_COLOUR, SURFACE_COLOUR),
            ("phase", PHASE_TEXT_COLOUR, SURFACE_COLOUR),
            ("stop", STOP_TEXT_COLOUR, STOP_BG_COLOUR),
            ("stop_hover", STOP_TEXT_COLOUR, STOP_HOVER_COLOUR),
            ("label", LABEL_TEXT_COLOUR, LABEL_BG_COLOUR),
        ]
        for name, fg, bg in pairs:
            assert contrast_ratio(fg, bg) >= 4.5, f"{name} contrast below 4.5:1"

    def test_border_hue_is_clearly_distinct_from_wake_effect(self):
        from PyQt6.QtGui import QColor

        from desktop_app.autopilot_overlay import BORDER_COLOUR
        from desktop_app.orb_widget import OrbState, state_colours

        border_hue = QColor(BORDER_COLOUR).hsvHue()
        for state in (OrbState.LISTENING, OrbState.THINKING, OrbState.SPEAKING):
            for wake_hex in state_colours(state):
                wake_hue = QColor(wake_hex).hsvHue()
                diff = min(abs(border_hue - wake_hue), 360 - abs(border_hue - wake_hue))
                assert diff >= 90, f"border hue {border_hue} too close to wake hue {wake_hue} ({state})"

    def test_typography_and_stop_target_meet_minimums(self):
        from desktop_app.autopilot_overlay import FONT_POINT_SIZE, STOP_MIN_HEIGHT

        assert FONT_POINT_SIZE >= 12.0
        assert STOP_MIN_HEIGHT >= 28


# --------------------------------------------------------------- mixed-DPI math


class TestMixedDPIConversion:
    def _screens(self):
        from desktop_app.autopilot_overlay import ScreenInfo

        return [
            # Primary 1080p at 100%
            ScreenInfo(
                physical=(0, 0, 1920, 1080),
                logical=(0, 0, 1920, 1080),
                available=(0, 0, 1920, 1032),
                scale=1.0,
                name=r"\\.\DISPLAY1",
                primary=True,
            ),
            # Left monitor at 150% with negative origin
            ScreenInfo(
                physical=(-2880, 0, 0, 1620),
                logical=(-1920, 0, 1920, 1080),
                available=(-1920, 0, 1920, 1032),
                scale=1.5,
                name=r"\\.\DISPLAY2",
            ),
            # Stacked monitor above primary at 200%
            ScreenInfo(
                physical=(0, -2160, 3840, 0),
                logical=(0, -1080, 1920, 1080),
                available=(0, -1080, 1920, 1032),
                scale=2.0,
                name=r"\\.\DISPLAY3",
            ),
            # Right monitor at 150% where Qt logical origin (1920) != physical / scale (1280)
            ScreenInfo(
                physical=(1920, 0, 4800, 1620),
                logical=(1920, 0, 1920, 1080),
                available=(1920, 0, 1920, 1032),
                scale=1.5,
                name=r"\\.\DISPLAY4",
            ),
        ]

    def test_converts_rect_on_primary_100_percent(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        screens = self._screens()
        screen, logical = physical_to_logical((100, 200, 300, 260), screens)
        assert screen is screens[0]
        assert logical == (100, 200, 200, 60)

    def test_converts_rect_on_negative_origin_150_percent_monitor(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        screens = self._screens()
        # 1500 physical px right of -2880 => 1000 logical px right of -1920 => -920
        screen, logical = physical_to_logical((-1380, 150, -1080, 240), screens)
        assert screen is screens[1]
        assert logical == (-920, 100, 200, 60)

    def test_converts_rect_on_stacked_200_percent_monitor(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        screens = self._screens()
        screen, logical = physical_to_logical((400, -1960, 800, -1860), screens)
        assert screen is screens[2]
        assert logical == (200, -980, 200, 50)

    def test_does_not_multiply_logical_origin_by_scale_for_mixed_dpi_right_monitor(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        screens = self._screens()
        # Exact left edge of DISPLAY4: physical x=1920 -> logical x=1920 (NOT 1920/1.5=1280)
        screen, logical = physical_to_logical((1920, 300, 2220, 390), screens)
        assert screen is screens[3]
        assert logical == (1920, 200, 200, 60)

    def test_straddling_rect_picks_screen_with_larger_overlap(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        screens = self._screens()
        # 30 px wide on primary, 170 px wide on DISPLAY4
        screen, _ = physical_to_logical((1890, 100, 2090, 200), screens)
        assert screen is screens[3]

    def test_out_of_bounds_rect_picks_nearest_screen(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        screens = self._screens()
        screen, _ = physical_to_logical((-3500, 200, -3300, 300), screens)
        assert screen is screens[1]

    def test_empty_screen_list_returns_none(self):
        from desktop_app.autopilot_overlay import physical_to_logical

        assert physical_to_logical((0, 0, 100, 100), []) is None

    def test_match_screens_uses_native_monitor_physical_rects_by_device_name(self):
        from desktop_app.autopilot_overlay import match_screens

        qt_screens = [
            (r"\\.\DISPLAY1", (0, 0, 1920, 1080), (0, 0, 1920, 1032), 1.0, True),
            (r"\\.\DISPLAY4", (1920, 0, 1920, 1080), (1920, 0, 1920, 1032), 1.5, False),
        ]
        native = [
            (r"\\.\display4", (1920, 0, 4800, 1620), (1920, 0, 4800, 1548), False),
            (r"\\.\DISPLAY1", (0, 0, 1920, 1080), (0, 0, 1920, 1032), True),
        ]
        matched = match_screens(qt_screens, native)
        by_name = {s.name: s for s in matched}
        assert by_name[r"\\.\DISPLAY4"].physical == (1920, 0, 4800, 1620)
        assert by_name[r"\\.\DISPLAY4"].logical == (1920, 0, 1920, 1080)
        assert by_name[r"\\.\DISPLAY4"].scale == 1.5
        assert by_name[r"\\.\DISPLAY1"].primary is True

    def test_match_screens_handles_friendly_qt_names_on_windows(self):
        from desktop_app.autopilot_overlay import match_screens

        qt_screens = [
            ("VDD Primary", (0, 0, 1920, 1080), (0, 0, 1920, 1022), 1.0, True),
            ("Side Panel", (1920, 0, 1920, 1080), (1920, 0, 1920, 1022), 1.5, False),
        ]
        native = [
            (r"\\.\DISPLAY1", (0, 0, 1920, 1080), (0, 0, 1920, 1022), True),
            (r"\\.\DISPLAY2", (1920, 0, 4800, 1620), (1920, 0, 4800, 1548), False),
        ]
        matched = match_screens(qt_screens, native)
        by_name = {s.name: s for s in matched}
        assert by_name["VDD Primary"].physical == (0, 0, 1920, 1080)
        assert by_name["Side Panel"].physical == (1920, 0, 4800, 1620)


# ------------------------------------------------------------------ pure layout


def _contains(outer, inner):
    ox, oy, ow, oh = outer
    ix, iy, iw, ih = inner
    return ix >= ox and iy >= oy and ix + iw <= ox + ow and iy + ih <= oy + oh


def _intersects(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


class TestLayout:
    def test_pill_is_top_centre_inside_available_geometry(self):
        from desktop_app.autopilot_overlay import PILL_TOP_MARGIN, pill_rect

        available = (-1920, 40, 1920, 1000)
        x, y, w, h = pill_rect(available, (260, 44))
        assert (w, h) == (260, 44)
        assert x == available[0] + (available[2] - w) // 2
        assert y == available[1] + PILL_TOP_MARGIN
        assert _contains(available, (x, y, w, h))

    def test_pill_is_clamped_when_available_geometry_is_small(self):
        from desktop_app.autopilot_overlay import pill_rect

        available = (0, 0, 200, 60)
        placed = pill_rect(available, (240, 44))
        assert placed[0] >= 0 and placed[1] >= 0

    def test_box_and_circle_surround_target_without_covering_it(self):
        from desktop_app.autopilot_overlay import MARK_PAD, MARK_STROKE, mark_shape_rect

        screen = (0, 0, 1920, 1080)
        target = (400, 300, 120, 40)
        for shape in ("box", "circle"):
            outer = mark_shape_rect(shape, target, screen)
            assert outer[0] <= target[0] - MARK_PAD - MARK_STROKE
            assert outer[1] <= target[1] - MARK_PAD - MARK_STROKE
            assert outer[0] + outer[2] >= target[0] + target[2] + MARK_PAD + MARK_STROKE
            assert outer[1] + outer[3] >= target[1] + target[3] + MARK_PAD + MARK_STROKE

    def test_arrow_stays_on_screen_and_flips_near_left_edge(self):
        from desktop_app.autopilot_overlay import arrow_geometry

        screen = (0, 0, 1920, 1080)
        # Near left edge: cannot sit on left, must flip to right (or another clear side).
        tail, tip, side = arrow_geometry((4, 300, 80, 40), screen)
        assert side == "right"
        assert tip[0] > 84
        assert tail[0] > tip[0]
        assert 0 <= tail[0] <= screen[2]
        assert 0 <= tail[1] <= screen[3]

    def test_empty_label_produces_no_label_rect(self):
        from desktop_app.autopilot_overlay import layout_marks

        screen = (0, 0, 1920, 1080)
        placed = layout_marks([("box", (400, 300, 100, 40), "", (0, 0))], screen)
        assert len(placed) == 1
        assert placed[0].label_rect is None

    def test_label_stays_on_screen_near_top_and_right_edges(self):
        from desktop_app.autopilot_overlay import layout_marks

        screen = (0, 0, 1920, 1080)
        placed = layout_marks(
            [("box", (1800, 4, 110, 40), "Close window", (140, 30))],
            screen,
        )
        label_rect = placed[0].label_rect
        assert label_rect is not None
        assert _contains(screen, label_rect)
        assert not _intersects(label_rect, (1800, 4, 110, 40))

    def test_labels_for_close_targets_do_not_overlap_each_other(self):
        from desktop_app.autopilot_overlay import layout_marks

        screen = (0, 0, 1920, 1080)
        targets = [
            ("box", (400, 300, 48, 36), "First control", (130, 30)),
            ("box", (454, 300, 48, 36), "Second control", (140, 30)),
            ("box", (508, 300, 48, 36), "Third control", (130, 30)),
        ]
        placed = layout_marks(targets, screen)
        label_rects = [m.label_rect for m in placed]
        assert all(r is not None and _contains(screen, r) for r in label_rects)
        for i in range(len(label_rects)):
            for j in range(i + 1, len(label_rects)):
                assert not _intersects(label_rects[i], label_rects[j]), (
                    f"label {i} {label_rects[i]} overlaps label {j} {label_rects[j]}"
                )
        for m in placed:
            for _, target, _, _ in targets:
                assert not _intersects(m.label_rect, target)


# ----------------------------------------------------------------------- model


class TestGuideModel:
    def test_animates_smoothly_when_animations_enabled(self):
        from desktop_app.autopilot_overlay import FADE_S, GuideModel

        model = GuideModel(animations_enabled=True)
        model.open(1, "listening")
        assert model.needs_animation
        assert model.presence == 0.0
        for _ in range(int((FADE_S + 0.1) * 60)):
            model.step(1.0 / 60)
        assert model.presence == pytest.approx(1.0)
        samples = []
        for _ in range(180):
            model.step(1.0 / 60)
            samples.append(model.glow)
        assert max(samples) - min(samples) > 0.1
        assert min(samples) > 0.5

    def test_appears_immediately_without_animating_when_disabled(self):
        from desktop_app.autopilot_overlay import GuideModel

        model = GuideModel(animations_enabled=False)
        model.open(1, "listening")
        assert not model.needs_animation
        assert model.presence == 1.0
        assert model.glow == 1.0


# ------------------------------------------------------------------ controller


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _two_screens():
    from desktop_app.autopilot_overlay import ScreenInfo

    return [
        ScreenInfo(
            physical=(0, 0, 800, 600),
            logical=(0, 0, 800, 600),
            available=(0, 0, 800, 560),
            scale=1.0,
            name="PRIMARY",
            primary=True,
        ),
        ScreenInfo(
            physical=(800, 0, 2000, 900),
            logical=(800, 0, 800, 600),
            available=(800, 0, 800, 560),
            scale=1.5,
            name="SECONDARY",
        ),
    ]


class TestAutopilotOverlayController:
    def _make(self, qapp, monkeypatch, screens=None, animations=True):
        import desktop_app.autopilot_overlay as mod

        monkeypatch.setattr(mod, "_current_screens", lambda: list(screens if screens is not None else _two_screens()))
        monkeypatch.setattr(mod, "_animations_enabled", lambda: animations)
        overlay = mod.AutopilotOverlay()
        emitted = []
        overlay.request.connect(emitted.append)
        return overlay, emitted

    def _open_and_expose(self, qapp, overlay, session=1):
        overlay.handle({"type": "open", "session": session, "level": "guide"})
        qapp.processEvents()

    def test_ignores_invalid_events_and_has_no_timer_when_closed(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch)
        assert overlay.session() is None
        assert not overlay._frame_timer.isActive()
        for bad in [None, "open", {}, {"type": "open", "session": 0, "level": "guide"},
                    {"type": "open", "session": 1, "level": "control"},
                    {"type": "phase", "session": 1, "phase": "nope"}]:
            overlay.handle(bad)
        qapp.processEvents()
        assert overlay.session() is None
        assert emitted == []
        assert not overlay._frame_timer.isActive()
        overlay.shutdown()

    def test_open_shows_border_on_every_screen_and_pill_and_emits_shown_after_expose(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QPushButton

        overlay, emitted = self._make(qapp, monkeypatch)
        overlay.handle({"type": "open", "session": 7, "level": "guide"})
        # On offscreen Qt, windows are not yet exposed before processEvents().
        assert emitted == []
        assert overlay.session() == 7
        qapp.processEvents()
        assert emitted == [{"type": "shown", "session": 7}]

        # 4 border windows per screen * 2 screens = 8 border windows + 1 pill.
        assert len(overlay._border_windows) == 8
        assert overlay._pill is not None and overlay._pill.isVisible()
        assert all(w.isVisible() and w.windowHandle().isExposed() for w in overlay._border_windows)
        assert overlay._pill.windowHandle().isExposed()

        # Pill contents: Guide, Listening, Stop button with accessible name and min height.
        text = overlay._pill_level_label.text()
        phase = overlay._pill_phase_label.text()
        assert text == "Guide"
        assert phase == "Listening"
        stop_btn = overlay._pill.findChild(QPushButton)
        assert stop_btn is not None
        assert stop_btn.text() == "Stop"
        assert stop_btn.height() >= 28
        assert bool(stop_btn.accessibleName())
        assert overlay._pill_level_label.font().pointSizeF() >= 12.0
        assert overlay._pill_phase_label.font().pointSizeF() >= 12.0
        assert stop_btn.font().pointSizeF() >= 12.0

        # Pill sits top-centre inside the primary screen's available geometry.
        assert _contains(_two_screens()[0].available, overlay._pill.geometry().getRect())
        overlay.shutdown()

    def test_window_flags_click_through_for_border_and_marks_interactive_pill_never_focus(self, qapp, monkeypatch):
        from PyQt6.QtCore import Qt

        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 1)
        overlay.handle({
            "type": "marks",
            "session": 1,
            "marks": [{"shape": "box", "rect": [100, 100, 220, 150], "label": "Save"}],
        })
        qapp.processEvents()

        for w in [*overlay._border_windows, *overlay._mark_windows]:
            flags = w.windowFlags()
            assert flags & Qt.WindowType.WindowTransparentForInput
            assert flags & Qt.WindowType.WindowDoesNotAcceptFocus
            assert flags & Qt.WindowType.WindowStaysOnTopHint
            assert flags & Qt.WindowType.FramelessWindowHint
            assert (flags & Qt.WindowType.Tool) == Qt.WindowType.Tool
            assert w.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            assert w.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            assert w.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        pill = overlay._pill
        pflags = pill.windowFlags()
        assert not (pflags & Qt.WindowType.WindowTransparentForInput)
        assert not pill.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert pflags & Qt.WindowType.WindowDoesNotAcceptFocus
        assert pflags & Qt.WindowType.WindowStaysOnTopHint
        assert pflags & Qt.WindowType.FramelessWindowHint
        assert (pflags & Qt.WindowType.Tool) == Qt.WindowType.Tool
        assert pill.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert pill.focusPolicy() == Qt.FocusPolicy.NoFocus
        overlay.shutdown()

    def test_phase_updates_pill_in_plain_words(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        expected = {
            "listening": "Listening",
            "looking": "Looking",
            "thinking": "Thinking",
            "showing": "Showing you",
        }
        for phase, words in expected.items():
            overlay.handle({"type": "phase", "session": 2, "phase": phase})
            assert overlay._pill_phase_label.text() == words
            assert _contains(_two_screens()[0].available, overlay._pill.geometry().getRect())
        overlay.shutdown()

    def test_ignores_events_for_other_sessions_and_close_removes_all_windows(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 3)
        overlay.handle({"type": "phase", "session": 99, "phase": "thinking"})
        assert overlay._pill_phase_label.text() == "Listening"
        overlay.handle({"type": "close", "session": 99})
        assert overlay.session() == 3

        overlay.handle({"type": "close", "session": 3})
        assert overlay.session() is None
        assert overlay._border_windows == []
        assert overlay._mark_windows == []
        assert overlay._pill is None
        assert not overlay._frame_timer.isActive()
        # Only the original "shown" was emitted.
        assert emitted == [{"type": "shown", "session": 3}]
        overlay.shutdown()

    def test_second_open_replaces_first_session(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 1)
        overlay.handle({"type": "phase", "session": 1, "phase": "thinking"})
        overlay.handle({"type": "open", "session": 2, "level": "guide"})
        qapp.processEvents()
        assert overlay.session() == 2
        assert overlay._pill_phase_label.text() == "Listening"
        assert emitted == [{"type": "shown", "session": 1}, {"type": "shown", "session": 2}]
        overlay.handle({"type": "close", "session": 1})
        assert overlay.session() == 2
        overlay.shutdown()

    def test_stop_button_emits_once_and_closes_immediately(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QPushButton

        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 4)
        stop_btn = overlay._pill.findChild(QPushButton)
        stop_btn.click()
        stop_btn.click()  # second click cannot emit again
        assert emitted == [{"type": "shown", "session": 4}, {"type": "stop"}]
        assert overlay.session() is None
        assert overlay._border_windows == []
        assert overlay._pill is None
        assert not overlay._frame_timer.isActive()
        overlay.shutdown()

    def test_marks_replace_clear_and_draw_outside_target(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 5)
        overlay.handle({
            "type": "marks",
            "session": 5,
            "marks": [
                {"shape": "circle", "rect": [200, 200, 300, 240], "label": "Mute"},
                {"shape": "box", "rect": [400, 200, 500, 240], "label": ""},
            ],
        })
        qapp.processEvents()
        assert len(overlay._mark_windows) == 1
        mark_win = overlay._mark_windows[0]
        assert mark_win.isVisible()

        # Verify pixels inside the box target are transparent (not covered by overlay ink).
        image = mark_win.grab().toImage()
        origin = mark_win.geometry()
        for px in range(402, 498, 12):
            for py in range(202, 238, 12):
                lx, ly = px - origin.x(), py - origin.y()
                assert image.pixelColor(lx, ly).alpha() == 0

        # Replace with a mark on the second monitor (physical 1100..1250 -> logical 1000..1100).
        overlay.handle({
            "type": "marks",
            "session": 5,
            "marks": [
                {"shape": "arrow", "rect": [1100, 300, 1250, 360], "label": "Next"},
            ],
        })
        qapp.processEvents()
        assert len(overlay._mark_windows) == 1
        assert overlay._mark_windows[0].geometry().x() >= 800

        # Clear marks.
        overlay.handle({"type": "marks", "session": 5, "marks": []})
        assert overlay._mark_windows == []
        overlay.shutdown()

    def test_animations_off_runs_no_timer(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, overlay, 6)
        assert emitted == [{"type": "shown", "session": 6}]
        assert not overlay._frame_timer.isActive()
        assert overlay._model.presence == 1.0
        overlay.shutdown()

    def test_capture_exclusion_failure_still_shows_and_logs_once(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        overlay, emitted = self._make(qapp, monkeypatch)
        logs = []
        monkeypatch.setattr(mod, "debug_log", lambda msg, cat="": logs.append(msg))
        monkeypatch.setattr(mod, "_apply_win32_styles", lambda hwnd, click_through: False)

        self._open_and_expose(qapp, overlay, 8)
        assert emitted == [{"type": "shown", "session": 8}]
        assert overlay._pill is not None and overlay._pill.isVisible()
        exclusion_logs = [m for m in logs if "capture" in m.lower()]
        assert len(exclusion_logs) == 1
        overlay.shutdown()

    def test_failure_to_create_windows_tears_down_and_emits_failed(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        overlay, emitted = self._make(qapp, monkeypatch)

        def boom(*_args, **_kwargs):
            raise RuntimeError("secret-screen-text")

        monkeypatch.setattr(mod, "_PillWindow", boom)
        logs = []
        monkeypatch.setattr(mod, "debug_log", lambda msg, cat="": logs.append(msg))
        overlay.handle({"type": "open", "session": 9, "level": "guide"})
        assert emitted == [{"type": "failed", "session": 9}]
        assert overlay.session() is None
        assert overlay._border_windows == []
        assert overlay._pill is None
        assert not overlay._frame_timer.isActive()
        assert all("secret-screen-text" not in m for m in logs)
        overlay.shutdown()

    def test_expose_timeout_tears_down_and_emits_failed(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        overlay, emitted = self._make(qapp, monkeypatch)
        monkeypatch.setattr(overlay, "_all_exposed", lambda: False)
        monkeypatch.setattr(mod, "EXPOSE_TIMEOUT_MS", 5)
        overlay.handle({"type": "open", "session": 10, "level": "guide"})
        assert emitted == []
        overlay._expose_timer.timeout.emit()
        assert emitted == [{"type": "failed", "session": 10}]
        assert overlay.session() is None
        assert overlay._border_windows == []
        assert overlay._pill is None
        overlay.shutdown()

    def test_screen_change_rebuilds_border_and_pill_and_clears_marks(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        screens = _two_screens()
        overlay, emitted = self._make(qapp, monkeypatch, screens=screens)
        self._open_and_expose(qapp, overlay, 11)
        overlay.handle({
            "type": "marks",
            "session": 11,
            "marks": [{"shape": "box", "rect": [100, 100, 200, 140], "label": "Btn"}],
        })
        assert len(overlay._mark_windows) == 1
        assert len(overlay._border_windows) == 8

        # Simulate removing the second monitor.
        monkeypatch.setattr(mod, "_current_screens", lambda: [screens[0]])
        overlay._on_screen_changed()
        qapp.processEvents()
        assert len(overlay._border_windows) == 4
        assert overlay._mark_windows == []
        assert overlay._pill is not None and overlay._pill.isVisible()
        # No extra "shown" emitted on rebuild.
        assert emitted == [{"type": "shown", "session": 11}]
        overlay.shutdown()

    def test_screen_change_rebuild_failure_emits_failed(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 12)
        monkeypatch.setattr(mod, "_current_screens", lambda: [])
        overlay._on_screen_changed()
        assert emitted == [{"type": "shown", "session": 12}, {"type": "failed", "session": 12}]
        assert overlay.session() is None
        overlay.shutdown()

    def test_privacy_label_never_reaches_logs_or_window_titles(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        overlay, _ = self._make(qapp, monkeypatch)
        logs = []
        monkeypatch.setattr(mod, "debug_log", lambda msg, cat="": logs.append(msg))
        secret = "TOP_SECRET_BANK_BALANCE"
        self._open_and_expose(qapp, overlay, 13)
        overlay.handle({
            "type": "marks",
            "session": 13,
            "marks": [{"shape": "box", "rect": [100, 100, 240, 150], "label": secret}],
        })
        qapp.processEvents()
        assert all(secret not in m for m in logs)
        for w in [*overlay._border_windows, overlay._pill, *overlay._mark_windows]:
            assert secret not in w.windowTitle()
        overlay.shutdown()

    def test_a_frame_that_vanished_from_the_screen_ends_the_session(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 15)
        overlay._check_still_shown()
        assert overlay.session() == 15
        overlay._border_windows[0].hide()
        overlay._check_still_shown()
        overlay._check_still_shown()
        assert emitted[-1] == {"type": "failed", "session": 15}
        assert overlay.session() is None and not overlay._watch_timer.isActive()

    def test_shutdown_emits_nothing_and_is_safe_to_call_twice(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 14)
        overlay.shutdown()
        overlay.shutdown()
        assert overlay.session() is None
        assert overlay._border_windows == []
        assert overlay._mark_windows == []
        assert overlay._pill is None
        assert not overlay._frame_timer.isActive()
        assert emitted == [{"type": "shown", "session": 14}]


# --------------------------------------------------------------- win32 helpers


class TestWin32Helpers:
    def test_capture_exclusion_constant(self):
        from desktop_app.win32_overlay import WDA_EXCLUDEFROMCAPTURE

        assert WDA_EXCLUDEFROMCAPTURE == 0x11

    def test_helpers_fail_safe_on_non_windows(self):
        from desktop_app import win32_overlay

        with patch.object(win32_overlay.sys, "platform", "linux"):
            assert win32_overlay.exclude_from_capture(1234) is False
            assert win32_overlay.client_area_animations_enabled() is True
            assert win32_overlay.monitor_rects() == []
