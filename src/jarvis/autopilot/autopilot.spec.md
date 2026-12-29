# Autopilot

A session the user starts, during which Jarvis works with the window in front while a coloured frame shows that it is on. It has two levels:

- **Guide**: Jarvis looks, points at things and explains, one step at a time. It never clicks, types, moves the pointer or takes the focus; the user does every step.
- **Control**: Jarvis does what the user asks: it looks, acts, looks again and says when it is done.

Off by default (`autopilot_enabled`) and Windows only. The model that decides is chosen apart from the one Jarvis replies with. A model that is not on this PC is used only with the user's consent to send it the screen (`autopilot_share_with_cloud`), and the real mouse and keyboard only with `autopilot_input_enabled`. Both are off by default.

## Parts

| File | Responsibility |
|---|---|
| `session.py` | `AutopilotService`: starting, ending, changing level, answering a request, watching the screen and giving the next step |
| `loop.py` | `ControlLoop`: look, decide, act, look again; questions, pauses and the end of a request |
| `control.py` | How safe an action is, and doing it (`Executor`); everything it needs from Windows (`Hands`) |
| `brains.py` | The model: local, Codex, Claude or an API connection |
| `observer.py` | One look at the window in front, and cheap glances that tell whether it changed |
| `planner.py` | The instructions, one model call per look, and the check of its answer |
| `protocol.py` | The messages between the session and the overlay |
| `keys.py` | Esc twice, and the optional hotkey |
| `platform/windows/visible_controls.py` | The window's control list in a single UI Automation call |
| `platform/windows/pointer_input.py`, `control_actions.py` | Real input marked as Jarvis's own, the watcher of the user's input, and the control at a point or with the focus |
| `tools/builtin/autopilot_control.py` | The `autopilotControl` tool |
| `tools/builtin/autopilot_action.py` | The internal `autopilotAction` tool, which takes each action through central safety |
| `desktop_app/autopilot_overlay.py` | The frame, status pill, Stop button and marks (`desktop_app/autopilot_overlay.spec.md`) |

Core knows nothing of `desktop_app`: the overlay is a *presenter*, a callable registered with `session.set_presenter`. A daemon started by the desktop app sends events as `__AUTOPILOT__:` lines on stdout and gets requests as `__AUTOPILOT_REQUEST__:` lines on stdin; the bundled app registers its own signal. Each event line carries a random key the app gave the daemon at its start (`JARVIS_AUTOPILOT_KEY`, taken out of the environment at once), so text the daemon merely prints cannot pass for an event. Parts of the code are adapted from OpenSky (`THIRD_PARTY_NOTICES.md`).

## Starting

- Only the user starts a session: a fixed phrase (the `autopilot` fast-path family), the hotkey (`autopilot_hotkey_level` says which level it starts) or a tray item. The phrase names the level: "start autopilot" is Guide, "take control" or "start autopilot control" is Control. The other level's phrase changes a running session. `autopilotControl start` runs only inside `request_scope.user_commanding("autopilotControl")`, which the fast path sets round the tool the user's own words named. A model, a routine (also one started by phrase), a schedule or an extension is refused. A phone can stop a session and ask about it, not start one.
- The phrase counts only when it is what the user said or typed. A model's reading of other words (the intent judge turning "how do I start autopilot" into "start autopilot") reaches the engine with `own_words=False` and starts nothing.
- The session's brain must be allowed and ready (Brains). What is missing is said, and nothing is left on. No desktop app means no session.
- Control does not start when the watcher of the user's own input cannot.
- **No session without its frame.** The session exists only after the overlay answers `shown`. No answer in time, or `failed`, closes the overlay and leaves nothing on. The overlay also names who sees the screen. A stop, a second toggle, a `failed` or a change of reply mode while the overlay is appearing wins over its `shown`. An overlay that can no longer be told anything, or whose frame has left the screen, ends the session.

## Ending

`stop` is immediate and idempotent: the session is dropped first, then the overlay closes. A look or model call in progress is cancelled: no capture starts after the stop, and nothing worked out, failures included, is shown or said. Windows being locked is checked again right before a step is shown. State changes never wait for the overlay. A session ends on:

