#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""FreezerCTL user session D-Bus daemon (org.local.FreezerCTL)."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import signal
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

# Allow importing freezer_core from the same directory regardless of CWD.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix

    _UNIX_SIGNAL_ADD = GLibUnix.signal_add
except (ImportError, ValueError, AttributeError):
    _UNIX_SIGNAL_ADD = GLib.unix_signal_add

from freezer_core import (
    DBUS_IFACE,
    DBUS_NAME,
    DBUS_PATH,
    DBUS_PROPERTIES_IFACE,
    STATUS_NOTIFIER_WATCHER_IFACE,
    STATUS_NOTIFIER_WATCHER_NAME,
    STATUS_NOTIFIER_WATCHER_PATH,
    UPOWER_DBUS_NAME,
    UPOWER_DBUS_PATH,
    DesktopInhibitorInspector,
    FreezerController,
    GioSystemdBackend,
    LinuxActivityInspector,
    LinuxFuseMountInspector,
    LinuxIpcSocketInspector,
    LinuxPowerInspector,
    LinuxResourceInspector,
    LinuxTrayInspector,
    PipeWireAudioInspector,
    StateStore,
    default_config_path,
    default_kwinrc_path,
    default_state_path,
    load_config,
    load_kwin_extra_allowlist,
)
from freezer_doctor import find_frozen_systemd_app_units

LOGGER = logging.getLogger("freezerctl")

INTROSPECTION_XML = f"""
<node>
  <interface name="{DBUS_IFACE}">
    <method name="OnFocusChanged">
      <arg type="i" name="pid" direction="in"/>
      <arg type="s" name="resource_class" direction="in"/>
      <arg type="b" name="is_fullscreen" direction="in"/>
    </method>
    <method name="OnWindowTracked">
      <arg type="i" name="pid" direction="in"/>
      <arg type="s" name="resource_class" direction="in"/>
      <arg type="s" name="window_id" direction="in"/>
    </method>
    <method name="OnWindowClosed">
      <arg type="i" name="pid" direction="in"/>
      <arg type="s" name="window_id" direction="in"/>
    </method>
    <method name="OnWindowUnresponsive">
      <arg type="i" name="pid" direction="in"/>
      <arg type="s" name="resource_class" direction="in"/>
    </method>
    <method name="OnWindowWake">
      <arg type="i" name="pid" direction="in"/>
      <arg type="s" name="reason" direction="in"/>
      <arg type="s" name="resource_class" direction="in"/>
    </method>
    <method name="Ping">
      <arg type="s" name="instance_id" direction="out"/>
    </method>
    <method name="OnVisibleWindowsChanged">
      <arg type="s" name="pids_json" direction="in"/>
    </method>
    <method name="OnMonitorStateChanged">
      <arg type="s" name="other_monitor_full_pids_json" direction="in"/>
      <arg type="s" name="fullscreen_classes_json" direction="in"/>
    </method>
    <method name="SetExtraAllowlist">
      <arg type="s" name="csv_list" direction="in"/>
    </method>
    <method name="GetStatus">
      <arg type="s" name="status_json" direction="out"/>
    </method>
    <method name="ResetMonitorStats">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="FreezeNow">
      <arg type="s" name="result_json" direction="out"/>
    </method>
    <method name="ThawUnit">
      <arg type="s" name="unit_name" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ThawAll">
      <arg type="as" name="thawed_units" direction="out"/>
    </method>
    <method name="TogglePaused">
      <arg type="b" name="is_paused" direction="out"/>
    </method>
    <method name="ReloadConfig">
      <arg type="b" name="ok" direction="out"/>
    </method>
  </interface>
</node>
"""


class GLibTimerScheduler:
    """One-shot timer scheduler backed by GLib.timeout_add_seconds."""

    def schedule(self, delay_seconds: int, callback: Callable[[], None]) -> int:
        def _wrapper() -> bool:
            try:
                callback()
            except Exception:
                LOGGER.exception("Unhandled error in scheduled freeze callback")
            return False  # GLib.SOURCE_REMOVE (one-shot)

        if delay_seconds <= 0:
            return int(GLib.idle_add(_wrapper))
        return int(GLib.timeout_add_seconds(delay_seconds, _wrapper))

    def cancel(self, handle: int) -> None:
        try:
            GLib.source_remove(handle)
        except Exception:
            pass


