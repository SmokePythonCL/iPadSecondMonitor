#!/bin/bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$REPO_ROOT/host-server/ipad-monitor.service"
TARGET_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
TARGET_FILE="$TARGET_DIR/ipad-monitor.service"

if ! command -v openssl >/dev/null 2>&1; then
    echo "Aviso: falta openssl. Sin él no hay Wi-Fi, porque la conexión va cifrada." >&2
fi

mkdir -p "$TARGET_DIR"
sed "s|@INSTALL_DIR@|$REPO_ROOT|g" "$TEMPLATE" > "$TARGET_FILE"
echo "Servicio instalado en: $TARGET_FILE"

# Importar variables Wayland/KDE al entorno systemd de usuario actual
systemctl --user import-environment WAYLAND_DISPLAY DISPLAY XDG_CURRENT_DESKTOP 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable ipad-monitor.service
systemctl --user restart ipad-monitor.service

echo ""
/usr/bin/python3 "$REPO_ROOT/host-server/host_daemon.py" --show-pin || true
echo ""
if [ ! -w /dev/uinput ]; then
    echo "Falta permiso sobre /dev/uinput: el táctil y el teclado del iPad no funcionarán. Ejecuta:"
    echo "  sudo cp $REPO_ROOT/scripts/99-ipad-monitor-uinput.rules /etc/udev/rules.d/"
    echo "  sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput"
    echo ""
fi
if command -v ufw >/dev/null 2>&1; then
    echo "Nota firewall (UFW): si usas Wi-Fi y está bloqueado, ejecuta:"
    echo "  sudo ufw allow 8889/tcp"
fi
echo "Estado del servicio:"
systemctl --user --no-pager --lines=0 status ipad-monitor.service || true
