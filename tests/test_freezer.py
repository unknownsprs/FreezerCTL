#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline automated tests for FreezerCTL.

Tests configuration parsing, hard-denylist enforcement, allowlist matching,
KWin Settings extra allowlist merging, audio stream detection, CPU/disk I/O
activity guards, download & inhibitor guards, fullscreen & unfocused state
transitions, dry-run mode, and failsafe state recovery without touching the
live desktop or systemd.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from freezer_core import (  # noqa: E402
    Config,
    FreezerController,
    InhibitorSnapshot,
    StateStore,
    UnitActivitySnapshot,
    evaluate_activity_busy,
    extract_blocking_logind_inhibitors,
    extract_powerdevil_inhibitors,
    extract_scope_slug,
    is_active_download_path,
    is_allowlisted,
    is_denylisted,
    is_freezable_app_unit_type,
    load_config,
    load_kwin_extra_allowlist,
    parse_cgroup_unit,
    parse_cpu_stat_usec,
    parse_extra_allowlist_csv,
    parse_pactl_active_audio_pids,
    parse_proc_io_bytes,
    parse_pw_dump_active_audio_pids,
)


class FakeSystemdBackend:
    """In-memory mock of systemd user D-Bus manager (never freezes real units)."""

    def __init__(self) -> None:
        self.pid_to_unit: dict[int, str] = {}
        self.can_freeze_map: dict[str, bool] = {}
        self.freezer_state: dict[str, str] = {}
        self.running_scopes: list[str] = []
        self.freeze_calls: list[str] = []
        self.thaw_calls: list[str] = []

    def register_app(
        self, pid: int, unit: str, can_freeze: bool = True, running_scope: bool = True
    ) -> None:
        self.pid_to_unit[pid] = unit
        self.can_freeze_map[unit] = can_freeze
        self.freezer_state.setdefault(unit, "running")
        if running_scope and is_freezable_app_unit_type(unit) and unit not in self.running_scopes:
            self.running_scopes.append(unit)

    def get_unit_by_pid(self, pid: int) -> str | None:
        return self.pid_to_unit.get(pid)

    def can_freeze(self, unit_name: str) -> bool:
        return self.can_freeze_map.get(unit_name, False)

    def get_freezer_state(self, unit_name: str) -> str:
        return self.freezer_state.get(unit_name, "not-found")

    def get_control_group(self, unit_name: str) -> str | None:
        return None

    def freeze_unit(self, unit_name: str) -> None:
        self.freeze_calls.append(unit_name)
        self.freezer_state[unit_name] = "frozen"

    def thaw_unit(self, unit_name: str) -> None:
        self.thaw_calls.append(unit_name)
        self.freezer_state[unit_name] = "running"

    def list_running_scopes(self) -> list[str]:
        return list(self.running_scopes)


class FakeAudioInspector:
    def __init__(self, active_pids: set[int] | None = None) -> None:
        self.active_pids: set[int] = set(active_pids or ())

    def get_active_audio_pids(self) -> set[int]:
        return set(self.active_pids)


class FakeActivityInspector:
    def __init__(self) -> None:
        self.snapshots: dict[str, list[UnitActivitySnapshot]] = {}

    def queue_snapshots(self, unit_name: str, items: list[UnitActivitySnapshot]) -> None:
        self.snapshots[unit_name] = list(items)

    def snapshot_unit(self, unit_name: str) -> UnitActivitySnapshot | None:
        q = self.snapshots.get(unit_name)
        if not q:
            return None
        if len(q) > 1:
            return q.pop(0)
        return q[0]


class FakeInhibitorInspector:
    def __init__(self) -> None:
        self.snapshot = InhibitorSnapshot()

    def get_inhibitors(self) -> InhibitorSnapshot:
        return self.snapshot


class FakeScheduler:
    """Deterministic fake clock & timer scheduler for testing debounce transitions."""

    def __init__(self) -> None:
        self.now: int = 0
        self._next_id: int = 1
        self._timers: dict[int, tuple[int, Callable[[], None]]] = {}

    def schedule(self, delay_seconds: int, callback: Callable[[], None]) -> int:
        handle = self._next_id
        self._next_id += 1
        self._timers[handle] = (self.now + delay_seconds, callback)
        return handle

    def cancel(self, handle: int) -> None:
        self._timers.pop(handle, None)

    def advance(self, seconds: int) -> None:
        self.now += seconds
        while True:
            due = [
                (fire_at, h, cb)
                for h, (fire_at, cb) in list(self._timers.items())
                if fire_at <= self.now
            ]
            if not due:
                break
            due.sort(key=lambda item: (item[0], item[1]))
            _, handle, cb = due[0]
            self._timers.pop(handle, None)
            cb()

    @property
    def active_count(self) -> int:
        return len(self._timers)


