# Web Chat Specification

A second chat interface for Jarvis, built on assistant-ui (React, MIT licence) and shown inside the desktop app. It adds a model selector and projects (named groups of chats). The Qt chat window (`src/desktop_app/chat_window.spec.md`) stays; the tray's `Open Chat` entry opens the web chat while `web_chat_enabled` is on and the Qt chat otherwise.

## Principles

- **Off by default.** `web_chat_enabled` is `false`. When it is off, no socket is opened and nothing in this package runs.
- **Offline and local.** The React app is built once into static files shipped with Jarvis. Running Jarvis needs no Node, no CDN and no hosted service (no assistant-ui Cloud). The page loads nothing from the network, and there is no telemetry or analytics.
- **Loopback only.** The server listens on `127.0.0.1` and applies the Memory Viewer's Host and Origin checks to every request. It adds no network exposure.
- **Same text path.** Every message runs through `jarvis.daemon.submit_text_query`, so redaction, the fast path, the one-query-at-a-time lock, central safety and desktop confirmations apply unchanged. The web chat never runs tools itself.
- **Privacy.** Stored messages are the redacted text the dialogue memory holds, never what was typed. The owner can delete a chat or everything, each only after a confirmation. Nothing is sent anywhere.
- **Voice shares the open chat by default.** See **Chats and the shared memory**.

## Where it runs

The server runs in the daemon process, like Phone Access (`remote/remote.spec.md`), because the dialogue memory, the query lock, the reply mode and the local model all live there. It works the same when the daemon is bundled in the desktop app and when it is a subprocess. The desktop app only embeds the page in a `QWebEngineView`.