- a bare stop phrase, with or without the wake word (`listening/listening.spec.md`), also when it answers a pending confirmation at the same time, or a phrase such as "turn off autopilot";
- Esc twice within half a second (a held key or an injected one does not count), the Stop button, the hotkey or the tray item;
- no request and no new step for `autopilot_idle_minutes`;
- Windows being locked, a change of reply mode when the brain follows it, saving other Autopilot model or permission settings, the overlay failing, or Jarvis or the desktop app closing.

The end of a session in Control first releases every key and button it holds, then withdraws an open question.

## Requests

During a session, a spoken or typed request that no fast command takes goes to `AutopilotService.instruct` before the reply route is chosen. Phone requests and messages with attachments never do. Redaction, the query lock, Stop, the voice, the conversation and the hot window work as for any reply.

The answer is what to say, with any marks shown at the same moment. When the model says the request is not about the window (`other`), `instruct` returns `None` and the normal reply answers it; the step on screen stays and guiding carries on from it. When the window cannot be looked at, or the model does not answer, the reply says so.

A new request replaces the previous one and cancels a step being worked out for it.

In Control, a request that is finished with its first actions is answered with their result. Anything longer goes on in the background: `instruct` returns empty words (a typed request gets "On it."), and the outcome is said as an announcement.

## Brains

`autopilot_brain` is `follow` (the brain of the active reply mode, the default), `local`, `codex`, `claude` or `api`. A brain takes one self-contained message and gives text. It has no tools, so nothing but Jarvis can act on an answer. One that fails says so; another model or provider never stands in.

- **Local**: the chat backend with `autopilot_local_model`, or the chat model. It counts as on this PC only when it is served from a loopback address and is not one Ollama passes on to its cloud (`-cloud`). A proxy on this PC that forwards to a remote model cannot be recognised. A model that gives nothing under a JSON schema is asked without one from then on.
- **Codex** (`autopilot_codex_model`, `autopilot_codex_effort`, `autopilot_codex_fast`): ephemeral threads on an app-server child of its own, isolated as in `codex_bridge/app_server.spec.md`.
- **Claude** (`autopilot_claude_model`, `autopilot_claude_effort`): a headless Claude Code session of its own, isolated as in `claude_bridge/claude_bridge.spec.md`, without any tool.
- **API**: the API connection of Settings with its model and effort.

Codex and Claude need their provider switched on. Every brain that is not on this PC needs `autopilot_share_with_cloud` to be exactly `true`; the refusal names the setting. A session opens while the overlay appears, so it is warm before the first request, and is replaced after ten messages by one opened in advance: each message is complete on its own, and old screens only make answers slow. The first complete JSON object is the answer, taken without waiting for the end of the turn. A cancelled request interrupts its turn.

Model and effort defaults come from the original `evals/test_autopilot_control.py` comparison. The [evaluation report](../../../docs/AUTOPILOT_ROADMAP.md) records which models and settings were exercised on the harder `evals/test_autopilot_workflows.py` cases. These synthetic decisions cannot establish accuracy on a real desktop.

## Looking

- `look` reads the window in front, its visible controls (kind, name, state, rectangle in physical pixels) and up to a dozen static texts. The name and contents of a password field are never read. Both the list and hit test require an explicit false password flag from Windows. An unsupported flag counts as protected, including at the root where it prevents capture altogether. Looks and glances check cancellation inside the capture worker after checking exclusions.
- With fewer than five named controls, or when the model asks (`look`), the window is captured, read by offline Windows OCR, and its text lines join the targets. The picture goes to the chat model only if that model takes images. `screen_awareness_enabled` off means no captures at all. Password fields are blacked out of every capture; when the control tree could not be read whole, so that one might be missed, there is no capture.
- `autopilot_excluded_apps` are never read, neither as a window nor as a dialog of another application. Any part of one that covers the window, untitled and owned windows included, is blacked out before OCR or a model sees the capture. While there are exclusions, a covering window whose application or place is unknown is blacked out too, and a capture during which this changed is thrown away. A window that runs as administrator is not read, captured or glanced at.
- A **glance** includes the window, its rectangle, control positions, states and availability, and the same bounded static texts. This detects progress such as a loading message changing even without pictures. Guide adds a small grey picture for a window that lists little. It glances only while marks are shown or a next step is expected, at most once a second and for at most half the time. Control also requests a small grey picture while checking the result, subject to the same capture restrictions.
- Everything stays in memory for the step that needed it. Logs hold counts, kinds and error types, never names, text, titles or requests.

