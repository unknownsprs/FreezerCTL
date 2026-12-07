#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

LIB_DIR="${HOME}/.local/lib/freezerctl"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/applications"
CONFIG_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/freezerctl"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"

KWIN_SCRIPT_ID="freezerctl"
KWIN_SCRIPT_SRC="${SCRIPT_DIR}/kwin-script"

echo "==> Checking prerequisites..."
for cmd in python3 kpackagetool6 kwriteconfig6 systemctl; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
        echo "Error: required command '${cmd}' not found in PATH." >&2
        exit 1
    fi
done

QDBUS_CMD=""
for cand in qdbus6 qdbus-qt6 qdbus; do
    if command -v "${cand}" >/dev/null 2>&1; then
        QDBUS_CMD="${cand}"
        break
    fi
done
if [[ -z "${QDBUS_CMD}" ]] && ! command -v gdbus >/dev/null 2>&1; then
    echo "Error: none of 'qdbus6', 'qdbus-qt6', 'qdbus', or 'gdbus' found in PATH." >&2
    exit 1
fi

if ! python3 -c "import gi; gi.require_version('Gio', '2.0'); from gi.repository import Gio, GLib" 2>/dev/null; then
    echo "Error: PyGObject (Gio/GLib) is required for session D-Bus support." >&2
    if command -v apt-get >/dev/null 2>&1; then
        echo "Hint: sudo apt install python3-gi gir1.2-glib-2.0" >&2
    elif command -v dnf >/dev/null 2>&1; then
        echo "Hint: sudo dnf install python3-gobject" >&2
    elif command -v zypper >/dev/null 2>&1; then
        echo "Hint: sudo zypper install python3-gobject" >&2
    elif command -v pacman >/dev/null 2>&1; then
        echo "Hint: sudo pacman -S python-gobject" >&2
    else
        echo "Hint: install PyGObject (python3-gi / python3-gobject / python-gobject) via your distro's package manager." >&2
    fi
    exit 1
fi

PYTHON_BIN="$(command -v python3)"

echo "==> Installing daemon, TUI, monitor, doctor, and CLI..."
mkdir -p "${LIB_DIR}" "${BIN_DIR}" "${APP_DIR}" "${CONFIG_DIR}" "${SYSTEMD_USER_DIR}"

install -m 0644 "${SCRIPT_DIR}/src/freezer_core.py" "${LIB_DIR}/freezer_core.py"
install -m 0644 "${SCRIPT_DIR}/src/freezer_doctor.py" "${LIB_DIR}/freezer_doctor.py"
install -m 0644 "${SCRIPT_DIR}/src/freezer_icons.py" "${LIB_DIR}/freezer_icons.py"
install -m 0644 "${SCRIPT_DIR}/src/freezer_monitor.py" "${LIB_DIR}/freezer_monitor.py"
install -m 0644 "${SCRIPT_DIR}/src/freezer_themes.py" "${LIB_DIR}/freezer_themes.py"
install -m 0644 "${SCRIPT_DIR}/src/freezer_tui.py" "${LIB_DIR}/freezer_tui.py"
install -m 0755 "${SCRIPT_DIR}/src/freezerctld.py" "${LIB_DIR}/freezerctld.py"
install -m 0755 "${SCRIPT_DIR}/src/freezerctl" "${BIN_DIR}/freezerctl"

sed "s|^Exec=.*|Exec=${BIN_DIR}/freezerctl pick|" \
    "${SCRIPT_DIR}/desktop/freezerctl-pick.desktop" \
    > "${APP_DIR}/freezerctl-pick.desktop"
chmod 0644 "${APP_DIR}/freezerctl-pick.desktop"

if [[ ! -f "${CONFIG_DIR}/config.toml" ]]; then
    install -m 0644 "${SCRIPT_DIR}/config/config.toml.example" "${CONFIG_DIR}/config.toml"
    echo "==> Created default config (dry_run = true): ${CONFIG_DIR}/config.toml"
else
    echo "==> Preserving existing config: ${CONFIG_DIR}/config.toml"
fi

echo "==> Installing/upgrading KWin 6 script (${KWIN_SCRIPT_ID})..."
if kpackagetool6 --type KWin/Script --show "${KWIN_SCRIPT_ID}" >/dev/null 2>&1; then
    kpackagetool6 --type KWin/Script --upgrade "${KWIN_SCRIPT_SRC}"
else
    kpackagetool6 --type KWin/Script --install "${KWIN_SCRIPT_SRC}"
fi

kwriteconfig6 --file kwinrc --group Plugins --key "${KWIN_SCRIPT_ID}Enabled" true

echo "==> Installing systemd user service..."
sed "s|^ExecStart=.*|ExecStart=${PYTHON_BIN} %h/.local/lib/freezerctl/freezerctld.py|" \
    "${SCRIPT_DIR}/systemd/freezerctl.service" \
    > "${SYSTEMD_USER_DIR}/freezerctl.service"
chmod 0644 "${SYSTEMD_USER_DIR}/freezerctl.service"
systemctl --user daemon-reload
systemctl --user enable freezerctl.service
systemctl --user restart freezerctl.service

echo "==> Reloading KWin scripts..."
if [[ -n "${QDBUS_CMD}" ]]; then
    "${QDBUS_CMD}" org.kde.KWin /Scripting org.kde.kwin.Scripting.unloadScript "${KWIN_SCRIPT_ID}" >/dev/null 2>&1 || true
    "${QDBUS_CMD}" org.kde.KWin /KWin reconfigure >/dev/null 2>&1 || true
    "${QDBUS_CMD}" org.kde.KWin /Scripting start >/dev/null 2>&1 || true
elif command -v gdbus >/dev/null 2>&1; then
    gdbus call --session --dest org.kde.KWin --object-path /Scripting --method org.kde.kwin.Scripting.unloadScript "${KWIN_SCRIPT_ID}" >/dev/null 2>&1 || true
    gdbus call --session --dest org.kde.KWin --object-path /KWin --method org.kde.KWin.reconfigure >/dev/null 2>&1 || true
    gdbus call --session --dest org.kde.KWin --object-path /Scripting --method org.kde.kwin.Scripting.start >/dev/null 2>&1 || true
fi

echo ""
echo "Installation complete!"
echo "  Config:  ${CONFIG_DIR}/config.toml (dry_run = true by default)"
echo "  TUI:     freezerctl            (interactive control dashboard)"
echo "  Monitor: freezerctl monitor    (btop-inspired live CPU/RAM & savings monitor)"
echo "  Doctor:  freezerctl doctor     (system health, dependency & guard diagnostics)"
echo "  Picker:  freezerctl pick       (KDE checklist dialog; also in Application Launcher)"
echo "  Status:  freezerctl status"
echo "  Reload:  freezerctl reload"
echo "  Toggle:  freezerctl toggle"
echo "  Thaw:    freezerctl thaw-all"
echo "  Logs:    journalctl --user -u freezerctl -f"

if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]]; then
    echo ""
    echo "Note: ${BIN_DIR} is not currently in your PATH. Add it to your shell profile."
fi