| Module | Responsibility |
|--------|----------------|
| `jarvis/memory/chat_store.py` | `ChatStore`: projects, chats and messages in the Jarvis database file. Own connection and schema, following `ActivityStore` (`memory/db.spec.md`) |
| `jarvis/utils/local_guard.py` | `refusal(host, origin, sec_fetch_site, host_allowed=...)`: the Host, Origin and cross-site fetch checks shared with the Memory Viewer and phone access |
| `jarvis/tools/step_log.py` | `StepLog`: the in-memory record of tool steps that `run_tool_with_retries` fills and the hub reads (see **Tool steps**) |
| `jarvis/webchat/backend.py` | `DaemonBackend`: the only module that touches `jarvis.daemon`, `bridge.modes` and the LLM backend. Tests replace it with a fake |
| `jarvis/webchat/hub.py` | `ChatHub`: the open chat, mirroring of the dialogue memory into it, query tracking (the request's origin and source, a completion callback), notices, change notification for long polls (and extra change signals from `watch`), the uploads waiting for a request. Phone access shares it (`remote/remote.spec.md`, One hub, two servers) |
| `jarvis/webchat/api.py` | `ChatApi`: every route of the HTTP API below as a function of method, path, query and body, with the surface it serves (`web` or `phone`). The web chat's server and phone access's server both serve it, each behind its own guards |
| `jarvis/webchat/suggestions.py` | The phone start screen's cards: `build_cards`, the generic examples, the card wording read from the fast path's locale file. Pure |
| `jarvis/webchat/mic.py` | `MicSessions`: the page's one microphone recording, its session id, heartbeat watch and release. Records through the dictation engine |
| `jarvis/webchat/uploads.py` | Attachments: telling an upload apart by its content, preparing it for a model, `UploadStore` (in memory only) |
| `jarvis/reply/attachments.py` | `RequestAttachment`: what a request carries, the fence around file text, the note a model reads, the kind-and-size summary that is stored |
| `jarvis/webchat/server.py` | Threaded HTTP server (standard library), routing, guards, static files |
| `jarvis/webchat/static_files.py` | How the built files travel: the assets kept by the browser, text compressed when it is accepted; shared with phone access |
| `jarvis/webchat/identity.py` | The server's per-run identity token and the HMAC proof the desktop window checks |
| `jarvis/webchat/runtime.py` | `start(cfg)` / `stop()`: called by the daemon; starts nothing when disabled. `acquire_hub(cfg)` / `release_hub()`: the one hub and store the web chat and phone access share, started by the first user and stopped by the last |
| `jarvis/webchat/static/` | The built React app. Committed, so a source checkout needs no Node |
| `jarvis/remote/static/` | The same React app built in its `phone` mode for phone access (`remote/remote.spec.md`, The phone app). Committed |
| `webchat-ui/` (repository root) | The JavaScript project: sources, `package.json`, `package-lock.json`, `README.md` with the build steps. It builds two apps from one set of components: the web chat and the phone app (`src/phone/`). Python never imports it and Python tests never need Node |
| `desktop_app/web_chat_theme.py` | Writes the phone palette `webchat-ui/src/generated/theme.css` from `HUD_COLORS`; a test fails when the committed file is stale |
| `desktop_app/web_chat_window.py` | `WebChatWindow`: the window holding the `QWebEngineView`, status page while the daemon is not running |

`jarvis` knows nothing about `desktop_app`.

## Configuration

| Key | Default | Meaning |
|-----|---------|---------|
| `web_chat_enabled` | `false` | Serve the web chat and let the tray open it. Takes effect at the next daemon start (the tray's "Restart Jarvis now" after saving Settings) |
| `web_chat_port` | `8766` | Loopback TCP port, 1024 to 65535 |

A port that cannot be bound prints one warning at start-up and the web chat stays off; the Qt chat and the rest of Jarvis are unaffected.

## Server guards

Applied to every request before routing:

1. `Host` must be a loopback name (`localhost`, `127.0.0.1`, `::1`), or the request gets `403` (stops DNS rebinding).
2. A request carrying `Origin` is served only when that origin is the server itself, and a request marked `Sec-Fetch-Site: cross-site` is refused (stops cross-site requests).
3. A request with a body must be `application/json` (`415` otherwise) and at most 64 KiB (`413`). The one exception is the upload endpoint, which takes `application/octet-stream` up to 10 MiB (**Attachments**) and is checked by exactly the same Host, Origin and fetch-site rules first.

On Windows the socket is bound with `SO_EXCLUSIVEADDRUSE`, so no other socket can take over `127.0.0.1:<port>` and its connections while Jarvis serves it.

Responses carry `Content-Security-Policy: default-src 'self'` (images may also be `data:` and styles inline), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, `Permissions-Policy: microphone=(), camera=(), geolocation=()` (see **Voice input**), and `Cache-Control: no-store` for the API. Static files are served only from the built `index.html` and the `assets/` folder; nothing else on disk is reachable. The built assets are named by their content, so they carry `Cache-Control: public, max-age=31536000, immutable` and the browser keeps them; the page itself is `no-cache`. Text files (`.js`, `.css`, `.html`, `.svg`, `.json` and the like) of 1 KiB or more go gzip-compressed to a browser that accepts it (`Vary: Accept-Encoding`), compressed once and kept in memory until the file changes (`webchat/static_files.py`, shared with phone access). API answers are never compressed or kept.

## Data

Tables in the Jarvis database file (`db_path`), created with `CREATE TABLE IF NOT EXISTS` by `ChatStore`, with deleted rows overwritten (`secure_delete`):

- `chat_projects(id, name, position, created_at)`
- `chats(id, project_id NULL, title, created_at, updated_at, last_mode, last_model, pinned, voice_joins)` with boolean columns `pinned` (default 0) and `voice_joins` (default 1). Opening an existing database adds missing columns with these defaults and keeps all chats.
- `chat_messages(id, chat_id, role, content, ts, source, private, steps, attachments, private_sources)` where `source` is `typed`, `voice` or `confirmed`, `private` marks a turn that quotes a private source (the activity log, the user's documents, a calendar, email, smart home or recalled memory), `private_sources` names the sources a private turn quoted (comma-separated tool names: `activityLog`, `documentSearch`, `calendar`, `email`, `homeControl`, `memorySearch`; empty for a turn that is not private), `steps` holds the reply's tool steps (see **Tool steps**) and `attachments` is a JSON list of `{"kind", "size"}` for what the message carried (kind `image`, `text` or `screenshot`, size in bytes), never a name, a path or any content. A database from before one of these columns gains it when `ChatStore` opens it; gaining `private_sources` sets it to `unknown` on every private row, so those turns are never shared with a cloud provider (`bridge/bridge.spec.md`)
- `chat_state(key, value)`: holds `active_chat_id`

Pinning a chat is not activity: it never changes `updated_at`, so the chat keeps its place in the age groups. A chat with no project is unfiled. Deleting a project keeps its chats and unfiles them. Deleting a chat deletes its messages. A chat's title is the first 60 characters of its first message until the owner renames it (no model call, so `docs/llm_contexts.md` is unaffected); a Rewind that takes that message back takes the title with it, so the new first message titles the chat (a title the owner chose stays). A turn marked `private` keeps its flag and the private sources it quoted, so reopening the chat keeps it out of the diary and sends it off the PC only when `bridge.settings.share_private_turn` allows every one of those sources (`bridge/bridge.spec.md`). Identifiers are random hex strings.

## Chats and the shared memory

Jarvis has one dialogue memory, so exactly one chat is *open*: the one whose turns the memory holds. **Voice joins this chat** defaults to on for each chat, including when the window is closed. A first run opens a chat called "Voice and quick questions".

The sidebar's **Chat settings** can switch off saving new desktop voice exchanges for the open chat. The choice belongs to the chat and persists in the local database. The hub finishes mirroring pending turns before changing it. The preference at the spoken request applies to its reply too, even across separate sync passes. When off, neither turn, its title nor its steps enter chat history. The step cursor still advances. Existing messages, typed requests, phone requests (including speech), announcements and confirmation outcomes are unaffected. This is a chat history choice. Jarvis still uses the same live dialogue memory, diary and sharing rules. Reopening a chat restores only saved messages.

Opening another chat, or creating one, calls `jarvis.daemon.switch_chat_conversation` and is refused with `busy` while a query runs:

1. The outgoing turns the diary has not seen get a diary pass of their own on a worker thread, so nothing is lost, nothing is summarised twice and the switch does not wait for the summary.
2. The memory is replaced by the chosen chat's last 20 turns, redacted again and marked as already summarised. Caches and tool carryover are cleared.
3. `active_chat_id` is stored and the hub mirrors from the cursor the swap returns, so a turn that lands right after the swap (a confirmed action's outcome, say) still reaches the new chat.

At start-up an empty memory gets the open chat's recent turns back the same way, so the model keeps the thread across a restart.

**The model keeps the thread.** While the web chat runs, the open chat's latest 20 turns stay in the reply context however old they are (`DialogueMemory.keep_last_turns`), on the local path and in what the cloud modes are sent (still within their own `*_recent_dialogue_messages` cap). Opening yesterday's chat, reading it for ten minutes and asking a follow-up therefore reaches the model with the thread the page shows. Turns inside the dialogue window (`dialogue_memory_timeout`) are always in context too, and the kept turns stay in memory after a diary pass. Opening a chat restores each private turn with the sources it recorded, so it reaches a cloud provider only while those sources are turned on and shared at the time of the request. Only the text thread is kept: a private turn (one that quotes the activity log, the user's documents, a calendar or email) follows the dialogue window, so one private reply does not make the rest of the chat private, and after an idle window a request still starts a new conversation (no tool carryover, fresh caches, `reply/reply.spec.md`). Voice shares the open chat, so a spoken request sees the same thread. When the web chat is off, or stops, the dialogue window alone applies.

Subject to the chat's voice preference, the hub mirrors the turns the memory gains into the open chat (`DialogueMemory.messages_after`), exactly as Phone Access does. Typed replies, voice turns and the outcome of a confirmed action therefore all land the same way, once. A turn mirrored while a typed request is in flight is `typed`; a lone assistant turn after an assistant turn is `confirmed`; otherwise a turn is `voice` unless it follows a user turn, whose source it shares. Local notices (busy, no reply, stopped, not ready) are shown but never stored. A notice belongs to the moment it happened: it is dropped when another chat opens and once a turn newer than it is stored in the open chat, so a stale one never stays pinned below later turns.

## Models

The composer has three separate dropdowns. In a narrow thread they occupy their own row above the attachment and send controls.

1. **Mode** uses the same single-choice dropdown as model and effort. Local is always available. Codex, Claude and API appear only when allowed in Settings (`bridge.modes.enabled_modes`). The menu describes which requests go to the cloud and the selected cloud provider says "cloud" even with the menu closed. The picker is hidden while no cloud mode is allowed.
2. **Model**: the models of the active mode only.
   - Local: every offered chat model (`OFFERED_CHAT_MODELS`), disabled with "Not installed" when the runtime does not report it (`list_models`, cached for 30 seconds), plus the current one when it is not on the list. On an OpenAI-compatible provider only the current model is listed and it cannot be switched.
   - API shows the configured display name and model only. It offers no model or effort change and never exposes the address or key. The phone uses the same models and keeps its mode switch.
   - Claude or Codex: every model its bridge reports for this account (`bridge/bridge.spec.md`, Cloud models), with the runtime's description as secondary text. A Claude model is named with its version ("Sonnet 5.5", "Haiku 4.5"), taken from the runtime's own description, because Claude Code's display name is only the alias. Until the bridge has reported its models the picker reads "Checking the Claude models". The models of a mode that is not active are never listed, because that would mean starting its bridge; choosing the mode starts it and the list appears when its check finishes.
3. **Effort**: see below.

**Stop.** The stop button in the message box calls `POST /api/stop` (`cancel_active_chat_query`). In Local mode that ends the work itself: the engine stops at its next step and the model call in flight is dropped, so the model stops generating and the chat accepts the next message at once (`reply/reply.spec.md`, Stopping a reply). A tool that is already running finishes first. In a cloud mode the bridge request is cancelled (`bridge/bridge.spec.md`).

Choosing a reply mode calls `bridge.modes.switch` (a mode that is not allowed is refused, a request in flight is cancelled, the choice is persisted, as the tray does). Choosing a local model while in a cloud mode returns to Local first.

**Effort.** A separate menu beside the picker, shown only while a cloud model that reports effort levels is selected, lists exactly the levels that model offers, which differ per model and per runtime (for example Codex's `ultra`, or none at all for Claude's Haiku, which then has no menu), named "Extra high" for `xhigh` and so on, with a runtime's description as secondary text. Choosing a model keeps the current effort when the new model offers it, otherwise uses the model's default. Both are changed with `daemon.set_cloud_model` for the whole assistant, voice included, and saved (`claude_model`, `claude_effort`, `codex_model`, `codex_reasoning_effort`); the other cloud mode's choice is untouched. It is refused while a query runs.

Choosing a local model (`jarvis.daemon.set_local_chat_model`) changes it for the whole assistant, voice included, and saves `ollama_chat_model`, because one model is loaded and shared. It is refused while a query runs, on a model Jarvis does not offer, on one that is not installed and on a provider other than Ollama. The daemon's settings, the voice listener's and the reply-mode registry's are replaced, the new model is warmed and the old one released unless the fast tier, the tool model or embeddings share it.

Each chat **remembers** the mode and model that last answered it (`last_mode`, `last_model`). Opening a chat never switches anything: when they differ from the current ones the page shows "This chat last used X" with a **Switch back** button, so opening an old Claude chat can never send voice or typing to the cloud on its own.

## HTTP API

All JSON. Errors are `{"error": "<code>"}`.

| Method and path | Body | Result |
|-----------------|------|--------|
| `GET /api/state` | | `ready`, `state`, `busy`, `active_chat_id`, `mode`, `model`, `cloud` |
| `GET /api/models` | | `mode`, `current`, `switchable`, `models`, and `cloud` (the active cloud mode's model, effort, `ready` and `models` with their `efforts`, or `null` in local mode) |
| `GET /api/suggestions` (phone only) | | `cards`: at most 6 of `{kind, text, action}` for the start screen (see Start screen); never fails, a backend that cannot say gives the generic examples |
| `GET /api/library` | | `projects`, `chats` (newest first, each with `pinned` and `voice_joins`) and `active_chat_id` |
| `GET /api/search?q=<text>` | | `{"results": [{"chat_id", "message_id", "snippet", "ts"}]}`: chats with a message containing the text (see **Search**); `400` for a blank query or one over 200 characters |
| `POST /api/projects` | `{"name"}` | `201` the project; `400` for an empty name |
| `PATCH /api/projects/<id>` / `DELETE` | `{"name"}` | Rename / delete (chats are unfiled); `404` unknown |
| `POST /api/chats` | `{"project_id"?}` | `201 {"chat"}` and opens it; `404` unknown project, `409` busy, `503` not ready |
| `GET /api/chats/<id>` | | `{"chat", "messages", "has_earlier", "has_later"}`, each message with `id`, `role`, `text`, `ts`, `source` and `steps`, oldest first: every message, or a page (**Long chats**) with `?limit=N` (1 to 200): the newest N, with `&before=<message id>` the N just before that message, or with `&around=<message id>` the N around it; `has_earlier` and `has_later` say whether the chat goes on before and after what came back. `400 bad_page` for anything else (not a number, a limit outside 1 to 200, `before` with `around`), `404` unknown |
| `PATCH /api/chats/<id>` | `{"title"?, "project_id"?, "pinned"?, "voice_joins"?}` | Rename, move (`null` unfiles), pin or unpin, or choose whether voice joins this chat. Both flags require booleans (`400` otherwise). Only the web surface accepts `voice_joins` (`404` on the phone); `404` unknown chat or project |
| `DELETE /api/chats/<id>` | | Delete; `409` when it is the open chat and Jarvis is busy |
| `POST /api/chats/<id>/open` | | `{"chat"}`; `404` unknown, `409` busy |
| `POST /api/chats/<id>/rewind` | `{"message_id", "newest_id", "text"?}` | Ask a stored message of the open chat again, as it was or as `text` (**Edit, Ask again and Rewind**); `newest_id` is the newest stored message the page shows: `202 {"query_id"}`; `400` `bad_message` or `bad_newest` (not a number), `bad_text` (blank or over 4000 characters) or `not_user` (a reply), `404 unknown` chat or message, `409` `not_open`, `changed` (the chat's newest message is not `newest_id`), `busy` or `out_of_step`, `500 not_taken_back` (the store could not remove them; nothing changed), `503` not ready |
| `POST /api/chat` | `{"text", "attachments"?}` | Send to the open chat (starting one when none is open): `202 {"query_id"}`, `409` busy, `503` not ready, `400` empty or over 4000 characters or `bad_attachments`; attachment refusals are listed under **Attachments** |
| `POST /api/attachments` | raw bytes, `application/octet-stream` | Check and hold an upload for the next message: `201 {"id", "kind", "size"}` (never the content) or a refusal |
| `POST /api/attachments/screenshot` | `{}` | Capture the screen through the screenshot tool and hold it the same way |
| `DELETE /api/attachments/<id>` | | Drop a waiting upload (always `200`) |
| `GET /api/attachments/support` | | What attaching can do now: `images` and `screenshot` (each `{"ok", "reason"}`) and the `limits` |
| `POST /api/stop` | | `cancel_active_chat_query` |
| `POST /api/model` | `{"kind": "mode"\|"local"\|"cloud", "value", "effort"?}` | Switch a reply mode, a local model, or the active cloud mode's model (and optionally its effort); `409` with the reason (`not_enabled`, `busy`, `not_installed`, `not_ready`, `not_offered`, `effort_unsupported`, ...), `400` malformed |
| `POST /api/clear` | `{"confirm": true}` | Delete every project, chat and message and empty the conversation |
| `GET /api/mic` | | `available`, `reason` (`null`, or one of the refusals under **Voice input**) and `max_seconds` |
| `POST /api/mic/start` | | `{"session", "max_seconds"}`; `409 busy`, or `503` with the reason (`disabled`, `unavailable`, `not_ready`, `microphone`) |
| `POST /api/mic/heartbeat` | `{"session"}` | `{"state"}`: `recording`, or `full` once the length cap is reached; `404 unknown` when the recording is gone |
| `POST /api/mic/stop` | `{"session"}` | `{"text"}` after the audio is transcribed (empty when nothing was heard); `404 unknown` |
| `POST /api/mic/cancel` | `{"session"}` | `{"ok"}`; releases the microphone, safe to repeat |
| `GET /api/poll?rev=<rev>&after=<id>` | | Long poll (25 s): the changed snapshot |
| `GET /api/identity?nonce=<hex>` | | `{"proof"}`: HMAC-SHA256 of the nonce (32 to 128 lowercase hex characters, `400` otherwise) keyed with the server's identity token |

A `session` is the 32-character lowercase hex id `start` returned (`400 bad_session` otherwise).

The poll snapshot carries `rev`, `library_rev` (bumped when a title, project or chat list changes), `live_steps` (**Tool steps**, While Jarvis works), `history_rev` (bumped when stored messages of the open chat are taken back by a rewind; every page then reloads the chat), `ready`, `state` (`thinking` while a typed request runs), `busy`, `busy_query`, `active_chat_id`, `chat`, the open chat's `messages` after `after` (`id`, `role`, `text`, `ts`, `source`, `steps`, `attachments`; never the private flag), `notices` (the ones not yet overtaken by a newer stored turn, each with its `ts`), `mode`, `model` and `cloud`.

### Two surfaces

`ChatApi` serves the routes above to two callers. The **web** surface is this server: loopback guards, no tokens and no suggestions route. The **phone** surface is Phone Access's server (`remote/remote.spec.md`): the same routes behind its private-network, Host, Origin and device-token checks, with origin `phone` on every request, and without `POST /api/clear`, `POST /api/attachments/screenshot`, `GET /api/identity` and the `/api/mic/*` routes, which answer `404`. Its `POST /api/chat` and `POST /api/chats/<id>/rewind` also take `"speak": true`, and its poll snapshot carries the extra `phone` object. A route changes in one place for both.

## The page

The page follows the server. An assistant-ui `ExternalStoreRuntime` holds the open chat's messages, which the server owns; the thread list comes from the library. A long poll waits on `rev`, reloads the open chat when `active_chat_id` changes and the library when `library_rev` changes, and backs off (1 s doubling to 15 s) while Jarvis cannot be reached. Sending shows the message and a thinking placeholder at once; the stored reply replaces them. A busy, stopped or failed request leaves a local line in the thread, placed by its time among the stored messages; a stopped or failed one is shown first as the message the owner sent (the redacted words the request carried, never stored). Stop gives the message box back at once, as the desktop chat does: the placeholder goes, the owner's words stay, and the stopped line takes their place when the server reports it. A message Jarvis was too busy to take, or could not take yet, goes back into the message box unless the owner has started another one; attachments it carried were used up and the page says to attach them again. Spoken turns use assistant-ui's voice message style. Replies render Markdown (headings, lists, tables, task lists, quotes, inline code and code blocks with their language and a **Copy code** button, coloured by the page's own small scanner (`highlight.ts`: comments, strings, numbers, keywords and called names for the common languages, nothing beyond 20,000 characters, in palette colours that stay readable on the block in both looks)) as elements, never as HTML: HTML in a reply is shown as the text it is; only a web or mail address (`http`, `https`, `mailto`) becomes a link, which opens outside the chat (a new tab, or the default browser from the desktop window), and any other address (a file, a protocol handler, a path on the page's own server) stays text; an image is shown as a link to its web address, or as its description, and never fetched, so nothing in a reply can make the page contact anything; nothing in a reply (a heading, a footnote) gets an id that could clash with the page's own. Code is shown exactly as written: inline code is found as CommonMark finds it, so a backslash inside it is just a backslash (`C:\Users\me\` keeps its last one) and code takes its place before links and emphasis do; fenced and indented blocks keep their backslashes (an indented block inside a list, and inline code broken across lines, are drawn as the library draws them); in a table's row an escaped pipe in code is the pipe, as GitHub's tables have it. A GitHub alert (`> [!NOTE]`) is a quote under its label. A reply the page cannot draw shows its words as plain text in its place; the rest of the page carries on.

**Long chats.** A chat can hold thousands of turns. The page opens a chat on its newest 50 messages (`GET /api/chats/<id>?limit=50`) and puts the 50 before the first one shown in front of them when the top of the conversation comes into view, or when **Load earlier messages** is pressed, keeping the reading position. It holds at most 300 messages of a chat at once: going further back lets go of the newest ones, and the page then shows "You're reading earlier messages" with **Back to the latest**, which reopens the newest 50. While it holds no newest message the poll asks for no new turns and no notices are shown; sending a message goes back to the latest first. One new turn redraws only that turn: the page builds each message's thread object once and keeps it while the message is unchanged.

**Staying in step.** The owner acts while the poll is in flight, so the page never trusts a snapshot over something it has just done (`webchat-ui/src/sync.ts`, no React, covered by `sync.test.ts`):

- The poll asks for no messages until a chat is loaded (the chat's own page brings them), so nothing is sent twice.
- Only the latest chat load applies, so clicking chat A and then quickly B cannot leave A on screen while the server has B open (and a typed message goes to the chat shown). While the owner's own switch is in flight, and for polls sent before it finished, the snapshot's open chat is ignored and a fresh poll follows; a switch the owner did not make (voice, tray) is followed as before.
- The library revision is recorded only after the library was fetched, so a failed fetch is retried and the sidebar cannot stay stale.
- The thinking placeholder is cleared on "not busy" only from a poll made after the send was confirmed, or when a reply newer than the message is stored, so a snapshot taken before the server had the request cannot make the owner's message vanish. A poll that cannot be trusted is replaced by a fresh one.

**Source of the chat components.** The thread, composer and thread list are assistant-ui's own source, copied into `webchat-ui/src/components` with the `assistant-ui` CLI **0.0.121** (`add thread thread-list markdown-text model-selector`) against `@assistant-ui/react` **0.15.25**, then edited: trimmed of tool and reasoning groups (a tool call is drawn as a single `ToolStepRow`; the attachment chips are assistant-ui's, trimmed and restyled, and the Screenshot button is ours), feedback and branching, with its edit composer kept for **Edit** and a note of what sending does, styled by each surface, with a notice line, a slot for the picker and a "Move to project" menu item. The pristine copy is the git commit `a1b2540`; `git diff a1b2540 -- webchat-ui/src/components` is the local change set to compare with upstream when pulling improvements. Written for Jarvis: the API client, the sync logic, the tool step row and its wording (`steps.ts`, `components/ToolSteps.tsx`), the runtime wiring, the projects sidebar, the confirmation dialog, the model picker (Radix menus; assistant-ui's model selector is no longer used) and the Markdown text (`components/markdown-text.tsx`, on markdown-to-jsx with the classes of assistant-ui's Markdown component, which kept a much larger parser in the page). `webchat-ui/README.md` lists every file's origin and the update steps.

**Projects.** A sidebar groups the chats under projects (collapsible, remembered in the browser's storage when it allows) with the unfiled chats below. Projects are created, renamed (inline) and deleted (a second tap confirms; chats stay) from the sidebar; deleting a chat from its menu opens a dialog that names the chat and says its messages are removed for good, and "Delete everything" in Chat settings opens a dialog that says how many chats and projects go, that the diary is kept, and enables its button only once the owner has typed the confirmation word (`POST /api/clear`); Esc, Cancel and the close button leave without deleting; a chat moves with its menu ("Move to ..."); each project has a button for a new chat inside it. A search box filters chats by title.

**Presence.** The header holds the sidebar toggle, chat title and a polite status region. Online shows a small dot and a screen reader label. Thinking, Speaking, Listening, Taking dictation, Busy, Starting and Offline always show their text too. Starting and Offline also show a banner.

**Narrow windows.** Below 768 px the chat list starts closed and, when opened, is an opaque overlay on top of the chat with a dimmed backdrop; a click on the backdrop, Esc or choosing a chat closes it. At 768 px and wider it is a column beside the chat and starts open. The chat title truncates before the status.

**Chat list order.** Pinned chats come first, in a **Pinned** group at the top of the sidebar, listed there and nowhere else. The other chats, inside each project and among the unfiled ones, sit in **Today**, **Yesterday**, **Previous 7 days**, **Previous 30 days** and **Older** groups by `updated_at`, newest first, by the browser's local calendar day (so a chat from 23:50 is "Yesterday" at 00:10). Empty groups are not shown. Pin and Unpin are in each chat's menu (`PATCH /api/chats/<id>`); the project's count includes its pinned chats.

**Timestamps.** Every stored message shows its time, small and subdued, under the message (the browser's locale and 12 or 24 hour convention), with the full date and time as the hover title. A line with the day (the browser's own word for today and yesterday, otherwise the date, with the year only when it is not the current one) separates messages sent on different days, and breaks a run of voice messages. Local notices carry no time.

**Search.** The sidebar search box matches chat titles immediately (from the library) and message text through `GET /api/search` once typing has paused (250 ms, at least two characters). Results are chats, each with a short snippet around the newest matching message and the match marked; a title match with no message match shows the title alone. Opening a result opens the chat on the stretch around that message (`?around=`) and scrolls to it, marking it for a moment. Server side, `ChatStore.search_messages` compares the text as a plain, case-insensitive substring in any script (the query is a bound parameter, so `%`, `_` and quotes mean themselves), returns one hit per chat, most recently active chats first, at most 30, and logs only the number of chats found, never the text searched. The search sees only what the store holds, which is already redacted.

**Keyboard shortcuts.** `shortcuts.ts` decides, the page performs; no plain letter is ever taken, so typing is never captured (`?` and `/` only outside text fields, the up arrow only in an empty message box). The Ctrl (Cmd) ones work with focus in the message box too.

| Keys | Action |
|------|--------|
| Ctrl+K (Cmd+K) | Open the chat list if hidden and focus the search box |
| Ctrl+N (Cmd+N) | New chat |
| Ctrl+B (Cmd+B) | Show or hide the chat list |
| / | Go to the message box, only when focus is not in a text field |
| ↑ | In an empty message box: edit the last message the owner sent (**Edit, Ask again and Rewind**) |
| Esc | Stop a running reply. Not taken while a dialog, menu or the narrow chat list overlay is open, or while focus is in the search box (where it clears the search, then leaves it) or another text field. The message box stops the reply itself and marks the key as handled |
| ? | Show the list of shortcuts, only when focus is not in a text field. Ctrl+/ (Cmd+/) also works in text fields. The list is available in Chat settings. The list also names the message box's own keys: Enter sends, Shift+Enter starts a new line |

Browsers keep some combinations for themselves: in an ordinary browser tab Ctrl+N opens a new window before the page sees it. In the desktop app's window (`QWebEngineView`) the page receives it.

**Look.** `webchat-ui/src/web.css` gives the desktop web chat warm neutral surfaces, plain replies, subdued user bubbles and colour for meaning, including status, syntax and focus. The phone alone loads the generated HUD palette. Icons are bundled (`lucide-react`), fonts are local system fonts, scrollbars are slim and animations respect reduced motion.

**Chat settings.** The sidebar offers Appearance, Voice joins this chat, keyboard shortcuts and the guarded Delete everything action. Appearance is the same Light, Dark (default) or Match system choice as in General. The server marks the HTML with the saved choice and a fresh page key independent of its daemon identity. A local script applies it before styles or React render, including the system preference. On first use only, an existing browser choice is imported if no desktop choice has been made. The browser entry is removed after success. A deliberate switch to Dark leaves the sparse appearance key absent and marks the choice made.

Only the loopback web server offers `/api/appearance`. GET returns just the preference. POST accepts exactly the page key, the intended appearance and the value it replaces. It also requires an exact matching Origin, Host and bound port, and the usual JSON and request guards. Stale pages cannot overwrite a later preference. Visible pages follow changes, and Match system also follows changes to the local colour scheme. The phone keeps its own appearance. No login, API key, sharing or arbitrary setting can be changed here.


**When something goes wrong.** While Jarvis cannot be reached the page says so above the chat, keeps trying (the back-off above) and offers **Retry now**, which tries at once. A refusal or failure of something the owner did is said in a message near the top of the page that goes by itself after 8 seconds or with **Dismiss**. A part of the page that breaks is replaced by "The chat page hit a problem" and **Reload the page**, never a blank page; nothing is reported anywhere.

**Accessibility.** Every control has a name a screen reader reads, and the message actions stay in the page for the keyboard (**Edit, Ask again and Rewind**). A skip link, the first thing Tab reaches, goes to the message box. A reply that lands, or a notice, is read out politely (`components/ReplyAnnouncer.tsx`): the history a chat opens with and earlier pages are not. The presence line and the thinking indicator are status regions. In Windows high contrast the owner's bubbles, the message box, the step badges and code blocks keep an outline, and the message actions are always drawn.

**No outside calls.** The page calls only its own origin. `tests/test_webchat_bundle.py` fails if the build or the copied source names an outside address, a hosted service (assistant-ui Cloud included) or any analytics, beacon, socket or event-stream use.

Desktop confirmations still appear as the desktop dialog, as in the Qt chat, whether the daemon is bundled in the desktop app or runs as its subprocess (`desktop_app.spec.md`, Action Confirmation Dialog). A daemon the desktop app did not start has no dialog and refuses those actions. The reply reads "Please confirm on your desktop" and the outcome arrives as a normal assistant message.

## Edit, Ask again and Rewind

The desktop chat's Rewind (`desktop_app/chat_window.spec.md`) in the web chat: a message the owner sent is asked again, as it was or reworded, and it and everything after it are replaced by the new exchange.

- **Edit** is on each of the owner's messages, typed or spoken. It opens the message in a box in its place (Enter or **Send** sends, Esc or **Cancel** leaves it as it was) with a line that says what sending does: Jarvis answers the new wording in place of its last answer, or forgets the N stored messages after this one. A message that was never stored (one whose request failed or was stopped, shown with its notice) is sent as edited as a new message.
- **Ask again** is on the latest reply when the owner's message before it is stored and carried no attachment (attachments belong to the one message that carried them, **Attachments**). It asks that message again as it was.
- **Copy** is on every message, the owner's and Jarvis's. The actions stay in the page, so the keyboard reaches them; they are drawn on the latest reply and on any message the pointer is over or that holds focus, and always on a touch screen. Edit and Ask again are not offered while a request runs, while Jarvis cannot be reached, or while the page shows an earlier stretch of a long chat (**Long chats**): everything after the message goes, so the page offers them only while it shows all of it; ↑ then edits nothing.

**On the server.** `POST /api/chats/<id>/rewind` is refused unless the chat is the open one, the message is in it and is the owner's, the chat's newest stored message is the `newest_id` the page names (so nothing goes that the page has not shown, a turn that arrived since by voice or from another page included; otherwise `changed`), Jarvis is ready and no typed request is in flight. The hub includes unsaved desktop voice turns still in live memory when aligning the rewind position, using their timestamps in memory only. Their private source restrictions apply and they stay out of the database. The hub passes the aligned turns and the point to `jarvis.daemon.rewind_chat_conversation`, which works under one hold of the query lock, so no voice or typed request runs in between, and checks and changes the conversation in one step under the memory's own lock (`DialogueMemory.take_back`), so an announcement (a timer or reminder, which needs no query lock) landing meanwhile is never taken back in place of one of the chat's turns:

1. Checks that the conversation holds the chat's newest turns (the memory mirrors the open chat; a turn the memory holds may be redacted once more, as when a chat is opened again). When it does not, it changes nothing and the request is refused with `out_of_step`; the page then says to try again (an announcement landing meanwhile clears on the next try) or to send it as a new message.
2. Drops the turns from the point on. When none of the memory's turns come from before the point (the message is older than the memory holds), the memory gets the chat's last 20 turns before the point instead, redacted again and counted as summarised, with each private turn's sources, as opening the chat does. The turns taken back never get a diary pass of their own; a diary pass that already ran keeps them, as in the desktop chat. Caches and tool carryover are cleared.
3. Runs the words as a fresh query through the text path (redaction, the fast path, central safety, confirmations), with the request's origin (`phone` from a phone).

Between steps 2 and 3 the hub removes the message and every later one from the store (`secure_delete`, all or nothing), mirrors from the cursor the rewind returned, forgets steps and notices of the replies taken back, and bumps `history_rev`. When the store cannot remove them, the daemon puts the conversation back as it was (`DialogueMemory.put_back`: a turn stored meanwhile stays after it, newer than the cursor, and what a diary pass marked summarised meanwhile stays so), nothing is asked and the request is refused with `not_taken_back`. The new turns land as a typed request's do. A stored message holds the redacted text, so asking again sends what the model saw the first time.

**On the page.** The message and what followed leave the thread at once and the words show as being sent; a refused rewind puts them back and says why, once (a rewind refused before anything changed leaves no notice line: its answer tells the page), showing the chat as it now is (after `changed`, with what arrived since), and an edit's new wording goes back into its box. Another page or the phone showing the chat reloads it when `history_rev` changes.

## Tool steps

Ahead of a reply's text the page shows the tool calls Jarvis made for it as compact lines with a status badge: what was done ("Opened Word", "Set the volume to 30%", "Searched the web"), what it found when the tool says so ("· 3 results"), and, beside it, how the call ended when it did not simply work ("· Didn't work", "· Outcome unknown", "· Not allowed", "· Waiting for your confirmation"), so a step that needs the owner stands out without opening anything. More than three steps fold into one line ("4 steps", "4 steps · 1 didn't work or weren't allowed", "… · waiting for your confirmation") that opens to them. They appear on every route, because every executed call goes through one place.

**One place sees every call.** `run_tool_with_retries` (`tools/registry.py`), the same function the journal of `routines/routines.spec.md` is fed from, leaves a step in `tools/step_log.py` (`StepLog`, in memory only, bounded) for each call that went through central safety: the fast path, the local loop and planner, tool-model mode, the cloud bridges, approved confirmations and each step of a routine. Its status is `done`, `failed` (the tool returned an error), `unknown` (an action may still complete), `declined` (central safety denied it, or the desktop dialog it needs is not available) or `waiting` (it asked for a yes; once approved it runs through the same function and leaves a step for that outcome). An unknown tool, `routineControl`, `stop`, `toolSearchTool` and `refreshMCPTools` leave nothing.

**Wording.** A step holds the tool name, the status, a label and an optional summary, never the arguments, the result or the error text of the call.

- The default label is the tool's identifier read as words (`systemVolume` is "System volume"; an MCP tool is named by its own part), so no phrase list or language pattern is involved.
- A tool may word its own step with `Tool.step_note(args, result) -> StepNote(label, summary)`. It is asked only for a call that succeeded; every other status keeps the default label. The built-in notes name what was done in the owner's terms (an app's friendly name, a volume percentage, a result count) and nothing a tool spec keeps out of results: no paths, addresses, window titles, track names, queries or window handles.
- The step log is the last line of defence: a label or summary of more than one line is cut to one (80 and 160 characters), and one that contains a path, an address or an e-mail address is dropped (the label becomes the default one). A note that raises is ignored.

**Belonging to a reply.** Steps are numbered. The hub keeps a cursor, and the assistant turn it mirrors takes every step after the cursor that was recorded no later than the turn, so a typed request, a spoken one and the outcome of a confirmed action each get exactly the steps made for them (the waiting step stays with the reply that asked, the done step arrives with the outcome). The cursor moves when a chat is opened or created and when a request ends without a reply (stopped, failed, not ready), so those steps never turn up under the next reply; a request that is merely busy leaves it alone. Local notices never carry steps.

**Private turns.** A reply that quotes the activity log keeps the tool and status of each step but takes the default label and no summary, so nothing the tool found is stored.

**Storage.** Each message has a `steps` column (JSON, empty when there are none), added to databases made before it with `ALTER TABLE` when the store opens. Steps are stored only on assistant messages, survive reloads, and are deleted with their chat (`secure_delete`).

**Page.** The server sends `steps` (a list of `{tool, status, label, summary}`, empty for the owner's messages) with every message in the poll and in `GET /api/chats/<id>`. The page turns them into assistant-ui tool-call parts ahead of the reply's text (`conversion.ts`), each already finished so the thread never shows one running, and draws each with `ToolStepRow` and a reply's run of them with `ToolStepGroup` (`components/ToolSteps.tsx`), in the normal and the spoken message style. The wording of how a step ended lives in `steps.ts`; the label and summary are the server's.

**While Jarvis works.** While a typed request (from the page or a phone) is in flight, the poll snapshot carries `live_steps`: the steps taken for it so far, the same ones its reply will be stored with, as `{tool, status, label}` only (what a tool found arrives with the reply). A new step wakes the long poll. The page that sent the request shows them in its thinking placeholder above **Thinking**, so a long request shows its progress; once the reply lands they are its stored steps and `live_steps` is empty again.

## Start screen

The desktop web chat shows one centred time-of-day greeting (morning, afternoon or evening by the browser's local hour) above the message box. It neither fetches nor displays suggestions, logos or shortcut hints.

**Phone only.** The phone shows up to four cards below its greeting. The cards come from `GET /api/suggestions`, built by `suggestions.build_cards` with no model call, in this order:

1. **Routines** (`routines`, the live set in `routines/store.py`), at most three, by name.
2. **Workspaces** (`windows_workspaces`), by name, up to four owner cards in all; offered only while `windows_tools_enabled` is on, as the fast path is.
3. **Generic examples** (what is using the most RAM, set the volume, search the web, ...), filling the remaining places up to six, so there is always room for them.

**Behaviour.** A routine or workspace card **sends** its text at once, because it is a complete command. An example card **fills the composer** and focuses it, because it may need a detail and a click should never change a setting unseen. A card never sends while Jarvis is busy or unreachable. Both go through the normal text path, so redaction, central safety and any confirmation apply to a card exactly as to typing.

**Wording.** An owner card's text is a template from the `suggestions` block of the fast path's locale file (`fastpath/phrases/<language>.json`, `{name}` filled with the name as the owner wrote it, so the fast path runs it as a whole-utterance command and a test checks that it does). The language is the first of `fast_commands_locales` that has the block, else English. The generic examples and the greeting are interface text in the page and `suggestions.py`; nothing in the code matches language patterns.

**What reaches the page.** Names only. Steps, arguments, paths, URLs, aliases and labels never leave `backend.suggestion_sources`, a name over 60 characters, empty or not printable is dropped, and names are not logged (`webchat` debug logs record card counts).

## Voice input

A microphone button beside Send in the message box. One click starts recording, another click (or Esc) stops it, and the words are added after what is already typed, for the owner to read, edit and send. They are never sent on their own. While recording the button turns into a stop button and shows the elapsed time against the cap (`1:05 / 2:00`); while the audio is being written out it shows a spinner.

**Jarvis records, not the page.** The recording and the speech recognition run in the daemon, with the dictation engine and the Whisper model Jarvis already loaded (`dictation/dictation.spec.md`, Capture for a caller). The page never calls `getUserMedia` or a browser speech API and never asks for a permission, and every response carries `Permissions-Policy: microphone=(), camera=(), geolocation=()`, so neither a browser nor the desktop window's embedded Chromium has anything to ask. `tests/test_webchat_mic_page.py` fails if the page source names a browser audio or speech API.

**As hold-to-dictate does.** While recording, the voice listener is paused and the face shows dictation, the start and stop beeps play, the orb follows the microphone's loudness, and the custom dictionary and filler removal settings apply. Nothing is pasted into another program and nothing is added to the dictation history.

**One recording at a time, owned by its page.** `start` returns a random session id that the page must present to heartbeat, stop and cancel; another page, tab or program cannot end or read the recording. The page sends a heartbeat every 2 seconds. With none for 6 seconds (the page closed, crashed or lost the connection) the daemon cancels the recording and releases the microphone without transcribing anything; a page that is closing cancels at once. The length is capped at 120 seconds: the engine then releases the microphone and keeps the audio, the next heartbeat reads `full`, and the page stops the recording, adds the words and says it reached the longest recording. Stopping the web chat or the daemon releases the microphone too.

**Refusals.** The page says why in plain words and starts nothing:

| Reason | When |
|--------|------|
| `busy` | A request is running, Jarvis is listening for one or speaking, or another dictation or recording is open |
| `disabled` | `dictation_enabled` is off in Settings |
| `unavailable` | There is no dictation engine (no audio backend or hotkey library) |
| `not_ready` | The speech model is still loading |
| `microphone` | The input device could not be opened |

`disabled` and `unavailable` are shown before the first click, as a disabled button with the reason; the others are said when the button is used.

**Privacy.** The transcript is returned in the response to the `stop` request of the page that holds the session and goes nowhere else: it is not stored in a chat, not in any poll snapshot, not in the dictation history and not in a log. Debug logs record that a recording started, stopped (with its length in seconds), was cancelled or was refused (with the reason), never text. The audio stays in memory until it is transcribed or discarded.

## Attachments

A message can carry attachments: **drag and drop** onto the page, **paste** from the clipboard, the **paperclip** button, and the **Screenshot** button. At most 4 per message, at most 3 of them with an image.

| Kind | Accepted | What the model gets |
|------|----------|---------------------|
| `image` | PNG, JPEG, GIF (first frame) and WebP, up to 10 MiB and 50 million pixels | One JPEG scaled down (never up) to the screenshot tool's longest edge (`MAX_IMAGE_EDGE`). Re-encoding drops embedded metadata such as location, and transparent areas are flattened onto white |
| `text` | Text in UTF-8, UTF-16 (with a byte order mark) or the Windows code page (plain text, Markdown, code, CSV, JSON and the like), up to 1 MiB; PDF up to 10 MiB, its text read locally with `pypdf` (first 100 pages, 6 seconds) | The text, capped at 20,000 characters (a cut is marked) and fenced as untrusted file data |
| `screenshot` | The screenshot tool's own capture of the monitor the owner is looking at (`screenshot.spec.md`) | That tool's image and its fenced OCR text |

**Upload.** The page sends the bytes of the file to `POST /api/attachments`; no name, path or declared type is read from the request, and the answer carries only an `id`, the kind and the size. What a file is comes from its content: image signatures, then `%PDF-`, then text that decodes cleanly with almost no control characters. A file renamed to look like something else is judged by what it is, and a binary of any kind is refused. Refusals carry a reason the page words: `empty` (400), `too_large` (413, also for a body over the 10 MiB upload limit), `unsupported` (415, not an image, PDF or text), `unreadable` (422, damaged), `no_text` (422, a PDF with no text layer), `encrypted` (422), `too_many` (409, more waiting or on one message than allowed), `unknown_attachment` (404, expired or already used). The page also checks the size before sending.

**Held in memory only.** An upload waits in the hub's `UploadStore` (at most 8, unclaimed ones forgotten after 15 minutes), is handed over once, to the request that names its id, and is forgotten when its chip is removed or the history is cleared. It is never written to disk and never logged: debug logs record only counts and sizes. A request naming an unknown id is refused whole (`404 unknown_attachment`) and takes nothing.

**What is stored.** The user message in the open chat records `attachments` as kind and size, so reopening the chat still shows that something was attached. Neither the content nor the name is kept: the dialogue memory, the diary, the graph, tool carry-over and this chat's history hold only the words the owner typed.

**What the model reads** (`reply/reply.spec.md`, Attachments). The request goes through `submit_text_query` with its attachments, and a request that carries any is never taken by a deterministic fast command, because its words are about what is attached. Attached content counts as outside content, as a tool result does, so routine changes are refused after it (`routines/routines.spec.md`).

- **Local:** a note ("The user attached ...") and the fenced text follow the request in the message the model reads, for that reply only; images are sent as that message's `images` to a model that can see them. When the chat model reports no vision, an **image** is refused with `409 no_vision` and the page says so; a **screenshot** still goes, as its OCR text alone, because the text answers the question without sight. Nothing is silently dropped.
- **Cloud modes:** the redacted text goes in the request JSON (`attachments`), and images go as image blocks of the user message (Claude), image inputs of the turn (Codex) or data URLs in the user message (API), exactly as a tool's image reaches them (`bridge/bridge.spec.md`). A mode whose bridge reports no image support refuses a request with an image (`409 cloud_no_images`, nothing is sent), and one still starting says so (`503 cloud_not_ready`). Attaching to a cloud mode sends it to that provider, which the chip says ("Will be sent to Claude"). No per-mode sharing switch gates it, because the owner attaches it deliberately to one message; the switches govern what Jarvis volunteers.
- **Screenshot button:** needs screen awareness on (`screen_awareness_enabled`, else `409 screen_awareness_off`) and the Windows tools; anything else is `503 screenshot_unavailable`. The capture, scaling and OCR are the tool's own (`tools/builtin/screenshot.spec.md`).

A refused send (`no_vision`, `cloud_no_images`, `cloud_not_ready`) keeps the uploads, so changing model and sending again works. The page reads `GET /api/attachments/support` (and again when the mode or model changes) and disables Send, with the reason shown, rather than losing the message.

**The page.** Chips for the waiting attachments sit above the text box: a thumbnail for an image, an icon for a file, the name the owner knows it by, the size, a spinner while it uploads, a remove button. The sent message shows chips with the kind and size only, also after a reload. Dropping a file anywhere on the thread highlights the target.

## Desktop window

`WebChatWindow` is a `QMainWindow` with a neutral dark waiting page and a `QWebEngineView` on `http://127.0.0.1:<web_chat_port>/`. While the daemon is starting, stopping, stopped or crashed it shows a status page instead of the chat, and when the daemon is up but the page is not served yet it says so and retries every two seconds until it loads.

**Only Jarvis's own server is shown.** Each server run makes a random identity token (`secrets.token_hex(32)`) that only the daemon and the desktop app know: the bundled app reads it from the running server (`runtime.current()`), and a daemon subprocess started by the desktop app announces it once the server is up with `__WEB_CHAT__:{"type": "ready", "data": {"port", "token"}}` on its stdout, which never reaches the log viewer. The tray keeps only the first announcement of a run, and only for the configured port. A daemon started from a console prints no token. Before every load, off the GUI thread and with a two-second limit, the window sends a fresh nonce to `/api/identity` directly (never through a proxy) and loads the page only when the answer is the right proof; the token itself never travels over HTTP. Only a load started by the current check is shown, so a load still in flight across a daemon restart is not. While no token is known, or nothing answers, it shows the waiting page, which also names another program on the port as a cause, and retries. That is what the owner sees when another program held the port first, because Jarvis then cannot bind it and announces no token. When something answers but cannot prove the token the window shows "Another program is using the chat's port" and retries. In every case that program's page is never shown. When the embedded browser is missing, the default browser is opened only after the same check. The token is forgotten whenever the daemon stops, so the next run's server must prove itself again. It never leaves the chat: any other address, and any link that asks for a new window, opens in the default browser. The platform's close keys (Ctrl+W, Cmd+W) hide the window, as in the desktop chat; the tray opens the same window again. When Qt WebEngine is unavailable the tray opens the page in the default browser. The tray entry reads the setting once at start-up, so a change needs a restart, as the server does.

## Privacy and logging

- Stored text is already redacted. No message text, title, project name or path appears in logs or issue reports; `webchat` debug logs record start, stop, bind failures, refused requests and counts. A microphone transcript is never stored or logged (see **Voice input**).
- Tool steps hold only a tool name, a status and the words described under **Tool steps**; no argument, result, error text, path, address or window title is stored, served or logged, and `debug_log` records only that a step was recorded and its status.
- The chat history and the diary are separate stores; deleting a chat does not edit the diary.

## Not in version 1

- Streaming: the engine returns whole replies.
- Sharing.
- Attachments that outlast their message: a file or image belongs to the one message that carried it, so a follow-up that needs it attaches it again (**Attachments**).
- Phone access has its own server, guards and pairing (`remote/remote.spec.md`) but shares this page's components, chats, projects and hub. A request from a paired phone joins the open chat like any other turn, typed or spoken as the owner made it.

## Known limits

- The server has no sign-in. Anything else running as the same user on this PC can read and send chats, as with the Memory Viewer; the Host, Origin and fetch-site checks stop web pages, not local programs. The identity check protects the window from showing another program's page; it does not authenticate requests to the server.
- A tool call that finishes after its request was stopped leaves its step for the next reply, because the stop already closed the request's steps.
- A chat switch during the periodic diary pass can summarise the turns of that pass a second time, because the pass saves its progress only when its summary is done.
