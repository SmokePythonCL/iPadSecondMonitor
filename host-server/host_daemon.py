#!/usr/bin/env python3
"""Unified USB (usbmuxd) and Wi-Fi (TLS + PIN) host daemon for iPad Second Monitor."""

from __future__ import annotations

import argparse
import os
import signal
import socket
import sys
import threading

from backend import HostBackend, create_backend
from channel import SocketChannel
from config_manager import get_config_dir, load_config, set_pin
from protocol import PacketWriter
from session import ActiveSession
from tls_identity import HostIdentity, IdentityError, load_identity
from usbmux_client import UsbmuxWatcher
from wifi_server import WifiServer, get_local_ipv4_addresses

SESSION_END_TIMEOUT_S = 20.0
USB_PEER = "usb"


class HostDaemon:
    """Coordinates idle USB and Wi-Fi listeners around at most one active session."""

    def __init__(
        self,
        backend: HostBackend,
        mode: str,
        usb_port: int,
        wifi_port: int,
        enable_mdns: bool,
        identity: HostIdentity | None,
    ) -> None:
        self._backend = backend
        self._mode = mode
        self._usb_port = usb_port
        self._wifi_port = wifi_port
        self._enable_mdns = enable_mdns
        self._identity = identity
        self._session_lock = threading.Lock()
        self._session: ActiveSession | None = None
        self._session_idle = threading.Event()
        self._session_idle.set()
        self._stopping = False
        self._usbmux: UsbmuxWatcher | None = None
        self._wifi: WifiServer | None = None

    @property
    def wifi_port(self) -> int:
        return self._wifi.port if self._wifi is not None else self._wifi_port

    def _is_busy_for(self, peer: str) -> bool:
        """An iPad may always replace its own session, which it probably lost without us noticing."""
        with self._session_lock:
            return self._session is not None and self._session.peer != peer

    def _is_busy(self) -> bool:
        with self._session_lock:
            return self._session is not None

    def serve(self, channel: SocketChannel, writer: PacketWriter, label: str, peer: str, is_wifi: bool) -> None:
        """Run a session to its end, replacing a stale one from the same peer."""
        fingerprint = self._identity.fingerprint if self._identity is not None else None
        session = ActiveSession(self._backend, channel, writer, label, peer, is_wifi, fingerprint)
        if not self._claim(session):
            writer.send_status("Ya hay otro iPad conectado a este PC.")
            channel.finish()
            return
        try:
            session.run()
        finally:
            with self._session_lock:
                self._session = None
                self._session_idle.set()
            if self._usbmux is not None:
                self._usbmux.notify_session_ended()

    def _claim(self, session: ActiveSession) -> bool:
        with self._session_lock:
            previous = self._session
        if previous is not None and previous.peer == session.peer:
            print("[Sesión] El mismo iPad volvió a conectarse; se cierra la sesión anterior.")
            previous.close()
            self._session_idle.wait(SESSION_END_TIMEOUT_S)
        with self._session_lock:
            if self._session is not None or self._stopping:
                return False
            self._session = session
            self._session_idle.clear()
            return True

    def _on_usb_connected(self, sock: socket.socket, label: str) -> None:
        channel = SocketChannel(sock)
        writer = PacketWriter(channel)
        try:
            writer.send_auth_result(True)
            self.serve(channel, writer, label, USB_PEER, is_wifi=False)
        finally:
            channel.close()

    def _on_wifi_authenticated(self, channel: SocketChannel, writer: PacketWriter, address: str) -> None:
        self.serve(channel, writer, f"Wi-Fi ({address})", address, is_wifi=True)

    def start(self) -> bool:
        """Start the enabled listeners. Returns False if none could start."""
        self._backend.prepare()
        if self._mode in ("auto", "wifi"):
            self._start_wifi()
        if self._mode in ("auto", "usb"):
            self._usbmux = UsbmuxWatcher(self._usb_port, self._on_usb_connected, self._is_busy)
            self._usbmux.start()
            print(f"[USB] 🔍 Esperando iPads por cable (puerto {self._usb_port}).")
        return self._wifi is not None or self._usbmux is not None

    def _start_wifi(self) -> None:
        if self._identity is None:
            return
        wifi = WifiServer(
            backend=self._backend,
            port=self._wifi_port,
            identity=self._identity,
            get_pin=lambda: load_config()["pin"],
            on_authenticated=self._on_wifi_authenticated,
            is_busy_for=self._is_busy_for,
            enable_mdns=self._enable_mdns,
        )
        try:
            wifi.start()
        except OSError as exc:
            print(f"[Wi-Fi] ❌ Desactivado: no se pudo abrir el puerto {self._wifi_port} ({exc}).")
            return
        self._wifi = wifi
        addresses = ", ".join(get_local_ipv4_addresses()) or "IP local"
        print(f"[Wi-Fi] 🔐 Escuchando en {addresses}:{wifi.port}. Consulta el PIN con --show-pin.")

    def shutdown(self) -> None:
        """Stop listening and wait until the active session has released the desktop."""
        with self._session_lock:
            self._stopping = True
            session = self._session
        if self._wifi is not None:
            self._wifi.stop()
        if session is not None:
            session.close()
            self._session_idle.wait(SESSION_END_TIMEOUT_S)
        if self._usbmux is not None:
            self._usbmux.stop()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="iPad Second Monitor - Host Daemon (USB + Wi-Fi)")
    parser.add_argument("--mode", choices=("auto", "usb", "wifi"), help="Modo de conexión (por defecto config: auto)")
    parser.add_argument("--usb-port", type=int, help="Puerto TCP en iPad para USB usbmuxd (por defecto 8888)")
    parser.add_argument("--wifi-port", type=int, help="Puerto TCP de escucha Wi-Fi en el PC (por defecto 8889)")
    parser.add_argument("--no-mdns", action="store_true", help="Desactiva el anuncio Bonjour/mDNS")
    parser.add_argument("--show-pin", action="store_true", help="Muestra el PIN actual e IPs Wi-Fi y sale")
    parser.add_argument("--set-pin", type=str, help="Define un nuevo PIN Wi-Fi (mínimo 4 caracteres) y sale")
    if sys.platform == "win32":
        parser.add_argument("--list-monitors", action="store_true", help="Lista los monitores capturables y sale")
        parser.add_argument("--monitor", help="Monitor a capturar, p. ej. \\\\.\\DISPLAY2 (por defecto: automático)")
    else:
        parser.add_argument("--reset-portal", action="store_true", help="Olvida la pantalla elegida y sale")
    return parser.parse_args()


