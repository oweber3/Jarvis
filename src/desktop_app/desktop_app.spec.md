# Desktop App Specification

This document outlines the architecture and behavior of the Jarvis Desktop App - a cross-platform PyQt6 system tray application that provides a graphical interface for the Jarvis voice assistant.

## Overview

The desktop app is a **separate package** from the core `jarvis` module. It depends on `jarvis` for assistant functionality but `jarvis` has no knowledge of or dependency on the desktop app. This separation allows:

- Running Jarvis headless (CLI/daemon only)
- Building alternative UIs (web, mobile) without modifying core logic
- Keeping PyQt6 dependencies isolated from the core package

## Package Structure

```
src/desktop_app/
├── __init__.py          # main() entry point; loads nothing else
├── launcher.py          # Before the windows load: lock, voice engine, start-up card
├── instance_lock.py     # Single-instance lock
├── daemon_process.py    # Daemon subprocess: start, buffered output, ownership record, orphan clean-up
├── app.py               # JarvisSystemTray, windows, startup flow
├── startup_card.py      # Start-up card above the taskbar
├── setup_wizard.py      # First-run setup wizard
├── settings_window.py   # Auto-generated settings UI from config metadata
├── face_widget.py       # Face window + file-backed daemon state channel
├── orb_widget.py        # Voice state, timing and painting (see orb_widget.spec.md)
├── orb_window.py        # Transparent tool window and screen placement
├── orb_light.py         # State parameters, timing and software fallback
├── orb_renderer.py      # Offscreen OpenGL and straight-alpha readback
├── orb_shader.py        # Shared desktop and phone GLSL
├── win32_overlay.py     # Windows-only helpers of the overlay windows: never-activate, full-screen check, capture exclusion
├── pointer_ring.py      # Glowing ring round the pointer while gesture snapping is on (see pointer_ring.spec.md)
├── autopilot_menu.py    # Current Autopilot level and the tray's three choices
├── autopilot_overlay.py # Frame, status pill and marks of an Autopilot session (see autopilot_overlay.spec.md)
├── themes.py            # Window theme, independent voice colours, roles and line icons
├── repository.py        # Repository slug and pre-filled issue-report links
├── report_filter.py     # The part of a log an issue report may carry (no conversation)
├── diary_dialog.py      # End-of-session diary update dialog
├── web_chat_window.py   # Window around the web chat page (see jarvis/webchat/webchat.spec.md)
├── web_chat_theme.py    # Generates phone palettes and shared orb constants
├── phone_access_dialog.py # Phone pairing and paired phones (see jarvis/remote/remote.spec.md)
├── memory_viewer.py     # Flask-based memory browser (palette from themes.py)
├── updater.py           # Update checking logic
├── update_dialog.py     # Update notification dialogs
└── desktop_assets/      # Icons and images
```

## Startup Flow

The startup sequence ensures a smooth user experience even when dependencies (like Ollama) aren't ready.

```mermaid
flowchart TD
    A[Launch App] --> B[Single Instance Check]
    B -->|Already Running| B2[Show Conflict Dialog]
    B2 -->|User: Exit| Z[Exit]
    B2 -->|User: Kill Existing| B3[Terminate Old Instance and Its Helper Processes]
    B3 --> B4[Retry Lock]
    B4 -->|Failed| Z
    B4 -->|OK| Q
    B -->|OK| Q{First-time setup pending or a new install?}
    Q -->|No| V[Open the microphone and start the voice engine]
    V --> C1[Show the start-up card]
    C1 --> M[Load the windows and initialise the tray]
    M --> O[Card says it is listening, then the orb appears]
    O --> P[Qt event loop]
    P --> R[Requirement checks, while Jarvis listens]
    R -->|Something missing| R2[Stop Jarvis, show Setup Wizard once]
    R2 -->|Accepted| R3[Start Jarvis again]
    R2 -->|Cancelled| Z
    Q -->|Yes| C2[Show the start-up card]
    C2 --> R4[Requirement checks and first-time setup]
    R4 -->|Cancelled with something missing| Z
    R4 -->|Ready| M2[Initialise the tray and start the voice engine]
    M2 --> P2[Qt event loop]
```

The requirement checks are the same in both orders:

```mermaid
flowchart TD
    D{Something required missing?} -->|Yes| E[Show Setup Wizard]
    D -->|No| PR{Ollama in use?}
    E -->|Accepted, or first-time setup left with nothing missing| PR
    E -->|Cancelled| Z[Stop here]
    PR -->|No, OpenAI-compatible| FS
    PR -->|Yes| F{Ollama Running?}
    F -->|No| G[Auto-Start Ollama]
    G --> H[Wait for Ollama]
    H --> I{Started?}
    I -->|No, Timeout| W[Show Setup Wizard]
    W -->|Accepted| K[Check Model Support]
    W -->|Cancelled| Z
    I -->|Yes| K
    F -->|Yes| K
    K -->|Unsupported| L[Show Warning Dialog]
    K -->|OK| FS{First-time setup pending and no wizard shown yet?}
    L -->|Continue Anyway, or Setup Wizard accepted or cancelled| FS
    FS -->|Yes| FW[Show Setup Wizard]
    FS -->|No| Y[Done]
    FW -->|Accepted or cancelled| Y
```

### Key Startup Features

