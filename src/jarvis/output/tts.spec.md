# Voice Output (Text-to-Speech)

Jarvis speaks replies with one of three local engines. Every engine runs on this PC: there is no cloud voice, not even an optional one. Voice files are downloaded once from pinned addresses, checked, and then used offline.

| File | Holds |
|------|-------|
| `tts.py` | `Utterance`, the shared speaking queue, `PiperTTS` (the streaming player), `KokoroTTS`, `ChatterboxTTS`, `create_tts_engine`, speech text preprocessing |
| `kokoro.py` | Kokoro model files, voices, ONNX session and synthesis |
| `piper_voices.py`, `piper_voices.json` | The pinned catalogue of English Piper voices |
| `model_download.py` | `download_verified`, shared by both engines |
| `voice_preview.py` | `render_preview` and `play` for the Settings preview |

## Configuration

The voice is plain config, so anything that names a voice (Settings, a personality) uses the same keys:

| Key | Default | Meaning |
|-----|---------|---------|
| `tts_engine` | `piper` | `piper`, `kokoro` or `chatterbox`; any other value loads as `piper` |
| `tts_piper_voice` | `en_GB-alan-medium` | A catalogued Piper voice id; an unknown id loads as the default |
| `tts_piper_length_scale` | `0.65` | Piper speed (below 1.0 faster) |
| `tts_piper_sentence_silence` | `0.2` | Seconds of added silence between Piper sentences, kept within 0..2 |
| `tts_piper_model_path` | none | A Piper voice file of the user's own; wins over `tts_piper_voice` |
| `tts_kokoro_voice` | `bm_george` | One of `KOKORO_VOICES`; an unknown id loads as the default |
| `tts_kokoro_speed` | `1.0` | Kokoro speed, kept within 0.5..2.0 |
| `tts_kokoro_device` | `gpu` | `gpu` (graphics card) or `cpu` (processor); any other value loads as `gpu` |

Piper is the default for everyone. Nothing changes the engine or a default because of the hardware Jarvis runs on.

The desktop receives content-free milestones before the first Piper synthesis and when it returns samples, so an abrupt native exit leaves a useful diagnostic. Windows builds check the default voice by rendering one sentence through the preview path without playing it.

## Utterances

All three engines expose `open_utterance(completion_callback=None, duration_callback=None, first_audio_callback=None, *, cancel=None, failure_callback=None)`. It returns an `Utterance` with one place in the queue. Replies play in the order they open. A producer must finish or cancel its handle, including when it has no text.

- `append(sentence)` supplies one complete sentence. The engine applies the same link and Markdown preprocessing to each submission and ignores blank text. The speaking thread can synthesise and play the first sentence immediately. When the producer pauses, the thread waits for more text and the audio callback supplies silence. The reply stays open and speaking.
- `finish()` seals the input. Queued audio drains in order. Finishing an empty utterance completes it without opening a device or announcing speech.
- `cancel()` silences just this utterance, including after `finish()` while it is still draining. It discards queued text, aborts playback and suppresses completion. Further appends after finish, cancellation or a terminal error have no effect. Repeating finish or cancel is harmless.
- `speak(text, ...)` takes the same callbacks, opens one utterance, appends the whole text and finishes it. Blank requests and a disabled engine stay silent and invoke no callbacks. Both entry points check the optional request Stop event under the queue lock before accepting speech.
- `cancel_request(event)` cancels only entries opened with that request signal. A first-audio timeout leaves other queued speech alone.
- `interrupt()` cancels the current and all waiting replies, including any waiting for a voice to load. Every utterance owns a cancellation signal that stays set. A later reply starts independently. `stop()` also wakes and retires the worker. If synthesis outlasts the bounded join, the engine accepts no more speech until that worker exits.

`speaks_sentences` is true on every engine with `open_utterance`, so the listener can supply a local, Codex or Claude reply while the model writes it (`reply/streaming.spec.md`). `ready` tells whether the voice is loaded, so that opening an utterance does not wait for it.

The first-audio callback runs once when playback starts. The duration callback reports the total length of synthesised audio once, including configured pauses and the PC lead-in, excluding time waiting for the producer or synthesiser. Completion runs once after playback ends. When supplied, the failure callback replaces completion on an exception, when a non-empty reply reaches no audible output and when the output ends before it has taken the last sample, as when a speaker is unplugged. Its argument says whether any of the reply was heard. The listener uses this to close an unheard confirmation and report the speaker failure. Other callers still receive completion on failure. Callbacks run outside queue and device locks. An interrupted reply cannot open the listener's follow-up window through completion.

`utterance.spoken_text` records preprocessed submissions as their first samples reach an audible output. `get_last_spoken_text()` returns the text of the most recent utterance to reach an output. A new submission waiting in the synthesiser, the PC buffer or a cancelled queue contributes nothing. The unit of echo tracking is one append, including the single submission made by `speak`. There is no word alignment within a submission. `utterance.timeline` pairs each of those submissions with the wall time its playback began, and `utterance.interrupted` tells whether the utterance was cancelled before it had played to its end.

