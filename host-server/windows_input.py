"""Touch, pointer and keyboard injection on Windows (experimental)."""

from __future__ import annotations

import ctypes
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from hid_keys import HID_TO_SCANCODE
from protocol import TOUCH_DOWN, TOUCH_MOVE, TOUCH_RIGHT_CLICK, TOUCH_SCROLL, TOUCH_UP
from windows_api import (
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYBDINPUT,
    MOUSEINPUT,
    POINTER_TOUCH_INFO,
    RECT,
    last_error,
    send_input,
    user32,
)
from windows_display import Monitor

MAX_CONTACTS = 10
TOUCH_FEEDBACK_NONE = 3
PT_TOUCH = 2
POINTER_INRANGE = 0x2
POINTER_INCONTACT = 0x4
POINTER_DOWN = 0x10000
POINTER_UPDATE = 0x20000
POINTER_UP = 0x40000
TOUCH_MASK_CONTACTAREA = 0x1
CONTACT_RADIUS_PX = 4
# Windows cancels contacts that stop reporting, so a finger held still has to be repeated
CONTACT_REFRESH_S = 0.05

MOUSE_MOVE = 0x0001
MOUSE_LEFTDOWN = 0x0002
MOUSE_LEFTUP = 0x0004
MOUSE_RIGHTDOWN = 0x0008
MOUSE_RIGHTUP = 0x0010
MOUSE_WHEEL = 0x0800
MOUSE_HWHEEL = 0x1000
MOUSE_VIRTUALDESK = 0x4000
MOUSE_ABSOLUTE = 0x8000
WHEEL_PER_STEP = 40.0
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

KEY_EXTENDED = 0x0001
KEY_UP = 0x0002
KEY_UNICODE = 0x0004
KEY_SCANCODE = 0x0008
REPEAT_DELAY_S = 0.4
REPEAT_INTERVAL_S = 0.033
MODIFIER_USAGES = range(0xE0, 0xE8)
SHORTCUT_USAGES = {0xE0, 0xE2, 0xE3, 0xE4, 0xE7}  # Every modifier except Shift and AltGr
CONTROL_VKS = {"\n": 0x0D, "\r": 0x0D, "\t": 0x09, "\b": 0x08}


class _Ticker:
    """Calls ``tick`` periodically from its own thread until closed."""

    def __init__(self, name: str, interval: float, tick: Callable[[], None]) -> None:
        self._stop = threading.Event()
        self._interval = interval
        self._tick = tick
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self._tick()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(1.0)


class WindowsInput:
    """Multitouch through touch injection; pointer mode, right-click and scroll through SendInput."""

    def __init__(self, monitor: Monitor) -> None:
        self._monitor = monitor
        self._lock = threading.Lock()
        self._contacts: dict[int, tuple[int, int]] = {}
        self._last_injection = 0.0
        self._left_is_down = False
        # Windows only accepts updates of a contact from the thread that put it down
        self._touch_thread = ThreadPoolExecutor(1, thread_name_prefix="touch-inject")
        self._touch_ready = self._touch_thread.submit(self._initialize_touch).result()
        self._ticker = _Ticker("touch-refresh", CONTACT_REFRESH_S, self._refresh_contacts)

    @staticmethod
    def _initialize_touch() -> bool:
        if user32().InitializeTouchInjection(MAX_CONTACTS, TOUCH_FEEDBACK_NONE):
            return True
        print(f"[Input] ❌ Windows no permite inyectar toques (error {last_error()}).")
        return False

    def _pixel(self, nx: float, ny: float) -> tuple[int, int]:
        monitor = self._monitor
        x = min(max(int(nx * monitor.width), 0), monitor.width - 1)
        y = min(max(int(ny * monitor.height), 0), monitor.height - 1)
        return monitor.left + x, monitor.top + y

    def handle_multitouch(self, slot: int, phase: int, nx: float, ny: float) -> None:
        if not self._touch_ready or not 0 <= slot < MAX_CONTACTS:
            return
        with self._lock:
            if phase == TOUCH_DOWN and slot not in self._contacts:
                self._contacts[slot] = self._pixel(nx, ny)
                self._inject({slot: POINTER_INRANGE | POINTER_INCONTACT | POINTER_DOWN})
            elif phase == TOUCH_MOVE and slot in self._contacts:
                self._contacts[slot] = self._pixel(nx, ny)
                self._inject({})
            elif phase == TOUCH_UP and slot in self._contacts:
                self._lift(slot)

    def _lift(self, slot: int) -> None:
        # Windows rejects an UP that is not where the contact last was
        self._inject({slot: POINTER_UP})
        self._contacts.pop(slot, None)

    def _inject(self, changes: dict[int, int]) -> None:
        """Report one frame. Every active contact must be in it, even the ones that did not change."""
        if not self._contacts:
            return
        frame = (POINTER_TOUCH_INFO * len(self._contacts))()
        for entry, (slot, (x, y)) in zip(frame, self._contacts.items()):
            info = entry.pointerInfo
            info.pointerType = PT_TOUCH
            info.pointerId = slot
            info.pointerFlags = changes.get(slot, POINTER_INRANGE | POINTER_INCONTACT | POINTER_UPDATE)
            info.ptPixelLocation.x, info.ptPixelLocation.y = x, y
            entry.touchMask = TOUCH_MASK_CONTACTAREA
            radius = CONTACT_RADIUS_PX
            entry.rcContact = RECT(x - radius, y - radius, x + radius, y + radius)
        self._last_injection = time.monotonic()
        error = self._touch_thread.submit(self._send_frame, frame).result()
        if error is not None:
            # Windows has already cancelled every contact; keeping them would fail all later frames
            self._contacts.clear()
            raise OSError(f"InjectTouchInput falló (error {error})")

    @staticmethod
    def _send_frame(frame: ctypes.Array) -> int | None:
        return None if user32().InjectTouchInput(len(frame), frame) else last_error()

    def _refresh_contacts(self) -> None:
        with self._lock:
            if self._contacts and time.monotonic() - self._last_injection >= CONTACT_REFRESH_S:
                try:
                    self._inject({})
                except OSError as exc:
                    print(f"[Input] {exc}")

    def handle_event(self, ev_type: int, nx: float, ny: float) -> None:
        if ev_type == TOUCH_SCROLL:
            # The iPad sends (right, down) steps; the vertical wheel is positive upwards
            self._wheel(MOUSE_WHEEL, -ny)
            self._wheel(MOUSE_HWHEEL, nx)
        elif ev_type == TOUCH_DOWN:
            self._left_is_down = True
            send_input(self._move(nx, ny), self._mouse(MOUSE_LEFTDOWN))
        elif ev_type == TOUCH_MOVE:
            send_input(self._move(nx, ny))
        elif ev_type == TOUCH_UP:
            self._release_left()
        elif ev_type == TOUCH_RIGHT_CLICK:
            self._release_contacts()
            send_input(self._move(nx, ny), self._mouse(MOUSE_RIGHTDOWN), self._mouse(MOUSE_RIGHTUP))

    def _release_left(self) -> None:
        if self._left_is_down:
            self._left_is_down = False
            send_input(self._mouse(MOUSE_LEFTUP))

    @staticmethod
    def _mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
        return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF, dwFlags=flags))

    def _move(self, nx: float, ny: float) -> INPUT:
        x, y = self._pixel(nx, ny)
        metric = user32().GetSystemMetrics
        left, top = metric(SM_XVIRTUALSCREEN), metric(SM_YVIRTUALSCREEN)
        width, height = metric(SM_CXVIRTUALSCREEN), metric(SM_CYVIRTUALSCREEN)
        dx = round((x - left) * 65535 / max(1, width - 1))
        dy = round((y - top) * 65535 / max(1, height - 1))
        return self._mouse(MOUSE_MOVE | MOUSE_ABSOLUTE | MOUSE_VIRTUALDESK, dx, dy)

    def _wheel(self, flag: int, steps: float) -> None:
        delta = round(steps * WHEEL_PER_STEP)
        if delta:
            send_input(self._mouse(flag, data=delta))

    def _release_contacts(self) -> None:
        with self._lock:
            while self._contacts:
                self._lift(next(iter(self._contacts)))

    def close(self) -> None:
        self._ticker.close()
        for release in (self._release_contacts, self._release_left):
            try:
                release()
            except OSError as exc:
                print(f"[Input] {exc}")
        self._touch_thread.shutdown()


