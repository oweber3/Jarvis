Data privacy comes first, always. Do not expose personal information externally without an explicitly configured integration, and do not add telemetry.

Jarvis is local and offline-first by default. No proprietary cloud service may ever become a required dependency, and all existing local functionality must continue working fully offline without external providers. Optional model-provider adapters (such as OpenAI-compatible endpoints or a custom model router) are permitted when intentionally and explicitly configured by the user, but the core offline path remains the baseline. When evaluating integrations, avoid hard dependencies on vendor-locked cloud services and prioritise self-hostable protocols and local equivalents.

All user-facing command line output should make use of emojis. Especially an initial emoji to start off the lines that depict what the line is about. Output should make use of indentation spacing to establish a visual hierarchy and aim to make output as easy to sift through as possible. Exception: Windows .bat scripts cannot use emojis (cmd.exe doesn't render Unicode properly).

Any important point in our logical flows should have debug logs using the `debug_log` method from `src/jarvis/debug.py`. Avoid excessive logging to keep the logs easily readable and actionable.

Any code change must either adhere to our spec files perfectly or you should ask the user to confirm changes, which should also propagate to the specs themselves. Spec files follow the \*.spec.md format and live next to the code that implements them. Always search for related spec files before starting any work. When corrected about how something should work, check if there's a spec for it and whether it needs updating.

### Spec File Registry

Windows application, window (including virtual desktops) and path controls (including open-by-name file search and Steam games) are specified in `src/jarvis/platform/windows/apps_paths.spec.md`.

Local extensions in `extensions/<name>/` keep their own spec files next to their code; search there too.

| Spec file | Covers | Key principles |
|-----------|--------|----------------|
| `src/jarvis/selection_edit/selection_edit.spec.md` | Edit selected text by voice (`editSelection`), Windows selection access, local rewrite and desktop preview | Voice at the PC only. The original and result stay private. Replace only the verified selection after approval, otherwise offer Copy. |
| `src/jarvis/fastpath/fastpath.spec.md` | Deterministic whole-utterance local commands, locale phrases, engine/listener hooks | One routine tool through central safety; uncertain requests fall through; no LLM |
| `src/jarvis/bridge/bridge.spec.md` | Reply modes (local, Codex, Claude, API) and runtime switching by voice, text and tray among the modes allowed in Settings; shared layer of the background reply bridges: request broker, `jarvis_execute` tool contract and snapshot, tool execution, confirmation, delivery, reply path, per-mode sharing settings, runtime handle | A cloud mode that is not allowed is never entered; local mode is the offline baseline and starts nothing; every tool runs through central safety on the query thread; final delivery requires a successful turn, eligible PC voice replies can start during it; failures are explicit, never rerouted to a model or replayed |
| `src/jarvis/api_bridge/api_bridge.spec.md` | Optional API replies through a streaming Chat Completions provider, Settings > Assistant > Custom API, address-bound key, usage | Off by default, separately billed, HTTPS except loopback, no redirects or replay, key only in Credential Manager, shared bridge safety and privacy |
| `src/jarvis/claude_bridge/claude_bridge.spec.md` | Optional background Claude reply mode: headless Claude Code CLI per request, stream-json protocol, in-process MCP tool server on the same pipe, child-only environment (analytics off), isolation flags, subscription-only sign-in, spare session, failure mapping, instructions | Claude does the reasoning in hidden Jarvis-owned processes; no shim, socket or API key; builds on the shared bridge contract |
| `src/jarvis/codex_bridge/codex_bridge.spec.md` | Optional background Codex reply mode: per-request ephemeral sessions and ownership, spare thread, preflight, dynamic tool transport, failure mapping, instructions, config migration and return to local | Codex does the reasoning in a hidden Jarvis-owned process; builds on the shared bridge contract |
| `src/jarvis/codex_bridge/app_server.spec.md` | The Jarvis-owned `codex app-server` child: hidden start, JSON-RPC over pipes, isolation overrides, executable resolution, measured tool surface and persistence | Owns only its own process; process-scoped config only, never edits the user's Codex files; the reader thread never executes |
| `src/desktop_app/desktop_app.spec.md` | System tray app, startup flow, daemon integration, windows, theme, updates | Desktop is separate from core; jarvis has no knowledge of desktop_app |
| `src/desktop_app/orb_widget.spec.md` | Floating voice orb, splash and phone shader, colour selection, window controls and the live voice levels the daemon shares (`jarvis.voice_levels`) | Pure model separate from painter; animates only while visible; real amplitude optional with graceful fallback |
| `src/desktop_app/wake_overlay.spec.md` | Wake screen effect: soft holographic light on every screen's edges that breathes and pulses with the state, from the wake word until the conversation ends (`wake_overlay_enabled`), edge windows, full-screen skip, Windows helpers | Click-through, never focused, never covers the middle of a screen; animates only while visible and repaints only what changed; removes every window when done |
| `src/desktop_app/pointer_ring.spec.md` | Pointer ring: a small glowing ring round the mouse pointer while gesture snapping is on (`gesture_snap_pointer_ring`), the flag poll, the follow window | Click-through, never focused, hollow so the tip is uncovered; follows the real pointer on every monitor; timer only while visible; nothing captured or logged |
| `src/desktop_app/autopilot_overlay.spec.md` | What shows that Autopilot is on: the frame on every screen in the level's colour, the status pill with its Stop button and who sees the screen, Jarvis's own cursor in Control, and marks with labels (circle, box, arrow) on mixed-DPI monitors | `shown` only once every window is really visible, `failed` otherwise; frame and marks click-through, nothing takes focus; excluded from screen captures; labels never logged |
| `src/desktop_app/settings_window.spec.md` | Searchable Settings, provider selection, privacy table, extension pages, validated edits and restart notice | Explicit permissions, immediate per-field writes, sparse config, concurrent edits and unknown keys preserved |
| `src/desktop_app/setup_wizard.spec.md` | First-run wizard (Ollama, models, Whisper, location) | Minimal friction; only shown when user action required; doesn't configure everything |
| `src/jarvis/dictation/dictation.spec.md` | Hold-to-dictate engine, hotkey, clipboard paste | Independent from assistant pipeline; shared Whisper model; pause flag on listener |
| `src/jarvis/output/tts.spec.md` | Voice output: Piper (default), optional Kokoro and Chatterbox engines, `tts_engine` / voice / speed keys, verified voice downloads (pinned Piper catalogue, Kokoro files), Kokoro's fallback to Piper, the Settings preview | Every voice is local, never a cloud voice; Piper stays the default and nothing switches engine for the hardware; Kokoro files download only when chosen; Jarvis is never mute (Piper stands in) |
| `src/jarvis/listening/listening.spec.md` | Voice listener, wake word detection, audio pipeline, optional speaker verification and barge-in | Transcript-first wake; the owner's voiceprint is local biometric data (never logged, never sent, deletable); verification never blocks speech when unavailable |
| `src/jarvis/listening/turn_end.spec.md` | WebRTC and optional Silero speech detection, standalone Smart Turn v3 CPU completion predictions and offline measurements | Verified background loading for Silero, bounded inference, local audio only, WebRTC fallback |
| `src/jarvis/reply/reply.spec.md` | LLM reply generation, tool use, profiles | Tools return raw data; profiles handle formatting |
| `src/jarvis/reply/streaming.spec.md` | Local, Codex and Claude voice replies spoken sentence by sentence, starting while the model writes: which responses may start early, sentence cutting, redaction across pieces, interruption and failure, what the conversation keeps | Only eligible local prose or an identified cloud answer starts early, no replacement or replay after speech begins; cut by shape, never by word lists; never speaks tool text, reasoning or secrets; an interrupted reply is remembered only as far as it was heard; text and phone replies unaffected |
| `src/jarvis/reply/evaluator.spec.md` | **Deprecated** — the evaluator has no implementation; preserved for reference | Replaced by the planner; see planner.spec.md |
| `src/jarvis/reply/planner.spec.md` | Task-list planner: pre-loop query decomposition + direct-exec step resolver for small models | Fail-open; rides warm small model chain; advisory for large models, direct-exec for small |
| `src/jarvis/platform/windows/windows.spec.md` | Windows OS layer and the `systemVolume`, `mediaControl`, `systemInfo`, `systemSettings` (settings pages, brightness, power plan, audio output) and `inputControl` (hotkeys, clipboard) tools, and the output gesture snapping drives | OS functions know nothing of tools or the LLM; lazy OS imports; every OS call time-bounded; pause never toggles; routine actions need no confirmation |
| `src/jarvis/platform/windows/workspaces.spec.md` | Named windows workspaces (`windows_workspaces`): browser windows and apps opened and placed in one request, `workspaceControl` tool, fast path | Config-driven (no code to add one); whole workspace validated before anything launches; one launch per item, never relaunched; paths and URLs never leave `config.json` or reach logs/results |
| `src/jarvis/routines/routines.spec.md` | Routines (`routines`): named chains of existing tool calls run in one request, whole-routine validation against the live registry, ordered steps, per-step results, the recent-actions journal, saving from what Jarvis did with a confirmed read-back, `routineControl` tool, fast path, bridge snapshot rules | Platform-neutral; config-driven, no code per routine; every step goes through central safety on every run and a definition never pre-approves anything; steps come only from executed calls; changes always confirm; no arguments, paths or URLs in results or logs |
| `src/jarvis/scheduler/scheduler.spec.md` | Local scheduler: timers, alarms and reminders (`scheduleControl` tool, `timers` fast-path family, `scheduled_items` in the Jarvis database, missed items announced once at start), announcements through the normal output (`deliver_announcement`), scheduled routines and briefings | One daemon thread, wall-clock checks, fires once; times come from tool arguments, never parsed words; a scheduled routine runs only when every step is `SAFE` and is never auto-confirmed; local only, no labels in logs |
| `src/jarvis/devices/roku.spec.md` | Roku TV control (`roku_host`, `tvControl` tool, ECP client, SSDP recovery, `tv` fast-path family) | Local network only, no cloud; address in config only and private ranges only; routine actions SAFE (power off included); honest failure when the TV is unreachable or Control by mobile apps blocks it; tests use a fake ECP server and never command the real TV |
| `src/jarvis/smarthome/smarthome.spec.md` | Smart home (`smarthome_*`): Home Assistant (WebSocket, exposed entities only) and MQTT discovery connectors, shared device model and name resolution, `homeControl` tool, safety tiers for locks, alarms, garage doors and scripts, `home` fast-path family, Smart Home settings page, `python -m jarvis.smarthome`; setup guide in `docs/SMART_HOME_SETUP.md` | Off by default; local network only, never a manufacturer cloud; tokens and passwords only in Credential Manager; only devices the user exposed; unlock, disarm, garage and gate open, scripts and large changes confirm; not shared with a cloud provider unless `<mode>_share_smarthome`; no device names or addresses in logs |
| `src/jarvis/apple_music/apple_music.spec.md` | Apple Music (`apple_music_enabled`, `apple_music_country`, `playMusic` tool): catalogue lookup through the public iTunes Search API, opening items in the Apple Music app by `musics://` link, starting them through UI Automation patterns, library playlists from the app's sidebar, confirmation through the Windows media session | Off by default; the search text is the only thing sent and only for songs, albums and artists; playlists never leave the PC; controls found by automation id and catalogue names, never localised text; a page showing another item is never played; nothing personal in logs |
| `src/jarvis/extensions/extensions.spec.md` | Local extensions (`extensions_enabled`, `extensions_dir`): loading the user's own code from `extensions/<name>/`, `ExtensionAPI` (tools, fast-path phrases, settings pages, voice outputs, start and stop, state events, device referents), the `VoiceOutput` contract in the Piper engine | Nothing loads unless named; a broken extension warns and is skipped; everything it adds goes through central safety and the normal paths; core never names a particular extension |
| `src/jarvis/autopilot/autopilot.spec.md` | Autopilot (`autopilot_*`): a session the user starts in which Jarvis works with the window in front, pointing and explaining step by step (Guide) or doing what is asked (Control); its own model and effort (local, Codex, Claude or API, `autopilot_brain`), `autopilotControl` tool, internal `autopilotAction` tool, `autopilot` fast-path family, looking (controls in one UI Automation call, capture and OCR when they say little), deciding (one model call per look, answer checked), acting (UI Automation patterns, then real input), pausing for the user's own input, ways of ending, the pipe to the overlay, evals `evals/test_autopilot_guide.py` and `evals/test_autopilot_control.py` | Off by default; only the user starts it, never a model, routine, schedule or phone; no session without its visible frame; Guide only points; every action in Control goes through central safety and is judged by the control Windows reports; a cloud model sees the screen only with `autopilot_share_with_cloud`, real input only with `autopilot_input_enabled`; excluded apps never read; screen text is untrusted; nothing of the screen in logs |
| `src/jarvis/gestures/gestures.spec.md` | Webcam hand tracking for gestures: `HandTracker` pipeline (OpenCV capture through Media Foundation or DirectShow, MediaPipe Hand Landmarker, mirrored `HandFrame` landmarks to subscribers), verified model download, landmark recordings, `python -m jarvis.gestures` diagnostic with `--preview` and `--snap`; gesture snapping (`gesture_snap_*`, `gestureControl` tool, fast path): gestures recognised by counting raised fingers (per-finger curl with hysteresis, debounced): one finger aims the pointer with comfort-box scaling and One Euro smoothing, a fist grabs the window under the pointer, moves it with the hand and snaps it into the FancyZones zone when a finger rises again, two fingers scroll like a joystick, an open hand pauses and, held up for a second, starts listening; two open hands zoom, crossed wrists turn it off, and a spoken "click" clicks at the pointer | Local only; frames stay in memory and subscribers never see pixels (only the diagnostic preview shows them); camera on only while running; missing MediaPipe or model keeps it off and says why; gesture snapping is off by default, started only when asked, never by a cloud model, never clicks by gesture (only a spoken click while it is on, at the pointer, from the PC), and lets go of a held window when the hand is lost or it stops; the one deliberate exception to "Jarvis never moves the pointer", because it relays the user's own hand |
| `src/jarvis/platform/windows/browser_tabs.spec.md` | `browserTabs`: list every Chrome tab across windows through UI Automation and close the tabs the model chose by listing id (runtime id, select-then-close for narrow tabs, active tab kept) | The model judges relevance, the tool never does; patterns only, never input or focus; closing two or more tabs confirms with a read-back; ids short-lived and in memory; no titles in logs; refused from the phone |
| `src/jarvis/platform/windows/ui_automation.spec.md` | `uiControl` (UI Automation snapshots and pattern-based actions on any app) and `pdfNavigate` (pages, chapters and topics of the open PDF) | Patterns only, never mouse or keyboard input or focus (gesture snapping relays the user's own hand, and Autopilot's Control has its own rules, see their specs); irreversible controls confirm, password fields are denied; PDF text read locally with PDFium; files never guessed |
| `src/jarvis/tools/builtin/local_files.spec.md` | `localFiles`: find by name, type and date (Everything, Windows Search or a folder scan), list, read, write, append, delete, move, copy, rename; known folders; home boundary | Find is read-only and bounded; changes stay inside the home folder; move, copy and rename never replace anything; no names or paths in logs |
| `src/jarvis/maths/maths.spec.md` | `calculator` tool: safe arithmetic over a whitelisted syntax tree, unit conversion by exact factors (length, mass, volume, temperature, speed, area, time, data, energy, power, pressure), the `calculator` fast-path family | Never `eval`; bounded work; exact where integers allow; units by symbol or canonical name, phrases only in locale files; currency refused honestly (offline) |
| `src/jarvis/tools/builtin/tool_search.spec.md` | toolSearchTool escape hatch for mid-loop tool routing | Re-runs the same router; never removes stop/self; capped per reply |
| `src/jarvis/tools/builtin/screenshot.spec.md` | Screen awareness (`screen_awareness_enabled`, `screenshot` tool): capture on request, offline Windows OCR, fenced screen text, one scaled image delivered to the local vision model or active cloud provider | Only when asked, never stored; one switch removes it from every route; screen text is untrusted data; nothing of the screen in logs |
| `src/jarvis/tools/external/mcp_runtime.spec.md` | Persistent MCP runtime: per-server long-lived stdio session, queue-based dispatch, retry on transient session loss | One worker per server keyed by config; calls to the same server serialise; `MCPServerSessionError` for session-level failures; opt-in `idle_timeout_sec` for stateless servers |
| `src/jarvis/personality.spec.md` | Selectable personalities (`personality`, `personality_custom_text`, `personality_voices`): the character section and fixed rules of the system prompt (`system_prompt.py`), Butler, Plain, Friendly and fenced Custom, the cloud reply voice after each bridge contract, switching by voice or text (`personality` tool, fast path), optional paired voice settings | A personality replaces only the character; tone rails and rules always follow; Butler is the default and unchanged; custom text is fenced and bounded; applies in every reply mode |
| `src/jarvis/reply/prompts/prompts.spec.md` | System/user prompt templates | — |
| `src/jarvis/tools/builtin/web_search.spec.md` | webSearch tool: cascade fetch, SSRF guard, prompt-injection fence, links-only envelope | Untrusted web content is fenced as data, not instructions; rank preference over speed; honest failure over confabulation |
| `src/jarvis/tools/builtin/nutrition/log_meal.spec.md` | logMeal tool: single-property schema for planner fast-path, internal nutrition extraction, untrusted-data fence, follow-ups | Public schema is a single optional `meal` string; nutrition fields are internal; user text is fenced as data |
| `src/jarvis/utils/location.spec.md` | GeoIP location detection | Privacy-first; local GeoLite2 DB only |
| `src/jarvis/tools/builtin/memory_search.spec.md` | `memorySearch` for Codex, Claude and API replies, per-mode long-term memory sharing | Off by default, owner requests only, bounded read-only diary and fact matches, local embeddings only, redacted and fenced results, private turns |
| `src/jarvis/memory/activity_log.spec.md` | Opt-in local activity log: foreground application plus redacted window title and idle time in the Jarvis database, exclusions, pause, retention, delete-all, desktop controls, the read-only `activityLog` tool, the cloud boundary for cloud modes | Off by default; an explicit exception to the "no window titles" convention; never reaches the diary, graph, logs, issue reports or a cloud model unless `<mode>_share_activity_log` is true |
| `src/jarvis/documents/documents.spec.md` | Opt-in document search (`document_search_*`): local index of `.txt`, `.md`, `.pdf` and `.docx` files in folders inside the home folder, extraction and chunking, embeddings in the Jarvis database, incremental low-priority background indexing, the read-only `documentSearch` tool with fenced passages, Settings rebuild and delete, `python -m jarvis.documents`, the cloud boundary | Off by default; local embeddings only; hidden, system and cloud-only files never read; passages fenced as untrusted data; private turns (out of the diary, graph and logs); never reaches a cloud provider unless `<mode>_share_document_search` is true; no names, paths or text in logs |
| `src/jarvis/accounts/accounts.spec.md` | Connecting calendars and mailboxes (Settings > Connections > Calendar and email, setup commands): Sign in with Microsoft and Google (OAuth 2.0 code + PKCE, system browser, one-shot 127.0.0.1 loopback receiver), stored sign-ins and shared access-token sessions, the built-in client IDs (`accounts/clients.py`, overridable in config), Gmail app password, IMAP, calendar links, classic Outlook, test-before-save, remove | Read-only scopes only (no Gmail scope); refresh tokens only in Credential Manager; state checked in constant time and nothing echoed; a revoked sign-in says sign in again; nothing kept unless its test passes; no tokens, codes or addresses in logs |
| `src/jarvis/agenda/agenda.spec.md` | Read-only calendar (`calendar_enabled`, `calendar` tool): Microsoft and Google calendars through a sign-in, secret ICS addresses (any .ics) with an offline copy and classic Outlook through COM, the bounded ICS reader (recurrence, time zones, overrides), named ranges and next meeting, `python -m jarvis.agenda setup`, cloud boundary | Off by default; never writes an event; addresses only in Credential Manager; event text fenced as untrusted; private turns; not shared with a cloud provider unless `<mode>_share_calendar` |
| `src/jarvis/mail/mail.spec.md` | Read-only email (`email_enabled`, `email` tool): IMAP (Gmail app password), classic Outlook through COM, Microsoft Graph through the browser sign-in, merged listings with short handles, `python -m jarvis.mail setup`, cloud boundary | Off by default; never sends, deletes or marks read (EXAMINE, BODY.PEEK, Mail.Read only); secrets only in Credential Manager; message text fenced as untrusted; snippets by default, body only on read; not shared with a cloud provider unless `<mode>_share_email` |
| `src/jarvis/remote/remote.spec.md` | Opt-in phone access: the daemon serves the web chat's React app in its phone build (shared chat, projects and hub, the voice orb, confirmations, quick actions) to paired phones; HTTPS from the local Tailscale certificate (`python -m jarvis.remote cert`); voice from the phone: PCM upload, local Whisper, the configured local voice rendered to one-shot WAV for the phone; pairing codes and hashed device tokens; private-network client allowlist; tray `📱 Phone Access` dialog and `python -m jarvis.remote` | Off by default; no cloud relay, standard library server; only private network clients and paired devices; requests go through `submit_text_query` (origin `phone`) so redaction, the lock and central safety apply; phone audio and transcripts stay in memory, never on disk or in logs, no cloud or browser speech; nothing spoken at the PC for a phone request |
| `src/jarvis/voice_link/voice_link.spec.md` | Voice link (`voice_link_*`): a paired Home Assistant uses Jarvis for speech to text, replies and speech, for voice satellites such as an Echo; own server and port beside phone access, `python -m jarvis.voice_link`, the satellite policy (`tools/request_policy.py`), per-conversation memory, link voice; the integration in `integrations/home_assistant/`, guide in `docs/HOME_ASSISTANT_VOICE_SETUP.md` | Off by default; private networks and paired devices only; anyone in the house may be talking, so a satellite gets a short allowlist (web search, weather, time, calculator, lights) enforced centrally in every reply mode, no confirmations and no personal memory; local voices only, never played at the PC; no audio or text on disk or in logs |
| `src/jarvis/webchat/webchat.spec.md` | Desktop chat in `WebChatWindow`, shipped React page and loopback daemon server, projects and model picker, desktop appearance, per-chat voice history, attachments, Stop, Edit and Ask again | Offline and local by default, no telemetry or Node at run time. Check Host, Origin and per-run identity. All messages go through `submit_text_query`. Store redacted text only, fence attachments as untrusted data and record only their kind and size. |
| `src/jarvis/memory/lists_notes.spec.md` | Lists and quick notes: `listControl` (named lists, add, remove, check off, show, clear, delete) and `noteControl` (add, search, recent, delete), stored in the Jarvis database by `ListsNotesStore` | The model fills names and items, no language patterns; whole-list clear or delete and note delete confirm by voice; content never in logs; cloud modes get them only with `<mode>_share_lists_reminders` (on by default) |
| `src/jarvis/memory/saved_places.spec.md` | Saved places: what the user calls their files and folders, learned when they answer `openPath`'s "which one?" or told through the `savedPlaces` tool; following moved items by NTFS file ID; use by `openPath`, the fast path and `localFiles` | Asked once, learned in code from tool calls, never from the model's own choice or after outside content; a missing item is asked about again; names and paths never in logs; the tool reaches cloud modes only with long-term memory |
| `src/jarvis/memory/graph.spec.md` | Node graph memory (v2), self-organising tree, UI explorer | Dynamic structure; access-aware; auto-split/merge (future) |
| `src/jarvis/memory/memory_import.spec.md` | Bringing memories from another assistant: the question to paste there, reading the pasted answer into items to review, saving the approved ones and the "About you" answers (`store_facts`) | Paste only, no model calls or network; redacted; stored as User facts, never as Directives; all or nothing; no fact text in logs |
| `src/jarvis/memory/summariser.spec.md` | Diary summariser prompt contract, hygiene rules (deflection, attribution, topic separation), post-process scrub, and bulk-sweep clean button | Two-layer defence: prompt + deterministic scrub; corrupted summaries poison every downstream consumer |
| `src/jarvis/memory/desktop_referents.spec.md` | Short-lived record of what Jarvis just acted on (windows it opened, focused or placed, the TV or head, the media player, the clipboard's content type) and the window the user is looking at per request, so follow-ups ("close this", "move it to the second monitor", "pause it") act on the exact target; cloud sharing switches | In memory only, bounded, dialogue-window lifetime; recorded from tool outcomes on every route; foreground read on demand, never Jarvis's or the shell's windows, never for phone requests; the model resolves references, never language patterns; no titles, paths or content |
| `src/jarvis/memory/recall_gate.spec.md` | Deterministic skip-enrichment heuristic when the hot window covers a follow-up | Fail-open; language-agnostic via `\w{3,}` + `re.UNICODE`; planner intent always wins |
| `src/jarvis/llm/llm.spec.md` | Pluggable LLM backend abstraction: `LLMBackend` ABC, `OllamaBackend`, `OpenAICompatibleBackend`, factory dispatch on `llm_provider`, `get_embedding_backend` override, backend-owned `num_ctx` and `llm_keep_alive`, config migrations, the two-tier model system (`Tier.FAST` / `Tier.CHAT` via `resolve_model`), function-style helpers | Provider-agnostic interface so Jarvis can run on Ollama or OpenAI-compatible servers (LM Studio / oMLX / llama.cpp / vLLM / LocalAI); every context states its tier instead of defining a model fallback chain |

The LLM contexts graph at `docs/llm_contexts.md` maps every LLM call in the app (model, gating, inputs, outputs, limits, flow). Keep it up-to-date at all times: any change that adds, removes, or alters an LLM context (model resolution, timeout, cap, prompt source, gating flag, data-flow edge) must update `docs/llm_contexts.md` in the same PR.

Avoid hardcoded language patterns as this assistant needs to support an arbitrary amount of different languages.

Tools define when/how to be used and return raw data without LLM processing. The unified system prompt in `src/jarvis/system_prompt.py` handles response formatting and personality through the daemon's LLM loop.

## Project Context & Direction

- **Scope:** A Windows 11 desktop voice assistant based on `isair/jarvis`, local-first and offline by default.
- **Long-term Goal:** A highly capable Windows desktop assistant.
- **Key Design Goals:**
  - Native Windows application and system control.
  - Low-latency execution for simple commands with deterministic routing where appropriate (bypassing full LLM deliberation for obvious actions).
  - Preserve the normal LLM/agent path for ambiguous, multi-step, or conversational requests.
  - Modular Windows-specific functionality isolated cleanly from core assistant logic.
  - Future support for multiple model providers without rewriting application logic.
  - Preserve existing Jarvis functionality.
- **Fast Command Examples:**
  - "What time is it?"
  - "Open Word"
  - "Open MATLAB"
  - "Set volume to 30%"
  - "Pause the music"
  - "What's using the most RAM?"
- **Architecture Documentation:** Future architectural work is designated to live in `docs/JARVIS_DESIGN.md`.

## Development Rules & Safety

- Inspect relevant existing code before modifying it.
- Follow established Jarvis architecture and reuse existing abstractions rather than creating duplicate systems.
- Keep Windows-specific functionality isolated where practical.
- Prefer reliable Windows APIs, Win32, UI Automation, PowerShell, or established libraries over fragile coordinate-based clicking.
- Avoid unrelated refactors.
- Preserve working functionality. Test any behaviour that changes; do not claim a feature works unless it was actually verified.
- Do not expose personal information externally, and do not add telemetry.
- **Confirmation Policy:**
  - **Routine local actions** (e.g. opening applications, changing volume, controlling media, reading system information, opening folders, taking screenshots) do not need excessive confirmation.
  - **Potentially destructive actions** (e.g. deleting files, uninstalling software, overwriting important files, shutting down or restarting the PC, terminating critical processes) require explicit confirmation.

## Development Environment & Setup Guardrails

Each checkout has its own micromamba environment at `.mamba_env/` in the repo root. Call its interpreter directly rather than relying on activation or the system `python` (which has no project dependencies):

```bash
# Run the tests (from the repo root)
.mamba_env/python.exe -m pytest -q

# Headless boot check: starts the daemon, verifies it initialises, exits
PYTHONPATH=src .mamba_env/python.exe -m jarvis.main --smoke-test

# Launch the desktop app
python scripts/launch.py run_desktop_app
```

User config lives at `~/.config/jarvis/config.json` and is per-machine. Do not adapt code or defaults to the hardware of the machine you develop on; anything that depends on specific hardware (CUDA, monitor layouts, installed apps) should be verified on matching hardware, and the change summary should say what was and was not verified.

### Expected Working Setup
- Micromamba is installed and configured.
- The project Python environment already exists in `.mamba_env/`.
- Jarvis desktop UI launches successfully.
- Whisper runs locally (CUDA on an NVIDIA GPU, otherwise CPU).
- Ollama is installed and running with local models including `qwen3.5:0.8b` and `nomic-embed-text`.
- Text-to-speech (TTS) works.
- Dialogue memory works.
- MCP support exists.
- Chrome automation exists.
- Dictation works.

### Guardrails
- Do **not** reclone the repository.
- Do **not** recreate the environment.
- Do **not** reinstall working dependencies unnecessarily.
- Do **not** overwrite working configuration merely to normalise the setup.

## Git Workflow

- Never push to upstream `isair/jarvis`.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for all commit messages and PR titles (e.g. `fix:`, `feat:`, `refactor:`, `docs:`, `test:`, `chore:`).
- For upstream contributions:
  - Feature branches and PRs must target `develop`, not `main`.
  - When pushing commits to a PR, always update the PR title and body to cover the entire changeset.
  - After creating a PR, run the `/review-pr` skill on it before considering the task complete.
  - Squash-merged commits on `develop` should only carry the PR number in the title (e.g. `(#171)`), never the originating issue number. Issue references belong in the commit body as `Closes #NNN`.

## Extending Jarvis

Before adding a tool, routine, workspace, fast-path family or MCP server, read `.agents/skills/new-tool/SKILL.md`. It picks the smallest fitting option and lists every place a new built-in tool must touch.

## Issue Triage

Use the `/triage` skill for triaging open issues and discussions. It owns the full workflow, diagnosis patterns, labelling conventions, and reply tone.

## Releases

"Release" means fast-forwarding `main` to the current tip of `develop` and pushing it. First sync local `develop` with `origin/develop` so you ship the real head. No merge commit, no force push: just `git checkout main && git merge --ff-only develop && git push origin main`. This triggers the release workflow and the auto-close of issues referenced by `Closes #NNN` in the develop commits.

## README Maintenance

Keep README.md up-to-date when making changes that affect user-facing functionality. Update the README when:
- Adding or removing built-in tools (update Features → Built-in Tools list)
- Changing configuration options (update Configuration section)
- Adding new MCP integration examples
- Changing system requirements or installation steps
- Fixing or introducing known limitations

README priorities (in order of importance):
1. **Privacy-first messaging** - The local/offline nature is a core selling point
2. **Quick install** - Users should get running in minutes
3. **Features list** - High-level capabilities at a glance
4. **Known limitations** - Be transparent about what doesn't work yet
5. **Configuration** - Only document options users actually need
6. **MCP integrations** - Examples for popular tools
7. **Troubleshooting** - Common issues with solutions

Keep sections concise. Use collapsible `<details>` for lengthy content. Avoid documenting internal implementation details - the README is for end users, not developers.

---

When the user says "remember" something, add it to AGENTS.md in the appropriate section (project-specific above the ---, or portable below).

Run your changes and test them manually, iterate until everything is good.

Always use TDD: write failing tests first, then implement the fix. Tests should verify **behaviours**, not implementation details. Test what the system does (observable outcomes), not how it does it (internal state, mock call counts, etc.).

Ensure all your changes are covered by all appropriate form of automated tests - unit, integration, visual regression, evals, etc.

Tests should verify mechanisms, not current values. Assert against config-driven or computed references rather than hardcoding specifics that change between migrations.

Run evals after finalising a change that can affect agent accuracy.

Any change to LLM prompts (system prompts, tool incentives, constraints, etc.) must be verified against a relevant eval case. If no eval exists for the behaviour being changed, write one first. The eval should demonstrate the improvement — i.e. it should fail or show worse results before the prompt change and pass or improve after.

Commit your changes when you finish a fix or feature before moving on to the next task.

Before running `git commit --amend`, always check `git log --oneline -3` first to verify you're amending the correct commit.

Always use British English everywhere (e.g. "colour" not "color", "behaviour" not "behavior", "initialise" not "initialize").

Do not use em dashes (—) in GitHub issue/PR/discussion replies or any user-facing writing. Prefer a comma, a full stop, a colon, or parentheses depending on the clause. This applies to replies you post on the user's behalf and to text generated for them.

## Code, comments, specs, docs: describe the current state, not the history

The codebase is ours and releases are versioned. Git carries the history; the code carries the present. Anything you write that lives in a file (code comments, docstrings, `*.spec.md`, `docs/*`, READMEs) should describe what the system *is*, not what it *was* or how it *changed*. Avoid:

- "previously did X", "used to be Y", "this fixes the regression where…"
- "refactored to", "migrated from", "now uses", "no longer reads"
- "PR 2.5b will…", "deferred to follow-up", "TODO(PR X): drop this once…"
- Phases tables, migration rollouts, "Done / Pending" status columns inside specs

Commit messages and PR descriptions are the right place for "what changed and why" — they exist to be read in sequence. Files under `src/`, `docs/`, and `*.spec.md` are read as the present-day reference; historical narrative there ages badly and confuses future readers.

## Refactor completely or not at all

If you're touching every legacy call site, finish the job. Don't leave compat shims, fallback parameters, `SimpleNamespace` defaults, or `TODO(PR X)` markers for paths you are also rewriting in the same change. The whole point of doing the refactor is that the legacy shape goes away — keeping a half-converted state means future readers have to figure out which version of the contract is canonical, and the reasoning behind the old shape sits in the codebase as dead weight.

The exception is genuinely external boundaries the codebase does not own: on-disk config files written by a previous release, third-party API shapes, persisted database rows. Those need migration paths because users depend on them. Internal function signatures, helper modules, and call patterns inside `src/` are ours to change cleanly.

## Qt Layout: showing hidden widgets compresses existing ones

When toggling widget visibility inside a constrained layout, provide a scroll viewport whose content retains its minimum usable size. Wizard pages use `ScrollableWizardPage` or a dedicated scroll area. Do not grow the wizard with `adjustSize()` or hardcoded heights when revealing controls; the window must stay within the available screen and navigation must remain reachable.

## Prompt-engineering: denial-template mirroring

When a small model keeps producing a canonical denial ("I only have access to the information you have shared in our current conversation", "I don't have any personal information about you", etc.), don't argue against the denial in the system prompt — that rarely wins against strong priors. Instead, phrase the injected context so it literally occupies the semantic slot the denial refers to. If the model denies having "information the user has shared in prior conversations", label the block exactly that. The denial stops triggering because the thing it claims to lack is now visibly present in the prompt. Arguing with the model's priors is expensive; feeding the denial its own words with the data pre-filled is cheap.
