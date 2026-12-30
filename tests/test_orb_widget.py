"""Behavioural tests for the floating orb widget."""

import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from desktop_app.orb_widget import (  # noqa: E402
    AudioLevelSource,
    OrbState,
    orb_state_for,
)


class TestStateMapping:
    def test_every_jarvis_state_maps_to_an_orb_state(self):
        from desktop_app.face_widget import JarvisState

        for js in JarvisState:
            assert isinstance(orb_state_for(js.value), OrbState)

    def test_asleep_is_offline_and_unknown_is_offline(self):
        assert orb_state_for("asleep") is OrbState.OFFLINE
        assert orb_state_for("not-a-state") is OrbState.OFFLINE

    def test_dictation_processing_reads_as_thinking(self):
        assert orb_state_for("dictation_processing") is OrbState.THINKING


class TestAudioLevelSource:
    def test_reports_none_when_never_fed(self):
        assert AudioLevelSource().current(now=100.0) is None

    def test_fresh_level_is_returned_and_clamped(self):
        src = AudioLevelSource(max_age_s=0.3)
        src.push(5.0, now=10.0)
        assert src.current(now=10.1) == 1.0
        src.push(-1.0, now=10.2)
        assert src.current(now=10.25) == 0.0

    def test_stale_level_expires_to_none(self):
        src = AudioLevelSource(max_age_s=0.3)
        src.push(0.6, now=10.0)
        assert src.current(now=10.5) is None


class TestSharedLook:
    def test_only_error_changes_the_selected_hue(self):
        from desktop_app.orb_widget import state_colours
        for state in OrbState:
            blue, violet = (state_colours(state, c) for c in ("blue", "violet"))
            assert (blue == violet) == (state == OrbState.ERROR)

    def test_synthetic_speech_envelope_varies_and_stays_in_range(self):
        from desktop_app.orb_light import synthetic_speech_level
        samples = [synthetic_speech_level(t / 30) for t in range(90)]
        assert all(0.0 <= s <= 1.0 for s in samples)
        assert max(samples) - min(samples) > 0.2


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _total_brightness(widget):
    image = widget.grab().toImage()
    lit = 0
    for x in range(0, image.width(), 4):
        for y in range(0, image.height(), 4):
            c = image.pixelColor(x, y)
            lit += (c.red() + c.green() + c.blue()) * c.alpha()
    return lit


