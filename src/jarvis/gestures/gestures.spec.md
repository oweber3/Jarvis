# Gestures: hand tracking and gesture snapping

Webcam hand tracking that turns camera frames into hand landmarks for gesture control. This spec covers the hand-tracking pipeline, landmark recordings, the diagnostic command and gesture snapping, which moves windows into FancyZones zones, scrolls and zooms them with the user's hands, clicks where the user points when they say so, and starts listening when the user raises a hand. Gestures are built on the `HandFrame` stream the pipeline produces.

## Principles

- **Local only.** Detection runs on this machine with Google's MediaPipe Hand Landmarker on the CPU. No frame, landmark or result leaves the machine. The only network request is the one-time model download described below.
- **Frames stay in memory.** Camera frames are flipped, searched for hands and dropped. They are never written to disk, logged, sent anywhere or kept after detection, and Jarvis never shows them. Subscribers receive landmarks only, never pixels. The one place frames are shown is the diagnostic command's `--preview` window, which the user opens explicitly to see what the camera sees; it shows the newest frame live on screen, keeps or saves nothing, and on Windows is kept out of every screen capture, so the camera image never reaches a screenshot (including the `screenshot` tool and so a model), a screen share or a recording.
- **The camera is on only while the pipeline runs.** `stop()` releases the camera, so the webcam light goes off. Nothing in Jarvis starts the pipeline on its own: the diagnostic command and the gesture feature start it explicitly.
- **Honest about failure.** A missing MediaPipe install or model keeps the pipeline off and says why once on the console. A busy or unplugged camera is retried in the background and reported once, with recovery reported once too.
- **Platform-neutral.** The pipeline uses OpenCV for capture and knows nothing of windows, tools, the reply engine or the LLM.

## Modules

| Module | Role |
|---|---|
| `gestures/hand_tracking.py` | Data model (`Landmark`, `Point`, `Hand`, `HandFrame`), the MediaPipe adapter, the OpenCV camera and `HandTracker` |
| `gestures/recording.py` | Writing a `HandFrame` stream to a JSON Lines file and reading it back |
| `gestures/__main__.py` | `python -m jarvis.gestures`: the diagnostic command |
| `gestures/window_snap.py` | The pure gesture model: finger curl, `FingerReader` (each finger up or down with hysteresis, and whether a frame lets go) and the raised-finger count, the One Euro filter, desktop clamping and `WindowSnap`, which turns `HandFrame`s into pointer moves, grabs, window moves and snaps |
| `gestures/window_snap_service.py` | `WindowSnapService`: one `HandTracker`, one `WindowSnap` and a watchdog, started and stopped together |
| `gestures/snap_state.py` | The shared on flag (with heartbeat) the desktop app's pointer ring reads |
| `gestures/preview.py` | The diagnostic preview window and its drawing |
| `tools/builtin/gesture_control.py` | The `gestureControl` tool: start, stop and status, wiring the service to the Windows output |
| `platform/windows/window_snap.py` | The Windows output: monitor rectangles, the pointer, grabbing, moving and snapping windows (see `platform/windows/windows.spec.md`) |
| `utils/model_files.py` | Downloading a model file once and verifying it against a pinned SHA-256 (shared with face tracking) |

## Data model

All types are immutable.

- **`Landmark`** is an `IntEnum` of MediaPipe's 21 hand points: `WRIST` (0); `THUMB_CMC`, `THUMB_MCP`, `THUMB_IP`, `THUMB_TIP` (1 to 4); and `MCP`, `PIP`, `DIP`, `TIP` for `INDEX` (5 to 8), `MIDDLE` (9 to 12), `RING` (13 to 16) and `PINKY` (17 to 20).
- **`Point`** is a named tuple `(x, y, z)` of floats.
- **`Hand`**:
  - `side`: `"left"` or `"right"`, the user's own hand.
  - `score`: MediaPipe's confidence in `side`, 0 to 1.
  - `points`: 21 `Point`s in image coordinates of the user's (mirrored) view. `x` runs 0 to 1 from the user's left to their right, `y` 0 to 1 from top to bottom, and `z` is depth relative to the wrist on roughly the same scale as `x` (negative is nearer the camera).
  - `world`: 21 `Point`s in metres, centred near the middle of the hand, in the same mirrored orientation. These are independent of how far the hand is from the camera, which makes them the right input for sizes and distances such as how far a finger is folded.
  - `point(landmark)` returns `points[landmark]`; `world_point(landmark)` returns `world[landmark]`.
- **`HandFrame`**:
  - `time`: when the frame was captured, in seconds on the high-resolution monotonic clock (`time.perf_counter`).
  - `width`, `height`: the frame size in pixels, for converting `x`/`y` distances into a consistent aspect ratio.
  - `hands`: zero, one or two `Hand`s. Every processed frame is delivered, including frames with no hands, so subscribers see a hand leave.

## Mirroring

Each frame is flipped horizontally before detection, so the pipeline sees what a mirror would show. MediaPipe assumes this mirrored input when it labels hands, so `side` names the user's own hand and moving the hand to the user's right increases `x`. Flipping a camera frame before it reaches the pipeline therefore swaps every `side` and maps every `x` to `1 - x`.

## The model

The Hand Landmarker model (`hand_landmarker.task`, float16, version 1, Apache 2.0) is fetched from Google's MediaPipe model storage on the first start and saved under `~/.local/share/jarvis/models/`. It is verified against a pinned SHA-256 before it is saved and every time it is loaded; a file that does not match is replaced. After the first download, hand tracking works fully offline. A model that cannot be fetched or verified raises `ModelUnavailable`, which keeps the pipeline off.

`utils/model_files.ensure_verified_file(filename, url, sha256, what, fetch=None)` implements this for any model: it returns the path of a verified file, downloading it when missing or corrupt and writing through a `.part` file so a failed write never leaves a partial model in place. A download that fails or does not match the checksum raises `ModelUnavailable` with a message naming `what`, and nothing is saved.

## Detection

`MediaPipeHands(model_path, max_hands=2)` wraps the Hand Landmarker in video mode:

- It is called with a BGR frame (as OpenCV delivers it) and a capture time, and returns a tuple of `Hand`s.
- `max_hands` is the most hands it looks for. With one, MediaPipe follows that hand from frame to frame and does not search the rest of every frame for a second one, which more than halves the cost of a frame with a hand in view. The landmarks of a hand are the same either way; the only difference is which hand is reported when two are in view.
- It runs on the CPU. MediaPipe's GPU delegate is not used: on Windows it is not available, and asking for it still runs the model on the CPU.
- It flips the frame, converts it to RGB and runs detection with MediaPipe's default confidence thresholds (0.5).
- Video mode needs strictly increasing timestamps, so it never passes one that is not later than the last.
- MediaPipe is imported only when the adapter is created. Without it, creating the adapter raises `ImportError`.

## Camera

`OpenCVCamera(index)` opens the webcam at that index with OpenCV, asking for 640 x 480 at 30 frames per second to keep detection cheap. On Windows it tries Media Foundation first and then DirectShow, because some webcams open only through one of them; the automatic choice is never used, as it also probes depth-camera drivers. A backend counts as working only when it opens the camera and delivers a frame. `open()` returns whether the camera opened, `read()` returns a BGR frame or `None`, and `close()` releases it.

The size and rate are requests. A webcam delivers what its driver allows: in dim light many lower their frame rate to expose longer, whatever size and format are asked for, so the rate the pipeline sees is the camera's, not the detector's. The capture size does not change the cost of detection, because MediaPipe scales every frame down to its own input size, so 640 x 480 stays.

## `HandTracker`

`HandTracker(camera=0, *, hands_factory=None, camera_factory=None, max_fps=30, max_hands=2, idle_fps=None, idle_after=3.0, clock=time.perf_counter)` runs the pipeline. `camera` is the webcam index; the factories replace the MediaPipe adapter and the OpenCV camera in tests. `max_hands` is passed to the default MediaPipe adapter.

- **`start()`** loads the model and the adapter, then starts two threads and returns `True`. If MediaPipe is not installed, or the model or adapter cannot be loaded, it says why once on the console (`✋ Hand tracking is off: ...`, with a hint where one helps) and returns `False`; nothing is started and the camera is never opened. Calling `start()` while running returns `True` and changes nothing.
- **The capture thread** opens the camera and keeps only the newest frame, replacing any frame detection has not reached yet, so detection always works on the latest image and never falls behind. Frames are read no faster than `max_fps`. If the camera cannot be opened or stops delivering frames, it is closed and retried with back-off (1 second, doubling to at most 5 seconds) until it works or the tracker stops. The first failure prints `✋ Hand tracking cannot use camera N` once, with the hint that another app may be using it; recovery prints once.
- **The detection thread** takes the newest frame, runs detection, drops the frame and delivers a `HandFrame` stamped with the frame's capture time to every subscriber, in subscription order. A subscriber that raises is logged and skipped; the others still receive the frame. A frame that fails detection is skipped and reported once.
- **Idle rate.** With `idle_fps` set, the tracker searches less often while there are no hands. Once no hand has been seen for `idle_after` seconds (counted from the start, then from the last frame with a hand) it runs detection on at most `idle_fps` frames a second and drops the frames in between without searching them; the camera is still read at its own rate. The first frame with a hand ends idling at once: every frame is searched again from then on. Dropped frames are not delivered, which costs a subscriber nothing: it has already been told for seconds that no hand is in view. `idle` is true while the tracker is in this mode. Without `idle_fps` (the default) every frame is searched, as the plain live readout of the diagnostic command does.
- **`subscribe(callback)`** registers a callback taking a `HandFrame` and returns a function that unsubscribes it. Callbacks run on the detection thread and should return quickly.
- **`stop()`** stops both threads, releases the camera and drops any pending frame. It is safe to call when not running and returns once the threads have finished (each joined with a 2 second limit).
- **`running`** is true between a successful `start()` and `stop()`.

Debug logs (category `gestures`) mark start, stop and the camera opening, failing and recovering, never every frame, never what the camera sees (whether hands are in view, which hands, landmarks or coordinates) and never the message of a failure while frames are flowing, only its type.

## Recordings

Recordings capture landmark streams for building and testing gesture logic without a camera. They hold landmarks only, never images, and are written only to a path the user names.

- **Format:** JSON Lines. The first line is the header `{"format": "jarvis-hand-frames", "version": 1}`. Each following line is one `HandFrame` as `{"t", "w", "h", "hands"}`, with `t` in seconds since the first recorded frame and each hand as `{"side", "score", "points", "world"}` (points as `[x, y, z]` lists, rounded to 5 decimal places).
- **`HandRecorder(path)`** is a subscriber: calling it with a `HandFrame` appends a line. `close()` flushes and closes the file. It is also a context manager.
- **`read_recording(path)`** yields the `HandFrame`s back in order, with `time` as written. A file without the header, or with a different format or a newer version, raises `ValueError`.

## Diagnostic command

`python -m jarvis.gestures` shows the pipeline's output so tracking can be checked on the real webcam.

- **Live (default):** `--camera N` (default 0) starts a `HandTracker` and prints a status line about once a second: frames per second, and for each hand its side, confidence and index fingertip position (or that it is waiting while no frame has arrived yet). It also prints when hands appear and disappear. `--seconds S` stops after `S` seconds; otherwise Ctrl+C stops it. `--record PATH` also writes a recording.
- **Gesture snapping:** `--snap` runs gesture snapping on the real desktop (Windows only) with the thresholds from the user's config file, whether or not `gesture_snap_enabled` is on, so it can be tried and tuned without restarting Jarvis. The camera is `--camera N` when given, otherwise `gesture_snap_camera`. It prints the same on and off lines as the tool and, about once a second, the side of the hand in view, each finger's curl (index, middle, ring, little), the gesture it reads as and the state, to help choose the thresholds. `--seconds` or Ctrl+C stop it, and stopping lets go of a held window and releases the camera. `--record PATH` also writes a recording. It runs on the same hand tracker as the mode (see Keeping the cost low), so after a few seconds without a hand its frames-a-second reading drops to the idle rate and a recording holds fewer frames for that stretch.
- **Preview:** `--preview` (with the live readout or `--snap`) opens a window showing the camera's mirrored image as the detector sees it, with each hand's 21 landmarks and bones drawn on it, the palm centre (what the pointer follows) marked, and a caption with the hand's side, each finger's curl, the gesture it reads as and, with `--snap`, the gesture snapping state. It uses PyQt6 and stays above other windows; the console readout continues once a second. On Windows the window is excluded from screen capture each time it is shown (`SetWindowDisplayAffinity` with `WDA_EXCLUDEFROMCAPTURE`, or `WDA_MONITOR`, which captures it as black, where Windows is too old); screenshots, screen sharing and the `screenshot` tool see what is behind it. If neither works, the console says once that the preview could not be hidden from screenshots and screen sharing. The frame is taken from the camera before detection and only the newest one is kept for drawing; closing the window stops the command like `--seconds` does.
- **Photo:** `--image PATH` runs detection once on a photo, treated as a camera frame (so it is mirrored), prints what was found and exits.
- Failures to start print the same one-time reason as `start()` and exit with status 1.

