"""Chromium browser tabs: list every tab of every browser window and close chosen tabs.

Pure OS layer: knows nothing about tools, replies or models. Reads the browser's own tab strip through
UI Automation and acts through control patterns only (SelectionItem, Invoke); never synthesises input
and never focuses a window. Callers run every public function on a bounded worker. See
``browser_tabs.spec.md``.
"""
from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from ...debug import debug_log

MAX_TABS = 200
TITLE_LIMIT = 120
LISTING_TTL_SEC = 600.0
_SETTLE_SEC = 0.1
_VERIFY_SEC = 2.0
_TAB_CLASS = 'Tab'
_TAB_FRAMEWORK = 'Chrome'
_CLOSE_BUTTON_CLASS = 'TabCloseButton'
_STRIP_CLASS = 'TabContainerImpl'


class WindowGone(Exception):
    """The browser window no longer exists."""


@dataclass(frozen=True)
class Tab:
    runtime_id: Tuple[int, ...]
    title: str
    active: bool


@dataclass(frozen=True)
class _Listed:
    hwnd: int
    runtime_id: Tuple[int, ...]
    title: str


_LOCK = threading.Lock()
_LISTING: Dict[str, _Listed] = {}
_LISTED_AT: Optional[float] = None
# Ids are never reused, so an id can only ever name the tab it was listed for.
_NEXT_ID = 1
# One listing or close at a time: an abandoned, timed-out call cannot interleave with a newer one.
_OPERATION = threading.Lock()
_BUSY_WAIT_SEC = 5.0


@contextlib.contextmanager
def _one_at_a_time():
    if not _OPERATION.acquire(timeout=_BUSY_WAIT_SEC):
        raise OSError('Another browser tab action is still running; try again in a moment.')
    try:
        yield
    finally:
        _OPERATION.release()


def _new_id() -> str:
    global _NEXT_ID
    with _LOCK:
        ident, _NEXT_ID = _NEXT_ID, _NEXT_ID + 1
    return f't{ident}'


def _now() -> float:
    return time.monotonic()


def _settle() -> None:
    time.sleep(_SETTLE_SEC)


def forget_listing() -> None:
    global _LISTED_AT
    with _LOCK:
        _LISTING.clear()
        _LISTED_AT = None


def _clip(text: str) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= TITLE_LIMIT else text[:TITLE_LIMIT - 1].rstrip() + '…'


# ---------------------------------------------------------------------------
# Browser windows and the UI Automation tab strip
# ---------------------------------------------------------------------------

def _browser_windows() -> List[Tuple[int, str]]:
    """(hwnd, browser name) of every visible top-level Chromium browser window, front first."""
    from . import windows_mgmt
    from .workspaces import _BROWSERS
    by_process = {spec[0]: name for name, spec in _BROWSERS.items()}
    return [(w.hwnd, by_process[w.process.casefold()]) for w in windows_mgmt.list_windows()
            if w.process.casefold() in by_process]


try:
    from _ctypes import COMError as _COMError
except ImportError:  # not Windows: the UIA strip is never built there
    class _COMError(Exception):
        pass


def _runtime_id(element) -> Optional[Tuple[int, ...]]:
    """The element's runtime id, or ``None`` once the element has gone."""
    try:
        return tuple(int(v) for v in (element.GetRuntimeId() or ()))
    except _COMError:
        return None