class FreezerCTLDaemon:
    def __init__(self, config_path: Path, state_path: Path, kwinrc_path: Path) -> None:
        self.config_path = config_path
        self.state_path = state_path
        self.kwinrc_path = kwinrc_path
        self.loop = GLib.MainLoop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.bus.set_exit_on_close(False)
        self.bus.connect("closed", self._on_session_bus_closed)
        try:
            self.system_bus: Gio.DBusConnection | None = Gio.bus_get_sync(
                Gio.BusType.SYSTEM, None
            )
            self.system_bus.set_exit_on_close(False)
        except Exception:
            self.system_bus = None

        self.config = load_config(config_path)
        self.backend = GioSystemdBackend(self.bus)
        self.audio = PipeWireAudioInspector(non_blocking=True)
        self.activity = LinuxActivityInspector(self.backend)
        self.inhibitors = DesktopInhibitorInspector(
            session_bus=self.bus, system_bus=self.system_bus, non_blocking=True
        )
        self.power = LinuxPowerInspector(system_bus=self.system_bus)
        self.resources = LinuxResourceInspector(self.backend)
        self.tray = LinuxTrayInspector(session_bus=self.bus, non_blocking=True)
        self.ipc_sockets = LinuxIpcSocketInspector(self.backend)
        self.fuse_mounts = LinuxFuseMountInspector(self.backend)
        self.state_store = StateStore(state_path)
        self.scheduler = GLibTimerScheduler()
        self.controller = FreezerController(
            config=self.config,
            backend=self.backend,
            audio_inspector=self.audio,
            state_store=self.state_store,
            scheduler=self.scheduler,
            extra_allowlist=load_kwin_extra_allowlist(kwinrc_path),
            activity_inspector=self.activity,
            inhibitor_inspector=self.inhibitors,
            power_inspector=self.power,
            resource_inspector=self.resources,
            tray_inspector=self.tray,
            ipc_inspector=self.ipc_sockets,
            fuse_inspector=self.fuse_mounts,
            on_state_change=self._sync_periodic_timers,
        )
        self._reg_id: int | None = None
        self._owner_id: int | None = None
        self._owns_bus_name: bool = False
        self._started_once: bool = False
        self._exit_code: int = 0
        self._enforce_kwin_sender: bool = True
        self._kwin_bus_owner: str | None = None
        self._kwin_owner_sub_id: int | None = None
        self._upower_sub_id: int | None = None
        self._tray_sub_ids: list[int] = []
        self._systemd_launch_sub_ids: list[int] = []
        self._systemd_subscribed: bool = False
        self._systemd_reloading: bool = False
        self._systemd_reloading_until: float = 0.0
        self._monitor_timer_id: int | None = None
        self._ipc_poll_timer_id: int | None = None
        self._wake_bus: Gio.DBusConnection | None = None
        self._wake_filter_id: int | None = None
        self._wake_closed_handler_id: int | None = None
        self._wake_monitor_active: bool = False
        self._wake_monitor_error: str = ""
        self._wake_monitor_reconnects: int = 0
        self._wake_reconnect_timer_id: int | None = None
        self._wake_backoff_seconds: int = 2
        self._shutting_down: bool = False
        self._wake_lock = threading.Lock()
        self._pending_wake_keys: set[tuple[str, str, str, str]] = set()
        self._priority_wake_keys: set[tuple[str, str, str, str]] = set()
        self._wake_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="freezer-wake"
        )
        self._init_instance_id()

    def _init_instance_id(self) -> None:
        self._instance_id = uuid.uuid4().hex

    def _on_session_bus_closed(self, *_args: Any) -> None:
        LOGGER.warning("Session D-Bus connection closed; shutting down gracefully")
        self.loop.quit()

    def _on_upower_properties_changed(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
        *_extra: Any,
    ) -> None:
        try:
            _iface, changed, _invalidated = parameters.unpack()
            if isinstance(changed, dict) and "OnBattery" in changed:
                self.controller.on_power_state_changed()
        except Exception:
            LOGGER.debug("Ignoring malformed UPower PropertiesChanged payload", exc_info=True)

    def _subscribe_power_events(self) -> None:
        if self.system_bus is None:
            return
        try:
            self._upower_sub_id = self.system_bus.signal_subscribe(
                UPOWER_DBUS_NAME,
                DBUS_PROPERTIES_IFACE,
                "PropertiesChanged",
                UPOWER_DBUS_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_upower_properties_changed,
            )
            LOGGER.debug("Subscribed to UPower AC/Battery change signals")
        except Exception as exc:
            LOGGER.debug("Could not subscribe to UPower signals: %s", exc)

    def _on_monitor_tick(self) -> bool:
        try:
            if self.controller.effective_config.monitor_stats:
                self.controller.sample_resources()
        except Exception:
            LOGGER.debug("Resource monitor sampling error", exc_info=True)
        return True  # keep periodic timer alive (fast no-op when monitor_stats=False)

    def _on_tray_signal(self, *_args: Any) -> None:
        self.tray.invalidate()

    def _subscribe_tray_events(self) -> None:
        for sig_name in ("StatusNotifierItemRegistered", "StatusNotifierItemUnregistered"):
            try:
                sub_id = self.bus.signal_subscribe(
                    STATUS_NOTIFIER_WATCHER_NAME,
                    STATUS_NOTIFIER_WATCHER_IFACE,
                    sig_name,
                    STATUS_NOTIFIER_WATCHER_PATH,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    self._on_tray_signal,
                )
                self._tray_sub_ids.append(int(sub_id))
            except Exception as exc:
                LOGGER.debug("Could not subscribe to %s: %s", sig_name, exc)

    def _sync_periodic_timers(self) -> None:
        """Arm/disarm periodic GLib timers so idle sessions have zero polling wakeups."""
        if not getattr(self, "_owns_bus_name", False) or getattr(self, "_shutting_down", False):
            return
        want_monitor = bool(self.controller.effective_config.monitor_stats)
        if want_monitor and self._monitor_timer_id is None:
            self._monitor_timer_id = int(GLib.timeout_add_seconds(2, self._on_monitor_tick))
        elif not want_monitor and self._monitor_timer_id is not None:
            try:
                GLib.source_remove(self._monitor_timer_id)
            except Exception:
                pass
            self._monitor_timer_id = None

        want_ipc = (not self.controller.paused) and bool(self.controller.frozen_units)
        if want_ipc and self._ipc_poll_timer_id is None:
            self._ipc_poll_timer_id = int(GLib.timeout_add(300, self._on_ipc_poll_tick))
        elif not want_ipc and self._ipc_poll_timer_id is not None:
            try:
                GLib.source_remove(self._ipc_poll_timer_id)
            except Exception:
                pass
            self._ipc_poll_timer_id = None

    def _on_ipc_poll_tick(self) -> bool:
        try:
            self.controller.poll_frozen_ipc()
        except Exception:
            LOGGER.debug("IPC socket wake poll error", exc_info=True)
        if self.controller.paused or not self.controller.frozen_units:
            self._ipc_poll_timer_id = None
            return False
        return True

    _DBUS_LAUNCH_IFACES: frozenset[str] = frozenset(
        {
            "org.freedesktop.Application",
            "org.kde.KDBusService",
            "org.freedesktop.FileManager1",
            "org.gtk.Application",
            "org.gtk.Actions",
            "org.kde.StatusNotifierItem",
            "org.freedesktop.StatusNotifierItem",
        }
    )
    _DBUS_DESKTOP_UI_IFACES: frozenset[str] = frozenset(
        {
            "com.canonical.dbusmenu",
        }
    )
    _DBUS_DESKTOP_UI_PATH_PREFIXES: tuple[str, ...] = (
        "/StatusNotifierItem",
        "/StatusNotifierMenu",
        "/org/kde/StatusNotifierItem",
        "/org/ayatana/NotificationItem",
        "/org/chromium/StatusNotifierItem",
        "/org/chromium/DbusMenu",
        "/com/canonical/dbusmenu",
        "/MenuBar",
        "/com/canonical/menu",
    )
    _DBUS_IPC_PATH_PREFIXES: tuple[str, ...] = (
        "/org/mpris/MediaPlayer2",
    )
    _DBUS_LAUNCH_MEMBERS: frozenset[str] = frozenset(
        {
            "Activate",
            "ActivateAction",
            "Open",
            "OpenURL",
            "CommandLine",
            "ShowFolders",
            "ShowItems",
            "ShowItemProperties",
            "ContextMenu",
            "SecondaryActivate",
        }
    )
    _IGNORED_LAUNCH_UNIT_PREFIXES: tuple[str, ...] = (
        "freezerctl",
        "dbus",
        "systemd-",
        "gvfs-",
        "pipewire",
        "wireplumber",
        "xdg-",
        "at-spi",
        "plasma-",
    )

    def _on_systemd_reloading(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
        *_extra: Any,
    ) -> None:
        try:
            active = bool(parameters.unpack()[0])
            self._systemd_reloading = active
            if not active:
                # Brief grace window after daemon-reload finishes for trailing UnitNew replays
                self._systemd_reloading_until = time.monotonic() + 2.0
        except Exception:
            LOGGER.debug("Error handling systemd Reloading signal", exc_info=True)

    def _get_systemd_job_type(self, job_path: str) -> str | None:
        bus = getattr(self, "bus", None)
        if bus is None or not job_path:
            return None
        try:
            res = bus.call_sync(
                "org.freedesktop.systemd1",
                job_path,
                DBUS_PROPERTIES_IFACE,
                "Get",
                GLib.Variant("(ss)", ("org.freedesktop.systemd1.Job", "JobType")),
                None,
                Gio.DBusCallFlags.NONE,
                300,
                None,
            )
            raw = res.unpack()[0]
            if hasattr(raw, "unpack"):
                raw = raw.unpack()
            return str(raw).strip().lower()
        except Exception:
            return None

    def _on_systemd_unit_or_job_new(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        signal_name: str,
        parameters: GLib.Variant,
        *_extra: Any,
    ) -> None:
        try:
            if self.controller.paused:
                return
            if not (self.controller.frozen_units or self.controller.dry_run_frozen_units):
                return
            if getattr(self, "_systemd_reloading", False) or (
                time.monotonic() < getattr(self, "_systemd_reloading_until", 0.0)
            ):
                return
            unpacked = parameters.unpack()
            if signal_name == "UnitNew" and len(unpacked) >= 1:
                unit_name = str(unpacked[0])
                # Ignore daemon-reload UnitNew replays for already-frozen units
                if (
                    unit_name in self.controller.frozen_units
                    or unit_name in self.controller.dry_run_frozen_units
                ):
                    return
            elif signal_name == "JobNew" and len(unpacked) >= 3:
                job_path = str(unpacked[1])
                unit_name = str(unpacked[2])
            else:
                return
            low = unit_name.strip().lower()
            if not (low.endswith(".scope") or low.endswith(".service")):
                return
            if low.startswith(self._IGNORED_LAUNCH_UNIT_PREFIXES):
                return
            if signal_name == "JobNew":
                job_type = self._get_systemd_job_type(job_path)
                if job_type is not None and job_type not in ("start", "restart", "reload-or-start"):
                    return
            self.controller.on_app_launch_detected(unit_name)
        except Exception:
            LOGGER.debug("Error handling systemd %s signal", signal_name, exc_info=True)

    def _subscribe_systemd_launch_events(self) -> None:
        """Subscribe to systemd user UnitNew/JobNew/Reloading so launching an app thaws frozen instances."""
        try:
            self.bus.call_sync(
                "org.freedesktop.systemd1",
                "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager",
                "Subscribe",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            self._systemd_subscribed = True
        except Exception as exc:
            LOGGER.warning("Could not call systemd Manager.Subscribe(): %s", exc)
            return

        try:
            reload_sub = self.bus.signal_subscribe(
                "org.freedesktop.systemd1",
                "org.freedesktop.systemd1.Manager",
                "Reloading",
                "/org/freedesktop/systemd1",
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_systemd_reloading,
            )
            self._systemd_launch_sub_ids.append(int(reload_sub))
        except Exception as exc:
            LOGGER.warning("Could not subscribe to systemd Reloading: %s", exc)

        for sig_name in ("UnitNew", "JobNew"):
            try:
                sub_id = self.bus.signal_subscribe(
                    "org.freedesktop.systemd1",
                    "org.freedesktop.systemd1.Manager",
                    sig_name,
                    "/org/freedesktop/systemd1",
                    None,
                    Gio.DBusSignalFlags.NONE,
                    self._on_systemd_unit_or_job_new,
                )
                self._systemd_launch_sub_ids.append(int(sub_id))
            except Exception as exc:
                LOGGER.warning("Could not subscribe to systemd %s: %s", sig_name, exc)

    @classmethod
    def _is_desktop_ui_dbus_call(cls, iface: str, path: str) -> bool:
        if iface in cls._DBUS_DESKTOP_UI_IFACES:
            return True
        if iface in ("org.freedesktop.DBus.Properties", "org.freedesktop.DBus.Introspectable"):
            return any(
                path == prefix or path.startswith(prefix + "/")
                for prefix in cls._DBUS_DESKTOP_UI_PATH_PREFIXES
            )
        return False

    @classmethod
    def _is_ipc_property_dbus_call(cls, iface: str, path: str) -> bool:
        if iface in ("org.freedesktop.DBus.Properties", "org.freedesktop.DBus.Introspectable"):
            return any(
                path == prefix or path.startswith(prefix + "/")
                for prefix in cls._DBUS_IPC_PATH_PREFIXES
            )
        return False

    @classmethod
    def _is_launch_activation_dbus_call(cls, iface: str, member: str) -> bool:
        if iface in cls._DBUS_LAUNCH_IFACES or iface.startswith("org.mozilla."):
            return True
        if member in cls._DBUS_LAUNCH_MEMBERS and not iface.startswith("org.freedesktop.DBus"):
            return True
        return False

    @classmethod
    def _build_wake_monitor_rules(cls) -> list[str]:
        return [
            # Always-on app launch / tray / menu / desktop UI interfaces (KDE, GTK, XDG, Chromium, Mozilla)
            "type='method_call',interface='org.kde.StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.StatusNotifierItem'",
            "type='method_call',interface='com.canonical.dbusmenu'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/StatusNotifierMenu'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/org/kde/StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/org/ayatana/NotificationItem'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/org/chromium/StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/org/chromium/DbusMenu'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/com/canonical/dbusmenu'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/MenuBar'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/com/canonical/menu'",
            "type='method_call',interface='org.freedesktop.DBus.Properties',path_namespace='/org/mpris/MediaPlayer2'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/StatusNotifierMenu'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/org/kde/StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/org/ayatana/NotificationItem'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/org/chromium/StatusNotifierItem'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/org/chromium/DbusMenu'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/com/canonical/dbusmenu'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/MenuBar'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/com/canonical/menu'",
            "type='method_call',interface='org.freedesktop.DBus.Introspectable',path_namespace='/org/mpris/MediaPlayer2'",
            "type='method_call',interface='org.freedesktop.Application'",
            "type='method_call',interface='org.kde.KDBusService'",
            "type='method_call',interface='org.freedesktop.FileManager1'",
            "type='method_call',interface='org.gtk.Application'",
            "type='method_call',interface='org.gtk.Actions'",
            # Catch custom single-instance & tray click calls
            "type='method_call',member='OpenURL'",
            "type='method_call',member='CommandLine'",
            "type='method_call',member='Activate'",
            "type='method_call',member='ActivateAction'",
            "type='method_call',member='Open'",
            "type='method_call',member='ContextMenu'",
            "type='method_call',member='SecondaryActivate'",
            # Background IPC services (respects ipc_guard_mode == 'wake')
            "type='method_call',interface='org.freedesktop.Secret.Service'",
            "type='method_call',interface='org.freedesktop.Secret.Collection'",
            "type='method_call',interface='org.freedesktop.Secret.Item'",
            "type='method_call',interface='org.mpris.MediaPlayer2'",
            "type='method_call',interface='org.mpris.MediaPlayer2.Player'",
        ]

    def _wake_monitor_status(self) -> dict[str, Any]:
        return {
            "active": bool(getattr(self, "_wake_monitor_active", False)),
            "error": str(getattr(self, "_wake_monitor_error", "")),
            "reconnects": int(getattr(self, "_wake_monitor_reconnects", 0)),
        }

    def _apply_dbus_wake_on_main(
        self, unit: str, iface: str, member: str, path: str = ""
    ) -> bool:
        try:
            if self.controller.paused:
                return False
            is_launch = self._is_launch_activation_dbus_call(iface, member)
            is_desktop_ui = self._is_desktop_ui_dbus_call(iface, path)
            if (
                not is_launch
                and not is_desktop_ui
                and self.controller.effective_config.ipc_guard_mode != "wake"
            ):
                return False
            short_iface = iface.rsplit(".", 1)[-1] if iface else "DBus"
            if is_desktop_ui and not is_launch:
                reason = f"desktop:{short_iface}.{member}"
                wake_as_launch = False
            elif is_launch:
                reason = f"dbus:{short_iface}.{member}"
                wake_as_launch = True
            else:
                reason = f"{short_iface}.{member}"
                wake_as_launch = False
            self.controller.on_tray_or_dbus_wake(
                unit,
                reason,
                is_launch=wake_as_launch,
            )
        except Exception:
            LOGGER.debug("D-Bus wake dispatch failed for unit=%s", unit, exc_info=True)
        return False  # GLib.SOURCE_REMOVE

    def _resolve_dbus_wake_worker(
        self,
        dest: str,
        iface: str,
        member: str,
        path: str = "",
        is_priority: bool = False,
    ) -> None:
        key = (dest, iface, member, path)
        try:
            if self.controller.paused:
                return
            is_launch = self._is_launch_activation_dbus_call(iface, member)
            is_desktop_ui = self._is_desktop_ui_dbus_call(iface, path)
            if (
                not is_launch
                and not is_desktop_ui
                and self.controller.effective_config.ipc_guard_mode != "wake"
            ):
                return
            has_targets = bool(
                self.controller.frozen_units
                or self.controller.dry_run_frozen_units
                or self.controller._pending_timers
            )
            if not has_targets:
                return
            pid = 0
            pid_cache = getattr(self, "_dbus_pid_cache", None)
            if pid_cache is None:
                pid_cache = {}
                self._dbus_pid_cache = pid_cache
            if dest.startswith(":"):
                with self._wake_lock:
                    pid = pid_cache.get(dest, 0)
            if pid <= 0:
                pid_res = self.bus.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "GetConnectionUnixProcessID",
                    GLib.Variant("(s)", (dest,)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    500,
                    None,
                )
                pid = int(pid_res.unpack()[0])
                if pid > 0 and dest.startswith(":"):
                    with self._wake_lock:
                        if len(pid_cache) >= 256:
                            pid_cache.clear()
                        pid_cache[dest] = pid
            if pid <= 0:
                return
            unit = self.backend.get_unit_by_pid(pid)
            if unit:
                GLib.idle_add(self._apply_dbus_wake_on_main, unit, iface, member, path)
        except Exception:
            LOGGER.debug("D-Bus wake lookup failed for dest=%s", dest, exc_info=True)
        finally:
            with self._wake_lock:
                self._pending_wake_keys.discard(key)
                prio = getattr(self, "_priority_wake_keys", None)
                if prio is not None:
                    prio.discard(key)

    def _submit_dbus_wake_lookup(
        self,
        dest: str,
        iface: str,
        member: str,
        path: str = "",
        is_priority: bool = False,
    ) -> concurrent.futures.Future[None]:
        return self._wake_executor.submit(
            self._resolve_dbus_wake_worker, dest, iface, member, path, is_priority
        )

    def _handle_dbus_wake_call(
        self, dest: str, iface: str, member: str, path: str = ""
    ) -> bool:
        self._resolve_dbus_wake_worker(dest, iface, member, path, is_priority=False)
        return False  # GLib.SOURCE_REMOVE

    def _on_wake_dbus_message(
        self,
        _connection: Gio.DBusConnection,
        message: Gio.DBusMessage,
        incoming: bool,
    ) -> Gio.DBusMessage | None:
        # Allow the BecomeMonitor() setup handshake (outgoing call + incoming reply)
        # to pass through before the connection becomes a passive monitor.
        if not getattr(self, "_wake_monitor_active", False):
            if not incoming:
                return message
            if message.get_message_type() in (
                Gio.DBusMessageType.METHOD_RETURN,
                Gio.DBusMessageType.ERROR,
            ):
                return message
        if incoming and message.get_message_type() == Gio.DBusMessageType.METHOD_CALL:
            ctrl = getattr(self, "controller", None)
            if ctrl is not None and (
                ctrl.paused
                or not (ctrl.frozen_units or ctrl.dry_run_frozen_units or ctrl._pending_timers)
            ):
                return None
            dest = message.get_destination() or ""
            iface = message.get_interface() or ""
            member = message.get_member() or ""
            raw_path = message.get_path()
            path = raw_path if isinstance(raw_path, str) else ""
            if not dest or dest in ("org.freedesktop.DBus", DBUS_NAME):
                return None
            is_desktop_ui = self._is_desktop_ui_dbus_call(iface, path)
            is_ipc_prop = self._is_ipc_property_dbus_call(iface, path)
            if iface.startswith("org.freedesktop.DBus") and not is_desktop_ui and not is_ipc_prop:
                return None
            is_priority = is_desktop_ui or self._is_launch_activation_dbus_call(iface, member)
            key = (dest, iface, member, path)
            prio = getattr(self, "_priority_wake_keys", None)
            with self._wake_lock:
                if key in self._pending_wake_keys:
                    return None
                if len(self._pending_wake_keys) >= 64:
                    if is_priority and prio is not None:
                        evict = next((k for k in self._pending_wake_keys if k not in prio), None)
                        if evict is None:
                            return None
                        self._pending_wake_keys.discard(evict)
                    else:
                        return None
                self._pending_wake_keys.add(key)
                if is_priority and prio is not None:
                    prio.add(key)
            executor = getattr(self, "_wake_executor", None)
            if executor is not None:
                try:
                    self._submit_dbus_wake_lookup(dest, iface, member, path, is_priority)
                except Exception:
                    with self._wake_lock:
                        self._pending_wake_keys.discard(key)
                        if prio is not None:
                            prio.discard(key)
            else:
                GLib.idle_add(self._handle_dbus_wake_call, dest, iface, member, path)
        return None  # Drop on monitor connection (never reply)

    def _schedule_wake_reconnect(self) -> None:
        if getattr(self, "_shutting_down", False):
            return
        if getattr(self, "_wake_reconnect_timer_id", None) is not None:
            return
        delay = max(2, min(60, int(getattr(self, "_wake_backoff_seconds", 2))))
        self._wake_backoff_seconds = min(60, delay * 2)

        def _retry() -> bool:
            self._wake_reconnect_timer_id = None
            if not getattr(self, "_shutting_down", False):
                self._wake_monitor_reconnects = int(getattr(self, "_wake_monitor_reconnects", 0)) + 1
                self._start_dbus_wake_monitor()
            return False

        self._wake_reconnect_timer_id = int(GLib.timeout_add_seconds(delay, _retry))

    def _on_wake_bus_closed(
        self, connection: Any, remote_peer_vanished: bool, error: Any
    ) -> None:
        # Ignore delayed "closed" signals from an older/replaced connection
        if self._wake_bus is None or connection is not self._wake_bus:
            return
        self._wake_bus = None
        self._wake_filter_id = None
        self._wake_closed_handler_id = None
        self._wake_monitor_active = False
        detail = str(error) if error else ("peer vanished" if remote_peer_vanished else "closed")
        self._wake_monitor_error = detail
        if getattr(self, "_shutting_down", False):
            return
        LOGGER.warning(
            "Passive D-Bus BecomeMonitor wake monitor disconnected (%s); scheduling reconnect",
            detail,
        )
        self._schedule_wake_reconnect()

    def _start_dbus_wake_monitor(self) -> None:
        conn: Any = None
        filter_id: int | None = None
        closed_hid: int | None = None
        self._wake_monitor_active = False
        try:
            addr = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
            conn = Gio.DBusConnection.new_for_address_sync(
                addr,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None,
                None,
            )
            conn.set_exit_on_close(False)
            # CRITICAL: register filter and closed handler BEFORE BecomeMonitor()
            # so incoming monitored messages are immediately dropped and never replied to,
            # while _on_wake_dbus_message passes through the Becoming handshake.
            filter_id = int(conn.add_filter(self._on_wake_dbus_message))
            closed_hid = int(conn.connect("closed", self._on_wake_bus_closed))
            rules = self._build_wake_monitor_rules()
            conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus.Monitoring",
                "BecomeMonitor",
                GLib.Variant("(asu)", (rules, 0)),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            self._wake_filter_id = filter_id
            self._wake_closed_handler_id = closed_hid
            self._wake_bus = conn
            self._wake_monitor_active = True
            self._wake_monitor_error = ""
            self._wake_backoff_seconds = 2
            LOGGER.info("Started passive D-Bus launch & wake-on-call monitor (%d rules)", len(rules))
        except Exception as exc:
            self._wake_monitor_active = False
            self._wake_monitor_error = str(exc)
            self._wake_bus = None
            self._wake_filter_id = None
            self._wake_closed_handler_id = None
            if conn is not None:
                try:
                    if closed_hid is not None and hasattr(conn, "disconnect"):
                        conn.disconnect(closed_hid)
                    if filter_id is not None:
                        conn.remove_filter(filter_id)
                    conn.close_sync(None)
                except Exception:
                    pass
            LOGGER.warning("Passive D-Bus BecomeMonitor wake monitor unavailable: %s", exc)
            self._schedule_wake_reconnect()

    _KWIN_ONLY_METHODS: frozenset[str] = frozenset(
        {
            "OnFocusChanged",
            "OnWindowTracked",
            "OnWindowClosed",
            "OnWindowUnresponsive",
            "OnWindowWake",
            "OnVisibleWindowsChanged",
            "OnMonitorStateChanged",
            "SetExtraAllowlist",
        }
    )
    _MAX_JSON_PAYLOAD_BYTES: int = 65536
    _MAX_JSON_ITEMS: int = 512

    def _refresh_kwin_bus_owner(self) -> str | None:
        bus = getattr(self, "bus", None)
        if bus is None:
            return getattr(self, "_kwin_bus_owner", None)
        try:
            res = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetNameOwner",
                GLib.Variant("(s)", ("org.kde.KWin",)),
                None,
                Gio.DBusCallFlags.NONE,
                500,
                None,
            )
            owner = str(res.unpack()[0]).strip()
            self._kwin_bus_owner = owner or None
        except Exception:
            self._kwin_bus_owner = None
        return self._kwin_bus_owner

    def _on_kwin_owner_changed(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        _signal_name: str,
        parameters: GLib.Variant,
        *_extra: Any,
    ) -> None:
        try:
            name, _old_owner, new_owner = parameters.unpack()
            if str(name) == "org.kde.KWin":
                self._kwin_bus_owner = str(new_owner).strip() or None
        except Exception:
            LOGGER.debug("Ignoring malformed NameOwnerChanged payload", exc_info=True)

    def _subscribe_kwin_owner(self) -> None:
        bus = getattr(self, "bus", None)
        if bus is not None:
            try:
                self._kwin_owner_sub_id = int(
                    bus.signal_subscribe(
                        "org.freedesktop.DBus",
                        "org.freedesktop.DBus",
                        "NameOwnerChanged",
                        "/org/freedesktop/DBus",
                        "org.kde.KWin",
                        Gio.DBusSignalFlags.NONE,
                        self._on_kwin_owner_changed,
                    )
                )
            except Exception as exc:
                LOGGER.debug("Could not subscribe to KWin NameOwnerChanged: %s", exc)
        self._refresh_kwin_bus_owner()

    def _is_authorized_kwin_sender(self, sender: str) -> bool:
        if not getattr(self, "_enforce_kwin_sender", False):
            return True
        if not sender:
            return False
        owner = getattr(self, "_kwin_bus_owner", None)
        if owner and sender == owner:
            return True
        now = time.monotonic()
        last_ref = float(getattr(self, "_kwin_owner_refresh_ts", 0.0))
        if not owner or (now - last_ref) >= 1.0:
            self._kwin_owner_refresh_ts = now
            owner = self._refresh_kwin_bus_owner()
        return bool(owner and sender == owner)

    @staticmethod
    def _parse_json_window_items(raw_items: list[Any]) -> list[int | dict[str, Any]]:
        parsed: list[int | dict[str, Any]] = []
        for item in raw_items:
            if isinstance(item, dict):
                raw_pid = item.get("pid", 0)
                pid = (
                    int(raw_pid)
                    if isinstance(raw_pid, (int, float)) and not isinstance(raw_pid, bool)
                    else 0
                )
                cls = str(item.get("class") or item.get("resource_class") or "").strip()
                if pid > 0 or cls:
                    parsed.append({"pid": pid, "class": cls})
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                parsed.append(int(item))
        return parsed

    def _on_method_call(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        try:
            if method_name in self._KWIN_ONLY_METHODS and not self._is_authorized_kwin_sender(_sender):
                LOGGER.warning(
                    "Rejected unauthorized D-Bus call %s from sender=%r",
                    method_name,
                    _sender,
                )
                invocation.return_dbus_error(
                    f"{DBUS_IFACE}.AccessDenied",
                    f"Method {method_name} is restricted to org.kde.KWin",
                )
                return
            if method_name == "OnFocusChanged":
                pid, resource_class, is_fullscreen = parameters.unpack()
                self.controller.on_focus_changed(int(pid), str(resource_class), bool(is_fullscreen))
                invocation.return_value(None)
            elif method_name == "OnWindowTracked":
                args = parameters.unpack()
                pid = int(args[0])
                resource_class = str(args[1]) if len(args) > 1 else ""
                window_id = str(args[2]) if len(args) > 2 else ""
                if window_id:
                    self.controller.on_window_tracked(pid, resource_class, window_id=window_id)
                else:
                    self.controller.on_window_tracked(pid, resource_class)
                invocation.return_value(None)
            elif method_name == "OnWindowClosed":
                args = parameters.unpack()
                pid = int(args[0])
                window_id = str(args[1]) if len(args) > 1 else ""
                if window_id:
                    self.controller.on_window_closed(pid, window_id=window_id)
                else:
                    self.controller.on_window_closed(pid)
                invocation.return_value(None)
            elif method_name == "OnWindowUnresponsive":
                args = parameters.unpack()
                pid = int(args[0])
                resource_class = str(args[1]) if len(args) > 1 else ""
                self.controller.on_window_unresponsive(pid, resource_class=resource_class)
                invocation.return_value(None)
            elif method_name == "OnWindowWake":
                args = parameters.unpack()
                pid = int(args[0])
                reason = str(args[1]) if len(args) > 1 else "unminimized"
                resource_class = str(args[2]) if len(args) > 2 else ""
                self.controller.on_window_wake(pid, reason, resource_class=resource_class)
                invocation.return_value(None)
            elif method_name == "Ping":
                inst_id = getattr(self, "_instance_id", "") or ""
                invocation.return_value(GLib.Variant("(s)", (inst_id,)))
            elif method_name == "OnVisibleWindowsChanged":
                (pids_json,) = parameters.unpack()
                raw_str = str(pids_json)
                if len(raw_str) > self._MAX_JSON_PAYLOAD_BYTES:
                    raise ValueError("OnVisibleWindowsChanged payload exceeds size limit")
                raw_items = json.loads(raw_str)
                if not isinstance(raw_items, list):
                    raise ValueError("pids_json must be a JSON array")
                if len(raw_items) > self._MAX_JSON_ITEMS:
                    raise ValueError("OnVisibleWindowsChanged payload exceeds item limit")
                self.controller.on_visible_windows_changed(
                    self._parse_json_window_items(raw_items)
                )
                invocation.return_value(None)
            elif method_name == "OnMonitorStateChanged":
                other_pids_json, fs_classes_json = parameters.unpack()
                raw_other_str = str(other_pids_json)
                raw_fs_str = str(fs_classes_json)
                if (
                    len(raw_other_str) > self._MAX_JSON_PAYLOAD_BYTES
                    or len(raw_fs_str) > self._MAX_JSON_PAYLOAD_BYTES
                ):
                    raise ValueError("OnMonitorStateChanged payload exceeds size limit")
                raw_other = json.loads(raw_other_str)
                raw_fs_classes = json.loads(raw_fs_str)
                if not isinstance(raw_other, list) or not isinstance(raw_fs_classes, list):
                    raise ValueError("OnMonitorStateChanged arguments must be JSON arrays")
                if len(raw_other) > self._MAX_JSON_ITEMS or len(raw_fs_classes) > self._MAX_JSON_ITEMS:
                    raise ValueError("OnMonitorStateChanged payload exceeds item limit")
                self.controller.on_monitor_state_changed(
                    self._parse_json_window_items(raw_other),
                    [str(c) for c in raw_fs_classes if isinstance(c, str)],
                )
                invocation.return_value(None)
            elif method_name == "SetExtraAllowlist":
                (csv_list,) = parameters.unpack()
                self.controller.set_extra_allowlist(str(csv_list))
                invocation.return_value(None)
            elif method_name == "GetStatus":
                status = self.controller.get_status()
                status["wake_monitor"] = self._wake_monitor_status()
                payload = json.dumps(status)
                invocation.return_value(GLib.Variant("(s)", (payload,)))
            elif method_name == "ResetMonitorStats":
                ok = self.controller.reset_monitor_stats()
                invocation.return_value(GLib.Variant("(b)", (bool(ok),)))
            elif method_name == "FreezeNow":
                payload = json.dumps(self.controller.freeze_now())
                invocation.return_value(GLib.Variant("(s)", (payload,)))
            elif method_name == "ThawUnit":
                (unit_name,) = parameters.unpack()
                ok = self.controller.thaw_unit_by_name(str(unit_name), reason="dbus_thaw_unit")
                invocation.return_value(GLib.Variant("(b)", (bool(ok),)))
            elif method_name == "ThawAll":
                thawed = self.controller.thaw_all("dbus_thaw_all")
                invocation.return_value(GLib.Variant("(as)", (thawed,)))
            elif method_name == "TogglePaused":
                paused = self.controller.toggle_paused()
                invocation.return_value(GLib.Variant("(b)", (paused,)))
            elif method_name == "ReloadConfig":
                new_cfg = load_config(self.config_path)
                extra = load_kwin_extra_allowlist(self.kwinrc_path)
                self.controller.reload_config(new_cfg, extra_allowlist=extra)
                self.config = new_cfg
                invocation.return_value(GLib.Variant("(b)", (True,)))
            else:
                invocation.return_dbus_error(
                    f"{DBUS_IFACE}.UnknownMethod",
                    f"Unknown method: {method_name}",
                )
        except Exception as exc:
            LOGGER.exception("Error handling D-Bus method %s", method_name)
            invocation.return_dbus_error(f"{DBUS_IFACE}.Error", str(exc))

    def _register_dbus_object(self) -> None:
        node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        self._reg_id = self.bus.register_object(
            DBUS_PATH,
            node_info.interfaces[0],
            self._on_method_call,
            None,
            None,
        )
        LOGGER.info("Registered D-Bus object %s on %s", DBUS_PATH, DBUS_NAME)

    def _on_name_acquired(self, _connection: Gio.DBusConnection, name: str) -> None:
        self._owns_bus_name = True
        if not getattr(self, "_started_once", False):
            self._started_once = True
            # Thaw any units left over from a previous unexpected crash ONLY after
            # exclusively acquiring our session D-Bus name so a duplicate daemon
            # never disrupts an already-running instance.
            try:
                live_frozen = find_frozen_systemd_app_units(self.backend)
                if live_frozen:
                    self.controller.frozen_units.update(live_frozen)
            except Exception:
                LOGGER.debug("Startup live systemd sweep failed", exc_info=True)

            if self.controller.frozen_units:
                LOGGER.warning(
                    "Found %d frozen unit(s) on startup; thawing as failsafe",
                    len(self.controller.frozen_units),
                )
                self.controller.thaw_all("startup_recovery")

            self._subscribe_kwin_owner()
            self._subscribe_power_events()
            self._subscribe_tray_events()
            self._subscribe_systemd_launch_events()
            self._start_dbus_wake_monitor()
            # Pre-warm non-blocking guard caches asynchronously on startup
            for insp in (
                getattr(self, "tray", None),
                getattr(self, "audio", None),
                getattr(self, "inhibitors", None),
            ):
                trig = getattr(insp, "trigger_refresh", None)
                if callable(trig):
                    try:
                        trig()
                    except Exception:
                        pass
            self._sync_periodic_timers()

        eff = self.controller.effective_config
        LOGGER.info(
            "Acquired session D-Bus name %s (profile=%s, power=%s, mode=%s, debounce=%ds, dry_run=%s, monitor=%s, extra_allowlist=%s)",
            name,
            self.controller.active_profile_name,
            self.controller.power_state.source,
            eff.trigger_mode,
            eff.debounce_seconds,
            eff.dry_run,
            eff.monitor_stats,
            list(self.controller.extra_allowlist),
        )

    def _on_name_lost(self, _connection: Gio.DBusConnection | None, name: str) -> None:
        LOGGER.error("Lost or could not acquire D-Bus name %s; exiting", name)
        if not getattr(self, "_shutting_down", False):
            self._exit_code = 1
        self.loop.quit()

    def _handle_shutdown_signal(self, signum: int) -> bool:
        sig_name = signal.Signals(signum).name
        LOGGER.info("Received %s; thawing tracked units and shutting down", sig_name)
        self.loop.quit()
        return False

    def _failsafe_cleanup(self, reason: str) -> None:
        if self._monitor_timer_id is not None:
            try:
                GLib.source_remove(self._monitor_timer_id)
            except Exception:
                pass
            self._monitor_timer_id = None
        if self._ipc_poll_timer_id is not None:
            try:
                GLib.source_remove(self._ipc_poll_timer_id)
            except Exception:
                pass
            self._ipc_poll_timer_id = None
        kwin_sub = getattr(self, "_kwin_owner_sub_id", None)
        if kwin_sub is not None:
            try:
                self.bus.signal_unsubscribe(kwin_sub)
            except Exception:
                pass
            self._kwin_owner_sub_id = None
        for sub_id in self._tray_sub_ids:
            try:
                self.bus.signal_unsubscribe(sub_id)
            except Exception:
                pass
        self._tray_sub_ids.clear()
        for sub_id in self._systemd_launch_sub_ids:
            try:
                self.bus.signal_unsubscribe(sub_id)
            except Exception:
                pass
        self._systemd_launch_sub_ids.clear()
        if self._systemd_subscribed:
            try:
                self.bus.call_sync(
                    "org.freedesktop.systemd1",
                    "/org/freedesktop/systemd1",
                    "org.freedesktop.systemd1.Manager",
                    "Unsubscribe",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    500,
                    None,
                )
            except Exception:
                pass
            self._systemd_subscribed = False
        self._shutting_down = True
        if self._wake_reconnect_timer_id is not None:
            try:
                GLib.source_remove(self._wake_reconnect_timer_id)
            except Exception:
                pass
            self._wake_reconnect_timer_id = None
        if self._wake_bus is not None:
            try:
                closed_hid = getattr(self, "_wake_closed_handler_id", None)
                if closed_hid is not None and hasattr(self._wake_bus, "disconnect"):
                    self._wake_bus.disconnect(closed_hid)
                if self._wake_filter_id is not None:
                    self._wake_bus.remove_filter(self._wake_filter_id)
                self._wake_bus.close_sync(None)
            except Exception:
                pass
            self._wake_bus = None
            self._wake_filter_id = None
            self._wake_closed_handler_id = None
        self._wake_monitor_active = False
        try:
            self._wake_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        if self._upower_sub_id is not None and self.system_bus is not None:
            try:
                self.system_bus.signal_unsubscribe(self._upower_sub_id)
            except Exception:
                pass
            self._upower_sub_id = None
        if getattr(self, "_owns_bus_name", False):
            try:
                self.controller.thaw_all(reason)
            except Exception:
                LOGGER.exception("Error during failsafe thaw_all(%s)", reason)
        if self._reg_id is not None:
            try:
                self.bus.unregister_object(self._reg_id)
            except Exception:
                pass
            self._reg_id = None
        if self._owner_id is not None:
            try:
                Gio.bus_unown_name(self._owner_id)
            except Exception:
                pass
            self._owner_id = None

    def run(self) -> int:
        # Register the D-Bus object before owning the bus name so callers never race.
        # Startup failsafe recovery and event subscriptions run inside _on_name_acquired
        # once this process exclusively owns org.local.FreezerCTL.
        self._register_dbus_object()
        self._owner_id = Gio.bus_own_name_on_connection(
            self.bus,
            DBUS_NAME,
            Gio.BusNameOwnerFlags.NONE,
            self._on_name_acquired,
            self._on_name_lost,
        )

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            _UNIX_SIGNAL_ADD(
                GLib.PRIORITY_HIGH, sig, self._handle_shutdown_signal, sig
            )

        exit_code = 0
        try:
            self.loop.run()
        except BaseException:
            LOGGER.exception("Unhandled exception in daemon main loop")
            exit_code = 1
        finally:
            self._failsafe_cleanup("daemon_exit")
        return exit_code or getattr(self, "_exit_code", 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FreezerCTL user session daemon")
    parser.add_argument(
        "--config",
        type=Path,
        default=default_config_path(),
        help="Path to config.toml (default: ~/.config/freezerctl/config.toml)",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=default_state_path(),
        help="Path to runtime state file (default: /run/user/$UID/freezerctl.state)",
    )
    parser.add_argument(
        "--kwinrc",
        type=Path,
        default=default_kwinrc_path(),
        help="Path to kwinrc for optional KWin Script ExtraAllowlist (default: ~/.config/kwinrc)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    daemon = FreezerCTLDaemon(
        config_path=args.config,
        state_path=args.state_file,
        kwinrc_path=args.kwinrc,
    )
    return daemon.run()


if __name__ == "__main__":
    raise SystemExit(main())
