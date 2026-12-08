import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import freezer_core as fc


class FakeSystemdBackend:
    def __init__(self, scopes: list[str] | None = None, cgroups: dict[str, str] | None = None) -> None:
        self.scopes = list(scopes or [])
        self.cgroups = dict(cgroups or {})
        self.pid_to_unit: dict[int, str] = {}
        self.frozen: set[str] = set()
        self.freeze_calls: list[str] = []
        self.thaw_calls: list[str] = []
        self.can_freeze_map: dict[str, bool] = {}

    def get_unit_by_pid(self, pid: int) -> str | None:
        return self.pid_to_unit.get(pid)

    def list_running_scopes(self, raise_on_error: bool = False) -> list[str]:
        return list(self.scopes)

    def can_freeze(self, unit_name: str) -> bool:
        return self.can_freeze_map.get(unit_name, True)

    def get_freezer_state(self, unit_name: str) -> str:
        return "frozen" if unit_name in self.frozen else "running"

    def get_control_group(self, unit_name: str) -> str | None:
        return self.cgroups.get(unit_name)

    def freeze_unit(self, unit_name: str) -> None:
        self.freeze_calls.append(unit_name)
        self.frozen.add(unit_name)

    def thaw_unit(self, unit_name: str) -> None:
        self.thaw_calls.append(unit_name)
        self.frozen.discard(unit_name)


class FakeScheduler:
    def __init__(self) -> None:
        self._next_id = 1
        self.scheduled: dict[int, tuple[int, object]] = {}

    def schedule_once(self, delay_seconds: int, callback) -> int:
        tid = self._next_id
        self._next_id += 1
        self.scheduled[tid] = (delay_seconds, callback)
        return tid

    schedule = schedule_once

    def cancel(self, timer_id: int) -> None:
        self.scheduled.pop(timer_id, None)


class _TTLGuardStub:
    def __init__(self, ttl: float, clock) -> None:
        self.ttl = ttl
        self.clock = clock
        self.cache_ts = 0.0
        self.refresh_calls = 0

    def is_cache_fresh(self) -> bool:
        return self.cache_ts > 0.0 and (self.clock() - self.cache_ts) < self.ttl

    def trigger_refresh(self) -> None:
        self.refresh_calls += 1

    def complete_refresh(self) -> None:
        self.cache_ts = self.clock()


class _FakeTrayTTL(_TTLGuardStub):
    def get_tray_snapshot(self):
        return set(), True

    def get_tray_pids(self):
        return set()


class _FakeAudioTTL(_TTLGuardStub):
    def get_active_audio_pids(self):
        return set()


class _FakeInhibitorTTL(_TTLGuardStub):
    def get_inhibitors(self):
        return fc.InhibitorSnapshot()


