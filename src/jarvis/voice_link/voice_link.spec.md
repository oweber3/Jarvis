# Voice Link Specification

Home Assistant's voice pipeline can use Jarvis as its ears, brain and voice, so a voice satellite in any room (an Echo running an ESPHome voice firmware, for example) talks to Jarvis on this PC. The satellite wakes and records; Home Assistant sends the audio here, then the text, then the reply to be spoken, and plays the result on the satellite. Nothing is spoken at the PC. Home Assistant may run in another house: the two talk over the owner's private network or VPN, such as Tailscale. The Home Assistant side is the integration in `integrations/home_assistant/`; the owner's guide is `docs/HOME_ASSISTANT_VOICE_SETUP.md`.

## Principles

- **Off by default.** With `voice_link_enabled` false no socket is opened and nothing in this package runs.
- **Local.** Speech recognition is the PC's Whisper model and speech is a Piper or Kokoro voice already on the PC, whatever voice the PC itself uses. No cloud speech service is reachable from here, and an extension's voice output is never attached. The reply itself follows the active reply mode, as everywhere in Jarvis.
- **Private networks and paired devices only.** The same guards as phone access.
- **Anyone may be talking.** A satellite hears everybody in the house, so its requests are not the owner's: they get the small policy below, enforced in Jarvis and not by a prompt.
- **Nothing kept.** Audio, transcripts and replies stay in memory and out of every log. The only files are the paired devices and the short-lived pairing code, both hashed.

## A server of its own

The voice link is a small sibling of phone access (`remote/`), not more routes on it. A phone's token opens the owner's chat history, confirmations, quick actions and every tool; Home Assistant's must open three things. Two servers make that a property of the token and not of each route, and give the link its own switch, port and paired devices, so either works without the other. Shared code: the guarded HTTP layer (`remote/http_base.py`), pairing (`remote/pairing.py` with its own file names), client and host checks (`remote/networks.py`), audio helpers (`remote/voice.py`) and transcription (`remote/backend.py`).

| Module | Responsibility |
|--------|----------------|
| `voice_link/server.py` | `VoiceLinkServer`: routes, limits, error names |
| `voice_link/backend.py` | `DaemonBackend`: the only module that touches `jarvis.daemon`; transcription, one reply, conversations |
| `voice_link/voices.py` | Which voice, and `LinkVoice`: an engine of its own that renders and never plays |
| `voice_link/store.py` | `link_store`: the paired devices in `voice_link_devices.json` and `voice_link_pairing.json`, next to the database |
| `voice_link/runtime.py` | `start(cfg)` / `stop()`, called by the daemon |
| `voice_link/__main__.py` | `python -m jarvis.voice_link pair`, `devices`, `revoke <id>` |
| `tools/request_policy.py` | `SATELLITE_POLICY`: what a satellite may do |

## Configuration

| Key | Default | Meaning |
|-----|---------|---------|
| `voice_link_enabled` | `false` | Only a real `true` turns it on |
| `voice_link_host` | `0.0.0.0` | Address to listen on. The PC's Tailscale address answers on Tailscale only |
| `voice_link_port` | `8771` | 1024 to 65535. A port in use prints a warning and Jarvis runs without the link |
| `voice_link_voice` | `""` | `kokoro:<voice>` or `piper:<voice>`. Blank, or unknown, follows the PC's voice |
| `voice_link_location` | `""` | The town the satellite is in, for its weather |

Every key has a field in Settings > Connections > Home Assistant voice. Changes need a restart of Jarvis.

## API

HTTP and JSON unless stated. Every route except pairing needs `Authorization: Bearer <token>`. Host, Origin, fetch-site, content-type and body-size rules are those of `remote/remote.spec.md`. Errors are `{"error": "<name>"}`.

| Route | Request | Answer |
|-------|---------|--------|
| `POST /api/pair` | `{code, name}` | `{token, device_id}`; `403 bad_code` |
| `GET /api/status` | | `{speech_to_text, voice, voices: [{id, name}]}`; `speech_to_text` is `null` when ready, else a reason |
| `POST /api/transcribe` | `application/octet-stream`: 16 kHz mono 16-bit little-endian PCM, at most 120 s | `{text}`, empty for silence; `503 stt_disabled`, `stt_unavailable` or `stt_not_ready`; `500 stt_failed` |
| `POST /api/converse` | `{text, conversation_id?}` | `{reply}`; `503 busy`, `504 timeout`, `502 no_reply` |
| `POST /api/speak` | `{text, voice?}` | `audio/wav`, mono 16-bit; `400 unknown_voice`, `503 tts_unavailable` |
| `POST /api/unpair` | `{}` | Removes the calling device |

The traffic is plain HTTP. Tailscale encrypts it between the two machines; on a bare home network it is not encrypted.

Transcription uses the dictation engine's Whisper model, so `dictation_enabled` must be on.

### One reply

`converse` calls `daemon.submit_text_query` with the origin `satellite`, `tts=None` and a dialogue memory of its own, and waits. Jarvis runs one request at a time: when another is running it retries for up to 8 seconds, then answers `busy`. After 60 seconds, or when Home Assistant hangs up, the request is cancelled with `daemon.cancel_text_query`, which ends that request and nothing else the owner is running. The origin is fixed by the server; a client cannot choose it.