class TestConfigParsing(unittest.TestCase):
    def test_defaults_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(Path(tmp) / "nonexistent.toml")
            self.assertEqual(cfg.trigger_mode, "fullscreen")
            self.assertEqual(cfg.debounce_seconds, 5)
            self.assertTrue(cfg.skip_if_playing_audio)
            self.assertTrue(cfg.skip_if_busy)
            self.assertTrue(cfg.skip_if_inhibited)
            self.assertTrue(cfg.dry_run)
            self.assertEqual(cfg.allowlist, ())

    def test_valid_custom_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                'trigger_mode = "unfocused"\n'
                "debounce_seconds = 12\n"
                'allowlist = ["Discord", "Firefox", "firefox"]\n'
                "skip_if_playing_audio = false\n"
                "skip_if_busy = true\n"
                "busy_cpu_percent = 20.5\n"
                "busy_io_write_kbps = 256\n"
                "skip_if_inhibited = false\n"
                "dry_run = false\n",
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.trigger_mode, "unfocused")
            self.assertEqual(cfg.debounce_seconds, 12)
            self.assertEqual(cfg.allowlist, ("discord", "firefox"))
            self.assertFalse(cfg.skip_if_playing_audio)
            self.assertTrue(cfg.skip_if_busy)
            self.assertEqual(cfg.busy_cpu_percent, 20.5)
            self.assertEqual(cfg.busy_io_write_kbps, 256.0)
            self.assertFalse(cfg.skip_if_inhibited)
            self.assertFalse(cfg.dry_run)

    def test_invalid_trigger_mode_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('trigger_mode = "always"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path)

    def test_negative_debounce_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text("debounce_seconds = -1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(cfg_path)

    def test_example_config_file_parses_cleanly(self) -> None:
        cfg = load_config(REPO_ROOT / "config" / "config.toml.example")
        self.assertEqual(cfg.trigger_mode, "fullscreen")
        self.assertEqual(cfg.debounce_seconds, 5)
        self.assertTrue(cfg.dry_run)
        self.assertTrue(cfg.skip_if_playing_audio)
        self.assertTrue(cfg.skip_if_busy)
        self.assertTrue(cfg.skip_if_inhibited)
        self.assertEqual(cfg.allowlist, ())

    def test_kwinrc_extra_allowlist_parsing(self) -> None:
        self.assertEqual(
            parse_extra_allowlist_csv(" Spotify , telegram-desktop, spotify, "),
            ("spotify", "telegram-desktop"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_kwin_extra_allowlist(Path(tmp) / "kwinrc"), ())

            kwinrc = Path(tmp) / "kwinrc"
            kwinrc.write_text(
                "[Plugins]\n"
                "freezerctlEnabled=true\n"
                "[Weird$eSection]\n"
                "Key[$i]=value\n"
                "[Script-freezerctl]\n"
                "ExtraAllowlist=Spotify, thunderbird, zed\n"
                "[Other]\n"
                "ExtraAllowlist=ignored\n",
                encoding="utf-8",
            )
            self.assertEqual(
                load_kwin_extra_allowlist(kwinrc),
                ("spotify", "thunderbird", "zed"),
            )


class TestDenylistAndAllowlist(unittest.TestCase):
    def test_scope_slug_extraction(self) -> None:
        self.assertEqual(extract_scope_slug("app-discord-11523.scope"), "discord")
        self.assertEqual(
            extract_scope_slug("app-org.mozilla.firefox@9a8b7c.scope"), "org.mozilla.firefox"
        )
        self.assertEqual(
            extract_scope_slug("app-helium@329054ce04c44bf381fa3f6d8d213dd6.service"), "helium"
        )
        self.assertEqual(
            extract_scope_slug("app-flatpak-com.discordapp.Discord-444.scope"),
            "com.discordapp.discord",
        )
        self.assertEqual(extract_scope_slug(r"app-zed\x2deditor-42.scope"), "zed-editor")

    def test_hard_denylist_blocks_core_units_even_if_allowlisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(
                trigger_mode="fullscreen",
                debounce_seconds=1,
                allowlist=(
                    "plasma-shell",
                    "kwin_wayland",
                    "pipewire",
                    "wireplumber",
                    "dbus-broker",
                    "freezerctl",
                    "zed",
                    "systemd",
                    "discord",
                    "helium",
                    "helium-browser",
                    "zotero",
                ),
                dry_run=False,
            )
            controller = FreezerController(
                config=cfg,
                backend=FakeSystemdBackend(),
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=FakeScheduler(),
            )

            blocked_cases = [
                ("plasma-plasmashell.service", "plasmashell"),
                ("app-plasma-discover-123.scope", "plasma-discover"),
                ("plasma-kwin_wayland.service", "kwin_wayland"),
                ("app-kwin-99.scope", "kwin"),
                ("pipewire.service", "pipewire"),
                ("app-pipewire-22.scope", "pipewire"),
                ("wireplumber.service", "wireplumber"),
                ("dbus-broker.service", "dbus"),
                ("freezerctl.service", "freezerctl"),
                ("app-freezerctl-555.scope", "freezerctl"),
                ("systemd-journald.service", "systemd"),
                ("init.scope", "init"),
                ("app-discord-123.service", "discord"),
            ]
            for unit, cls in blocked_cases:
                self.assertFalse(
                    controller.is_unit_eligible(unit, cls),
                    f"Expected ({unit}, {cls}) to be blocked!",
                )

            self.assertTrue(controller.is_unit_eligible("app-discord-11523.scope", "discord"))
            self.assertTrue(
                controller.is_unit_eligible("app-discord@autostart.service", "discord")
            )
            self.assertTrue(
                controller.is_unit_eligible(
                    "app-helium@329054ce04c44bf381fa3f6d8d213dd6.service", "helium-browser"
                )
            )
            self.assertTrue(
                controller.is_unit_eligible("app-zotero@abcdef1234567890.service", "")
            )
            self.assertFalse(is_denylisted("app-zed-555.scope", "dev.zed.Zed"))
            self.assertTrue(controller.is_unit_eligible("app-zed-555.scope", "zed"))
            self.assertTrue(is_denylisted("freezerctl.service", "freezerctl"))
            self.assertTrue(is_allowlisted("org.mozilla.firefox", ("firefox",)))
            self.assertFalse(is_allowlisted("steam", ("discord", "firefox")))


class TestParsersAndSafeguards(unittest.TestCase):
    def test_parse_cgroup_unit(self) -> None:
        sample = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-discord-11523.scope\n"
        self.assertEqual(parse_cgroup_unit(sample, uid=1000), "app-discord-11523.scope")
        kde_service = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-helium@329054ce04c44bf381fa3f6d8d213dd6.service\n"
        self.assertEqual(
            parse_cgroup_unit(kde_service, uid=1000),
            "app-helium@329054ce04c44bf381fa3f6d8d213dd6.service",
        )
        self.assertIsNone(parse_cgroup_unit("0::/system.slice/sshd.service\n", uid=1000))

    def test_cpu_io_and_download_parsers(self) -> None:
        self.assertEqual(parse_cpu_stat_usec("usage_usec 1764264251\nuser_usec 10\n"), 1764264251)
        self.assertEqual(
            parse_proc_io_bytes("rchar: 100\nread_bytes: 4096\nwrite_bytes: 819200\n"),
            (4096, 819200),
        )
        self.assertTrue(is_active_download_path("/home/u/Downloads/arch.iso.part"))
        self.assertTrue(is_active_download_path("/home/u/Downloads/file.crdownload"))
        self.assertFalse(is_active_download_path("/home/u/Downloads/arch.iso.part (deleted)"))
        self.assertFalse(is_active_download_path("/home/u/Documents/notes.txt"))

    def test_evaluate_activity_busy(self) -> None:
        t0 = UnitActivitySnapshot(timestamp=10.0, cpu_usec=1_000_000, write_bytes=0, read_bytes=0)
        # Active download file triggers immediately
        dl = UnitActivitySnapshot(
            timestamp=15.0,
            cpu_usec=1_050_000,
            write_bytes=1024,
            read_bytes=0,
            active_download_files=("bigfile.iso.part",),
        )
        self.assertIn("active download", evaluate_activity_busy(t0, dl, busy_cpu_percent=15.0, busy_io_write_kbps=128.0) or "")

        # High disk write (2 MB over 5s = ~409 KB/s >= 128 KB/s)
        disk_busy = UnitActivitySnapshot(
            timestamp=15.0, cpu_usec=1_050_000, write_bytes=2 * 1024 * 1024, read_bytes=0
        )
        self.assertIn("disk write", evaluate_activity_busy(t0, disk_busy, busy_cpu_percent=15.0, busy_io_write_kbps=128.0) or "")

        # High CPU (2.0s CPU over 5.0s wall = 40% >= 15%)
        cpu_busy = UnitActivitySnapshot(
            timestamp=15.0, cpu_usec=3_000_000, write_bytes=0, read_bytes=0
        )
        self.assertIn("CPU usage", evaluate_activity_busy(t0, cpu_busy, busy_cpu_percent=15.0, busy_io_write_kbps=128.0) or "")

        # Idle (1% CPU, 1 KB/s write)
        idle = UnitActivitySnapshot(
            timestamp=15.0, cpu_usec=1_050_000, write_bytes=5120, read_bytes=0
        )
        self.assertIsNone(evaluate_activity_busy(t0, idle, busy_cpu_percent=15.0, busy_io_write_kbps=128.0))

    def test_inhibitor_parsers(self) -> None:
        raw_logind = [
            # Discord's permanent 'delay' lock must NOT block freezing
            ("sleep", "Discord", "Application cleanup before suspend", "delay", 1000, 11523),
            # Active 'block' lock MUST protect the app
            ("idle:sleep", "librewolf", "Downloading file", "block", 1000, 22222),
            # Another user's lock is ignored
            ("sleep", "root-task", "Backup", "block", 0, 999),
        ]
        parsed = extract_blocking_logind_inhibitors(raw_logind, target_uid=1000)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][0], 22222)
        self.assertEqual(parsed[0][1], "librewolf")

        pd = extract_powerdevil_inhibitors([["/usr/lib/librewolf/librewolf", "Playing video"]])
        self.assertIn("librewolf", pd)
        self.assertIn("Playing video", pd["librewolf"])

    def test_parse_pw_dump_active_audio_pids(self) -> None:
        pw_json = json.dumps(
            [
                {
                    "id": 10,
                    "type": "PipeWire:Interface:Client",
                    "info": {"props": {"application.process.id": "2001"}},
                },
                {
                    "id": 20,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "running",
                        "props": {
                            "media.class": "Stream/Output/Audio",
                            "client.id": 10,
                        },
                    },
                },
                {
                    "id": 21,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "running",
                        "props": {
                            "media.class": "Stream/Input/Audio",
                            "application.process.id": 3002,
                        },
                    },
                },
                {
                    "id": 22,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "suspended",
                        "props": {
                            "media.class": "Stream/Output/Audio",
                            "application.process.id": 4003,
                        },
                    },
                },
            ]
        )
        self.assertEqual(parse_pw_dump_active_audio_pids(pw_json), {2001, 3002})

    def test_parse_pactl_active_audio_pids(self) -> None:
        pactl_json = json.dumps(
            [
                {"corked": False, "properties": {"application.process.id": "5001"}},
                {"corked": True, "properties": {"application.process.id": "5002"}},
            ]
        )
        self.assertEqual(parse_pactl_active_audio_pids(pactl_json), {5001})


