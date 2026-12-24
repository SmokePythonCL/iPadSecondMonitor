"""Wi-Fi TCP server: TLS, PIN authentication and mDNS advertisement."""

from __future__ import annotations

import math
import socket
import struct
import threading
import time
import traceback
from dataclasses import dataclass
from typing import Callable

from backend import Closable, HostBackend
from channel import SocketChannel, tune_tcp_socket
from protocol import (
    OP_AUTH_RESPONSE,
    OP_CMD_ACK,
    OP_PONG,
    OP_STATUS,
    PacketWriter,
    generate_nonce,
    verify_pin_hmac,
)
from tls_identity import HostIdentity

HANDSHAKE_TIMEOUT_S = 10.0
PIN_ENTRY_TIMEOUT_S = 120.0
SAVED_PIN_TIMEOUT_S = 2.0
MAX_ATTEMPTS_PER_CONNECTION = 5
MAX_PENDING_CLIENTS = 4
NOTIFY_INTERVAL_S = 60.0
BUSY_GRACE_S = 3.0
TLS_HANDSHAKE_BYTE = b"\x16"


def get_local_ipv4_addresses() -> list[str]:
    """Return likely LAN IPv4 addresses for display without external traffic."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
    except OSError:
        pass
    if not ips:
        try:
            host_ips = socket.gethostbyname_ex(socket.gethostname())[2]
            ips = [ip for ip in host_ips if not ip.startswith("127.")]
        except OSError:
            pass
    return ips


@dataclass
class _Failures:
    count: int = 0
    locked_until: float = 0.0
    last: float = 0.0


class PinGuard:
    """Locks out PIN guessing across connections, per address and for the network as a whole."""

    PER_ADDRESS = 5
    GLOBAL = 20
    BASE_LOCK_S = 30.0
    MAX_LOCK_S = 900.0
    FORGET_AFTER_S = 3600.0
    _EVERYONE = "*"

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, _Failures] = {}
        self._known: set[str] = set()

    def seconds_locked(self, address: str) -> float:
        with self._lock:
            now = self._clock()
            # An address that has proven the PIN answers only for its own mistakes, so that a
            # stranger's guesses cannot keep the owner out
            keys = (address,) if address in self._known else (address, self._EVERYONE)
            entries = [self._failures.get(key) for key in keys]
            return max([0.0, *(entry.locked_until - now for entry in entries if entry)])

    def record_failure(self, address: str) -> None:
        with self._lock:
            now = self._clock()
            self._failures = {
                key: entry
                for key, entry in self._failures.items()
                if now < max(entry.locked_until, entry.last) + self.FORGET_AFTER_S
            }
            for key, limit in ((address, self.PER_ADDRESS), (self._EVERYONE, self.GLOBAL)):
                entry = self._failures.setdefault(key, _Failures())
                entry.count += 1
                entry.last = now
                if entry.count >= limit:
                    lock = min(self.MAX_LOCK_S, self.BASE_LOCK_S * 2.0 ** min(entry.count - limit, 10))
                    entry.locked_until = now + lock

    def record_success(self, address: str) -> None:
        # The global count stays: one paired iPad must not reset an attacker's budget
        with self._lock:
            self._failures.pop(address, None)
            self._known.add(address)


class WifiServer:
    """Accepts iPads on the LAN and hands over the ones that prove they know the PIN."""

    def __init__(
        self,
        backend: HostBackend,
        port: int,
        identity: HostIdentity,
        get_pin: Callable[[], str],
        on_authenticated: Callable[[SocketChannel, PacketWriter, str], None],
        is_busy_for: Callable[[str], bool],
        enable_mdns: bool = True,
    ) -> None:
        self.port = port
        self._backend = backend
        self._identity = identity
        self._get_pin = get_pin
        self._on_authenticated = on_authenticated
        self._is_busy_for = is_busy_for
        self._enable_mdns = enable_mdns
        self._guard = PinGuard()
        self._pending = threading.BoundedSemaphore(MAX_PENDING_CLIENTS)
        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None
        self._mdns: Closable | None = None
        self._last_notify = float("-inf")

    def start(self) -> None:
        """Bind, advertise and accept. Raises OSError if the port is taken."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                # On Windows, SO_REUSEADDR lets another program take over the port
                server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("0.0.0.0", self.port))
            server.listen(MAX_PENDING_CLIENTS)
            server.settimeout(1.0)
        except OSError:
            server.close()
            raise
        self.port = server.getsockname()[1]
        self._server_sock = server
        if self._enable_mdns:
            self._mdns = self._backend.publish_mdns(f"iPadMonitor ({socket.gethostname() or 'PC'})", self.port)
        threading.Thread(target=self._accept_loop, args=(server,), name="wifi-accept", daemon=True).start()

    def stop(self) -> None:
        """Stop advertising and close the listener."""
        self._stop_event.set()
        if self._mdns is not None:
            self._mdns.close()
            self._mdns = None
        if self._server_sock is not None:
            self._server_sock.close()
            self._server_sock = None

    def _accept_loop(self, server: socket.socket) -> None:
        while not self._stop_event.is_set():
            try:
                client, address = server.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if self._stop_event.is_set():
                    return
                # Running out of descriptors, for instance, passes; the listener must survive it
                print(f"[Wi-Fi] Error aceptando conexión: {exc}")
                self._stop_event.wait(1.0)
                continue
            if not self._pending.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(
                target=self._serve, args=(client, address[0]), name=f"wifi-{address[0]}", daemon=True
            ).start()

    def _serve(self, client: socket.socket, address: str) -> None:
        channel: SocketChannel | None = None
        try:
            try:
                channel = self._secure(client)
                writer = PacketWriter(channel) if channel is not None else None
                accepted = writer is not None and self._authenticate(channel, writer, address)
            finally:
                self._pending.release()
            if accepted:
                self._on_authenticated(channel, writer, address)
            elif channel is not None:
                channel.finish()
        except OSError as exc:
            print(f"[Wi-Fi] Conexión de {address} interrumpida: {exc}")
        except Exception:
            traceback.print_exc()
        finally:
            if channel is not None:
                channel.close()
            client.close()

    def _secure(self, client: socket.socket) -> SocketChannel | None:
        tune_tcp_socket(client)
        client.settimeout(HANDSHAKE_TIMEOUT_S)
        if client.recv(1, socket.MSG_PEEK) != TLS_HANDSHAKE_BYTE:
            # App versions before TLS talk first, in clear; tell them why this will not work
            text = "Actualiza la app del iPad: el Wi-Fi ahora va cifrado.".encode()
            client.sendall(struct.pack(">BH", OP_STATUS, len(text)) + text)
            client.shutdown(socket.SHUT_WR)
            # Closing with unread data resets the connection and can discard the message
            client.settimeout(1.0)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and client.recv(4096):
                pass
            return None
        tls = self._identity.context.wrap_socket(client, server_side=True, do_handshake_on_connect=False)
        channel = SocketChannel(tls)
        try:
            channel.handshake(HANDSHAKE_TIMEOUT_S)
        except BaseException:
            channel.close()
            raise
        return channel

    def _authenticate(self, channel: SocketChannel, writer: PacketWriter, address: str) -> bool:
        # An iPad switching from USB to Wi-Fi needs a moment to leave its previous session
        busy_until = time.monotonic() + BUSY_GRACE_S
        while self._is_busy_for(address) and time.monotonic() < busy_until:
            if self._stop_event.wait(0.1):
                return False
        if self._is_busy_for(address):
            writer.send_status("Ya hay otro iPad conectado a este PC.")
            return False
        deadline = time.monotonic() + PIN_ENTRY_TIMEOUT_S
        for _ in range(MAX_ATTEMPTS_PER_CONNECTION):
            locked = self._guard.seconds_locked(address)
            if locked > 0:
                writer.send_status(f"Demasiados PIN incorrectos. Espera {math.ceil(locked)} s.")
                return False
            nonce = generate_nonce()
            writer.send_auth_challenge(nonce)
            response = self._read_response(channel, deadline, address)
            if response is None:
                writer.send_status("Se requiere autenticación por PIN.")
                return False
            if verify_pin_hmac(self._get_pin(), nonce, self._identity.fingerprint, response):
                self._guard.record_success(address)
                writer.send_auth_result(True)
                print(f"[Wi-Fi] 🟢 Cliente autenticado: {address}")
                return True
            self._guard.record_failure(address)
            print(f"[Wi-Fi] ❌ PIN incorrecto desde {address}.")
            writer.send_auth_result(False)
            self._notify_pin(address)
        return False

    def _read_response(self, channel: SocketChannel, deadline: float, address: str) -> bytes | None:
        while time.monotonic() < deadline:
            try:
                opcode = channel.recv_exact(1, SAVED_PIN_TIMEOUT_S)[0]
            except TimeoutError:
                # A paired iPad answers right away; a slow answer means someone has to read the PIN
                self._notify_pin(address)
                continue
            if opcode == OP_AUTH_RESPONSE:
                return channel.recv_exact(32, HANDSHAKE_TIMEOUT_S)
            if opcode not in (OP_CMD_ACK, OP_PONG):
                return None
        return None

    def _notify_pin(self, address: str) -> None:
        now = time.monotonic()
        if now - self._last_notify >= NOTIFY_INTERVAL_S:
            self._last_notify = now
            self._backend.notify_pin(address, self._get_pin())
