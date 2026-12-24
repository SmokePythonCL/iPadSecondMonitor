"""Lazy GStreamer loading, shared by video and audio."""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

_gst: Any = None
_gst_lock = threading.Lock()


def _activate_windows_wheels() -> None:
    """The PyPI wheels keep gi, typelibs and plugins in their own folders; expose them."""
    import gstreamer_libs

    env = gstreamer_libs.gstreamer_env()
    os.environ.update(env)
    for path in reversed(env.get("PYTHONPATH", "").split(os.pathsep)):
        if path and path not in sys.path:
            sys.path.insert(0, path)
    for path in env.get("PATH", "").split(os.pathsep):
        if "gstreamer" in path and os.path.isdir(path):
            os.add_dll_directory(path)  # type: ignore[attr-defined]


def ensure_gst_initialized() -> Any:
    """Import and initialize GStreamer only when a stream starts."""
    global _gst
    with _gst_lock:
        if _gst is None:
            if sys.platform == "win32":
                _activate_windows_wheels()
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
