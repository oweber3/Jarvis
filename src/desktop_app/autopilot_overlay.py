"""
Autopilot overlay for Guide and Control sessions: screen-edge border, status pill,
pointer marks and Jarvis's own cursor.

Portions adapted from OpenSky (https://github.com/Abhishek764/opensky),
Copyright (c) 2026 Abhishek and OpenSky contributors, MIT licence; see
THIRD_PARTY_NOTICES.md.

Layers (see ``autopilot_overlay.spec.md``):

- Pure geometry and state: ``ScreenInfo``, ``match_screens``, ``physical_to_logical``,
  ``physical_point_to_logical``, ``pill_rect``, ``mark_shape_rect``, ``arrow_geometry``,
  ``layout_marks``, ``marks_window_rect``, ``contrast_ratio``, ``GuideModel``, ``CursorModel``.
- Qt windows: ``_BorderWindow`` (four click-through edge strips per screen),
  ``_PillWindow`` (top-centre status pill with clickable Stop button that never
  takes focus), ``_MarkWindow`` (click-through shapes and readable labels per screen),
  ``_CursorWindow`` (one small click-through cursor window that glides, ripples,
  shows type/scroll indicators and fades out).
- ``AutopilotOverlay``: public Qt controller speaking ``jarvis.autopilot.protocol``.

``python -m desktop_app.autopilot_overlay`` runs a short standalone demo on the
primary screen; ``--control`` runs the Control demo with a moving cursor.
"""

from __future__ import annotations

import math
import sys
import time as _time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from PyQt6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPen,
    QPolygonF,
)
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QWidget

from desktop_app.orb_widget import _clamp01, _with_alpha
from desktop_app.themes import AUTOPILOT_PILL_STYLESHEET, HUD_COLORS, ORB_PALETTE, PALETTES, set_state
from desktop_app.wake_overlay import edge_strips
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

# Amber/gold palette keeps Guide clearly distinct from the wake effect's cyan/blue/indigo.
BORDER_COLOUR = ORB_PALETTE["amber"]
BORDER_ACCENT = ORB_PALETTE["amber_light"]
SURFACE_COLOUR = HUD_COLORS["bg_secondary"]
TEXT_COLOUR = ORB_PALETTE["white"]
LEVEL_TEXT_COLOUR = ORB_PALETTE["amber_light"]
PHASE_TEXT_COLOUR = HUD_COLORS["text_primary"]
STOP_BG_COLOUR = PALETTES["light"]["error"]
STOP_HOVER_COLOUR = PALETTES["light"]["error_light"]
STOP_TEXT_COLOUR = ORB_PALETTE["white"]
LABEL_BG_COLOUR = HUD_COLORS["bg_secondary"]
LABEL_TEXT_COLOUR = ORB_PALETTE["white"]
LABEL_BORDER_COLOUR = ORB_PALETTE["amber_light"]
HALO_COLOUR = ORB_PALETTE["backdrop"]

# Warm coral-red palette keeps Control distinct from Guide's amber and the wake effect.
CONTROL_BORDER_COLOUR = ORB_PALETTE["red"]
CONTROL_BORDER_ACCENT = ORB_PALETTE["red_light"]
CONTROL_LEVEL_TEXT_COLOUR = ORB_PALETTE["red_light"]
CONTROL_LABEL_BORDER_COLOUR = ORB_PALETTE["red_light"]


@dataclass(frozen=True)
class _LevelPalette:
    border: str
    accent: str
    level_text: str
    label_border: str


LEVEL_COLOURS = {
    protocol.LEVEL_GUIDE: _LevelPalette(
        border=BORDER_COLOUR,
        accent=BORDER_ACCENT,
        level_text=LEVEL_TEXT_COLOUR,
        label_border=LABEL_BORDER_COLOUR,
    ),
    protocol.LEVEL_CONTROL: _LevelPalette(
        border=CONTROL_BORDER_COLOUR,
        accent=CONTROL_BORDER_ACCENT,
        level_text=CONTROL_LEVEL_TEXT_COLOUR,
        label_border=CONTROL_LABEL_BORDER_COLOUR,
    ),
}

