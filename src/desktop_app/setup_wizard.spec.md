# Setup Wizard Specification

First-time setup is a meeting with Jarvis: he asks one question at a time, meets what he needs to run, then gets to know the person.

## Overview

The wizard opens at launch in two cases.

**A new install.** At launch, before anything creates files, `_mark_new_install()` in `app.py` looks for the settings file and the Jarvis database. When both are confirmed missing it saves `first_setup_pending: true`. A file that exists but cannot be examined counts as existing. While the flag is true, launch opens the wizard even when nothing is missing. Finishing the wizard clears it (`finish_first_setup()`, however the wizard was opened). An existing install never has the flag set for it and reaches the personal pages through Help > Setup Wizard.

**Something is missing** (user action is required; a stopped Ollama server alone is not, because Jarvis starts it):

1. Ollama CLI is not installed.
2. Ollama server is running but required models are missing.
3. Ollama auto-start timed out (server still unreachable).

An OpenAI-compatible user has opted out of the local Ollama stack, so `should_show_setup_wizard()` returns `False` for them regardless of Ollama state. They can still choose Help > Setup Wizard from the tray to switch providers.

Launch opens the wizard at most once, whatever later checks find. Leaving it (Exit, Esc or closing the window):

- While first-time setup is pending and everything required is in place (checked again, including that the server answers), the flag is cleared and Jarvis starts.
- While something required is missing, the app exits and the flag stays.

Opened from Help > Setup Wizard, the wizard stops Jarvis while it is open. Finishing starts Jarvis; leaving starts it again if it was running before.

A wizard that cannot be opened leaves the flag set, and a flag that cannot be saved is logged and never blocks start-up.

## Design Principles

1. **Few decisions**: the recommended route asks only for what is missing, then moves on to the person. Auto-detect as much as possible.
2. **Guided, not blocking**: every personal page can be passed with nothing chosen. The wizard does not configure every setting; fine-tuning happens in the Settings Window.
3. **Platform-aware**: Apple Silicon gets MLX Whisper options. Windows gets hidden-console Ollama serve. macOS opens the Ollama app.
4. **Safe re-entry**: running the wizard again and editing nothing leaves `config.json` byte for byte as it was. A page writes only what differs from the setting in effect. Choosing a route writes nothing. The one exception: starting a model download records the models being downloaded.

Each page saves under the shared config lock. A failed read or save reports the problem and prevents the page claiming success. An unreadable file is never replaced.

## The meeting

### The shared frame (`setup_look.py`)

Every page is the same frame: the orb at the top centre, a large question in Jarvis's voice, at most one short helper line, the content, and a footer with **Skip** on the left, progress dots in the middle and the main button on the right. **Back** (top left), the voice switch and **Exit** (top right) are quiet controls. There is no stage header and no page title above a card. Cards are plain groups with no border or padding; only a choice draws a shape round itself. Content sits in one centred column (520 to 860 pixels, by page). Titles, buttons, status rows and messages are plain text, never emoji; status rows show their state in the status colour (`[tone]`).

The window follows the desktop appearance through `themes.py`, whose setup rules all begin `QWizard#setupWindow` so nothing else in the app is affected. The accent (selected choice, active dot, underline, focus) comes from the chosen orb colour through `setup_accent`, adjusted until it reads against the background in light and dark.

The window has one `OrbWidget` (`orb_widget.spec.md`) for its whole life. It is large on the first and last pages, smaller elsewhere and smallest where the content needs the room, and glides between sizes. It is driven by its own state override and level source, never the running Jarvis's: idle by default, speaking while Jarvis talks, listening during the microphone test (with rings that widen with the level) and thinking during checks, downloads and saves. It ignores the mouse, and animates only while visible. With reduced motion it does not glide and pages do not fade; otherwise a page change fades in briefly.

The progress dots show the steps still to come (setting up, when a technical page is involved, then name, style, memories, connections, microphone), only move forwards on either route, and carry an accessible name such as "Step 2 of 6: Your name". The first page has no dots.

