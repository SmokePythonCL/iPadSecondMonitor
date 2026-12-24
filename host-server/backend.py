"""Platform boundary: everything the shared daemon needs from Linux or Windows."""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass
from typing import Callable, Protocol


class CaptureError(Exception):
    """Screen capture could not start; the message is shown on the iPad."""


class CaptureCancelled(Exception):
    """The session ended while capture was still starting."""


@dataclass
class EncoderCandidate:
    """One H.264 encoder worth trying, with the conversion it needs in front."""

    element: str
    convert: str
    encode: str


@dataclass
class PipelineSource:
    """GStreamer source fragment plus the callback that frees what it holds."""

    fragment: str
    release: Callable[[], None] = lambda: None


class Capture(Protocol):
    """A running screen capture. ``closed`` is set when the desktop ends it."""

    width: int
    height: int
    closed: threading.Event

    def open_source(self) -> PipelineSource:
        """Return a fresh source. Called again for every pipeline attempt."""

    def close(self) -> None: ...


class InputController(Protocol):
    """Pointer and touch injection, with coordinates normalized to 0..1."""

    def handle_event(self, ev_type: int, nx: float, ny: float) -> None: ...

    def handle_multitouch(self, slot: int, phase: int, nx: float, ny: float) -> None: ...

    def close(self) -> None: ...


class KeyboardController(Protocol):
    """Keyboard injection. Physical keys arrive as USB HID usages, on-screen typing as text."""

    def key(self, usage: int, down: bool) -> None: ...

    def text(self, text: str) -> None: ...

    def release_all(self) -> None: ...

    def close(self) -> None: ...


class Closable(Protocol):
    def close(self) -> None: ...


class HostBackend(Protocol):
    name: str
    experimental: bool
    audio_ready_message: str
    # Zero-copy elements vary per platform, so the MJPEG conversion does too
    mjpeg_convert: str

    def prepare(self) -> None:
        """Clean up leftovers from a previous run."""

    def open_capture(self, size: tuple[int, int], cancel: threading.Event) -> Capture:
        """Block until the desktop is being captured. Raises CaptureError or CaptureCancelled."""

    def forget_display_choice(self) -> None: ...

    def create_input(self, capture: Capture) -> InputController: ...

    def create_keyboard(self) -> KeyboardController: ...

    def h264_encoders(self, bitrate_kbps: int) -> list[EncoderCandidate]: ...

    def open_audio_source(self) -> PipelineSource | None: ...

    def notify_pin(self, client_ip: str, pin: str) -> None: ...

    def publish_mdns(self, service_name: str, port: int) -> Closable | None: ...


def create_backend(monitor: str | None = None) -> HostBackend:
    """Return the backend for the running operating system."""
    if sys.platform == "win32":
        from windows_backend import WindowsBackend

        return WindowsBackend(monitor=monitor)
    if sys.platform.startswith("linux"):
        from linux_backend import LinuxBackend

        return LinuxBackend()
    raise SystemExit(f"Sistema operativo no compatible: {sys.platform}")
