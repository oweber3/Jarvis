# Autopilot

A session the user starts, during which Jarvis works with open windows while a coloured frame shows that it is on. It has two levels:

- **Guide**: Jarvis looks, points at things and explains, one step at a time. It never clicks, types, moves the pointer or takes the focus; the user does every step.
- **Control**: Jarvis does what the user asks: it looks, acts, looks again and says when it is done.

Off by default (`autopilot_enabled`) and Windows only. The model that decides is chosen apart from the one Jarvis replies with. A model that is not on this PC is used only with the user's consent to send it the screen (`autopilot_share_with_cloud`), and the real mouse and keyboard only with `autopilot_input_enabled`. Both are off by default.

## Parts

| File | Responsibility |
|---|---|
| `session.py` | `AutopilotService`: starting, ending, changing level, answering a request, watching the screen and giving the next step |
| `diagnostics.py`, `trace.py` | Private session files, their timeline and the evidence each request can record |
| `live.py` | A spoken request, its changing words, early look, progress and cancellation |
| `loop.py` | `ControlLoop`: look, decide, act, look again; questions, pauses and the end of a request |
| `windows.py` | Window listing, matching and verified operations by handle |
| `answers.py` | Live answers to the current Control question |
| `control.py` | How safe an action is, and doing it (`Executor`); everything it needs from Windows (`Hands`) |
| `destination.py` | Whom or what a question names, read again before acting |
| `brains.py` | The model: local, Codex, Claude or an API connection |
| `observer.py` | One look at the window in front, and cheap glances that tell whether it changed |
| `direct.py` | Exact session instructions, verified placements and the remaining words after a completed move |
| `planner.py` | The instructions and checked model answer for everything else |
| `protocol.py` | The messages between the session and the overlay |
| `keys.py` | Esc twice, and the optional hotkey |
| `platform/windows/visible_controls.py` | The window's control list in a single UI Automation call |
| `platform/windows/pointer_input.py`, `control_actions.py` | Real input marked as Jarvis's own, the watcher of the user's input, and the control at a point or with the focus |
| `tools/builtin/autopilot_control.py` | The `autopilotControl` tool |
| `tools/builtin/autopilot_action.py` | The internal `autopilotAction` tool, which takes each action through central safety |
| `desktop_app/autopilot_overlay.py` | The frame, status pill, Stop button and marks (`desktop_app/autopilot_overlay.spec.md`) |

Core knows nothing of `desktop_app`: the overlay is a *presenter*, a callable registered with `session.set_presenter`. A daemon started by the desktop app sends events as `__AUTOPILOT__:` lines on stdout and gets requests as `__AUTOPILOT_REQUEST__:` lines on stdin; the bundled app registers its own signal. Each event line carries a random key the app gave the daemon at its start (`JARVIS_AUTOPILOT_KEY`, taken out of the environment at once), so text the daemon merely prints cannot pass for an event. Parts of the code are adapted from OpenSky (`THIRD_PARTY_NOTICES.md`).

## Starting

- The desktop tray sends `set_level` with an explicit `guide` or `control` over the private pipe or the bundled desktop callback. Both use the same start checks and level changes as the user's own command. Choosing the current level does nothing. A refused switch leaves the running level in place and reports the reason. Off sends `stop`. The hotkey toggles, ending even a session that is still opening.
- Only the user starts a session: a fixed phrase (the `autopilot` fast-path family), the hotkey (`autopilot_hotkey_level` says which level it starts) or a tray item. The phrase names the level: "start autopilot" is Guide, "take control" or "start autopilot control" is Control. The other level's phrase changes a running session. `autopilotControl start` runs only inside `request_scope.user_commanding("autopilotControl")`, which the fast path sets round the tool the user's own words named. A model, a routine (also one started by phrase), a schedule or an extension is refused. A phone can stop a session and ask about it, not start one.
- Lowering the level is always obeyed, like Stop. "Switch to guide", "give me back control" and the other Guide phrases need no name, recognised voice, fast-command setting or correct language guess while Control is on, and work during an open question. The action under way ends first. If the change fails the session ends. Raising it still needs the wake word or recognised owner speech.
- The phrase counts only when it is what the user said or typed. A model's reading of other words (the intent judge turning "how do I start autopilot" into "start autopilot") reaches the engine with `own_words=False` and starts nothing.
- The session's brain must be allowed and ready (Brains). What is missing is said, and nothing is left on. No desktop app means no session.
- Control does not start when the watcher of the user's own input cannot.
- **No session without its frame.** The session exists only after the overlay answers `shown`. No answer in time, or `failed`, closes the overlay and leaves nothing on. The overlay also names who sees the screen. A stop, a second toggle, a `failed` or a change of reply mode while the overlay is appearing wins over its `shown`. An overlay that can no longer be told anything, or whose frame has left the screen, ends the session.

