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
    def test_easing_and_volume_match_the_reference_after_one_frame(self):
        model = OrbModel()
        model.step(1/30, OrbState.SPEAKING, 0.8)
        frame = model.frame()
        assert frame.phase == pytest.approx((0.15 + 0.045 * (1.4 - 0.15) + 0.8 * 0.4) / 30)
        assert frame.amplitude == pytest.approx(0.04 + 0.045 * (0.35 - 0.04) + 0.8 * 0.12)
        assert frame.glow == pytest.approx(0.15 + 0.045 * (0.9 - 0.15) + 0.8 * 0.2)
        assert frame.brightness == pytest.approx(0.55 + 0.045 * 0.45)

    def test_equivalent_visual_states_follow_the_same_parameters(self):
        for first, second in [(OrbState.OFFLINE, OrbState.MUTED), (OrbState.THINKING, OrbState.STARTING)]:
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
