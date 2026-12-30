"""
Autopilot overlay for Guide and Control sessions: a small dark status capsule
holding the Jarvis orb, a soft glow round every screen, pointer marks and Jarvis's own cursor.

Portions adapted from OpenSky (https://github.com/Abhishek764/opensky),
Copyright (c) 2026 Abhishek and OpenSky contributors, MIT licence; see
THIRD_PARTY_NOTICES.md.

Layers (see ``autopilot_overlay.spec.md``):

- Pure geometry and state: ``ScreenInfo``, ``match_screens``, ``physical_to_logical``,
  ``physical_point_to_logical``, ``pill_rect``, ``mark_shape_rect``, ``arrow_geometry``,
  ``layout_marks``, ``marks_window_rect``, ``contrast_ratio``, ``GuideModel``, ``CursorModel``.
- Look: ``level_tones`` (the orb colour for Guide, a soft warm tone for Control) and
  ``edge_glow`` (the frame's inward fade).
- Qt windows: ``_BorderWindow`` (four click-through edge strips per screen),
  ``_PillWindow`` (status capsule with the clickable Stop button that never takes
  focus), ``_OrbWindow`` (click-through Jarvis orb inside the capsule),
  ``_CaptionWindow`` (click-through live detail under it), ``_MarkWindow``
  (click-through shapes and readable labels per screen) and ``_CursorWindow``
  (one small click-through cursor that glides, ripples, shows type/scroll
  indicators and fades out).
- ``AutopilotOverlay``: public Qt controller speaking ``jarvis.autopilot.protocol``.

``python -m desktop_app.autopilot_overlay`` runs a short standalone demo on the
primary screen; ``--control`` runs the Control demo with a moving cursor.
"""

from __future__ import annotations

import math
import sys
import time as _time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PyQt6.QtCore import QEvent, QObject, QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PyQt6.QtWidgets import QLabel, QPushButton, QWidget

from desktop_app.orb_widget import (
    OrbState,
    OrbWidget,
    _clamp01,
    _with_alpha,
    orb_colour,
    shared_voice_level,
    state_colours,
)
from desktop_app.themes import ORB_PALETTE, PALETTES
from jarvis.autopilot import protocol
from jarvis.debug import debug_log

Box = Tuple[int, int, int, int]    # (left, top, right, bottom) in physical pixels
Rect = Tuple[int, int, int, int]   # (x, y, width, height) in Qt logical pixels
Point = Tuple[float, float]
QtScreenRecord = Tuple[str, Rect, Rect, float, bool]  # (name, logical, available, scale, primary)
NativeMonitorRecord = Tuple[str, Box, Box, bool]      # (device, physical, work, primary)

LEVEL_LABELS = {
    protocol.LEVEL_GUIDE: "Guide",
    protocol.LEVEL_CONTROL: "Control",
}
PHASE_LABELS = {
    "listening": "Listening",
    "looking": "Looking",
    "thinking": "Thinking",
    "showing": "Showing you",
    "acting": "Working",
    "paused": "Paused, you have the mouse",
    "asking": "Waiting for your answer",
}
PHASE_ORB_STATES = {
    "listening": OrbState.LISTENING,
    "looking": OrbState.THINKING,
    "thinking": OrbState.THINKING,
    "showing": OrbState.SPEAKING,
    "acting": OrbState.SPEAKING,
    "paused": OrbState.IDLE,
    "asking": OrbState.LISTENING,
}


def _mix(first: str, second: str, amount: float) -> str:
    """``first`` moved ``amount`` of the way towards ``second``."""
    a, b = QColor(first), QColor(second)
    return QColor(*(
        round(x + (y - x) * amount)
        for x, y in ((a.red(), b.red()), (a.green(), b.green()), (a.blue(), b.blue()))
    )).name()


# The capsule, labels and caption are dark in every theme, since they sit on top of other applications.
_DARK = PALETTES["dark"]
SURFACE_COLOUR = _DARK["bg_secondary"]
SURFACE_ALPHA = 0.92
HAIRLINE_COLOUR = ORB_PALETTE["white"]
HAIRLINE_ALPHA = 0.14
PHASE_TEXT_COLOUR = _DARK["text_primary"]
LEVEL_TEXT_COLOUR = _DARK["text_muted"]
STOP_BG_COLOUR = ORB_PALETTE["white"]
STOP_HOVER_COLOUR = PALETTES["light"]["bg_hover"]
STOP_GLYPH_COLOUR = _DARK["bg_secondary"]
LABEL_TEXT_COLOUR = ORB_PALETTE["white"]
HALO_COLOUR = ORB_PALETTE["backdrop"]

# Control's soft warm orange sits far from every orb colour, so it is plain when Jarvis may click.
CONTROL_BORDER_COLOUR = _mix(ORB_PALETTE["amber_light"], ORB_PALETTE["red_light"], 0.5)
CONTROL_BORDER_ACCENT = _mix(ORB_PALETTE["amber_light"], ORB_PALETTE["white"], 0.25)


def level_tones(level: str, colour: Optional[str] = None) -> Tuple[str, str]:
    """``(tone, highlight)`` for a level: the chosen orb colour for Guide, warm orange for Control."""
    if level == protocol.LEVEL_CONTROL:
        return (CONTROL_BORDER_COLOUR, CONTROL_BORDER_ACCENT)
    return state_colours(OrbState.IDLE, colour)


BORDER_STRIP = 24          # depth of the inward glow along each screen edge (logical px)
FONT_POINT_SIZE = 12.0     # status and mark label text size in points
SECONDARY_POINT_SIZE = 10.0  # level, provider and live detail text size in points

PILL_TOP_MARGIN = 14       # capsule's gap below the top of the available geometry
STOP_SIZE = 28             # round Stop button (logical px)
ORB_WIDGET_SIZE = 50       # the orb's circle fills 80% of its widget, about 40 logical px
ORB_WINDOW_SIZE = 56       # the orb widget plus room for its soft halo
CAPSULE_PAD_Y = 9          # capsule edge to the text, above and below
CAPSULE_PAD_LEFT = 8       # capsule edge to the orb's circle
CAPSULE_PAD_RIGHT = 14     # Stop button to capsule edge
CAPSULE_GAP = 12           # orb to text column, and text column to Stop button
CAPTION_GAP = 6            # capsule to live detail
CAPTION_HEIGHT = 28
CAPTION_PAD_X = 14
CAPTION_MAX_WIDTH = 380
ENTRANCE_SHIFT = 8         # how far the orb and capsule drop into place (logical px)
MIN_OPACITY = 0.05         # a window that is easing in is still on screen
CROSSFADE_S = 0.18

MARK_PAD = 6               # gap between target rect and mark outline/arrow tip (logical px)
MARK_STROKE = 4            # circle/box outline stroke width (logical px)
ARROW_STROKE = 5           # arrow shaft stroke width (logical px)
ARROW_LENGTH = 44          # shaft length from tail to tip (logical px)
ARROW_HEAD = 18            # arrowhead length from base to tip (logical px)
ARROW_HALF = 10            # half width of arrowhead base (logical px)
LABEL_GAP = 8              # gap between label pill and its mark/target (logical px)
LABEL_PAD_X = 11           # horizontal text padding inside a label pill (logical px)
LABEL_PAD_Y = 5            # vertical text padding inside a label pill (logical px)

CURSOR_WINDOW_SIZE = 96    # square click-through cursor window side (logical px)
CURSOR_HOTSPOT_X = 48      # arrow tip x offset inside the cursor window (logical px)
CURSOR_HOTSPOT_Y = 48      # arrow tip y offset inside the cursor window (logical px)
CURSOR_GLIDE_S = 0.12      # ease-out move duration
CURSOR_RIPPLE_S = 0.35     # single click ripple duration
CURSOR_IDLE_S = 1.5        # delay after the last cursor event before fade-out starts
CURSOR_FADE_S = 0.25       # fade-out duration once idle

FADE_S = 0.2
BREATH_PERIOD_S = 2.8
FRAME_INTERVAL_MS = 33     # ~30 FPS only while visible and animations are enabled
EXPOSE_TIMEOUT_MS = 1000
WATCH_INTERVAL_MS = 1000    # how often a shown session checks that its frame is still on screen
_MAX_DT = 0.1
_SQRT2 = math.sqrt(2.0)


# ------------------------------------------------------------ colour contrast


def _channel_luminance(channel_255: int) -> float:
    s = channel_255 / 255.0
    return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    r = int(value[0:2], 16)
    g = int(value[2:4], 16)
    b = int(value[4:6], 16)
    return (
        0.2126 * _channel_luminance(r)
        + 0.7152 * _channel_luminance(g)
        + 0.0722 * _channel_luminance(b)
    )


def contrast_ratio(fg: str, bg: str) -> float:
    """WCAG 2.1 contrast ratio between two ``#rrggbb`` colours."""
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter, darker = (l1, l2) if l1 >= l2 else (l2, l1)
    return (lighter + 0.05) / (darker + 0.05)


# --------------------------------------------------------- mixed-DPI screens


@dataclass(frozen=True)
class ScreenInfo:
    """Plain description of one monitor in both physical and Qt logical coordinates."""

    physical: Box      # (left, top, right, bottom) in Windows virtual-desktop pixels
    logical: Rect      # (x, y, width, height) in Qt logical pixels
    available: Rect    # (x, y, width, height) in Qt logical pixels without taskbar/docks
    scale: float       # physical pixels per logical pixel
    name: str = ""
    primary: bool = False