## Ending

`stop` is immediate and idempotent: the session is dropped first, then the overlay closes. A look or model call in progress is cancelled: no capture starts after the stop, and nothing worked out, failures included, is shown or said. Windows being locked is checked again right before a step is shown. State changes never wait for the overlay. Daemon shutdown closes the service to new sessions and acknowledges this to the tray. The tray keeps the frame until acknowledgement or daemon exit. A session ends on:

- a bare stop phrase, with or without the wake word (`listening/listening.spec.md`), also when it answers a pending confirmation at the same time, or a phrase such as "turn off autopilot";
- Esc twice within half a second (a held key or an injected one does not count), the Stop button, the hotkey or the tray item;
- no request and no new step for `autopilot_idle_minutes`;
- Windows being locked or the lock state becoming uncertain, any reply mode change (including with a fixed brain), saving other Autopilot model or permission settings, the overlay failing, or Jarvis or the desktop app closing.

The end of a session in Control releases every held key and button and withdraws an open question. The desktop chat Stop button and an exact configured stop phrase also end the session. Stop takes precedence over interpreting the words as a new instruction.

Whatever ends the session also cuts off what it is saying, drops what it had queued to say and opens no follow-up window. Other speech, such as a reminder, goes on. Words that become ready after the end are not said. The cancellation of the original request applies to its background work, questions, launch workers and continuations.

## Requests

During a session, a typed request or a spoken request outside the live capture path that no fast command takes goes to `AutopilotService.instruct` before the reply route is chosen. Phone requests and messages with attachments never do. Redaction, the query lock, Stop, the voice, the conversation and the hot window work as for any reply.

The answer is what to say, with any marks shown at the same moment. When the model says the request is not about the window (`other`), `instruct` returns `None` and the normal reply answers it; the step on screen stays and guiding carries on from it. When the window cannot be looked at, or the model does not answer, the reply says so.

A new request replaces the previous one and cancels a step being worked out for it.

In Control, a request that is finished with its first actions is answered with their result. Anything longer goes on in the background: `instruct` returns empty words (a typed request gets "On it."), and the outcome is said as an announcement.

## Brains

`autopilot_brain` is `follow` (the brain of the active reply mode, the default), `local`, `codex`, `claude` or `api`. A brain takes one self-contained message and gives text. It has no tools, so nothing but Jarvis can act on an answer. One that fails says so; another model or provider never stands in.

- **Local**: the chat backend with `autopilot_local_model`, or the chat model. It counts as on this PC only when it is served from a loopback address and is not one Ollama passes on to its cloud (`-cloud`). A proxy on this PC that forwards to a remote model cannot be recognised. A model that gives nothing under a JSON schema is asked without one from then on.
- **Codex** (`autopilot_codex_model`, `autopilot_codex_effort`, `autopilot_codex_fast`) uses ephemeral threads on an app-server child of its own, isolated as in `codex_bridge/app_server.spec.md`. Closing during construction or startup discards and closes the client, even if the child only appeared after Stop.
- **Claude** (`autopilot_claude_model`, `autopilot_claude_effort`): a headless Claude Code session of its own, isolated as in `claude_bridge/claude_bridge.spec.md`, without any tool.
- **API**: the enabled API connection in Settings, its model, effort and a key for that exact address. Refuse an incomplete connection before looking. Include permitted pictures as JPEG data URLs in Chat Completions image content parts.

If a user command, hotkey or tray request cannot start a session, also send the desktop a `refused` event with the reason. This requires no active overlay and changes no permissions or providers.

