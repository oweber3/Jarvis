"""The controls visible in one window, read in a single UI Automation call.

One cross-process call (``ElementFromHandleBuildCache`` with a subtree cache request) brings back the whole control
tree with every property needed, so even a large application is read quickly. It is read-only and leaves the ids of
``uiControl``'s latest snapshot alone. Nothing inside a password field is read.

Adapted from OpenSky's ``elements.py`` (https://github.com/Abhishek764/opensky), Copyright (c) 2026 Abhishek and
OpenSky contributors, MIT licence; see THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from ...debug import debug_log
from . import ui_automation as uia

Rect = Tuple[int, int, int, int]

MAX_CONTROLS = 140
MAX_NODES = 3000
MAX_DEPTH = 40
MAX_NAME = 80
MAX_TEXTS = 12
MAX_TEXT = 160
WEB_ROOT = 'RootWebArea'   # the automation id of a web page in its window

_CACHED = {  # UIA property ids held by the one cache request
    'rect': 30001, 'type': 30003, 'name': 30005, 'enabled': 30010, 'automation_id': 30011,
    'offscreen': 30022, 'expand': 30070, 'selected': 30079, 'toggle': 30086, 'can_toggle': 30041,
    **uia.PASSWORD_PROPERTIES,
}
_VALUE = 30045
_FIELDS = frozenset({'edit', 'combobox', 'document'})
_SELECTABLE = frozenset({'listitem', 'tabitem', 'treeitem', 'radiobutton', 'dataitem'})


@dataclass
class Node:
    """One element as read, before any filtering."""
    kind: str
    name: str
    rect: Rect
    automation_id: str = ''
    enabled: bool = True
    password: bool = False
    offscreen: bool = False
    state: str = ''
    value: str = ''     # what it holds, only for a field the caller asked about
    cut: bool = False   # children were left unread
    children: List['Node'] = field(default_factory=list)


@dataclass(frozen=True)
class Control:
    kind: str
    name: str
    rect: Rect
    enabled: bool = True
    state: str = ''


@dataclass(frozen=True)
class VisibleControls:
    controls: Tuple[Control, ...] = ()
    texts: Tuple[str, ...] = ()
    protected: Tuple[Rect, ...] = ()   # where password fields are, to be hidden from any picture
    complete: bool = True              # the whole tree was read, so ``protected`` misses none
    text_rects: Tuple[Rect, ...] = ()  # in the same order as texts
    dialogs: tuple[tuple[str, Rect], ...] = ()  # nested windows, for local change detection only
    title: str = field(default="", repr=False, compare=False)  # root caption for local diagnostics only
    # Every visible named element as (kind, name, rect, state, value), past the limits above. Stays on this PC.
    items: tuple[tuple[str, str, Rect, str, str], ...] = field(default=(), repr=False, compare=False)
    page: int = 0                      # how many named things the web page shows, none while it is blank


def _clip(value: object, limit: int) -> str:
    return ' '.join(str(value or '').split())[:limit]


def listed_name(name: str, automation_id: str) -> str:
    """The label shown to the planner, including the fallback for unnamed controls."""
    return _clip(name, MAX_NAME) or ('' if automation_id.isdigit() else _clip(automation_id, MAX_NAME))


def flatten(root: Node, window: Rect) -> VisibleControls:
    """The controls worth listing and the static texts, in reading order: with a size, their centre inside
    ``window``, and never a password field's name or anything inside one: only where it is."""
    if root.password:
        return VisibleControls(complete=False)
    protected: List[Rect] = []
    complete = not root.cut
    controls: List[Control] = []
    texts: dict[str, Rect] = {}
    dialogs = []
    items = []
    page = 0
    stack = [(node, False) for node in reversed(root.children)]
    while stack:
        node, in_page = stack.pop()
        complete = complete and not node.cut
        if node.password:
            protected.append(node.rect)
            continue
        within = in_page or node.kind == 'document' and node.automation_id == WEB_ROOT
        stack.extend((child, within) for child in reversed(node.children))
        left, top, right, bottom = node.rect
        cx, cy = (left + right) // 2, (top + bottom) // 2
        if node.offscreen or right <= left or bottom <= top or not (
                window[0] <= cx < window[2] and window[1] <= cy < window[3]):
            continue
        if node.name.strip():
            page += in_page
            items.append((node.kind, _clip(node.name, MAX_TEXT), node.rect, node.state, _clip(node.value, MAX_TEXT)))
        if node.kind == 'window':
            dialogs.append((node.automation_id, node.rect))
        if node.kind == 'text':
            text = _clip(node.name, MAX_TEXT)
            if text and text not in texts and len(texts) < MAX_TEXTS:
                texts[text] = node.rect
            continue
        if node.kind not in uia.INTERACTIVE_TYPES or len(controls) >= MAX_CONTROLS:
            continue
        name = listed_name(node.name, node.automation_id)
        if name or node.kind in _FIELDS:
            controls.append(Control(node.kind, name, node.rect, node.enabled, node.state))
    names = {control.name for control in controls}
    labels = tuple(text for text in texts if text not in names)
    return VisibleControls(tuple(controls), labels, tuple(protected), complete, tuple(texts[t] for t in labels),
                           tuple(dialogs), _clip(root.name, 512), tuple(items), page)