### Speaking (`setup_voice.py`)

Jarvis says each page's question, and each new step of the memories page, aloud. Only a local voice is used: the one being chosen on the personality page, otherwise the configured one. Rendering and downloading happen off the GUI thread. A voice that is not on this computer is fetched once in the background while setup stays silent, and speaks from the next question after it arrives. A failed download, a missing sound device or no network means silence, never a dialog or a wait.

Speech stops at once on moving to another page or step, muting, playing a sample, starting the microphone test, hiding or closing. Nothing is said while the microphone test runs. The questions and the user's name are spoken; notes, pasted memories and typed text never are, and nothing spoken is logged.

The voice switch is on every page and holds for the rest of setup. Setup starts muted when `tts_enabled` is false or a screen reader is running, so no question is read twice.

### Skip and the keyboard

**Skip** saves nothing from the page and moves on. It is not offered on the first and last pages, and does nothing while a save is under way. Enter presses the main button, Escape leaves as Exit does, and a page opens with the keyboard on its field or its main button, never on Back, Skip, mute or Exit. A page that redraws itself keeps the keyboard where it is. Choices, dots and rows have accessible names.

### Overflow

The standard window is 960 × 780, bounded by the available screen, and normal page content fits without scrolling at this size. Every page is a `ScrollableWizardPage`: its content scrolls when the window or larger text needs it, keeps its minimum usable size after status text or optional controls appear, and leaves the footer in place. Provider choices, connection/model settings and chat/fast selectors use paired columns where the column is at least 700 pixels wide and stack below that. Editable dropdowns apply their padding once, on the outer control. Page changes and model installation do not force a larger window.

## Page Flow

```
Start ─┬─ Recommended: [Ollama Install] → [Ollama Server] → [Models] ──────────────────────────────┐
       │                                                                                          ▼
       └─ Everything: Whisper → Provider Choice ─┬─ Welcome/Status → [Install] → [Server] → Models ─┐
                                                 └─ OpenAI-compatible config ──────────────────────┤
                                                                                                    ▼
                                   Cloud Reply Modes → Dictation → MCP Servers → Search Providers → [Location]
                                                                                                    ▼
          Name → About you → Personality → Memories → Connect → Microphone → Complete
```

Pages in brackets are conditional. **Back** retraces the pages actually shown, on both routes, and Exit is offered on every page before Complete.

**Recommended route.** Keeps whatever is configured and otherwise the defaults. It skips Whisper, the provider choice, the status dashboard, cloud modes, dictation, MCP, search and location. It shows an Ollama page only while that requirement is unmet (install when the CLI is missing, server when it is not running, models when any are missing), because models are never downloaded without the user asking. After an install or server start the page checks again before choosing the next one, so a requirement met along the way is not asked about. A saved OpenAI-compatible provider skips all Ollama pages and checks.

**Everything route.** Every technical page, in the order above. **Whisper Setup** comes first, so its model choice informs the later memory budget. **Provider Choice** then branches: the Ollama path goes through the Welcome/Status dashboard and install/server/models; the OpenAI-compatible path uses a connection and model page. Both branches then reach the optional **Cloud Reply Modes** page before Dictation.

### Pages

