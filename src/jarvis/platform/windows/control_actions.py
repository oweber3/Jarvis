"""Physical point and focus inspection, and pattern-only actions on a freshly resolved control."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import queue
import threading
import time

from ...debug import debug_log
from . import displays, ui_automation as uia, visible_controls
from ._bounded import ActionOutcomeUnknown, WorkerUnavailable

# Share the list's password checks, plus RuntimeId, ClassName and NativeWindowHandle.
_PROPERTIES = (*visible_controls._CACHED.values(), 30000, 30012, 30020)
_SLOTS = threading.BoundedSemaphore(8)
_TIMEOUT = 3.0
_MAX_PARENTS = 40


@dataclass(frozen=True)
class Element:
    kind: str
    name: str
    rect: tuple[int, int, int, int]
    password: bool
    enabled: bool
    automation_id: str
    in_document: bool
    runtime_id: tuple = ()
    class_name: str = ""
    state: str = ""


@dataclass(frozen=True)
class Listed:
    hwnd: int
    kind: str
    name: str
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class Hit:
    hwnd: int
    pid: int
    process: str
    elevated: bool
    chain: tuple[Element, ...]
    complete: bool = True  # the chain reaches the window, so what is not in it is not there
    listed: Listed | None = None  # only a UI Automation pattern can act on this evidence

    def find(self, kind, name) -> Element | None:
        return next((e for e in self.chain if e.kind == kind and e.name == name), None)


def _native_window(point):
    import win32gui
    return win32gui.GetForegroundWindow() if point is None else win32gui.WindowFromPoint(point)


def _window(hwnd):
    import psutil
    import pywintypes
    import win32api
    import win32gui
    import win32process
    import win32security

    root = win32gui.GetAncestor(hwnd, 2)  # GA_ROOT
    pid = win32process.GetWindowThreadProcessId(root)[1]
    try:
        process = Path(psutil.Process(pid).name()).stem
    except (psutil.Error, OSError):
        process = ''
    try:
        handle = win32api.OpenProcess(0x1000, False, pid)
        try:
            token = win32security.OpenProcessToken(handle, 8)
            try:
                elevation = win32security.GetTokenInformation(token, win32security.TokenElevation)
            finally:
                token.Close()
        finally:
            handle.Close()
    except (pywintypes.error, OSError):
        elevation = None
    return root, pid, process, elevation != 0


def _listed_nodes(client, cache, target):
    """Match a unique control in this window, without inspecting anything covering it."""
    cache.TreeScope = client.m.TreeScope_Subtree
    cache.TreeFilter = client.uia.ControlViewCondition
    root = client.uia.ElementFromHandleBuildCache(target.hwnd, cache)
    if uia._cached(root, 30020) != target.hwnd:
        return []
    found = []
    stack = [(root, ())]
    remaining = visible_controls.MAX_NODES
    while stack:
        node, parents = stack.pop()
        remaining -= 1
        if uia.cached_password(client, node):
            continue
        if (uia.CONTROL_TYPES.get(uia._cached(node, 30003)) == target.kind
                and not uia._cached(node, 30022, False)):
            box = node.CachedBoundingRectangle
            if ((box.left, box.top, box.right, box.bottom) == target.rect and
                    visible_controls.listed_name(uia._cached(node, 30005), uia._cached(node, 30011)) == target.name):
                if found:
                    return []
                found = [node, *parents]
        children = node.GetCachedChildren()
        if children and children.Length:
            if len(parents) >= visible_controls.MAX_DEPTH or children.Length + len(stack) > remaining:
                return []
            ancestors = (node, *parents)
            stack.extend((children.GetElement(i), ancestors) for i in range(children.Length))
    return found


def _inspect(client, point):
    cache = client.uia.CreateCacheRequest()
    for prop in _PROPERTIES:
        cache.AddProperty(prop)
    listed = point if isinstance(point, Listed) else None
    if listed:
        nodes = _listed_nodes(client, cache, listed)
        hwnd = listed.hwnd
        kinds = [uia.CONTROL_TYPES.get(uia._cached(n, 30003), 'custom') for n in nodes]
    else:
        if point is None:
            node = client.uia.GetFocusedElementBuildCache(cache)
        else:
            node = client.uia.ElementFromPointBuildCache(client.m.tagPOINT(*point), cache)
        nodes = []
        kinds = []
        hwnd = 0
        while node:
            kind = uia.CONTROL_TYPES.get(uia._cached(node, 30003), 'custom')
            nodes.append(node)
            kinds.append(kind)
            hwnd = hwnd or uia._cached(node, 30020, 0)
            if kind == 'window' or len(nodes) == _MAX_PARENTS:
                break
            node = client.walker.GetParentElementBuildCache(node, cache)
    if not nodes:
        return None, ()
    hwnd = hwnd or _native_window(point)
    if not hwnd:
        return None, ()
    window = _window(hwnd)
    complete = kinds[-1] == 'window'
    chain = []
    for index, node in enumerate(nodes):
        box = node.CachedBoundingRectangle
        password = uia.cached_password(client, node)
        chain.append(Element(kinds[index], '' if password else str(uia._cached(node, 30005, '')),
                             (box.left, box.top, box.right, box.bottom), password,
                             bool(uia._cached(node, 30010, False)), str(uia._cached(node, 30011, '')),
                             'document' in kinds[index:], tuple(uia._cached(node, 30000, ()) or ()),
                             str(uia._cached(node, 30012, '')), visible_controls._state(node, kinds[index])))
    return Hit(*window, tuple(chain), complete, listed), nodes


def _perform(client, hit, nodes, expected, kind, name, action, text, send):
    if hit is None or hit != expected:
        return 'changed'
    if hit.elevated or any(e.password for e in hit.chain):
        raise ValueError('Protected control or elevated window.')
    target = hit.find(kind, name)
    if not target or not target.enabled:
        return 'changed'
    index = hit.chain.index(target)
    node = nodes[index]
    if action == 'click':
        order = ['invoke', 'toggle', 'selectionitem', 'expandcollapse']
        if kind in ('tabitem', 'listitem', 'treeitem'):
            order.insert(0, order.pop(2))
        for pattern in order:
            obj = client.pattern(node, pattern)
            if not obj:
                continue
            if pattern == 'invoke':
                return send(obj.Invoke, invoke=True)
            if pattern == 'toggle':
                return send(obj.Toggle)
            if pattern == 'selectionitem':
                return send(obj.Select)
            return send(obj.Collapse if obj.CurrentExpandCollapseState in (1, 2) else obj.Expand)
    elif action in ('set_text', 'fill_empty'):
        if uia.cached_password(client, node, for_text=True):
            raise ValueError('Text requires an explicit non-password field.')
        if not isinstance(text, str):
            raise ValueError('Text is required.')
        value = client.pattern(node, 'value')
        if value and not value.CurrentIsReadOnly:
            # ValuePattern replaces the whole field. An insertion cannot discard existing text.
            if action == 'fill_empty' and value.CurrentValue != '':
                return 'unsupported'
            return send(value.SetValue, text)
    elif action in ('scroll_down', 'scroll_up'):
        for ancestor in nodes[index:]:
            scroll = client.pattern(ancestor, 'scroll')
            if scroll:
                return send(scroll.Scroll, *uia._SCROLL[action[7:]])
    else:
        raise ValueError('Unknown control action.')
    return 'unsupported'


def _run(point, request=None, stop=None):
    """Bound each COM apartment, returning plain values before COM teardown.

    The dispatch deadline prevents a stalled lookup from acting after the caller
    gives up. A modal Invoke can retain its apartment until the dialog closes.
    """
    if not _SLOTS.acquire(blocking=False):
        raise WorkerUnavailable('Control workers are busy.')
    results = queue.SimpleQueue()
    deadline = time.monotonic() + _TIMEOUT

    def send(method, *args, invoke=False):
        if time.monotonic() >= deadline:
            raise TimeoutError('Control lookup expired.')
        if stop is not None and stop.is_set():
            return 'stopped'
        if time.monotonic() >= deadline:
            raise TimeoutError('Control verification expired.')
        if invoke:
            results.put(('invoke', time.monotonic()))
        method(*args)
        return 'done'

    def perform(client):
        hit, nodes = _inspect(client, point)
        result = hit if request is None else _perform(client, hit, nodes, *request, send)
        results.put(('result', result))

    def worker():
        try:
            with displays.per_monitor_dpi():
                uia._with_uia(perform)
        except BaseException as exc:
            results.put(('error', exc))
        finally:
            _SLOTS.release()

    try:
        threading.Thread(target=worker, name='windows-control', daemon=True).start()
    except BaseException:
        _SLOTS.release()
        raise
    invoking = False
    while True:
        try:
            status, result = results.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            if invoking:
                debug_log('UI Automation Invoke is still pending.', 'windows')
                raise ActionOutcomeUnknown('UI Automation Invoke is still pending.') from None
            debug_log('Control lookup or action timed out.', 'windows')
            if request is not None:
                raise ActionOutcomeUnknown('Control action timed out.') from None
            raise TimeoutError('Control lookup timed out.') from None
        if status == 'error':
            raise result
        if status == 'result':
            return result
        invoking = True
        deadline = result + 0.4


def listed_hit(hwnd, kind, name, rect) -> Hit | None:
    return _run(Listed(hwnd, kind, name, rect))


def hit_test(x, y) -> Hit | None:
    return _run((x, y))


def focused() -> Hit | None:
    return _run(None)


def act(x, y, expected: Hit, kind, name, action, text=None, stop=None) -> str:
    """``done``, ``changed`` (no such control there any more), ``unsupported`` or ``stopped`` (``stop`` was set
    before anything was done)."""
    return _run(expected.listed or (x, y), (expected, kind, name, action, text), stop)
