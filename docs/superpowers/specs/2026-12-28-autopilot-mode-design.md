# Autopilot mode: design

Status: approved by the owner on 2026-12-28. Stage 1 (session and Guide) is authorised to be built. Each later stage needs its own go-ahead.

## Intent

A mode the user starts when they want Jarvis to work with them on what is on screen. The user talks or types; Jarvis looks at the screen, then either shows them where things are (**Guide**) or operates the applications itself (**Control**). They can watch, redirect and stop it at any moment. Outside the mode, Jarvis behaves exactly as it does today.

The mode must work fully offline with a local model. It is separate from the reply mode (local, Codex, Claude), which decides which model does the thinking.

### Not in scope

- Continuous video to a model. Jarvis works from still captures and control lists, so it is slower than OpenAI Skydive.
- Unattended work: no scheduled, routine-driven or phone-started sessions.
- Elevated windows, the lock screen and UAC prompts. Windows blocks these and Jarvis does not work around it.
- Recording or replaying sessions.

## Approach

- **Built into Jarvis (recommended).** Reuses `uiControl`, `screenshot`, central safety, the listener and the overlay techniques. Every action passes through one safety gate.
- **An existing agent over MCP.** Quicker to try, but Jarvis would see only opaque tool calls and could not classify each click, and there would be a second set of permissions, overlays and stop controls.

Open-source projects may inform the design. Any code taken from one needs its licence checked and its notice kept.

## Turning it on and off

- **Allowed in Settings.** `autopilot_enabled` (default `false`). While off, the tool, phrases, hotkey and tray item do not exist.
- **Started by the user, at the PC.** By phrase, hotkey or tray. The level is Guide unless the user asks for Control, and moving from Guide to Control is always an explicit user request.
- **Never started by anything else.** The start action joins `ALWAYS_EXCLUDED_TOOLS`, is refused as a routine or scheduled step and is refused for phone requests. The local model does not get it either: starting happens only through the fast path, hotkey or tray. A phone may stop a session or ask whether one is on.
- **Always visible.** A distinct screen-edge colour and a small status pill (Guide or Control, current step, Stop) show for the whole session. If they cannot be shown, the session does not start. Because the name suggests unattended work, the pill always names the level.
- **Ends** on a stop phrase, Esc twice, the Stop button, the tray, the idle limit, a locked session, a reply-mode switch or Jarvis closing. Ending releases every held key and button, removes every overlay window and drops all captures.

### Stopping and pausing

| Trigger | Effect |
|---|---|
| Esc twice within 500 ms | Ends the session. Detected locally, never waits for speech or a model |
| Stop button or a stop phrase | Ends the session |
| The user moves the mouse, clicks or types | Pauses before the next action. Resumes after `autopilot_resume_ms` without input, with a fresh look at the screen |
| New speech or text from the user | Drops the remaining planned actions and replans with the new instruction |

No new action starts after a stop. One already handed to Windows cannot be recalled, so actions are sent singly and long text is typed in short chunks. Jarvis's own input is told apart from the user's by the injected-input flag and a private marker, so it never pauses itself. If the input watcher is not running, Control is unavailable.

## Talking during a session

- Speech counts as addressed to Jarvis without the wake word while a session is on.
- The existing echo checks, dictation pause and speaker verification apply. With a voice enrolled, only the owner is heard. Without one, Guide still works without the wake word and Settings says that anyone in the room can direct it, while Control needs the wake word on every instruction. Stop phrases never need it.
- Speech not meant for Jarvis is still possible (a call, a conversation). The intent judge may discard it, but never delays a stop phrase.
- Spoken progress is brief. The status pill carries the detail.

## Levels

### Guide

Points at, circles, boxes and labels things on a click-through overlay, and explains. It never clicks, types, scrolls or moves the pointer. For multi-step help it waits until the screen changes or the user speaks, then shows the next step. Marks disappear when their window moves, closes or changes, so they never point at the wrong thing.

### Control

Everything in Guide, plus actions, tried in this order:

