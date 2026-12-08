# SPDX-License-Identifier: GPL-3.0-or-later
"""System Doctor: health, dependency, daemon, KWin, config, and guard diagnostics."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, Callable, Mapping

from freezer_core import (
    DBUS_IFACE,
    DBUS_NAME,
    DBUS_PATH,
    DBUS_PROPERTIES_IFACE,
    LOGIND_DBUS_NAME,
    LOGIND_DBUS_PATH,
    LOGIND_MANAGER_IFACE,
    POWERDEVIL_DBUS_NAME,
    POWERDEVIL_POLICY_IFACE,
    POWERDEVIL_POLICY_PATH,
    STATUS_NOTIFIER_WATCHER_IFACE,
    STATUS_NOTIFIER_WATCHER_NAME,
    STATUS_NOTIFIER_WATCHER_PATH,
    GioSystemdBackend,
    LinuxPowerInspector,
    StateStore,
    default_config_path,
    default_state_path,
    extract_blocking_logind_inhibitors,
    is_freezable_app_unit_type,
    load_config,
    query_unix_sockets_netlink,
    sanitize_terminal_text,
)
from freezer_icons import (
    TerminalCapabilities,
    detect_terminal_capabilities,
    get_terminal_cell_pixels,
)

KWIN_SCRIPT_ID = "freezerctl"
SERVICE_NAME = "freezerctl.service"
_FROZEN_SYSTEMD_STATES = frozenset({"frozen", "freezing", "frozen-by-parent"})
_KWIN_DBUS_TOOLS = ("qdbus6", "qdbus-qt6", "qdbus", "gdbus")


def _resolve_kwin_dbus_tool(which: Callable[[str], str | None] = shutil.which) -> str | None:
    for cand in _KWIN_DBUS_TOOLS:
        if which(cand):
            return cand
    return None


def _detect_pkg_manager(which: Callable[[str], str | None] = shutil.which) -> str | None:
    for pm in ("apt-get", "dnf", "zypper", "pacman"):
        if which(pm):
            return pm
    return None


def _install_hint(dep_key: str, which: Callable[[str], str | None] = shutil.which) -> str:
    pm = _detect_pkg_manager(which)
    hints: dict[str, dict[str | None, str]] = {
        "pygobject": {
            "apt-get": "Install PyGObject (e.g. 'sudo apt install python3-gi gir1.2-glib-2.0').",
            "dnf": "Install PyGObject (e.g. 'sudo dnf install python3-gobject').",
            "zypper": "Install PyGObject (e.g. 'sudo zypper install python3-gobject').",
            "pacman": "Install PyGObject (e.g. 'sudo pacman -S python-gobject').",
            None: "Install PyGObject (python3-gi / python3-gobject / python-gobject) via your distro's package manager.",
        },
        "kde_tools": {
            "apt-get": "Install KDE Plasma 6 CLI tools and systemd (e.g. 'sudo apt install kpackagetool6 libkf6config-bin qdbus-qt6').",
            "dnf": "Install KDE Plasma 6 CLI tools and systemd (e.g. 'sudo dnf install kf6-kpackage kf6-kconfig qt6-qttools').",
            "zypper": "Install KDE Plasma 6 CLI tools and systemd (e.g. 'sudo zypper install kf6-kpackage kf6-kconfig qt6-tools-qdbus').",
            "pacman": "Install KDE Plasma 6 CLI tools and systemd (e.g. 'sudo pacman -S kpackage kconfig qt6-tools').",
            None: "Install KDE Plasma 6 CLI tools (kpackagetool6, kwriteconfig6, qdbus6/gdbus) and systemd via your distro's package manager.",
        },
        "audio": {
            "apt-get": "Install PipeWire or PulseAudio utilities (e.g. 'sudo apt install pipewire-bin' or 'pulseaudio-utils') so active audio isn't frozen.",
            "dnf": "Install PipeWire or PulseAudio utilities (e.g. 'sudo dnf install pipewire-utils' or 'pulseaudio-utils') so active audio isn't frozen.",
            "zypper": "Install PipeWire or PulseAudio utilities (e.g. 'sudo zypper install pipewire-tools' or 'pulseaudio-utils') so active audio isn't frozen.",
            "pacman": "Install PipeWire or PulseAudio utilities (e.g. 'sudo pacman -S pipewire' or 'libpulse') so active audio isn't frozen.",
            None: "Install PipeWire (pw-dump) or PulseAudio utilities (pactl) via your distro's package manager so active audio isn't frozen.",
        },
        "icons": {
            "apt-get": "Install Pillow and librsvg (e.g. 'sudo apt install python3-pil librsvg2-bin') for crisp SVG/PNG icons in Kitty, Ghostty, Konsole, and Foot.",
            "dnf": "Install Pillow and librsvg (e.g. 'sudo dnf install python3-pillow librsvg2-tools') for crisp SVG/PNG icons in Kitty, Ghostty, Konsole, and Foot.",
            "zypper": "Install Pillow and librsvg (e.g. 'sudo zypper install python3-Pillow rsvg-convert') for crisp SVG/PNG icons in Kitty, Ghostty, Konsole, and Foot.",
            "pacman": "Install Pillow and librsvg (e.g. 'sudo pacman -S python-pillow librsvg') for crisp SVG/PNG icons in Kitty, Ghostty, Konsole, and Foot.",
            None: "Install Pillow and librsvg (rsvg-convert) via your distro's package manager for crisp SVG/PNG icons in Kitty, Ghostty, Konsole, and Foot.",
        },
        "gui_optional": {
            "apt-get": "Install kdialog and notify-send (e.g. 'sudo apt install kdialog libnotify-bin') for the KDE dialog picker and desktop notifications.",
            "dnf": "Install kdialog and notify-send (e.g. 'sudo dnf install kdialog libnotify') for the KDE dialog picker and desktop notifications.",
            "zypper": "Install kdialog and notify-send (e.g. 'sudo zypper install kdialog libnotify-tools') for the KDE dialog picker and desktop notifications.",
            "pacman": "Install kdialog and notify-send (e.g. 'sudo pacman -S kdialog libnotify') for the KDE dialog picker and desktop notifications.",
            None: "Install kdialog and notify-send (libnotify) via your distro's package manager for the KDE dialog picker and desktop notifications.",
        },
    }
    return hints[dep_key].get(pm, hints[dep_key][None])


@dataclasses.dataclass(frozen=True)
class DoctorCheck:
    category: str
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    fix_hint: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "category": self.category,
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "fix_hint": self.fix_hint,
        }


@dataclasses.dataclass
class DoctorReport:
    checks: list[DoctorCheck]

    @property
    def ok_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "ok")

    @property
    def warn_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "warn")

    @property
    def fail_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "fail")

    @property
    def overall_status(self) -> str:
        if self.fail_count > 0:
            return "fail"
        if self.warn_count > 0:
            return "warn"
        return "ok"

    @property
    def exit_code(self) -> int:
        return 1 if self.fail_count > 0 else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "summary": {
                "ok": self.ok_count,
                "warn": self.warn_count,
                "fail": self.fail_count,
                "total": len(self.checks),
            },
            "checks": [c.to_dict() for c in self.checks],
        }


def _run_cmd(
    args: list[str],
    *,
    timeout: float = 2.0,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "not found"
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except Exception as exc:
        return 1, "", str(exc)


def find_frozen_systemd_app_units(
    backend: Any | None = None,
    *,
    run_cmd: Callable[[list[str]], tuple[int, str, str]] | None = None,
) -> list[str]:
    """Return every active/deactivating user app unit whose systemd FreezerState is frozen."""
    frozen: list[str] = []
    try:
        be = backend if backend is not None else GioSystemdBackend()
        if hasattr(be, "list_app_units_with_paths") and hasattr(be, "get_freezer_state_by_path"):
            try:
                unit_paths = list(be.list_app_units_with_paths(raise_on_error=True))
            except TypeError:
                unit_paths = list(be.list_app_units_with_paths())
            for unit, obj_path in unit_paths:
                if not is_freezable_app_unit_type(unit):
                    continue
                try:
                    state = (
                        be.get_freezer_state_by_path(obj_path)
                        if obj_path
                        else be.get_freezer_state(unit)
                    )
                    if str(state).strip().lower() in _FROZEN_SYSTEMD_STATES:
                        frozen.append(unit)
                except Exception:
                    continue
        else:
            if hasattr(be, "list_app_units"):
                try:
                    units = list(be.list_app_units(raise_on_error=True))
                except TypeError:
                    units = list(be.list_app_units())
            else:
                units = list(be.list_running_scopes())
            for unit in units:
                if not is_freezable_app_unit_type(unit):
                    continue
                try:
                    if str(be.get_freezer_state(unit)).strip().lower() in _FROZEN_SYSTEMD_STATES:
                        frozen.append(unit)
                except Exception:
                    continue
        return sorted(set(frozen))
    except Exception:
        pass

    runner = run_cmd or (lambda cmd: _run_cmd(cmd, timeout=3.0))
    rc, out, _ = runner(
        [
            "systemctl",
            "--user",
            "list-units",
            "--type=scope,service",
            "--state=active,deactivating",
            "--plain",
            "--no-legend",
            "--no-pager",
        ]
    )
    if rc != 0 or not out:
        return []

    candidates: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        unit = parts[0].strip()
        if is_freezable_app_unit_type(unit):
            candidates.append(unit)
    if not candidates:
        return []

    rc2, out2, _ = runner(
        ["systemctl", "--user", "show", "-p", "Id", "-p", "FreezerState", "--", *candidates]
    )
    if rc2 != 0 or not out2:
        return []

    cur_id = ""
    cur_state = ""
    for raw_line in out2.splitlines() + [""]:
        line = raw_line.strip()
        if not line:
            if cur_id and cur_state.lower() in _FROZEN_SYSTEMD_STATES:
                frozen.append(cur_id)
            cur_id = ""
            cur_state = ""
            continue
        if line.startswith("Id="):
            cur_id = line.split("=", 1)[1].strip()
        elif line.startswith("FreezerState="):
            cur_state = line.split("=", 1)[1].strip()
    return sorted(set(frozen))


def _read_kwin_plugin_enabled(kwinrc_path: Path) -> bool | None:
    """Return True/False if freezerctlEnabled is set in kwinrc [Plugins], else None."""
    if not kwinrc_path.exists():
        return None
    try:
        in_plugins = False
        target_key = f"{KWIN_SCRIPT_ID}Enabled"
        for raw_line in kwinrc_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line.startswith("[") and line.endswith("]"):
                in_plugins = line == "[Plugins]"
                continue
            if in_plugins and "=" in line:
                key, val = line.split("=", 1)
                if key.strip() == target_key:
                    low = val.strip().lower()
                    if low in ("true", "1", "yes"):
                        return True
                    if low in ("false", "0", "no"):
                        return False
    except OSError:
        return None
    return None


def _default_daemon_status() -> dict[str, Any] | None:
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            DBUS_NAME,
            DBUS_PATH,
            DBUS_IFACE,
            "GetStatus",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        return json.loads(res.unpack()[0])
    except Exception:
        return None


def _default_probe_become_monitor() -> tuple[bool, str]:
    """Safely test D-Bus BecomeMonitor on a temporary private bus connection."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        addr = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
        conn = Gio.DBusConnection.new_for_address_sync(
            addr,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None,
            None,
        )
        try:
            conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus.Monitoring",
                "BecomeMonitor",
                GLib.Variant("(asu)", (["type='method_call',member='__freezer_doctor_noop__'"], 0)),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            return True, "BecomeMonitor supported on session bus"
        finally:
            try:
                conn.close_sync(None)
            except Exception:
                pass
    except Exception as exc:
        return False, str(exc)


