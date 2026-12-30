# Autopilot Overlay Specification

While an Autopilot session is active, a small dark capsule at the top centre of the primary screen holds the Jarvis orb, the status and a Stop button, and a soft glow frames every screen: in the orb colour for Guide, in a warm orange for Control. The overlay also draws optional marks and labels pointing at on-screen targets and shows Jarvis's own cursor during `cursor` events. It speaks the message contract in `src/jarvis/autopilot/protocol.py` and never clicks, types or moves the real pointer.

## Layers

| Layer | Responsibility |
|-------|----------------|
| `ScreenInfo`, `match_screens`, `physical_to_logical`, `physical_point_to_logical` | Qt-free mixed-DPI conversion. Matches Qt screens to native Win32 monitors by device name (falling back to primary flag and scaled pixel dimensions when Qt reports a friendly monitor name) and converts physical virtual-desktop rectangles and points relative to the owning monitor's origin and scale |
| `pill_rect`, `mark_shape_rect`, `arrow_geometry`, `layout_marks`, `marks_window_rect` | Qt-free geometry. Keeps the capsule inside the primary screen's available geometry, places shapes outside target rectangles, flips arrows and labels away from screen edges and avoids label overlap |
| `contrast_ratio` | WCAG 2.1 relative-luminance contrast check for text and plate colours |
| `GuideModel`, `CursorModel` | Qt-free animation state: fade and gentle breathing for the frame, and glide, click ripple and idle fade for Jarvis's cursor, all bypassed when Windows animations are disabled |
| `level_tones`, `edge_strips`, `edge_glow` | The colour of each level, the four non-overlapping edge bands of a screen, and the image of one of them |
| `_BorderWindow`, `_PillWindow`, `_OrbWindow`, `_CaptionWindow`, `_MarkWindow`, `_CursorWindow` | Frameless, always-on-top, never-activating tool windows |
| `AutopilotOverlay` | Public Qt controller handling protocol events, emitting requests, watching screen changes and managing window lifetime |
| `win32_overlay` | Windows-only helpers: `exclude_from_capture` (`WDA_EXCLUDEFROMCAPTURE = 0x11`), `client_area_animations_enabled` (`SPI_GETCLIENTAREAANIMATION`), `monitor_rects` (`EnumDisplayMonitors` / `GetMonitorInfoW`) and `make_never_activate` (`WS_EX_NOACTIVATE`) |

## Public API

`AutopilotOverlay(parent=None)` exposes:

- `request` (`pyqtSignal(dict)`): emits `{"type": "shown", "session": n}`, `{"type": "failed", "session": n}` or `{"type": "stop"}`.
- `handle(event)`: validates `event` with `protocol.valid_event` and ignores `None`. Runs on the GUI thread.
- `session()`: returns the open session ID, or `None`.
- During daemon restart the tray waits for Control to stop before calling `shutdown()`. Without acknowledgement it retains the frame until daemon exit.
- `shutdown()`: closes and deletes every window at once, stops all timers, emits nothing, and is safe to call twice.

## Look

All surfaces are dark in every desktop theme, since they sit on top of other applications. Colours come from `themes.py`; the windows paint themselves.

| Part | Appearance |
|------|------------|
| Orb | The Jarvis orb (`OrbWidget`, see `orb_widget.spec.md`) in the user's `orb_colour`, about 40 logical px across, inside the capsule at its left end, with a soft halo in the level's tone. It keeps its size and has no wake swell or glow of its own |
| Capsule | Dark, slightly translucent pill with a faint hairline. Beside the orb, the status in 12 pt and under it the level and provider in 10 pt muted text (`Control · Codex`), then a 28 px round white Stop button with a dark square. No coloured outline, dot or coloured text |
| Live detail | A smaller dark plate under the capsule, only while there is a detail |
| Frame | A thin line of light on each screen edge fading inwards over 24 px with rounded inner corners, breathing gently |
| Cursor | A small rounded triangle, dark with a white outline, with a faint glow in the level's tone |
| Mark labels | The capsule's dark plate with white text |

