"""Behavioural tests for the Guide autopilot overlay (layout, mixed DPI, model, controller, privacy)."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


_ORB_CHOICES = ("blue", "grey", "violet", "emerald")


def _over(colour, alpha, page):
    """``colour`` at ``alpha`` composited over an opaque page colour."""
    mixed = [
        round(alpha * int(colour[i:i + 2], 16) + (1 - alpha) * int(page[i:i + 2], 16))
        for i in (1, 3, 5)
    ]
    return "#%02x%02x%02x" % tuple(mixed)


def _run_frames(overlay, count=12):
    """Advance the overlay's animation by ``count`` frames of 40 ms without waiting."""
    import time

    for _ in range(count):
        overlay._last_frame = time.monotonic() - 0.04
        overlay._on_frame()
        if overlay._leaving:
            overlay._last_leave_frame = time.monotonic() - 0.04
            overlay._on_leave_frame()


# ------------------------------------------------------------- contrast / look


class TestLookAndAccessibility:
    def test_text_stays_readable_on_the_translucent_capsule_over_any_page(self):
        from desktop_app.autopilot_overlay import (
            LABEL_TEXT_COLOUR,
            LEVEL_TEXT_COLOUR,
            PHASE_TEXT_COLOUR,
            SURFACE_ALPHA,
            SURFACE_COLOUR,
            contrast_ratio,
        )

        assert SURFACE_ALPHA < 1.0
        for page in ("#ffffff", "#000000"):
            surface = _over(SURFACE_COLOUR, SURFACE_ALPHA, page)
            for name, colour in (
                ("status", PHASE_TEXT_COLOUR),
                ("level", LEVEL_TEXT_COLOUR),
                ("label", LABEL_TEXT_COLOUR),
            ):
                assert contrast_ratio(colour, surface) >= 4.5, f"{name} contrast below 4.5:1 over {page}"

    def test_stop_glyph_stands_out_on_the_button(self):
        from desktop_app.autopilot_overlay import (
            STOP_BG_COLOUR,
            STOP_GLYPH_COLOUR,
            STOP_HOVER_COLOUR,
            contrast_ratio,
        )

        for surface in (STOP_BG_COLOUR, STOP_HOVER_COLOUR):
            assert contrast_ratio(STOP_GLYPH_COLOUR, surface) >= 4.5

    def test_guide_takes_its_tones_from_the_chosen_orb_colour(self):
        from desktop_app.autopilot_overlay import level_tones
        from desktop_app.orb_widget import OrbState, state_colours

        for name in _ORB_CHOICES:
            assert level_tones("guide", name) == state_colours(OrbState.IDLE, name)

    def test_control_is_a_warm_tone_clearly_distinct_from_every_orb_colour(self):
        from PyQt6.QtGui import QColor

        from desktop_app.autopilot_overlay import level_tones

        control = QColor(level_tones("control")[0]).hsvHue()
        assert 10 <= control <= 45, "Control should read as soft warm orange, not as a red alarm"
        for name in _ORB_CHOICES:
            for tone in level_tones("guide", name):
                hue = QColor(tone).hsvHue()
                assert min(abs(control - hue), 360 - abs(control - hue)) >= 90, f"Control too close to {name}"

    def test_typography_and_stop_target_meet_minimums(self):
        from desktop_app.autopilot_overlay import FONT_POINT_SIZE, SECONDARY_POINT_SIZE, STOP_SIZE

        assert FONT_POINT_SIZE >= 12.0
        assert 9.0 <= SECONDARY_POINT_SIZE < FONT_POINT_SIZE
        assert STOP_SIZE >= 28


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

    def test_physical_point_to_logical_across_mixed_dpi_monitors(self):
        from desktop_app.autopilot_overlay import physical_point_to_logical

        screens = self._screens()
        # Primary 100%
        screen, pt = physical_point_to_logical(100, 200, screens)
        assert screen is screens[0]
        assert pt == pytest.approx((100.0, 200.0))

        # Negative origin 150%
        screen, pt = physical_point_to_logical(-1380, 150, screens)
        assert screen is screens[1]
        assert pt == pytest.approx((-920.0, 100.0))

        # Stacked 200%
        screen, pt = physical_point_to_logical(400, -1960, screens)
        assert screen is screens[2]
        assert pt == pytest.approx((200.0, -980.0))

        # Right 150%: physical x=1920 -> logical x=1920 (NOT 1920/1.5=1280)
        screen, pt = physical_point_to_logical(1920, 300, screens)
        assert screen is screens[3]
        assert pt == pytest.approx((1920.0, 200.0))

        # Out of bounds picks nearest screen
        screen, _ = physical_point_to_logical(-3500, 200, screens)
        assert screen is screens[1]

        assert physical_point_to_logical(0, 0, []) is None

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


