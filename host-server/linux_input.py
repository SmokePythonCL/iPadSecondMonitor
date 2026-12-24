"""Direct multitouch screen plus companion pointer, both through /dev/uinput."""

from __future__ import annotations

import threading
import time
from typing import Any

from linux_dbus import private_session_bus
from linux_uinput import EV_ABS, EV_KEY, EV_REL, UinputDevice
from protocol import TOUCH_DOWN, TOUCH_MOVE, TOUCH_RIGHT_CLICK, TOUCH_SCROLL, TOUCH_UP

INPUT_PROP_DIRECT = 0x01
BTN_TOUCH = 0x14A
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
REL_X = 0x00
REL_Y = 0x01
REL_HWHEEL = 0x06
REL_WHEEL = 0x08
REL_WHEEL_HI_RES = 0x0B
REL_HWHEEL_HI_RES = 0x0C
ABS_X = 0x00
ABS_Y = 0x01
ABS_MT_SLOT = 0x2F
ABS_MT_POSITION_X = 0x35
ABS_MT_POSITION_Y = 0x36
ABS_MT_TRACKING_ID = 0x39

TOUCH_NAME = "iPad Virtual Touchscreen"
POINTER_NAME = "iPad Virtual Pointer"
MAX_SLOTS = 10
HI_RES_PER_NOTCH = 120
HI_RES_PER_STEP = 40.0


def bind_kwin_output_async(device_name: str, output_name: str) -> None:
    """Tie a uinput device to the virtual output, so touches never land on another monitor."""

    def _worker() -> None:
        try:
            with private_session_bus() as bus:
                _bind_kwin_output(bus, device_name, output_name)
        except Exception as exc:
            print(f"[Input] Aviso vinculando '{device_name}' a la pantalla virtual: {exc}")

    threading.Thread(target=_worker, name="kwin-input-bind", daemon=True).start()


def _bind_kwin_output(bus: Any, device_name: str, output_name: str) -> None:
    import dbus

    device_iface = "org.kde.KWin.InputDevice"
    manager = dbus.Interface(
        bus.get_object("org.kde.KWin", "/org/kde/KWin/InputDevice"),
        "org.freedesktop.DBus.Properties",
    )
    for _ in range(25):
        for sys_name in manager.Get("org.kde.KWin.InputDeviceManager", "devicesSysNames"):
            try:
                device = dbus.Interface(
                    bus.get_object("org.kde.KWin", f"/org/kde/KWin/InputDevice/{sys_name}"),
                    "org.freedesktop.DBus.Properties",
                )
                if str(device.Get(device_iface, "name")) != device_name:
                    continue
                try:
                    device.Set(device_iface, "mapToWorkspace", dbus.Boolean(False))
                except dbus.DBusException:
                    pass  # Property absent in older KWin releases
                device.Set(device_iface, "outputName", dbus.String(output_name))
            except dbus.DBusException:
                continue  # It went away while we looked, as the devices of the previous stream do
            print(f"[Input] 🎯 '{device_name}' vinculado a {output_name} ({sys_name}).")
            return
        time.sleep(0.08)
    print(f"[Input] Aviso: KWin no detectó '{device_name}'; los toques pueden caer en otro monitor.")


