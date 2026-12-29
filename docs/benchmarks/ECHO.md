# Echo cancellation benchmark

**Decision pending.** The owner's microphone and speakers need to show at least 6 dB less echo and no increase in overlap word errors on the same recordings. This is a standalone benchmark. Jarvis's listening and playback paths are unchanged.

## Windows package comparison

Published artefacts checked on 28 December 2026. Download sizes are for Windows x64 wheels and exclude dependencies.

| Package | Licence | Python 3.12 on Windows x64 | Maintenance and interface |
| --- | --- | --- | --- |
| Strands Labs [pywebrtc-audio 0.2.0](https://pypi.org/project/pywebrtc-audio/0.2.0/) | Apache-2.0 | CPython 3.12 wheel, 513,391 bytes | Released 3 September 2026. Public repository and release history. Direct AEC3 array interface with NumPy as its only runtime dependency. [Source and releases](https://github.com/strands-labs/pywebrtc-audio/releases) |
| [aec-audio-processing 1.0.1](https://pypi.org/project/aec-audio-processing/1.0.1/) | BSD-3-Clause | CPython 3.12 wheel, 920,835 bytes | Released 1 September 2025, the latest published release at the time of comparison. The source archive includes WebRTC AEC3. The SWIG wrapper configures capture and reverse streams separately, and PyPI lists no project repository. |
| [livekit 1.4.0](https://pypi.org/project/livekit/1.4.0/) | Apache-2.0 | Python 3 platform wheel compatible with 3.12, 10,940,275 bytes | Released 18 December 2026. Actively releasing SDK. The Python APM wraps local WebRTC audio processing and takes capture and reverse frames separately. The wheel also ships the RTC SDK and declares protobuf, types-protobuf, aiofiles and NumPy. [APM API](https://docs.livekit.io/reference/python/livekit/rtc/apm.html) |

Use **pywebrtc-audio 0.2.0** for the desk measurement. Its direct AEC3 binding is the smallest download of the three and ran locally on Windows x64 with Python 3.12.14. The other two candidates were compared using release metadata and published source or documentation.

## Simulated Windows results

Six Kokoro near-end phrases at each of three echo levels, using one 14-second, 16 kHz far-end signal. The simulation uses af_heart for playback and bm_george for near-end speech, which starts at 8 s. It models 65 ms of delay, four room reflections including the direct path, a decaying 200 ms room tail, 80 ppm clock skew and white microphone noise at 0.0015 full scale. It scores echo from 3 to 7 s and decodes each full overlapping utterance using local faster-whisper small.en on CPU with int8. The three decoder inputs are raw, AEC, and AEC scaled to the raw overlap RMS and clipped to the WAV amplitude range.

Each score triplet is raw / AEC / AEC with level restoration. Errors count substitutions, deletions and insertions, so a one-word phrase can incur multiple errors.

| Echo multiplier | Echo reduction | Estimated output lag | Lag-corrected speech gain | Total errors out of 22 words | Stop errors | Yes, go ahead errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 0.15 | 9.46 dB | 7.62 to 7.88 ms | -5.41 to -4.42 dB | 6 / 12 / 12 | 2 / 3 / 3 | 0 / 1 / 1 |
| 0.40 | 12.49 dB | 7.62 to 7.88 ms | -5.41 to -4.55 dB | 11 / 8 / 11 | 2 / 3 / 3 | 0 / 1 / 1 |
| 1.00 | 12.01 dB | 7.69 to 7.88 ms | -8.22 to -5.60 dB | 27 / 14 / 16 | 4 / 1 / 1 | 6 / 2 / 2 |

The decoder never emitted the word Stop at any level, with or without cancellation or level restoration. It emitted the complete phrase Yes, go ahead in the raw audio at multipliers 0.15 and 0.40 and lost it after cancellation at both levels. At 1.00 the complete phrase was absent in all three paths.

Level restoration did not improve total word errors at any tested echo level. This simulation found a recognition cost for short phrases at the two lower levels, despite clearing the 6 dB echo target at every level. No filtered take gave an exact one-word Stop transcript. AEC calls averaged 0.08 to 0.09 ms per 10 ms frame, with p95 around 0.12 ms.

Speech gain projects the processed waveform onto the clean voice after estimating lag by peak absolute cross-correlation within 30 ms either way. Speech-to-error ratio compares clean speech power with the power of the aligned sample-wise error. Lag is an estimate and may be unreliable when the speech is heavily suppressed. Speaker-reference alignment removes one constant offset and leaves clock drift in the signal. AEC timings exclude alignment, transcription and WAV I/O.

To reproduce, point the script to a local folder containing `lines.txt` and the 16 kHz float32 archives `af_heart.npz` and `bm_george.npz`, with keys `u00`, `u01` and so on keyed to the non-empty lines. Use the existing Python and wheel setup below.

```powershell
& $py scripts/measure_echo.py --simulate $clips --asr-model $model --language en
```

## Owner's desk session

1. From the worktree, open PowerShell. Use the existing Jarvis Python environment. Stage only the benchmark wheel in a temporary folder. The wheel download is the only network step.

   ```powershell
   $py = 'C:/path/to/jarvis/.mamba_env/python.exe'
   $wheel = Join-Path $env:TEMP 'jarvis-echo-aec3'
   & $py -m pip --isolated install --no-cache-dir --only-binary=:all: --no-deps --target $wheel pywebrtc-audio==0.2.0
   $env:PYTHONPATH = $wheel
   $env:HF_HUB_OFFLINE = '1'
   ```

2. Select the normal desktop microphone and speakers as Windows defaults and set the normal Jarvis playback volume. Use a local WAV of about 12 seconds of Jarvis speech with activity in both measurement intervals. Set the clip and take paths and run recording explicitly. Each take requires a new directory outside Git repositories.

   ```powershell
   $clip = 'C:/path/to/local-jarvis-speech.wav'
   $take = Join-Path $env:TEMP 'jarvis-echo-desk-01'
   & $py scripts/measure_echo.py $clip --record $take
   ```

3. Stay quiet through second 5 after playback starts. Speak a known phrase during seconds 6–10 while playback continues. Write the exact words you said into UTF-8 `words.txt` in the take folder. Use a local faster-whisper model directory containing `model.bin` and its model files, ideally the same model Jarvis uses. The recorder adds half a second of silence before playback, so 1–5 s and 6–11 s on the microphone timeline are starting points. Adjust them if needed to keep the first interval speech-free and capture the whole phrase in the second. WAVs may also be captured separately if the default devices cannot open a 16 kHz duplex stream.

   ```powershell
   $model = 'C:/path/to/existing/faster-whisper-model-snapshot'
   & $py scripts/measure_echo.py "$take/reference.wav" "$take/microphone.wav" --echo-only 0.5 6.02 --overlap 6.02 11.06 --asr-model $model --transcript "$take/words.txt" --language en --filtered "$take/filtered.wav"
   ```

4. Repeat with new take folders and include a take where the only near-end word is “Stop”. Compare before and after at normal speaking volume. Record the echo reduction and word errors for each take. A go requires at least 6 dB less echo with no increase in word errors. Keep the WAVs local and remove them when finished reviewing.