| # | Page | Condition to show | Config written |
|---|------|-------------------|----------------|
| 1 | **Start** | Always | None |
| 2 | **Whisper Setup** | Everything route | `whisper_model` |
| 3 | **Provider Choice** | Everything route | `llm_provider` (Ollama clears the OpenAI-compatible overrides) |
| 4 | **OpenAI-compatible** | Provider Choice = OpenAI-compatible | `llm_provider`, `llm_base_url`, `llm_chat_model`, `llm_api_key`? (credential store), `embedding_model`?, `embedding_provider` (set to `ollama` when the embeddings-fallback box is ticked, else cleared), `fast_model` |
| 5 | **Welcome / Status** | Everything route, Ollama path | None |
| 6 | **Ollama Install** | Ollama path + CLI not found | None |
| 7 | **Ollama Server** | Ollama path + server not running | None |
| 8 | **Models** | Ollama path (recommended route: models missing) | `ollama_chat_model`, `fast_model` |
| 9 | **Cloud Reply Modes** | Everything route (optional) | `claude_enabled`, `codex_enabled` (`true` when ticked, a `true` removed when unticked; never `reply_mode`) |
| 10 | **Dictation** | Everything route | `dictation_enabled`, `dictation_hotkey`, `dictation_filler_removal` |
| 11 | **MCP Servers** | Everything route | `mcps` |
| 12 | **Search Providers** | Everything route | `brave_search_api_key` (credential store), `wikipedia_fallback_enabled` |
| 13 | **Location** | Everything route, location enabled but detection failing | `location_ip_address` |
| 14 | **Name** | Always (optional) | Memories, not config |
| 15 | **About you** | Always (optional) | Memories, not config |
| 16 | **Personality** | Always (optional) | `personality`, `personality_custom_text`, voice keys, `personality_voices` |
| 17 | **Memories** | Always (optional) | Memories; `<mode>_share_long_term_memory` when ticked |
| 18 | **Connect** | Always (optional) | `apple_music_enabled` |
| 19 | **Microphone** | Always (optional) | `voice_device` |
| 20 | **Complete** | Always | `first_setup_pending` cleared on finish |

Fields suffixed `?` are written only when non-empty (minimal-config invariant).

### Page Details

Each page's question and helper line say what that step is for, in short British English, and no two pages share a question. The Provider Choice page is about *how* the language models run; the Models page is about *which* models to download and use; the Welcome / Status page is a check of Ollama on this PC, not a greeting.

**StartPage**: "Hello, I'm Jarvis." The main button, **Get started**, takes the recommended route; a quiet link, "I'd rather choose every setting", takes the other. Coming back offers the recommended route again. Unless the saved provider is OpenAI-compatible, a `StatusCheckWorker` checks Ollama off the UI thread when the page opens. Get started waits, with a short message, for that answer, since the recommended route depends on it. A check that fails reads as nothing ready. `recommended_chosen()` and `choose(recommended=...)` are the route's interface.

**ProviderChoicePage** — Asks "Where should my models run?"; the helper line says the models themselves are chosen on a later step. Two cards (radio buttons in a shared `QButtonGroup` so they are mutually exclusive across the separate card frames): Ollama (recommended) and OpenAI-compatible server. The copy makes clear both options are local: the OpenAI-compatible card describes pointing at another local app (LM Studio, oMLX, llama.cpp, vLLM, LocalAI) on your own machine or network, not a cloud service. Preselects from the current `llm_provider`. On validate, writes `llm_provider`, omitting it for Ollama. Switching from the OpenAI-compatible server to Ollama also clears `embedding_provider` and `embedding_base_url`, so memory text is embedded by the configured Ollama and no longer sent to a separate server. Confirming the provider already in use changes neither. Chat connection details and stored keys are kept for both providers. Removing a key is a separate, confirmed action in Settings. `nextId` routes to the selected provider path.

**WelcomePage / Status** — Reached only on the Ollama branch, asks "Is Ollama ready?". Status dashboard showing CLI, server, models, location, and MLX Whisper (Apple Silicon) readiness; a background `StatusCheckWorker` populates `wizard.ollama_status`. Leads into the first applicable Ollama page via `SetupWizard.ollama_entry_page_id()` (install if the CLI is missing, server if it is not running, else models).

**OpenAICompatiblePage** — Shown only on the OpenAI-compatible path. Guided rather than freeform, designed so the common case is "Connect, then Next":

