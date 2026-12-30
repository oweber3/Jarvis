"""One look at the window in front, for an Autopilot session: its controls and, when those say too little, a capture
of that window read by local OCR.

Everything stays in memory for the step that asked. Excluded applications are never read, and any part of one that
covers the window is blacked out before OCR or a model sees the capture. See ``autopilot.spec.md``, Looking.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, FrozenSet, List, Optional, Tuple

from ..debug import debug_log
from ..llm.errors import RequestCancelled

Rect = Tuple[int, int, int, int]

# Fewer named controls than this and the window's own list says too little, so it is captured and read as well.
MIN_NAMED_CONTROLS = 5
MAX_TEXT_TARGETS = 60
MAX_IMAGE_EDGE = 1568
_CONTROLS_TIMEOUT_SEC = 8.0
_CAPTURE_TIMEOUT_SEC = 3.0
_OCR_TIMEOUT_SEC = 8.0
_QUICK_TIMEOUT_SEC = 1.0
_THUMB_EDGE = 240
_VISIBLE = 24        # a pixel brighter or darker than this, 0 to 255, has changed
_CHANGED = 0.02      # the share of changed pixels that counts as another screen, not a caret or a spinner


class CannotLook(Exception):
    """The screen cannot be looked at now; the message says why in plain words."""


@dataclass(frozen=True)
class Target:
    """Something on screen a mark can point at."""
    id: str
    kind: str
    name: str
    rect: Rect
    state: str = ""


@dataclass(frozen=True)
class OpenWindow:
    """A Control id belongs to this look only. Handles and process identities stay local."""
    id: str
    hwnd: int
    pid: int
    process: str
    application: str
    title: str = field(default="", repr=False)
    state: str = ""
    monitor: str = ""
    dialog: int = 0         # the dialog that holds it up, or -1 for one Control may not touch
    display: str = ""       # the number of its monitor, as the model may use it


@dataclass(frozen=True)
class Observation:
    hwnd: int
    application: str
    rect: Rect
    targets: Tuple[Target, ...]
    texts: Tuple[str, ...] = ()
    image: Optional[str] = None      # base64 JPEG, only when the window was captured
    captured: bool = False
    image_size: Optional[Tuple[int, int]] = None   # of ``image`` in pixels, which is ``rect`` scaled down
    text_rects: Tuple[Rect, ...] = ()             # optional positions of the static texts, in order

    title: str = field(default="", repr=False, compare=False)  # local diagnostics only
    windows: tuple[OpenWindow, ...] = ()
    unreadable: str = ""     # why nothing in front can be read; only ``windows`` can then be used
    complete: bool = True    # a partial list cannot establish that a name is unique
    baseline: Optional[Glance] = field(default=None, repr=False, compare=False)

    def target(self, ident: str) -> Optional[Target]:
        return next((t for t in self.targets if t.id == ident), None)

    def on_screen(self, x: Any, y: Any) -> Optional[Tuple[int, int]]:
        """The physical screen pixel of a point in ``image``, or ``None`` outside it or without one."""
        if self.image_size is None or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (x, y)):
            return None
        width, height = self.image_size
        if not (0 <= x < width and 0 <= y < height):
            return None
        left, top, right, bottom = self.rect
        return left + int(x * (right - left) / width), top + int(y * (bottom - top) / height)


@dataclass(frozen=True)
class Glance:
    """What the window in front looks like, just enough to tell whether it has changed."""
    hwnd: int
    rect: Optional[Rect]
    controls: FrozenSet[Tuple[str, str, Rect, str]] = frozenset()  # kind, name, rect, state
    texts: Tuple[str, ...] = ()
    thumb: Any = field(default=None, compare=False)                # a small grey picture
    dialogs: tuple[tuple[str, Rect], ...] = ()
    items: tuple = field(default=(), repr=False, compare=False)    # every named element, for ``destination``
    page: int = field(default=0, compare=False)                    # named things on its web page, none while blank

    def state_of(self, target: Target) -> Optional[str]:
        """The state at this exact place, or None when the target is missing or ambiguous."""
        states = [state for kind, name, rect, state in self.controls
                  if (kind, name, rect) == (target.kind, target.name, target.rect)]
        return states[0] if len(states) == 1 else None

    def same_place(self, other: "Glance") -> bool:
        return self.hwnd == other.hwnd and self.rect == other.rect and self.dialogs == other.dialogs

    def same_picture_at(self, other: Glance, point: tuple[int, int]) -> bool:
        """Compare a small neighbourhood of an unidentified point in the two window thumbnails."""
        if (self.thumb is None or other.thumb is None or self.thumb.size != other.thumb.size
                or self.rect is None or not self.same_place(other)):
            return False
        left, top, right, bottom = self.rect
        if not (left <= point[0] < right and top <= point[1] < bottom):
            return False
        width, height = self.thumb.size
        x = (point[0] - left) * width // (right - left)
        y = (point[1] - top) * height // (bottom - top)
        radius = 12  # thumbnail pixels on either side, clipped at the window edge
        box = max(0, x - radius), max(0, y - radius), min(width, x + radius), min(height, y + radius)
        return changed_share(self.thumb.crop(box), other.thumb.crop(box)) < _CHANGED

    def same_content(self, other: "Glance") -> bool:
        if not self.same_place(other) or self.controls != other.controls or self.texts != other.texts:
            return False
        return self.thumb is None or other.thumb is None or changed_share(self.thumb, other.thumb) < _CHANGED


def changed_share(a: Any, b: Any) -> float:
    """The share of pixels, 0 to 1, that look different in two grey pictures.

    Adapted from OpenSky's ``screen.py`` (https://github.com/Abhishek764/opensky), Copyright (c) 2026 Abhishek and
    OpenSky contributors, MIT licence; see THIRD_PARTY_NOTICES.md."""
    from PIL import ImageChops
    if a.size != b.size:
        return 1.0
    changed = ImageChops.difference(a, b).point(lambda v: 255 if v > _VISIBLE else 0)
    return changed.histogram()[255] / (a.width * a.height)


def overlaps(a: Rect, b: Rect) -> Optional[Rect]:
    left, top, right, bottom = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return (left, top, right, bottom) if right > left and bottom > top else None


class WindowsScreen:
    """What the observer needs from Windows, so tests can stand in for it."""

    def front(self) -> Optional[dict]:
        from ..platform.windows import ui_automation
        front = ui_automation.foreground_target()
        if front is None:
            return None
        hwnd = ui_automation.resolve_hwnd(str(front["hwnd"]))
        if hwnd == front["hwnd"]:
            return front
        # A dialog the window has open takes its place. It can belong to another process than its owner.
        return {**ui_automation.window_facts(hwnd), "hwnd": hwnd,
                "owner": (front["process"], front["application"])}

    def bounds(self, hwnd: int) -> Optional[Rect]:
        from ..platform.windows import screen
        return screen.window_bounds(hwnd)

    def controls(self, hwnd: int, rect: Rect) -> Any:
        from ..platform.windows import visible_controls
        from ..tools.builtin.windows.ui_control import destination_label
        return visible_controls.read(hwnd, rect, lambda name: bool(destination_label(name, True)[0]))

    def windows_above(self, hwnd: int) -> List[Tuple[int, str]]:
        """``(hwnd, process)`` of everything visible in front of ``hwnd``, untitled and owned windows included."""
        from ..platform.windows.windows_mgmt import surfaces_above
        return surfaces_above(hwnd)

    def capture(self, rect: Rect) -> Any:
        from ..platform.windows import screen
        return screen.capture(rect)

    def read_lines(self, image: Any) -> Optional[list]:
        from ..platform.windows import screen
        return screen.read_lines(image)

    def encode(self, image: Any) -> str:
        from ..platform.windows import screen
        return screen.encode_for_model(image, MAX_IMAGE_EDGE)[1]

    def locked(self) -> bool:
        from ..platform.windows import screen
        return screen.session_locked(unknown=True)


def _bounded(fn, timeout: float):
    from ..platform.windows._bounded import run_bounded
    return run_bounded(fn, timeout)


def _app_key(name: str) -> str:
    name = str(name or "").strip().casefold()
    return name[:-4] if name.endswith(".exe") else name


def _state(control: Any) -> str:
    return " ".join(filter(None, (control.state, "" if control.enabled else "disabled")))


class Observer:
    def __init__(self, cfg: Any, screen: Any = None):
        self._cfg = cfg
        self._screen = screen or WindowsScreen()

    @property
    def captures_allowed(self) -> bool:
        return getattr(self._cfg, "screen_awareness_enabled", True) is True

    def _excluded(self, *names: str) -> bool:
        excluded = {_app_key(n) for n in getattr(self._cfg, "autopilot_excluded_apps", ()) or ()} - {""}
        return any(_app_key(name) in excluded for name in names)

    def _front(self) -> dict:
        try:
            front = _bounded(self._screen.front, _QUICK_TIMEOUT_SEC)
        except Exception as exc:  # noqa: BLE001 - no window in front means none, never a guess
            debug_log(f"window in front unavailable ({type(exc).__name__})", "autopilot")
            front = None
        if not front:
            raise CannotLook("No application window is in front, so there is nothing for me to look at.")
        if self._excluded(front.get("process", ""), front.get("application", ""), *front.get("owner", ())):
            debug_log("window in front is excluded; not read", "autopilot")
            raise CannotLook("That application is on your Autopilot excluded list, so I am not looking at it.")
        return front

    def _hidden(self, hwnd: int, rect: Rect) -> List[Rect]:
        """Only the observed window has a protected-field map. Mask every other surface."""
        hidden = []
        for above, _ in _bounded(lambda: self._screen.windows_above(hwnd), _QUICK_TIMEOUT_SEC):
            try:
                covered = overlaps(rect, self._screen.bounds(above) or rect)
            except OSError:
                covered = rect
            if covered:
                hidden.append(covered)
        return hidden

    def _capture(self, hwnd: int, rect: Rect, controls: Any, cancel: Any, *, shared: bool = True) -> Any:
        """The window's pixels, with password fields and everything of an excluded application blacked out. Raises
        ``OSError`` when it cannot be known what has to be hidden. A picture that is not ``shared`` is only compared
        here and forgotten, so the window is not read a second time to prove that nothing moved meanwhile."""
        if controls is None or not controls.complete:
            raise OSError("password fields unknown")
        def take():
            # Enumeration and worker scheduling can both outlast the session.
            if cancel is not None and cancel.is_set():
                raise RequestCancelled()
            return self._screen.capture(rect)

        hidden = self._hidden(hwnd, rect)
        image = _bounded(take, _CAPTURE_TIMEOUT_SEC)
        if cancel is not None and cancel.is_set():
            raise RequestCancelled()
        if shared:
            after = _bounded(lambda: self._screen.controls(hwnd, rect), _CONTROLS_TIMEOUT_SEC)
            if (not after.complete or after.protected != controls.protected
                    or self._front()["hwnd"] != hwnd or self._screen.bounds(hwnd) != rect
                    or self._hidden(hwnd, rect) != hidden):
                raise OSError("the window or its protected regions changed during capture")
        hidden += [covered for field_rect in controls.protected if (covered := overlaps(rect, field_rect))]
        for left, top, right, bottom in hidden:
            image.paste((0, 0, 0), (left - rect[0], top - rect[1], right - rect[0], bottom - rect[1]))
        if hidden:
            debug_log(f"{len(hidden)} region(s) blacked out", "autopilot")
        return image

    def look(self, *, capture: bool = False, read_text: bool = True, cancel: Any = None,
             controls_only: bool = False) -> Observation:
        """The window in front. ``capture`` asks for the picture even when its controls look sufficient;
        ``read_text`` off leaves OCR out, for a model that reads the picture itself. Raises ``RequestCancelled``
        instead of going on once ``cancel`` is set."""
        def check() -> None:
            if cancel is not None and cancel.is_set():
                raise RequestCancelled()

        front = self._front()
        hwnd = int(front["hwnd"])
        rect = self._screen.bounds(hwnd)
        if rect is None:
            raise CannotLook("The window is minimised, so there is nothing for me to look at.")
        targets: List[Target] = []
        try:
            found = _bounded(lambda: self._screen.controls(hwnd, rect), _CONTROLS_TIMEOUT_SEC)
        except ValueError as exc:  # runs as administrator
            debug_log("window in front runs elevated; not read", "autopilot")
            raise CannotLook(str(exc)) from None
        except (OSError, TimeoutError) as exc:
            debug_log(f"controls unavailable ({type(exc).__name__})", "autopilot")
            found = None
        for control in found.controls if found else ():
            place = overlaps(control.rect, rect)
            if place:
                targets.append(Target(f"e{len(targets) + 1}", control.kind, control.name, place, _state(control)))
        texts = found.texts if found else ()
        image, captured, size = None, False, None
        named = sum(1 for t in targets if t.name)
        if not controls_only and self.captures_allowed and (capture or named < MIN_NAMED_CONTROLS):
            check()
            try:
                picture = self._capture(hwnd, rect, found, cancel)
                check()
                if read_text:
                    targets.extend(self._text_targets(picture, rect, targets))
                image, captured = self._screen.encode(picture), True
                scale = min(1.0, MAX_IMAGE_EDGE / max(picture.size))
                size = (round(picture.width * scale), round(picture.height * scale))
            except RequestCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - the controls still answer without the picture
                debug_log(f"capture unavailable ({type(exc).__name__})", "autopilot")
        if not targets and not texts and not captured:
            raise CannotLook("I could not read anything in that window.")
        debug_log(f"looked: targets={len(targets)} texts={len(texts)} captured={captured}", "autopilot")
        # A decision that didn't wait for a model already has the pre-action state. No second tree walk.
        baseline = None
        if controls_only and found:
            check()
            if self._front()["hwnd"] != hwnd or self._screen.bounds(hwnd) != rect:
                raise CannotLook("The window changed while I was looking.")
            baseline = Glance(hwnd, rect, frozenset((t.kind, t.name, t.rect, t.state) for t in targets),
                              texts, dialogs=found.dialogs, page=found.page)
        return Observation(hwnd, str(front.get("application") or front.get("process") or ""), rect, tuple(targets),
                           texts, image, captured, size, found.text_rects if found else (),
                           title=getattr(found, "title", "") or front.get("title", ""),
                           complete=bool(found and found.complete), baseline=baseline)

    def _text_targets(self, picture: Any, rect: Rect, known: List[Target]) -> List[Target]:
        """The lines OCR read, as things to point at; a line that is a control's own name is left out."""
        lines = _bounded(lambda: self._screen.read_lines(picture), _OCR_TIMEOUT_SEC) or []
        names = {" ".join(t.name.casefold().split()) for t in known}
        found = []
        for line in lines:
            text = " ".join(line.text.split())
            if not line.words or not text or text.casefold() in names:
                continue
            place = (rect[0] + int(min(w.left for w in line.words)), rect[1] + int(min(w.top for w in line.words)),
                     rect[0] + int(max(w.right for w in line.words)), rect[1] + int(max(w.bottom for w in line.words)))
            if place[2] > place[0] and place[3] > place[1]:
                found.append(Target(f"t{len(found) + 1}", "text", text, place))
            if len(found) >= MAX_TEXT_TARGETS:
                break
        return found

    def glance(self, *, picture: bool = False, cancel: Any = None, controls_only: bool = False) -> Optional[Glance]:
        """The window in front now, or ``None`` when there is none to look at (or it is excluded). ``picture`` asks
        for the small picture even of a window that lists its controls."""
        try:
            front = self._front()
            hwnd = int(front["hwnd"])
            rect = self._screen.bounds(hwnd)
        except (CannotLook, OSError):
            return None
        if rect is None:
            return None
        try:
            found = _bounded(lambda: self._screen.controls(hwnd, rect), _CONTROLS_TIMEOUT_SEC)
        except ValueError:  # runs as administrator: not looked at in any way
            return None
        except (OSError, TimeoutError):
            found = None
        controls = found.controls if found else ()
        named = [c for c in controls if c.name]
        thumb = None
        if not controls_only and self.captures_allowed and (picture or len(named) < MIN_NAMED_CONTROLS):
            try:
                thumb = self._capture(hwnd, rect, found, cancel, shared=False).convert("L")
                thumb.thumbnail((_THUMB_EDGE, _THUMB_EDGE))
            except Exception as exc:  # noqa: BLE001 - without a picture the controls alone tell
                debug_log(f"glance capture unavailable ({type(exc).__name__})", "autopilot")
        return Glance(
            hwnd, rect,
            frozenset((c.kind, c.name, place, _state(c)) for c in controls
                      if (place := overlaps(c.rect, rect))), found.texts if found else (), thumb,
            found.dialogs if found else (), found.items if found else (), found.page if found else 0)

    def locked(self) -> bool:
        try:
            return bool(self._screen.locked())
        except Exception as exc:  # noqa: BLE001 - no input on an uncertain desktop
            debug_log(f"lock state unavailable ({type(exc).__name__})", "autopilot")
            return True
