#!/bin/bash
# Vitarg Linux Uninstaller
set -euo pipefail

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
INSTALL_DIR="${1:-$DATA_HOME/vitarg}"

# Safety guard against wiping root or home directory
if [ -z "$INSTALL_DIR" ] || [ "$INSTALL_DIR" = "/" ] || [ "$INSTALL_DIR" = "$HOME" ] || [ "$INSTALL_DIR" = "$HOME/" ]; then
    echo "Hata: Geçersiz kurulum dizini: '$INSTALL_DIR'" >&2
    exit 1
fi

echo "Vitarg Linux kaldırılıyor ($INSTALL_DIR)..."
rm -rf "$INSTALL_DIR"
rm -f "$HOME/.local/bin/vitarg"
rm -f "$DATA_HOME/applications/vitarg.desktop"
rm -f "$CONFIG_HOME/autostart/vitarg.desktop"
rm -f "$HOME/Desktop/vitarg.desktop" "$HOME/Masaüstü/vitarg.desktop"

# Also clean localized XDG_DESKTOP_DIR if configured
USER_DIRS="$CONFIG_HOME/user-dirs.dirs"
if [ -f "$USER_DIRS" ]; then
    DESKTOP_LINE="$(grep -E '^XDG_DESKTOP_DIR=' "$USER_DIRS" 2>/dev/null | head -n 1 || true)"
    if [ -n "$DESKTOP_LINE" ]; then
        DESKTOP_VAL="${DESKTOP_LINE#XDG_DESKTOP_DIR=}"
        DESKTOP_VAL="${DESKTOP_VAL%\"}"
        DESKTOP_VAL="${DESKTOP_VAL#\"}"
        DESKTOP_VAL="${DESKTOP_VAL//\$HOME/$HOME}"
        DESKTOP_VAL="${DESKTOP_VAL//\$\{HOME\}/$HOME}"
        if [ -n "$DESKTOP_VAL" ] && [ -d "$DESKTOP_VAL" ]; then
            rm -f "$DESKTOP_VAL/vitarg.desktop"
        fi
    fi
fi

rm -f "$DATA_HOME/nautilus/scripts/Convert with Vitarg"
rm -f "$DATA_HOME/nemo/scripts/Convert with Vitarg"
rm -f "$CONFIG_HOME/caja/scripts/Convert with Vitarg"
rm -f "$DATA_HOME/kio/servicemenus/vitarg.desktop"
rm -f "$DATA_HOME/kservices5/ServiceMenus/vitarg.desktop"

if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$DATA_HOME/applications" ]; then
    update-desktop-database "$DATA_HOME/applications" 2>/dev/null || true
fi

echo "Vitarg Linux sistemden temizlendi."
