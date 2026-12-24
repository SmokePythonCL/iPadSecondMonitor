"""usbmuxd client: finds USB iPads and opens TCP tunnels to them, without iproxy.

Linux talks to usbmuxd's Unix socket and uses inotify to wait for it. On Windows, Apple's Mobile
Device Service speaks the same protocol on a local TCP port.
"""

from __future__ import annotations

import ctypes
import os
import plistlib
import select
import socket
import struct
import sys
import threading
import time
import traceback
from typing import Callable
from xml.parsers.expat import ExpatError

USBMUXD_PATH = "/var/run/usbmuxd"
USBMUXD_WINDOWS_ADDRESS = ("127.0.0.1", 27015)
MSG_PLIST = 8
PROTO_VERSION = 1
MAX_PLIST_SIZE = 1024 * 1024
REPLY_TIMEOUT_S = 5.0
SERVICE_POLL_S = 3.0
MIN_RECONNECT_S = 1.0
MAX_BACKOFF_S = 5.0
SHORT_SESSION_S = 3.0

# Linux inotify constants (verified against sys/inotify.h & bits/inotify.h)
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_NONBLOCK = 0x00000800
IN_CLOEXEC = 0x00080000
INOTIFY_EVENT_FMT = "<iIII"
INOTIFY_EVENT_SIZE = struct.calcsize(INOTIFY_EVENT_FMT)


class MuxError(Exception):
    """usbmuxd is unreachable, refused the request, or sent something unreadable."""


def pack_mux_plist(payload: dict, tag: int = 1) -> bytes:
    """Serialize a plist message with the 16-byte usbmuxd v1 header."""
    body = plistlib.dumps(payload, fmt=plistlib.FMT_XML)
    return struct.pack("<IIII", 16 + len(body), PROTO_VERSION, MSG_PLIST, tag) + body


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise MuxError("usbmuxd cerró la conexión")
        data += chunk
    return bytes(data)


def read_mux_plist(sock: socket.socket) -> tuple[int, dict]:
    """Read and parse one usbmuxd v1 plist message from a connected socket."""
    total_len, _version, _msg_type, tag = struct.unpack("<IIII", _recv_exact(sock, 16))
    body_len = total_len - 16
    if not 0 < body_len <= MAX_PLIST_SIZE:
        raise MuxError(f"tamaño de mensaje inválido: {body_len}")
    try:
        data = plistlib.loads(_recv_exact(sock, body_len))
    except (ValueError, ExpatError) as exc:
        raise MuxError(f"plist ilegible: {exc}") from exc
    if not isinstance(data, dict):
        raise MuxError("el mensaje no es un diccionario plist")
    return tag, data


def _open_mux_socket() -> socket.socket:
    if sys.platform == "win32":
        tunnel = socket.create_connection(USBMUXD_WINDOWS_ADDRESS, timeout=REPLY_TIMEOUT_S)
        tunnel.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return tunnel
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(REPLY_TIMEOUT_S)
    try:
        sock.connect(USBMUXD_PATH)
    except OSError:
        sock.close()
        raise
    return sock


def _request(message: dict) -> socket.socket:
    """Send one request and return the socket once usbmuxd accepts it."""
    try:
        sock = _open_mux_socket()
    except OSError as exc:
        raise MuxError(str(exc)) from exc
    try:
        sock.sendall(pack_mux_plist({"ClientVersionString": "iPadSecondMonitor", "ProgName": "host_daemon", **message}))
        _, reply = read_mux_plist(sock)
        if reply.get("MessageType") != "Result" or reply.get("Number") != 0:
            raise MuxError(f"solicitud rechazada ({reply.get('Number')})")
    except OSError as exc:
        sock.close()
        raise MuxError(str(exc)) from exc
    except MuxError:
        sock.close()
        raise
    return sock


def connect_usb_port(device_id: int, port: int) -> socket.socket | None:
    """Open a TCP-over-USB tunnel to a device port, or None if nothing listens there."""
    try:
        return _request({"MessageType": "Connect", "DeviceID": device_id, "PortNumber": socket.htons(port)})
    except MuxError:
        return None


def parse_inotify_names(buf: bytes) -> list[str]:
    """Extract null-stripped filenames from a buffer of Linux inotify_event structs."""
    names: list[str] = []
    offset = 0
    while offset + INOTIFY_EVENT_SIZE <= len(buf):
        _wd, _mask, _cookie, name_len = struct.unpack_from(INOTIFY_EVENT_FMT, buf, offset)
        offset += INOTIFY_EVENT_SIZE
        if name_len > 0 and offset + name_len <= len(buf):
            raw_name = buf[offset : offset + name_len]
            names.append(raw_name.split(b"\x00", 1)[0].decode("utf-8", errors="ignore"))
        offset += name_len
    return names


class _InotifySocketWatcher:
    """Sleeps in the kernel until usbmuxd creates its socket."""

    def __init__(self) -> None:
        real_target = os.path.realpath(USBMUXD_PATH)
        self._directory = os.path.dirname(real_target)
        self._name = os.path.basename(real_target)
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)

    def wait(self, stop_sock: socket.socket) -> None:
        """Return when the socket exists or stop_sock becomes readable."""
        fd = self._libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            select.select([stop_sock], [], [], SERVICE_POLL_S)
            return
        try:
            if self._libc.inotify_add_watch(fd, self._directory.encode(), IN_CREATE | IN_MOVED_TO) < 0:
                select.select([stop_sock], [], [], SERVICE_POLL_S)
                return
            while not os.path.exists(USBMUXD_PATH):
                readable, _, _ = select.select([fd, stop_sock], [], [])
                if stop_sock in readable:
                    return
                if self._name in parse_inotify_names(os.read(fd, 4096)):
                    return
        finally:
            os.close(fd)


