"""Lazy GStreamer loading, shared by video and audio."""

from __future__ import annotations

import threading
from typing import Any

_gst: Any = None
_gst_lock = threading.Lock()


def ensure_gst_initialized() -> Any:
    """Import and initialize GStreamer only when a stream starts."""
    global _gst
    with _gst_lock:
        if _gst is None:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gst

            Gst.init(None)
            _gst = Gst
        return _gst


def pull_bytes(gst: Any, sink: Any, timeout_ns: int) -> tuple[bytes, bool] | None:
    """Pull one buffer from an appsink as (payload, is_keyframe), or None on timeout or EOS."""
    sample = sink.emit("try-pull-sample", timeout_ns)
    if sample is None:
        return None
    buffer = sample.get_buffer()
    ok, info = buffer.map(gst.MapFlags.READ)
    if not ok:
        return None
    try:
        return bytes(info.data), not buffer.has_flags(gst.BufferFlags.DELTA_UNIT)
    finally:
        buffer.unmap(info)


def poll_failure(gst: Any, pipeline: Any) -> str | None:
    """Return why the pipeline ended, or None while it is healthy."""
    message = pipeline.get_bus().pop_filtered(gst.MessageType.ERROR | gst.MessageType.EOS)
    if message is None:
        return None
    if message.type == gst.MessageType.EOS:
        return "la fuente terminó"
    error, _debug = message.parse_error()
    return error.message
