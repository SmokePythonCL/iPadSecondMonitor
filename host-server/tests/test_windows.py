"""Windows backend: logic against a recorded user32 everywhere, and the real APIs on Windows only."""

from __future__ import annotations

import ctypes
import socket
import sys
import threading
import time
import unittest
from unittest import mock

import fakes  # noqa: F401  (puts host-server on sys.path)

import protocol
import windows_api as api
import windows_backend
import windows_display
import windows_input
from channel import SocketChannel
from windows_display import Monitor, choose_monitor

PRIMARY = Monitor(1, r"\\.\DISPLAY1", "Intel(R) UHD Graphics", 0, 0, 1920, 1080, True)
VIRTUAL = Monitor(2, r"\\.\DISPLAY5", "Virtual Display Driver", 1920, -100, 2360, 1640, False)


class RecordedUser32:
    """Answers like user32.dll and decodes what it was asked to inject."""

    def __init__(self) -> None:
        self.frames: list[list[tuple[int, int, int, int]]] = []
        self.inputs: list[tuple] = []
        self.accept_touch = True

    def InitializeTouchInjection(self, _count: int, _mode: int) -> int:
        return 1

    def InjectTouchInput(self, count: int, contacts: ctypes.Array) -> int:
        infos = [contacts[i].pointerInfo for i in range(count)]
        self.frames.append([(i.pointerId, i.pointerFlags, i.ptPixelLocation.x, i.ptPixelLocation.y) for i in infos])
        return int(self.accept_touch)

    def SendInput(self, count: int, events: ctypes.Array, size: int) -> int:
        assert size == 40
        for event in events:
            if event.type == api.INPUT_MOUSE:
                self.inputs.append(("mouse", event.mi.dwFlags, event.mi.dx, event.mi.dy, event.mi.mouseData))
            else:
                self.inputs.append(("key", event.ki.wVk, event.ki.wScan, event.ki.dwFlags))
        return count

    def GetSystemMetrics(self, index: int) -> int:
        return {76: 0, 77: -100, 78: 4280, 79: 1640}[index]

    def VkKeyScanW(self, char: str) -> int:
        return ord(char.upper()) if char.isascii() else -1


class RecordedTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.user32 = RecordedUser32()
        for module in (api, windows_input):
            patcher = mock.patch.object(module, "user32", lambda: self.user32)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(windows_input, "last_error", lambda: 87)
        patcher.start()
        self.addCleanup(patcher.stop)


class TestStructures(unittest.TestCase):
    def test_sizes_match_the_64_bit_abi(self) -> None:
        expected = {
            "MONITORINFOEXW": 104,
            "DISPLAY_DEVICEW": 840,
            "DEVMODEW": 220,
            "POINTER_INFO": 96,
            "POINTER_TOUCH_INFO": 144,
            "MOUSEINPUT": 32,
            "KEYBDINPUT": 24,
            "INPUT": 40,
        }
        self.assertEqual({name: ctypes.sizeof(getattr(api, name)) for name in expected}, expected)


class TestMonitorChoice(unittest.TestCase):
    def test_virtual_monitor_wins_and_skipping_rotates(self) -> None:
        monitors = [PRIMARY, VIRTUAL]
        self.assertEqual(choose_monitor(monitors, None), VIRTUAL)
        self.assertEqual(choose_monitor(monitors, None, skip=1), PRIMARY)
        self.assertEqual(choose_monitor(monitors, None, skip=2), VIRTUAL)
        self.assertEqual(choose_monitor([PRIMARY], None), PRIMARY)
        self.assertIsNone(choose_monitor([], None))

    def test_requested_monitor(self) -> None:
        self.assertEqual(choose_monitor([PRIMARY, VIRTUAL], "display1"), PRIMARY)
        self.assertIsNone(choose_monitor([PRIMARY], r"\\.\DISPLAY9"))

    def test_physical_resolution_is_never_touched(self) -> None:
        with mock.patch.object(windows_display, "user32", side_effect=AssertionError("no debe llamarse")):
            self.assertFalse(windows_display.set_virtual_resolution(PRIMARY, 2360, 1640))


