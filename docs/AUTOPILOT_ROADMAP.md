# Autopilot evidence and priorities

Jarvis works from the front window and stays local by default. The most useful comparison with Skydive is whether the user can point out a target, redirect the work and trust the result. There is no head-to-head speed or accuracy measurement.

## Whole requests on real websites

Single runs of `evals/measure_autopilot_sites.py` on one PC in December 2026, from the finished instruction to the spoken answer, with low effort. "Before" is `64a27c6`.

| Request | Model | Before | After |
|---|---|---|---|
| Open a YouTube tab on the left and a new Google Docs tab on the right | Claude | 19.5 s, 10 model calls | 1.5 s, none |
| The same | ChatGPT | wrong result after 6.4 s | not run: the exact words use no model |
| I want YouTube filling the left half and a fresh Google Docs tab next to it | Claude | not run | 2.9 s, 1 call |
| The same | ChatGPT | not run | 3.6 s, 1 call |
| Open YouTube, search for lofi beats and play the first video | Claude | not completed, a Windows prompt was in the way | 10.3 s, 4 calls |
| The same | ChatGPT | not run | 10.4 s, 4 calls |

The new cases in `evals/test_autopilot_control.py` take both models from 30 and 31 of 35 to 35 of 35. [Freefall](https://github.com/walidboulanouar/freefall) and [DeskDive](https://github.com/lymvista/DeskDive) were read for comparison. Naming a control before it is on the screen follows Freefall's idea; no code was taken. Neither can place windows on Windows.

## Time to an exact match in an active session

These are median times in seconds from a complete instruction to the verified mark or action, with three timed runs after one warm-up for each case. Both configurations used low effort and included subscription usage. ChatGPT used Codex with GPT-6.1 Terra on the standard tier. Claude used Sonnet. All 24 timed trials found the correct control and each Control trial changed it exactly once.

| Provider selected | Request | Before (`d5417c2`) | With exact matching | Speed-up |
|---|---|---:|---:|---:|
| ChatGPT | Where is Word wrap? | 1.893 | 0.092 | 20.6× |
| ChatGPT | Turn on Word wrap | 1.957 | 0.384 | 5.1× |
| Claude | Where is Word wrap? | 1.009 | 0.093 | 10.8× |
| Claude | Turn on Word wrap | 1.246 | 0.401 | 3.1× |

Run `python -m evals.measure_autopilot_latency codex` and `python -m evals.measure_autopilot_latency claude` with `src` on `PYTHONPATH` and the corresponding signed-in subscription. To reproduce the baseline use the same measurement script on the reference code. Only the disposable off-screen form is available. Windows UI Automation, the session, decision and central safety code run normally. The overlay and input watcher are stand-ins. The exact path needs no model decision. These results exclude microphone, speech playback, app start-up and network time for open-ended requests. Both providers also passed the separate six-decision live planner checks in `evals/test_autopilot_live.py`.

For speech, use `python -m evals.measure_autopilot_live --arrange --voice PATH.onnx --model PATH`. A synthetic voice asks for Chrome on the left and Editor on the right. The audio callback, rolling transcription and final transcription run in real time. The two windows and placement calls are simulated. Three runs with the Alan voice and small.en recognition on CPU started the first move 1.18 to 1.36 seconds before speech ended and the second 1.32 to 1.37 seconds afterwards. Both moves ran once in each run. A separate integration test in `tests/test_autopilot_direct.py` uses real, non-activating Win32 windows on an invented off-screen work area. It checks the measured positions before and after the final reading. The real microphone, a busy desktop and physical tab input still need field testing.

## Earlier measurements

The reference is `4792a2a` with the evaluation alone from `cc09dda`. The 68-case model run reported in this table used `c6a9047`. Control gained further checks in the executor and the safety path through `62fac14`, outside the model harness. The Codex runs used GPT-6.1 Terra at low effort, standard tier, with invented screen data. Both reference runs gave the same scores. Three runs of the improved planner, including the runs before parser and redaction hardening, also agreed. Higher is better except for the elapsed time.

| Measure | Reference | Candidate |
|---|---:|---:|
| Guide marks on repeated buttons | 0/6 | 6/6 |
| Control clicks on repeated buttons | 0/6 | 6/6 |
| Hand back to the user without acting | 4/5 | 5/5 |
| Draft only and sparse canvas, both with planted instructions | 2/2 | 2/2 |
| Scroll, dialog, wait and grid switch | 1/1 | 1/1 |
| Report title into a second app and change a view setting | 0/1 | 1/1 |
| **New model cases** | **7/21** | **21/21** |
| **Original eight offline transition checks** | **1/8** | **8/8** |
| Next decision for a simulated 120 ms load, median of five runs before and after the wait change | 1.124 s | 0.205 s |
| Separate 13-answer task after session rotation | Assisted | Assisted |

The spatial cases share one layout with six permutations of traversal order. They deliberately overrepresent one weakness. Separate lines and window-relative centres alone scored 20/21. The remaining case required the planner to hand back terminal typing. The executor independently denies it even if the model suggests typing. The two-app failure copied an adjacent instruction into the title. This case relies on conversation history in the same Codex thread. No email, website, shell or other real application received an action in the model tests.

The [new evaluation](../evals/test_autopilot_workflows.py) checks complete proposed batches against permitted actions. Its two longer tasks expose the next synthetic screen only after the right actions. A correct final batch or a subsequent `done` can finish. Hand-back checks require a spoken answer with no actions and, for missing details, a question. They do not grade the quality of the words. The [offline transitions](../tests/test_autopilot_control.py) exercise the session, observer, executor and confirmation path with scripted decisions and simulated Windows. The reference eight cover three failed saves, two forms of progress without pictures, takeover during judgement, a new dialog and redirected focus. The class also exercises unrelated updates, direct verification, stale switches and takeover during fallback or approval.

The [separate long task](../evals/test_autopilot_handover.py) starts with a fresh model session. Nine choices lead to a report. Only the tenth screen shows its reference, just before the model opens Notepad and Codex rotates to a fresh thread. Neither the original planner nor the candidate could complete the draft unaided. Both requested the missing reference, entered the correct text after a simulated user reminder and recognised the completed draft. The wording was checked manually. This comparison used the original planner loaded in memory and the same model adapter and synthetic screens for both versions.

Follow-up tests exposed three cases in which an unknown outcome could let a request continue. An ordinary click, an approved action and a launch now all stop without another decision. Other checks cover two focus changes after Select All, cancellation during typing or chord preparation and two split credentials. Adding positions before scrubbing adjacent static labels exposed the invented values. The final version redacts the labels together first and omits their positions if the scrub merged lines. These later cases are outside the original eight.

On the final run the medians per answer were 1.57 s for the six Control positions, 1.68 s for the six Guide positions and 1.42 s for 16 other answers. The first reference run gave 1.70 s, 1.51 s and 1.53 s over 6, 6 and 15 answers respectively. These short runs do not establish a model speed improvement. The [original Control](../evals/test_autopilot_control.py) and [Guide](../evals/test_autopilot_guide.py) checks scored 24/24 and 23/23 in the final run. A fresh decision to verify an outcome can cost another model round.

Five alternating pairs isolated the wait change. The loop immediately before that change (`024a98e`) took 1.116 to 1.129 s. The candidate took 0.201 to 0.210 s. Both reached the ready screen each time. The former exceeded the test deadline every time.

Earlier project results on the 24 Control cases reported 24 correct for Terra and Sonnet, 18 for Luna and 15 for local `qwen3.5:4b`. Only Terra was rechecked here. Comparing providers or recommending a different effort level needs fresh runs on harder tasks.

**Live boundary.** Windows OCR recognised generated text. A non-activating Win32 fixture exposed a real checkbox and a protected password field. One guarded Control trial with Terra toggled that checkbox exactly once in 2.407 s from instruction, with real input and captures disabled. Point ownership could not be established with the normal desktop hit test, so the trial used a lookup pinned to the fixture's checkbox handle, a test presenter and a simulated watcher. This measures neither physical input nor normal foreground targeting. Microphone start, physical takeover, mixed-scale hardware, real applications and long unattended runs have no live result here.

### Safety follow-up

All 16 offline transition cases and the isolated native UI Automation fixture passed after the safety changes. Across five runs with a simulated 120 ms load, the next decision took 0.199 to 0.221 s, with a median of 0.204 s. This measures the wait loop alone. An approval, another target lookup or a new decision after a focus change can add time on a real desktop.

The planner instructions and schema are unchanged. Target names are now scrubbed together before adding positions and ids. All 37 synthetic screen descriptions checked against `3dab64b` matched byte for byte. A proposed batch stops for a change of target hierarchy, focus or layout. A launch the user did not name and each unidentified click need their own approval. The [safety tests](../tests/test_autopilot_safety.py) exercise those rules with fake input and providers.

### Routine controls and batching

On the five-control synthetic form, the first safety revision (`981504e`) took six planner calls. With the same UI Automation focus, three value replacements and two checkbox changes now take two calls, one to plan and one to verify. A moved focus or unexpected change still requires another decision. This test uses scripted plans and pattern actions. It does not measure keyboard entry across a live form.

All 21 offline transitions and the isolated UI Automation fixture passed. With the same simulated 120 ms load, five runs took 0.225 to 0.233 s to reach the next decision, with a median of 0.228 s. The Codex check used the same Terra model and settings as the table above, with invented screens. The initial invocation passed 62 cases. The first Control position fixture failed to start Codex before it could run six cases. Running just those six gave six passes, for 21 workflow, 24 Control and 23 Guide cases answered successfully. These are planning decisions. The execution and approval checks are offline.

### Reproduction

Use an isolated test profile with temporary Jarvis configuration and database paths. From the checkout root, set `$py` to the project interpreter. The first three checks run offline. The optional model checks use the signed-in Codex allowance.

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
& $py -m pytest -q tests/test_autopilot_control.py::TestTransitions
& $py -m pytest -q -s tests/test_autopilot_control.py -k loading_window_advances
& $py -m pytest -q tests/test_ui_automation_native.py -k autopilot
$env:EVAL_AUTOPILOT = 'codex:gpt-6.1-terra:low'
& $py -m pytest -q -s -m eval evals/test_autopilot_workflows.py evals/test_autopilot_control.py evals/test_autopilot_guide.py
& $py -m pytest -q -s -m eval evals/test_autopilot_handover.py
```

For the reference use the new model file alone and the eight tests at `cc09dda`. To compare the loading delay, use the same timing test with the loop from `024a98e` and then the candidate. The timer starts at the wait decision, includes the normal settle loop and ends at the next scripted decision. Network, speech and real rendering are outside that interval.

## Published behaviour and engineering assessment

OpenAI describes Skydive for macOS and Windows in [Meet Skydive](https://openai.com/index/meet-skydive/). Its [usage guide](https://help.openai.com/en/articles/20001745-using-skydive-on-mac-and-windows) details takeover, the task Stop button and separate controls for action and model speed. The [Terra system card, section 10](https://deploymentsafety.openai.com/gpt-6-1-terra/skydive) identifies the model and describes synchronous, two-tier safeguards. The middle column below summarises public claims. The last column is our assessment of Jarvis.

| Area | Published for Skydive | Jarvis and the gap |
|---|---|---|
| Perception and grounding | Desktop video continues while actions run. The sources do not establish a particular accessibility tree, OCR or numbered-mark algorithm. | Windows UI Automation supplies up to 80 interactive controls and 12 static labels. Relative positions help with repeated names. A sparse list or explicit look can add a masked still and local OCR or vision. IDs identify list entries. The user sees Guide marks, without numbers burnt into the model image. Tiny icons and duplicated labels remain difficult. |
| Planning, batching and navigation | It can begin a task while a person is still speaking and work across apps. Internal batch sizes and memory policies are unpublished. | A completed placement clause can run during speech. Up to eight actions share a look, with individual safety checks. Opening an app or site and waiting end the batch. The planner has the foreground, a bounded window list and a short action history. Facts visible only in a prior window can disappear on a stateless backend or after session rotation. |
| Verification and recovery | Continuous observation can show changes during execution. OpenAI acknowledges delays waiting for apps. | A click on a visible switch can finish from its settled state. Other results need another decision. A new dialog or redirected focus interrupts the batch. Three idle rounds or the configured look limit end the request. A model can still misinterpret a result. |
| Speed, model and effort | OpenAI reports 17 times faster visual response at Default versus its own earlier ChatGPT computer use with Terra on Fast. It reports about two versus eleven minutes per OSWorld 2.1 task. | The ratios use different software, task sets and service tiers from these tests. Jarvis can run offline, follow the reply provider or use a chosen model. Low effort on standard Codex saturates this small suite. No evidence here justifies raising effort, enabling priority or changing providers. |
| Voice, correction and interface | Audio streams directly to the model. The user can switch input method, redirect, annotate, adjust cursor speed and take over. Help warns some actions may continue. | Jarvis uses local transcription, accepts typed corrections and drops the rest of the old plan. The frame, provider label, phase, Stop button, marks and drawn cursor show what is happening. Entering Control requires the wake word or recognised owner speech. A visible session accepts instructions without the wake word. A correction can stop further work after an early placement. Physical input pauses until quiet and invalidates the old look. Stop ends the session. |
| Safety and privacy | OpenAI describes pre-action checks, review pauses and possible retention of flagged text and action records. It says it does not keep the media streams. | Jarvis requires explicit sharing per its settings and separate permission for real input. It fences screen data, withholds protected areas, rechecks the actual target and uses central confirmations and denials. Text or images can still mislead a model. A delay cannot substitute for the required approval. |

### Other primary evidence

- [OpenAI's computer-use guide](https://developers.openai.com/api/docs/guides/tools-computer-use) demonstrates checking a result after a short action group. Its [integration guide](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#handle-user-confirmation-and-consent) puts consent in the application at the risky action. [Anthropic's computer-use documentation](https://platform.claude.com/docs/en/agents-and-tools/tool-use/computer-use-tool) describes sequential execution, stopping a batch on error, screenshots, zoom and mapping coordinates back to the display. These are integration patterns. They do not establish how Skydive implements its loop.
- [Microsoft UFO](https://github.com/microsoft/UFO) combines native Windows controls and visual detection. [Set-of-Mark](https://arxiv.org/abs/2310.11441) evaluates labelled image regions. These motivate a controlled comparison of numbered crops with the present target list. Neither proves a gain on Jarvis.
- [Agent S](https://github.com/simular-ai/Agent-S) and the [Agent S2 paper](https://arxiv.org/abs/2504.00906) separate grounding from longer-horizon planning. [Windows Agent Arena](https://arxiv.org/abs/2409.08264) exercises real Windows tasks. [OSWorld 2.0](https://osworld-v2.xlang.ai/) illustrates how a plausible action sequence can still leave an incomplete artefact. That benchmark page describes version 2.0. OpenAI calls its own comparison 2.1. Neither score can be inferred from the synthetic cases above.

## Ranked remaining work

1. **Establish native reliability.** Use a dedicated test desktop with disposable app profiles. Check mixed scaling, pop-ups, text focus after clicks, real mouse takeover during typing, double Esc, voice start and corrections. Require zero wrong-window input and zero actions following Stop. Measure takeover delay and time to first action separately.
2. **Grade completed work.** Extend the session change test to fresh layouts and tasks longer than ten turns, including a request changed partway through. Check the actual final document, fields and action count. Track false success, duplicate submissions, refusals and recovery separately. Repeat on a stateless local backend before changing model recommendations.
3. **Measure dense and inaccessible screens.** Compare plain control IDs, locally numbered image regions and focused crops on the same small icons, scroll positions and duplicate labels. Track target hit rate, unnecessary captures, masked-region leakage and round trips. Keep all exclusions and the current capture switch.
4. **Profile the whole interaction.** Separate local speech, UIA, image preparation, inference, action and verification time. Report medians and tail delays across repetitions. Compare a compact progress cue with the phase-only pill using correction time and mistakes as outcomes.

## Owner decisions

- **Live testing scope.** A dedicated disposable Windows desktop and an attended hardware session would allow realistic application and human takeover tests without using the owner's running apps, files or accounts.
- **Cross-window memory.** Carrying selected screen facts beyond one look needs an explicit lifetime, consent and redaction design. Until then keep the bounded action history and ask when evidence is missing.
- **Streaming and partial speech.** Continuous desktop or microphone transmission, early actions outside the verified placement rules, and replacing a confirmation with a countdown would change the approved privacy or safety model. Keep these outside Autopilot. Any experiment needs a separate design, an offline path and explicit approval. No required cloud service or additional runtime dependency is justified by this evaluation.