def _get(element, prop: str, default=None):
    try:
        value = element.GetCachedPropertyValue(_CACHED[prop])
    except Exception:  # noqa: BLE001 - a property the provider cannot supply is absent
        return default
    return default if value is None else value


def _state(element, kind: str) -> str:
    if _get(element, 'can_toggle', False):
        return {0: 'off', 1: 'on', 2: 'mixed'}.get(int(_get(element, 'toggle', -1)), '')
    if kind in _SELECTABLE and _get(element, 'can_select', False) and _get(element, 'selected', False):
        return 'selected'
    if kind != 'combobox' and _get(element, 'can_expand', False):
        return {0: 'collapsed', 1: 'expanded', 2: 'expanded'}.get(int(_get(element, 'expand', -1)), '')
    return ''


def _value(element) -> str:
    try:
        return str(element.GetCurrentPropertyValue(_VALUE) or '')
    except Exception:  # noqa: BLE001 - the field does not say
        return ''


def _node(client, element, depth: int, budget: List[int], wants_value: Callable[[str], bool]) -> Node:
    budget[0] -= 1
    box = element.CachedBoundingRectangle
    kind = uia.CONTROL_TYPES.get(int(element.CachedControlType), 'custom')
    password = uia.cached_password(client, element)
    node = Node(kind, '' if password else str(element.CachedName or ''), (box.left, box.top, box.right, box.bottom),
                automation_id=str(_get(element, 'automation_id', '') or ''), enabled=bool(_get(element, 'enabled', True)),
                password=password, offscreen=bool(_get(element, 'offscreen', False)), state=_state(element, kind))
    if password:
        return node
    if kind in _FIELDS and node.name and wants_value(node.name):
        node.value = _value(element)
    children = element.GetCachedChildren()
    if depth >= MAX_DEPTH:
        node.cut = bool(children and children.Length)
        return node
    for index in range(children.Length if children else 0):
        if budget[0] <= 0:
            node.cut = True
            break
        node.children.append(_node(client, children.GetElement(index), depth + 1, budget, wants_value))
    return node


def _read(client, hwnd: int, window: Optional[Rect],
          wants_value: Callable[[str], bool] = lambda name: False) -> VisibleControls:
    cache = client.uia.CreateCacheRequest()
    for prop in _CACHED.values():
        cache.AddProperty(prop)
    cache.TreeScope = client.m.TreeScope_Subtree
    cache.TreeFilter = client.uia.ControlViewCondition
    root = _node(client, client.uia.ElementFromHandleBuildCache(hwnd, cache), 0, [MAX_NODES], wants_value)
    return flatten(root, window or root.rect)


def read(hwnd: int, window: Optional[Rect] = None,
         wants_value: Callable[[str], bool] = lambda name: False) -> VisibleControls:
    """The visible controls of window ``hwnd`` with their rectangles in physical pixels. ``wants_value`` picks, by
    name, the few fields whose content is read too.

    Raises ``ValueError`` for a window that runs as administrator and ``OSError`` when UI Automation fails. The
    caller bounds the time (``_bounded.run_bounded``)."""
    from . import displays
    # Autopilot never reads administrator windows, even with an elevated host.
    try:
        pid = uia._window_pid(uia._user32(), hwnd)
        protected = not pid or uia._process_elevated(pid, unknown=True)
    except (OSError, AttributeError):
        protected = True
    if protected:
        raise ValueError('I cannot verify that this window runs without administrator rights.')
    with displays.per_monitor_dpi():
        found = uia._with_uia(_read, hwnd, window, wants_value)
    debug_log(f'visible controls: {len(found.controls)}, texts: {len(found.texts)}', 'windows')
    return found