class TestStateTransitions(unittest.TestCase):
    def _make_env(
        self,
        *,
        trigger_mode: str = "fullscreen",
        debounce_seconds: int = 5,
        dry_run: bool = True,
        skip_audio: bool = True,
        skip_busy: bool = True,
        skip_inhibited: bool = True,
    ) -> tuple[
        FreezerController,
        FakeSystemdBackend,
        FakeAudioInspector,
        FakeActivityInspector,
        FakeInhibitorInspector,
        FakeScheduler,
        StateStore,
    ]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = Config(
            trigger_mode=trigger_mode,
            debounce_seconds=debounce_seconds,
            allowlist=("discord", "firefox", "librewolf"),
            skip_if_playing_audio=skip_audio,
            skip_if_busy=skip_busy,
            skip_if_inhibited=skip_inhibited,
            dry_run=dry_run,
        )
        backend = FakeSystemdBackend()
        audio = FakeAudioInspector()
        activity = FakeActivityInspector()
        inhibitors = FakeInhibitorInspector()
        scheduler = FakeScheduler()
        state_store = StateStore(Path(tmp.name) / "freezerctl.state")
        ctrl = FreezerController(
            cfg,
            backend,
            audio,
            state_store,
            scheduler,
            activity_inspector=activity,
            inhibitor_inspector=inhibitors,
        )
        return ctrl, backend, audio, activity, inhibitors, scheduler, state_store

    def test_dry_run_fullscreen_never_calls_systemd_freeze(self) -> None:
        ctrl, backend, _, _, _, scheduler, state_store = self._make_env(
            trigger_mode="fullscreen", debounce_seconds=5, dry_run=True
        )
        backend.register_app(100, "app-discord-100.scope")
        backend.register_app(200, "app-game-200.scope")

        ctrl.on_window_tracked(100, "discord")
        ctrl.on_focus_changed(200, "steam_app_1234", is_fullscreen=True)

        scheduler.advance(4)
        self.assertEqual(ctrl.dry_run_frozen_units, set())

        scheduler.advance(1)
        self.assertEqual(ctrl.dry_run_frozen_units, {"app-discord-100.scope"})
        self.assertEqual(ctrl.frozen_units, set())
        self.assertEqual(backend.freeze_calls, [])
        self.assertEqual(state_store.load(), set())

        ctrl.on_focus_changed(200, "steam_app_1234", is_fullscreen=False)
        self.assertEqual(ctrl.dry_run_frozen_units, set())
        self.assertEqual(backend.thaw_calls, [])

    def test_real_fullscreen_debounce_immediate_thaw_and_audio_retry(self) -> None:
        ctrl, backend, audio, _, _, scheduler, state_store = self._make_env(
            trigger_mode="fullscreen", debounce_seconds=5, dry_run=False, skip_audio=True
        )
        backend.register_app(100, "app-discord-100.scope")
        backend.register_app(110, "app-firefox-110.scope")
        backend.register_app(111, "app-firefox-110.scope")
        backend.register_app(200, "app-game-200.scope")

        audio.active_pids.add(111)

        ctrl.on_window_tracked(100, "discord")
        ctrl.on_window_tracked(110, "firefox")
        ctrl.on_focus_changed(200, "steam_app_1234", is_fullscreen=True)

        scheduler.advance(5)
        self.assertEqual(backend.freeze_calls, ["app-discord-100.scope"])
        self.assertIn("app-firefox-110.scope", ctrl.postponed_units)

        # Once audio stops, postponed Firefox freezes automatically on retry
        audio.active_pids.clear()
        scheduler.advance(5)
        self.assertEqual(
            backend.freeze_calls, ["app-discord-100.scope", "app-firefox-110.scope"]
        )
        self.assertEqual(ctrl.postponed_units, {})

        # Immediate thaw when focusing Discord directly (0s delay)
        ctrl.on_focus_changed(100, "discord", is_fullscreen=False)
        self.assertEqual(
            set(backend.thaw_calls), {"app-discord-100.scope", "app-firefox-110.scope"}
        )
        self.assertEqual(ctrl.frozen_units, set())
        self.assertEqual(state_store.load(), set())

    def test_busy_disk_write_and_inhibitor_postpone_until_idle(self) -> None:
        ctrl, backend, _, activity, inhibitors, scheduler, _ = self._make_env(
            trigger_mode="unfocused", debounce_seconds=5, dry_run=False
        )
        lw_unit = "app-librewolf@329054ce04c44bf381fa3f6d8d213dd6.service"
        backend.register_app(210, lw_unit)
        backend.register_app(300, "app-kitty-300.scope")

        # Queue snapshots: baseline -> busy saving/writing 5 MB -> idle
        activity.queue_snapshots(
            lw_unit,
            [
                UnitActivitySnapshot(timestamp=0.0, cpu_usec=100_000, write_bytes=0, read_bytes=0),
                UnitActivitySnapshot(
                    timestamp=5.0,
                    cpu_usec=200_000,
                    write_bytes=5 * 1024 * 1024,
                    read_bytes=0,
                ),
                UnitActivitySnapshot(
                    timestamp=10.0,
                    cpu_usec=220_000,
                    write_bytes=5 * 1024 * 1024 + 4096,
                    read_bytes=0,
                ),
            ],
        )

        # Also hold an inhibitor initially
        inhibitors.snapshot = InhibitorSnapshot(
            blocking_pids={210: "logind block (sleep): Saving large file"}
        )

        ctrl.on_focus_changed(210, "librewolf", is_fullscreen=False)
        ctrl.on_focus_changed(300, "kitty", is_fullscreen=False)

        # At t+5s: blocked by inhibitor -> postponed, NOT frozen
        scheduler.advance(5)
        self.assertEqual(backend.freeze_calls, [])
        self.assertIn("logind block", ctrl.postponed_units.get(lw_unit, ""))

        # Release inhibitor, but disk write is still active -> postponed for disk write
        inhibitors.snapshot = InhibitorSnapshot()
        # Reset clean 2-step sequence: baseline (t=5) -> heavy write (t=10) -> idle (t=15)
        activity.queue_snapshots(
            lw_unit,
            [
                UnitActivitySnapshot(timestamp=5.0, cpu_usec=0, write_bytes=0, read_bytes=0),
                UnitActivitySnapshot(
                    timestamp=10.0, cpu_usec=0, write_bytes=4 * 1024 * 1024, read_bytes=0
                ),
                UnitActivitySnapshot(
                    timestamp=15.0, cpu_usec=10_000, write_bytes=4 * 1024 * 1024, read_bytes=0
                ),
            ],
        )
        ctrl._capture_activity_baseline(lw_unit)

        scheduler.advance(5)
        self.assertEqual(backend.freeze_calls, [])
        self.assertIn("disk write", ctrl.postponed_units.get(lw_unit, ""))

        # Next retry at t+15s: idle -> freezes cleanly!
        scheduler.advance(5)
        self.assertEqual(backend.freeze_calls, [lw_unit])
        self.assertEqual(ctrl.postponed_units, {})

    def test_kwin_extra_allowlist_merges_respects_denylist_and_thaws_on_removal(self) -> None:
        ctrl, backend, _, _, _, scheduler, _ = self._make_env(
            trigger_mode="fullscreen", debounce_seconds=2, dry_run=False
        )
        backend.register_app(100, "app-spotify-100.scope")
        backend.register_app(101, "app-kwin-101.scope")
        backend.register_app(200, "app-game-200.scope")

        ctrl.on_window_tracked(100, "spotify")
        ctrl.on_window_tracked(101, "kwin_wayland")

        ctrl.set_extra_allowlist("Spotify, kwin_wayland")
        self.assertIn("spotify", ctrl.effective_allowlist)
        self.assertFalse(ctrl.is_unit_eligible("app-kwin-101.scope", "kwin_wayland"))

        ctrl.on_focus_changed(200, "steam_app_999", is_fullscreen=True)
        scheduler.advance(2)
        self.assertEqual(backend.freeze_calls, ["app-spotify-100.scope"])

        ctrl.set_extra_allowlist("")
        self.assertEqual(backend.thaw_calls, ["app-spotify-100.scope"])
        self.assertEqual(ctrl.frozen_units, set())

    def test_unfocused_mode_debounce_cancel_and_multiwindow_scope(self) -> None:
        ctrl, backend, _, _, _, scheduler, _ = self._make_env(
            trigger_mode="unfocused", debounce_seconds=5, dry_run=False
        )
        backend.register_app(110, "app-firefox-110.scope")
        backend.register_app(112, "app-firefox-110.scope")
        backend.register_app(300, "app-kitty-300.scope")

        ctrl.on_focus_changed(110, "firefox", is_fullscreen=False)
        ctrl.on_focus_changed(112, "firefox", is_fullscreen=False)
        scheduler.advance(10)
        self.assertEqual(backend.freeze_calls, [])

        ctrl.on_focus_changed(300, "kitty", is_fullscreen=False)
        scheduler.advance(3)
        ctrl.on_focus_changed(110, "firefox", is_fullscreen=False)
        scheduler.advance(10)
        self.assertEqual(backend.freeze_calls, [])

        ctrl.on_focus_changed(300, "kitty", is_fullscreen=False)
        scheduler.advance(5)
        self.assertEqual(backend.freeze_calls, ["app-firefox-110.scope"])

        self.assertTrue(ctrl.toggle_paused())
        self.assertEqual(backend.thaw_calls, ["app-firefox-110.scope"])
        self.assertEqual(ctrl.frozen_units, set())

    def test_can_freeze_false_and_crash_state_failsafe(self) -> None:
        ctrl, backend, _, _, _, scheduler, state_store = self._make_env(
            trigger_mode="fullscreen", debounce_seconds=2, dry_run=False
        )
        backend.register_app(100, "app-discord-100.scope", can_freeze=False)
        backend.register_app(200, "app-game-200.scope")
        ctrl.on_window_tracked(100, "discord")
        ctrl.on_focus_changed(200, "mpv", is_fullscreen=True)
        scheduler.advance(2)
        self.assertEqual(backend.freeze_calls, [])

        state_store.save({"app-stale-999.scope"})
        thawed = ctrl.thaw_all("crash_recovery")
        self.assertEqual(thawed, ["app-stale-999.scope"])
        self.assertEqual(backend.thaw_calls, ["app-stale-999.scope"])
        self.assertEqual(state_store.load(), set())


