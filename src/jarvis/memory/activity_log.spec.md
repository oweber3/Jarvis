# Activity log

An opt-in, local record of which application was in the foreground and what its window was called, so the user can ask "what was I working on yesterday afternoon?", together with an on-request read of Windows' own list of recently opened files and folders, so "what was that file I had open?" can name the file a window title left out. It is off by default, stays in the Jarvis database on this PC, and is the one deliberate exception to the "no window titles" conventions of `platform/windows/windows.spec.md` and `memory/desktop_referents.spec.md`. Those specs describe what Jarvis's own window tools record and return; this spec describes data the user has chosen to have recorded.

## Boundaries

- Nothing is recorded, hooked or stored until `activity_log_enabled` is true. A fresh install, and every user who never opens the setting, runs none of this code: no thread, no hook, no table is created, and `activityLog` is not in the tool catalogue.
- Only the foreground application, its redacted window title and idle time are recorded. Never keystrokes, screen contents, clipboard, files, URLs beyond what the title itself says, or process command lines.
- Recently opened files are not recorded by Jarvis: the `files` action reads Windows' own Recent items when it is called and keeps nothing. It reports only what falls inside the log's own boundaries (see Recently opened files).
- Core Jarvis never imports `desktop_app`. The desktop app talks to the daemon through the shared helpers in `memory/activity_runtime.py` (bundled) or stdin lines (subprocess).
- No telemetry and no network use. Activity data never goes into the diary, the knowledge graph, debug logs, the console log, issue reports or a cloud model's context (see Privacy).

## Layout

| Module | Responsibility |
|--------|----------------|
| `memory/activity_log.py` | `ActivityStore` (SQLite table), `ActivityRecorder` (observations to sessions, applying idle, pause, exclusion and redaction), `summarise`, `timeline` and `recent_files` (the read side), `recorded_when` and `file_allowed` (what a recent file may be reported), ISO time parsing, the per-turn privacy mark. No OS imports |
| `memory/activity_exclusions.json` | Locale data: default excluded processes (password managers) and private-browsing title markers per language |
| `memory/activity_runtime.py` | `ActivityService` (watcher events to recorder, daily pruning), the process-wide start, stop, pause and delete entry points |
| `platform/windows/activity.py` | `ForegroundWatcher` (hook thread with its own message loop), `EventGate` (pacing), `foreground_snapshot`, `idle_seconds`. OS functions only |
| `platform/windows/recent_items.py` | `recent_items`: the shell links in Windows' Recent items folder written in a range and their resolved targets; `default_handler`, the application that opens a file type. OS functions only, read only |
| `tools/builtin/activity_log.py` | The `activityLog` tool |
| `desktop_app/activity_menu.py` | Tray pause item and the request path from the tray and Settings |

## What is recorded

One row per session in `activity_sessions`, a table the store creates in the existing SQLite file at `db_path` (it never touches the other tables):

| Column | Meaning |
|--------|---------|
| `start_ts`, `end_ts` | Epoch seconds. An open session's end grows with every observation, so a crash loses at most one observation interval |
| `idle` | 1 for an idle period |
| `process` | Executable stem of the foreground window's process (empty when idle) |
| `app` | Display name from the executable's own file description, falling back to the stem (empty when idle) |
| `title` | The window title after `redact()` (emails, tokens and similar secrets removed), whitespace collapsed, at most 160 characters (empty when idle) |

Paths, process IDs, window handles and command lines are never stored.

## Recording rules

`ActivityRecorder.observe(foreground, idle_sec, now)` keeps at most one open session.

- A new session starts when the application or the redacted title changes. A title change inside one application is a new session.
- **Idle.** When there has been no keyboard or mouse input for `activity_log_idle_after_sec` (default 300), the application session ends at the moment of the last input and an idle session starts there, so a document left open overnight is not counted as work. The first input ends the idle session at that moment. An idle session never starts before the recorder's own start, so a restart does not rewrite earlier time.
- **Exclusions leave a gap, not a trace.** A foreground process listed in `activity_log_excluded_processes` (matched case-insensitively, ignoring spaces and a trailing `.exe`) or a title containing any of `activity_log_private_title_markers` (case-folded substring) ends the open session and records nothing until something recordable is in front. The gap does not appear in the aggregates as an excluded application, and a later idle period never reaches back over it. Both lists default to the data file (password managers; Incognito, InPrivate, Private Browsing and their translations) and a list in `config.json` replaces the default wholesale. Password manager browser extensions and apps not on the list are not detected.
- **Sleep.** Observations arrive every few seconds. When none has arrived for `activity_log_idle_after_sec` (the PC slept or recording stalled), an open application session ends at the last observation and a new one starts at the next, so waking with a key press does not credit the night to the window left open. An idle session stays idle across the gap.
- No foreground window (a locked screen, for instance) ends the session the same way.
- A session shorter than 2 seconds (an Alt-Tab flick) is not kept.
- **Pause.** While paused nothing is observed or recorded; the open session ends at the pause. `activity_log_paused` is persisted, so a restart does not silently resume recording.
- A row deleted from outside (for example another process clearing history) ends the open session; recording continues with a new one.

