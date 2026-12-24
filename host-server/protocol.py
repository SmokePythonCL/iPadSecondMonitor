"""Binary framing protocol and challenge-response auth helpers."""

from __future__ import annotations

import hashlib
import hmac
import os
import struct
import threading

from channel import SocketChannel

# Host -> Client opcodes
OP_FRAME_MJPEG = 0x01
OP_STATUS = 0x02
OP_FRAME_H264 = 0x04
OP_AUTH = 0x06
OP_AUDIO_PCM = 0x07
OP_STREAM_STOPPED = 0x08
OP_PING = 0x09
OP_HOST_IDENTITY = 0x0A

# Auth statuses
AUTH_REQUIRED = 0x00
AUTH_OK = 0x01
AUTH_FAILED = 0x02

# Client -> Host opcodes
OP_CMD_START = 0x01
OP_CMD_STOP = 0x02
OP_TOUCH_EVENT = 0x03
OP_CMD_ACK = 0x05
OP_AUTH_RESPONSE = 0x06
OP_CMD_RESET_PORTAL = 0x07
OP_MT_EVENT = 0x08
OP_CMD_AUDIO = 0x09
OP_PONG = 0x0A
OP_REQUEST_KEYFRAME = 0x0B
OP_KEY_EVENT = 0x0C
OP_TEXT_INPUT = 0x0D

# Touch event types
TOUCH_DOWN = 0
TOUCH_MOVE = 1
TOUCH_UP = 2
TOUCH_RIGHT_CLICK = 3
TOUCH_SCROLL = 4

# Codec preferences
CODEC_AUTO = 0
CODEC_MJPEG = 1

H264_FLAG_KEYFRAME = 0x01


def generate_nonce() -> bytes:
    """Generate a 32-byte cryptographically random auth challenge."""
    return os.urandom(32)


def compute_pin_hmac(pin: str, nonce: bytes, fingerprint: bytes) -> bytes:
    """Prove knowledge of the PIN for the one host certificate the client is talking to.

    Binding the certificate makes the proof useless to a relay that presents its own.
    """
    return hmac.new(pin.encode("utf-8"), nonce + fingerprint, hashlib.sha256).digest()


def verify_pin_hmac(pin: str, nonce: bytes, fingerprint: bytes, response: bytes) -> bool:
    """Verify client HMAC response in constant time."""
    return hmac.compare_digest(compute_pin_hmac(pin, nonce, fingerprint), response)


class PacketWriter:
    """Thread-safe packet framer so concurrent threads never interleave bytes."""

    def __init__(self, channel: SocketChannel) -> None:
        self._channel = channel
        self._lock = threading.Lock()

    def close(self) -> None:
        """Close the channel. Never waits for a send in progress; it aborts it."""
        self._channel.close()

    @property
    def closed(self) -> bool:
        return self._channel.closed

    def _send_bytes(self, data: bytes) -> bool:
        with self._lock:
            try:
                self._channel.send_all(data)
                return True
            except OSError:
                # A partial packet cannot be resumed. Closing also wakes the session reader,
                # which would otherwise keep a dead session busy.
                self._channel.close()
                return False

    def send_status(self, text: str) -> bool:
        """Send UTF-8 status banner message to the iPad."""
        payload = text.encode("utf-8")[:65535]
        header = struct.pack(">BH", OP_STATUS, len(payload))
        return self._send_bytes(header + payload)

    def send_mjpeg(self, jpeg_bytes: bytes) -> bool:
        """Send an MJPEG video frame."""
        header = struct.pack(">BI", OP_FRAME_MJPEG, len(jpeg_bytes))
        return self._send_bytes(header + jpeg_bytes)

    def send_h264(self, au_bytes: bytes, is_keyframe: bool) -> bool:
        """Send an Annex-B H.264 Access Unit with keyframe flag."""
        flags = H264_FLAG_KEYFRAME if is_keyframe else 0x00
        header = struct.pack(">BBI", OP_FRAME_H264, flags, len(au_bytes))
        return self._send_bytes(header + au_bytes)

    def send_audio(self, pcm_bytes: bytes) -> bool:
        """Send raw 48kHz S16LE stereo PCM audio chunk."""
        header = struct.pack(">BI", OP_AUDIO_PCM, len(pcm_bytes))
        return self._send_bytes(header + pcm_bytes)

    def send_auth_challenge(self, nonce: bytes) -> bool:
        """Request PIN authentication with a 32-byte nonce."""
        header = struct.pack(">BB", OP_AUTH, AUTH_REQUIRED)
        return self._send_bytes(header + nonce)

    def send_auth_result(self, ok: bool) -> bool:
        """Notify client whether authentication succeeded or failed."""
        status = AUTH_OK if ok else AUTH_FAILED
        return self._send_bytes(struct.pack(">BB", OP_AUTH, status))

    def send_stream_stopped(self) -> bool:
        """Tell the client that no more frames are coming."""
        return self._send_bytes(bytes([OP_STREAM_STOPPED]))

    def send_ping(self) -> bool:
        """Heartbeat; one byte, so clients that predate it just skip it."""
        return self._send_bytes(bytes([OP_PING]))

    def send_host_identity(self, fingerprint: bytes) -> bool:
        """Hand over the Wi-Fi certificate fingerprint through the trusted USB cable."""
        return self._send_bytes(bytes([OP_HOST_IDENTITY]) + fingerprint)
