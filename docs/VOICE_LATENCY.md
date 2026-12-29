# Measuring PC voice replies

These timings cover a spoken question beginning with the wake name, with
faster-whisper on CPU, Ollama as the local judge, Codex replies and Piper.
The question needs no tools. The limits overlap, so adding them together
overstates the wait. Times are defaults unless indicated.

## Before speech

- The Windows microphone probe opens the selected input and samples for
  150 ms within a five-second check. Format retries try mono, stereo and
  the advertised channel count at configured and native rates, skipping
  duplicates. The daemon allows six seconds from the check starting and
  30 seconds overall before it starts loading the voice alongside Whisper.
- CPU Whisper tries the configured precision (int8 can fall back to float16
  then float32). A damaged cache can trigger one recovery. Rate limiting
  can trigger four waits of 2, 4, 8 and 16 seconds. Model downloads, native
  loading and the one-second synthetic audio warmup have no overall time
  limit. With a local base.en snapshot the six-thread model load measured
  0.43 s. The included Silero model loads separately without network access.
- Ollama probes run alongside Whisper. The routing timeout is eight seconds
  per inference probe. Roles sharing weights share a probe. Cloud mode
  skips chat and embedding probes and waits at most 250 ms in total after
  Whisper finishes. Local mode allows 60 s from the start of the probes.
  Outside low-power mode a bare wake can warm idle local Ollama chat in
  parallel with the next words.
- The configured Codex bridge prepares a spare session in the background.
  Initialisation has 15 s. Account lookup, each of up to five model pages,
  configuration lookup and thread creation each have 20 s. A ready spare
  avoids cold setup. An outstanding spare can take up to 20 s to join.
  An incoming request's deadline includes any remaining setup.

## From the last word to the first sound

| Stage | Work and waiting |
|---|---|
| Capture | 20 ms frames by default. Automatic runs locally and budgets 10 ms per 32 ms Silero window with WebRTC fallback. The last voiced frame can trail the word. The usual endpoint is 600 ms of silence. A chunk lasts up to 12 s plus 500 ms to find a pause, or 3 s plus grace during playback. |
| Continuing background talk | After 4 s of activity a quiet foreground can trigger two local checks at least 1.25 s apart. Only a reliable, unchanged, explicitly addressed request can end this way. See [turn detection](../src/jarvis/listening/turn_end.spec.md). |
| Recognition | One serial worker with eight queue places takes 16 kHz mono. A warm base.en question measured about 0.4 s on six CPU threads. Native inference and contention for the shared dictation lock have no hard deadline. A rejected API signature retries with basic flags. Optional owner verification runs on this worker. |
| Wake and intent | Echo, speaker, Stop and confirmation checks precede deterministic command routing. A confident match dispatches immediately. Otherwise an eligible request starts one judgement, with a six-second transport timeout and no second judgement of the same utterance. A literal leading request normally gets 350 ms before cancellation and fallback. A busy worker is skipped. A transport error can suppress calls for 30 s. |
| Collection | One second from the last voiced frame overlaps recognition and judgement. A wake name alone gets 4.5 s. Speech, pending transcripts and capture backlog over about 100 ms defer dispatch. Collection has a 180 s ceiling. Without callbacks the loop polls every 200 ms or 50 ms during judgement. |
| Dispatch | The serial voice worker waits for the shared query lock. The listener allows 90 s for a local reply or the bridge limit plus two seconds for cloud, including time queued. The Codex path skips the local planner, enrichment, router and chat loop. Only explicit early sharing can overlap cloud preparation with judgement. |
| Codex | The broker allows 90 s from submission, including queueing and cold setup. Lock and startup checks use 100 ms slices. The turn start call has 20 s. The harness scripts 1.5 s for one answer. The bridge never replays a failed request. Interruption and unsubscribe each have a three-second RPC limit. |
| Voice | An eligible safe sentence can start before final delivery. Otherwise the whole answer waits for successful completion. Piper renders locally and opens one output stream with 1,024-sample blocks. First audio took around 0.1–0.2 s after synthesis was requested in the fake device. The listener allows 15 s to first audio. Output driver latency beyond the callback needs a real device. |

After about 2.5 s the engaged listener reports what it is waiting for in
Logs or the tray. A reply still pending at seven seconds can announce its
stage once. Feedback is separate from the answer. Cancellation retires
the request even if native work takes longer to return.

## Reproduce offline

Run from the repository root with `src` on `PYTHONPATH` and the project
interpreter. Supply a local Piper voice with its adjacent JSON and an
existing faster-whisper base.en directory including the tokenizer.

```powershell
$env:PYTHONPATH = "$PWD/src"
.mamba_env/python.exe -m scripts.measure_spoken_request $voice $model --judge 1 3.9 never
```

The [harness](../scripts/measure_spoken_request.py) creates an isolated home,
renders a question with deterministic Piper settings and feeds stereo callback
blocks at 16, 44.1 and 48 kHz in real time. The listener, CPU Whisper, bridge
and synthesiser run normally. The microphone, judge, Codex app-server and
output device are doubles. No device or remote provider is required.
`dispatch` is the listener hand-off, `codex` is the scripted provider
receiving the turn, `sound` is the first non-silent output block and
`first audio` is the answer callback. All use milliseconds from the last
generated speech sample above 1% amplitude. A missing answer within the
12 s observation window returns a non-zero exit code.

Add `--noise $folder` to compare WebRTC, the bundled detector, optional
verified Silero v6.3 from that directory and Automatic. A 12 s sample
contains a two-second lead, a question with or without an 800 ms pause
and continuing synthetic noise or speech. Each bed runs at +20, +10
and +5 dB signal-to-noise ratio. These trials use a **simulated capture
clock** to separate endpoint decisions from CPU load. A detector cut
during a pause need not split the request. Check Automatic's dispatch
times for premature requests and its final-word check for completeness.
