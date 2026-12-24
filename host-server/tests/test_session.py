"""End-to-end sessions against the real daemon: one regression per lifecycle bug."""

from __future__ import annotations

import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

from fakes import SOFTWARE_CONVERT, FakeBackend, FakeIPad, software_encoder, wait_until

import channel as channel_module
import protocol
import session
import wifi_server
from backend import EncoderCandidate
from config_manager import set_pin
from gst_support import ensure_gst_initialized
from host_daemon import HostDaemon
from tls_identity import load_identity

PIN = "4829"


def setUpModule() -> None:
    # The first use of GStreamer scans every plugin, which takes longer than these tests wait
    gst = ensure_gst_initialized()
    for element in ("videotestsrc", "videoconvert", "x264enc", "h264parse", "jpegenc", "appsink"):
        gst.ElementFactory.make(element, None)


class DaemonTestCase(unittest.TestCase):
    def setUp(self) -> None:
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        for name in ("XDG_CONFIG_HOME", "APPDATA"):
            patcher = mock.patch.dict(os.environ, {name: config_dir.name})
            patcher.start()
            self.addCleanup(patcher.stop)
        set_pin(PIN)
        self.identity = load_identity()
        self.backend = FakeBackend()
        self.daemon = HostDaemon(self.backend, "wifi", 0, 0, enable_mdns=False, identity=self.identity)
        self.assertTrue(self.daemon.start())
        self.addCleanup(self.daemon.shutdown)

    def connect_usb(self, **options: bool) -> FakeIPad:
        ours, theirs = socket.socketpair()
        threading.Thread(target=self.daemon._on_usb_connected, args=(ours, "USB (prueba)"), daemon=True).start()
        ipad = FakeIPad(theirs, **options)
        self.addCleanup(ipad.close)
        return ipad

    def connect_wifi(self, pin: str | None = PIN, **options: bool) -> FakeIPad:
        ipad = FakeIPad.over_wifi(self.daemon.wifi_port, pin, **options)
        self.addCleanup(ipad.close)
        return ipad

    def assertEventually(self, condition: object, timeout: float = 5.0, msg: str = "") -> None:
        self.assertTrue(wait_until(condition, timeout), msg or "no ocurrió a tiempo")

    def assertAllReleased(self) -> None:
        self.assertEventually(lambda: self.backend.open_captures == 0, msg="captura sin cerrar")
        self.assertEventually(lambda: self.backend.open_sources == 0, msg="fuente sin liberar")
        self.assertTrue(all(controller.closed for controller in self.backend.inputs))


