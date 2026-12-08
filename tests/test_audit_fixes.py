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


if __name__ == "__main__":
    unittest.main()