class _UiaStrip:
    """The tab strips of browser windows, read and driven through UI Automation patterns."""

    def __init__(self, client):
        self.client = client
        m, uia = client.m, client.uia
        self._tab_condition = uia.CreateAndConditionFromArray([
            uia.CreatePropertyCondition(m.UIA_ControlTypePropertyId, m.UIA_TabItemControlTypeId),
            uia.CreatePropertyCondition(m.UIA_ClassNamePropertyId, _TAB_CLASS),
            uia.CreatePropertyCondition(m.UIA_FrameworkIdPropertyId, _TAB_FRAMEWORK)])
        self._button_condition = uia.CreatePropertyCondition(m.UIA_ClassNamePropertyId, _CLOSE_BUTTON_CLASS)
        self._strip_condition = uia.CreateAndConditionFromArray([
            uia.CreatePropertyCondition(m.UIA_ControlTypePropertyId, m.UIA_TabControlTypeId),
            uia.CreatePropertyCondition(m.UIA_ClassNamePropertyId, _STRIP_CLASS),
            uia.CreatePropertyCondition(m.UIA_FrameworkIdPropertyId, _TAB_FRAMEWORK)])
        self._strips: Dict[int, Any] = {}

    def _tab_strip(self, hwnd: int):
        """The browser's own tab strip, never an element inside a web page (which sits under a document)."""
        m = self.client.m
        root = self.client.uia.ElementFromHandle(hwnd)
        strip = root.FindFirst(m.TreeScope_Descendants, self._strip_condition)
        if not strip:
            return None
        walker = self.client.uia.RawViewWalker
        node = walker.GetParentElement(strip)
        while node:
            if node.CurrentControlType == m.UIA_DocumentControlTypeId:
                return None
            node = walker.GetParentElement(node)
        return strip

    def _elements(self, hwnd: int) -> List[Any]:
        from . import ui_automation as ui
        if not ui._user32().IsWindow(hwnd):
            raise WindowGone()
        try:
            strip = self._strips.get(hwnd)
            if strip is None:
                strip = self._strips[hwnd] = self._tab_strip(hwnd)
            if strip is None:
                return []
            found = strip.FindAll(self.client.m.TreeScope_Descendants, self._tab_condition)
        except _COMError:
            if not ui._user32().IsWindow(hwnd):
                raise WindowGone() from None
            raise
        return [found.GetElement(i) for i in range(found.Length)]

    def _selected(self, element) -> bool:
        try:
            pattern = self.client.pattern(element, 'selectionitem')
            return bool(pattern and pattern.CurrentIsSelected)
        except Exception:  # noqa: BLE001 - a tab without the pattern is simply not the active one
            return False

    def tabs(self, hwnd: int) -> List[Tab]:
        tabs = []
        for element in self._elements(hwnd):
            runtime_id = _runtime_id(element)
            if runtime_id is None:
                continue  # the tab closed while the strip was being read
            with contextlib.suppress(_COMError):
                tabs.append(Tab(runtime_id, str(element.CurrentName or ''), self._selected(element)))
        return tabs

    def _find(self, hwnd: int, runtime_id: Tuple[int, ...]):
        for element in self._elements(hwnd):
            if _runtime_id(element) == runtime_id:
                return element
        return None

    def select(self, hwnd: int, runtime_id: Tuple[int, ...]) -> None:
        element = self._find(hwnd, runtime_id)
        with contextlib.suppress(_COMError):
            pattern = self.client.pattern(element, 'selectionitem') if element is not None else None
            if pattern is not None:
                pattern.Select()

    def close(self, hwnd: int, runtime_id: Tuple[int, ...]) -> bool:
        """Invoke the tab's close button; False when the tab shows none."""
        element = self._find(hwnd, runtime_id)
        if element is None:
            return True  # already gone: verification decides
        try:
            button = element.FindFirst(self.client.m.TreeScope_Descendants, self._button_condition)
            pattern = self.client.pattern(button, 'invoke') if button else None
            if pattern is None:
                return False
            pattern.Invoke()
        except _COMError:
            pass  # the tab went while it was being closed: verification decides
        return True


@contextlib.contextmanager
def _open_strip() -> Iterator[_UiaStrip]:
    from . import ui_automation as ui
    with ui.com_apartment():
        yield _UiaStrip(ui._Client())


def _com_error_to_os(fn):
    try:
        return fn()
    except _COMError as exc:
        hresult = exc.args[0] if exc.args else 0
        raise OSError(f'UI Automation call failed (0x{hresult & 0xFFFFFFFF:08X}).') from None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def list_tabs() -> dict:
    """Every tab of every browser window, with ids valid for the next close."""
    global _LISTED_AT

    def read() -> dict:
        listing: Dict[str, _Listed] = {}
        windows: List[dict] = []
        truncated = False
        with _open_strip() as strip:
            for hwnd, browser in _browser_windows():
                try:
                    tabs = strip.tabs(hwnd)
                except WindowGone:
                    continue
                entries = []
                for tab in tabs:
                    if len(listing) >= MAX_TABS:
                        truncated = True
                        break
                    ident = _new_id()
                    listing[ident] = _Listed(hwnd, tab.runtime_id, tab.title)
                    entries.append({'id': ident, 'title': _clip(tab.title), 'active': tab.active})
                if entries:
                    windows.append({'window': len(windows) + 1, 'browser': browser, 'tabs': entries})
                if truncated:
                    break
        return {'windows': windows, 'listing': listing, 'truncated': truncated}

    with _one_at_a_time():
        data = _com_error_to_os(read)
    with _LOCK:
        _LISTING.clear()
        _LISTING.update(data.pop('listing'))
        _LISTED_AT = _now()
        count = len(_LISTING)
    debug_log(f'browser tabs listed: {count} tabs in {len(data["windows"])} windows.', 'windows')
    return data


