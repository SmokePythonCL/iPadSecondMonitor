"""XDG ScreenCast portal session for KDE Plasma 6, written as one blocking, cancellable flow."""

from __future__ import annotations

import os
import queue
import threading
from typing import Any, Callable

from backend import CaptureCancelled, CaptureError
from config_manager import get_restore_token, set_restore_token

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"

SOURCE_MONITOR = 1
SOURCE_VIRTUAL = 4
CURSOR_EMBEDDED = 2
PERSIST_UNTIL_REVOKED = 2

_POLL_S = 0.1
_CALL_TIMEOUT_S = 30.0

_glib_loop_started = False
_glib_loop_lock = threading.Lock()


def ensure_glib_loop() -> None:
    """Lazily start DBusGMainLoop and GLib.MainLoop only when streaming starts."""
    global _glib_loop_started
    with _glib_loop_lock:
        if _glib_loop_started:
            return
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib

        DBusGMainLoop(set_as_default=True)
        loop = GLib.MainLoop()
        threading.Thread(target=loop.run, name="glib-dbus-loop", daemon=True).start()
        _glib_loop_started = True


def call_in_glib(fn: Callable[[], Any]) -> Any:
    """Run fn on the GLib thread, the only one that touches the shared D-Bus connection."""
    from gi.repository import GLib

    box: queue.Queue[tuple[Any, BaseException | None]] = queue.Queue(1)

    def run() -> bool:
        try:
            box.put((fn(), None))
        except BaseException as exc:
            box.put((None, exc))
        return False

    GLib.idle_add(run)
    try:
        value, error = box.get(timeout=_CALL_TIMEOUT_S)
    except queue.Empty as exc:
        raise CaptureError("El portal de pantalla no responde.") from exc
    if error is not None:
        raise error
    return value


class _RequestDenied(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"response={code}")
        self.code = code