class TestStreaming(DaemonTestCase):
    def test_start_stop_and_restart(self) -> None:
        ipad = self.connect_usb()
        for _ in range(2):
            before = ipad.frames()
            ipad.start_screen()
            self.assertEventually(lambda: ipad.frames() > before + 5)
            ipad.send(protocol.OP_CMD_STOP)
            self.assertEventually(lambda: ipad.received[protocol.OP_STATUS][-1] == "Pantalla detenida.")
            self.assertAllReleased()
        self.assertEqual(ipad.received[protocol.OP_STREAM_STOPPED], [], "el iPad pidió detener; no hay que avisarle")
        first_keyframe, first_frame = ipad.received[protocol.OP_FRAME_H264][0]
        self.assertTrue(first_keyframe)
        self.assertIn(b"\x00\x00\x00\x01", first_frame)

    def test_starting_twice_leaves_one_capture(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 2)
        ipad.start_screen()
        self.assertEventually(lambda: len(self.backend.captures) == 2)
        self.assertEventually(lambda: self.backend.open_captures == 1)

    def test_stop_while_the_desktop_dialog_is_open(self) -> None:
        self.backend.user_accepts.clear()
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertTrue(self.backend.dialog_open.wait(5))
        ipad.send(protocol.OP_CMD_STOP)
        self.assertEventually(lambda: "Pantalla detenida." in ipad.statuses())
        self.backend.user_accepts.set()
        time.sleep(0.3)
        self.assertEqual(ipad.frames(), 0)
        self.assertAllReleased()

    def test_stuck_capture_is_never_doubled(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 1)
        real_stop = session.MediaRun.stop

        def stuck(run: session.MediaRun) -> bool:
            real_stop(run)
            return False

        with mock.patch.object(session.MediaRun, "stop", stuck):
            ipad.start_screen()
            self.assertTrue(ipad.disconnected.wait(5))
        self.assertEqual(len(self.backend.captures), 1)

    def test_reset_portal_stops_the_stream(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 2)
        ipad.send(protocol.OP_CMD_RESET_PORTAL)
        self.assertEventually(lambda: self.backend.forgotten == 1)
        self.assertAllReleased()

    def test_client_is_told_when_sharing_ends_on_the_pc(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 2)
        self.backend.captures[0].closed.set()
        self.assertEventually(lambda: ipad.received[protocol.OP_STREAM_STOPPED])
        self.assertAllReleased()
        ipad.start_screen()
        self.assertEventually(lambda: len(self.backend.captures) == 2)

    def test_capture_error_reaches_the_client(self) -> None:
        self.backend.capture_error = "Selección de pantalla cancelada en el PC."
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.received[protocol.OP_STREAM_STOPPED])
        self.assertEventually(lambda: self.backend.capture_error in ipad.statuses())

    def test_broken_encoder_falls_back_to_the_next(self) -> None:
        broken = EncoderCandidate("x264enc", "video/x-raw,format=NV12,width=1", "x264enc")
        self.backend.encoders = [broken, software_encoder()]
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.received[protocol.OP_FRAME_H264])

    def test_mjpeg_is_the_last_resort(self) -> None:
        self.backend.encoders = [EncoderCandidate("no-existe", SOFTWARE_CONVERT, "no-existe")]
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.received[protocol.OP_FRAME_MJPEG])

    def test_finished_source_does_not_hang_the_stream(self) -> None:
        self.backend.source = "videotestsrc num-buffers=3 ! video/x-raw,width=320,height=240"
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.received[protocol.OP_STREAM_STOPPED], timeout=10)
        self.assertAllReleased()

    def test_keyframe_on_request(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        frames = ipad.received[protocol.OP_FRAME_H264]
        self.assertEventually(lambda: len(frames) > 5)
        position = len(frames)
        ipad.send(protocol.OP_REQUEST_KEYFRAME)
        self.assertEventually(lambda: any(key for key, _ in frames[position:]), timeout=1.5)

    def test_slow_client_never_loses_encoded_frames(self) -> None:
        # A gap in frame_num means the decoder is missing a reference and will show garbage
        # Noise at a fixed quality makes frames big enough to fill the socket while the client pauses
        self.backend.source = "videotestsrc is-live=true pattern=snow ! video/x-raw,width=640,height=480,framerate=60/1"
        encode = "x264enc tune=zerolatency speed-preset=ultrafast pass=quant quantizer=20 key-int-max=60 bframes=0"
        self.backend.encoders = [EncoderCandidate("x264enc", SOFTWARE_CONVERT, encode)]
        ipad = self.connect_usb()
        ipad.start_screen()
        frames = ipad.received[protocol.OP_FRAME_H264]
        self.assertEventually(lambda: len(frames) > 0)
        for _ in range(5):
            ipad.reading.clear()
            time.sleep(0.2)
            ipad.reading.set()
            time.sleep(0.1)
        numbers = [slice_frame_num(payload) for _, payload in list(frames)]
        for (key, _), previous, current in zip(frames[1:], numbers, numbers[1:]):
            if not key:
                self.assertEqual(current, (previous + 1) % 16, "falta un frame codificado")

    def test_audio_starts_and_stops(self) -> None:
        ipad = self.connect_usb()
        ipad.send(protocol.OP_CMD_AUDIO, b"\x01")
        self.assertEventually(lambda: len(ipad.received[protocol.OP_AUDIO_PCM]) > 3)
        ipad.send(protocol.OP_CMD_AUDIO, b"\x00")
        self.assertAllReleased()


class TestInput(DaemonTestCase):
    def test_touch_keys_and_text_reach_the_backend(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: len(self.backend.inputs) == 2)
        pointer, keyboard = self.backend.inputs
        ipad.send(protocol.OP_MT_EVENT, struct.pack(">BBfff", 3, protocol.TOUCH_DOWN, 0.5, 0.25, 1.0))
        ipad.send(protocol.OP_KEY_EVENT, struct.pack(">HB", 0xE0, 1))
        text = "ñandú 😀".encode()
        ipad.send(protocol.OP_TEXT_INPUT, struct.pack(">H", len(text)) + text)
        self.assertEventually(lambda: len(keyboard.events) == 2)
        self.assertEqual(pointer.events, [("touch", 3, protocol.TOUCH_DOWN, 0.5, 0.25)])
        self.assertEqual(keyboard.events, [("key", 0xE0, True), ("text", "ñandú 😀")])
        ipad.close()
        self.assertEventually(lambda: keyboard.closed and pointer.closed)

    def test_nan_and_failing_injection_do_not_end_the_session(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: len(self.backend.inputs) == 2)
        pointer = self.backend.inputs[0]
        ipad.send(protocol.OP_TOUCH_EVENT, struct.pack(">Bfff", protocol.TOUCH_DOWN, float("nan"), 0.0, 1.0))
        with mock.patch.object(pointer, "handle_event", side_effect=RuntimeError("fallo simulado")), mock.patch(
            "traceback.print_exc"
        ):
            ipad.send(protocol.OP_TOUCH_EVENT, struct.pack(">Bfff", protocol.TOUCH_DOWN, 0.1, 0.1, 1.0))
            before = ipad.frames()
            self.assertEventually(lambda: ipad.frames() > before + 5)
        self.assertEqual(pointer.events, [])
        self.assertFalse(ipad.disconnected.is_set())

    def test_input_without_a_stream_is_consumed_and_ignored(self) -> None:
        ipad = self.connect_usb()
        ipad.send(protocol.OP_KEY_EVENT, struct.pack(">HB", 0x04, 1))
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 1)