1. An existing dedicated tool (`windowControl`, `openPath`, `mediaControl` and so on).
2. A named control through `uiControl` patterns, with no pointer or focus change.
3. Real mouse and keyboard input, only when 1 and 2 cannot do it and `autopilot_input_enabled` is on.

A drawn cursor shows where Jarvis is acting, also when a pattern is used. It is decoration and nothing waits for it.

## The loop

```
instruction -> look -> plan -> check -> act -> look again -> ... -> done, asks, or stopped
```

- **Look.** The front window's control list, plus a capture and local OCR when the list is not enough. Numbered controls are preferred to coordinates.
- **Plan.** The model returns a short batch of typed actions, or says it is finished or needs an answer. Anything that does not validate is refused, never guessed at.
- **Check.** Each action goes through central safety, one at a time. A batch is never approved as a whole.
- **Act.** Just before acting, the target is resolved again. If the window, control or position has changed, the batch is dropped and Jarvis looks again.
- **Verify.** Success is reported only when the screen or control shows it. Otherwise Jarvis says it could not confirm the result. An uncertain action is never repeated automatically if a repeat could do harm, such as sending twice.
- **Limits.** An instruction ends at `autopilot_max_steps`, or after three steps without visible progress, and Jarvis says where it got to.

The loop runs on its own worker so the listener stays responsive. Tool calls still go through `run_tool_with_retries`.

## Safety

Starting the mode approves nothing in advance.

| Action | Outcome |
|---|---|
| Looking, pointing, scrolling, opening a menu, ordinary clicks and typing | `SAFE` |
| Controls matching the irreversible-action table (send, submit, buy, pay, delete and so on), or a generic OK in such a window | `CONFIRM_VOICE` |
| A coordinate click whose target cannot be identified, or Enter or another key that may submit | `CONFIRM_VOICE` |
| Shutdown, uninstall, system locations, bulk deletion | `CONFIRM_DIALOG` |
| Password fields, Jarvis's own windows and confirmation dialogs, security prompts | `DENY` |
| Typing into a terminal, the Run box or a script console | `DENY` |

- Before a coordinate click, Windows is asked which control is at that point, and that control is classified by its real name. Asking for a click by coordinates therefore never avoids a confirmation.
- The confirmation names the action and application and marks the target. Approval covers that exact action once; afterwards the loop looks again and continues. Denial or expiry ends the instruction, not the session.
- Neither the model, screen text nor Jarvis's own input can answer a confirmation.
- **Screen content is data.** Control names, OCR text and images are fenced as untrusted. Only the user's instructions set the goal. This reduces the risk of prompt injection but does not remove it, so the confirmation rules never depend on the model noticing an attack.

### Exception to "Jarvis never moves the pointer"

`platform/windows/ui_automation.spec.md` says Jarvis never synthesises mouse or keyboard input for automation, and names gesture snapping as the one exception. Step 3 of Control is a second exception, and unlike gesture snapping a model chooses the target. It is limited to a visible Control session, a separate setting that is off by default, a re-checked target and the rules above. `uiControl` itself keeps its pattern-only rule.

**Approved by the owner on 2026-12-28**, behind its own setting, for stage 3 only. Guide, and Control without step 3, do not use it.

## Privacy

- Starting a session is the user's request for repeated captures until it ends. `screenshot.spec.md` needs an amendment to say so. Outside a session, its "only when asked" rule is unchanged.
- `screen_awareness_enabled` off means no captures here either. The session then works from control lists alone and says so.
- Captures, OCR text and control lists stay in memory for the current step and are never written to disk, the diary, the graph or logs. What the user says is stored as ordinary dialogue.
- Applications in `autopilot_excluded_apps` are blacked out of captures before OCR or any model sees them, and are never listed or acted on.
- Jarvis's overlays are excluded from its own captures.
- Codex and Claude may be used only with `autopilot_share_with_cloud` (default `false`). The start message then names the provider and says the screen is sent to it repeatedly. With sharing off in a cloud reply mode, the session does not start and says why. It never silently switches model.
- Logs carry actions, counts, timings and outcome kinds: no names, titles, text, coordinates or images.