## Speaker recovery

If the PC output stream cannot open, Piper and Kokoro retry the open once
after a successful device refresh. The player keeps the first audio block.
It never retries a start or playback failure, since audio may already have
reached an output. Cancellation also prevents the retry.

The shared PortAudio lock protects device refreshes. A refresh requires
every stream to be closed, including previews and the microphone permission
probe. When only listener capture is open, the player asks the listener to
refresh between utterances and waits up to 1.5 seconds outside the lock.
If a refresh is unsafe, times out or fails, the usual playback failure
path applies.

## Engines

- **Piper** (`PiperTTS`): synthesis yields one chunk per sentence and playback starts with the first chunk while the rest are synthesised. Piper inserts the configured silence between non-empty chunks, including across appends, with no initial or trailing gap. The same samples reach the PC, extra voice outputs and `render`. Each utterance uses one playback stream and one selection of extra voice output (`extensions/extensions.spec.md`, Voice outputs). Ducking, interruption, timing and voice levels apply across all its sentences.
- **Kokoro** (`KokoroTTS`, a `PiperTTS` with a different voice loader): Kokoro-82M v1.0 on ONNX Runtime, using Piper's bundled espeak-ng for phonemes. It adds no Python package and no PyTorch. `KokoroVoice.synthesize` has the shape of `PiperVoice.synthesize`, so the same player streams it, with the same ducking, interruption and voice outputs.
- **Pronunciation data:** Piper and Kokoro both need espeak-ng's data folder, and its native code ends the whole process when the folder is missing. `jarvis_desktop.spec` bundles it as `piper/espeak-ng-data` and refuses to build without it. `requirements.txt` keeps `piper-tts` below 1.9, whose data is in a package named `piper_tts`.
- **Chatterbox** (`ChatterboxTTS`): voice cloning on PyTorch, synthesising and playing one submission at a time. The model loader emits desktop events around preparation so the tray can pair Hugging Face byte progress with model readiness. It feeds no extra voice outputs. The Settings row for the recording says to clone only your own voice or someone's who has consented.

**Starting.** The daemon starts the engine once the voice listener's microphone check is over, on the starting thread, while Whisper loads on the listener's thread (`listening/listening.spec.md`, Startup & Model Warmup). `start` loads the voice and warms any voice outputs before the speaking thread runs. The listener can be ready before the voice is. Opening a reply reserves its place in the queue before waiting for a start already in progress or starting the engine lazily. The start lock ensures concurrent requests share one load, one warm-up and one speaking thread.

### Kokoro

- Only English voices are offered (`a` American and `b` British; espeak voices `en-us` and `en`), matching the reply engine's English-only instruction, which applies to every engine.
- The first sentence of an utterance is synthesised clause by clause, so speech starts once its first clause is ready. Later sentences, including separate appends, are synthesised whole while earlier ones play. A window longer than the model's 509 tokens is split at clause, then word, boundaries without dropping text.
- The model's padding silence is cut to 30 ms before and 50 ms after the speech, then a pause is added: 0.15 s after a sentence, 0.06 s after a clause spoken on its own.
- With `tts_kokoro_device` `gpu` the ONNX session uses the graphics card when the installed ONNX Runtime offers `CUDAExecutionProvider` (the `onnxruntime-gpu` build with the CUDA 12 libraries), otherwise the processor; `cpu` always uses the processor; when ONNX Runtime moves a session to the processor after a failed CUDA run, the warm-up notices and Kokoro reports the processor; a CUDA session that fails to start falls back to the processor. A short warm-up run at load keeps the first reply from paying the first-run set-up.
- **Never mute.** When Kokoro cannot speak (its files are not downloaded, ONNX Runtime or the model fails to load), `KokoroTTS` loads Piper instead, prints the reason and that Piper is speaking, and records it in `fallback_reason`; `engine_in_use` says which engine is loaded. Synthesis failing while speaking (for example the graphics card running out of memory) does the same: before any audio of the reply, Piper speaks the whole reply; after some audio the reply ends there; later replies use Piper. A model that fails to load is checked against its SHA-256 and a damaged file is removed, so it downloads again on the next start.
- **Downloads only when chosen.** A Piper user never fetches Kokoro files. When Kokoro is chosen and its files are missing, `start` downloads them on a background thread while Piper speaks; once all are verified, the next reply loads Kokoro on the speaking thread and switches, so a reply never changes voice half-way. An interrupt while Kokoro loads cancels that reply. A failed download leaves Piper speaking and says so. Restarting the engine never starts a second download while one runs, and `download_kokoro` downloads one at a time within a process.

## Graphics card helper

