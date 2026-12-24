"""USB HID keyboard usages, as the iPad reports them, translated for each platform."""

from __future__ import annotations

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

# Evdev codes up to 88 are the PC "set 1" scan codes. The rest differ, and most need the E0 prefix.
_EVDEV_TO_EXTENDED = {
    69: 0x45,  # Num Lock; without the prefix Windows reads this code as Pause
    96: 0x1C,
    97: 0x1D,
    98: 0x35,
    99: 0x37,
    100: 0x38,
    102: 0x47,
    103: 0x48,
    104: 0x49,
    105: 0x4B,
    106: 0x4D,
    107: 0x4F,
    108: 0x50,
    109: 0x51,
    110: 0x52,
    111: 0x53,
    125: 0x5B,
    126: 0x5C,
    127: 0x5D,
}  # fmt: skip
_EVDEV_TO_PLAIN = {89: 0x73, 117: 0x59, 119: 0x45, 124: 0x7D}


def _scancode(evdev: int) -> tuple[int, bool]:
    if evdev in _EVDEV_TO_EXTENDED:
        return _EVDEV_TO_EXTENDED[evdev], True
    return _EVDEV_TO_PLAIN.get(evdev, evdev), False


# (scan code, needs KEYEVENTF_EXTENDEDKEY)
HID_TO_SCANCODE: dict[int, tuple[int, bool]] = {usage: _scancode(code) for usage, code in HID_TO_EVDEV.items()}