def match_screens(
    qt_screens: Sequence[QtScreenRecord],
    native_monitors: Sequence[NativeMonitorRecord],
) -> List[ScreenInfo]:
    """Combine Qt screen records with native Win32 monitor bounds.

    Matches by device name first; when Qt reports a friendly monitor name instead
    of ``\\\\.\\DISPLAYn``, matches unclaimed monitors by primary flag and then
    by scaled pixel dimensions so the native physical ``(l, t, r, b)`` rect is
    still used rather than multiplying Qt's logical origin by the scale.
    """
    by_device: Dict[str, int] = {
        rec[0].strip().lower(): idx for idx, rec in enumerate(native_monitors)
    }
    used: set[int] = set()
    assigned: List[Optional[int]] = [None] * len(qt_screens)

    # Pass 1: exact device-name match (case-insensitive).
    for i, (name, _logical, _available, _scale, _is_primary) in enumerate(qt_screens):
        idx = by_device.get(name.strip().lower())
        if idx is not None and idx not in used:
            assigned[i] = idx
            used.add(idx)

    # Pass 2: match unclaimed primary screen to unclaimed primary monitor.
    for i, (_name, _logical, _available, _scale, is_primary) in enumerate(qt_screens):
        if assigned[i] is not None or not is_primary:
            continue
        for idx, rec in enumerate(native_monitors):
            if idx not in used and rec[3]:
                assigned[i] = idx
                used.add(idx)
                break

    # Pass 3: match remaining screens by native pixel size (closest top-left breaks ties).
    for i, (_name, logical, _available, scale, _is_primary) in enumerate(qt_screens):
        if assigned[i] is not None:
            continue
        safe_scale = float(scale) if scale and scale > 0 else 1.0
        lx, ly, lw, lh = logical
        expected_w, expected_h = round(lw * safe_scale), round(lh * safe_scale)
        candidates = [
            idx
            for idx, rec in enumerate(native_monitors)
            if idx not in used
            and abs((rec[1][2] - rec[1][0]) - expected_w) <= 2
            and abs((rec[1][3] - rec[1][1]) - expected_h) <= 2
        ]
        if candidates:
            best = min(
                candidates,
                key=lambda idx: (native_monitors[idx][1][0] - lx) ** 2 + (native_monitors[idx][1][1] - ly) ** 2,
            )
            assigned[i] = best
            used.add(best)

    matched: List[ScreenInfo] = []
    for i, (name, logical, available, scale, is_primary) in enumerate(qt_screens):
        safe_scale = float(scale) if scale and scale > 0 else 1.0
        idx = assigned[i]
        if idx is not None:
            _dev, physical, _work, native_primary = native_monitors[idx]
            primary = bool(is_primary or native_primary)
        else:
            x, y, w, h = logical
            physical = (x, y, x + round(w * safe_scale), y + round(h * safe_scale))
            primary = bool(is_primary)
        matched.append(
            ScreenInfo(
                physical=physical,
                logical=logical,
                available=available,
                scale=safe_scale,
                name=name,
                primary=primary,
            )
        )
    return matched


def _box_intersection_area(a: Box, b: Box) -> int:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0
    return (ix1 - ix0) * (iy1 - iy0)


def _point_to_box_dist_sq(px: float, py: float, box: Box) -> float:
    cx = min(max(px, box[0]), box[2])
    cy = min(max(py, box[1]), box[3])
    dx = px - cx
    dy = py - cy
    return dx * dx + dy * dy


def _box_contains_point(box: Box, px: float, py: float) -> bool:
    return box[0] <= px <= box[2] and box[1] <= py <= box[3]


def physical_to_logical(
    phys_rect: Box,
    screens: Sequence[ScreenInfo],
) -> Optional[Tuple[ScreenInfo, Rect]]:
    """Find the screen owning ``phys_rect`` and convert it to Qt logical coordinates.

    Converts relative to the matched screen's physical origin and adds its
    logical origin, so mixed-DPI and negative-origin layouts stay exact.
    """
    if not screens:
        return None
    pl, pt, pr, pb = phys_rect
    cx = (pl + pr) / 2.0
    cy = (pt + pb) / 2.0

    best_screen: Optional[ScreenInfo] = None
    best_overlap = -1
    best_contains = False
    best_primary = False
    for screen in screens:
        overlap = _box_intersection_area(phys_rect, screen.physical)
        contains = _box_contains_point(screen.physical, cx, cy)
        key = (overlap, contains, screen.primary)
        best_key = (best_overlap, best_contains, best_primary)
        if best_screen is None or key > best_key:
            best_screen = screen
            best_overlap = overlap
            best_contains = contains
            best_primary = screen.primary

    if best_overlap == 0:
        best_screen = min(
            screens,
            key=lambda s: (_point_to_box_dist_sq(cx, cy, s.physical), not s.primary),
        )

    assert best_screen is not None
    scale = best_screen.scale if best_screen.scale > 0 else 1.0
    sx, sy = best_screen.physical[0], best_screen.physical[1]
    lx_origin, ly_origin = best_screen.logical[0], best_screen.logical[1]
    lx0 = lx_origin + (pl - sx) / scale
    ly0 = ly_origin + (pt - sy) / scale
    lx1 = lx_origin + (pr - sx) / scale
    ly1 = ly_origin + (pb - sy) / scale
    return (
        best_screen,
        (round(lx0), round(ly0), max(1, round(lx1 - lx0)), max(1, round(ly1 - ly0))),
    )


def physical_point_to_logical(
    x: int,
    y: int,
    screens: Sequence[ScreenInfo],
) -> Optional[Tuple[ScreenInfo, Point]]:
    """Convert one physical virtual-desktop point using the owning monitor's origin and scale."""
    converted = physical_to_logical((x, y, x + 1, y + 1), screens)
    if converted is None:
        return None
    screen, _rect = converted
    scale = screen.scale if screen.scale > 0 else 1.0
    lx = screen.logical[0] + (x - screen.physical[0]) / scale
    ly = screen.logical[1] + (y - screen.physical[1]) / scale
    return (screen, (lx, ly))


# -------------------------------------------------------------- pure geometry


@dataclass(frozen=True)
class PlacedMark:
    """Computed logical-pixel layout for one mark on a single screen."""

    shape: str
    target: Rect
    shape_rect: Rect
    label: str
    label_rect: Optional[Rect]
    arrow_tail: Optional[Point] = None
    arrow_tip: Optional[Point] = None
    arrow_side: Optional[str] = None


