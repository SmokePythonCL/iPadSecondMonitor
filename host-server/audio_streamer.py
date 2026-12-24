"""Low-latency PCM streamer from the host audio source to the iPad speakers."""

from __future__ import annotations

import threading
from typing import Any

from backend import HostBackend, PipelineSource
from gst_support import ensure_gst_initialized, poll_failure, pull_bytes
from protocol import PacketWriter

PULL_TIMEOUT_NS = 100_000_000
JOIN_TIMEOUT_S = 6.0


class AudioStreamer:
    """Streams 48 kHz stereo S16LE PCM. Its worker thread owns the pipeline and the source."""

    def __init__(self, backend: HostBackend) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def start(self, writer: PacketWriter) -> bool:
        """Open the audio source and start streaming. Returns False if there is none."""
        with self._lock:
            self._stop_locked()
            source = self._backend.open_audio_source()
            if source is None:
                return False
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run, args=(source, writer, self._stop), name="audio-streamer", daemon=True
            )
            self._thread.start()
            print("[Audio] 🔊 Enviando audio al iPad.")
            return True

    def stop(self) -> None:
        """Stop streaming and release the source."""
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(JOIN_TIMEOUT_S)
        self._stop = self._thread = None

    def _run(self, source: PipelineSource, writer: PacketWriter, stop: threading.Event) -> None:
        gst: Any = None
        pipeline: Any = None
        try:
            gst = ensure_gst_initialized()
            pipeline = gst.parse_launch(
                f"{source.fragment} ! audioconvert ! audioresample ! "
                "audio/x-raw,format=S16LE,channels=2,rate=48000,layout=interleaved ! "
                "appsink name=sink emit-signals=false sync=false max-buffers=4 drop=true"
            )
            sink = pipeline.get_by_name("sink")
            if pipeline.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
                raise RuntimeError(poll_failure(gst, pipeline) or "la fuente de audio no arrancó")
            while not stop.is_set():
                pulled = pull_bytes(gst, sink, PULL_TIMEOUT_NS)
                if pulled is not None:
                    if pulled[0] and not writer.send_audio(pulled[0]):
                        break
                    continue
                failure = poll_failure(gst, pipeline)
                if failure is not None:
                    print(f"[Audio] El audio se detuvo: {failure}.")
                    writer.send_status("El audio se detuvo en el PC. Vuelve a activarlo desde el menú.")
                    break
        except Exception as exc:
            print(f"[Audio] No se pudo transmitir: {exc}")
            writer.send_status("No se pudo transmitir el audio del PC.")
        finally:
            if pipeline is not None:
                pipeline.set_state(gst.State.NULL)
            source.release()
