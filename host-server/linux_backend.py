"""Linux backend: KDE portal capture, PipeWire audio, uinput and Avahi."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading

from backend import CaptureCancelled, EncoderCandidate, PipelineSource
from config_manager import set_restore_token
from linux_display import apply_custom_resolution
from linux_input import LinuxInput
from linux_keyboard import LinuxKeyboard
from linux_portal import PortalSession

SINK_NAME = "ipad_monitor_audio"
SINK_DESCRIPTION = "iPad_Second_Monitor_Audio"


def _pactl(*args: str) -> str | None:
    """Run pactl and return its output, or None if it failed."""
    try:
        result = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[Audio] pactl no disponible ({exc}).")
        return None
    return result.stdout if result.returncode == 0 else None


def unload_stale_sinks() -> None:
    """Remove virtual sinks a killed daemon left behind."""
    for line in (_pactl("list", "short", "modules") or "").splitlines():
        if f"sink_name={SINK_NAME}" in line:
            _pactl("unload-module", line.split()[0])


class LinuxCapture:
    """Portal session plus the KDE output it created."""

    def __init__(self, portal: PortalSession, virtual_output: str | None) -> None:
        self._portal = portal
        self.virtual_output = virtual_output
        self.width = portal.width
        self.height = portal.height
        self.closed = portal.closed

    def open_source(self) -> PipelineSource:
        fd, target = self._portal.open_pipewire()
        # pipewiresrc duplicates the descriptor, so ours is still ours to close
        return PipelineSource(
            f"pipewiresrc fd={fd} {target} do-timestamp=true keepalive-time=1000",
            release=lambda: os.close(fd),
        )

    def close(self) -> None:
        self._portal.close()


class _AvahiPublisher:
    def __init__(self, process: subprocess.Popen) -> None:
        self._process = process

    def close(self) -> None:
        self._process.terminate()
        try:
            self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()


class LinuxBackend:
    name = "Linux"
    experimental = False
    audio_ready_message = f"Audio habilitado: elige '{SINK_DESCRIPTION}' como salida en tu PC."
    mjpeg_convert = "videoconvert n-threads=4 ! video/x-raw,format=I420"

    def prepare(self) -> None:
        unload_stale_sinks()

    def open_capture(self, size: tuple[int, int], cancel: threading.Event) -> LinuxCapture:
        portal = PortalSession()
        portal.open(size, cancel)
        virtual_output = apply_custom_resolution(*size, cancel)
        if cancel.is_set():
            portal.close()
            raise CaptureCancelled
        return LinuxCapture(portal, virtual_output)

    def forget_display_choice(self) -> None:
        set_restore_token(None)

    def create_input(self, capture: LinuxCapture) -> LinuxInput:
        return LinuxInput(capture.width, capture.height, capture.virtual_output)

    def create_keyboard(self) -> LinuxKeyboard:
        return LinuxKeyboard()

    def h264_encoders(self, bitrate_kbps: int) -> list[EncoderCandidate]:
        va_convert = "vapostproc ! video/x-raw(memory:VAMemory),format=NV12"
        va_options = f"bitrate={bitrate_kbps} key-int-max=60 b-frames=0 target-usage=7"
        return [
            EncoderCandidate("vah264lpenc", va_convert, f"vah264lpenc {va_options}"),
            EncoderCandidate("vah264enc", va_convert, f"vah264enc {va_options}"),
            EncoderCandidate(
                "x264enc",
                "videoconvert n-threads=4 ! video/x-raw,format=I420",
                f"x264enc tune=zerolatency speed-preset=ultrafast bitrate={bitrate_kbps} key-int-max=60 bframes=0",
            ),
        ]

    def open_audio_source(self) -> PipelineSource | None:
        """Create a selectable virtual sink, leaving the default output alone."""
        output = _pactl(
            "load-module",
            "module-null-sink",
            f"sink_name={SINK_NAME}",
            f"sink_properties=device.description={SINK_DESCRIPTION}",
        )
        module_id = (output or "").strip()
        if not module_id:
            return None
        return PipelineSource(
            f"pulsesrc device={SINK_NAME}.monitor buffer-time=20000 latency-time=10000",
            release=lambda: _pactl("unload-module", module_id),
        )

    def notify_pin(self, client_ip: str, pin: str) -> None:
        notify = shutil.which("notify-send")
        if not notify:
            return
        try:
            subprocess.run(
                [
                    notify,
                    "-a",
                    "iPad Second Monitor",
                    "-i",
                    "video-display",
                    f"Conexión Wi-Fi desde {client_ip}",
                    f"Introduce este PIN en tu iPad: {pin}",
                ],
                capture_output=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[Wi-Fi] No se pudo mostrar la notificación del PIN ({exc}).")

    def publish_mdns(self, service_name: str, port: int) -> _AvahiPublisher | None:
        avahi = shutil.which("avahi-publish-service")
        if not avahi:
            print("[Wi-Fi] Aviso: avahi-publish-service no encontrado; conecta manualmente por IP.")
            return None
        try:
            # --no-fail keeps it waiting when avahi-daemon is not up yet, or restarts later
            process = subprocess.Popen(
                [avahi, "--no-fail", service_name, "_ipadmonitor._tcp", str(port), "proto=3"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            print(f"[Wi-Fi] Aviso iniciando Avahi: {exc}")
            return None
        return _AvahiPublisher(process)
