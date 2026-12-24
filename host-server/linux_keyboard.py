"""Virtual keyboard: USB HID usages become evdev keys, and text is typed with the active layout."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Any

from linux_uinput import EV_KEY, UinputDevice

KEYBOARD_NAME = "iPad Virtual Keyboard"

KEY_BACKSPACE = 14
KEY_TAB = 15
KEY_ENTER = 28
KEY_LEFTSHIFT = 42
KEY_SPACE = 57
KEY_RIGHTALT = 100

# USB HID usage page 0x07 to evdev, in the order of hid_keyboard[] in the kernel's hid-input.c
_HID_FROM_A = (
    30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38,
    50, 49, 24, 25, 16, 19, 31, 20, 22, 47, 17, 45, 21, 44, 2, 3,
    4, 5, 6, 7, 8, 9, 10, 11, 28, 1, 14, 15, 57, 12, 13, 26,
    27, 43, 43, 39, 40, 41, 51, 52, 53, 58, 59, 60, 61, 62, 63, 64,
    65, 66, 67, 68, 87, 88, 99, 70, 119, 110, 102, 104, 111, 107, 109, 106,
    105, 108, 103, 69, 98, 55, 74, 78, 96, 79, 80, 81, 75, 76, 77, 71,
    72, 73, 82, 83, 86, 127,
)  # fmt: skip
_HID_MODIFIERS = (29, 42, 56, 125, 97, 54, 100, 126)

HID_TO_EVDEV: dict[int, int] = {
    **{0x04 + index: code for index, code in enumerate(_HID_FROM_A)},
    **{0xE0 + index: code for index, code in enumerate(_HID_MODIFIERS)},
    0x67: 117,  # Keypad =
    0x87: 89,  # International1 (Ro)
    0x89: 124,  # International3 (Yen)
}

_LAYOUT_CACHE_S = 2.0
_TYPING_CODES = (*range(2, 54), KEY_SPACE, 86, 89, 124)
_CONTROL_KEYS = {"\n": KEY_ENTER, "\r": KEY_ENTER, "\t": KEY_TAB, "\b": KEY_BACKSPACE}

# Combining mark, dead keysym, and the character it prints when pressed twice
_DEAD_KEYS = (
    ("\u0300", 0xFE50, "`"),
    ("\u0301", 0xFE51, "\u00b4"),
    ("\u0302", 0xFE52, "^"),
    ("\u0303", 0xFE53, "~"),
    ("\u0304", 0xFE54, "\u00af"),
    ("\u0308", 0xFE57, "\u00a8"),
    ("\u030a", 0xFE58, "\u00b0"),
    ("\u030c", 0xFE5A, "\u02c7"),
    ("\u0327", 0xFE5B, "\u00b8"),
)

Stroke = tuple[int, int]  # (evdev code, shift level: bit 0 Shift, bit 1 AltGr)


class _RuleNames(ctypes.Structure):
    _fields_ = [(name, ctypes.c_char_p) for name in ("rules", "model", "layout", "variant", "options")]


def _load_xkbcommon() -> Any:
    lib = ctypes.CDLL("libxkbcommon.so.0")
    ptr, u32 = ctypes.c_void_p, ctypes.c_uint32
    signatures: dict[str, tuple[Any, list[Any]]] = {
        "xkb_context_new": (ptr, [ctypes.c_int]),
        "xkb_context_unref": (None, [ptr]),
        "xkb_keymap_new_from_names": (ptr, [ptr, ctypes.POINTER(_RuleNames), ctypes.c_int]),
        "xkb_keymap_unref": (None, [ptr]),
        "xkb_keymap_num_levels_for_key": (u32, [ptr, u32, u32]),
        "xkb_keymap_key_get_syms_by_level": (
            ctypes.c_int,
            [ptr, u32, u32, u32, ctypes.POINTER(ctypes.POINTER(u32))],
        ),
        "xkb_utf32_to_keysym": (u32, [u32]),
    }
    for name, (restype, argtypes) in signatures.items():
        function = getattr(lib, name)
        function.restype, function.argtypes = restype, argtypes
    return lib


class TextLayout:
    """Maps characters to key strokes for one XKB layout."""

    def __init__(self, layout: str, variant: str = "") -> None:
        self._xkb = _load_xkbcommon()
        self._strokes = self._read_keymap(layout, variant)

    def _read_keymap(self, layout: str, variant: str) -> dict[int, Stroke]:
        xkb = self._xkb
        context = xkb.xkb_context_new(0)
        names = _RuleNames(None, None, layout.encode(), variant.encode(), None)
        keymap = xkb.xkb_keymap_new_from_names(context, names, 0)
        if not keymap:
            xkb.xkb_context_unref(context)
            raise ValueError(f"Distribución de teclado desconocida: {layout} {variant}")
        strokes: dict[int, Stroke] = {}
        syms = ctypes.POINTER(ctypes.c_uint32)()
        for level in range(4):
            for code in _TYPING_CODES:
                xkb_code = code + 8
                if level >= xkb.xkb_keymap_num_levels_for_key(keymap, xkb_code, 0):
                    continue
                if xkb.xkb_keymap_key_get_syms_by_level(keymap, xkb_code, 0, level, ctypes.byref(syms)) == 1:
                    strokes.setdefault(syms[0], (code, level))
        xkb.xkb_keymap_unref(keymap)
        xkb.xkb_context_unref(context)
        return strokes

    def _direct(self, char: str) -> Stroke | None:
        return self._strokes.get(self._xkb.xkb_utf32_to_keysym(ord(char)))

    def strokes_for(self, char: str) -> list[Stroke]:
        """Return the strokes that type char, or an empty list when the layout cannot."""
        if char in _CONTROL_KEYS:
            return [(_CONTROL_KEYS[char], 0)]
        direct = self._direct(char)
        if direct is not None:
            return [direct]
        decomposed = unicodedata.normalize("NFD", char)
        for combining, keysym, standalone in _DEAD_KEYS:
            dead = self._strokes.get(keysym)
            if dead is None:
                continue
            if char == standalone:
                return [dead, dead]
            if len(decomposed) == 2 and decomposed[1] == combining:
                letter = self._direct(decomposed[0])
                return [dead, letter] if letter is not None else []
        return []


def _kde_variants() -> list[str]:
    """Read layout variants, which Plasma keeps in kxkbrc and does not expose over D-Bus."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    try:
        content = (config_home / "kxkbrc").read_text(encoding="utf-8")
    except OSError:
        return []
    match = re.search(r"^VariantList=(.*)$", content, re.MULTILINE)
    return match.group(1).split(",") if match else []