## Windows watcher

`ForegroundWatcher` runs one daemon thread with its own message loop. It installs `SetWinEventHook` for `EVENT_SYSTEM_FOREGROUND` and `EVENT_OBJECT_NAMECHANGE` (out of context, all processes) and reports to `ActivityService.on_event`. A name change counts only when it is for the window that is currently in the foreground (`foreground_provider`, replaced in tests so a window that is never activated can stand in).

`EventGate` paces the reports: a foreground change is reported at once; title changes within 2 seconds collapse into one report when the window ends; a 5-second tick also fires so idle is detected and a missed event is caught. Every report makes the service read the current foreground window (bounded to 3 seconds) and the idle time, so events only decide when to look, never what was seen. If the hooks cannot be installed the tick alone keeps recording. The watcher injects no input, changes no focus and touches no window.

## Retention and deletion

- `activity_log_retention_days` (default 30, at least 1). Sessions that ended before the cutoff are deleted at start and once a day while running.
- **Delete all** removes every row, including the open session (recording then carries on from the next observation). The connection uses `secure_delete`, and the write-ahead log is truncated afterwards, so deleted titles do not remain readable in the database file. It works whether or not recording is running.
- Turning the log off stops recording at the next start. Existing history stays until deleted or pruned.

## Desktop controls

- `Pause Activity Log`: a checkable item that follows `activity_log_paused`. Shown only while the log is enabled.
- `Delete Activity History…`, beside Record Activity in Settings > Privacy: asks for confirmation in a dialog that says what is deleted and that it cannot be undone, with No as the default. Available even while the log is off, so old history can still be removed.
- Both only request the change: bundled mode calls `jarvis.daemon.set_activity_paused` and `delete_activity_history` on a worker thread; subprocess mode writes `__ACTIVITY__:{"action": "pause" | "resume" | "delete"}` to the daemon's stdin; with no daemon running the stored setting or the database is changed directly. The menu reads the stored state each time it opens.
- The pause switch sends a pause or resume request. Privacy changes take effect on the next request for that provider.
- Voice and text cannot pause, resume or delete: the `activityLog` tool is read only.

## activityLog tool

| Argument | Meaning |
|----------|---------|
| `action` | `summary`, `timeline` or `files` |
| `start` | ISO 8601 date or date-time. A time without an offset is local time |
| `end` | ISO 8601; defaults to now. Must be after `start` |
| `limit` | Timeline: at most this many sessions (default 100, at most 300). Files: at most this many items (default 30, at most 100) |

- `summary` returns the range, `active_seconds`, `idle_seconds`, and `apps` (at most 12, longest first), each with its seconds and its longest `titles` (at most 5) with seconds, plus `recording_since` (the earliest recorded start, or null) so "nothing recorded" can be told apart from "recording began later". Sessions are clipped to the range.
- `timeline` returns the clipped sessions in order (`start`, `end`, `seconds`, `app`, `title`, `idle`), `truncated`, `total_sessions` and `recording_since`.
- `files` returns the range, `files` (newest first, each with `last_opened`, `name`, `path` and `kind`: `file`, `folder`, `network`, or `missing` when the target is gone), `truncated`, `total_files` and `recording_since`.
- Raw aggregates only: the reply model writes the answer. Titles are redacted again on output. Bad input (missing or unparseable times, end before start, unknown action) fails with a message and reads nothing.
- Registered only when `activity_log_enabled` is true on Windows (`registry.configure_activity_log_tool`), so the default catalogue is unchanged. The first 120 characters of the description say what it is for (apps, windows and files the user used in the past), it names "what was I working on" and "that file I had open" questions, and a "NOT for" clause points `windowControl` (what is open now), `systemInfo` (CPU and RAM), `localFiles` (finding files by name or date saved) and memory (conversation) elsewhere.
- Cloud modes resolve relative times from the request's `local_time` (`bridge.spec.md`); the local model from the date and time line of its prompt.
- It is a routine, read-only action (`SAFE`).

## Recently opened files

Windows rewrites one shell link per item in `%APPDATA%\Microsoft\Windows\Recent` each time the item is opened, so a link's last-write time is when its item was last opened. `files` reads that folder on request and writes, copies and caches nothing. Without `%APPDATA%` it reads nothing.