class TestTask1CriticalCoreFreezingAndFdWalks(unittest.TestCase):
    def test_f1_parallel_guard_refresh_avoids_livelock(self) -> None:
        now = [10.0]
        clock = lambda: now[0]
        tray = _FakeTrayTTL(2.5, clock)
        audio = _FakeAudioTTL(2.0, clock)
        inh = _FakeInhibitorTTL(2.0, clock)

        with tempfile.TemporaryDirectory() as td:
            unit = "app-firefox-101.scope"
            backend = FakeSystemdBackend(scopes=[unit])
            cfg = fc.Config(
                trigger_mode="unfocused",
                debounce_seconds=5,
                allowlist=("firefox",),
                skip_tray_only_apps=True,
                skip_if_playing_audio=True,
                skip_if_inhibited=True,
                skip_if_busy=False,
                skip_fuse_mounts=False,
                dry_run=False,
            )
            ctrl = fc.FreezerController(
                config=cfg,
                backend=backend,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=audio,
                inhibitor_inspector=inh,
                tray_inspector=tray,
            )

            res1 = ctrl._freeze_if_safe(unit, "firefox", "debounce")
            self.assertEqual(res1, "postponed")
            # All 3 stale guards must be triggered concurrently in a single pass.
            self.assertEqual(tray.refresh_calls, 1)
            self.assertEqual(audio.refresh_calls, 1)
            self.assertEqual(inh.refresh_calls, 1)

            # All 3 background refreshes complete quickly.
            now[0] = 10.05
            tray.complete_refresh()
            audio.complete_refresh()
            inh.complete_refresh()

            # 1s retry must succeed and freeze without livelocking.
            now[0] = 11.0
            res2 = ctrl._freeze_if_safe(unit, "firefox", "debounce")
            self.assertEqual(res2, "frozen")
            self.assertIn(unit, backend.frozen)

    def test_f1_refreshing_postpone_preserves_existing_activity_baseline(self) -> None:
        class SpyActivityInspector:
            def __init__(self) -> None:
                self.calls = 0

            def snapshot_unit(self, unit_name: str):
                self.calls += 1
                return fc.UnitActivitySnapshot(timestamp=200.0, cpu_usec=10, write_bytes=0, read_bytes=0)

        with tempfile.TemporaryDirectory() as td:
            unit = "app-firefox-101.scope"
            spy = SpyActivityInspector()
            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",), skip_if_busy=True, dry_run=False),
                backend=FakeSystemdBackend(scopes=[unit]),
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
                activity_inspector=spy,
            )
            original = fc.UnitActivitySnapshot(timestamp=100.0, cpu_usec=5, write_bytes=0, read_bytes=0)
            ctrl._activity_baselines[unit] = original

            ctrl._postpone_unit(unit, "firefox", "refreshing safety guards")
            self.assertIs(ctrl._activity_baselines[unit], original)
            self.assertEqual(spy.calls, 0)

    def test_f4_capture_activity_baseline_skips_download_fd_scan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cg_root = root / "cgroup"
            proc_root = root / "proc"
            unit = "app-firefox-101.scope"
            cg_dir = cg_root / "user.slice" / unit
            cg_dir.mkdir(parents=True)
            (cg_dir / "cpu.stat").write_text("usage_usec 12345\n", encoding="utf-8")
            (cg_dir / "cgroup.procs").write_text("4242\n", encoding="utf-8")

            pid_dir = proc_root / "4242"
            fd_dir = pid_dir / "fd"
            fd_dir.mkdir(parents=True)
            (pid_dir / "io").write_text("read_bytes: 10\nwrite_bytes: 2048\n", encoding="utf-8")
            os.symlink("/home/user/Downloads/file.crdownload", fd_dir / "3")

            backend = FakeSystemdBackend(scopes=[unit], cgroups={unit: f"/user.slice/{unit}"})
            act = fc.LinuxActivityInspector(backend, cgroup_root=cg_root, proc_root=proc_root)
            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",), skip_if_busy=True),
                backend=backend,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(root / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
                activity_inspector=act,
            )

            real_scandir = os.scandir
            fd_scans = 0

            def counting_scandir(path="."):
                nonlocal fd_scans
                if Path(path) == fd_dir:
                    fd_scans += 1
                return real_scandir(path)

            with mock.patch("os.scandir", side_effect=counting_scandir):
                ctrl._capture_activity_baseline(unit)

            snap = ctrl._activity_baselines.get(unit)
            self.assertIsNotNone(snap)
            self.assertEqual(snap.cpu_usec, 12345)
            self.assertEqual(snap.write_bytes, 2048)
            self.assertEqual(snap.active_download_files, ())
            self.assertEqual(fd_scans, 0)

    def test_f4_freeze_if_safe_scans_proc_fds_once_across_fuse_ipc_and_activity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cg_root = root / "cgroup"
            proc_root = root / "proc"
            unit = "app-firefox-101.scope"
            cg_dir = cg_root / "user.slice" / unit
            cg_dir.mkdir(parents=True)
            (cg_dir / "cpu.stat").write_text("usage_usec 1000\n", encoding="utf-8")
            (cg_dir / "cgroup.procs").write_text("4242\n", encoding="utf-8")

            pid_dir = proc_root / "4242"
            fd_dir = pid_dir / "fd"
            fd_dir.mkdir(parents=True)
            (pid_dir / "io").write_text("read_bytes: 0\nwrite_bytes: 0\n", encoding="utf-8")
            os.symlink("/dev/null", fd_dir / "0")
            os.symlink("socket:[999999]", fd_dir / "1")

            backend = FakeSystemdBackend(scopes=[unit], cgroups={unit: f"/user.slice/{unit}"})
            fuse = fc.LinuxFuseMountInspector(backend, cgroup_root=cg_root, proc_root=proc_root)
            ipc = fc.LinuxIpcSocketInspector(backend, cgroup_root=cg_root, proc_root=proc_root) if "cgroup_root" in fc.LinuxIpcSocketInspector.__init__.__code__.co_varnames else fc.LinuxIpcSocketInspector(backend)
            act = fc.LinuxActivityInspector(backend, cgroup_root=cg_root, proc_root=proc_root)
            tray = _FakeTrayTTL(60.0, lambda: 1.0)
            tray.cache_ts = 1.0

            ctrl = fc.FreezerController(
                config=fc.Config(
                    allowlist=("firefox",),
                    skip_fuse_mounts=True,
                    skip_if_busy=True,
                    skip_if_playing_audio=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    ipc_guard_mode="keep_awake",
                    dry_run=False,
                ),
                backend=backend,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(root / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
                activity_inspector=act,
                fuse_inspector=fuse,
                ipc_inspector=ipc,
                tray_inspector=tray,
            )
            ctrl._activity_baselines[unit] = fc.UnitActivitySnapshot(
                timestamp=0.0, cpu_usec=1000, write_bytes=0, read_bytes=0
            )

            real_scandir = os.scandir
            fd_scans = 0

            def counting_scandir(path="."):
                nonlocal fd_scans
                if Path(path) == fd_dir:
                    fd_scans += 1
                return real_scandir(path)

            with (
                mock.patch("os.scandir", side_effect=counting_scandir),
                mock.patch.object(fc, "read_proc_net_sockets", return_value=({}, {})),
                mock.patch.object(fc, "query_unix_sockets_netlink", return_value={}),
            ):
                res = ctrl._freeze_if_safe(unit, "firefox", "debounce")

            self.assertEqual(res, "frozen")
            self.assertEqual(fd_scans, 1)



class TestTask2IpcTimersAndKwinDedup(unittest.TestCase):
    def test_f2_ipc_inspector_caches_empty_inodes_retains_frozen_and_skips_proc_net(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cg_root = root / "cgroup"
            proc_root = root / "proc"

            u_empty = "app-empty-1.scope"
            cg_empty = cg_root / "user.slice" / u_empty
            cg_empty.mkdir(parents=True)
            (cg_empty / "cgroup.procs").write_text("1001\n", encoding="utf-8")
            (proc_root / "1001" / "fd").mkdir(parents=True)

            u_unix = "app-unix-2.scope"
            cg_unix = cg_root / "user.slice" / u_unix
            cg_unix.mkdir(parents=True)
            (cg_unix / "cgroup.procs").write_text("1002\n", encoding="utf-8")
            fd_unix = proc_root / "1002" / "fd"
            fd_unix.mkdir(parents=True)
            os.symlink("socket:[55555]", fd_unix / "3")

            backend = FakeSystemdBackend(
                scopes=[u_empty, u_unix],
                cgroups={
                    u_empty: f"/user.slice/{u_empty}",
                    u_unix: f"/user.slice/{u_unix}",
                },
            )
            cg_calls: list[str] = []
            orig_get_cg = backend.get_control_group

            def spy_get_cg(u: str):
                cg_calls.append(u)
                return orig_get_cg(u)

            backend.get_control_group = spy_get_cg

            insp = fc.LinuxIpcSocketInspector(
                backend, inode_cache_ttl=0.01, cgroup_root=cg_root, proc_root=proc_root
            )
            now = [100.0]
            with (
                mock.patch.object(fc.time, "monotonic", side_effect=lambda: now[0]),
                mock.patch.object(
                    fc, "query_unix_sockets_netlink", return_value={55555: (10, 0, "/run/user/1000/app.sock")}
                ),
                mock.patch.object(fc, "read_proc_net_sockets", return_value=({}, {})) as mock_proc_net,
            ):
                insp.poll_units({u_empty, u_unix}, check_ipc=True)
                self.assertEqual(cg_calls.count(u_empty), 1)
                self.assertEqual(cg_calls.count(u_unix), 1)
                self.assertEqual(mock_proc_net.call_count, 1)

                # Advance well past 0.01s TTL; frozen units must NOT re-walk /proc or re-read /proc/net/*
                now[0] = 200.0
                insp.poll_units({u_empty, u_unix}, check_ipc=True)
                self.assertEqual(cg_calls.count(u_empty), 1)
                self.assertEqual(cg_calls.count(u_unix), 1)
                self.assertEqual(mock_proc_net.call_count, 1)

                # After invalidate_unit, the unit is re-scanned on next poll
                insp.invalidate_unit(u_empty)
                insp.poll_units({u_empty, u_unix}, check_ipc=True)
                self.assertEqual(cg_calls.count(u_empty), 2)

    def test_f2_daemon_arms_periodic_timers_only_when_needed(self) -> None:
        import freezerctld

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon._monitor_timer_id = None
        daemon._ipc_poll_timer_id = None
        daemon._owns_bus_name = True

        with tempfile.TemporaryDirectory() as td:
            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",), monitor_stats=False, dry_run=False),
                backend=FakeSystemdBackend(),
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            daemon.controller = ctrl

            added: list[tuple[str, int]] = []
            removed: list[int] = []
            next_id = [10]

            def fake_add(ms, _cb):
                tid = next_id[0]
                next_id[0] += 1
                added.append(("ms", ms))
                return tid

            def fake_add_sec(sec, _cb):
                tid = next_id[0]
                next_id[0] += 1
                added.append(("sec", sec))
                return tid

            def fake_remove(tid):
                removed.append(tid)
                return True

            with (
                mock.patch.object(freezerctld.GLib, "timeout_add", side_effect=fake_add),
                mock.patch.object(freezerctld.GLib, "timeout_add_seconds", side_effect=fake_add_sec),
                mock.patch.object(freezerctld.GLib, "source_remove", side_effect=fake_remove),
            ):
                daemon._sync_periodic_timers()
                self.assertIsNone(daemon._ipc_poll_timer_id)
                self.assertIsNone(daemon._monitor_timer_id)

                ctrl.frozen_units.add("app-firefox-1.scope")
                daemon._sync_periodic_timers()
                self.assertIsNotNone(daemon._ipc_poll_timer_id)
                self.assertIsNone(daemon._monitor_timer_id)

                ctrl.frozen_units.clear()
                daemon._sync_periodic_timers()
                self.assertIsNone(daemon._ipc_poll_timer_id)
                self.assertEqual(len(removed), 1)

                ctrl.config = fc.Config(allowlist=("firefox",), monitor_stats=True, dry_run=False)
                daemon._sync_periodic_timers()
                self.assertIsNotNone(daemon._monitor_timer_id)

    def test_f3_unchanged_visible_and_monitor_state_skip_reconcile_and_empty_inputs_skip_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = FakeSystemdBackend(scopes=["app-firefox-1.scope"])
            list_calls = 0
            orig_list = backend.list_running_scopes

            def spy_list(raise_on_error: bool = False):
                nonlocal list_calls
                list_calls += 1
                return orig_list(raise_on_error=raise_on_error)

            backend.list_running_scopes = spy_list

            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",), skip_visible_windows=True),
                backend=backend,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            ctrl._has_focus_event = True

            # Empty inputs must not query list_running_scopes()
            self.assertEqual(ctrl._resolve_units_for_pids_and_classes(set(), set()), set())
            self.assertEqual(list_calls, 0)

            with mock.patch.object(ctrl, "_reconcile_background_units") as mock_rec:
                ctrl.on_visible_windows_changed([{"pid": 100, "class": "firefox"}])
                self.assertEqual(mock_rec.call_count, 1)
                ctrl._postpone_streaks["app-firefox-1.scope"] = 2
                # Identical payload must be a no-op
                ctrl.on_visible_windows_changed([{"pid": 100, "class": "firefox"}])
                self.assertEqual(mock_rec.call_count, 1)
                self.assertEqual(ctrl._postpone_streaks.get("app-firefox-1.scope"), 2)

                ctrl.on_monitor_state_changed([{"pid": 200, "class": "mpv"}], ["mpv"])
                self.assertEqual(mock_rec.call_count, 2)
                ctrl.on_monitor_state_changed([{"pid": 200, "class": "mpv"}], ["mpv"])
                self.assertEqual(mock_rec.call_count, 2)

    def test_f3_f8_kwin_main_js_deleted_exclusion_dedup_and_stacking_throttle(self) -> None:
        import json as _json
        import subprocess

        main_js = Path(__file__).resolve().parents[1] / "kwin-script" / "contents" / "code" / "main.js"
        harness = """
const fs = require('fs');
const vm = require('vm');
const calls = [];
const timers = [];
function makeSignal() {
  const fns = [];
  return {
    connect(fn) { fns.push(fn); },
    emit(...args) { for (const fn of fns) fn(...args); }
  };
}
class FakeQTimer {
  constructor() { this.singleShot = false; this.timeout = makeSignal(); this.started = 0; timers.push(this); }
  start(ms) { this.started++; this.lastMs = ms; }
  stop() {}
  fire() { this.timeout.emit(); }
}
const out0 = { name: "DP-1", geometry: { x: 0, y: 0, width: 1920, height: 1080 } };
const bgWin = {
  internalId: "w-bg", pid: 101, resourceClass: "firefox", fullScreen: false,
  minimized: false, hidden: false, deleted: false, output: out0,
  frameGeometry: { x: 0, y: 0, width: 1920, height: 1080 },
  onAllDesktops: true, desktops: [], activities: [],
  fullScreenChanged: makeSignal(), minimizedChanged: makeSignal(), hiddenChanged: makeSignal()
};
const fsWin = {
  internalId: "w-fs", pid: 202, resourceClass: "mpv", fullScreen: true,
  minimized: false, hidden: false, deleted: false, output: out0,
  frameGeometry: { x: 0, y: 0, width: 1920, height: 1080 },
  onAllDesktops: true, desktops: [], activities: [],
  fullScreenChanged: makeSignal(), minimizedChanged: makeSignal(), hiddenChanged: makeSignal()
};
const workspace = {
  activeWindow: fsWin,
  currentDesktop: null,
  currentActivity: "",
  stackingOrder: [bgWin, fsWin],
  windowList() { return this.stackingOrder; },
  clientArea() { return out0.geometry; },
  windowAdded: makeSignal(),
  windowRemoved: makeSignal(),
  windowActivated: makeSignal(),
  currentDesktopChanged: makeSignal(),
  currentActivityChanged: makeSignal(),
  stackingOrderChanged: makeSignal(),
};
const sandbox = {
  workspace,
  QTimer: FakeQTimer,
  console: { log() {}, warn() {}, error() {} },
  readConfig() { return ""; },
  callDBus(svc, path, iface, method, ...args) { const cb = typeof args[args.length - 1] === "function" ? args.pop() : null; calls.push({ method, args }); if (method === "Ping" && cb) cb("daemon-1"); },
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);

// 1. Focus switch with identical visibility/monitor state must NOT force duplicate OnVisibleWindowsChanged
calls.length = 0;
sandbox.notifyForActiveWindow(fsWin);
const dupVis = calls.filter(c => c.method === "OnVisibleWindowsChanged").length;
const dupMon = calls.filter(c => c.method === "OnMonitorStateChanged").length;

// 2. Deleted window still in stackingOrder must NOT keep fullscreen active or occlude bgWin
calls.length = 0;
fsWin.deleted = true;
workspace.activeWindow = bgWin;
sandbox.sendVisibleWindows(false);
const afterDelMon = calls.filter(c => c.method === "OnMonitorStateChanged").pop();
const afterDelVis = calls.filter(c => c.method === "OnVisibleWindowsChanged").pop();

// 3. unregisterWindow(fsWin) while fsWin.deleted is still false must exclude fsWin
fsWin.deleted = false;
workspace.activeWindow = fsWin;
sandbox.sendVisibleWindows(true);
calls.length = 0;
workspace.windowRemoved.emit(fsWin);
const afterRemMon = calls.filter(c => c.method === "OnMonitorStateChanged").pop();

// 4. Rapid stackingOrderChanged must be throttled via QTimer (not immediate synchronous bursts)
calls.length = 0;
fsWin.deleted = true;
workspace.stackingOrder = [bgWin];
workspace.stackingOrderChanged.emit();
workspace.stackingOrderChanged.emit();
const immediateStackCalls = calls.filter(c => c.method === "OnVisibleWindowsChanged").length;

console.log(JSON.stringify({
  dupVis, dupMon,
  afterDelFs: afterDelMon ? JSON.parse(afterDelMon.args[1]) : null,
  afterDelVisPids: afterDelVis ? JSON.parse(afterDelVis.args[0]).map(x => x.pid) : null,
  afterRemFs: afterRemMon ? JSON.parse(afterRemMon.args[1]) : null,
  immediateStackCalls
}));
"""
        proc = subprocess.run(
            ["node", "-e", harness, str(main_js)],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        data = _json.loads(proc.stdout.strip())
        self.assertEqual(data["dupVis"], 0)
        self.assertEqual(data["dupMon"], 0)
        self.assertEqual(data["afterDelFs"], [])
        self.assertEqual(data["afterDelVisPids"], [101])
        self.assertEqual(data["afterRemFs"], [])
        self.assertEqual(data["immediateStackCalls"], 0)



class TestTask3CoreCorrectnessAndPerf(unittest.TestCase):
    def test_f6_freeze_error_rollback_and_state_store_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            u1 = "app-firefox-101.scope"
            u2 = "app-discord-102.scope"
            be = FakeSystemdBackend(scopes=[u1, u2])
            store = fc.StateStore(root / "state.json")
            ctrl = fc.FreezerController(
                config=fc.Config(
                    allowlist=("firefox", "discord"),
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    skip_fuse_mounts=False,
                    dry_run=False,
                ),
                backend=be,
                scheduler=FakeScheduler(),
                state_store=store,
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )

            # (a) Pre-freeze state_store.save OSError must not leave unit in frozen_units
            with mock.patch.object(store, "save", side_effect=OSError("disk full")):
                res = ctrl._freeze_if_safe(u1, "firefox", "test")
            self.assertEqual(res, "failed")
            self.assertNotIn(u1, ctrl.frozen_units)

            # (b) freeze_unit throws AFTER freezing took effect -> rollback thaw; if thaw fails, stay tracked
            def fail_after_freeze(unit: str) -> None:
                be.frozen.add(unit)
                raise TimeoutError("dbus reply timeout")

            thaw_attempts: list[str] = []

            def fail_thaw(unit: str) -> None:
                thaw_attempts.append(unit)
                raise RuntimeError("thaw failed")

            with (
                mock.patch.object(be, "freeze_unit", side_effect=fail_after_freeze),
                mock.patch.object(be, "thaw_unit", side_effect=fail_thaw),
            ):
                res2 = ctrl._freeze_if_safe(u1, "firefox", "test")
            self.assertEqual(res2, "failed")
            self.assertEqual(thaw_attempts, [u1])
            self.assertIn(u1, ctrl.frozen_units)
            self.assertIn(u1, store.load())

            # (c) _thaw_unit state_store.save OSError must NOT abort thaw_all for remaining units
            ctrl.frozen_units.update({u1, u2})
            be.frozen.add(u1)
            be.frozen.add(u2)
            with (
                mock.patch.object(store, "save", side_effect=OSError("ENOSPC")),
                mock.patch.object(store, "clear", side_effect=OSError("ENOSPC")),
            ):
                thawed = ctrl.thaw_all("shutdown")
            self.assertEqual(set(thawed), {u1, u2})
            self.assertEqual(be.get_freezer_state(u1), "running")
            self.assertEqual(be.get_freezer_state(u2), "running")

    def test_f9_wake_preserves_pending_freeze_skips_unfrozen_backoff_and_filters_fast(self) -> None:
        import threading
        import freezerctld

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            u_bg = "app-discord-101.scope"
            u_fg = "app-kitty-200.scope"
            be = FakeSystemdBackend(scopes=[u_bg, u_fg])
            be.pid_to_unit[101] = u_bg
            be.pid_to_unit[200] = u_fg
            sched = FakeScheduler()
            ctrl = fc.FreezerController(
                config=fc.Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=5,
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    skip_fuse_mounts=False,
                    dry_run=False,
                ),
                backend=be,
                scheduler=sched,
                state_store=fc.StateStore(root / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )

            # (a) Pending freeze cancelled by on_ipc_wake must be rescheduled after cooldown
            ctrl.on_focus_changed(200, "kitty", False)
            self.assertIn(u_bg, ctrl._pending_timers)
            orig_tid = ctrl._pending_timers[u_bg]
            ctrl.on_ipc_wake(u_bg, "dbus:ping", now=100.0)
            self.assertIn(u_bg, ctrl._pending_timers)
            self.assertNotEqual(ctrl._pending_timers[u_bg], orig_tid)

            # (b) Repeated on_ipc_wake on an UNFROZEN unit with NO pending timer must NOT grow _wake_history
            ctrl._cancel_timer(u_bg)
            ctrl._wake_history.clear()
            for t in (200.0, 205.0, 210.0, 215.0):
                ctrl.on_ipc_wake(u_bg, "noise", now=t)
            self.assertEqual(ctrl._wake_history.get(u_bg, []), [])

            # (c) on_tray_or_dbus_wake with no frozen/pending units must NOT call list_running_scopes
            list_calls = 0
            orig_list = be.list_running_scopes

            def spy_list():
                nonlocal list_calls
                list_calls += 1
                return orig_list()

            with mock.patch.object(be, "list_running_scopes", side_effect=spy_list):
                res = ctrl.on_tray_or_dbus_wake(u_bg, "dbus:Activate", is_launch=False)
            self.assertEqual(res, [])
            self.assertEqual(list_calls, 0)

            # (d) Daemon _on_wake_dbus_message early-returns when no units are frozen/pending
            daemon = object.__new__(freezerctld.FreezerCTLDaemon)
            daemon.controller = ctrl
            daemon._wake_monitor_active = True
            daemon._wake_lock = threading.Lock()
            daemon._pending_wake_keys = set()
            daemon._priority_wake_keys = set()
            daemon._wake_executor = mock.Mock()
            msg = mock.Mock()
            msg.get_message_type.return_value = freezerctld.Gio.DBusMessageType.METHOD_CALL
            msg.get_destination.return_value = ":1.42"
            msg.get_interface.return_value = "org.freedesktop.Application"
            msg.get_member.return_value = "Activate"
            msg.get_path.return_value = "/App"
            daemon._on_wake_dbus_message(None, msg, True)
            daemon._wake_executor.submit.assert_not_called()

            # (e) _on_systemd_unit_or_job_new filters ignored prefixes BEFORE _get_systemd_job_type
            ctrl.frozen_units.add(u_bg)
            daemon._systemd_reloading = False
            daemon._systemd_reloading_until = 0.0
            daemon._get_systemd_job_type = mock.Mock(return_value="start")
            job_params = mock.Mock()
            job_params.unpack.return_value = (1, "/org/freedesktop/systemd1/job/1", "plasma-kded.service")
            daemon._on_systemd_unit_or_job_new(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "JobNew", job_params
            )
            daemon._get_systemd_job_type.assert_not_called()

    def test_f10_flatpak_reverse_dns_matches_inhibitor_app_modes_and_delays(self) -> None:
        cfg = fc.Config(
            trigger_mode="fullscreen",
            debounce_seconds=5,
            app_modes=(("spotify", "unfocused"),),
            app_delays=(("spotify", 42),),
        )
        u_flatpak = "app-flatpak-com.spotify.Client-999.scope"
        self.assertEqual(cfg.get_app_mode("com.spotify.Client", u_flatpak), "unfocused")
        self.assertEqual(cfg.get_app_delay("com.spotify.Client", u_flatpak), 42)

        with tempfile.TemporaryDirectory() as td:
            ctrl = fc.FreezerController(
                config=cfg,
                backend=FakeSystemdBackend(),
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            reason = ctrl._find_inhibitor_reason(
                u_flatpak, "com.spotify.Client", {}, {"spotify": "playing media"}
            )
            self.assertEqual(reason, "playing media")

    def test_f11_audio_inspector_utf8_replace_and_bg_refresh_exception_recovery(self) -> None:
        insp = fc.PipeWireAudioInspector(non_blocking=True, cache_ttl=10.0)
        seen_kwargs: list[dict] = []

        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            proc = mock.Mock()
            proc.stdout = "[]"
            return proc

        with mock.patch("subprocess.run", side_effect=fake_run):
            insp._query_audio_sync()
        self.assertTrue(seen_kwargs)
        self.assertEqual(seen_kwargs[0].get("encoding"), "utf-8")
        self.assertEqual(seen_kwargs[0].get("errors"), "replace")

        # Unexpected exception in _bg_refresh must still stamp _cache_ts so refresh doesn't loop forever
        insp._cache_ts = 0.0
        with mock.patch.object(insp, "_query_audio_sync", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            insp._bg_refresh()
        self.assertGreater(insp._cache_ts, 0.0)
        self.assertFalse(insp._refreshing)

    def test_f15_backend_caches_cgroup_prefers_proc_and_no_double_list_scopes(self) -> None:
        be = object.__new__(fc.GioSystemdBackend)
        be._pid_cache_ttl = 15.0
        be._pid_cache = {}
        be._pid_cache_lock = threading.Lock()
        be._cgroup_cache = {}
        be._cgroup_cache_lock = threading.Lock()
        be._call_manager = mock.Mock()
        be._get_unit_property = mock.Mock()
        be._get_property = mock.Mock(return_value="/user.slice/app-firefox-1.scope")
        be._get_unit_path = mock.Mock(return_value="/org/freedesktop/systemd1/unit/app_2dfirefox")

        # (a) get_control_group caches result across calls
        cg1 = be.get_control_group("app-firefox-1.scope")
        cg2 = be.get_control_group("app-firefox-1.scope")
        self.assertEqual(cg1, "/user.slice/app-firefox-1.scope")
        self.assertEqual(cg2, cg1)
        self.assertEqual(be._get_property.call_count, 1)

        # (b) get_unit_by_pid reads /proc/<pid>/cgroup BEFORE D-Bus GetUnitByPID
        with mock.patch.object(Path, "read_text", return_value=f"0::/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice/app-firefox-123.scope\n"):
            resolved = be.get_unit_by_pid(12345)
        self.assertEqual(resolved, "app-firefox-123.scope")
        be._call_manager.assert_not_called()

        # (c) _collect_candidate_scopes calls list_running_scopes() only ONCE
        with tempfile.TemporaryDirectory() as td:
            fake_be = FakeSystemdBackend(scopes=["app-firefox-1.scope"])
            list_calls = 0
            orig_list = fake_be.list_running_scopes

            def spy_list():
                nonlocal list_calls
                list_calls += 1
                return orig_list()

            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",)),
                backend=fake_be,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            with mock.patch.object(fake_be, "list_running_scopes", side_effect=spy_list):
                ctrl._collect_candidate_scopes()
            self.assertEqual(list_calls, 1)

    def test_f16_resolve_units_linear_and_focus_changed_single_scope_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            scopes = [f"app-worker{i}-{1000+i}.scope" for i in range(60)]
            scopes.append("app-flatpak-com.discordapp.Discord-500.scope")
            be = FakeSystemdBackend(scopes=scopes)
            be.pid_to_unit[500] = "app-flatpak-com.discordapp.Discord-500.scope"
            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("discord",)),
                backend=be,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            # _resolve_units_for_pids_and_classes must NOT call _matching_app_units O(P+C) times
            with mock.patch.object(ctrl, "_matching_app_units", side_effect=AssertionError("quadratic path")):
                res = ctrl._resolve_units_for_pids_and_classes(
                    {500}, {"worker5", "worker10", "discord"}
                )
            self.assertIn("app-flatpak-com.discordapp.Discord-500.scope", res)
            self.assertIn("app-worker5-1005.scope", res)
            self.assertIn("app-worker10-1010.scope", res)

            # on_focus_changed must NOT call list_running_scopes twice before _reconcile_background_units
            list_calls = 0
            orig_list = be.list_running_scopes

            def spy_list():
                nonlocal list_calls
                list_calls += 1
                return orig_list()

            with (
                mock.patch.object(be, "list_running_scopes", side_effect=spy_list),
                mock.patch.object(ctrl, "_reconcile_background_units"),
            ):
                ctrl.on_focus_changed(500, "discord", False)
            self.assertEqual(list_calls, 1)

    def test_f24_tray_inspector_generation_retries_after_concurrent_invalidate(self) -> None:
        insp = fc.LinuxTrayInspector(session_bus=None, cache_ttl=10.0, non_blocking=True)
        calls = 0

        def fake_query():
            nonlocal calls
            calls += 1
            if calls == 1:
                # Simulate invalidate() arriving mid-query (without spawning another thread since _refreshing=True)
                insp.invalidate()
                return {111}, True
            return {222}, True

        insp._refreshing = True
        with mock.patch.object(insp, "_query_tray_sync", side_effect=fake_query):
            insp._bg_refresh()

        self.assertEqual(calls, 2)
        self.assertEqual(insp._cached_pids, {222})
        self.assertGreater(insp._cache_ts, 0.0)

    def test_f25_config_and_profile_reject_non_numeric_and_non_finite_thresholds(self) -> None:
        for bad in ("fast", float("nan"), float("inf"), float("-inf"), True, 0, -5.0):
            with self.assertRaises(ValueError):
                fc.ProfileConfig(name="p", busy_cpu_percent=bad).validate()  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                fc.ProfileConfig(name="p", busy_io_write_kbps=bad).validate()  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                fc.Config(busy_cpu_percent=bad).validate()  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                fc.Config(busy_io_write_kbps=bad).validate()  # type: ignore[arg-type]

    def test_f26_power_change_tray_failsafe_and_thaw_all_does_not_readd_running_unit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            u_bg = "app-discord-101.scope"
            be = FakeSystemdBackend(scopes=[u_bg])
            be.frozen.add(u_bg)

            class _UnavailableTray:
                def get_tray_snapshot(self):
                    return set(), False

                def is_available(self):
                    return False

                def get_tray_pids(self):
                    return set()

            cfg = fc.Config(
                allowlist=("discord",),
                auto_power_profiles=True,
                ac_profile="ac_p",
                battery_profile="bat_p",
                profiles=(
                    fc.ProfileConfig(name="ac_p", ipc_guard_mode="wake", skip_tray_only_apps=False),
                    fc.ProfileConfig(name="bat_p", ipc_guard_mode="keep_awake", skip_tray_only_apps=True),
                ),
                dry_run=False,
            )
            store = fc.StateStore(root / "state.json")
            ctrl = fc.FreezerController(
                config=cfg,
                backend=be,
                scheduler=FakeScheduler(),
                state_store=store,
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
                tray_inspector=_UnavailableTray(),
            )
            ctrl.power_state = fc.PowerState(has_battery=True, on_battery=False, source="ac")
            ctrl.frozen_units.add(u_bg)

            # Switching to keep_awake while tray watcher is unavailable must fail-safe thaw frozen units
            ctrl.on_power_state_changed(fc.PowerState(has_battery=True, on_battery=True, source="battery"))
            self.assertNotIn(u_bg, ctrl.frozen_units)
            self.assertEqual(be.get_freezer_state(u_bg), "running")

            # thaw_all in dry_run with a stale running unit in state_store must NOT re-add it to frozen_units
            u_stale = "app-firefox-555.scope"
            be.frozen.discard(u_stale)
            store.save({u_stale})
            ctrl_dry = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",), dry_run=True),
                backend=be,
                scheduler=FakeScheduler(),
                state_store=store,
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            ctrl_dry.thaw_all("manual")
            self.assertNotIn(u_stale, ctrl_dry.frozen_units)
            self.assertEqual(store.load(), set())

    def test_f30_inhibitor_memoizes_unsupported_dbus_methods_and_backend_unit_paths(self) -> None:
        insp = object.__new__(fc.DesktopInhibitorInspector)
        insp._GLib = mock.Mock()
        insp._GLib.Variant.side_effect = lambda sig, val: (sig, val)
        insp._Gio = mock.Mock()
        insp._Gio.DBusCallFlags.NONE = 0
        insp._system_bus = None
        insp._cache = None
        insp._unsupported_methods = set()

        calls: list[tuple[str, str]] = []

        def fake_call_sync(name, path, iface, method, *_args):
            calls.append((path, method))
            if iface == fc.DBUS_PROPERTIES_IFACE and method == "Get":
                raise RuntimeError("GDBus.Error:org.freedesktop.DBus.Error.InvalidArgs: No such property 'ActiveInhibitions'")
            if method == "ListInhibitions" and path == fc.POWERDEVIL_POLICY_PATH:
                res = mock.Mock()
                res.unpack.return_value = ([],)
                return res
            raise RuntimeError("GDBus.Error:org.freedesktop.DBus.Error.UnknownMethod: Method not found")

        insp._session_bus = mock.Mock()
        insp._session_bus.call_sync.side_effect = fake_call_sync

        insp._query_inhibitors_sync()
        first_count = len(calls)
        insp._query_inhibitors_sync()
        second_delta = len(calls) - first_count
        # Second call should ONLY hit the supported PowerDevil ListInhibitions, not re-probe unsupported ones
        self.assertEqual(second_delta, 1)

        # GioSystemdBackend exposes list_app_units_with_paths & get_freezer_state_by_path
        be = object.__new__(fc.GioSystemdBackend)
        be._GLib = mock.Mock()
        be._GLib.Variant.side_effect = lambda sig, val: (sig, val)
        res = mock.Mock()
        res.unpack.return_value = (
            [("app-firefox-1.scope", "", "", "", "", "", "/org/freedesktop/systemd1/unit/app_2dfirefox")],
        )
        be._call_manager = mock.Mock(return_value=res)
        be._get_unit_property = mock.Mock(return_value="frozen")
        pairs = be.list_app_units_with_paths(raise_on_error=True)
        self.assertEqual(pairs, [("app-firefox-1.scope", "/org/freedesktop/systemd1/unit/app_2dfirefox")])
        self.assertEqual(be.get_freezer_state_by_path("/org/freedesktop/systemd1/unit/app_2dfirefox"), "frozen")


class TestTask4SecurityAndLifecycle(unittest.TestCase):
    def test_f5_dbus_sender_auth_allowlist_caps_payload_limits_and_thaw_validation(self) -> None:
        import freezerctld

        # (a) parse_extra_allowlist_csv rejects wildcard-only entries, caps entry len <= 128 & count <= 256
        csv_bad = "*, **, ?, *.*, [a-z]*, firefox, " + ("a" * 130) + ", " + ",".join(f"app{i}" for i in range(300))
        parsed = fc.parse_extra_allowlist_csv(csv_bad)
        self.assertNotIn("*", parsed)
        self.assertNotIn("**", parsed)
        self.assertNotIn("?", parsed)
        self.assertNotIn("*.*", parsed)
        self.assertNotIn("[a-z]*", parsed)
        self.assertIn("firefox", parsed)
        self.assertTrue(all(len(x) <= 128 for x in parsed))
        self.assertLessEqual(len(parsed), 256)

        # (b) on_window_tracked caps _tracked_window_entries at 1024
        with tempfile.TemporaryDirectory() as td:
            be = FakeSystemdBackend()
            ctrl = fc.FreezerController(
                config=fc.Config(allowlist=("firefox",)),
                backend=be,
                scheduler=FakeScheduler(),
                state_store=fc.StateStore(Path(td) / "state.json"),
                audio_inspector=_FakeAudioTTL(60.0, lambda: 1.0),
            )
            for i in range(1200):
                ctrl.on_window_tracked(i + 1, "firefox", window_id=f"win-{i}")
            self.assertLessEqual(len(ctrl._tracked_window_entries), 1024)

            # (c) thaw_unit_by_name rejects non-app system units
            be.frozen.add("plasma-kwin_wayland.service")
            self.assertFalse(ctrl.thaw_unit_by_name("plasma-kwin_wayland.service"))
            self.assertIn("plasma-kwin_wayland.service", be.frozen)

            # (d) Daemon enforces KWin bus owner on KWin-only methods + rejects oversized payloads
            daemon = object.__new__(freezerctld.FreezerCTLDaemon)
            daemon.controller = ctrl
            daemon._enforce_kwin_sender = True
            daemon._kwin_bus_owner = ":1.10"
            daemon._instance_id = "inst-1"

            class _FakeVar:
                def __init__(self, val):
                    self._v = val

                def unpack(self):
                    return self._v

            class _FakeInv:
                def __init__(self):
                    self.errors = []
                    self.returned = None

                def return_value(self, v):
                    self.returned = v

                def return_dbus_error(self, name, msg):
                    self.errors.append((name, msg))

            inv_denied = _FakeInv()
            daemon._on_method_call(
                None, ":1.999", "", "", "OnFocusChanged", _FakeVar((101, "firefox", True)), inv_denied
            )
            self.assertTrue(inv_denied.errors)
            self.assertIn("AccessDenied", inv_denied.errors[0][0])

            # Oversized JSON payload from authorized KWin sender is rejected
            inv_big = _FakeInv()
            big_json = "[" + ",".join("1" for _ in range(600)) + "]"
            daemon._on_method_call(
                None, ":1.10", "", "", "OnVisibleWindowsChanged", _FakeVar((big_json,)), inv_big
            )
            self.assertTrue(inv_big.errors)

    def test_f7_cli_thaw_all_sweeps_even_if_daemon_claimed_thawed(self) -> None:
        import importlib.machinery
        import importlib.util

        cli_path = Path(__file__).resolve().parents[1] / "src" / "freezerctl"
        loader = importlib.machinery.SourceFileLoader("freezerctl_cli_f7", str(cli_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)

        u = "app-discord-101.scope"
        fake_res = mock.Mock()
        fake_res.unpack.return_value = ([u],)
        emergency_calls: list[str] = []

        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch.object(cli, "_call_daemon", return_value=fake_res),
            mock.patch.object(cli, "find_frozen_systemd_app_units", return_value=[u]),
            mock.patch.object(cli, "_emergency_thaw_unit", side_effect=lambda x: emergency_calls.append(x) or True),
        ):
            ok, _msg, thawed = cli._thaw_all_action(Path(td) / "state.json", sweep_systemd=True)
        self.assertTrue(ok)
        self.assertEqual(emergency_calls, [u])
        self.assertEqual(thawed, [u])

    def test_f20_sanitize_terminal_text_strips_ansi_osc_and_control_chars(self) -> None:
        from freezer_doctor import DoctorCheck, DoctorReport, format_doctor_text

        dirty = "foo\x1b[31mRED\x1b[0m\x1b]0;pwned\x07\r\nbar\x7f"
        clean = fc.sanitize_terminal_text(dirty)
        self.assertNotIn("\x1b", clean)
        self.assertNotIn("\x07", clean)
        self.assertNotIn("\r", clean)
        self.assertNotIn("\n", clean)
        self.assertIn("fooRED", clean)
        self.assertIn("bar", clean)

        # Logind inhibitor & doctor text output are sanitized
        inh = fc.extract_blocking_logind_inhibitors(
            [("idle", "app\x1b[2J", "copying\x1b]52;c;xx\x07file", "block", os.getuid(), 123)],
            target_uid=os.getuid(),
        )
        self.assertEqual(len(inh), 1)
        self.assertNotIn("\x1b", inh[0][1])
        self.assertNotIn("\x1b", inh[0][2])

        report = DoctorReport(
            checks=[DoctorCheck(category="Test", name="Chk", status="warn", detail=dirty, fix_hint=dirty)]
        )
        txt = format_doctor_text(report, use_color=False, unicode_ok=False)
        self.assertNotIn("\x1b", txt)
        self.assertNotIn("\x07", txt)

    def test_f21_cli_systemctl_passes_end_of_options_separator(self) -> None:
        import importlib.machinery
        import importlib.util

        cli_path = Path(__file__).resolve().parents[1] / "src" / "freezerctl"
        loader = importlib.machinery.SourceFileLoader("freezerctl_cli_f21", str(cli_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli = importlib.util.module_from_spec(spec)
        loader.exec_module(cli)

        cmds: list[list[str]] = []

        def fake_run(cmd, **_kw):
            cmds.append(list(cmd))
            proc = mock.Mock()
            proc.stdout = "frozen\n"
            return proc

        with (
            mock.patch.object(cli, "GioSystemdBackend", side_effect=RuntimeError("no dbus")),
            mock.patch("subprocess.run", side_effect=fake_run),
        ):
            cli._systemd_freezer_state("--evil.scope")
            cli._emergency_thaw_unit("--evil.scope")

        self.assertEqual(len(cmds), 2)
        for cmd in cmds:
            self.assertIn("--", cmd)
            self.assertEqual(cmd.index("--") + 1, cmd.index("--evil.scope"))

    def test_f22_systemd_dbus_type_and_main_js_initial_ping_resync(self) -> None:
        root = Path(__file__).resolve().parents[1]
        svc = (root / "systemd" / "freezerctl.service").read_text(encoding="utf-8")
        self.assertIn("Type=dbus", svc)
        self.assertIn("BusName=org.local.FreezerCTL", svc)

        js = (root / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("checkDaemonSync(true);", js)

    def test_f23_daemon_exits_nonzero_on_name_lost(self) -> None:
        import freezerctld

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon._exit_code = 0
        daemon._shutting_down = False
        daemon._owns_bus_name = False
        daemon._reg_id = None
        daemon._owner_id = None
        daemon.loop = mock.Mock()
        daemon.bus = mock.Mock()
        daemon._register_dbus_object = mock.Mock()
        daemon._failsafe_cleanup = mock.Mock()

        def trigger_name_lost():
            daemon._on_name_lost(mock.Mock(), freezerctld.DBUS_NAME)

        daemon.loop.run.side_effect = trigger_name_lost
        with (
            mock.patch.object(freezerctld.Gio, "bus_own_name_on_connection", return_value=1),
            mock.patch.object(freezerctld, "_UNIX_SIGNAL_ADD"),
        ):
            rc = daemon.run()
        self.assertEqual(rc, 1)

    def test_f28_install_sh_prefers_system_python_and_avoids_unsafe_sed(self) -> None:
        install_sh = (Path(__file__).resolve().parents[1] / "install.sh").read_text(encoding="utf-8")
        self.assertIn("/usr/bin/python3", install_sh)
        self.assertNotIn('sed "s|^Exec=.*', install_sh)
        self.assertNotIn('sed "s|^ExecStart=.*', install_sh)


class TestTask5TuiConfigAndUiFixes(unittest.TestCase):
    def test_f12_toml_config_writer_handles_brackets_comments_backrefs_and_profile_names(self) -> None:
        from freezer_core import load_config
        from freezer_tui import (
            save_allowlist_and_overrides_to_config,
            save_allowlist_to_config,
            save_profile_override,
            set_config_key,
        )

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                'trigger_mode = "unfocused"\n'
                'debounce_seconds = 5\n'
                'allowlist = [\n'
                '  "app-[a-z]", # comment with ] bracket\n'
                '  "firefox",\n'
                ']\n'
                '\n'
                '[app_modes] # trailing comment\n'
                '"firefox" = "fullscreen"\n'
                '\n'
                '[profiles.work] # another comment\n'
                'debounce_seconds = 10\n',
                encoding="utf-8",
            )
            # Updating allowlist must replace the ENTIRE array even with ] in string/comment
            save_allowlist_to_config(cfg_path, ["librewolf", "app-[0-9]"])
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.allowlist, ("librewolf", "app-[0-9]"))

            # Updating allowlist + overrides must also preserve commented tables & parse cleanly
            save_allowlist_and_overrides_to_config(
                cfg_path, ["librewolf"], {"librewolf": "fullscreen"}, {"librewolf": 7}
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.allowlist, ("librewolf",))
            self.assertEqual(dict(cfg.app_modes), {"librewolf": "fullscreen"})
            self.assertEqual(dict(cfg.app_delays), {"librewolf": 7})

            # Backslashes/regex group syntax in values must not crash or corrupt TOML
            set_config_key(cfg_path, "theme", r"my\1theme")
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.theme, r"my\1theme")

            # Inserting a new root key when the first table has a trailing comment must stay in root
            set_config_key(cfg_path, "monitor_stats", True)
            cfg = load_config(cfg_path)
            self.assertTrue(cfg.monitor_stats)

            # Updating profile with commented header works
            save_profile_override(cfg_path, "work", "debounce_seconds", 12)
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.all_profiles()["work"].debounce_seconds, 12)

            # Invalid profile names with TOML injection chars must raise ValueError
            for bad in ("evil]\n[other", "bad name", "foo/bar", "a\nb"):
                with self.assertRaises(ValueError):
                    save_profile_override(cfg_path, bad, "debounce_seconds", 5)

    def test_f13_profile_override_seeds_builtin_defaults_and_settings_respects_active_profile(self) -> None:
        from freezer_core import DEFAULT_PROFILES, load_config
        from freezer_tui import _apply_settings_key_update, save_profile_override

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text(
                'trigger_mode = "fullscreen"\n'
                'debounce_seconds = 5\n'
                'active_profile = "battery"\n',
                encoding="utf-8",
            )
            # Editing ONLY debounce_seconds on built-in 'battery' profile must keep its built-in trigger_mode="unfocused"
            save_profile_override(cfg_path, "battery", "debounce_seconds", 8)
            cfg = load_config(cfg_path)
            bat = cfg.all_profiles()["battery"]
            self.assertEqual(bat.debounce_seconds, 8)
            self.assertEqual(bat.trigger_mode, DEFAULT_PROFILES["battery"].trigger_mode)

            # Toggling trigger_mode from Settings while 'battery' profile overrides trigger_mode must update [profiles.battery]
            new_val, target_prof = _apply_settings_key_update(
                cfg_path,
                {"active_profile": "battery"},
                "trigger_mode",
                lambda cur: "fullscreen" if cur == "unfocused" else "unfocused",
            )
            self.assertEqual(target_prof, "battery")
            self.assertEqual(new_val, "fullscreen")
            cfg2 = load_config(cfg_path)
            self.assertEqual(cfg2.all_profiles()["battery"].trigger_mode, "fullscreen")

            # Toggling a key NOT overridden by 'battery' (e.g. dry_run) updates root config
            new_dry, target_prof2 = _apply_settings_key_update(
                cfg_path,
                {"active_profile": "battery"},
                "dry_run",
                lambda cur: not cur,
            )
            self.assertEqual(target_prof2, "default")
            self.assertFalse(new_dry)
            cfg3 = load_config(cfg_path)
            self.assertFalse(cfg3.dry_run)

    def test_f21_kdialog_picker_inserts_double_dash_before_checklist_items(self) -> None:
        import freezer_tui

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('allowlist = []\n', encoding="utf-8")
            captured: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                captured.append(list(cmd))
                return mock.Mock(returncode=1, stdout="")

            with (
                mock.patch.object(freezer_tui.shutil, "which", return_value="/usr/bin/kdialog"),
                mock.patch.object(
                    freezer_tui,
                    "discover_selectable_apps",
                    return_value=[
                        freezer_tui.SelectableApp(
                            resource_class="--evil-flag",
                            display_name="Evil App",
                            running=True,
                            selected=False,
                        )
                    ],
                ),
                mock.patch.object(freezer_tui.subprocess, "run", side_effect=fake_run),
            ):
                freezer_tui.run_kdialog_picker(cfg_path, ["--evil-flag"], lambda: (True, "ok"))

            self.assertEqual(len(captured), 1)
            cmd = captured[0]
            self.assertIn("--", cmd)
            self.assertGreater(cmd.index("--"), cmd.index("--checklist") + 1)
            self.assertEqual(cmd.index("--") + 1, cmd.index("--evil-flag"))

    def test_f27_tui_exact_suffix_zero_debounce_stopped_settings_and_theme_alias(self) -> None:
        from freezer_core import Config
        from freezer_themes import FROST_THEME, TOKYO_NIGHT_THEME, load_custom_theme_file
        from freezer_tui import _build_settings_items, build_tracked_unit_items

        # 1) "code" must NOT match "barcode"
        status = {
            "frozen_units": [
                {"unit": "app-code-123.scope", "resource_class": "code", "freezer_state": "frozen"},
            ],
            "dry_run_frozen_units": [],
            "postponed_units": {},
            "unit_classes": {},
        }
        items = build_tracked_unit_items(status, {"barcode": ("Barcode Scanner", "barcode")})
        self.assertEqual(len(items), 1)
        self.assertNotEqual(items[0].display_name, "Barcode Scanner")

        # 2) debounce_seconds = 0 must render as "0s", not "5s"
        s_items = _build_settings_items(
            {"daemon_running": True, "debounce_seconds": 0},
            guards_expanded=False,
            unicode_ok=False,
        )
        by_action = {row[3]: row[2] for row in s_items}
        self.assertEqual(by_action["cycle_debounce"], "0s")

        # 3) Stopped daemon Settings with cfg falls back to actual config values instead of defaults
        cfg = Config(
            trigger_mode="fullscreen",
            debounce_seconds=12,
            dry_run=False,
            skip_if_playing_audio=False,
            monitor_stats=True,
            active_profile="gaming",
        )
        stopped_items = _build_settings_items(
            {"daemon_running": False},
            guards_expanded=True,
            unicode_ok=False,
            cfg=cfg,
        )
        stopped_by_action = {row[3]: row[2] for row in stopped_items}
        self.assertEqual(stopped_by_action["switch_mode"], "fullscreen")
        self.assertEqual(stopped_by_action["cycle_debounce"], "12s")
        self.assertEqual(stopped_by_action["toggle_dry_run"], "OFF")
        self.assertEqual(stopped_by_action["toggle_audio"], "OFF")
        self.assertEqual(stopped_by_action["toggle_monitor"], "ON")
        self.assertEqual(stopped_by_action["profiles"], "gaming")

        # 4) Custom theme base alias (e.g. "tokyonight" -> "tokyo-night")
        with tempfile.TemporaryDirectory() as tmp:
            tf = Path(tmp) / "custom_tn.toml"
            tf.write_text('base = "tokyonight"\nlabel = "Custom TN"\n', encoding="utf-8")
            spec = load_custom_theme_file(tf)
            self.assertIsNotNone(spec)
            assert spec is not None
            self.assertEqual(spec.accent, TOKYO_NIGHT_THEME.accent)
            self.assertNotEqual(spec.accent, FROST_THEME.accent)

    def test_f29_tui_skips_desktop_rescan_when_map_passed_and_caches_profiles_config(self) -> None:
        import freezer_tui

        # 1) discover_selectable_apps skips _scan_desktop_entries when desktop_map is provided
        with mock.patch.object(
            freezer_tui, "_scan_desktop_entries", side_effect=AssertionError("should not rescan")
        ):
            apps = freezer_tui.discover_selectable_apps(
                ["firefox"],
                desktop_map={"firefox": ("Firefox", "firefox")},
            )
        self.assertEqual(len(apps), 1)
        self.assertEqual(apps[0].display_name, "Firefox")

        # 2) _run_profiles_view does not reload config.toml on every idle timeout/navigation tick
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('trigger_mode = "unfocused"\ndebounce_seconds = 5\n', encoding="utf-8")

            fake_scr = mock.MagicMock()
            fake_scr.getmaxyx.return_value = (30, 100)
            # Three idle timeouts, then 'j' nav, then 'q' quit
            fake_scr.getch.side_effect = [-1, -1, -1, ord("j"), ord("q")]
            theme = mock.MagicMock()
            for attr in ("badge_accent", "border", "ice", "ok", "dim", "warn", "accent", "selected", "footer"):
                setattr(theme, attr, 0)
            caps = freezer_tui.TerminalCapabilities(protocol="none", unicode=False)
            renderer = mock.MagicMock()
            status_cache = freezer_tui._StatusCache(lambda: {"daemon_running": True}, ttl=60.0)

            real_load = freezer_tui.load_config
            load_calls = 0

            def counting_load(path):
                nonlocal load_calls
                load_calls += 1
                return real_load(path)

            with (
                mock.patch.object(freezer_tui, "load_config", side_effect=counting_load),
                mock.patch.object(freezer_tui, "_safe_addstr"),
                mock.patch.object(freezer_tui, "_draw_box"),
                mock.patch.object(freezer_tui, "_draw_scrollbar"),
                mock.patch.object(freezer_tui, "_draw_footer"),
            ):
                freezer_tui._run_profiles_view(
                    fake_scr,
                    cfg_path=cfg_path,
                    theme=theme,
                    caps=caps,
                    renderer=renderer,
                    status_cache=status_cache,
                    do_reload=lambda: (True, "ok"),
                )
            self.assertEqual(load_calls, 1)

        # 3) _run_frozen_postponed_view skips redundant erase() on unchanged idle timeouts
        fake_scr2 = mock.MagicMock()
        fake_scr2.getmaxyx.return_value = (30, 100)
        fake_scr2.getch.side_effect = [-1, -1, -1, ord("q")]
        theme2 = mock.MagicMock()
        for attr in (
            "badge_ice", "badge_accent", "badge_warn", "dim", "ice", "border",
            "err", "warn", "accent", "selected", "ok", "footer",
        ):
            setattr(theme2, attr, 0)
        caps2 = freezer_tui.TerminalCapabilities(protocol="none", unicode=False)
        renderer2 = mock.MagicMock()
        static_status = {
            "daemon_running": True,
            "frozen_units": [],
            "dry_run_frozen_units": [],
            "postponed_units": {},
            "unit_classes": {},
        }
        status_cache2 = freezer_tui._StatusCache(lambda: static_status, ttl=60.0)
        with (
            mock.patch.object(freezer_tui, "_safe_addstr"),
            mock.patch.object(freezer_tui, "_draw_box"),
            mock.patch.object(freezer_tui, "_draw_scrollbar"),
            mock.patch.object(freezer_tui, "_draw_footer"),
            mock.patch.object(
                freezer_tui,
                "_refresh_with_icon",
                return_value=(False, None, 0.0, False),
            ),
        ):
            freezer_tui._run_frozen_postponed_view(
                fake_scr2,
                theme=theme2,
                caps=caps2,
                renderer=renderer2,
                desktop_map={},
                status_cache=status_cache2,
                do_thaw_unit=lambda u: (True, "ok"),
                do_thaw_all=lambda: (True, "ok"),
                do_freeze_now=lambda: (True, "ok"),
            )
        self.assertEqual(fake_scr2.erase.call_count, 1)

if __name__ == "__main__":
    unittest.main()
