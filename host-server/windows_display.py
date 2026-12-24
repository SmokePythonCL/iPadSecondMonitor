"""Monitor discovery and resolution on Windows (experimental)."""

from __future__ import annotations

import ctypes
import re
from dataclasses import dataclass

from windows_api import (
    DEVMODEW,
    DISPLAY_DEVICEW,
    DPI_AWARENESS_PER_MONITOR_V2,
    MONITORINFOEXW,
    RECT,
    user32,
    wide_string,
)

MONITORINFOF_PRIMARY = 1
DM_PELSWIDTH = 0x80000
DM_PELSHEIGHT = 0x100000
DM_DISPLAYFREQUENCY = 0x400000
DISP_CHANGE_SUCCESSFUL = 0

_VIRTUAL_ADAPTER_RE = re.compile(r"virtual display|indirect display|iddsample|mttvdd", re.IGNORECASE)


@dataclass(frozen=True)
class Monitor:
    handle: int
    device: str
    adapter: str
    left: int
    top: int
    width: int
    height: int
    is_primary: bool

    @property
    def is_virtual(self) -> bool:
        return _VIRTUAL_ADAPTER_RE.search(self.adapter) is not None


def enable_dpi_awareness() -> None:
    """Work in physical pixels; otherwise scaled monitors report sizes and positions that do not exist."""
    user32().SetProcessDpiAwarenessContext(DPI_AWARENESS_PER_MONITOR_V2)


def _adapter_names() -> dict[str, str]:
    names = {}
    index = 0
    while True:
        device = DISPLAY_DEVICEW(cb=ctypes.sizeof(DISPLAY_DEVICEW))
        if not user32().EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
            return names
        names[wide_string(device.DeviceName)] = wide_string(device.DeviceString)
        index += 1


def list_monitors() -> list[Monitor]:
    adapters = _adapter_names()
    monitors: list[Monitor] = []
    callback_type = ctypes.WINFUNCTYPE(  # type: ignore[attr-defined]
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(RECT), ctypes.c_void_p
    )

    def collect(handle: int, _dc: int, _rect: object, _data: int) -> int:
        info = MONITORINFOEXW(cbSize=ctypes.sizeof(MONITORINFOEXW))
        if user32().GetMonitorInfoW(handle, ctypes.byref(info)):
            area, device = info.rcMonitor, wide_string(info.szDevice)
            monitors.append(
                Monitor(
                    handle=handle,
                    device=device,
                    adapter=adapters.get(device, ""),
                    left=area.left,
                    top=area.top,
                    width=area.right - area.left,
                    height=area.bottom - area.top,
                    is_primary=bool(info.dwFlags & MONITORINFOF_PRIMARY),
                )
            )
        return 1

    callback = callback_type(collect)
    user32().EnumDisplayMonitors(None, None, callback, None)
    return monitors


def choose_monitor(monitors: list[Monitor], requested: str | None, skip: int = 0) -> Monitor | None:
    """Pick the requested monitor, or rank virtual first, then primary. ``skip`` moves down that list."""
    if requested is not None:
        wanted = requested.lower().lstrip("\\.")
        return next((m for m in monitors if m.device.lower().lstrip("\\.") == wanted), None)
    ranked = sorted(monitors, key=lambda m: (not m.is_virtual, not m.is_primary, m.device))
    return ranked[skip % len(ranked)] if ranked else None


def set_virtual_resolution(monitor: Monitor, width: int, height: int) -> bool:
    """Switch a virtual monitor to the iPad's resolution, if its driver offers it."""
    if not monitor.is_virtual or (monitor.width, monitor.height) == (width, height):
        return False
    best: DEVMODEW | None = None
    index = 0
    while True:
        mode = DEVMODEW(dmSize=ctypes.sizeof(DEVMODEW))
        if not user32().EnumDisplaySettingsW(monitor.device, index, ctypes.byref(mode)):
            break
        index += 1
        if (mode.dmPelsWidth, mode.dmPelsHeight) == (width, height):
            if best is None or abs(mode.dmDisplayFrequency - 60) < abs(best.dmDisplayFrequency - 60):
                best = mode
    if best is None:
        print(
            f"[Pantalla] El monitor virtual no ofrece {width}x{height}. Agrégalo en vdd_settings.xml para "
            "aprovechar toda la pantalla del iPad."
        )
        return False
    best.dmFields = DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY
    result = user32().ChangeDisplaySettingsExW(monitor.device, ctypes.byref(best), None, 0, None)
    if result != DISP_CHANGE_SUCCESSFUL:
        print(f"[Pantalla] Windows rechazó la resolución {width}x{height} (código {result}).")
    return result == DISP_CHANGE_SUCCESSFUL


def print_monitors() -> None:
    enable_dpi_awareness()
    for monitor in list_monitors():
        notes = [name for name, on in (("principal", monitor.is_primary), ("virtual", monitor.is_virtual)) if on]
        print(
            f"{monitor.device}  {monitor.width}x{monitor.height}  {monitor.adapter}"
            f"{'  [' + ', '.join(notes) + ']' if notes else ''}"
        )