## Deciding

- One call of the brain per look. The window's contents are redacted and fenced as untrusted data, with one line per target or static text. Static texts are redacted together before positions are added. When redaction joins lines, omit their positions. The list gives centres as percentages from the top left of the window, so the model can distinguish identical buttons and match them to nearby labels even with captures off. The position of the window on the desktop stays local. The user's request comes after the screen. The answer is a JSON object with `say`, `marks`, `kind` and `more`.
- Kinds in Guide: `show` (marks and words), `say` (words), `look` (capture first), `wait` (the step is not finished), `done`, `other`.
- The answer is checked before anything is shown. A target that the look did not contain is dropped; a `show` left without marks is unusable and asked for once more. A label that is exactly the name of one other target corrects a wrong id.
- Marks appear only if the window and the marked controls, named or not, are still where they were when it was read; otherwise only the words are said.
- One request takes at most `autopilot_max_steps` looks, each with one model call, or two when the first answer is unusable.
- Quality depends on the model. `evals/test_autopilot_guide.py` measures Guide; `qwen3.5:4b` is good enough for it, `qwen3.5:0.8b` is not.

## Following the screen

- Marks disappear as soon as their window moves, closes or is no longer in front, or a marked control is gone or has moved. Text found by OCR is held to its window only.
- When the last step said more will follow, a changed window that then stays the same for two glances is looked at again. The next step is shown and said as an announcement; `wait` keeps the marks and says nothing; `done` ends the task.
- If the model gives nothing usable, Jarvis says once that it has lost track and stops following. The session stays on.

## Control

One round is: look, one model call, up to eight actions, wait for the screen to settle.

- The answer is a JSON object: `do` (actions), `kind` (`act`, `look`, `done`, `say`, `other`), `last` and `say`. Actions are clicks (single, double, right), typing, keys, scrolling, dragging, opening an app or website (through `appControl` and `openWebsite`) and waiting. A target is an id of the look, or a place in the picture when there is one. The batch ends before the first action that cannot be done as written.
- The eight actions include a separate trailing Enter. Text and its Enter must both fit. A malformed target cannot fall through to typing into the focus or clicking coordinates. An open target longer than 300 characters, text longer than 4,000 characters and scrolls outside 1 to 20 whole steps in either direction are rejected.
- A batch runs without a model call in between. When `last` is set, a single completed click can finish without another call if the settled window shows just the expected kind of change on that exact control (toggle, expansion, collapse or selection). A different window, an unrelated change, an animation, a new message or a longer batch requires another look and decision within the same step limit.
- After a batch, the next look waits until the screen has changed and then stands still, within limits. A wait always ends the batch for a fresh decision. It allows an extra second for a change to appear and can finish as soon as the window settles. Three rounds in which nothing changes end the request, as do `autopilot_max_steps` looks.
- The user's own mouse or keyboard input pauses the work (phase `paused`) until `autopilot_resume_ms` after the last of it. Input since the look invalidates the action even during a confirmation, a Windows lookup or a pointer move. The screen is looked at again after the pause and an unused approval cannot carry over. Input already handed to Windows can finish. Jarvis's own input is marked and does not count. If the watcher stops working, the request ends.
- "Done so far" is fenced in the next message: it names controls, whose names come from the screen.
- A question on the side (`other`) is answered by the normal reply, and the work goes on.

### Safety

The Control prompt asks the model to hand protected work back to the user in words, including input into a terminal. The checks below apply regardless of its answer.

Each action on a control is one call of `autopilotAction` with a single-use token, so central safety judges it and a confirmation covers exactly that action. The tool is offered to no model, bridge, extension or routine, and does nothing without the token of the action being taken. Launches use their usual tools. Waiting sends no input.

