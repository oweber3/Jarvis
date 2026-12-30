# Deterministic fast commands

## Contract

`matcher.match(text, language, targets=..., available_tools=...)` is pure. It
returns one `FastMatch` (command ID, family, tool name, normalised arguments,
optional reply template and display slots), or `None`. It neither discovers
applications nor calls tools, models or OS APIs.

Command-family phrases, fillers, folder names, vocabulary tables (settings
pages, power plans, number words, key names) and acknowledgement templates
are locale data in `phrases/<language>.json`, whose `suggestions` block holds the wording of the web chat's routine and workspace cards (`webchat/webchat.spec.md`, Start screen) and must stay phrases the rules match. Only English is supplied. Voice
uses the detected language; text without a language signal uses English.
Unsupported languages fall through. `fast_commands_enabled` defaults to true;
`fast_commands_locales` defaults to `["en"]`. Disabled routing/locales leave the
conversational path available. Phrase tables are bundled with the desktop app.

## Slots

A locale phrase marks a variable part with `{name}`. Every slot a phrase may use is registered in `matcher.SLOTS`, and nothing else in the matcher names a slot: a registry entry holds the regular expression for the text it captures (built from the locale data) and a resolver that turns the captured text into arguments and display text for the reply template. A resolver that cannot make a valid value rejects the rule, which then falls through. Rules may rename a slot's argument with `slot_args` (the `{number}` slot of the desktop rule becomes `desktop`). A test checks that every slot in the locale file is registered.

| Slot | Captures | Becomes |
|------|----------|---------|
| `app`, `workspace` | An application or workspace name | `target`, resolved against the offered targets (see below) |
| `folder` | A common folder name | `target`, from the locale `folders` table |
| `saved_path` | A name the user saved for a file or folder | `target` (the saved name), resolved against the names `openPath` offers from `windows_path_aliases` and the saved places (see below) |
| `percent` | A number from 0 to 100 | `percent` |
| `page` | A settings page name | `page` (a slug), from the locale `settings_pages` table |
| `plan` | A power plan name | `name` (a language-neutral key such as `high_performance`), from the locale `power_plans` table |
| `number` | Digits, or a number word from the locale `numbers` table, of at least 1 | a decimal string, renamed by the rule |
| `keys` | A chord as spoken or typed | `keys`, canonical (`ctrl+shift+esc`). Every word must be a locale `keys` word (or a letter, digit or F-key), the locale `key_joiners` words are skipped between two keys (elsewhere a joiner names its own key, so "control plus" is Ctrl and the plus key), and the chord must be a valid, sendable chord |
| `device` | A playback device name | `name`, with leading locale `article_prefixes` words removed |
| `tv_app` | An app or input name on the Roku TV | `app`, resolved against the TV's cached app list (see below) |
| `home_target` | A smart home device name or alias, with leading locale `article_prefixes` words removed | `target` (the device id), resolved against the in-memory devices offered by `homeControl` with the exact-then-unique rule of `smarthome/smarthome.spec.md`; the device's own capabilities must allow the rule's action |
| `area` | A room name, with leading locale `article_prefixes` words removed | `area`, an exact (case-folded) match among the rooms of the offered devices |
| `page_number` | Up to five digits, or a number word from the locale `numbers` table, of at least 1 | `page`, an integer |
| `routine` | A routine name or alias | `name`, resolved against the user's routines offered by `routineControl` (see below) |
| `duration` | A phrase from the locale `duration_phrases` table ("half an hour"), or one to three parts of a number (digits or a locale `numbers` word) and a locale `duration_units` word ("1 hour 30 minutes", "10-minute"), each unit at most once | `seconds`, between 1 and 86,400 |
| `label` | A timer's name of one to four words, with leading locale `article_prefixes` words removed; a name with a digit, a number word or a unit word is rejected | `label` |
| `expression` | Spoken arithmetic: digits, `+ - %`, locale `numbers` words, locale `arithmetic.operators` words, and the `arithmetic.percent_of` word after a percentage | `expression` for the calculator. It must be one number followed by operator and number pairs, contain an operation and be valid calculator syntax (`maths/maths.spec.md`) |
| `amount` | Digits with an optional sign and decimal point, a locale `numbers` word or a locale `amount_words` word | `value`, a number |
| `from_unit`, `to_unit` | A unit name from the locale `units` table | the calculator's unit symbol. Once both are resolved they must measure the same thing |

