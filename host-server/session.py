"""One connected iPad: command loop, heartbeat, and the media it asked for."""

from __future__ import annotations

import math
import struct
import threading
import time
import traceback
from typing import Callable

from audio_streamer import AudioStreamer
from backend import CaptureCancelled, CaptureError, HostBackend, InputController, KeyboardController
from channel import SocketChannel
from protocol import (
    OP_CMD_AUDIO,
    OP_CMD_RESET_PORTAL,
    OP_CMD_START,
    OP_CMD_STOP,
    OP_KEY_EVENT,
    OP_MT_EVENT,
    OP_PONG,
    OP_REQUEST_KEYFRAME,
    OP_TEXT_INPUT,
    OP_TOUCH_EVENT,
    PacketWriter,
)
from video_pipeline import VideoStreamer

PING_INTERVAL_S = 2.0
# Backgrounded or unplugged iPads go silent without closing anything
PEER_TIMEOUT_S = 10.0
BODY_TIMEOUT_S = 10.0
MEDIA_STOP_TIMEOUT_S = 15.0
MAX_SCREEN_SIDE = 8192


class MediaRun:
    """One start-to-stop screen share. Its thread owns, and always frees, everything it opens."""

    def __init__(
        self,
        backend: HostBackend,
        writer: PacketWriter,
        size: tuple[int, int],
        codec_pref: int,
        is_wifi: bool,
        on_ended: Callable[[], None],
    ) -> None:
        self._backend = backend
        self._writer = writer
        self._size = size
        self._codec_pref = codec_pref
        self._is_wifi = is_wifi
        self._on_ended = on_ended
        self._cancel = threading.Event()
        self._streamer = VideoStreamer(backend)
        self._input_lock = threading.Lock()
        self._input: InputController | None = None
        self._keyboard: KeyboardController | None = None
        self._thread = threading.Thread(target=self._main, name="media-run", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> bool:
        """Cancel, even while the desktop dialog is still open. Returns whether it finished cleaning up."""
        self._cancel.set()
        self._thread.join(MEDIA_STOP_TIMEOUT_S)
        return not self._thread.is_alive()

    def request_keyframe(self) -> None:
        self._streamer.request_keyframe()

    def with_input(self, action: Callable[[InputController], None]) -> None:
        with self._input_lock:
            if self._input is not None:
                action(self._input)

    def with_keyboard(self, action: Callable[[KeyboardController], None]) -> None:
        with self._input_lock:
            if self._keyboard is not None:
                action(self._keyboard)

    def _main(self) -> None:
        capture = None
        reason = "Transmisión finalizada en el PC."
        try:
            capture = self._backend.open_capture(self._size, self._cancel)
            with self._input_lock:
                self._input = self._backend.create_input(capture)
                self._keyboard = self._backend.create_keyboard()
            self._streamer.run(capture, self._writer, self._codec_pref, self._is_wifi, self._cancel)
        except CaptureCancelled:
            pass
        except CaptureError as exc:
            reason = str(exc)
        except Exception:
            traceback.print_exc()
            reason = "Error inesperado al compartir la pantalla. Revisa el registro del PC."
        finally:
            self._release_input()
            if capture is not None:
                capture.close()
        if not self._cancel.is_set() and not self._writer.closed:
            print(f"[Sesión] {reason}")
            self._writer.send_stream_stopped()
            self._writer.send_status(reason)
            self._on_ended()

    def _release_input(self) -> None:
        with self._input_lock:
            controllers = (self._input, self._keyboard)
            self._input = self._keyboard = None
        for controller in controllers:
            if controller is not None:
                controller.close()


class ActiveSession:
    """Runs the command loop of one authenticated iPad (USB or Wi-Fi)."""

    def __init__(
        self,
        backend: HostBackend,
        channel: SocketChannel,
        writer: PacketWriter,
        label: str,
        peer: str,
        is_wifi: bool,
        fingerprint: bytes | None,
    ) -> None:
        self.label = label
        self.peer = peer
        self.finished = threading.Event()
        self._backend = backend
        self._channel = channel
        self._writer = writer
        self._is_wifi = is_wifi
        self._fingerprint = fingerprint
        self._audio = AudioStreamer(backend)
        self._media: MediaRun | None = None
        self._last_heard = time.monotonic()
        self._answers_pings = False
        self._input_error_logged = False

    def close(self) -> None:
        """Drop the connection; ``run`` then cleans up and returns."""
        self._writer.close()

    def run(self) -> None:
        """Serve the iPad until it disconnects or stops answering."""
        print(f"[Sesión] 🟢 iPad conectado por {self.label}.")
        self._writer.send_status(f"PC conectado ({self.label}). Pulsa 'Iniciar pantalla'.")
        threading.Thread(target=self._heartbeat, name="heartbeat", daemon=True).start()
        try:
            while True:
                opcode = self._channel.recv_exact(1)[0]
                self._last_heard = time.monotonic()
                self._dispatch(opcode)
        except OSError:
            pass  # Disconnected; ConnectionError and TimeoutError included
        except Exception:
            traceback.print_exc()
        finally:
            self._writer.close()
            self.finished.set()
            self._stop_media()
            print(f"[Sesión] Desconectado ({self.label}).")

    def _heartbeat(self) -> None:
        while not self.finished.is_set() and self._writer.send_ping():
            self.finished.wait(PING_INTERVAL_S)
            if self._answers_pings and time.monotonic() - self._last_heard > PEER_TIMEOUT_S:
                print(f"[Sesión] El iPad dejó de responder ({self.label}).")
                self._writer.close()

    def _body(self, size: int) -> bytes:
        return self._channel.recv_exact(size, BODY_TIMEOUT_S)

    def _dispatch(self, opcode: int) -> None:
        if opcode == OP_PONG:
            self._handle_pong()
        elif opcode == OP_CMD_START:
            self._handle_start()
        elif opcode == OP_CMD_STOP:
            self._stop_media()
            self._writer.send_status("Pantalla detenida.")
        elif opcode == OP_REQUEST_KEYFRAME:
            if self._media is not None:
                self._media.request_keyframe()
        elif opcode == OP_TOUCH_EVENT:
            ev_type, nx, ny, _pressure = struct.unpack(">Bfff", self._body(13))
            self._inject(lambda target: target.handle_event(ev_type, nx, ny), nx, ny)
        elif opcode == OP_MT_EVENT:
            slot, phase, nx, ny, _pressure = struct.unpack(">BBfff", self._body(14))
            self._inject(lambda target: target.handle_multitouch(slot, phase, nx, ny), nx, ny)
        elif opcode == OP_KEY_EVENT:
            usage, down = struct.unpack(">HB", self._body(3))
            self._type(lambda keyboard: keyboard.key(usage, bool(down)))
        elif opcode == OP_TEXT_INPUT:
            (length,) = struct.unpack(">H", self._body(2))
            text = self._body(length).decode("utf-8", errors="ignore")
            self._type(lambda keyboard: keyboard.text(text))
        elif opcode == OP_CMD_AUDIO:
            self._handle_audio(bool(self._body(1)[0]))
        elif opcode == OP_CMD_RESET_PORTAL:
            self._stop_media()
            self._backend.forget_display_choice()
            self._writer.send_status("Selección de pantalla reiniciada. Pulsa Iniciar para elegir otra.")
        # Anything else, OP_CMD_ACK included, is a one-byte packet with nothing to do

    def _handle_pong(self) -> None:
        if self._answers_pings:
            return
        self._answers_pings = True
        # Only clients that know this packet get it; over USB the cable vouches for it
        if not self._is_wifi and self._fingerprint is not None:
            self._writer.send_host_identity(self._fingerprint)

    def _handle_start(self) -> None:
        width, height, _scale, codec_pref = struct.unpack(">IIfB", self._body(13))
        if not self._stop_media():
            return
        if not (0 < width <= MAX_SCREEN_SIDE and 0 < height <= MAX_SCREEN_SIDE):
            self._writer.send_stream_stopped()
            self._writer.send_status("El iPad envió una resolución no válida.")
            return
        print(f"[iPad] Iniciar pantalla ({width}x{height}, códec={codec_pref}).")
        self._writer.send_status("Iniciando pantalla en el PC…")
        self._media = MediaRun(
            self._backend, self._writer, (width, height), codec_pref, self._is_wifi, on_ended=self._audio.stop
        )
        self._media.start()

    def _handle_audio(self, enabled: bool) -> None:
        if not enabled:
            self._audio.stop()
            self._writer.send_status("Audio hacia el iPad desactivado.")
        elif self._audio.start(self._writer):
            self._writer.send_status(self._backend.audio_ready_message)
        else:
            self._writer.send_status("No se pudo abrir el audio del PC.")

    def _inject(self, action: Callable[[InputController], None], nx: float, ny: float) -> None:
        if self._media is not None and math.isfinite(nx) and math.isfinite(ny):
            media = self._media
            self._guard_input(lambda: media.with_input(action))

    def _type(self, action: Callable[[KeyboardController], None]) -> None:
        if self._media is not None:
            media = self._media
            self._guard_input(lambda: media.with_keyboard(action))

    def _guard_input(self, inject: Callable[[], None]) -> None:
        """A failed injection must not end the stream."""
        try:
            inject()
        except Exception:
            if not self._input_error_logged:
                self._input_error_logged = True
                traceback.print_exc()

    def _stop_media(self) -> bool:
        """Stop audio and video. Returns False, dropping the client, if the capture is stuck."""
        self._audio.stop()
        media, self._media = self._media, None
        if media is not None and not media.stop():
            # Starting over now would mix two streams in one connection
            print("[Sesión] La captura no terminó de cerrarse; se corta la conexión.")
            self._writer.close()
            return False
        return True