BORDER_CORE = 4            # crisp frame thickness along each screen edge (logical px)
BORDER_STRIP = 24          # total edge window depth including soft inward glow (logical px)
PILL_TOP_MARGIN = 10       # gap below the top of the primary screen's available geometry
FONT_POINT_SIZE = 12.0     # minimum user-facing text size in points
STOP_MIN_HEIGHT = 30       # logical px (>= 28)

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


class _BorderWindow(QWidget):
    """One click-through edge band of a screen's Autopilot border."""

    def __init__(self, model: GuideModel, screen: Rect, strip: Rect) -> None:
        super().__init__(None, _window_flags(click_through=True))
        _configure_overlay_widget(self, click_through=True, title="Jarvis Autopilot border")
        self._model = model
        self._screen_w = screen[2]
        self._screen_h = screen[3]
        self._strip = strip
        self.setGeometry(screen[0] + strip[0], screen[1] + strip[1], strip[2], strip[3])

    def paintEvent(self, _event) -> None:
        strength = self._model.glow
        if strength <= 0.0:
            return
        palette = LEVEL_COLOURS.get(self._model.level, LEVEL_COLOURS[protocol.LEVEL_GUIDE])
        p = QPainter(self)
        p.translate(-self._strip[0], -self._strip[1])
        w, h = float(self._screen_w), float(self._screen_h)
        t = float(min(BORDER_STRIP, self._screen_w // 2, self._screen_h // 2))
        core = QColor(palette.border)
        accent = QColor(palette.accent)
        p.setPen(Qt.PenStyle.NoPen)
        for start, end, rect in (
            (QPointF(0, 0), QPointF(0, t), QRectF(0, 0, w, t)),
            (QPointF(0, h), QPointF(0, h - t), QRectF(0, h - t, w, t)),
            (QPointF(0, 0), QPointF(t, 0), QRectF(0, 0, t, h)),
            (QPointF(w, 0), QPointF(w - t, 0), QRectF(w - t, 0, t, h)),
        ):
            grad = QLinearGradient(start, end)
            core_stop = min(1.0, BORDER_CORE / max(1.0, t))
            grad.setColorAt(0.0, _with_alpha(accent, 0.96 * strength))
            grad.setColorAt(core_stop, _with_alpha(core, 0.88 * strength))
            grad.setColorAt(min(1.0, core_stop + 0.18), _with_alpha(core, 0.30 * strength))
            grad.setColorAt(1.0, _with_alpha(core, 0.0))
            p.setBrush(grad)
            p.drawRect(rect)
        p.end()


def _format_level_text(level: str, brain: str) -> str:
    name = LEVEL_LABELS.get(level, LEVEL_LABELS[protocol.LEVEL_GUIDE])
    cleaned = brain.strip()
    return f"{name} · {cleaned}" if cleaned else name


def _brain_disclosure(brain: str) -> str:
    cleaned = brain.strip()
    return f"Your screen is sent to {cleaned} while this is on" if cleaned else ""


class _PillWindow(QWidget):
    """Top-centre status pill showing level, optional brain, phase and a clickable Stop button."""

    def __init__(self, on_stop, level: str, brain: str, phase_text: str) -> None:
        super().__init__(None, _window_flags(click_through=False))
        _configure_overlay_widget(self, click_through=False, title="Jarvis Autopilot status")

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self._card = QFrame(self)
        self._card.setObjectName("autopilot_pill")
        self._card.setStyleSheet(AUTOPILOT_PILL_STYLESHEET)
        outer.addWidget(self._card)

        row = QHBoxLayout(self._card)
        row.setContentsMargins(16, 6, 8, 6)
        row.setSpacing(10)

        self._dot = QFrame(self._card)
        self._dot.setFixedSize(10, 10)
        self._dot.setObjectName("autopilot_dot")
        row.addWidget(self._dot)

        level_font = QFont()
        level_font.setPointSizeF(FONT_POINT_SIZE)
        level_font.setBold(True)
        self.level_label = QLabel("", self._card)
        self.level_label.setFont(level_font)
        self.level_label.setObjectName("autopilot_level")
        self.level_label.setMinimumWidth(0)
        row.addWidget(self.level_label)

        sep = QLabel("·", self._card)
        sep.setFont(level_font)
        row.addWidget(sep)

        phase_font = QFont()
        phase_font.setPointSizeF(FONT_POINT_SIZE)
        self.phase_label = QLabel(phase_text, self._card)
        self.phase_label.setTextFormat(Qt.TextFormat.PlainText)
        self.phase_label.setFont(phase_font)
        self.phase_label.setMinimumWidth(0)
        row.addWidget(self.phase_label)

        stop_font = QFont()
        stop_font.setPointSizeF(FONT_POINT_SIZE)
        stop_font.setBold(True)
        self.stop_button = QPushButton("Stop", self._card)
        self.stop_button.setObjectName("autopilot_stop")
        self.stop_button.setFont(stop_font)
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_button.setMinimumHeight(STOP_MIN_HEIGHT)
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.clicked.connect(on_stop)
        row.addWidget(self.stop_button)

        self._full_level_text = ""
        self._full_phase_text = phase_text
        self.set_level_and_brain(level, brain)

    def set_level_and_brain(self, level: str, brain: str) -> None:
        name = LEVEL_LABELS.get(level, LEVEL_LABELS[protocol.LEVEL_GUIDE])
        self._full_level_text = _format_level_text(level, brain)
        self.level_label.setText(self._full_level_text)
        note = _brain_disclosure(brain)
        self.setToolTip(note)
        self.setAccessibleDescription(note)
        self.level_label.setToolTip(note)
        self.level_label.setAccessibleDescription(note)
        self.stop_button.setAccessibleName(f"Stop {name}")
        set_state(self._card, "level", level)
        set_state(self._dot, "level", level)
        set_state(self.level_label, "level", level)
        self._refresh_size()

    def set_phase_text(self, text: str) -> None:
        self._full_phase_text = text
        self.phase_label.setText(text)
        self._refresh_size()

    def fit_within(self, max_width: int) -> None:
        max_w = max(1, int(max_width))
        self.level_label.setText(self._full_level_text)
        self.phase_label.setText(self._full_phase_text)
        self.setMaximumWidth(16777215)
        self._card.setMaximumWidth(16777215)
        self._refresh_size()
        if self.width() <= max_w:
            return
        # Elide display text only when the full pill exceeds the screen width, keeping Stop reachable.
        overflow = self.width() - max_w
        level_metrics = QFontMetricsF(self.level_label.font())
        phase_metrics = QFontMetricsF(self.phase_label.font())
        phase_w = math.ceil(phase_metrics.horizontalAdvance(self._full_phase_text))
        level_w = math.ceil(level_metrics.horizontalAdvance(self._full_level_text))
        shrink_phase = min(overflow, max(0, phase_w - 40))
        if shrink_phase > 0:
            self.phase_label.setText(
                phase_metrics.elidedText(self._full_phase_text, Qt.TextElideMode.ElideRight, phase_w - shrink_phase)
            )
            overflow -= shrink_phase
        if overflow > 0:
            target_level = max(24, level_w - overflow)
            self.level_label.setText(
                level_metrics.elidedText(self._full_level_text, Qt.TextElideMode.ElideRight, target_level)
            )
        self.setMaximumWidth(max_w)
        self._card.setMaximumWidth(max_w)
        self._refresh_size()

    def _refresh_size(self) -> None:
        layout = self.layout()
        if layout is not None:
            layout.activate()
        self.adjustSize()


def _label_font() -> QFont:
    font = QFont()
    font.setPointSizeF(FONT_POINT_SIZE)
    font.setBold(True)
    return font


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
        self._placed = list(placed)
        self._origin_x = bounds[0]
        self._origin_y = bounds[1]
        self._font = _label_font()
        self.setGeometry(bounds[0], bounds[1], bounds[2], bounds[3])

    def paintEvent(self, _event) -> None:
        strength = max(0.35, self._model.glow) if self._model.session is not None else 0.0
        if strength <= 0.0:
            return
        palette = LEVEL_COLOURS.get(self._model.level, LEVEL_COLOURS[protocol.LEVEL_GUIDE])
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(-self._origin_x, -self._origin_y)

        halo_pen = QPen(_with_alpha(QColor(HALO_COLOUR), 0.72 * strength), MARK_STROKE + 3.0)
        halo_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        halo_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        main_pen = QPen(_with_alpha(QColor(palette.accent), 0.98 * strength), float(MARK_STROKE))
        main_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        main_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        for mark in self._placed:
            if mark.shape == "box":
                # Keep the stroke strictly outside the target rect.
                inset = MARK_STROKE / 2.0
                r = QRectF(
                    mark.shape_rect[0] + inset,
                    mark.shape_rect[1] + inset,
                    max(1.0, mark.shape_rect[2] - MARK_STROKE),
                    max(1.0, mark.shape_rect[3] - MARK_STROKE),
                )
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(halo_pen)
                p.drawRoundedRect(r, 8.0, 8.0)
                p.setPen(main_pen)
                p.drawRoundedRect(r, 8.0, 8.0)
            elif mark.shape == "circle":
                inset = MARK_STROKE / 2.0
                r = QRectF(
                    mark.shape_rect[0] + inset,
                    mark.shape_rect[1] + inset,
                    max(1.0, mark.shape_rect[2] - MARK_STROKE),
                    max(1.0, mark.shape_rect[3] - MARK_STROKE),
                )
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(halo_pen)
                p.drawEllipse(r)
                p.setPen(main_pen)
                p.drawEllipse(r)
            elif mark.shape == "arrow" and mark.arrow_tail and mark.arrow_tip:
                self._paint_arrow(p, mark.arrow_tail, mark.arrow_tip, halo_pen, main_pen, palette.accent, strength)

        # Draw pill-shaped label plates on top of shapes (adapted from OpenSky).
        p.setFont(self._font)
        plate_bg = _with_alpha(QColor(LABEL_BG_COLOUR), 0.96 * max(0.8, strength))
        plate_border = QPen(_with_alpha(QColor(palette.label_border), 0.95 * strength), 1.5)
        text_colour = _with_alpha(QColor(LABEL_TEXT_COLOUR), 1.0)
        for mark in self._placed:
            if not mark.label or mark.label_rect is None:
                continue
            lr = QRectF(*mark.label_rect)
            radius = lr.height() / 2.0
            p.setPen(plate_border)
            p.setBrush(plate_bg)
            p.drawRoundedRect(lr, radius, radius)
            p.setPen(text_colour)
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

        p.setPen(QPen(_with_alpha(QColor(HALO_COLOUR), 0.75 * strength), 2.0))
        p.setBrush(_with_alpha(QColor(accent), 0.98 * strength))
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
        palette = LEVEL_COLOURS.get(self._guide_model.level, LEVEL_COLOURS[protocol.LEVEL_GUIDE])
        accent = QColor(palette.accent)
        halo = QColor(HALO_COLOUR)
        hx = float(CURSOR_HOTSPOT_X)
        hy = float(CURSOR_HOTSPOT_Y)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        if self._cursor_model.rippling:
            progress = self._cursor_model.ripple_progress
            radius = 5.0 + 24.0 * (1.0 - (1.0 - progress) ** 2)
            ring_alpha = alpha * (1.0 - progress) * 0.85
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(_with_alpha(halo, ring_alpha * 0.75), 4.5))
            p.drawEllipse(QPointF(hx, hy), radius, radius)
            p.setPen(QPen(_with_alpha(accent, ring_alpha), 2.5))
            p.drawEllipse(QPointF(hx, hy), radius, radius)

        if self._cursor_model.action == "type":
            self._paint_caret(p, hx + 22.0, hy + 8.0, halo, accent, alpha)
        elif self._cursor_model.action == "scroll":
            self._paint_scroll_chevrons(p, hx + 24.0, hy + 8.0, halo, accent, alpha)

        arrow = QPolygonF([
            QPointF(hx, hy),
            QPointF(hx, hy + 19.0),
            QPointF(hx + 4.8, hy + 14.5),
            QPointF(hx + 8.6, hy + 21.5),
            QPointF(hx + 11.4, hy + 20.1),
            QPointF(hx + 7.6, hy + 13.1),
            QPointF(hx + 13.8, hy + 13.0),
        ])
        outline_pen = QPen(_with_alpha(halo, 0.92 * alpha), 2.2)
        outline_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(outline_pen)
        p.setBrush(_with_alpha(accent, 0.98 * alpha))
        p.drawPolygon(arrow)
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
    """Shows the Autopilot screen-edge border, status pill, pointer marks and cursor."""

    request = pyqtSignal(dict)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._session: Optional[int] = None
        self._level: str = protocol.LEVEL_GUIDE
        self._brain: str = ""
        self._phase: str = "listening"
        self._model = GuideModel(animations_enabled=True)
        self._cursor_model = CursorModel(animations_enabled=True)
        self._border_windows: List[_BorderWindow] = []
        self._mark_windows: List[_MarkWindow] = []
        self._cursor_window: Optional[_CursorWindow] = None
        self._pill: Optional[_PillWindow] = None
        self._pill_level_label: Optional[QLabel] = None
        self._pill_phase_label: Optional[QLabel] = None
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

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(FRAME_INTERVAL_MS)
        self._frame_timer.timeout.connect(self._on_frame)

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
            self._teardown()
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
        self._place_pill()
        self._prepare_window(pill, click_through=False)

        for win in self._border_windows:
            win.show()
        pill.show()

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
        if self._pill is None or self._primary_available is None:
            return
        max_w = max(1, self._primary_available[2])
        self._pill.fit_within(max_w)
        size = (min(self._pill.width(), max_w), self._pill.height())
        x, y, w, h = pill_rect(self._primary_available, size)
        self._pill.setGeometry(x, y, w, h)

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

    def _set_level(self, level: str) -> None:
        if level == self._level:
            return
        self._level = level
        self._model.level = level
        if self._pill is not None:
            self._pill.set_level_and_brain(level, self._brain)
            self._place_pill()
        for win in self._border_windows:
            win.update()
        for win in self._mark_windows:
            win.update()
        if self._cursor_window is not None:
            self._cursor_window.update()
        debug_log(f"autopilot overlay: level {level}", "desktop")

    def _set_phase(self, phase: str, detail: str = "") -> None:
        self._phase = phase
        self._model.phase = phase
        if self._pill is not None:
            self._pill.set_phase_text(PHASE_LABELS[phase] + (f" · {detail}" if detail else ""))
            self._place_pill()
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
            self._destroy_windows(self._border_windows)
            self._border_windows = []
            if self._pill is not None:
                self._destroy_windows([self._pill])
                self._pill = None
                self._pill_level_label = None
                self._pill_phase_label = None
            self._disconnect_screen_signals()
            self._build_frame_and_pill()
            self._connect_screen_signals()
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
        self._model.step(dt)
        for win in self._border_windows:
            win.update()
        for win in self._mark_windows:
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

    def _teardown(self) -> None:
        self._awaiting_expose = False
        self._expose_timer.stop()
        self._frame_timer.stop()
        self._watch_timer.stop()
        self._disconnect_screen_signals()
        self._clear_marks()
        self._clear_cursor()
        self._destroy_windows(self._border_windows)
        self._border_windows = []
        if self._pill is not None:
            self._destroy_windows([self._pill])
            self._pill = None
            self._pill_level_label = None
            self._pill_phase_label = None
        self._primary_available = None
        self._session = None
        self._level = protocol.LEVEL_GUIDE
        self._brain = ""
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
        QTimer.singleShot(500, lambda: overlay.handle({"type": "phase", "session": 1, "phase": "showing"}))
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
