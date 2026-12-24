"""A scripted iPad and an off-screen backend, to run the real daemon without hardware."""

from __future__ import annotations

import hashlib
import socket
import ssl
import struct
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import protocol
from backend import CaptureCancelled, CaptureError, EncoderCandidate, PipelineSource
from channel import SocketChannel

SOFTWARE_CONVERT = "videoconvert ! video/x-raw,format=I420"


def software_encoder() -> EncoderCandidate:
    return EncoderCandidate(
        "x264enc", SOFTWARE_CONVERT, "x264enc tune=zerolatency speed-preset=ultrafast key-int-max=60 bframes=0"
    )


def wait_until(condition: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


class FakeInput:
    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.closed = False

    def handle_event(self, *event: Any) -> None:
        self.events.append(("event", *event))

    def handle_multitouch(self, *event: Any) -> None:
        self.events.append(("touch", *event))

    def key(self, usage: int, down: bool) -> None:
        self.events.append(("key", usage, down))

    def text(self, text: str) -> None:
        self.events.append(("text", text))

    def release_all(self) -> None:
        self.events.append(("release_all",))

    def close(self) -> None:
        self.closed = True


class FakeCapture:
    def __init__(self, backend: FakeBackend) -> None:
        self.width, self.height = 320, 240
        self.closed = threading.Event()
        self._backend = backend

    def open_source(self) -> PipelineSource:
        self._backend.open_sources += 1

        def release() -> None:
            self._backend.open_sources -= 1

        return PipelineSource(self._backend.source, release)

    def close(self) -> None:
        self.closed.set()
        self._backend.open_captures -= 1


class FakeBackend:
    name = "Prueba"
    experimental = False
    audio_ready_message = "Audio listo"
    mjpeg_convert = SOFTWARE_CONVERT

    def __init__(self) -> None:
        self.source = "videotestsrc is-live=true pattern=ball ! video/x-raw,width=320,height=240,framerate=30/1"
        self.encoders = [software_encoder()]
        self.capture_error: str | None = None
        self.dialog_open = threading.Event()
        self.user_accepts = threading.Event()
        self.user_accepts.set()
        self.open_captures = 0
        self.open_sources = 0
        self.captures: list[FakeCapture] = []
        self.inputs: list[FakeInput] = []
        self.forgotten = 0
        self.pins_shown: list[str] = []

    def prepare(self) -> None: ...

    def open_capture(self, size: tuple[int, int], cancel: threading.Event) -> FakeCapture:
        self.dialog_open.set()
        while not self.user_accepts.wait(0.02):
            if cancel.is_set():
                raise CaptureCancelled
        if self.capture_error:
            raise CaptureError(self.capture_error)
        self.open_captures += 1
        capture = FakeCapture(self)
        self.captures.append(capture)
        return capture

    def forget_display_choice(self) -> None:
        self.forgotten += 1

    def create_input(self, capture: FakeCapture) -> FakeInput:
        self.inputs.append(FakeInput())
        return self.inputs[-1]

    def create_keyboard(self) -> FakeInput:
        return self.create_input(self.captures[-1])

    def h264_encoders(self, bitrate_kbps: int) -> list[EncoderCandidate]:
        return self.encoders

    def open_audio_source(self) -> PipelineSource | None:
        self.open_sources += 1

        def release() -> None:
            self.open_sources -= 1

        return PipelineSource("audiotestsrc is-live=true", release)

    def notify_pin(self, client_ip: str, pin: str) -> None:
        self.pins_shown.append(pin)

    def publish_mdns(self, service_name: str, port: int) -> None:
        return None


class FakeIPad:
    """Speaks the client side of the protocol and records everything the host sends."""

    def __init__(self, sock: socket.socket, answers_pings: bool = True) -> None:
        self.channel = SocketChannel(sock)
        self.answers_pings = answers_pings
        self.received: dict[int, list[Any]] = defaultdict(list)
        self.disconnected = threading.Event()
        self.reading = threading.Event()
        self.reading.set()
        threading.Thread(target=self._read_loop, daemon=True).start()

    @classmethod
    def over_wifi(cls, port: int, pin: str | None, answers_pings: bool = True) -> FakeIPad:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection(("127.0.0.1", port), timeout=5)
        tls = context.wrap_socket(raw)
        ipad = cls.__new__(cls)
        ipad.pin = pin
        ipad.fingerprint = hashlib.sha256(tls.getpeercert(binary_form=True)).digest()
        ipad.__init__(tls, answers_pings)
        try:
            ipad.send(protocol.OP_CMD_ACK)
        except OSError:
            pass  # Already rejected; what the host said is in ``received``
        return ipad

    pin: str | None = None
    fingerprint = b""

    def send(self, opcode: int, payload: bytes = b"") -> None:
        self.channel.send_all(bytes([opcode]) + payload)

    def start_screen(self, codec: int = protocol.CODEC_AUTO) -> None:
        self.send(protocol.OP_CMD_START, struct.pack(">IIfB", 320, 240, 2.0, codec))

    def frames(self) -> int:
        return len(self.received[protocol.OP_FRAME_H264]) + len(self.received[protocol.OP_FRAME_MJPEG])

    def statuses(self) -> str:
        return " | ".join(self.received[protocol.OP_STATUS])

    def close(self) -> None:
        self.channel.close()

    def _read_loop(self) -> None:
        try:
            while True:
                self.reading.wait()
                opcode = self.channel.recv_exact(1)[0]
                self._read_packet(opcode)
        except OSError:
            self.disconnected.set()

    def _read_packet(self, opcode: int) -> None:
        read = self.channel.recv_exact
        value: Any = True
        if opcode in (protocol.OP_FRAME_MJPEG, protocol.OP_AUDIO_PCM):
            value = read(struct.unpack(">I", read(4))[0])
        elif opcode == protocol.OP_FRAME_H264:
            keyframe, length = struct.unpack(">BI", read(5))
            value = (bool(keyframe), read(length))
        elif opcode == protocol.OP_STATUS:
            value = read(struct.unpack(">H", read(2))[0]).decode()
        elif opcode == protocol.OP_HOST_IDENTITY:
            value = read(32)
        elif opcode == protocol.OP_AUTH:
            value = read(1)[0]
            if value == protocol.AUTH_REQUIRED:
                nonce = read(32)
                if self.pin is not None:
                    proof = protocol.compute_pin_hmac(self.pin, nonce, self.fingerprint)
                    self.send(protocol.OP_AUTH_RESPONSE, proof)
        elif opcode == protocol.OP_PING:
            if self.answers_pings:
                self.send(protocol.OP_PONG)
        elif opcode != protocol.OP_STREAM_STOPPED:
            raise AssertionError(f"Opcode inesperado: {opcode:#x}")
        self.received[opcode].append(value)
