"""Marked physical input and privacy-preserving detection of user activity."""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as w
from functools import cached_property
from itertools import islice
import math
import queue
import threading
import time
from typing import Callable
import unicodedata

from ...debug import debug_log
from . import displays, input_control
from ._bounded import ActionOutcomeUnknown
from .input_control import _Input, _InputUnion, _KeyboardInput, _MouseInput

INPUT_MARK = 0x4A525653
_BUTTONS = {'left': 2, 'right': 8, 'middle': 32}
_MOVE = 0x8000 | 0x4000 | 1  # ABSOLUTE | VIRTUALDESK | MOVE


class InputBlocked(Exception):
    """Windows refused or clipped the requested input."""


def _mouse(flags, x=0, y=0, data=0):
    return _Input(0, _InputUnion(mi=_MouseInput(x, y, data, flags, 0, INPUT_MARK)))


def _key(vk, scan=0, flags=0):
    return _Input(1, _InputUnion(ki=_KeyboardInput(vk, scan, flags, 0, INPUT_MARK)))


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


class _Windows:
    @cached_property
    def user(self):
        user = ct.WinDLL('user32', use_last_error=True)
        _bind(user, 'SendInput', w.UINT, w.UINT, ct.POINTER(_Input), ct.c_int)
        _bind(user, 'GetCursorPos', w.BOOL, ct.POINTER(w.POINT))
        _bind(user, 'SetCursorPos', w.BOOL, ct.c_int, ct.c_int)
        _bind(user, 'MonitorFromPoint', w.HANDLE, w.POINT, w.DWORD)
        _bind(user, 'GetSystemMetrics', ct.c_int, ct.c_int)
        return user

    def bounds(self, x, y):
        if not (-2**31 <= x < 2**31 and -2**31 <= y < 2**31
                and self.user.MonitorFromPoint(w.POINT(x, y), 0)):
            raise ValueError('Point outside all monitors.')
        return tuple(self.user.GetSystemMetrics(i) for i in range(76, 80))

    def send(self, events):
        batch = (_Input * len(events))(*events)
        return self.user.SendInput(len(batch), batch, ct.sizeof(_Input))

    def cursor(self):
        point = w.POINT()
        if not self.user.GetCursorPos(ct.byref(point)):
            raise InputBlocked('Cannot verify pointer position.')
        return point.x, point.y

    def correct(self, x, y):
        if not self.user.SetCursorPos(x, y):
            raise InputBlocked('Cannot position the pointer.')

    def watch(self, events, ready):
        _hooks(self.user, events, ready)


_backend = _Windows()
_lock = threading.RLock()
_held = {}


def _send(events):
    """Track only the prefix Windows accepted, including incomplete Unicode pairs."""
    with _lock:
        sent = _backend.send(events)
        for item in events[:sent]:
            if item.type:
                key = item.union.ki
                identity = (key.wVk, key.wScan)
                if key.dwFlags & 2:
                    _held.pop(identity, None)
                else:
                    _held[identity] = _key(*identity, key.dwFlags | 2)
            else:
                flags = item.union.mi.dwFlags
                if flags in _BUTTONS.values():
                    _held[flags] = _mouse(flags << 1)
                else:
                    _held.pop(flags >> 1, None)
        if sent != len(events):
            debug_log('Windows blocked input.', 'windows')
            raise InputBlocked('Windows refused input.')


def release_all():
    """Retry outstanding releases independently if Windows blocks one."""
    with _lock:
        for event in reversed(list(_held.values())):
            try:
                _send([event])
            except (InputBlocked, OSError):
                debug_log('Windows refused an input release.', 'windows')


def _balanced(events, stop=None):
    with _lock:
        if stop is not None and stop.is_set():
            return False
        try:
            _send(events)
            return True
        finally:
            release_all()


def _position(x, y, bounds, stop=None):
    left, top, width, height = bounds
    # Aim at each pixel's centre in the 16-bit absolute coordinate space.
    dx = ((x - left) * 65536 + 32768) // width
    dy = ((y - top) * 65536 + 32768) // height
    if stop is not None and stop.is_set():
        return
    _send([_mouse(_MOVE, dx, dy)])
    if math.dist(_backend.cursor(), (x, y)) > 1:
        if stop is not None and stop.is_set():
            return
        _backend.correct(x, y)
        if math.dist(_backend.cursor(), (x, y)) > 1:
            raise InputBlocked('Pointer position is constrained.')