class PortalSession:
    """One ScreenCast session. ``closed`` is set when the user stops sharing from the desktop."""

    _request_counter = 0

    def __init__(self) -> None:
        self.closed = threading.Event()
        self.width = 0
        self.height = 0
        self._bus: Any = None
        self._portal: Any = None
        self._screencast: Any = None
        self._sender = ""
        self._handle: str | None = None
        self._closed_match: Any = None
        self._node_id = 0
        self._pw_serial: int | None = None

    def open(self, fallback_size: tuple[int, int], cancel: threading.Event) -> None:
        """Create the session and wait for the user, reusing the saved display when possible."""
        import dbus

        try:
            ensure_glib_loop()
            call_in_glib(self._connect)
            token = get_restore_token()
            try:
                results = self._negotiate(token, cancel)
            except _RequestDenied:
                if token is None:
                    raise
                print("[Portal] Token guardado expirado o rechazado; reintentando con diálogo KDE…")
                set_restore_token(None)
                self._close_handle()
                results = self._negotiate(None, cancel)
            self._read_stream(results, fallback_size)
        except _RequestDenied as exc:
            self.close()
            raise CaptureError("Selección de pantalla cancelada en el PC.") from exc
        except dbus.DBusException as exc:
            self.close()
            raise CaptureError(f"Error del portal de pantalla: {exc.get_dbus_message()}") from exc
        except BaseException:
            self.close()
            raise

    def _connect(self) -> None:
        import dbus

        self._bus = dbus.SessionBus()
        self._sender = self._bus.get_unique_name()[1:].replace(".", "_")
        self._portal = self._bus.get_object(PORTAL_BUS, PORTAL_PATH)
        self._screencast = dbus.Interface(self._portal, SCREENCAST_IFACE)

    def _source_type(self) -> int:
        """Prefer a virtual screen; mirroring a physical one is only the fallback."""
        import dbus

        try:
            props = dbus.Interface(self._portal, "org.freedesktop.DBus.Properties")
            available = int(props.Get(SCREENCAST_IFACE, "AvailableSourceTypes"))
        except dbus.DBusException:
            available = SOURCE_MONITOR | SOURCE_VIRTUAL
        return SOURCE_VIRTUAL if available & SOURCE_VIRTUAL else SOURCE_MONITOR

    def _negotiate(self, token: str | None, cancel: threading.Event) -> dict:
        import dbus

        print("[Portal] Creando sesión ScreenCast para pantalla virtual extendida…")
        created = self._request(
            lambda req: self._screencast.CreateSession({"handle_token": req, "session_handle_token": req}), cancel
        )
        self._handle = str(created["session_handle"])
        self._closed_match = call_in_glib(self._watch_closed)

        options: dict[str, Any] = {
            "types": dbus.UInt32(call_in_glib(self._source_type)),
            "multiple": dbus.Boolean(False),
            "cursor_mode": dbus.UInt32(CURSOR_EMBEDDED),
            "persist_mode": dbus.UInt32(PERSIST_UNTIL_REVOKED),
        }
        if token:
            options["restore_token"] = dbus.String(token)
        self._request(
            lambda req: self._screencast.SelectSources(self._handle, {**options, "handle_token": req}), cancel
        )

        print("[Portal] 🔔 Solicitando inicio (restaura la pantalla guardada o muestra el diálogo de KDE)…")
        results = self._request(lambda req: self._screencast.Start(self._handle, "", {"handle_token": req}), cancel)
        if results.get("restore_token"):
            set_restore_token(str(results["restore_token"]))
        return results

    def _watch_closed(self) -> Any:
        return self._bus.add_signal_receiver(
            lambda *_args: self.closed.set(),
            signal_name="Closed",
            dbus_interface=SESSION_IFACE,
            bus_name=PORTAL_BUS,
            path=self._handle,
        )

    def _request(self, invoke: Callable[[str], Any], cancel: threading.Event) -> dict:
        """Issue one portal request and wait for its Response signal."""
        PortalSession._request_counter += 1
        token = f"ipadmon_{os.getpid()}_{PortalSession._request_counter}"
        path = f"/org/freedesktop/portal/desktop/request/{self._sender}/{token}"
        responses: queue.Queue[tuple[int, dict]] = queue.Queue()

        def subscribe_and_call() -> Any:
            # Subscribing first avoids missing a Response emitted before the call returns
            match = self._bus.add_signal_receiver(
                lambda code, results: responses.put((int(code), dict(results))),
                signal_name="Response",
                dbus_interface=REQUEST_IFACE,
                bus_name=PORTAL_BUS,
                path=path,
            )
            try:
                invoke(token)
            except BaseException:
                match.remove()
                raise
            return match

        match = call_in_glib(subscribe_and_call)
        try:
            while not cancel.is_set():
                try:
                    code, results = responses.get(timeout=_POLL_S)
                except queue.Empty:
                    continue
                if code != 0:
                    raise _RequestDenied(code)
                return results
            self._close_object(path, REQUEST_IFACE)
            raise CaptureCancelled
        finally:
            call_in_glib(match.remove)

    def _read_stream(self, results: dict, fallback_size: tuple[int, int]) -> None:
        streams = results.get("streams") or []
        if not streams:
            raise CaptureError("No se seleccionó ninguna pantalla en el PC.")
        self._node_id = int(streams[0][0])
        props = dict(streams[0][1]) if len(streams[0]) > 1 else {}
        size = props.get("size")
        if size and len(size) == 2 and int(size[0]) > 0 and int(size[1]) > 0:
            self.width, self.height = int(size[0]), int(size[1])
        else:
            self.width, self.height = fallback_size
        serial = props.get("pipewire-serial")
        self._pw_serial = int(serial) if serial is not None else None
        print(f"[Portal] ✅ Stream activo (Node={self._node_id}, {self.width}x{self.height}).")

    def open_pipewire(self) -> tuple[int, str]:
        """Return a new PipeWire fd owned by the caller and the property that targets our stream."""
        import dbus

        if self._handle is None:
            raise CaptureError("La sesión de pantalla ya se cerró.")

        def open_remote() -> int:
            return int(self._screencast.OpenPipeWireRemote(self._handle, dbus.Dictionary(signature="sv")).take())

        try:
            fd = call_in_glib(open_remote)
        except dbus.DBusException as exc:
            raise CaptureError(f"Error abriendo PipeWire: {exc.get_dbus_message()}") from exc
        # PipeWire 1.6+ prefers the serial; older portals only report the node id
        target = f'target-object="{self._pw_serial}"' if self._pw_serial is not None else f'path="{self._node_id}"'
        return fd, target

    def _close_object(self, path: str, interface: str) -> None:
        import dbus

        def close() -> None:
            dbus.Interface(self._bus.get_object(PORTAL_BUS, path, introspect=False), interface).Close()

        try:
            call_in_glib(close)
        except (dbus.DBusException, CaptureError):
            pass  # Already gone, which is the state we want

    def _close_handle(self) -> None:
        match, self._closed_match = self._closed_match, None
        handle, self._handle = self._handle, None
        if match is not None:
            call_in_glib(match.remove)
        if handle:
            self._close_object(handle, SESSION_IFACE)

    def close(self) -> None:
        """End the session, which also removes the virtual screen."""
        self._close_handle()
        self.closed.set()
