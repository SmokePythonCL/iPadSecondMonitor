"""Full-duplex socket channel with deadlines, shared by USB (plain) and Wi-Fi (TLS)."""

from __future__ import annotations

import select
import socket
import ssl
import sys
import threading
import time
from typing import Any, Callable

SEND_TIMEOUT_S = 5.0
_SEND_CHUNK = 64 * 1024
# On Windows, shutting a socket down does not wake a select() on it, so waits have to look around
_MAX_WAIT_S = 0.25 if sys.platform == "win32" else None


class SocketChannel:
    """Non-blocking socket wrapper that one thread can read while others write.

    A blocking ``SSLSocket`` is not safe to share that way, and a blocking ``sendall`` never gives up
    on a peer that stopped reading. Here every socket call is non-blocking under a short lock, and the
    waiting happens in ``select`` outside of it.
    """

    def __init__(self, sock: socket.socket, send_timeout: float = SEND_TIMEOUT_S) -> None:
        self._sock = sock
        self._send_timeout = send_timeout
        self._lock = threading.Lock()
        self._closed = False
        self._waiters = 0
        sock.setblocking(False)

    @property
    def closed(self) -> bool:
        return self._closed

    def _run(self, operation: Callable[[], Any], timeout: float | None, waits_to_write: bool) -> Any:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                if self._closed:
                    raise ConnectionError("Canal cerrado")
                try:
                    return operation()
                except ssl.SSLWantReadError:
                    wait_write = False
                except ssl.SSLWantWriteError:
                    wait_write = True
                except (BlockingIOError, InterruptedError):
                    wait_write = waits_to_write
                fd = self._sock.fileno()
                self._waiters += 1

            try:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("El par remoto no responde")
                if _MAX_WAIT_S is not None:
                    remaining = _MAX_WAIT_S if remaining is None else min(remaining, _MAX_WAIT_S)
                if wait_write:
                    # Windows reports a failed connection through the "exceptional" set
                    select.select([], [fd], [fd], remaining)
                else:
                    select.select([fd], [], [], remaining)
            except ValueError as exc:
                raise ConnectionError("Canal cerrado") from exc
            finally:
                with self._lock:
                    self._waiters -= 1
                    self._release_if_idle()

    def _release_if_idle(self) -> None:
        """Free the descriptor once nobody waits on it; its number could be reused under a waiter."""
        if self._closed and self._waiters == 0:
            try:
                self._sock.close()
            except OSError:
                pass

    def handshake(self, timeout: float) -> None:
        """Complete a TLS handshake within ``timeout`` overall, which a blocking one cannot promise."""
        self._run(self._sock.do_handshake, timeout, waits_to_write=False)  # type: ignore[attr-defined]

    def recv_exact(self, n: int, timeout: float | None = None) -> bytes:
        """Read exactly n bytes, or raise ConnectionError on EOF.

        Raises TimeoutError if they have not all arrived within ``timeout``, however steadily they drip.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            left = None if deadline is None else deadline - time.monotonic()
            chunk = self._run(lambda: self._sock.recv(remaining), left, waits_to_write=False)
            if not chunk:
                raise ConnectionError("Conexión cerrada por el par remoto")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def send_all(self, data: bytes) -> None:
        """Write everything, raising TimeoutError once the peer stops draining for send_timeout."""
        view = memoryview(data)
        while view:
            sent = self._run(lambda: self._sock.send(view[:_SEND_CHUNK]), self._send_timeout, waits_to_write=True)
            view = view[sent:]

    def finish(self, timeout: float = 1.0) -> None:
        """Close after the peer has read what was sent.

        Closing with unread input resets the connection, which can discard our last message.
        """
        try:
            with self._lock:
                if self._closed:
                    return
                self._sock.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                left = deadline - time.monotonic()
                if not self._run(lambda: self._sock.recv(4096), left, waits_to_write=False):
                    break
        except (OSError, ValueError):
            pass
        self.close()

    def close(self) -> None:
        """Close the socket, waking any thread blocked reading from it."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError):
                pass
            self._release_if_idle()


def tune_tcp_socket(sock: socket.socket) -> None:
    """Detect dead Wi-Fi peers in seconds and keep the unsent backlog (latency) small."""
    options = [
        (socket.IPPROTO_TCP, "TCP_NODELAY", 1),
        (socket.SOL_SOCKET, "SO_KEEPALIVE", 1),
        (socket.IPPROTO_TCP, "TCP_KEEPIDLE", 5),
        (socket.IPPROTO_TCP, "TCP_KEEPINTVL", 3),
        (socket.IPPROTO_TCP, "TCP_KEEPCNT", 3),
        (socket.IPPROTO_TCP, "TCP_USER_TIMEOUT", 15_000),
        (socket.IPPROTO_TCP, "TCP_NOTSENT_LOWAT", 128 * 1024),
    ]
    for level, name, value in options:
        option = getattr(socket, name, None)
        if option is None:
            continue
        try:
            sock.setsockopt(level, option, value)
        except OSError:
            pass