def _show_pin(cfg: dict, wifi_port: int) -> None:
    print(f"PIN Wi-Fi actual : {cfg['pin']}")
    print(f"IPs locales      : {', '.join(get_local_ipv4_addresses()) or 'No detectada'}")
    print(f"Puerto Wi-Fi TCP : {wifi_port}")
    try:
        fingerprint = load_identity().fingerprint.hex()
        print(f"Huella del PC    : {' '.join(fingerprint[i : i + 4] for i in range(0, 16, 4)).upper()}")
    except IdentityError as exc:
        print(f"Huella del PC    : no disponible ({exc})")


def _prepare_output() -> None:
    if sys.stdout is None:
        # pythonw.exe, used to start with Windows, has no console
        sys.stdout = sys.stderr = open(get_config_dir() / "daemon.log", "w", encoding="utf-8", buffering=1)
        return
    # Windows consoles default to a legacy code page that cannot print these messages
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def main() -> int:
    cfg = load_config()
    _prepare_output()
    args = parse_args()
    wifi_port = args.wifi_port or int(cfg["wifi_port"])

    if args.set_pin is not None:
        try:
            set_pin(args.set_pin)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print("PIN actualizado.")
        return 0
    if args.show_pin:
        _show_pin(cfg, wifi_port)
        return 0
    if getattr(args, "list_monitors", False):
        from windows_display import print_monitors

        print_monitors()
        return 0

    backend = create_backend(getattr(args, "monitor", None))
    if getattr(args, "reset_portal", False):
        backend.forget_display_choice()
        print("Selección de pantalla reiniciada.")
        return 0

    mode = args.mode or str(cfg["mode"])
    print(f"iPad Second Monitor para {backend.name} (modo {mode}, PID {os.getpid()})")
    if backend.experimental:
        print(f"⚠️  EXPERIMENTAL: el soporte para {backend.name} no se ha probado en hardware real.")

    try:
        identity = load_identity()
    except IdentityError as exc:
        identity = None
        print(f"[Wi-Fi] ❌ Desactivado: no hay certificado para cifrar ({exc}).")

    daemon = HostDaemon(
        backend=backend,
        mode=mode,
        usb_port=args.usb_port or int(cfg["usb_port"]),
        wifi_port=wifi_port,
        enable_mdns=not args.no_mdns,
        identity=identity,
    )
    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda _signum, _frame: stop.set())

    if not daemon.start():
        return 1
    # Windows cannot interrupt an untimed wait with Ctrl+C
    while not stop.wait(1.0 if sys.platform == "win32" else None):
        pass
    print("[Daemon] Cerrando…")
    daemon.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
