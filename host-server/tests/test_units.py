"""Unit tests for framing, configuration, USB messages, PIN lockout and platform tables."""

from __future__ import annotations

import os
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fakes import SERVER_DIR

import config_manager
import protocol
import tls_identity
import usbmux_client
from channel import SocketChannel
from wifi_server import PinGuard

LINUX = sys.platform.startswith("linux")


def temporary_config(test: unittest.TestCase) -> Path:
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    patcher = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": directory.name, "APPDATA": directory.name})
    patcher.start()
    test.addCleanup(patcher.stop)
    return Path(directory.name) / "ipad-monitor"


class TestConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = temporary_config(self)

    def test_defaults_and_updates(self) -> None:
        cfg = config_manager.load_config()
        self.assertRegex(cfg["pin"], r"^\d{4}$")
        self.assertEqual((cfg["wifi_port"], cfg["usb_port"], cfg["mode"]), (8889, 8888, "auto"))
        config_manager.set_pin("4829")
        self.assertEqual(config_manager.load_config()["pin"], "4829")
        with self.assertRaises(ValueError):
            config_manager.set_pin("12")

    def test_restore_token(self) -> None:
        config_manager.set_restore_token("kde-tok-123")
        self.assertEqual(config_manager.get_restore_token(), "kde-tok-123")
        # Tokens saved for the old RemoteDesktop flow are not valid for ScreenCast
        cfg = config_manager.load_config()
        cfg["restore_portal"] = "remotedesktop"
        config_manager.save_config(cfg)
        self.assertIsNone(config_manager.get_restore_token())

    def test_read_error_never_replaces_the_pin(self) -> None:
        config_manager.set_pin("4829")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("en uso")):
            with self.assertRaises(PermissionError):
                config_manager.load_config()
        self.assertEqual(config_manager.load_config()["pin"], "4829")

    def test_corrupt_file_is_kept_aside(self) -> None:
        config_manager.load_config()
        (self.directory / "config.json").write_text("{roto")
        config_manager.load_config()
        self.assertEqual((self.directory / "config.json.bak").read_text(), "{roto")

    def test_file_created_meanwhile_wins(self) -> None:
        def other_process_first(*_args: object, **_options: object) -> str:
            with mock.patch.object(config_manager, "generate_short_pin", return_value="7351"):
                config_manager.load_config()
            return "1234"

        with mock.patch.object(config_manager, "generate_short_pin", side_effect=other_process_first):
            self.assertEqual(config_manager.load_config()["pin"], "7351")

    def test_processes_starting_together_agree(self) -> None:
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import config_manager, tls_identity; "
            "print(config_manager.load_config()['pin'], tls_identity.load_identity().fingerprint.hex())"
        )
        command = [sys.executable, "-c", code, str(SERVER_DIR)]
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE, text=True) for _ in range(6)]
        self.assertEqual(len({process.communicate()[0] for process in processes}), 1)

    @unittest.skipUnless(LINUX, "permisos POSIX")
    def test_secrets_are_owner_only(self) -> None:
        config_manager.load_config()
        tls_identity.load_identity()
        for name in ("config.json", "identity.pem"):
            self.assertEqual((self.directory / name).stat().st_mode & 0o777, 0o600, name)


class TestIdentity(unittest.TestCase):
    def test_identity_survives_restarts_and_is_never_replaced(self) -> None:
        directory = temporary_config(self)
        first = tls_identity.load_identity()
        self.assertEqual(tls_identity.load_identity().fingerprint, first.fingerprint)
        self.assertEqual(first.context.minimum_version, ssl.TLSVersion.TLSv1_3)
        (directory / "identity.pem").write_text("dañado")
        with self.assertRaises(tls_identity.IdentityError):
            tls_identity.load_identity()