class TestFrameStrips:
    """The frame's four edge bands."""

    @pytest.mark.parametrize("size", [(2560, 1440), (1080, 1920), (800, 600), (3840, 2160)])
    def test_strips_frame_the_edges_and_leave_the_middle_clear(self, size):
        from desktop_app.autopilot_overlay import BORDER_STRIP, edge_strips

        w, h = size
        t = min(BORDER_STRIP, w // 2, h // 2)
        strips = edge_strips(w, h, t)
        assert strips == [(0, 0, w, t), (0, h - t, w, t), (0, t, t, h - 2 * t), (w - t, t, t, h - 2 * t)]
        # No pixel is drawn twice: the strips do not overlap.
        assert sum(sw * sh for _, _, sw, sh in strips) == w * h - (w - 2 * t) * (h - 2 * t)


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


# ---------------------------------------------------------------- cursor model


class TestCursorModel:
    def test_first_event_snaps_without_gliding_from_origin(self):
        from desktop_app.autopilot_overlay import CursorModel

        model = CursorModel(animations_enabled=True)
        model.move_to(500.0, 300.0, "move")
        assert model.visible
        assert model.x == pytest.approx(500.0)
        assert model.y == pytest.approx(300.0)
        assert model.opacity == pytest.approx(1.0)
        assert not model.moving
        assert not model.needs_frame_timer

    def test_move_glides_with_ease_out_in_about_120ms(self):
        from desktop_app.autopilot_overlay import CURSOR_GLIDE_S, CursorModel

        model = CursorModel(animations_enabled=True)
        model.move_to(0.0, 0.0, "move")
        model.move_to(100.0, 0.0, "move")
        assert model.moving
        assert model.needs_frame_timer

        model.step(CURSOR_GLIDE_S / 2.0)
        mid_x = model.x
        assert mid_x > 50.0  # ease-out covers more than half distance in first half of duration
        assert mid_x < 100.0

        model.step(CURSOR_GLIDE_S / 2.0 + 0.01)
        assert model.x == pytest.approx(100.0)
        assert not model.moving
        assert not model.needs_frame_timer

    def test_burst_replaces_target_from_current_position_without_queueing(self):
        from desktop_app.autopilot_overlay import CURSOR_GLIDE_S, CursorModel

        model = CursorModel(animations_enabled=True)
        model.move_to(0.0, 0.0, "move")
        model.move_to(100.0, 0.0, "move")
        model.step(CURSOR_GLIDE_S / 2.0)
        interrupted_x = model.x

        # Rapidly overwrite targets; only the newest target should win.
        model.move_to(200.0, 0.0, "move")
        model.move_to(40.0, 80.0, "move")
        assert model.x == pytest.approx(interrupted_x)
        for _ in range(int((CURSOR_GLIDE_S + 0.05) * 60)):
            model.step(1.0 / 60.0)
        assert model.x == pytest.approx(40.0)
        assert model.y == pytest.approx(80.0)
        assert not model.moving

    def test_click_ripples_once_then_stops_frame_timer(self):
        from desktop_app.autopilot_overlay import CURSOR_RIPPLE_S, CursorModel

        model = CursorModel(animations_enabled=True)
        model.move_to(100.0, 100.0, "click")
        assert model.rippling
        assert model.needs_frame_timer
        assert 0.0 <= model.ripple_progress < 1.0

        for _ in range(int((CURSOR_RIPPLE_S / 2.0) * 60)):
            model.step(1.0 / 60.0)
        assert model.rippling
        assert 0.0 < model.ripple_progress < 1.0

        for _ in range(int((CURSOR_RIPPLE_S / 2.0 + 0.05) * 60)):
            model.step(1.0 / 60.0)
        assert not model.rippling
        assert not model.needs_frame_timer

    def test_fade_starts_after_idle_and_hides_at_zero(self):
        from desktop_app.autopilot_overlay import CURSOR_FADE_S, CURSOR_IDLE_S, CursorModel

        model = CursorModel(animations_enabled=True)
        model.move_to(100.0, 100.0, "move")
        assert model.visible
        assert not model.needs_frame_timer

        model.begin_fade()
        assert model.fading
        assert model.needs_frame_timer

        for _ in range(int((CURSOR_FADE_S / 2.0) * 60)):
            model.step(1.0 / 60.0)
        assert 0.0 < model.opacity < 1.0

        for _ in range(int((CURSOR_FADE_S / 2.0 + 0.05) * 60)):
            model.step(1.0 / 60.0)
        assert not model.visible
        assert model.opacity == 0.0
        assert not model.needs_frame_timer
        assert CURSOR_IDLE_S == pytest.approx(1.5)

    def test_animations_disabled_jumps_straight_and_never_needs_frame_timer(self):
        from desktop_app.autopilot_overlay import CursorModel

        model = CursorModel(animations_enabled=False)
        model.move_to(0.0, 0.0, "move")
        model.move_to(300.0, 200.0, "click")
        assert model.x == pytest.approx(300.0)
        assert model.y == pytest.approx(200.0)
        assert not model.moving
        assert not model.rippling
        assert not model.needs_frame_timer
        model.begin_fade()
        assert not model.visible
        assert not model.needs_frame_timer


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
        assert not overlay._cursor_timer.isActive()
        for bad in [None, "open", {}, {"type": "open", "session": 0, "level": "guide"},
                    {"type": "open", "session": 1, "level": "invalid"},
                    {"type": "level", "session": 1, "level": "invalid"},
                    {"type": "cursor", "session": 1, "x": 10, "y": 10, "action": "spin"},
                    {"type": "phase", "session": 1, "phase": "nope"}]:
            overlay.handle(bad)
        qapp.processEvents()
        assert overlay.session() is None
        assert emitted == []
        assert not overlay._frame_timer.isActive()
        assert not overlay._cursor_timer.isActive()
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
        assert stop_btn.text() == ""
        assert stop_btn.width() == stop_btn.height() >= 28
        assert stop_btn.accessibleName() == "Stop Guide"
        assert overlay._pill_phase_label.font().pointSizeF() >= 12.0
        assert overlay._pill_level_label.font().pointSizeF() >= 9.0
        assert overlay._pill_level_label.isVisible()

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
            "acting": "Working",
            "paused": "Paused, you have the mouse",
            "asking": "Waiting for your answer",
        }
        for phase, words in expected.items():
            overlay.handle({"type": "phase", "session": 2, "phase": phase})
            assert overlay._pill_phase_label.text() == words
            assert _contains(_two_screens()[0].available, overlay._pill.geometry().getRect())
        overlay.shutdown()

    def test_live_words_show_under_the_capsule_as_plain_text_and_clear_on_the_next_phase(self, qapp, monkeypatch):
        from PyQt6.QtCore import Qt

        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        assert not overlay._caption_window.isVisible()
        overlay.handle({"type": "phase", "session": 2, "phase": "listening", "detail": "<b>open</b>"})
        assert overlay._pill_detail_label.textFormat() == Qt.TextFormat.PlainText
        assert overlay._pill_detail_label.text() == "<b>open</b>"
        assert overlay._pill_phase_label.text() == "Listening"
        assert overlay._caption_window.isVisible()
        assert overlay._caption_window.y() >= overlay._pill.geometry().bottom()
        overlay.handle({"type": "phase", "session": 2, "phase": "acting"})
        assert overlay._pill_phase_label.text() == "Working"
        assert overlay._pill_detail_label.text() == ""
        assert not overlay._caption_window.isVisible()
        overlay.shutdown()

    def test_long_live_words_are_elided_inside_the_screen(self, qapp, monkeypatch):
        from desktop_app.autopilot_overlay import CAPTION_MAX_WIDTH

        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        words = "first " + "middle " * 14 + "newest"
        overlay.handle({"type": "phase", "session": 2, "phase": "listening", "detail": words})
        heard = overlay._pill_detail_label.shown_text()
        assert heard.endswith("newest") and heard.startswith("\u2026"), "the newest words stay in view"
        assert overlay._caption_window.width() <= CAPTION_MAX_WIDTH
        assert _contains(_two_screens()[0].available, overlay._caption_window.geometry().getRect())

        overlay.handle({"type": "phase", "session": 2, "phase": "thinking", "detail": words})
        reason = overlay._pill_detail_label.shown_text()
        assert reason.startswith("first") and reason.endswith("\u2026")
        overlay.shutdown()

    def test_capsule_and_stop_stay_put_while_status_and_live_words_change(self, qapp, monkeypatch):
        from PyQt6.QtCore import QPoint
        from PyQt6.QtWidgets import QPushButton

        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, overlay, 2)
        stop = overlay._pill.findChild(QPushButton)
        capsule = overlay._pill.geometry()
        button = stop.mapToGlobal(QPoint(0, 0))
        for phase in ("listening", "looking", "thinking", "showing", "acting", "paused", "asking"):
            for detail in ("", "a few words", "word " * 24):
                overlay.handle({"type": "phase", "session": 2, "phase": phase, "detail": detail})
                qapp.processEvents()
                assert overlay._pill.geometry() == capsule
                assert stop.mapToGlobal(QPoint(0, 0)) == button
        overlay.shutdown()

    def test_status_text_crossfades_only_when_animations_are_on(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        _run_frames(overlay)
        overlay.handle({"type": "phase", "session": 2, "phase": "thinking"})
        assert overlay._pill_phase_label.is_fading()
        _run_frames(overlay)
        assert not overlay._pill_phase_label.is_fading()
        overlay.shutdown()

        still, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, still, 3)
        still.handle({"type": "phase", "session": 3, "phase": "thinking"})
        assert not still._pill_phase_label.is_fading()
        still.shutdown()

    def test_stop_button_is_a_round_white_button_with_a_dark_square(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QPushButton

        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, overlay, 2)
        stop = overlay._pill.findChild(QPushButton)
        image = overlay._pill.grab().toImage()
        box = stop.geometry()
        middle = box.center()
        assert image.pixelColor(middle.x(), middle.y()).lightness() < 80, "dark square glyph"
        assert image.pixelColor(middle.x(), box.top() + 3).lightness() > 200, "white disc"
        assert image.pixelColor(box.left() + 1, box.top() + 1).lightness() < 80, "round: the capsule shows at its corners"
        overlay.shutdown()

    def test_the_orb_never_holds_up_the_session(self, qapp, monkeypatch):
        """Starting the GPU for the first orb takes about a second, longer than a session may wait to be shown."""
        overlay, _ = self._make(qapp, monkeypatch)
        orb_on_screen = []
        overlay.request.connect(lambda _request: orb_on_screen.append(overlay._orb_window.isVisible()))
        self._open_and_expose(qapp, overlay, 2)
        assert orb_on_screen == [False]
        _run_frames(overlay, 20)
        assert overlay._orb_window.isVisible()
        assert overlay._orb_window.windowOpacity() == pytest.approx(1.0, abs=0.01)
        overlay.shutdown()

        still, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, still, 3)
        assert still._orb_window.isVisible()
        still.shutdown()

    def test_orb_reflects_the_phase(self, qapp, monkeypatch):
        from desktop_app.orb_widget import OrbState

        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        _run_frames(overlay, 20)
        orb = overlay._orb_window.orb
        assert overlay._orb_window.isVisible()
        assert orb.orb_state is OrbState.LISTENING
        expected = {
            "looking": OrbState.THINKING,
            "thinking": OrbState.THINKING,
            "showing": OrbState.SPEAKING,
            "acting": OrbState.SPEAKING,
            "paused": OrbState.IDLE,
            "asking": OrbState.LISTENING,
        }
        for phase, state in expected.items():
            overlay.handle({"type": "phase", "session": 2, "phase": phase})
            assert orb.orb_state is state, phase
        # The whole orb sits inside the capsule, left of the words, on the capsule's own centre line.
        pill, circle = overlay._pill.geometry(), orb.width() * 0.4
        orb_x = overlay._orb_window.x() + overlay._orb_window.width() / 2
        orb_y = overlay._orb_window.y() + overlay._orb_window.height() / 2
        assert orb_x - circle > pill.x()
        assert orb_x + circle < pill.x() + overlay._pill.phase_label.x()
        assert pill.y() < orb_y - circle and orb_y + circle < pill.y() + pill.height()
        assert abs(orb_y - (pill.y() + pill.height() / 2)) <= 1
        overlay.shutdown()

    def test_only_the_capsule_takes_the_mouse(self, qapp, monkeypatch):
        from PyQt6.QtCore import Qt

        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        overlay.handle({"type": "phase", "session": 2, "phase": "listening", "detail": "open the menu"})
        for window in (overlay._orb_window, overlay._caption_window):
            flags = window.windowFlags()
            assert flags & Qt.WindowType.WindowTransparentForInput
            assert flags & Qt.WindowType.WindowDoesNotAcceptFocus
            assert flags & Qt.WindowType.WindowStaysOnTopHint
            assert window.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            assert window.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        overlay.shutdown()

    @pytest.mark.parametrize("window", ["_OrbWindow", "_CaptionWindow"])
    def test_a_failing_decoration_never_stops_the_session_or_hides_stop(self, qapp, monkeypatch, window):
        from PyQt6.QtWidgets import QPushButton

        import desktop_app.autopilot_overlay as mod

        overlay, emitted = self._make(qapp, monkeypatch)
        logs = []
        monkeypatch.setattr(mod, "debug_log", lambda msg, cat="": logs.append(msg))

        def boom(*_args, **_kwargs):
            raise RuntimeError("decoration-secret")

        monkeypatch.setattr(mod, window, boom)
        self._open_and_expose(qapp, overlay, 2)
        overlay.handle({"type": "phase", "session": 2, "phase": "acting", "detail": "words"})
        assert emitted == [{"type": "shown", "session": 2}]
        assert overlay.session() == 2
        stop = overlay._pill.findChild(QPushButton)
        assert stop.isVisible()
        assert all("decoration-secret" not in message for message in logs)
        stop.click()
        assert emitted[-1] == {"type": "stop"}

    def test_an_orb_that_cannot_paint_falls_back_to_a_plain_disc(self, qapp, monkeypatch):
        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        orb = overlay._orb_window.orb

        def boom(*_args, **_kwargs):
            raise ValueError("no picture")

        monkeypatch.setattr(orb.renderer, "draw", boom)
        image = orb.grab().toImage()
        assert image.pixelColor(image.width() // 2, image.height() // 2).alpha() > 200
        assert overlay.session() == 2
        assert emitted == [{"type": "shown", "session": 2}]
        overlay.shutdown()

    def test_eases_in_with_a_small_move(self, qapp, monkeypatch):
        from desktop_app.autopilot_overlay import PILL_TOP_MARGIN

        overlay, _ = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        rest = _two_screens()[0].available[1] + PILL_TOP_MARGIN
        assert overlay._pill.windowOpacity() < 0.5
        assert overlay._pill.y() < rest
        _run_frames(overlay, 20)
        assert overlay._pill.windowOpacity() == pytest.approx(1.0, abs=0.01)
        assert overlay._orb_window.windowOpacity() == pytest.approx(1.0, abs=0.01)
        assert overlay._pill.y() == rest
        overlay.shutdown()

        still, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, still, 3)
        assert still._pill.windowOpacity() == pytest.approx(1.0, abs=0.01)
        assert still._pill.y() == rest
        still.shutdown()

    def test_close_fades_out_while_stop_shutdown_and_a_new_session_clear_at_once(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QPushButton

        overlay, emitted = self._make(qapp, monkeypatch)
        self._open_and_expose(qapp, overlay, 2)
        _run_frames(overlay, 20)
        capsule = overlay._pill
        overlay.handle({"type": "close", "session": 2})
        assert overlay.session() is None and overlay._pill is None
        assert capsule.isVisible(), "still fading"
        assert not capsule.findChild(QPushButton).isEnabled()
        _run_frames(overlay)
        assert overlay._leaving == []
        assert not overlay._leave_timer.isActive()

        for ending in ("shutdown", "open"):
            self._open_and_expose(qapp, overlay, 3)
            overlay.handle({"type": "close", "session": 3})
            fading = list(overlay._leaving)
            assert fading
            if ending == "shutdown":
                overlay.shutdown()
            else:
                overlay.handle({"type": "open", "session": 4, "level": "guide"})
            assert overlay._leaving == []
            assert not any(window.isVisible() for window in fading)
            overlay.shutdown()

        self._open_and_expose(qapp, overlay, 5)
        windows = [overlay._pill, overlay._orb_window, *overlay._border_windows]
        overlay._pill.findChild(QPushButton).click()
        assert overlay._leaving == []
        assert not any(window.isVisible() for window in windows)

        still, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, still, 6)
        still.handle({"type": "close", "session": 6})
        assert still._leaving == []

    def test_frame_is_a_thin_soft_inward_glow(self, qapp, monkeypatch):
        from desktop_app.autopilot_overlay import BORDER_STRIP

        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, overlay, 2)
        image = overlay._border_windows[0].grab().toImage()
        fade = [image.pixelColor(200, y).alpha() for y in range(BORDER_STRIP)]
        assert fade[0] > 180, "noticeable at the edge"
        assert all(a >= b for a, b in zip(fade, fade[1:])), "only fades inwards"
        assert fade[8] < fade[0] / 2, "thin"
        assert fade[-1] < 12, "no hard inner edge"
        overlay.shutdown()

    def test_guide_frame_follows_a_change_of_orb_colour(self, qapp, monkeypatch):
        from desktop_app.orb_widget import orb_colour

        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        monkeypatch.setattr(orb_colour(), "name", "blue")
        self._open_and_expose(qapp, overlay, 2)
        blue = overlay._border_windows[0].grab().toImage().pixelColor(200, 1)
        monkeypatch.setattr(orb_colour(), "name", "emerald")
        green = overlay._border_windows[0].grab().toImage().pixelColor(200, 1)
        assert blue.blue() > blue.green() and green.green() > green.blue()
        overlay.shutdown()

    def test_cursor_is_a_dark_triangle_with_a_white_outline_at_the_hotspot(self, qapp, monkeypatch):
        from desktop_app.autopilot_overlay import CURSOR_HOTSPOT_X, CURSOR_HOTSPOT_Y

        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, overlay, 2)
        overlay.handle({"type": "cursor", "session": 2, "x": 200, "y": 200, "action": "move"})
        image = overlay._cursor_window.grab().toImage()
        near = [
            (x, y, image.pixelColor(x, y))
            for x in range(CURSOR_HOTSPOT_X - 6, CURSOR_HOTSPOT_X + 28)
            for y in range(CURSOR_HOTSPOT_Y - 6, CURSOR_HOTSPOT_Y + 28)
        ]
        dark = [(x, y) for x, y, c in near if c.alpha() > 230 and c.lightness() < 60]
        white = [(x, y) for x, y, c in near if c.alpha() > 230 and c.lightness() > 220]
        assert len(dark) > 40 and len(white) > 30
        assert abs(min(x for x, _ in white) - CURSOR_HOTSPOT_X) <= 3
        assert abs(min(y for _, y in white) - CURSOR_HOTSPOT_Y) <= 3
        overlay.shutdown()

    def test_mark_labels_are_dark_capsules_without_a_coloured_border(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        self._open_and_expose(qapp, overlay, 2)
        overlay.handle({
            "type": "marks",
            "session": 2,
            "marks": [{"shape": "box", "rect": [300, 200, 400, 240], "label": "Save"}],
        })
        window = overlay._mark_windows[0]
        label = window.placed[0].label_rect
        image = window.grab().toImage()
        x, y = label[0] - window.x(), label[1] - window.y() + label[3] // 2
        for offset in (0, 2, 4):
            pixel = image.pixelColor(x + offset, y)
            assert max(pixel.red(), pixel.green(), pixel.blue()) < 100
        overlay.shutdown()

    def test_open_control_with_brain_updates_pill_disclosure_and_accessible_text(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QPushButton

        overlay, emitted = self._make(qapp, monkeypatch)
        overlay.handle({"type": "open", "session": 20, "level": "control", "brain": "Codex"})
        qapp.processEvents()
        assert emitted == [{"type": "shown", "session": 20}]
        assert overlay._pill_level_label.text() == "Control · Codex"
        expected_note = "Your screen is sent to Codex while this is on"
        assert overlay._pill.toolTip() == expected_note
        assert overlay._pill.accessibleDescription() == expected_note
        assert overlay._pill_level_label.accessibleDescription() == expected_note
        assert overlay._pill_level_label.property("level") == "control"
        stop_btn = overlay._pill.findChild(QPushButton)
        assert stop_btn.accessibleName() == "Stop Control"
        assert _contains(_two_screens()[0].available, overlay._pill.geometry().getRect())
        overlay.shutdown()

    def test_open_with_empty_brain_shows_plain_level_and_no_cloud_disclosure(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch)
        overlay.handle({"type": "open", "session": 21, "level": "control", "brain": ""})
        qapp.processEvents()
        assert overlay._pill_level_label.text() == "Control"
        assert overlay._pill.toolTip() == ""
        assert overlay._pill.accessibleDescription() == ""
        overlay.shutdown()

    def test_level_event_switches_live_without_closing_or_re_emitting_shown(self, qapp, monkeypatch):
        from PyQt6.QtWidgets import QPushButton

        overlay, emitted = self._make(qapp, monkeypatch)
        overlay.handle({"type": "open", "session": 22, "level": "guide", "brain": "Claude"})
        qapp.processEvents()
        assert emitted == [{"type": "shown", "session": 22}]
        assert overlay._pill_level_label.text() == "Guide · Claude"
        stop_btn = overlay._pill.findChild(QPushButton)
        assert stop_btn.accessibleName() == "Stop Guide"

        # Event for another session is ignored.
        overlay.handle({"type": "level", "session": 99, "level": "control"})
        assert overlay._pill_level_label.text() == "Guide · Claude"

        overlay.handle({"type": "level", "session": 22, "level": "control"})
        qapp.processEvents()
        assert overlay.session() == 22
        assert emitted == [{"type": "shown", "session": 22}]
        assert overlay._pill_level_label.text() == "Control · Claude"
        assert overlay._pill_level_label.property("level") == "control"
        assert stop_btn.accessibleName() == "Stop Control"
        assert overlay._pill.toolTip() == "Your screen is sent to Claude while this is on"
        assert _contains(_two_screens()[0].available, overlay._pill.geometry().getRect())

        overlay.handle({"type": "level", "session": 22, "level": "guide"})
        assert overlay._pill_level_label.text() == "Guide · Claude"
        assert overlay._pill_level_label.property("level") == "guide"
        assert stop_btn.accessibleName() == "Stop Guide"
        overlay.shutdown()

    def test_pill_stays_inside_narrow_screen_with_long_brain_name(self, qapp, monkeypatch):
        from desktop_app.autopilot_overlay import ScreenInfo

        narrow = [
            ScreenInfo(
                physical=(0, 0, 260, 200),
                logical=(0, 0, 260, 200),
                available=(0, 0, 260, 180),
                scale=1.0,
                name="NARROW",
                primary=True,
            ),
        ]
        overlay, _ = self._make(qapp, monkeypatch, screens=narrow)
        overlay.handle({
            "type": "open",
            "session": 23,
            "level": "control",
            "brain": "A" * 40,
        })
        qapp.processEvents()
        overlay.handle({"type": "phase", "session": 23, "phase": "asking"})
        qapp.processEvents()
        assert _contains(narrow[0].available, overlay._pill.geometry().getRect())
        overlay.shutdown()

    def test_cursor_window_is_small_click_through_never_focused_and_positions_by_dpi(self, qapp, monkeypatch):
        from PyQt6.QtCore import Qt

        from desktop_app.autopilot_overlay import CURSOR_HOTSPOT_X, CURSOR_HOTSPOT_Y, CURSOR_WINDOW_SIZE

        overlay, emitted = self._make(qapp, monkeypatch)
        overlay.handle({"type": "open", "session": 24, "level": "control"})
        qapp.processEvents()
        assert emitted == [{"type": "shown", "session": 24}]
        assert overlay._cursor_window is None

        # Event for another session is ignored.
        overlay.handle({"type": "cursor", "session": 99, "x": 100, "y": 100, "action": "move"})
        assert overlay._cursor_window is None

        # Secondary monitor: physical (1100, 300) -> logical (1000, 200).
        overlay.handle({"type": "cursor", "session": 24, "x": 1100, "y": 300, "action": "move"})
        qapp.processEvents()
        cur = overlay._cursor_window
        assert cur is not None and cur.isVisible()
        assert cur.width() == CURSOR_WINDOW_SIZE
        assert cur.height() == CURSOR_WINDOW_SIZE
        assert cur.width() <= 120
        assert cur.x() + CURSOR_HOTSPOT_X == 1000
        assert cur.y() + CURSOR_HOTSPOT_Y == 200

        flags = cur.windowFlags()
        assert flags & Qt.WindowType.WindowTransparentForInput
        assert flags & Qt.WindowType.WindowDoesNotAcceptFocus
        assert flags & Qt.WindowType.WindowStaysOnTopHint
        assert flags & Qt.WindowType.FramelessWindowHint
        assert (flags & Qt.WindowType.Tool) == Qt.WindowType.Tool
        assert cur.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        assert cur.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        assert cur.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        # Clicking, typing and scrolling all render visibly without losing focus flags.
        for action in ("move", "click", "type", "scroll"):
            overlay.handle({"type": "cursor", "session": 24, "x": 1100, "y": 300, "action": action})
            qapp.processEvents()
            img = cur.grab().toImage()
            opaque = sum(
                1 for x in range(img.width()) for y in range(img.height())
                if img.pixelColor(x, y).alpha() > 20
            )
            assert opaque > 0, f"cursor action {action!r} rendered nothing"

        # Hiding the cursor window does not fail the session (not in _all_exposed check).
        cur.hide()
        overlay._check_still_shown()
        overlay._check_still_shown()
        assert overlay.session() == 24
        assert emitted == [{"type": "shown", "session": 24}]
        overlay.shutdown()

    def test_cursor_failure_does_not_fail_session(self, qapp, monkeypatch):
        import desktop_app.autopilot_overlay as mod

        overlay, emitted = self._make(qapp, monkeypatch)
        logs = []
        monkeypatch.setattr(mod, "debug_log", lambda msg, cat="": logs.append(msg))
        overlay.handle({"type": "open", "session": 25, "level": "control"})
        qapp.processEvents()

        def boom(*_args, **_kwargs):
            raise RuntimeError("cursor-secret")

        monkeypatch.setattr(mod, "_CursorWindow", boom)
        overlay.handle({"type": "cursor", "session": 25, "x": 200, "y": 200, "action": "click"})
        assert overlay.session() == 25
        assert emitted == [{"type": "shown", "session": 25}]
        assert overlay._cursor_window is None
        assert all("cursor-secret" not in m for m in logs)
        overlay.shutdown()

    def test_cursor_uses_capture_exclusion_and_is_removed_on_close_stop_shutdown_and_screen_change(
        self, qapp, monkeypatch
    ):
        import desktop_app.autopilot_overlay as mod
        from PyQt6.QtWidgets import QPushButton

        calls = []
        orig = mod._apply_win32_styles
        monkeypatch.setattr(mod, "_apply_win32_styles", lambda hwnd, click_through: calls.append((hwnd, click_through)) or orig(hwnd, click_through))

        overlay, _ = self._make(qapp, monkeypatch)
        overlay.handle({"type": "open", "session": 26, "level": "control"})
        qapp.processEvents()
        before = len(calls)
        overlay.handle({"type": "cursor", "session": 26, "x": 200, "y": 200, "action": "move"})
        assert len(calls) == before + 1
        assert calls[-1][1] is True

        # Screen change clears cursor window.
        overlay._on_screen_changed()
        assert overlay._cursor_window is None
        assert not overlay._cursor_timer.isActive()
        assert not overlay._cursor_idle_timer.isActive()

        # Close removes cursor window and timers.
        overlay.handle({"type": "cursor", "session": 26, "x": 200, "y": 200, "action": "click"})
        assert overlay._cursor_window is not None
        overlay.handle({"type": "close", "session": 26})
        assert overlay._cursor_window is None
        assert not overlay._cursor_timer.isActive()
        assert not overlay._cursor_idle_timer.isActive()

        # Stop removes cursor window and timers.
        overlay.handle({"type": "open", "session": 27, "level": "control"})
        qapp.processEvents()
        overlay.handle({"type": "cursor", "session": 27, "x": 200, "y": 200, "action": "click"})
        overlay._pill.findChild(QPushButton).click()
        assert overlay._cursor_window is None
        assert not overlay._cursor_timer.isActive()
        assert not overlay._cursor_idle_timer.isActive()

        # Shutdown removes cursor window and timers.
        overlay.handle({"type": "open", "session": 28, "level": "control"})
        qapp.processEvents()
        overlay.handle({"type": "cursor", "session": 28, "x": 200, "y": 200, "action": "move"})
        overlay.shutdown()
        assert overlay._cursor_window is None
        assert not overlay._cursor_timer.isActive()
        assert not overlay._cursor_idle_timer.isActive()

    def test_cursor_animations_off_runs_no_cursor_frame_timer(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        overlay.handle({"type": "open", "session": 29, "level": "control"})
        qapp.processEvents()
        overlay.handle({"type": "cursor", "session": 29, "x": 100, "y": 100, "action": "move"})
        overlay.handle({"type": "cursor", "session": 29, "x": 400, "y": 300, "action": "click"})
        assert not overlay._cursor_timer.isActive()
        assert overlay._cursor_window is not None
        assert overlay._cursor_window.x() + 48 == 400
        assert overlay._cursor_window.y() + 48 == 300
        overlay.shutdown()

    def test_control_frame_and_marks_paint_different_colour_from_guide(self, qapp, monkeypatch):
        overlay, _ = self._make(qapp, monkeypatch, animations=False)
        overlay.handle({"type": "open", "session": 30, "level": "guide"})
        qapp.processEvents()
        guide_img = overlay._border_windows[0].grab().toImage()

        overlay.handle({"type": "level", "session": 30, "level": "control"})
        qapp.processEvents()
        control_img = overlay._border_windows[0].grab().toImage()

        guide_px = guide_img.pixelColor(20, 1)
        control_px = control_img.pixelColor(20, 1)
        assert guide_px.alpha() > 0 and control_px.alpha() > 0
        assert guide_px.blue() > guide_px.red() + 80, "the default orb colour is blue"
        assert control_px.red() > control_px.blue() + 80, "warm while Jarvis may click"
        overlay.shutdown()

    def test_demo_parses_control_flag(self):
        from desktop_app.autopilot_overlay import _parse_demo_args

        assert _parse_demo_args([]).control is False
        assert _parse_demo_args(["--control"]).control is True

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
        overlay.handle({"type": "phase", "session": 6, "phase": "thinking", "detail": "words"})
        assert not overlay._frame_timer.isActive()
        assert not overlay._leave_timer.isActive()
        assert not overlay._orb_window.orb.is_animating()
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
        overlay.handle({"type": "phase", "session": 11, "phase": "asking", "detail": "which one?"})

        # Simulate removing the second monitor.
        monkeypatch.setattr(mod, "_current_screens", lambda: [screens[0]])
        overlay._on_screen_changed()
        qapp.processEvents()
        assert len(overlay._border_windows) == 4
        assert overlay._mark_windows == []
        assert overlay._pill is not None and overlay._pill.isVisible()
        assert overlay._pill_phase_label.text() == "Waiting for your answer"
        assert overlay._pill_detail_label.text() == "which one?"
        assert overlay._orb_window.isVisible() and overlay._caption_window.isVisible()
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
        overlay.handle({"type": "phase", "session": 13, "phase": "listening", "detail": secret})
        qapp.processEvents()
        assert all(secret not in m for m in logs)
        for w in [*overlay._border_windows, overlay._pill, overlay._orb_window, overlay._caption_window,
                  *overlay._mark_windows]:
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
