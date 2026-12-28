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

One 12-second mono take at 16 kHz. The far signal used the first 12 seconds of concatenated Kokoro af_heart clips in key order at 0.6 amplitude. The near signal was bm_george clip u00 at 0.35 amplitude, inserted at 6 s. The acoustic path used a 65 ms delay, direct and reflected taps of 0.65, 0.22, -0.15 and 0.08 at samples 0, 173, 499 and 1011, and a 3,200-sample decaying random tail. Clock skew was 80 ppm. Additive white noise had a standard deviation of 0.0015 full scale. The random seed was 33. Echo was scored at 1–6 s and speech at 6–9.12 s.

| Metric | Simulated result |
| --- | --- |
| Estimated constant reference offset | +64.81 ms |
| Echo-only power reduction, including noise | 13.75 dB |
| Zero-lag speech gain before / after | +0.05 / −19.15 dB |
| Speech-to-error ratio before / after | +0.05 / −2.67 dB |
| Overlap word errors, local faster-whisper small.en CPU int8 | 4 → 1 out of 5 words (80% → 20% WER) |
| AEC call time per 10 ms frame, 1,200 frames | 0.090 ms mean, 0.127 ms p95 |

Speech gain projects the output onto the time-aligned clean speech. Speech-to-error ratio compares clean speech power with the power of the sample-wise error. Both waveform scores are sensitive to canceller latency and phase changes. The WER result covers one short phrase. Alignment removes one constant offset using the first five seconds and leaves drift for the canceller to handle. This is an offline measurement with access to the captured WAV. Frame timings cover calls to AEC, excluding WAV I/O, alignment and transcription.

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
   & $py scripts/measure_echo.py "$take/reference.wav" "$take/microphone.wav" --echo-only 1 5 --overlap 6 11 --asr-model $model --transcript "$take/words.txt" --language en --filtered "$take/filtered.wav"
   ```

4. Repeat with new take folders and include a take where the only near-end word is “Stop”. Compare before and after at normal speaking volume. Record the echo reduction and word errors for each take. A go requires at least 6 dB less echo with no increase in word errors. Keep the WAVs local and remove them when finished reviewing.