## Gesture snapping

Gesture snapping moves and scrolls windows with the hand, recognised by how many fingers are raised: one finger aims the pointer, a fist grabs the window under it and the window follows the hand, raising a finger or opening the hand snaps it into the zone under the pointer, and two fingers scroll. An open hand held up starts listening, two open hands pulled apart or pushed together zoom, and crossed wrists turn the mode off. Saying "click", "double click" or "right click" while it is on clicks at the pointer. A gesture never clicks on its own.

### Input from the user's own hand: an exception to "Jarvis never moves the pointer"

Jarvis's automation never moves the pointer or sends mouse input on its own (`platform/windows/ui_automation.spec.md`): it acts through UI Automation patterns, never through coordinates. Gesture snapping is a deliberate, narrow exception. It is not Jarvis acting: it relays the user's own hand in real time, like a pointing device. Every pointer move, window move and scroll comes from a hand movement the camera saw a fraction of a second earlier; no model, tool result, routine or other code chooses a position, a window or an amount. It sends mouse-wheel scrolling and, for zooming, the wheel with Ctrl held, but never types. Nothing outside `WindowSnap` sends this input, and `WindowSnap` sends it only from `HandFrame`s while the user has the mode on. The one mouse button press is a click the user asks for in words (Clicking by voice): it happens at the pointer the user's hand placed, only while the mode is on, and only from a request made at the PC; no gesture, model or routine chooses where it lands. The Windows code that moves the pointer and windows, scrolls, zooms and clicks for it (`platform/windows/window_snap.py`) is used by gesture snapping only and offers no tool action that moves or scrolls anything or clicks anywhere but the pointer.

### Turning it on and off

- **Off by default.** `gesture_snap_enabled` (default `false`, Settings > Computer control > Gesture control > Allow Gesture Control) offers the `gestureControl` tool and its fast-path phrases. With it off the tool is not registered, nothing can start the camera for gesture snapping, and the phrases fall through to the model, which has no tool for them.
- **Started only when asked.** The setting does not start the camera. The user starts the mode by voice or text ("start gesture control") and stops it the same way ("stop gesture control"). Both go through `gestureControl`, the normal tool path and central safety. Both actions are routine (`SAFE`), so the phrases are fast-routed. The camera runs only while the mode is on.
- **Windows only.** The tool is registered only on Windows, where the output exists.
- **Not offered to cloud models.** `gestureControl` is never in a Codex or Claude tool snapshot (`bridge/bridge.spec.md`): a cloud model cannot turn the camera on, a call it makes for the tool by name is refused, and a routine it runs that has a `gestureControl` step fails validation before any step runs (`routines/routines.spec.md`). The fast-path phrases work in every reply mode because the fast path runs before any bridge.
- **Started only at the PC.** A request from a paired phone (`remote/remote.spec.md`) may stop gesture snapping or ask whether it is on, but `start` refuses it ("Gesture snapping turns the webcam on, so it can only be started at the PC."), whether it comes as a phrase, through the local model or as a routine step, and also when the step runs after the user approves its routine in the desktop dialog. The tool reads the request's origin from the request scope (`tools/request_scope.py`); an approved action keeps the origin of the request that raised it.
- **Stopping lets go.** `stop()` leaves a held window where it is (no snap) and ends a scroll, then stops the hand tracker, which releases the camera. It is safe to call at any time and returns once both are done, also when another thread (crossed wrists) is already stopping it. The daemon calls it on shutdown, and the service also registers it to run when the process exits normally.

### Gestures

The palm faces the camera. Only the index, middle, ring and little fingers are counted; the thumb is ignored.

| Gesture | Fingers raised | Effect |
|---|---|---|
| One finger | Index only | The pointer follows the hand (the centre of the palm) as an aim. Nothing is clicked |
| Fist | None | Grabs the window under the pointer and brings it to the front. While the fist is held, the window follows the hand with the pointer |
| Raise a finger or open the hand while holding | Index (with any others) | Snaps the held window into the zone under the pointer |
| Two fingers | Index and middle | Scrolls the window under the pointer, which stays still: hold the hand above or below where it was when the scroll started, further for faster |
| Open hand | All four | Pause: the pointer stays where it is until one finger is raised again |
| Open hand held up | All four, for 1 s | Starts listening, as a click on the orb would (Talking to Jarvis with a raised hand) |
| Two open hands, pulled apart or pushed together | All four on both hands | Zooms the window under the pointer in or out (Two hands) |
| Crossed wrists | Any | Turns gesture snapping off (Two hands) |
| Hand out of view | | Pause, as for an open hand |

Any other combination (for example index and little finger) changes nothing and holds the pointer still. Only one hand drives; a second hand counts only for the two-hand gestures. `gesture_snap_hand` chooses which hand may start driving: `right`, `left` or `any` (default). Once a hand drives, the hand nearest the driving palm's last position is followed whatever side it is labelled, because the tracker's left and right labels flicker for a single hand (measured on a real webcam: one hand read as the other side for several frames at a time). A palm more than a quarter of the camera's width from the last position counts as no hand, so another hand cannot take over until the driving hand is lost.

### Recognising fingers

