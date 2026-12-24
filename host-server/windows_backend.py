"""Windows backend: D3D11 capture, WASAPI audio, Win32 input and zeroconf.

EXPERIMENTAL: written against the documented APIs and covered by CI, but never run with a real iPad.
"""

from __future__ import annotations

import threading

from backend import CaptureCancelled, CaptureError, EncoderCandidate, PipelineSource
from windows_api import user32
from windows_display import Monitor, choose_monitor, enable_dpi_awareness, list_monitors, set_virtual_resolution
from windows_input import WindowsInput, WindowsKeyboard

MB_ICONINFORMATION = 0x40
MB_SETFOREGROUND = 0x10000
MODE_SWITCH_SETTLE_S = 1.0

_GPU_NV12 = "d3d11convert ! video/x-raw(memory:D3D11Memory),format=NV12"
_CPU_I420 = f"{_GPU_NV12} ! d3d11download ! videoconvert ! video/x-raw,format=I420"


class WindowsCapture:
    def __init__(self, monitor: Monitor) -> None:
        self.monitor = monitor
        self.width = monitor.width
        self.height = monitor.height
        self.closed = threading.Event()

    def open_source(self) -> PipelineSource:
        return PipelineSource(
            f"d3d11screencapturesrc monitor-handle={self.monitor.handle} show-cursor=true ! "
            "video/x-raw(memory:D3D11Memory),framerate=60/1"
        )

    def close(self) -> None:
        self.closed.set()


class _ZeroconfPublisher:
    def __init__(self, service_name: str, port: int, addresses: list[str]) -> None:
        from zeroconf import ServiceInfo, Zeroconf

        service_type = "_ipadmonitor._tcp.local."
        self._info = ServiceInfo(
            service_type,
            f"{service_name.replace('.', '-')}.{service_type}",
            port=port,
            parsed_addresses=addresses,
            properties={"proto": "3"},
        )
        self._zeroconf = Zeroconf()
        try:
            self._zeroconf.register_service(self._info, allow_name_change=True)
        except BaseException:
            self._zeroconf.close()
            raise

    def close(self) -> None:
        self._zeroconf.unregister_service(self._info)
        self._zeroconf.close()


class WindowsBackend:
    name = "Windows"
    experimental = True
    audio_ready_message = "Audio habilitado: el iPad reproduce lo mismo que tu PC."
    mjpeg_convert = _CPU_I420

    def __init__(self, monitor: str | None = None) -> None:
        self._requested_monitor = monitor
        self._skip = 0
        self._pin_notice = threading.Lock()

    def prepare(self) -> None:
        enable_dpi_awareness()

    def _find_monitor(self) -> Monitor:
        monitor = choose_monitor(list_monitors(), self._requested_monitor, self._skip)
        if monitor is None:
            wanted = self._requested_monitor
            raise CaptureError(f"No existe el monitor {wanted}." if wanted else "Windows no informó ningún monitor.")
        return monitor

    def open_capture(self, size: tuple[int, int], cancel: threading.Event) -> WindowsCapture:
        monitor = self._find_monitor()
        # The iPad reports its portrait size; the desktop is landscape
        if set_virtual_resolution(monitor, max(size) & ~1, min(size) & ~1):
            if cancel.wait(MODE_SWITCH_SETTLE_S):
                raise CaptureCancelled
            # The new mode may come with a new handle and position
            monitor = self._find_monitor()
        kind = "extendido" if monitor.is_virtual else "duplicado"
        print(f"[Pantalla] Capturando {monitor.device} ({monitor.width}x{monitor.height}, {kind}).")
        return WindowsCapture(monitor)

    def forget_display_choice(self) -> None:
        """There is no system dialog to choose from, so move on to the next monitor."""
        self._requested_monitor = None
        self._skip += 1

    def create_input(self, capture: WindowsCapture) -> WindowsInput:
        return WindowsInput(capture.monitor)

    def create_keyboard(self) -> WindowsKeyboard:
        return WindowsKeyboard()

    def h264_encoders(self, bitrate_kbps: int) -> list[EncoderCandidate]:
        media_foundation = f"mfh264enc bitrate={bitrate_kbps}"
        return [
            # Each GPU driver decides which of these properties exist, hence the plain second try
            EncoderCandidate("mfh264enc", _GPU_NV12, f"{media_foundation} low-latency=true gop-size=60"),
            EncoderCandidate("mfh264enc", _GPU_NV12, media_foundation),
            EncoderCandidate(
                "x264enc",
                _CPU_I420,
                f"x264enc tune=zerolatency speed-preset=ultrafast bitrate={bitrate_kbps} key-int-max=60 bframes=0",
            ),
            EncoderCandidate(
                "openh264enc", _CPU_I420, f"openh264enc complexity=low bitrate={bitrate_kbps * 1000} gop-size=60"
            ),
        ]

    def open_audio_source(self) -> PipelineSource | None:
        return PipelineSource("wasapi2src loopback=true low-latency=true")

    def notify_pin(self, client_ip: str, pin: str) -> None:
        if not self._pin_notice.acquire(blocking=False):
            return  # The previous one is still open

        def show() -> None:
            user32().MessageBoxW(
                None,
                f"Conexión desde {client_ip}.\nIntroduce este PIN en tu iPad: {pin}",
                "iPad Second Monitor",
                MB_ICONINFORMATION | MB_SETFOREGROUND,
            )
            self._pin_notice.release()

        # The box stays until dismissed, so it cannot hold up the connection it is about
        threading.Thread(target=show, name="pin-notice", daemon=True).start()

    def publish_mdns(self, service_name: str, port: int) -> _ZeroconfPublisher | None:
        from wifi_server import get_local_ipv4_addresses

        try:
            return _ZeroconfPublisher(service_name, port, get_local_ipv4_addresses())
        except ImportError:
            print("[Wi-Fi] Aviso: falta el paquete zeroconf; conecta manualmente por IP.")
        except Exception as exc:  # zeroconf has its own hierarchy, and discovery is optional
            print(f"[Wi-Fi] Aviso: no se pudo anunciar el servicio ({exc}).")
        return None