class TestChannel(unittest.TestCase):
    def setUp(self) -> None:
        self.ours, self.theirs = socket.socketpair()
        self.addCleanup(self.theirs.close)

    def test_close_wakes_a_blocked_reader(self) -> None:
        channel = SocketChannel(self.ours)
        woken = threading.Event()

        def read() -> None:
            with self.assertRaises(ConnectionError):
                channel.recv_exact(1)
            woken.set()

        threading.Thread(target=read, daemon=True).start()
        time.sleep(0.1)
        channel.close()
        self.assertTrue(woken.wait(2))

    def test_failed_send_closes_the_channel(self) -> None:
        channel = SocketChannel(self.ours, send_timeout=0.2)
        writer = protocol.PacketWriter(channel)
        self.assertFalse(writer.send_mjpeg(b"x" * 20_000_000))
        self.assertTrue(channel.closed)

    def test_dripping_peer_hits_the_deadline(self) -> None:
        channel = SocketChannel(self.ours)
        stop = threading.Event()

        def drip() -> None:
            while not stop.wait(0.05):
                self.theirs.send(b"x")

        threading.Thread(target=drip, daemon=True).start()
        self.addCleanup(stop.set)
        with self.assertRaises(TimeoutError):
            channel.recv_exact(1000, timeout=0.3)

    def test_read_timeout(self) -> None:
        with self.assertRaises(TimeoutError):
            SocketChannel(self.ours).recv_exact(1, timeout=0.05)


class TestPinGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.guard = PinGuard(clock=lambda: self.now)

    def fail(self, address: str, times: int) -> None:  # type: ignore[override]
        for _ in range(times):
            self.guard.record_failure(address)

    def test_lock_grows_and_expires(self) -> None:
        self.fail("a", 4)
        self.assertEqual(self.guard.seconds_locked("a"), 0)
        self.fail("a", 1)
        self.assertEqual(self.guard.seconds_locked("a"), 30)
        self.fail("a", 1)
        self.assertEqual(self.guard.seconds_locked("a"), 60)
        self.assertEqual(self.guard.seconds_locked("b"), 0)
        self.fail("a", 12)
        self.assertEqual(self.guard.seconds_locked("a"), PinGuard.MAX_LOCK_S)
        self.now += PinGuard.MAX_LOCK_S
        self.assertEqual(self.guard.seconds_locked("a"), 0)

    def test_old_mistakes_are_forgotten(self) -> None:
        for index in range(PinGuard.GLOBAL * 2):
            self.fail(f"10.0.0.{index}", 1)
            self.now += 86_400
        self.assertEqual(self.guard.seconds_locked("10.0.0.99"), 0)

    def test_lock_survives_endless_guessing(self) -> None:
        self.fail("a", 2000)
        self.assertEqual(self.guard.seconds_locked("a"), PinGuard.MAX_LOCK_S)

    def test_strangers_cannot_lock_out_a_known_ipad(self) -> None:
        self.guard.record_success("ipad")
        for index in range(PinGuard.GLOBAL):
            self.fail(f"10.0.0.{index}", 1)
        self.assertEqual(self.guard.seconds_locked("ipad"), 0)
        self.fail("ipad", PinGuard.PER_ADDRESS)
        self.assertGreater(self.guard.seconds_locked("ipad"), 0)

    def test_changing_address_does_not_help(self) -> None:
        for index in range(PinGuard.GLOBAL):
            self.fail(f"10.0.0.{index}", 1)
        self.guard.record_success("10.0.0.1")
        self.assertGreater(self.guard.seconds_locked("10.0.0.99"), 0)