0. **First-time setup and one wizard per launch**: `_mark_new_install()` runs before anything creates files, and `_LaunchSetup` opens the wizard at most once per launch. After one has been shown, a server that will not start, missing models and an unsupported model are reported on the console and start-up continues, and the unreachable-server warning offers no wizard. When the wizard is open only because first-time setup is pending, leaving it starts Jarvis. Full rules: `setup_wizard.spec.md`.
1. **Hearing comes first.** An installed Jarvis opens the microphone before anything slow happens, so speech from about the first half second after the launch is heard and answered as soon as speech recognition has loaded (`listening/listening.spec.md`, Head start). In a source run `launcher.py` takes the lock, stops a recorded orphan and starts the daemon before it imports Qt or the windows. `DaemonOutput` reads the daemon's output from the start and keeps it until the tray takes the process over; a daemon nobody takes over is stopped with its helpers, and nothing goes on listening behind a start-up error message. The bundled app runs the daemon in its own process, so it shows the card, opens the microphone on a worker thread and then builds the tray. A new install, or one whose first-time setup is pending, starts no voice engine before setup.
1a. **Checks run beside a listening Jarvis** (`_StartupChecks`, `_check_while_running`). Their notes go to the output and the log window. A wizard they open stops Jarvis first and starts him again afterwards. Cancelling a required wizard quits. Quitting ends the checks: nothing is started or opened after it. A check that fails leaves Jarvis running. The card stays hidden throughout the unreachable-server warning, the unsupported-model warning (`_warn_if_unsupported_model`) and any wizard opened from either. Both warnings are advice: Jarvis carries on whether the wizard is accepted or cancelled.
2. **Provider-aware Ollama gating** (`_ollama_runtime_flags` in `app.py`): The Ollama server-start and model-verification steps run only when a local provider actually uses Ollama. A pure OpenAI-compatible setup (chat and embeddings both remote) skips them entirely. `get_required_models()` is provider-aware, so model verification pulls exactly the models that run locally: chat + intent-judge when chat is on Ollama, and the embedding model when embeddings are on Ollama. When chat is on Ollama, a missing model opens the setup wizard (unless one has been shown this launch); when only embeddings are local (remote chat), a missing embedding model surfaces a clear non-blocking instruction (memory search falls back to keyword matching until it is pulled). The unsupported-chat-model check runs only on the Ollama chat path. `should_show_setup_wizard()` returns False for an OpenAI-compatible chat provider.
3. **Ollama Auto-Start**: When Ollama is in use and not running, automatically starts it (up to 15s wait). If the wait times out, the setup wizard opens (unless one has been shown this launch) so the user can diagnose connectivity; cancelling the wizard exits the app. The desktop app records ownership only for an Ollama runtime it launches in this session. On app exit, it stops that owned runtime (on Windows the whole process tree, so Ollama's `llama-server.exe` model runners do not outlive the server) and leaves any pre-existing user-managed Ollama process running.
3a. **OpenAI-compatible reachability check** (`_check_openai_compat_reachable` in `app.py`): Jarvis cannot start a third-party server the way it starts Ollama, so on a pure OpenAI-compatible setup it checks the server answers `GET /v1/models` and, if not, shows a one-off warning naming the address (never the API key) and pointing to Settings, then continues. The user only otherwise discovers a down server when their first request fails.
4. **Single Instance Lock**: Prevents multiple copies from running simultaneously. If another instance is detected, shows a dialog offering to close the existing instance and start fresh. Closing it (`kill_existing_instance`) ends it at once, so its own clean-up never runs: the helper processes among its descendants (the daemon subprocess, the memory viewer server, an Ollama it launched and that Ollama's model runners, the Codex and Claude CLIs, MCP servers; recognised by executable name) are stopped with it. Apps it opened for the user (Word, a browser, a game) are descendants too but keep running, since they may hold unsaved work; an Ollama the user started, which is not a descendant, and the new instance itself are left alone as well. A helper that cannot be stopped (access denied) is skipped and does not fail the takeover. A deliberate close is not a crash, so the old session's crash marker is removed and the next start shows no crash dialog.
5. **Crash Detection**: Detects previous crashes and offers to submit bug reports
6. **Launch location check (macOS)** (`confirm_launch_location` in `app.py`): a bundled Mac app opened outside Applications runs from a randomised read-only App Translocation copy, where it cannot install updates and has proven unstable. On every launch from such a copy, before any setup wizard, a warning asks the user to quit and move Jarvis.app into Applications. Quit is the default and closing the warning counts as Quit; Continue Anyway starts normally. The check never appears on other platforms, in source runs, or when the app runs from its real location. It runs on every launch, not only in the setup wizard, because the wizard opens only when setup needs attention

### CLI Flags

| Flag | Purpose |
|------|---------|
| `--check-bundle` | Windows builds run the frozen executable in a fresh working directory with a temporary home. It checks file sizes and reads the bundled JSON, imports the Autopilot, selection editing, listening, Windows and built-in tool modules from a manifest made from the source tree, imports the Autopilot status module, verifies and opens the installed Silero model offline, loads the native hand tracker and renders a sentence with the verified default Piper voice into memory. It starts neither the assistant nor any device stream. A zero exit code and the final `BUNDLE_CHECK_PASSED` line in `bundle-check.log` are both required before packaging. Both development and versioned releases require a successful build. Version calculation is a dry run until the checked artefacts are available. |
| `--smoke-test` | CI smoke-test mode. Creates a minimal offscreen QApplication, runs the daemon initialisation (`daemon.main(smoke_test=True)`), prints `SMOKE_TEST_PASSED` on success (or the error + traceback on failure), and exits with code 0 or 1. Forces UTF-8 stdout/stderr on every OS (emoji-safe even when the console is an ANSI code page or absent) and Qt's offscreen platform on Linux so the gate never depends on xvfb/xcb. Bypasses the single-instance lock, crash detection, start-up card, setup wizard, Ollama checks, model verification, tray icon, and event loop. Used by the `release-smoke.yml` workflow to verify the bundled binary starts without missing DLLs or broken imports before fast-forwarding `main` to `develop`. |

## Main Components

### JarvisSystemTray

The central controller that manages:

- **System tray icon** with context menu. Clicking the icon does nothing special. The icon is the orb's sphere of light as an emblem (evenly spread points of light, brightest at the rim, the back showing through dimmer, on a dark disc, no text) in the colour of the state (`generate_icons.py`, colours from `ORB_PALETTE`): slate while the assistant is not listening, starting up, muted or unavailable, cyan once listening is ready, indigo (`icon_thinking`) while a reply is worked out. The thinking state follows the orb's state, polled twice a second. The themed menus use plain-text labels and line icons. The tray shows a non-clickable status line (Starting…, Listening, Listening unavailable, or Stopped), Start Listening or Stop Listening and, when enabled, Pause Activity Log. The next group contains Open Chat, Show Jarvis or Hide Jarvis, and Reply Mode. The last group contains History (Memory, Dictation History), Phone Access…, Settings… and Help (Logs, Runtime Status, Check for Updates, Setup Wizard, Open Config Folder, Open Data Folder, and Reinstall GPU libraries when applicable). Quit Jarvis is separated below. Settings and Quit stay in the tray menu on macOS. The face toggle follows the window's visibility.
- **Orb click wake and stop**: a left click on the orb in the face window wakes Jarvis exactly as saying the wake word alone does (it then waits for the request). A click while he is already woken (waiting for the request, or in the follow-up hot window) deactivates him instead, discarding any partly heard request. A click while he is thinking or speaking (a voice reply being generated or spoken, a typed chat request, or a Codex or Claude request in flight) stops it at once like a spoken stop: the reply is dropped, speech is cut off, no hot window follows and the orb returns to idle; that click does not also wake him. It acts only while the assistant is listening. Bundled mode calls `jarvis.daemon.toggle_manual_wake()` in process; subprocess mode writes a bare `__WAKE__` line to the daemon's stdin.
- **Activity log** (`activity_menu.py`, see `jarvis/memory/activity_log.spec.md`): Pause Activity Log reads the stored enabled and paused settings each time the menu opens. Delete Activity History is in Settings under Privacy.
- **Reply mode submenu** (`Reply Mode: <active>`, `reply_mode_menu.py`): one radio item per mode (Local with a home icon, ChatGPT (Codex), Claude and API with a cloud icon). A cloud mode not allowed in Settings is disabled and labelled "(allow in Settings)". Choosing an item only requests the switch; the checked item and the title always follow the mode the daemon reports, so a refused or failed switch never shows as active. Bundled mode calls `jarvis.daemon.set_reply_mode` on a worker thread and hears the result through a `bridge.modes` listener; subprocess mode writes `__REPLY_MODE__:{"mode": ...}` to the daemon's stdin and reads `__REPLY_MODE_STATE__:` events from its output (never shown in the log viewer). With no daemon running, the submenu shows and edits the start-up mode from Settings. See `bridge/bridge.spec.md`.
- **Wake signal** (see `orb_widget.spec.md`): on the wake word the floating orb brightens at once, swells and blooms with soft light, then stays bigger, brighter and softly glowing while Jarvis listens. A hidden orb comes back for the length of the spoken conversation without changing the saved choice. Nothing else on screen lights up.
- **Pointer ring** (`pointer_ring.py`, see `pointer_ring.spec.md`): while gesture snapping is on, a small click-through ring of holographic light in the orb's colours surrounds the mouse pointer on any monitor, so it is easy to follow. It is switched by `gesture_snap_pointer_ring` (Settings → Computer control → Gesture control), applied as soon as Settings are saved, and removed on quit.
- **Autopilot** (`autopilot_menu.py` and `autopilot_overlay.py`, see `autopilot_overlay.spec.md` and `jarvis/autopilot/autopilot.spec.md`) appears only while Jarvis runs with `autopilot_enabled` on at start-up. The title reads `Autopilot: Off`, `Autopilot: Guide` or `Autopilot: Control`. Exactly one of `Off`, `Guide (shows you how)` and `Control (does it for you)` is ticked. Choosing the active item does nothing. Off ends the session. Guide and Control start or switch levels in the same session. The title and tick follow the frame's open, level and close events from any source. A click alone changes neither. A refusal shows a warning and leaves the confirmed choice ticked. Closing the overlay on daemon stop, crash, replacement or quit resets the menu to Off.
- **No mode badge**: the face is wordless and the chat header says Jarvis; the active reply mode is shown only in Settings and the tray's reply mode submenu.
- **Daemon lifecycle** (start/stop the Jarvis voice assistant)
- **Window management** (log viewer, memory viewer, face window)
- **Update checking** on startup and on-demand
- **Runtime diagnostics** (`Runtime Status`): shows whether the assistant is listening, the daemon mode/PID, whether Low Power Mode is active, whether Ollama is needed/running, whether Jarvis owns the current Ollama runtime, active chat/embedding models, and configured MCP server count. The dialog is informational and never starts or stops services.

### Windows

| Window | Purpose |
|--------|---------|
| **LogViewerWindow** | Real-time log output from the daemon, with "Report Issue" button |
| **MemoryViewerWindow** | Web-based memory browser (Flask server) |
| **FaceWindow** | Floating window hosting the reactive orb visual (see `orb_widget.spec.md`) |
| **SettingsWindow** | Auto-generated config editor with tabbed categories |
| **SetupWizard** | First-time setup: Ollama and models, then name, personality, memories, connections and microphone (see `setup_wizard.spec.md`) |
| **DictationHistoryWindow** | Scrollable list of past dictations with copy/delete/clear actions |
| **WebChatWindow** | **Open Chat** opens the embedded chat page on a verified loopback port. A status page explains setup, stopped listening and load failures (see `jarvis/webchat/webchat.spec.md`). |
| **PhoneAccessDialog** | `Phone Access…` in the tray: turn phone access on, pair a phone with a one-time code, list and remove paired phones. Works on the shared device files, so it needs no daemon IPC (see `jarvis/remote/remote.spec.md`) |

### Activity log and downloads

- The log viewer uses a timestamped timeline with distinct success, warning and error colours from the shared theme. Messages are inserted as plain text, including tracebacks.
- Download updates appear in a live card above the timeline, showing the filename, percentage, transferred/total bytes, speed and remaining time when supplied by the downloader. Unknown totals use an indeterminate bar, never a fabricated percentage.
- Repeated updates are coalesced; the timeline retains download start/completion events and all ordinary messages. Completion of a small metadata file must not hide another active model download.
- The progress card is visible only while work is active: it hides when the last download completes, when MLX Whisper reports readiness, or when the listener announces listening. Completion remains in the timeline. A subsequent download or preparation stage shows the card again; repeated final updates do not leave a permanent 100% card.
- After 15 seconds without a transfer update, the card states how long it has been waiting. It does not invent byte progress. Model loading/warmup is a separate indeterminate stage, followed by readiness or an error.
- Both bundled output capture and subprocess output support carriage-return progress and strip terminal control sequences. The desktop sets `TQDM_POSITION=-1` before loading dependencies so Hugging Face emits byte progress to non-terminal output, respecting explicit user environment overrides.
- Clear resets both the timeline and download state. Report Issue includes the visible progress snapshot and applies the existing redaction rules to it.
- Missing optional location support is reported once at startup with a pointer to Setup, without printing the full installation guide.
- Missing optional location support is a warning, rendered in yellow because it degrades available functionality.

The floating orb restores its visibility at launch and is visible by default. Logs open at launch only with `open_logs_on_startup` (default false, Settings > General > Open Logs at Start-up). The desktop buffers start-up and setup output for the local log viewer and excludes those lines from issue reports. The viewer collects daemon output while hidden. Help > Logs or a notification click opens it on request. Starting or stopping the assistant leaves both windows' visibility alone, including during diary updates.

**Ready to listen**. On every start the web chat follows the daemon process, while the start-up card says how far he has got and the orb keeps its start-up pulse until the current listener reports `LISTENER_READY`. The first such event releases the pulse and cues the visible orb's bloom. On Windows it also plays a soft two-note chime, even with the orb hidden, unless `ready_sound_enabled` is off. The desktop reads the switch at readiness. A background thread generates the 560 ms WAV in memory and plays it locally. Missing audio output leaves start-up unaffected. It peaks near -18 dBFS, so it is heard on laptop speakers without being loud. The chime contains no speech or wake word, so a microphone that picks it up starts nothing, and listening does not pause for it. The listener's echo tracking applies to spoken replies.

Both bundled and subprocess modes ignore events from an old daemon or during a stop. `MICROPHONE_UNAVAILABLE`, `SPEECH_UNAVAILABLE` and `LISTENER_EXITED` put the orb in error. A later `LISTENER_READY` from the same daemon, such as when a lost microphone returns, clears the error without a bloom or chime. A crash shows error and a requested stop shows muted. Each ends any pending ready cue, and only a fresh start arms it again.

**Face state follows the daemon lifecycle**: the orb animates from the state in `JarvisStateManager` (file-backed, so every desktop window reads the same state). The daemon changes state only through `jarvis.assistant_state.set_state`, which notifies in-process subscribers such as local extensions (`jarvis/extensions/extensions.spec.md`); core never imports the desktop app. The desktop app forwards the state to the face itself: in bundled mode it subscribes with `follow_assistant_state()` (`face_widget.py`) when it starts the daemon thread, and in subprocess mode it reads the daemon's `__ASSISTANT_STATE__:` lines (see **Subprocess Mode**). Each daemon run starts and ends asleep (`jarvis.daemon.open_assistant_state_channel`), so a run restarted in the same process always reports its first state. Whenever the daemon goes down — the tray's Stop/Start Listening toggle, an unexpected exit, or the setup wizard pausing it — the tray resets the face to `ASLEEP` on the shared channel. A visible face uses lifecycle overrides during startup, after Stop Listening (muted) and after a crash (error). Resetting the face also stops following the in-process state; starting the daemon follows it again.

### Help menu: GPU library recovery (Windows)

`cuda_recovery.py` exposes Help > Reinstall GPU libraries. The tray adds it only when running on Windows, an NVIDIA driver is detected (`%SystemRoot%\System32\nvcuda.dll` exists), and the bundled `install_cuda.ps1` script is on disk. Clicking it confirms with the user, then re-runs `install_cuda.ps1` via `ShellExecuteW` with the `runas` verb so UAC elevates the process before it writes into `Program Files\Jarvis\cuda`. This is the only user-facing recovery path when the original Inno Setup install of cuBLAS/cuDNN fails — the installer's own task fires once per install and the script's marker file used to make subsequent reinstalls skip the CUDA step. The runtime probe in `jarvis.listening.listener._print_cuda_unavailable_hint` points users at this action by name when it falls back to CPU.

The Inno Setup script also runs a `VerifyCudaInstall` hook after the CUDA download task completes. The hook checks for the `.cuda_installed` marker (which `install_cuda.ps1` only writes after every expected DLL is present and SHA-verified) and surfaces a `MsgBox` pointing at `{app}\cuda\install.log` and the tray recovery action when the marker is missing. This is what makes a hidden install failure visible to the user instead of letting the installer report success on a half-installed CUDA tree.

### DictationHistoryWindow Behaviour

- **Backing store**: File-backed via `DictationHistory` (`src/jarvis/dictation/history.py`); entries are newest-first with `id`, `text`, `timestamp`, `duration`. Disk is the source of truth — the window must not assume its in-memory instance is authoritative.
- **Hidden windows are inert**: Signals from the dictation engine must not mutate the widget tree while the window is hidden; pending entries are surfaced on next open instead. The engine persists entries regardless, so no data is lost.
- **On show, reload from disk and rebuild**: The window reads disk state on every show, because the daemon may be in a separate process (subprocess mode) or may have recorded entries while the window was hidden (bundled mode). In-memory state alone is not trusted.
- **While visible, poll for external writes**: A short interval timer watches the history file's mtime and reloads on change so subprocess-mode dictations appear without requiring a re-open.
- **Rebuilds replace the container**: `_reload()` builds a fresh list container and installs it into the scroll area via `takeWidget()` + `setWidget()`; the previous container is hidden and `deleteLater()`'d. This atomic swap sidesteps every class of orphan-during-paint issue that surgical layout edits invite.
- **Reload deferred off showEvent**: `showEvent` schedules the rebuild via `QTimer.singleShot(0, ...)` rather than mutating the widget tree inline, so the first paint pass sees a stable tree.
- **ASCII-only `strftime` format strings**: On Windows with the bundled Python 3.11, `datetime.strftime` routes through the C locale encoder and raises `UnicodeEncodeError` on non-BMP codepoints. When that exception escapes a Qt slot invocation, Qt6Core triggers a fast-fail (0xc0000409) and the whole app dies. Timestamp labels put anything beyond plain ASCII (such as the `·` separator) outside `strftime`.

### LogViewerWindow Features

- Start-up and setup output followed by real-time daemon logs, collected whether the window is visible or hidden
- Monospace font for readability (JetBrains Mono on macOS, Consolas elsewhere)
- **Report Issue button**: Opens GitHub issue with:
  - Pre-filled bug report template
  - Report-safe log contents (`report_filter.report_safe_log`): the report leaves the PC in a URL, while the log window shows the conversation (what Jarvis heard, replies, recalled diary and memory, tool arguments, diary IPC progress). The report keeps the start-up section verbatim up to the listener's `Listening!` announcement or the first turn, whichever comes first: a voice turn's `📝 Heard:` line, a reply header, or the content-free turn line (`jarvis.daemon.TURN_LINE_PREFIX`, `💬 Turn: <origin>`) the daemon prints first for every typed request (chat, phone, web chat) and every announcement. Start-up lines that name a place, the PC or a device (the `📍` location, the `🔗` phone links, the `🎤 Using audio device:` line) are reduced to their icon. A log cleared with Clear Logs no longer begins with the start-up section, so all of it is treated as later lines. Every later line is reduced to its indentation and leading icon, a run of emoji only, never other symbols such as `+`, `$` or `<` (error icons keep any exception class names); traceback frames, their source lines, exception types and crash-dump headers stay. IPC lines (`__NAME__:`) never appear, the home folder is written `~`, and the secret scrub rules (emails, tokens, JWTs, passwords, etc.) apply to what remains
  - Logs in collapsible `<details>` section
  - Version and platform info
  - Log truncation preserves the init section (everything up to the last `─`×50 separator) + recent tail (most useful for debugging); middle lines are truncated

### Action Confirmation Dialog

The desktop updater and both forms of the daemon read the same build stamp through `jarvis.get_version()`. The development default for private Autopilot logs is independent of the update channel preference and voice debug. The desktop never imports these files into Logs, crash reports or issue reports. See [Autopilot](../jarvis/autopilot/autopilot.spec.md#local-session-logs).

For `autopilotAction` alone the presenter reports the native dialog handle against its live request id. The handle only identifies activity on the confirmation window. It cannot approve the action. The target must still pass the normal checks after the dialog closes.

The [selection editor](../jarvis/selection_edit/selection_edit.spec.md) uses the same presenter and expiry for a non-activating preview on the editor's display. Both fields are read-only plain text. The optional `preview` field on the open event carries base64-encoded JSON so untrusted text cannot introduce IPC markers or extra lines. Only for this preview, `shown` acknowledges the visible window and enables voice decisions, and `copy` and `retry` are separate decisions alongside the two boolean answers. None of these strings approves replacement.
High-risk assistant actions (`CONFIRM_DIALOG`, see `reply.spec.md` "Action Safety") are confirmed in a modal dialog using the shared theme. It shows the action, the target, any important consequence, and Confirm and Cancel buttons. Voice cannot answer it. The core publishes the pending confirmation through a callback the desktop app registers, so `jarvis` has no dependency on the desktop app; with no callback registered such actions are refused. The dialog is shown without blocking any caller: requests from worker threads are marshalled to the GUI thread, and the registered presenter returns a handle whose `close()` is safe from any thread. The answer applies only to the pending action it was opened for and is delivered once; Cancel, Escape and closing the window all count as Cancel. When the request expires, is replaced or the desktop shuts down, the core closes the dialog, and a click that races the close is ignored.

Who registers the presenter depends on where the daemon runs:

- **Bundled mode**: the desktop app registers `show_desktop_confirmation_dialog` in process before starting the daemon thread.
- **Subprocess mode**: the daemon registers `PipeDialogPresenter` (`jarvis/tools/confirmation_pipe.py`) once its stdin monitor runs, and only when the desktop app started it (`JARVIS_STDIN_IPC=1`, not frozen). It asks for the dialog with `__CONFIRM__:{"type": "open", "data": {"id", "action", "target", "consequence"}}` on stdout and dismisses it with `__CONFIRM__:{"type": "close", "data": {"id"}}` when the request expires, is replaced or the daemon stops. The desktop app's `SubprocessConfirmationRelay` shows the same dialog on the GUI thread and writes `__CONFIRM_ANSWER__:{"id", "approved": true | false}` to the daemon's stdin. Only a JSON `true` for the open request approves; a malformed answer, an answer for another request and no answer at all approve nothing, and the store's expiry (`DIALOG_TIMEOUT_SEC`) bounds the wait. A dialog the relay cannot show is answered `false` at once, a second `open` for a request already shown is ignored, and each dialog closes itself unanswered a few seconds after the daemon's expiry in case the daemon's `close` never arrives. Each daemon subprocess has its own relay, bound to its log reader, so a request from a daemon that was replaced never reaches the new one. When the daemon stops or crashes the tray closes its dialogs unanswered and that relay shows no more. Output printed by another daemon thread can land in front of an event on the same line, so `__CONFIRM__:` (and `__WEB_CHAT__:`) events are found anywhere in a line; such lines never reach the log viewer (they name the target), and the daemon's logs name only the tool.
- **Headless** (a daemon nobody started from the desktop app): no presenter, so dialog actions are refused as before.

### Tray notifications

- When Logs are hidden, the tray asks the OS for a notification about failed daemon launch, unexpected daemon exit, a microphone or speech recognition failure that ends the listener, or an unexpected exit after the listener was ready. The launcher and the daemon lifecycle supply the first two. The listener supplies content-free status milestones on the daemon's output in bundled and subprocess modes; the menu shows Listening only after the listener opens capture and starts transcription. Start, Stop and optional component warnings are quiet.
- Each problem is shown at most once per desktop session. Notifications contain fixed text. Clicking one opens Logs. Denied or unsupported OS notifications leave the menu and Logs available.
- A daemon model download shows one start notice per model group when the log's existing byte progress indicates at least 50 MB or stays active for five seconds. The groups are Whisper and Chatterbox during model preparation, plus Piper and Kokoro. A successful completion milestone gives one ready notice if a start notice was shown. Progress updates and download failures for optional voices do not give separate notices.
- Setup Wizard downloads, Settings voice previews, launch-blocking dialogs before the tray exists and updates have their own feedback. Daemon notifications are discarded when their source is replaced or a stop is requested.

### Start-up card

`StartupCard` is a small notice at the bottom right of the main screen, above the taskbar. It says in words how far Jarvis has got:

| Stage | Title | When |
|-------|-------|------|
| `starting` | Starting Jarvis | from the launch |
| `hearing` | Go ahead, I'm listening | the microphone delivered its first sound (`LISTENER_HEARING`); names the wake word in use |
| `ready` | Jarvis is ready | `LISTENER_READY`; stays 1.8 s and fades |
| `problem` | what went wrong, and where the logs are | the microphone, speech recognition or daemon failed; stays 12 s |

- The bar only moves forward, closes in on the next stage and is full only when Jarvis is ready. After 12 s in one stage the title says that he is still getting ready.
- It never takes the focus, a click dismisses it for good, and stopping Jarvis closes it. With Windows animations off it does not fade and moves twice a second.
- Until the tray exists it follows the milestones `DaemonOutput` has seen; afterwards the tray passes events on. The windows are imported on another thread, so the card stays alive meanwhile.
- The orb appears only in its own place, never in the middle of the screen. Its first frame can hold the GUI thread for most of a second, so it is shown once the card says that Jarvis hears, or after 1.5 s. A card in the orb's way moves to its left.

## Daemon Integration

The desktop app runs the Jarvis daemon in a **QThread** (bundled mode) or **subprocess** (development mode).

```
┌─────────────────────────────────────────┐
│           Desktop App (Main Thread)      │
│  ┌─────────────────────────────────┐    │
│  │         Qt Event Loop            │    │
│  │  - Tray icon interactions        │    │
│  │  - Window management             │    │
│  │  - Signal/slot communication     │    │
│  └─────────────────────────────────┘    │
│                   │                      │
│                   │ signals              │
│                   ▼                      │
│  ┌─────────────────────────────────┐    │
│  │      DaemonThread (QThread)      │    │
│  │  - Runs jarvis.daemon.main()     │    │
│  │  - Captures stdout/stderr        │    │
│  │  - Emits logs to LogViewer       │    │
│  └─────────────────────────────────┘    │
└─────────────────────────────────────────┘
```

### Threading: worker QThreads never die while running

All long-lived worker QThreads in the desktop app inherit `KeepAliveWorker`
(`src/desktop_app/qt_worker.py`): `DaemonThread`, `SetupCheckWorker`,
`_LLMReachWorker`, `ServerCheckWorker`, `OllamaWaitWorker`, `ModelCheckWorker`,
`_MemoryServerWorker`, `_DaemonStopWorker`
(app.py), `DownloadWorker` (updater.py), `_InputDevicesWorker`
(settings_window.py) and every setup-wizard worker. The class keeps each started worker referenced in a class-level
registry until its OS thread has fully finished (released via the built-in
`finished` signal). Dropping the last Python reference to a winding-down
QThread — for example from a completion slot that clears the attribute
holding it — destroys a running QThread and Qt aborts the whole app with
"Fatal Python error: Aborted" on the main thread (#584/#575/#576; the
setup-wizard crash class #509/#407/#239). Because of this, worker
subclasses must never shadow the built-in `finished` signal — custom
completion signals use other names (`check_done`, `completed`, `done`).

`DaemonThread`'s `finished` slot (`_on_daemon_finished`) is connected with
`Qt.QueuedConnection`: the signal is emitted from the worker's OS thread,
and the slot mutates Qt UI state (menu actions, tray icon, face state), so
it must run on the main thread.

### Starting, stopping and the status poll

- **Settings read at each start**. `start_daemon` reads the preferred `web_chat_port`. An open chat follows the new verified port when the daemon restarts.
- **A stop never freezes the app**: `stop_daemon` returns only once the daemon has ended (or the wait has given up), and handles Qt events meanwhile, so quitting and updating can rely on it. With the diary dialog, and in subprocess mode, it pumps events while waiting. A bundled stop without the dialog waits on a `KeepAliveWorker` (`_DaemonStopWorker`) inside a local event loop, up to three minutes.
- **One stop at a time**: a second stop while one is in progress is ignored. A Quit clicked during the wait runs once the stop has finished. `start_daemon` does nothing during a stop, while the previous daemon thread is still running or once the app is quitting. The wait works on the process or thread it started stopping, even if a slot run by the event loop clears the tray's reference to it.
- **What the daemon does on a stop**: a stop request (stdin closed or `SHUTDOWN` in subprocess mode, `request_stop()` in bundled mode) wakes the daemon's idle loop at once. It stops phone access, the scheduler, the web chat, gestures, dictation and the voice listener, waits up to 5 s for a running chat request, saves the diary (bounded by `SHUTDOWN_DIARY_TIMEOUT_SEC`), then stops the voice engine, the MCP runtime and the reply bridge side by side, since each owns its own child process or thread. That step waits longer than the slowest one's own worst case (the MCP runtime's `SHUTDOWN_WORST_CASE_SEC`, `tools/external/mcp_runtime.spec.md`, or the Codex child's 9 s), so no child process is left running; the rest (activity log, document search, smart home, extensions, the database) stop after it.
- **A user stop is never a crash**: `check_daemon_status` polls every two seconds and can run inside that wait. While a stop the user asked for is in progress it does nothing, so the stop always ends with "Jarvis Stopped" and the `stopped` chat state, never "ended unexpectedly" or `crashed`. Outside a stop, a daemon that exits is reported as an unexpected exit in both modes. Bundled completion and the status poll share the same exit handler.

### Daemon Callbacks

The desktop app registers callbacks with the daemon for:

- **Diary updates**: Shows DiaryUpdateDialog when session ends
- **Clean shutdown**: Ensures graceful exit with diary save

#### Bundled Mode (QThread)

In bundled mode, the daemon runs in the same process, so callbacks can be set directly via `set_diary_update_callbacks()`. The DiaryUpdateDialog receives:
- `on_chunks`: List of conversation chunks being summarized
- `on_token` delivers the readable summary once each batch is stored. Separate successive summaries with a blank line. JSON syntax, reasoning and abandoned attempts stay out of the dialog.
- `on_status`: Status messages ("Writing diary entry...")
- `on_complete`: Completion signal (success/failure)

#### Subprocess Mode (Development)

The development tray starts its daemon in the checkout root. It atomically records the checkout, daemon PID and start time and owning tray PID in a checkout-specific file beside the config, removed on exit. Startup checks only this record. It must match a live daemon's start time, exact module invocation and working directory, and its tray must be gone. Windows also checks the recorded parent PID. Missing, damaged or unverifiable records authorise no action. Only this daemon and its helper descendants are stopped, leaving user applications open.

In subprocess mode, the daemon runs as a separate process. IPC is achieved via stdout:
- **Diary updates**: Daemon emits JSON events prefixed with `__DIARY__:` (e.g., `__DIARY__:{"type":"token","data":"Hello"}`)
- **Assistant state**: the daemon emits `__ASSISTANT_STATE__:<state>` (for example `__ASSISTANT_STATE__:listening`) after each change of `jarvis.assistant_state`, only when the desktop app started it (`JARVIS_STDIN_IPC=1`, not frozen); the log reader sets the face's `JarvisStateManager` to it. The line is found anywhere in a line, like the confirmation events, and never reaches the log viewer
- **Desktop events**: the daemon writes fixed `__DESKTOP_EVENT__:<code>` voice milestones, also carried by the bundled log stream. The tray consumes them on the GUI thread; they stay out of the visible timeline.
- **Reply mode**: the daemon emits `__REPLY_MODE_STATE__:{"type": "state", "data": {"mode", "enabled"}}` after start-up and every switch; the tray writes `__REPLY_MODE__:{"mode": ...}` to switch
- **Autopilot** events (open, level, phase, marks, cursor, close, refused and stopped) carry the `__AUTOPILOT__:` prefix and the random key the app put in that daemon's environment. Lines without the key are ignored. `AutopilotSignals` carries overlay and menu events to the Qt main thread. The app writes `__AUTOPILOT_REQUEST__:` lines (shown, failed, stop, set_level and shutdown) to the daemon's stdin. Marks name what is on the user's screen, so these lines stay out of the log window.
- **Web chat identity**. The tray accepts only the first `__WEB_CHAT__:` ready announcement matching the preferred port per daemon run. The payload includes the actual port and token, plus `requested_port` if the preferred port was unavailable. The log viewer never receives it. Stopping the daemon discards the token.
- **Confirmation dialogs**: Daemon emits `__CONFIRM__:` open and close events; the desktop app answers with `__CONFIRM_ANSWER__:` lines on the daemon's stdin (see **Action Confirmation Dialog**). The lines are marshalled onto the Qt main thread via `ConfirmIpcSignals`
- Desktop app intercepts these lines from the log stream
- DiaryUpdateDialog's `process_log_line()` parses and emits signals
- The tray updates the open chat's connection notice on start, stop and subprocess exit. The chat sends requests, edits and cancellations directly through the verified loopback service.
- Same UI experience as bundled mode

## Live settings

Before hiding an Autopilot frame, the tray closes the bundled service or requests `shutdown` on the daemon pipe. It waits at most 600 ms for completion or a keyed `stopped` acknowledgement. On timeout the frame remains until the daemon exits. No new session can open during shutdown. A listener still finishing a model load holds the next start until it exits.

Settings stays open during a restart. Stopping and starting are distinct from listening. Use listener events from the current daemon to show readiness or failure, even when Settings opens after the event. A stopped daemon can be started from Settings. If stopping times out, keep the existing thread and report the failure. Ignore a queued completion from a previous run.

When the user tries to start Autopilot and it cannot open, the desktop receives a `refused` event with the reason over the same private route as overlay events. Show a tray warning even without a frame or speech.

The desktop applies appearance and the gesture pointer ring immediately. Activity pause uses the activity request route. Sharing is checked at the point of use. Startup logs and startup update checks apply at the next launch without requesting a restart. For changes in `LIVE_ASSISTANT_KEYS` the bundled daemon receives a worker callback and a subprocess receives a `__REPLY_MODE__` reload containing key names only. Both read the current validated settings without writing values back. The voice listener, daemon and reply mode service share the updated selection. The restart notice tracks other settings against the saved values when the running daemon's Settings window first opened, including across reopening the window.

## Theme System

The desktop has one appearance, stored in `appearance`: Dark (default), Light or Match system. An unknown system preference uses dark. The desktop loads the saved choice before the start-up card, watches the file and its directory for atomic replacements, and listens for system colour changes. Open windows repaint in place, including the coloured text in Logs, the start-up card, wizard, prompts and the memory viewer's graph. The memory page embeds both palettes, reads only this preference through its guarded local endpoint while visible, and also accepts updates from the embedded view.

`themes.py` defines neutral surfaces, text, dividers, control outlines, focus and status colours. Text has at least 4.5:1 contrast against its surface and control boundaries at least 3:1. Windows use `window_heading` for a plain title and optional subtitle, and name widget roles with `set_role` and `set_state`. Qt menus, submenus, drop-down lists and tooltips use the same neutral surface, fine border and selection highlight. Rounded corners have a transparent backing. All four corners of each tray menu and submenu stay clear of the Windows 11 style's drop shadow in Light and Dark. Existing menu icons follow the appearance, including the green, amber and grey status dot. macOS uses native tray menus with template images for ordinary actions. The orb and pointer ring use their own `ORB_VARIANTS`, independent of the desktop appearance.

**No emoji on screen.** Nothing the desktop app draws carries an emoji: tray and menu items, window titles, labels, buttons, dialogs, the setup wizard, Settings (category names, field labels and choices from the metadata, the MCP catalogue) and the memory viewer page use plain text. Where an icon helps, it is a line icon from `LINE_ICONS` (24-unit drawings stroked in a palette colour with round caps): `line_icon(name)` gives a `QIcon` in the secondary text colour that dims when disabled, or one fixed palette colour (`line_icon(name, colour_key)`, for a status dot); `icon_file(name, colour_key)` writes one for rich text. Console and log output keep their emojis (AGENTS.md); the log viewer shows log lines as they are.

The memory viewer page (Flask HTML) generates its CSS variables from `PALETTES` and its icons as one hidden SVG sprite from `LINE_ICONS` (`<use href="#i-name">`, stroked in `currentColor`), draws its graph canvas from those variables, and uses system font stacks only. It makes no external request: no web fonts, scripts or stylesheets are fetched.

The phone palettes stay independent of the desktop. The phone orb follows the desktop orb colour. The chat waiting page uses the selected desktop appearance.

## Update System

The desktop app includes an auto-update mechanism:

1. **Check**: Queries the GitHub releases API of this build's repository (`GITHUB_REPO` in `repository.py`, the same slug the Report Issue links use) for newer versions. A repository that publishes no releases (or is not public, which GitHub reports as 404) reads as "no update", never as an error
2. **Notify**: Shows dialog with changelog and download option
3. **Download**: A worker streams the platform archive, displays progress against the file size from GitHub and verifies both its byte count and SHA-256 digest against the GitHub Releases API. Jarvis discards an incomplete or mismatched download. If GitHub provides no valid checksum or file size, Jarvis refuses the update and offers a link to its release page.
4. **Install**: After saving the session, a worker rechecks the size and SHA-256 while copying the download into a private temporary file. The installer reads that verified copy directly. Verification and extraction run off the GUI thread. Extracted files and links stay within their temporary folder.

Updates are only available in bundled mode (PyInstaller builds).

The checksum protects against damaged or swapped downloads. A compromised GitHub account can publish a replacement file with a matching checksum.

**When the check runs**: the check contacts GitHub, so it is opt-in. **Help > Check for Updates** in the tray menu always runs it. The automatic check five seconds after start-up runs only when `update_check_on_startup` is `true` (default `false`, Settings > Privacy > Updates, read from the config file by `updater.startup_check_enabled()`). The request runs on a worker thread and its result reaches the Qt main thread through `UpdateCheckSignals`, so an offline or slow network never freezes the tray or any window; a check asked for while one is running joins it, and gets its dialog when that check ends. A failed check is logged by the app and reported in a dialog only when the user asked for it.

### Platform-Specific Update Installation

Windows Setup leaves the original download alone, including when cancelled. The updater removes its own temporary download. Uninstall removes the files Inno Setup installed and the known optional CUDA files. Other files in the chosen folder stay in place.

| Platform | Strategy |
|----------|----------|
| **macOS** | Extracts the ZIP and restores the bundle's Unix permissions and the relative symlinks that Qt frameworks need. It writes ordinary entries before adding links and checks that every link resolves inside the extraction folder. It then creates a shell script that waits for the current process to exit (by PID via `kill -0`), moves the old `.app` aside to `Jarvis.app.backup` and moves the new bundle into place. If either move fails, it logs the failure, restores the previous bundle when needed and reopens it. The script writes `0` or `1` to `update_result.txt`, strips `com.apple.quarantine`, re-registers the app with `lsregister -f`, and relaunches it with `open -n`. If `open` fails, `nohup` launches the bundle's executable named by `CFBundleExecutable`. Script output goes to the size-capped `~/Library/Logs/Jarvis/updater.log`. |
| **Windows** | Creates a fixed ASCII batch script, which receives every path and the process ID through environment variables so any Windows user or folder name works. It waits for the current process (by PID via `tasklist` with `ping -n 2 127.0.0.1 >nul` so it never spins without console input) to exit, runs the Inno Setup installer with `start "" /wait` and `/SILENT` so the installer's own progress window provides visual feedback during install, writes the installer's exit code to `update_result.txt` beside `update_state.json`, then relaunches the executable. Rollback is handled by Inno Setup's own in-session rollback and retained uninstaller data. |
| **Linux** | Extracts the tarball with Python's `tarfile.data_filter`. If that filter is unavailable, installation stops. It then creates a shell script that waits for the current process (by PID via `kill -0`) to exit, moves the old directory to `Jarvis.backup` for rollback, moves the new directory in (restoring the backup on failure), writes `0` or `1` to `update_result.txt`, and relaunches. |

### Update Flow (Windows/Linux)

```mermaid
sequenceDiagram
    participant App as Current App
    participant Batch as Batch Script
    participant New as New App

    App->>App: Download archive and verify size and SHA-256
    App->>App: Save diary (pre-install callback)
    App->>App: Copy and reverify on worker thread
    App->>App: Save pending update record
    App->>App: Extract verified copy to temporary folder
    App->>App: Create batch script (with current PID)
    App->>Batch: Launch batch script
    App->>App: Exit quickly (diary already saved)
    Batch->>Batch: Wait for PID to exit (tasklist and ping loop)
    Batch->>Batch: Run installer and record exit code
    Batch->>New: Launch executable
    Batch->>Batch: Clean up temp directory
    New->>New: Verify exit code or version and record asset ID
```

### Important Notes

- **Verified update completion**: A pending update record is saved before the detached installer starts, and `last_installed_asset_id` is saved on the next launch only when the installer exits `0` or the running build is provably the target or newer: on the stable channel by version number, on the develop channel by the commit in the release notes. The result file is always read from the updater's own folder. A cancelled, failed or unfinished update clears the pending record without saving the asset ID, shows a plain-word warning and offers the update again.
- **Cancellation**. Cancel or Escape dismisses the download window and removes the temporary folder once the download worker releases its file. The folder is also removed after failed verification or after installer preparation. Once preparation starts, the window stays open until an error occurs or the app exits for the installer.
- **Debug logs**. The `updater` category records verification, cancellation and launcher outcomes without local paths.

- **Diary is saved before update installation**: The `pre_install_callback` mechanism ensures the diary is saved before the update process begins, so no data is lost
- **Commit-based detection (develop)**: For develop channel updates (where the release version stays "latest"), the installed build's commit — stamped as `dev-<sha>` in `_version.py` by CI (`dev-<full sha>`) or `scripts/build_installer.*` (`dev-<7-hex sha>`) — is compared against the commit the latest release was built from (`**Commit**: <sha>` in the release body, added by `release.yml`). Only a mismatched commit shows the update prompt, so a fresh install from the release page or a CI re-upload of the same commit no longer triggers it. When either side can't be determined (e.g. a `dev-local` source run, or a release published without the commit stamp), the updater falls back to tracking the GitHub asset ID
- **Robust Windows update**: The batch script waits for the actual process to exit (by PID) rather than using a fixed timeout, ensuring the update doesn't fail due to slow shutdown
- **Visible Windows install progress**: The Inno Setup installer runs with `/SILENT` (not `/VERYSILENT`) so its own progress window is visible while the install runs — bridging the gap between the download dialog closing and the new app launching, which would otherwise look like a hang
- **Translocated app (macOS)**: macOS runs a quarantined app opened outside Applications from a randomised read-only copy under `/AppTranslocation/`, which can never be replaced. `update_install_blocker()` detects this, and choosing Update Now shows a dialog telling the user to move Jarvis.app into Applications and open it from there, instead of downloading an update that cannot apply. `install_update_macos` refuses such a path as well
- **Quarantine stripping (macOS)**: The shell script runs `xattr -dr com.apple.quarantine` on the newly-installed bundle. Builds are unsigned (ad-hoc signing breaks Qt WebEngine's symlinks — see `release.yml`), so without this step Gatekeeper may re-trigger the "unidentified developer" prompt on every update
- **One-generation rollback (macOS, Linux)**: The previous `.app` / directory is moved aside to `<name>.backup` rather than deleted outright, so a user can restore the prior version manually if the new one fails to launch. The backup from the previous update is cleared before creating a new one, so at most one backup exists on disk at a time. This is a simplified version of Squirrel's versioned-folder rollback — enough safety for a single-bundle install, without the architectural overhead

## Memory Viewer

A Flask-based web interface for browsing conversation history:

- Runs on `localhost:5050`
- **Opening**: the window appears at once and says it is starting while a `KeepAliveWorker` (`_MemoryServerWorker`) starts the server and waits for it (up to 10 s), in both modes. The page loads only when the server answers. A failure shows why in the window, and opening it again tries again. A second open while loading joins the same start, closing the window while loading opens nothing, and quitting ends the start and its server process
- **Jarvis's own server**: the server answers `/api/identity` with an HMAC of a fresh nonce (`jarvis.webchat.identity`), using a secret kept in `memory_viewer.key` in the log directory and given to the server by the app. Anything else listening on the port is reported as another program and never opened
- **Bundled mode**: Flask runs in a daemon thread
- **Development mode**: Flask runs as subprocess (`python -m desktop_app.memory_viewer <port>`). Its stdout and stderr go to `memory_viewer.log` in the log directory (`get_log_dir()`, replaced on each start), never to a pipe, so however much it prints it keeps answering; when it fails to start, the tail of that file is printed to the console
- **Request log off**: Werkzeug logs errors only (`quiet_request_log`, both modes), so request lines, which carry memory search terms, are never written anywhere
- Opens in embedded QWebEngineView or system browser (macOS fallback)
- **Request guard**: the server has no login, so a `before_request` hook answers only the viewer itself (`jarvis.utils.local_guard.refusal`, shared with the web chat). A `Host` that is not `localhost`, `127.0.0.1` or `::1` (DNS rebinding) gets 403, and so does an `Origin` that differs from the request's own `Host` (cross-site requests, another local server). Requests with no `Origin` are served

## Error Handling

When Logs is hidden, the tray shows the current stage of a slow voice reply
and reports a reply timeout. Each message uses a fixed daemon event code,
without a transcript or provider output. Failure to play a reply and fallback
to WebRTC each produce a single problem notice per run. The desktop build
requires the Silero model from the pinned faster-whisper package.

### Crash Detection

The Windows crash report recognises both `Windows fatal exception:` and `Fatal Python error:` and keeps the header and faulting stack when shortening a report. The bundled daemon flushes fixed milestones around Piper's first synthesis to the crash file without the sentence. An unclean exit during that call is reported even when the native library ended the process without producing a traceback.

1. On startup, creates a `.crash_marker` file
2. On clean exit, removes the marker
3. On next startup, if marker exists → previous session crashed
4. Offers to submit crash report to GitHub Issues
5. The crash log goes through the same report filter as Report Issue (the bundled app's crash log holds the daemon's output, conversation included) before it is previewed or saved as the previous crash, so the dialog shows exactly what the pre-filled issue carries

### Crash Reports Carry the Native Stack (macOS)

"Fatal Python error: Aborted" crashes are C-level aborts whose native
stack faulthandler cannot capture — it only dumps Python frames, which for
the abort family (#584/#575/#576) shows nothing but the main thread parked
in `app.exec()`. On macOS the OS still writes a full report with native
frames to `~/Library/Logs/DiagnosticReports/Jarvis-*.ips`. On the next
launch, `collect_macos_crash_report()` finds the newest report newer than
the previous crash log and appends its exception type, termination
indicator and the crashed thread's top native frames to the crash-dialog
content and the report-issue body, so these aborts become diagnosable.

### Fallbacks

- **No Ollama**: Shows setup wizard or auto-starts
- **No WebEngine**: Opens memory viewer in system browser
- **Model not supported**: Warning dialog with option to change. The check (`check_model_support`) accepts every chat model the app offers, `OFFERED_CHAT_MODELS` in `jarvis/config.py` (the wizard's catalogue `SUPPORTED_CHAT_MODELS` plus the tested tool-use models `TOOL_USE_CHAT_MODELS`, matched by base name), so a model picked in Settings or the setup wizard never triggers it. The dialog lists those same models
- **Update failed**: Error dialog with details

## Platform-Specific Behavior

| Feature | macOS | Windows | Linux |
|---------|-------|---------|-------|
| Tray icon | Native menu bar | System tray | System tray |
| Ollama start | `open -a Ollama` | `ollama serve` (hidden) | `ollama serve` |
| Crash logs | `~/Library/Logs/Jarvis` | `%LOCALAPPDATA%\Jarvis` | `~/.jarvis` |
| Memory viewer | System browser* | Embedded WebEngine | Embedded WebEngine |

*macOS bundled apps use system browser due to QtWebEngine sandbox issues.

## File Locations

| File | macOS | Windows | Linux |
|------|-------|---------|-------|
| Config | `~/.config/jarvis/` | `%APPDATA%\jarvis\` | `~/.config/jarvis/` |
| Database | `~/.local/share/jarvis/` | `%LOCALAPPDATA%\jarvis\` | `~/.local/share/jarvis/` |
| Crash logs | `~/Library/Logs/Jarvis/` | `%LOCALAPPDATA%\Jarvis\` | `~/.jarvis/` |
| Instance lock | `~/Library/Application Support/Jarvis/` | `%LOCALAPPDATA%\Jarvis\` | `~/.jarvis/` |
