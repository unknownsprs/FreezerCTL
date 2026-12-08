import os
import sys
import tempfile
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
  callDBus(svc, path, iface, method, ...args) { calls.push({ method, args }); },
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


if __name__ == "__main__":
    unittest.main()