- **Finger curl** is the distance from the wrist to a fingertip divided by the distance from the wrist to that finger's middle joint (PIP), on the `world` landmarks (metres), so it does not change with the hand's distance from the camera. A straight finger reads well above 1 and a folded one below 1.
- **Up and down, with hysteresis.** A finger is up when its curl is above `gesture_snap_finger_up` (default 1.2) and down when it is below `gesture_snap_finger_down` (default 0.95). Between the two it keeps its last state, so a finger hovering near one threshold cannot flicker. `gesture_snap_finger_down` must be below `gesture_snap_finger_up`; a configuration where it is not is corrected on load to `gesture_snap_finger_up - 0.1`.
- **A finger first seen between the thresholds is unknown** until it reads clearly raised or folded (`FingerReader`). It counts as folded for every gesture except a fist: a fist needs every finger known to be folded, so a loosely curled hand coming into view (resting, half closed) is not taken for a fist. Losing the hand forgets every finger, so a hand that comes back is read afresh.
- Measured on a real webcam with the palm towards the camera: raised fingers read 1.34 to 1.39 and folded fingers 0.64 to 0.84, in every gesture. The gap between thumb and index tips is not used: on the same camera it overlapped between a pinch, a relaxed hand and a fist.
- **Measured on many people.** The HaGRID benchmark (Tests) holds the Hand Landmarker's landmarks for thousands of people's hands making each gesture, framed as a desk webcam sees them. On it, raised fingers read below 1.2 in fewer than 1% of hands, while about 1% of fists had a folded finger reading between 1.1 and 1.2 (mostly fists turned away from the camera), which is why the raised threshold is 1.2. Curl separated raised from folded fingers better than joint angles or fingertip-to-palm distances. Half the benchmark's people tune thresholds and the other half check them: on those held out, 97% of fists read as a fist on the first frame with 99.7% of fist readings right, 11% of relaxed hands coming into view read as a fist, and 0.9% of held fists read as letting go.
- **Evidence, not an unbroken run.** A new gesture counts once it has built up `gesture_snap_debounce_ms` (default 100 ms) of evidence. Evidence is the time between frames while the hand shows the new gesture, from its second frame on, so a single frame never counts. A frame showing the gesture in force takes twice its time off it (`RETURN_DRAIN`), and a frame showing yet another change takes its own time off it (`SWITCH_DRAIN`); once it is used up, that other change starts building instead. A misread frame or two in the middle of a change therefore delays it instead of restarting it. Until a change counts the previous gesture stays in force.
- **Grabbing and letting go take longer.** A fist that would grab needs `GRAB_HOLD_SEC` (0.3 s, or the debounce time, if longer) of evidence, because a moving pointing hand is misread: measured on a real webcam at about 18 frames a second, a pointing index finger moving across the view read as folded (0.75 to 0.94) for 1 to 3 frames at a time, while deliberate fists lasted 0.3 s and more. Letting go of what a fist holds needs `LET_GO_HOLD_SEC` (0.2 s, or the debounce time, if longer), because a moving fist is misread as raising a finger for a few frames.
- **The aim is frozen while the hand changes.** As soon as the hand shows a different gesture from the one in force, the pointer stops at its current position, the anchor. A fist then grabs the window under the anchor and two fingers scroll the window under it, so the fingers' own movement while changing never moves the aim. If the change wears out before it counts, aiming resumes from where it was without a jump. While a held window is being released the window and pointer also stay still, so letting go does not shift the drop point.

### Grabbing, moving and snapping

- **Grab.** A fist grabs when it follows one finger, or straight after a pause; a fist that follows two fingers grabs nothing (see Scrolling). The window grabbed is the top-level window under the anchor (where the pointer was before the hand closed). A fist raised straight after a pause grabs the window under the palm's place. The desktop, the taskbar, a point over no window and a window still settling from the previous snap grab nothing; the pointer then stays at the anchor until the fist opens. A maximised window is restored first, keeping the pointer at the same share of its width. The grabbed window is brought to the front without taking the keyboard focus. Nothing in a grab waits for the application.
- **Move.** While the fist is held the pointer follows the hand as when aiming, and the window moves with it, keeping the pointer at the same place on the window. Moves are posted to the window without waiting for it, so a slow application never holds up tracking. A hand shape without the index finger and with fewer than three fingers raised (a fist with the little finger loosening, say) keeps holding.
- **Snap.** Letting go places the window into the zone under the pointer. A frame lets go when it shows the index finger raised (one finger, two fingers or an open hand) or at least `LET_GO_FINGERS` (3) fingers raised (an opening hand whose index lags behind). Every such shape counts towards the same change, so a hand opening through several shapes lets go once it has shown them for `LET_GO_HOLD_SEC` of evidence. Whether a frame lets go goes by that frame's own curls (above `gesture_snap_finger_up`), not the fingers' remembered states, so one misread frame never leaves a finger counting as raised while the fist's own finger reads between the thresholds. The zones are the FancyZones layouts the user set up in Microsoft PowerToys, read the same way voice placement reads them (only while `windows_fancyzones_enabled` is on, `platform/windows/apps_paths.spec.md`), for the monitor under the pointer on the current virtual desktop. A pointer in the spacing between zones snaps to the nearest zone on that monitor. A monitor without zones, PowerToys not being installed or FancyZones zones switched off leave the window where it was dropped. Placement uses the shared `windows_mgmt.place_window` (visible frame, DPI-aware, verified) on a worker thread, so tracking continues while the window settles.
- **Lost hand.** If the hand stays out of view for the lost-hand time (0.4 s while a fist holds, longer on a slow camera: see Losing the hand) while a window is held, the window is left where it is, not snapped. This is also the way to let go of a window without snapping it.
- **Failures.** A window that refuses to move (a higher-privilege application, or one that closed) is let go and reported once on the console; tracking continues.

### Scrolling

