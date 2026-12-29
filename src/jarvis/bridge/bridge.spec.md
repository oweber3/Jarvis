# Background reply bridges

Jarvis can hand a request to Codex (`codex_bridge/codex_bridge.spec.md`), Claude Code (`claude_bridge/claude_bridge.spec.md`) or a configured Chat Completions provider (`api_bridge/api_bridge.spec.md`). This spec covers what every bridge shares: the reply modes and switching between them, the request broker, the tool contract, tool execution, confirmation, delivery, the reply path, privacy and logging. Each bridge spec covers its transport, sessions, preflight, failure mapping and instructions.

A bridge is not an `LLMBackend`. Jarvis keeps speech recognition, speech output, conversation history, redaction, safety, confirmations, delivery and the Windows controls. The local reply path is unchanged and remains the offline baseline.

## Boundaries

- A bridge is explicitly configured cloud inference. The redacted request, permitted context and returned tool data are sent to the bridge's provider using the user's own sign-in or API key. This is stated where the mode is enabled (Settings and the setup wizard's optional Cloud reply modes page, `desktop_app/setup_wizard.spec.md`), when it starts and in the README.
- In `local` reply mode no bridge implementation (`codex_bridge`, `claude_bridge`, `api_bridge`) runs or is imported, no process starts and no cloud dependency exists. Only the small mode switchboard (`bridge/modes.py`) is loaded.
- Core Jarvis (`src/jarvis/`) never imports `desktop_app`. Bridges report status through daemon output and the existing confirmation dialog presenter.
- Codex and Claude communicate through their own child processes over pipes. API mode uses a direct outbound connection to the configured provider. No bridge creates a network listener.
- Jarvis never edits a provider's configuration files or history; all bridge configuration is process-, session- or request-scoped.

## Layout

| Module | Responsibility |
|--------|----------------|
| `bridge/broker.py` | Request lifecycle, ID issue, ownership, expiry, bounds, dedupe, cancellation. Pure logic, no I/O |
| `bridge/service_base.py` | Submission, start-up, spare sessions, the query thread's event loop, cancellation and cleanup |
| `bridge/tools.py` | The `jarvis_execute` definition, the per-request tool snapshot, the answer schema and its parser, the shared outcome type |
| `bridge/execution.py` | One `jarvis_execute` call through the central tool path, on the request's query thread |
| `bridge/settings.py` | The per-mode bounds and sharing switches read from the `<mode>_*` keys |
| `bridge/model_catalog.py` | The models and effort levels a runtime reports, cleaned for a picker (`CloudModel`, `codex_models`, `claude_models`, `choose_effort`) |
| `bridge/answer_stream.py` | Bounded reader for the reply string and the current candidate for early speech |
| `bridge/adapter.py` | Background reply path used by the reply engine; context packaging; delivery |
| `bridge/runtime.py` | Process-wide handle to the running bridge service, used by the engine and stop handling |
| `bridge/modes.py` | The provider registry, lazy loading, start-up, switching among allowed modes, persistence and notifications |
| `tools/builtin/reply_mode.py` | The `replyMode` tool that switches by voice or text |

## Reply modes and switching

| Mode | Who answers | Allowed by |
|------|-------------|------------|
| `local` | The local model (`llm/llm.spec.md`); the offline baseline | always |
| `codex` | ChatGPT through Codex | `codex_enabled` |
| `claude` | Claude through Claude Code | `claude_enabled` |
| `api` | The configured Chat Completions provider | `api_enabled` |

- `reply_mode` (default `local`) is the mode Jarvis starts in. A cloud mode is entered only when its `<mode>_enabled` is true (all default false in Settings, and the setup wizard can also allow Codex and Claude without setting `reply_mode`); otherwise Jarvis starts local and says so. Configuration version 6 sets `codex_enabled` for a configuration already in Codex mode, so an existing Codex user keeps it; nobody else is opted into anything.
- The active mode is runtime state in `bridge/modes.py`, initialised from `reply_mode` at daemon start. The reply engine routes on it, so a switch takes effect on the next request with no restart.
- A switch can come from voice or text (the `replyMode` tool, normally reached through the fast-path phrases "use Claude", "use ChatGPT", "use API mode", "go local" in `fastpath/phrases/<language>.json`) or from the tray (bundled mode calls `daemon.set_reply_mode`; subprocess mode sends `__REPLY_MODE__:{"mode": ...}` on the daemon's stdin). Every route goes through `modes.switch`, which accepts only `local` and the allowed cloud modes: a cloud mode that is not allowed is refused with nothing changed, so a misheard command never sends anything to the cloud.
- Switching cancels a request in flight (reason `mode_switch`), stops the previous bridge's processes (a closed service refuses later requests and warm-up as cancelled, so a request the engine handed to it just before the switch sends nothing and starts no process; a readiness check still waiting for a running request when the service closes starts nothing either), starts the new bridge (its warm-up checks run in the background and print their result) and persists `reply_mode` through `config.update_config_values` (only non-default values written, unknown keys kept, atomic). A bridge that cannot be built leaves Jarvis in local mode and persists nothing. Switching to the active mode changes nothing.
- Entering a cloud mode, at start or by a switch from any mode, releases the models only local replies use (`llm.tiers.local_reply_models`: the chat and tool models, less any the fast tier or embeddings share) on a background thread (`reply-model-release`), so they do not hold memory for the runtime's keep-alive. Each is unloaded only if the runtime has it loaded now (`LLMBackend.release`), and the console prints `🧹 Unloaded local model '…' (… replies do not use it)`. This also clears a model left loaded by an earlier session, since the runtime keeps it after Jarvis stops. A failure is logged and never affects the start or switch. Returning to local releases nothing and loads the chat model on its first request.
- Listeners hear `(mode, allowed modes)` after start-up and after every switch. In subprocess mode the daemon forwards them to the desktop app as `__REPLY_MODE_STATE__:` events.
- The `replyMode` tool (`set` or `get`) is registered only when at least one cloud mode is allowed, so the default catalogue is unchanged. It is a routine (`SAFE`) action and is never offered to a cloud model (see Tool contract).
- Deterministic fast commands run before any bridge, so "go local" works in every mode without reaching the cloud.

## Cloud models

API mode has one model configured in Settings and makes no discovery request. Each CLI bridge records what its runtime reports at its readiness check: Codex's `model/list` (hidden models left out, efforts from `supportedReasoningEfforts`) and Claude Code's `initialize` answer (efforts only for a model with `supportsEffort` not false). `available_models()` returns them as `CloudModel` records (`bridge/model_catalog.py`) and is empty until the first check. A Claude model is named with the version from its description ("Sonnet 5.5"), because the runtime's display name is only the alias, and its `default` alias is named "Claude Code's choice" ("Claude Code's choice · Opus 5.5") so it is not read as Jarvis's default; the rest of the description is kept as secondary text. The lists are untrusted data: at most 128 models and 12 efforts, identifiers matching a safe pattern, names stripped of control characters and bounded, duplicates dropped, and nothing invented for a missing field.

Each check also keeps the reported list in `cloud_models.json` beside `config.json` (`save_reported_models`), keyed by mode, so the Settings window can offer the real models without a running bridge. Only model identifiers, names, descriptions and efforts are stored; an empty report keeps the last good list, an unchanged one is not written again, and `load_reported_models` cleans the file like a runtime list because it can be edited by hand.

The model and effort in use are `codex_model` / `codex_reasoning_effort` and `claude_model` / `claude_effort`. `daemon.set_cloud_model(model, effort)` changes them for the active cloud mode while Jarvis runs:

- the model must be one `available_models()` reported and the effort one that model offers (a model with none takes only an empty effort); an omitted effort keeps the current one when the model offers it, otherwise the model's default, otherwise its first;
- it is refused (nothing changed) before the daemon has booted, in local mode, before the models are known, for a model or effort that is not offered, and while a query or the bridge is busy;
- the service's `reconfigure(cfg)` takes the new settings from the next request: the readiness check runs again, so a model or effort the account no longer offers fails with the bridge's usual explicit message and is never substituted; a spare session or thread started with the old model or effort is closed and never used, including one that finishes starting after the change (a request uses a spare only when it was started with the current model, and for Claude the current effort); a request in flight is never touched (`reconfigure` returns false);
- the choice is saved with `config.update_config_values` (a failed save puts the old settings back), the daemon's, the voice listener's and the reply-mode registry's settings are replaced, and the bridge's check runs again in the background (`modes.recheck_active`), printing its result like the start-up check.

Codex also accepts `codex_service_tier`. A tier saved in Settings takes effect after a daemon restart. When `reconfigure(cfg)` changes the tier, Codex revalidates it and discards the old spare before accepting the next request. The tier is checked against the selected model's live capability report.

The other mode's choice is untouched. The web chat's model picker is the interface (`webchat/webchat.spec.md`, Models).

## Per-mode settings

The lists and reminders switch also controls recent dialogue from `listControl`, `noteControl` and `scheduleControl`, including due and missed announcements. The same check applies to reopened chats.

Each bridge has the same bounds and sharing switches under its own prefix (`codex_*`, `claude_*`, `api_*`), one `FieldMeta` entry each, so the user can share differently with each provider.

Calendar, email, documents, activity log and smart home each need their own explicit grant per provider. Configuration version 7 transfers a true source permission only to the Codex, Claude and API modes already allowed by the user. Unconfigured recipients and future modes inherit nothing. The bridge reads sharing settings for the request's recipient from the saved configuration on each request. It checks source grants again before execution and before returning data. A changed API address cannot grant a running connection access to the new recipient's sources.

| Key suffix | Default | Meaning |
|------------|---------|---------|
| `_timeout_sec` | 90 | Deadline from the session start to a validated completion |
| `_queue_limit` | 1 | Requests waiting behind the active one. Further requests are refused as busy |
| `_share_recent_dialogue` | `true` | Include bounded recent dialogue |
| `_recent_dialogue_messages` | 6 | Maximum messages shared |
| `_share_desktop_referents` | `true` | Include Jarvis's own records of what it recently acted on (`memory/desktop_referents.spec.md`): windows (application, process, window handle, display, zone, state, last action and age), the device it controlled, the media player and the clipboard's content type. Never titles, paths, track names, clipboard contents or conversation text |
| `_share_foreground_window` | `true` | Include the window the user is looking at when a request is made at the PC (`memory/desktop_referents.spec.md`, Foreground window): application, process, window handle, display and state. Attached to every such request, not only after Jarvis acted on a window. Never the title. Phone requests carry none |
| `_share_long_term_memory` | `false` | Offer `memorySearch` for diary summaries and remembered facts, the meal log tools and `savedPlaces` (`memory/saved_places.spec.md`). Only a saved boolean true permits access |
| `_share_selected_text` | `false` | Only a saved boolean true permits `editSelection` for a PC voice preview. Check again at execution. Both versions remain local even when enabled. The private turn is never shared through recent dialogue. |
| `_share_lists_reminders` | `true` | Expose `scheduleControl`, `listControl` and `noteControl`, so the mode can set and read timers, alarms, reminders, lists and notes. Independent of `_share_long_term_memory`. Off means no reminder, list or note content is disclosed through Jarvis |
| `_max_tool_calls` | 8 | Executed tool calls per request |

Size bounds are constants: utterance 4000 characters, context 4000 characters per message, tool arguments 8 KiB, tool result 4000 characters, final reply 2000 characters, protocol message 1 MiB. Anything longer is truncated with a marker (results, replies) or rejected (utterance, arguments, messages). A tool result that is a JSON object is shortened by dropping whole entries from the end of its longest list and adding `truncated: true`, so every path, name or handle the model sees is complete; other results are cut.

## Request lifecycle

The start-up worker restores the request origin when choosing instructions and matching a spare. A shared speaker gets the default character in place of the owner's custom text, even when an owner session is already warm.

States: `queued`, `submitted`, `active`, `awaiting_confirmation`, `completed`, `failed`, `cancelled`, `expired`. The last four are terminal.

| From | To | Trigger |
|------|----|---------|
| `queued` | `submitted` | Jarvis created the request's session |
| `queued` | `failed` | Preflight or session start failed (reason recorded) |
| `submitted` | `active` | Jarvis started the turn carrying the request |
| `active` | `awaiting_confirmation` | An executed call needs confirmation |
| `submitted`, `active` | `completed` / `failed` | The owning turn ended (see Delivery) |
| `awaiting_confirmation` | `completed` | The approved action ran; its outcome was delivered by the confirmation path |
| `awaiting_confirmation` | `cancelled` | Denied, expired, replaced or cancelled |
| `queued`, `submitted`, `active` | `cancelled` | User stop, shutdown or mode switch |
| non-terminal | `failed` | The child process ended (`process_exited`) |
| `queued`, `submitted`, `active` | `expired` | Deadline reached |

- Every transition is a compare-and-set under one lock. The first terminal transition wins; later events change nothing and deliver nothing.
- IDs are `secrets.token_urlsafe(24)`. An ID is a reference, never a credential.
- One request at a time owns the event loop. Up to `<mode>_queue_limit` requests wait in order until their deadlines. Further requests receive a busy message immediately.
- A single worker serialises readiness checks, spare creation, settings changes and turn starts. The query thread checks for cancellation and expiry every 0.1 s during start-up. Stop returns within one second even when the transport is blocked. A turn that starts after cancellation or expiry is interrupted and cannot execute tools or deliver an answer.
- The service detaches the finished session and returns the outcome without waiting for cleanup. Cleanup never reads the next request's events. Closing the service cancels outstanding requests, drains cleanup and late starts, and leaves no owned child running.
- Only the 16 most recent finished requests are kept (so a stale call is refused with its finished reason); older ones, with their utterance, context and results, are forgotten. A call for a forgotten request is refused as `unknown_request`.
- A request is in flight from its submission: one still waiting for its turn (behind the readiness check, which holds the turn at start-up and after a model change, or behind another request) counts for `runtime.request_active`, and a stop (`runtime.cancel_active_request`) cancels it as well as the running one, so it never reaches the provider. A waiting request checks every 0.1 s whether it has ended, so a stopped one returns as cancelled at once instead of waiting for the readiness check, and one that reaches its deadline still fails as a timeout.
- Cancellation invalidates the request at once and stops its turn. Later calls for it are refused with no side effect. A tool already running is not interrupted; its result is discarded and its outcome recorded as uncertain.
- The session and turn Jarvis creates are assigned to the request. Every tool call must belong to that session and turn and carry the active request ID; anything else is refused (`wrong_thread`, `wrong_turn`, `wrong_request`) and discloses nothing. Model arguments never choose a session.

## Tool contract

Every bridge offers the model exactly one host tool:

| Tool | Arguments | Behaviour |
|------|-----------|-----------|
| `jarvis_execute` | `request_id`, `tool_name`, `arguments` | Executes one allowed tool through the central path |

Its definition carries the request's allowed-tool snapshot and `tool_name` is an enum of the allowed names. Measured on codex-cli 0.159, a model reliably uses a catalogue read in a tool definition but skips tools listed only in the turn text or context. Where the catalogue goes depends on what the bridge's client passes to the model whole:

- API mode uses the short description and the catalogue in the arguments schema, sorted by tool name.
- Codex: the description lists each tool as `- name: description Arguments: <input schema>`.
- Claude: Claude Code shows a model only the first 2048 characters of an MCP tool description but the whole input schema (measured on 2.1.288 with a 44,000-character catalogue: only the first two tools were readable from the description). The description is a short fixed text, and the `arguments` schema has one `anyOf` entry per allowed tool whose `title` is the tool's name, carrying its description and input schema.

- `memorySearch` ([tool contract](../tools/builtin/memory_search.spec.md)) belongs only to direct bridge requests. A saved change to the active mode's long-term memory permission applies to the next request, including the choice of spare session. The registry also checks the recipient's permission at execution. A routine or confirmation cannot grant access. The instructions ask for a search when earlier conversations or personal facts are needed beyond recent context and skip it for ordinary requests. A search with hits restricts sharing of both messages to recipients allowed every recorded source, including memory. When the only restricted source is memory, the owner's own words can enter the diary and the console can show the reply. The assistant's recap stays out of the diary. Other private sources keep their restrictions.
- The allowed-tool snapshot is taken when the request is created. The model cannot widen it. A name outside the snapshot, a tool disabled by its setting (for example `windows_tools_enabled`), malformed or oversized arguments are refused with a structured reason and no side effect. A refusal for malformed arguments (`invalid_arguments`) also carries `error`, the validator's message (unknown or missing argument keys, or a value that is not an object), so the model can correct the call; the message is bounded, goes only to the model and is never logged. Arguments are validated against the tool's real schema, so the placement fields of `appControl` and `windowControl` (`monitor`, `zone`, `state`) and the `displays` and `place` actions are available exactly as to the local model. A partial placement result is an `error` status whose text is the structured outcome.
- Execution goes through `run_tool_with_retries` on the query thread that owns the request, never on a reader thread, so central safety classification, denial and confirmation apply exactly as in the local path and tools keep their threading assumptions. The request's snapshot goes with each call (and with its confirmation, once approved), so a routine run through `jarvis_execute` uses only those tools (`routines/routines.spec.md`). The tools that hold personal data (the nutrition log tools and any memory retrieval tool) are in the snapshot only when `<mode>_share_long_term_memory` is true. `scheduleControl` with its reminder messages, `listControl` and `noteControl` (`memory/lists_notes.spec.md`) are `LISTS_REMINDERS_TOOLS`, in the snapshot exactly when `<mode>_share_lists_reminders` is true (default true), whatever `<mode>_share_long_term_memory` says. The local router tools (`toolSearchTool`, `refreshMCPTools`), the reply-mode switch (`replyMode`), the gesture snapping switch (`gestureControl`, which turns the webcam on), the Autopilot switch (`autopilotControl`) and the conversation-ending `stop` tool are never in it, so a cloud model can neither widen its catalogue, move the conversation to another provider, turn the camera on nor end a turn without a reply. Dismissals are handled locally by the listener's stop handling and the intent judge before anything reaches a bridge. `activityLog` (the opt-in record of foreground applications and window titles, `memory/activity_log.spec.md`) is in the snapshot of every bridge only when `<mode>_share_activity_log` is true (default false), whatever the mode's other sharing switches say; `documentSearch` (the opt-in document index, `documents/documents.spec.md`) and the read-only `calendar` and `email` tools (`agenda/agenda.spec.md`, `mail/mail.spec.md`) are gated the same way by their own switches, `<mode>_share_document_search`, `<mode>_share_calendar` and `<mode>_share_email` (default false; only a real `true` counts). These sources and the smart home tool (gated by `<mode>_share_smarthome`) are entries of `CLOUD_GATED_TOOLS`, which `build_tool_snapshot` consults, so a call for a withheld tool fails the snapshot check like any unknown name; the same table defines the private-turn rule below.
- The protocol call ID deduplicates: a repeat returns the stored result without executing. Identical tool and canonical arguments within one request also return the stored result. If a side effect may have happened before a result was stored, the call is recorded as `uncertain` and neither the same nor a repeated call executes again.
- The call count is capped by `<mode>_max_tool_calls`. Once the owning turn has ended no further calls run.
- Results carry `status` (`ok`, `error`, `refused`, `awaiting_confirmation`, `uncertain`) and redacted, bounded text labelled as data.
- A tool that reports an unknown outcome returns `uncertain`, with text that the action may still complete and no further tool calls should be made. The broker rejects further calls in that request, including calls with different arguments, and supplies the stored uncertainty. When the owning turn finishes successfully with a valid answer, Jarvis delivers the tool's user-facing report verbatim.
- A tool that hands the model images (`ToolExecutionResult.images`, today only `screenshot`, `tools/builtin/screenshot.spec.md`) has them delivered with that call's result in the form the bridge's model can see (Claude: image blocks in the result; Codex: steered into the turn right after the result, API: labelled image inputs after the batch), only when the status is `ok` and the tool has just run. A repeated call answered from the stored result carries no image. Images are never redacted, bounded by the text limits, stored by the broker or logged; they exist only in the response to that call.
- Every other request from the child (approvals, user input, elicitation and so on) is declined.

## Confirmation

- The question is spoken or shown by Jarvis. The exact proposed action stays in the existing `ConfirmationStore`; a model's statement that the user approved is never evidence.
- When a call needs confirmation, the request enters `awaiting_confirmation`, the call's answer tells the model to stop, the question is returned immediately, the turn is stopped and the session closed. The query lock is released while the user decides.
- `run_tool_with_retries` stores the request reference in the confirmation's execution context; `ConfirmationStore.pending_for_ref` finds it, and the store notifies observers once per request when it is approved and claimed, denied, expired, replaced or cancelled. Approval completes the request (the existing path executes the exact stored action once and delivers its outcome); every other event cancels it. A confirmation raised by a call whose request ended while the tool ran (stopped, switched away or past its deadline) is discarded at once and the call is refused (`not_active`), because nobody will hear the question and a later "yes" must not approve it. For the same reason a stop discards the confirmation raised for the request it cancels, and when a typed Stop suppresses the question before it is shown, the adapter discards the confirmation the `awaiting_confirmation` outcome names (`BridgeOutcome.confirmation_id`).

## Delivery

- The broker expects the turn's final assistant message in the form `{"status": "completed" | "needs_user_input" | "failed", "reply": "<concise British English answer>"}` (`ANSWER_SCHEMA`). API mode alone normalises a complete plain text reply to a `completed` answer and accepts one surrounding code fence before validation. Interim commentary, reasoning and progress are never delivered.
- **Final delivery requires a successful owning turn and a validated answer.** A missing or malformed object, an unknown status or an empty reply gives `no_answer`. Extra fields are ignored. When decoding an answer from JSON text, duplicate `status` or `reply` keys are ambiguous and rejected. The first terminal transition wins. There is one delivery and one dialogue record per answered request.
- **PC voice exception.** With `speak_replies_early` on (default) and a sentence-capable voice, the query thread can hand sentences to `VoiceReply` before turn success, only after dispatch and only for the active request's own Codex final item or Claude structured output block. Provider readers only queue events. A unit containing a control marker waits for validation, along with the rest of the reply. Literal tags in the validated `reply` are ordinary content. The anchored reader accepts `{"status":"completed","reply":"…"}` in that order, handles JSON escapes and surrogate pairs and emits at most the broker's reply limit. It never searches for a key inside prose or a nested value. Other orders, uncertain phases, absent deltas, other statuses, an uncertain tool outcome or a gap before speech leave delivery to the complete answer. Tools before speech still take the normal safety and confirmation path.
- **After the first sentence is handed over**, the validated, bounded answer must still be completed and match the spoken prefix without changing its redaction or joining a word across the cut. Only the remaining text may change. Only the original block feeds early speech. A gap, uncertain suffix, later message, echo or repeated draft stops early feeding. A matching final answer supplies the remaining text once. Only an invalid or conflicting final answer, a later `jarvis_execute` call (refused), timeout or provider failure ends the prefix with `BROKE_OFF` once. Before speech, ordinary failure handling applies. No replay, retry or substitution. Stop, an accepted barge-in and shutdown instead cancel the voice and provider and retain only heard speech marked `[interrupted]`, as in [streaming](../reply/streaming.spec.md). Shared private sources apply before speech, including failure and interruption.
- The shared delivery helper shows and records the redacted reply once. It hands speech only the remaining sentences if the listener already opened the utterance. The hot window follows the last audio. Text replies are silent and share the same dialogue.
- `needs_user_input` is delivered as a question and the normal follow-up window opens. A `failed` answer is delivered as an honest failure reply.

## Reply path

Position in `run_reply_engine`: after redaction, pending-confirmation handling and the fast-command path, before recent-dialogue enrichment, tool routing, planning and the agentic loop. Deterministic commands still execute locally with no session.

1. The adapter builds the request: redacted utterance, language, origin (voice, chat or phone), the bounded recent dialogue when sharing is enabled (private turns (kept out of the diary because they quote the activity log, the user's documents, a calendar or email) record the sources they quoted (`activityLog`, `documentSearch`, `calendar`, `email`, the names in `bridge.tools.CLOUD_GATED_TOOLS`) and are left out unless `bridge.settings.share_private_turn` allows them: every source the turn recorded is turned on now (`activity_log_enabled`, `document_search_enabled`, `calendar_enabled`, `email_enabled`) and its sharing switch (`<mode>_share_activity_log`, `<mode>_share_document_search`, `<mode>_share_calendar`, `<mode>_share_email`) is a real `true`. The check runs on every request against the current settings, so turning a source off, or its sharing off, keeps its earlier turns local from the next request on, also in a web chat reopened from the database. A turn whose source is unknown (`unknown`: web chat rows stored before sources were recorded, or a private turn stored without one) is never shared. A source that is not shared keeps only its own turns local), the desktop records younger than the dialogue memory window when `<mode>_share_desktop_referents` is on, and the foreground window when `<mode>_share_foreground_window` is on and the origin is not `phone`. Fast-path turns are part of that dialogue, and their actions leave desktop records like any other route. Every request also carries `local_time`, the current local date and time in ISO 8601 with its UTC offset, so the model turns "yesterday afternoon" or "tomorrow at 9" into the user's own times. Nothing else is gathered: no memory, window titles, application paths, configuration, repository content or database content. A shared speaker's request (origin `satellite`) carries no desktop context: instead `shared_speaker_note` (what it may ask for) and `speaker_place`, and its tool snapshot holds only its policy's tools (`voice_link/voice_link.spec.md`).
   When the request carries attachments (typed requests from the web chat, `webchat/webchat.spec.md`, Attachments), the redacted text of the files goes in the request as one `attachments` string (a count line, then each file's fenced text, labelled as data) and the images ride beside it: Claude receives them as image blocks of the user message, Codex as image inputs of the turn and API as data URLs in the user message. The broker never holds an attachment and nothing of one is logged. A service reports `accepts_images`; a request with an image for a service that does not is refused with an explicit message and nothing is sent. A request with attachments is never taken by the fast path.
2. The query thread processes events and runs tools for the active mode until an outcome. With no running service of that mode the reply says so and how to return to local mode.
3. Failures before speech return a short, actionable message through the same delivery helper, never fall back to the local model, never repeat side effects and never switch provider. Each message offers the switch to local mode. A stop command or the chat Stop button cancels the active request and any request waiting for its turn (`runtime.cancel_active_request`); the listener and UI state are restored whatever the outcome. The bridge checks the voice, chat or phone request's own Stop signal before submission, while waiting for a turn, during start-up, before tool execution and before delivery. A stopped request cannot send a new turn, deliver a late answer or leave an unanswered confirmation.

## Voice

By default only finalised, redacted requests reach a bridge. With `early_cloud_requests` explicitly true, Codex, Claude or the configured API may receive a redacted leading wake request and permitted context during judgement. If the user stops or continues speaking, or the judge revises the wording, the provider may already have received the first version. It may use allowance or incur charges, and a replacement can be billed separately. An API sharing the judge's host and port waits for dispatch. Raw audio stays on the PC.

The broker holds tool calls and answers until dispatch within the original deadline. When the listener's judge budget expires, an unchanged literal request keeps its original case and reuses the prepared turn only if the mode and final wording still match. Cancellation discards the unapproved request, including its broker record, without running tools or raising confirmations. While a bridge request is in flight (`runtime.request_active`), a stop addressed to Jarvis cancels it. The intent judge remains a local fast-tier call for other utterances, so automatic wake-word conversation in a cloud mode still includes one small local inference; a bridge removes the local planner, router, enrichment and chat loop, not the judge. The local chat model is never loaded in a cloud mode: the listener does not warm it, and local work that runs on every route (diary summary, graph extraction, meal logging, dictation clean-up) uses the background tier, which resolves to the fast model while a bridge writes replies (`llm/llm.spec.md`).

## Privacy and logging

- Redaction applies to the utterance, shared dialogue, desktop records, tool results, errors and replies.
- Long-term memory is disclosed only when `<mode>_share_long_term_memory` is true and only through the allowed tools. Timers, reminders, lists and notes are disclosed only when `<mode>_share_lists_reminders` is true and only through their tools, when the model calls them. Embeddings and background memory work stay local.
- Logs use `debug_log` for lifecycle and outcomes (process generation, request ID prefix, state, reason code, turn status, declined request method). They never contain utterances, replies, tool arguments, results, window titles, paths or credentials. A child's stderr is discarded.
- No telemetry. The CLI bridges disable analytics for their own children. API mode sends only Chat Completions requests to the configured address.

## Verification contract

After explicit approval, `python evals/probe_bridge_stream.py --live codex claude` checks event order on the installed CLIs. Name only the providers to check. Each name sends one synthetic question with the built-in model defaults, up to three requests in total. The probe budgets 50 seconds plus process cleanup, has no executable tools, uses no personal context, database or audio and suppresses the Settings model cache. Output is limited to the provider, event order and types, known phase and block labels, elapsed milliseconds and whether deltas arrived. The exit code indicates success. Without `--live` nothing starts.

Behaviours that automated tests assert with fake children, a loopback HTTP server and inert tools, for every bridge:

- Local mode starts no process and imports no bridge implementation.
- A cloud mode that is not allowed is never entered at start-up and never switched to; switching cancels the request in flight, stops the old bridge, starts the new one, persists the choice and notifies listeners; a failed start leaves local mode and persists nothing.
- Deterministic commands execute locally with no session; other requests skip the local planner, router and chat loop.
- One isolated session per request; no carry-over with dialogue and desktop-record sharing off; sessions closed afterwards.
- Ownership: wrong session, turn or request ID gets nothing. Stale calls from abandoned turns are refused.
- Unknown, disabled, malformed and out-of-snapshot tools produce no side effect; call-ID and canonical-argument dedupe; uncertain outcomes never replay; process death after a side effect neither replays nor claims success.
- Final success waits for the owning turn's final answer. Only identified PC voice answers may start earlier. Failed streams break off once and cancelled streams retain only heard speech.
- Destructive calls wait for the existing confirmation; denial, expiry and cancellation prevent the action; approval executes the exact stored action once.
- Preflight failures are explicit and start no turn; deadline and cancellation stop the turn.
- Text is silent, voice speaks the accepted answer once, both share dialogue; memory disclosure defaults off; logs exclude content and secrets.
- Shared private turns (`tests/test_private_turn_sources.py`): a turn from a source turned on and shared is shared; one whose source was later turned off, or whose sharing is off, is not; a turn with several sources needs all of them; an unshared source does not hold back another source's turns; unknown-source turns, including legacy web chat rows, are never shared; turns that are not private are unaffected; a cloud reply built on a shared private turn is private with that turn's sources.

## Live desktop edits

Settings sends changed key names after the edit commits. The daemon accepts only recognised live keys. It reloads the saved values under the mode switch lock to avoid replaying an earlier selection. Allowing a provider makes it available without entering it. Use activates an allowed provider. Revoking the active mode selects Local. The active service refreshes changed model and effort settings, restarting just that service if it cannot reconfigure. The mode listener updates the tray after permission changes too. A model belonging to a pending server change waits for the restart.

The first config write resolves shared grants before applying an edit that could allow a new recipient. Disabling a recipient immediately withholds its grants from outstanding calls, including access to recent history and private results.
