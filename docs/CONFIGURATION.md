# Configuration guide

[← Back to Jarvis](../README.md)

Detailed settings, dictation, integrations and troubleshooting. Start with the desktop Settings window; JSON examples are for custom setups.

## Configuration

Most users won't need to change anything. Open **Settings…** from the tray menu to configure Jarvis through a graphical interface: no JSON editing required. Settings are saved to `~/.config/jarvis/config.json`.

**Open Logs at Start-up** (`open_logs_on_startup`, **Settings > General**) is off by default. Jarvis keeps the start-up log either way. Open it from **Help > Logs** in the tray or click a Jarvis notification.

**Ready Sound** (`ready_sound_enabled`, **Settings > General**) is on by default. On Windows, Jarvis plays a quiet two-note chime when the microphone and speech recognition are ready, even if the orb is hidden. The switch takes effect immediately and leaves the orb's visual cue unchanged.

<details>
<summary><strong>LLM Provider (Ollama or OpenAI-compatible)</strong></summary>

By default Jarvis runs everything locally through [Ollama](https://ollama.com): no API keys, nothing leaves your machine. If you already run an OpenAI-compatible server you can point Jarvis at it instead. Your data still only travels to the servers you control.

Pick the provider in the Setup Wizard (**I'd rather choose every setting**, after speech recognition), or under **Settings → Advanced**. No JSON editing required. On the OpenAI-compatible page the wizard does the legwork for you: it auto-detects running local servers, offers a one-click preset for your app, and when you press **Connect** it loads the server's model list and checks the chosen model for chat, tool calling, and embeddings, so you know it works before you finish setup.

Both provider paths include a model-memory budget. Ollama uses its known model estimates; the OpenAI-compatible page lets you edit estimates because servers usually expose model names but not their memory needs. A server on another machine has a separate budget from Whisper on this machine. Estimates are guidance, not a guarantee: quantisation, context length and concurrent workloads affect actual use.

Tested local servers (all run on your own machine):

| App | Default base URL | Notes |
|-----|------------------|-------|
| LM Studio | `http://localhost:1234/v1` | Chat, tool calling, and embeddings. |
| Ollama (OpenAI API) | `http://localhost:11434/v1` | The native Ollama path is the default; the OpenAI shape works too. |
| Jan | `http://localhost:1337/v1` | Chat and tool calling. |
| llama.cpp (`llama-server`) | `http://localhost:8080/v1` | Tool calling depends on the model. |
| LocalAI | `http://localhost:8080/v1` | Feature support depends on the backend model. |
| vLLM | `http://localhost:8000/v1` | Tool calling depends on the model. |
| oMLX (Apple Silicon) | varies | No embeddings endpoint, so memory uses keyword search unless you route embeddings to Ollama (below). |

For reference, the underlying config keys are:

```json
{
  "llm_provider": "openai_compatible",
  "llm_base_url": "http://localhost:1234/v1",
  "llm_chat_model": "your-served-model-name"
}
```

- `llm_base_url`: your server's OpenAI API base URL.
- API key: only if your server requires one. Enter it in **Settings → Advanced** or the setup wizard. API keys (`llm_api_key`, `embedding_api_key`, `brave_search_api_key`) are kept in the system credential store, never in `config.json`; Settings shows only whether one is stored. A key found in `config.json` (from an older Jarvis or a hand edit) is moved there on the next start.
- `llm_chat_model`: whatever model name your server exposes.
- `fast_model` (optional): the small, quick model used for real-time work (voice intent, tool routing, quick classifications). Leave empty for automatic: `qwen3.5:0.8b` on Ollama, your chat model on an OpenAI-compatible server. Set it to pin a dedicated small model.
- `tool_model` (optional, local mode): a separate model that chooses and calls tools, while the chat model writes the reply. Empty (default) keeps the chat model doing both. `gpt-oss:20b` chose tools best in testing; it needs about 13 GB, so unless it fits in your GPU memory beside the chat model, set the chat and fast models to it as well to avoid reloading models on every request.

**Embeddings** (used for memory search) can run on a different backend. If your chat server has no embeddings endpoint, memory falls back to keyword search. To keep full semantic memory, route embeddings to Ollama (the wizard offers this automatically when it detects a server that cannot embed):

```json
{
  "embedding_provider": "ollama",
  "embedding_model": "nomic-embed-text"
}
```

Leave `embedding_provider` empty to use the same provider as chat. With no working embeddings, memory search degrades gracefully to keyword search.

</details>

<details>
<summary><strong>Power and Startup</strong></summary>

Jarvis favours fast first responses by default: it warms Whisper, the chat
model, and the intent judge before announcing that it is listening. On Macs or
laptops where heat and battery matter more than instant first-token latency,
enable **Settings → General → Low Power Mode**.

```json
{
  "low_power_mode": true
}
```

Low Power Mode skips LLM startup warmup and shortens Ollama model residency for
all inference requests from `llm_keep_alive` (30 minutes by default) to 1 minute. Whisper still warms so voice input
is ready. The first LLM-backed request after startup or idle may be slower.

</details>

<details>
<summary><strong>Speech Recognition (Whisper)</strong></summary>

#### Language Modes
- **Multilingual** (default, 99 languages): `"whisper_model": "medium"`
- **English Only** (slightly better English accuracy): `"whisper_model": "medium.en"`

#### Model Sizes
| Model | English | Multilingual | Download | VRAM | Speed |
|-------|---------|--------------|----------|------|-------|
| Tiny | `tiny.en` | `tiny` | ~75 MB | ~1 GB | ~10x |
| Base | `base.en` | `base` | ~140 MB | ~1 GB | ~7x |
| Small | `small.en` | `small` | ~465 MB | ~2 GB | ~4x |
| **Medium** | `medium.en` | `medium` | ~1.5 GB | ~5 GB | ~2x |
| Large V3 Turbo | - | `large-v3-turbo` | ~1.5 GB | ~6 GB | ~8x |

Speed is relative to the original large model. [Source](https://github.com/openai/whisper)

Choose **Turbo** in multilingual setup or **Large v3 Turbo** in **Settings → Advanced → Speech recognition**. The default is `medium`. With faster-whisper, `large-v3-turbo` downloads a pinned conversion once and then works offline. MLX uses its own Turbo model. Overlapping voices can cause Turbo to follow the wrong speaker.

The following settings apply to voice commands. Dictation shares the chosen model and uses its own decoding settings.

- `whisper_language` defaults to `""` for automatic detection on each command. Set a Whisper language code such as `"en"` if you always speak one language.
- `whisper_hints_enabled` defaults to `false`. Turn it on to help faster-whisper recognise your wake word, app aliases, workspaces and visible smart home devices. Hints stay on this computer. MLX ignores them.
- `whisper_hint_words` defaults to `[]`. Add names or phrases such as `["MATLAB", "Visual Studio Code"]`. The wake word and these entries take priority in the combined limit of 24 names and 200 characters. Keep the list short, as unrelated hints can affect accuracy.

With the faster-whisper backend, `whisper_model` also accepts a Hugging Face
model ID such as `deepdml/faster-whisper-large-v3-turbo-ct2`, or a local
converted model directory.

#### Speech detection

Choose **Settings → Advanced → Speech recognition → Speech Detector** and restart Jarvis. **Automatic** (`"speech_detector": "auto"`, the default) uses the included Silero model offline. When background speech continues, it also checks whether the words of a request beginning with the wake word have stopped changing. Existing WebRTC or Silero choices stay selected.

The separate **Silero** choice downloads a verified 2.2 MB model on first use and runs offline on the CPU. Audio stays on your PC. WebRTC keeps listening during setup and takes over whenever Silero is unavailable. **Noise Filtering** adjusts WebRTC. Switching **Speech Detection** off uses **Minimum Speech Loudness** alone. Automatic respects the configured collection pause. Jarvis shows a waiting message after about 2.5 seconds and can speak one update after seven seconds.

#### GPU Acceleration (Windows)
If you have an NVIDIA GPU, Jarvis can use CUDA for much faster speech recognition. The Windows installer offers an optional CUDA download during setup. For development:
```bash
pip install nvidia-cublas-cu12 nvidia-cudnn-cu12
```
CUDA is detected automatically: no configuration needed.

#### Hallucination Filters
Whisper sometimes produces confident but false transcriptions during silence or background noise (e.g. news-show intros, music). Two thresholds filter these out before they reach the intent judge:

- `"whisper_min_confidence": 0.3`: drops segments whose `avg_logprob`-derived confidence falls below this value. Raise if you see low-confidence noise leaking through; lower if real speech is being dropped.
- `"whisper_no_speech_threshold": 0.5`: drops any segment whose `no_speech_prob` is at or above this value, regardless of `avg_logprob`. Catches the case where Whisper is confident about a hallucinated phrase but its own no-speech signal says the audio was silent. Applies to both the faster-whisper and MLX backends.

Both thresholds are exposed in the Settings window under *Advanced → Speech recognition*.

</details>

<details>
<summary><strong>Voice Interface (Advanced)</strong></summary>

**LLM Intent Judge** - Jarvis uses a small LLM for intelligent voice intent classification (echo detection, query extraction, stop commands). On the default Ollama setup this is `qwen3.5:0.8b`, installed automatically alongside your chosen chat model during setup. On an OpenAI-compatible provider the judge uses your served chat model instead, so there is nothing extra to install. The intent judge cannot be disabled but gracefully falls back to simpler text matching if the LLM server is unavailable.

**Tool Router** - When `"tool_selection_strategy": "llm"` (the default), Jarvis asks the fast model to pick which tools are relevant for each query, shrinking the tool catalogue the chat model sees. It's already warm and small enough not to stall the turn. Other strategies: `"keyword"` (fast, no LLM), `"embedding"` (nomic-embed-text), `"all"` (no filtering).

**Task-list Planner** - Before the agentic loop, Jarvis runs a short planning pass that decomposes multi-step queries into an ordered list of sub-tasks. For small models (`gemma4:e2b` class), each planned step is directly resolved to a concrete tool call without relying on the chat model to re-plan turn-by-turn. This significantly improves multi-step reliability. Config options:

```json
{
  "planner_enabled": true,          // set to false to disable the planner entirely
  "planner_timeout_sec": 6.0        // per-call timeout for plan and step-resolver LLM calls
}
```

</details>

<details>
<summary><strong>Small-Model Digest Passes (Advanced)</strong></summary>

Small chat models (~2B, e.g. `gemma4:e2b`) degrade sharply as their prompt grows. Jarvis runs two cheap distil passes to keep the prompt tight:

- **Memory digest**: boils diary + graph recall into a short relevance-filtered note before injecting it as background context.
- **Tool-result digest**: boils a raw tool payload (especially webSearch UNTRUSTED WEB EXTRACT blocks) into a short attributed fact note before it reaches the main reply model.

Both digest passes auto-enable for small models (≤7B) and stay off for large models. For small models, tool-result digest also prevents large fetch_web_page payloads from blowing the context window. Override in `~/.config/jarvis/config.json`:

```json
{
  "memory_digest_enabled": null,          // null = auto-on for SMALL, false to force off, true to force on
  "tool_result_digest_enabled": null,     // null = auto-on for SMALL, false to force off, true to force on
  "llm_digest_timeout_sec": 8.0           // tight ceiling shared by both passes
}
```

Field logs show `🧩 Memory digest: …` and `🧩 Tool digest: …` lines when a pass ran, so you can see when the substrate was replaced.

</details>

## Windows Control Tools

Applications and windows use the existing tool path: “Open Word”, “Open Chrome”, “Open MATLAB”, “Switch to Spotify” and “Minimise Chrome”. “Open my Downloads folder” uses the Windows Known Folder API, including redirected folders. Files open in their associated application; HTTP(S) URLs open in the default browser. Ambiguous application names or multiple matching windows require a more specific name or a window handle from the listing. Closing requests a normal application close, allowing save prompts.

`windows_app_aliases` maps your preferred names to discovered installed application names or launch targets, for example `{"editor": "Microsoft Word"}`. The application catalogue uses Windows shortcuts, App Paths and packaged application entries. These tools need no additional Python dependencies.

Natural commands use the configured model and existing tool router. Very small models can choose the wrong tool or omit an argument. The local Windows command eval covers routing and arguments for the example commands; `qwen3:4b` passes this eval. Window focus can also be refused by Windows foreground restrictions or elevated applications.

On Windows, Jarvis can control the system volume, media playback and report system information. Everything runs locally; nothing is sent anywhere.

| Tool | What it does | Location |
|------|--------------|----------|
| `appControl` | Open installed apps (optionally placed on a monitor and zone), switch/focus windows, graceful close, list | `src/jarvis/tools/builtin/windows/desktop_control.py` |
| `windowControl` | Minimise, maximise, restore window size, list windows and displays, place a window on a monitor and zone, switch, create and close virtual desktops and move a window to another desktop | `src/jarvis/tools/builtin/windows/desktop_control.py` |
| `openWebsite` | Open a website or web page, optionally in a new browser window placed on a monitor and zone (the main monitor when none is named) | `src/jarvis/tools/builtin/windows/desktop_control.py` |
| `openPath` | Open files or known folders (Downloads, Documents, Desktop), optionally placed on a monitor and zone, or find a file or folder by name (Everything when it is running, otherwise the Windows Search index) | `src/jarvis/tools/builtin/windows/desktop_control.py` |
| `savedPlaces` | Remember what you call a file or folder, list those names or forget one. Jarvis also saves a name by itself when you answer "which one?" (Windows only; offered to a cloud mode only while it shares long-term memory) | `src/jarvis/tools/builtin/windows/saved_places.py` |
| `workspaceControl` | Open a named workspace (a set of browser windows and apps placed on your displays) or list the configured ones. Only offered when `windows_workspaces` is set | `src/jarvis/tools/builtin/windows/workspace_control.py` |
| `systemVolume` | Get or set volume percentage, step up/down, mute/unmute | `src/jarvis/tools/builtin/windows/system_volume.py` |
| `systemSettings` | Open a Windows Settings page (Bluetooth, display, sound, Wi-Fi, power, updates and more), get or set brightness (DDC/CI for external monitors), switch the power plan or the default audio output | `src/jarvis/tools/builtin/windows/system_settings.py` |
| `inputControl` | Press a keyboard shortcut in the active window (shortcuts that close or delete ask for confirmation), read or replace the clipboard text | `src/jarvis/tools/builtin/windows/input_control.py` |
| `editSelection` | Preview a local rewrite of highlighted text by voice and replace it after approval | `src/jarvis/tools/builtin/windows/edit_selection.py` |
| `mediaControl` | Play, true pause (SMTC), next/previous, now playing | `src/jarvis/tools/builtin/windows/media_control.py` |
| `systemInfo` | CPU, RAM, disk, GPU load/VRAM, top memory/CPU processes | `src/jarvis/tools/builtin/windows/system_info.py` |

The underlying OS interactions live cleanly in `src/jarvis/platform/windows/` (`apps.py`, `windows_mgmt.py`, `audio.py`, `media.py`, `telemetry.py`, `files.py`, `file_search.py`, `steam.py`, `brightness.py`, `power.py`, `audio_outputs.py`, `virtual_desktops.py`, `input_control.py`, `settings_pages.py`), with no dependencies on LLMs or tools.

```json
{
  "windows_tools_enabled": true,
  "windows_app_aliases": {
    "editor": "Microsoft Word"
  }
}
```

`windows_tools_enabled` (default `true`) toggles all Windows tools. Both it and `fast_commands_enabled` can be adjusted in **Settings → General → Windows control**.

### Edit selected text

In the Windows desktop app with Windows controls enabled, highlight a single passage, say “Jarvis, fix the grammar” and keep the selection in place. You can also ask for a different tone, a shorter version or a translation. The selection must fit in 2,000 UTF-16 units (some characters count twice) and the model's context. The editor must expose the selection to Windows. Administrator windows and password fields are refused.

Check both versions. Say “yes” to replace the text or “no” to cancel when offered. Alternatively, switch to the preview and use Tab and Space, Ctrl+Enter to accept or Escape to cancel. **Try again** rewrites the same original. **Copy** puts the result on the clipboard without changing the document. The preview expires after a minute. A changed selection or a window that loses focus can prevent acceptance.

* Replacement uses plain text. Standard Windows edit controls support a single undoable replacement. Word needs an accessible, writable document range. Some browser inputs allow replacement when the whole field is selected. Other editors, including some browser and VS Code controls, may only offer Copy or expose no selection at all. Formatting and undo depend on the editor.
* Jarvis prefers Windows accessibility APIs. If a native editor lacks a text pattern, a temporary copy can enter Windows clipboard history, sync or a clipboard manager. Jarvis saves supported clipboard formats up to 16 MiB and restores them only if the copy still belongs to that editor. Windows cannot guarantee restoration for simultaneous copies, delayed or private formats, a locked clipboard or a hung application.
* Editing requires a local model in Ollama on this PC. It uses the chat model in local mode and the fast model in a cloud reply mode. **Settings → Privacy → Edit selected text** is separate for each provider (`codex_share_selected_text`, `claude_share_selected_text` and `api_share_selected_text`, all `false`). Turning it on lets the provider request a local preview. It receives the spoken request and status only. Both versions stay out of Jarvis logs and conversation history. You can only start and approve edits at the PC. Chat, paired phones and shared speakers cannot answer the preview. Say “Jarvis, stop” to dismiss it or cancel a rewrite. An action already sent to the editor may still finish.

### System Controls

On Windows Jarvis can open Settings pages, change brightness, the power plan and the default audio output, switch virtual desktops, press keyboard shortcuts and open a file or folder by name. Simple whole-sentence requests ("open Bluetooth settings", "set brightness to 40%", "switch to desktop 2", "press control shift escape") run instantly without the model; anything else goes through the usual model path.

- **Brightness** works on external monitors that support DDC/CI (switch it on in the monitor's own menu if it is off) and on laptop panels. A monitor without DDC/CI is reported as unsupported rather than skipped silently.
- **Audio output.** `windows_audio_aliases` gives your playback devices friendly names, for example `{ "headphones": "Headset Earphone (USB Audio)" }`. Ask Jarvis "list my audio outputs" to see the exact device names. Without an alias, a spoken name works when it matches whole words of exactly one device name.
- **Night Light and Do Not Disturb** have no supported switch outside Windows Settings, so Jarvis opens their settings page instead.
- **Keyboard shortcuts** are sent to whichever window has focus. Shortcuts that close or delete (Alt+F4, Ctrl+W, Delete and similar) ask for confirmation first.
- **Open by name.** "Open my report" searches your files with [Everything](https://www.voidtools.com/) when it is running and its SDK library (`Everything64.dll`) is installed, otherwise with the Windows Search index. Several matches are listed for you to choose from; Jarvis never guesses. Installed Steam games open by name too.

### Monitor and Zone Placement

Jarvis can open an app in a chosen place, or move a window that is already open, so "open Word on my left monitor" or "put Chrome on the right half of the second screen" work through the usual model path. Two optional settings in `config.json` give your displays and layout friendly names. Neither is required: without them you can still use the display identifiers Jarvis reports (for example `\\.\DISPLAY2`), and a window can be placed on a display or maximised there.

```json
{
  "windows_monitor_aliases": { "left": "\\\\.\\DISPLAY2", "main": "\\\\.\\DISPLAY1" },
  "windows_window_zones": {
    "\\\\.\\DISPLAY1": { "left half": [0, 0, 0.5, 1], "right half": [0.5, 0, 0.5, 1] }
  }
}
```

- `windows_monitor_aliases` maps your label to a display identifier. Ask Jarvis to list your displays to see the identifiers; they can change after reconnecting a monitor, which is what the aliases are for.
- `windows_window_zones` maps a display identifier to named zones. A zone is `[x, y, width, height]` as fractions of that display's work area (the screen minus the taskbar), so `[0.5, 0, 0.5, 1]` is the right half. Zones must fit inside the work area. Invalid entries are ignored.
- A disconnected display is never replaced by another one, and a window that cannot reach the requested size or place is reported as such rather than as a success.
- If an app launches but its window cannot be found or placed, Jarvis says so. It does not launch the app a second time.

**Naming displays.** Without any configuration you can say "the second monitor" (displays are numbered in Windows display-number order, as in Windows Settings), "the primary monitor", or "the left" or "right monitor" (by where the displays sit on your desk). A label you define in `windows_monitor_aliases` always takes priority over these.

#### Using your PowerToys FancyZones layouts

If you use [PowerToys FancyZones](https://learn.microsoft.com/windows/powertoys/fancyzones), you do not need to write zones into `config.json`. Jarvis reads the layout you already applied to each connected display on your current virtual desktop and offers its zones, so "open Apple Music in the left zone of my second monitor" or "put Chrome in zone 2" work out of the box.

- Zones are numbered from 1 in the order FancyZones numbers them, and always answer to their number. Where it is unambiguous they also answer to `left`, `right`, `middle`, `top`, `bottom` and the four corners (a two-column layout has a left and a right zone; a four-column layout has only numbers). Ask Jarvis to list your displays to see every zone and its name.
- Built-in layouts (columns, rows, grid, priority grid, focus) and custom grid and canvas layouts are supported, including spacing between zones. A window placed this way lands where FancyZones would snap it. It is not registered with FancyZones, so FancyZones does not remember it as snapped.
- A zone you define in `windows_window_zones` takes priority over a FancyZones zone with the same name.
- This is read-only: Jarvis never changes PowerToys' files, and the layouts never leave your PC. If PowerToys is not installed, or its files cannot be read, placement works exactly as before with your own zones.
- FancyZones' option to span zones across monitors is not supported.
- `windows_fancyzones_enabled` (default `true`, also **Use FancyZones Layouts** in **Settings → General → Windows control**) turns this off.

### Workspaces

A workspace is a named desk set-up that Jarvis opens in one go: "open my study workspace" (by voice or text, in any reply mode) opens each window you listed and puts it where you said. Workspaces are plain configuration, so adding another one means editing `config.json`, with no code change.

```json
{
  "windows_workspaces": {
    "study": {
      "aliases": ["revision"],
      "items": [
        {"kind": "browser_window", "label": "notes",
         "urls": ["C:\\Users\\you\\Documents\\notes.pdf", "C:\\Users\\you\\Documents\\worksheet.pdf"],
         "monitor": "primary", "zone": "left"},
        {"kind": "browser_window", "label": "ChatGPT",
         "urls": ["https://chatgpt.com"],
         "monitor": "primary", "zone": "right"}
      ]
    }
  }
}
```

- `items` run in order. Each has a `kind`, an optional `label` (how Jarvis names it in results and when you say "move the ChatGPT one"), and a placement:
  - `monitor` (required): anything you can say for placement: `primary`, `left`, `right`, a number such as `2`, an alias from `windows_monitor_aliases` or a display identifier.
  - `zone` (optional): a zone name or number from `windowControl displays` (your own zones or your FancyZones layout), or `[x, y, width, height]` as fractions of the display's work area when no named zone fits, for example `[0, 0, 0.5, 1]` for the left half.
  - `state` (optional): `restore` (the default) or `maximise`. `maximise` cannot be combined with a zone.
- `browser_window` opens one **new** browser window with every entry of `urls` as a tab. Entries are `http(s)` URLs or local file paths (`%ENVVARS%` and `~` work). Other schemes and executable or script files are refused. `browser` is optional: without it Jarvis uses your default browser if it is Chrome, Edge, Brave or Vivaldi, and Chrome otherwise.
- `app` (`{"kind": "app", "target": "Word", "monitor": "2"}`) uses an installed application by the name you would give `open`. If exactly one window of it is already open, that window is placed; if none, it is launched once and placed; if several, that item is reported as ambiguous.
- `aliases` are other names for the same workspace. A name or alias shared by two workspaces is ignored.
- Everything is checked before anything opens: every file must exist, every URL must be `http(s)`, and every monitor and zone must exist on your current displays. If one item is wrong, nothing opens and the error names that item.
- Each item is launched once and never launched again if placing it fails. The result lists, per item, `opened_and_placed`, `placed_existing` or `failed` with a reason, and one failed item does not stop the others. A workspace that has not finished within about 45 seconds reports the remaining items as not started. Only one workspace opens at a time.
- Your paths and URLs stay in `config.json`. They are never written to the debug log, and results shown to the assistant (including a cloud model's, in a cloud mode) carry only labels and outcomes. Opening a workspace is a routine action and does not ask for confirmation.
- "Open my study workspace", "set up study" and similar phrases are recognised without a model (see Fast local commands); anything less clear goes to the assistant, which can list your workspaces and open one. The `workspaceControl` tool is only offered when `windows_workspaces` has at least one valid entry. Invalid workspaces are ignored, and the file is never rewritten.
- There is no Settings screen for workspaces. Restart Jarvis after editing them.

### Roku TV

`tvControl` drives a Roku TV over your home network (Roku's own local control protocol; no account and no cloud). It is registered only when `roku_host` is set, so nothing changes for anyone without a TV.

```json
{ "roku_host": "192.168.1.50" }
```

- The value must be the TV's IP address on your home network: `10.x.x.x`, `172.16.x.x` to `172.31.x.x`, `192.168.x.x` or a link-local address. Hostnames, ports and public addresses are rejected, so the tool cannot be pointed at the internet. Restart Jarvis after changing it.
- On the TV: **Settings → System → Advanced system settings → Control by mobile apps → Network access** must be Default or Permissive. When it is Limited or Disabled the TV answers 403 and Jarvis says where the setting is.
- Reserve the TV's address in your router. If it changes anyway, Jarvis finds the same TV again by its serial number (an SSDP search on your network) and asks you to update `roku_host`. `python -m jarvis.devices.roku --discover` lists the Rokus it can see and never presses a button.
- Actions: `key` (remote keys, with `repeat`), `launch` (an app or input by name, resolved against the apps the TV reports), `type` (text for on-screen keyboards), `status`, `play` and `search`. Power off needs no confirmation.
- `play` opens a YouTube or Netflix link's video or title in that app on the TV. Copy the link on the PC and say "play this on the TV". The link is read on the PC and only the video or title number goes to the TV. Jarvis then watches the TV's player for a few seconds and says whether playback started or is not confirmed (Netflix may stop at "Who's watching?"). Other services are not supported yet.
- `search` opens the TV's own search with results for the title ("search for Dune on the TV"); you pick the result with the remote, so nothing wrong is ever played.
- Fast phrases (English): "turn on/off the TV", "TV volume up/down", "mute the TV", "pause the TV", "TV home", "put on Netflix", "open Hulu on the TV", "search for Dune on the TV", "play this on the TV". They always say "TV"; without it the PC's volume and media tools answer.

Spec: `src/jarvis/devices/roku.spec.md`.

### Smart Home

`homeControl` controls lights, plugs, fans, blinds, thermostats, locks, alarms, sensors, scenes and home-made devices through your own **Home Assistant** and/or an **MQTT broker**. Off by default; set it up in **Settings → Connections → Smart home**, which tests each connection before saving. The step-by-step guide is [`SMART_HOME_SETUP.md`](SMART_HOME_SETUP.md).

| Setting | Default | What it does |
|---------|---------|--------------|
| `smarthome_enabled` | `false` | Turns the feature on. While off, nothing connects and the tool does not exist |
| `smarthome_ha_url` | `""` | Home Assistant's address, such as `http://192.168.1.50:8123` |
| `smarthome_ha_verify_tls` | `true` | Check an `https://` server's certificate. Turn off only for a self-signed certificate |
| `smarthome_mqtt_host` | `""` | MQTT broker address, for devices using Home Assistant MQTT discovery |
| `smarthome_mqtt_port` | `1883` | Broker port |
| `smarthome_mqtt_username` | `""` | Broker user name |
| `smarthome_mqtt_tls` | `false` | Encrypt the broker connection |
| `smarthome_mqtt_discovery_prefix` | `"homeassistant"` | Topic prefix devices announce themselves under |
| `smarthome_mqtt_hidden` | `[]` | MQTT device ids (`mqtt:<unique_id>`) Jarvis never lists or controls |
| `smarthome_confirm_devices` | `[]` | Device ids that always ask before any change |
| `<mode>_share_smarthome` | `false` | Offer the tool to this provider, sharing device names, rooms and states |

- The Home Assistant access token and MQTT password are stored in the system credential store (`smarthome.ha_token`, `smarthome.mqtt_password`), never in `config.json`.
- Addresses must be on your home network or this PC (loopback, `10.x`, `172.16` to `172.31`, `192.168.x`, link-local). A hostname such as `homeassistant.local` is accepted only if every address it resolves to is on that list. Redirects and proxies are never followed.
- From Home Assistant, only entities exposed to voice assistants (Settings → Voice assistants → Expose) are used. Media players stay with `tvControl` and `mediaControl`.
- When a device reaches Jarvis through both hubs, the Home Assistant copy is used.
- Always confirmed: unlock, disarm, opening a garage door, gate or door, scripts, buttons, thermostat settings outside 10 to 30 °C (50 to 86 °F) and any change to more than 10 devices.
- Fast phrases (English): "turn on/off {device}", "turn off the {room} lights", "set {device} to 40 percent", "dim {device}", "open/close {device}". Unknown or ambiguous names go to the model.
- `python -m jarvis.smarthome test` checks both connections; `python -m jarvis.smarthome devices` lists what Jarvis sees.

Spec: `src/jarvis/smarthome/smarthome.spec.md`.

### Apple Music

`playMusic` plays a song, album, artist or one of your own playlists in the Apple Music app for Windows (from the Microsoft Store): "play Bohemian Rhapsody", "put on some Taylor Swift", "play my Road Trip playlist". It is off by default: turn on **Allow Apple Music** in Settings → Connections → Apple Music (`apple_music_enabled`) and restart Jarvis.

```json
{ "apple_music_enabled": true, "apple_music_country": "GB" }
```

- To find a song, album or artist, the words you asked for are sent to Apple's public iTunes Search service (no account or key). That is the only thing sent, and only when this setting is on. Your own playlists are found in the Apple Music app and nothing is sent for them.
- `apple_music_country` is the two-letter country of your Apple Music store. Empty uses the Windows region.
- Jarvis opens the item in the app, presses its Play button through Windows accessibility (never the mouse or keyboard) and checks the Windows media controls to confirm what is playing. Pause, skip and "what's playing" work as for any player.
- You need to be signed in to Apple Music in the app. Songs you uploaded yourself and Apple's editorial playlists cannot be searched.

Spec: `src/jarvis/apple_music/apple_music.spec.md`.

### Autopilot

Autopilot is a mode you start, in which Jarvis works with the window in front of you. It is off by default: turn on **Allow Autopilot** in Settings → Computer control → Autopilot (`autopilot_enabled`) and restart Jarvis. It has two levels:

- **Guide** shows you where things are, step by step. Say "start autopilot", then ask "where do I add a page number?". It never clicks or types.
- **Control** does it for you. Say "take control", then "fill in this form with my name and save it". It clicks, types and opens apps, looks at the result, and tells you when it is done.

An amber frame in Guide or a coral-red one in Control shows that it is on. The bar at the top names who sees your screen. You can also use the hotkey or **Autopilot** in the tray. **End it** by saying "stop", pressing Esc twice, clicking Stop, or using the hotkey or tray. It also ends when idle, when Windows is locked and whenever you change reply mode or its model.

While the frame is visible, speak without saying Jarvis. The bar shows what Jarvis hears. With fast commands on in English, Guide can point to one exact label ("Show me Settings"). Control can click a uniquely named button, set a switch, or switch to an open app without waiting for a model decision. If the target is unclear, the selected model handles the request. All the usual safety checks apply.

Try "Move Chrome to the left and also move Notepad to the right" with one window of each open. If two readings agree through "and", the first move can start while you speak. "Move this tab left" can also start early before another clause when the selected Chrome tab itself has keyboard focus and real input is enabled. Focus inside the web page does not qualify. A correction can stop the next move. An earlier move stays in place even if the end of the sentence is lost. Clicks, typing, app switches and approvals wait for the full sentence.

**Anyone nearby can give routine instructions** when speaker verification is off. With verification enabled or possible speaker echo, Jarvis waits for the full recording and checks it. An action needing approval waits for the finished instruction. Wait for a voice question to finish, then say "yes" or "no" before it expires. You do not need the wake word. **Anyone nearby can answer when speaker verification is off.**

Whisper reads the audio locally. Live readings use an additional CPU copy of the configured model, so they need extra memory. A permitted cloud brain receives the redacted words as they arrive, along with the usual view of the window. Never leave Control on unattended.

If several buttons have the same name, try "the Edit button on the right in the Birch row". Jarvis can use the positions of controls and labels even with Screen Awareness off. Control waits for a loading window to settle and checks the result of an action. A visible switch can be verified immediately. A dialog, new message or longer sequence needs another decision and may take a little longer. If Windows cannot confirm whether an action went through, Jarvis ends the request. Check what happened before trying again.

#### Choosing the model

Autopilot has its own model, apart from the one that answers you. Changes save automatically. Use **Restart Jarvis** at the bottom of Settings when prompted and wait for **Listening**. Closing Settings leaves a pending restart for later.

Check **Model Used** before starting. If you use ChatGPT for replies, selecting **Custom API** still requires a separate API connection and a key for its address. Use the suggested model button to switch Autopilot, or set up the connection under **Assistant → Custom API** and select **Check again**. Cloud models also need **Let a Cloud Model See Your Screen**. Switching models grants no permissions.

| Setting | Default | What it does |
|---|---|---|
| `autopilot_brain` | `follow` | `follow` (whoever answers you), `local`, `codex`, `claude` or `api` |
| `autopilot_share_with_cloud` | `false` | Lets a model that is not on this PC see your screen. Codex, Claude and API need it |
| `autopilot_codex_model`, `autopilot_codex_effort` | `gpt-6.1-terra`, `low` | Codex model and effort |
| `autopilot_codex_fast` | `false` | Quicker steps that use more of your ChatGPT allowance |
| `autopilot_claude_model`, `autopilot_claude_effort` | `sonnet`, `low` | Claude model and effort |
| `autopilot_local_model` | empty | Local model. Empty uses the chat model |

The [Autopilot evaluation](AUTOPILOT_ROADMAP.md) reports results for Terra at low effort on the standard tier. The screen tasks are simulations. Small local models such as `qwen3.5:4b` can be useful in Guide and make mistakes in Control.

#### What it may do

| Setting | Default | What it does |
|---|---|---|
| `autopilot_input_enabled` | `false` | Lets Control use the real mouse and keyboard. With it off, Control can still switch and arrange windows, open apps and sites and use controls that support Windows UI Automation |
| `autopilot_ask_first` | `true` | Asks before Control sends, buys, deletes, installs or runs something. With `false` it does these at once, also when it misheard you or a page misled it. Password fields and administrator windows stay yours |
| `autopilot_resume_ms` | `1500` | How long Control waits after you last used the mouse or keyboard |
| `autopilot_excluded_apps` | `[]` | Applications it never reads, by process name, for example `["KeePassXC"]` |
| `autopilot_hotkey`, `autopilot_hotkey_level` | empty, `guide` | A key such as `ctrl+alt+g`, and whether it starts `guide` or `control` |
| `autopilot_idle_minutes` | `5` | Ends it after this long without a request or a new step |
| `autopilot_max_steps` | `25` | Looks and decisions per request |
| `autopilot_diagnostics` | `"auto"` | Keep Autopilot Logs. On for development builds and source runs, off for stable releases and tests. `true` or `false` overrides the default. Changing it ends the session |

Control pauses when you move the mouse or press a key. It tries Windows controls first and returns the pointer unless you move it. Try "put Chrome on the right half and Word on the left". Control reuses open apps unless you ask for a new window. Ordinary clicks, typing, dragging, navigation and websites need no approval, even when a button has no name. Supervise each action. It asks before sending or posting, buying or paying, deleting, running program files or using destructive shortcuts. Answer desktop chat questions in chat. Uninstalling, formatting a drive, bulk or system deletion, shutdown and restart require a desktop dialog. Protected windows, password fields and terminal input are refused.

With a local model everything stays on your PC. With another, the provider sees the front window. In Control it also sees open application names and redacted titles that share a word with your current instruction. Excluded applications stay out. Screen details stay out of the normal Logs window, diary and saved chats. With **Screen Awareness** off, Jarvis takes no pictures. Anyone can say "stop".

#### Autopilot logs

To find out why Jarvis asked for permission or stopped, go to **Settings → Computer control → Autopilot → Open folder**. Each logged session has one `.jsonl` file in `autopilot-logs` beside the Jarvis database. From a source checkout, `python -m jarvis.autopilot.diagnostics` prints the latest timeline.

**Keep Autopilot Logs** saves requests, including unfinished speech, app and window titles, chosen control names, decisions, safety checks, answers, timings and replies. These can contain personal details even after redaction. These files stay on this PC and are never included in issue reports or sent to a model. Jarvis omits screenshots, OCR text, password fields and excluded windows. It keeps only the host of a link and the length of text it types into a field.

When logging starts, Jarvis removes logs older than 14 days. It keeps up to 50 MB, removing the oldest first. Switching logging off leaves existing files in place. End Autopilot and choose **Delete logs** to remove them after confirmation.

### Gesture snapping

Gesture snapping moves and scrolls windows with your hand through the webcam. It is off by default: turn on **Allow Gesture Control** in Settings → Computer control → Gesture control (`gesture_snap_enabled`) and restart Jarvis. That only makes it available; the camera turns on when you say "start gesture control" (or "start gesture controls", "turn on gestures", "enable gesture snapping" and similar) and off when you say "stop gesture control" (or "turn off gestures" and similar).

Gestures are recognised by counting your raised fingers (index, middle, ring and little), with your palm towards the camera. A gesture must hold briefly (the debounce) to count.

- **Raise one finger** (your index) to aim the pointer. The pointer follows the middle of your palm, absolutely: a box around where you first raise your hand (the comfort box, half the camera's width by default) is your whole desktop, every monitor included, so raising your hand puts the pointer in the middle of the desktop and every edge is always within reach. To re-centre, take your hand out of view and raise it again. A gesture never clicks: say "click", "double click" or "right click" to click at the pointer, no wake word needed (only while gesture control is on, only at the PC, and only as the whole sentence, so "click the link" in a conversation never clicks).
- **Make a fist** (all four fingers down) to grab the window under the pointer. It comes to the front and follows your hand.
- **Raise a finger again** (or open your hand) to drop the window and snap it into the zone under the pointer. The zones are the FancyZones layouts you set up in Microsoft PowerToys (only while **Use FancyZones Layouts** is on in Settings → General → Windows control); on a monitor without zones the window stays where you drop it.
- **Raise two fingers** (index and middle) to scroll the window under the pointer, like a joystick: where your hand is when you raise them is neutral, holding it higher scrolls up and lower scrolls down, and further from neutral is faster. Back near neutral it stops. The pointer stays still while you scroll.
- **Open your hand flat** (all four fingers up) to pause the pointer; raising one finger brings it straight back to your hand. To leave a held window where it is without snapping, take your hand out of view.
- **Hold an open hand up for a second** to make Jarvis listen, as clicking the orb does. It never cuts off an answer Jarvis is giving, and opening your hand to snap a window never does this.
- **Pull two open hands apart** to zoom in on the window under the pointer, or **push them together** to zoom out (Ctrl and the mouse wheel). A fist never grabs a window while both hands are in view.
- **Cross your wrists** (hands fanned out in an X) for about half a second to turn gesture control off.

| Setting | Default | What it does |
|---|---|---|
| `gesture_snap_camera` | `0` | Webcam index |
| `gesture_snap_hand` | `any` | `any`, `right` or `left`: the hand that aims. `any` with two-hand gestures off follows one hand and is the lightest on the CPU |
| `gesture_snap_comfort_box` | `0.5` | Share of the camera's width that spans the whole desktop; smaller is more sensitive |
| `gesture_snap_finger_up` / `gesture_snap_finger_down` | `1.2` / `0.95` | Finger curl (wrist-to-tip distance over wrist-to-middle-joint distance) above which a finger counts as raised and below which it counts as lowered; in between it keeps its last state. Down is always kept below up |
| `gesture_snap_debounce_ms` | `100` | How long a gesture must hold to count |
| `gesture_snap_scroll_speed` | `15` | Wheel notches a second for each tenth of the camera's height your hand is held beyond neutral |
| `gesture_snap_smoothing` / `gesture_snap_speed_response` | `1.0` / `0.005` | Steadiness when still, and how fast smoothing gives way when you move quickly |
| `gesture_snap_talk` | `true` | Holding an open hand up for a second makes Jarvis listen (**Raise Hand to Talk**) |
| `gesture_snap_two_hands` | `true` | Two-hand zoom and crossed wrists to turn gesture control off (**Two-Hand Gestures**). Tracks two hands, which takes a little more processing; turn it off with `gesture_snap_hand` at `any` to follow one hand only |
| `gesture_snap_pointer_ring` | `true` | Show a glowing ring round the mouse pointer while gesture control is on (**Pointer Ring**); applies as soon as Settings are saved |

While no hand has been in view for a few seconds, Jarvis checks the camera only a few times a second to save power, and goes back to full speed the moment a hand appears.

To check the camera and tune the thresholds, `python -m jarvis.gestures --snap --preview` runs gesture snapping with a window showing what the camera sees, your hand's landmarks and the live finger curl values; with two hands in view the console also shows how far apart the wrists are and how each hand leans, to check crossed wrists. Hand tracking runs on this PC with MediaPipe; frames are never stored and nothing is sent anywhere. Cloud modes cannot turn the camera on. Spec: `src/jarvis/gestures/gestures.spec.md`.

### Safety and Confirmation Policy

Tool actions follow a centralised safety policy in `src/jarvis/tools/confirmation.py`:

- **`SAFE`**: Routine local actions execute immediately without prompting (opening apps, setting volume, querying system usage, listing windows/files).
- **`CONFIRM_VOICE`**: Normal destructive actions require spoken or typed confirmation ("yes"/"no"), such as deleting a user file, overwriting a file, or terminating a standard user process. Deleting a file additionally needs `file_delete_enabled` (Settings → Privacy → Screen and files → Allow File Deletion, off by default); while it is off a delete is refused outright, without a confirmation question.
- **`CONFIRM_DIALOG`**: High-risk operations (system shutdown/reboot, uninstalling software, killing critical system processes, bulk deletions, or actions targeting system directories) require explicit confirmation via a desktop dialog. Voice cannot authorise dialog actions.
- **`DENY`**: Prohibited operations (e.g. formatting a drive or wiping filesystem root) are rejected unconditionally.

Fast-command routing is strictly gated to `SAFE` routine actions and cannot bypass the safety policy.

### Adding a Deterministic Command Family

Fast commands are matched purely in `src/jarvis/fastpath/matcher.py` using locale phrase definitions in `src/jarvis/fastpath/phrases/<lang>.json` (e.g. `en.json`):

1. Define the command patterns and slots in `src/jarvis/fastpath/phrases/en.json` under your command family key.
2. In `src/jarvis/fastpath/matcher.py`, add the slot parser and validate the arguments to target a registered `SAFE` tool.
3. Provide the acknowledgment template or direct tool result formatting.
4. If the request contains extra tokens or ambiguous intent, return `None` to safely fall through to the LLM path.

### Running Developer Tests

Run the test suite using the project environment:

```powershell
# Core Windows tools, safety, fast routing, and settings
.\.mamba_env\python.exe -m pytest -o cache_dir=.tmp/pytest_cache tests/test_fastpath.py tests/test_fastpath_integration.py tests/test_fastpath_workspaces.py tests/test_action_safety.py tests/windows_control/ tests/test_windows_workspaces.py tests/test_windows_workspace_tool.py tests/test_config_windows_workspaces.py tests/test_llm_request_shape.py tests/test_settings_window.py

# Full custom regression test group
.\.mamba_env\python.exe -m pytest -o cache_dir=.tmp/pytest_cache tests/test_tools.py tests/test_action_safety.py tests/windows_control/ tests/test_fastpath.py tests/test_fastpath_integration.py tests/test_llm_request_shape.py tests/test_settings_window.py tests/test_intent_judge.py tests/test_dialogue_memory.py tests/test_windows_control.py tests/test_chat_submission.py tests/test_web_chat_window.py tests/test_desktop_app.py tests/test_planner.py tests/test_system_prompt.py tests/test_voice_listener.py
```

## Voice recognition and talking over Jarvis

Jarvis can learn your voice so that, after a wake, it ignores speech that is clearly someone else (a game, a video, another person) and lowers its own voice when you talk over it. Everything runs locally on the CPU.

1. Enrol once: `python scripts/enrol_voice.py` and read the six prompts aloud in a quiet room. The first run downloads a 26 MB speaker model (WeSpeaker ResNet34, CC-BY-4.0). To enrol from recordings instead: `python scripts/enrol_voice.py --wav a.wav b.wav c.wav`. `--status` shows whether a voice is enrolled and `--delete` removes it.
2. Turn it on in Settings → Voice → Voice recognition, **Speaker Verification**: `soft` ignores voices that are confidently someone else, `strict` responds to your voice only.

| Setting | Default | Meaning |
|---------|---------|---------|
| `speaker_verification` | `off` | `off`, `soft` or `strict` |
| `barge_in_enabled` | `true` | Lower Jarvis's voice when your enrolled voice is heard over it |
| `speaker_reject_threshold` | `0.25` | Soft mode: similarity below this is treated as another speaker |
| `speaker_accept_threshold` | `0.45` | Strict mode: similarity needed to count as you |
| `barge_in_verify_ms` | `300` | Speech scored before Jarvis is lowered |
| `speaker_barge_in_threshold` | `0.2` | Similarity, with Jarvis's own voice mixed in, that counts as you |

Your voiceprint is a file called `voiceprint.npz` next to `config.json`. It is never logged, never sent to a model or reply mode (including Codex), and can be deleted from Settings or with `--delete`. If the voiceprint or model is missing, Jarvis logs one warning and carries on as if verification were off. With `voice_debug` on, the log shows each verdict with its similarity score, which helps if you need to adjust the thresholds for your microphone.

Barge-in works best when you speak louder than Jarvis's voice reaches the microphone, for example with a headset microphone, or with the speakers angled away from the microphone. It lowers the voice first and then lets speech recognition decide: a request or stop ends the reply, anything else lets it carry on.

## Reacting to the sound of the wake word

Jarvis reacts as soon as it hears "Jarvis", while you are still talking: the orb lights up straight away instead of after your sentence has been transcribed. A small local model (openWakeWord, about 4 MB, downloaded once on first start) listens for the sound of the name on the CPU, using about 2% of one core and no GPU. It only changes how soon Jarvis shows it is listening: whether you were talking to Jarvis is still decided from what you said. A sound-alike word (from you, another person or the TV) lights the orb until that speech has been transcribed, then they settle back without Jarvis doing anything. Changes to these settings take effect after Jarvis restarts.

| Setting | Default | Meaning |
|---------|---------|---------|
| `wake_sound_enabled` | `true` | React to the sound of the wake word (Settings, Listening) |
| `wake_sound_threshold` | `0.5` | Lower reacts more readily but also to more sound-alike words |
| `wake_sound_model` | `hey_jarvis` | The built-in model (it hears "Jarvis" and "Hey Jarvis"), or the path to your own openWakeWord `.onnx` model |

The built-in model only knows "Jarvis", so with a different `wake_word` it stays off unless you point `wake_sound_model` at a model trained for your word. openWakeWord's pre-trained models are licensed for non-commercial use (CC BY-NC-SA 4.0). If the model cannot be downloaded, Jarvis prints one warning and wakes from the transcript as before.

## Dictation Mode

Hold a hotkey to record speech, release to paste the transcription into your editor, browser or other app. Transcription runs locally.

> Dictation is unavailable on macOS 26+ because of a pynput incompatibility. Linux requires X11; Wayland support is limited.

| Platform | Default hotkey |
|----------|---------------|
| **Windows** | Ctrl + Win |
| **macOS** | Ctrl + Option |
| **Linux** | Ctrl + Alt |

- 🔒 **100% offline**: your speech never leaves your machine (unlike cloud dictation services)
- 🧠 **Shared Whisper model**: uses the same speech recognition as voice input, no extra memory
- ⚡ **Local transcription**: no remote transcription service required
- 📋 **Universal paste**: works in any app that accepts `Ctrl+V` / `Cmd+V`
- 🔇 **Non-intrusive**: main voice listener pauses automatically during dictation
- ✋ **Hands-free mode**: double-tap the hotkey to keep recording without holding; press again or hit Escape to stop
- 🧹 **Filler word removal**: optional LLM-powered cleanup removes "um", "uh", "like", "you know" while preserving meaning
- 📖 **Custom dictionary**: define `"wrong -> right"` replacements for jargon, names, and technical terms
- 📜 **History window**: browse, copy, or delete past dictations from the system tray
- 🎛️ **Easy setup**: configure dictation during the setup wizard (**I'd rather choose every setting**) or anytime in Settings (hotkey dropdown, filler removal toggle, custom dictionary editor)

Customise the hotkey in Settings or `config.json`:
```json
{
  "dictation_hotkey": "ctrl+alt",
  "dictation_filler_removal": true,
  "dictation_custom_dictionary": [
    "jarvis -> Jarvis",
    "pytorch -> PyTorch"
  ]
}
```

> **Note:** macOS requires Accessibility permissions for the global hotkey. Linux requires X11 (limited Wayland support).

<details>
<summary><strong>Text-to-Speech</strong></summary>

Choose the engine and voice in **Settings → Voice**; **Preview** speaks a sample line with your unsaved choice. The voice is three plain keys per engine (engine, voice, speed), so other features can name a voice too.

| Key | Default | Meaning |
| :--- | :--- | :--- |
| `tts_engine` | `"piper"` | `piper`, `kokoro` or `chatterbox`. Never changed automatically for your hardware |
| `tts_piper_voice` | `"en_GB-alan-medium"` | One of the English voices in the pinned Piper catalogue (`src/jarvis/output/piper_voices.json`); downloads once (20 to 120 MB) and is checked against the catalogue's size and digest |
| `tts_piper_length_scale` | `0.65` | Piper speed: below 1.0 faster, above 1.0 slower |
| `tts_piper_model_path` | `null` | A Piper `.onnx` voice file of your own (with its `.onnx.json` beside it); wins over `tts_piper_voice` |
| `tts_kokoro_voice` | `"bm_george"` | A Kokoro English voice, such as `af_heart`, `bf_emma` or `bm_george` (`a` American, `b` British, `f` female, `m` male) |
| `tts_kokoro_speed` | `1.0` | Kokoro speed, 0.5 to 2.0 |
| `tts_kokoro_device` | `"gpu"` | `gpu` runs Kokoro on the graphics card (**Runs On** in Settings), falling back to the processor when it cannot be used; `cpu` always uses the processor |

**Piper (default)** is the lightest and fastest on any PC.

**Kokoro** (Kokoro-82M, Apache-2.0) sounds more natural. It runs on the ONNX Runtime Jarvis already uses, with no PyTorch. Its files (about 354 MB in `~/.local/share/jarvis/models/kokoro`) download only once you choose it, from pinned addresses with SHA-256 checks; until they are ready, or whenever Kokoro cannot load, Piper speaks and the log says why. It uses an NVIDIA graphics card when **Runs On** is Graphics card and the installed ONNX Runtime offers CUDA, otherwise the processor. For the graphics card, a source install replaces `onnxruntime` with `onnxruntime-gpu` 1.23 (CUDA 12) and adds `nvidia-cuda-runtime-cu12`, `nvidia-cufft-cu12` and `nvidia-curand-cu12` next to the CUDA libraries Whisper uses. On an RTX 50-series card this build fails on some sentences with cuDNN 9.27 (`CUDNN_BACKEND_API_FAILED`), ONNX Runtime moves the session to the processor, and it is no faster: there, keep the standard `onnxruntime`.

Measured on one PC (12-thread CPU, RTX 5070), time from a reply being ready to the first sound:

| Engine | First sound | Synthesis speed (lower is faster) | Extra memory | Disk |
| :--- | :--- | :--- | :--- | :--- |
| Piper, processor | 0.1 to 0.3 s | 0.04 × real time | about 260 MB | 63 MB per voice |
| Kokoro, processor | 0.3 to 1.2 s (longer first sentences take longer) | 0.3 × real time | about 610 MB | 354 MB |
| Kokoro, graphics card | 0.15 to 0.35 s | 0.08 × real time | about 1.3 GB, plus 0.5 to 0.8 GB of graphics memory | 354 MB |

**Chatterbox** - AI voice with emotion control (requires running from source):
```json
{ "tts_engine": "chatterbox" }
```

Voice cloning with Chatterbox (only clone your own voice, or someone's who has given consent) - add a 3-10 second .wav sample:
```json
{
  "tts_engine": "chatterbox",
  "tts_chatterbox_audio_prompt": "/path/to/voice.wav"
}
```

</details>

<details>
<summary><strong>Location Detection</strong></summary>

Jarvis can provide location-aware responses (weather, local time, etc.) using a local GeoLite2 database: no cloud geolocation services are used.

**IP detection chain** (in order of preference):
1. **Manual IP**: configure `location_ip_address` in settings
2. **UPnP**: queries your local router (no traffic leaves LAN)
3. **Socket heuristic**: determines which interface routes externally (no data sent)
4. **OpenDNS DNS query**: single `myip.opendns.com` lookup to `208.67.222.222` (only external query)

If your ISP uses carrier-grade NAT (CGNAT), Jarvis automatically resolves your true public IP via the same OpenDNS DNS query. This can be disabled:

```json
{
  "location_cgnat_resolve_public_ip": false
}
```

**Setup:** Register for a free [MaxMind GeoLite2](https://www.maxmind.com/en/geolite2/signup) account, download the City database (MMDB format), and save it to `~/.local/share/jarvis/geoip/GeoLite2-City.mmdb`. The setup wizard's **I'd rather choose every setting** route guides you through this when location detection fails.

</details>

<details>
<summary><strong>MCP Tool Integration</strong></summary>

Connect Jarvis to external tools via [MCP servers](https://github.com/topics/mcp-server):

```json
{
  "mcps": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": { "GITHUB_TOKEN": "your-token" }
    }
  }
}
```

**Popular integrations:**
- **Home Assistant** - Voice control for smart home
- **Google Workspace** - Gmail, Calendar, Drive, Docs
- **GitHub** - Issues, PRs, workflows
- **Notion** - Knowledge management
- **Slack/Discord** - Team communication
- **Databases** - MySQL, PostgreSQL, MongoDB
- **Composio** - 500+ apps in one integration

See [full MCP setup guide](#mcp-integrations) below.

</details>

## MCP Integrations

> **Session persistence:** each MCP server is launched once and its stdio session is kept open across tool calls. Stateful servers (e.g. browser automation, where the server owns a long-running Chrome process) work correctly. If you have a server you'd rather not keep resident, set `"idle_timeout_sec": 300` on its config entry and Jarvis will free it after that long without activity. If a server's tools legitimately run long (e.g. delegating a task to an external CLI agent), set `"timeout_sec": 600` to raise its 120-second default call timeout.

<details>
<summary><strong>Home Assistant</strong> - Smart home voice control</summary>

1. Add MCP Server integration in Home Assistant (Settings → Devices & services)
2. Expose entities you want to control (Settings → Voice assistants → Exposed entities)
3. Create Long-lived Access Token (Profile → Security → Create token)
4. Install proxy: `uv tool install git+https://github.com/sparfenyuk/mcp-proxy`
5. Add to config:
```json
{
  "mcps": {
    "home_assistant": {
      "command": "mcp-proxy",
      "args": ["http://localhost:8123/mcp_server/sse"],
      "env": { "API_ACCESS_TOKEN": "YOUR_TOKEN" }
    }
  }
}
```

"Jarvis, turn on the living room lights" / "set bedroom to 72°" / "run good night scene"

</details>

<details>
<summary><strong>Google Workspace</strong> - Gmail, Calendar, Drive, Docs, Sheets</summary>

```json
{
  "mcps": {
    "google_workspace": {
      "command": "npx",
      "args": ["-y", "google-workspace-mcp"],
      "env": {
        "GOOGLE_CLIENT_ID": "your-client-id",
        "GOOGLE_CLIENT_SECRET": "your-client-secret"
      }
    }
  }
}
```
Setup: [taylorwilsdon/google_workspace_mcp](https://github.com/taylorwilsdon/google_workspace_mcp)

</details>

<details>
<summary><strong>GitHub</strong> - Repos, issues, PRs, workflows</summary>

```json
{
  "mcps": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": { "GITHUB_TOKEN": "your-token" }
    }
  }
}
```

</details>

<details>
<summary><strong>Notion, Slack, Discord, Databases</strong></summary>

**Notion:**
```json
{ "mcps": { "notion": { "command": "npx", "args": ["-y", "@makenotion/mcp-server-notion"], "env": { "NOTION_API_KEY": "your-token" } } } }
```

**Slack:**
```json
{ "mcps": { "slack": { "command": "npx", "args": ["-y", "slack-mcp-server"], "env": { "SLACK_BOT_TOKEN": "xoxb-...", "SLACK_USER_TOKEN": "xoxp-..." } } } }
```

**Discord:**
```json
{ "mcps": { "discord": { "command": "npx", "args": ["-y", "discord-mcp-server"], "env": { "DISCORD_BOT_TOKEN": "your-token" } } } }
```

**Databases:** [bytebase/dbhub](https://github.com/bytebase/dbhub) (SQL), [mongodb-mcp-server](https://github.com/mongodb-js/mongodb-mcp-server) (MongoDB)

</details>

<details>
<summary><strong>Composio</strong> - 500+ apps in one integration</summary>

```json
{
  "mcps": {
    "composio": {
      "command": "npx",
      "args": ["-y", "@composiohq/rube"],
      "env": { "COMPOSIO_API_KEY": "your-key" }
    }
  }
}
```
Get API key at [composio.dev](https://composio.dev)

</details>

## Troubleshooting

**Warmup passes but intent detection times out?** Warmup checks model loading with a small request, not a full intent decision. Intent detection has its own `intent_judge_timeout_sec` (6 seconds by default), separate from chat. For a clear request starting with the wake name, Jarvis waits up to 350 ms for this check and can use the words you said if the model is slow or missing. Stop, playback, follow-ups and Autopilot keep the ordinary deadline.

**Model downloads look paused?** Open **Help > Logs** from the tray. The download card shows real transferred bytes, percentage, speed and estimated time remaining when available, without flooding the activity timeline. If updates pause, it shows how long it has been waiting. Whisper's first download can be large; loading and warming up are shown separately after its files are ready.

<details>
<summary><strong>Common issues</strong></summary>

**First startup takes a bit** - Initial model downloads can take several minutes, followed by loading and warmup. Watch the Logs window for transfer progress and readiness. Enable **Low Power Mode** in Settings to skip LLM startup warmup.

**Jarvis doesn't hear me** - Check microphone permissions and the selected input in Settings. Say "Jarvis" anywhere in your sentence.

**Linux says Listening but nothing is transcribed** - Open Logs and check for capture warnings. Missing callbacks mean the recording stream is not delivering blocks; silent samples mean blocks arrive but contain no usable signal. Check input mute and the recording source in PipeWire/PulseAudio (`pavucontrol` or `wpctl status`), and choose a microphone rather than an output monitor. Try the system default or the `pipewire` input where available. Enable `voice_debug` in Settings for periodic callback counts, signal peak, speech-frame counts and capture rate. These diagnostics do not save microphone audio. Native 44.1/48 kHz inputs are resampled for speech detection and transcription.

**Not sure what is running** - Choose **Help > Runtime Status** from the tray. It shows whether Jarvis is listening, whether Low Power Mode is active, whether Ollama is needed/running, which models are configured, and how many MCP servers are enabled.

**Responses are slow** - Try a smaller model and check available memory. See [hardware and model choices](../README.md#quick-install); requirements depend on model size, quantisation and context length.

**Mac gets warm while Jarvis is active** - Enable **Settings → General → Low Power Mode**. This keeps voice recognition ready while avoiding background LLM warmup and shortening Ollama's idle residency window.

**Mac is still warm after quitting** - If Jarvis starts Ollama for you, quitting Jarvis also stops that owned Ollama runtime. If Ollama was already running before Jarvis opened, Jarvis leaves it running so it does not interrupt your other local AI tools.

**Windows: App won't start** - Extract full zip first, check Windows Defender

**macOS: "App can't be opened"** - Right-click → Open, or System Settings → Privacy & Security → Allow

**Linux: No tray icon** - `sudo apt install libayatana-appindicator3-1`

**Jarvis keeps deflecting on questions it answered before** - small models can record their own past failures into the diary, which then primes future sessions to repeat them. New writes are scrubbed automatically; to clean historical entries, choose **History > Memory** from the tray, switch to the Diary tab, and click **Clean up deflection narration** in the sidebar Maintenance section. Only sentences that narrate the assistant's failures are removed; the rest of each entry stays.

</details>

## Routines

A routine is a named chain of things Jarvis can already do, run in one request: "movie mode" might switch the TV to its console input, set the PC volume to 30 % and open Apple Music. It works by voice or text, in every reply mode.

- **Create one by doing it once.** Do the steps, then say "save that as movie mode". Jarvis reads every step back and saves nothing until you say yes. To save only some of them, ask what it did recently (`routineControl recent` lists them by number) and name the ones you want, in the order to run them.
- **Run it** with "start movie mode", "run my movie mode routine" or, after the wake word, just "Jarvis, movie mode". These are recognised without a model when every step is a routine action. A routine with a step that needs confirmation (deleting a file, for example) asks once, naming that step, before anything runs; approving it allows that step for that one run only.
- **Change it** with "delete my movie mode routine" or "rename movie mode to cinema". Every change asks first, and a change is refused when the same request has just read a web page, a file, the screen or another app (ask again on its own).
- **Schedule it** with "run my morning briefing every weekday at 7". Jarvis reads the time and days back and changes nothing until you say yes; "stop running the morning briefing on its own" turns it off. Routines never run on their own unless you schedule them. A scheduled routine runs only if every step is a routine action: one with a step that needs confirmation is not run, and Jarvis tells you so instead of approving anything for you. If the computer was asleep or Jarvis was off at the time, the run is skipped rather than done late.
- **Make a briefing.** Ask for the weather, the time and the news, then say "save that as my morning briefing and read out the results" (the `report` setting below). A briefing reads out what its steps found instead of just saying they were done; on its schedule the local model puts the results into a few spoken sentences. It uses whatever tools its steps name.
- Steps run in order, each through the same safety checks as when you ask for it alone. A failed step is reported and the next one still runs. One routine runs at a time, for at most two minutes, and a stop (spoken, the chat Stop button or a click on the orb) ends it between steps.
- In a cloud mode a routine may use only the tools that mode offers, so a step such as switching the reply mode stops the routine before anything runs. Results sent to the model carry step labels and outcomes, never step arguments.
- Routines live in `config.json` under `routines` and can also be edited there. Each step names a tool and its arguments (at most 20 steps); `label` is optional and is what results and read-backs show. A routine that is not well formed is ignored and left untouched in the file. Changes made through Jarvis take effect at once; restart Jarvis after editing the file by hand.

```json
{
  "routines": {
    "movie mode": {
      "aliases": ["film night"],
      "steps": [
        {"tool": "tvControl", "args": {"action": "launch", "app": "HDMI 1"}, "label": "TV to the console"},
        {"tool": "systemVolume", "args": {"action": "set", "percent": 30}},
        {"tool": "appControl", "args": {"action": "open", "target": "Apple Music"}}
      ]
    },
    "morning briefing": {
      "report": "results",
      "schedule": {"time": "07:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
      "steps": [
        {"tool": "getTime", "args": {}},
        {"tool": "getWeather", "args": {}},
        {"tool": "webSearch", "args": {"search_query": "top news headlines today"}}
      ]
    }
  }
}
```

`schedule` takes a local 24-hour `time` and optional `days` (`mon` to `sun`; every day when left out); `"enabled": false` keeps the time but stops it running on its own. `report` is `results` for a briefing and `actions` (the default) otherwise.

Spec: `src/jarvis/routines/routines.spec.md`; scheduling: `src/jarvis/scheduler/scheduler.spec.md`.

## Timers, alarms and reminders

No setup needed. Say "set a 10 minute pasta timer", "how long left on the pasta timer", "cancel the pasta timer", "remind me at 2:30 to call the dentist", "remind me tomorrow at 9 to email Sam", "wake me at 7" or "what are my reminders". Several timers can run at once. When one is due Jarvis says so out loud (a stop cuts it off like any reply) and shows it in the chat.

- Timer phrasings are recognised without a model; times of day go through the model, which works out the exact time.
- Alarms and reminders are kept in the local Jarvis database, so they survive a restart. Anything that came due while Jarvis was off is announced once, as missed, when it starts again.
- In local mode nothing leaves the computer. In a cloud mode the model can set and read timers and reminders while that mode's *Timers, Reminders, Lists and Notes* switch is on (`codex_share_lists_reminders`, `claude_share_lists_reminders`, on by default); reminders it reads are sent to the active provider. Timer phrasings work in every mode.

Spec: `src/jarvis/scheduler/scheduler.spec.md`.

## Local extensions

Your own code can extend Jarvis from `extensions/<name>/` without changing Jarvis's files (see [extensions/README.md](../extensions/README.md)). Nothing loads until you name it:

```json
{ "extensions_enabled": ["my_extension"], "extensions_dir": "" }
```

- `extensions_enabled` lists the folders to load, in order. `extensions_dir` is the folder holding them; empty means `extensions/` in the Jarvis checkout.
- Start-up prints `🧩 Extensions: ...` for those that loaded. One that fails prints a single `🧩 Extension <name> not loaded: <reason>` line and Jarvis carries on without it.
- An extension's settings are ordinary `config.json` keys, shown on its own page at the end of **Settings** while it is enabled. Restart Jarvis after changing them.
- Its tools go through the same safety checks and confirmations as built-in tools, and are offered to cloud modes like built-in tools (except ones it marks as personal data, which follow the long-term memory sharing switch).

Spec: `src/jarvis/extensions/extensions.spec.md`.

## Fast local commands

`fast_commands_enabled` (default `true`) lets confident English time/date and
Windows app, window, volume, media, system-usage and common-folder commands run
without a model round trip. Voice also skips the intent judge and collection
wait. Ambiguous and compound requests keep the conversational path.

`fast_commands_locales` defaults to `["en"]`; English is the supplied phrase
table. Other detected languages fall through. Set `fast_commands_enabled` to
`false` to use conversational routing for every request. These keys can be set
in `config.json` without changing model settings.

## Personality

How Jarvis talks, in every reply mode (local, Codex, Claude and API). Pick it in **Settings → General → Personality** or switch at any time by voice or text; a switch applies to the next reply with no restart and is written back to `personality`.

| `personality` | Sounds like | Say |
| :--- | :--- | :--- |
| `butler` (default) | A composed British butler with one dry aside on casual topics | "switch to butler mode", "be the butler" |
| `plain` | The shortest useful answer, no wit or small talk | "switch to plain mode", "be plain" |
| `friendly` | Warm, casual and encouraging | "switch to friendly mode", "be friendly" |
| `custom` | Your own description in `personality_custom_text` (up to 1,500 characters) | "use my custom personality" |

```json
{
  "personality": "custom",
  "personality_custom_text": "A calm, encouraging coach who keeps it short."
}
```

A personality changes only the voice. The rules underneath (never mean or sycophantic, honest about what tools did, memory, confirmations and safety checks) are the same whichever you pick, and a custom description cannot remove them. Custom with no text is the Butler. Fast commands ("set volume to 30%") reply with the same short sentence whatever the personality.

**Paired voice (optional).** A personality can bring its own voice settings: `personality_voices` maps a personality to any `tts_*` settings, used instead of your normal voice settings when Jarvis starts with that personality. Leave it out and nothing changes. After a voice switch to a personality with a paired voice, the voice changes at the next restart.

```json
{
  "personality_voices": {
    "friendly": {"tts_engine": "kokoro", "tts_kokoro_voice": "af_heart", "tts_kokoro_speed": 1.1}
  }
}
```

## Reply modes

Jarvis answers with the local model unless you allow a cloud mode. `codex_enabled` and `claude_enabled` (both `false`) allow ChatGPT through Codex and Claude through Claude Code. `api_enabled` (also `false`) allows one separately billed model API. `reply_mode` (`local`, `codex`, `claude` or `api`) is the mode Jarvis starts in, and a cloud mode that is not allowed starts as local.

```json
{
  "claude_enabled": true,
  "reply_mode": "claude",
  "claude_model": "haiku",
  "claude_effort": "low"
}
```

**Settings → General → Speak Replies Early** (`speak_replies_early`, default `true`) lets Jarvis speak sentences at the PC while the local model, Codex or Claude writes. If the provider changes what you already heard or fails to finish, Jarvis says it lost the rest. Turn this off to wait for the complete answer. API mode always waits. This setting never sends a request earlier or enables a cloud mode.

**Settings → General → Send Voice Requests Early** (`early_cloud_requests`, default `false`) allows Codex, Claude or your chosen API to start answering a request beginning with the wake word while Jarvis checks it. If you say Stop, keep talking or Jarvis revises the wording, the first version may already have reached the provider and used your allowance or cost money. A revised request may be billed again. Tools, confirmations and replies wait for the final request.

With this setting off, in local mode or when the API uses the same host and port as the intent judge, voice judgement leaves chat and phone requests free to run. An early cloud request can keep them busy until it finishes or is cancelled.

Switch at runtime by saying "use Claude", "use ChatGPT", "use API mode" or "go local", or from the tray's **Reply Mode** menu; the choice is written back to `reply_mode`. Each mode has its own sharing switches and bounds (`codex_*`, `claude_*`, `api_*`: recent conversation, Jarvis's records of what it acted on (`_share_desktop_referents`), the window you're looking at (`_share_foreground_window`, never sent for phone requests), personal-data tools (`_share_long_term_memory`, off by default), local edit previews (`_share_selected_text`, off by default), timers, reminders, lists and notes (`_share_lists_reminders`, on by default), deadline, queue and tool calls), in **Settings → Privacy** and **Assistant**. Each CLI provider picks the mode's model (`codex_model`, `claude_model`) and effort from a dropdown; a model ID set by hand in `config.json` is shown there and kept. See the README for what each mode sends and how it signs in.

**Diary, Remembered Facts and Meal Log** is off by default in each mode. In **Settings → Privacy**, `codex_share_long_term_memory` allows OpenAI through Codex and `claude_share_long_term_memory` allows Anthropic through Claude Code. In the Custom API column, `api_share_long_term_memory` allows your configured API provider. Each switch takes effect from the next request.

When enabled, the selected provider can search diary summaries and remembered facts and use the meal log tools to log, fetch or delete meals under the usual safety rules. It receives the results of the tools it calls. Each memory search sends up to three dated diary excerpts and two fact lines with their group's last update date, redacted and clipped to 480 characters each. Jarvis picks a passage near the match and marks omissions. A configured embedding model on this PC can compare the query with the diary and choose a passage for meaning-only matches. Without it, Jarvis searches by words and gives rarer terms more weight. Neither vectors nor the database are uploaded. Recent conversation sharing is separate. A question and reply that used memory can be shared again only while both permissions allow it. Your corrections can enter the diary. Jarvis leaves out its own recap to avoid reinforcing old facts. A turn involving another private source such as email still stays out of the diary. Paired phones and web chat follow these settings. Shared speakers have no access.

With a configured embedding model on this PC, Jarvis restores missing or incompatible diary embeddings in batches of four while idle. This runs in local mode or when the current provider has memory permission. Interrupted work resumes automatically. If a search finds the model cold, Jarvis can load it when idle for the next search. This uses the provider’s normal model residency setting and needs no extra model. Turning sharing off stops cloud-mode warm-up and repair. Models already in use can stay loaded until the provider releases them.

### API replies

In **Settings → Assistant → Custom API**, set `api_enabled` and enter `api_display_name`, `api_base_url` (for example `https://example.org/v1`), `api_model` and the key. The provider must support streaming Chat Completions and tools. Jarvis adds `/chat/completions`, verifies HTTPS certificates, allows HTTP only on loopback and refuses credentials in the address, queries, fragments and redirects. Choose **Store key** or **Remove** to change the key in the system credential store. Never put the key in JSON. A different address requires a matching key.

By default in `api` mode only accepted requests, allowed context, explicit attachments and tool results go to that provider, billed separately from a ChatGPT or Claude plan. The `llm_provider` setting still controls the general model backend, including background calls. A direct API reply does not change it.

- **Reasoning Effort** (`api_reasoning_effort`) defaults to an empty string. **Provider default** leaves the field out. **None** explicitly sends `none`. The other choices send `minimal`, `low`, `medium` or `high`. A lower setting can speed up replies if your provider and model support it.
- `api_share_recent_dialogue` defaults to true with `api_recent_dialogue_messages` set to 6. `api_share_desktop_referents`, `api_share_foreground_window` and `api_share_lists_reminders` default to true. Phone requests never include the foreground window.
- `api_share_long_term_memory` defaults to false. The five additional sources below are off by default for each provider. Replace `<mode>` with `codex`, `claude` or `api`. At upgrade a shared grant carries over only to providers you already allowed. Enabling another provider later leaves those sources off.
- `api_timeout_sec` defaults to 90 seconds, `api_queue_limit` to 1 waiting request and `api_max_tool_calls` to 8. Stop closes the stream. The log viewer shows reported token counts without prices.

## Activity log

An opt-in record of the foreground application, a redacted window title and idle time, so you can ask "what was I working on yesterday afternoon?" or "what was that file I had open?". It is off by default and stays in the Jarvis database. Nothing is recorded, hooked or stored until you turn it on; restart Jarvis afterwards.

```json
{
  "activity_log_enabled": true,
  "activity_log_retention_days": 30,
  "activity_log_idle_after_sec": 300,
  "activity_log_excluded_processes": ["1Password", "Bitwarden", "KeePass", "Notepad"],
  "codex_share_activity_log": false,
  "claude_share_activity_log": false,
  "api_share_activity_log": false
}
```

- `activity_log_excluded_processes` and `activity_log_private_title_markers` replace the built-in lists (password managers; Incognito, InPrivate and Private Browsing in many languages). An excluded application is not recorded at all, not even that it was used, and files of a type it opens by default are not recalled.
- `activity_log_paused` is set by the tray's **Pause Activity Log**.
- Files are read from Windows' own recent items only when you ask, and only those opened while the log was recording: not before you turned it on, while paused, with an excluded window in front, or before you deleted the history. Windows' list itself is never changed. Turn on **Show recently opened items** in Windows' Start settings.
- `<mode>_share_activity_log` (default `false`) decides whether this provider is offered the `activityLog` tool. The local model always has it while the log is on.
- Delete the history under **Settings > Privacy > Activity log** (**Delete Activity History…**). Sessions older than `activity_log_retention_days` are pruned once a day.

Details: [`src/jarvis/memory/activity_log.spec.md`](../src/jarvis/memory/activity_log.spec.md).

## Document search

An opt-in local index of your own documents, so you can ask "what did my lease say about pets?". It is off by default; nothing is read or stored until you turn it on and restart Jarvis.

```json
{
  "document_search_enabled": true,
  "document_search_folders": ["Documents", "Desktop/University"],
  "codex_share_document_search": false,
  "claude_share_document_search": false,
  "api_share_document_search": false,
  "document_search_max_file_mb": 20,
  "document_search_rescan_minutes": 60
}
```

- `document_search_folders` (default `["Documents"]`) takes the same folder names and paths as the file tools: `Documents`, `Desktop`, `Downloads`, a subfolder such as `Documents/Taxes`, `~/notes`, or a full path. Folders outside your home folder are skipped.
- `.txt`, `.md`, `.pdf` and `.docx` files are indexed. Hidden and system folders, `node_modules`, Office lock files, OneDrive online-only files and files over `document_search_max_file_mb` are skipped.
- Indexing uses `embedding_model` (normally `nomic-embed-text` through Ollama), runs in the background only while Jarvis is idle, and checks for new or changed files every `document_search_rescan_minutes`. Changing the embedding model rebuilds the index.
- `<mode>_share_document_search` (default `false`) decides whether this provider is offered the `documentSearch` tool. The local model always has it while document search is on.
- Rebuild or delete the index under **Settings > Privacy > Document search** (**Rebuild Document Index…**, **Delete Document Index…**). To check indexing on a test folder: `PYTHONPATH=src python -m jarvis.documents index --folder <folder> --db <file>`, then `search <words>` or `status` with the same `--db`.

Details: [`src/jarvis/documents/documents.spec.md`](../src/jarvis/documents/documents.spec.md).

## Calendar and email

Read-only access to your calendars ("what's on today?", "when is my next meeting?") and inbox ("any new emails?", "anything from Sam?", "read me the latest email from my professor"). Both are off by default. Jarvis never sends, replies, deletes, accepts or marks anything as read.

Add accounts in **Settings → Connections → Calendar and email**, then restart Jarvis when the notice appears:

- **Sign in with Microsoft**: Outlook.com, Hotmail, Live and Microsoft 365 work or school accounts. One sign-in connects the calendar and the inbox (untick either). Your browser opens Microsoft's own sign-in page.
- **Sign in with Google**: Google Calendar (every calendar you show there). Gmail is added separately with an app password.
- **Add Gmail...**: your address and an app password, with a button that opens the App passwords page.
- **Other email (IMAP)...**, **Paste a calendar link...** (any private `.ics` or `webcal://` address), and **Use Outlook on this PC** when classic Outlook is installed.

Each option tests the connection before saving, stores the secret (sign-in, password or link) in the system credential store (never in `config.json`) and turns the feature on. **Test** and **Remove** manage what you added. The same is available from a terminal: `python -m jarvis.agenda setup | list | test [name] | remove <name>` and `python -m jarvis.mail setup | list | test [name] | remove <name>`. What ends up in `config.json` holds no secrets:

```json
{
  "calendar_enabled": true,
  "calendar_sources": [
    {"name": "Microsoft", "type": "microsoft", "login": "microsoft-1a2b3c4d", "user": "you@outlook.com"},
    {"name": "Uni timetable", "type": "ics"},
    {"name": "Outlook", "type": "outlook"}
  ],
  "calendar_cache_minutes": 15,
  "codex_share_calendar": false,
  "claude_share_calendar": false,
  "api_share_calendar": false,
  "email_enabled": true,
  "email_accounts": [
    {"name": "Gmail", "type": "imap", "host": "imap.gmail.com", "port": 993, "username": "you@gmail.com"},
    {"name": "Microsoft", "type": "graph", "login": "microsoft-1a2b3c4d", "user": "you@outlook.com"}
  ],
  "codex_share_email": false,
  "claude_share_email": false,
  "api_share_email": false
}
```

| Account | What you need |
|---------|---------------|
| Microsoft calendar and mail (`microsoft`, `graph`) | **Sign in with Microsoft**. Jarvis asks only to read your calendar and mail and your basic profile |
| Google Calendar (`google`) | **Sign in with Google**. Jarvis asks only to read your calendars |
| A calendar link (`ics`) | Google Calendar on the web > Settings > your calendar > Integrate calendar > **Secret address in iCal format**; Outlook on the web > Settings > Calendar > Shared calendars > **Publish a calendar** > the ICS link; or any other `.ics` address |
| Classic Outlook (`outlook`) | Classic Outlook installed and signed in on this PC. The new Outlook app has no interface Jarvis can read |
| Gmail (`imap`) | 2-Step Verification on, then an **app password** from myaccount.google.com/apppasswords |
| Other IMAP (`imap`) | Server, port (993) and password |

The sign-in buttons appear only when an OAuth app is registered for that provider; the standard build has none, so they are hidden. To use your own app registration, set `microsoft_oauth_client_id`, or `google_oauth_client_id` and `google_oauth_client_secret`, in `config.json` (how to register one: [OAUTH_SETUP.md](OAUTH_SETUP.md)). A sign-in that was revoked or has expired makes Jarvis say to sign in again; click the same button again. You can also withdraw access at account.microsoft.com or myaccount.google.com/permissions.

- `calendar_cache_minutes` (default 15) is how long a calendar read from a link is reused. When offline, the last copy answers and Jarvis says when it was saved. Microsoft and Google calendars are read live and need the network.
- `<mode>_share_calendar` and `<mode>_share_email` (default `false`) decide whether this provider is offered the `calendar` and `email` tools. The local model always has them while they are on. Replies that quote either are kept out of the diary and the log.
- Email listings carry sender, subject, time and a short preview; a whole message is read only when asked. Message and event text is fenced as untrusted data.
- A routine can list `{"tool": "calendar", "args": {}}` for today's agenda.

Details: [`src/jarvis/accounts/accounts.spec.md`](../src/jarvis/accounts/accounts.spec.md), [`src/jarvis/agenda/agenda.spec.md`](../src/jarvis/agenda/agenda.spec.md), [`src/jarvis/mail/mail.spec.md`](../src/jarvis/mail/mail.spec.md).

## Phone access

An opt-in web app the daemon serves to paired phones: the web chat's conversation and projects in a phone chat layout, quick actions, desktop confirmations and, over HTTPS, voice (one request from the microphone button, or a full-screen voice mode with the orb). It is off by default; restart Jarvis after turning it on.

```json
{
  "remote_access_enabled": true,
  "remote_access_host": "0.0.0.0",
  "remote_access_port": 8765,
  "remote_access_allow_confirm": true,
  "remote_access_quick_actions": ["Pause the music", "Next song", "Volume up", "Volume down"],
  "remote_access_tls_cert": "",
  "remote_access_tls_key": "",
  "remote_access_tls_host": ""
}
```

- `remote_access_host` is the address to listen on. `0.0.0.0` listens on every network; only loopback, private home ranges, link-local, the VPN shared range (`100.64.0.0/10`, used by Tailscale) and IPv6 unique-local addresses are ever answered. Set this PC's Tailscale address to answer on the VPN only.
- `remote_access_port` must be from 1024 to 65535. If it is taken, Jarvis prints a warning and runs without phone access.
- `remote_access_allow_confirm` lets a paired phone approve or deny the desktop confirmation dialog.
- `remote_access_quick_actions` are sent as typed requests; an empty list hides the buttons.
- `remote_access_tls_cert`, `remote_access_tls_key` and `remote_access_tls_host` turn the same port into HTTPS (needed for the phone's microphone). Leave them to a command, which saves the certificate next to `config.json` and fills the three keys in: `python -m jarvis.remote cert --local` makes one on this PC for phones on your home network (no account; the phone installs this PC's certificate once from a page the command opens, and `--share` opens that page again for another phone), and `python -m jarvis.remote cert` gets one from your local Tailscale (works away from home too). A certificate or key that cannot be loaded stops phone access from starting (it never falls back to plain HTTP); renewing the files needs no restart.
- Voice from the phone uses the local Whisper model of dictation (so `dictation_enabled` must be on) and the voice you chose in Settings (`tts_engine`); nothing is sent to any service.
- Pair phones from the tray (**Phone Access…**) or with `python -m jarvis.remote pair`. Paired phones are kept in `remote_devices.json` next to the database, as hashed keys.

Details: [`src/jarvis/remote/remote.spec.md`](../src/jarvis/remote/remote.spec.md).

## Home Assistant voice

Lets a paired Home Assistant use Jarvis to listen, answer and speak for its voice satellites, such as an Echo. Off by default; restart Jarvis after changing it. Setup: [HOME_ASSISTANT_VOICE_SETUP.md](HOME_ASSISTANT_VOICE_SETUP.md).

```json
{
  "voice_link_enabled": true,
  "voice_link_host": "0.0.0.0",
  "voice_link_port": 8771,
  "voice_link_voice": "kokoro:bm_george",
  "voice_link_location": "Leeds, UK"
}
```

- `voice_link_host` is the address to listen on; only private and VPN addresses are ever answered. Set this PC's Tailscale address to answer on Tailscale only.
- `voice_link_port` must be from 1024 to 65535.
- `voice_link_voice` is `kokoro:<voice>` or `piper:<voice>`, for example `kokoro:af_heart`, `kokoro:bm_george` or `piper:en_GB-alan-medium`. Blank follows the PC's voice when that is Kokoro or Piper, and its Piper voice otherwise. Only voices already on this PC speak.
- `voice_link_location` is the town the speaker is in. Blank, it asks which town when asked for the weather.
- `dictation_enabled` must be on, because speech is transcribed by the dictation model.
- Anyone near the speaker can use it, so it can only chat, search the web, tell the time and weather, calculate and control lights. Lights in the cloud reply modes also need `<mode>_share_smarthome`.
- Pair with `python -m jarvis.voice_link pair`; `devices` and `revoke <id>` manage what is paired. Paired devices are kept in `voice_link_devices.json` next to the database, as hashed keys.

Details: [`src/jarvis/voice_link/voice_link.spec.md`](../src/jarvis/voice_link/voice_link.spec.md).

## Web chat

The daemon serves **Open Chat** on this computer only. Projects, reply modes and models are available in the chat. Finish setup and start listening to connect. Changing the preferred port under **General** takes effect when Jarvis restarts.

```json
{
  "web_chat_port": 8766
}
```

- `web_chat_port` must be from 1024 to 65535 and differ from `remote_access_port`. If it is taken, the operating system chooses a free loopback port for this run.
- Chats, projects and messages (redacted text) live in the Jarvis database file, in the tables `chat_projects`, `chats`, `chat_messages` and `chat_state`. Delete one chat from its menu in the chat.
- The reply mode dropdown lists Local and the cloud modes allowed by `codex_enabled`, `claude_enabled` and `api_enabled`. The model menu lists local models or the active provider’s models. API uses its configured model only. Choosing a local model saves `ollama_chat_model`; choosing a reply mode saves `reply_mode`, as the tray does. While Claude or Codex is active the model menu lists the models that runtime reports for your account, and an effort menu lists the levels the chosen model offers. Choosing one saves `claude_model` and `claude_effort`, or `codex_model` and `codex_reasoning_effort`, and applies from the next request (voice too). The same keys are in Settings; a value the runtime does not offer is refused, never substituted.
- Open **Chat settings** in the sidebar to choose Light, Dark or Match system for all desktop windows and see keyboard shortcuts.
- **Voice joins this chat** saves desktop voice exchanges in the open chat by default. The choice is stored per chat. Turning it off leaves future desktop speech out of that chat's saved history. Live dialogue memory, diary, cloud sharing settings and phone messages are unaffected.

Details: [`src/jarvis/webchat/webchat.spec.md`](../src/jarvis/webchat/webchat.spec.md).

## Model context and timeouts

`llm_num_ctx` sets a stable Ollama context window for all inference requests,
including startup probes. Its default is 8192. Increase it if your model needs
more room for long conversations or tool results, allowing for extra memory use.

`llm_keep_alive` sets how long Ollama keeps a model loaded after each request
(**Settings → Advanced → Keep Model Loaded For**). Use a duration with a unit
such as `"30m"` (the default) or `"2h"`, or whole seconds: `-1` keeps models
loaded until Ollama stops, `0` unloads them straight away. Longer residency
avoids a reload delay on the next request and holds GPU memory meanwhile.
Low Power Mode overrides it with 1 minute.

| Setting | Default | Applies to |
|---------|---------|------------|
| `llm_routing_timeout_sec` | 8 s | Tool routing, memory search extraction, tool search and inference warmup |
| `llm_chat_timeout_sec` | 45 s | Chat generation |
| `llm_tools_timeout_sec` | 300 s | Actual tool execution, independently of routing |

Explicit overrides are honoured. For existing configurations with an explicit
`llm_tools_timeout_sec` and no routing setting, the routing budget inherits that
value. Set `llm_routing_timeout_sec` separately to choose a shorter routing limit.
Intent judgement, planning and digest passes have their own timeout settings.
