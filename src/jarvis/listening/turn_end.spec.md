# Local speech and turn detection

The default `speech_detector` is `auto`. It checks the Silero file in
`faster_whisper/assets` without a download. Desktop packaging requires
this file. Explicit `webrtc` and `silero` choices keep their own behaviour.
Smart Turn is standalone and has no effect on listener timing.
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
| Bundled Silero (MIT) | silero_vad.onnx | 2313101 | 6b99cbfd39246b6706f98ec13c7c50c6b299181f2474fa05cbc8046acc274396 |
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
A daemon worker handles inference. Each complete window has one 10 ms
budget including queue time, measured with the high-resolution performance
counter. A missed deadline discards the private reply, clears recurrent
history and returns None until a fresh window succeeds. A successful window
clears the miss count. Three consecutive misses or a model error disable
the instance. The listener owns the loader and inference threads and signals and joins them on shutdown within a shared time budget. `reset()` forgets stream history including partial frames
and does not revive a failed model or clear the miss count.

## Continuous background speech

In Automatic, a detector still reporting speech 4 s after onset can
trigger a check once loudness stays below 45% of peak RMS for 350 ms.
The serial Whisper worker takes a snapshot only when free, with at least
400 ms of available pre-roll before foreground speech. Two identical
word sequences beginning with a literal wake name and request must span at
least the collection pause or 1.25 s, whichever is longer. Renewed foreground
speech clears the match. A snapshot without a reliable addressed request
ends checking for that utterance.

Checks skip pending confirmations, replies, possible playback overlap,
Autopilot, busy transcription and capture backlog. Another speaker or
any low-confidence segment cannot end a turn this way, whether or not a confidence callback is registered. Only ordinary listening can create a probe. A session change invalidates pending probes. Matching speech goes through
normal judgement and dispatch. The last foreground frame anchors the pause.
Up to one second of continuing quieter background is treated as silence,
ending immediately if foreground speech resumes. A changed utterance,
stream reset or late snapshot cannot complete a newer request.

## Turn decisions

Outside the audio callback, call `SmartTurn.submit(audio)`
with mono 16 kHz float32 samples in [-1, 1]. Only the last eight seconds are
copied. A busy detector or empty input returns None immediately. One daemon
worker at a time left-pads with silence, normalises, extracts Whisper log-mel
features (80 by 800) and evaluates the completion probability. Above 0.5
means finished. Invalid samples, failures and expired decisions give None.

Poll `decision.done()` before reading the verdict with `decision.result()`
or the completion score with `decision.probability()`. Both read the same
prediction and can wait up to the remaining deadline (150 ms from submission
by default).
A late result is discarded. Native inference can outlive its deadline and
occupies the single slot until it exits. Discard the decision if speech
resumes or the stream resets. Only a current True can support ending early.
False or None leaves the existing timing intact.

## Measurement

Run `python scripts/measure_turn_end.py FOLDER --models CACHE` with `src`
on PYTHONPATH. Recording folders inside Git checkouts are refused. Supply
one complete utterance per WAV (decoded locally to mono 16 kHz by PyAV)
or per mono 16 kHz float32 array in NPZ archives. Optional `--noise FOLDER`
adds recorded negatives alongside one-second synthetic silence, white noise,
hum, typing bursts and tone sequences. Only `--download` permits fetching.

Each clip starts with fresh VAD state. Any positive 20 ms frame counts as a
detection. A missed clip has none. The turn probes append 200 ms of silence
to a full clip or a prefix ending at a quiet interval in the middle third.
With `--pauses FILE.json`, the JSON object maps WAV filenames to lists of
natural pause start times in seconds, for example `{"example.wav": [1.2, 3.4]}`.
Only labelled pauses are probed, preserving recorded audio up to 200 ms
after each start. Choose pauses at least that long with speech afterwards.
A finished prediction on a prefix counts as a potential early cut-off.
The same scores are compared strictly above 0.5, 0.7, 0.9 and 0.95.
Timings include feature extraction and worker waits, excluding setup.
Unavailable trials are reported separately. Synthetic voices and inserted
pauses are weak evidence for turn-taking. These probes do not simulate the
listener's collection logic or establish safety on natural pauses.