class WindowsKeyboard:
    """Physical keys by scan code, so Windows applies its layout, and typed text as Unicode."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: set[int] = set()
        self._repeating: int | None = None
        self._next_repeat = 0.0
        self._ticker = _Ticker("key-repeat", REPEAT_INTERVAL_S, self._repeat)

    @staticmethod
    def _event(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
        return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))

    def _scan_event(self, usage: int, down: bool) -> INPUT:
        scan, extended = HID_TO_SCANCODE[usage]
        return self._event(scan=scan, flags=KEY_SCANCODE | KEY_EXTENDED * extended | KEY_UP * (not down))

    def key(self, usage: int, down: bool) -> None:
        with self._lock:
            if usage not in HID_TO_SCANCODE or down == (usage in self._held):
                return
            if down:
                self._held.add(usage)
                if usage not in MODIFIER_USAGES:
                    self._repeating, self._next_repeat = usage, time.monotonic() + REPEAT_DELAY_S
            else:
                self._held.discard(usage)
                if usage == self._repeating:
                    self._repeating = None
            send_input(self._scan_event(usage, down))

    def _repeat(self) -> None:
        # Windows repeats keys in the keyboard driver, which injected keys never go through
        with self._lock:
            if self._repeating is not None and time.monotonic() >= self._next_repeat:
                try:
                    send_input(self._scan_event(self._repeating, True))
                except OSError:
                    self._repeating = None

    def text(self, text: str) -> None:
        with self._lock:
            in_shortcut = bool(self._held & SHORTCUT_USAGES)
            events: list[INPUT] = []
            for char in text:
                vk = CONTROL_VKS.get(char)
                if vk is None and in_shortcut and len(char.encode("utf-16-le")) == 2:
                    # Unicode input does not combine with Ctrl or Alt; it needs the actual key
                    scanned = user32().VkKeyScanW(char)
                    vk = scanned & 0xFF if scanned != -1 else None
                if vk is not None:
                    events += [self._event(vk=vk), self._event(vk=vk, flags=KEY_UP)]
                    continue
                encoded = char.encode("utf-16-le")
                units = [int.from_bytes(encoded[i : i + 2], "little") for i in range(0, len(encoded), 2)]
                events += [self._event(scan=unit, flags=KEY_UNICODE) for unit in units]
                events += [self._event(scan=unit, flags=KEY_UNICODE | KEY_UP) for unit in units]
            if events:
                send_input(*events)

    def release_all(self) -> None:
        with self._lock:
            self._repeating = None
            events = [self._scan_event(usage, False) for usage in sorted(self._held)]
            self._held.clear()
            if events:
                send_input(*events)

    def close(self) -> None:
        self._ticker.close()
        try:
            self.release_all()
        except OSError as exc:
            print(f"[Teclado] {exc}")