Codex and Claude need their provider switched on. Every brain that is not on this PC needs `autopilot_share_with_cloud` to be exactly `true`; the refusal names the setting. A session opens while the overlay appears, so it is warm before the first request, and is replaced after ten messages by one opened in advance: each message is complete on its own, and old screens only make answers slow. The first complete JSON object is the answer, used only once the provider reports that its turn succeeded. A turn that fails after it gives none. A cancelled request interrupts its turn. An API connection reads its saved key for every request, so a key removed or replaced in Settings is never used again, and without one nothing is sent.

Model and effort defaults come from the original `evals/test_autopilot_control.py` comparison. The [evaluation report](../../../docs/AUTOPILOT_ROADMAP.md) records which models and settings were exercised on the harder `evals/test_autopilot_workflows.py` cases. These synthetic decisions cannot establish accuracy on a real desktop.

## Looking

- `look` reads the window in front, its visible controls (kind, name, state, rectangle in physical pixels) and up to a dozen static texts. One cached UI Automation subtree call supplies all the properties for the list. Looks and glances check cancellation inside the capture worker after checking exclusions.
- The list and hit test check the same cached properties for each control and its ancestors. A true password flag, an error or an invalid answer always protects the control and everything inside it. The name and contents of a password field are never read. A protected window is never captured. Writing text through a control pattern always requires an explicit false password flag.
- When Windows identifies the flag as unsupported, allow window frames. Also allow buttons, split buttons, checkboxes, radio buttons, menu items, tab items and tree items if they lack text and value patterns and any available legacy accessibility state shows no protection. Check each child separately. Panes can host custom password entry, so they and all other types stay protected when the flag is unsupported.
- File Explorer offers a value pattern for renaming folders. A tree item with an unsupported password flag can have this pattern only if it lacks a text pattern, supports selection and expansion, and reports the legacy accessibility role of outline item with an explicit state that excludes protection. Jarvis never requests the value.
- With fewer than five named controls, or when the model asks (`look`), the window is captured, read by offline Windows OCR, and its text lines join the targets. The picture goes to the chat model only if that model takes images. `screen_awareness_enabled` off means no captures at all. Password fields are blacked out of every capture; when the control tree could not be read whole, so that one might be missed, there is no capture.
- An application in `autopilot_excluded_apps` is never read, even as a dialog of another application. Every covering window is masked, including untitled, owned and unidentified windows. Only the intended window has a known map of password fields. Check the window, bounds, covering regions and complete protection map again after capture. Discard the image on any mismatch or uncertainty, before OCR or encoding. Refuse elevated windows and unknown elevation even when Jarvis itself runs as administrator.
- A **glance** includes the window, its rectangle, control positions, states and availability, and the same bounded static texts. This detects progress such as a loading message changing even without pictures. Guide adds a small grey picture for a window that lists little. It glances only while marks are shown or a next step is expected, at most once a second and for at most half the time. For model decisions Control also requests a small grey picture while checking the result, subject to the same capture restrictions.
- Each Control look for the planner lists up to 20 visible, titled, unowned windows on the current desktop through `windows_mgmt.list_windows`. Before copying titles omit Jarvis, excluded apps (process or application name), protected and unidentified processes, and the Run box. Prioritise the front and matching windows. Give each a per-look id such as `w2`, mark the front and include the application, state and display number. Of a title only the words the user said in the current instruction are given, compared as whole Unicode words after NFKC normalisation and case folding. Words under half the length of the longest one said do not count, nor do those of the application's own name, so the small words of any language reveal nothing. The rest of the title stays on this PC. Previous requests, model interpretations and live speech instructions cannot supply those words. Redact names and matching titles inside the untrusted screen fence. Handles, process IDs and monitor identifiers stay local. Guide receives no list.
- The screen stays in memory for the step that needs it. Ordinary logs hold counts, kinds and error types. The private session file below is the sole exception for names, window titles, requests and replies.

## Deciding

