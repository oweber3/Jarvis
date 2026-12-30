"""Exercise the same state parameters, rendering and voice sequence on desktop and phone."""

import numpy as np
import pytest

from desktop_app.orb_light import OrbModel, OrbState


def _run(model, state, seconds, level=None, fps=30):
    for _ in range(int(seconds * fps)):
        model.step(1.0 / fps, state, level)


class TestOrbModelBehaviour:
    def test_idle_is_dimmer_than_listening_and_speaking(self):
        idle, listening, speaking = OrbModel(), OrbModel(), OrbModel()
        _run(idle, OrbState.IDLE, 2)
        _run(listening, OrbState.LISTENING, 2)
        _run(speaking, OrbState.SPEAKING, 2)
        assert idle.frame().glow < listening.frame().glow < speaking.frame().glow

    def test_offline_is_dimmer_than_idle(self):
        idle, offline = OrbModel(), OrbModel()
        _run(idle, OrbState.IDLE, 2)
        _run(offline, OrbState.OFFLINE, 2)
        assert offline.frame().glow < idle.frame().glow

    def test_listening_voice_follows_input_level(self):
        quiet, loud = OrbModel(), OrbModel()
        _run(quiet, OrbState.LISTENING, 1, level=0.02)
        _run(loud, OrbState.LISTENING, 1, level=0.9)
        assert loud.voice > quiet.voice + 0.5

    def test_voice_falls_back_when_level_stops(self):
        model = OrbModel()
        _run(model, OrbState.LISTENING, 1, level=0.9)
        peak = model.voice
        _run(model, OrbState.LISTENING, 1, level=0.0)
        assert model.voice < peak * 0.5

    def test_speaking_without_real_level_still_moves_with_a_voice(self):
        model = OrbModel()
        samples = []
        for _ in range(60):
            model.step(1.0 / 30, OrbState.SPEAKING, None)
            samples.append(model.voice)
        assert max(samples) > 0.3
        assert max(samples) - min(samples[20:]) > 0.1      # it rises and falls like speech

    def test_idle_ignores_sound(self):
        model = OrbModel()
        _run(model, OrbState.IDLE, 2, level=0.9)
        assert model.voice < 0.05

    def test_thinking_is_visually_distinct_from_listening(self):
        thinking, listening = OrbModel(), OrbModel()
        _run(thinking, OrbState.THINKING, 2, level=0.5)
        _run(listening, OrbState.LISTENING, 2, level=0.5)
        assert thinking.frame().pulse > listening.frame().pulse + 0.5
        assert thinking.voice < listening.voice

    def test_model_values_stay_in_unit_range(self):
        model = OrbModel()
        for state in OrbState:
            _run(model, state, 1, level=2.0)
            assert 0.0 <= model.frame().glow <= 1.1
            assert 0.0 <= model.voice <= 1.0
            assert 0.0 <= model.frame().pulse <= 1.0

    def test_huge_frame_gap_does_not_blow_up(self):
        model = OrbModel()
        model.step(30.0, OrbState.SPEAKING, 1.0)
        assert 0.0 <= model.frame().glow <= 1.1
        assert 0.0 <= model.flash <= 1.0


class TestOrbLight:
    def test_equivalent_visual_states_follow_the_same_parameters(self):
        for first, second in [(OrbState.OFFLINE, OrbState.MUTED), (OrbState.ERROR, OrbState.STARTING)]:
            a, b = OrbModel(), OrbModel()
            _run(a, first, 2)
            _run(b, second, 2)
            assert a.frame() == b.frame()

    @pytest.mark.parametrize("colour", ["blue", "grey", "violet", "emerald"])
    def test_every_state_has_a_fixed_circular_edge_and_transparent_margin(self, colour):
        from desktop_app.orb_light import palette_for, render
        for state in OrbState:
            model = OrbModel()
            _run(model, state, 3, level=1)
            pixels = render(model.frame(), 64, palette_for(state, colour))
            assert not pixels[[0, -1], :, 3].any()
            assert not pixels[:, [0, -1], 3].any()
            mask = pixels[:, :, 3] > 128
            assert np.array_equal(mask, np.rot90(mask))
            assert 48 <= mask[32].sum() <= 53
            assert pixels[:, :, :3][mask].min(axis=1).max() <= 239
            assert np.ptp(pixels[:, :, :3][mask].mean(axis=1)) > 15

    def test_context_loss_keeps_the_same_light_in_software(self, qapp, monkeypatch):
        from desktop_app import orb_renderer
        from desktop_app.orb_light import render
        model = OrbModel()
        _run(model, OrbState.LISTENING, 2)
        renderer = orb_renderer.Renderer()

        class LostContext:
            def draw(self, *args):
                raise RuntimeError("context lost")

            def close(self):
                raise RuntimeError("context already destroyed")

        monkeypatch.setattr(renderer, "_gpu", LostContext())
        expected = render(model.frame(), 56, "blue")
        for _ in range(2):
            image = renderer.draw(model.frame(), 56, "blue")
            assert not image.pixelColor(0, 0).alpha()
            assert image.pixelColor(28, 28).getRgb() == tuple(expected[28, 28])

    def test_available_gpu_matches_the_software_port(self, qapp):
        from PyQt6.QtGui import QImage
        from desktop_app.orb_light import palette_for, render
        from desktop_app.orb_renderer import Renderer

        renderer = Renderer()
        model = OrbModel()
        try:
            for state in OrbState:
                _run(model, state, 2, level=0.6)
                colour = palette_for(state, "blue")
                image = renderer.draw(model.frame(), 96, colour)
                if image.width() < 96:
                    pytest.skip("This platform uses the lower-resolution software renderer")
                rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
                actual = np.frombuffer(rgba.constBits().asstring(rgba.sizeInBytes()), np.uint8).reshape(96, 96, 4)
                expected = render(model.frame(), 96, colour)
                assert np.abs(actual.astype(int) - expected).mean() < 2
                assert not actual[0, :, 3].any()
        finally:
            renderer.close()


