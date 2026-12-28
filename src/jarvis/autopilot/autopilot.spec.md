# Autopilot

A session the user starts, during which Jarvis helps with the window in front while a coloured frame shows that it is on. Its one level is **Guide**: Jarvis looks, points at things and explains, one step at a time. It never clicks, types, moves the pointer or takes the focus; the user does every step.

Off by default (`autopilot_enabled`) and Windows only. Works only with the local reply mode and a chat model that runs on this PC.

## Parts

| File | Responsibility |
|---|---|
| `session.py` | `AutopilotService`: starting, ending, answering a request, watching the screen and giving the next step |
| `observer.py` | One look at the window in front, and cheap glances that tell whether it changed |
| `planner.py` | One local chat-model call per look, and the check of its answer |
| `protocol.py` | The messages between the session and the overlay |
| `keys.py` | Esc twice, and the optional hotkey |
| `platform/windows/visible_controls.py` | The window's control list in a single UI Automation call |
| `tools/builtin/autopilot_control.py` | The `autopilotControl` tool |
| `desktop_app/autopilot_overlay.py` | The frame, status pill, Stop button and marks (`desktop_app/autopilot_overlay.spec.md`) |

Core knows nothing of `desktop_app`: the overlay is a *presenter*, a callable registered with `session.set_presenter`. A daemon started by the desktop app sends events as `__AUTOPILOT__:` lines on stdout and gets requests as `__AUTOPILOT_REQUEST__:` lines on stdin; the bundled app registers its own signal. Each event line carries a random key the app gave the daemon at its start (`JARVIS_AUTOPILOT_KEY`, taken out of the environment at once), so text the daemon merely prints cannot pass for an event. Parts of the code are adapted from OpenSky (`THIRD_PARTY_NOTICES.md`).

## Starting

- Only the user starts a session: a fixed phrase (the `autopilot` fast-path family), the hotkey or the tray item. `autopilotControl start` runs only inside `request_scope.user_commanding("autopilotControl")`, which the fast path sets round the tool the user's own words named. A model, a routine (also one started by phrase), a schedule or an extension is refused. A phone can stop a session and ask about it, not start one.
- The phrase counts only when it is what the user said or typed. A model's reading of other words (the intent judge turning "how do I start autopilot" into "start autopilot") reaches the engine with `own_words=False` and starts nothing.
- The reply mode must be local, and the chat model must be served from a loopback address and not be one Ollama passes on to its cloud (`-cloud`). A proxy on this PC that forwards to a remote model cannot be recognised. No desktop app means no session.
- **No session without its frame.** The session exists only after the overlay answers `shown`. No answer in time, or `failed`, closes the overlay and leaves nothing on. A stop, a second toggle, a `failed` or a change of reply mode while the overlay is appearing wins over its `shown`. An overlay that can no longer be told anything, or whose frame has left the screen, ends the session.

## Ending

`stop` is immediate and idempotent: the session is dropped first, then the overlay closes. A look or model call in progress is cancelled: no capture starts after the stop, and nothing worked out, failures included, is shown or said. Windows being locked is checked again right before a step is shown. State changes never wait for the overlay. A session ends on:

- a bare stop phrase, with or without the wake word (`listening/listening.spec.md`), also when it answers a pending confirmation at the same time, or a phrase such as "turn off autopilot";
- Esc twice within half a second (a held key or an injected one does not count), the Stop button, the hotkey or the tray item;
- no request and no new step for `autopilot_idle_minutes`;
- Windows being locked, the reply mode changing, the overlay failing, or Jarvis or the desktop app closing.

## Requests

During a session, a spoken or typed request that no fast command takes goes to `AutopilotService.instruct` before the reply route is chosen. Phone requests and messages with attachments never do. Redaction, the query lock, Stop, the voice, the conversation and the hot window work as for any reply.

The answer is what to say, with any marks shown at the same moment. When the model says the request is not about the window (`other`), `instruct` returns `None` and the normal reply answers it; the step on screen stays and guiding carries on from it. When the window cannot be looked at, or the model does not answer, the reply says so.

A new request replaces the previous one and cancels a step being worked out for it.

## Looking

- `look` reads the window in front: its visible controls (kind, name, state, rectangle in physical pixels) and up to a dozen static texts. The name and contents of a password field are never read, and an element that cannot say whether it is one counts as one.
- With fewer than five named controls, or when the model asks (`look`), the window is captured, read by offline Windows OCR, and its text lines join the targets. The picture goes to the chat model only if that model takes images. `screen_awareness_enabled` off means no captures at all. Password fields are blacked out of every capture; when the control tree could not be read whole, so that one might be missed, there is no capture.
- `autopilot_excluded_apps` are never read, neither as a window nor as a dialog of another application. Any part of one that covers the window, untitled and owned windows included, is blacked out before OCR or a model sees the capture. While there are exclusions, a covering window whose application or place is unknown is blacked out too, and a capture during which this changed is thrown away. A window that runs as administrator is not read, captured or glanced at.
- A **glance** is the window, its rectangle, its named controls and, for a window that lists little, a small grey picture. Glances happen only while marks are shown or a next step is expected, at most once a second and for at most half the time.
- Everything stays in memory for the step that needed it. Logs hold counts, kinds and error types, never names, text, titles or requests.

## Deciding

- One `Tier.CHAT` call per look, never a cloud model. The window's contents are redacted and fenced as untrusted data, and the user's request comes after them. The answer is a JSON object: `say`, `marks`, `kind`, `more`.
- Kinds: `show` (marks and words), `say` (words), `look` (capture first), `wait` (the step is not finished), `done`, `other`.
- The answer is checked before anything is shown. A target that the look did not contain is dropped; a `show` left without marks is unusable and asked for once more. A label that is exactly the name of one other target corrects a wrong id.
- Marks appear only if the window and the marked controls, named or not, are still where they were when it was read; otherwise only the words are said.
- One request takes at most `autopilot_max_steps` looks, each with one model call, or two when the first answer is unusable.
- Quality depends on the chat model. `evals/test_autopilot_guide.py` measures it; `qwen3.5:4b` is good enough, `qwen3.5:0.8b` is not.

## Following the screen

- Marks disappear as soon as their window moves, closes or is no longer in front, or a marked control is gone or has moved. Text found by OCR is held to its window only.
- When the last step said more will follow, a changed window that then stays the same for two glances is looked at again. The next step is shown and said as an announcement; `wait` keeps the marks and says nothing; `done` ends the task.
- If the model gives nothing usable, Jarvis says once that it has lost track and stops following. The session stays on.

## Privacy

Nothing leaves the PC. `autopilotControl` is never offered to a cloud model, and switching to a cloud reply mode ends the session. Labels travel to the desktop app over the private pipe and are kept out of its log window.

What a step says can quote the screen, so its turn is private (source `autopilot`, `memory/activity_log.spec.md`): withheld from the console log, never in the diary, never in the context of a later cloud request, and a follow-up answered from it is private too. The conversation keeps it in memory as usual.

Speech needs no wake word during a session, so without an enrolled voice anyone in the room can direct Guide. It can only point, and speech taken this way answers no pending confirmation.

## Settings

`autopilot_enabled` (false), `autopilot_hotkey` (empty), `autopilot_excluded_apps` (empty), `autopilot_idle_minutes` (5), `autopilot_max_steps` (25). All are read when Jarvis starts.