Scrolling works like a joystick (or a browser's middle-click autoscroll), because a moving hand is the hardest thing to read: the scroll speed comes from where the hand is, not from each movement.

- **Neutral.** When two fingers start a scroll, the pointer stays where it is (so the wheel events reach the window under it) and the palm's height at that moment becomes the neutral point.
- **Speed from distance.** Holding the hand above neutral scrolls up (towards the top of the page) and below neutral scrolls down. Within 3% of the camera's height of neutral nothing scrolls, so a steady hand never creeps. Beyond that the speed grows with the distance: `gesture_snap_scroll_speed` (default 15) wheel notches a second for every further tenth of the camera's height. Wheel units (120 a notch) are sent in steps of at least 30, so slow scrolling is smooth without a flood of events. Sideways movement is ignored.
- **Misreads do not stop it.** While the hand is briefly misread as another gesture the scroll carries on at the speed its position gives.
- Leaving a scroll needs 0.5 s of evidence for the new gesture (or the debounce time, if longer), because a moving hand is misread: measured on a real webcam at about 15 frames a second, two fingers moving up and down read as one finger or a fist for 1 or 2 frames at a time and as a fist for up to 6 frames (0.4 s), and the raised fingers dipped to 0.92 to 1.0. In the same measurement the MediaPipe Gesture Recognizer classified the moving two-finger pose correctly in only 26% of frames against 47% for finger counting, and was not better on any held pose, so it is not used. On the HaGRID benchmark's held-out people it also read fists less often than finger counting (95% against 97%) and recognised only 1 of the 9 fists finger counting missed, so as a second opinion for grabbing it would mostly have made grabs harder to start; it costs as much per frame as the Hand Landmarker. Then one finger aims again and an open hand pauses. A fist ends the scroll but grabs nothing: a fist grabs only after one finger or straight after a pause, so closing the hand while scrolling never picks up a window. The pointer then stays still until a finger is raised.
- A scroll the window refuses (a higher-privilege application) is reported once; tracking continues.

### Talking to Jarvis with a raised hand

With `gesture_snap_talk` on (default), holding an open hand up for `TALK_HOLD_SEC` (1 s) starts listening for a request, as clicking the orb does, without the wake word.

- **When it counts.** The open hand must be the gesture in force for the whole second, with no second hand in view while the two-hand gestures are on (two open hands zoom). It counts after any gesture except holding a window: an open hand that lets go of a held window (a snap) does not start it, so snapping never makes Jarvis listen. It fires once: the hand has to change gesture or leave the view before it can fire again. A zoom also uses it up.
- **What it does.** The service calls the talk handler (`window_snap_service.set_talk_handler`), which the daemon sets to `jarvis.daemon.listen_now` while the voice listener runs, on a short-lived thread so the detection thread never waits. `listen_now` starts the same wait for a request as a bare wake word. It never interrupts a reply in progress (queued, being generated or spoken, a bridge request or a routine), so resting an open hand while Jarvis answers never cuts the answer off; the raised hand then does nothing. Unlike the orb's toggle it never ends a wait already running or the hot window: Jarvis is already listening then, and nothing changes. It is ignored while hold-to-dictate records and while a typed request is in flight (`listening/listening.spec.md`, Collection Window). Without a handler (the diagnostic command) the console says once that listening is not available there.
- Debug logs mark only that the raised hand started listening.

### Clicking by voice

While gesture snapping is on, saying "click", "double click" or "right click" clicks the primary button once, twice (a double click) or the secondary button once at the pointer, wherever the user's hand left it (with the mouse buttons swapped in Windows, the other physical button, as a mouse would). No wake word is needed: while gesture snapping runs, a click phrase is taken even from speech nobody addressed to Jarvis, as long as it is the whole utterance ("click the link in the email" is not a click) and Jarvis is not speaking (so its own voice is never taken for one). The wake word, the orb, typing and the hot window work too. Aim with one finger and say "click".

- **Only where the user points.** The click lands at the pointer's current position; it carries no position of its own. It is refused while a window is held or a scroll or zoom runs ("Let go of the window or finish scrolling first."), and when gesture snapping is off ("Clicking by voice works only while gesture control is on.").
- **Only at the PC.** A request from a paired phone cannot click ("Clicking by voice works only at the PC."). Like the rest of `gestureControl`, it is never offered to a cloud model.
- **Routine.** A click is `SAFE`, like a mouse button the user presses: the user chose the place and asked for it. It is journalled like other calls, so a routine the user saves can include it; it then clicks wherever the pointer is when the step runs, and only while gesture snapping is on.
- The button press and release are sent together with `SendInput` (two pairs for a double click). Windows blocks input to an application running as administrator; that click fails and is reported ("Windows blocked the click.").

### Two hands

With `gesture_snap_two_hands` on (default), the tracker looks for two hands, and the second hand in view (any hand other than the driving one) enables two gestures. While either is under way the one-hand gestures are paused. Two hands moving together are easily misread as fists, so a fist never grabs a window while a second hand is in view, nor after a zoom until one finger has been raised (it reads as holding nothing). With it off a second hand is ignored.

- **Zoom.** Two open hands (all four fingers raised on both, the second hand read with the same thresholds and hysteresis as the driving one) start a zoom once both have been open for the debounce time while nothing is held or scrolling. The distance between the two palm centres (in pixels, so up and down count the same as left and right) at that moment is the reference. Every `ZOOM_STEP` (1.15 times) the distance grows sends one zoom-in notch (Right Ctrl with the wheel turned away from the user, 120 units; Right Ctrl because pressing Left Ctrl twice is a shortcut of its own, PowerToys Find My Mouse) to the window under the pointer, and every 1.15 times it shrinks one zoom-out notch; a notch is sent only once the distance has gone `ZOOM_HYSTERESIS` (0.75) of a step past the last one, so a steady pair of hands never flickers between two zoom levels. At most one notch is sent a frame, so a misread palm never sends a burst, and when the second hand comes back after leaving the view the zoom carries on from where it was instead of catching up at once. The pointer stays still. The zoom ends when the hands have not both been open for `ZOOM_EXIT_SEC` (0.3 s), whether a hand closed or left the view, so a moving hand misread for a few frames does not end it. The driving hand then carries on as after a pause, and the raised-hand talk is used up until its gesture changes.
- **Crossed wrists.** Two hands with the wrists together and the hands fanned out, as when the forearms are crossed in an X, held for `CROSS_HOLD_SEC` (0.6 s, through frames without the pose of up to `CROSS_DROPOUT_SEC`, 0.2 s, as overlapping wrists can make a hand drop out), turn gesture snapping off as "stop gesture control" does (a held window is left where it is). It counts when the two wrists are closer than `CROSS_WRIST_GAP` (0.6) of the mean palm length (wrist to the middle finger's base, in pixels), both hands point upwards, the hand further left in the image leans left and the other leans right, each by at least `CROSS_LEAN_DEG` (20 degrees) from upright. Side labels are not used, because they flicker and a crossed hand is often labelled as the other side. Hands side by side pointing up, as when starting a zoom, do not count. Stopping runs on its own thread, because the detection thread cannot stop the tracker it runs on.
- Debug logs mark a zoom starting and ending and the crossed wrists turning the mode off, never distances or notches.

### Moving the pointer

- **Palm centre.** The pointer follows the centre of the palm: the average image position of the wrist (0) and the four finger bases (`INDEX_MCP`, `MIDDLE_MCP`, `RING_MCP`, `PINKY_MCP`). It does not move when fingers fold or rise, so changing gesture never shifts the pointer.
- **Comfort box, absolute.** A box in the camera's view maps onto the whole virtual desktop: the centre of the box is the centre of the desktop's bounding rectangle (all monitors), and its edges are the desktop's edges. The box is centred on the palm's place when the hand starts driving: when the mode starts, and whenever the hand comes back after being out of view for at least `RECENTRE_AFTER_SEC` (1 s). A hand that comes back sooner keeps the box and the pointer goes to its place in it, because a fast-moving hand drops out of detection for a moment (measured on a real webcam: gaps of 0.2 to 0.6 s, several times a minute, while pointing across the view). Raising the hand wherever it is comfortable therefore puts the pointer in the middle of the desktop, and taking the hand out of view for a second and raising it again re-centres the box. An open-hand pause keeps the box where it is. Its width is `gesture_snap_comfort_box` of the camera's width (default 0.5, half of it); its height follows the desktop's shape, so up and down use the same scale as left and right. The box is kept inside the part of the view where the whole hand stays visible: the palm centre at least `REACH_SIDE` (0.85) palm lengths (wrist to the middle finger's base, measured when the box is placed) from the sides, `REACH_ABOVE` (1.2) from the top for the fingertips and `REACH_BELOW` (0.9) from the bottom for the wrist. A box larger than that part is shrunk evenly until it fits, and a box that would cross its edge, because the hand was raised near the edge of the view, is moved inwards just far enough, so the pointer then starts off-centre by the same amount. A hand so close to the camera that no part of the view keeps it whole gets the box centred on the palm unchanged. The pointer is wherever the palm is in the box, so every part of every monitor is within reach without the hand leaving the view, and a palm outside the box puts the pointer at the nearest desktop edge.
- **No relative movement.** When aiming resumes after an open hand or another pause, the pointer goes straight to the palm's place in the box. An open hand therefore pauses the pointer but cannot reposition the hand against it.
- **No hop on a gesture change.** The pointer stands still while the hand changes gesture. When the new gesture counts, the pointer continues from where it stood and the small difference from the palm's place (a closing hand shifts the palm a little) fades out over about half a second, so grabbing, dropping or scrolling never makes the pointer jump.
- **Smoothing.** The palm position (scaled to desktop pixels) is smoothed with a One Euro filter: strong smoothing when the hand is still, little lag when it moves fast. `gesture_snap_smoothing` (default 1.0) is the filter's minimum cutoff in hertz (lower is steadier but slower) and `gesture_snap_speed_response` (default 0.005) its speed coefficient (higher reacts faster during quick movements). The filter restarts when the hand is lost. Moving a held window and scrolling use the same smoothed palm position.
- **Bounds.** The pointer is kept inside the desktop: a position outside every monitor is moved to the nearest point of the nearest monitor, so on desktops whose monitors do not form a rectangle the pointer never lands in a gap. The monitor layout is read when the mode starts.

### Losing the hand

- A frame without the driving hand stops the pointer. If the hand stays out of view for the lost-hand time (timed by when frames arrive, not when they were captured, so slow detection never drops a held window) the mode pauses: a gesture in progress is cancelled, a scroll ends, a held window is left where it is and the finger states are forgotten.
- **The lost-hand time** is 0.25 s (`HAND_LOST_SEC`), 0.4 s while a fist holds a window or nothing (`HOLD_LOST_SEC`, because the detector misses fists more often than any other gesture: on the HaGRID benchmark it found no hand in 7% of fist photos against 0.4% of open palms, and two missed frames in a row at 12 frames a second would otherwise let go), or one and a half of the camera's measured frame intervals (`LOST_FRAME_INTERVALS`) when that is longer, so a webcam that slows down in dim light (below about 6 frames a second) never has its hand taken for lost between two frames that both show it. The frame interval is the gap between consecutive frames that both show the driving hand, smoothed over recent frames and counted as at most 1 s (`MAX_FRAME_INTERVAL_SEC`), so the lost-hand time is never more than 1.5 s. Frames without the hand are not counted, because while no hand is in view the tracker searches at its idle rate (Keeping the cost low), which says nothing about the camera; a hand coming back keeps the interval measured before it left. Until two such frames have arrived it is 0.25 s (0.4 s while a fist holds).
- A watchdog thread checks every 50 ms, so this also happens when frames stop arriving altogether (a camera that stops, unplugs or freezes).

### Keeping the cost low

The mode keeps the camera and the detector busy for as long as it is on, so it spends effort only where gestures need it. `snap_tracker(cfg, camera, **kwargs)` (in `window_snap_service.py`) builds the hand tracker the mode and `--snap` use:

- **Hands.** The tracker looks for two hands (`max_hands=2`) while `gesture_snap_two_hands` is on, because the two-hand gestures need the second. With it off and `gesture_snap_hand` at `any`, it looks for one (`max_hands=1`), because only one hand ever drives, which more than halves the cost of a frame with a hand in view; `left` and `right` look for two, since the side named may be the second hand found.
- **Idle rate.** The tracker idles at 6 frames a second at most (`IDLE_FPS`; every third frame of a 15 frames a second webcam) once no hand has been in view for 3 seconds (`IDLE_AFTER_SEC`) and wakes on the first frame that shows one (see `HandTracker`). A hand raised after a long absence is therefore noticed up to about 0.2 s later than at the full rate, once; by then the mode has been paused for seconds, so nothing is held, scrolling or aimed.
- **Nothing runs while off.** `stop()` ends the capture, detection and watchdog threads and releases the camera; the service holds no timer. The watchdog wakes every 50 ms, which costs too little to measure.

### `WindowSnap` and `WindowSnapService`

- **`WindowSnap(output, settings, clock)`** is the gesture model. `output` is the platform output: `desktop()` returning monitor rectangles `(left, top, right, bottom)` with exclusive right and bottom edges, `move_to(x, y)` for the pointer, `grab(x, y)` returning a grabbed window (an object with the window's outer frame as `rect`) or `None`, `move_window(window, left, top)`, `drop(window, x, y)` to snap it, `scroll(delta)` for wheel units, `zoom(delta)` for wheel units with Ctrl held, and `click(kind)` (`click`, `double_click` or `right_click`) at the pointer. Tests use a fake. `WindowSnap(output, settings, clock, on_event=None)` calls `on_event("talk")` for a raised hand and `on_event("switch off")` for crossed wrists, on the detection thread. `on_frame(frame)` handles one `HandFrame`, `tick()` runs the watchdog check, `click(kind)` clicks at the pointer and returns `"clicked"` or `"busy"` (holding, scrolling or zooming), and `close()` lets go of a held window. It is thread safe: frames arrive on the detection thread, ticks on the watchdog thread and `close` on whichever thread stops the mode.
- **`WindowSnap.state`** names the current state for display: `paused`, `aiming`, `hand changing`, `holding`, `holding nothing` (a fist over the desktop), `scrolling` or `zooming`. `WindowSnapService.state` is that, or `off`.
- **`WindowSnapService(cfg, output_factory, tracker_factory=None)`** owns one tracker (made by `tracker_factory(camera)`, by default `snap_tracker`), one `WindowSnap` and the watchdog thread. `start()` reads the monitors, starts the tracker on `gesture_snap_camera` (default 0) and subscribes the model; it returns `"started"`, or `"already"` when it was on, and raises `WindowSnapUnavailable` with a plain reason (the displays could not be read, or hand tracking could not load) when it cannot start, in which case nothing is left running. A camera that is busy or unplugged does not stop it from starting: the tracker retries it in the background and says so on the console. `stop()` is described above. `running` says whether the mode is on. `click(kind)` returns `"clicked"`, `"busy"` or `"off"`, and raises `OSError` when Windows blocks it. The service handles `on_event` on short-lived threads: `talk` calls the talk handler, `switch off` calls `stop()`. A failure from the output is reported once on the console and logged once until that kind of call works again.
- One service exists per daemon (`window_snap_service.get_service`), built from that daemon's settings when it starts. The daemon's shutdown (`window_snap_service.stop_service`) stops the service and forgets it, so a daemon started again in the same process (the installed app's Restart) builds a new one and uses the settings saved before the restart.

### Shared on flag for the desktop app

`gestures/snap_state.py` tells other processes whether gesture snapping is running, so the desktop app can show its pointer ring (`desktop_app/pointer_ring.spec.md`) even when the daemon runs as a separate process. It follows the voice levels channel (`jarvis/voice_levels.py`): a small memory-mapped file in the temp folder (`jarvis_gesture_snap`), guarded by a sequence number so a reader never sees half a write. It holds one flag and the wall-clock time it was written, nothing else.

- `publish(on, now=None)` writes the flag. The service publishes on when it starts, again from the watchdog every 50 ms while it runs (the heartbeat), and off when it stops.
- `is_on(now=None)` is true only when the flag is on and was written within `MAX_AGE_S` (1 second), so a daemon that crashes or is killed without stopping reads as off within a second.
- Neither call raises: a file that cannot be opened is reported once in the debug log and reads as off.

### The `gestureControl` tool

| Action | Behaviour |
|---|---|
| `start` | Starts gesture snapping. Reports success with a one-line reminder of the gestures, or that it was already on, or why it could not start (hand tracking unavailable, displays unreadable, a request from a phone) |
| `stop` | Stops it, letting go of a held window and releasing the camera. Reports that it is off (also when it was already off) |
| `status` | Whether gesture snapping is on |
| `click`, `double_click`, `right_click` | Clicks at the pointer (Clicking by voice). Its result is "Clicked." (said only when the model path made the call; the fast path is silent), or why not: gesture snapping off, a window held or a scroll or zoom running, a phone request, or Windows blocking it |

Console output: `🖐️ Gesture snapping on` with the gestures indented below, and `🖐️ Gesture snapping off`.

### Fast path

The `gesture_control` family in `fastpath/phrases/<language>.json` maps whole utterances such as "start gesture control", "start gesture controls", "turn on gestures", "stop gesture control" and "turn off the gesture controls" to `gestureControl` `start` and `stop` (`fastpath/fastpath.spec.md`). Every phrase pairs a start or stop verb phrase with a name for the feature (in English: gesture control or controls, gestures, hand gestures, gesture snapping or gesture mode); a bare name or a question about the feature falls through to the model. It is available only while the tool is registered.

The `gesture_click` family maps "click", "double click", "right click" and a few variants ("click it", "click here", "click there", "left click", with or without a hyphen) to the click actions. Its rules are marked `ambient`, the only rules offered to speech nobody addressed to Jarvis, and `silent`, so a click that works says nothing (`fastpath/fastpath.spec.md`); a refused click still says why. These routes are available only while gesture snapping is running (the tool's `fast_available`), so with the mode off the words fall through to the model.

### Privacy and logs

Nothing the camera sees leaves the gesture pipeline: frames, landmarks, finger readings, gestures, pointer positions, window positions, scroll amounts and which window was grabbed reach no cloud model, MCP server, phone, web chat, dialogue memory, diary, routine, desktop referent, log, issue report or file.

- **Tool results are fixed sentences** (The `gestureControl` tool) that say only whether gesture snapping is on, or whether a click happened, so they are the same whatever the hand did and wherever the pointer was. They are the only gesture snapping text that reaches the conversation, and so the phone and web chat mirrors, the diary and, when recent dialogue is shared, Codex or Claude.
- **Routines.** `gestureControl` calls are journalled like other tool calls (`start` or `stop`, in memory), so a routine run locally can start gesture snapping. A cloud model cannot run such a routine (Turning it on and off); listing routines or recent actions tells it only that gesture snapping was started or stopped, as the conversation already does.
- **Desktop referents** record nothing from gesture snapping: grabbing, moving and snapping are not tool calls.
- **Debug logs** (category `gestures`) mark starting and stopping, pausing, a grab (or a fist that grabbed nothing), a snap (whether a zone was found), the start and end of a scroll, a window left where it is because the hand was lost or the mode stopped, and the camera turning slow enough to lengthen the lost-hand time (and back). They never contain coordinates, measures, scroll amounts, zoom notches, palm distances, window titles, process names, whether or which hands are in view, or the message of a failure while tracking (only its type). Console lines from gesture snapping follow the same rule; only the diagnostic command, which the user runs to see what the camera sees, prints hands and gestures. This matters because the desktop app's issue report can include the log.
- **Disk.** Gesture snapping writes only the shared on flag (Shared on flag for the desktop app). The hand model is downloaded once; recordings are written only by the diagnostic command, to a path the user names.
- **Network.** The only request is the one-time model download. MediaPipe 0.10.31 makes no network requests and sends no usage data: its Python package has no networking code, its native library imports no networking functions, and detection runs with no connections (checked with Python's sockets blocked and by watching the process's connections).
- **Screen capture.** The diagnostic preview is kept out of screen captures (Diagnostic command); the pointer ring shows only where the pointer is.

### Settings

| Key | Default | Meaning |
|---|---|---|
| `gesture_snap_enabled` | `false` | Offer gesture snapping (the camera still starts only when asked) |
| `gesture_snap_camera` | `0` | Webcam index |
| `gesture_snap_hand` | `any` | `any`, `right` or `left` (`any` looks for one hand, a side for both: see Keeping the cost low) |
| `gesture_snap_comfort_box` | `0.5` | Fraction of the camera's width that spans the whole desktop (0.15 to 1.0; less when that much would take the hand out of view) |
| `gesture_snap_finger_up` | `1.2` | Finger curl above which a finger counts as raised (0.8 to 2.0) |
| `gesture_snap_finger_down` | `0.95` | Finger curl below which a finger counts as folded (0.5 to 1.5, below the raised threshold) |
| `gesture_snap_debounce_ms` | `100` | How much evidence a gesture must build up to count (0 to 500 ms) |
| `gesture_snap_scroll_speed` | `15` | Wheel notches a second for each tenth of the camera's height the hand is held beyond neutral (0.5 to 60) |
| `gesture_snap_smoothing` | `1.0` | One Euro minimum cutoff in hertz (0.05 to 10) |
| `gesture_snap_speed_response` | `0.005` | One Euro speed coefficient (0 to 0.1) |
| `gesture_snap_talk` | `true` | Holding an open hand up for a second starts listening |
| `gesture_snap_two_hands` | `true` | Look for two hands, for zooming with both and crossing the wrists to turn gesture snapping off (more processing per frame) |
| `gesture_snap_pointer_ring` | `true` | Show the desktop app's glowing ring around the pointer while gesture snapping runs (`desktop_app/pointer_ring.spec.md`) |

Values outside the range are clamped on load; values of the wrong type use the default. All are shown in Settings > Computer control > Gesture control. Changes take effect after Jarvis restarts, except `gesture_snap_pointer_ring`, which applies as soon as Settings are saved.

## Dependencies

`mediapipe==0.10.31` provides the Hand Landmarker; it needs no OpenCV build of its own (Jarvis's `opencv-python-headless` is used for capture) and requires `sounddevice` 0.5. `0.10.30`'s Windows build cannot load its native library, and later releases import matplotlib on start and require a second OpenCV package.

The desktop bundle includes headless OpenCV and MediaPipe's native library beside its resource package. The Windows build loads both libraries without starting the camera or downloading the hand model.

## Tests

- **Unit** (`tests/test_hand_tracking.py`, `tests/test_hand_recording.py`, `tests/test_model_files.py`): the pipeline against a fake camera and a fake detector (delivery order, newest-frame-only, failing subscribers, camera failure and recovery, start-up failures, stop releasing the camera) and `tests/test_hand_tracking_idle.py` (the idle gate and how late a hand is noticed from idle, the tracker thinning its searches and waking, the number of hands the detector is built for, and `snap_tracker`), recordings round-tripping, and the model file helper.
- **Gesture snapping** (`tests/test_window_snap.py`, `tests/test_window_snap_service.py`, `tests/test_gesture_control_tool.py`, `tests/test_windows_window_snap.py`, `tests/test_gesture_preview.py`): the gesture model on synthetic `HandFrame`s against a fake output (finger up and down thresholds with hysteresis, debounce, the frozen aim, grab, move, snap, two-finger scrolling, pausing, the raised hand starting to listen (and not after a snap, with a second hand or twice), clicking at the pointer and refusing while holding or scrolling, zooming with two hands (direction, step hysteresis, one notch a frame, a returning hand, misreads, the one-hand gestures paused), no grab with two hands in view or after a zoom, crossed wrists turning the mode off through a dropout and hands side by side not, a held window let go on hand loss and by the watchdog, the absolute comfort-box mapping and bounds across several monitors), zone choice, the service and tool against a fake tracker, and the preview drawing. The finger thresholds come from a calibration on a real webcam and the HaGRID benchmark (see Recognising fingers); the synthetic hands set each finger's curl exactly.
- **Real hands** (`tests/test_gesture_benchmark.py`, `tests/test_gesture_sequences.py`): `tests/fixtures/hand_landmarks/hagrid_landmarks.jsonl.gz` holds Hand Landmarker landmarks (no images) of about 4,800 hands from about 2,400 people in HaGRID, the HAnd Gesture Recognition Image Dataset (fist, one finger, two fingers, open hands and relaxed second hands), with its licence and attribution in that folder's README. Its people are split in half by their HaGRID id: one half tunes thresholds and timings, the other checks them. The benchmark tests read single frames on the held-out people (every gesture, fist precision and recall, relaxed hands coming into view, a pointing hand closing, a held fist and an opened hand letting go). The sequence tests replay each of about 80 people's own hands over time at 12 to 30 frames a second: pointing, closing, holding with jitter, misread frames and detector dropouts, and opening. They check that a grab starts once and promptly, survives misreads, never comes from a pointing hand misread for a few frames, that no single bad frame lets go and, at 18 frames a second or more, no misread of up to three frames, that detector misses do not drop a held window, and that an opening hand lets go once and promptly. `scripts/gesture_benchmark.py` prints the benchmark's confusion matrices (and the Gesture Recognizer's readings of the same hands), times the reading and the detectors, and rebuilds the fixture from HaGRID photos.
- **Privacy** (`tests/test_gesture_privacy.py`): neither cloud mode is offered `gestureControl` in any sharing setting; a call for it by name and a routine with a `gestureControl` step are refused for a bridge request; a phone request cannot start it, even through a routine approved in the desktop dialog, but can stop it; a whole simulated session on the real tracker and service (fake camera and detector) logs and prints no coordinates, measures, window titles or which hands are in view, writes no file but the on flag and opens no network connection; tool results are the same whatever the hand did; failures carrying camera data log only their type; the flag file holds only the flag and the time; the preview window is not in a screen capture (Windows).
- **Integration** (`tests/test_hand_tracking_mediapipe.py`): the real model on photos of hands from MediaPipe's test assets in `tests/fixtures/hands/`. Skipped when MediaPipe or the cached model is missing; tests never download.