- **App preset + auto-discovery.** An optional "Your app" picker prefills the base URL for a known server (LM Studio, Ollama, Jan, llama.cpp / LocalAI, vLLM, oMLX (ol.mlx)). On open, when no custom URL is saved, `_DiscoveryWorker` probes those well-known **loopback** ports (`_discover_servers`, never the network) and announces what it finds, prefilling the first hit. With a saved URL, discovery is skipped and the saved value is kept.
- **Connect.** **🔌 Connect & load models** fetches the model list (`GET /v1/models` via `OpenAICompatibleBackend.list_models`, off the UI thread in `_ModelFetchWorker`) and populates the chat- and embedding-model **editable** dropdowns. `_classify_models` routes `embed`-named ids to the embedding box and the rest to chat, and a sensible default is preselected (a typed/selected value is preserved). The editable combos still let power users type a model the listing omits.
- **Capability probe.** Connect then runs `_CapabilityWorker` → `OpenAICompatibleBackend.check_capabilities`, which sends a tiny chat, a trivial tool call, and an embedding request against the chosen model. The status line reports an honest verdict (`✅ Chat   ✅ Tool calling   ⚠️ No embeddings …`) so a dud model or missing endpoint is caught during setup, not at runtime.
- **Ollama-embeddings fallback.** When the probe shows the server can chat but not embed, a checkbox offers to route embeddings to Ollama (keeping full semantic memory). It is hidden otherwise.
- **Memory budget.** A compact summary opens editable GB estimates for the chat, distinct fast, and embedding models. Known model IDs prefill their estimates; unknown IDs remain unknown until the user enters a value. A manual estimate is retained while comparing models. Shared chat/fast models count once. The Ollama-embeddings fallback uses the configured Ollama model and endpoint. Loopback workloads show a combined model and Whisper estimate with a detected-GPU comparison when available. Network workloads have separate figures and are not compared to the local GPU. Estimates guide selection and are not written to runtime config.

`isComplete` gates Next on base URL + chat model. On validate, writes `llm_provider="openai_compatible"`, `llm_base_url`, `llm_chat_model` (the combo's current text), and the optional `embedding_model` only when non-empty. API keys never go into `config.json` (see `jarvis.credentials`): a typed key is stored in the OS credential store (a failure reports the problem and preserves the previous key), an empty field keeps a stored key, and the field never shows a stored key, only a placeholder saying one is kept. Opening the page first moves a key still in `config.json` into the store (a key no store can take stays in the file rather than being lost); the Connect check and the capability probe use the typed key or, when the field is empty, the stored one. A saved Ollama embedding route preselects the checkbox. Only changing a visible offer switches routes. Enabling it selects Ollama and drops the remote embedding model, disabling it restores the inherited provider. Hidden offers preserve the saved route. `nextId` skips the Ollama install/server/models pages and goes to Cloud Reply Modes.

**OllamaInstallPage** — Platform-specific download instructions. Opens official download page. Verify button re-checks `check_ollama_cli()`.

**OllamaServerPage** — Start button auto-starts Ollama (macOS: `open -a Ollama`, Windows: hidden `ollama serve`, Linux: terminal `ollama serve`). Verify button re-checks `check_ollama_server()`.

While model downloads are in progress the Models page keeps its list fixed, even on re-entry. Model choices, linking, Install and Skip are unavailable until the downloads finish or fail. A completed download always belongs to the model that was requested.

**ModelsPage** — Asks "Which models should I use?". Uses two `QComboBox` dropdowns for model selection (chat + fast) instead of checkable buttons, eliminating layout compression. A link checkbox (default unchecked) lets the user optionally lock both models to the same ID. The chat dropdown lists all `SUPPORTED_CHAT_MODELS`, the VRAM-tiered catalogue the recommendation below picks from (the tested tool-use models in `TOOL_USE_CHAT_MODELS` are deliberate picks offered in Settings, never recommended by graphics memory, and the start-up model check accepts both sets); the fast dropdown lists only the fast-suitable subset (`qwen3.5:0.8b`, `qwen3.5:4b`, `gemma4:e2b`). Defaults: chat = `DEFAULT_CHAT_MODEL`, fast = `DEFAULT_FAST_MODEL`. Saved chat and fast models are selected even outside the catalogue, with extra choices marked current. Hardware recommendations apply to new setups and deliberate model changes only. On open, runs VRAM detection via `detect_total_vram_mb()` (DXGI on Windows, `nvidia-smi` elsewhere). The VRAM budget includes the chat model, fast model, the embedding model (`nomic-embed-text`, 1 GB), and the whisper model (read from config after WhisperSetupPage runs — ranges from 1 GB for tiny to 6 GB for large-v3-turbo). If VRAM is below the default model's requirement (including overhead), a warning banner appears with a recommendation to switch to `qwen3.5:0.8b`, and the chat model auto-switches. When the user selects a smaller chat model than the current fast model, or the total (chat + fast + embed + whisper) exceeds the detected VRAM, the fast model auto-downgrades to the largest fast-suitable model that fits the budget. Installs: selected chat model + embedding model (`nomic-embed-text`) + fast model (when it differs from chat). Progress bar and log output during `ollama pull`. User can skip if models are already present.

**WhisperSetupPage** — Always shown first (it has no LLM dependencies and its model selection informs the later memory budget). Language mode toggle (multilingual vs English-only), then model size selection from hardcoded options via a slider. An unlisted saved model has its own Current stop and retains its exact identifier or path until another choice is made. Each model name sits above its slider stop and its download size and memory (two lines) below it, with the selected model's description underneath. The labels are centred on their stops (the first and last align to the slider's ends), are reused rather than recreated when the language changes, and never overlap: the row's minimum width keeps neighbours apart, so a window too narrow for them scrolls instead. Apple Silicon: additional FFmpeg and MLX Whisper installation buttons. Both backends offer `large-v3-turbo` in multilingual mode. The wizard saves that name and the listener resolves the pinned faster-whisper snapshot or MLX repository. Switching from Turbo to English-only selects `medium.en`. Exposes a `get_whisper_vram_mb()` static method used by both provider paths for memory estimates. `nextId` routes to Provider Choice.

