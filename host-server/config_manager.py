"""User configuration management for iPad Second Monitor."""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_USB_PORT = 8888
DEFAULT_WIFI_PORT = 8889

_READ_ATTEMPTS = 5
_update_lock = threading.RLock()


def get_config_dir() -> Path:
    """Return the per-user config directory (XDG on Linux, APPDATA on Windows)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "ipad-monitor"


def get_config_path() -> Path:
    """Return path to config.json."""
    return get_config_dir() / "config.json"


def generate_short_pin() -> str:
    """Generate a random 4-digit pairing PIN (avoiding trivial patterns)."""
    while True:
        pin = f"{secrets.randbelow(9000) + 1000}"
        if len(set(pin)) > 1:
            return pin


def _read_config(path: Path) -> dict[str, Any] | None:
    """Read the saved values, or None if there are none. An unreadable file raises instead of being taken for an empty one."""
    for attempt in range(_READ_ATTEMPTS):
        try:
            content = path.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return None
        except OSError:
            # Windows refuses access for an instant while another process replaces the file
            if attempt == _READ_ATTEMPTS - 1:
                raise
            time.sleep(0.05)
    try:
        loaded = json.loads(content)
        if isinstance(loaded, dict):
            return loaded
    except ValueError:
        pass
    backup = path.with_name(path.name + ".bak")
    try:
        path.replace(backup)
    except FileNotFoundError:
        return None  # Another process set it aside first
    print(f"[Config] {path} estaba dañado; se guardó en {backup} y se generan valores nuevos, incluido el PIN.")
    return None


def load_config() -> dict[str, Any]:
    """Load persisted configuration or initialize defaults with a secure PIN."""
    path = get_config_path()
    saved = _read_config(path)
    data = saved or {}

    changed = False
    if not isinstance(data.get("pin"), str) or not data["pin"]:
        data["pin"] = generate_short_pin()
        changed = True
    if not isinstance(data.get("wifi_port"), int):
        data["wifi_port"] = DEFAULT_WIFI_PORT
        changed = True
    if not isinstance(data.get("usb_port"), int):
        data["usb_port"] = DEFAULT_USB_PORT
        changed = True
    if data.get("mode") not in ("auto", "usb", "wifi"):
        data["mode"] = "auto"
        changed = True

    if changed:
        if saved is not None:
            save_config(data)
        elif not write_private_file(path, _serialize(data), replace=False):
            return load_config()  # Another process created it first, and its PIN is the valid one
    return data


def write_private_file(path: Path, content: str, replace: bool = True) -> bool:
    """Write a file atomically; it is never readable by other users, not even briefly.

    With ``replace=False`` an existing file wins, and the result says whether ours was written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        if replace:
            tmp_path.replace(path)
        else:
            os.link(tmp_path, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp_path.unlink(missing_ok=True)


def _serialize(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2) + "\n"


def save_config(data: dict[str, Any]) -> None:
    """Persist config atomically with restrictive owner-only permissions."""
    write_private_file(get_config_path(), _serialize(data))


def set_pin(new_pin: str) -> dict[str, Any]:
    """Update the Wi-Fi pairing PIN."""
    cleaned = new_pin.strip()
    if len(cleaned) < 4:
        raise ValueError("El PIN debe tener al menos 4 caracteres.")
    with _update_lock:
        cfg = load_config()
        cfg["pin"] = cleaned
        save_config(cfg)
    return cfg


def get_restore_token() -> str | None:
    """Return saved ScreenCast portal restore_token if present and valid for ScreenCast."""
    cfg = load_config()
    if cfg.get("restore_portal") != "screencast":
        return None
    tok = cfg.get("restore_token")
    return tok if isinstance(tok, str) and tok else None


def set_restore_token(token: str | None) -> None:
    """Save or clear the ScreenCast portal restore_token."""
    with _update_lock:
        cfg = load_config()
        if token:
            cfg["restore_token"] = token
            cfg["restore_portal"] = "screencast"
        else:
            cfg.pop("restore_token", None)
            cfg.pop("restore_portal", None)
        save_config(cfg)
