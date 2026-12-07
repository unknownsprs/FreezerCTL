#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Automated tests for per-app timers, profiles (AC/Battery), btop monitor, and edge-case guards."""

from __future__ import annotations

import dataclasses
import os
import time
import socket
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from freezer_core import (  # noqa: E402
    Config,
    FreezerController,
    LinuxPowerInspector,
    PowerState,
    ProfileConfig,
    ResourceMonitor,
    StateStore,
    UnitResourceSample,
    is_ignored_unix_socket_path,
    load_config,
    query_unix_sockets_netlink,
    read_proc_net_sockets,
)
from freezer_monitor import (  # noqa: E402
    format_bytes,
    format_cycles,
    format_duration,
    render_braille_graph,
)
from freezer_tui import (  # noqa: E402
    _build_settings_items,
    _format_app_override_badge,
    _format_guards_summary,
    cycle_app_delay,
    cycle_ipc_guard_mode,
    discover_selectable_apps,
    format_ipc_guard_badge,
    save_allowlist_and_overrides_to_config,
    save_profile_override,
    set_config_key,
)
from test_freezer import (  # noqa: E402
    FakeAudioInspector,
    FakeScheduler,
    FakeSystemdBackend,
)


class FakePowerInspector:
    def __init__(self, state: PowerState) -> None:
        self.state = state

    def get_power_state(self) -> PowerState:
        return self.state


class FakeResourceInspector:
    def __init__(self, cpu_hz: float = 3_000_000_000.0) -> None:
        self._cpu_hz = cpu_hz
        self.samples: dict[str, list[UnitResourceSample]] = {}

    def get_cpu_hz(self) -> float:
        return self._cpu_hz

    def queue(self, unit: str, items: list[UnitResourceSample]) -> None:
        self.samples[unit] = list(items)

    def sample_unit(self, unit_name: str) -> UnitResourceSample | None:
        q = self.samples.get(unit_name)
        if not q:
            return None
        if len(q) > 1:
            return q.pop(0)
        return q[0]


class TestPerAppTimers(unittest.TestCase):
    def test_cycle_app_delay_default_through_30_and_back(self) -> None:
        self.assertEqual(cycle_app_delay(None), 3)
        self.assertEqual(cycle_app_delay(3), 5)
        self.assertEqual(cycle_app_delay(5), 10)
        self.assertEqual(cycle_app_delay(10), 15)
        self.assertEqual(cycle_app_delay(15), 30)
        self.assertIsNone(cycle_app_delay(30))
        self.assertEqual(cycle_app_delay(7), 10)

        self.assertEqual(_format_app_override_badge("fullscreen", 15), "[fullscreen · 15s]")
        self.assertEqual(_format_app_override_badge("", 30), "[30s]")
        self.assertEqual(_format_app_override_badge("unfocused", None), "[unfocused]")
        self.assertEqual(_format_app_override_badge("", None), "")

    def test_per_app_delays_toml_roundtrip_and_staggered_freezing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                'trigger_mode = "unfocused"\n'
                "debounce_seconds = 10\n"
                'allowlist = ["discord", "zen", "firefox"]\n'
                "skip_if_playing_audio = false\n"
                "skip_if_busy = false\n"
                "skip_if_inhibited = false\n"
                "dry_run = false\n",
                encoding="utf-8",
            )
            save_allowlist_and_overrides_to_config(
                cfg_path,
                ["discord", "zen", "firefox"],
                {"discord": "unfocused"},
                {"zen": 3, "discord": 30, "not_selected": 5},
            )
            cfg = load_config(cfg_path)
            self.assertEqual(dict(cfg.app_delays), {"discord": 30, "zen": 3})
            self.assertEqual(cfg.get_app_delay("zen"), 3)
            self.assertEqual(cfg.get_app_delay("discord"), 30)
            self.assertEqual(cfg.get_app_delay("firefox"), 10)  # inherits global

            backend = FakeSystemdBackend()
            backend.register_app(101, "app-zen-101.scope")
            backend.register_app(102, "app-firefox-102.scope")
            backend.register_app(103, "app-discord-103.scope")
            backend.register_app(200, "app-kitty-200.scope")
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "zen")
            ctrl.on_window_tracked(102, "firefox")
            ctrl.on_window_tracked(103, "discord")
            ctrl.on_focus_changed(200, "kitty", False)

            scheduler.advance(3)
            self.assertEqual(ctrl.frozen_units, {"app-zen-101.scope"})

            scheduler.advance(7)  # t=10s -> firefox inherits global 10s
            self.assertEqual(ctrl.frozen_units, {"app-zen-101.scope", "app-firefox-102.scope"})

            scheduler.advance(19)  # t=29s -> discord still waiting for 30s
            self.assertNotIn("app-discord-103.scope", ctrl.frozen_units)

            scheduler.advance(1)  # t=30s -> discord freezes
            self.assertIn("app-discord-103.scope", ctrl.frozen_units)


class TestProfilesAndPowerSwitching(unittest.TestCase):
    def test_auto_power_profile_switching_ac_to_battery_and_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="fullscreen",
                debounce_seconds=10,
                allowlist=("zen",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
                auto_power_profiles=True,
                ac_profile="plugged_in",
                battery_profile="battery",
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-zen-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            scheduler = FakeScheduler()
            power = FakePowerInspector(PowerState(has_battery=True, on_battery=False, source="ac"))
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
                power_inspector=power,
            )
            self.assertEqual(ctrl.active_profile_name, "plugged_in")
            self.assertEqual(ctrl.effective_config.trigger_mode, "fullscreen")
            self.assertEqual(ctrl.effective_config.debounce_seconds, 10)

            ctrl.on_window_tracked(101, "zen")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(15)
            # On AC (plugged_in = fullscreen), zen does NOT freeze on desktop
            self.assertEqual(ctrl.frozen_units, set())

            # Unplug laptop -> auto-switches to 'battery' (unfocused, 3s)
            power.state = PowerState(has_battery=True, on_battery=True, source="battery")
            changed = ctrl.on_power_state_changed()
            self.assertTrue(changed)
            self.assertEqual(ctrl.active_profile_name, "battery")
            self.assertEqual(ctrl.effective_config.trigger_mode, "unfocused")
            scheduler.advance(3)
            self.assertEqual(ctrl.frozen_units, {"app-zen-101.scope"})

            # Plug back in -> switches to 'plugged_in' (fullscreen) -> thaws zen immediately!
            power.state = PowerState(has_battery=True, on_battery=False, source="ac")
            ctrl.on_power_state_changed()
            self.assertEqual(ctrl.active_profile_name, "plugged_in")
            self.assertEqual(ctrl.frozen_units, set())

    def test_save_profile_override_and_sysfs_power_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('trigger_mode = "fullscreen"\ndebounce_seconds = 5\n', encoding="utf-8")
            save_profile_override(cfg_path, "battery", "trigger_mode", "unfocused")
            save_profile_override(cfg_path, "battery", "debounce_seconds", 3)
            save_profile_override(cfg_path, "custom_work", "debounce_seconds", 15)
            set_config_key(cfg_path, "active_profile", "custom_work")

            cfg = load_config(cfg_path)
            eff, name = cfg.effective_for_power(on_battery=False)
            self.assertEqual(name, "custom_work")
            self.assertEqual(eff.debounce_seconds, 15)
            self.assertEqual(eff.trigger_mode, "fullscreen")

            # Test sysfs power fallback with fake power_supply directory
            ps_dir = Path(tmp) / "power_supply"
            (ps_dir / "BAT1").mkdir(parents=True)
            (ps_dir / "BAT1" / "type").write_text("Battery\n", encoding="utf-8")
            (ps_dir / "BAT1" / "status").write_text("Discharging\n", encoding="utf-8")
            (ps_dir / "ACAD").mkdir(parents=True)
            (ps_dir / "ACAD" / "type").write_text("Mains\n", encoding="utf-8")
            (ps_dir / "ACAD" / "online").write_text("0\n", encoding="utf-8")

            insp = LinuxPowerInspector(system_bus=None, power_supply_dir=ps_dir)
            st = insp._sysfs_power_state()
            self.assertTrue(st.has_battery)
            self.assertTrue(st.on_battery)
            self.assertEqual(st.source, "battery")


class TestBtopResourceMonitorAndSavings(unittest.TestCase):
    def test_resource_monitor_tracks_cpu_ram_reclaim_and_saved_cycles(self) -> None:
        inspector = FakeResourceInspector(cpu_hz=3_000_000_000.0)  # 3 GHz
        unit = "app-zen-101.scope"
        # First two samples active (10% CPU = 200_000 usec over 2s), 500 MiB RAM;
        # then frozen with 400 MiB RAM (100 MiB reclaimed!)
        inspector.queue(
            unit,
            [
                UnitResourceSample(timestamp=10.0, cpu_usec=1_000_000, mem_bytes=500 * 1024 * 1024, swap_bytes=0),
                UnitResourceSample(timestamp=12.0, cpu_usec=1_200_000, mem_bytes=500 * 1024 * 1024, swap_bytes=0),
                UnitResourceSample(timestamp=14.0, cpu_usec=1_200_000, mem_bytes=500 * 1024 * 1024, swap_bytes=0),
                UnitResourceSample(timestamp=24.0, cpu_usec=1_200_000, mem_bytes=400 * 1024 * 1024, swap_bytes=80 * 1024 * 1024),
            ],
        )
        mon = ResourceMonitor(inspector)
        mon.sample({unit: ("zen", "active")}, now=10.0)
        mon.sample({unit: ("zen", "active")}, now=12.0)

        # Freeze at t=14, sample at t=24 (10s frozen at ~10% baseline -> ~1.0s CPU saved -> ~3G cycles)
        mon.note_frozen(unit, resource_class="zen", now=14.0)
        mon.sample({unit: ("zen", "frozen")}, now=24.0)

        snap = mon.snapshot({unit: ("zen", "frozen")}, enabled=True, now=24.0)
        self.assertTrue(snap["enabled"])
        summary = snap["summary"]
        self.assertEqual(summary["frozen_count"], 1)
        self.assertEqual(summary["reclaimed_ram_bytes"], 100 * 1024 * 1024)
        self.assertEqual(summary["total_swap_bytes"], 80 * 1024 * 1024)
        self.assertAlmostEqual(summary["total_frozen_seconds"], 10.0, places=1)
        self.assertGreater(summary["est_saved_cpu_seconds"], 0.5)
        self.assertGreater(summary["est_saved_cycles"], 1_000_000_000)

        # Reset counters clears savings cleanly
        mon.reset_counters(now=24.0)
        snap2 = mon.snapshot({unit: ("zen", "frozen")}, enabled=True, now=24.0)
        self.assertEqual(snap2["summary"]["est_saved_cpu_seconds"], 0.0)
        self.assertEqual(snap2["history"]["active_cpu"], [])

    def test_braille_graph_and_btop_formatters(self) -> None:
        rows = render_braille_graph([0.0, 25.0, 50.0, 100.0], width=10, height=3, max_val=100.0, unicode_ok=True)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(len(r) == 10 for r in rows))
        # Rightmost column should have Braille dots set (not blank 0x2800)
        self.assertNotEqual(rows[0][-1], chr(0x2800))

        ascii_rows = render_braille_graph([10.0, 80.0], width=6, height=2, max_val=100.0, unicode_ok=False)
        self.assertEqual(len(ascii_rows), 2)
        self.assertTrue(all(len(r) == 6 for r in ascii_rows))

        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(2048), "2 KiB")
        self.assertEqual(format_bytes(50 * 1024 * 1024), "50.0 MiB")
        self.assertEqual(format_bytes(2 * 1024 * 1024 * 1024), "2.00 GiB")
        self.assertEqual(format_duration(42), "42s")
        self.assertEqual(format_duration(195), "3m 15s")
        self.assertEqual(format_duration(3720), "1h 02m")
        self.assertEqual(format_cycles(2_500_000_000), "2.5G cyc")
        self.assertEqual(format_cycles(1_500_000_000_000), "1.50T cyc")


