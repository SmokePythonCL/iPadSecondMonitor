<p align="center">
  <img src="assets/logo.svg" width="96" height="96" alt="iPad Second Monitor logo">
</p>

# iPad Second Monitor

Turn your iPad into a low-latency second monitor over **USB** or **Wi-Fi**, with hardware H.264 streaming, multitouch, audio, and the iPad's keyboard as a keyboard for your PC.

| Host | Status |
|---|---|
| Linux (Wayland, KDE Plasma 6) | Supported |
| Windows 10 / 11 (x64) | ⚠️ **Experimental and untested.** Written against the documented APIs and checked in CI, but never run with a real iPad. See [Windows](#windows-experimental). |

## Features

- **USB and Wi-Fi**
  - **USB** talks to `usbmuxd` directly, without `iproxy`. No PIN needed.
  - **Wi-Fi** is encrypted with TLS 1.3 and protected with a PIN. The PC is announced as `_ipadmonitor._tcp`, and can also be reached by IP.
- **Survives real use**: the app reconnects and resumes the stream after locking the iPad, switching apps, or losing Wi-Fi. A silent iPad is detected in about 10 seconds, so it never blocks the next connection.
- **Hardware H.264 with fallbacks**: each encoder is actually tried, and the next one takes over if it fails. MJPEG is the last resort.
- **Extended display on KDE** through the ScreenCast portal. The choice is remembered, so KDE asks only once. Choose another display from the app or with `--reset-portal`.
- **Touch and gestures**
  - **Touch mode**: real multitouch, up to 10 fingers.
  - **Pointer mode**: tap and drag as a mouse, two-finger drag to scroll.
  - **Long press**: right-click. **Three-finger tap**: show or hide the menu.
- **Keyboard**: see [below](#keyboard).
- **Audio**: play the PC's audio on the iPad.
- **Idle cost close to zero**: GStreamer and D-Bus are loaded only when a stream starts.

### Keyboard

- **Hardware keyboards** (Magic Keyboard, Smart Keyboard, Bluetooth) send real key presses while streaming, so shortcuts and held keys work. The PC applies **its own layout**, which should match the one printed on the keyboard.
- **⌘ Command acts as Ctrl.** iPadOS keeps a few shortcuts for itself, such as ⌘Tab and ⌘H, and those never reach the PC.
- **On-screen keyboard**: open it from the menu. It adds Esc, Tab, Ctrl, Alt, and arrow keys. On Linux, text is typed with the active layout, so characters that layout cannot produce (emoji, for example) are skipped.

---

## Repository Structure

```text
iPadSecondMonitor/
├── iPadMonitor/                 iPadOS app (Swift, built with xtool)
├── host-server/                 Host daemon (Python)
│   ├── host_daemon.py           Entry point and CLI
│   ├── session.py               One connected iPad: commands, heartbeat, media
│   ├── channel.py, protocol.py  Transport and packet framing
│   ├── usbmux_client.py         USB
│   ├── wifi_server.py, tls_identity.py
│   ├── video_pipeline.py, audio_streamer.py
│   ├── backend.py               Interface each platform implements
│   ├── linux_*.py               KDE portal, KScreen, uinput, PipeWire, Avahi
│   ├── windows_*.py             D3D11, touch injection, WASAPI, zeroconf
│   └── tests/                   Runs the daemon against a simulated iPad
└── scripts/                     Installers for Linux and Windows
```

---

## Prerequisites (Linux Host)

Requires Python 3.10+, PipeWire, `xdg-desktop-portal` (e.g. `xdg-desktop-portal-kde` on Plasma), GStreamer (`pipewiresrc`, `vah264lpenc`/`vah264enc`/`x264enc`), PyGObject, `dbus-python`, `usbmuxd`, `openssl` (creates the Wi-Fi certificate), `libxkbcommon` (on-screen keyboard), and `avahi` (`avahi-publish-service`) for Wi-Fi auto-discovery.

### Arch Linux / CachyOS / EndeavourOS
```bash
sudo pacman -S --needed \
  python python-gobject python-dbus \
  gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-ugly gst-plugin-va \
  pipewire xdg-desktop-portal usbmuxd avahi libnotify openssl libxkbcommon
```

### Ubuntu / Debian
```bash
sudo apt install --no-install-recommends \
  python3 python3-gi python3-dbus gir1.2-gstreamer-1.0 \
  gstreamer1.0-pipewire gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly \
  xdg-desktop-portal usbmuxd avahi-utils libnotify-bin openssl libxkbcommon0 pulseaudio-utils
```

### Fedora
```bash
sudo dnf install \
  python3 python3-gobject python3-dbus \
  gstreamer1-plugins-base gstreamer1-plugins-good gstreamer1-plugins-bad-free gstreamer1-plugins-ugly \
  pipewire-gstreamer xdg-desktop-portal usbmuxd avahi-tools libnotify openssl libxkbcommon pulseaudio-utils
```

Enable system daemons if they are not already active:
```bash
sudo systemctl enable --now avahi-daemon usbmuxd
```

---

## Linux Service Installation

Run the portable user-service installer from the repository root:

```bash
./scripts/install_service.sh
```

This generates `~/.config/systemd/user/ipad-monitor.service` pointing to your repository path, imports `WAYLAND_DISPLAY`, `DISPLAY`, and `XDG_CURRENT_DESKTOP` into the user systemd environment, enables `ipad-monitor.service`, and prints your 4-digit Wi-Fi pairing PIN.

### Firewall (UFW) for Wi-Fi Mode

If UFW is enabled on your Linux machine, allow incoming LAN connections on TCP port `8889`:

```bash
sudo ufw allow 8889/tcp
```

### `/dev/uinput` permission

**Required** for touch, pointer, and keyboard. Without it the iPad only shows the picture.

```bash
sudo cp scripts/99-ipad-monitor-uinput.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput
```

### Upgrading from `linux-server`

The folder is now `host-server`, so run `./scripts/install_service.sh` again. Update the iPad app at the same time: Wi-Fi is now encrypted, and older versions of either side cannot use it. USB keeps working across versions.

### Uninstall Service

```bash
./scripts/uninstall_service.sh
```

---

## Windows (experimental)

> ⚠️ **Untested.** Nobody has run this with a real iPad yet. If you try it, please open an issue and include the output of the daemon.

1. Install **64-bit Python 3.13**. It must be this version: GStreamer publishes its Python bindings for Windows only for it.
2. From the repository root, run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
   ```
   Add `-Autostart` to start it with Windows. The script prints the command that starts the host.
3. **USB**: install [Apple Devices](https://apps.microsoft.com/detail/9np83lwlpz9k) or iTunes, which include the USB service.
4. **Extended display**: Windows cannot create a virtual monitor without a driver. Install [Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver) (open source, signed) and it is used automatically. Without it, the iPad **mirrors** the primary monitor. To fill the iPad's screen, add its resolution to `C:\VirtualDisplayDriver\vdd_settings.xml`.
5. **Wi-Fi**: allow TCP port 8889 on private networks. The installer prints the exact firewall command.

Known differences with Linux:

- Audio plays on both the PC and the iPad.
- Windows does not let the host control windows that run as administrator, unless the host does too.
- "Choose another display" moves on to the next monitor. Use `--list-monitors` and `--monitor` to pick one.

---

## Wi-Fi security

- Everything sent over Wi-Fi, including what you type, is encrypted.
- The iPad remembers each PC by its certificate and only sends a saved PIN to the PC it belongs to.
- **Connect over USB once before using Wi-Fi.** The cable hands the certificate over safely. If the first connection is over Wi-Fi, compare the fingerprint the iPad shows with the one from `--show-pin`; otherwise, someone already intercepting your network at that moment could pose as the PC and work out a 4-digit PIN.
- Five wrong PINs from one address lock it out for 30 seconds, doubling up to 15 minutes. Changing address does not avoid it: there is a limit for the whole network too.
- To forget every pairing, delete `identity.pem` from the configuration folder and change the PIN.

---

## Host CLI & Configuration

The configuration, the PIN, and the certificate live in `~/.config/ipad-monitor/` (`%APPDATA%\ipad-monitor\` on Windows), readable only by you.

```bash
# Run manually in foreground
./host-server/start_service.sh

# Show the Wi-Fi PIN, local IPs, port, and certificate fingerprint
python3 host-server/host_daemon.py --show-pin
```

| Flag | |
|---|---|
| `--mode {auto,usb,wifi}` | Connections to accept. Default: `auto` |
| `--usb-port PORT` | Port of the iPad app over USB. Default: `8888` |
| `--wifi-port PORT` | Port to listen on for Wi-Fi. Default: `8889` |
| `--no-mdns` | Do not announce the PC on the network |
| `--show-pin` | Show the pairing details and exit |
| `--set-pin PIN` | Change the PIN (at least 4 characters) and exit |
| `--reset-portal` | Forget the chosen display and exit |
| `--list-monitors` | Windows only: list monitors and exit |
| `--monitor NAME` | Windows only: capture this monitor, e.g. `DISPLAY2` |

---

## Building & Running the iPadOS App (`xtool`)

The iOS/iPadOS client targets iOS 17.0+ and is configured for [xtool](https://xtool.sh/) on Linux.

1. Edit [`iPadMonitor/xtool.yml`](iPadMonitor/xtool.yml) if you want a unique `bundleID` for your own Apple Developer signing team:
   ```yaml
   version: 1
   bundleID: com.SmokePythonCL.iPadMonitor
   infoPath: Info.plist
   iconPath: Icon.png
   ```
2. Connect your iPad over USB and build/deploy:
   ```bash
   cd iPadMonitor
   xtool dev run
   ```
3. On first Wi-Fi connection, allow **Local Network** access when prompted by iPadOS (configured in [`iPadMonitor/Info.plist`](iPadMonitor/Info.plist) with `_ipadmonitor._tcp`) and enter the PIN shown by your PC (desktop notification or `--show-pin`).

---

## Running Tests

The tests run the real daemon against a simulated iPad and an off-screen video source. They need GStreamer with `x264enc`, but no iPad and no desktop:

```bash
python3 -m unittest discover -s host-server/tests -v
```

CI runs them on Linux and Windows. That checks imports, sockets, encryption, encoding, and that Windows accepts the injected input. It does not cover a real iPad, the virtual display driver, or USB on Windows.

---

## License

Released under the [MIT License](LICENSE) — Copyright (c) 2026 SmokePythonCL.