class LinuxInput:
    """Kernel multitouch screen, with a pointer device for right-click, scroll and trackpad mode."""

    def __init__(self, width: int, height: int, virtual_output: str | None = None) -> None:
        self.width = max(1, width)
        self.height = max(1, height)
        self._scroll_rest = {REL_WHEEL: 0, REL_HWHEEL: 0}
        self._active_slots: dict[int, int] = {}
        self._next_tracking_id = 1
        self._touch: UinputDevice | None = None
        self._pointer: UinputDevice | None = None
        try:
            self._touch, self._pointer = self._create_devices()
        except OSError as exc:
            print(f"[Input] ❌ Sin control táctil: /dev/uinput no disponible ({exc}). Revisa scripts/99-ipad-monitor-uinput.rules.")
            return
        print("[Input] ✅ Pantalla multitáctil y puntero virtuales activos.")
        if virtual_output:
            bind_kwin_output_async(TOUCH_NAME, virtual_output)
            bind_kwin_output_async(POINTER_NAME, virtual_output)

    def _create_devices(self) -> tuple[UinputDevice, UinputDevice]:
        touch = UinputDevice(
            TOUCH_NAME,
            product=0x0001,
            keys=(BTN_TOUCH,),
            abs_max={
                ABS_X: self.width,
                ABS_Y: self.height,
                ABS_MT_SLOT: MAX_SLOTS - 1,
                ABS_MT_POSITION_X: self.width,
                ABS_MT_POSITION_Y: self.height,
                ABS_MT_TRACKING_ID: 65535,
            },
            props=(INPUT_PROP_DIRECT,),
        )
        try:
            pointer = UinputDevice(
                POINTER_NAME,
                product=0x0002,
                keys=(BTN_LEFT, BTN_RIGHT),
                rels=(REL_X, REL_Y, REL_WHEEL, REL_HWHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES),
                abs_max={ABS_X: self.width, ABS_Y: self.height},
            )
        except OSError:
            touch.close()
            raise
        return touch, pointer

    def _coords(self, nx: float, ny: float) -> tuple[int, int]:
        x = max(0, min(self.width, int(nx * self.width)))
        y = max(0, min(self.height, int(ny * self.height)))
        return x, y

    def handle_multitouch(self, slot: int, phase: int, nx: float, ny: float) -> None:
        """Emit genuine ABS_MT_* contacts on the direct touchscreen."""
        touch = self._touch
        if touch is None or not 0 <= slot < MAX_SLOTS:
            return
        if phase == TOUCH_DOWN:
            first_contact = not self._active_slots
            if slot not in self._active_slots:
                self._next_tracking_id = (self._next_tracking_id % 65534) + 1
                self._active_slots[slot] = self._next_tracking_id
            touch.emit(EV_ABS, ABS_MT_SLOT, slot)
            touch.emit(EV_ABS, ABS_MT_TRACKING_ID, self._active_slots[slot])
            self._emit_position(touch, slot, nx, ny)
            if first_contact:
                touch.emit(EV_KEY, BTN_TOUCH, 1)
            touch.syn()
        elif phase == TOUCH_MOVE and slot in self._active_slots:
            touch.emit(EV_ABS, ABS_MT_SLOT, slot)
            self._emit_position(touch, slot, nx, ny)
            touch.syn()
        elif phase == TOUCH_UP and slot in self._active_slots:
            del self._active_slots[slot]
            touch.emit(EV_ABS, ABS_MT_SLOT, slot)
            touch.emit(EV_ABS, ABS_MT_TRACKING_ID, -1)
            if not self._active_slots:
                touch.emit(EV_KEY, BTN_TOUCH, 0)
            touch.syn()

    def _emit_position(self, touch: UinputDevice, slot: int, nx: float, ny: float) -> None:
        x, y = self._coords(nx, ny)
        touch.emit(EV_ABS, ABS_MT_POSITION_X, x)
        touch.emit(EV_ABS, ABS_MT_POSITION_Y, y)
        # Single-touch emulation follows the lowest active slot
        if slot == min(self._active_slots):
            touch.emit(EV_ABS, ABS_X, x)
            touch.emit(EV_ABS, ABS_Y, y)

    def handle_event(self, ev_type: int, nx: float, ny: float) -> None:
        """Pointer mode, right-click and smooth scroll."""
        pointer = self._pointer
        if pointer is None:
            return
        if ev_type == TOUCH_SCROLL:
            # The iPad sends (right, down) steps; REL_WHEEL is positive upwards, REL_HWHEEL to the right
            self._emit_scroll(pointer, REL_WHEEL, REL_WHEEL_HI_RES, -ny)
            self._emit_scroll(pointer, REL_HWHEEL, REL_HWHEEL_HI_RES, nx)
            pointer.syn()
            return
        if ev_type == TOUCH_UP:
            pointer.emit(EV_KEY, BTN_LEFT, 0)
            pointer.syn()
            return
        if ev_type not in (TOUCH_DOWN, TOUCH_MOVE, TOUCH_RIGHT_CLICK):
            return
        if ev_type == TOUCH_RIGHT_CLICK:
            self._release_contacts()
        x, y = self._coords(nx, ny)
        pointer.emit(EV_ABS, ABS_X, x)
        pointer.emit(EV_ABS, ABS_Y, y)
        if ev_type == TOUCH_DOWN:
            pointer.emit(EV_KEY, BTN_LEFT, 1)
        elif ev_type == TOUCH_RIGHT_CLICK:
            pointer.emit(EV_KEY, BTN_RIGHT, 1)
            pointer.syn()
            pointer.emit(EV_KEY, BTN_RIGHT, 0)
        pointer.syn()

    def _emit_scroll(self, pointer: UinputDevice, notch_code: int, hi_res_code: int, delta: float) -> None:
        hi_res = round(delta * HI_RES_PER_STEP)
        if hi_res == 0:
            return
        pointer.emit(EV_REL, hi_res_code, hi_res)
        total = self._scroll_rest[notch_code] + hi_res
        notches = int(total / HI_RES_PER_NOTCH)
        if notches:
            pointer.emit(EV_REL, notch_code, notches)
        self._scroll_rest[notch_code] = total - notches * HI_RES_PER_NOTCH

    def _release_contacts(self) -> None:
        for slot in list(self._active_slots):
            self.handle_multitouch(slot, TOUCH_UP, 0.0, 0.0)

    def close(self) -> None:
        """Lift every contact and destroy both devices."""
        self._release_contacts()
        for device in (self._touch, self._pointer):
            if device is not None:
                device.close()
        self._touch = self._pointer = None
