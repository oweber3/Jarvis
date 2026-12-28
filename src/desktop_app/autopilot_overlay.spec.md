# Autopilot Guide Overlay Specification

While an Autopilot Guide session is active, Jarvis frames every screen with an amber border, displays a top-centre status pill with a Stop button, and draws optional marks and labels pointing at on-screen targets. It speaks the message contract in `src/jarvis/autopilot/protocol.py` and never clicks, types or moves the pointer.

## Layers

| Layer | Responsibility |
|-------|----------------|
| `ScreenInfo`, `match_screens`, `physical_to_logical` | Qt-free mixed-DPI conversion. Matches Qt screens to native Win32 monitors by device name (falling back to primary flag and scaled pixel dimensions when Qt reports a friendly monitor name) and converts physical virtual-desktop rectangles relative to the owning monitor's origin and scale |
| `pill_rect`, `mark_shape_rect`, `arrow_geometry`, `layout_marks`, `marks_window_rect` | Qt-free geometry. Keeps the pill inside the primary screen's available geometry, places shapes outside target rectangles, flips arrows and labels away from screen edges and avoids label overlap |
| `contrast_ratio` | WCAG 2.1 relative-luminance contrast check for text and plate colours |
| `GuideModel` | Qt-free fade and gentle breathing state, bypassed when Windows animations are disabled |
| `_BorderWindow`, `_PillWindow`, `_MarkWindow` | Frameless, always-on-top, never-activating tool windows |
| `AutopilotOverlay` | Public Qt controller handling protocol events, emitting requests, watching screen changes and managing window lifetime |
| `win32_overlay` | Windows-only helpers: `exclude_from_capture` (`WDA_EXCLUDEFROMCAPTURE = 0x11`), `client_area_animations_enabled` (`SPI_GETCLIENTAREAANIMATION`), `monitor_rects` (`EnumDisplayMonitors` / `GetMonitorInfoW`) and `make_never_activate` (`WS_EX_NOACTIVATE`) |

## Public API

`AutopilotOverlay(parent=None)` exposes:

- `request` (`pyqtSignal(dict)`): emits `{"type": "shown", "session": n}`, `{"type": "failed", "session": n}` or `{"type": "stop"}`.
- `handle(event)`: validates `event` with `protocol.valid_event` and ignores `None`. Runs on the GUI thread.
- `session()`: returns the open session ID, or `None`.
- `shutdown()`: closes and deletes every window at once, stops all timers, emits nothing, and is safe to call twice.

## Behaviour rules

- **Session lifecycle**: `"open"` shows four edge border windows on every screen and the status pill on the primary screen, then emits `"shown"` only after every window is visible (`isVisible()`) and exposed (`windowHandle().isExposed()`). A second `"open"` replaces the first session. If any window cannot be created, shown or exposed within `EXPOSE_TIMEOUT_MS`, everything is torn down and `"failed"` is emitted for that session. While a session is shown, the overlay checks every second that all its windows are still visible and exposed; after two misses in a row it closes and emits `"failed"`. Events for any session other than the open one are ignored. `"close"` removes every window immediately.
- **Status pill**: sits top-centre inside the primary screen's available geometry (respecting the taskbar). Displays the level name (`Guide`), the phase in plain words (`Listening`, `Looking`, `Thinking`, `Showing you`), and a `Stop` button at least 28 logical px high with an accessible name (`Stop Guide`). Clicking `Stop` emits `{"type": "stop"}` once and closes every window immediately without waiting for a reply.
- **Marks**: `"marks"` replaces all marks; an empty list clears them. Each mark draws a `circle`, `box` or `arrow` strictly outside its target rectangle with a dark halo so the amber outline reads on any background. Empty labels draw no label plate. Non-empty labels sit on an opaque rounded pill plate (`radius = height / 2`) with an amber border and white text, preferring below-centred (or beside the tail for arrows), flipped inside the target screen's bounds near edges and separated so close targets do not produce overlapping labels where room allows.
- **Mixed-DPI monitors**: physical rects are matched to the screen with the largest overlap (or nearest centre if outside all screens) and converted relative to that screen's native physical origin, logical origin and scale. Qt's logical origin is never multiplied by the scale when native monitor bounds are available.
- **Focus and input**: border and mark windows are click-through (`WindowTransparentForInput`, `WA_TransparentForMouseEvents`) and never accept focus. The pill accepts mouse clicks on `Stop` and never activates or accepts keyboard focus (`WindowDoesNotAcceptFocus`, `WA_ShowWithoutActivating`, `NoFocus`, `WS_EX_NOACTIVATE`).
- **Capture exclusion**: every overlay window calls `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)` on Windows. If Windows refuses exclusion, the windows still show and the refusal is logged once via `debug_log`.
- **Screen changes**: adding, removing or changing the geometry or DPI of any screen while a session is open clears the marks and rebuilds the border and pill. Failure emits `"failed"` for the session.
- **Visual distinction and readability**: the Guide border uses amber/gold hues from `ORB_PALETTE`, clearly distinct from the wake effect's cyan/blue/indigo glow. User-facing text uses at least 12 pt equivalent and colour pairs maintain at least 4.5:1 contrast.
- **Animation**: gentle fade-in and breathing run only while a session is open and Windows client-area animations are enabled. When no session is open or animations are disabled, no frame timer runs; with animations disabled the overlay appears at full strength straight away.
- **Privacy**: mark labels are text from the user's screen and never enter `debug_log`, printed output, exception messages or window titles. Logs record only session IDs, counts, phases and exception type names.

## Manual demo

`python -m desktop_app.autopilot_overlay` (with `src` on `PYTHONPATH`) opens a Guide session, displays one circle, one box and one arrow on the primary screen for a few seconds, and closes. Console output uses emojis and indentation; clicking `Stop` or pressing Ctrl+C exits early.

## Tests

`tests/test_autopilot_overlay.py` verifies colour contrast and hue separation, typography and Stop button minimums, mixed-DPI coordinate conversion and native monitor matching, pure pill/shape/arrow/label layout, the animation model, the controller lifecycle on Qt's offscreen platform, window flags, capture exclusion fallback, failure handling, screen rebuilds, privacy and safe `win32_overlay` helpers.