def _current(ids: Sequence[str]) -> Optional[List[Tuple[str, _Listed]]]:
    with _LOCK:
        if _LISTED_AT is None or _now() - _LISTED_AT > LISTING_TTL_SEC:
            return None
        if any(i not in _LISTING for i in ids):
            return None
        return [(i, _LISTING[i]) for i in ids]


def titles_for(ids: Sequence[str]) -> Optional[List[str]]:
    """The listed titles of ``ids`` (no screen access), or ``None`` when any id is not current."""
    chosen = _current([str(i).strip().casefold() for i in ids])
    return None if chosen is None else [_clip(entry.title) for _, entry in chosen]


def close_tabs(ids: Sequence[str]) -> dict:
    """Close the listed tabs named by ``ids``; every id must belong to the current listing."""
    wanted = list(dict.fromkeys(str(i).strip().casefold() for i in ids))

    def act() -> dict:
        closed: List[str] = []
        failed: List[dict] = []
        by_window: Dict[int, List[Tuple[str, _Listed]]] = {}
        for ident, entry in chosen:
            by_window.setdefault(entry.hwnd, []).append((ident, entry))
        with _open_strip() as strip:
            for hwnd, entries in by_window.items():
                try:
                    before = strip.tabs(hwnd)
                except WindowGone:
                    failed.extend({'id': ident, 'reason': 'window_closed'} for ident, _ in entries)
                    continue
                present = {t.runtime_id for t in before}
                active = next((t.runtime_id for t in before if t.active), None)
                targets = {e.runtime_id for _, e in entries}
                requested: List[Tuple[str, _Listed]] = []
                for ident, entry in entries:
                    reason = _request_close(strip, hwnd, entry.runtime_id, present)
                    if reason is None:
                        requested.append((ident, entry))
                    else:
                        failed.append({'id': ident, 'reason': reason})
                remaining = _await_closed(strip, hwnd, {e.runtime_id for _, e in requested})
                for ident, entry in requested:
                    if entry.runtime_id in remaining:
                        failed.append({'id': ident, 'reason': 'not_closed'})
                    else:
                        closed.append(ident)
                if active is not None and active not in targets:
                    with contextlib.suppress(WindowGone):
                        if any(t.runtime_id == active and not t.active for t in strip.tabs(hwnd)):
                            strip.select(hwnd, active)
        return {'closed': len(closed), 'closed_ids': closed, 'failed': failed}

    with _one_at_a_time():
        chosen = _current(wanted)
        if chosen is None:
            raise ValueError('Those tab ids are not from the latest listing; list the tabs again.')
        result = _com_error_to_os(act)
    debug_log(f'browser tabs closed: {result["closed"]} of {len(chosen)}, '
              f'{len(result["failed"])} not closed.', 'windows')
    return result


def _request_close(strip, hwnd: int, runtime_id: Tuple[int, ...], present: set) -> Optional[str]:
    """Ask the browser to close one tab; a failure reason, or ``None`` once the close was requested."""
    if runtime_id not in present:
        return 'gone'
    try:
        if strip.close(hwnd, runtime_id):
            return None
        strip.select(hwnd, runtime_id)  # a narrow inactive tab shows its close button once selected
        _settle()
        return None if strip.close(hwnd, runtime_id) else 'no_close_button'
    except WindowGone:
        return 'window_closed'


def _await_closed(strip, hwnd: int, runtime_ids: set) -> set:
    """The requested tabs still open once they have gone or a short bounded wait has passed."""
    deadline = _now() + _VERIFY_SEC
    while True:
        try:
            remaining = runtime_ids & {t.runtime_id for t in strip.tabs(hwnd)}
        except WindowGone:
            return set()  # closing its last tabs closed the window
        if not remaining or _now() >= deadline:
            return remaining
        _settle()
