"""
Windows only helpers for desktop overlay windows (the orb, ``pointer_ring``, ``autopilot_overlay``).

- ``fullscreen_monitor_rect`` and ``fullscreen_covers``: the monitor a full-screen
  foreground app covers, so games and full-screen video are left alone.
- ``make_never_activate``: marks an overlay window so Windows never activates it.
- ``exclude_from_capture``: excludes an overlay window from screen captures.
- ``client_area_animations_enabled``: reads the Windows "show animations" preference.
- ``monitor_rects``: lists monitors with their native physical rects and device names.

Every call fails safe: on any other platform, or if a Windows API call fails,
it reports no full-screen app, no monitors, animations enabled, and leaves the
window as Qt made it.
"""

from __future__ import annotations

import sys
from typing import List, Optional, Tuple

from jarvis.debug import debug_log

# The desktop and taskbar can be the foreground window and cover a monitor.
_SHELL_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})
_MONITOR_DEFAULTTONULL = 0
_MONITORINFOF_PRIMARY = 0x1
_GWL_EXSTYLE = -20
_WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x11
_SPI_GETCLIENTAREAANIMATION = 0x1042

MonitorRecord = Tuple[str, Tuple[int, int, int, int], Tuple[int, int, int, int], bool]


def make_never_activate(hwnd: int) -> bool:
    """Add ``WS_EX_NOACTIVATE`` to window ``hwnd``; returns whether the style is now set."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        # A private handle, so these prototypes never leak into other users of ``windll.user32``.
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        style = user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE)
        if not style & _WS_EX_NOACTIVATE:
            user32.SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, style | _WS_EX_NOACTIVATE)
        return bool(user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) & _WS_EX_NOACTIVATE)
    except Exception as exc:
        debug_log(f"could not mark overlay window as never-activate: {exc}", "desktop")
        return False


def fullscreen_monitor_rect() -> Optional[Tuple[int, int, int, int]]:
    """Native ``(left, top, right, bottom)`` of the monitor a full-screen foreground app covers, or ``None``.

    A maximised window is not full screen: it leaves the taskbar visible.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        # A private handle, so these prototypes never leak into other users of ``windll.user32``.
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, name, 64)
        if name.value in _SHELL_CLASSES or user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        monitor = user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONULL)
        if not monitor:
            return None
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        m = info.rcMonitor
        if rect.left <= m.left and rect.top <= m.top and rect.right >= m.right and rect.bottom >= m.bottom:
            return (m.left, m.top, m.right, m.bottom)
        return None
    except Exception as exc:
        debug_log(f"full-screen check failed: {exc}", "desktop")
        return None


def fullscreen_covers(x: int, y: int, width: int, height: int, dpr: float) -> bool:
    """Whether a full-screen app covers the screen with this logical geometry and device pixel ratio.

    Qt keeps a screen's native top-left and scales only its size, which is how the two are matched.
    """
    busy = fullscreen_monitor_rect()
    if busy is None:
        return False
    native = (x, y, x + round(width * dpr), y + round(height * dpr))
    return all(abs(a - b) <= 2 for a, b in zip(native, busy))


def exclude_from_capture(hwnd: int) -> bool:
    """Exclude window ``hwnd`` from screen captures using ``WDA_EXCLUDEFROMCAPTURE``.

    Returns ``True`` when Windows accepts the request, ``False`` otherwise.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        return bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
    except Exception as exc:
        debug_log(f"capture exclusion call failed ({type(exc).__name__})", "desktop")
        return False


def client_area_animations_enabled() -> bool:
    """Whether Windows client-area animations are turned on (``True`` when unavailable)."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SystemParametersInfoW.argtypes = [
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        user32.SystemParametersInfoW.restype = wintypes.BOOL
        enabled = wintypes.BOOL(True)
        if not user32.SystemParametersInfoW(_SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(enabled), 0):
            return True
        return bool(enabled.value)
    except Exception as exc:
        debug_log(f"animation preference read failed ({type(exc).__name__})", "desktop")
        return True


def monitor_rects() -> List[MonitorRecord]:
    """Enumerate monitors as ``(device_name, physical_rect, work_rect, is_primary)``.

    Rectangles are native ``(left, top, right, bottom)`` virtual-desktop pixels.
    Returns ``[]`` off Windows or if enumeration fails.
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL

        monitor_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )
        user32.EnumDisplayMonitors.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            monitor_proc,
            wintypes.LPARAM,
        ]
        user32.EnumDisplayMonitors.restype = wintypes.BOOL

        records: List[MonitorRecord] = []

        @monitor_proc
        def _collect(hmonitor, _hdc, _lprect, _lparam):
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                m, w = info.rcMonitor, info.rcWork
                records.append((
                    info.szDevice,
                    (int(m.left), int(m.top), int(m.right), int(m.bottom)),
                    (int(w.left), int(w.top), int(w.right), int(w.bottom)),
                    bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                ))
            return True

        if not user32.EnumDisplayMonitors(None, None, _collect, 0):
            return []
        return records
    except Exception as exc:
        debug_log(f"monitor enumeration failed ({type(exc).__name__})", "desktop")
        return []