class UsbmuxWatcher:
    """Watches USB iOS devices and connects to the app as soon as it listens."""

    def __init__(
        self,
        usb_port: int,
        on_connected: Callable[[socket.socket, str], None],
        is_busy: Callable[[], bool],
    ) -> None:
        self.usb_port = usb_port
        self._on_connected = on_connected
        self._is_busy = is_busy
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._stop_recv, self._stop_send = socket.socketpair()
        self._devices_lock = threading.Lock()
        self._devices: dict[int, dict] = {}
        self._threads = [
            threading.Thread(target=self._watch_loop, name="usbmux-watch", daemon=True),
            threading.Thread(target=self._connect_loop, name="usbmux-connect", daemon=True),
        ]

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        """Stop both threads, waiting for the current session to end."""
        self._stop_event.set()
        self._wake_event.set()
        self._stop_send.send(b"x")
        for thread in self._threads:
            thread.join(REPLY_TIMEOUT_S)
        self._stop_recv.close()
        self._stop_send.close()

    def notify_session_ended(self) -> None:
        """Wake connector when an active streaming session finishes."""
        self._wake_event.set()

    def _watch_loop(self) -> None:
        reported_down = False
        while not self._stop_event.is_set():
            try:
                listener = _request({"MessageType": "Listen", "kLibUSBMuxVersion": 3})
            except MuxError as exc:
                if not reported_down:
                    reported_down = True
                    print(f"[USB] Esperando el servicio usbmuxd ({exc}).")
                self._wait_for_service()
                continue
            reported_down = False
            try:
                self._follow_events(listener)
            except (OSError, MuxError) as exc:
                print(f"[USB] Se perdió la conexión con usbmuxd: {exc}")
                self._stop_event.wait(MIN_RECONNECT_S)
            except Exception:
                traceback.print_exc()
                self._stop_event.wait(SERVICE_POLL_S)
            finally:
                listener.close()
                with self._devices_lock:
                    self._devices.clear()

    def _wait_for_service(self) -> None:
        if sys.platform.startswith("linux") and not os.path.exists(USBMUXD_PATH):
            try:
                _InotifySocketWatcher().wait(self._stop_recv)
            except OSError:
                self._stop_event.wait(SERVICE_POLL_S)
            # The socket file appears slightly before usbmuxd accepts connections on it
            self._stop_event.wait(0.2)
        else:
            self._stop_event.wait(SERVICE_POLL_S)

    def _follow_events(self, listener: socket.socket) -> None:
        while not self._stop_event.is_set():
            readable, _, _ = select.select([listener, self._stop_recv], [], [])
            if listener in readable:
                _, message = read_mux_plist(listener)
                self._handle_mux_event(message)

    def _handle_mux_event(self, message: dict) -> None:
        device_id = message.get("DeviceID")
        if not isinstance(device_id, int):
            return
        if message.get("MessageType") == "Attached":
            props = message.get("Properties") or {}
            if props.get("ConnectionType", "USB") != "USB":
                return
            with self._devices_lock:
                is_new = device_id not in self._devices
                self._devices[device_id] = props
            if is_new:
                print(f"[USB] 🔌 Dispositivo detectado (ID={device_id}).")
            self._wake_event.set()
        elif message.get("MessageType") == "Detached":
            with self._devices_lock:
                removed = self._devices.pop(device_id, None)
            if removed is not None:
                print(f"[USB] ⏏️ Dispositivo desconectado (ID={device_id}).")
            self._wake_event.set()

    def _connect_loop(self) -> None:
        backoff = MIN_RECONNECT_S
        while not self._stop_event.is_set():
            self._wake_event.clear()
            with self._devices_lock:
                devices = list(self._devices)
            if not devices or self._is_busy():
                backoff = MIN_RECONNECT_S
                self._wake_event.wait()
                continue

            started = time.monotonic()
            connected = any(self._try_device(device_id) for device_id in devices)
            if connected and time.monotonic() - started >= SHORT_SESSION_S:
                backoff = MIN_RECONNECT_S
                continue
            # The app is not open yet, or it hung up at once because it is using Wi-Fi
            self._stop_event.wait(MIN_RECONNECT_S)
            self._wake_event.wait(backoff - MIN_RECONNECT_S)
            backoff = min(MAX_BACKOFF_S, backoff + 1.0)

    def _try_device(self, device_id: int) -> bool:
        """Connect and serve the whole session, which then owns the tunnel.

        Returns False if the app is not listening.
        """
        if self._stop_event.is_set() or self._is_busy():
            return False
        tunnel = connect_usb_port(device_id, self.usb_port)
        if tunnel is None:
            return False
        try:
            self._on_connected(tunnel, f"USB (dispositivo {device_id})")
        except Exception:
            # This thread is the only way in over USB, so no session may take it down
            traceback.print_exc()
        return True