**CloudModesPage** — Asks "May I ask Claude or ChatGPT?", reached from Models (Ollama path) and from the OpenAI-compatible page, and leading to Dictation. It offers the optional Claude and Codex reply modes (`jarvis/bridge/bridge.spec.md`) without replacing the local setup. Two cards, each with an unticked switch, "Allow Claude Mode" and "Allow Codex Mode", preselected only from an existing `claude_enabled` / `codex_enabled` of `true` (safe re-entry). Each card says plainly that in that mode requests, the chosen context and tool results are sent to Anthropic or OpenAI using the user's own sign-in. Each card shows whether the CLI is installed and signed in: on open, and again on its "Check again" button, a `_CloudCheckWorker` runs `check_cloud_mode(mode)` off the UI thread, which calls the bridge's own `lifecycle.check_sign_in` (Claude: `claude auth status`; Codex: start the app-server child, `account/read`, stop it). No session, thread or turn starts and no request content is sent. When the CLI is missing, signed out, signed in with an API key, too old or cannot be checked (a check that raises counts as this), the status is a warning and a note says how to fix it (install link, sign-in command); the switch stays usable, since the bridge checks again whenever the mode starts. `isComplete` is always true, so the page can be skipped with nothing ticked. On validate, a ticked switch writes `<mode>_enabled: true` and an unticked one removes a `true` value; nothing else is written and `reply_mode` is never touched, so Jarvis still starts in local mode and the offline path is unchanged. A footer says that allowing a mode does not switch to it. It explains separate API billing and sharing, and directs the owner to Settings > Assistant > Custom API. The wizard neither probes nor changes that connection.

**DictationPage** — Enable/disable dictation, hotkey selection dropdown (4 presets, plus the saved hotkey marked current when it is none of them), filler word removal toggle with delay warning. Reads current config values on open so re-running the wizard preserves user choices.

