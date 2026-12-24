"""Screen encoding pipeline: hardware H.264 first, then software, then MJPEG."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any

from backend import Capture, CaptureError, EncoderCandidate, HostBackend
from gst_support import ensure_gst_initialized, poll_failure, pull_bytes
from protocol import CODEC_MJPEG, PacketWriter

PULL_TIMEOUT_NS = 100_000_000
FIRST_FRAME_TIMEOUT_S = 8.0
# A pipeline that delivered frames for this long is restarted as is
HEALTHY_RUN_S = 10.0
MIN_KEYFRAME_INTERVAL_S = 0.25
STATS_INTERVAL_S = 30.0

# Raw frames are the only ones safe to drop: losing an encoded one corrupts every frame up to the
# next keyframe. The appsink therefore blocks, and this queue sheds load ahead of the encoder.
_DROP_RAW = "queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream"
_SINK = "appsink name=sink emit-signals=false sync=false max-buffers=1 drop=false"


@dataclass
class EncoderChain:
    fragment: str
    label: str
    is_h264: bool


class _Outcome(Enum):
    STOPPED = auto()
    FAILED = auto()
    INTERRUPTED = auto()  # It had been working, so its encoder is not to blame


def h264_chain(candidate: EncoderCandidate) -> EncoderChain:
    return EncoderChain(
        f"{_DROP_RAW} ! {candidate.convert} ! {candidate.encode} ! h264parse config-interval=-1 ! "
        "video/x-h264,profile=main,stream-format=byte-stream,alignment=au",
        f"H264 ({candidate.element})",
        True,
    )


def encoder_chains(gst: Any, backend: HostBackend, codec_pref: int, is_wifi: bool) -> list[EncoderChain]:
    """List every usable encoder chain, best first. MJPEG always closes the list."""
    chains = []
    if codec_pref != CODEC_MJPEG:
        bitrate_kbps = 10_000 if is_wifi else 22_000
        chains = [
            h264_chain(candidate)
            for candidate in backend.h264_encoders(bitrate_kbps)
            if gst.ElementFactory.find(candidate.element) is not None
        ]
        if not chains:
            print("[Stream] Aviso: ningún encoder H.264 disponible; usando respaldo MJPEG.")
    quality = 65 if is_wifi else 78
    mjpeg = f"{_DROP_RAW} ! {backend.mjpeg_convert} ! jpegenc quality={quality} idct-method=ifast"
    return [*chains, EncoderChain(mjpeg, "MJPEG", False)]


class VideoStreamer:
    """Encodes one capture into a PacketWriter. ``run`` blocks until stopped or out of options."""

    def __init__(self, backend: HostBackend) -> None:
        self._backend = backend
        self._keyframe_requested = threading.Event()

    def request_keyframe(self) -> None:
        """Ask for an IDR frame: the client has nothing to decode the current ones against."""
        self._keyframe_requested.set()

    def run(
        self, capture: Capture, writer: PacketWriter, codec_pref: int, is_wifi: bool, stop: threading.Event
    ) -> None:
        """Stream until ``stop``, the capture closing, or the client leaving.

        Raises CaptureError when no encoder manages to deliver frames.
        """
        gst = ensure_gst_initialized()
        chains = encoder_chains(gst, self._backend, codec_pref, is_wifi)
        while chains:
            if stop.is_set() or capture.closed.is_set() or writer.closed:
                return
            outcome = self._run_chain(gst, chains[0], capture, writer, stop)
            if outcome is _Outcome.STOPPED:
                return
            if outcome is _Outcome.FAILED:
                chains.pop(0)
        raise CaptureError("No se pudo codificar la pantalla. Revisa el registro del PC.")

    def _run_chain(
        self, gst: Any, chain: EncoderChain, capture: Capture, writer: PacketWriter, stop: threading.Event
    ) -> _Outcome:
        from gi.repository import GLib

        source = capture.open_source()
        pipeline = None
        try:
            pipeline = gst.parse_launch(f"{source.fragment} ! {chain.fragment} ! {_SINK}")
            if pipeline.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
                print(f"[Stream] {chain.label} no arrancó: {poll_failure(gst, pipeline) or 'sin detalle'}.")
                return _Outcome.FAILED
            return self._pump(gst, pipeline, chain, capture, writer, stop)
        except GLib.Error as exc:
            print(f"[Stream] {chain.label} no se pudo crear: {exc.message}")
            return _Outcome.FAILED
        finally:
            if pipeline is not None:
                pipeline.set_state(gst.State.NULL)
            source.release()

    def _pump(
        self,
        gst: Any,
        pipeline: Any,
        chain: EncoderChain,
        capture: Capture,
        writer: PacketWriter,
        stop: threading.Event,
    ) -> _Outcome:
        sink = pipeline.get_by_name("sink")
        started = stats_since = time.monotonic()
        last_keyframe_request = float("-inf")
        frames = 0
        streaming_since: float | None = None
        while not (stop.is_set() or capture.closed.is_set() or writer.closed):
            now = time.monotonic()
            if self._keyframe_requested.is_set() and now - last_keyframe_request >= MIN_KEYFRAME_INTERVAL_S:
                self._keyframe_requested.clear()
                last_keyframe_request = now
                structure = gst.Structure.new_from_string("GstForceKeyUnit, all-headers=(boolean)true")
                sink.send_event(gst.Event.new_custom(gst.EventType.CUSTOM_UPSTREAM, structure))

            pulled = pull_bytes(gst, sink, PULL_TIMEOUT_NS)
            if pulled is None:
                failure = poll_failure(gst, pipeline)
                if failure is None and streaming_since is None and now - started > FIRST_FRAME_TIMEOUT_S:
                    failure = "no llegó ningún frame"
                if failure is not None:
                    # Closing the capture also ends its pipeline, which is not an encoder failure
                    if capture.closed.wait(0.2):
                        break
                    print(f"[Stream] {chain.label} se detuvo: {failure}.")
                    worked = streaming_since is not None and now - streaming_since >= HEALTHY_RUN_S
                    return _Outcome.INTERRUPTED if worked else _Outcome.FAILED
                continue

            payload, is_keyframe = pulled
            if streaming_since is None:
                streaming_since = now
                print(f"[Stream] 🚀 Transmitiendo con {chain.label}.")
                writer.send_status(f"Transmisión activa ({chain.label}).")
            sent = writer.send_h264(payload, is_keyframe) if chain.is_h264 else writer.send_mjpeg(payload)
            if not sent:
                break

            frames += 1
            if now - stats_since >= STATS_INTERVAL_S:
                print(f"[Stream] {frames / (now - stats_since):.1f} FPS de media.")
                frames, stats_since = 0, now
        return _Outcome.STOPPED