class TestDeadPeers(DaemonTestCase):
    def test_silent_peer_frees_the_session(self) -> None:
        with mock.patch.object(session, "PING_INTERVAL_S", 0.1), mock.patch.object(session, "PEER_TIMEOUT_S", 0.5):
            ipad = self.connect_usb()
            self.assertEventually(lambda: ipad.received[protocol.OP_HOST_IDENTITY])
            ipad.answers_pings = False
            self.assertEventually(lambda: not self.daemon._is_busy(), timeout=3)

    def test_old_client_without_pong_is_kept(self) -> None:
        with mock.patch.object(session, "PING_INTERVAL_S", 0.1), mock.patch.object(session, "PEER_TIMEOUT_S", 0.3):
            ipad = self.connect_usb(answers_pings=False)
            time.sleep(1.0)
            self.assertFalse(ipad.disconnected.is_set())
            self.assertEqual(ipad.received[protocol.OP_HOST_IDENTITY], [], "un cliente antiguo no entiende este paquete")

    def test_stalled_reader_frees_the_session(self) -> None:
        with mock.patch.object(channel_module.SocketChannel.__init__, "__defaults__", (0.5,)):
            ipad = self.connect_usb(answers_pings=False)
        self.backend.source = "videotestsrc is-live=true pattern=snow ! video/x-raw,width=1280,height=720"
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 1)
        ipad.reading.clear()
        self.assertEventually(lambda: not self.daemon._is_busy(), timeout=15)
        self.assertAllReleased()

    def test_shutdown_releases_everything(self) -> None:
        ipad = self.connect_usb()
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 1)
        self.daemon.shutdown()
        self.assertEqual((self.backend.open_captures, self.backend.open_sources), (0, 0))