class TestWindowsInput(RecordedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.input = windows_input.WindowsInput(VIRTUAL)
        self.addCleanup(self.input.close)

    def test_every_frame_carries_all_contacts(self) -> None:
        with mock.patch.object(self.input, "_refresh_contacts"):
            self.input.handle_multitouch(0, protocol.TOUCH_DOWN, 0.0, 0.0)
            self.input.handle_multitouch(1, protocol.TOUCH_DOWN, 1.0, 1.0)
            self.input.handle_multitouch(0, protocol.TOUCH_UP, 0.9, 0.9)
        down = windows_input.POINTER_INRANGE | windows_input.POINTER_INCONTACT | windows_input.POINTER_DOWN
        update = windows_input.POINTER_INRANGE | windows_input.POINTER_INCONTACT | windows_input.POINTER_UPDATE
        changes = [frame for frame in self.user32.frames if any(flags != update for _, flags, _, _ in frame)]
        self.assertEqual(changes[0], [(0, down, 1920, -100)])
        self.assertEqual(changes[1], [(0, update, 1920, -100), (1, down, 4279, 1539)])
        self.assertEqual(changes[2], [(0, windows_input.POINTER_UP, 1920, -100), (1, update, 4279, 1539)])

    def test_still_finger_is_kept_alive(self) -> None:
        self.input.handle_multitouch(0, protocol.TOUCH_DOWN, 0.5, 0.5)
        self.assertTrue(fakes.wait_until(lambda: len(self.user32.frames) > 4, 3))

    def test_rejected_frame_does_not_poison_the_next(self) -> None:
        self.user32.accept_touch = False
        with self.assertRaises(OSError):
            self.input.handle_multitouch(0, protocol.TOUCH_DOWN, 0.5, 0.5)
        self.user32.accept_touch = True
        self.user32.frames.clear()
        self.input.handle_multitouch(3, protocol.TOUCH_DOWN, 0.5, 0.5)
        self.assertEqual([contact[0] for contact in self.user32.frames[0]], [3])

    def test_pointer_spans_the_virtual_desktop(self) -> None:
        self.input.handle_event(protocol.TOUCH_DOWN, 1.0, 1.0)
        self.input.close()
        _, flags, dx, dy, _ = self.user32.inputs[0]
        self.assertEqual((dx, dy), (65535, 65535))
        self.assertTrue(flags & windows_input.MOUSE_VIRTUALDESK)
        self.assertEqual(self.user32.inputs[-1][1], windows_input.MOUSE_LEFTUP, "el botón quedó presionado")

    def test_button_is_released_even_if_touch_fails(self) -> None:
        self.input.handle_event(protocol.TOUCH_DOWN, 0.5, 0.5)
        self.input.handle_multitouch(0, protocol.TOUCH_DOWN, 0.5, 0.5)
        self.user32.accept_touch = False
        with mock.patch("builtins.print") as reported:
            self.input.close()
        self.assertIn("error 87", str(reported.call_args_list))
        self.assertEqual(self.user32.inputs[-1][1], windows_input.MOUSE_LEFTUP)

    def test_scroll_directions(self) -> None:
        self.input.handle_event(protocol.TOUCH_SCROLL, 1.0, 1.0)
        wheel = [(flags, ctypes.c_int32(data).value) for _, flags, _, _, data in self.user32.inputs]
        self.assertEqual(wheel, [(windows_input.MOUSE_WHEEL, -40), (windows_input.MOUSE_HWHEEL, 40)])


class TestWindowsKeyboard(RecordedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.keyboard = windows_input.WindowsKeyboard()
        self.addCleanup(self.keyboard.close)

    def test_scan_codes_and_release_on_close(self) -> None:
        scan, extended, up = windows_input.KEY_SCANCODE, windows_input.KEY_EXTENDED, windows_input.KEY_UP
        self.keyboard.key(0xE0, True)
        self.keyboard.key(0x50, True)
        self.keyboard.close()
        self.assertEqual(self.user32.inputs[:2], [("key", 0, 0x1D, scan), ("key", 0, 0x4B, scan | extended)])
        self.assertEqual(
            self.user32.inputs[-2:], [("key", 0, 0x4B, scan | extended | up), ("key", 0, 0x1D, scan | up)]
        )

    def test_held_key_repeats_but_modifiers_do_not(self) -> None:
        with mock.patch.object(windows_input, "REPEAT_DELAY_S", 0.05):
            self.keyboard.key(0xE1, True)
            self.keyboard.key(0x04, True)
        self.assertTrue(fakes.wait_until(lambda: len(self.user32.inputs) > 5, 3))
        self.keyboard.key(0x04, False)
        count = len(self.user32.inputs)
        time.sleep(0.15)
        self.assertEqual(len(self.user32.inputs), count)
        self.assertEqual(sum(event[2] == 0x2A for event in self.user32.inputs), 1)

    def test_text_is_unicode_and_shortcuts_use_the_key(self) -> None:
        self.keyboard.text("ñ😀\n")
        down = [event for event in self.user32.inputs if not event[3] & windows_input.KEY_UP]
        unicode = windows_input.KEY_UNICODE
        self.assertEqual(
            down, [("key", 0, 0xF1, unicode), ("key", 0, 0xD83D, unicode), ("key", 0, 0xDE00, unicode), ("key", 0x0D, 0, 0)]
        )
        self.user32.inputs.clear()
        self.keyboard.key(0xE0, True)
        self.keyboard.text("c")
        self.assertEqual(self.user32.inputs[1:], [("key", ord("C"), 0, 0), ("key", ord("C"), 0, windows_input.KEY_UP)])


@unittest.skipUnless(sys.platform == "win32", "requiere Windows")
class TestRealWindows(unittest.TestCase):
    """Runs on the CI machine. It proves the calls are well formed, not that an iPad works."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.backend = windows_backend.WindowsBackend()
        cls.backend.prepare()

    def test_monitors_are_listed(self) -> None:
        monitors = windows_display.list_monitors()
        self.assertTrue(any(m.is_primary and m.width > 0 and m.handle for m in monitors), monitors)

    def test_mouse_moves_where_asked(self) -> None:
        monitor = choose_monitor(windows_display.list_monitors(), None)
        controller = windows_input.WindowsInput(monitor)
        self.addCleanup(controller.close)
        controller.handle_event(protocol.TOUCH_MOVE, 0.25, 0.25)
        point = api.POINT()
        time.sleep(0.1)
        self.assertTrue(ctypes.windll.user32.GetCursorPos(ctypes.byref(point)))
        self.assertAlmostEqual(point.x, monitor.left + monitor.width // 4, delta=2)
        self.assertAlmostEqual(point.y, monitor.top + monitor.height // 4, delta=2)

    def test_touch_and_keys_are_accepted(self) -> None:
        capture = self.backend.open_capture((640, 480), threading.Event())
        controller, keyboard = self.backend.create_input(capture), self.backend.create_keyboard()
        self.addCleanup(controller.close)
        self.addCleanup(keyboard.close)
        controller.handle_multitouch(0, protocol.TOUCH_DOWN, 0.5, 0.5)
        controller.handle_multitouch(0, protocol.TOUCH_MOVE, 0.55, 0.5)
        controller.handle_multitouch(0, protocol.TOUCH_UP, 0.55, 0.5)
        keyboard.key(0xE1, True)
        keyboard.key(0xE1, False)

    def test_desktop_is_captured_and_encoded(self) -> None:
        from video_pipeline import VideoStreamer

        ours, theirs = socket.socketpair()
        ipad = fakes.FakeIPad(theirs)
        writer = protocol.PacketWriter(SocketChannel(ours))
        capture = self.backend.open_capture((640, 480), threading.Event())
        stop = threading.Event()
        thread = threading.Thread(
            target=VideoStreamer(self.backend).run, args=(capture, writer, protocol.CODEC_AUTO, True, stop)
        )
        thread.start()
        try:
            self.assertTrue(fakes.wait_until(lambda: ipad.frames() > 0, 40), "no llegó ningún frame")
            print(f"Captura real: {ipad.statuses()}")
        finally:
            stop.set()
            thread.join(10)
            writer.close()

    def test_held_finger_survives(self) -> None:
        controller = windows_input.WindowsInput(choose_monitor(windows_display.list_monitors(), None))
        self.addCleanup(controller.close)
        controller.handle_multitouch(0, protocol.TOUCH_DOWN, 0.5, 0.5)
        time.sleep(0.5)
        self.assertIn(0, controller._contacts, "Windows canceló el contacto")
        controller.handle_multitouch(0, protocol.TOUCH_MOVE, 0.55, 0.5)
        controller.handle_multitouch(0, protocol.TOUCH_UP, 0.55, 0.5)

    def test_gstreamer_elements_exist(self) -> None:
        from gst_support import ensure_gst_initialized

        gst = ensure_gst_initialized()
        for element in ("d3d11screencapturesrc", "d3d11convert", "d3d11download", "wasapi2src", "h264parse", "jpegenc"):
            self.assertIsNotNone(gst.ElementFactory.find(element), element)
        encoders = {candidate.element for candidate in self.backend.h264_encoders(10_000)}
        available = {name for name in encoders if gst.ElementFactory.find(name) is not None}
        print(f"Encoders H.264 disponibles: {sorted(available)}")
        self.assertTrue(available & {"x264enc", "openh264enc"}, "falta un encoder por software")


if __name__ == "__main__":
    unittest.main()