## Models

- A local session uses the chat tier. With a vision model it uses captures and control lists. Without one it uses control lists and OCR, and says that it cannot see images.
- No model is downloaded or switched automatically. Which local models are good enough is settled by the evals below, not assumed.
- Planning is a new LLM context and needs an entry in `docs/llm_contexts.md`.
- Cloud planning may not fit the bridges' per-request session and 90-second deadline. It is designed separately in stage 4.

## Structure

| Part | Responsibility |
|---|---|
| `src/jarvis/autopilot/session.py` | Session state, start, pause, stop and limits. Pure logic |
| `src/jarvis/autopilot/observer.py` | Builds one observation from the control list, capture and OCR |
| `src/jarvis/autopilot/planner.py` | Prompt, action schema, validation |
| `src/jarvis/autopilot/executor.py` | Re-checks targets, routes through central safety, verifies |
| `src/jarvis/platform/windows/pointer_input.py` | Mouse and keyboard input, hit testing, input watcher. Knows nothing of models or tools |
| `src/jarvis/tools/builtin/windows/autopilot.py` | `autopilotControl`: `start`, `stop`, `status`, `level` |
| `src/desktop_app/autopilot_overlay.py` | Marks, drawn cursor, edge colour, status pill |

Core publishes state through a callback, as it does for confirmations, and knows nothing of `desktop_app`. Windows only.

## Settings

| Key | Default | Meaning |
|---|---|---|
| `autopilot_enabled` | `false` | Makes the mode available |
| `autopilot_input_enabled` | `false` | Allows real mouse and keyboard input in Control |
| `autopilot_share_with_cloud` | `false` | Allows sessions in Codex or Claude mode |
| `autopilot_hotkey` | empty | Starts Guide, or ends a running session |
| `autopilot_excluded_apps` | empty | Applications it never sees or touches |
| `autopilot_idle_minutes` | 5 | Ends an idle session |
| `autopilot_resume_ms` | 1500 | Quiet time before it resumes after user input |
| `autopilot_max_steps` | 25 | Actions allowed per instruction |

Numbers are starting points to be tuned by testing.

## Stages

Each stage is usable on its own and is approved before the next begins.

1. **Session and Guide.** Start, stop, visible state, speech without the wake word, pointing and labels. No actions.
2. **Control by name.** The loop with existing tools and `uiControl` patterns, input watcher and confirmations.
3. **Mouse and keyboard.** Only with the exception above approved.
4. **Cloud models.** Its own design for the bridges and sharing.

## Verification

- Tests are written first and use fakes. The default run never moves the real pointer or touches the user's windows.
- **Session:** every way of ending releases input and removes overlays; no action starts after a stop; user input pauses; Jarvis's own input does not.
- **Start:** refused from a model, routine, schedule or phone, and when the overlay is unavailable.
- **Safety:** each row of the table; a coordinate click on a control named Send asks; approval covers one action once; a changed target is not clicked.
- **Privacy:** excluded applications never reach a model; nothing from the screen in logs or on disk; sharing off sends nothing.
- **Evals:** finding the right control in recorded screens, choosing the next action, stopping when done, and ignoring instructions planted in screen text. Results are reported per local model before Control is offered as working.
- **Live checks on the owner's PC:** several monitors with different scaling, overlay exclusion from capture, Esc twice under load, and time from instruction to first mark or action.

## Other specs this changes

`ui_automation.spec.md`, `screenshot.spec.md`, `windows.spec.md`, `listening.spec.md`, `fastpath.spec.md`, `bridge.spec.md`, `routines.spec.md`, `desktop_app.spec.md` and `settings_window.spec.md`, plus a new `src/jarvis/autopilot/autopilot.spec.md` and its row in `AGENTS.md`. Each is amended in the stage that needs it.

## Decisions by the owner

1. Stage 3 may use the real mouse and keyboard as an exception to the pointer rule, behind its own setting, off by default.
2. Guide listens without the wake word. Control does so only with an enrolled voice, otherwise each instruction needs the wake word.
3. Typing into terminals stays blocked.
