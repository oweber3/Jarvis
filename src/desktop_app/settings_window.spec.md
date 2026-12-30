# Settings window

Settings is a metadata-driven Qt dialogue. The sidebar, search, pages, controls, notices and dialogues use the shared application appearance. Each page scrolls independently at the minimum size and with enlarged text. All controls are keyboard accessible. Controls have a name, description and visible focus. A switch is a check box with its own painting, so assistive technology can read and change its state.

## Navigation

The built-in pages, in order, are

1. **General** has Appearance first (Dark by default, Light or Match system), Open Logs at Start-up (off by default), Ready Sound (on by default), updates, power use, orb colour, size and Always on Top, wake effect and the advanced web chat port. Ready Sound (`ready_sound_enabled`) applies without a restart and controls only the chime when listening starts. Orb controls follow the right-click menu immediately. Size and Always on Top use the orb window's own local placement file.
2. **Assistant** has Who answers, local model choices, provider settings, personality and early cloud requests.
3. **Voice** has microphone, wake word, follow-up, speaking (including early speech), voice recognition and enrolment, interruption and dictation.
4. **Privacy** has the provider table, memory, activity log, documents and location.
5. **Connections** has calendar and email, smart home, TV, Apple Music, web search, phone and speaker access and MCP servers.
6. **Computer control** has quick commands, application and window controls, screen awareness, file deletion, Autopilot and gestures.
7. **Advanced** has speech recognition tuning, model servers and embeddings, time limits, echo and reset.

An enabled local extension can register pages after these via the extension API. Its first declaration of a key wins unless built in. Registration sees the whole configuration. A broken extension is skipped. A disabled extension's settings stay in the file.

`FIELD_METADATA` maps each key to one page and named section. Controls follow their parent choices. The page omits features unavailable on the current platform and preserves their values. More options expands secondary controls in a topic. Short hints explain purpose and consequences, including what leaves the computer. Learn more reveals the full explanation.

Find focuses search. Search includes names, descriptions, section names, key words, aliases, optional controls and actions. Select a result with the keyboard or pointer to open its page, expand the section, scroll and focus the control. Showing a hidden option never enables its feature. Search can select a provider for inspection without authorising it.

## Providers and sharing

Who answers selects a provider for configuration. Only its settings appear. Local is available offline. A cloud provider's Allow switch names the recipient, data sent and account or usage cost. Use requires permission and is a separate decision. Revoking the active provider returns to Local. A custom API key is bound to the exact validated server address. Changing the address clears typed key text and requires a key for that address. Reported models from the installed clients populate the lists. An unlisted saved model is displayed and preserved.

Privacy shows one column each for ChatGPT (OpenAI), Claude (Anthropic) and the custom API provider. Each switch and message limit names the destination for screen readers. Increasing what a provider can receive needs confirmation. Reducing access takes effect without confirmation. Calendar, email, document search, activity log and smart home are off for a newly allowed provider. Each also needs its source enabled. On Windows the Edit selected text row is also off by default for each provider. It allows requesting a local preview by voice. Neither version is sent through this tool. The bridge specification covers migration and enforcement.

Deletion of activity history and deletion or rebuilding of the document index are available from Privacy. All three require confirmation with No selected. Rebuild needs document search enabled. Bundled and subprocess daemons receive the request through their normal interfaces. When stopped, the operation uses local storage and rebuilding waits for the next start. No other fields are written by these actions.

## Edits

Each switch, choice, number and list change saves its own value. Line edits save on Return or focus loss. Text boxes save on focus loss. Validation includes required values, connection addresses, country codes and the custom personality length. An error beside the field leaves the saved value intact. There is no form-wide Save or Cancel.

The desktop and daemon use a common interprocess lock and atomic replacement. Writes merge only edited keys into the latest readable file and remove values equal to defaults. Unknown keys and hidden settings survive. Empty choices such as Model default are distinct from a missing property. An editor cannot replace a concurrently changed value or activate a provider whose permission has been withdrawn. A visible window follows external changes without disturbing an edit in progress.

A UTF-8 byte order mark is accepted. Only a missing file starts empty. If the file cannot be read as a JSON object, saving fails visibly and leaves its bytes intact. At runtime a malformed number uses the setting's default and warns with its name only.

On Windows a reader can briefly prevent atomic replacement. Retry the same swap up to three times over 35 ms for access denied or a sharing violation. A persistent error leaves the previous settings intact and appears beside the field.

