# Floating voice orb

The desktop face (`face_widget.FaceWindow`) and startup splash (`splash_screen.SplashScreen`) host one `OrbWidget` each. Their shared `OrbWindow` is a frameless transparent tool window. The light floats directly over the desktop. There is no panel, text, badge, logo or particle layer. The state is in the tooltip and accessible name. The splash exposes progress through its accessible description. The Autopilot overlay also hosts one, driven by the session's phase (see `autopilot_overlay.spec.md`).

The floating orb is the one signal that Jarvis has heard their name. Nothing else on screen lights up.

## Light and motion

The desktop and phone compile the [assistant-ui voice orb](https://www.assistant-ui.com/elements/orb) shader in `orb_shader.py` (MIT, see `THIRD_PARTY_NOTICES.md`). Its six 3D simplex noise samples, colour mixing, veins, depth, rim and two lights sit inside a fixed anti-aliased circle. The viewport crops unused space equally on each side, so the circle occupies about 80% of the window width. The outer glow tapers to transparent in the remaining margin. No desktop pixels are read.

When all three output channels exceed 0.84, a soft limit brings the smallest channel towards 0.93 and scales the other two proportionally before display clipping. Colours below the threshold are unchanged.

The Qt-free `OrbModel` in `orb_light.py` starts with idle parameters and closes on the current state's parameters exponentially over elapsed time, so the light looks the same at any frame rate: at 30 per second for the first 400 ms after leaving rest (all but there in 100 ms), at 12 per second between the states of a conversation, and at 2.2 per second when settling to idle, muted or offline. The time before the frame a wake is first seen on passed at rest and moves nothing. Elapsed time also drives the pulse. Phase integrates speed plus 0.4 times volume. Volume in [0, 1] adds up to 0.12 amplitude and 0.2 glow. Only listening, dictating and speaking read levels. A missing level gives synthetic syllables while speaking and zero elsewhere. Measured silence always takes precedence.

`orb_state_for` maps the desktop's file-backed `JarvisState` channel to visual states. Unknown values and asleep map to offline, and dictation processing maps to thinking. Explicit overrides take priority. The desktop continues to forward bundled and subprocess state changes through `JarvisStateManager` (see `desktop_app.spec.md`). A state signal wakes a stationary face. During animation the widget also checks the channel about eight times per second.

| State | Appearance |
|---|---|
| Offline | Muted parameters, still |
| Idle | Slow drift in the chosen colour |
| Listening | Clearly brighter than idle, held a little bigger and, on the floating orb, with a soft glow round it, with the microphone driving distortion, speed and glow |
| Thinking | Back to resting size and dimmer than listening, with a slow pulse and, on the floating orb, a fainter glow that pulses with it. Independent of audio |
| Speaking | The fastest and brightest response, following the reply |
| Dictating | Listening with a shallow pulse |
| Muted | Dim and desaturated, still, on Stop Listening |
| Error | The connecting pulse in red on a failed start, unavailable listener or unexpected exit |
| Starting up | The connecting pulse in the selected colour until the listener reports readiness |

Entering listening, thinking, speaking or dictating from a resting state gives one soft lift in brightness and glow that clears within 650 ms. It does not repeat between active states. The state and audio channel carry no visual settings.

### The floating orb's wake

A host that leaves room round the light turns on `OrbWidget.swells`; the floating face does. The splash and the Autopilot orb do not: they keep their size and show no glow round them.

- **Wake pop.** Only the change from a resting state to listening, or straight to thinking when an instant command is understood at once: the light swells past the size it is going to and settles within 500 ms, and the glow round it blooms outwards and eases back within 650 ms. Frames come every 16 ms while this runs. It happens once per wake, never between active states, and a hidden orb never replays it.
- **Held size.** 1.07 times the resting size while listening or dictating. It returns to the resting size as it settles. The resting circle's diameter is the same as without the room round it.
- **Glow.** Soft light in the orb colour (`HALOS`) sits behind the light while listening, dictating, thinking and speaking, strongest at its rim and only ever fainter outwards, with no line or edge. A voice lifts it slightly. It fades away as the orb settles to rest.
- **Never clipped.** Swell and glow are limited to the room the widget really has from the light's centre to its nearest edge. At the edge of the screen the glow reaches less far and grows fainter, so it never tightens into an outline.
- **Reduced motion.** No swell or bloom. The held size and glow apply at once and stay still, and listening is clearly brighter than idle.

On the first listener-ready event of a start, the visible face gives one second of extra brightness and glow over idle at the active frame rate. It peaks after about 200 ms and settles to the idle drift. Until the first live state arrives, the ready face treats the start-up asleep value as idle. An active state takes precedence. Reduced motion goes straight to the still state. Hiding cancels the bloom, and showing a hidden face never replays it.

## Rendering and power

- `orb_renderer.py` uses a private OpenGL 4.1 core context and a reusable offscreen framebuffer at device pixel resolution. The WebGL source-alpha blend and straight-alpha readback produce a transparent Qt image for the ordinary widget painter. Hiding releases the GPU resources.
- A missing or lost context, shader failure or invalid frame switches that widget to the NumPy port of the same shader. It evaluates at most 64 pixels per side and Qt scales the result smoothly. No display server or graphics context is required for this path.
- A precise timer runs at 33 ms when active, 16 ms during a wake pop and 125 ms when idle. An idle light stays at 33 ms until it has settled. A state signal is painted at once and changes the frame rate without waiting for the idle poll. The timer stops when hidden, offline, muted or using reduced motion. On show, system animation preferences are read on Windows and macOS when available. Reduced motion paints a still frame for each state and colour.
- `orb_colour` shares a single choice across the face, splash and pointer ring. Settings > General > Orb colour and the orb menu both write `orb_colour`. The choices are blue (default), grey, violet and emerald. Saving applies immediately. `themes.ORB_VARIANTS` holds the three colours for each variant, independent of the window theme and icon palette. `state_colours` draws the pointer ring tones from these colours.

## Window and controls

- The face window is the light's box (the saved size and place) plus transparent room of 30% of its size on each side, cut to the screen's available area, for the swell and glow. Clicks pass through the transparent room, and only the light itself starts a click or drag.
- The default size is 128 logical pixels. Scrolling, pinching and the Size submenu resize around the centre between 80 and 280. A left drag moves the window. Crossing the platform drag threshold cancels the click even if the pointer returns. A left click on the light uses the tray's manual wake, deactivate and stop behaviour.
- Right-click offers Open Chat, Colour, Size, Always on Top (default on) and Hide. The tray has one Show or Hide Jarvis action. Settings > General offers keyboard access to colour, size and Always on Top. The orb and Settings update each other immediately.
- The tool does not take focus on show. Windows also sets the non-activating style and uses the layered window's transparent input corners. macOS keeps the tool visible when another app is active.
- **A hidden orb answers its name.** While the user has the orb hidden, a change from idle to listening, or straight to thinking, brings it up. Only spoken requests set those states, popping as it appears. It stays through listening, thinking, speaking and follow-ups, and hides again when the state leaves those (dictation, idle, muted, asleep), when the daemon fails or stops, or after 120 s without a state change. This showing is never saved: `orb-window.json` keeps saying hidden. Showing or hiding the orb on purpose meanwhile is the user's choice and wins. Dictation and typed or phone requests never bring it up, and it stays away when a full-screen app covers its screen (`win32_overlay.fullscreen_covers`). The tray's Show or Hide label follows what is on screen. It takes the Always on Top setting as it is.
- `orb-window.json` beside the config is per-machine. It remembers explicit visibility, topmost choice, logical size, monitor and relative position within the available movement range. Application shutdown leaves the visibility choice alone. Placement is checked against the available screen area at launch, on show, after moving or resizing and when displays or scaling change. A missing display falls back to the primary. With no valid placement the orb starts near the right edge, vertically centred. Window placement is never logged or shared.
- The splash is centred, transparent to input and uses the starting-up state. It closes when the tray starts. Starting or stopping the daemon never changes the user's window visibility choice.

## Audio level wiring

The daemon shares two live levels through `jarvis.voice_levels`, so the orb sees them whether the daemon runs as a thread (bundled) or a subprocess (dev mode):

- **Microphone**: the listener publishes the loudness of every capture frame it processes, timed from when the frame was captured (so audio it catches up on after falling behind reads as stale, not live), and dictation publishes the loudness of every block it records.
- **Jarvis's voice**: Piper publishes the loudness of every block it plays, after ducking. It does so even when the PC voice is off and a voice output plays the reply, so the orb still moves with the voice. Chatterbox publishes nothing, so while it speaks the orb follows the microphone.

Loudness is the block's RMS on a decibel scale, so quiet-room noise reads near 0 and loud speech near 1 (`level_from_rms`). The levels live in a small memory-mapped file in the temp folder (`jarvis_voice_levels`), one slot per voice guarded by a sequence number, written as three separate steps (odd sequence, data, even sequence), so a reader in another process never takes half a write: it retries while a write is in progress. Each level carries the time it was measured and reads as absent after `MAX_AGE_S` (0.3 s). `current()` returns Jarvis's voice while it plays and the microphone otherwise, so the orb follows whoever is speaking without knowing the assistant's state, and Jarvis's own voice heard by the microphone never moves it twice.

Only the two numbers and their times are shared: never audio, and nothing is logged. Publishing never raises; when the file cannot be used the orb falls back as above. Tests point the channel at a file of their own (`tests/conftest.py`), so they never move the orb of a Jarvis running on the same machine.

## Phone Access

Voice mode uses WebGL 2 on a transparent canvas (`webchat-ui/src/phone/Orb.tsx`). `desktop_app.web_chat_theme` generates the shader sources, variant colours, state parameters and easing rates. `orbModel.ts` implements the same easing, timing and volume handling; the swell, held size, glow and hidden-orb behaviour are the desktop's alone. A missing or lost context switches to `orbSoftware.ts` at up to 64 pixels per side. Both implementations check their uniforms and software pixel samples against `orbModel.golden.json`. The paired phone receives the validated colour name on its normal long poll. It follows its own voice session first and the PC's state otherwise. See `jarvis/remote/remote.spec.md`.