`kokoro_gpu.py` installs, on request (`python -m jarvis.output.kokoro_gpu install|status|remove`), a separate environment in `~/.local/share/jarvis/kokoro-gpu` with pinned `onnxruntime-gpu` 1.31 and NVIDIA's CUDA 13 libraries (about 1.9 GB), checks it can use CUDA, and marks it ready. It is separate because those libraries would replace the CUDA 12 cuDNN Whisper loads and the ONNX Runtime Piper uses. With `tts_kokoro_device` `gpu` and the helper ready, the Kokoro model runs in a helper process (`kokoro_gpu_worker.py`, numpy and ONNX Runtime only, length-prefixed `.npz` frames over its pipes, fallback to the processor disabled so failures surface); Jarvis keeps phonemes, voices and audio. A helper that cannot start leaves Kokoro on the in-process path; one that stops mid-reply raises, and Piper takes over as for any Kokoro failure. A packaged Jarvis cannot install it. Measured on an RTX 5070: first sound about 0.15 to 0.26 s, 0.075 × real time.

## Voice files

- `download_verified(url, target, size, digest, algorithm, label, progress)` fetches to a `.part` file named for its process and thread (so two downloads of one file never share it), hashes while writing, and moves the file into place only when its size and digest match. The partial file is deleted whatever happens, and a failing progress callback (a closed Settings window) never stops the download. It returns whether a good copy is in place, which another download may have put there. An existing matching file is kept without a request. HTTP 429 is retried four times (2, 4, 8, 16 s). Progress lines use the `📥 <label>: NN%|| ...` form the desktop log viewer shows as a progress bar. The daemon's Piper and Kokoro automatic downloads emit a content-free desktop event on success or failure. Settings previews report progress in the preview panel.
- **Piper**: `piper_voices.json` is a pinned copy of the English entries of the Piper voice catalogue at release v1.0.0, with each voice's `.onnx` and `.onnx.json` size and MD5 digest. Files come from `https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/`. A voice outside the catalogue is never fetched; the message says to place its files and choose them as a custom voice file. Voices live in `~/.local/share/jarvis/models/piper`.
- **Kokoro**: `kokoro-v1.0.onnx` and `voices-v1.0.bin` from the kokoro-onnx `model-files-v1.0` release and `config.json` (the vocabulary) from `hexgrad/Kokoro-82M` at a fixed revision, each with its SHA-256 (about 354 MB in all, Apache-2.0 weights), in `~/.local/share/jarvis/models/kokoro`. `kokoro_files_present` checks every file exists with its pinned size.
- Nothing but the file requests is sent; there is no telemetry, and ONNX Runtime's telemetry is switched off before any session is created.

## Rendering for another device

Phone Access plays replies on the phone (`remote/remote.spec.md`, Reply audio). It uses the engine Jarvis already speaks with: the daemon's live engine renders the reply with `render(text)` (Piper, or Kokoro with its fall-back to Piper), without playing it, without ducking, interrupting or feeding the PC's voice outputs, and the samples become a WAV in memory. An engine without `render` (Chatterbox) is replaced for this purpose by a Piper voice built from the same Piper settings. No voice file is downloaded for a render: a voice that is not on disk gives no audio and the phone shows that nothing was spoken. The audio goes to the phone only and is never written to disk. A render runs beside whatever the PC is saying, as a Settings preview does, so the espeak-ng caveat under Preview applies to it as well.

The voice link (`voice_link/voice_link.spec.md`, Voice) renders with an engine of its own, never the live one and with no voice outputs, in `voice_link_voice`.

## Preview

`render_preview(values, text, progress)` builds the engine the daemon would build from the config `values` and returns the whole sample as samples, rate, the engine that spoke and the fallback reason. It first downloads what the choice needs (Kokoro's files, or a catalogued Piper voice not yet on disk), reporting progress. Chatterbox has no preview (`PreviewUnavailable`); a voice that cannot load raises `PreviewUnavailable` with the reason. `play` plays the samples on the default output and waits. The preview never writes `config.json`.

espeak-ng's voice is process-wide. Kokoro's phonemising holds a lock, but Piper's own does not, so in the packaged build (daemon and Settings in one process) a preview made while Jarvis is speaking can phonemise one sentence with the other voice's accent.

## Logging

`debug_log` (category `tts`) records engine loads and their device, Kokoro fallbacks, download outcomes, first audio latency, playback duration, cancellations, failures and preview renders. Reply text and downloaded file contents are never logged.

## Tests

`tests/test_tts_utterance.py` advances a fake audio device block by block to check timing, echo text, cancellation, callbacks and fallback. The other player suites are `tests/test_piper_tts.py`, `tests/test_tts_voice_outputs.py`, `tests/test_tts_interrupt.py`, `tests/test_tts_concurrent_start.py` and `tests/test_voice_latency.py`. Voice loading, settings and previews are covered by `tests/test_kokoro_tts.py` (fake ONNX session and one optional downloaded-model test), `tests/test_voice_downloads.py`, `tests/test_voice_preview.py`, `tests/test_config_voice.py` and `tests/test_settings_voice.py`.