**MCPPage** — Shows the wizard-featured entries from `mcp_catalogue.py` that work on this platform (`get_wizard_entries()` filters by each entry's `platforms`; macOS Automation is offered on macOS only) as selectable cards (checkbox + name + description), and says the servers are optional. Already-configured servers start checked. On validate, selected servers are added to `config.mcps` and deselected wizard entries are removed (entries not shown on this platform are left alone). Includes a tip pointing users to Settings → Connections → Tool servers (MCP) for the full catalogue and custom servers.

Node.js is not bundled. While a ticked server needs it (`MCPEntry.needs_node`, launched with `npx`, `node` or `npm`) and `node_setup.node_available()` is false, a neutral note under the cards names those servers and says Node.js is missing; it is never an error and never shows otherwise. With winget available the note offers **Install Node.js**, which runs `node_setup.install_command()` (`winget install --id OpenJS.NodeJS.LTS --exact --source winget` with the agreements accepted by that click and interactivity off, since the console is hidden; Windows shows its own permission prompt) in a `CommandWorker`, only when clicked. Without winget (or on another platform) the note links to the Node.js download page instead. **Check again** and the end of an install re-run `node_available()` without a restart: besides this process's PATH, on Windows it reads the current machine and user PATH from the registry and the default install folder (`%ProgramFiles%\nodejs`), and adds the folder it finds to this process's PATH so servers started later (and a daemon started later) find Node.js. After an install the page says Node.js is ready, that it was installed but needs a Jarvis restart to be found, or that it could not be installed, with the download link.

**SearchProvidersPage** — Explains and configures the web-search fallback chain (DDG → Brave → Wikipedia → honest block). Always shown: the explainer is the point, not the configuration. Brave card takes an optional API key (password-masked, never pre-filled; the placeholder says when one is stored) with a link to the Brave key portal. A typed key is stored in the OS credential store. An empty field keeps a stored key (Settings removes one). A failed migration keeps the file value even if the store holds an older key. A key still in `config.json` moves to the store, and stays in the file when no store can take it (it is the only copy). Wikipedia card is a toggle that defaults to on. Only non-default values are written to `config.json` (empty Brave key and enabled Wikipedia are both omitted), matching the settings window's minimal-diff invariant.

**LocationPage** — Tests location auto-detection. If it fails (private/CGNAT IP), offers manual IP input with OpenDNS resolution and GeoLite2 validation.

### Personal pages (`meet_pages.py`)

Each can be passed untouched or skipped. An unchanged page writes nothing. A save runs off the UI thread, and Exit, Esc and closing the window wait for it to finish. A voice sample or microphone test is stopped by leaving.

**NamePage** ("What should I call you?", one underlined field) and **AboutYouPage** ("Anything I should know about you?", one fact per line): each saves its own answer as memories through `store_facts` (`jarvis/memory/memory_import.spec.md`). The import keeps or refuses a whole batch, so a page first checks its text with the import's own cleaning and limits (`MAX_ITEM_CHARS`, `MAX_ITEMS`), names the line to change and leaves the text for editing. Nothing is cut or dropped. Saved memories are not edited here, so a name changed after saving is stored as "The user now prefers to be called ...".

**PersonalityPage** ("How should I talk?"): Butler, Friendly, Plain and Custom as pills, a speech bubble with one fixed sample line for the chosen style (with the name when known), a voice, and a Play button that says that line with a local voice (`jarvis/personality.spec.md`, `jarvis/output/tts.spec.md`). Custom reveals its text box.

**BringMemoriesPage** has three steps, and Back walks them before leaving the page:

1. "Does another assistant already know you?": copy a question, ask it there, paste the answer.
2. "Here's what I found.": one line per fact with a tick. Choosing a line leaves it out (struck through, and unticked for screen readers). "Edit wording" opens the text. The main button reads "Remember N" for the ticked lines, and Skip leaves them all out. Over-long or empty edited lines are named by number before saving. The review survives going Back, and what is already saved is not saved again.
3. Only when a cloud mode is allowed: whether it may use long-term memory, unticked.

**ConnectPage** ("What else do you use?"): three rows saying whether calendar, email and smart home are on and where to set them up (no sign-in happens in the wizard), with the Apple Music switch.

**TryItPage** ("Say something."): the test starts only from "Test microphone", listens for up to five seconds and shows the level on the orb. When it hears speech the question becomes "I can hear you."; otherwise the verdict is in plain words under the button. "Change microphone" reveals the list. A silent or refused microphone is met with advice that names the operating system's microphone permission setting, since a blocked microphone can deliver only silence.

**CompletePage**: "I'm ready, Sam." (or "I'm ready."), four tips (a first question with the configured wake word, follow-up speech, the tray, History > Memory) and **Start Jarvis**. It checks Ollama again, off the UI thread. When something is missing the question becomes "Almost ready" and a note says plainly what, and where to fix it; Jarvis speaks only once the check has answered. Exit is hidden, and returns on going Back. Opened on its own, as the screenshot tools do, it checks nothing.

## Detection Functions

| Function | Returns | Purpose |
|----------|---------|---------|
| `should_show_setup_wizard(force_server_check=False)` | `bool` | Gate: only `True` when user action needed; pass `force_server_check=True` after auto-start fails to also flag unreachable server |
| `check_ollama_cli()` | `(bool, path)` | CLI installed + path |
| `check_ollama_server()` | `(bool, version)` | Server reachable + version |
| `get_required_models()` | `list[str]` | Models needed per config |
| `check_installed_models()` | `list[str]` | Models already pulled |
| `check_ollama_status()` | `OllamaStatus` | Combined CLI + server + models |
| `check_mlx_whisper_status()` | `MLXWhisperStatus` | Apple Silicon Whisper readiness |
| `detect_total_vram_mb()` | `Optional[int]` | GPU VRAM in MB via DXGI (Windows) or `nvidia-smi` |
| `get_recommended_model_id(vram_mb)` | `str` | Best model ID for the given VRAM (low-VRAM models win when nothing larger fits) |
| `node_setup.node_available()` | `bool` | `npx` can start, including a Node.js installed after Jarvis started (Windows: current system PATH, default install folder) |
| `node_setup.install_command()` | `Optional[list]` | The winget command for the Node.js LTS release; None without winget |
| `first_setup_pending()` / `finish_first_setup()` | `bool` / None | Read and clear the first-time setup flag |
| `check_cloud_mode(mode)` | `Optional[str]` | Whether the Claude or Codex CLI is installed and signed in, via the bridge's `lifecycle.check_sign_in`; None when ready, else its failure reason |

## Threading

- All wizard worker threads inherit `KeepAliveWorker(QThread)` (shared with
  the desktop app via `desktop_app/qt_worker.py`), which keeps
  each started worker referenced in a class-level registry until its OS
  thread has fully finished (released via the built-in `finished` signal).
  Pages rebind their worker attribute inside completion slots (install
  chains, refresh/test buttons); without the registry, dropping the last
  reference to a winding-down thread destroys a running QThread and Qt
  aborts the whole app. Because of this, worker subclasses must never
  shadow the built-in `finished` signal — custom completion signals use
  other names (`completed`, `status_ready`, `done`).
- `StatusCheckWorker` — runs `check_ollama_status()` off the UI thread, emits result via `status_ready`.
- `CommandWorker` — runs shell commands (e.g. `ollama pull`, the Node.js winget install), emits stdout line-by-line via `output` and completion status via `completed`.
- `_ModelFetchWorker` — fetches the OpenAI-compatible model list off the UI thread, emits via `done`.
- `_CloudCheckWorker` — runs one cloud mode's sign-in check off the UI thread, emits `(mode, failure reason or None)` via `checked`.
- `_PageWorker` (`meet_pages.py`): one saving, voice sample or microphone job for a personal page, with a stop flag.
- `SetupVoice` (`setup_voice.py`): plain daemon threads render, play and fetch; they never touch Qt, and a GUI-thread timer watches them.

## Settings NOT Configured by Wizard

These are configured via the Settings Window:

- Voice rate and other TTS details (the wizard offers only the voice)
- Account sign-ins for calendar and email, and smart home connections
- VAD / timing parameters
- Wake word customisation
- Dictation hotkey
- Full MCP catalogue and custom MCP servers (wizard only shows featured entries)
- All advanced parameters
