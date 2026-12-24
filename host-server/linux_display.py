"""KDE virtual output detection and resolution through kscreen-doctor."""

from __future__ import annotations

import re
import subprocess
import threading

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_ATTEMPTS = 5
_RETRY_S = 0.2


def parse_virtual_output_from_kscreen(
    stdout: str, target_w: int = 0, target_h: int = 0
) -> tuple[str | None, bool]:
    """Parse (output_name, target_mode_already_active) from kscreen-doctor -o output."""
    clean = _ANSI_ESCAPE_RE.sub("", stdout)
    lines = clean.splitlines()
    for idx, line in enumerate(lines):
        if "Virtual" in line or "VIRTUAL" in line or "Wayland" in line:
            match = re.search(r"Output:\s*\d+\s+([^\s]+)", line)
            if match:
                out_name = match.group(1)
                block = "\n".join(lines[idx + 1 : idx + 10])
                already_active = bool(
                    target_w > 0
                    and target_h > 0
                    and re.search(rf"{target_w}x{target_h}@[\d.]+\*", block)
                )
                return out_name, already_active
    return None, False


def _kscreen(*args: str) -> str:
    return subprocess.run(["kscreen-doctor", *args], capture_output=True, text=True, timeout=3).stdout


def apply_custom_resolution(target_w: int, target_h: int, cancel: threading.Event) -> str | None:
    """Give the virtual output the iPad's aspect and return its name, or None outside of KDE."""
    # UIScreen.nativeBounds always reports portrait (w < h); the desktop is landscape
    even_w = max(target_w, target_h) & ~1
    even_h = min(target_w, target_h) & ~1
    try:
        for _ in range(_ATTEMPTS):
            name, already_active = parse_virtual_output_from_kscreen(_kscreen("-o"), even_w, even_h)
            if name is not None:
                break
            if cancel.wait(_RETRY_S):
                return None
        else:
            return None

        if already_active:
            print(f"[KScreen] Salida virtual extendida activa: {name} ({even_w}x{even_h}).")
            return name
        print(f"[KScreen] Salida virtual extendida: {name}. Modo {even_w}x{even_h}@60…")
        _kscreen(f"output.{name}.addCustomMode.{even_w}.{even_h}.60000.full")
        _kscreen(f"output.{name}.mode.{even_w}x{even_h}@60")
        return name
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[KScreen] Aviso: no se pudo ajustar la resolución ({exc}).")
        return None