If a tool reports an unknown outcome, the request ends with the Windows unknown-outcome message. This includes a UI Automation action whose deadline expires after dispatch, including after approval. Windows may still finish the action. No further action or model call follows in this request.

An action is judged by the control Windows reports at the point or with the focus at that moment. What the model or the look called it can only make it riskier. It is judged once more right before it is done, and nothing is done if the control or the verdict is another one by then.

| Judged | Actions |
|---|---|
| Refused | Jarvis's own windows, windows that run as administrator, sign-in and security windows, password fields; typing, keys, dragging or right-clicks in terminals and script consoles; the Run box, Win+R and Win+X |
| Confirmed in a dialog | Controls named in `needs_dialog` (`control_words/<language>.json`): uninstalling, formatting, restarting, shutting down |
| Confirmed by voice | Controls with an irreversible name (sending, buying, deleting), a general yes in a window that offers one, running a program file whose name shows it is one, dragging, keys that delete, close or lock, single letters outside a text field, Enter where it can send something, and clicks, typing or activating keys on something that Windows cannot identify |
| Routine | Everything else |

- Enter is routine in search fields (by the name Windows gives the field), a browser's address bar and an application's own text document. Enter or Space on a button is judged like a click on it.
- Text goes only into a field. A line break at its end is an Enter of its own, judged where the focus is by then. Line breaks and tabs inside text are typed only into an application's own text document. Any other field gets such text set as its value, in place of what it holds, without a key being pressed.
- One yes to clicking what Windows cannot identify covers that window until the request ends. It never covers a control that has a name, or another window of the application.
- The action must still belong to the window that was read. A different window of the same process, a moved or disabled target, or a change to the control or its ancestors during approval or the final pattern lookup stops the batch for another look. Before typing, check the focus after clicking the field and again after Select All when replacing its contents. The focused field must still match, including its rectangle and automation id.
- A stop counts up to the last moment: it is checked after every lookup and before every click, key and message to a provider.
- A control is used through its own UI Automation pattern first, and with the real pointer otherwise. Without `autopilot_input_enabled` only patterns are used, and an action that needs more says so.
- A no, or no answer in time, ends the request. A new request or the end of the session withdraws the question; a question on the side leaves it open.

## Privacy

With a brain on this PC nothing leaves it. With any other, the redacted controls and texts of the window in front, its picture when one was taken, the request and what was done go to that provider while the session is on: only with `autopilot_share_with_cloud`, and never from an excluded application. The overlay and the start message name the provider. `autopilotControl` is never offered to a cloud model. Labels travel to the desktop app over the private pipe and are kept out of its log window.

What a step says can quote the screen, so its turn is private (source `autopilot`, `memory/activity_log.spec.md`): withheld from the console log, never in the diary, never in the context of a later cloud request, and a follow-up answered from it is private too. The conversation keeps it in memory as usual.

Speech needs no wake word in Guide, so without an enrolled voice anyone in the room can direct it. It can only point. In Control, speech without the wake word counts only when it is recognised as the owner's voice. Speech taken this way answers no pending confirmation. A bare stop needs neither.

## Settings

| Key | Default | |
|---|---|---|
| `autopilot_enabled` | `false` | read when Jarvis starts |
| `autopilot_hotkey`, `autopilot_hotkey_level` | empty, `guide` | read when Jarvis starts |
| `autopilot_excluded_apps`, `autopilot_idle_minutes`, `autopilot_max_steps` | empty, 5, 25 | read when Jarvis starts |
| `autopilot_brain` | `follow` | |
| `autopilot_local_model` | empty | the chat model |
| `autopilot_codex_model`, `autopilot_codex_effort`, `autopilot_codex_fast` | `gpt-6.1-terra`, `low`, `false` | |
| `autopilot_claude_model`, `autopilot_claude_effort` | `sonnet`, `low` | |
| `autopilot_share_with_cloud` | `false` | only exactly `true` counts |
| `autopilot_input_enabled` | `false` | only exactly `true` counts |
| `autopilot_resume_ms` | 1500 | |

Those from `autopilot_brain` on apply as soon as they are saved, which ends a running session.