Windows keeps this list whatever Jarvis is doing, so a link is reported only when all of these hold. Anything refused is neither listed nor counted in `total_files`.

- **It was opened while the log was recording.** Stored sessions (idle ones included, gaps of up to 2 seconds ignored) must cover the time from 10 seconds before the opening to 10 seconds after it, or up to 5 seconds before now when that is sooner. This one rule covers the rest of the log's boundaries: nothing opened before the log was turned on, while Jarvis was not running, while paused, with an excluded application or private window in front (or brought to the front by opening it, or left in front by a file dialog), or before the history was deleted. Delete all therefore covers files without touching Windows' list.
- **Retention.** Nothing opened longer ago than `activity_log_retention_days`.
- **No excluded application opens its type.** A file whose type's default handler is in `activity_log_excluded_processes` is never reported.
- **No private marker in its path.** A path containing any of `activity_log_private_title_markers` is never reported.

Only top-level links are looked at (at most 5,000 entries). Targets are resolved in one COM apartment on a worker bounded to 5 seconds (what resolved by then is returned). Links that do not point into the file system are skipped. A target on a network share or drive is reported as `network` without being contacted. If the links cannot be resolved at all, the call fails with a fixed message. A path inside the home folder starts with `~` (so the account name is not sent, and `openPath` and `localFiles` expand it); names and paths are redacted like titles.

## Privacy

The private source `autopilot` follows screen-derived turns, approvals and announcements through delayed speech. These turns never enter the diary or a subsequent model context. Saved chat history keeps a placeholder. Live desktop chat can display the matching in-memory turn.

- **Cloud boundary.** In cloud reply modes the tool is withheld from the request's tool snapshot unless `<mode>_share_activity_log` is true (default false; only a real `true` counts). The gate lives in the shared `bridge.tools.build_tool_snapshot`, so it applies to every mode, and a call for a withheld tool is refused by the broker like any name outside the snapshot. The same switch governs the shared recent dialogue: turns that quoted the log (kept out of the diary) record `activityLog` as their source and stay in the local conversation, but are left out of the dialogue sent to a provider unless the log is on and sharing is on at the time of the request, and any other source the turn also quoted is turned on and shared too (`bridge.settings.share_private_turn`, `bridge.spec.md`), so switching to a cloud mode right after a local answer about activity sends none of it, and turning the log or its sharing off later keeps those turns local, also in a reopened web chat. When sharing is on, the redacted aggregates, file names and paths the model asks for are sent to the provider like any other tool result; Settings says so. A cloud reply is private like a local follow-up when, and only when, a message actually sent with its request (within `<mode>_recent_dialogue_messages`) was one of those turns; `bridge.adapter.run_bridge_reply` marks the turn before delivery with the sources of the private messages it sent. Previous local tool results are never shared with cloud modes, so a carried-over local `activityLog` result does not make a cloud reply private. The local model always has the tool when the log is on.
- **Diary and graph.** A turn that used `activityLog` is kept out of the diary: the tool marks the turn on the thread that owns the request with its own name as the source (`mark_turn_private`), and `_deliver_reply` stores that turn's user and assistant messages with `diary=False` and the sources the turn quoted (`private_sources`; a private message stored without one is of unknown source, `UNKNOWN_SOURCE`). They stay in the hot window so follow-ups work, but never reach the diary summariser, and therefore never the knowledge graph that is built from diary summaries. A follow-up whose context still holds activity data (a recent message kept out of the diary, or a carried-over `activityLog` result recorded by a private turn) is private too, with the sources that context recorded (`DialogueMemory.private_context_sources`), even when the tool does not run again, so "how long was I in that spreadsheet?" answered from the earlier result is kept out of the diary and the console like the first answer. On a private turn the reply engine's debug logs (`voice_debug`) give the sizes of messages and model output, never their text. A chat session restored from the chat window's archive keeps this: private message texts are remembered in memory (whitespace-normalised) with their sources and matched when a session is restored.
- **Console log and issue reports.** A private turn's reply is not printed to the console (the log viewer and the "Report Issue" body are built from it); a placeholder line is shown instead. A reply is visible when its sources are all in `CONSOLE_VISIBLE_SOURCES` (`homeControl` and `memorySearch`). Home turns stay out of the diary. On memory-only turns the diary may keep the owner's own words. Activity data always prevents console display. The reply is still spoken or shown in the chat window. Tool results are never printed.
- **Recent files** follow every rule above: a `files` turn is private like any `activityLog` turn, its result reaches a provider only under `<mode>_share_activity_log`, and its logs give counts only.
- **Debug logs** record counts, kinds and reason codes (sessions pruned or deleted, events by kind, entries returned), never application names, titles, paths or time ranges. The recorder and the tool log through `debug_log` with the `activity` tag.
- The tool-result carryover in dialogue memory is in memory only and disappears when Jarvis exits.