- With fast commands enabled and a supported locale, `direct.py` checks the user's own words first. English phrases live in `fastpath/phrases/en.json`. An exact request can point in Guide, click once or set an on/off state in Control. Require one enabled, named UI Automation target on a complete list below the cap. Ignore case and spacing. Never infer a label from OCR, a partial name or a title. Check the live state before toggling. If it is already correct, leave it alone.
- A named app can switch or take the left or right half of its current work area. Require one matching app or process on the permitted list, below its limit and free of dialogs. Use the list without title words. Several placement clauses on distinct windows can run in order. Recheck each target and its identity before continuing. A selected Chrome tab can move one position under the checks below.
- Direct decisions need no provider call. All level, consent, exclusion, cancellation, takeover, step limit, central safety and approval rules still apply. A direct placement costs one step per action. Unsupported, ambiguous, corrected and open-ended requests go to the planner. The model cannot request a direct decision.
- The planner makes one call of the brain per look. The window's contents are redacted and fenced as untrusted data, with one line per target or static text. Scrub adjacent target names together before adding ids, types, states or positions. Scrub static texts together too. When redaction joins lines, omit metadata for that group. The list gives centres as percentages from the top left of the window, so the model can distinguish identical buttons and match them to nearby labels even with captures off. The position of the window on the desktop stays local. The user's request comes after the screen. The answer is a JSON object with `say`, `marks`, `kind` and `more`.
- Kinds in Guide: `show` (marks and words), `say` (words), `look` (capture first), `wait` (the step is not finished), `done`, `other`.
- The answer is checked before anything is shown. A target that the look did not contain is dropped; a `show` left without marks is unusable and asked for once more. A label that is exactly the name of one other target corrects a wrong id.
- Marks appear only if the window and the marked controls, named or not, are still where they were when it was read; otherwise only the words are said.
- One request takes at most `autopilot_max_steps` steps. A model decision can retry once when the answer is unusable.
- Quality depends on the model. `evals/test_autopilot_guide.py` measures Guide; `qwen3.5:4b` is good enough for it, `qwen3.5:0.8b` is not.

## Following the screen

- Marks disappear as soon as their window moves, closes or is no longer in front, or a marked control is gone or has moved. Text found by OCR is held to its window only.
- When the last step said more will follow, a changed window that then stays the same for two glances is looked at again. The next step is shown and said as an announcement; `wait` keeps the marks and says nothing; `done` ends the task.
- If the model gives nothing usable, Jarvis says once that it has lost track and stops following. The session stays on.

## Control

Use the same clipped name or non-numeric automation ID for an unnamed target in the list and the subsequent hit test. Keep the original control properties for safety checks. Typing without a clear instruction may use a whole-field value pattern only when the field is verifiably empty. An explicit replacement may overwrite the value.

A round looks, decides, runs up to eight actions and verifies the result.