class TestEdgeCaseProtections(unittest.TestCase):
    def test_kwin_unresponsive_thaws_immediately_with_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("discord",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(3)
            self.assertIn("app-discord-101.scope", ctrl.frozen_units)

            # KWin flags window unresponsive -> immediate thaw + postponed cooldown
            self.assertTrue(ctrl.on_window_unresponsive(101))
            self.assertNotIn("app-discord-101.scope", ctrl.frozen_units)
            res = ctrl.freeze_now()
            self.assertIn("app-discord-101.scope", res["postponed"])
            self.assertIn("KWin", res["postponed"]["app-discord-101.scope"])

    def test_tray_only_guard_and_optional_visible_side_by_side_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("discord", "zen"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=True,
                skip_visible_windows=True,
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")  # closed to tray!
            backend.register_app(102, "app-zen-102.scope")      # tiled side-by-side visible!
            backend.register_app(200, "app-kitty-200.scope")    # focused
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            # Only zen and kitty have open KWin windows; discord is running only in tray
            ctrl.on_window_tracked(102, "zen")
            ctrl.on_visible_windows_changed([102, 200])
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(3)

            self.assertEqual(ctrl.frozen_units, set())
            self.assertEqual(ctrl.postponed_units.get("app-discord-101.scope"), "closed to system tray")
            self.assertEqual(ctrl.postponed_units.get("app-zen-102.scope"), "visible on screen")

            # Hide/minimize zen -> no longer visible -> freezes cleanly!
            ctrl.on_visible_windows_changed([200])
            scheduler.advance(5)
            self.assertEqual(ctrl.frozen_units, {"app-zen-102.scope"})

            # Bring zen back side-by-side while kitty stays focused -> thaws immediately!
            ctrl.on_visible_windows_changed([102, 200])
            self.assertEqual(ctrl.frozen_units, set())

    def test_optional_visible_guard_off_never_triggers_warning_badge(self) -> None:
        txt, tone = _format_guards_summary(
            {
                "skip_if_playing_audio": True,
                "skip_if_busy": True,
                "skip_if_inhibited": True,
                "skip_tray_only_apps": True,
                "skip_visible_windows": False,
            },
            unicode_ok=True,
        )
        self.assertEqual((txt, tone), ("✓", "ok"))

        # Settings menu shows [OFF (opt)] for skip_visible_windows and includes Profiles + Monitor
        items = _build_settings_items(
            {
                "trigger_mode": "unfocused",
                "debounce_seconds": 5,
                "skip_visible_windows": False,
                "monitor_stats": False,
            },
            guards_expanded=True,
            unicode_ok=True,
        )
        by_id = {a[3]: a for a in items}
        self.assertIn("profiles", by_id)
        self.assertIn("toggle_monitor", by_id)
        self.assertIn("open_monitor", by_id)
        self.assertIn("toggle_tray", by_id)
        self.assertIn("toggle_visible", by_id)
        self.assertEqual(by_id["toggle_visible"][2], "OFF (opt)")

    def test_kwin_script_includes_unresponsive_visible_and_wake_hooks(self) -> None:
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("unresponsiveChanged", js)
        self.assertIn("OnWindowUnresponsive", js)
        self.assertIn("OnVisibleWindowsChanged", js)
        self.assertIn("OnWindowWake", js)
        self.assertIn("minimizedChanged", js)
        self.assertIn("demandsAttentionChanged", js)

    def test_tray_closed_vs_minimized_and_three_ipc_guard_modes(self) -> None:
        class FakeTrayInspector:
            def __init__(self, pids: set[int]) -> None:
                self.pids = set(pids)
            def get_tray_pids(self) -> set[int]:
                return set(self.pids)
            def is_available(self) -> bool:
                return True
            def invalidate(self) -> None:
                pass

        class FakeIpcInspector:
            def __init__(self) -> None:
                self.listening: dict[str, str] = {}
                self.pending: dict[str, str] = {}
            def unit_has_listening_service(self, unit_name: str) -> str | None:
                return self.listening.get(unit_name)
            def find_units_with_pending_ipc(self, units: set[str]) -> dict[str, str]:
                return {u: r for u, r in self.pending.items() if u in units}

        # 1) Smart Wake ("wake"): closed-to-tray is protected; minimized tray/service app freezes
        #    and automatically thaws when incoming IPC hits it!
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("keepassxc", "localsend", "syncthing"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=True,
                ipc_guard_mode="wake",
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-keepassxc-101.scope")   # minimized window + tray icon
            backend.register_app(102, "app-localsend-102.scope")   # closed to system tray (no window)
            backend.register_app(103, "app-syncthing-103.scope")   # minimized window + TCP server
            backend.register_app(200, "app-kitty-200.scope")       # focused
            tray = FakeTrayInspector({101, 102})
            ipc = FakeIpcInspector()
            ipc.listening["app-syncthing-103.scope"] = "listening TCP :22000"
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
                tray_inspector=tray,
                ipc_inspector=ipc,
            )
            ctrl.on_window_tracked(101, "keepassxc")
            ctrl.on_window_tracked(103, "syncthing")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(3)

            self.assertEqual(ctrl.frozen_units, {"app-keepassxc-101.scope", "app-syncthing-103.scope"})
            self.assertEqual(ctrl.postponed_units.get("app-localsend-102.scope"), "closed to system tray")

            ipc.pending["app-keepassxc-101.scope"] = "local IPC (kpxc_server)"
            ipc.pending["app-syncthing-103.scope"] = "incoming TCP :22000"
            woken = ctrl.poll_frozen_ipc()
            self.assertEqual(sorted(woken), ["app-keepassxc-101.scope", "app-syncthing-103.scope"])
            self.assertEqual(ctrl.frozen_units, set())

            res = ctrl.freeze_now()
            self.assertIn("app-keepassxc-101.scope", res["postponed"])
            self.assertEqual(res["postponed"]["app-keepassxc-101.scope"], "recent IPC/tray activity")

        # 2) Keep Awake ("keep_awake"): refuses to freeze tray OR listening service apps even when minimized!
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("keepassxc", "syncthing", "zen"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=True,
                ipc_guard_mode="keep_awake",
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-keepassxc-101.scope")
            backend.register_app(103, "app-syncthing-103.scope")
            backend.register_app(104, "app-zen-104.scope")
            backend.register_app(200, "app-kitty-200.scope")
            tray = FakeTrayInspector({101})
            ipc = FakeIpcInspector()
            ipc.listening["app-syncthing-103.scope"] = "listening TCP :22000"
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
                tray_inspector=tray,
                ipc_inspector=ipc,
            )
            ctrl.on_window_tracked(101, "keepassxc")
            ctrl.on_window_tracked(103, "syncthing")
            ctrl.on_window_tracked(104, "zen")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(3)

            self.assertEqual(ctrl.frozen_units, {"app-zen-104.scope"})
            self.assertEqual(ctrl.postponed_units.get("app-keepassxc-101.scope"), "tray app (keep awake)")
            self.assertIn("listening TCP :22000", ctrl.postponed_units.get("app-syncthing-103.scope", ""))

        # 3) Off ("off"): freezes minimized tray/service apps and does not poll IPC
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("keepassxc",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=True,
                ipc_guard_mode="off",
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-keepassxc-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            tray = FakeTrayInspector({101})
            ipc = FakeIpcInspector()
            ipc.pending["app-keepassxc-101.scope"] = "local IPC (kpxc_server)"
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
                tray_inspector=tray,
                ipc_inspector=ipc,
            )
            ctrl.on_window_tracked(101, "keepassxc")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(3)
            self.assertEqual(ctrl.frozen_units, {"app-keepassxc-101.scope"})
            self.assertEqual(ctrl.poll_frozen_ipc(), [])
            self.assertEqual(ctrl.frozen_units, {"app-keepassxc-101.scope"})

    def test_window_unminimize_wake_thaws_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("discord",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(3)
            self.assertEqual(ctrl.frozen_units, {"app-discord-101.scope"})

            self.assertTrue(ctrl.on_window_wake(101, "unminimized"))
            self.assertEqual(ctrl.frozen_units, set())

    def test_real_netlink_unix_and_proc_tcp_socket_recv_q_detection(self) -> None:
        self.assertTrue(is_ignored_unix_socket_path(""))
        self.assertTrue(is_ignored_unix_socket_path("/run/user/1000/wayland-0"))
        self.assertTrue(is_ignored_unix_socket_path("/run/user/1000/pipewire-0"))
        self.assertTrue(is_ignored_unix_socket_path("/home/u/.config/discord/SingletonSocket"))
        self.assertFalse(is_ignored_unix_socket_path("/run/user/1000/kpxc_server"))

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "kpxc_server")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            acc = None
            try:
                srv.bind(sock_path)
                srv.listen(4)
                srv_ino = os.fstat(srv.fileno()).st_ino
                cli.connect(sock_path)
                umap1 = query_unix_sockets_netlink()
                self.assertIn(srv_ino, umap1)
                self.assertEqual(umap1[srv_ino][0], 10)
                self.assertGreaterEqual(umap1[srv_ino][1], 1)

                acc, _ = srv.accept()
                acc_ino = os.fstat(acc.fileno()).st_ino
                cli.sendall(b"browser-ext-req")
                umap2 = query_unix_sockets_netlink()
                self.assertIn(acc_ino, umap2)
                self.assertEqual(umap2[acc_ino][1], 15)
                self.assertFalse(is_ignored_unix_socket_path(umap2[acc_ino][2]))
            finally:
                if acc is not None:
                    acc.close()
                cli.close()
                srv.close()

        tsrv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tacc = None
        try:
            tsrv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            tsrv.bind(("127.0.0.1", 0))
            port = tsrv.getsockname()[1]
            tsrv.listen(4)
            tsrv_ino = os.fstat(tsrv.fileno()).st_ino
            tcli.connect(("127.0.0.1", port))
            tcp_map, _ = read_proc_net_sockets()
            self.assertIn(tsrv_ino, tcp_map)
            self.assertEqual(tcp_map[tsrv_ino][0], 0x0A)
            self.assertGreaterEqual(tcp_map[tsrv_ino][2], 1)

            tacc, _ = tsrv.accept()
            tacc_ino = os.fstat(tacc.fileno()).st_ino
            tcli.sendall(b"syncthing")
            tcp_map2, _ = read_proc_net_sockets()
            self.assertIn(tacc_ino, tcp_map2)
            self.assertEqual(tcp_map2[tacc_ino][2], 9)
        finally:
            if tacc is not None:
                tacc.close()
            tcli.close()
            tsrv.close()

    def test_cycle_ipc_guard_mode_guards_summary_and_picker_tray_hints(self) -> None:
        self.assertEqual(cycle_ipc_guard_mode("wake"), "keep_awake")
        self.assertEqual(cycle_ipc_guard_mode("keep_awake"), "off")
        self.assertEqual(cycle_ipc_guard_mode("off"), "wake")
        self.assertEqual(format_ipc_guard_badge("wake"), "SMART WAKE")
        self.assertEqual(format_ipc_guard_badge("keep_awake"), "KEEP AWAKE")
        self.assertEqual(format_ipc_guard_badge("off"), "OFF")

        for mode in ("wake", "keep_awake"):
            txt, tone = _format_guards_summary(
                {
                    "skip_if_playing_audio": True,
                    "skip_if_busy": True,
                    "skip_if_inhibited": True,
                    "skip_tray_only_apps": True,
                    "ipc_guard_mode": mode,
                    "skip_visible_windows": False,
                },
                unicode_ok=True,
            )
            self.assertEqual((txt, tone), ("✓", "ok"))

        txt_off, tone_off = _format_guards_summary(
            {
                "skip_if_playing_audio": True,
                "skip_if_busy": True,
                "skip_if_inhibited": True,
                "skip_tray_only_apps": True,
                "ipc_guard_mode": "off",
                "skip_visible_windows": False,
            },
            unicode_ok=True,
        )
        self.assertEqual(tone_off, "warn")
        self.assertIn("IPC", txt_off)

        apps = discover_selectable_apps(
            ["keepassxc"],
            tracked_classes=["keepassxc"],
            desktop_dirs=[],
            tray_units=["app-org.keepassxc.KeePassXC@autostart.service"],
        )
        kpx = next(a for a in apps if a.resource_class == "keepassxc")
        self.assertTrue(kpx.has_tray)
        self.assertTrue(kpx.is_autostart)


    def test_kwin_script_includes_multimonitor_stacking_and_output_hooks(self) -> None:
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("stackingOrder", js)
        self.assertIn("stackingOrderChanged", js)
        self.assertIn("outputChanged", js)
        self.assertIn("OnMonitorStateChanged", js)
        self.assertIn("isWindowMaximizedOrFull", js)
        self.assertIn("subtractRect", js)

    def test_multimonitor_fullscreen_top_stays_awake_while_buried_and_floating_freeze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="fullscreen",
                debounce_seconds=3,
                allowlist=("discord", "firefox", "notes"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=True,
                keep_other_monitor_fullscreen=True,
                skip_visible_windows=False,
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")  # Monitor 2: fullscreen/maximized on top
            backend.register_app(102, "app-firefox-102.scope")  # Monitor 2: buried behind Discord
            backend.register_app(103, "app-notes-103.scope")    # Monitor 2: smaller floating window
            backend.register_app(200, "app-game-200.scope")     # Monitor 1: fullscreen game (not allowlisted)
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_window_tracked(102, "firefox")
            ctrl.on_window_tracked(103, "notes")
            ctrl.on_window_tracked(200, "steam_app_12345")

            # Monitor 1 focused (fullscreen game); Discord is top fullscreen on Monitor 2;
            # Firefox is buried behind Discord; Notes is a smaller floating window.
            ctrl.on_visible_windows_changed([200, 101, 103])
            ctrl.on_monitor_state_changed([101], ["steam_app_12345", "discord"])
            ctrl.on_focus_changed(200, "steam_app_12345", True)
            scheduler.advance(3)

            # Discord (top fullscreen on Monitor 2) stays awake; Firefox (buried) and Notes (floating) freeze!
            self.assertEqual(ctrl.frozen_units, {"app-firefox-102.scope", "app-notes-103.scope"})
            self.assertEqual(
                ctrl.postponed_units.get("app-discord-101.scope"),
                "fullscreen on other monitor",
            )

            # Click Discord on Monitor 2 while game stays fullscreen on Monitor 1:
            # Discord is focused (awake), Firefox (buried behind Discord) STAYS FROZEN!
            ctrl.on_monitor_state_changed([], ["steam_app_12345", "discord"])
            ctrl.on_focus_changed(101, "discord", True)
            scheduler.advance(1)
            self.assertIn("app-firefox-102.scope", ctrl.frozen_units)
            self.assertNotIn("app-discord-101.scope", ctrl.frozen_units)

            # Switch Monitor 2 from Discord -> Firefox (now Discord is buried behind Firefox):
            ctrl.on_visible_windows_changed([200, 102, 103])
            ctrl.on_monitor_state_changed([], ["steam_app_12345", "firefox"])
            ctrl.on_focus_changed(102, "firefox", True)
            self.assertNotIn("app-firefox-102.scope", ctrl.frozen_units)
            scheduler.advance(3)
            self.assertIn("app-discord-101.scope", ctrl.frozen_units)

            # Click back to fullscreen game on Monitor 1 -> Firefox (now top fullscreen on Monitor 2) stays awake!
            ctrl.on_monitor_state_changed([102], ["steam_app_12345", "firefox"])
            ctrl.on_focus_changed(200, "steam_app_12345", True)
            scheduler.advance(5)
            self.assertNotIn("app-firefox-102.scope", ctrl.frozen_units)
            self.assertIn("app-discord-101.scope", ctrl.frozen_units)

            # Exit fullscreen in game on Monitor 1 -> fullscreen trigger ends -> frozen apps thaw!
            ctrl.on_monitor_state_changed([102], ["firefox"])
            ctrl.on_focus_changed(200, "steam_app_12345", False)
            self.assertEqual(ctrl.frozen_units, set())

    def test_multiple_floating_windows_unfocused_or_no_focus_all_freeze_and_thaw_on_click(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=3,
                allowlist=("discord", "firefox", "notes"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_visible_windows=False,
                dry_run=False,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(102, "app-firefox-102.scope")
            backend.register_app(103, "app-notes-103.scope")
            scheduler = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_window_tracked(102, "firefox")
            ctrl.on_window_tracked(103, "notes")
            ctrl.on_visible_windows_changed([101, 102, 103])

            # No window focused (clicked desktop/panel) -> all 3 floating windows freeze!
            ctrl.on_focus_changed(0, "", False)
            scheduler.advance(3)
            self.assertEqual(
                ctrl.frozen_units,
                {"app-discord-101.scope", "app-firefox-102.scope", "app-notes-103.scope"},
            )

            # Click one floating window (firefox) -> thaws instantly while the other 2 stay frozen!
            ctrl.on_focus_changed(102, "firefox", False)
            self.assertEqual(ctrl.frozen_units, {"app-discord-101.scope", "app-notes-103.scope"})


    def test_terminal_icon_rendering_konsole_dual_axis_foot_sixel_and_alacritty_none(self) -> None:
        import io
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow (PIL) is not installed")
        from freezer_icons import (
            TerminalCapabilities,
            TerminalImageRenderer,
            _encode_sixel_pillow,
            _fit_png_to_pixel_box,
            detect_terminal_capabilities,
        )

        # Foot -> Sixel, Alacritty -> none (no empty icon space)
        foot_caps = detect_terminal_capabilities({"TERM": "foot", "LANG": "en_US.UTF-8"}, probe_tty=False)
        self.assertEqual(foot_caps.protocol, "sixel")
        self.assertTrue(foot_caps.has_graphics)

        alacritty_caps = detect_terminal_capabilities(
            {"TERM": "alacritty", "LANG": "en_US.UTF-8"}, probe_tty=False
        )
        self.assertEqual(alacritty_caps.protocol, "none")
        self.assertFalse(alacritty_caps.has_graphics)

        # Build a 100x50 wide icon PNG and fit it into a 90x72 transparent box without stretching
        wide = Image.new("RGBA", (100, 50), (0, 180, 255, 255))
        buf = io.BytesIO()
        wide.save(buf, format="PNG")
        fitted = _fit_png_to_pixel_box(buf.getvalue(), 90, 72)
        self.assertIsNotNone(fitted)
        assert fitted is not None
        with Image.open(io.BytesIO(fitted)) as out_img:
            self.assertEqual(out_img.size, (90, 72))
            # Top/bottom padding must be transparent (no vertical stretching!)
            self.assertEqual(out_img.getpixel((45, 0))[3], 0)
            self.assertEqual(out_img.getpixel((45, 71))[3], 0)
            # Center pixel must be opaque icon content
            self.assertEqual(out_img.getpixel((45, 36))[3], 255)

        # Pure-Python Pillow Sixel encoder produces valid P2=1 transparent Sixel with raster dims
        sx = _encode_sixel_pillow(fitted)
        self.assertIsNotNone(sx)
        assert sx is not None
        self.assertTrue(sx.startswith(b'\x1bP0;1;0q"1;1;90;72'))
        self.assertTrue(sx.endswith(b"\x1b\\"))

        # Verify Kitty protocol emits BOTH c= and r= on fitted canvas (fixes Konsole oversized icons)
        written: list[bytes] = []
        orig_write = os.write
        try:
            os.write = lambda _fd, data: (written.append(data) or len(data))  # type: ignore[assignment]
            r_kitty = TerminalImageRenderer(TerminalCapabilities(protocol="kitty", truecolor=True))
            r_kitty._png_cache["test"] = (buf.getvalue(), 100, 50)
            self.assertTrue(
                r_kitty.draw_icon("test", box_row=2, box_col=5, max_cols=10, max_rows=4, slot_id=1)
            )
            kitty_out = b"".join(written)
            self.assertIn(b",c=10,r=4,", kitty_out)

            written.clear()
            r_sixel = TerminalImageRenderer(TerminalCapabilities(protocol="sixel", truecolor=True))
            r_sixel._png_cache["test"] = (buf.getvalue(), 100, 50)
            self.assertTrue(
                r_sixel.draw_icon("test", box_row=2, box_col=5, max_cols=10, max_rows=4, slot_id=1)
            )
            sixel_out = b"".join(written)
            self.assertIn(b"\x1bP0;1;0q", sixel_out)
            self.assertIn(b"\x1b[3;6H          ", sixel_out)  # clears box before drawing Sixel
        finally:
            os.write = orig_write


    def test_sixel_sync_output_short_write_and_band_alignment(self) -> None:
        import io
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow (PIL) is not installed")
        import freezer_icons as fi

        img = Image.new("RGBA", (64, 64), (255, 80, 40, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        chunks: list[bytes] = []
        orig_write = os.write
        orig_cell_px = fi.get_terminal_cell_pixels
        try:
            # Simulate a 256-byte short-writing PTY and 9x19 cell pixels (4*19 = 76 -> must floor to 72 = 12*6)
            def short_write(_fd: int, data: bytes) -> int:
                part = bytes(data[:64])
                chunks.append(part)
                return len(part)

            os.write = short_write  # type: ignore[assignment]
            fi.get_terminal_cell_pixels = lambda: (9.0, 19.0)  # type: ignore[assignment]

            r = fi.TerminalImageRenderer(fi.TerminalCapabilities(protocol="sixel", truecolor=True))
            r._png_cache["app1"] = (buf.getvalue(), 64, 64)
            r._png_cache["app2"] = (buf.getvalue(), 64, 64)

            self.assertTrue(r.draw_icon("app1", box_row=6, box_col=50, max_cols=10, max_rows=4, slot_id=3))
            out1 = b"".join(chunks)
            # Short-write loop must deliver complete atomic Synchronized Output payload
            self.assertTrue(out1.startswith(b"\x1b[?2026h\x1b7\x1b[0m"))
            self.assertTrue(out1.endswith(b"\x1b8\x1b[?2026l"))
            # Height must be 72 (exact multiple of 6, <= 4*19=76) so no pixels overhang row 5
            self.assertIn(b'\x1bP0;1;0q"1;1;90;72', out1)
            self.assertIn(b"\x1b[7;51;10;60$z", out1)
            self.assertGreater(len(chunks), 3)

            # Moving slot to a new row/col must clear BOTH old and new boxes
            chunks.clear()
            self.assertTrue(r.draw_icon("app2", box_row=8, box_col=52, max_cols=10, max_rows=4, slot_id=3))
            out2 = b"".join(chunks)
            self.assertIn(b"\x1b[7;51H          ", out2)  # old slot cleared
            self.assertIn(b"\x1b[9;53H          ", out2)  # new slot cleared
        finally:
            os.write = orig_write
            fi.get_terminal_cell_pixels = orig_cell_px


    def test_new_instance_launch_thaws_frozen_apps_even_when_ipc_guard_off(self) -> None:
        from freezer_core import (
            app_identity_tokens,
            is_ignored_unix_socket_path,
            is_launch_singleton_socket_path,
        )

        # Identity token matching across KDE scopes, reverse-DNS, and Flatpak
        self.assertTrue(
            app_identity_tokens("app-org.kde.dolphin@abcd1234.scope")
            & app_identity_tokens("app-org.kde.dolphin-42.scope", "dolphin")
        )
        self.assertTrue(
            app_identity_tokens("app-flatpak-org.mozilla.firefox-99.scope")
            & app_identity_tokens("app-firefox-12.scope", "firefox")
        )
        self.assertFalse(
            app_identity_tokens("app-org.kde.dolphin@abcd.scope")
            & app_identity_tokens("app-discord-55.scope", "discord")
        )

        # SingletonSocket must stay ignored for keep_awake freeze blocking,
        # yet be detected as an active launch handoff socket!
        self.assertTrue(is_ignored_unix_socket_path("/home/u/.config/chromium/SingletonSocket"))
        self.assertTrue(is_launch_singleton_socket_path("/home/u/.config/chromium/SingletonSocket"))
        self.assertFalse(is_launch_singleton_socket_path("/run/user/1000/wayland-0"))

        class _LaunchSocketIpc:
            def __init__(self) -> None:
                self.launch_pending: dict[str, str] = {}
                self.ipc_pending: dict[str, str] = {}

            def unit_has_listening_service(self, _unit: str) -> str | None:
                return None

            def find_units_with_pending_ipc(self, units: set[str]) -> dict[str, str]:
                return {u: r for u, r in self.ipc_pending.items() if u in units}

            def find_units_with_pending_launch_sockets(self, units: set[str]) -> dict[str, str]:
                return {u: r for u, r in self.launch_pending.items() if u in units}

        cfg = Config(
            allowlist=("firefox", "dolphin", "chromium"),
            trigger_mode="unfocused",
            debounce_seconds=2,
            dry_run=False,
            ipc_guard_mode="off",  # IPC guard explicitly OFF
        )
        backend = FakeSystemdBackend()
        backend.register_app(101, "app-firefox-101.scope")
        backend.register_app(102, "app-org.kde.dolphin-102.scope")
        backend.register_app(103, "app-chromium-103.scope")
        backend.register_app(200, "app-konsole-200.scope")
        sched = FakeScheduler()
        ipc = _LaunchSocketIpc()
        ctrl = FreezerController(
            config=cfg,
            backend=backend,
            audio_inspector=FakeAudioInspector(),
            state_store=StateStore(Path(tempfile.mkdtemp()) / "state.json"),
            scheduler=sched,
            ipc_inspector=ipc,
        )

        # Track and freeze all 3 apps while Konsole is focused
        ctrl.on_window_tracked(101, "firefox")
        ctrl.on_window_tracked(102, "dolphin")
        ctrl.on_window_tracked(103, "chromium")
        ctrl.on_focus_changed(200, "konsole", False)
        sched.advance(5)
        self.assertEqual(
            ctrl.frozen_units,
            {"app-firefox-101.scope", "app-org.kde.dolphin-102.scope", "app-chromium-103.scope"},
        )

        # Layer 1: Systemd UnitNew for a new Dolphin scope immediately thaws ONLY Dolphin
        woken_dolphin = ctrl.on_app_launch_detected("app-org.kde.dolphin@deadbeef.scope", now=100.0)
        self.assertEqual(woken_dolphin, ["app-org.kde.dolphin-102.scope"])
        self.assertNotIn("app-org.kde.dolphin-102.scope", ctrl.frozen_units)
        self.assertIn("app-firefox-101.scope", ctrl.frozen_units)
        self.assertIn("app-chromium-103.scope", ctrl.frozen_units)

        # Layer 2: Direct D-Bus launch wake (e.g., org.mozilla.firefox.OpenURL) thaws Firefox even with ipc_guard=off
        self.assertTrue(ctrl.on_app_launch_wake("app-firefox-101.scope", "dbus:firefox.OpenURL", now=101.0))
        self.assertNotIn("app-firefox-101.scope", ctrl.frozen_units)
        self.assertIn("app-chromium-103.scope", ctrl.frozen_units)

        # Layer 3: SingletonSocket connection wakes frozen Chromium even with ipc_guard=off
        ipc.launch_pending["app-chromium-103.scope"] = "launch_socket:SingletonSocket"
        woken_sock = ctrl.poll_frozen_ipc(now=102.0)
        self.assertEqual(woken_sock, ["app-chromium-103.scope"])
        self.assertEqual(ctrl.frozen_units, set())

    def test_daemon_dbus_launch_activation_classifier(self) -> None:
        import freezerctld

        fn = freezerctld.FreezerCTLDaemon._is_launch_activation_dbus_call
        # Always-on launch/activation calls
        self.assertTrue(fn("org.kde.KDBusService", "CommandLine"))
        self.assertTrue(fn("org.freedesktop.FileManager1", "ShowFolders"))
        self.assertTrue(fn("org.freedesktop.Application", "Activate"))
        self.assertTrue(fn("org.mozilla.firefox", "OpenURL"))
        self.assertTrue(fn("org.mozilla.zen.Remote", "OpenURL"))
        self.assertTrue(fn("org.kde.StatusNotifierItem", "Activate"))
        # Background IPC stays gated behind ipc_guard_mode == "wake"
        self.assertFalse(fn("org.freedesktop.secrets", "SearchItems"))
        self.assertFalse(fn("org.mpris.MediaPlayer2.Player", "PlayPause"))


    def test_grouped_multi_process_tracked_unit_items(self) -> None:
        from freezer_tui import build_tracked_unit_items

        status = {
            "frozen_units": [
                {"unit": "app-kitty@1111.service", "resource_class": "kitty", "freezer_state": "frozen"},
                {"unit": "app-kitty@2222.service", "resource_class": "kitty", "freezer_state": "frozen"},
                {"unit": "app-kitty@3333.service", "resource_class": "kitty", "freezer_state": "frozen"},
                {"unit": "app-org.kde.dolphin-4444.scope", "resource_class": "dolphin", "freezer_state": "frozen"},
            ],
            "dry_run_frozen_units": [],
            "postponed_units": {
                "app-firefox-100.scope": "audio active",
                "app-firefox-200.scope": "busy CPU/IO",
                "app-kitty@9999.service": "visible on screen",
            },
            "unit_classes": {
                "app-firefox-100.scope": "firefox",
                "app-firefox-200.scope": "firefox",
                "app-kitty@9999.service": "kitty",
            },
        }
        desktop_map = {
            "kitty": ("Kitty", "kitty"),
            "dolphin": ("Dolphin", "system-file-manager"),
            "firefox": ("Firefox", "firefox"),
        }

        items = build_tracked_unit_items(status, desktop_map)
        # 2 frozen groups (Kitty x3, Dolphin x1) + 2 postponed groups (Firefox x2, Kitty x1)
        self.assertEqual(len(items), 4)
        by_key = {(it.kind, it.display_name): it for it in items}

        kitty_frozen = by_key[("frozen", "Kitty")]
        self.assertEqual(kitty_frozen.process_count, 3)
        self.assertEqual(
            kitty_frozen.all_units,
            ("app-kitty@1111.service", "app-kitty@2222.service", "app-kitty@3333.service"),
        )
        self.assertEqual(kitty_frozen.detail, "frozen")

        dolphin_frozen = by_key[("frozen", "Dolphin")]
        self.assertEqual(dolphin_frozen.process_count, 1)
        self.assertEqual(dolphin_frozen.all_units, ("app-org.kde.dolphin-4444.scope",))

        ff_postponed = by_key[("postponed", "Firefox")]
        self.assertEqual(ff_postponed.process_count, 2)
        self.assertEqual(ff_postponed.all_units, ("app-firefox-100.scope", "app-firefox-200.scope"))
        self.assertEqual(ff_postponed.detail, "audio active; busy CPU/IO")

        # Separate state (postponed) for Kitty stays distinct from frozen Kitty group
        kitty_postponed = by_key[("postponed", "Kitty")]
        self.assertEqual(kitty_postponed.process_count, 1)
        self.assertEqual(kitty_postponed.all_units, ("app-kitty@9999.service",))


class TestSystemDoctorAndCliUx(unittest.TestCase):
    def _make_healthy_env(self, tmp_path: Path):
        cg = tmp_path / "cgroup.controllers"
        cg.write_text("cpuset cpu io memory pids\n", encoding="utf-8")
        svc = tmp_path / "freezerctl.service"
        svc.write_text("[Unit]\nDescription=Test\n", encoding="utf-8")
        kwinrc = tmp_path / "kwinrc"
        kwinrc.write_text("[Plugins]\nfreezerctlEnabled=true\n", encoding="utf-8")
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            'trigger_mode = "unfocused"\n'
            "debounce_seconds = 5\n"
            'allowlist = ["firefox", "discord"]\n'
            "dry_run = false\n",
            encoding="utf-8",
        )
        state = tmp_path / "state"
        backend = FakeSystemdBackend()
        backend.register_app(101, "app-firefox-101.scope")

        def fake_cmd(cmd: list[str]) -> tuple[int, str, str]:
            if cmd[:3] == ["systemctl", "--user", "is-active"]:
                return 0, "active", ""
            if cmd[:3] == ["systemctl", "--user", "is-enabled"]:
                return 0, "enabled", ""
            if cmd[:3] == ["systemctl", "--user", "show"]:
                return 0, "NRestarts=0\nResult=success", ""
            if cmd[:3] == ["kpackagetool6", "--type", "KWin/Script"]:
                return 0, "freezerctl", ""
            return 0, "", ""

        env = {
            "XDG_SESSION_TYPE": "wayland",
            "KDE_SESSION_VERSION": "6",
            "XDG_CURRENT_DESKTOP": "KDE",
            "PATH": f"{Path.home() / '.local' / 'bin'}:/usr/bin",
        }
        return cg, svc, kwinrc, cfg, state, backend, fake_cmd, env

    def test_doctor_healthy_and_json_serialization(self) -> None:
        from freezer_doctor import format_doctor_text, run_doctor
        from freezer_icons import TerminalCapabilities
        from freezer_tui import _build_doctor_display_rows

        with tempfile.TemporaryDirectory() as tmp:
            cg, svc, kwinrc, cfg, state, backend, fake_cmd, env = self._make_healthy_env(Path(tmp))
            report = run_doctor(
                cfg_path=cfg,
                state_file=state,
                probe_tty=False,
                detected_caps=TerminalCapabilities(protocol="kitty", truecolor=True, unicode=True, term_name="kitty"),
                env=env,
                cgroup_controllers_path=cg,
                service_unit_path=svc,
                kwinrc_path=kwinrc,
                which=lambda name: f"/usr/bin/{name}",
                run_cmd=fake_cmd,
                probe_gi=lambda: (True, "3.50"),
                probe_pillow=lambda: (True, "11.0"),
                fetch_daemon_status=lambda: {
                    "paused": False,
                    "dry_run": False,
                    "trigger_mode": "unfocused",
                    "active_profile": "default",
                    "tracked_classes": ["firefox"],
                    "frozen_units": [],
                },
                systemd_backend=backend,
                find_frozen_units=lambda: [],
                probe_tray=lambda: (True, 2, "Reachable (2 tray items)"),
                probe_netlink=lambda: {123: (10, 0, "@/tmp/test")},
                probe_become_monitor=lambda: (True, "BecomeMonitor supported"),
                probe_inhibitors=lambda: (True, True, 1),
                probe_power=lambda: PowerState(has_battery=False, on_battery=False, source="desktop"),
            )
            self.assertEqual(report.fail_count, 0)
            self.assertEqual(report.warn_count, 0)
            self.assertEqual(report.overall_status, "ok")
            self.assertEqual(report.exit_code, 0)

            payload = report.to_dict()
            self.assertEqual(payload["overall_status"], "ok")
            self.assertEqual(payload["summary"]["fail"], 0)
            self.assertEqual(len(payload["checks"]), len(report.checks))

            txt = format_doctor_text(report, use_color=False, unicode_ok=True)
            self.assertIn("FreezerCTL System Doctor", txt)
            self.assertIn("All checks passed", txt)

            rows = _build_doctor_display_rows(report, max_width=80, unicode_ok=True)
            self.assertTrue(any(r[0] == "cat" for r in rows))
            self.assertTrue(any(r[0] == "ok" for r in rows))

    def test_doctor_missing_optional_deps_warns_only(self) -> None:
        from freezer_doctor import run_doctor
        from freezer_icons import TerminalCapabilities

        with tempfile.TemporaryDirectory() as tmp:
            cg, svc, kwinrc, cfg, state, backend, fake_cmd, env = self._make_healthy_env(Path(tmp))
            optional_missing = {"pw-dump", "pactl", "kdialog", "notify-send", "rsvg-convert", "magick", "convert"}
            report = run_doctor(
                cfg_path=cfg,
                state_file=state,
                probe_tty=False,
                detected_caps=TerminalCapabilities(protocol="none", truecolor=True, unicode=True, term_name="alacritty"),
                env=env,
                cgroup_controllers_path=cg,
                service_unit_path=svc,
                kwinrc_path=kwinrc,
                which=lambda name: None if name in optional_missing else f"/usr/bin/{name}",
                run_cmd=fake_cmd,
                probe_gi=lambda: (True, "3.50"),
                probe_pillow=lambda: (False, ""),
                fetch_daemon_status=lambda: {
                    "paused": False,
                    "dry_run": False,
                    "trigger_mode": "unfocused",
                    "active_profile": "default",
                    "tracked_classes": [],
                    "frozen_units": [],
                },
                systemd_backend=backend,
                find_frozen_units=lambda: [],
                probe_tray=lambda: (True, 1, "Reachable"),
                probe_netlink=lambda: {1: (10, 0, "/tmp/x")},
                probe_become_monitor=lambda: (True, "OK"),
                probe_inhibitors=lambda: (True, False, 0),
                probe_power=lambda: PowerState(has_battery=False, on_battery=False, source="desktop"),
            )
            self.assertEqual(report.fail_count, 0)
            self.assertGreaterEqual(report.warn_count, 3)
            self.assertEqual(report.overall_status, "warn")
            self.assertEqual(report.exit_code, 0)

    def test_doctor_broken_config_stopped_daemon_and_orphaned_units(self) -> None:
        from freezer_doctor import run_doctor
        from freezer_icons import TerminalCapabilities

        with tempfile.TemporaryDirectory() as tmp:
            cg, svc, kwinrc, cfg, state, backend, _fake_cmd, env = self._make_healthy_env(Path(tmp))
            cfg.write_text("trigger_mode = [broken toml\n", encoding="utf-8")
            StateStore(state).save({"app-librewolf@deadbeef.service"})

            def stopped_cmd(cmd: list[str]) -> tuple[int, str, str]:
                if cmd[:3] == ["systemctl", "--user", "is-active"]:
                    return 3, "inactive", ""
                if cmd[:3] == ["systemctl", "--user", "is-enabled"]:
                    return 0, "enabled", ""
                if cmd[:3] == ["systemctl", "--user", "show"]:
                    return 0, "NRestarts=2\nResult=exit-code", ""
                if cmd[:3] == ["kpackagetool6", "--type", "KWin/Script"]:
                    return 1, "", "not found"
                return 0, "", ""

            report = run_doctor(
                cfg_path=cfg,
                state_file=state,
                probe_tty=False,
                detected_caps=TerminalCapabilities(protocol="none", truecolor=True, unicode=True, term_name="xterm"),
                env=env,
                cgroup_controllers_path=cg,
                service_unit_path=svc,
                kwinrc_path=kwinrc,
                which=lambda name: f"/usr/bin/{name}",
                run_cmd=stopped_cmd,
                probe_gi=lambda: (True, "3.50"),
                probe_pillow=lambda: (True, "11.0"),
                fetch_daemon_status=lambda: None,
                systemd_backend=backend,
                find_frozen_units=lambda: ["app-firefox-101.scope"],
                probe_tray=lambda: (True, 0, "Reachable"),
                probe_netlink=lambda: {1: (10, 0, "/tmp/x")},
                probe_become_monitor=lambda: (True, "OK"),
                probe_inhibitors=lambda: (True, True, 0),
                probe_power=lambda: PowerState(has_battery=False, on_battery=False, source="desktop"),
            )
            self.assertEqual(report.overall_status, "fail")
            self.assertEqual(report.exit_code, 1)
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["systemd user service"].status, "fail")
            self.assertEqual(by_name["Daemon D-Bus (org.local.FreezerCTL)"].status, "fail")
            self.assertEqual(by_name["KWin 6 focus script"].status, "fail")
            self.assertEqual(by_name["Configuration (config.toml)"].status, "fail")
            self.assertEqual(by_name["Orphaned frozen units"].status, "fail")
            self.assertIn("app-librewolf@deadbeef.service", by_name["Orphaned frozen units"].detail)
            self.assertIn("app-firefox-101.scope", by_name["Orphaned frozen units"].detail)
            self.assertIn("thaw-all", by_name["Orphaned frozen units"].fix_hint)

    def test_find_frozen_systemd_app_units_backend_and_fallback(self) -> None:
        from freezer_doctor import find_frozen_systemd_app_units

        backend = FakeSystemdBackend()
        backend.register_app(101, "app-firefox-101.scope")
        backend.register_app(102, "app-kitty-102.scope")
        backend.freeze_unit("app-firefox-101.scope")
        self.assertEqual(find_frozen_systemd_app_units(backend=backend), ["app-firefox-101.scope"])

        class BrokenBackend:
            def list_running_scopes(self):
                raise RuntimeError("no dbus")

        def fake_systemctl(cmd: list[str]) -> tuple[int, str, str]:
            if "list-units" in cmd:
                return (
                    0,
                    "app-firefox-101.scope loaded active running Firefox\n"
                    "app-zen@abcdef123456.service loaded active running Zen\n"
                    "dbus.service loaded active running D-Bus\n",
                    "",
                )
            return (
                0,
                "Id=app-firefox-101.scope\nFreezerState=running\n\n"
                "Id=app-zen@abcdef123456.service\nFreezerState=frozen\n",
                "",
            )

        self.assertEqual(
            find_frozen_systemd_app_units(backend=BrokenBackend(), run_cmd=fake_systemctl),
            ["app-zen@abcdef123456.service"],
        )

    def test_settings_menu_includes_doctor_entry(self) -> None:
        items = _build_settings_items({}, guards_expanded=False, unicode_ok=True)
        doctor_rows = [row for row in items if row[3] == "doctor"]
        self.assertEqual(len(doctor_rows), 1)
        self.assertEqual(doctor_rows[0][0], "D")
        self.assertIn("Doctor", doctor_rows[0][1])

    def test_freezerctl_help_clean_and_unrecognized_command_concise(self) -> None:
        import json
        import subprocess

        cli = str(REPO_ROOT / "src" / "freezerctl")
        help_res = subprocess.run(
            [sys.executable, cli, "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(help_res.returncode, 0)
        # No curly-brace command list duplication anywhere in --help
        self.assertNotIn("{status,", help_res.stdout)
        self.assertNotIn("{", help_res.stdout)
        self.assertIn("commands:", help_res.stdout)
        self.assertIn("doctor", help_res.stdout)

        bad_res = subprocess.run(
            [sys.executable, cli, "nonexistent-cmd"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(bad_res.returncode, 2)
        self.assertEqual(bad_res.stdout.strip(), "")
        err_lines = [ln for ln in bad_res.stderr.strip().splitlines() if ln.strip()]
        self.assertEqual(len(err_lines), 1)
        self.assertIn("unrecognized command 'nonexistent-cmd'", err_lines[0])
        self.assertIn("-h", err_lines[0])
        self.assertIn("--help", err_lines[0])
        self.assertNotIn("choose from", err_lines[0])

        doc_res = subprocess.run(
            [sys.executable, cli, "doctor", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        parsed = json.loads(doc_res.stdout)
        self.assertIn("overall_status", parsed)
        self.assertIn("summary", parsed)
        self.assertIn("checks", parsed)
        self.assertGreater(len(parsed["checks"]), 10)


class TestThemesAndAppearance(unittest.TestCase):
    def test_frost_default_matches_exact_original_palette(self) -> None:
        from freezer_themes import FROST_THEME, get_theme_spec

        spec = get_theme_spec("frost")
        self.assertEqual(spec, FROST_THEME)
        self.assertEqual(spec.ok, 84)
        self.assertEqual(spec.warn, 221)
        self.assertEqual(spec.err, 203)
        self.assertEqual(spec.ice, 117)
        self.assertEqual(spec.accent, 177)
        self.assertEqual((spec.banner1, spec.banner2, spec.banner3), (51, 45, 39))
        self.assertEqual((spec.border, spec.dim, spec.key), (67, 246, 222))
        self.assertEqual(spec.selected, (16, 117))
        self.assertEqual(spec.badge_ok, (16, 84))
        self.assertEqual(spec.badge_warn, (16, 221))
        self.assertEqual(spec.badge_err, (255, 196))
        self.assertEqual(spec.badge_ice, (16, 81))
        self.assertEqual(spec.badge_accent, (255, 135))
        self.assertEqual(spec.footer, (253, 236))
        self.assertEqual(spec.heat, (48, 118, 220, 208, 196))
        self.assertEqual(spec.frost, (33, 39, 51, 141, 177))

    def test_builtin_themes_aliases_and_hex_conversion(self) -> None:
        from freezer_themes import (
            contrast_fg_for_rgb,
            get_theme_spec,
            hex_to_xterm256,
            list_themes,
            parse_color_value,
            resolve_theme_name,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "empty_themes"
            names = [t.name for t in list_themes(themes_dir=tdir)]
            for expected in (
                "frost",
                "terminal",
                "kde",
                "catppuccin",
                "nord",
                "gruvbox",
                "tokyo-night",
                "dracula",
                "rose-pine",
                "monochrome",
            ):
                self.assertIn(expected, names)

            self.assertEqual(resolve_theme_name("default", themes_dir=tdir), "frost")
            self.assertEqual(resolve_theme_name("auto", themes_dir=tdir), "kde")
            self.assertEqual(resolve_theme_name("tokyonight", themes_dir=tdir), "tokyo-night")
            self.assertEqual(resolve_theme_name("rosepine", themes_dir=tdir), "rose-pine")
            self.assertEqual(resolve_theme_name("mono", themes_dir=tdir), "monochrome")
            self.assertEqual(resolve_theme_name("does-not-exist", themes_dir=tdir), "frost")
            self.assertEqual(get_theme_spec("unknown-xyz", themes_dir=tdir).name, "frost")
            self.assertTrue(get_theme_spec("terminal", themes_dir=tdir).use_ansi16)

            self.assertEqual(hex_to_xterm256("#000000"), 16)
            self.assertEqual(hex_to_xterm256("#ffffff"), 231)
            self.assertEqual(parse_color_value("cyan"), 6)
            self.assertEqual(parse_color_value(117), 117)
            self.assertIsNone(parse_color_value(999))
            self.assertEqual(contrast_fg_for_rgb(250, 250, 250), 16)
            self.assertEqual(contrast_fg_for_rgb(10, 10, 10), 255)

    def test_kde_plasma_theme_parses_kdeglobals(self) -> None:
        from freezer_themes import build_kde_plasma_theme, rgb_to_xterm256

        with tempfile.TemporaryDirectory() as tmp:
            kdeglobals = Path(tmp) / "kdeglobals"
            kdeglobals.write_text(
                "[General]\n"
                "ColorScheme=CustomSunset\n"
                "AccentColor=255,120,0\n"
                "[Colors:Window]\n"
                "ForegroundPositive=0,220,100\n"
                "ForegroundNegative=220,20,60\n"
                "[Colors:Selection]\n"
                "BackgroundNormal=255,120,0\n",
                encoding="utf-8",
            )
            spec = build_kde_plasma_theme(kdeglobals_path=kdeglobals)
            self.assertEqual(spec.name, "kde")
            self.assertEqual(spec.source, "dynamic")
            self.assertIn("CustomSunset", spec.description)
            self.assertEqual(spec.ice, rgb_to_xterm256(255, 120, 0))
            self.assertEqual(spec.ok, rgb_to_xterm256(0, 220, 100))
            self.assertEqual(spec.err, rgb_to_xterm256(220, 20, 60))
            self.assertEqual(spec.selected[1], rgb_to_xterm256(255, 120, 0))

    def test_custom_toml_theme_loading_inheritance_and_invalid_skip(self) -> None:
        from freezer_themes import FROST_THEME, get_theme_spec, hex_to_xterm256, list_themes

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "themes"
            tdir.mkdir()
            (tdir / "cyber-mint.toml").write_text(
                'label = "Cyber Mint"\n'
                'description = "Neon mint custom theme"\n'
                'base = "frost"\n'
                'ice = "#00ffaa"\n'
                'selected = ["#000000", "#00ffaa"]\n'
                'heat = ["#00ffaa", "#ffff00", "#ff0055"]\n',
                encoding="utf-8",
            )
            (tdir / "broken.toml").write_text("label = [unclosed\n", encoding="utf-8")

            themes = list_themes(themes_dir=tdir)
            slugs = [t.name for t in themes]
            self.assertIn("cyber-mint", slugs)
            self.assertNotIn("broken", slugs)

            custom = get_theme_spec("cyber-mint", themes_dir=tdir)
            self.assertEqual(custom.label, "Cyber Mint")
            self.assertEqual(custom.source, "custom")
            self.assertEqual(custom.ice, hex_to_xterm256("#00ffaa"))
            self.assertEqual(custom.selected, (16, hex_to_xterm256("#00ffaa")))
            # Unspecified slots inherit from base ('frost')
            self.assertEqual(custom.ok, FROST_THEME.ok)
            self.assertEqual(custom.border, FROST_THEME.border)
            self.assertEqual(len(custom.heat), 5)

    def test_config_theme_roundtrip_settings_entry_and_cli_flag(self) -> None:
        import importlib.machinery
        import importlib.util

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('trigger_mode = "unfocused"\n', encoding="utf-8")
            self.assertEqual(load_config(cfg_path).theme, "frost")

            set_config_key(cfg_path, "theme", "catppuccin")
            self.assertEqual(load_config(cfg_path).theme, "catppuccin")

        items = _build_settings_items({}, guards_expanded=False, unicode_ok=True, theme_name="catppuccin")
        theme_rows = [row for row in items if row[3] == "theme_picker"]
        self.assertEqual(len(theme_rows), 1)
        self.assertEqual(theme_rows[0][0], "T")
        self.assertEqual(theme_rows[0][2], "catppuccin")

        # Verify freezerctl parser accepts --theme globally and per-subcommand
        cli_path = REPO_ROOT / "src" / "freezerctl"
        loader = importlib.machinery.SourceFileLoader("freezerctl_mod", str(cli_path))
        spec = importlib.util.spec_from_loader("freezerctl_mod", loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        parser = mod.build_parser()
        args_global = parser.parse_args(["--theme", "nord", "monitor"])
        self.assertEqual(args_global.theme, "nord")
        args_sub = parser.parse_args(["monitor", "--theme", "dracula"])
        self.assertEqual(args_sub.mon_theme, "dracula")



class TestStabilityResourceAndCorrectnessFixes(unittest.TestCase):
    def test_write_ahead_freeze_rollback_and_thaw_failure_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state"
            store = StateStore(state_path)
            observed_state_during_freeze: list[set[str]] = []

            class _FlakyBackend(FakeSystemdBackend):
                def __init__(self) -> None:
                    super().__init__()
                    self.fail_freeze = False
                    self.fail_thaw = False

                def freeze_unit(self, unit_name: str) -> None:
                    observed_state_during_freeze.append(store.load())
                    if self.fail_freeze:
                        raise RuntimeError("transient freeze dbus error")
                    super().freeze_unit(unit_name)

                def thaw_unit(self, unit_name: str) -> None:
                    if self.fail_thaw:
                        raise RuntimeError("transient thaw dbus timeout")
                    super().thaw_unit(unit_name)

            backend = _FlakyBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=2,
                allowlist=("discord",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=store,
                scheduler=sched,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_focus_changed(200, "kitty", False)

            # 1) Freeze failure: state was persisted BEFORE freeze_unit, then rolled back on exception.
            backend.fail_freeze = True
            sched.advance(2)
            self.assertEqual(observed_state_during_freeze[-1], {"app-discord-101.scope"})
            self.assertEqual(ctrl.frozen_units, set())
            self.assertEqual(store.load(), set())

            # 2) Successful freeze persists state before and after freeze_unit.
            backend.fail_freeze = False
            res = ctrl.freeze_now()
            self.assertEqual(res["frozen"], ["app-discord-101.scope"])
            self.assertEqual(ctrl.frozen_units, {"app-discord-101.scope"})
            self.assertEqual(store.load(), {"app-discord-101.scope"})

            # 3) Transient thaw failure while unit is still frozen retains tracking & StateStore.
            backend.fail_thaw = True
            thawed = ctrl.thaw_all("test_transient_failure")
            self.assertEqual(thawed, [])
            self.assertEqual(ctrl.frozen_units, {"app-discord-101.scope"})
            self.assertEqual(store.load(), {"app-discord-101.scope"})

            # 4) Once systemd responds again, thaw succeeds and clears StateStore.
            backend.fail_thaw = False
            thawed2 = ctrl.thaw_all("test_retry")
            self.assertEqual(thawed2, ["app-discord-101.scope"])
            self.assertEqual(ctrl.frozen_units, set())
            self.assertEqual(store.load(), set())

    def test_find_frozen_units_freezing_parent_deactivating_and_thaw_by_name(self) -> None:
        from freezer_doctor import find_frozen_systemd_app_units

        class _DeactivatingBackend(FakeSystemdBackend):
            def list_app_units(self) -> list[str]:
                return [
                    "app-discord-101.scope",
                    "app-firefox-102.scope",
                    "app-slack-103.scope",
                    "app-kitty-200.scope",
                ]

        be = _DeactivatingBackend()
        be.freezer_state["app-discord-101.scope"] = "freezing"
        be.freezer_state["app-firefox-102.scope"] = "frozen-by-parent"
        be.freezer_state["app-slack-103.scope"] = "frozen"
        be.freezer_state["app-kitty-200.scope"] = "running"

        found = find_frozen_systemd_app_units(be)
        self.assertEqual(
            found,
            ["app-discord-101.scope", "app-firefox-102.scope", "app-slack-103.scope"],
        )

        # Fallback systemctl path queries active,deactivating and detects freezing/frozen-by-parent
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> tuple[int, str, str]:
            seen_cmds.append(cmd)
            if "list-units" in cmd:
                return 0, "app-discord-101.scope loaded deactivating stop-sigterm Discord\n", ""
            return 0, "Id=app-discord-101.scope\nFreezerState=freezing\n\n", ""

        class _BrokenBackend:
            def list_running_scopes(self) -> list[str]:
                raise RuntimeError("dbus unavailable")

        found_fb = find_frozen_systemd_app_units(_BrokenBackend(), run_cmd=fake_runner)
        self.assertEqual(found_fb, ["app-discord-101.scope"])
        self.assertIn("--state=active,deactivating", seen_cmds[0])

        # thaw_unit_by_name thaws untracked unit when live systemd FreezerState is freezing
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = FreezerController(
                config=Config(allowlist=("discord",), dry_run=False),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=FakeScheduler(),
            )
            self.assertTrue(ctrl.thaw_unit_by_name("app-discord-101.scope"))
            self.assertIn("app-discord-101.scope", be.thaw_calls)

    def test_focus_thaw_pid_zero_fallback_untracked_frozen_and_freeze_now_sync_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(102, "app-firefox-102.scope")
            backend.register_app(200, "app-kitty-200.scope")
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=2,
                allowlist=("discord", "firefox"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
            )

            # Before first focus sync, freeze_now refuses to freeze blind
            res_early = ctrl.freeze_now()
            self.assertFalse(res_early["ok"])
            self.assertEqual(res_early["reason"], "awaiting_focus_sync")

            ctrl.on_window_tracked(101, "discord")
            ctrl.on_focus_changed(200, "kitty", False)
            sched.advance(2)
            self.assertIn("app-discord-101.scope", ctrl.frozen_units)

            # Focus event with pid=0 (e.g., Flatpak/XWayland) still thaws Discord via class match!
            ctrl.on_focus_changed(0, "discord", False)
            self.assertNotIn("app-discord-101.scope", ctrl.frozen_units)
            self.assertIn("app-discord-101.scope", backend.thaw_calls)

            # Untracked systemd-frozen unit still thaws immediately on focus!
            backend.freezer_state["app-firefox-102.scope"] = "frozen"
            ctrl.on_focus_changed(102, "firefox", False)
            self.assertIn("app-firefox-102.scope", backend.thaw_calls)

    def test_power_profile_switch_thaws_dry_run_and_newly_protected_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profiles = (
                ProfileConfig(
                    name="bat_real",
                    trigger_mode="unfocused",
                    debounce_seconds=2,
                    skip_visible_windows=False,
                    dry_run=False,
                ),
                ProfileConfig(
                    name="ac_dry",
                    trigger_mode="unfocused",
                    debounce_seconds=2,
                    skip_visible_windows=False,
                    dry_run=True,
                ),
                ProfileConfig(
                    name="ac_visible",
                    trigger_mode="unfocused",
                    debounce_seconds=2,
                    skip_visible_windows=True,
                    dry_run=False,
                ),
            )
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=2,
                allowlist=("discord", "firefox"),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_visible_windows=False,
                dry_run=False,
                auto_power_profiles=True,
                ac_profile="ac_dry",
                battery_profile="bat_real",
                profiles=profiles,
            )
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(102, "app-firefox-102.scope")
            backend.register_app(200, "app-kitty-200.scope")
            pwr = FakePowerInspector(PowerState(has_battery=True, on_battery=True, source="battery"))
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
                power_inspector=pwr,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_window_tracked(102, "firefox")
            ctrl.on_visible_windows_changed([101, 200])
            ctrl.on_focus_changed(200, "kitty", False)
            sched.advance(2)
            self.assertEqual(ctrl.frozen_units, {"app-discord-101.scope", "app-firefox-102.scope"})

            # Switching to a dry_run=True AC profile must thaw real frozen units!
            ctrl.on_power_state_changed(PowerState(has_battery=True, on_battery=False, source="ac"))
            self.assertEqual(ctrl.frozen_units, set())

            # Now test switching from skip_visible_windows=False -> True thaws only visible frozen unit
            cfg2 = dataclasses.replace(cfg, ac_profile="ac_visible")
            ctrl.reload_config(cfg2)
            ctrl.on_power_state_changed(PowerState(has_battery=True, on_battery=True, source="battery"))
            sched.advance(2)
            self.assertEqual(ctrl.frozen_units, {"app-discord-101.scope", "app-firefox-102.scope"})

            ctrl.on_power_state_changed(PowerState(has_battery=True, on_battery=False, source="ac"))
            self.assertNotIn("app-discord-101.scope", ctrl.frozen_units)
            self.assertIn("app-firefox-102.scope", ctrl.frozen_units)

    def test_dead_frozen_unit_pruned_and_resource_monitor_archives_savings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            base_t = time.monotonic() + 100.0
            res_insp = FakeResourceInspector()
            res_insp.queue(
                "app-discord-101.scope",
                [
                    UnitResourceSample(
                        timestamp=base_t - 4.0, cpu_usec=100_000, mem_bytes=200 * 1024 * 1024, swap_bytes=0
                    ),
                    UnitResourceSample(
                        timestamp=base_t - 2.0, cpu_usec=500_000, mem_bytes=200 * 1024 * 1024, swap_bytes=0
                    ),
                    UnitResourceSample(
                        timestamp=base_t, cpu_usec=500_000, mem_bytes=200 * 1024 * 1024, swap_bytes=0
                    ),
                ],
            )
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=2,
                allowlist=("discord",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                monitor_stats=True,
                dry_run=False,
            )
            store = StateStore(Path(tmp) / "state")
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=store,
                scheduler=sched,
                resource_inspector=res_insp,
            )
            ctrl.on_window_tracked(101, "discord")
            # Sample while active twice to build a positive baseline CPU%
            ctrl.on_focus_changed(101, "discord", False)
            ctrl.sample_resources(now=base_t - 4.0)
            ctrl.sample_resources(now=base_t - 2.0)

            ctrl.on_focus_changed(200, "kitty", False)
            sched.advance(2)
            ctrl.sample_resources(now=base_t + 10.0)
            ctrl.sample_resources(now=base_t + 20.0)

            # Simulate expired cooldown + dead unit class leaked from previous transient app
            ctrl._unresponsive_cooldown_until["app-dead@1111.service"] = 1.0
            ctrl._unit_classes["app-dead@1111.service"] = "deadapp"

            # Kill frozen discord unit externally (SIGKILL -> not-found)
            backend.pid_to_unit.pop(101, None)
            backend.running_scopes.remove("app-discord-101.scope")
            backend.freezer_state.pop("app-discord-101.scope", None)
            res_insp.samples.pop("app-discord-101.scope", None)

            ctrl.sample_resources(now=base_t + 22.0)
            self.assertEqual(ctrl.frozen_units, set())
            self.assertEqual(store.load(), set())
            self.assertNotIn("app-discord-101.scope", ctrl.resource_monitor._units)
            self.assertNotIn("app-dead@1111.service", ctrl._unresponsive_cooldown_until)
            self.assertNotIn("app-dead@1111.service", ctrl._unit_classes)

            # Archived savings preserved in snapshot without retaining _UnitTelemetry entry
            snap = ctrl.resource_monitor.snapshot({}, enabled=True, now=base_t + 30.0)
            self.assertGreaterEqual(snap["summary"]["total_frozen_seconds"], 10.0)
            self.assertGreater(snap["summary"]["est_saved_cpu_seconds"], 0.0)

    def test_audio_cache_tray_ttl_recovery_and_postpone_backoff(self) -> None:
        from unittest import mock
        from freezer_core import LinuxTrayInspector, PipeWireAudioInspector

        # 1) PipeWireAudioInspector caches pw-dump within cache_ttl
        insp = PipeWireAudioInspector(cache_ttl=10.0)
        fake_proc = mock.Mock(stdout="[]")
        with mock.patch("freezer_core.subprocess.run", return_value=fake_proc) as m_run:
            self.assertEqual(insp.get_active_audio_pids(), set())
            self.assertEqual(insp.get_active_audio_pids(), set())
            self.assertEqual(m_run.call_count, 1)

        # 2) LinuxTrayInspector.is_available recovers once TTL expires
        tray = LinuxTrayInspector(session_bus=None, cache_ttl=0.2)
        tray._bus = object()
        tray._Gio = mock.Mock()
        tray._GLib = mock.Mock()
        calls = {"n": 0}

        def fake_get_tray_pids() -> set[int]:
            calls["n"] += 1
            tray._cache_ts = 100.0 if calls["n"] == 1 else 200.0
            tray._available = calls["n"] >= 2
            return set()

        tray.get_tray_pids = fake_get_tray_pids  # type: ignore[method-assign]
        with mock.patch("freezer_core.time.monotonic", side_effect=[100.1, 105.0]):
            self.assertFalse(tray.is_available())  # first call fails
            self.assertFalse(tray.is_available())  # within TTL -> cached False
            self.assertTrue(tray.is_available())   # after TTL -> refreshes and recovers!

        # 3) Lazy guard skips audio check when already visible, and identical postpones back off
        class _CountingAudio(FakeAudioInspector):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def get_active_audio_pids(self) -> set[int]:
                self.calls += 1
                return super().get_active_audio_pids()

        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-discord-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            audio = _CountingAudio()
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=5,
                allowlist=("discord",),
                skip_if_playing_audio=True,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_visible_windows=True,
                dry_run=False,
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=audio,
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_visible_windows_changed([101, 200])
            ctrl.on_focus_changed(200, "kitty", False)

            sched.advance(5)  # 1st postpone (visible) -> streak=0 -> next in 5s
            self.assertEqual(audio.calls, 0)
            self.assertEqual(ctrl._retry_delay_seconds("app-discord-101.scope", "discord"), 5)

            sched.advance(5)  # 2nd identical postpone -> streak=1 -> next in 10s
            self.assertEqual(audio.calls, 0)
            self.assertEqual(ctrl._retry_delay_seconds("app-discord-101.scope", "discord"), 10)

            sched.advance(10)  # 3rd identical postpone -> streak=2 -> next in 20s
            self.assertEqual(ctrl._retry_delay_seconds("app-discord-101.scope", "discord"), 20)

            sched.advance(20)  # 4th -> 40s
            self.assertEqual(ctrl._retry_delay_seconds("app-discord-101.scope", "discord"), 40)

            sched.advance(40)  # 5th -> capped at 60s
            self.assertEqual(ctrl._retry_delay_seconds("app-discord-101.scope", "discord"), 60)

            # Focus transition resets postpone streaks
            ctrl.on_focus_changed(200, "kitty", False)
            self.assertEqual(ctrl._retry_delay_seconds("app-discord-101.scope", "discord"), 5)

    def test_ipc_poll_skips_dry_run_single_pass_unix_filter_and_flap_backoff(self) -> None:
        from freezer_core import LinuxIpcSocketInspector

        # 1) Unix socket matching: wakes on state==10 OR state==1 matching a listening path, ignores client sockets
        unix_map = {
            1: (10, 0, "/run/user/1000/kpxc_server"),   # listening server
            2: (1, 15, "/run/user/1000/kpxc_server"),   # accepted client on listening server -> WAKE
            3: (1, 99, "/tmp/unrelated_client_sock"),   # non-listening client socket -> IGNORE
        }
        wakes_srv = LinuxIpcSocketInspector._match_pending_ipc(
            {"app-kpxc.scope": {1, 2}}, unix_map, {}, {}
        )
        self.assertIn("app-kpxc.scope", wakes_srv)
        wakes_cli = LinuxIpcSocketInspector._match_pending_ipc(
            {"app-other.scope": {3}}, unix_map, {}, {}
        )
        self.assertEqual(wakes_cli, {})

        # 2) poll_frozen_ipc skips dry_run_frozen_units and uses poll_units() single-pass
        class _SinglePassIpc:
            def __init__(self) -> None:
                self.poll_calls: list[tuple[set[str], bool]] = []

            def unit_has_listening_service(self, _unit: str) -> str | None:
                return None

            def find_units_with_pending_ipc(self, _units: set[str]) -> dict[str, str]:
                raise AssertionError("legacy method should not be called when poll_units exists")

            def poll_units(
                self, units: set[str], *, check_ipc: bool
            ) -> tuple[dict[str, str], dict[str, str]]:
                self.poll_calls.append((set(units), check_ipc))
                return {}, {u: "local IPC (kpxc_server)" for u in units}

        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-keepassxc-101.scope")
            backend.register_app(200, "app-kitty-200.scope")
            ipc = _SinglePassIpc()
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=2,
                allowlist=("keepassxc",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                ipc_guard_mode="wake",
                dry_run=True,
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
                ipc_inspector=ipc,
            )
            ctrl.on_window_tracked(101, "keepassxc")
            ctrl.on_focus_changed(200, "kitty", False)
            sched.advance(2)
            self.assertEqual(ctrl.dry_run_frozen_units, {"app-keepassxc-101.scope"})

            # Dry-run units must NOT be polled for live sockets
            self.assertEqual(ctrl.poll_frozen_ipc(now=10.0), [])
            self.assertEqual(ipc.poll_calls, [])

            # Real frozen unit uses single-pass poll_units() and backs off on repeated flaps
            ctrl.reload_config(dataclasses.replace(cfg, dry_run=False))
            sched.advance(2)
            self.assertEqual(ctrl.frozen_units, {"app-keepassxc-101.scope"})

            self.assertEqual(ctrl.poll_frozen_ipc(now=100.0), ["app-keepassxc-101.scope"])
            self.assertEqual(len(ipc.poll_calls), 1)
            self.assertAlmostEqual(ctrl._ipc_cooldown_until["app-keepassxc-101.scope"], 115.0)

            # 2nd and 3rd rapid flaps within 5 min trigger exponential cooldown (15 -> 30 -> 60)
            ctrl.frozen_units.add("app-keepassxc-101.scope")
            ctrl.on_ipc_wake("app-keepassxc-101.scope", "flap2", now=120.0)
            self.assertAlmostEqual(ctrl._ipc_cooldown_until["app-keepassxc-101.scope"], 135.0)
            ctrl.frozen_units.add("app-keepassxc-101.scope")
            ctrl.on_ipc_wake("app-keepassxc-101.scope", "flap3", now=140.0)
            self.assertAlmostEqual(ctrl._ipc_cooldown_until["app-keepassxc-101.scope"], 170.0)
            ctrl.frozen_units.add("app-keepassxc-101.scope")
            ctrl.on_ipc_wake("app-keepassxc-101.scope", "flap4", now=175.0)
            self.assertAlmostEqual(ctrl._ipc_cooldown_until["app-keepassxc-101.scope"], 235.0)

    def test_icon_renderer_and_resolver_lru_cache_bounds(self) -> None:
        import io
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow (PIL) is not installed")
        import freezer_icons as fi

        img = Image.new("RGBA", (32, 32), (80, 180, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()

        resolver = fi.IconResolver(icon_roots=[], pixmap_dirs=[])
        resolver._max_cache_size = 16
        for i in range(40):
            resolver.resolve(f"nonexistent-icon-{i}")
        self.assertLessEqual(len(resolver._cache), 16)

        orig_write = os.write
        try:
            os.write = lambda _fd, data: len(data)  # type: ignore[assignment]
            r = fi.TerminalImageRenderer(fi.TerminalCapabilities(protocol="sixel", truecolor=True))
            for i in range(80):
                key = f"app-{i}"
                r._lru_put(r._png_cache, key, (png_bytes, 32, 32), r._MAX_PNG_CACHE)
                r.draw_icon(key, box_row=1, box_col=1, max_cols=6 + (i % 5), max_rows=3, slot_id=1)
            self.assertLessEqual(len(r._png_cache), r._MAX_PNG_CACHE)
            self.assertLessEqual(len(r._fitted_png_cache), r._MAX_RENDER_CACHE)
            self.assertLessEqual(len(r._sixel_raw_cache), r._MAX_RENDER_CACHE)
        finally:
            os.write = orig_write

    def test_distro_qdbus_fallbacks_non_tty_pick_and_kwin_geometry_throttle(self) -> None:
        import importlib.machinery
        import importlib.util
        from unittest import mock
        from freezer_doctor import reload_kwin_script_action, run_doctor
        from freezer_icons import TerminalCapabilities

        # 1) Fedora (qdbus-qt6) and Debian/Ubuntu (gdbus) pass doctor & KWin reload
        for tool_name, expected_bin in (("qdbus-qt6", "qdbus-qt6"), ("gdbus", "gdbus")):
            cmds: list[list[str]] = []

            def fake_run(cmd: list[str]) -> tuple[int, str, str]:
                cmds.append(cmd)
                return 0, "", ""

            ok, _msg = reload_kwin_script_action(
                run_cmd=fake_run,
                which=lambda name, t=tool_name: f"/usr/bin/{name}" if name in ("kwriteconfig6", t) else None,
            )
            self.assertTrue(ok)
            self.assertTrue(any(c[0] == expected_bin for c in cmds))

        with tempfile.TemporaryDirectory() as tmp:
            cg = Path(tmp) / "cgroup.controllers"
            cg.write_text("cpu io memory\n", encoding="utf-8")
            svc = Path(tmp) / "freezerctl.service"
            svc.write_text("[Unit]\n", encoding="utf-8")
            kwinrc = Path(tmp) / "kwinrc"
            kwinrc.write_text("[Plugins]\nfreezerctlEnabled=true\n", encoding="utf-8")
            cfg = Path(tmp) / "config.toml"
            cfg.write_text('trigger_mode = "unfocused"\nallowlist = ["firefox"]\n', encoding="utf-8")
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-firefox-101.scope")

            def fedora_which(name: str) -> str | None:
                if name == "qdbus6":
                    return None
                return f"/usr/bin/{name}"

            report = run_doctor(
                cfg_path=cfg,
                state_file=Path(tmp) / "state",
                probe_tty=False,
                detected_caps=TerminalCapabilities(protocol="kitty", truecolor=True, unicode=True),
                env={"XDG_SESSION_TYPE": "wayland", "KDE_SESSION_VERSION": "6", "XDG_CURRENT_DESKTOP": "KDE"},
                cgroup_controllers_path=cg,
                service_unit_path=svc,
                kwinrc_path=kwinrc,
                which=fedora_which,
                run_cmd=lambda cmd: (0, "active" if "is-active" in cmd else "enabled" if "is-enabled" in cmd else "freezerctl", ""),
                probe_gi=lambda: (True, "3.50"),
                probe_pillow=lambda: (True, "11.0"),
                fetch_daemon_status=lambda: {"paused": False, "dry_run": False, "trigger_mode": "unfocused", "active_profile": "default", "tracked_classes": [], "frozen_units": []},
                systemd_backend=backend,
                find_frozen_units=lambda: [],
                probe_tray=lambda: (True, 1, "OK"),
                probe_netlink=lambda: {1: (10, 0, "/tmp/x")},
                probe_become_monitor=lambda: (True, "OK"),
                probe_inhibitors=lambda: (True, True, 0),
                probe_power=lambda: PowerState(has_battery=False, on_battery=False, source="desktop"),
            )
            by_name = {c.name: c for c in report.checks}
            self.assertEqual(by_name["Core KDE/systemd tools"].status, "ok")
            self.assertIn("qdbus-qt6", by_name["Core KDE/systemd tools"].detail)

        # 2) cmd_pick exits cleanly with code 1 when kdialog is absent and no TTY is attached
        cli_path = REPO_ROOT / "src" / "freezerctl"
        loader = importlib.machinery.SourceFileLoader("freezerctl_pick_test", str(cli_path))
        spec = importlib.util.spec_from_loader("freezerctl_pick_test", loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)
        with tempfile.TemporaryDirectory() as tmp:
            fake_stdin = mock.Mock(isatty=lambda: False)
            fake_stdout = mock.Mock(isatty=lambda: False)
            with (
                mock.patch.object(cli_mod, "fetch_status_dict", return_value={"tracked_classes": []}),
                mock.patch.object(cli_mod, "_send_notification"),
                mock.patch.object(cli_mod.shutil, "which", return_value=None),
                mock.patch.object(cli_mod.sys, "stdin", fake_stdin),
                mock.patch.object(cli_mod.sys, "stdout", fake_stdout),
            ):
                rc = cli_mod.cmd_pick(Path(tmp) / "config.toml", Path(tmp) / "state", force_tui=False)
                self.assertEqual(rc, 1)

        # 3) KWin 6 script static assertions for drag throttle & restart resync
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("interactiveMoveResizeFinished", js)
        self.assertIn("win.move || win.resize", js)
        self.assertIn("sendVisibleWindows(true)", js)
        for deprecated in ("clientActivated", "clientAdded", "clientRemoved", "clientList"):
            self.assertNotIn(deprecated, js)

    def test_daemon_wake_filter_deduplication_and_session_lifecycle(self) -> None:
        import threading
        from unittest import mock
        import freezerctld

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon._wake_lock = threading.Lock()
        daemon._pending_wake_keys = set()

        def _msg(dest: str, iface: str, member: str, path: str = "/App") -> mock.Mock:
            m = mock.Mock()
            m.get_message_type.return_value = freezerctld.Gio.DBusMessageType.METHOD_CALL
            m.get_destination.return_value = dest
            m.get_interface.return_value = iface
            m.get_member.return_value = member
            m.get_path.return_value = path
            return m

        scheduled: list[tuple[str, str, str, str]] = []
        with mock.patch.object(
            freezerctld.GLib,
            "idle_add",
            side_effect=lambda _fn, d, i, m, p="": scheduled.append((d, i, m, p)) or 1,
        ):
            # Ignore self, org.freedesktop.DBus, and generic org.freedesktop.DBus.* calls
            daemon._on_wake_dbus_message(None, _msg(freezerctld.DBUS_NAME, "org.local.FreezerCTL", "GetStatus"), True)
            daemon._on_wake_dbus_message(None, _msg("org.freedesktop.DBus", "org.freedesktop.DBus", "ListNames"), True)
            daemon._on_wake_dbus_message(None, _msg(":1.99", "org.freedesktop.DBus.Properties", "Get", "/Random"), True)
            self.assertEqual(scheduled, [])

            # Allow Plasma System Tray / DBusMenu / MPRIS Properties & Introspectable wakes
            daemon._on_wake_dbus_message(
                None,
                _msg(":1.50", "org.freedesktop.DBus.Properties", "GetAll", "/StatusNotifierItem"),
                True,
            )
            daemon._on_wake_dbus_message(
                None,
                _msg(":1.51", "com.canonical.dbusmenu", "AboutToShow", "/MenuBar"),
                True,
            )
            daemon._on_wake_dbus_message(
                None,
                _msg(":1.52", "org.freedesktop.DBus.Properties", "GetAll", "/org/mpris/MediaPlayer2"),
                True,
            )
            self.assertEqual(len(scheduled), 3)
            daemon._pending_wake_keys.clear()
            scheduled.clear()

            # Deduplicate identical pending keys
            daemon._on_wake_dbus_message(None, _msg(":1.42", "org.freedesktop.Application", "Activate"), True)
            daemon._on_wake_dbus_message(None, _msg(":1.42", "org.freedesktop.Application", "Activate"), True)
            self.assertEqual(len(scheduled), 1)

            # Cap pending queue at 64 entries
            for idx in range(100):
                daemon._on_wake_dbus_message(
                    None, _msg(f":1.{idx + 100}", "org.freedesktop.Application", "Activate"), True
                )
            self.assertEqual(len(daemon._pending_wake_keys), 64)
            self.assertEqual(len(scheduled), 64)

        # Static checks for SIGHUP & set_exit_on_close(False)
        daemon_src = (REPO_ROOT / "src" / "freezerctld.py").read_text(encoding="utf-8")
        self.assertIn("signal.SIGHUP", daemon_src)
        self.assertGreaterEqual(daemon_src.count("set_exit_on_close(False)"), 3)

    def test_fuse_mount_guard_blocks_appimage_deadlock_and_busy_backoff_normalizes(self) -> None:
        from freezer_core import LinuxFuseMountInspector

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cg_root = root / "cgroup"
            proc_root = root / "proc"
            unit_cg = cg_root / "user.slice" / "app-mornye@abc12345.service"
            unit_cg.mkdir(parents=True)
            (unit_cg / "cgroup.procs").write_text("501\n502\n", encoding="utf-8")

            # Process 501 is the AppImage squashfuse helper holding /dev/fuse
            fd_501 = proc_root / "501" / "fd"
            fd_501.mkdir(parents=True)
            os.symlink("/dev/fuse", fd_501 / "3")

            # Process 502 is the GUI app without /dev/fuse
            fd_502 = proc_root / "502" / "fd"
            fd_502.mkdir(parents=True)
            os.symlink("/dev/null", fd_502 / "0")

            backend = FakeSystemdBackend()
            backend.register_app(502, "app-mornye@abc12345.service")
            backend.get_control_group = lambda u: "/user.slice/app-mornye@abc12345.service" if u == "app-mornye@abc12345.service" else None  # type: ignore[method-assign]
            backend.register_app(200, "app-kitty-200.scope")

            fuse_insp = LinuxFuseMountInspector(backend, cgroup_root=cg_root, proc_root=proc_root)
            self.assertTrue(fuse_insp.unit_hosts_fuse_mount("app-mornye@abc12345.service"))

            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=2,
                allowlist=("mornye",),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=False,
                dry_run=False,
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(root / "state"),
                scheduler=sched,
                fuse_inspector=fuse_insp,
            )
            ctrl.on_window_tracked(502, "mornye")
            ctrl.on_focus_changed(200, "kitty", False)
            sched.advance(2)

            # Must NOT freeze while /dev/fuse is hosted in-cgroup
            self.assertEqual(backend.freeze_calls, [])
            self.assertIn("FUSE", ctrl.postponed_units.get("app-mornye@abc12345.service", ""))

            # Settings menu exposes toggle_fuse and summary reflects FUSE guard status
            st_on = ctrl.get_status()
            self.assertTrue(st_on["skip_fuse_mounts"])
            items_on = _build_settings_items(st_on, guards_expanded=True, unicode_ok=False)
            fuse_row = next(r for r in items_on if r[3] == "toggle_fuse")
            self.assertEqual(fuse_row[0], "u")
            self.assertEqual(fuse_row[2], "ON")
            st_off = dict(st_on, skip_fuse_mounts=False)
            self.assertIn("FUSE", _format_guards_summary(st_off, unicode_ok=False)[0])

            # Disabling skip_fuse_mounts in config allows freezing even with /dev/fuse open
            ctrl.reload_config(dataclasses.replace(cfg, skip_fuse_mounts=False))
            sched.advance(2)
            self.assertEqual(backend.freeze_calls, ["app-mornye@abc12345.service"])
            ctrl.thaw_all("test_reset")
            backend.freeze_calls.clear()

            # Re-enabling skip_fuse_mounts protects again until /dev/fuse is closed
            ctrl.reload_config(dataclasses.replace(cfg, skip_fuse_mounts=True))
            sched.advance(2)
            self.assertEqual(backend.freeze_calls, [])
            os.unlink(fd_501 / "3")
            self.assertFalse(fuse_insp.unit_hosts_fuse_mount("app-mornye@abc12345.service"))
            sched.advance(5)
            self.assertEqual(backend.freeze_calls, ["app-mornye@abc12345.service"])

            # Verify numeric guard reason normalization backs off repeated CPU% postpones
            ctrl._postpone_unit("app-discord-1.scope", "discord", "CPU usage 106.7%")
            self.assertEqual(ctrl._postpone_streaks["app-discord-1.scope"], 0)
            ctrl._postpone_unit("app-discord-1.scope", "discord", "CPU usage 98.4%")
            self.assertEqual(ctrl._postpone_streaks["app-discord-1.scope"], 1)
            # Switching guard category resets streak for responsive recheck
            ctrl._postpone_unit("app-discord-1.scope", "discord", "disk write 250.0 KB/s")
            self.assertEqual(ctrl._postpone_streaks["app-discord-1.scope"], 0)

    def test_monitor_and_visible_windows_dbus_use_json_string_args(self) -> None:
        from unittest import mock
        import freezerctld

        # 1) Introspection must use string args (s) instead of array args (ai/as)
        #    because KWin 6 callDBus marshals JS arrays as D-Bus "av".
        iface = freezerctld.Gio.DBusNodeInfo.new_for_xml(freezerctld.INTROSPECTION_XML).interfaces[0]
        methods = {m.name: [a.signature for a in m.in_args] for m in iface.methods}
        self.assertEqual(methods["OnVisibleWindowsChanged"], ["s"])
        self.assertEqual(methods["OnMonitorStateChanged"], ["s", "s"])

        # 2) KWin script must pass JSON.stringify(...) for both calls.
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("JSON.stringify(sortedVisibleItems)", js)
        self.assertIn("JSON.stringify(sortedOtherMonItems)", js)
        self.assertIn("JSON.stringify(sortedFsClasses)", js)

        # 3) Daemon _on_method_call parses valid JSON arrays and rejects invalid payloads cleanly.
        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon.controller = mock.Mock()
        inv = mock.Mock()

        daemon._on_method_call(
            None, "", "/FreezerCTL", freezerctld.DBUS_IFACE,
            "OnVisibleWindowsChanged",
            freezerctld.GLib.Variant("(s)", ("[101, 202]",)),
            inv,
        )
        daemon.controller.on_visible_windows_changed.assert_called_once_with([101, 202])
        inv.return_value.assert_called_once_with(None)

        inv.reset_mock()
        daemon._on_method_call(
            None, "", "/FreezerCTL", freezerctld.DBUS_IFACE,
            "OnMonitorStateChanged",
            freezerctld.GLib.Variant("(ss)", ("[101]", '["librewolf", "dev.zed.Zed"]')),
            inv,
        )
        daemon.controller.on_monitor_state_changed.assert_called_once_with([101], ["librewolf", "dev.zed.Zed"])
        inv.return_value.assert_called_once_with(None)

        inv.reset_mock()
        daemon._on_method_call(
            None, "", "/FreezerCTL", freezerctld.DBUS_IFACE,
            "OnMonitorStateChanged",
            freezerctld.GLib.Variant("(ss)", ("[]", "[]")),
            inv,
        )
        daemon.controller.on_monitor_state_changed.assert_called_with([], [])
        inv.return_value.assert_called_once_with(None)

        inv.reset_mock()
        with mock.patch.object(freezerctld.LOGGER, "exception"):
            daemon._on_method_call(
                None, "", "/FreezerCTL", freezerctld.DBUS_IFACE,
                "OnVisibleWindowsChanged",
                freezerctld.GLib.Variant("(s)", ("{}",)),
                inv,
            )
        inv.return_dbus_error.assert_called_once()

if __name__ == "__main__":
    unittest.main(verbosity=2)