Locale tables are in normalised form (case folded, no apostrophes) so lookups match the normalised utterance, and every value in them refers to something the tools know: slugs exist in the settings page table, plan keys are known power plan keys, key names are known to the input layer.

## Confidence and availability

A shared speaker's request (`voice_link/voice_link.spec.md`) is offered only routes to its policy's tools. When none matches, the reply engine matches once more without that limit (`limited=False`) only to refuse a clear command for another tool; that match never runs.

- Case folding, Unicode normalisation, apostrophes and ordinary punctuation
  are tolerated. Politeness fillers are removed only at utterance boundaries.
  Signs, percent symbols and decimal separators are preserved for validation.
- A template must consume the entire utterance. Multiple distinct tool calls,
  conjunctions, command separators, extra tokens and unresolved slots yield no
  match. Questions about actions and compound requests use the conversational path.
- Percentages are numeric and between 0 and 100 before execution. The volume
  and brightness tools round to whole percentages and report the resulting device state.
- Application names come from the ready local application catalogue and user
  aliases. Discovery is never started or awaited by matching. Entries that run
  the same executable with the same arguments share an identity; entries that
  run a shared executable differently (a script through `cmd.exe` or
  `pythonw.exe`, a folder through `explorer.exe`, an uninstall through
  `msiexec.exe`) are separate applications, each launched under its own name.
  An executable stem is offered as a name only for the one entry that runs it
  without arguments. Names need a similarity score of
  at least 92 per word and a margin of at least 8 over the next distinct tool
  target. Spelling tolerance preserves word count and version digits. Every
  emitted launch name resolves to the same application under the tool's alias
  rules. Window actions require a discovered executable stem that identifies
  one installed application: stems shared by distinct versions, or run by
  entries with different arguments, fall through, and an entry that passes
  arguments has no window route.
- The selected tool must be registered and enabled. Central `evaluate_safety`
  must classify the call as `SAFE`; destructive calls are not eligible. Opening
  an application the catalogue marks as an uninstaller is `CONFIRM_DIALOG`
  (`platform/windows/apps_paths.spec.md`), so it falls through.
- A rule marked `needs_wake_word` in the locale table is offered only to an
  addressed request: one spoken with the wake word, started from the orb, or
  typed. A voice request engaged only by the hot window does not get it and
  takes the conversational path. The fixed edit hotkeys (undo, redo, copy,
  paste, select all, save) carry the mark, because a phrase as short as
  "paste" is easily overheard and acts on whatever window has focus;
  "press {keys}" does not. The listener records whether the request it collects
  or dispatches was addressed and passes it to `run_reply_engine`.

## Command families

Time/date uses `getTime` with `local_only: true` (OS clock/timezone without
location lookup). Applications use `appControl` for open, focus and graceful
close. Windows use `windowControl` for minimise, maximise and restore. Volume
uses `systemVolume` for get, set, up, down, mute and unmute. Media uses `mediaControl`
for explicit play/pause, next and previous, and `now_playing` to say what is playing.
System queries use `systemInfo` for CPU, RAM, GPU and disk usage and the largest
CPU/RAM consumers. Common folders use `openPath` for
Downloads, Documents and Desktop. Saved file and folder names use `openPath` too
(see below). No other file operations are fast-routed.

System controls:

| Family | Tool and arguments | Notes |
|--------|--------------------|-------|
| Settings pages | `systemSettings` `open_page` with a slug | "open {page} settings" and close variants. Unknown pages fall through |
| Brightness | `systemSettings` `brightness` with `set` (a percent), `up`, `down` or `get` | Percentages outside 0 to 100 fall through |
| Power plan | `systemSettings` `power_plan` with `set` and a plan key, or `get` | A plan the locale does not know falls through; one that is not installed fails honestly in the tool |
| Audio output | `systemSettings` `audio_output` `set` with the spoken device name | The name is resolved by the tool against live devices and configured aliases (`windows_audio_aliases`); an unknown or ambiguous name fails with the available outputs |
| Virtual desktops | `windowControl` `desktop_switch` (a number, `next`, `previous`) and `desktop_new` | A target of zero, or a word that is not a number, falls through |
| Hotkeys | `inputControl` `hotkey` | "press {keys}" and a short list of fixed phrases (show the desktop, task view, undo, redo, copy, paste, select all, save; the edit phrases need the wake word, see Confidence and availability). A chord that closes or deletes is classified `CONFIRM_VOICE` by the central policy, so it is matched but never eligible: it falls to the conversational path, which asks for confirmation |

