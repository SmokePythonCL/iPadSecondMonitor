"""Win32 structures and calls used by the experimental Windows backend.

Field widths are spelled out instead of taken from ctypes.wintypes, so the layouts can be checked on
any platform.
"""

from __future__ import annotations

import ctypes
from ctypes import c_int16, c_int32, c_uint16, c_uint32, c_uint64, c_void_p
from typing import Any


class POINT(ctypes.Structure):
    _fields_ = [("x", c_int32), ("y", c_int32)]


class RECT(ctypes.Structure):
    _fields_ = [("left", c_int32), ("top", c_int32), ("right", c_int32), ("bottom", c_int32)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", c_uint32),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", c_uint32),
        ("szDevice", c_uint16 * 32),
    ]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [
        ("cb", c_uint32),
        ("DeviceName", c_uint16 * 32),
        ("DeviceString", c_uint16 * 128),
        ("StateFlags", c_uint32),
        ("DeviceID", c_uint16 * 128),
        ("DeviceKey", c_uint16 * 128),
    ]


class DEVMODEW(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName", c_uint16 * 32),
        ("dmSpecVersion", c_uint16),
        ("dmDriverVersion", c_uint16),
        ("dmSize", c_uint16),
        ("dmDriverExtra", c_uint16),
        ("dmFields", c_uint32),
        ("dmPosition", POINT),
        ("dmDisplayOrientation", c_uint32),
        ("dmDisplayFixedOutput", c_uint32),
        ("dmColor", c_int16),
        ("dmDuplex", c_int16),
        ("dmYResolution", c_int16),
        ("dmTTOption", c_int16),
        ("dmCollate", c_int16),
        ("dmFormName", c_uint16 * 32),
        ("dmLogPixels", c_uint16),
        ("dmBitsPerPel", c_uint32),
        ("dmPelsWidth", c_uint32),
        ("dmPelsHeight", c_uint32),
        ("dmDisplayFlags", c_uint32),
        ("dmDisplayFrequency", c_uint32),
        ("dmReserved", c_uint32 * 8),
    ]


class POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", c_uint32),
        ("pointerId", c_uint32),
        ("frameId", c_uint32),
        ("pointerFlags", c_uint32),
        ("sourceDevice", c_void_p),
        ("hwndTarget", c_void_p),
        ("ptPixelLocation", POINT),
        ("ptHimetricLocation", POINT),
        ("ptPixelLocationRaw", POINT),
        ("ptHimetricLocationRaw", POINT),
        ("dwTime", c_uint32),
        ("historyCount", c_uint32),
        ("InputData", c_int32),
        ("dwKeyStates", c_uint32),
        ("PerformanceCount", c_uint64),
        ("ButtonChangeType", c_int32),
    ]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", c_uint32),
        ("touchMask", c_uint32),
        ("rcContact", RECT),
        ("rcContactRaw", RECT),
        ("orientation", c_uint32),
        ("pressure", c_uint32),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", c_int32),
        ("dy", c_int32),
        ("mouseData", c_uint32),
        ("dwFlags", c_uint32),
        ("time", c_uint32),
        ("dwExtraInfo", c_void_p),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", c_uint16),
        ("wScan", c_uint16),
        ("dwFlags", c_uint32),
        ("time", c_uint32),
        ("dwExtraInfo", c_void_p),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", c_uint32), ("union", _INPUTUNION)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MAX_BATCH = 512

DPI_AWARENESS_PER_MONITOR_V2 = -4
_user32: Any = None


def user32() -> Any:
    """Return user32.dll with the signatures that ctypes would otherwise truncate on 64-bit."""
    global _user32
    if _user32 is None:
        dll = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        dll.SetProcessDpiAwarenessContext.argtypes = [c_void_p]
        dll.GetMonitorInfoW.argtypes = [c_void_p, c_void_p]
        dll.EnumDisplayMonitors.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p]
        dll.EnumDisplayDevicesW.argtypes = [ctypes.c_wchar_p, c_uint32, c_void_p, c_uint32]
        dll.EnumDisplaySettingsW.argtypes = [ctypes.c_wchar_p, c_uint32, c_void_p]
        dll.ChangeDisplaySettingsExW.argtypes = [ctypes.c_wchar_p, c_void_p, c_void_p, c_uint32, c_void_p]
        dll.SendInput.argtypes = [c_uint32, c_void_p, ctypes.c_int]
        dll.InjectTouchInput.argtypes = [c_uint32, c_void_p]
        dll.VkKeyScanW.argtypes = [ctypes.c_wchar]
        dll.VkKeyScanW.restype = c_int16
        dll.MessageBoxW.argtypes = [c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, c_uint32]
        _user32 = dll
    return _user32


def last_error() -> int:
    return ctypes.get_last_error()  # type: ignore[attr-defined]


def wide_string(buffer: Any) -> str:
    """Decode a fixed-size UTF-16 field."""
    return bytes(buffer).decode("utf-16-le").split("\0", 1)[0]


def send_input(*events: INPUT) -> None:
    """Inject events in order, in batches small enough for the system queue."""
    for start in range(0, len(events), MAX_BATCH):
        chunk = events[start : start + MAX_BATCH]
        batch = (INPUT * len(chunk))(*chunk)
        if user32().SendInput(len(chunk), batch, ctypes.sizeof(INPUT)) != len(chunk):
            raise OSError(f"SendInput fue bloqueado (error {last_error()})")