Appearance applies immediately. Keep a footer in the available work area, outside the scrolling pages. It explains automatic saving and whether a restart is needed. Reverting the last pending change clears the restart request. Closing Settings keeps the saved edits and does not restart Jarvis. Offer Start Jarvis when stopped, and Restart Jarvis for a pending change or an unavailable listener. Show progress in place, disable repeated requests during a restart and report the listener's actual result.

Under Autopilot's Model Used, check the saved selection, provider permission, screen sharing and Custom API configuration, including the address-bound key. Whoever answers me follows the saved reply mode even while the user inspects another provider. Check Codex and Claude sign-in off the GUI thread. Allow a recheck without opening a session or sending a model request. Distinguish a configured connection from a tested one. Where possible, offer one click to switch Autopilot to the permitted reply provider or local model. Never change permissions or the reply mode for this.

Under Computer control, **Keep Autopilot Logs** shows the effective `autopilot_diagnostics` value. The switch saves an explicit boolean immediately. Reset restores the build default. Explain what is recorded, that it stays on this PC, that changing the switch ends the session, and the 14-day and 50 MB limits. **Open folder** and **Delete logs** remain available with Autopilot off. Deletion asks first with No selected, touches only Autopilot session files and reports failures in place.

Reset to defaults requires confirmation. It resets the displayed configuration and clears MCP servers, retaining unknown and platform-hidden settings, connected accounts, stored credentials, files and history.

## Special controls

With Speech Detection on, Speech Detector offers Automatic (default, included
offline Silero), WebRTC and Silero (verified download on first use). Explicit
choices persist. A change takes effect on restart.

- Microphones include the system default and available input devices, enumerated off the GUI thread. An unavailable saved device stays visible as unavailable, does not erase the user's preference, and allows switching back to System Default. Choice, number, optional number, switch, string, multiline text and list controls keep the types in configuration.
- The voice preview follows the chosen engine, local voice and speed. It reports download and hardware information and when Piper stands in for Kokoro. Chatterbox has no preview. The voice enrolment section describes the local enrolment command, reports enrolment and requires confirmation to delete the voiceprint.
- The computer control page reports Windows capabilities and the current quick command and tool switches, explains the three safety tiers and names the settings edited only in config.json.
- Secret controls show only stored status, accept masked replacement text and require an explicit Store key action or confirmed removal. The credential store is Windows Credential Manager on Windows and Keychain on macOS. A failed store operation is shown without disclosing the secret.
- Connections embeds the account manager and smart home controls. Sign-in and tests run off the GUI thread. Closing cancels a waiting sign-in. Account changes refresh the corresponding switches. A non-empty Home Assistant or MQTT connection saves only after a passing test of that exact combination. Tokens and passwords use the credential store. Device visibility and confirmation choices apply to the relevant device IDs.
- The MCP list shows configured servers and their details. The catalogue disables installed entries and requests required keys. Custom and edit dialogues require a name and command and accept arguments and environment variables. Each argument and each variable has a separate row. Whitespace, empty arguments, equals signs in values, absent fields and extra server options survive editing. Argument and environment values are masked until explicitly shown, catalogue key prompts are masked and the summary shows only the argument count and environment names. The editor explains that the file stores these values in plain text. An existing name is read-only. Removing a server requires confirmation. An empty list omits the config key.

## Fields NOT Exposed in UI

These fields are managed elsewhere or are too complex for a simple form:

- `db_path` / `sqlite_vss_path`: internal storage paths
- `wake_aliases`: list of strings (complex editing)
- `stop_commands`: list of strings
- `use_stdin`: developer/CLI flag
- `voice_debug`: environment variable only
- `whisper_min_audio_duration`: rarely changed
- `echo_energy_threshold`: read only by the after-reply echo check, which the listener does not use
- `vad_frame_ms` / `vad_pre_roll_ms`: low-level VAD timing
- `planner_timeout_sec`, `tool_search_max_calls`, `memory_digest_enabled`, `tool_result_digest_enabled`, `llm_digest_timeout_sec`: internal tuning of the reply engine
- `speaker_reject_threshold`, `speaker_accept_threshold`, `speaker_barge_in_threshold`, `barge_in_verify_ms`: speaker verification tuning (`listening/listening.spec.md`)
- `fast_commands_locales`, `extensions_enabled`, `extensions_dir`, `tts_voice`: set in `config.json`
- The Windows features named in the Computer control page's config-only note

Changing an existing custom API destination needs confirmation that this recipient may keep the permissions in the Custom API column. The key is bound to the address. Declining restores the existing address.