| PDF pages | `pdfNavigate` `goto` with a page | "go to page {page_number}", "page {page_number}" and similar. Offered only while the window the user is working in (Jarvis's own windows skipped) is a PDF viewer the tool knows: PDFgear, Edge with a PDF in its title, or Chrome whose address bar shows a local PDF. Anywhere else, or when the foreground cannot be read within 1 s, the request falls through to the model, which may mean a page in another application. A page beyond the document fails honestly in the tool |

These routes need their tool to be registered and enabled, so `windows_tools_enabled: false` disables all of them. A tool may also gate its routes on live state with `fast_available(cfg, args)`, which the dispatcher calls after a match with the matched arguments; a false or failing check falls through.

Configured workspaces use `workspaceControl open` (`platform/windows/workspaces.spec.md`). The workspace names and aliases are config data offered by the tool (`fast_targets`), resolved by the matcher's `{workspace}` slot with the same similarity score and margin as application names; the verb phrases are locale data. A workspace phrase always contains a workspace-specific verb phrase ("open my {workspace} workspace", "set up {workspace}"); a bare "open {workspace}" is not a template, so workspace names never compete with application names. The route is available only when the tool is registered and `windows_tools_enabled` is on.

Saved names for files and folders use `openPath` with the saved name as `target` (`platform/windows/apps_paths.spec.md`, Paths, Saved names). The names are the keys of `windows_path_aliases` and the saved places (`memory/saved_places.spec.md`), offered by the tool (`fast_targets`, read from config and the Jarvis database without looking at any item) and resolved by the `{saved_path}` slot with the same similarity score and margin as application names; the verb phrases ("open {saved_path}", "open my {saved_path}") are locale data. Saved names are offered in the second pass together with application, workspace and smart home names, so a saved name that is also an application's falls through. Only the whole name matches: part of a name, a name with a destination or a second request ("…and go to chapter 9") falls through to the model, which can still open the item by its saved name. The tool resolves the name to its path, so a stale config entry fails honestly as "not found", and a saved place whose item is gone is searched for and may fail as several matches. The reply names the saved name, never the path. The route needs `windows_tools_enabled`.

Reply modes use `replyMode set` with a fixed `mode` (`local`, `codex`, `claude`, `api`) for whole-utterance phrases such as "use Claude", "use ChatGPT", "use API mode" and "go local" (`bridge/bridge.spec.md`). The mode names are part of the locale phrases, not slots, and every phrase names the mode itself or says "mode", so "switch to Claude" stays an application focus request. The family is available only while `replyMode` is registered, which needs at least one cloud mode allowed in Settings; switching to a mode that is not allowed is refused by the tool. Because the fast path runs before any bridge, these phrases work in every reply mode and never reach the cloud.

Personalities use `personality set` with a fixed `name` (`butler`, `plain`, `friendly`, `custom`) for whole-utterance phrases that name the personality together with "mode" or "personality" ("switch to plain mode", "use the friendly personality", "use my custom personality"); the short forms ("be plain", "be friendly", "be the butler", "plain mode") are marked `needs_wake_word`. The names are part of the locale phrases, not slots, so a request that only mentions a style ("write a friendly email") falls through. `custom` without written text is refused by the tool. The family does not depend on `windows_tools_enabled` (`personality.spec.md`).

Routines use `routineControl run` (`routines/routines.spec.md`). Routine names and aliases come from the live set of routines (`fast_targets`) and resolve with the same similarity score and margin as application names. The verb phrases ("start {routine}", "run my {routine} routine") are locale data; the bare name ("{routine}") is marked `needs_wake_word`. Routine names are offered together with application names, so an utterance that resolves to both ("start chrome" when a routine is called chrome) falls through, as does a routine named like a fixed phrase. Only a routine whose run is `SAFE` is eligible. The family does not depend on `windows_tools_enabled`.

TV commands use `tvControl` (`devices/roku.spec.md`). Every `tv` phrase names the TV ("turn off the TV", "TV volume down", "mute the TV", "pause the TV", "TV home"), so the PC phrases for volume, mute and media keep their meaning. "Put on {tv_app}" and "open {tv_app} on the TV" use the `tv_app` slot, which the matcher resolves against the `tv_apps` it is given (the app names the TV last reported, read from a cache without network access, never discovered or awaited by matching) with the same similarity score and margin as application names. An empty cache, an unknown name or an ambiguous one falls through to the model path. "Search for {tv_title} on the TV" and "find {tv_title} on the TV" run `search` with the spoken title (the `tv_title` slot, at most the TV's typing limit), and "play this on the TV" runs `play` with the copied link. The family is available only while `tvControl` is registered, which needs `roku_host`, and does not depend on `windows_tools_enabled`.

Smart home commands use `homeControl` (`smarthome/smarthome.spec.md`): "turn on {home_target}", "turn off the {area} lights" (every light in that room), "set {home_target} to {percent} percent" (the percentage becomes `level`, the device's own brightness, fan speed or blind position), "dim {home_target}" (30 % brightness), "dim {home_target} to {percent} percent", "open {home_target}" and "close {home_target}". `home_devices` and `home_areas` are the names, aliases and rooms of the devices in memory (`fast_targets`, never the network), each device with its own capabilities. An unknown or ambiguous device or room, or a device that cannot do the action, falls through to the model path, and so does any `CONFIRM_VOICE` call (opening a garage door, changing more than 10 devices). Home rules are offered in the second pass, together with application and workspace names, never in the first: fixed phrases such as "turn off the TV" win outright, and an utterance that resolves both to an application and to a device ("open office") matches twice and falls through. The reply templates name the device or room; a command the hub did not confirm, or that failed, says the tool's short error message (`fast_reply_from_error`), never the template or the fenced device data. The family is available only while `homeControl` is registered, which needs `smarthome_enabled`, and does not depend on `windows_tools_enabled`.

Gesture snapping uses `gestureControl` `start` and `stop` (`gestures/gestures.spec.md`, Gesture snapping) for whole-utterance phrases such as "start gesture control", "turn on the gesture controls", "enable gestures" and "stop gesture snapping". Every phrase pairs a start or stop verb phrase with a name for the feature (in English: gesture control or controls, gestures, hand gestures, gesture snapping or gesture mode, with or without "the"), so no other command is affected, and a bare name, a question about the feature or a name with any other word ("turn off touchpad gestures") falls through. The family is available only while `gestureControl` is registered, which needs `gesture_snap_enabled` on Windows, and does not depend on `windows_tools_enabled`.

Autopilot uses `autopilotControl` `start` and `stop` (`autopilot/autopilot.spec.md`) for whole-utterance phrases such as "start autopilot", "turn on autopilot mode" and "stop autopilot", and "take control" or "start autopilot control" for its level Control, "switch to guide" for Guide and "give me back control" to return a session in Control to Guide (it starts nothing); a question about it or the bare name falls through. The family is available only while the tool is registered (`autopilot_enabled` on Windows). `dispatch` runs every matched tool inside `request_scope.user_commanding(<tool name>)`, which is how `autopilotControl` knows that the user, not a model, asked for `start`. When the text is the intent judge's reading rather than the words heard (`own_words=False`), the tool runs without that mark. The listener also carries `may_control` to the reply engine. An unverified follow-up without a wake word cannot start Control, including a change from Guide. Unverified speech engaged only for Guide never dispatches a fast command.

The `autopilot_steps` locale section belongs to the [active Autopilot session](../autopilot/autopilot.spec.md#deciding) only. It contains exact instruction templates, continuations, corrections and short replies. Session steps respect the fast command switch and enabled languages. They never enter the ordinary command registry or start a session. The Autopilot loop owns safety, approvals and any work during speech.

Spoken clicks use `gestureControl` `click`, `double_click` and `right_click` (the `gesture_click` family) for whole utterances such as "click", "click it", "double click" and "right click". They are marked `ambient`: a rule with that mark is offered even to speech with no wake word outside the hot window, while Jarvis is not speaking, provided its tool's `fast_available` holds. Only the click rules carry it, and they are available only while gesture snapping is running, so with it off these words are ignored like any other unaddressed speech (or take the model path when addressed). They are also marked `silent`: a silent rule that succeeds says nothing (no speech, no console reply, nothing added to the conversation, so no follow-up window opens); a failure is reported as usual. For unaddressed speech `match_command(..., ambient=True)` matches fixed phrases only (no application, TV app or routine names) and returns nothing but an ambient rule; a longer utterance ("click the save button") never matches.

A local extension can add phrase files in the same format (`extensions/extensions.spec.md`, Phrases). Their rules follow the built-in rules for that language, may name only tools the same extension added, and obey every rule here: whole-utterance matches, SAFE actions only, and a fall-through when unsure. They are available only while the extension's tools are registered and are removed when Jarvis stops.

Timers use `scheduleControl` (`scheduler/scheduler.spec.md`): `set_timer` with a `{duration}` and an optional `{label}` ("set a timer for 5 minutes", "set a 10 minute pasta timer", "set a pasta timer for 10 minutes"), `list` with `kind` `timer` and an optional label for the time left ("how long left on the pasta timer") and for "what timers do I have", `cancel` with `kind` `timer` ("cancel the pasta timer", "cancel the timer"), and `list` of reminders or alarms. Replies are the tool's own sentences. Reminders and alarms at a clock time ("remind me at 2:30", "wake me at 7") are never fast commands: the model produces the ISO time. A duration over a day, or a timer without a duration, falls through. The family does not depend on `windows_tools_enabled`.

Sums and unit conversions use `calculator` (`maths/maths.spec.md`, Fast path): `evaluate` for "what is {expression}", "calculate {expression}" and similar, `convert` for "convert {amount} {from_unit} to {to_unit}", "how many {to_unit} in {amount} {from_unit}" and similar. The bare forms ("{expression}", "{amount} {from_unit} in {to_unit}") are marked `needs_wake_word`. Unknown units, units of different kinds, currencies and anything that is not a well-formed sum fall through to the model. The reply is the tool result ("17 × 23 = 391"). The family does not depend on `windows_tools_enabled`.

Placement (`monitor`, `zone`, `state`, `windowControl displays` and `place`) is not a fast command. An utterance that adds a destination to an open, maximise or other command is not a whole-utterance match, so it falls through to the model path, which can discover displays and use the combined action.

## Execution and reply flow

Window-targeting routes (app focus/close and window minimise/maximise/restore) carry `match: process`, so the tool resolves only by owning process name or handle and never by window title; a missing application fails instead of acting on an unrelated window. Manual and model tool calls omit it and keep title matching.

Pending confirmations are processed before matching. Immediately after
redaction, `run_reply_engine` calls `dispatcher.match_command`. A match executes
exactly once through `run_tool_with_retries`, then uses shared reply delivery
and dialogue recording. Router, planner, enrichment and chat generation are
skipped. Routine OS results are not added to tool carryover. Every execution
still passes central validation, confirmation and denial, including safety
reclassification after matching. Failed actions and confirmation requests are
returned verbatim after redaction, never replaced by success acknowledgements
or silently retried through a model. A tool that raises instead of returning a
result is a failed action: the reply says the action failed with an unexpected
error (none of the exception's text, which can hold paths or device details),
the turn is delivered and recorded like any other, and only the exception type
is logged.

An unknown outcome speaks the tool's short report directly, even for a silent or templated rule. It makes no further tool or model call.

Successful application/window/folder actions use short locale templates.
Read-only, volume and media commands use the existing tool result. Output uses
the ordinary console/TTS path; quiet text entry suppresses tool output as well
as reply output. Fast turns record redacted user and assistant messages.

The listener checks only finalised transcripts, after echo/stop checks and
pending confirmation handling. A wake word or hot-window engagement is required.
A confident match cancels pending hot-window activation, closes an open hot
window (without changing the face, so its expiry cannot reset the face or print
"Returning to wake word mode" mid-reply), marks its transcript
segment processed and calls `_dispatch_query` immediately, skipping judge and
collection. Existing collection fragments and transcripts captured during TTS
keep the existing judge path. No match preserves that path unchanged. Normal
dispatch retains the query lock, face state, TTS callbacks and
hot-window activation.

## Diagnostics

`debug_log` records `FAST_ROUTE` with the family, tool and redacted normalised
arguments (only the argument names for a tool whose arguments are the user's own
words, `routineControl`, `scheduleControl` and `openPath`), or `LLM_ROUTE` for conversational engine requests. Voice bypass logs
the skipped judge/collection decision. Matcher failures fail open with a concise
exception type, without raw utterances or application paths.
