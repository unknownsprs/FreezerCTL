#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

LIB_DIR="${HOME}/.local/lib/freezerctl"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/applications"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/freezerctl"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
SERVICE_FILE="${SYSTEMD_USER_DIR}/freezerctl.service"
RUNTIME_STATE_FILE="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/freezerctl.state"
KWIN_SCRIPT_ID="freezerctl"

PURGE_CONFIG=false
if [[ "${1:-}" == "--purge-config" ]]; then
    PURGE_CONFIG=true
fi

echo "==> Running emergency thaw-all first..."
if [[ -x "${BIN_DIR}/freezerctl" ]]; then
    "${BIN_DIR}/freezerctl" thaw-all || true
elif [[ -x "${SCRIPT_DIR}/src/freezerctl" ]]; then
    "${SCRIPT_DIR}/src/freezerctl" thaw-all || true
fi

echo "==> Stopping and disabling systemd user service..."
systemctl --user stop freezerctl.service >/dev/null 2>&1 || true
systemctl --user disable freezerctl.service >/dev/null 2>&1 || true
rm -f "${SERVICE_FILE}"
systemctl --user daemon-reload >/dev/null 2>&1 || true

echo "==> Disabling and removing KWin 6 script (${KWIN_SCRIPT_ID})..."
if command -v kwriteconfig6 >/dev/null 2>&1; then
    kwriteconfig6 --file kwinrc --group Plugins --key "${KWIN_SCRIPT_ID}Enabled" false || true
fi
if command -v kpackagetool6 >/dev/null 2>&1; then
    if kpackagetool6 --type KWin/Script --show "${KWIN_SCRIPT_ID}" >/dev/null 2>&1; then
        kpackagetool6 --type KWin/Script --remove "${KWIN_SCRIPT_ID}" || true
    fi
fi
QDBUS_CMD=""
for cand in qdbus6 qdbus-qt6 qdbus; do
    if command -v "${cand}" >/dev/null 2>&1; then
        QDBUS_CMD="${cand}"
        break
    fi
done
if [[ -n "${QDBUS_CMD}" ]]; then
    "${QDBUS_CMD}" org.kde.KWin /Scripting org.kde.kwin.Scripting.unloadScript "${KWIN_SCRIPT_ID}" >/dev/null 2>&1 || true
    "${QDBUS_CMD}" org.kde.KWin /KWin reconfigure >/dev/null 2>&1 || true
elif command -v gdbus >/dev/null 2>&1; then
    gdbus call --session --dest org.kde.KWin --object-path /Scripting --method org.kde.kwin.Scripting.unloadScript "${KWIN_SCRIPT_ID}" >/dev/null 2>&1 || true
    gdbus call --session --dest org.kde.KWin --object-path /KWin --method org.kde.KWin.reconfigure >/dev/null 2>&1 || true
fi

echo "==> Removing installed binaries, runtime state, and desktop launcher..."
rm -rf "${LIB_DIR}"
rm -f "${BIN_DIR}/freezerctl"
rm -f "${APP_DIR}/freezerctl-pick.desktop"
rm -f "${RUNTIME_STATE_FILE}"

if [[ "${PURGE_CONFIG}" == "true" ]]; then
    rm -rf "${CONFIG_DIR}"
    echo "==> Removed config directory: ${CONFIG_DIR}"
else
    echo "==> Preserved config directory: ${CONFIG_DIR} (pass --purge-config to delete)"
fi

echo ""
echo "Uninstall complete."