- A fresh native look for an exact Control target includes its pre-action state and dialog bounds. Recheck the foreground and bounds after reading the controls. It needs no capture. A miss on a sparse window restores the normal look and picture rules. Keep the live judgement and dispatch checks. For a direct click, check the result once on the native tree, report only what was verified and finish even when nothing visibly changed. Never ask the model to repeat it. After approval acknowledge dispatch once. A state change needs two consistent readings for a positive claim.
- When real input is allowed, an explicit request to move the current tab left or right can use the corresponding [Chrome shortcut](https://support.google.com/chrome/answer/157179?hl=en). Require the permitted foreground Chrome window, its native strip outside all documents, complete distinct runtime ids, exactly one selected tab and an adjacent tab. The selected native tab itself must have keyboard focus. Check this binding again at dispatch. No focus change, page input, title matching or external tab listing. Require the exact adjacent swap with the same selected id afterwards. If uncertain, end the instruction without retrying.

- The answer is a JSON object: `do` (actions), `kind` (`act`, `look`, `done`, `say`, `other`), `last` and `say`. Actions are clicks (single, double, right), typing, keys, scrolling, dragging, arranging or switching windows, opening an app or website (through `appControl` and `openWebsite`) and waiting. A target is an id of the look, or a place in the picture when there is one. The batch ends before the first action that cannot be done as written.
- A `window` action takes a listed `t` and an `op` of `switch`, `move`, `left`, `right`, `maximise`, `minimise` or `restore`. It never closes a window. A move requires a monitor. The halves use the current work area unless a monitor is specified. `other` means the one other connected display. The list gives each window's display number. The first destination of a window is kept for the whole request, so a repeated `other` means the same display again, and a window already there is not moved. Use the exact handle even when real input is off. Recheck the PID, process, app, state, display, protection and exclusions at dispatch. A stale target requires a fresh look. Check cancellation, the user's own input and the PID again before every restore, move, retry, focus and maximise. Interrupted or refused before the first of them, nothing has happened. After it, the outcome is unknown, the window stays as it is and the request ends. A verified background move counts as progress even when the front stays unchanged. End the batch and look again after switching or arranging. Switch to a browser and select its tab to reach a background page.
- With nothing in front, or a window there that is minimised, excluded or cannot be read, the look consists of the window list and the reason alone. Only windows, apps and sites can then be used. Nothing of an excluded window is listed.
- A window that a dialog holds up stays in the list, marked as showing one. Switching to it brings the dialog forward, and it cannot be arranged. A dialog that Control may not use (excluded, protected, elevated or Jarvis's own) is left to the user. Either way the application counts as open and is not launched again.
- Prefer an open window. A safe `app` action reuses a matching window by executable stem or application identity unless `new: true` conveys an explicit request for a new one. Never match by title or treat a shortcut with arguments as its host program. The planner reaches windows itself, leaves approvals to central safety and asks only for missing facts. A spoken `say` reply travels with the fenced recent steps as context, never as approval.
- The eight actions include a separate trailing Enter. Text and its Enter must both fit. A malformed target cannot fall through to typing into the focus or clicking coordinates. An open target longer than 300 characters, text longer than 4,000 characters and scrolls outside 1 to 20 whole steps in either direction are rejected.
- Before each further action in a batch, compare the next glance with the preceding one and the hierarchy at the proposed point with the start of the batch. The previous action may change only its own control in place, by the expected toggle, expansion, collapse, selection or text value. The same field can keep focus through an edit. A new dialog, moved focus, control or static text change anywhere else, or a different hierarchy ends the batch for another decision. Ordinary named targets need no additional picture for this check. When `last` is set, a single completed click can finish without another call if the settled window shows just the expected kind of change on that exact control (toggle, expansion, collapse or selection). A different window, an unrelated change, an animation, a new message or a longer batch requires another look and decision within the same step limit.
- After a verified window operation the next look can start immediately, even if the foreground never changed. Otherwise sample immediately after the last action and space subsequent observations by the polling interval, counting time spent reading. Keep the gap between actions in a batch. The next look waits until the screen has changed and then stands still, within limits. A wait always ends the batch for a fresh decision. It allows an extra second for a change to appear and can finish as soon as the window settles. Three rounds in which nothing changes end the request, as do `autopilot_max_steps` looks.
- The user's own mouse or keyboard input pauses the work (phase `paused`) until `autopilot_resume_ms` after the last of it. Input since the look invalidates the action even during a confirmation, a Windows lookup or a pointer move. The screen is looked at again after the pause and an unused approval cannot carry over. Input already handed to Windows can finish. Jarvis's own input is marked and does not count. Only the current desktop confirmation can report its window handle for that question. While it has focus, moving towards it or using its keyboard controls is allowed. A click or wheel event must land on that dialog. Activity elsewhere still invalidates the action. If the watcher stops working, the request ends.
- "Done so far" is fenced in the next message: it names controls, whose names come from the screen.
- A question on the side (`other`) is answered by the normal reply, and the work goes on.

### Safety

The Control prompt asks the model to hand protected work back to the user in words, including input into a terminal. The checks below apply regardless of its answer.

Every action except a wait passes through central safety as `autopilotAction` with a single-use token. No model, bridge, extension or routine can call it. One immutable judgement belongs to the token. It binds the action and arguments, window, process, control and ancestor identities, rectangles, state, destination and risk. Reclassification cannot replace it. For control input, recheck the window, its bounds and nested dialogs, the focus and the complete judgement after approval. Launches and window operations check their own destinations independently of focus. Any mismatch, even a change to a routine action, invalidates the approval. Unrelated updates such as an incoming message, a clock or a video can continue. For a generic acceptance, recheck the relevant consequences too. An unidentified point also needs matching local thumbnail regions before and after the question. Compare within 12 thumbnail pixels of the point using the existing brightness and 2% change thresholds. Missing or mismatched images cannot authorise the click.

Opening a catalogue app or HTTP or HTTPS website is routine, including paths and queries. Always keep stronger requirements from `appControl` or `openWebsite`. Check the same request again and grant only that launch, with no nested question or entry in the recent-actions journal. Check the catalogue entry or website address and cancellation again in the worker immediately before launching. An expired worker must not launch later.

If a tool reports an unknown outcome, the request ends with the Windows unknown-outcome message. This includes an unresolved UI Automation Invoke after 400 ms, even after approval. Windows may still finish the action. No further action or model call follows in this request.

Judge the receiver, its pressable ancestors (including buttons, links, menu items and rows) and the proposed target together. The strongest effect wins, including for a click to focus a field. The field's own name is no effect, except for Enter. General acceptance controls such as OK inherit risk from the surrounding controls, text and window, document, pane or group captions. Captions alone never turn an ordinary control into a dangerous one. Detect terminals by process, class, automation id or the control and its close containers. Window and page titles alone cannot establish a terminal. Language-specific names come from the installed control word catalogues.

| Judged | Actions |
|---|---|
| Refused | Jarvis's own windows, windows that run as administrator, sign-in and security windows, password fields; typing, keys, dragging or right-clicks in terminals and script consoles; the Run box, Win+R and Win+X |
| Confirmed in a dialog | Uninstalling, formatting a disk or drive, recognised system locations, bulk deletion, restarting, shutting down and launches requiring a desktop dialog |
| Confirmed by voice or PC chat | Sending or posting, buying or paying, deleting, accepting a prompt for any of these, launching program files or installers, buttons that install, and keys that do one of these |
| Routine | Window actions, safe catalogue apps and websites, clicks including double clicks and unnamed points, dragging, typing in a verified field, scrolling, waiting and keys without an identified risk |

- Enter and Space inherit the identified effect of the focused control. Enter in a native dialog checks the dialog too.
- Keys that press a visible button are judged as that button: Ctrl+Enter in a field beside Send, Submit or Buy, Alt with the first letter of such a label, and Enter in a message box beside Send. Enter in a field of a form that pays counts too. Enter elsewhere is routine: in search boxes, address bars, the body of a letter and ordinary forms.
- Closing a window or tab by keyboard is routine; the application asks about unsaved work itself. Delete asks outside a text field, and Ctrl+D only in File Explorer.
- A program file is recognised by its extension at the end of a name, or anywhere in the label of a button. `.js` and `.com` count only for items in a folder, since elsewhere they are product names and addresses. A button installs when its label starts or ends with a phrase from the catalogue. Links do not, since a page can only download. File Explorer hides extensions by default, so a program whose visible name has none is not recognised there.
- The question for sending, buying or deleting names its destination when the window says so (`destination.py`): the recipient from a labelled field, the text beside its label or a message box that names a person or channel; the amount for a payment; the selected items for a deletion. It is read when the question is asked, compared when the answer arrives and, once that reading is 250 ms old, again right before dispatch. The selected conversation is compared too, but not spoken. A changed or missing destination cancels the approval, and the next look asks again with the new one. A destination known only from text recognition is compared by its thumbnail region. A window that names none asks without one.
- Uncertainty alone requires no approval. Check both ends of a drag. Control uses its own risk phrases in the existing locale catalogues.
- Typing requires a directly identified text field and a complete ancestry. A document containing a button or terminal does not make that target editable. A final newline becomes a separate Enter. Internal line breaks and tabs require either a recognised native text document or an explicit full replacement through the field value pattern.
- Mark a proposed point before asking. Each approval covers exactly one action once, even for consecutive actions in the same window. A PC voice question takes live speech told apart from the question's own sound (`../listening/listening.spec.md`, Answering a question). A question cut off by a lost speaker is withdrawn. A PC chat question takes the user's own typed answer in that channel. A phone, shared speaker, model interpretation, queued voice request or attachment cannot answer either. Desktop dialogs are answered on the PC only.
- Check the live chain again on pattern fallback, after pointer movement and at dispatch. Verify both ends of a drag. After focusing a field, after Select All and before each typing chunk, the focus must still be in the original field: the same window, process and control by its UI Automation identity. Captions, names and sizes change with the typing and do not count. Typing that stops after its first characters has an unknown outcome and ends the request, so it is never typed twice. Any change ends the batch for another look.
- A stop counts up to the last moment: it is checked after every lookup and before every click, key and message to a provider.
- Use a control's own UI Automation pattern first. When input is off or another window covers the point, look up a listed target directly under the original window handle. Require a single match by kind, listed name and bounds in the bounded tree, with the same live ancestry at dispatch. Never fall back to physical input from that lookup. Prefer value and scroll patterns too. When the pointer is needed, return it unless the user moves it. Without `autopilot_input_enabled` the window APIs, launches and patterns still work.
- A no, or no answer in time, ends the request. A new request or the end of the session withdraws the question; a question on the side leaves it open.

## Privacy

With a brain on this PC nothing leaves it. With any other, the permitted Control window list, the redacted controls and texts of the window in front, its picture when one was taken, the request and what was done go to that provider while the session is on: only with `autopilot_share_with_cloud`, and never from an excluded application. The overlay and the start message name the provider. `autopilotControl` is never offered to a cloud model. Labels travel to the desktop app over the private pipe and are kept out of its log window.

The value of a field is read only when its label names a recipient or an amount and it is not a password field. It is used in the question on this PC and is never sent to a provider or logged.

Every screen-derived turn, including an approval result or announcement, carries the private source `autopilot`. It stays out of console output, the diary, later model contexts and the speech intent judge, including delayed playback. The desktop may display the live text from memory. The chat database and phone receive only a placeholder.

### Local session logs

`autopilot_diagnostics` accepts `true`, `false` or `"auto"` (default). Automatic logging applies to development builds and source runs only, excluding tests. The desktop, bundled daemon and subprocess use the same build stamp from `jarvis.get_version()`. A change ends the current session. Logging does not depend on voice debug.

- Each visible session has one UTF-8 JSON Lines file in `autopilot-logs` beside the configured database. Each event identifies UTC time, elapsed milliseconds, session and request. Request zero covers the session. The header records version, level, brain, model, effort and permission flags. Switching levels keeps the file.
- Record live readings and corrections, whether addressed, final wording, timing and result of each look and checked decision, action kinds and targets, the safety tier, rule and reason, questions and their outcomes, input pauses, replies and why work ends. A failed model answer contributes shape and reason only. Exceptions give types and stack locations without messages, source or local values.
- Keep only the application, cached root caption, counts and capture status from a look and the name and type of chosen controls. The caption is never added to model input. No pictures, OCR lines, password fields, control lists, excluded windows, audio or raw model answers. Record the length of text sent to a field. Hold Control wording in memory until the request ends so typed values can be withheld from it. Scrub secrets and truncate strings, keeping only hosts from URLs. These files never feed Logs, reports, history, memory or model input.
- A bounded queue hands writing to a worker. Each line is readable immediately. Stop queues the final record and the worker drains and closes without holding up Stop. A write failure or queue overflow disables logging for that session and issues one debug notice without content. Each logged session removes logs older than 14 days, then the oldest first to keep at most 50 MB including its own file. Deletion only targets session filenames in this folder.
- Settings opens the folder and offers confirmed deletion. `python -m jarvis.autopilot.diagnostics` shows the latest timeline and skips an incomplete final line.

## Live speech

The microphone callback pins every block to the visible session and level at capture. The first block after a change starts with fresh detector and utterance state. Old queued audio cannot enter a new session or cross back into ordinary listening. In Guide and Control you can give instructions without the wake word, even during a decision, an action or speech. Anyone within earshot can give routine instructions when speaker verification is off. Starting Control, including changing level from Guide, still requires the name or recognised owner speech. A finished yes or no at the PC answers this session's voice question throughout its lifetime without the wake word or follow-up window. Only the question's own playback completion enables it. If audio is unavailable, show the question and take answers from then. Speech must start afterwards, outside possible echo. An active verifier requires the owner. A refusal wins. A partial or cut reading, chat, a different session, phone or satellite never answers a voice question. Explain an unused answer aloud once per question and in the overlay. An expired question requires a new request. Desktop confirmations stay on the desktop. A bare configured stop always works.

- Speech onset starts a local look and prepares the chosen model. The first decision can use that look for up to three seconds. Control checks the original look time against the user's input. All screen, lock, consent, takeover and cancellation rules apply.
- The listener sends redacted words agreed by two local passes to the session planner, without the intent judge. The planner decides whether the first instruction is complete. An unfinished, ambiguous or paused instruction waits. A Guide mark can appear on a partial reading. In Control a model decision is kept and used only when the full reading has exactly the same words. Any other full reading supersedes it.
- Only a direct left/right window placement or verified adjacent Chrome tab move can start during speech. Two passes must agree through the continuation word after the complete clause, as in "move Chrome left and also". Wait for the finished reading for switches, clicks, typing, any other key, approval and every model action. Hold early moves on a correction, a cut, possible echo, an open question, speaker verification or takeover. A newer pass may veto pending work even before its words are agreed.
- Record successful placements in the utterance. A repeated prefix or recognition loop cannot move the same window twice. When the prefix still matches, handle the remaining words with the verified actions in history. If a moved window is in the background, a follow-up click or toggle needs the planner to resolve which window is meant. A correction can stop further work. It cannot undo a move already handed to Windows.
- One decision runs while further words replace the queued reading of that utterance. A new instruction supersedes an older one and can refer to the preceding spoken request and recent steps. Only the current instruction can match a window title. An uncertain outcome ends the entire instruction and is reported once.
- An utterance whose full reading is empty, fails, is discarded or never reaches Whisper is cancelled. Remaining work is discarded and its mark goes away. A verified early move stays in place.
- One check right before every dispatch decides whether the request may still act: the session, the request and its words are current, Windows is unlocked and the user's own input is quiet. If someone has just started to speak, the action waits up to 1.2 seconds for their first words, so a correction in a new sentence can take it back.
- A visible session alone gives no access to ordinary fast commands or other models. Authorised side questions go on to the ordinary reply once. The live request takes the query lock for at most ten seconds of waiting. Mouse or keyboard takeover pauses a step for up to a minute. Each stage lasting about two seconds shows what is taking time. Only one spoken progress line is allowed per instruction across stages, revised words and ordinary reply waits. It requires a quiet microphone and idle playback, goes into no history and is withdrawn on Stop or answer. An unavailable model or failed look says why, but never while the user is still speaking: a reading that fails waits, and the finished sentence is tried afresh. The same failure is said once and then only shown in the overlay, until a request is answered or the user addresses Jarvis by name.
- The overlay displays the latest redacted words over the private pipe. They stay out of ordinary logs, the ambient buffer and history on disk. Only the private session file can hold those words. With a permitted remote brain, live requests go to that brain under the same sharing rules as finished requests. The microphone audio stays local. See [Listening](../listening/listening.spec.md) and `evals/measure_autopilot_live.py`.

## Settings

| Key | Default | |
|---|---|---|
| `autopilot_enabled` | `false` | read when Jarvis starts |
| `autopilot_hotkey`, `autopilot_hotkey_level` | empty, `guide` | read when Jarvis starts |
| `autopilot_excluded_apps`, `autopilot_idle_minutes`, `autopilot_max_steps` | empty, 5, 25 | read when Jarvis starts |
| `autopilot_diagnostics` | `"auto"` | live, changing it ends a running session |
| `autopilot_brain` | `follow` | |
| `autopilot_local_model` | empty | the chat model |
| `autopilot_codex_model`, `autopilot_codex_effort`, `autopilot_codex_fast` | `gpt-6.1-terra`, `low`, `false` | |
| `autopilot_claude_model`, `autopilot_claude_effort` | `sonnet`, `low` | |
| `autopilot_share_with_cloud` | `false` | only exactly `true` counts |
| `autopilot_input_enabled` | `false` | only exactly `true` counts |
| `autopilot_resume_ms` | 1500 | |

Those from `autopilot_brain` on apply as soon as they are saved, which ends a running session.


### Live Windows check

Run `PYTHONPATH=src python -m evals.measure_autopilot_windows [codex|claude]` with an existing sign-in to that subscription (Codex by default). The check creates a temporary Chrome profile with two local test pages and a separate test window. Only these windows reach the model. Capture and physical input stay off. The check uses simulated speech playback and a final transcript for the Delete approval. It reports approvals, clarifications, steps and elapsed time per task, skips the other-screen case without exactly two displays and stops on user input.