def _rect_intersection_area(a: Rect, b: Rect) -> int:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[0] + a[2], b[0] + b[2])
    iy1 = min(a[1] + a[3], b[1] + b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0
    return (ix1 - ix0) * (iy1 - iy0)


def _clamp_rect(rect: Rect, bounds: Rect) -> Rect:
    x, y, w, h = rect
    bx, by, bw, bh = bounds
    w = min(w, bw) if bw > 0 else w
    h = min(h, bh) if bh > 0 else h
    x = min(max(x, bx), bx + max(0, bw - w))
    y = min(max(y, by), by + max(0, bh - h))
    return (int(x), int(y), int(w), int(h))


def _clamp_box_to_rect(x0: float, y0: float, x1: float, y1: float, bounds: Rect) -> Rect:
    bx, by, bw, bh = bounds
    cx0 = min(max(x0, float(bx)), float(bx + bw))
    cy0 = min(max(y0, float(by)), float(by + bh))
    cx1 = min(max(x1, float(bx)), float(bx + bw))
    cy1 = min(max(y1, float(by)), float(by + bh))
    return (round(cx0), round(cy0), max(1, round(cx1 - cx0)), max(1, round(cy1 - cy0)))


def _union_rects(rects: Sequence[Rect]) -> Optional[Rect]:
    if not rects:
        return None
    x0 = min(r[0] for r in rects)
    y0 = min(r[1] for r in rects)
    x1 = max(r[0] + r[2] for r in rects)
    y1 = max(r[1] + r[3] for r in rects)
    return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def pill_rect(available: Rect, size: Tuple[int, int], margin: int = PILL_TOP_MARGIN) -> Rect:
    """Logical ``(x, y, w, h)`` for the status pill at top centre of ``available``."""
    ax, ay, aw, ah = available
    w, h = int(size[0]), int(size[1])
    x = ax + (aw - w) // 2
    y = ay + margin
    return _clamp_rect((x, y, w, h), available)


def arrow_geometry(
    target: Rect,
    screen: Rect,
    length: int = ARROW_LENGTH,
    head: int = ARROW_HALF * 2,
    gap: int = MARK_PAD,
) -> Tuple[Point, Point, str]:
    """Compute ``(tail, tip, side)`` for an arrow pointing at ``target`` from outside.

    Prefers left, then right, then below, then above, flipping to the first side
    where the whole arrow fits inside ``screen``.
    """
    tx, ty, tw, th = target
    sx, sy, sw, sh = screen
    sr, sb = sx + sw, sy + sh
    cx, cy = tx + tw / 2.0, ty + th / 2.0
    reach = gap + length
    half = head / 2.0 + 2.0

    space = {
        "left": tx - sx,
        "right": sr - (tx + tw),
        "bottom": sb - (ty + th),
        "top": ty - sy,
    }
    order = ("left", "right", "bottom", "top")
    chosen = next((s for s in order if space[s] >= reach + 2.0), None)
    if chosen is None:
        chosen = max(order, key=lambda s: space[s])

    if chosen == "left":
        tip_y = min(max(cy, sy + half), sb - half)
        tip_x = float(tx - gap)
        tail_x = max(float(sx + 2.0), tip_x - length)
        return ((tail_x, tip_y), (tip_x, tip_y), "left")
    if chosen == "right":
        tip_y = min(max(cy, sy + half), sb - half)
        tip_x = float(tx + tw + gap)
        tail_x = min(float(sr - 2.0), tip_x + length)
        return ((tail_x, tip_y), (tip_x, tip_y), "right")
    if chosen == "bottom":
        tip_x = min(max(cx, sx + half), sr - half)
        tip_y = float(ty + th + gap)
        tail_y = min(float(sb - 2.0), tip_y + length)
        return ((tip_x, tail_y), (tip_x, tip_y), "bottom")
    tip_x = min(max(cx, sx + half), sr - half)
    tip_y = float(ty - gap)
    tail_y = max(float(sy + 2.0), tip_y - length)
    return ((tip_x, tail_y), (tip_x, tip_y), "top")


def _arrow_bounds(tail: Point, tip: Point, half_width: int = ARROW_HALF) -> Rect:
    pad = half_width + ARROW_STROKE + 2.0
    x0 = min(tail[0], tip[0]) - pad
    y0 = min(tail[1], tip[1]) - pad
    x1 = max(tail[0], tip[0]) + pad
    y1 = max(tail[1], tip[1]) + pad
    return (math.floor(x0), math.floor(y0), max(1, math.ceil(x1 - x0)), max(1, math.ceil(y1 - y0)))


def mark_shape_rect(
    shape: str,
    target: Rect,
    screen: Rect,
    pad: int = MARK_PAD,
    stroke: int = MARK_STROKE,
) -> Rect:
    """Logical bounding rect for a mark shape drawn outside ``target`` inside ``screen``."""
    tx, ty, tw, th = target
    expand = pad + stroke
    if shape == "box":
        return _clamp_box_to_rect(tx - expand, ty - expand, tx + tw + expand, ty + th + expand, screen)
    if shape == "circle":
        # Semi-axes scaled by sqrt(2) so the ellipse passes strictly outside the target's corners.
        rx = (tw / 2.0) * _SQRT2 + expand
        ry = (th / 2.0) * _SQRT2 + expand
        cx, cy = tx + tw / 2.0, ty + th / 2.0
        return _clamp_box_to_rect(cx - rx, cy - ry, cx + rx, cy + ry, screen)
    tail, tip, _side = arrow_geometry(target, screen, gap=pad)
    ab = _arrow_bounds(tail, tip)
    return _clamp_box_to_rect(ab[0], ab[1], ab[0] + ab[2], ab[1] + ab[3], screen)


def _label_candidates(
    anchor: Rect,
    label_size: Tuple[int, int],
    screen: Rect,
    gap: int = LABEL_GAP,
    arrow_side: Optional[str] = None,
) -> List[Rect]:
    ax, ay, aw, ah = anchor
    lw, lh = label_size
    cx = ax + aw // 2
    cy = ay + ah // 2
    step_y = lh + gap
    candidates: List[Rect] = []

    def add(x: int, y: int) -> None:
        r = _clamp_rect((x, y, lw, lh), screen)
        if r not in candidates:
            candidates.append(r)

    if arrow_side == "left":
        add(ax - lw - gap, cy - lh // 2)
        add(ax, ay - lh - gap)
        add(ax, ay + ah + gap)
    elif arrow_side == "right":
        add(ax + aw + gap, cy - lh // 2)
        add(ax, ay - lh - gap)
        add(ax, ay + ah + gap)
    elif arrow_side == "bottom":
        add(cx - lw // 2, ay + ah + gap)
        add(ax + aw + gap, cy - lh // 2)
        add(ax - lw - gap, cy - lh // 2)
    elif arrow_side == "top":
        add(cx - lw // 2, ay - lh - gap)
        add(ax + aw + gap, cy - lh // 2)
        add(ax - lw - gap, cy - lh // 2)

    # Prefer below-centred (as in OpenSky), then above, right and left.
    for row in range(3):
        dy = row * step_y
        add(cx - lw // 2, ay + ah + gap + dy)
        add(cx - lw // 2, ay - lh - gap - dy)
        add(ax, ay + ah + gap + dy)
        add(ax, ay - lh - gap - dy)
        add(ax + aw - lw, ay + ah + gap + dy)
        add(ax + aw - lw, ay - lh - gap - dy)

    add(ax + aw + gap, cy - lh // 2)
    add(ax - lw - gap, cy - lh // 2)
    for row in range(1, 3):
        dy = row * step_y
        add(ax + aw + gap, cy - lh // 2 - dy)
        add(ax + aw + gap, cy - lh // 2 + dy)
        add(ax - lw - gap, cy - lh // 2 - dy)
        add(ax - lw - gap, cy - lh // 2 + dy)

    # Shifted horizontal fallbacks for tightly clustered controls.
    for row in range(2):
        dy = row * step_y
        for shift in (-lw - gap, lw + gap, -2 * (lw + gap), 2 * (lw + gap)):
            add(cx - lw // 2 + shift, ay - lh - gap - dy)
            add(cx - lw // 2 + shift, ay + ah + gap + dy)

    return candidates


def layout_marks(
    items: Sequence[Tuple[str, Rect, str, Tuple[int, int]]],
    screen: Rect,
    pad: int = MARK_PAD,
    stroke: int = MARK_STROKE,
    gap: int = LABEL_GAP,
) -> List[PlacedMark]:
    """Place marks and readable non-overlapping labels inside ``screen``.

    Each item is ``(shape, target_logical_rect, label, (label_w, label_h))``.
    Labels stay on ``screen``, avoid target rects and avoid overlapping each other
    where space allows.
    """
    shapes: List[Tuple[str, Rect, Rect, Optional[Point], Optional[Point], Optional[str]]] = []
    all_targets = [target for _shape, target, _label, _size in items]

    for shape, target, _label, _size in items:
        srect = mark_shape_rect(shape, target, screen, pad=pad, stroke=stroke)
        if shape == "arrow":
            tail, tip, side = arrow_geometry(target, screen, gap=pad)
            shapes.append((shape, target, srect, tail, tip, side))
        else:
            shapes.append((shape, target, srect, None, None, None))

    all_shape_rects = [s[2] for s in shapes]
    placed_labels: List[Rect] = []
    placed: List[PlacedMark] = []

    for (_item_shape, _item_target, label, label_size), (shape, target, srect, tail, tip, side) in zip(items, shapes):
        if not label or label_size[0] <= 0 or label_size[1] <= 0:
            placed.append(PlacedMark(shape, target, srect, "", None, tail, tip, side))
            continue

        anchor = _union_rects([target, srect]) or srect
        acx = anchor[0] + anchor[2] / 2.0
        acy = anchor[1] + anchor[3] / 2.0
        candidates = _label_candidates(anchor, label_size, screen, gap=gap, arrow_side=side)

        def score(cand: Rect) -> Tuple[int, int, int, float]:
            label_ov = sum(_rect_intersection_area(cand, other) for other in placed_labels)
            target_ov = sum(_rect_intersection_area(cand, t) for t in all_targets)
            shape_ov = sum(_rect_intersection_area(cand, sr) for sr in all_shape_rects)
            ccx = cand[0] + cand[2] / 2.0
            ccy = cand[1] + cand[3] / 2.0
            dist = math.hypot(ccx - acx, ccy - acy)
            return (label_ov, target_ov, shape_ov, dist)

        best = min(candidates, key=score)
        placed_labels.append(best)
        placed.append(PlacedMark(shape, target, srect, label, best, tail, tip, side))

    return placed


def marks_window_rect(placed: Sequence[PlacedMark], screen: Rect, margin: int = 6) -> Optional[Rect]:
    """Union bounding rect of all marks and labels on ``screen``, clamped to ``screen``."""
    rects: List[Rect] = []
    for mark in placed:
        rects.append(mark.shape_rect)
        if mark.label_rect is not None:
            rects.append(mark.label_rect)
    union = _union_rects(rects)
    if union is None:
        return None
    x, y, w, h = union
    return _clamp_box_to_rect(x - margin, y - margin, x + w + margin, y + h + margin, screen)


# ---------------------------------------------------------------------- model


class GuideModel:
    """Qt-free animation state for the Autopilot overlay."""

    def __init__(self, animations_enabled: bool = True) -> None:
        self.animations_enabled = bool(animations_enabled)
        self.session: Optional[int] = None
        self.level: str = protocol.LEVEL_GUIDE
        self.phase: str = "listening"
        self.presence: float = 0.0
        self.breath: float = 0.0
        self.time: float = 0.0

    @property
    def needs_animation(self) -> bool:
        return self.session is not None and self.animations_enabled

    @property
    def glow(self) -> float:
        if self.session is None:
            return 0.0
        if not self.animations_enabled:
            return 1.0
        return _clamp01(self.presence * (0.72 + 0.28 * self.breath))

    def open(
        self,
        session: int,
        phase: str = "listening",
        level: str = protocol.LEVEL_GUIDE,
    ) -> None:
        self.session = session
        self.level = level
        self.phase = phase
        self.time = 0.0
        if self.animations_enabled:
            self.presence = 0.0
            self.breath = 0.5
        else:
            self.presence = 1.0
            self.breath = 1.0

    def close(self) -> None:
        self.session = None
        self.presence = 0.0
        self.breath = 0.0

    def step(self, dt: float) -> None:
        if not self.needs_animation:
            return
        dt = min(max(dt, 0.0), _MAX_DT)
        self.time += dt
        self.presence = _clamp01(self.presence + dt / FADE_S)
        self.breath = 0.5 - 0.5 * math.cos(math.tau * self.time / BREATH_PERIOD_S)


class CursorModel:
    """Qt-free glide, ripple and idle fade state for Jarvis's own cursor."""

    def __init__(self, animations_enabled: bool = True) -> None:
        self.animations_enabled = bool(animations_enabled)
        self.visible: bool = False
        self.x: float = 0.0
        self.y: float = 0.0
        self._start_x: float = 0.0
        self._start_y: float = 0.0
        self._target_x: float = 0.0
        self._target_y: float = 0.0
        self._glide_t: float = CURSOR_GLIDE_S
        self._ripple_t: float = CURSOR_RIPPLE_S
        self._fade_t: float = 0.0
        self.fading: bool = False
        self.opacity: float = 0.0
        self.action: str = "move"

    @property
    def moving(self) -> bool:
        return self.visible and self.animations_enabled and self._glide_t < CURSOR_GLIDE_S

    @property
    def rippling(self) -> bool:
        return self.visible and self.animations_enabled and self._ripple_t < CURSOR_RIPPLE_S

    @property
    def ripple_progress(self) -> float:
        if not self.rippling:
            return 1.0
        return _clamp01(self._ripple_t / CURSOR_RIPPLE_S)

    @property
    def needs_frame_timer(self) -> bool:
        return self.visible and self.animations_enabled and (self.moving or self.rippling or self.fading)

    def move_to(self, x: float, y: float, action: str) -> None:
        was_visible = self.visible
        self.visible = True
        self.action = action
        self.opacity = 1.0
        self.fading = False
        self._fade_t = 0.0
        self._target_x = float(x)
        self._target_y = float(y)

        if not was_visible or not self.animations_enabled:
            self.x = self._target_x
            self.y = self._target_y
            self._start_x = self._target_x
            self._start_y = self._target_y
            self._glide_t = CURSOR_GLIDE_S
        else:
            # Newest target replaces any active glide from the current position.
            self._start_x = self.x
            self._start_y = self.y
            self._glide_t = 0.0 if (self.x != self._target_x or self.y != self._target_y) else CURSOR_GLIDE_S

        if action == "click" and self.animations_enabled:
            self._ripple_t = 0.0
        else:
            self._ripple_t = CURSOR_RIPPLE_S

    def begin_fade(self) -> None:
        if not self.visible:
            return
        if not self.animations_enabled:
            self.reset()
            return
        self.fading = True
        self._fade_t = 0.0

    def reset(self) -> None:
        self.visible = False
        self.fading = False
        self.opacity = 0.0
        self._glide_t = CURSOR_GLIDE_S
        self._ripple_t = CURSOR_RIPPLE_S
        self._fade_t = 0.0
        self.action = "move"

    def step(self, dt: float) -> None:
        if not self.needs_frame_timer:
            return
        dt = min(max(dt, 0.0), _MAX_DT)
        if self._glide_t < CURSOR_GLIDE_S:
            self._glide_t = min(CURSOR_GLIDE_S, self._glide_t + dt)
            t = _clamp01(self._glide_t / CURSOR_GLIDE_S)
            eased = 1.0 - (1.0 - t) ** 3
            self.x = self._start_x + (self._target_x - self._start_x) * eased
            self.y = self._start_y + (self._target_y - self._start_y) * eased
        if self._ripple_t < CURSOR_RIPPLE_S:
            self._ripple_t = min(CURSOR_RIPPLE_S, self._ripple_t + dt)
        if self.fading:
            self._fade_t = min(CURSOR_FADE_S, self._fade_t + dt)
            self.opacity = _clamp01(1.0 - self._fade_t / CURSOR_FADE_S)
            if self._fade_t >= CURSOR_FADE_S:
                self.reset()


# ------------------------------------------------------------------- platform


def _current_screens() -> List[ScreenInfo]:
    qt_records: List[QtScreenRecord] = []
    primary = QGuiApplication.primaryScreen()
    for screen in QGuiApplication.screens():
        g = screen.geometry()
        a = screen.availableGeometry()
        qt_records.append((
            screen.name(),
            (g.x(), g.y(), g.width(), g.height()),
            (a.x(), a.y(), a.width(), a.height()),
            float(screen.devicePixelRatio()),
            screen is primary,
        ))
    native = []
    if sys.platform == "win32" and QGuiApplication.platformName() == "windows":
        from desktop_app.win32_overlay import monitor_rects
        native = monitor_rects()
    return match_screens(qt_records, native)


def _animations_enabled() -> bool:
    if sys.platform == "win32" and QGuiApplication.platformName() == "windows":
        from desktop_app.win32_overlay import client_area_animations_enabled
        return client_area_animations_enabled()
    return True


def _apply_win32_styles(hwnd: int, click_through: bool) -> bool:
    """Apply never-activate and capture exclusion on Windows.

    Returns ``True`` when capture exclusion succeeded (or is not applicable on
    non-Windows platforms), and ``False`` when Windows refused exclusion.
    """
    del click_through  # Qt's WindowTransparentForInput covers click-through on Windows.
    if sys.platform != "win32" or QGuiApplication.platformName() != "windows":
        return True
    from desktop_app.win32_overlay import exclude_from_capture, make_never_activate

    make_never_activate(hwnd)
    return exclude_from_capture(hwnd)


# -------------------------------------------------------------------- windows


def _window_flags(click_through: bool) -> Qt.WindowType:
    flags = (
        Qt.WindowType.Tool
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.WindowDoesNotAcceptFocus
        | Qt.WindowType.NoDropShadowWindowHint
    )
    if click_through:
        flags |= Qt.WindowType.WindowTransparentForInput
    return flags


def _configure_overlay_widget(widget: QWidget, click_through: bool, title: str) -> None:
    attrs = [
        Qt.WidgetAttribute.WA_TranslucentBackground,
        Qt.WidgetAttribute.WA_ShowWithoutActivating,
        Qt.WidgetAttribute.WA_NoSystemBackground,
    ]
    if click_through:
        attrs.append(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    for attr in attrs:
        widget.setAttribute(attr)
    widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    widget.setWindowTitle(title)


def _font(point_size: float, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    font = QFont()
    font.setPointSizeF(point_size)
    font.setWeight(weight)
    return font


def _paint_plate(p: QPainter, rect: QRectF, opacity: float = 1.0) -> None:
    """The dark translucent capsule behind the status, the live detail and mark labels."""
    radius = rect.height() / 2.0
    p.setPen(QPen(_with_alpha(HAIRLINE_COLOUR, HAIRLINE_ALPHA * opacity), 1.0))
    p.setBrush(_with_alpha(SURFACE_COLOUR, SURFACE_ALPHA * opacity))
    p.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)


def edge_glow(screen_w: int, screen_h: int, strip: Rect, colour: str, scale: float) -> QImage:
    """One edge strip of the frame: a thin line of light fading inwards, with softly rounded corners."""
    x, y, w, h = strip
    width, height = max(1, round(w * scale)), max(1, round(h * scale))
    depth_limit = float(max(1, min(BORDER_STRIP, screen_w // 2, screen_h // 2)))
    xs = x + (np.arange(width, dtype=np.float32) + 0.5) / scale
    ys = y + (np.arange(height, dtype=np.float32) + 0.5) / scale
    into_x = np.maximum(depth_limit - np.minimum(xs, screen_w - xs), 0)[None, :]
    into_y = np.maximum(depth_limit - np.minimum(ys, screen_h - ys), 0)[:, None]
    depth = np.clip(depth_limit - np.hypot(into_x, into_y), 0, depth_limit)
    alpha = 0.66 * np.exp(-depth / 2.2) + 0.26 * (1 - depth / depth_limit) ** 2
    alpha *= np.clip((depth_limit - depth) / 4.0, 0, 1)
    tone = QColor(colour)
    pixels = np.empty((height, width, 4), dtype=np.uint8)
    pixels[:, :] = (tone.red(), tone.green(), tone.blue(), 0)
    pixels[:, :, 3] = np.rint(np.clip(alpha, 0, 1) * 255)
    image = QImage(pixels.data, width, height, 4 * width, QImage.Format.Format_RGBA8888).copy()
    image.setDevicePixelRatio(scale)
    return image


def edge_strips(width: int, height: int, thickness: int) -> List[Rect]:
    """The four non-overlapping edge bands ``(x, y, w, h)``: top and bottom full width, sides between."""
    t = thickness
    return [
        (0, 0, width, t),
        (0, height - t, width, t),
        (0, t, t, height - 2 * t),
        (width - t, t, t, height - 2 * t),
    ]


class _BorderWindow(QWidget):
    """One click-through edge band of a screen's Autopilot frame."""

    def __init__(self, model: GuideModel, screen: Rect, strip: Rect) -> None:
        super().__init__(None, _window_flags(click_through=True))
        _configure_overlay_widget(self, click_through=True, title="Jarvis Autopilot border")
        self._model = model
        self._screen_w = screen[2]
        self._screen_h = screen[3]
        self._strip = strip
        self._glow: Optional[QImage] = None
        self._glow_key: Optional[Tuple[str, float]] = None
        self.setGeometry(screen[0] + strip[0], screen[1] + strip[1], strip[2], strip[3])

    def paintEvent(self, _event) -> None:
        strength = self._model.glow
        if strength <= 0.0:
            return
        key = (level_tones(self._model.level)[0], float(self.devicePixelRatioF()))
        if key != self._glow_key:
            self._glow = edge_glow(self._screen_w, self._screen_h, self._strip, *key)
            self._glow_key = key
        p = QPainter(self)
        p.setOpacity(strength)
        p.drawImage(QPointF(0, 0), self._glow)
        p.end()


def _format_level_text(level: str, brain: str) -> str:
    name = LEVEL_LABELS.get(level, LEVEL_LABELS[protocol.LEVEL_GUIDE])
    cleaned = brain.strip()
    return f"{name} · {cleaned}" if cleaned else name


def _brain_disclosure(brain: str) -> str:
    cleaned = brain.strip()
    return f"Your screen is sent to {cleaned} while this is on" if cleaned else ""


class _FadeLabel(QLabel):
    """One line of plain text that elides to its width and can crossfade to new words."""

    def __init__(self, parent: QWidget, font: QFont, colour: str) -> None:
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setFont(font)
        self._colour = colour
        self._previous = ""
        self._progress = 1.0
        self.elide_mode = Qt.TextElideMode.ElideRight
        self.align = Qt.AlignmentFlag.AlignCenter

    def set_words(self, text: str, fade: bool) -> None:
        if text == self.text():
            return
        self._previous = self.text()
        self._progress = 0.0 if fade and text else 1.0
        self.setText(text)
        self.update()

    def is_fading(self) -> bool:
        return self._progress < 1.0

    @property
    def appearance(self) -> float:
        """How far the first words have faded in; 1.0 once something was already there."""
        return 1.0 if self._previous else self._progress

    def advance(self, dt: float) -> None:
        if self.is_fading():
            self._progress = min(1.0, self._progress + max(0.0, dt) / CROSSFADE_S)
            self.update()

    def natural_width(self, text: Optional[str] = None) -> int:
        metrics = QFontMetricsF(self.font())
        return math.ceil(metrics.horizontalAdvance(self.text() if text is None else text)) + 2

    def shown_text(self, text: Optional[str] = None) -> str:
        metrics = QFontMetricsF(self.font())
        return metrics.elidedText(self.text() if text is None else text, self.elide_mode, float(self.width()))

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setFont(self.font())
        p.setPen(QColor(self._colour))
        if self.is_fading() and self._previous:
            p.setOpacity(1.0 - self._progress)
            p.drawText(self.rect(), self.align, self.shown_text(self._previous))
        p.setOpacity(self._progress)
        p.drawText(self.rect(), self.align, self.shown_text())
        p.end()


class _StopButton(QPushButton):
    """A round white button with a dark square."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setFixedSize(STOP_SIZE, STOP_SIZE)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(STOP_HOVER_COLOUR if self.underMouse() else STOP_BG_COLOUR))
        disc = QRectF(self.rect())
        if self.isDown():
            disc.adjust(1, 1, -1, -1)
        p.drawEllipse(disc)
        glyph = QRectF(0, 0, 10, 10)
        glyph.moveCenter(disc.center())
        p.setBrush(QColor(STOP_GLYPH_COLOUR))
        p.drawRoundedRect(glyph, 2.5, 2.5)
        p.end()


class _PillWindow(QWidget):
    """The status capsule: phase, level, who sees the screen and the Stop button.

    Its size depends on the level and the provider, never on the phase, so the Stop button holds still.
    """

    def __init__(self, on_stop, level: str, brain: str, phase_text: str) -> None:
        super().__init__(None, _window_flags(click_through=False))
        _configure_overlay_widget(self, click_through=False, title="Jarvis Autopilot status")

        self.phase_label = _FadeLabel(self, _font(FONT_POINT_SIZE, QFont.Weight.Medium), PHASE_TEXT_COLOUR)
        self.phase_label.setText(phase_text)
        self.level_label = _FadeLabel(self, _font(SECONDARY_POINT_SIZE), LEVEL_TEXT_COLOUR)
        self.phase_label.align = self.level_label.align = (
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.stop_button = _StopButton(self)
        self.stop_button.clicked.connect(on_stop)

        self._max_width = 16777215
        self.set_level_and_brain(level, brain)

    def set_level_and_brain(self, level: str, brain: str) -> None:
        name = LEVEL_LABELS.get(level, LEVEL_LABELS[protocol.LEVEL_GUIDE])
        self.level_label.setText(_format_level_text(level, brain))
        self.level_label.setProperty("level", level)
        note = _brain_disclosure(brain)
        self.setToolTip(note)
        self.setAccessibleDescription(note)
        self.level_label.setToolTip(note)
        self.level_label.setAccessibleDescription(note)
        self.stop_button.setAccessibleName(f"Stop {name}")
        self._arrange()

    def fit_within(self, max_width: int) -> None:
        self._max_width = max(1, int(max_width))
        self._arrange()

    def _arrange(self) -> None:
        # The column holds the longest phase, so a change of phase never resizes the capsule.
        column = max(
            self.level_label.natural_width(),
            *(self.phase_label.natural_width(words) for words in PHASE_LABELS.values()),
        )
        text_x = CAPSULE_PAD_LEFT + round(ORB_WIDGET_SIZE * 0.8) + CAPSULE_GAP
        chrome = text_x + CAPSULE_GAP + STOP_SIZE + CAPSULE_PAD_RIGHT
        column = max(1, min(column, self._max_width - chrome))
        phase_h = math.ceil(QFontMetricsF(self.phase_label.font()).height())
        level_h = math.ceil(QFontMetricsF(self.level_label.font()).height())
        width = column + chrome
        height = phase_h + level_h + 2 * CAPSULE_PAD_Y
        self.setFixedSize(width, height)
        self.phase_label.setGeometry(text_x, CAPSULE_PAD_Y, column, phase_h)
        self.level_label.setGeometry(text_x, CAPSULE_PAD_Y + phase_h, column, level_h)
        self.stop_button.move(width - CAPSULE_PAD_RIGHT - STOP_SIZE, (height - STOP_SIZE) // 2)
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_plate(p, QRectF(self.rect()))
        p.end()


class _PhaseLevel:
    """The orb's loudness: the shared voice, or a steady working rhythm while Jarvis acts."""

    def __init__(self) -> None:
        self.phase = "listening"
        self._voice = shared_voice_level()

    def current(self) -> Optional[float]:
        return None if self.phase == "acting" else self._voice.current()


class _StatusOrb(OrbWidget):
    """The Jarvis orb as an ornament: an error in it becomes a plain disc and goes no further."""

    _broken = False

    def tick(self, dt: float) -> None:
        if self._broken:
            return
        try:
            super().tick(dt)
        except Exception as exc:
            self._break(exc)

    def paintEvent(self, event) -> None:
        if not self._broken:
            try:
                super().paintEvent(event)
                return
            except Exception as exc:
                self._break(exc)
        tone, light = level_tones(protocol.LEVEL_GUIDE)
        centre = QRectF(self.rect()).center()
        radius = 0.4 * min(self.width(), self.height())
        fill = QRadialGradient(centre - QPointF(radius / 3, radius / 3), radius * 1.6)
        fill.setColorAt(0.0, QColor(light))
        fill.setColorAt(1.0, QColor(tone))
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fill)
        p.drawEllipse(centre, radius, radius)
        p.end()

    def _break(self, exc: Exception) -> None:
        self._broken = True
        self._timer.stop()
        debug_log(f"autopilot overlay: orb failed ({type(exc).__name__})", "desktop")


class _OrbWindow(QWidget):
    """Click-through window holding the orb and a soft halo in the level's tone."""

    def __init__(self, model: GuideModel, phase: str) -> None:
        super().__init__(None, _window_flags(click_through=True))
        _configure_overlay_widget(self, click_through=True, title="Jarvis Autopilot orb")
        self._model = model
        self._level = _PhaseLevel()
        self.setFixedSize(ORB_WINDOW_SIZE, ORB_WINDOW_SIZE)
        self.orb = _StatusOrb(self, audio_source=self._level, reduced_motion=not model.animations_enabled)
        inset = (ORB_WINDOW_SIZE - ORB_WIDGET_SIZE) // 2
        self.orb.setGeometry(inset, inset, ORB_WIDGET_SIZE, ORB_WIDGET_SIZE)
        self.orb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.orb.unsetCursor()
        self.set_phase(phase)

    def set_phase(self, phase: str) -> None:
        self._level.phase = phase
        self.orb.set_state_override(PHASE_ORB_STATES[phase])

    def paintEvent(self, _event) -> None:
        tone = level_tones(self._model.level)[0]
        strength = self._model.glow * (0.35 if self._level.phase == "paused" else 1.0)
        centre = QPointF(ORB_WINDOW_SIZE / 2.0, ORB_WINDOW_SIZE / 2.0)
        radius = ORB_WINDOW_SIZE / 2.0
        halo = QRadialGradient(centre, radius)
        for stop, alpha in ((0.0, 0.6), (0.62, 0.5), (0.8, 0.18), (1.0, 0.0)):
            halo.setColorAt(stop, _with_alpha(tone, alpha * strength))
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(centre, radius, radius)
        p.end()


class _CaptionWindow(QWidget):
    """Click-through line under the capsule for the live detail."""

    def __init__(self) -> None:
        super().__init__(None, _window_flags(click_through=True))
        _configure_overlay_widget(self, click_through=True, title="Jarvis Autopilot detail")
        self.label = _FadeLabel(self, _font(SECONDARY_POINT_SIZE + 1.0), PHASE_TEXT_COLOUR)

    def set_detail(self, text: str, newest_matters: bool, min_width: int, max_width: int, fade: bool) -> None:
        self.label.elide_mode = (
            Qt.TextElideMode.ElideLeft if newest_matters else Qt.TextElideMode.ElideRight
        )
        limit = max(1, min(CAPTION_MAX_WIDTH, max_width))
        width = min(limit, max(min_width, self.label.natural_width(text) + 2 * CAPTION_PAD_X))
        self.setFixedSize(width, CAPTION_HEIGHT)
        self.label.setGeometry(CAPTION_PAD_X, 0, max(1, width - 2 * CAPTION_PAD_X), CAPTION_HEIGHT)
        self.label.set_words(text, fade and not self.label.text())
        self.update()

    def advance(self, dt: float) -> None:
        if self.label.is_fading():
            self.label.advance(dt)
            self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_plate(p, QRectF(self.rect()), self.label.appearance)
        p.end()


def _label_font() -> QFont:
    return _font(FONT_POINT_SIZE, QFont.Weight.DemiBold)


def _measure_label(label: str, font: QFont) -> Tuple[int, int]:
    if not label:
        return (0, 0)
    metrics = QFontMetricsF(font)
    w = math.ceil(metrics.horizontalAdvance(label)) + 2 * LABEL_PAD_X
    h = math.ceil(metrics.height()) + 2 * LABEL_PAD_Y
    return (w, h)


class _MarkWindow(QWidget):
    """Click-through window drawing all Autopilot marks and labels for one screen."""

    def __init__(self, model: GuideModel, placed: Sequence[PlacedMark], bounds: Rect) -> None:
        super().__init__(None, _window_flags(click_through=True))
        _configure_overlay_widget(self, click_through=True, title="Jarvis Autopilot marks")
        self._model = model
        self.placed = list(placed)
        self._origin_x = bounds[0]
        self._origin_y = bounds[1]
        self._font = _label_font()
        self.setGeometry(bounds[0], bounds[1], bounds[2], bounds[3])

    def paintEvent(self, _event) -> None:
        strength = max(0.35, self._model.glow) if self._model.session is not None else 0.0
        if strength <= 0.0:
            return
        accent = level_tones(self._model.level)[1]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(-self._origin_x, -self._origin_y)

        halo_pen = QPen(_with_alpha(HALO_COLOUR, 0.72 * strength), MARK_STROKE + 3.0)
        halo_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        halo_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        main_pen = QPen(_with_alpha(accent, strength), float(MARK_STROKE))
        main_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        main_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        for mark in self.placed:
            if mark.shape in ("box", "circle"):
                # Keep the stroke strictly outside the target rect.
                inset = MARK_STROKE / 2.0
                r = QRectF(
                    mark.shape_rect[0] + inset,
                    mark.shape_rect[1] + inset,
                    max(1.0, mark.shape_rect[2] - MARK_STROKE),
                    max(1.0, mark.shape_rect[3] - MARK_STROKE),
                )
                p.setBrush(Qt.BrushStyle.NoBrush)
                for pen in (halo_pen, main_pen):
                    p.setPen(pen)
                    if mark.shape == "box":
                        p.drawRoundedRect(r, 8.0, 8.0)
                    else:
                        p.drawEllipse(r)
            elif mark.shape == "arrow" and mark.arrow_tail and mark.arrow_tip:
                self._paint_arrow(p, mark.arrow_tail, mark.arrow_tip, halo_pen, main_pen, accent, strength)

        # Label capsules sit on top of the shapes (adapted from OpenSky).
        p.setFont(self._font)
        for mark in self.placed:
            if not mark.label or mark.label_rect is None:
                continue
            lr = QRectF(*mark.label_rect)
            _paint_plate(p, lr)
            p.setPen(QColor(LABEL_TEXT_COLOUR))
            p.drawText(lr, Qt.AlignmentFlag.AlignCenter, mark.label)

        p.end()

    def _paint_arrow(
        self,
        p: QPainter,
        tail: Point,
        tip: Point,
        halo_pen: QPen,
        main_pen: QPen,
        accent: str,
        strength: float,
    ) -> None:
        # Vector and triangular arrowhead adapted from OpenSky's overlay.ts arrow().
        dx = tip[0] - tail[0]
        dy = tip[1] - tail[1]
        dist = math.hypot(dx, dy)
        if dist < 1.0:
            return
        ux, uy = dx / dist, dy / dist
        base_x = tip[0] - ux * ARROW_HEAD
        base_y = tip[1] - uy * ARROW_HEAD
        head_poly = QPolygonF([
            QPointF(tip[0], tip[1]),
            QPointF(base_x + uy * ARROW_HALF, base_y - ux * ARROW_HALF),
            QPointF(base_x - uy * ARROW_HALF, base_y + ux * ARROW_HALF),
        ])
        shaft_halo = QPen(halo_pen.color(), ARROW_STROKE + 3.0)
        shaft_halo.setCapStyle(Qt.PenCapStyle.RoundCap)
        shaft_pen = QPen(main_pen.color(), float(ARROW_STROKE))
        shaft_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(shaft_halo)
        p.drawLine(QPointF(*tail), QPointF(base_x, base_y))
        p.setPen(shaft_pen)
        p.drawLine(QPointF(*tail), QPointF(base_x, base_y))

        p.setPen(QPen(_with_alpha(HALO_COLOUR, 0.75 * strength), 2.0))
        p.setBrush(_with_alpha(accent, strength))
        p.drawPolygon(head_poly)


class _CursorWindow(QWidget):
    """One small click-through window drawing Jarvis's own cursor and action cues."""

    def __init__(self, guide_model: GuideModel, cursor_model: CursorModel) -> None:
        super().__init__(None, _window_flags(click_through=True))
        _configure_overlay_widget(self, click_through=True, title="Jarvis Autopilot cursor")
        self._guide_model = guide_model
        self._cursor_model = cursor_model
        self.resize(CURSOR_WINDOW_SIZE, CURSOR_WINDOW_SIZE)

    def place_at_hotspot(self, x: float, y: float) -> None:
        self.move(round(x) - CURSOR_HOTSPOT_X, round(y) - CURSOR_HOTSPOT_Y)

    def paintEvent(self, _event) -> None:
        alpha = self._cursor_model.opacity
        if not self._cursor_model.visible or alpha <= 0.0:
            return
        accent = QColor(level_tones(self._guide_model.level)[0])
        halo = QColor(HALO_COLOUR)
        hx = float(CURSOR_HOTSPOT_X)
        hy = float(CURSOR_HOTSPOT_Y)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        centre = QPointF(hx + 9.0, hy + 9.0)
        glow = QRadialGradient(centre, 24.0)
        glow.setColorAt(0.0, _with_alpha(accent, 0.75 * alpha))
        glow.setColorAt(0.5, _with_alpha(accent, 0.35 * alpha))
        glow.setColorAt(1.0, _with_alpha(accent, 0.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(centre, 24.0, 24.0)

        if self._cursor_model.rippling:
            progress = self._cursor_model.ripple_progress
            radius = 5.0 + 24.0 * (1.0 - (1.0 - progress) ** 2)
            ring_alpha = alpha * (1.0 - progress) * 0.85
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(_with_alpha(halo, ring_alpha * 0.3), 4.0))
            p.drawEllipse(QPointF(hx, hy), radius, radius)
            p.setPen(QPen(_with_alpha(accent, ring_alpha), 2.5))
            p.drawEllipse(QPointF(hx, hy), radius, radius)

        if self._cursor_model.action == "type":
            self._paint_caret(p, hx + 27.0, hy + 12.0, halo, accent, alpha)
        elif self._cursor_model.action == "scroll":
            self._paint_scroll_chevrons(p, hx + 28.0, hy + 12.0, halo, accent, alpha)

        # A small rounded triangle: the wide white stroke makes the outline, the dark one rounds the fill.
        triangle = QPainterPath(QPointF(hx + 3.2, hy + 3.2))
        triangle.lineTo(QPointF(hx + 20.0, hy + 9.6))
        triangle.lineTo(QPointF(hx + 9.6, hy + 20.0))
        triangle.closeSubpath()
        for colour, width in ((ORB_PALETTE["white"], 7.0), (STOP_GLYPH_COLOUR, 3.0)):
            pen = QPen(_with_alpha(colour, alpha), width)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(_with_alpha(colour, alpha))
            p.drawPath(triangle)
        p.end()

    def _paint_caret(
        self,
        p: QPainter,
        cx: float,
        cy: float,
        halo: QColor,
        accent: QColor,
        alpha: float,
    ) -> None:
        top, bottom = cy - 7.0, cy + 7.0
        for colour, width in ((_with_alpha(halo, 0.85 * alpha), 4.0), (_with_alpha(accent, alpha), 2.0)):
            pen = QPen(colour, width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(cx, top), QPointF(cx, bottom))
            p.drawLine(QPointF(cx - 3.0, top), QPointF(cx + 3.0, top))
            p.drawLine(QPointF(cx - 3.0, bottom), QPointF(cx + 3.0, bottom))

    def _paint_scroll_chevrons(
        self,
        p: QPainter,
        cx: float,
        cy: float,
        halo: QColor,
        accent: QColor,
        alpha: float,
    ) -> None:
        up = QPolygonF([QPointF(cx - 4.5, cy - 3.0), QPointF(cx, cy - 8.0), QPointF(cx + 4.5, cy - 3.0)])
        down = QPolygonF([QPointF(cx - 4.5, cy + 3.0), QPointF(cx, cy + 8.0), QPointF(cx + 4.5, cy + 3.0)])
        for colour, width in ((_with_alpha(halo, 0.85 * alpha), 4.2), (_with_alpha(accent, alpha), 2.2)):
            pen = QPen(colour, width)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolyline(up)
            p.drawPolyline(down)


# ----------------------------------------------------------------- controller


class AutopilotOverlay(QObject):
    """Shows the Autopilot frame, orb, status capsule, pointer marks and cursor."""

    request = pyqtSignal(dict)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._session: Optional[int] = None
        self._level: str = protocol.LEVEL_GUIDE
        self._brain: str = ""
        self._phase: str = "listening"
        self._detail: str = ""
        self._model = GuideModel(animations_enabled=True)
        self._cursor_model = CursorModel(animations_enabled=True)
        self._border_windows: List[_BorderWindow] = []
        self._mark_windows: List[_MarkWindow] = []
        self._cursor_window: Optional[_CursorWindow] = None
        self._pill: Optional[_PillWindow] = None
        self._orb_window: Optional[_OrbWindow] = None
        self._caption_window: Optional[_CaptionWindow] = None
        self._pill_level_label: Optional[QLabel] = None
        self._pill_phase_label: Optional[QLabel] = None
        self._pill_detail_label: Optional[QLabel] = None
        self._rest: List[Tuple[QWidget, QPoint]] = []
        self._orb_presence = 0.0
        self._leaving: List[QWidget] = []
        self._leaving_from: List[Tuple[QWidget, QPoint, float, bool]] = []
        self._leave_progress = 0.0
        self._primary_available: Optional[Rect] = None
        self._awaiting_expose = False
        self._stop_emitted = False
        self._capture_exclusion_warned = False
        self._cursor_failure_warned = False
        self._rebuilding = False
        self._screen_signals_connected = False
        self._watched_screens: List[object] = []
        self._last_frame = _time.monotonic()
        self._last_cursor_frame = _time.monotonic()
        self._last_leave_frame = _time.monotonic()

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(FRAME_INTERVAL_MS)
        self._frame_timer.timeout.connect(self._on_frame)

        self._leave_timer = QTimer(self)
        self._leave_timer.setInterval(FRAME_INTERVAL_MS)
        self._leave_timer.timeout.connect(self._on_leave_frame)

        self._cursor_timer = QTimer(self)
        self._cursor_timer.setInterval(FRAME_INTERVAL_MS)
        self._cursor_timer.timeout.connect(self._on_cursor_frame)

        self._cursor_idle_timer = QTimer(self)
        self._cursor_idle_timer.setSingleShot(True)
        self._cursor_idle_timer.setInterval(int(CURSOR_IDLE_S * 1000))
        self._cursor_idle_timer.timeout.connect(self._on_cursor_idle)

        self._expose_timer = QTimer(self)
        self._expose_timer.setSingleShot(True)
        self._expose_timer.setInterval(EXPOSE_TIMEOUT_MS)
        self._expose_timer.timeout.connect(self._on_expose_timeout)

        # A session must never go on without its frame. Two misses in a row, so a rebuild in progress is not one.
        self._missed = 0
        self._watch_timer = QTimer(self)
        self._watch_timer.setInterval(WATCH_INTERVAL_MS)
        self._watch_timer.timeout.connect(self._check_still_shown)

        orb_colour().changed.connect(self._repaint)

    # -- public API ---------------------------------------------------------

    def handle(self, event: dict) -> None:
        """Process one protocol event on the GUI thread."""
        checked = protocol.valid_event(event)
        if checked is None:
            return
        kind = checked["type"]
        session = checked["session"]

        if kind == "open":
            self._open(session, checked["level"], checked["brain"])
            return
        if self._session is None or session != self._session:
            return
        if kind == "close":
            debug_log(f"autopilot overlay: closing session {session}", "desktop")
            self._ease_out()
        elif kind == "level":
            self._set_level(checked["level"])
        elif kind == "phase":
            self._set_phase(checked["phase"], checked.get("detail", ""))
        elif kind == "marks":
            self._set_marks(checked["marks"])
        elif kind == "cursor":
            self._set_cursor(checked["x"], checked["y"], checked["action"])

    def session(self) -> Optional[int]:
        """The currently open session ID, or ``None``."""
        return self._session

    def shutdown(self) -> None:
        """Close every window at once without emitting any request; safe to call twice."""
        self._teardown()

    # -- internals ----------------------------------------------------------

    def eventFilter(self, obj, event) -> bool:
        if self._awaiting_expose and event is not None and event.type() == QEvent.Type.Expose:
            self._check_exposed()
        return False

    def _open(self, session: int, level: str, brain: str) -> None:
        self._teardown()
        self._session = session
        self._level = level
        self._brain = brain.strip()
        self._phase = "listening"
        self._detail = ""
        self._stop_emitted = False
        self._cursor_failure_warned = False
        animations = _animations_enabled()
        self._model = GuideModel(animations_enabled=animations)
        self._model.open(session, self._phase, level=self._level)
        self._cursor_model = CursorModel(animations_enabled=animations)
        try:
            self._build_frame_and_pill()
            self._connect_screen_signals()
            self._awaiting_expose = True
            self._expose_timer.start()
            self._start_animation_if_needed()
            debug_log(
                f"autopilot overlay: opened session {session} level={self._level} "
                f"({len(self._border_windows)} border windows)",
                "desktop",
            )
            self._check_exposed()
        except Exception as exc:
            self._fail(session, f"open failed ({type(exc).__name__})")

    def _build_frame_and_pill(self) -> None:
        screens = _current_screens()
        if not screens:
            raise RuntimeError("no screens")

        primary = next((s for s in screens if s.primary), screens[0])
        self._primary_available = primary.available

        for screen in screens:
            sx, sy, sw, sh = screen.logical
            thickness = min(BORDER_STRIP, sw // 2, sh // 2)
            for strip in edge_strips(sw, sh, thickness):
                if strip[2] <= 0 or strip[3] <= 0:
                    continue
                win = _BorderWindow(self._model, screen.logical, strip)
                self._prepare_window(win, click_through=True)
                self._border_windows.append(win)

        if not self._border_windows:
            raise RuntimeError("no border windows")

        pill = _PillWindow(self._on_stop_clicked, self._level, self._brain, PHASE_LABELS[self._phase])
        self._pill = pill
        self._pill_level_label = pill.level_label
        self._pill_phase_label = pill.phase_label
        self._prepare_window(pill, click_through=False)

        # The orb and the live detail are decoration: a session goes on without them.
        self._orb_window = self._optional("orb", lambda: _OrbWindow(self._model, self._phase))
        self._caption_window = self._optional("live detail", _CaptionWindow)
        self._pill_detail_label = None if self._caption_window is None else self._caption_window.label

        self._orb_presence = 0.0
        self._place_pill()
        for win in self._border_windows:
            win.show()
        pill.show()
        self._apply_detail()

    def _show_orb(self) -> None:
        """Put the orb over the capsule, only once the session is on screen.

        Starting the GPU for the first orb takes about a second, which must delay neither the frame nor ``shown``.
        """
        if self._orb_window is None or self._orb_window.isVisible():
            return
        if not self._model.animations_enabled:
            self._orb_presence = 1.0
        self._apply_entrance()
        self._orb_window.show()

    def _optional(self, what: str, build: Callable[[], QWidget]):
        try:
            win = build()
            self._prepare_window(win, click_through=True, watch_expose=False)
            return win
        except Exception as exc:
            debug_log(f"autopilot overlay: {what} unavailable ({type(exc).__name__})", "desktop")
            return None

    def _prepare_window(self, widget: QWidget, click_through: bool, watch_expose: bool = True) -> None:
        hwnd = int(widget.winId())
        excluded = _apply_win32_styles(hwnd, click_through=click_through)
        if not excluded and not self._capture_exclusion_warned:
            self._capture_exclusion_warned = True
            debug_log("autopilot overlay: capture exclusion refused by Windows; showing anyway", "desktop")
        if watch_expose:
            handle = widget.windowHandle()
            if handle is not None:
                handle.installEventFilter(self)

    def _place_pill(self) -> None:
        """Work out where the capsule, the orb and the live detail rest, then put them there."""
        if self._pill is None or self._primary_available is None:
            return
        available = self._primary_available
        max_w = max(1, available[2])
        self._pill.fit_within(max_w)
        x, y, w, h = pill_rect(available, (min(self._pill.width(), max_w), self._pill.height()))
        centre = x + w / 2.0
        self._rest = [(self._pill, QPoint(x, y))]
        if self._orb_window is not None:
            orb_x = x + CAPSULE_PAD_LEFT + ORB_WIDGET_SIZE * 0.4 - ORB_WINDOW_SIZE / 2.0
            orb_y = y + (h - ORB_WINDOW_SIZE) / 2.0
            self._rest.append((self._orb_window, QPoint(round(orb_x), round(orb_y))))
        if self._caption_window is not None:
            cx, cy, _w, _h = _clamp_rect(
                (round(centre - self._caption_window.width() / 2.0), y + h + CAPTION_GAP,
                 self._caption_window.width(), self._caption_window.height()),
                available,
            )
            self._rest.append((self._caption_window, QPoint(cx, cy)))
        self._apply_entrance()

    def _apply_entrance(self) -> None:
        """Fade the top-centre windows in while they drop into place; the orb has its own, later, entrance."""
        for win, rest in self._rest:
            presence = self._orb_presence if win is self._orb_window else self._model.presence
            eased = 1.0 - (1.0 - presence) ** 3
            win.move(rest.x(), rest.y() - round((1.0 - eased) * ENTRANCE_SHIFT))
            win.setWindowOpacity(max(MIN_OPACITY, eased))

    def _apply_detail(self) -> None:
        caption = self._caption_window
        if caption is None or self._pill is None or self._primary_available is None:
            return
        if not self._detail:
            caption.label.set_words("", False)
            caption.hide()
            return
        caption.set_detail(
            self._detail,
            newest_matters=self._phase == "listening",
            min_width=self._pill.width(),
            max_width=self._primary_available[2],
            fade=self._model.animations_enabled,
        )
        self._place_pill()
        if not caption.isVisible():
            caption.show()

    def _all_exposed(self) -> bool:
        windows: List[QWidget] = list(self._border_windows)
        if self._pill is not None:
            windows.append(self._pill)
        if not windows:
            return False
        for win in windows:
            if not win.isVisible():
                return False
            handle = win.windowHandle()
            if handle is None or not handle.isExposed():
                return False
        return True

    def _check_exposed(self) -> None:
        if not self._awaiting_expose or self._session is None:
            return
        if self._all_exposed():
            self._awaiting_expose = False
            self._expose_timer.stop()
            self._missed = 0
            self._watch_timer.start()
            session = self._session
            debug_log(f"autopilot overlay: session {session} shown", "desktop")
            self.request.emit({"type": "shown", "session": session})
            if not self._model.animations_enabled:
                self._show_orb()

    def _on_expose_timeout(self) -> None:
        if not self._awaiting_expose or self._session is None:
            return
        self._fail(self._session, "expose timeout")

    def _check_still_shown(self) -> None:
        if self._session is None or self._awaiting_expose:
            return
        self._missed = 0 if self._all_exposed() else self._missed + 1
        if self._missed >= 2:
            self._fail(self._session, "no longer on screen")

    def _repaint(self) -> None:
        for win in [*self._border_windows, *self._mark_windows, self._orb_window, self._cursor_window]:
            if win is not None:
                win.update()

    def _set_level(self, level: str) -> None:
        if level == self._level:
            return
        self._level = level
        self._model.level = level
        if self._pill is not None:
            self._pill.set_level_and_brain(level, self._brain)
            self._place_pill()
            self._apply_detail()
        self._repaint()
        debug_log(f"autopilot overlay: level {level}", "desktop")

    def _set_phase(self, phase: str, detail: str = "") -> None:
        self._phase = phase
        self._detail = detail
        self._model.phase = phase
        if self._pill is not None:
            self._pill.phase_label.set_words(PHASE_LABELS[phase], self._model.animations_enabled)
        if self._orb_window is not None:
            self._orb_window.set_phase(phase)
            self._orb_window.update()
        self._apply_detail()
        debug_log(f"autopilot overlay: phase {phase}", "desktop")

    def _set_cursor(self, x: int, y: int, action: str) -> None:
        try:
            screens = _current_screens()
            converted = physical_point_to_logical(x, y, screens)
            if converted is None:
                return
            _screen, (lx, ly) = converted
            if self._cursor_window is None:
                win = _CursorWindow(self._model, self._cursor_model)
                self._prepare_window(win, click_through=True, watch_expose=False)
                self._cursor_window = win
            self._cursor_model.move_to(lx, ly, action)
            self._cursor_window.place_at_hotspot(self._cursor_model.x, self._cursor_model.y)
            if not self._cursor_window.isVisible():
                self._cursor_window.show()
            self._cursor_window.update()
            self._cursor_idle_timer.start()
            self._start_cursor_timer_if_needed()
        except Exception as exc:
            self._clear_cursor()
            if not self._cursor_failure_warned:
                self._cursor_failure_warned = True
                debug_log(f"autopilot overlay: cursor failed ({type(exc).__name__})", "desktop")

    def _start_cursor_timer_if_needed(self) -> None:
        if self._cursor_model.needs_frame_timer:
            if not self._cursor_timer.isActive():
                self._last_cursor_frame = _time.monotonic()
                self._cursor_timer.start()
        else:
            self._cursor_timer.stop()

    def _on_cursor_frame(self) -> None:
        if not self._cursor_model.needs_frame_timer:
            self._cursor_timer.stop()
            return
        now = _time.monotonic()
        dt, self._last_cursor_frame = now - self._last_cursor_frame, now
        self._cursor_model.step(dt)
        if not self._cursor_model.visible:
            self._cursor_timer.stop()
            if self._cursor_window is not None:
                self._cursor_window.hide()
            return
        if self._cursor_window is not None:
            self._cursor_window.place_at_hotspot(self._cursor_model.x, self._cursor_model.y)
            self._cursor_window.update()
        if not self._cursor_model.needs_frame_timer:
            self._cursor_timer.stop()

    def _on_cursor_idle(self) -> None:
        if not self._cursor_model.visible:
            return
        self._cursor_model.begin_fade()
        if not self._cursor_model.visible:
            self._cursor_timer.stop()
            if self._cursor_window is not None:
                self._cursor_window.hide()
            return
        self._start_cursor_timer_if_needed()

    def _set_marks(self, raw_marks: Sequence[dict]) -> None:
        self._clear_marks()
        if not raw_marks:
            debug_log("autopilot overlay: marks cleared", "desktop")
            return
        try:
            screens = _current_screens()
            if not screens:
                raise RuntimeError("no screens")
            font = _label_font()
            grouped: Dict[ScreenInfo, List[Tuple[str, Rect, str, Tuple[int, int]]]] = {}
            for mark in raw_marks:
                phys = tuple(mark["rect"])
                converted = physical_to_logical(phys, screens)
                if converted is None:
                    continue
                screen, logical = converted
                label = mark["label"]
                grouped.setdefault(screen, []).append(
                    (mark["shape"], logical, label, _measure_label(label, font))
                )

            for screen, items in grouped.items():
                placed = layout_marks(items, screen.logical)
                bounds = marks_window_rect(placed, screen.logical)
                if bounds is None:
                    continue
                win = _MarkWindow(self._model, placed, bounds)
                self._prepare_window(win, click_through=True)
                self._mark_windows.append(win)
                win.show()

            debug_log(f"autopilot overlay: showing {len(raw_marks)} mark(s)", "desktop")
        except Exception as exc:
            if self._session is not None:
                self._fail(self._session, f"marks failed ({type(exc).__name__})")

    def _on_stop_clicked(self) -> None:
        if self._session is None or self._stop_emitted:
            return
        self._stop_emitted = True
        debug_log(f"autopilot overlay: stop requested for session {self._session}", "desktop")
        self._teardown()
        self.request.emit({"type": "stop"})

    def _on_screen_changed(self, *_args) -> None:
        if self._session is None or self._rebuilding:
            return
        session = self._session
        self._rebuilding = True
        try:
            debug_log("autopilot overlay: screen layout changed, rebuilding", "desktop")
            self._clear_marks()
            self._clear_cursor()
            self._destroy_frame_and_pill()
            self._disconnect_screen_signals()
            self._build_frame_and_pill()
            self._connect_screen_signals()
            if not self._awaiting_expose:
                self._orb_presence = 1.0
                self._show_orb()
        except Exception as exc:
            self._fail(session, f"screen rebuild failed ({type(exc).__name__})")
        finally:
            self._rebuilding = False

    def _connect_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is None:
            return
        if not self._screen_signals_connected:
            app.screenAdded.connect(self._on_screen_changed)
            app.screenRemoved.connect(self._on_screen_changed)
            self._screen_signals_connected = True
        self._watched_screens = list(QGuiApplication.screens())
        for screen in self._watched_screens:
            screen.geometryChanged.connect(self._on_screen_changed)
            screen.availableGeometryChanged.connect(self._on_screen_changed)
            screen.logicalDotsPerInchChanged.connect(self._on_screen_changed)

    def _disconnect_screen_signals(self) -> None:
        app = QGuiApplication.instance()
        if app is not None and self._screen_signals_connected:
            try:
                app.screenAdded.disconnect(self._on_screen_changed)
                app.screenRemoved.disconnect(self._on_screen_changed)
            except TypeError:
                pass
            self._screen_signals_connected = False
        for screen in self._watched_screens:
            for sig in (
                screen.geometryChanged,
                screen.availableGeometryChanged,
                screen.logicalDotsPerInchChanged,
            ):
                try:
                    sig.disconnect(self._on_screen_changed)
                except (TypeError, RuntimeError):
                    pass
        self._watched_screens = []

    def _start_animation_if_needed(self) -> None:
        if self._model.needs_animation:
            self._last_frame = _time.monotonic()
            self._frame_timer.start()
        else:
            self._frame_timer.stop()

    def _on_frame(self) -> None:
        if not self._model.needs_animation:
            self._frame_timer.stop()
            return
        now = _time.monotonic()
        dt, self._last_frame = now - self._last_frame, now
        settling = self._model.presence < 1.0
        self._model.step(dt)
        if self._orb_window is not None and self._orb_window.isVisible() and self._orb_presence < 1.0:
            self._orb_presence = min(1.0, self._orb_presence + min(max(dt, 0.0), _MAX_DT) / FADE_S)
            settling = True
        if settling:
            self._apply_entrance()
        elif not self._awaiting_expose:
            self._show_orb()
        if self._pill is not None:
            self._pill.phase_label.advance(dt)
        if self._caption_window is not None:
            self._caption_window.advance(dt)
        for win in [*self._border_windows, *self._mark_windows, self._orb_window]:
            if win is not None:
                win.update()

    def _fail(self, session: int, reason: str) -> None:
        debug_log(f"autopilot overlay: {reason}", "desktop")
        self._teardown()
        self.request.emit({"type": "failed", "session": session})

    def _clear_marks(self) -> None:
        self._destroy_windows(self._mark_windows)
        self._mark_windows = []

    def _clear_cursor(self) -> None:
        self._cursor_timer.stop()
        self._cursor_idle_timer.stop()
        self._cursor_model.reset()
        if self._cursor_window is not None:
            self._destroy_windows([self._cursor_window])
            self._cursor_window = None

    def _destroy_windows(self, windows: Sequence[QWidget]) -> None:
        for win in windows:
            handle = win.windowHandle()
            if handle is not None:
                handle.removeEventFilter(self)
            win.hide()
            win.close()
            win.deleteLater()

    def _top_windows(self) -> List[QWidget]:
        return [w for w in (self._pill, self._orb_window, self._caption_window) if w is not None]

    def _forget_frame_and_pill(self) -> None:
        self._border_windows = []
        self._pill = self._orb_window = self._caption_window = None
        self._pill_level_label = self._pill_phase_label = self._pill_detail_label = None
        self._rest = []

    def _destroy_frame_and_pill(self) -> None:
        self._destroy_windows([*self._border_windows, *self._top_windows()])
        self._forget_frame_and_pill()

    def _end_session(self) -> None:
        self._awaiting_expose = False
        self._expose_timer.stop()
        self._frame_timer.stop()
        self._watch_timer.stop()
        self._disconnect_screen_signals()
        self._primary_available = None
        self._session = None
        self._level = protocol.LEVEL_GUIDE
        self._brain = ""
        self._detail = ""

    def _ease_out(self) -> None:
        """End the session now and let its windows fade away, keeping the look they had."""
        if not self._model.animations_enabled:
            self._teardown()
            return
        self._cursor_timer.stop()
        self._cursor_idle_timer.stop()
        top = self._top_windows()
        windows = [
            win for win in [*self._border_windows, *self._mark_windows, *top, self._cursor_window]
            if win is not None and win.isVisible()
        ]
        if self._pill is not None:
            self._pill.stop_button.setEnabled(False)
        hidden = [win for win in [*top, self._cursor_window] if win is not None and win not in windows]
        self._destroy_windows(hidden)
        self._leaving = windows
        self._leaving_from = [(win, win.pos(), win.windowOpacity(), win in top) for win in windows]
        self._forget_frame_and_pill()
        self._mark_windows = []
        self._cursor_window = None
        self._end_session()
        # The fading windows keep their models, so these start afresh.
        self._model = GuideModel(animations_enabled=True)
        self._cursor_model = CursorModel(animations_enabled=True)
        self._leave_progress = 0.0
        self._last_leave_frame = _time.monotonic()
        self._leave_timer.start()

    def _on_leave_frame(self) -> None:
        now = _time.monotonic()
        dt, self._last_leave_frame = now - self._last_leave_frame, now
        self._leave_progress = min(1.0, self._leave_progress + min(max(dt, 0.0), _MAX_DT) / FADE_S)
        for win, start, opacity, lifts in self._leaving_from:
            win.setWindowOpacity(opacity * (1.0 - self._leave_progress))
            if lifts:
                win.move(start.x(), start.y() - round(self._leave_progress * ENTRANCE_SHIFT))
        if self._leave_progress >= 1.0:
            self._finish_leaving()

    def _finish_leaving(self) -> None:
        self._leave_timer.stop()
        windows, self._leaving, self._leaving_from = self._leaving, [], []
        self._destroy_windows(windows)

    def _teardown(self) -> None:
        self._finish_leaving()
        self._clear_marks()
        self._clear_cursor()
        self._destroy_frame_and_pill()
        self._end_session()
        self._model.close()


# ---------------------------------------------------------------- manual demo


def _parse_demo_args(argv: Optional[Sequence[str]] = None):
    import argparse

    parser = argparse.ArgumentParser(description="Autopilot overlay standalone demo.")
    parser.add_argument("--control", action="store_true", help="Show the Control look with a moving cursor.")
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Open a Guide or Control session demo on the primary screen, then close."""
    import signal

    from PyQt6.QtWidgets import QApplication

    args = _parse_demo_args(argv)
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    overlay = AutopilotOverlay()

    def on_request(req: dict) -> None:
        kind = req.get("type")
        if kind == "shown":
            print("   ✅ Overlay shown", flush=True)
        elif kind == "failed":
            print("   ❌ Overlay failed to show", flush=True)
            app.quit()
        elif kind == "stop":
            print("   🛑 Stop clicked", flush=True)
            app.quit()

    overlay.request.connect(on_request)
    screens = _current_screens()
    primary = next((s for s in screens if s.primary), screens[0])
    pl, pt, pr, pb = primary.physical
    pw, ph = pr - pl, pb - pt
    marks = [
        {
            "shape": "circle",
            "rect": [pl + pw // 5, pt + ph // 3, pl + pw // 5 + 160, pt + ph // 3 + 64],
            "label": "Circle mark",
        },
        {
            "shape": "box",
            "rect": [pl + pw // 2 - 90, pt + ph // 3, pl + pw // 2 + 90, pt + ph // 3 + 64],
            "label": "Box mark",
        },
        {
            "shape": "arrow",
            "rect": [pl + (pw * 3) // 4, pt + ph // 2, pl + (pw * 3) // 4 + 140, pt + ph // 2 + 64],
            "label": "Arrow mark",
        },
    ]

    if args.control:
        print("🧭 Autopilot Control overlay demo", flush=True)
        print("   ⌨️ Press Stop or Ctrl+C to quit", flush=True)
        overlay.handle({"type": "open", "session": 1, "level": protocol.LEVEL_CONTROL, "brain": "Codex"})
        cx1, cy1 = pl + pw // 4, pt + ph // 3
        cx2, cy2 = pl + pw // 2, pt + ph // 2
        cx3, cy3 = pl + (pw * 3) // 4, pt + ph // 2 + 40
        QTimer.singleShot(150, lambda: overlay.handle(
            {"type": "phase", "session": 1, "phase": "listening", "detail": "open the settings and turn on"}))
        QTimer.singleShot(300, lambda: overlay.handle({"type": "phase", "session": 1, "phase": "acting"}))
        QTimer.singleShot(350, lambda: overlay.handle({"type": "cursor", "session": 1, "x": cx1, "y": cy1, "action": "move"}))
        QTimer.singleShot(900, lambda: overlay.handle({"type": "cursor", "session": 1, "x": cx2, "y": cy2, "action": "click"}))
        QTimer.singleShot(1600, lambda: overlay.handle({"type": "cursor", "session": 1, "x": cx2 + 40, "y": cy2, "action": "type"}))
        QTimer.singleShot(2300, lambda: overlay.handle({"type": "phase", "session": 1, "phase": "paused"}))
        QTimer.singleShot(2400, lambda: overlay.handle({"type": "cursor", "session": 1, "x": cx3, "y": cy3, "action": "scroll"}))
        QTimer.singleShot(3200, lambda: overlay.handle({"type": "phase", "session": 1, "phase": "asking"}))
        QTimer.singleShot(5200, lambda: (overlay.handle({"type": "close", "session": 1}), app.quit()))
    else:
        print("🧭 Autopilot Guide overlay demo", flush=True)
        print("   ⌨️ Press Stop or Ctrl+C to quit", flush=True)
        overlay.handle({"type": "open", "session": 1, "level": protocol.LEVEL_GUIDE})
        QTimer.singleShot(200, lambda: overlay.handle(
            {"type": "phase", "session": 1, "phase": "listening", "detail": "show me where to change the volume"}))
        QTimer.singleShot(1200, lambda: overlay.handle({"type": "phase", "session": 1, "phase": "showing"}))
        QTimer.singleShot(600, lambda: overlay.handle({"type": "marks", "session": 1, "marks": marks}))
        QTimer.singleShot(4500, lambda: (overlay.handle({"type": "close", "session": 1}), app.quit()))
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    try:
        app.exec()
    finally:
        overlay.shutdown()
        print("🧭 Demo finished", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