class TestWifi(DaemonTestCase):
    def test_encrypted_session_with_the_right_pin(self) -> None:
        ipad = self.connect_wifi()
        self.assertEqual(ipad.fingerprint, self.identity.fingerprint)
        self.assertEventually(lambda: protocol.AUTH_OK in ipad.received[protocol.OP_AUTH])
        ipad.start_screen()
        self.assertEventually(lambda: ipad.frames() > 5)
        self.assertEqual(self.backend.pins_shown, [], "un iPad emparejado no debe mostrar el PIN")
        self.assertEqual(ipad.received[protocol.OP_HOST_IDENTITY], [])

    def test_wrong_pin_locks_out_across_connections(self) -> None:
        ipad = self.connect_wifi(pin="0000")
        self.assertTrue(ipad.disconnected.wait(5))
        self.assertEqual(ipad.received[protocol.OP_AUTH].count(protocol.AUTH_FAILED), 5)
        again = self.connect_wifi()
        self.assertTrue(again.disconnected.wait(5))
        self.assertIn("Demasiados PIN incorrectos", again.statuses())

    def test_proof_for_another_certificate_is_rejected(self) -> None:
        nonce = b"n" * 32
        relayed = protocol.compute_pin_hmac(PIN, nonce, b"x" * 32)
        self.assertFalse(protocol.verify_pin_hmac(PIN, nonce, self.identity.fingerprint, relayed))

    def test_clear_text_client_gets_an_explanation(self) -> None:
        with socket.create_connection(("127.0.0.1", self.daemon.wifi_port), timeout=5) as old_app:
            old_app.sendall(bytes([protocol.OP_CMD_ACK]))
            opcode, length = struct.unpack(">BH", old_app.recv(3))
            self.assertEqual(opcode, protocol.OP_STATUS)
            self.assertIn("Actualiza la app", old_app.recv(length).decode())
            self.assertEqual(old_app.recv(1), b"", "debe cerrar limpio, sin RST que descarte el aviso")

    def test_same_ipad_replaces_its_lost_session(self) -> None:
        lost = self.connect_wifi(answers_pings=False)
        self.assertEventually(lambda: protocol.AUTH_OK in lost.received[protocol.OP_AUTH])
        self.assertEventually(self.daemon._is_busy)
        back = self.connect_wifi()
        self.assertEventually(lambda: "PC conectado" in back.statuses())
        self.assertTrue(lost.disconnected.wait(5))

    def test_other_ipads_wait_their_turn(self) -> None:
        self.connect_usb()
        self.assertEventually(self.daemon._is_busy)
        with mock.patch.object(wifi_server, "BUSY_GRACE_S", 0.2):
            other = self.connect_wifi()
            self.assertTrue(other.disconnected.wait(5))
        self.assertIn("Ya hay otro iPad", other.statuses())

    def test_chatty_client_cannot_hold_a_slot(self) -> None:
        with mock.patch.object(wifi_server, "PIN_ENTRY_TIMEOUT_S", 0.5):
            ipad = self.connect_wifi(pin=None)
            for _ in range(30):
                if ipad.disconnected.is_set():
                    break
                try:
                    ipad.send(protocol.OP_CMD_ACK)
                except OSError:
                    break
                time.sleep(0.1)
            self.assertTrue(ipad.disconnected.wait(3))

    def test_dripped_handshake_hits_the_deadline(self) -> None:
        with mock.patch.object(wifi_server, "HANDSHAKE_TIMEOUT_S", 0.5):
            with socket.create_connection(("127.0.0.1", self.daemon.wifi_port), timeout=5) as slow:
                slow.sendall(b"\x16\x03\x01\x40\x00")
                started = time.monotonic()
                with self.assertRaises(OSError):
                    while time.monotonic() - started < 4:
                        slow.sendall(b"\x00")
                        time.sleep(0.1)

    def test_tls_sessions_cannot_be_resumed(self) -> None:
        self.assertEqual(self.identity.context.num_tickets, 0)

    def test_silent_connections_cannot_exhaust_the_server(self) -> None:
        idle = [socket.create_connection(("127.0.0.1", self.daemon.wifi_port)) for _ in range(8)]
        self.addCleanup(lambda: [sock.close() for sock in idle])
        time.sleep(0.2)
        self.assertLessEqual(sum(t.name.startswith("wifi-127") for t in threading.enumerate()), 4)

    def test_port_taken_disables_only_wifi(self) -> None:
        other = HostDaemon(self.backend, "wifi", 0, self.daemon.wifi_port, enable_mdns=False, identity=self.identity)
        self.assertFalse(other.start())


def slice_frame_num(annex_b: bytes) -> int:
    """Read frame_num (4 bits in x264's default SPS) from the first slice of an access unit."""
    position = 0
    while True:
        position = annex_b.index(b"\x00\x00\x01", position) + 3
        if annex_b[position] & 0x1F in (1, 5):
            break
    bits = "".join(f"{byte:08b}" for byte in annex_b[position + 1 : position + 12])
    cursor = 0
    for _ in range(3):  # first_mb_in_slice, slice_type, pic_parameter_set_id
        zeros = bits.index("1", cursor) - cursor
        cursor += 2 * zeros + 1
    return int(bits[cursor : cursor + 4], 2)


if __name__ == "__main__":
    unittest.main()
