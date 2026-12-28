# Local speech and turn detection

These standalone detectors have no listener, configuration or microphone hooks.
All inference uses ONNX Runtime on the CPU with telemetry disabled. Audio stays
in memory. Debug messages contain availability and error types only.

## Model setup

Call `load_silero(folder)` or `load_smart_turn(folder)` explicitly during setup,
outside capture. Both are offline by default. Only `download=True` permits the
shared model verifier to fetch a missing or damaged file. Only pinned bytes
with the expected size and SHA-256 reach a session. Setup failure returns
`None`. Setup time, including any download, is separate from inference limits.

| Model | File | Bytes | SHA-256 |
|---|---|---:|---|
| [Silero v6.3](https://github.com/snakers4/silero-vad/releases/tag/v6.3), MIT | silero_vad.onnx | 2204103 | f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31 |
| [Smart Turn v3.2](https://huggingface.co/pipecat-ai/smart-turn-v3/tree/f766f81d3cfdf7737ac64aad813d91bbfd56bf93), BSD-2-Clause | smart-turn-v3.2-cpu.onnx | 8679182 | 2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f |

## Speech frames

`WebRTC(aggressiveness)` and Silero implement `SpeechDetector`. From one
consumer thread, pass `feed` a mono 16 kHz int16 NumPy frame of 10, 20 or
30 ms. True means speech, False means silence and None means unavailable.
WebRTC delegates each frame to the configured WebRTC VAD. Use WebRTC if
Silero is unavailable and retain the listener's energy fallback on WebRTC error.

Silero consumes 512 new samples with 64 samples of context and recurrent
state. It carries the remainder forward and returns the last decision
(initially silence) between windows. The speech threshold is at least 0.5.
A daemon worker handles inference. A failure or a wait exceeding 10 ms
disables that detector instance. `reset()` forgets stream history including
partial frames and does not revive a failed model.

## Turn decisions

On the listener thread, never the audio callback, call `SmartTurn.submit(audio)`
with mono 16 kHz float32 samples in [-1, 1]. Only the last eight seconds are
copied. A busy detector or empty input returns None immediately. One daemon
worker at a time left-pads with silence, normalises, extracts Whisper log-mel
features (80 by 800) and evaluates the completion probability. Above 0.5
means finished. Invalid samples, failures and expired decisions give None.

Poll `decision.done()` before reading `decision.result()`. The latter can
wait up to the remaining deadline (150 ms from submission by default).
A late result is discarded. Native inference can outlive its deadline and
occupies the single slot until it exits. Discard the decision if speech
resumes or the stream resets. Only a current True can support ending early.
False or None leaves the existing timing intact.

## Measurement

Run `python scripts/measure_turn_end.py FOLDER --models CACHE` with `src`
on PYTHONPATH. Use a recordings folder outside the repository containing
NPZ archives, one complete mono 16 kHz float32 utterance per array. Optional
`--noise FOLDER` supplies non-speech archives. Otherwise the negatives are
one-second silence and seeded white noise. Only `--download` permits fetching.

Each clip starts with fresh VAD state. Any positive 20 ms frame counts as a
detection. A missed clip has none. The turn probes append 200 ms of silence
to a full clip or a prefix ending at a quiet interval in the middle third.
A finished prediction on a prefix counts as a potential early cut-off.
Timings include feature extraction and worker waits, excluding setup.
Unavailable trials are reported separately. Synthetic voices and inserted
pauses are weak evidence for turn-taking. These probes do not simulate the
listener's collection logic or establish safety on natural pauses.