class TestPackagingArtifacts(unittest.TestCase):
    def test_kwin_metadata_json_valid(self) -> None:
        meta = json.loads((REPO_ROOT / "kwin-script" / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["KPackageStructure"], "KWin/Script")
        self.assertEqual(meta["X-Plasma-API"], "javascript")
        self.assertEqual(meta["KPlugin"]["License"], "GPL-3.0-or-later")
        self.assertEqual(
            meta["X-KDE-ConfigModule"], "kwin/effects/configs/kcm_kwin4_genericscripted"
        )
        self.assertEqual(meta["KPlugin"]["Id"], "freezerctl")

    def test_kwin_config_xml_and_ui_valid(self) -> None:
        kcfg = ET.parse(REPO_ROOT / "kwin-script" / "contents" / "config" / "main.xml").getroot()
        entries = [el.attrib.get("name") for el in kcfg.iter() if el.tag.endswith("entry")]
        self.assertIn("ExtraAllowlist", entries)

        ui = ET.parse(REPO_ROOT / "kwin-script" / "contents" / "ui" / "config.ui").getroot()
        widget_names = [el.attrib.get("name") for el in ui.iter("widget")]
        self.assertIn("kcfg_ExtraAllowlist", widget_names)

    def test_kwin_script_has_no_deprecated_plasma5_apis(self) -> None:
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(
            encoding="utf-8"
        )
        for deprecated in ("clientActivated", "clientAdded", "clientRemoved", "clientList"):
            self.assertNotIn(deprecated, js)
        self.assertIn("workspace.windowActivated", js)
        self.assertIn("OnFocusChanged", js)
        self.assertIn("SetExtraAllowlist", js)


class TestAppPickerAndConfigEditor(unittest.TestCase):
    def test_discover_selectable_apps_filters_denylisted_and_orders_selected(self) -> None:
        from freezer_tui import discover_selectable_apps

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "librewolf.desktop").write_text(
                "[Desktop Entry]\nName=LibreWolf\nStartupWMClass=librewolf\nCategories=Network;WebBrowser;\n",
                encoding="utf-8",
            )
            (d / "zed.desktop").write_text(
                "[Desktop Entry]\nName=Zed\nStartupWMClass=dev.zed.Zed\nCategories=Development;\n",
                encoding="utf-8",
            )
            (d / "plasmashell.desktop").write_text(
                "[Desktop Entry]\nName=Plasma\nStartupWMClass=org.kde.plasmashell\nCategories=System;\n",
                encoding="utf-8",
            )
            (d / "hidden.desktop").write_text(
                "[Desktop Entry]\nName=HiddenApp\nNoDisplay=true\n",
                encoding="utf-8",
            )
            (d / "btop.desktop").write_text(
                "[Desktop Entry]\nName=btop\nCategories=System;ConsoleOnly;\n",
                encoding="utf-8",
            )
            apps = discover_selectable_apps(
                current_allowlist=("discord",),
                tracked_classes=["librewolf", "dev.zed.Zed", "org.kde.plasmashell"],
                desktop_dirs=[d],
            )
            classes = [a.resource_class for a in apps]
            self.assertEqual(classes[0], "discord")
            self.assertIn("librewolf", classes)
            self.assertIn("dev.zed.zed", classes)
            self.assertNotIn("org.kde.plasmashell", classes)
            self.assertNotIn("hidden", classes)
            self.assertNotIn("btop", classes)
            lw = next(a for a in apps if a.resource_class == "librewolf")
            self.assertTrue(lw.running)
            self.assertFalse(lw.selected)

    def test_save_allowlist_and_set_config_key_preserve_comments(self) -> None:
        from freezer_tui import save_allowlist_to_config, set_config_key

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                "# Top comment\n"
                "trigger_mode = \"fullscreen\"\n"
                "debounce_seconds = 5\n"
                "allowlist = [\n  \"discord\",\n]\n"
                "dry_run = true\n",
                encoding="utf-8",
            )
            save_allowlist_to_config(cfg_path, ["LibreWolf", "discord", "librewolf"])
            set_config_key(cfg_path, "trigger_mode", "unfocused")
            set_config_key(cfg_path, "dry_run", False)
            set_config_key(cfg_path, "skip_if_busy", True)

            raw = cfg_path.read_text(encoding="utf-8")
            self.assertIn("# Top comment", raw)
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.allowlist, ("librewolf", "discord"))
            self.assertEqual(cfg.trigger_mode, "unfocused")
            self.assertFalse(cfg.dry_run)
            self.assertTrue(cfg.skip_if_busy)