class TestUsbmux(unittest.TestCase):
    def test_plist_roundtrip(self) -> None:
        ours, theirs = socket.socketpair()
        with ours, theirs:
            payload = {"MessageType": "Connect", "DeviceID": 3, "PortNumber": socket.htons(8888)}
            ours.sendall(usbmux_client.pack_mux_plist(payload, tag=7))
            self.assertEqual(usbmux_client.read_mux_plist(theirs), (7, payload))

    def test_garbage_is_reported_as_mux_error(self) -> None:
        for body in (b"no soy un plist", b"<?xml version='1.0'?><plist><dict>", b"\x00" * 20):
            ours, theirs = socket.socketpair()
            with ours, theirs:
                ours.sendall(struct.pack("<IIII", 16 + len(body), 1, 8, 1) + body)
                with self.assertRaises(usbmux_client.MuxError):
                    usbmux_client.read_mux_plist(theirs)

    def test_inotify_names(self) -> None:
        def event(name: bytes) -> bytes:
            return struct.pack(usbmux_client.INOTIFY_EVENT_FMT, 1, usbmux_client.IN_CREATE, 0, len(name)) + name

        self.assertEqual(
            usbmux_client.parse_inotify_names(event(b"foo\x00\x00\x00\x00\x00") + event(b"usbmuxd\x00")),
            ["foo", "usbmuxd"],
        )

    def test_connector_survives_a_crashing_session(self) -> None:
        sessions = threading.Semaphore(0)

        def crash(_sock: socket.socket, _label: str) -> None:
            sessions.release()
            raise RuntimeError("fallo simulado")

        def tunnel(_device: int, _port: int) -> socket.socket:
            return socket.socketpair()[0]

        with (
            mock.patch.object(usbmux_client, "connect_usb_port", tunnel),
            mock.patch.object(usbmux_client, "MIN_RECONNECT_S", 0.05),
            mock.patch.object(usbmux_client.UsbmuxWatcher, "_watch_loop", lambda _self: None),
            mock.patch("traceback.print_exc"),
        ):
            watcher = usbmux_client.UsbmuxWatcher(8888, crash, is_busy=lambda: False)
            watcher._devices[1] = {}
            watcher.start()
            self.assertTrue(all(sessions.acquire(timeout=3) for _ in range(2)))
            watcher.stop()