## What a satellite may do

`SATELLITE_POLICY` in `tools/request_policy.py` is the whole of it and the one place to change it:

- **Tools**: `webSearch`, `getWeather`, `getTime`, `calculator` and `homeControl`. Conversation and general questions need no tool.
- **Smart home**: lights only. Other devices are not found, listed, read or changed; "everything in the kitchen" means its lights.
- **Searches only when needed.** The model's instructions and, in Codex and Claude mode, the search tool's description (`tool_notes`) say to answer common knowledge directly and to search only for what changes or is not known: a needless search is slower to answer and fails when the search engine refuses it.
- **No confirmations.** An action that would ask for one is refused, because whoever answers may not be the owner. An approval already given to the owner's request is not used either. That includes changing more than ten lights at once and lights in `smarthome_confirm_devices`.
- **No personal memory.** The diary, the knowledge graph, the warm profile and `recallMemory` are not read, and nothing said through a satellite is written to them.

It is derived from the request's origin (`request_scope`), so no caller passes it and none can forget it. A tool absent from it does not exist for the request, including one added later, by an extension or by an MCP server.

| Route | How it holds |
|-------|--------------|
| Every tool call | `run_tool_with_retries` refuses a tool outside the policy before anything else, and anything that needs a confirmation. This is the enforcement; the rest keeps models from being offered what would be refused |
| Fast path | Matches only allowed tools. A clear command for another tool is refused in fixed words without a model |
| Local modes | The catalogue is the policy's: no MCP, router, planner, `toolSearchTool` or `stop` |
| Codex and Claude | The tool snapshot is filtered, and no desktop record or foreground window is shared. `homeControl` still needs `<mode>_share_smarthome` |
| Smart home | `homeControl` sees `Registry.only(kinds)` |
| Personality | The built-in ones apply. Custom text is withheld and the default is used, because the owner may have written personal details in it |
| Pending confirmations | A question waiting for the owner is neither answered nor cleared by a satellite's "yes" or "no" |
| The owner's follow-ups | Nothing a satellite does enters the desktop referents, the routine journal or the chat's steps |

The model is also told that it is on a shared speaker and what it cannot do (`instructions`), so that it says so. Eval: `evals/test_satellite_speaker.py`.

### Timers

Timers, alarms and reminders are not in the policy. Jarvis announces them at the PC only (`scheduler/scheduler.spec.md`), and `scheduleControl` can also read out the owner's reminders. Asked for one, Jarvis says that it cannot set it from this speaker and that nothing was set. Home Assistant has voice timers of its own that sound on the satellite.

### Place

A satellite may be in another town, so this PC's place is neither assumed nor told to the model. `voice_link_location` is used for its weather and given to the model; without it Jarvis asks which town. The time is this PC's time zone.

## Conversations

Follow-ups work within one Home Assistant conversation. Each pair of device and `conversation_id` has its own in-memory `DialogueMemory` (the 16 most recent, with the normal inactivity window). It never holds the owner's conversation, never joins it and never reaches the diary. A request without an id stands alone. In cloud modes the conversation is shared under the mode's own dialogue switch.

## Voice

`wanted_voice(cfg)`: `voice_link_voice` when it is a Kokoro or Piper voice Jarvis offers; otherwise the PC's Kokoro voice when `tts_engine` is `kokoro`; otherwise the PC's Piper voice. When its files are not on the PC, a Piper voice that is there speaks instead, and nothing is downloaded for it. The same Piper voice stands in when Kokoro cannot load; only a PC with no Piper voice at all downloads its own then. `/api/status` lists the voices on the PC. The engine is separate from the PC's live one and has no voice outputs, so a render cannot sound at the PC or reach a cloud voice. Renders run one at a time, and the default voice loads when the link starts. Text over 3000 characters is cut at a sentence end.

## Home Assistant integration

`integrations/home_assistant/custom_components/jarvis/`: a conversation entity (every language), a speech-to-text entity and a text-to-speech entity (English, the language of Jarvis's voices), on one config entry made from the address, port and pairing code. `client.py` knows nothing of Home Assistant.

- Its time limits outlast the server's, so Home Assistant hears Jarvis's reason: 75 s for a reply, 40 s for speech either way, 10 s for the rest.
- A failed reply is spoken as its reason ("I can't reach Jarvis..."). Failed speech in or out is an error in the pipeline and a warning in the log. No warning carries text, audio or the token.
- Setup is retried while the PC is off. A removed pairing starts Home Assistant's pair-again flow. Removing the integration unpairs it.
- The list of voices is the one read at setup.

`tests/test_home_assistant_integration.py` runs the client against the real server, and the entities and config flow against stand-ins for Home Assistant's classes.

## Logging

Debug category `voicelink`: starts and stops, refusals and outcomes by name, never text, audio, tokens or device names. For a satellite request the reply engine's console and debug lines carry sizes and tool names only, and prompts are never dumped to disk.
