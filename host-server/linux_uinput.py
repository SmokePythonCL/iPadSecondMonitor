"""Minimal /dev/uinput virtual device, shared by touch, pointer and keyboard."""

from __future__ import annotations

import fcntl
import os
import struct
import time
from collections.abc import Iterable, Mapping

UINPUT_PATH = "/dev/uinput"

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567
UI_SET_PROPBIT = 0x4004556E
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
SYN_REPORT = 0x00

_ABS_CNT = 64
_BUS_USB = 0x03
_VENDOR = 0x05AC


class UinputDevice:
    """A kernel input device. Raises OSError when /dev/uinput is missing or not writable."""

    def __init__(
        self,
        name: str,
        product: int,
        keys: Iterable[int] = (),
        rels: Iterable[int] = (),
        abs_max: Mapping[int, int] | None = None,
        props: Iterable[int] = (),
    ) -> None:
        self._fd: int | None = os.open(UINPUT_PATH, os.O_WRONLY | os.O_NONBLOCK)
        try:
            for prop in props:
                fcntl.ioctl(self._fd, UI_SET_PROPBIT, prop)
            for ev_type, set_bit, codes in (
                (EV_KEY, UI_SET_KEYBIT, list(keys)),
                (EV_REL, UI_SET_RELBIT, list(rels)),
                (EV_ABS, UI_SET_ABSBIT, list(abs_max or {})),
            ):
                if codes:
                    fcntl.ioctl(self._fd, UI_SET_EVBIT, ev_type)
                for code in codes:
                    fcntl.ioctl(self._fd, set_bit, code)

            maxima = [0] * _ABS_CNT
            for code, value in (abs_max or {}).items():
                maxima[code] = value
            zeros = [0] * (_ABS_CNT * 3)
            header = struct.pack("80sHHHHI", name.encode("ascii"), _BUS_USB, _VENDOR, product, 2, 0)
            os.write(self._fd, header + struct.pack(f"{_ABS_CNT}i", *maxima) + struct.pack(f"{len(zeros)}i", *zeros))
            fcntl.ioctl(self._fd, UI_DEV_CREATE)
        except BaseException:
            os.close(self._fd)
            self._fd = None
            raise

    def emit(self, ev_type: int, code: int, value: int) -> None:
        if self._fd is None:
            return
        now = time.time()
        event = struct.pack("qqHHi", int(now), int(now % 1 * 1_000_000), ev_type, code, value)
        try:
            os.write(self._fd, event)
        except OSError:
            pass

    def syn(self) -> None:
        self.emit(EV_SYN, SYN_REPORT, 0)

    def close(self) -> None:
        """Destroy the device; the kernel releases whatever was still pressed."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.ioctl(fd, UI_DEV_DESTROY)
        except OSError:
            pass
        finally:
            os.close(fd)