def _kde_layout() -> tuple[str, str] | None:
    """Ask Plasma for the layout in use right now, as (layout, variant)."""
    try:
        import dbus
        import dbus.mainloop

        # A private connection keeps this thread away from the one the GLib loop is dispatching
        bus = dbus.SessionBus(private=True, mainloop=dbus.mainloop.NULL_MAIN_LOOP)
    except ImportError:
        return None
    except dbus.DBusException:
        return None
    try:
        layouts = dbus.Interface(
            bus.get_object("org.kde.keyboard", "/Layouts", introspect=False), "org.kde.KeyboardLayouts"
        )
        index = int(layouts.getLayout())
        layout = str(layouts.getLayoutsList()[index][0])
    except (dbus.DBusException, IndexError):
        return None
    finally:
        bus.close()
    variants = _kde_variants()
    return layout, variants[index] if index < len(variants) else ""


def _system_layout() -> tuple[str, str]:
    try:
        output = subprocess.run(["localectl", "status"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        output = ""
    layout = re.search(r"X11 Layout:\s*([\w-]+)", output)
    variant = re.search(r"X11 Variant:\s*([\w-]+)", output)
    return (layout.group(1) if layout else "us", variant.group(1) if variant else "")


class LinuxKeyboard:
    """Types through a uinput keyboard; the compositor applies layout and key repeat."""

    def __init__(self) -> None:
        self._held: set[int] = set()
        self._layouts: dict[tuple[str, str], TextLayout | None] = {}
        self._current: tuple[str, str] = ("", "")
        self._current_at = float("-inf")
        self._device: UinputDevice | None = None
        try:
            self._device = UinputDevice(KEYBOARD_NAME, product=0x0003, keys=sorted(set(HID_TO_EVDEV.values())))
        except OSError as exc:
            print(f"[Teclado] ❌ No disponible: /dev/uinput ({exc}).")

    def key(self, usage: int, down: bool) -> None:
        code = HID_TO_EVDEV.get(usage)
        if code is None or down == (code in self._held):
            return
        if down:
            self._held.add(code)
        else:
            self._held.discard(code)
        self._emit(code, down)

    def text(self, text: str) -> None:
        layout = self._active_layout()
        if layout is None:
            return
        skipped = 0
        for char in unicodedata.normalize("NFC", text):
            strokes = layout.strokes_for(char)
            skipped += not strokes
            for code, level in strokes:
                self._tap(code, level)
        if skipped:
            print(f"[Teclado] {skipped} caracteres no existen en la distribución activa y se omitieron.")

    def _tap(self, code: int, level: int) -> None:
        wanted = [key for bit, key in ((1, KEY_LEFTSHIFT), (2, KEY_RIGHTALT)) if level & bit]
        modifiers = [key for key in wanted if key not in self._held]
        for modifier in modifiers:
            self._emit(modifier, True)
        self._emit(code, True)
        self._emit(code, False)
        for modifier in reversed(modifiers):
            self._emit(modifier, False)

    def _active_layout(self) -> TextLayout | None:
        now = time.monotonic()
        if now - self._current_at > _LAYOUT_CACHE_S:
            self._current = _kde_layout() or _system_layout()
            self._current_at = now
        if self._current not in self._layouts:
            try:
                self._layouts[self._current] = TextLayout(*self._current)
            except (OSError, ValueError) as exc:
                print(f"[Teclado] No se puede escribir texto: {exc}")
                self._layouts[self._current] = None
        return self._layouts[self._current]

    def _emit(self, code: int, down: bool) -> None:
        if self._device is not None:
            self._device.emit(EV_KEY, code, int(down))
            self._device.syn()

    def release_all(self) -> None:
        for code in sorted(self._held):
            self._emit(code, False)
        self._held.clear()

    def close(self) -> None:
        self.release_all()
        if self._device is not None:
            self._device.close()
            self._device = None