@contextmanager
def return_pointer(destination):
    """Restore only a pointer left at the action's destination. A user's move always wins."""
    with displays.per_monitor_dpi():
        original = _backend.cursor()
        try:
            yield
        finally:
            try:
                if math.dist(_backend.cursor(), destination) <= 1:
                    _position(*original, _backend.bounds(*original))
            except (InputBlocked, OSError, ValueError):
                debug_log("Could not return the pointer.", "windows")


def move(x, y, stop=None):
    with displays.per_monitor_dpi():
        _position(x, y, _backend.bounds(x, y), stop)


def click(x, y, button='left', count=1, *, stop=None):
    if button not in _BUTTONS or type(count) is not int or not 1 <= count <= 3:
        raise ValueError('Invalid mouse button or click count.')
    down = _BUTTONS[button]
    move(x, y, stop)
    _balanced([_mouse(down), _mouse(down << 1)] * count, stop)


def drag(x1, y1, x2, y2, stop=None):
    with displays.per_monitor_dpi():
        start = _backend.bounds(x1, y1)
        end = _backend.bounds(x2, y2)
        if stop is not None and stop.is_set():
            return
        _position(x1, y1, start, stop)
        try:
            if stop is not None and stop.is_set():
                return
            _send([_mouse(2)])
            if stop is None or not stop.is_set():
                _position(x2, y2, end, stop)
            _send([_mouse(4)])
        finally:
            release_all()


def scroll(x, y, notches_down=0, notches_right=0, *, stop=None):
    move(x, y, stop)
    events = [_mouse(flag, data=120 * amount)
              for flag, amount in ((0x800, -notches_down), (0x1000, notches_right)) if amount]
    if events and (stop is None or not stop.is_set()):
        _send(events)


def type_text(text, stop=None, chunk=24) -> int:
    """Type in batches, asking ``stop`` before each. Returns how many characters went. Once some have, whatever
    ``stop`` or Windows raises is an ``ActionOutcomeUnknown``."""
    if chunk < 1:
        raise ValueError('Chunk size must be positive.')
    chars = (ch for ch in text if ch in '\n\t' or unicodedata.category(ch) not in ('Cc', 'Cs'))
    sent = 0
    while part := list(islice(chars, chunk)):
        events = []
        for ch in part:
            if ch in '\n\t':
                vk = 13 if ch == '\n' else 9
                events.extend((_key(vk), _key(vk, flags=2)))
            else:
                data = ch.encode('utf-16-le')
                for index in range(0, len(data), 2):
                    unit = int.from_bytes(data[index:index + 2], 'little')
                    events.extend((_key(0, unit, 4), _key(0, unit, 6)))
        try:
            if stop is not None and stop.is_set() or not _balanced(events, stop):
                break
        except Exception as exc:
            if sent:
                raise ActionOutcomeUnknown('Typing was interrupted.') from exc
            raise
        sent += len(part)
    return sent


def press(chord, *, stop=None):
    table = input_control._table()
    keys = [(table['keys'][k], int(k in table['extended'])) for k in input_control.parse_chord(chord)]
    _balanced([_key(vk, flags=flag) for vk, flag in keys]
              + [_key(vk, flags=flag | 2) for vk, flag in reversed(keys)], stop)


class _MouseHook(ct.Structure):
    _fields_ = [('point', w.POINT), ('data', w.DWORD), ('flags', w.DWORD),
                ('time', w.DWORD), ('extra', ct.c_size_t)]


class _KeyHook(ct.Structure):
    _fields_ = [('vk', w.DWORD), ('scan', w.DWORD), ('flags', w.DWORD),
                ('time', w.DWORD), ('extra', ct.c_size_t)]


def _physical(message, flags, mark, vk):
    if mark == INPUT_MARK:
        return False
    if message in (0x100, 0x104):  # WM_KEYDOWN, WM_SYSKEYDOWN
        return not flags & 0x12 and vk != 27
    return message in (0x200, 0x201, 0x204, 0x207, 0x20a, 0x20b, 0x20e) and not flags & 3


class _Motion:
    def __init__(self):
        self.points = deque()
        self.total = 0.0

    def moved(self, x, y, now):
        while self.points and now - self.points[0][0] > 0.25:
            self.points.popleft()
            if self.points:
                self.total -= self.points[0][2]
        distance = math.dist(self.points[-1][1], (x, y)) if self.points else 0
        self.points.append((now, (x, y), distance))
        self.total += distance
        return self.total > 10