def _default_probe_tray_watcher() -> tuple[bool, int, str]:
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            STATUS_NOTIFIER_WATCHER_NAME,
            STATUS_NOTIFIER_WATCHER_PATH,
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", (STATUS_NOTIFIER_WATCHER_IFACE, "RegisteredStatusNotifierItems")),
            None,
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        items = list(res.unpack()[0])
        return True, len(items), f"Reachable ({len(items)} registered tray item(s))"
    except Exception as exc:
        return False, 0, str(exc)


def _default_probe_inhibitors() -> tuple[bool, bool, int]:
    """Return (logind_ok, powerdevil_ok, active_count)."""
    logind_ok = False
    powerdevil_ok = False
    count = 0
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        try:
            sys_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            res = sys_bus.call_sync(
                LOGIND_DBUS_NAME,
                LOGIND_DBUS_PATH,
                LOGIND_MANAGER_IFACE,
                "ListInhibitors",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            count += len(extract_blocking_logind_inhibitors(res.unpack()[0]))
            logind_ok = True
        except Exception:
            pass

        try:
            sess_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            pd_items: list[Any] | None = None
            try:
                res = sess_bus.call_sync(
                    POWERDEVIL_DBUS_NAME,
                    POWERDEVIL_POLICY_PATH,
                    DBUS_PROPERTIES_IFACE,
                    "Get",
                    GLib.Variant("(ss)", (POWERDEVIL_POLICY_IFACE, "ActiveInhibitions")),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                raw = res.unpack()[0]
                if hasattr(raw, "unpack"):
                    raw = raw.unpack()
                if isinstance(raw, (list, tuple)):
                    pd_items = [
                        e for e in raw
                        if not (len(e) >= 4 and isinstance(e[3], str) and e[3].strip().lower() == "delay")
                    ]
            except Exception:
                pd_items = None
            if pd_items is None:
                res = sess_bus.call_sync(
                    POWERDEVIL_DBUS_NAME,
                    POWERDEVIL_POLICY_PATH,
                    POWERDEVIL_POLICY_IFACE,
                    "ListInhibitions",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                pd_items = list(res.unpack()[0])
            count += len(pd_items)
            powerdevil_ok = True
        except Exception:
            pass
    except Exception:
        pass
    return logind_ok, powerdevil_ok, count


def _default_probe_pillow() -> tuple[bool, str]:
    try:
        import PIL

        return True, getattr(PIL, "__version__", "installed")
    except Exception:
        return False, ""


def _default_probe_gi() -> tuple[bool, str]:
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib  # noqa: F401

        return True, getattr(gi, "__version__", "installed")
    except Exception as exc:
        return False, str(exc)


def restart_daemon_action(
    *,
    run_cmd: Callable[[list[str]], tuple[int, str, str]] | None = None,
) -> tuple[bool, str]:
    """Restart freezerctl.service via systemctl --user."""
    runner = run_cmd or (lambda cmd: _run_cmd(cmd, timeout=5.0))
    rc, _, err = runner(["systemctl", "--user", "restart", SERVICE_NAME])
    if rc != 0:
        return False, f"Failed to restart {SERVICE_NAME}: {err or f'exit {rc}'}"
    rc2, out2, _ = runner(["systemctl", "--user", "is-active", SERVICE_NAME])
    if rc2 == 0 and out2 == "active":
        return True, f"Restarted {SERVICE_NAME} (active)."
    return False, f"Restarted {SERVICE_NAME}, state is '{out2 or 'unknown'}'."


def reload_kwin_script_action(
    *,
    run_cmd: Callable[[list[str]], tuple[int, str, str]] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[bool, str]:
    """Ensure the KWin 6 script is enabled in kwinrc and trigger KWin reconfigure/start."""
    runner = run_cmd or (lambda cmd: _run_cmd(cmd, timeout=4.0))
    if which("kwriteconfig6"):
        runner(
            [
                "kwriteconfig6",
                "--file",
                "kwinrc",
                "--group",
                "Plugins",
                "--key",
                f"{KWIN_SCRIPT_ID}Enabled",
                "true",
            ]
        )
    dbus_tool = _resolve_kwin_dbus_tool(which)
    if dbus_tool is None:
        return False, "Failed to reload KWin scripts: none of qdbus6, qdbus-qt6, qdbus, or gdbus found."
    if dbus_tool == "gdbus":
        runner(
            [
                "gdbus", "call", "--session",
                "--dest", "org.kde.KWin",
                "--object-path", "/Scripting",
                "--method", "org.kde.kwin.Scripting.unloadScript",
                KWIN_SCRIPT_ID,
            ]
        )
        rc1, _, err1 = runner(
            [
                "gdbus", "call", "--session",
                "--dest", "org.kde.KWin",
                "--object-path", "/KWin",
                "--method", "org.kde.KWin.reconfigure",
            ]
        )
        rc2, _, err2 = runner(
            [
                "gdbus", "call", "--session",
                "--dest", "org.kde.KWin",
                "--object-path", "/Scripting",
                "--method", "org.kde.kwin.Scripting.start",
            ]
        )
    else:
        runner(
            [
                dbus_tool,
                "org.kde.KWin",
                "/Scripting",
                "org.kde.kwin.Scripting.unloadScript",
                KWIN_SCRIPT_ID,
            ]
        )
        rc1, _, err1 = runner([dbus_tool, "org.kde.KWin", "/KWin", "reconfigure"])
        rc2, _, err2 = runner([dbus_tool, "org.kde.KWin", "/Scripting", "start"])
    if rc1 == 0 or rc2 == 0:
        return True, "Reloaded KWin 6 scripts."
    detail = err1 or err2 or f"rc={rc1}/{rc2}"
    return False, f"Failed to reload KWin scripts: {detail}"


def run_doctor(
    *,
    cfg_path: Path | None = None,
    state_file: Path | None = None,
    probe_tty: bool = True,
    detected_caps: TerminalCapabilities | None = None,
    env: Mapping[str, str] | None = None,
    cgroup_controllers_path: Path = Path("/sys/fs/cgroup/cgroup.controllers"),
    service_unit_path: Path | None = None,
    kwinrc_path: Path | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run_cmd: Callable[[list[str]], tuple[int, str, str]] | None = None,
    probe_gi: Callable[[], tuple[bool, str]] | None = None,
    probe_pillow: Callable[[], tuple[bool, str]] | None = None,
    fetch_daemon_status: Callable[[], dict[str, Any] | None] | None = None,
    systemd_backend: Any | None = None,
    find_frozen_units: Callable[[], list[str]] | None = None,
    probe_tray: Callable[[], tuple[bool, int, str]] | None = None,
    probe_netlink: Callable[[], dict[int, tuple[int, int, str]]] | None = None,
    probe_become_monitor: Callable[[], tuple[bool, str]] | None = None,
    probe_inhibitors: Callable[[], tuple[bool, bool, int]] | None = None,
    probe_power: Callable[[], Any] | None = None,
) -> DoctorReport:
    """Run all FreezerCTL health, dependency, service, and guard diagnostics."""
    e = env if env is not None else os.environ
    cfg = cfg_path or default_config_path()
    st_file = state_file or default_state_path()
    xdg_cfg = Path(e.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    svc_file = service_unit_path or (xdg_cfg / "systemd" / "user" / SERVICE_NAME)
    kwinrc = kwinrc_path or (xdg_cfg / "kwinrc")
    runner = run_cmd or (lambda cmd: _run_cmd(cmd, timeout=2.0))

    checks: list[DoctorCheck] = []

    # ------------------------------------------------------------------
    # 1. System & Cgroup v2
    # ------------------------------------------------------------------
    cat_sys = "System & Cgroup v2"

    if cgroup_controllers_path.exists():
        try:
            ctrls = cgroup_controllers_path.read_text(encoding="utf-8", errors="replace").strip()
            checks.append(
                DoctorCheck(
                    cat_sys,
                    "Cgroup v2 hierarchy",
                    "ok",
                    f"Unified cgroup v2 active ({ctrls or 'controllers readable'})",
                )
            )
        except OSError as exc:
            checks.append(
                DoctorCheck(
                    cat_sys,
                    "Cgroup v2 hierarchy",
                    "fail",
                    f"Cannot read {cgroup_controllers_path}: {exc}",
                    "Ensure unified cgroup v2 is mounted at /sys/fs/cgroup.",
                )
            )
    else:
        checks.append(
            DoctorCheck(
                cat_sys,
                "Cgroup v2 hierarchy",
                "fail",
                f"{cgroup_controllers_path} not found (cgroup v2 required)",
                "Boot with systemd unified cgroup v2 enabled (standard on modern Linux distributions).",
            )
        )

    # systemd user session + CanFreeze check
    be_instance = systemd_backend
    if be_instance is None:
        try:
            be_instance = GioSystemdBackend()
        except Exception as exc:
            be_instance = None
            checks.append(
                DoctorCheck(
                    cat_sys,
                    "systemd user freezer",
                    "fail",
                    f"Cannot connect to systemd user D-Bus: {exc}",
                    "Verify systemd --user is running and PyGObject is installed.",
                )
            )
    if be_instance is not None:
        try:
            try:
                scopes = list(be_instance.list_running_scopes(raise_on_error=True))
            except TypeError:
                scopes = list(be_instance.list_running_scopes())
            can_freeze_sample: bool | None = None
            sample_unit = ""
            for unit in scopes[:8]:
                try:
                    if be_instance.can_freeze(unit):
                        can_freeze_sample = True
                        sample_unit = unit
                        break
                    can_freeze_sample = False
                    sample_unit = unit
                except Exception:
                    continue
            if can_freeze_sample is True:
                checks.append(
                    DoctorCheck(
                        cat_sys,
                        "systemd user freezer",
                        "ok",
                        f"Reachable; CanFreeze=yes verified ({len(scopes)} app unit(s), e.g. {sample_unit})",
                    )
                )
            elif can_freeze_sample is False:
                checks.append(
                    DoctorCheck(
                        cat_sys,
                        "systemd user freezer",
                        "fail",
                        f"systemd user reachable, but CanFreeze=no on {sample_unit}",
                        "Ensure kernel cgroup v2 freezer support and systemd >= 250.",
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        cat_sys,
                        "systemd user freezer",
                        "ok",
                        "systemd user D-Bus reachable (no GUI app scopes active to sample yet)",
                    )
                )
        except Exception as exc:
            checks.append(
                DoctorCheck(
                    cat_sys,
                    "systemd user freezer",
                    "fail",
                    f"systemd user D-Bus query failed: {exc}",
                    "Check 'systemctl --user status' in your desktop session.",
                )
            )

    # KDE Plasma 6 / Wayland environment
    sess_type = (e.get("XDG_SESSION_TYPE") or "").strip().lower()
    kde_ver = (e.get("KDE_SESSION_VERSION") or "").strip()
    desktop = (e.get("XDG_CURRENT_DESKTOP") or "").strip()
    if sess_type == "wayland" and kde_ver == "6":
        checks.append(
            DoctorCheck(
                cat_sys,
                "Desktop session",
                "ok",
                f"KDE Plasma 6 on Wayland ({desktop or 'KDE'})",
            )
        )
    elif kde_ver == "6":
        checks.append(
            DoctorCheck(
                cat_sys,
                "Desktop session",
                "warn",
                f"KDE Plasma 6 detected, but XDG_SESSION_TYPE='{sess_type or 'unset'}'",
                "FreezerCTL is designed and tested for Plasma 6 Wayland sessions.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                cat_sys,
                "Desktop session",
                "warn",
                f"Session={sess_type or 'unknown'}, KDE_SESSION_VERSION='{kde_ver or 'unset'}', desktop='{desktop or 'unset'}'",
                "Run inside a KDE Plasma 6 Wayland session for KWin focus tracking.",
            )
        )

    # PATH check for ~/.local/bin
    local_bin = str(Path.home() / ".local" / "bin")
    path_entries = [p for p in (e.get("PATH") or "").split(os.pathsep) if p]
    resolved_cli = which("freezerctl")
    if resolved_cli:
        checks.append(
            DoctorCheck(
                cat_sys,
                "CLI in PATH",
                "ok",
                f"freezerctl found at {resolved_cli}",
            )
        )
    elif local_bin in path_entries:
        checks.append(
            DoctorCheck(
                cat_sys,
                "CLI in PATH",
                "warn",
                f"{local_bin} is in PATH, but freezerctl is not installed there yet",
                "Run ./install.sh to install freezerctl into ~/.local/bin.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                cat_sys,
                "CLI in PATH",
                "warn",
                f"{local_bin} is not in PATH (freezerctl not directly callable)",
                f'Add \'export PATH="$HOME/.local/bin:$PATH"\' to your shell profile.',
            )
        )

    # ------------------------------------------------------------------
    # 2. Dependencies
    # ------------------------------------------------------------------
    cat_dep = "Dependencies"

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 11):
        checks.append(DoctorCheck(cat_dep, "Python >= 3.11", "ok", f"Python {py_ver} (tomllib built-in)"))
    else:
        checks.append(
            DoctorCheck(
                cat_dep,
                "Python >= 3.11",
                "fail",
                f"Python {py_ver} is too old",
                "Upgrade to Python 3.11 or newer.",
            )
        )

    gi_ok, gi_detail = (probe_gi or _default_probe_gi)()
    if gi_ok:
        checks.append(DoctorCheck(cat_dep, "PyGObject (Gio/GLib)", "ok", f"PyGObject {gi_detail} available"))
    else:
        checks.append(
            DoctorCheck(
                cat_dep,
                "PyGObject (Gio/GLib)",
                "fail",
                f"Import failed: {gi_detail}",
                _install_hint("pygobject", which),
            )
        )

    req_tools = ("systemctl", "kpackagetool6", "kwriteconfig6")
    missing_req = [t for t in req_tools if not which(t)]
    kwin_dbus_tool = _resolve_kwin_dbus_tool(which)
    if kwin_dbus_tool is None:
        missing_req.append("qdbus6/qdbus-qt6/qdbus/gdbus")
    if not missing_req:
        checks.append(
            DoctorCheck(
                cat_dep,
                "Core KDE/systemd tools",
                "ok",
                f"All present (systemctl, kpackagetool6, kwriteconfig6, {kwin_dbus_tool})",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                cat_dep,
                "Core KDE/systemd tools",
                "fail",
                f"Missing required command(s): {', '.join(missing_req)}",
                _install_hint("kde_tools", which),
            )
        )

    has_pw = bool(which("pw-dump"))
    has_pactl = bool(which("pactl"))
    if has_pw:
        extra = " + pactl fallback" if has_pactl else ""
        checks.append(DoctorCheck(cat_dep, "Audio guard backend", "ok", f"pw-dump available{extra}"))
    elif has_pactl:
        checks.append(DoctorCheck(cat_dep, "Audio guard backend", "ok", "pactl available (Pulse/PipeWire compat)"))
    else:
        checks.append(
            DoctorCheck(
                cat_dep,
                "Audio guard backend",
                "warn",
                "Neither pw-dump nor pactl found",
                _install_hint("audio", which),
            )
        )

    pil_ok, pil_ver = (probe_pillow or _default_probe_pillow)()
    has_rsvg = bool(which("rsvg-convert"))
    has_magick = bool(which("magick") or which("convert"))
    caps = (
        detected_caps
        if detected_caps is not None
        else detect_terminal_capabilities(env=e, probe_tty=probe_tty)
    )
    cell_w, cell_h = get_terminal_cell_pixels()
    gfx_parts = [
        f"Pillow={'yes (' + pil_ver + ')' if pil_ok else 'no'}",
        f"rsvg-convert={'yes' if has_rsvg else 'no'}",
        f"magick={'yes' if has_magick else 'no'}",
        f"proto={caps.protocol} ({int(round(cell_w))}x{int(round(cell_h))}px)",
    ]
    if pil_ok and (has_rsvg or has_magick):
        checks.append(DoctorCheck(cat_dep, "Icon & terminal graphics", "ok", ", ".join(gfx_parts)))
    else:
        checks.append(
            DoctorCheck(
                cat_dep,
                "Icon & terminal graphics",
                "warn",
                ", ".join(gfx_parts),
                _install_hint("icons", which),
            )
        )

    has_kdialog = bool(which("kdialog"))
    has_notify = bool(which("notify-send"))
    if has_kdialog and has_notify:
        checks.append(DoctorCheck(cat_dep, "GUI picker & notifications", "ok", "kdialog and notify-send available"))
    else:
        miss_opt = [n for n, ok in (("kdialog", has_kdialog), ("notify-send", has_notify)) if not ok]
        checks.append(
            DoctorCheck(
                cat_dep,
                "GUI picker & notifications",
                "warn",
                f"Optional tool(s) missing: {', '.join(miss_opt)} (TUI still works)",
                _install_hint("gui_optional", which),
            )
        )

    # ------------------------------------------------------------------
    # 3. Daemon, KWin Script & Config
    # ------------------------------------------------------------------
    cat_svc = "Daemon, KWin & Config"

    if not svc_file.exists():
        checks.append(
            DoctorCheck(
                cat_svc,
                "systemd user service",
                "fail",
                f"Unit file not installed ({svc_file})",
                "Run ./install.sh to install and enable freezerctl.service.",
            )
        )
    else:
        rc_show, out_show, _ = runner(
            [
                "systemctl",
                "--user",
                "show",
                SERVICE_NAME,
                "-p",
                "ActiveState",
                "-p",
                "UnitFileState",
                "-p",
                "NRestarts",
                "-p",
                "Result",
            ]
        )
        n_restarts = 0
        svc_result = ""
        out_act: str | None = None
        out_en: str | None = None
        if rc_show == 0:
            for line in out_show.splitlines():
                if line.startswith("ActiveState="):
                    out_act = line.split("=", 1)[1].strip()
                elif line.startswith("UnitFileState="):
                    out_en = line.split("=", 1)[1].strip()
                elif line.startswith("NRestarts="):
                    try:
                        n_restarts = int(line.split("=", 1)[1].strip())
                    except ValueError:
                        pass
                elif line.startswith("Result="):
                    svc_result = line.split("=", 1)[1].strip()

        if out_act is None:
            rc_act, act_txt, _ = runner(["systemctl", "--user", "is-active", SERVICE_NAME])
            out_act = act_txt if rc_act == 0 else (act_txt or "inactive")
            active_ok = rc_act == 0 and out_act == "active"
        else:
            active_ok = out_act == "active"

        if out_en is None:
            rc_en, en_txt, _ = runner(["systemctl", "--user", "is-enabled", SERVICE_NAME])
            out_en = en_txt
            enabled_ok = rc_en == 0 and out_en == "enabled"
        else:
            enabled_ok = out_en == "enabled"
        if active_ok and enabled_ok and n_restarts < 3:
            extra_r = f", restarts={n_restarts}" if n_restarts else ""
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "systemd user service",
                    "ok",
                    f"{SERVICE_NAME} is active & enabled{extra_r}",
                )
            )
        elif active_ok and not enabled_ok:
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "systemd user service",
                    "warn",
                    f"{SERVICE_NAME} is active, but not enabled ({out_en or 'disabled'})",
                    f"Run 'systemctl --user enable {SERVICE_NAME}' so it starts on login.",
                )
            )
        elif active_ok and n_restarts >= 3:
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "systemd user service",
                    "warn",
                    f"{SERVICE_NAME} is active, but restarted {n_restarts} times (last result: {svc_result or 'unknown'})",
                    "Inspect 'journalctl --user -u freezerctl -n 50' for crash logs.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "systemd user service",
                    "fail",
                    f"{SERVICE_NAME} is {out_act or 'inactive'} (enabled={out_en or 'no'}, result={svc_result or 'unknown'})",
                    f"Run 'systemctl --user restart {SERVICE_NAME}' or press [s] in Settings -> Doctor.",
                )
            )

    daemon_status = (fetch_daemon_status or _default_daemon_status)()
    daemon_running = daemon_status is not None
    if daemon_running:
        paused = bool(daemon_status.get("paused"))
        dry = bool(daemon_status.get("dry_run"))
        mode = str(daemon_status.get("trigger_mode") or "unfocused")
        prof = str(daemon_status.get("active_profile") or "default")
        tracked_n = len(daemon_status.get("tracked_classes") or [])
        state_lbl = "PAUSED" if paused else ("DRY-RUN" if dry else "ACTIVE")
        checks.append(
            DoctorCheck(
                cat_svc,
                "Daemon D-Bus (org.local.FreezerCTL)",
                "ok",
                f"Reachable — {state_lbl}, mode={mode}, profile={prof}, tracked={tracked_n} app(s)",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                cat_svc,
                "Daemon D-Bus (org.local.FreezerCTL)",
                "fail",
                "Daemon not reachable on session D-Bus",
                f"Start {SERVICE_NAME} or check 'journalctl --user -u freezerctl -n 50'.",
            )
        )

    # KWin 6 script installed & enabled
    rc_kwin, _, _ = runner(["kpackagetool6", "--type", "KWin/Script", "--show", KWIN_SCRIPT_ID])
    kwin_installed = rc_kwin == 0
    kwin_enabled = _read_kwin_plugin_enabled(kwinrc)
    if kwin_installed and kwin_enabled is True:
        checks.append(
            DoctorCheck(
                cat_svc,
                "KWin 6 focus script",
                "ok",
                f"{KWIN_SCRIPT_ID} installed and enabled in kwinrc",
            )
        )
    elif kwin_installed and kwin_enabled is not True:
        checks.append(
            DoctorCheck(
                cat_svc,
                "KWin 6 focus script",
                "warn",
                f"{KWIN_SCRIPT_ID} is installed, but not enabled in {kwinrc}",
                f"Run 'kwriteconfig6 --file kwinrc --group Plugins --key {KWIN_SCRIPT_ID}Enabled true' and reload KWin.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                cat_svc,
                "KWin 6 focus script",
                "fail",
                f"{KWIN_SCRIPT_ID} KWin script is not installed",
                "Run ./install.sh to install and enable the KWin 6 focus script.",
            )
        )

    # Config file parsing & sanity
    if not cfg.exists():
        checks.append(
            DoctorCheck(
                cat_svc,
                "Configuration (config.toml)",
                "warn",
                f"Config file not found at {cfg} (using built-in defaults)",
                "Run ./install.sh or pick apps in 'freezerctl' to create config.toml.",
            )
        )
    else:
        try:
            with cfg.open("rb") as fh:
                tomllib.load(fh)
            parsed_cfg = load_config(cfg)
            allow_n = len(parsed_cfg.allowlist)
            if parsed_cfg.dry_run:
                checks.append(
                    DoctorCheck(
                        cat_svc,
                        "Configuration (config.toml)",
                        "warn",
                        f"Valid TOML ({allow_n} allowlisted, mode={parsed_cfg.trigger_mode}, delay={parsed_cfg.debounce_seconds}s), but dry_run = true",
                        "Disable Dry-Run in Settings or set 'dry_run = false' in config.toml to actually freeze apps.",
                    )
                )
            elif allow_n == 0:
                checks.append(
                    DoctorCheck(
                        cat_svc,
                        "Configuration (config.toml)",
                        "warn",
                        f"Valid TOML, but allowlist is empty (no apps will be frozen)",
                        "Run 'freezerctl pick' to select apps to freeze.",
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        cat_svc,
                        "Configuration (config.toml)",
                        "ok",
                        f"Valid ({allow_n} allowlisted, mode={parsed_cfg.trigger_mode}, delay={parsed_cfg.debounce_seconds}s, ipc={parsed_cfg.ipc_guard_mode})",
                    )
                )
        except Exception as exc:
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "Configuration (config.toml)",
                    "fail",
                    f"Failed to parse {cfg}: {exc}",
                    f"Fix TOML syntax in {cfg}.",
                )
            )

    # Orphaned frozen units check
    state_units = sorted(StateStore(st_file).load())
    live_frozen = (
        find_frozen_units()
        if find_frozen_units is not None
        else find_frozen_systemd_app_units(backend=be_instance, run_cmd=runner)
    )
    if not daemon_running:
        orphans = sorted(set(state_units) | set(live_frozen))
        if orphans:
            preview = ", ".join(orphans[:4]) + (f" (+{len(orphans) - 4} more)" if len(orphans) > 4 else "")
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "Orphaned frozen units",
                    "fail",
                    f"{len(orphans)} frozen unit(s) found while daemon is stopped: {preview}",
                    "Run 'freezerctl thaw-all' (or press [w]) immediately to unfreeze them.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "Orphaned frozen units",
                    "ok",
                    "None (no frozen app units in systemd or runtime state file)",
                )
            )
    else:
        managed = {
            str(entry.get("unit"))
            for entry in (daemon_status.get("frozen_units") or [])
            if isinstance(entry, dict) and entry.get("unit")
        }
        untracked_frozen = sorted(u for u in live_frozen if u not in managed)
        if untracked_frozen:
            preview = ", ".join(untracked_frozen[:4]) + (
                f" (+{len(untracked_frozen) - 4} more)" if len(untracked_frozen) > 4 else ""
            )
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "Orphaned frozen units",
                    "warn",
                    f"{len(untracked_frozen)} frozen unit(s) not tracked by daemon: {preview}",
                    "Run 'freezerctl thaw-all' (or press [w]) to thaw untracked frozen units.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    cat_svc,
                    "Orphaned frozen units",
                    "ok",
                    f"Clean ({len(managed)} unit(s) actively managed by daemon)",
                )
            )

    # ------------------------------------------------------------------
    # 4. Guards & Wake Subsystems
    # ------------------------------------------------------------------
    cat_grd = "Guards & Wake Subsystems"

    tray_ok, _tray_n, tray_detail = (probe_tray or _default_probe_tray_watcher)()
    if tray_ok:
        checks.append(DoctorCheck(cat_grd, "System Tray (StatusNotifier)", "ok", tray_detail))
    else:
        checks.append(
            DoctorCheck(
                cat_grd,
                "System Tray (StatusNotifier)",
                "warn",
                f"Not reachable ({tray_detail})",
                "Ensure Plasma's System Tray / StatusNotifierWatcher is running.",
            )
        )

    try:
        unix_socks = (probe_netlink or query_unix_sockets_netlink)()
        proc_tcp_ok = Path("/proc/net/tcp").is_readable() if hasattr(Path, "is_readable") else os.access("/proc/net/tcp", os.R_OK)
        if unix_socks and proc_tcp_ok:
            checks.append(
                DoctorCheck(
                    cat_grd,
                    "Socket IPC monitor",
                    "ok",
                    f"NETLINK_SOCK_DIAG + /proc/net readable ({len(unix_socks)} Unix socket(s))",
                )
            )
        elif proc_tcp_ok:
            checks.append(
                DoctorCheck(
                    cat_grd,
                    "Socket IPC monitor",
                    "warn",
                    "NETLINK_SOCK_DIAG returned 0 Unix sockets (/proc/net readable)",
                    "Smart Wake IPC/singleton socket detection may be limited in sandboxed kernels.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    cat_grd,
                    "Socket IPC monitor",
                    "warn",
                    "/proc/net/tcp not readable",
                    "Check /proc mount permissions for Smart Wake LAN/IPC detection.",
                )
            )
    except Exception as exc:
        checks.append(
            DoctorCheck(
                cat_grd,
                "Socket IPC monitor",
                "warn",
                f"NETLINK_SOCK_DIAG probe failed: {exc}",
                "Smart Wake socket polling may not wake frozen single-instance apps.",
            )
        )

    live_wm = (
        daemon_status.get("wake_monitor")
        if isinstance(daemon_status, dict) and isinstance(daemon_status.get("wake_monitor"), dict)
        else None
    )
    if live_wm is not None:
        if live_wm.get("active"):
            reconn = int(live_wm.get("reconnects") or 0)
            extra = f" ({reconn} reconnect(s))" if reconn > 0 else ""
            checks.append(
                DoctorCheck(
                    cat_grd,
                    "D-Bus wake monitor",
                    "ok",
                    f"Live daemon BecomeMonitor active{extra}",
                )
            )
        else:
            err = str(live_wm.get("error") or "inactive")
            checks.append(
                DoctorCheck(
                    cat_grd,
                    "D-Bus wake monitor",
                    "warn",
                    f"Live daemon BecomeMonitor inactive ({err})",
                    "Check 'journalctl --user -u freezerctl.service' for BecomeMonitor errors.",
                )
            )
    else:
        mon_ok, mon_detail = (probe_become_monitor or _default_probe_become_monitor)()
        if mon_ok:
            checks.append(DoctorCheck(cat_grd, "D-Bus wake monitor", "ok", mon_detail))
        else:
            checks.append(
                DoctorCheck(
                    cat_grd,
                    "D-Bus wake monitor",
                    "warn",
                    f"BecomeMonitor unavailable ({mon_detail})",
                    "Instant wake on tray click / new app window relies on session D-Bus Monitoring.",
                )
            )

    logind_ok, powerdevil_ok, inh_count = (probe_inhibitors or _default_probe_inhibitors)()
    if logind_ok and powerdevil_ok:
        checks.append(
            DoctorCheck(
                cat_grd,
                "Desktop inhibitor guard",
                "ok",
                f"logind + PowerDevil reachable ({inh_count} active inhibition(s))",
            )
        )
    elif logind_ok:
        checks.append(
            DoctorCheck(
                cat_grd,
                "Desktop inhibitor guard",
                "warn",
                f"logind reachable ({inh_count} active inhibition(s)), but KDE PowerDevil unreachable",
                "Ensure plasma-powerdevil.service is running so desktop screen/video inhibitions are detected.",
            )
        )
    elif powerdevil_ok:
        checks.append(
            DoctorCheck(
                cat_grd,
                "Desktop inhibitor guard",
                "warn",
                f"PowerDevil reachable ({inh_count} active inhibition(s)), but systemd-logind unreachable",
                "Ensure system D-Bus / systemd-logind is reachable for blocking inhibitor locks.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                cat_grd,
                "Desktop inhibitor guard",
                "warn",
                "Neither systemd-logind nor KDE PowerDevil reachable",
                "Inhibitor guard won't detect screen/sleep locks until D-Bus services are active.",
            )
        )

    try:
        pwr = (probe_power or (lambda: LinuxPowerInspector().get_power_state()))()
        src_lbl = getattr(pwr, "source", "unknown")
        has_bat = bool(getattr(pwr, "has_battery", False))
        on_bat = bool(getattr(pwr, "on_battery", False))
        pwr_txt = (
            f"{'On Battery' if on_bat else 'Plugged In (AC)'} (source={src_lbl})"
            if has_bat
            else f"Desktop / AC — no battery detected (source={src_lbl})"
        )
        checks.append(DoctorCheck(cat_grd, "Power supply detection", "ok", pwr_txt))
    except Exception as exc:
        checks.append(
            DoctorCheck(
                cat_grd,
                "Power supply detection",
                "warn",
                f"Power probe failed: {exc}",
                "Automatic AC/Battery profile switching requires UPower or /sys/class/power_supply.",
            )
        )

    return DoctorReport(checks=checks)