class TestStandby(unittest.TestCase):
    def test_heavy_modules_stay_unloaded(self) -> None:
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import host_daemon, backend; backend.create_backend(); "
            "loaded = {'gi', 'dbus'} & set(sys.modules); assert not loaded, loaded"
        )
        result = subprocess.run([sys.executable, "-c", code, str(SERVER_DIR)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(LINUX, "solo Linux")
class TestLinux(unittest.TestCase):
    def test_parse_ansi_kscreen_virtual_output(self) -> None:
        from linux_display import parse_virtual_output_from_kscreen as parse

        sample = (
            "\x1b[01;32mOutput: \x1b[0;0m1 Virtual-virtual-xdp-kde- 7a3a163c\n"
            "\tModes:  1:1920x1080@60.00!  2:2360x1640@59.94*\n"
            "\tCustom modes:\n\t\t0: 2360x1640@59.94\n"
        )
        self.assertEqual(parse(sample, 2360, 1640), ("Virtual-virtual-xdp-kde-", True))
        self.assertEqual(parse(sample, 2560, 1600), ("Virtual-virtual-xdp-kde-", False))
        self.assertEqual(parse("Output: 2 eDP-1 uuid\n\tenabled\n", 2360, 1640), (None, False))

    def _input(self) -> tuple[object, list[tuple], list[tuple]]:
        import linux_input

        touch, pointer = [], []
        devices = []
        for log in (touch, pointer):
            device = mock.Mock()
            device.emit.side_effect = lambda *event, log=log: log.append(event)
            devices.append(device)
        with mock.patch.object(linux_input, "UinputDevice", side_effect=devices):
            return linux_input.LinuxInput(2360, 1640), touch, pointer

    def test_btn_touch_spans_every_contact(self) -> None:
        import linux_input as li

        controller, touch, _pointer = self._input()
        controller.handle_multitouch(0, protocol.TOUCH_DOWN, 0.5, 0.5)
        controller.handle_multitouch(1, protocol.TOUCH_DOWN, 0.25, 0.75)
        controller.handle_multitouch(0, protocol.TOUCH_UP, 0.5, 0.5)
        keys = [(code, value) for kind, code, value in touch if kind == li.EV_KEY]
        self.assertEqual(keys, [(li.BTN_TOUCH, 1)])
        controller.close()
        keys = [(code, value) for kind, code, value in touch if kind == li.EV_KEY]
        self.assertEqual(keys, [(li.BTN_TOUCH, 1), (li.BTN_TOUCH, 0)])

    def test_scroll_directions(self) -> None:
        import linux_input as li

        controller, _touch, pointer = self._input()
        controller.handle_event(protocol.TOUCH_SCROLL, 3.0, 3.0)
        self.assertIn((li.EV_REL, li.REL_WHEEL, -1), pointer)
        self.assertIn((li.EV_REL, li.REL_HWHEEL, 1), pointer)

    def test_stale_sinks_are_removed(self) -> None:
        import linux_backend

        listing = f"7\tmodule-x\t\n42\tmodule-null-sink\tsink_name={linux_backend.SINK_NAME} x=y\t\n"
        with mock.patch.object(linux_backend, "_pactl", return_value=listing) as pactl:
            linux_backend.unload_stale_sinks()
        self.assertEqual(pactl.call_args_list[1:], [mock.call("unload-module", "42")])


@unittest.skipUnless(LINUX and os.environ.get("DBUS_SESSION_BUS_ADDRESS"), "requiere un bus de sesión")
class TestPrivateBus(unittest.TestCase):
    def test_closing_it_does_not_end_the_process(self) -> None:
        code = (
            "import sys, time; sys.path.insert(0, sys.argv[1]); import linux_portal, linux_dbus; "
            "linux_portal.ensure_glib_loop()\n"
            "with linux_dbus.private_session_bus() as bus: bus.get_unique_name()\n"
            "time.sleep(0.5); print('vivo')"
        )
        result = subprocess.run([sys.executable, "-c", code, str(SERVER_DIR)], capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "vivo"), result.stderr)


def _has_xkbcommon() -> bool:
    if not LINUX:
        return False
    import ctypes.util

    return ctypes.util.find_library("xkbcommon") is not None


@unittest.skipUnless(LINUX, "solo Linux")
class TestLinuxKeyboard(unittest.TestCase):
    def setUp(self) -> None:
        import linux_keyboard

        self.module = linux_keyboard
        self.events: list[tuple[int, int]] = []
        device = mock.Mock()
        device.emit.side_effect = lambda _type, code, value: self.events.append((code, value))
        with mock.patch.object(linux_keyboard, "UinputDevice", return_value=device):
            self.keyboard = linux_keyboard.LinuxKeyboard()

    def test_held_keys_are_released_on_close(self) -> None:
        self.keyboard.key(0xE0, True)
        self.keyboard.key(0x06, True)
        self.keyboard.key(0x06, True)
        self.keyboard.key(0xFFFF, True)
        self.keyboard.close()
        self.assertEqual(self.events, [(29, 1), (46, 1), (29, 0), (46, 0)])

    @unittest.skipUnless(_has_xkbcommon(), "falta libxkbcommon")
    def test_text_uses_the_active_layout(self) -> None:
        self.keyboard._active_layout = lambda: self.module.TextLayout("latam")
        self.keyboard.text("ñÁ@\n😀")
        shift, altgr = self.module.KEY_LEFTSHIFT, self.module.KEY_RIGHTALT
        press = [(39, 1), (39, 0), (26, 1), (26, 0), (shift, 1), (30, 1), (30, 0), (shift, 0)]
        press += [(altgr, 1), (3, 1), (3, 0), (altgr, 0), (28, 1), (28, 0)]
        self.assertEqual(self.events, press)

    @unittest.skipUnless(_has_xkbcommon(), "falta libxkbcommon")
    def test_text_keeps_a_held_modifier_down(self) -> None:
        self.keyboard._active_layout = lambda: self.module.TextLayout("us")
        self.keyboard.key(0xE0, True)
        self.keyboard.text("c")
        self.assertEqual(self.events, [(29, 1), (46, 1), (46, 0)])


if __name__ == "__main__":
    unittest.main()