class TestModernTuiAndIcons(unittest.TestCase):
    def test_terminal_capability_detection_heuristics(self) -> None:
        from freezer_icons import detect_terminal_capabilities

        kitty_caps = detect_terminal_capabilities(
            {"TERM": "xterm-kitty", "KITTY_WINDOW_ID": "1", "LANG": "en_US.UTF-8"},
            probe_tty=False,
        )
        self.assertEqual(kitty_caps.protocol, "kitty")
        self.assertTrue(kitty_caps.has_graphics)
        self.assertTrue(kitty_caps.truecolor)

        disabled_caps = detect_terminal_capabilities(
            {"TERM": "xterm-kitty", "KITTY_WINDOW_ID": "1"},
            probe_tty=False,
            disable_graphics=True,
        )
        self.assertEqual(disabled_caps.protocol, "none")
        self.assertFalse(disabled_caps.has_graphics)

        tmux_caps = detect_terminal_capabilities(
            {"TERM": "tmux-256color", "TMUX": "/tmp/tmux-1000/default,1,0", "KITTY_WINDOW_ID": "1"},
            probe_tty=False,
        )
        self.assertEqual(tmux_caps.protocol, "none")

        dumb_caps = detect_terminal_capabilities({"TERM": "dumb"}, probe_tty=False)
        self.assertEqual(dumb_caps.protocol, "none")

    def test_icon_resolver_and_desktop_icon_parsing(self) -> None:
        from freezer_icons import IconResolver
        from freezer_tui import discover_selectable_apps

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "applications"
            app_dir.mkdir()
            (app_dir / "librewolf.desktop").write_text(
                "[Desktop Entry]\nName=LibreWolf\nIcon=librewolf\nStartupWMClass=librewolf\nCategories=Network;\n",
                encoding="utf-8",
            )
            icon_dir = root / "icons" / "hicolor" / "64x64" / "apps"
            icon_dir.mkdir(parents=True)
            icon_file = icon_dir / "librewolf.png"
            icon_file.write_bytes(b"\x89PNG\r\n\x1a\n")

            apps = discover_selectable_apps((), desktop_dirs=[app_dir])
            self.assertEqual(len(apps), 1)
            self.assertEqual(apps[0].icon_name, "librewolf")

            resolver = IconResolver(icon_roots=[root / "icons"], pixmap_dirs=[], active_theme="breeze")
            self.assertEqual(resolver.resolve("librewolf"), icon_file)
            self.assertIsNone(resolver.resolve("definitely-nonexistent-icon-xyz"))

    def test_compute_scroll_window_handles_small_viewports(self) -> None:
        from freezer_tui import compute_scroll_window

        # Scrolling down pushes scroll offset cleanly
        cur, scr = compute_scroll_window(total=13, cursor=8, scroll=0, viewport_height=5)
        self.assertEqual((cur, scr), (8, 4))

        # Scrolling up pulls scroll offset back
        cur, scr = compute_scroll_window(total=13, cursor=2, scroll=6, viewport_height=5)
        self.assertEqual((cur, scr), (2, 2))

        # List shrinking clamps cursor and scroll safely
        cur, scr = compute_scroll_window(total=3, cursor=10, scroll=8, viewport_height=5)
        self.assertEqual((cur, scr), (2, 0))

        # Empty list returns (0, 0)
        self.assertEqual(compute_scroll_window(total=0, cursor=3, scroll=2, viewport_height=4), (0, 0))

    def test_build_tracked_unit_items_and_single_unit_thaw(self) -> None:
        from freezer_tui import build_tracked_unit_items

        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-librewolf@abcd1234.service")
            backend.register_app(102, "app-discord-5555.scope")
            backend.register_app(200, "app-kitty-9999.scope")
            scheduler = FakeScheduler()
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=5,
                allowlist=("librewolf", "discord"),
                skip_if_playing_audio=True,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            audio = FakeAudioInspector(active_pids={102})
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=audio,
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )

            ctrl.on_window_tracked(101, "librewolf")
            ctrl.on_window_tracked(102, "discord")
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(5)

            status = ctrl.get_status()
            self.assertEqual(len(status["frozen_units"]), 1)
            self.assertEqual(status["frozen_units"][0]["resource_class"], "librewolf")
            self.assertIn("app-discord-5555.scope", status["postponed_units"])
            self.assertEqual(status["unit_classes"]["app-discord-5555.scope"], "discord")

            items = build_tracked_unit_items(
                status,
                desktop_map={
                    "librewolf": ("LibreWolf", "librewolf"),
                    "discord": ("Discord", "discord"),
                },
            )
            by_kind = {it.kind: it for it in items}
            self.assertEqual(by_kind["frozen"].display_name, "LibreWolf")
            self.assertEqual(by_kind["frozen"].icon_name, "librewolf")
            self.assertEqual(by_kind["postponed"].display_name, "Discord")
            self.assertIn("audio", by_kind["postponed"].detail)

            # Single-unit thaw thaws only librewolf cleanly
            self.assertTrue(ctrl.thaw_unit_by_name("app-librewolf@abcd1234.service"))
            self.assertNotIn("app-librewolf@abcd1234.service", ctrl.frozen_units)
            self.assertEqual(backend.freezer_state["app-librewolf@abcd1234.service"], "running")
            self.assertFalse(ctrl.thaw_unit_by_name("app-nonexistent-1.scope"))

    def test_freeze_now_respects_mode_pause_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-librewolf@abcd1234.service")
            backend.register_app(102, "app-discord-5555.scope")
            backend.register_app(200, "app-kitty-9999.scope")
            scheduler = FakeScheduler()
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=10,
                allowlist=("librewolf", "discord"),
                skip_if_playing_audio=True,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            audio = FakeAudioInspector(active_pids={102})
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=audio,
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "librewolf")
            ctrl.on_window_tracked(102, "discord")
            ctrl.on_focus_changed(200, "kitty", False)

            # Before debounce fires, freeze_now() freezes librewolf immediately & postpones discord
            res = ctrl.freeze_now()
            self.assertTrue(res["ok"])
            self.assertEqual(res["frozen"], ["app-librewolf@abcd1234.service"])
            self.assertIn("app-discord-5555.scope", res["postponed"])

            # Paused blocks freeze_now
            ctrl.toggle_paused()
            res_paused = ctrl.freeze_now()
            self.assertFalse(res_paused["ok"])
            self.assertEqual(res_paused["reason"], "paused")

            # Fullscreen mode blocks freeze_now when not fullscreen
            ctrl.toggle_paused()
            ctrl.reload_config(
                Config(
                    trigger_mode="fullscreen",
                    debounce_seconds=10,
                    allowlist=("librewolf",),
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    dry_run=False,
                )
            )
            res_fs = ctrl.freeze_now()
            self.assertFalse(res_fs["ok"])
            self.assertEqual(res_fs["reason"], "not_fullscreen")

    def test_debounce_cycle_friendly_names_guards_and_display_width(self) -> None:
        from freezer_tui import (
            _format_guards_summary,
            cycle_debounce_seconds,
            display_width,
            format_friendly_app_name,
        )

        self.assertEqual(cycle_debounce_seconds(3), 5)
        self.assertEqual(cycle_debounce_seconds(5), 10)
        self.assertEqual(cycle_debounce_seconds(10), 15)
        self.assertEqual(cycle_debounce_seconds(15), 3)
        self.assertEqual(cycle_debounce_seconds(7), 10)

        dmap = {"com.calibre_ebook.calibre": ("Calibre", "calibre")}
        self.assertEqual(format_friendly_app_name("com.calibre_ebook.calibre", dmap), "Calibre")
        self.assertEqual(format_friendly_app_name("org.localsend.localsend_app", {}), "localsend")
        self.assertEqual(format_friendly_app_name("md.obsidian.obsidian", {}), "obsidian")

        self.assertEqual(
            _format_guards_summary(
                {"skip_if_playing_audio": True, "skip_if_busy": True, "skip_if_inhibited": True},
                unicode_ok=True,
            ),
            ("✓", "ok"),
        )
        txt, tone = _format_guards_summary(
            {"skip_if_playing_audio": False, "skip_if_busy": True, "skip_if_inhibited": True},
            unicode_ok=True,
        )
        self.assertEqual(tone, "warn")
        self.assertIn("Audio", txt)
        self.assertEqual(
            _format_guards_summary(
                {"skip_if_playing_audio": False, "skip_if_busy": False, "skip_if_inhibited": False},
                unicode_ok=True,
            ),
            ("✕ All off", "err"),
        )

        # Wide emoji occupies 2 terminal columns
        self.assertEqual(display_width("⏳ POSTPONED"), 12)
        self.assertEqual(display_width("Discord"), 7)

    def test_512px_icon_lookup_trimming_and_dynamic_cell_box(self) -> None:
        from freezer_icons import IconResolver, _trim_and_resize_rgba, compute_icon_cell_box

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            icon_dir = root / "icons" / "hicolor" / "512x512" / "apps"
            icon_dir.mkdir(parents=True)
            obs = icon_dir / "obsidian.png"
            obs.write_bytes(b"\x89PNG\r\n\x1a\n")
            resolver = IconResolver(icon_roots=[root / "icons"], pixmap_dirs=[], active_theme="breeze")
            self.assertEqual(resolver.resolve("obsidian"), obs)

        # Wide icon stays wider than tall, capped inside max box
        cols, rows = compute_icon_cell_box(128, 64, max_cols=10, max_rows=4, cell_aspect=0.5)
        self.assertLessEqual(cols, 10)
        self.assertLessEqual(rows, 4)
        self.assertGreater(cols, rows)

        # Trimming removes empty transparent margins when Pillow is installed
        try:
            import io
            from PIL import Image

            padded = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
            for x in range(25, 75):
                for y in range(30, 70):
                    padded.putpixel((x, y), (80, 200, 255, 255))
            buf = io.BytesIO()
            padded.save(buf, format="PNG")
            res = _trim_and_resize_rgba(buf.getvalue(), max_px=100)
            self.assertIsNotNone(res)
            assert res is not None
            _, w, h = res
            self.assertEqual((w, h), (50, 40))
        except ImportError:
            pass

    def test_per_app_trigger_modes_mixed_unfocused_and_fullscreen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backend = FakeSystemdBackend()
            backend.register_app(101, "app-librewolf@abcd1234.service")
            backend.register_app(102, "app-discord-5555.scope")
            backend.register_app(200, "app-kitty-9999.scope")
            backend.register_app(300, "app-steam_game-8888.scope")
            scheduler = FakeScheduler()
            cfg = Config(
                trigger_mode="unfocused",
                debounce_seconds=5,
                allowlist=("librewolf", "discord"),
                app_modes=(("discord", "fullscreen"),),
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                dry_run=False,
            )
            ctrl = FreezerController(
                config=cfg,
                backend=backend,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=scheduler,
            )
            ctrl.on_window_tracked(101, "librewolf")
            ctrl.on_window_tracked(102, "discord")

            # 1. Normal desktop (not fullscreen): librewolf freezes, discord stays awake!
            ctrl.on_focus_changed(200, "kitty", False)
            scheduler.advance(5)
            self.assertIn("app-librewolf@abcd1234.service", ctrl.frozen_units)
            self.assertNotIn("app-discord-5555.scope", ctrl.frozen_units)

            # 2. Enter fullscreen game: discord now freezes after debounce too!
            ctrl.on_focus_changed(300, "steam_game", True)
            scheduler.advance(5)
            self.assertIn("app-librewolf@abcd1234.service", ctrl.frozen_units)
            self.assertIn("app-discord-5555.scope", ctrl.frozen_units)

            # 3. Exit fullscreen back to kitty: discord thaws immediately, librewolf stays frozen!
            ctrl.on_focus_changed(200, "kitty", False)
            self.assertNotIn("app-discord-5555.scope", ctrl.frozen_units)
            self.assertIn("app-librewolf@abcd1234.service", ctrl.frozen_units)

            # 4. Freeze Now while not fullscreen does NOT freeze fullscreen-only discord
            res = ctrl.freeze_now()
            self.assertTrue(res["ok"])
            self.assertEqual(res["frozen"], [])
            self.assertNotIn("app-discord-5555.scope", ctrl.frozen_units)

    def test_save_allowlist_and_app_modes_toml_scoping(self) -> None:
        from freezer_tui import cycle_app_mode, save_allowlist_and_modes_to_config, set_config_key

        self.assertEqual(cycle_app_mode(""), "fullscreen")
        self.assertEqual(cycle_app_mode("fullscreen"), "unfocused")
        self.assertEqual(cycle_app_mode("unfocused"), "")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                'trigger_mode = "unfocused"\n'
                'debounce_seconds = 5\n'
                'allowlist = ["discord", "com.calibre_ebook.calibre"]\n'
                'dry_run = false\n',
                encoding="utf-8",
            )
            save_allowlist_and_modes_to_config(
                cfg_path,
                ["discord", "com.calibre_ebook.calibre"],
                {"discord": "fullscreen", "com.calibre_ebook.calibre": "unfocused", "unlisted": "fullscreen"},
            )
            # Appending a new root scalar key must stay above [app_modes]
            set_config_key(cfg_path, "skip_if_busy", True)
            set_config_key(cfg_path, "debounce_seconds", 10)

            cfg = load_config(cfg_path)
            self.assertEqual(cfg.debounce_seconds, 10)
            self.assertTrue(cfg.skip_if_busy)
            self.assertEqual(dict(cfg.app_modes), {"discord": "fullscreen", "com.calibre_ebook.calibre": "unfocused"})
            self.assertEqual(cfg.get_app_mode("discord"), "fullscreen")
            self.assertEqual(cfg.get_app_mode("librewolf"), "unfocused")

            # Invalid app_modes value rejected cleanly
            bad_path = Path(tmp) / "bad.toml"
            bad_path.write_text('trigger_mode = "unfocused"\n[app_modes]\ndiscord = "bogus"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(bad_path)

    def test_tracked_all_tab_sections_main_menu_cleanup_and_kitty_single_axis(self) -> None:
        from freezer_icons import _encode_kitty_image
        from freezer_tui import (
            TrackedUnitItem,
            _build_dashboard_actions,
            _build_tracked_display_rows,
        )

        # Kitty encoder must specify only one constraining axis to avoid stretching
        p_w = _encode_kitty_image(b"\x89PNG", row=2, col=4, cols=10, rows=None)
        self.assertIn(b",c=10,", p_w)
        self.assertNotIn(b",r=", p_w)
        p_h = _encode_kitty_image(b"\x89PNG", row=2, col=4, cols=None, rows=4)
        self.assertIn(b",r=4,", p_h)
        self.assertNotIn(b",c=", p_h)

        # All tab separates Frozen and Postponed with headers + blank spacer
        items = [
            TrackedUnitItem("u1", "librewolf", "LibreWolf", "librewolf", "frozen", "frozen"),
            TrackedUnitItem("u2", "discord", "Discord", "discord", "postponed", "active audio"),
        ]
        all_rows = _build_tracked_display_rows(items, "all")
        kinds = [r[0] for r in all_rows]
        self.assertEqual(kinds, ["header", "item", "spacer", "header", "item"])
        frozen_rows = _build_tracked_display_rows(items[:1], "frozen")
        self.assertEqual([r[0] for r in frozen_rows], ["item"])

        # Main menu: Settings & Help has no mode/debounce badge, Freeze Now moved to Frozen/Postponed
        actions = _build_dashboard_actions(
            {"trigger_mode": "unfocused", "debounce_seconds": 5},
            pick_expanded=False,
            unicode_ok=True,
        )
        action_ids = [a[3] for a in actions]
        self.assertNotIn("freeze_now", action_ids)
        settings_row = next(a for a in actions if a[3] == "settings")
        self.assertEqual(settings_row[2], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