def format_doctor_text(
    report: DoctorReport,
    *,
    use_color: bool = False,
    unicode_ok: bool = True,
) -> str:
    """Format a DoctorReport for terminal CLI output."""
    if use_color:
        c_reset = "\x1b[0m"
        c_bold = "\x1b[1m"
        c_dim = "\x1b[2m"
        c_ok = "\x1b[32;1m"
        c_warn = "\x1b[33;1m"
        c_fail = "\x1b[31;1m"
        c_cat = "\x1b[36;1m"
    else:
        c_reset = c_bold = c_dim = c_ok = c_warn = c_fail = c_cat = ""

    badges = {
        "ok": f"{c_ok}{'✓ OK  ' if unicode_ok else '[OK]  '}{c_reset}",
        "warn": f"{c_warn}{'▲ WARN' if unicode_ok else '[WARN]'}{c_reset}",
        "fail": f"{c_fail}{'✕ FAIL' if unicode_ok else '[FAIL]'}{c_reset}",
    }

    lines: list[str] = [
        f"{c_bold}FreezerCTL System Doctor{c_reset}",
        f"Summary: {c_ok}{report.ok_count} OK{c_reset} · "
        f"{c_warn}{report.warn_count} Warn{c_reset} · "
        f"{c_fail}{report.fail_count} Fail{c_reset}",
    ]

    last_cat = ""
    for chk in report.checks:
        safe_cat = sanitize_terminal_text(chk.category)
        safe_name = sanitize_terminal_text(chk.name)
        safe_detail = sanitize_terminal_text(chk.detail)
        safe_hint = sanitize_terminal_text(chk.fix_hint)
        if safe_cat != last_cat:
            lines.append("")
            lines.append(f"{c_cat}== {safe_cat} =={c_reset}")
            last_cat = safe_cat
        badge = badges.get(chk.status, f"[{chk.status.upper()}]")
        lines.append(f"  {badge}  {c_bold}{safe_name}{c_reset}: {safe_detail}")
        if safe_hint and chk.status in ("warn", "fail"):
            arrow = "↳" if unicode_ok else "->"
            lines.append(f"          {c_dim}{arrow} Fix: {safe_hint}{c_reset}")

    lines.append("")
    if report.fail_count > 0:
        lines.append(f"{c_fail}Doctor found {report.fail_count} failing check(s).{c_reset}")
    elif report.warn_count > 0:
        lines.append(f"{c_warn}Doctor completed with {report.warn_count} warning(s) and no critical failures.{c_reset}")
    else:
        lines.append(f"{c_ok}All checks passed — FreezerCTL is healthy.{c_reset}")
    return "\n".join(lines)
