"""Play synthetic instructions through the real capture callback, Whisper and Control.

Run with python -m evals.measure_autopilot_live --voice PATH.onnx --model PATH
from the checkout with src on PYTHONPATH. Both models must be local. --wake
includes the wake word for comparisons with listeners that require it. --arrange
checks two invented windows, intercepting placement before any call to Windows.
"""
import argparse
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from faster_whisper import WhisperModel
from piper import PiperVoice, SynthesisConfig

from jarvis import daemon  # load the shared query lock outside the timed region
from jarvis.autopilot import session
from jarvis.autopilot.control import Executor
from jarvis.autopilot.observer import OpenWindow
from jarvis.autopilot.planner import Step
from jarvis.listening.listener import VoiceListener, _resample
from jarvis.tools.registry import run_tool_with_retries
from tests.test_autopilot_control import Hands, Screen, act
from tests.test_autopilot_session import Brain, Overlay

RATE = 16000


def render(voice, words):
    settings = SynthesisConfig(noise_scale=0., noise_w_scale=0.)
    samples = np.concatenate([chunk.audio_float_array for chunk in voice.synthesize(words, settings)])
    samples = _resample(samples, voice.config.sample_rate, RATE)
    audible = np.flatnonzero(np.abs(samples) > 0.01)
    return samples[audible[0]:audible[-1] + 1]


class Script:
    def __init__(self, delay):
        self.delay = delay

    def system(self, level):
        return level

    def act(self, brain, instruction, observation, *, history, **kwargs):
        time.sleep(self.delay)
        if history:
            return Step("done", "Saved.")
        if "click save" in instruction.casefold():
            return act(last=True, say="Saved.")
        return Step("say", "Please finish.")


def measure(model, source, first, second, delay, noise, arrange=False):
    cfg = SimpleNamespace(autopilot_enabled=True, autopilot_brain="local", autopilot_input_enabled=False,
                          whisper_model=source, whisper_language="en", wake_word="jarvis", wake_aliases=[],
                          voice_debug=False, fast_commands_enabled=arrange, speaker_verification="off")
    hands, overlay, actions = Hands(), Overlay(), []
    hands.during = lambda: actions.append(time.perf_counter())
    moves = []

    def place(act, cfg, stop):
        assert not stop.is_set()
        moves.append((act.window.hwnd, act.text))
        actions.append(time.perf_counter())
        return "verified by Windows"

    if arrange:
        hands.windows = lambda *args: (OpenWindow("w1", 7, 70, "editor", "Editor"),
                                       OpenWindow("w2", 8, 80, "chrome", "Google Chrome"))

    def run(name, args, task, ref):
        assert name == "autopilotAction"
        return run_tool_with_retries(None, cfg, name, args, "", "", "", 1, language="en",
                                     request_ref=ref, silent=True)

    service = session.AutopilotService(cfg, Screen(hands), Script(delay), executor=Executor(cfg, hands),
                                       make_brain=lambda *_: Brain(), reply_mode=lambda: "local",
                                       run_tool=run, watch=False)
    session.set_presenter(overlay)
    session.set_service(service)
    service.start("control")
    with patch("jarvis.listening.listener.create_intent_judge", return_value=None):
        listener = VoiceListener(None, cfg, None, None)
    listener.model = model
    listener._whisper_backend = "faster-whisper"
    listener._whisper_device = "cpu"
    listener._configure_audio(20)
    # Isolate the ordinary reply route from real desktop tools and providers.
    listener._dispatch_query = service.instruct
    listener._start_transcription_worker()

    def silence(seconds):
        return np.zeros(round(seconds * RATE), dtype=np.float32)

    prefix = np.concatenate((silence(.4), first))
    speech = np.concatenate((prefix, silence(.12), second))
    clip = np.concatenate((speech, silence(5)))
    if noise:
        clip += np.random.default_rng(42).normal(0, .004, clip.shape).astype(np.float32)
        # Model a detector stuck high even when WebRTC adapts to this noise.
        listener._vad = SimpleNamespace(is_speech=lambda *args: True)
    placement = patch("jarvis.autopilot.windows.perform", place)
    placement.start()
    start = time.perf_counter()
    try:
        for offset in range(0, len(clip) - 319, 320):
            time.sleep(max(0, start + (offset + 320) / RATE - time.perf_counter()))
            listener._on_audio(clip[offset:offset + 320, None], 320, None, None)
            listener._consume_audio_block(listener._audio_q.get(timeout=1))
            while not listener._transcription_results_q.empty():
                listener._handle_transcription_result(listener._transcription_results_q.get_nowait())
        if not actions:
            print(f"⚠️ No action within five seconds of the last word ({delay:.2f} s planner)")
            return False
        latency = actions[0] - start - len(speech) / RATE
        if arrange:
            valid = moves == [(8, "left"), (7, "right")] and len(actions) == 2
            last = actions[-1] - start - len(speech) / RATE
            print(f"⏱️ First move {latency * 1000:.0f} ms, last {last * 1000:.0f} ms relative to speech end"
                  f"   {'both correct' if valid else 'unexpected sequence'}")
            return valid and latency < 0 < last
        print(f"⏱️ CPU int8, {delay:.2f} s planner, {latency * 1000:.0f} ms after the last word,"
              f" {len(actions)} action(s)")
        return len(actions) == 1 and 0 < latency < 3.5
    finally:
        listener.stop()
        listener._finish_transcription_worker()
        session.set_service(None)
        session.set_presenter(None)
        placement.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--voice", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--noise", action="store_true")
    parser.add_argument("--wake", action="store_true")
    parser.add_argument("--arrange", action="store_true")
    parser.add_argument("--delays", type=float, nargs="+", default=[.9, 1.15, 1.4])
    args = parser.parse_args()
    voice = PiperVoice.load(args.voice)
    first = render(voice, ("Jarvis, " if args.wake else "") + ("move Chrome to the left." if args.arrange else "click save."))
    second = render(voice, "And also move Editor to the right." if args.arrange else
                    "And tell me whether the file is still open in the editor on the left.")
    model = WhisperModel(args.model, device="cpu", compute_type="int8", local_files_only=True)
    list(model.transcribe(first, language="en")[0])
    results = [measure(model, args.model, first, second, delay, args.noise, args.arrange)
               for delay in ([0.] if args.arrange else args.delays)]
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