## Configuration

| Key | Default | Meaning |
|-----|---------|---------|
| `activity_log_enabled` | `false` | Master switch; only a real `true` opts in. Takes effect when Jarvis starts |
| `activity_log_paused` | `false` | Recording paused; set by the tray or Settings |
| `activity_log_retention_days` | 30 | Days of history kept (at least 1) |
| `activity_log_idle_after_sec` | 300 | Seconds without input before time counts as idle (at least 30) |
| `activity_log_excluded_processes` | password managers | Executable names never recorded |
| `activity_log_private_title_markers` | private-browsing markers | Title substrings never recorded |
| `<mode>_share_activity_log` | `false` | Whether cloud reply modes are offered `activityLog` |

Each has a Settings row in the Activity log section of the Privacy page. The enabling row states what is recorded and where it stays.

## Language

No language patterns decide anything at run time. Private-browsing markers are locale data in `activity_exclusions.json` (one list per language, flattened for matching, editable in `config.json`); everything else is structural. Resolving "yesterday afternoon" to an ISO range is the reply model's job, using the date and time Jarvis already gives it.

## Limits

- Recent items give only the last time each item was opened, so an item opened in the range and again later is listed at the later time, or not at all if that was not recorded. Windows keeps none when "Show recently opened items" is off in its Start settings, and an application that does not report opened files to the shell adds none.
- Which application opened a particular item is not known. An excluded application that is not the type's default handler and takes more than 10 seconds to come to the front does not hide the item.
- Time spent watching a video or reading without touching the keyboard or mouse counts as idle after `activity_log_idle_after_sec`.
- UWP apps hosted by `ApplicationFrameHost` are recorded under that host's name.
- Only one foreground window is tracked; several monitors do not add a second stream.

## Verification contract

Automated tests (screen-free) assert:

- Recording rules with synthetic observations: sessions, title changes, idle start at the last input and end at the first, exclusions as gaps with no trace, private-browsing markers in several languages, configurable lists, redaction and length bound, pause and resume, flicker filtering, deleting while recording, growth before close, a sleep gap credited to nothing.
- Storage: own table beside existing tables, range queries, pruning, delete-all leaving no readable titles in the file, use from another thread.
- Aggregates: totals per application and title, clipping, idle separate, bounds, `recording_since`, redaction on output.
- Service and daemon: opt-in only, a failed reading does not end a session, pause persistence, delete with and without a running service, daily pruning, shutdown, IPC lines (malformed ones consumed and ignored, delete never on the stdin reader), logs without titles.
- Real window events against a test-owned off-screen window that is never activated: title changes reach the watcher, events for a non-foreground window are ignored, the whole pipeline records title changes as sessions.
- Tool: registration only when enabled on Windows, results, redaction, input errors, the turn mark, no sensitive text in logs.
- Recent files, with real shell links in a scratch Recent folder: ordering, home paths as `~`, folders, deleted and network targets, redaction, the limit and the retention bound; nothing listed or counted from before recording, while paused or closed, with an excluded or private window in front, of an excluded type or marked path, or before a delete; nothing stored; failures reported without names.
- Every reply mode, through the reply engine to a fake provider: with that provider's switch on the file is recalled and the turn stays out of the diary, console and debug logs; with it off (whatever the other providers allow) nothing is offered or sent, and an earlier answer stays local. The local model has it exactly while the log is on.
- Cloud boundary: withheld from each provider’s tool snapshot by default and for any value other than a real `true`; offered only to each permitted provider while logging is on; a call for the withheld tool is refused; turns that quoted it are left out of the shared recent dialogue unless sharing is on; with sharing on, a cloud reply whose request carried them stays out of the diary and the console log, and one whose request did not (nothing shared, or only an old local tool result) reaches the diary.
- Diary and console: private messages stay in the hot window but out of pending diary chunks, across restores; a private reply is not printed; the mark covers one turn and a stale mark is cleared at the start of the next request; a follow-up answered from carried-over activity data is private and its debug logs carry sizes only.
- Desktop: tray pause item, Settings actions, confirmation default and request paths.
- Evals (`evals/test_activity_log.py`, live model): "What was I working on yesterday afternoon?" against a seeded database chooses the tool, builds the right range, answers from the aggregates only and stays out of the diary; "What was that file I had open yesterday afternoon?" uses `files` and names a file no window title named; `evals/codex_runner.py` `recall_*` cases ask the same kind of questions of the cloud and local modes; unrelated requests never touch the log.