**Level colours**: Guide uses the chosen orb colour and follows a change of it. Control always uses a soft warm orange, at least 90 degrees of hue from every orb colour, so it is plain when Jarvis may click. The level and provider are also written in the capsule.

**Orb states**: `listening` and `asking` show listening, `looking` and `thinking` show thinking, `showing` and `acting` show speaking (`showing` follows the shared voice level, `acting` has a steady rhythm of its own), and `paused` shows the calm idle drift with a weaker halo.

## Behaviour rules

- **Session lifecycle**: `"open"` carries `level` (`"guide"` or `"control"`) and `brain` (`""` for a model on this PC, otherwise a provider name such as `"Codex"` or `"Claude"`). It shows four edge border windows on every screen and the capsule on the primary screen, then emits `"shown"` only after every border window and the capsule are visible (`isVisible()`) and exposed (`windowHandle().isExposed()`). A second `"open"` replaces the first session. If any required window cannot be created, shown or exposed within `EXPOSE_TIMEOUT_MS`, everything is torn down and `"failed"` is emitted for that session. While a session is shown, the overlay checks every second that all border windows and the capsule are still visible and exposed; after two misses in a row it closes and emits `"failed"`. Events for any session other than the open one are ignored.
- **Ending**: `"close"` ends the session at once (`session()` is `None`, Stop is disabled, health checks stop) and its windows fade out over 200 ms, the orb and capsule lifting slightly. `Stop`, `shutdown()`, a failure and a new `"open"` remove every window immediately, including any still fading. With Windows animations off, `"close"` removes them immediately too.
- **Decoration**: the orb and the live detail are optional windows. They are not part of `"shown"` or the health checks, and a failure to create them or to paint the orb never ends the session or hides Stop; it is logged with the exception type name only. The orb uses the software renderer when there is no GPU, and a plain disc in the orb colour if it cannot paint at all.
- **Orb timing**: the orb appears only after `"shown"` and the capsule's entrance, with its own short entrance. Starting the GPU for the first orb of a process takes about a second, which must delay neither the frame nor `"shown"`.
- **Live level changes**: `"level"` switches the open session between `"guide"` and `"control"` live without closing, without re-emitting `"shown"` and while keeping the current `brain`. Frame, halo, marks, level name, Stop accessible name and cursor repaint for the new level.
- **Status capsule**: sits top-centre inside the primary screen's available geometry (respecting the taskbar), `PILL_TOP_MARGIN` below its top. Displays the phase in plain words (`Listening`, `Looking`, `Thinking`, `Showing you`, `Working`, `Paused, you have the mouse`, `Waiting for your answer`), crossfading between them, the level name (`Guide` or `Control`) followed by ` · <brain>` when `brain` is non-empty, and Stop with an accessible name (`Stop Guide` or `Stop Control`). When `brain` is non-empty, the capsule and level label set both tooltip and accessible description to `Your screen is sent to <brain> while this is on`. The capsule is sized for the longest phase, so neither it nor Stop moves when the phase or detail changes. On a narrow screen the text elides and the capsule stays inside it. Clicking `Stop` emits `{"type": "stop"}` once and closes every window without waiting for a reply.
- **Live status**: a phase may include a short detail, such as the redacted words heard so far or why a step is taking time. Display at most 120 characters as plain text under the capsule, at most `CAPTION_MAX_WIDTH` wide. While listening it elides at the start, so the newest words stay in view; otherwise at the end. It fades in when it first appears, and a phase without a detail removes it. Neither the detail nor the event line reaches the log, window title or disk.
- **Marks**: `"marks"` replaces all marks; an empty list clears them. Each mark draws a `circle`, `box` or `arrow` strictly outside its target rectangle with a dark halo so the outline in the level's tone reads on any background. Empty labels draw no label plate. Non-empty labels sit on a dark rounded plate (`radius = height / 2`) with white text, preferring below-centred (or beside the tail for arrows), flipped inside the target screen's bounds near edges and separated so close targets do not produce overlapping labels where room allows.
- **Cursor**: `"cursor"` events `{x, y, action}` in physical virtual-desktop pixels drive a single small click-through window (`96` logical px square, hotspot at its centre) that moves rather than covering a full screen. Coordinates convert through `physical_point_to_logical` across mixed-DPI monitors. The first event places the pointer straight at the point; subsequent moves glide over `120 ms` with cubic ease-out (straight there when Windows animations are off). A burst of events never queues: the newest target replaces any active glide from the current position. `"click"` ripples once, `"type"` shows a small caret, `"scroll"` shows small up/down chevrons, and the cursor fades out `1.5 s` after the last cursor event. Its frame timer runs only while it moves, ripples or fades; a single-shot idle timer starts the fade-out (or hides immediately when animations are off). Failure to create or show the cursor logs once via `debug_log` with the exception type name and never fails the session; the cursor window is excluded from the `"all windows shown"` expose and health checks. Stop, shutdown, failure and any screen change remove it at once.
- **Mixed-DPI monitors**: physical rects and points are matched to the screen with the largest overlap (or nearest centre if outside all screens) and converted relative to that screen's native physical origin, logical origin and scale. Qt's logical origin is never multiplied by the scale when native monitor bounds are available.
- **Focus and input**: border, orb, live detail, mark and cursor windows are click-through (`WindowTransparentForInput`, `WA_TransparentForMouseEvents`) and never accept focus. Only the capsule accepts mouse clicks (on `Stop`), and it never activates or accepts keyboard focus (`WindowDoesNotAcceptFocus`, `WA_ShowWithoutActivating`, `NoFocus`, `WS_EX_NOACTIVATE`).
- **Capture exclusion**: every overlay window calls `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` on Windows. If Windows refuses exclusion, the windows still show and the refusal is logged once via `debug_log`.
- **Screen changes**: adding, removing or changing the geometry or DPI of any screen while a session is open clears the marks and cursor and rebuilds the frame, capsule, orb and live detail with the current phase. Failure emits `"failed"` for the session.
- **Readability**: status text is at least 12 pt and secondary text at least 9 pt. Text keeps at least 4.5:1 contrast on the translucent plate over any page, and so does the Stop glyph on its button.
- **Animation**: the entrance (200 ms fade with a short drop), frame breathing, status crossfade, orb, plus cursor glide, ripple and fade, run only while active and Windows client-area animations are enabled. When no session is open or the cursor is resting, no corresponding frame timer runs; with animations disabled everything appears at full strength straight away and the orb paints a still frame.
- **Privacy**: mark labels and details are text from the user's screen or voice and never enter `debug_log`, printed output, exception messages or window titles. Logs record only session IDs, levels, counts, phases and exception type names.

## Manual demo

`python -m desktop_app.autopilot_overlay` (with `src` on `PYTHONPATH`) opens a Guide session, shows a live detail, displays one circle, one box and one arrow on the primary screen for a few seconds, and closes. Passing `--control` opens a Control session with a cloud `brain`, steps through the Control phases and animates the cursor across `move`, `click`, `type` and `scroll`. Console output uses emojis and indentation; clicking `Stop` or pressing Ctrl+C exits early.

## Tests

`tests/test_autopilot_overlay.py` verifies text and Stop contrast, level colours against every orb colour, typography and Stop size, the soft frame, cursor and label appearance, mixed-DPI rectangle and point conversion and native monitor matching, pure capsule/shape/arrow/label layout, the frame and cursor animation models, the controller lifecycle on Qt's offscreen platform, entrance and fade-out, orb states and orb failure, a capsule that holds still while its words change, live level switching, cloud brain disclosure and narrow-screen clamping, optional cursor behaviour and failure isolation, window flags, capture exclusion fallback, failure handling, screen rebuilds, privacy, demo flag parsing and safe `win32_overlay` helpers.