class TestWakeFlash:
    def test_waking_flashes_once_and_fades(self):
        model = OrbModel()
        _run(model, OrbState.IDLE, 2)
        assert model.flash < 0.01
        _run(model, OrbState.LISTENING, 0.1)
        assert model.flash > 0.5
        _run(model, OrbState.LISTENING, 2.5)
        assert model.flash < 0.05

    def test_every_resting_to_active_change_flashes(self):
        for resting in (OrbState.OFFLINE, OrbState.IDLE, OrbState.MUTED, OrbState.ERROR):
            for active in (OrbState.LISTENING, OrbState.THINKING, OrbState.SPEAKING, OrbState.DICTATING):
                model = OrbModel()
                _run(model, resting, 1)
                _run(model, active, 0.1)
                assert model.flash > 0.5, (resting, active)

    def test_moving_between_active_states_never_flashes(self):
        model = OrbModel()
        _run(model, OrbState.IDLE, 1)
        _run(model, OrbState.LISTENING, 3)
        for state in (OrbState.THINKING, OrbState.SPEAKING, OrbState.LISTENING):
            _run(model, state, 0.1)
            assert model.flash < 0.05, state

    def test_staying_at_rest_never_flashes(self):
        model = OrbModel()
        for state in (OrbState.OFFLINE, OrbState.IDLE, OrbState.MUTED, OrbState.ERROR):
            _run(model, state, 0.5)
            assert model.flash < 0.01


def _centre_luminance(model, colour="blue", size=96):
    """Mean luminance of the middle of the orb over a dark desktop."""
    from desktop_app.orb_light import render
    pixels = render(model.frame(), size, colour).astype(float)
    alpha = pixels[:, :, 3:4] / 255
    rgb = pixels[:, :, :3] * alpha + np.array([21, 24, 29]) * (1 - alpha)
    light = rgb @ np.array([0.299, 0.587, 0.114])
    y, x = np.mgrid[:size, :size] - (size - 1) / 2
    return float(light[np.hypot(x, y) <= 0.2 * size].mean())


def _woken(seconds=0.0, frames=1):
    """A resting orb that has just been seen listening, then ran ``seconds`` in ``frames`` equal frames."""
    model = OrbModel()
    _run(model, OrbState.IDLE, 2)
    model.step(1 / 8, OrbState.LISTENING, None)  # the frame the wake is seen on, after a slow idle one
    if seconds:
        for _ in range(frames):
            model.step(seconds / frames, OrbState.LISTENING, None)
    return model