def _hooks(user, events, ready):
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    thread_id = _bind(kernel, 'GetCurrentThreadId', w.DWORD)()
    module = _bind(kernel, 'GetModuleHandleW', w.HMODULE, w.LPCWSTR)(None)
    proc = ct.WINFUNCTYPE(ct.c_ssize_t, ct.c_int, w.WPARAM, w.LPARAM)
    install = _bind(user, 'SetWindowsHookExW', w.HANDLE, ct.c_int, proc, w.HMODULE, w.DWORD)
    remove = _bind(user, 'UnhookWindowsHookEx', w.BOOL, w.HANDLE)
    forward = _bind(user, 'CallNextHookEx', ct.c_ssize_t, w.HANDLE, ct.c_int, w.WPARAM, w.LPARAM)
    post = _bind(user, 'PostThreadMessageW', w.BOOL, w.DWORD, w.UINT, w.WPARAM, w.LPARAM)
    get = _bind(user, 'GetMessageW', ct.c_int, ct.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
    peek = _bind(user, 'PeekMessageW', w.BOOL, ct.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)

    foreground = _bind(user, 'GetForegroundWindow', w.HWND)
    window_at = _bind(user, 'WindowFromPoint', w.HWND, w.POINT)
    ancestor = _bind(user, 'GetAncestor', w.HWND, w.HWND, w.UINT)

    @proc
    def callback(code, message, address):
        try:
            if code == 0:
                keyboard = message < 0x200
                data = (_KeyHook if keyboard else _MouseHook).from_address(address)
                if _physical(message, data.flags, data.extra, data.vk if keyboard else 0):
                    # A move towards the active confirmation belongs to it. A click or wheel
                    # belongs to the window under the pointer, even if the dialog has focus.
                    hwnd = foreground() if keyboard or message == 0x200 else ancestor(window_at(data.point), 2)
                    motion = (data.point.x, data.point.y, time.monotonic()) if message == 0x200 else None
                    events.put((hwnd or 0, motion))
                elif message == 0x200:
                    events.put(False)  # Discard movement across an injected jump.
        except Exception:
            pass  # Hook errors must never interfere with the user's input.
        return forward(None, code, message, address)

    msg = w.MSG()
    peek(ct.byref(msg), None, 0, 0, 0)  # Create the thread queue before publishing the stop function.
    handles = []
    try:
        for hook in (14, 13):
            handle = install(hook, callback, module, 0)
            if not handle:
                raise ct.WinError(ct.get_last_error())
            handles.append(handle)
        ready(lambda: post(thread_id, 0x12, 0, 0))
        while get(ct.byref(msg), None, 0, 0) > 0:
            pass  # Windows dispatches low-level hooks inside GetMessage.
    finally:
        for handle in handles:
            remove(handle)


class InputWatcher:
    """Notify off the hook thread. Only window handles and movement samples cross the queue."""

    def __init__(self, on_user_input: Callable[[int], None]):
        self._notify = on_user_input
        self._thread = self._consumer = self._quit = None
        self._stopped = threading.Event()

    @property
    def alive(self):
        return bool(self._quit and not self._stopped.is_set() and self._thread.is_alive()
                    and self._consumer.is_alive())

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return self.alive
        events = queue.SimpleQueue()
        ready = threading.Event()
        stopped = self._stopped = threading.Event()
        self._quit = None

        def installed(quit_loop):
            self._quit = quit_loop
            ready.set()
            if stopped.is_set():
                quit_loop()

        def listen():
            try:
                _backend.watch(events, installed)
            except OSError:
                debug_log('Input hooks unavailable.', 'windows')
            finally:
                stopped.set()
                events.put(None)
                ready.set()

        def consume():
            motion = _Motion()
            while not stopped.is_set():
                event = events.get()
                if event is None:
                    return
                if event is False:
                    motion = _Motion()
                    continue
                hwnd, movement = event
                if movement is None or motion.moved(*movement):
                    try:
                        self._notify(hwnd)
                    except Exception:
                        debug_log('Input notification failed.', 'windows')
                        self.stop()
                        return

        self._consumer = threading.Thread(target=consume, name='input-activity', daemon=True)
        self._thread = threading.Thread(target=listen, name='input-hooks', daemon=True)
        self._consumer.start()
        self._thread.start()
        if ready.wait(2) and self.alive:
            return True
        self.stop()
        return False

    def stop(self):
        self._stopped.set()
        if self._quit and self._thread.is_alive():
            self._quit()
        for thread in (self._thread, self._consumer):
            if thread and thread is not threading.current_thread():
                thread.join(0.5)