class TestOrbWidget:
    def test_renders_something_and_resizes(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget(audio_source=AudioLevelSource())
        w.set_state_override(OrbState.LISTENING)
        for _ in range(30):                 # let the listening glow come up
            w.tick(1.0 / 30)
        w.resize(300, 300)
        small = _total_brightness(w)
        w.resize(640, 640)
        large = _total_brightness(w)
        assert small > 0
        assert large > small

    def test_non_square_sizes_paint_without_error(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget()
        for size in [(200, 600), (800, 240), (1, 1)]:
            w.resize(*size)
            w.grab()

    def test_animation_only_ticks_while_visible(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget(reduced_motion=False)
        w.set_state_override(OrbState.IDLE)
        assert not w.is_animating()
        w.show()
        assert w.is_animating()
        w.hide()
        assert not w.is_animating()

    def test_a_resting_orb_animates_at_a_lower_frame_rate_than_an_active_one(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget(audio_source=AudioLevelSource())
        w.set_state_override(OrbState.IDLE)
        w.show()
        for _ in range(90):
            w.tick(1.0 / 30)
        resting = w.frame_interval_ms()
        w.set_state_override(OrbState.LISTENING)
        w.tick(1.0 / 30)
        active = w.frame_interval_ms()
        assert w.is_animating()
        assert resting > active
        assert 1000 / active >= 30          # active states stay smooth
        w.hide()

    def test_override_wins_over_daemon_state(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget()
        w.set_state_override(OrbState.ERROR)
        w.tick(1.0 / 30)
        assert w.orb_state is OrbState.ERROR
        w.set_state_override(None)
        w.tick(1.0 / 30)
        assert w.orb_state is not OrbState.ERROR

    def test_states_render_differently(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        frames = {}
        for state in (OrbState.OFFLINE, OrbState.LISTENING, OrbState.THINKING, OrbState.ERROR):
            w = OrbWidget()
            w.resize(320, 320)
            w.set_state_override(state)
            for _ in range(45):
                w.tick(1.0 / 30)
            frames[state] = _total_brightness(w)
        assert frames[OrbState.OFFLINE] < frames[OrbState.LISTENING]
        assert len(set(frames.values())) > 1

    def test_accessible_state_and_transparency_without_graphics_context(self, qapp):
        from desktop_app.orb_widget import OrbWidget
        w = OrbWidget()
        w.resize(128, 128)
        for state in OrbState:
            w.set_state_override(state)
            w.tick(0.1)
            label = state.value.replace("_", " ")
            assert label in w.accessibleName().lower() and label in w.toolTip().lower()
            image = w.grab().toImage()
            assert not image.pixelColor(0, 0).alpha()
            assert image.pixelColor(image.width()//2, image.height()//2).alpha() == 255

    def test_reduced_motion_shows_changes_without_continuous_animation(self, qapp):
        from desktop_app.orb_widget import OrbWidget
        w = OrbWidget(reduced_motion=True)
        w.set_state_override(OrbState.SPEAKING)
        w.show()
        image = w.grab().toImage()
        for _ in range(20):
            w.tick(0.1)
        assert not w.is_animating()
        assert image == w.grab().toImage()
        w.set_state_override(OrbState.THINKING)
        assert image != w.grab().toImage()
        w.hide()

    def test_a_frame_stays_cheap_to_paint(self, qapp):
        from PyQt6.QtGui import QImage
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget(audio_source=AudioLevelSource())
        w.resize(380, 440)
        w.set_state_override(OrbState.SPEAKING)
        image = QImage(380, 440, QImage.Format.Format_ARGB32_Premultiplied)
        for _ in range(5):
            w.tick(1.0 / 30)
            w.render(image)
        start = time.perf_counter()
        for _ in range(20):
            w.tick(1.0 / 30)
            w.render(image)
        assert (time.perf_counter() - start) / 20 < 0.015

    def test_wake_flash_brightens_the_orb(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        def lit_after(wake):
            w = OrbWidget(audio_source=AudioLevelSource())
            w.resize(320, 360)
            w.set_state_override(OrbState.IDLE)
            for _ in range(60 if wake else 0):
                w.tick(1.0 / 30)
            w.set_state_override(OrbState.LISTENING)
            for _ in range(3):
                w.tick(1.0 / 30)
            return _total_brightness(w)

        assert lit_after(True) > lit_after(False)

    def test_injected_audio_source_drives_the_voice(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        src = AudioLevelSource()
        w = OrbWidget(audio_source=src)
        w.set_state_override(OrbState.LISTENING)
        for _ in range(20):
            src.push(0.9, now=time.monotonic())
            w.tick(1.0 / 30)
        assert w.model.voice > 0.5


class TestLiveVoiceLevels:
    def test_by_default_the_orb_follows_the_level_the_daemon_shares(self, qapp):
        from desktop_app.orb_widget import OrbWidget
        from jarvis import voice_levels

        w = OrbWidget()
        w.set_state_override(OrbState.LISTENING)
        for _ in range(20):
            voice_levels.publish(voice_levels.Voice.MICROPHONE, 0.9)
            w.tick(1.0 / 30)
        assert w.model.voice > 0.5

    def test_speaking_follows_jarvis_real_voice_rather_than_the_built_in_rhythm(self, qapp):
        from desktop_app.orb_widget import OrbWidget
        from jarvis import voice_levels

        w = OrbWidget()
        w.set_state_override(OrbState.SPEAKING)
        for _ in range(30):
            voice_levels.publish(voice_levels.Voice.JARVIS, 0.0)     # a pause in the reply
            w.tick(1.0 / 30)
        assert w.model.voice < 0.05


SIZES = [80, 128, 280]


def _floating(side, room=None, **kwargs):
    """A visible orb as the face window hosts it: room around the light's box on each side."""
    from PyQt6.QtCore import QRect
    from desktop_app.orb_widget import OrbWidget

    left, top, right, bottom = room if room is not None else (round(side * 0.3),) * 4
    w = OrbWidget(audio_source=AudioLevelSource(), **{"reduced_motion": False, **kwargs})
    w.swells = True
    w.resize(left + side + right, top + side + bottom)
    w.set_box(QRect(left, top, side, side))
    w.set_state_override(OrbState.IDLE)
    for _ in range(30):
        w.tick(1 / 30)
    return w


def _pixels(widget):
    import numpy as np
    from PyQt6.QtGui import QImage

    image = widget.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    data = image.constBits().asstring(image.sizeInBytes())
    return np.frombuffer(data, np.uint8).reshape(image.height(), image.width(), 4).copy()


def _distance(widget, pixels):
    """Each pixel's distance from the middle of the light, in box sides."""
    import numpy as np

    box = widget.box_rect()
    y, x = np.mgrid[:pixels.shape[0], :pixels.shape[1]] + 0.5
    return np.hypot(x - (box.x() + box.width() / 2), y - (box.y() + box.height() / 2)) / box.width()


def _solid_radius(widget):
    pixels = _pixels(widget)
    return float(_distance(widget, pixels)[pixels[:, :, 3] > 230].max())


def _pop(widget, steps=40, dt=1 / 60):
    """Wake the orb and yield its picture at every frame of the pop."""
    widget.set_state_override(OrbState.LISTENING)
    for _ in range(steps):
        widget.tick(dt)
        yield _pixels(widget)


class TestWakeSignal:
    @pytest.mark.parametrize("side", SIZES)
    def test_the_resting_light_keeps_its_size_when_there_is_room_around_it(self, qapp, side):
        import numpy as np
        from desktop_app.orb_widget import OrbWidget

        floating = _floating(side)
        plain = OrbWidget(audio_source=AudioLevelSource(), reduced_motion=False)
        plain.resize(side, side)
        plain.set_state_override(OrbState.IDLE)
        for _ in range(30):
            plain.tick(1 / 30)
        box = floating.box_rect().toRect()
        inside = _pixels(floating)[box.y():box.y() + side, box.x():box.x() + side]
        assert np.array_equal(inside, _pixels(plain))

    @pytest.mark.parametrize("side", SIZES)
    @pytest.mark.parametrize("edge", [None, "right", "corner", "near"])
    def test_the_swell_and_halo_are_never_clipped(self, qapp, side, edge):
        pad, near = round(side * 0.3), round(side * 0.08)
        room = {None: None, "right": (pad, pad, 0, pad), "corner": (pad, pad, 0, 0),
                "near": (pad, pad, near, pad)}[edge]
        w = _floating(side, room)
        for pixels in _pop(w):
            border = [pixels[0, :, 3], pixels[-1, :, 3], pixels[:, 0, 3], pixels[:, -1, 3]]
            # Only the last faint breath of the glow may reach the edge of a screen.
            assert max(int(line.max()) for line in border) <= 8

    @pytest.mark.parametrize("side", SIZES)
    def test_a_soft_halo_fades_outwards_without_a_hard_edge(self, qapp, side):
        import numpy as np

        w = _floating(side)
        pixels = list(_pop(w, steps=10))[-1]
        d, alpha = _distance(w, pixels), pixels[:, :, 3].astype(float)
        bands = [alpha[(d >= r) & (d < r + 0.02)].mean() for r in np.arange(0.5, 0.78, 0.02)]
        assert bands[0] > 60
        assert all(b <= a + 1 for a, b in zip(bands, bands[1:]))      # only ever fainter: no ring
        assert bands[-1] < 6

    def test_a_cramped_halo_fades_instead_of_becoming_an_outline(self, qapp):
        pad = round(128 * 0.3)
        rims = []
        for room in (None, (pad, pad, 0, 0)):
            w = _floating(128, room)
            pixels = list(_pop(w, steps=10))[-1]
            d = _distance(w, pixels)
            rims.append(pixels[:, :, 3][(d > 0.455) & (d < 0.465)].mean())
        assert rims[1] < 0.2 * rims[0], rims

    def test_the_halo_is_gone_when_the_orb_rests(self, qapp):
        w = _floating(128)
        for _ in _pop(w, steps=30):
            pass
        w.set_state_override(OrbState.IDLE)
        for _ in range(150):
            w.tick(1 / 30)
        pixels = _pixels(w)
        assert not pixels[:, :, 3][_distance(w, pixels) > 0.5].any()

    def test_the_orb_is_held_bigger_while_listening(self, qapp):
        w = _floating(128)
        idle = _solid_radius(w)
        for _ in _pop(w, steps=90):
            pass
        assert _solid_radius(w) > 1.05 * idle
        for _ in range(60):
            w.tick(1 / 30)
        held = _solid_radius(w)
        assert held > 1.05 * idle
        w.set_state_override(OrbState.IDLE)
        for _ in range(150):
            w.tick(1 / 30)
        assert _solid_radius(w) == pytest.approx(idle, abs=0.01)

    def test_a_host_without_room_keeps_its_size(self, qapp):
        from desktop_app.orb_widget import OrbWidget

        w = OrbWidget(audio_source=AudioLevelSource(), reduced_motion=False)
        w.resize(128, 128)
        w.set_state_override(OrbState.IDLE)
        for _ in range(30):
            w.tick(1 / 30)
        idle = _solid_radius(w)
        for _ in _pop(w):
            assert _solid_radius(w) == pytest.approx(idle, abs=0.012)

    def test_thinking_has_a_fainter_halo_than_listening(self, qapp):
        w = _floating(128)
        light = {}
        for state in (OrbState.LISTENING, OrbState.THINKING):
            w.set_state_override(state)
            for _ in range(90):
                w.tick(1 / 30)
            pixels = _pixels(w)
            light[state] = pixels[:, :, 3][(_distance(w, pixels) > 0.45) & (_distance(w, pixels) < 0.5)].mean()
        assert 5 < light[OrbState.THINKING] < 0.8 * light[OrbState.LISTENING]

    def test_reduced_motion_is_brighter_with_no_animation(self, qapp):
        import numpy as np

        w = _floating(128, reduced_motion=True)
        w.show()
        idle = _total_brightness(w)
        w.set_state_override(OrbState.LISTENING)
        first = _pixels(w)
        assert not w.is_animating()
        for _ in range(20):
            w.tick(1 / 60)
        assert np.array_equal(first, _pixels(w))
        assert _total_brightness(w) > 1.5 * idle
        w.hide()

    def test_a_wake_leaves_the_slow_idle_frame_rate_at_once(self, qapp):
        w = _floating(128)
        w.show()
        for _ in range(60):
            w.tick(1 / 30)
        resting = w.frame_interval_ms()
        w.set_state_override(OrbState.LISTENING)     # no frame has passed
        assert resting > 100 and w.frame_interval_ms() <= 17
        for _ in range(60):
            w.tick(1 / 30)
        assert w.frame_interval_ms() == w.ACTIVE_INTERVAL_MS
        w.hide()

    def test_only_the_light_takes_clicks(self, qapp):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtTest import QTest

        w = _floating(200)
        for _ in _pop(w, steps=90):
            pass
        clicks = []
        w.clicked.connect(lambda: clicks.append(True))
        centre = w.box_rect().center().toPoint()
        left = Qt.MouseButton.LeftButton
        QTest.mouseClick(w, left, pos=QPoint(2, 2))
        QTest.mouseClick(w, left, pos=centre + QPoint(120, 0))
        assert not clicks
        QTest.mouseClick(w, left, pos=centre + QPoint(96, 0))    # on the swollen light
        assert clicks == [True]


def test_choice_in_settings_drives_both_desktop_lights(qapp):
    from desktop_app.orb_widget import state_colours, orb_colour
    from desktop_app.settings_window import FIELD_METADATA
    from jarvis.config import get_default_config, update_config_values

    field = next(f for f in FIELD_METADATA if f.key == "orb_colour")
    default = get_default_config()[field.key]
    assert default == "blue"
    assert {label for _, label in field.choices} == {"Blue", "Grey", "Violet", "Emerald"}
    try:
        for value, _ in field.choices:
            assert update_config_values({field.key: value})
            orb_colour().reload()
            for state in (OrbState.LISTENING, OrbState.THINKING):
                assert state_colours(state) == state_colours(state, value)
    finally:
        update_config_values({field.key: default})
        orb_colour().reload()