class TestWakeSignal:
    @pytest.mark.parametrize("colour", ["blue", "grey", "violet", "emerald"])
    def test_the_orb_is_clearly_lit_within_150_ms(self, colour):
        settled = _centre_luminance(_woken(3, 90), colour)
        assert _centre_luminance(_woken(0.15, 5), colour) >= 0.9 * settled

    def test_listening_is_clearly_brighter_and_bigger_than_idle_while_it_lasts(self):
        idle = OrbModel()
        _run(idle, OrbState.IDLE, 3)
        for seconds in (1, 5, 30):
            listening = _woken(seconds, int(seconds * 30))
            assert _centre_luminance(listening) > 1.5 * _centre_luminance(idle)
            assert listening.scale > 1.05 > idle.scale == 1

    @pytest.mark.parametrize("frames", [1, 2, 9, 40])
    def test_the_wake_follows_elapsed_time_at_any_frame_rate(self, frames):
        reference, model = _woken(0.3, 18), _woken(0.3, frames)
        assert model.frame().brightness == pytest.approx(reference.frame().brightness)
        assert model.frame().glow == pytest.approx(reference.frame().glow)
        assert model.scale == pytest.approx(reference.scale)
        assert model.halo == pytest.approx(reference.halo)

    def test_it_swells_and_settles_and_is_over_within_700_ms(self):
        model = _woken()
        scales = [model.scale]
        for _ in range(42):
            model.step(1 / 60, OrbState.LISTENING, None)
            scales.append(model.scale)
        held = scales[-1]
        assert max(scales) > held + 0.03 and held > 1.05
        assert max(abs(b - a) for a, b in zip(scales, scales[1:])) < 0.04  # no jumps
        assert not model.popping
        _run(model, OrbState.LISTENING, 1)
        assert model.scale == pytest.approx(held, abs=0.005)

    def test_the_halo_blooms_once_then_holds_softly(self):
        model = _woken()
        seen = []
        for _ in range(60):
            model.step(1 / 60, OrbState.LISTENING, 0)
            seen.append(model.halo)
        held = seen[-1]
        assert max(seen[:15]) > 1.4 * held > 0
        peak = seen.index(max(seen))
        assert seen[peak:] == sorted(seen[peak:], reverse=True)
        for state in (OrbState.THINKING, OrbState.SPEAKING, OrbState.LISTENING):
            for _ in range(60):
                model.step(1 / 60, state, 0)
                assert model.halo < 1.2 * held, state

    def test_a_request_understood_at_once_blooms_too(self):
        """An instant command goes from idle straight to thinking, without a listening state."""
        model = OrbModel()
        _run(model, OrbState.IDLE, 1)
        _run(model, OrbState.THINKING, 0.15)
        bloom = model.halo
        assert model.popping and model.scale > 1.02
        _run(model, OrbState.THINKING, 3)
        assert model.scale == 1 and model.halo < 0.7 * bloom

    def test_only_a_wake_blooms(self):
        for resting, active in [(OrbState.IDLE, OrbState.DICTATING),
                                (OrbState.IDLE, OrbState.SPEAKING), (OrbState.THINKING, OrbState.LISTENING)]:
            model = OrbModel()
            _run(model, resting, 1)
            _run(model, active, 0.1)
            assert not model.popping, (resting, active)

    def test_the_halo_pulses_slowly_while_thinking_and_is_gone_at_rest(self):
        model = OrbModel()
        _run(model, OrbState.THINKING, 2)
        seen = []
        for _ in range(60):
            model.step(1 / 30, OrbState.THINKING, None)
            seen.append(model.halo)
        assert max(seen) > 1.2 * min(seen) > 0
        _run(model, OrbState.IDLE, 4)
        assert model.halo == 0

    def test_going_back_to_sleep_is_calm(self):
        model = _woken(2, 60)
        lit = model.frame().brightness
        model.step(1 / 30, OrbState.IDLE, None)
        model.step(0.15, OrbState.IDLE, None)
        assert model.frame().brightness > lit - 0.2 and model.scale > 1.04
        _run(model, OrbState.IDLE, 3)
        assert model.scale == 1 and model.frame().brightness == pytest.approx(0.55, abs=0.01)

    def test_reduced_motion_has_no_swell_or_bloom_but_is_still_brighter(self):
        idle, listening = OrbModel(), OrbModel()
        idle.step(0, OrbState.IDLE, None, still=True)
        listening.step(0, OrbState.IDLE, None, still=True)
        listening.step(0, OrbState.LISTENING, None, still=True)
        first = listening.scale
        listening.step(0.1, OrbState.LISTENING, None, still=True)
        assert not listening.popping and 0 < listening.halo < 1 and listening.scale == first
        assert _centre_luminance(listening) > 1.5 * _centre_luminance(idle)

    def test_thinking_differs_from_listening_in_a_still_picture(self):
        for still in (False, True):
            thinking, listening = OrbModel(), OrbModel()
            for _ in range(60):
                thinking.step(1 / 30, OrbState.THINKING, None, still=still)
                listening.step(1 / 30, OrbState.LISTENING, None, still=still)
            assert 0 < thinking.halo < 0.8 * listening.halo
            assert thinking.scale == 1 < listening.scale
            assert _centre_luminance(thinking) < 0.9 * _centre_luminance(listening)


def test_desktop_and_phone_use_the_same_reference_frames():
    import json
    from dataclasses import asdict
    from pathlib import Path
    from desktop_app.orb_light import palette_for, render

    golden = Path(__file__).resolve().parents[1] / "webchat-ui/src/phone/orbModel.golden.json"
    model = OrbModel()
    for case in json.loads(golden.read_text(encoding="utf-8")):
        for _ in range(case["steps"]):
            model.step(1 / 30, OrbState(case["state"]), case["level"])
        assert asdict(model.frame()) == pytest.approx(case["frame"])
        pixels = render(model.frame(), 96, palette_for(model.state, case["colour"]))
        for x, y, *expected in case["samples"]:
            np.testing.assert_allclose(pixels[y, x], expected, atol=1)
