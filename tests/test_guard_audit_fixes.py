#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression test suite for all 11 freeze/thaw guard audit fixes and Discord bugs."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from freezer_core import (  # noqa: E402
    Config,
    FreezerController,
    GioSystemdBackend,
    StateStore,
    extract_scope_slug,
    is_allowlisted,
    is_freezable_app_unit_type,
    parse_cgroup_unit,
)
from freezer_core import UnitActivitySnapshot  # noqa: E402
from test_freezer import (  # noqa: E402
    FakeActivityInspector,
    FakeAudioInspector,
    FakeScheduler,
    FakeSystemdBackend,
)


class _FakeVariant:
    def __init__(self, value: Any) -> None:
        self._value = value

    def unpack(self) -> Any:
        return self._value


class _FakeGLib:
    @staticmethod
    def Variant(_sig: str, value: Any) -> _FakeVariant:
        return _FakeVariant(value)


def _make_controller(
    tmp: str,
    *,
    allowlist: tuple[str, ...] = ("discord", "helium-browser"),
    backend: FakeSystemdBackend | None = None,
    **config_kwargs: Any,
) -> tuple[FreezerController, FakeSystemdBackend, FakeScheduler, StateStore]:
    be = backend or FakeSystemdBackend()
    sched = FakeScheduler()
    store = StateStore(Path(tmp) / "state.json")
    cfg = Config(allowlist=allowlist, debounce_seconds=5, **config_kwargs)
    ctrl = FreezerController(
        config=cfg,
        backend=be,
        audio_inspector=FakeAudioInspector(),
        state_store=store,
        scheduler=sched,
    )
    return ctrl, be, sched, store


class TestPhase1ACorePrimitives(unittest.TestCase):
    def test_parse_cgroup_unit_walks_flatpak_nested_subcgroup(self) -> None:
        cgroup_text = (
            "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
            "app-flatpak-com.discordapp.Discord-12345.scope/app\n"
        )
        self.assertEqual(
            parse_cgroup_unit(cgroup_text, uid=1000),
            "app-flatpak-com.discordapp.Discord-12345.scope",
        )

    def test_scope_suffix_strips_kde_hex_uuid_and_autostart_service_freezable(self) -> None:
        self.assertEqual(
            extract_scope_slug("app-discord-329054ce04c44bf381fa3f6d8d213dd6.scope"),
            "discord",
        )
        self.assertTrue(is_freezable_app_unit_type("app-discord@autostart.service"))
        self.assertTrue(
            is_freezable_app_unit_type(
                "app-discord@12345678-abcd-ef01-2345-6789abcdef01.service"
            )
        )

    def test_is_allowlisted_symmetric_reverse_dns(self) -> None:
        self.assertTrue(is_allowlisted("discord", ("com.discordapp.discord",)))
        self.assertTrue(is_allowlisted("com.discordapp.discord", ("discord",)))
        # Generic reverse-DNS prefixes should not match arbitrarily
        self.assertFalse(is_allowlisted("com", ("com.discordapp.discord",)))

    def test_is_unit_eligible_blocks_parent_terminal_for_allowlisted_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, _be, _sched, _store = _make_controller(tmp)
            self.assertFalse(
                ctrl.is_unit_eligible("app-org.kde.konsole@12345678.service", "discord")
            )
            self.assertFalse(ctrl.is_unit_eligible("vte-spawn-999.scope", "discord"))
            self.assertTrue(
                ctrl.is_unit_eligible(
                    "app-helium@329054ce04c44bf381fa3f6d8d213dd6.service",
                    "helium-browser",
                )
            )
            self.assertTrue(
                ctrl.is_unit_eligible(
                    "app-flatpak-com.discordapp.Discord-12345.scope", "discord"
                )
            )

    def test_list_running_scopes_and_app_units_include_abandoned_substate(self) -> None:
        be = object.__new__(GioSystemdBackend)
        be._GLib = _FakeGLib()
        calls: list[tuple[str, Any]] = []

        def fake_call_manager(method: str, params: Any = None, timeout_ms: int = 5000) -> Any:
            calls.append((method, params.unpack() if params else None))
            return _FakeVariant(
                ([[("app-flatpak-com.discordapp.Discord-101.scope",)]][0],)
            )

        be._call_manager = fake_call_manager  # type: ignore[method-assign]

        scopes = be.list_running_scopes()
        app_units = be.list_app_units()
        self.assertEqual(scopes, ["app-flatpak-com.discordapp.Discord-101.scope"])
        self.assertEqual(app_units, ["app-flatpak-com.discordapp.Discord-101.scope"])
        self.assertEqual(len(calls), 2)
        self.assertIn("abandoned", calls[0][1][0])
        self.assertIn("abandoned", calls[1][1][0])

    def test_thaw_unit_retains_tracking_on_dbus_timeout_not_found_masking(self) -> None:
        # 1. Verify GioSystemdBackend distinguishes NoSuchUnit from timeout errors
        be_gio = object.__new__(GioSystemdBackend)
        be_gio._GLib = _FakeGLib()

        def raise_timeout(method: str, params: Any = None, timeout_ms: int = 5000) -> Any:
            raise RuntimeError("GDBus.Error:org.freedesktop.DBus.Error.NoReply: Timeout was reached")

        be_gio._call_manager = raise_timeout  # type: ignore[method-assign]
        self.assertEqual(
            be_gio.get_freezer_state("app-flatpak-com.discordapp.Discord-101.scope"),
            "unknown",
        )

        def raise_no_such_unit(method: str, params: Any = None, timeout_ms: int = 5000) -> Any:
            raise RuntimeError(
                "GDBus.Error:org.freedesktop.systemd1.NoSuchUnit: Unit foo.scope not loaded."
            )

        be_gio._call_manager = raise_no_such_unit  # type: ignore[method-assign]
        self.assertEqual(be_gio.get_freezer_state("foo.scope"), "not-found")

        # 2. Verify _thaw_unit keeps frozen_units & StateStore intact when backend state is "unknown"
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake_be, _sched, store = _make_controller(tmp)
            unit = "app-flatpak-com.discordapp.Discord-101.scope"
            fake_be.register_app(101, unit)
            ctrl.frozen_units.add(unit)
            store.save(ctrl.frozen_units)
            fake_be.freezer_state[unit] = "unknown"

            def fail_thaw(u: str) -> None:
                raise RuntimeError("Timeout was reached")

            fake_be.thaw_unit = fail_thaw  # type: ignore[method-assign]
            ok = ctrl._thaw_unit(unit, reason="focus_gained")
            self.assertFalse(ok)
            self.assertIn(unit, ctrl.frozen_units)
            self.assertIn(unit, store.load())

    def test_matching_app_units_returns_all_flatpak_and_zypak_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, fake_be, _sched, _store = _make_controller(tmp)
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope1 = "app-flatpak-com.discordapp.Discord-101.scope"
            u_scope2 = "app-flatpak-com.discordapp.Discord-102.scope"
            u_other = "app-firefox-200.scope"
            fake_be.register_app(100, u_svc)
            fake_be.register_app(101, u_scope1)
            fake_be.register_app(102, u_scope2)
            fake_be.register_app(200, u_other)

            matched = ctrl._matching_app_units(unit_name=u_svc, resource_class="discord")
            self.assertEqual(set(matched), {u_svc, u_scope1, u_scope2})



def _run_main_js_harness(scenario_js: str) -> Any:
    """Execute kwin-script/contents/code/main.js inside a mock KWin 6 Node.js VM."""
    main_js_path = str(REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js")
    runner = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(main_js_path)}, 'utf8');

function makeSignal() {{
    const listeners = [];
    return {{
        listeners,
        connect(fn) {{ listeners.push(fn); }},
        disconnect(fn) {{
            const idx = listeners.indexOf(fn);
            if (idx >= 0) listeners.splice(idx, 1);
        }},
        emit(...args) {{
            for (const fn of listeners.slice()) fn(...args);
        }},
    }};
}}

const timers = [];
class FakeQTimer {{
    constructor() {{
        this.interval = 0;
        this.singleShot = false;
        this.active = false;
        this.timeout = makeSignal();
        timers.push(this);
    }}
    start(ms) {{
        if (typeof ms === 'number') this.interval = ms;
        this.active = true;
    }}
    stop() {{
        this.active = false;
    }}
    trigger() {{
        if (!this.active) return;
        if (this.singleShot) this.active = false;
        this.timeout.emit();
    }}
}}

function makeWindow(opts) {{
    const w = Object.assign({{
        internalId: 'win-' + Math.random().toString(36).slice(2),
        pid: 100,
        resourceClass: 'discord',
        fullScreen: false,
        noBorder: false,
        maximizeMode: 0,
        minimized: false,
        hidden: false,
        onAllDesktops: true,
        desktops: [],
        activities: ['act-1'],
        output: {{ name: 'DP-1', geometry: {{ x: 0, y: 0, width: 1920, height: 1080 }} }},
        frameGeometry: {{ x: 100, y: 100, width: 800, height: 600 }},
        desktopWindow: false,
        dock: false,
        popupWindow: false,
        specialWindow: false,
        notification: false,
        criticalNotification: false,
        onScreenDisplay: false,
        tooltip: false,
        appletPopup: false,
        splash: false,
        unresponsive: false,
        fullScreenChanged: makeSignal(),
        frameGeometryChanged: makeSignal(),
        decorationPolicyChanged: makeSignal(),
        noBorderChanged: makeSignal(),
        outputChanged: makeSignal(),
        minimizedChanged: makeSignal(),
        hiddenChanged: makeSignal(),
        desktopsChanged: makeSignal(),
        activitiesChanged: makeSignal(),
        unresponsiveChanged: makeSignal(),
        closed: makeSignal(),
    }}, opts || {{}});
    return w;
}}

const dbusCalls = [];
let readConfigImpl = (_k, def) => def;
let pingResponse = 'daemon-id-1';

const windows = [];
const workspace = {{
    activeWindow: null,
    currentDesktop: {{ id: 'desk-1' }},
    currentActivity: 'act-1',
    windowList() {{ return windows.slice(); }},
    windowActivated: makeSignal(),
    windowAdded: makeSignal(),
    windowRemoved: makeSignal(),
    currentDesktopChanged: makeSignal(),
    currentActivityChanged: makeSignal(),
}};

const options = {{ configChanged: makeSignal() }};

function callDBus(service, path, iface, method, ...args) {{
    let cb = null;
    if (args.length > 0 && typeof args[args.length - 1] === 'function') {{
        cb = args.pop();
    }}
    dbusCalls.push({{ service, path, iface, method, args }});
    if (method === 'Ping' && cb) {{
        cb(pingResponse);
    }}
}}

const setReadConfig = (fn) => {{ readConfigImpl = fn; }};
const setPingResponse = (val) => {{ pingResponse = val; }};
const sandbox = {{
    console,
    Date,
    Math,
    JSON,
    Map,
    Set,
    Array,
    Object,
    String,
    Number,
    Boolean,
    QTimer: FakeQTimer,
    workspace,
    options,
    callDBus,
    readConfig: (k, def) => readConfigImpl(k, def),
}};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
{scenario_js}
"""
    proc = subprocess.run(
        ["node", "-e", runner],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node harness failed (rc={proc.returncode}):\n{proc.stderr}")
    return json.loads(proc.stdout.strip())


class TestPhase1AKWinAllowlist(unittest.TestCase):
    def test_send_extra_allowlist_does_not_wipe_on_read_config_error(self) -> None:
        result = _run_main_js_harness("""
            setReadConfig(() => { throw new Error('config unavailable'); });
            vm.runInContext(code, sandbox);
            const callsOnError = dbusCalls.filter(c => c.method === 'SetExtraAllowlist');

            dbusCalls.length = 0;
            setReadConfig((_k, _def) => 'discord,spotify');
            vm.runInContext('sendExtraAllowlist();', sandbox);
            const callsOnSuccess = dbusCalls.filter(c => c.method === 'SetExtraAllowlist');

            console.log(JSON.stringify({ callsOnError, callsOnSuccess }));
        """)
        self.assertEqual(result["callsOnError"], [])
        self.assertEqual(len(result["callsOnSuccess"]), 1)
        self.assertEqual(result["callsOnSuccess"][0]["args"], ["discord,spotify"])


class TestPhase1BDiscordRestoreCore(unittest.TestCase):
    def test_on_focus_changed_thaws_all_flatpak_discord_siblings_not_just_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(tmp)
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope1 = "app-flatpak-com.discordapp.Discord-101.scope"
            u_scope2 = "app-flatpak-com.discordapp.Discord-102.scope"
            for pid, u in [(100, u_svc), (101, u_scope1), (102, u_scope2)]:
                be.register_app(pid, u)
                ctrl.frozen_units.add(u)
                be.freezer_state[u] = "frozen"

            # Flatpak XWayland container PID 2 does not resolve via systemd GetUnitByPID
            ctrl.on_focus_changed(2, "discord", False)
            for u in (u_svc, u_scope1, u_scope2):
                self.assertNotIn(u, ctrl.frozen_units)
                self.assertIn(u, be.thaw_calls)
            self.assertEqual(ctrl.focused_units, {u_svc, u_scope1, u_scope2})

    def test_on_focus_changed_protects_unfrozen_flatpak_xwayland_app_from_freezing_while_focused(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, sched, _store = _make_controller(tmp, trigger_mode="unfocused")
            u_scope = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(101, u_scope)

            # Focus Discord with Flatpak container PID 2 BEFORE it is ever frozen
            ctrl.on_focus_changed(2, "discord", False)
            self.assertEqual(ctrl.focused_unit, u_scope)
            self.assertIn(u_scope, ctrl.focused_units)
            sched.advance(30)
            self.assertNotIn(u_scope, ctrl.frozen_units)
            self.assertEqual(be.freeze_calls, [])

    def test_on_window_wake_flatpak_pid_zero_and_siblings_with_live_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(tmp)
            u_scope1 = "app-flatpak-com.discordapp.Discord-101.scope"
            u_scope2 = "app-flatpak-com.discordapp.Discord-102.scope"
            be.register_app(101, u_scope1)
            be.register_app(102, u_scope2)
            ctrl.frozen_units.add(u_scope1)
            be.freezer_state[u_scope1] = "frozen"
            # u_scope2 is frozen in systemd live state only (desynced from frozen_units)
            be.freezer_state[u_scope2] = "frozen"

            ok = ctrl.on_window_wake(0, "unminimized", resource_class="discord")
            self.assertTrue(ok)
            self.assertIn(u_scope1, be.thaw_calls)
            self.assertIn(u_scope2, be.thaw_calls)
            self.assertNotIn(u_scope1, ctrl.frozen_units)

    def test_on_window_unresponsive_class_fallback_live_state_and_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(tmp)
            u_scope1 = "app-flatpak-com.discordapp.Discord-101.scope"
            u_scope2 = "app-flatpak-com.discordapp.Discord-102.scope"
            be.register_app(101, u_scope1)
            be.register_app(102, u_scope2)
            ctrl.frozen_units.add(u_scope1)
            be.freezer_state[u_scope1] = "frozen"
            be.freezer_state[u_scope2] = "frozen"

            ok = ctrl.on_window_unresponsive(0, resource_class="discord")
            self.assertTrue(ok)
            self.assertIn(u_scope1, be.thaw_calls)
            self.assertIn(u_scope2, be.thaw_calls)

    def test_post_wake_does_not_refreeze_visible_unminimized_window_and_captures_baseline(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            sched = FakeScheduler()
            store = StateStore(Path(tmp) / "state.json")
            act = FakeActivityInspector()
            u_scope = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(101, u_scope)
            be.register_app(200, "app-firefox-200.scope")
            act.queue_snapshots(
                u_scope,
                [
                    UnitActivitySnapshot(timestamp=10.0, cpu_usec=1000, read_bytes=0, write_bytes=0),
                    UnitActivitySnapshot(timestamp=20.0, cpu_usec=2000, read_bytes=0, write_bytes=0),
                ],
            )
            cfg = Config(
                allowlist=("discord",),
                trigger_mode="unfocused",
                debounce_seconds=5,
                dry_run=False,
                skip_visible_windows=False,
                skip_if_busy=True,
            )
            ctrl = FreezerController(
                config=cfg,
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=store,
                scheduler=sched,
                activity_inspector=act,
            )
            ctrl.on_focus_changed(200, "firefox", False)
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"

            # Case 1: unminimized and visible on screen -> post_wake must NOT re-freeze it
            ctrl.visible_pids = {101}
            ok = ctrl.on_window_wake(101, "unminimized", resource_class="discord")
            self.assertTrue(ok)
            self.assertIn(u_scope, ctrl._activity_baselines)
            sched.advance(60)
            self.assertNotIn(u_scope, ctrl.frozen_units)

            # Case 2: wake when NOT visible -> baseline captured immediately upon thaw
            ctrl.visible_pids = set()
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"
            ok2 = ctrl.on_window_wake(101, "demands_attention", resource_class="discord")
            self.assertTrue(ok2)
            self.assertIn(u_scope, ctrl._activity_baselines)


class TestPhase1BKWinAndDaemonRestore(unittest.TestCase):
    def test_daemon_dbus_window_wake_and_unresponsive_forward_resource_class(self) -> None:
        import xml.etree.ElementTree as ET
        import freezerctld

        root = ET.fromstring(freezerctld.INTROSPECTION_XML)
        methods = {}
        for m in root.findall("./interface/method"):
            in_args = [a.attrib["type"] for a in m.findall("arg") if a.attrib.get("direction") == "in"]
            out_args = [a.attrib["type"] for a in m.findall("arg") if a.attrib.get("direction") == "out"]
            methods[m.attrib["name"]] = (in_args, out_args)

        self.assertEqual(methods["OnWindowWake"], (["i", "s", "s"], []))
        self.assertEqual(methods["OnWindowUnresponsive"], (["i", "s"], []))
        self.assertEqual(methods["Ping"], ([], ["s"]))

        class _FakeInvocation:
            def __init__(self) -> None:
                self.returned: Any = "UNSET"
                self.errors: list[tuple[str, str]] = []

            def return_value(self, val: Any) -> None:
                self.returned = val

            def return_dbus_error(self, name: str, msg: str) -> None:
                self.errors.append((name, msg))

        class _SpyController:
            def __init__(self) -> None:
                self.calls: list[tuple[str, tuple[Any, ...]]] = []

            def on_window_wake(self, pid: int, reason: str, resource_class: str = "") -> bool:
                self.calls.append(("wake", (pid, reason, resource_class)))
                return True

            def on_window_unresponsive(self, pid: int, resource_class: str = "") -> bool:
                self.calls.append(("unresponsive", (pid, resource_class)))
                return True

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon.controller = _SpyController()  # type: ignore[assignment]
        daemon._instance_id = "test-instance-123"

        inv1 = _FakeInvocation()
        daemon._on_method_call(
            None, "", "", "", "OnWindowWake", _FakeVariant((0, "unminimized", "discord")), inv1
        )
        self.assertEqual(inv1.errors, [])

        inv2 = _FakeInvocation()
        daemon._on_method_call(
            None, "", "", "", "OnWindowUnresponsive", _FakeVariant((0, "discord")), inv2
        )
        self.assertEqual(inv2.errors, [])

        self.assertEqual(
            daemon.controller.calls,
            [("wake", (0, "unminimized", "discord")), ("unresponsive", (0, "discord"))],
        )

    def test_daemon_ping_returns_stable_instance_id_per_daemon(self) -> None:
        import freezerctld

        class _FakeInvocation:
            def __init__(self) -> None:
                self.returned: Any = None
                self.errors: list[tuple[str, str]] = []

            def return_value(self, val: Any) -> None:
                self.returned = val

            def return_dbus_error(self, name: str, msg: str) -> None:
                self.errors.append((name, msg))

        d1 = object.__new__(freezerctld.FreezerCTLDaemon)
        d2 = object.__new__(freezerctld.FreezerCTLDaemon)
        d1._init_instance_id()
        d2._init_instance_id()
        self.assertTrue(isinstance(d1._instance_id, str) and len(d1._instance_id) >= 8)
        self.assertNotEqual(d1._instance_id, d2._instance_id)

        inv = _FakeInvocation()
        d1._on_method_call(None, "", "", "", "Ping", _FakeVariant(()), inv)
        self.assertEqual(inv.errors, [])
        self.assertEqual(inv.returned.unpack(), (d1._instance_id,))

    def test_kwin_send_window_wake_and_unresponsive_pass_class_even_when_pid_zero(self) -> None:
        result = _run_main_js_harness("""
            const w = makeWindow({ pid: 0, resourceClass: 'discord', internalId: 'w1', minimized: true });
            windows.push(w);
            vm.runInContext(code, sandbox);
            dbusCalls.length = 0;

            w.minimized = false;
            w.minimizedChanged.emit();
            w.unresponsive = true;
            w.unresponsiveChanged.emit();

            const wakes = dbusCalls.filter(c => c.method === 'OnWindowWake');
            const unres = dbusCalls.filter(c => c.method === 'OnWindowUnresponsive');
            console.log(JSON.stringify({ wakes, unres }));
        """)
        self.assertEqual(len(result["wakes"]), 1)
        self.assertEqual(result["wakes"][0]["args"], [0, "unminimized", "discord"])
        self.assertEqual(len(result["unres"]), 1)
        self.assertEqual(result["unres"][0]["args"], [0, "discord"])

    def test_kwin_resyncs_focus_and_windows_after_daemon_restart(self) -> None:
        result = _run_main_js_harness("""
            const w = makeWindow({ pid: 101, resourceClass: 'discord', internalId: 'w1' });
            windows.push(w);
            workspace.activeWindow = w;
            setPingResponse('daemon-id-1');
            vm.runInContext(code, sandbox);

            // Simulate daemon restart with a new instance_id
            dbusCalls.length = 0;
            setPingResponse('daemon-id-2');
            for (const t of timers) {
                t.trigger();
            }

            const methods = dbusCalls.map(c => c.method);
            console.log(JSON.stringify({ methods }));
        """)
        methods = result["methods"]
        self.assertIn("Ping", methods)
        self.assertIn("SetExtraAllowlist", methods)
        self.assertIn("OnWindowTracked", methods)
        self.assertIn("OnFocusChanged", methods)
        self.assertIn("OnVisibleWindowsChanged", methods)


class TestPhase1CTrayCore(unittest.TestCase):
    def test_tray_units_expands_flatpak_proxy_unit_to_sibling_scope(self) -> None:
        class _FakeTray:
            def __init__(self, pids: set[int], avail: bool = True) -> None:
                self.pids = set(pids)
                self.avail = avail

            def get_tray_snapshot(self) -> tuple[set[int], bool]:
                return set(self.pids), self.avail

            def get_tray_pids(self) -> set[int]:
                return set(self.pids)

            def is_available(self) -> bool:
                return self.avail

            def invalidate(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(50, u_svc)  # xdg-dbus-proxy lives here
            be.register_app(101, u_scope)  # Discord processes live here
            ctrl = FreezerController(
                config=Config(allowlist=("discord",), dry_run=False),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=FakeScheduler(),
                tray_inspector=_FakeTray({50}, True),
            )
            units, avail = ctrl._tray_units()
            self.assertTrue(avail)
            self.assertEqual(units, {u_svc, u_scope})

    def test_skip_tray_only_apps_not_bypassed_when_zero_open_windows(self) -> None:
        class _FakeTray:
            def get_tray_snapshot(self) -> tuple[set[int], bool]:
                return {101}, True

            def get_tray_pids(self) -> set[int]:
                return {101}

            def is_available(self) -> bool:
                return True

            def invalidate(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_scope = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(101, u_scope)
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=3,
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=True,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
                tray_inspector=_FakeTray(),
            )
            # Last window closed to tray -> tracked_windows is now empty!
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_window_closed(101)
            ctrl.on_focus_changed(0, "", False)
            sched.advance(5)
            self.assertNotIn(u_scope, ctrl.frozen_units)
            self.assertEqual(ctrl.postponed_units.get(u_scope), "closed to system tray")

    def test_tray_units_atomic_snapshot_prevents_ttl_expiry_fail_open(self) -> None:
        from freezer_core import LinuxTrayInspector

        class _FlakyBus:
            def __init__(self) -> None:
                self.calls = 0

            def call_sync(self, *_args: Any, **_kwargs: Any) -> Any:
                self.calls += 1
                if self.calls == 1:
                    return _FakeVariant(([":1.50/StatusNotifierItem"],))
                if self.calls == 2:
                    return _FakeVariant((101,))
                raise RuntimeError("StatusNotifierWatcher vanished")

        insp = object.__new__(LinuxTrayInspector)
        insp._bus = _FlakyBus()
        insp._cache_ttl = 0.2
        insp._Gio = type("_G", (), {"DBusCallFlags": type("_F", (), {"NONE": 0})})()
        insp._GLib = _FakeGLib()
        insp._cached_pids = set()
        insp._cache_ts = 0.0
        insp._available = False
        insp._non_blocking = False
        insp._lock = __import__("threading").Lock()
        insp._refreshing = False

        pids1, avail1 = insp.get_tray_snapshot()
        self.assertTrue(avail1)
        self.assertEqual(pids1, {101})

        # Force TTL expiry and verify failure returns (set(), False) atomically
        insp.invalidate()
        pids2, avail2 = insp.get_tray_snapshot()
        self.assertFalse(avail2)
        self.assertEqual(pids2, set())

    def test_keep_awake_fails_safe_when_tray_watcher_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            be.register_app(200, "app-kitty-200.scope")
            sched = FakeScheduler()
            # Default NoOpTrayInspector returns available=False
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=3,
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=True,
                    ipc_guard_mode="keep_awake",
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
            )
            ctrl.on_window_tracked(101, "discord")
            ctrl.on_focus_changed(200, "kitty", False)
            sched.advance(5)
            self.assertNotIn(u_scope, ctrl.frozen_units)
            self.assertIn("tray watcher unavailable", ctrl.postponed_units.get(u_scope, ""))

    def test_tray_wake_cancels_pending_timer_and_thaws_siblings_and_xembed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(50, u_svc)
            be.register_app(101, u_scope)
            be.register_app(200, "app-kitty-200.scope")
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=10,
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
            )

            # (a) Pending debounce timer (NOT frozen yet): tray click cancels original timer,
            # sets cooldown, and reschedules post-cooldown freeze so the app isn't abandoned unfrozen
            ctrl.on_focus_changed(200, "kitty", False)
            self.assertIn(u_scope, ctrl._pending_timers)
            orig_timer = ctrl._pending_timers[u_scope]
            ctrl.on_tray_or_dbus_wake(u_svc, "dbus:StatusNotifierItem.Activate", is_launch=False)
            self.assertIn(u_scope, ctrl._ipc_cooldown_until)
            self.assertIn(u_scope, ctrl._pending_timers)
            self.assertNotEqual(ctrl._pending_timers[u_scope], orig_timer)

            # (b) Flatpak launcher unit woken while sibling scope is frozen -> thaws sibling scope!
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"
            woken = ctrl.on_tray_or_dbus_wake(
                u_svc, "dbus:StatusNotifierItem.Activate", is_launch=False
            )
            self.assertIn(u_scope, woken)
            self.assertNotIn(u_scope, ctrl.frozen_units)

            # (c) XEmbed proxy click wakes frozen allowlisted app
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"
            woken_x = ctrl.on_tray_or_dbus_wake(
                "plasma-xembedsniproxy.service",
                "dbus:StatusNotifierItem.Activate",
                is_launch=False,
                is_xembed_proxy=True,
            )
            self.assertIn(u_scope, woken_x)
            self.assertNotIn(u_scope, ctrl.frozen_units)


class TestPhase1CDBusWakeAndDoctor(unittest.TestCase):
    def test_start_dbus_wake_monitor_registers_filter_before_become_monitor_and_attaches_closed(
        self,
    ) -> None:
        from unittest import mock
        import freezerctld

        order: list[str] = []
        connected_signals: list[str] = []
        captured_rules: list[str] = []

        class _FakeConn:
            def set_exit_on_close(self, _v: bool) -> None:
                pass

            def add_filter(self, _fn: Any) -> int:
                order.append("add_filter")
                return 7

            def connect(self, sig: str, _fn: Any) -> int:
                connected_signals.append(sig)
                order.append(f"connect:{sig}")
                return 8

            def call_sync(
                self, _bus: str, _path: str, _iface: str, method: str, params: Any, *_rest: Any
            ) -> Any:
                order.append(f"call_sync:{method}")
                if method == "BecomeMonitor":
                    captured_rules.extend(params.unpack()[0])
                return None

            def remove_filter(self, _fid: int) -> None:
                pass

            def close_sync(self, _c: Any) -> None:
                pass

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon._wake_bus = None
        daemon._wake_filter_id = None
        daemon._wake_lock = __import__("threading").Lock()
        daemon._pending_wake_keys = set()
        daemon._wake_monitor_active = False
        daemon._wake_monitor_error = ""
        daemon._wake_monitor_reconnects = 0
        daemon._wake_reconnect_timer_id = None
        daemon._wake_backoff_seconds = 2
        daemon._shutting_down = False

        with (
            mock.patch.object(freezerctld.Gio, "dbus_address_get_for_bus_sync", return_value="unix:path=/tmp/fake"),
            mock.patch.object(freezerctld.Gio.DBusConnection, "new_for_address_sync", return_value=_FakeConn()),
        ):
            daemon._start_dbus_wake_monitor()

        self.assertIn("add_filter", order)
        self.assertIn("call_sync:BecomeMonitor", order)
        self.assertLess(order.index("add_filter"), order.index("call_sync:BecomeMonitor"))
        self.assertIn("closed", connected_signals)
        self.assertTrue(daemon._wake_monitor_active)

    def test_wake_bus_closed_schedules_backoff_reconnect_and_logs_warning(self) -> None:
        from unittest import mock
        import freezerctld

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon._wake_bus = object()  # type: ignore[assignment]
        daemon._wake_filter_id = 1
        daemon._wake_monitor_active = True
        daemon._wake_monitor_error = ""
        daemon._wake_monitor_reconnects = 0
        daemon._wake_reconnect_timer_id = None
        daemon._wake_backoff_seconds = 2
        daemon._shutting_down = False

        with (
            mock.patch.object(freezerctld.GLib, "timeout_add_seconds", return_value=42) as m_to,
            self.assertLogs("freezerctl", level="WARNING") as cm,
        ):
            daemon._on_wake_bus_closed(daemon._wake_bus, True, RuntimeError("broker dropped monitor"))

        self.assertFalse(daemon._wake_monitor_active)
        self.assertEqual(daemon._wake_reconnect_timer_id, 42)
        self.assertGreaterEqual(m_to.call_count, 1)
        self.assertTrue(any("BecomeMonitor" in line or "wake monitor" in line.lower() for line in cm.output))

    def test_become_monitor_rules_cover_chromium_sni_contextmenu_secrets_and_mpris_off(self) -> None:
        import freezerctld

        rules = freezerctld.FreezerCTLDaemon._build_wake_monitor_rules()
        rules_joined = "\n".join(rules)
        for expected in (
            "interface='org.freedesktop.StatusNotifierItem'",
            "member='ContextMenu'",
            "member='SecondaryActivate'",
            "path_namespace='/org/chromium/StatusNotifierItem'",
            "path_namespace='/org/chromium/DbusMenu'",
            "path_namespace='/com/canonical/dbusmenu'",
            "path_namespace='/StatusNotifierMenu'",
            "interface='org.freedesktop.DBus.Properties',path_namespace='/MenuBar'",
            "interface='org.freedesktop.DBus.Properties',path_namespace='/com/canonical/menu'",
            "interface='org.freedesktop.Secret.Service'",
            "interface='org.freedesktop.Secret.Collection'",
            "interface='org.freedesktop.Secret.Item'",
        ):
            self.assertIn(expected, rules_joined)
        self.assertNotIn("interface='org.freedesktop.secrets'", rules_joined)

        # MPRIS Properties must NOT be treated as always-on desktop UI when ipc_guard_mode == "off"
        self.assertFalse(
            freezerctld.FreezerCTLDaemon._is_desktop_ui_dbus_call(
                "org.freedesktop.DBus.Properties", "/org/mpris/MediaPlayer2"
            )
        )
        # com.canonical.dbusmenu should not be duplicated across both _DBUS_LAUNCH_IFACES and _DBUS_DESKTOP_UI_IFACES
        self.assertFalse(
            "com.canonical.dbusmenu" in freezerctld.FreezerCTLDaemon._DBUS_LAUNCH_IFACES
            and "com.canonical.dbusmenu" in freezerctld.FreezerCTLDaemon._DBUS_DESKTOP_UI_IFACES
        )

    def test_handle_dbus_wake_resolves_flatpak_and_xembed_and_pending_timer(self) -> None:
        from unittest import mock
        import threading
        import freezerctld

        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(50, u_svc)
            be.register_app(101, u_scope)
            be.register_app(77, "plasma-xembedsniproxy.service", running_scope=False)
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=10,
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
            )

            lookup_threads: list[int] = []

            class _FakeBus:
                def call_sync(self, _n: str, _p: str, _i: str, _m: str, params: Any, *_r: Any) -> Any:
                    lookup_threads.append(threading.get_ident())
                    dest = params.unpack()[0]
                    return _FakeVariant((50 if dest == ":1.50" else 77,))

            daemon = object.__new__(freezerctld.FreezerCTLDaemon)
            daemon.controller = ctrl
            daemon.backend = be  # type: ignore[assignment]
            daemon.bus = _FakeBus()  # type: ignore[assignment]
            daemon._wake_lock = threading.Lock()
            daemon._pending_wake_keys = set()
            daemon._priority_wake_keys = set()
            daemon._wake_executor = __import__("concurrent.futures").futures.ThreadPoolExecutor(
                max_workers=2
            )

            # 1. Pending timer (not frozen yet) canceled via off-main-thread lookup
            be.register_app(200, "app-kitty-200.scope")
            ctrl.on_focus_changed(200, "kitty", False)
            self.assertIn(u_scope, ctrl._pending_timers)
            orig_scope_timer = ctrl._pending_timers[u_scope]

            idle_callbacks: list[tuple[Any, tuple[Any, ...]]] = []

            def fake_idle_add(fn: Any, *args: Any) -> int:
                idle_callbacks.append((fn, args))
                return 1

            main_tid = threading.get_ident()
            try:
                with mock.patch.object(freezerctld.GLib, "idle_add", side_effect=fake_idle_add):
                    fut = daemon._submit_dbus_wake_lookup(
                        ":1.50", "org.kde.StatusNotifierItem", "Activate", "/StatusNotifierItem", False
                    )
                    fut.result(timeout=5)
                self.assertTrue(lookup_threads)
                self.assertNotEqual(lookup_threads[0], main_tid)
                for fn, args in idle_callbacks:
                    fn(*args)
                self.assertIn(u_scope, ctrl._ipc_cooldown_until)
                self.assertIn(u_scope, ctrl._pending_timers)
                self.assertNotEqual(ctrl._pending_timers[u_scope], orig_scope_timer)

                # 2. Frozen Flatpak scope woken via xembedsniproxy click
                idle_callbacks.clear()
                ctrl.frozen_units.add(u_scope)
                be.freezer_state[u_scope] = "frozen"
                with mock.patch.object(freezerctld.GLib, "idle_add", side_effect=fake_idle_add):
                    fut2 = daemon._submit_dbus_wake_lookup(
                        ":1.77", "org.kde.StatusNotifierItem", "Activate", "/StatusNotifierItem", False
                    )
                    fut2.result(timeout=5)
                for fn, args in idle_callbacks:
                    fn(*args)
                self.assertNotIn(u_scope, ctrl.frozen_units)
            finally:
                daemon._wake_executor.shutdown(wait=True)

    def test_doctor_reports_warn_when_live_daemon_wake_monitor_is_inactive(self) -> None:
        from freezer_doctor import run_doctor

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('allowlist = ["discord"]\n', encoding="utf-8")
            report = run_doctor(
                cfg_path=cfg_path,
                state_file=Path(tmp) / "state",
                kwinrc_path=Path(tmp) / "kwinrc",
                probe_tty=False,
                env={"XDG_SESSION_TYPE": "wayland", "KDE_SESSION_VERSION": "6", "PATH": "/usr/bin"},
                fetch_daemon_status=lambda: {
                    "paused": False,
                    "dry_run": False,
                    "focused": {"pid": 100, "class": "kitty", "unit": "app-kitty-100.scope"},
                    "frozen_units": [],
                    "dry_run_frozen_units": [],
                    "postponed_units": {},
                    "wake_monitor": {"active": False, "error": "disconnected", "reconnects": 2},
                },
                systemd_backend=FakeSystemdBackend(),
                find_frozen_units=lambda: [],
                probe_gi=lambda: (True, "ok"),
                probe_pillow=lambda: (True, "ok"),
                probe_tray=lambda: (True, 2, "2 tray item(s)"),
                probe_netlink=lambda: {},
                probe_become_monitor=lambda: (True, "BecomeMonitor supported on session bus"),
                probe_inhibitors=lambda: (True, True, 0),
                run_cmd=lambda _cmd: (0, "active", ""),
            )
            mon_checks = [c for c in report.checks if c.name == "D-Bus wake monitor"]
            self.assertEqual(len(mon_checks), 1)
            self.assertEqual(mon_checks[0].status, "warn")
            self.assertIn("disconnected", mon_checks[0].detail)


class TestPhase2CoreTrackingAndVisibility(unittest.TestCase):
    def test_window_id_tracking_prevents_flatpak_container_pid_collision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(
                tmp, allowlist=("discord", "obsidian"), dry_run=False
            )
            u_disc = "app-flatpak-com.discordapp.Discord-101.scope"
            u_obs = "app-flatpak-md.obsidian.Obsidian-102.scope"
            be.register_app(101, u_disc)
            be.register_app(102, u_obs)

            # Both Flatpak XWayland apps report container PID 2
            ctrl.on_window_tracked(2, "discord", window_id="win-discord")
            ctrl.on_window_tracked(2, "obsidian", window_id="win-obsidian")
            self.assertEqual(ctrl._open_window_units(), {u_disc, u_obs})

            # Closing Discord must NOT remove Obsidian even though both had pid=2
            ctrl.on_window_closed(2, window_id="win-discord")
            self.assertEqual(ctrl._open_window_units(), {u_obs})

    def test_visible_and_other_monitor_resolve_flatpak_xwayland_by_class_and_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(
                tmp,
                allowlist=("discord",),
                skip_visible_windows=True,
                keep_other_monitor_fullscreen=True,
                dry_run=False,
            )
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope1 = "app-flatpak-com.discordapp.Discord-101.scope"
            u_scope2 = "app-flatpak-com.discordapp.Discord-102.scope"
            for pid, u in [(100, u_svc), (101, u_scope1), (102, u_scope2)]:
                be.register_app(pid, u)
                ctrl.frozen_units.add(u)
                be.freezer_state[u] = "frozen"

            # Enriched visible payload with container PID 2 + class "discord" thaws ALL siblings
            ctrl.on_visible_windows_changed([{"pid": 2, "class": "discord"}])
            for u in (u_svc, u_scope1, u_scope2):
                self.assertNotIn(u, ctrl.frozen_units)
                self.assertIn(u, be.thaw_calls)

            # Same for other-monitor fullscreen payload
            be.thaw_calls.clear()
            for u in (u_svc, u_scope1, u_scope2):
                ctrl.frozen_units.add(u)
                be.freezer_state[u] = "frozen"
            ctrl.on_monitor_state_changed([{"pid": 2, "class": "discord"}], ["discord"])
            for u in (u_svc, u_scope1, u_scope2):
                self.assertNotIn(u, ctrl.frozen_units)
                self.assertIn(u, be.thaw_calls)

    def test_on_visible_windows_changed_does_not_clear_postpone_streaks_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(
                tmp, allowlist=("discord",), skip_visible_windows=False, dry_run=False
            )
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            ctrl._postpone_streaks[u_scope] = 3
            ctrl.on_visible_windows_changed([200])
            self.assertEqual(ctrl._postpone_streaks.get(u_scope), 3)


class TestPhase2KWinScriptFixes(unittest.TestCase):
    def test_kwin_connects_decoration_policy_hidden_and_activities_changed(self) -> None:
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("decorationPolicyChanged", js)
        self.assertNotIn("noBorderChanged", js)
        self.assertIn("hiddenChanged", js)
        self.assertIn("activitiesChanged", js)

    def test_kwin_trailing_edge_geometry_debounce_dispatches_final_state(self) -> None:
        result = _run_main_js_harness("""
            const w = makeWindow({
                pid: 101,
                resourceClass: 'discord',
                internalId: 'w1',
                frameGeometry: { x: 0, y: 0, width: 800, height: 600 },
            });
            windows.push(w);
            workspace.activeWindow = w;
            vm.runInContext(code, sandbox);
            dbusCalls.length = 0;

            // Fire 3 rapid geometry changes; final one makes window fullscreen borderless
            w.noBorder = true;
            w.frameGeometry = { x: 0, y: 0, width: 1000, height: 700 };
            w.frameGeometryChanged.emit();
            w.frameGeometry = { x: 0, y: 0, width: 1500, height: 900 };
            w.frameGeometryChanged.emit();
            w.frameGeometry = { x: 0, y: 0, width: 1920, height: 1080 };
            w.frameGeometryChanged.emit();

            const beforeTimer = dbusCalls.filter(c => c.method === 'OnFocusChanged');
            for (const t of timers) {
                if (t.singleShot && t.active) t.trigger();
            }
            const afterTimer = dbusCalls.filter(c => c.method === 'OnFocusChanged');
            console.log(JSON.stringify({ beforeTimer, afterTimer }));
        """)
        self.assertEqual(len(result["afterTimer"]), 1)
        self.assertEqual(result["afterTimer"][0]["args"][2], True)

    def test_kwin_notify_for_active_window_emits_visible_before_focus(self) -> None:
        result = _run_main_js_harness("""
            const w = makeWindow({ pid: 101, resourceClass: 'discord', internalId: 'w1' });
            windows.push(w);
            workspace.activeWindow = w;
            vm.runInContext(code, sandbox);
            const methods = dbusCalls.map(c => c.method);
            console.log(JSON.stringify({ methods }));
        """)
        methods = result["methods"]
        self.assertIn("OnVisibleWindowsChanged", methods)
        self.assertIn("OnFocusChanged", methods)
        self.assertLess(methods.index("OnVisibleWindowsChanged"), methods.index("OnFocusChanged"))
        self.assertLess(methods.index("OnMonitorStateChanged"), methods.index("OnFocusChanged"))

    def test_kwin_panel_click_preserves_other_monitor_fullscreen(self) -> None:
        result = _run_main_js_harness("""
            const out1 = { name: 'DP-1', geometry: { x: 0, y: 0, width: 1920, height: 1080 } };
            const out2 = { name: 'DP-2', geometry: { x: 1920, y: 0, width: 1920, height: 1080 } };
            const w1 = makeWindow({
                pid: 200, resourceClass: 'kitty', internalId: 'w1',
                output: out1, frameGeometry: { x: 0, y: 0, width: 1000, height: 800 },
            });
            const w2 = makeWindow({
                pid: 101, resourceClass: 'discord', internalId: 'w2',
                output: out2, frameGeometry: { x: 1920, y: 0, width: 1920, height: 1080 },
            });
            const panel = makeWindow({
                pid: 300, resourceClass: 'plasmashell', internalId: 'panel1',
                dock: true, output: out1, frameGeometry: { x: 0, y: 1040, width: 1920, height: 40 },
            });
            windows.push(w1, w2, panel);
            workspace.activeWindow = w1;
            vm.runInContext(code, sandbox);

            // Now user clicks Plasma panel -> activeWindow becomes non-trackable dock
            workspace.activeWindow = panel;
            workspace.windowActivated.emit(panel);
            const monCalls = dbusCalls.filter(c => c.method === 'OnMonitorStateChanged');
            console.log(JSON.stringify({ monCalls }));
        """)
        self.assertTrue(result["monCalls"])
        other_items = json.loads(result["monCalls"][-1]["args"][0])
        self.assertTrue(
            any(
                (isinstance(it, dict) and it.get("pid") == 101) or it == 101
                for it in other_items
            ),
            f"Expected DP-2 Discord (pid 101) to stay protected on panel click, got {other_items}",
        )

    def test_kwin_maximized_csd_on_panelless_monitor_not_false_fullscreen(self) -> None:
        result = _run_main_js_harness("""
            const w = makeWindow({
                pid: 101,
                resourceClass: 'discord',
                internalId: 'w1',
                fullScreen: false,
                noBorder: true,
                maximizeMode: 3,
                frameGeometry: { x: 0, y: 0, width: 1920, height: 1080 },
            });
            vm.runInContext(code, sandbox);
            sandbox._testWin = w;
            const isFs = vm.runInContext('isWindowFullscreen(_testWin);', sandbox);
            console.log(JSON.stringify({ isFs }));
        """)
        self.assertFalse(result["isFs"])

    def test_kwin_unregister_window_uses_window_key_not_pid_collision(self) -> None:
        result = _run_main_js_harness("""
            const w1 = makeWindow({ pid: 2, resourceClass: 'discord', internalId: 'w-discord' });
            const w2 = makeWindow({ pid: 2, resourceClass: 'obsidian', internalId: 'w-obsidian' });
            windows.push(w1, w2);
            vm.runInContext(code, sandbox);
            const tracked = dbusCalls.filter(c => c.method === 'OnWindowTracked');

            dbusCalls.length = 0;
            windows.splice(0, 1);
            workspace.windowRemoved.emit(w1);
            const closed = dbusCalls.filter(c => c.method === 'OnWindowClosed');
            console.log(JSON.stringify({ tracked, closed }));
        """)
        self.assertEqual(len(result["tracked"]), 2)
        self.assertEqual(result["tracked"][0]["args"], [2, "discord", "w-discord"])
        self.assertEqual(result["closed"], [
            {
                "service": "org.local.FreezerCTL",
                "path": "/FreezerCTL",
                "iface": "org.local.FreezerCTL",
                "method": "OnWindowClosed",
                "args": [2, "w-discord"],
            }
        ])

    def test_daemon_parses_both_legacy_and_enriched_visible_and_monitor_json(self) -> None:
        from unittest import mock
        import freezerctld

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon.controller = mock.Mock()
        inv = mock.Mock()

        daemon._on_method_call(
            None,
            "",
            "/FreezerCTL",
            freezerctld.DBUS_IFACE,
            "OnVisibleWindowsChanged",
            freezerctld.GLib.Variant("(s)", ('[{"pid": 2, "class": "discord"}, 101]',)),
            inv,
        )
        daemon.controller.on_visible_windows_changed.assert_called_once_with(
            [{"pid": 2, "class": "discord"}, 101]
        )

        daemon._on_method_call(
            None,
            "",
            "/FreezerCTL",
            freezerctld.DBUS_IFACE,
            "OnMonitorStateChanged",
            freezerctld.GLib.Variant("(ss)", ('[{"pid": 2, "class": "discord"}]', '["discord"]')),
            inv,
        )
        daemon.controller.on_monitor_state_changed.assert_called_once_with(
            [{"pid": 2, "class": "discord"}], ["discord"]
        )


class TestPhase3IpcAndLaunchGuard(unittest.TestCase):
    def test_read_proc_net_unix_fallback_when_netlink_fails(self) -> None:
        from unittest import mock
        import freezer_core

        sample = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000000000000000: 00000002 00000000 00010000 0001 01 12345 /run/user/1000/app.sock\n"
            "0000000000000001: 00000002 00000000 00000000 0002 01 12346 /run/user/1000/dgram.sock\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fake_proc = Path(tmp) / "unix"
            fake_proc.write_text(sample, encoding="utf-8")
            parsed = freezer_core.read_proc_net_unix(fake_proc)
            self.assertIn(12345, parsed)
            self.assertEqual(parsed[12345][0], 10)  # STREAM with SO_ACCEPTCON -> LISTEN (10)
            self.assertEqual(parsed[12345][2], "/run/user/1000/app.sock")
            self.assertIn(12346, parsed)
            self.assertEqual(parsed[12346][0], 7)   # DGRAM bound -> state 7

            with (
                mock.patch("freezer_core.socket.socket", side_effect=PermissionError("no netlink")),
                mock.patch("freezer_core.read_proc_net_unix", return_value=parsed) as m_fb,
            ):
                res = freezer_core.query_unix_sockets_netlink()
                self.assertEqual(res, parsed)
                m_fb.assert_called_once()

    def test_unix_sock_dgram_state_7_detected_as_listening_and_pending(self) -> None:
        from unittest import mock
        from freezer_core import LinuxIpcSocketInspector

        insp = LinuxIpcSocketInspector(FakeSystemdBackend())
        unix_map = {555: (7, 0, "/run/user/1000/myapp.dgram")}
        with (
            mock.patch.object(insp, "_collect_unit_socket_inodes", return_value={555}),
            mock.patch("freezer_core.read_proc_net_sockets", return_value=({}, {})),
            mock.patch("freezer_core.query_unix_sockets_netlink", return_value=unix_map),
        ):
            reason = insp.unit_has_listening_service("app-myapp-1.scope")
            self.assertIsNotNone(reason)
            self.assertIn("myapp.dgram", reason or "")

        wakes = LinuxIpcSocketInspector._match_pending_ipc(
            {"app-myapp-1.scope": {555}},
            {555: (7, 1, "/run/user/1000/myapp.dgram")},
            {},
            {},
        )
        self.assertIn("app-myapp-1.scope", wakes)

    def test_collect_unit_socket_inodes_does_not_cache_empty_result_and_no_512_cap(self) -> None:
        from unittest import mock
        from freezer_core import LinuxIpcSocketInspector

        insp = LinuxIpcSocketInspector(FakeSystemdBackend())
        self.assertIsNone(insp.max_fds_per_pid)
        with mock.patch.object(insp, "_collect_unit_pids", return_value=set()):
            inodes = insp._collect_unit_socket_inodes("app-discord-101.scope")
            self.assertEqual(inodes, set())
            self.assertNotIn("app-discord-101.scope", insp._inode_cache)

    def test_daemon_reload_unit_new_does_not_mass_thaw_and_stop_job_ignored(self) -> None:
        from unittest import mock
        import freezerctld

        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(tmp, allowlist=("discord",), dry_run=False)
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"

            daemon = object.__new__(freezerctld.FreezerCTLDaemon)
            daemon.controller = ctrl
            daemon._systemd_reloading = False
            daemon._systemd_reloading_until = 0.0

            # 1. UnitNew replay for an already-frozen unit (e.g. daemon-reload) must NOT thaw it
            daemon._on_systemd_unit_or_job_new(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "UnitNew", _FakeVariant((u_scope, "/org/freedesktop/systemd1/unit/x")),
            )
            self.assertIn(u_scope, ctrl.frozen_units)

            # 2. During systemd Reloading=True, UnitNew for even another unit must NOT thaw
            daemon._on_systemd_reloading(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "Reloading", _FakeVariant((True,)),
            )
            daemon._on_systemd_unit_or_job_new(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "UnitNew", _FakeVariant(("app-discord-999.scope", "/org/freedesktop/systemd1/unit/y")),
            )
            self.assertIn(u_scope, ctrl.frozen_units)
            daemon._on_systemd_reloading(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "Reloading", _FakeVariant((False,)),
            )

            # 3. JobNew for a "stop" job must NOT thaw
            daemon._systemd_reloading_until = 0.0
            class _StopJobBus:
                def call_sync(self, *_args: Any, **_kwargs: Any) -> Any:
                    return _FakeVariant(("stop",))
            daemon.bus = _StopJobBus()  # type: ignore[assignment]
            daemon._on_systemd_unit_or_job_new(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "JobNew", _FakeVariant((42, "/org/freedesktop/systemd1/job/42", "app-discord-999.scope")),
            )
            self.assertIn(u_scope, ctrl.frozen_units)

            # 4. Manager.Subscribe() failure must be logged at WARNING
            class _FailSubBus:
                def call_sync(self, *_args: Any, **_kwargs: Any) -> Any:
                    raise RuntimeError("Subscribe denied")
            daemon.bus = _FailSubBus()  # type: ignore[assignment]
            daemon._systemd_subscribed = False
            daemon._systemd_launch_sub_ids = []
            with self.assertLogs("freezerctl", level="WARNING") as cm:
                daemon._subscribe_systemd_launch_events()
            self.assertTrue(any("Subscribe" in line for line in cm.output))


class TestPhase3AudioGuard(unittest.TestCase):
    def test_pw_dump_uses_pipewire_sec_pid_flatpak_id_string_client_id_and_idle_voice(self) -> None:
        import freezer_core

        pw_json = json.dumps(
            [
                {
                    "id": 99,
                    "type": "PipeWire:Interface:Client",
                    "info": {
                        "props": {
                            "pipewire.sec.pid": "5151",
                            "application.process.id": "2",
                            "flatpak.id": "com.spotify.Client",
                        }
                    },
                },
                {
                    "id": 100,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "idle",
                        "props": {
                            "media.class": "Stream/Input/Audio",
                            "application.process.id": 2,
                            "pipewire.sec.pid": 4242,
                            "flatpak.id": "com.discordapp.Discord",
                        },
                    },
                },
                {
                    "id": 101,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "running",
                        "props": {
                            "media.class": "Stream/Output/Audio",
                            "client.id": "99",
                        },
                    },
                },
                {
                    "id": 102,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "idle",
                        "props": {
                            "media.class": "Stream/Output/Audio",
                            "media.role": "Communication",
                            "application.id": "org.telegram.desktop",
                        },
                    },
                },
                {
                    "id": 103,
                    "type": "PipeWire:Interface:Node",
                    "info": {
                        "state": "idle",
                        "props": {
                            "media.class": "Stream/Output/Audio",
                            "application.process.id": 9999,
                        },
                    },
                },
            ]
        )
        pids, app_ids = freezer_core.parse_pw_dump_active_audio_targets(pw_json)
        self.assertIn(4242, pids)
        self.assertIn(5151, pids)
        self.assertNotIn(9999, pids)  # idle non-communication output stream is NOT active
        self.assertIn("com.discordapp.discord", app_ids)
        self.assertIn("com.spotify.client", app_ids)
        self.assertIn("org.telegram.desktop", app_ids)

        # Verify controller resolves Flatpak sibling units from both PIDs and app_ids
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope1 = "app-flatpak-com.discordapp.Discord-101.scope"
            u_scope2 = "app-flatpak-com.discordapp.Discord-102.scope"
            be.register_app(4242, u_svc)
            be.register_app(101, u_scope1)
            be.register_app(102, u_scope2)

            class _TargetAudioInspector:
                def get_active_audio_pids(self) -> set[int]:
                    return {2}  # container PID alone would fail!

                def get_active_audio_targets(self) -> tuple[set[int], set[str]]:
                    return {2}, {"com.discordapp.discord"}

            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=0,
                    skip_if_playing_audio=True,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=_TargetAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=FakeScheduler(),
            )
            audio_units = ctrl._active_audio_units()
            self.assertIn(u_svc, audio_units)
            self.assertIn(u_scope1, audio_units)
            self.assertIn(u_scope2, audio_units)

    def test_audio_inspector_timestamps_after_subprocess_logs_warning_and_non_blocking(self) -> None:
        import threading
        import time
        from unittest import mock
        from freezer_core import PipeWireAudioInspector

        # 1. _cache_ts is recorded AFTER subprocess finishes, and failures log at WARNING
        insp = PipeWireAudioInspector(cache_ttl=10.0, non_blocking=False)
        end_times: list[float] = []

        def slow_fail(*_args: Any, **_kwargs: Any) -> Any:
            time.sleep(0.05)
            end_times.append(time.monotonic())
            raise OSError("pw-dump missing")

        with (
            mock.patch("freezer_core.subprocess.run", side_effect=slow_fail),
            self.assertLogs("freezerctl", level="WARNING") as cm,
        ):
            pids, apps = insp.get_active_audio_targets()
        self.assertEqual(pids, set())
        self.assertEqual(apps, set())
        self.assertGreaterEqual(insp._cache_ts, end_times[-1])
        self.assertTrue(any("pw-dump" in line or "pactl" in line for line in cm.output))

        # 2. non_blocking=True returns cached snapshot immediately without blocking caller
        gate = threading.Event()
        started = threading.Event()

        def blocking_pw_dump(*_args: Any, **_kwargs: Any) -> Any:
            started.set()
            gate.wait(timeout=3.0)
            return mock.Mock(
                stdout=json.dumps(
                    [
                        {
                            "id": 1,
                            "type": "PipeWire:Interface:Node",
                            "info": {
                                "state": "running",
                                "props": {
                                    "media.class": "Stream/Output/Audio",
                                    "pipewire.sec.pid": 7777,
                                },
                            },
                        }
                    ]
                )
            )

        nb_insp = PipeWireAudioInspector(cache_ttl=0.01, non_blocking=True)
        nb_insp._cached_pids = {1111}
        nb_insp._cached_app_ids = {"discord"}
        nb_insp._cache_ts = 0.001  # expired

        with mock.patch("freezer_core.subprocess.run", side_effect=blocking_pw_dump):
            t0 = time.monotonic()
            snap_pids, snap_apps = nb_insp.get_active_audio_targets()
            elapsed = time.monotonic() - t0
            self.assertEqual(snap_pids, {1111})
            self.assertEqual(snap_apps, {"discord"})
            self.assertLess(elapsed, 0.2)
            self.assertTrue(started.wait(timeout=1.0))
            gate.set()
            # Wait briefly for background refresh thread to store fresh result
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and 7777 not in nb_insp._cached_pids:
                time.sleep(0.01)
            self.assertIn(7777, nb_insp._cached_pids)


class TestPhase3BusyGuard(unittest.TestCase):
    def test_wake_paths_capture_activity_baseline_before_refreeze(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            be.register_app(200, "app-kitty-200.scope")
            act = FakeActivityInspector()
            act.queue_snapshots(
                u_scope,
                [
                    UnitActivitySnapshot(timestamp=10.0, cpu_usec=100, read_bytes=0, write_bytes=0),
                    UnitActivitySnapshot(timestamp=20.0, cpu_usec=200, read_bytes=0, write_bytes=0),
                ],
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=10,
                    skip_if_playing_audio=False,
                    skip_if_busy=True,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
                activity_inspector=act,
            )
            ctrl.on_focus_changed(200, "kitty", False)
            # 1. on_ipc_wake captures baseline immediately after thaw
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"
            ctrl._activity_baselines.clear()
            self.assertTrue(ctrl.on_ipc_wake(u_scope, "dbus:test"))
            self.assertIn(u_scope, ctrl._activity_baselines)

            # 2. on_app_launch_wake captures baseline immediately after thaw
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"
            ctrl._activity_baselines.clear()
            self.assertTrue(ctrl.on_app_launch_wake(u_scope, "new_instance"))
            self.assertIn(u_scope, ctrl._activity_baselines)

    def test_freeze_now_and_zero_debounce_do_not_fail_open_without_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            be.register_app(200, "app-kitty-200.scope")
            act = FakeActivityInspector()
            act.queue_snapshots(
                u_scope,
                [
                    # First snapshot (baseline missing on freeze_now)
                    UnitActivitySnapshot(timestamp=100.0, cpu_usec=0, read_bytes=0, write_bytes=0),
                    # Second snapshot shows high CPU -> must postpone as busy, NOT freeze!
                    UnitActivitySnapshot(timestamp=105.0, cpu_usec=4_500_000, read_bytes=0, write_bytes=0),
                ],
            )
            sched = FakeScheduler()
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=0,
                    skip_if_playing_audio=False,
                    skip_if_busy=True,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
                activity_inspector=act,
            )
            ctrl.focused_pid = 200
            ctrl.focused_unit = "app-kitty-200.scope"
            ctrl.focused_units = {"app-kitty-200.scope"}
            ctrl.focused_class = "kitty"
            ctrl._has_focus_event = True

            res = ctrl.freeze_now()
            self.assertEqual(res["frozen"], [])
            self.assertIn(u_scope, res["postponed"])
            self.assertIn("baseline", res["postponed"][u_scope].lower())
            self.assertIn(u_scope, ctrl._activity_baselines)

            # On retry timer, second snapshot shows 90% CPU -> still postponed!
            sched.advance(10)
            self.assertNotIn(u_scope, ctrl.frozen_units)
            self.assertIn("CPU", ctrl.postponed_units.get(u_scope, ""))

    def test_activity_inspector_tracks_eacces_and_has_no_512_fd_cap(self) -> None:
        from unittest import mock
        from freezer_core import LinuxActivityInspector, LinuxFuseMountInspector

        be = FakeSystemdBackend()
        act_insp = LinuxActivityInspector(be)
        fuse_insp = LinuxFuseMountInspector(be)
        self.assertIsNone(act_insp.max_fds_per_pid)
        self.assertIsNone(fuse_insp.max_fds_per_pid)

        with tempfile.TemporaryDirectory() as tmp:
            cg_root = Path(tmp) / "cgroup"
            cg_dir = cg_root / "app-discord-101.scope"
            cg_dir.mkdir(parents=True)
            (cg_dir / "cpu.stat").write_text("usage_usec 12345\n", encoding="utf-8")
            (cg_dir / "cgroup.procs").write_text("999999\n", encoding="utf-8")
            be.get_control_group = lambda _u: "/app-discord-101.scope"  # type: ignore[method-assign]

            act_insp = LinuxActivityInspector(be, cgroup_root=cg_root)
            orig_read_text = Path.read_text

            def fake_read_text(path_obj: Path, *args: Any, **kwargs: Any) -> str:
                if str(path_obj) == "/proc/999999/io":
                    raise PermissionError(13, "Permission denied", str(path_obj))
                return orig_read_text(path_obj, *args, **kwargs)

            with (
                mock.patch.object(Path, "read_text", autospec=True, side_effect=fake_read_text),
                mock.patch("freezer_core.os.scandir", side_effect=PermissionError(13, "Permission denied")),
                self.assertLogs("freezerctl", level="DEBUG") as cm,
            ):
                snap = act_insp.snapshot_unit("app-discord-101.scope")

            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertGreater(snap.io_unreadable_pids, 0)
            self.assertTrue(any("unreadable" in line.lower() or "eacces" in line.lower() or "permission" in line.lower() for line in cm.output))


class TestPhase3InhibitorGuard(unittest.TestCase):
    def test_extract_powerdevil_inhibitors_strips_desktop_suffix_and_filters_generic(self) -> None:
        from freezer_core import extract_powerdevil_inhibitors

        pd = extract_powerdevil_inhibitors(
            [
                ["com.discordapp.Discord.desktop", "Screen sharing"],
                ["/usr/bin/org.kde.gwenview.desktop", "Slideshow"],
            ]
        )
        self.assertIn("discord", pd)
        self.assertIn("com.discordapp.discord", pd)
        self.assertIn("gwenview", pd)
        self.assertNotIn("desktop", pd)
        self.assertNotIn("com", pd)
        self.assertNotIn("org", pd)
        self.assertNotIn("kde", pd)

    def test_inhibitor_inspector_supports_active_inhibitions_property_screensaver_and_non_blocking(
        self,
    ) -> None:
        import time
        from unittest import mock
        from freezer_core import DesktopInhibitorInspector, DBUS_PROPERTIES_IFACE

        calls: list[tuple[str, str, str]] = []

        class _FakeSessionBus:
            def call_sync(
                self, bus_name: str, path: str, iface: str, method: str, params: Any, *_rest: Any
            ) -> Any:
                calls.append((bus_name, iface, method))
                if iface == DBUS_PROPERTIES_IFACE and method == "Get":
                    prop_iface, prop_name = params.unpack()
                    if prop_name == "ActiveInhibitions":
                        # Plasma 6.5+ ActiveInhibitions property: a(ss) / a(uss)
                        return _FakeVariant(
                            ([("com.discordapp.Discord.desktop", "Voice call")],)
                        )
                if bus_name == "org.freedesktop.ScreenSaver" and method == "ListInhibitions":
                    return _FakeVariant(([("com.obsproject.Studio", "Recording")],))
                raise RuntimeError(f"unsupported {bus_name}.{iface}.{method}")

        class _FakeSystemBus:
            def call_sync(
                self, bus_name: str, _path: str, _iface: str, method: str, *_rest: Any
            ) -> Any:
                if method == "ListInhibitors":
                    import os
                    return _FakeVariant(
                        (
                            [
                                ("idle", "com.discordapp.Discord.desktop", "Screen share", "block", os.getuid(), 101),
                                ("sleep", "NetworkManager", "delay lock", "delay", os.getuid(), 50),
                            ],
                        )
                    )
                raise RuntimeError(f"unexpected {bus_name}.{method}")

        insp = DesktopInhibitorInspector(
            session_bus=_FakeSessionBus(),
            system_bus=_FakeSystemBus(),
            cache_ttl=10.0,
            non_blocking=False,
        )
        snap = insp.get_inhibitors()
        self.assertIn(101, snap.blocking_pids)
        self.assertNotIn(50, snap.blocking_pids)
        self.assertIn("discord", snap.inhibited_apps)
        self.assertIn("studio", snap.inhibited_apps)
        self.assertNotIn("desktop", snap.inhibited_apps)

        # Verify controller expands blocking PID to Flatpak sibling units
        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_svc = "app-com.discordapp.Discord@aabbccdd11223344.service"
            u_scope = "app-flatpak-com.discordapp.Discord-102.scope"
            be.register_app(101, u_svc)
            be.register_app(102, u_scope)
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=0,
                    skip_if_playing_audio=False,
                    skip_if_busy=False,
                    skip_if_inhibited=True,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=FakeAudioInspector(),
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=FakeScheduler(),
                inhibitor_inspector=insp,
            )
            inh_units, _inh_apps = ctrl._collect_inhibitor_context()
            self.assertIn(u_svc, inh_units)
            self.assertIn(u_scope, inh_units)

        # Verify non_blocking=True returns immediately with cached snapshot
        nb_insp = DesktopInhibitorInspector(
            session_bus=_FakeSessionBus(),
            system_bus=_FakeSystemBus(),
            cache_ttl=0.01,
            non_blocking=True,
        )
        t0 = time.monotonic()
        _ = nb_insp.get_inhibitors()
        self.assertLess(time.monotonic() - t0, 0.2)

    def test_doctor_inhibitor_probe_filters_delay_locks_and_warns_on_missing_powerdevil(self) -> None:
        from unittest import mock
        import freezer_doctor

        # 1. run_doctor warns when logind_ok=True, powerdevil_ok=False
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text('allowlist = ["discord"]\n', encoding="utf-8")
            report = freezer_doctor.run_doctor(
                cfg_path=cfg_path,
                state_file=Path(tmp) / "state",
                kwinrc_path=Path(tmp) / "kwinrc",
                probe_tty=False,
                env={"XDG_SESSION_TYPE": "wayland", "KDE_SESSION_VERSION": "6", "PATH": "/usr/bin"},
                fetch_daemon_status=lambda: {
                    "paused": False,
                    "dry_run": False,
                    "focused": {"pid": 100, "class": "kitty", "unit": "app-kitty-100.scope"},
                    "frozen_units": [],
                    "dry_run_frozen_units": [],
                    "postponed_units": {},
                    "wake_monitor": {"active": True, "error": "", "reconnects": 0},
                },
                systemd_backend=FakeSystemdBackend(),
                find_frozen_units=lambda: [],
                probe_gi=lambda: (True, "ok"),
                probe_pillow=lambda: (True, "ok"),
                probe_tray=lambda: (True, 1, "1 tray"),
                probe_netlink=lambda: {},
                probe_become_monitor=lambda: (True, "ok"),
                probe_inhibitors=lambda: (True, False, 0),
                run_cmd=lambda _cmd: (0, "active", ""),
            )
            inh_checks = [c for c in report.checks if c.name == "Desktop inhibitor guard"]
            self.assertEqual(len(inh_checks), 1)
            self.assertEqual(inh_checks[0].status, "warn")
            self.assertIn("PowerDevil", inh_checks[0].detail)

        # 2. _default_probe_inhibitors counts only blocking logind locks (not delay locks)
        import os

        class _FakeBus:
            def __init__(self, is_sys: bool) -> None:
                self.is_sys = is_sys

            def call_sync(self, *_args: Any, **_kwargs: Any) -> Any:
                if self.is_sys:
                    return _FakeVariant(
                        (
                            [
                                ("sleep", "NM", "delay", "delay", os.getuid(), 10),
                                ("idle", "discord", "call", "block", os.getuid(), 20),
                            ],
                        )
                    )
                return _FakeVariant(([("discord", "call")],))

        with mock.patch("gi.repository.Gio.bus_get_sync", side_effect=[_FakeBus(True), _FakeBus(False)]):
            logind_ok, pd_ok, cnt = freezer_doctor._default_probe_inhibitors()
        self.assertTrue(logind_ok)
        self.assertTrue(pd_ok)
        self.assertEqual(cnt, 2)  # 1 blocking logind + 1 PowerDevil (delay lock excluded!)


class TestPhase3LifecyclePowerAndDoctor(unittest.TestCase):
    def test_daemon_runs_startup_recovery_after_bus_name_acquired_not_before(self) -> None:
        from unittest import mock
        import freezerctld
        from freezer_core import PowerState

        events: list[str] = []

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon.bus = mock.Mock()
        daemon.system_bus = None
        daemon.backend = FakeSystemdBackend()
        daemon.controller = mock.Mock()
        daemon.controller.frozen_units = {"app-discord-101.scope"}
        daemon.controller.effective_config = Config()
        daemon.controller.active_profile_name = "default"
        daemon.controller.power_state = PowerState(False, False, "desktop")
        daemon.controller.extra_allowlist = ()
        daemon.controller.thaw_all.side_effect = lambda reason: events.append(f"thaw_all:{reason}") or []
        daemon.loop = mock.Mock()
        daemon._reg_id = None
        daemon._owner_id = None
        daemon._upower_sub_id = None
        daemon._tray_sub_ids = []
        daemon._systemd_launch_sub_ids = []
        daemon._systemd_subscribed = False
        daemon._monitor_timer_id = None
        daemon._ipc_poll_timer_id = None
        daemon._wake_bus = None
        daemon._wake_filter_id = None
        daemon._wake_monitor_active = False
        daemon._wake_monitor_error = ""
        daemon._wake_monitor_reconnects = 0
        daemon._wake_reconnect_timer_id = None
        daemon._wake_backoff_seconds = 2
        daemon._shutting_down = False
        daemon._owns_bus_name = False
        daemon._started_once = False
        daemon._wake_executor = mock.Mock()

        def fake_own_name(_bus: Any, _name: str, _flags: Any, on_acq: Any, on_lost: Any) -> int:
            events.append("bus_own_name")
            # Simulate duplicate daemon losing the name BEFORE acquiring it:
            on_lost(None, "org.local.FreezerCTL")
            return 1

        with (
            mock.patch.object(daemon, "_register_dbus_object", side_effect=lambda: events.append("register_dbus")),
            mock.patch.object(daemon, "_subscribe_power_events", side_effect=lambda: events.append("sub_power")),
            mock.patch.object(daemon, "_subscribe_tray_events", side_effect=lambda: events.append("sub_tray")),
            mock.patch.object(daemon, "_subscribe_systemd_launch_events", side_effect=lambda: events.append("sub_systemd")),
            mock.patch.object(daemon, "_start_dbus_wake_monitor", side_effect=lambda: events.append("start_wake")),
            mock.patch.object(freezerctld, "find_frozen_systemd_app_units", return_value=[]),
            mock.patch.object(freezerctld, "_UNIX_SIGNAL_ADD"),
            mock.patch.object(freezerctld.GLib, "timeout_add_seconds", return_value=11),
            mock.patch.object(freezerctld.GLib, "timeout_add", return_value=12),
            mock.patch.object(freezerctld.Gio, "bus_own_name_on_connection", side_effect=fake_own_name),
            mock.patch.object(freezerctld.Gio, "bus_unown_name"),
        ):
            daemon.run()

        # A duplicate daemon that loses the bus name MUST NOT call thaw_all at startup OR exit!
        self.assertNotIn("thaw_all:startup_recovery", events)
        self.assertNotIn("thaw_all:daemon_exit", events)

        # Now simulate winning the bus name: startup_recovery runs inside _on_name_acquired!
        events.clear()
        daemon._owns_bus_name = False
        daemon._started_once = False
        daemon.controller.frozen_units = {"app-discord-101.scope"}
        with (
            mock.patch.object(daemon, "_subscribe_power_events", side_effect=lambda: events.append("sub_power")),
            mock.patch.object(daemon, "_subscribe_tray_events", side_effect=lambda: events.append("sub_tray")),
            mock.patch.object(daemon, "_subscribe_systemd_launch_events", side_effect=lambda: events.append("sub_systemd")),
            mock.patch.object(daemon, "_start_dbus_wake_monitor", side_effect=lambda: events.append("start_wake")),
            mock.patch.object(freezerctld, "find_frozen_systemd_app_units", return_value=[]),
            mock.patch.object(freezerctld.GLib, "timeout_add_seconds", return_value=11),
            mock.patch.object(freezerctld.GLib, "timeout_add", return_value=12),
        ):
            daemon._on_name_acquired(daemon.bus, "org.local.FreezerCTL")
        self.assertTrue(daemon._owns_bus_name)
        self.assertIn("thaw_all:startup_recovery", events)

    def test_find_frozen_systemd_app_units_runs_systemctl_fallback_on_dbus_error(self) -> None:
        from unittest import mock
        from freezer_core import GioSystemdBackend
        from freezer_doctor import find_frozen_systemd_app_units

        be = object.__new__(GioSystemdBackend)
        be._call_manager = mock.Mock(side_effect=RuntimeError("dbus down"))  # type: ignore[method-assign]

        cmds: list[list[str]] = []

        def fake_run_cmd(cmd: list[str]) -> tuple[int, str, str]:
            cmds.append(cmd)
            if "list-units" in cmd:
                return 0, "app-discord-101.scope loaded active running Discord\n", ""
            if "show" in cmd:
                return 0, "Id=app-discord-101.scope\nFreezerState=frozen\n", ""
            return 1, "", ""

        res = find_frozen_systemd_app_units(be, run_cmd=fake_run_cmd)
        self.assertEqual(res, ["app-discord-101.scope"])
        self.assertGreaterEqual(len(cmds), 2)

    def test_on_power_state_changed_clears_dry_run_and_thaws_newly_protected_tray_audio_inhibited(
        self,
    ) -> None:
        from freezer_core import InhibitorSnapshot, PowerState, ProfileConfig

        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_tray = "app-discord-101.scope"
            u_audio = "app-spotify-102.scope"
            u_inh = "app-obs-103.scope"
            for pid, u in [(101, u_tray), (102, u_audio), (103, u_inh)]:
                be.register_app(pid, u)

            class _FakeTray:
                def get_tray_snapshot(self) -> tuple[set[int], bool]:
                    return {101}, True

                def get_tray_pids(self) -> set[int]:
                    return {101}

                def is_available(self) -> bool:
                    return True

                def invalidate(self) -> None:
                    pass

            class _FakeInh:
                def get_inhibitors(self) -> InhibitorSnapshot:
                    return InhibitorSnapshot(blocking_pids={103: "recording"}, inhibited_apps={})

            cfg = Config(
                allowlist=("discord", "spotify", "obs"),
                trigger_mode="unfocused",
                debounce_seconds=10,
                skip_if_playing_audio=False,
                skip_if_busy=False,
                skip_if_inhibited=False,
                skip_tray_only_apps=False,
                dry_run=False,
                auto_power_profiles=True,
                ac_profile="plugged_in",
                battery_profile="battery",
                profiles=(
                    ProfileConfig(
                        name="plugged_in",
                        dry_run=False,
                        skip_tray_only_apps=True,
                        skip_if_playing_audio=True,
                        skip_if_inhibited=True,
                    ),
                    ProfileConfig(
                        name="battery",
                        dry_run=True,
                        skip_tray_only_apps=False,
                        skip_if_playing_audio=False,
                        skip_if_inhibited=False,
                    ),
                ),
            )
            audio = FakeAudioInspector()
            audio.active_pids = {102}
            ctrl = FreezerController(
                config=cfg,
                backend=be,
                audio_inspector=audio,
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=FakeScheduler(),
                tray_inspector=_FakeTray(),
                inhibitor_inspector=_FakeInh(),
            )
            # Start on battery (dry_run=True) with a dry-run frozen unit
            ctrl.power_state = PowerState(has_battery=True, on_battery=True, source="battery")
            ctrl.dry_run_frozen_units.add(u_tray)
            # Also have frozen units across tray, audio, inhibited
            for u in (u_tray, u_audio, u_inh):
                ctrl.frozen_units.add(u)
                be.freezer_state[u] = "frozen"

            # Switch to AC (dry_run=False, enables skip_tray_only_apps, skip_if_playing_audio, skip_if_inhibited)
            ctrl.on_power_state_changed(PowerState(has_battery=True, on_battery=False, source="ac"))
            self.assertEqual(ctrl.dry_run_frozen_units, set())
            for u in (u_tray, u_audio, u_inh):
                self.assertNotIn(u, ctrl.frozen_units)
                self.assertIn(u, be.thaw_calls)

    def test_sysfs_power_state_ignores_wireless_device_batteries(self) -> None:
        from freezer_core import LinuxPowerInspector

        with tempfile.TemporaryDirectory() as tmp:
            ps_dir = Path(tmp) / "power_supply"
            mouse = ps_dir / "hidpp_battery_0"
            mouse.mkdir(parents=True)
            (mouse / "type").write_text("Battery\n", encoding="utf-8")
            (mouse / "scope").write_text("Device\n", encoding="utf-8")
            (mouse / "status").write_text("Discharging\n", encoding="utf-8")

            insp = LinuxPowerInspector(system_bus=None, power_supply_dir=ps_dir)
            insp._system_bus = None
            state = insp._sysfs_power_state()
            self.assertFalse(state.has_battery)
            self.assertFalse(state.on_battery)
            self.assertEqual(state.source, "desktop")

    def test_offline_thaw_all_prunes_exited_units_from_state_store(self) -> None:
        import importlib.machinery
        import importlib.util
        from unittest import mock

        cli_path = REPO_ROOT / "src" / "freezerctl"
        loader = importlib.machinery.SourceFileLoader("freezerctl_cli_mod", str(cli_path))
        spec = importlib.util.spec_from_loader("freezerctl_cli_mod", loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state"
            store = StateStore(state_path)
            store.save({"app-exited-999.scope"})

            with (
                mock.patch.object(cli_mod, "_call_daemon", return_value=None),
                mock.patch.object(cli_mod, "_emergency_thaw_unit", return_value=False),
                mock.patch.object(cli_mod, "_systemd_freezer_state", return_value="not-found"),
            ):
                ok, _msg, _thawed = cli_mod._thaw_all_action(state_path, sweep_systemd=False)

            self.assertTrue(ok)
            self.assertEqual(store.load(), set())


class TestWholeBranchReviewFixes(unittest.TestCase):
    def test_become_monitor_filter_allows_handshake_call_and_reply_but_drops_monitored_calls(self) -> None:
        from unittest import mock
        import freezerctld

        class _FakeMsg:
            def __init__(self, mtype: Any, iface: str = "", member: str = "", path: str = "", dest: str = "") -> None:
                self._mtype = mtype
                self._iface = iface
                self._member = member
                self._path = path
                self._dest = dest

            def get_message_type(self) -> Any:
                return self._mtype

            def get_interface(self) -> str:
                return self._iface

            def get_member(self) -> str:
                return self._member

            def get_path(self) -> str:
                return self._path

            def get_destination(self) -> str:
                return self._dest

        class _FilteringConn:
            def __init__(self) -> None:
                self.filter_fn: Any = None
                self.closed_handlers: dict[int, Any] = {}
                self.next_hid = 1

            def set_exit_on_close(self, _v: bool) -> None:
                pass

            def add_filter(self, fn: Any) -> int:
                self.filter_fn = fn
                return 1

            def connect(self, sig: str, fn: Any) -> int:
                hid = self.next_hid
                self.next_hid += 1
                self.closed_handlers[hid] = fn
                return hid

            def disconnect(self, hid: int) -> None:
                self.closed_handlers.pop(hid, None)

            def call_sync(
                self, _bus: str, path: str, iface: str, method: str, _params: Any, *_rest: Any
            ) -> Any:
                # Real GIO runs registered filter on outgoing METHOD_CALL and incoming METHOD_RETURN!
                out_msg = _FakeMsg(freezerctld.Gio.DBusMessageType.METHOD_CALL, iface, method, path, _bus)
                if self.filter_fn is not None:
                    passed_out = self.filter_fn(self, out_msg, False)
                    if passed_out is None:
                        raise TimeoutError("Outgoing BecomeMonitor dropped by filter!")
                    reply_msg = _FakeMsg(freezerctld.Gio.DBusMessageType.METHOD_RETURN)
                    passed_in = self.filter_fn(self, reply_msg, True)
                    if passed_in is None:
                        raise TimeoutError("Incoming BecomeMonitor METHOD_RETURN dropped by filter!")
                return None

            def remove_filter(self, _fid: int) -> None:
                self.filter_fn = None

            def close_sync(self, _c: Any) -> None:
                pass

        daemon = object.__new__(freezerctld.FreezerCTLDaemon)
        daemon._wake_bus = None
        daemon._wake_filter_id = None
        daemon._wake_closed_handler_id = None
        daemon._wake_lock = __import__("threading").Lock()
        daemon._pending_wake_keys = set()
        daemon._priority_wake_keys = set()
        daemon._wake_monitor_active = False
        daemon._wake_monitor_error = ""
        daemon._wake_monitor_reconnects = 0
        daemon._wake_reconnect_timer_id = None
        daemon._wake_backoff_seconds = 2
        daemon._shutting_down = False
        daemon.controller = mock.Mock()
        daemon.controller.paused = False
        daemon.controller.frozen_units = set()
        daemon.controller.dry_run_frozen_units = set()
        daemon.controller._pending_timers = {}

        conn = _FilteringConn()
        with (
            mock.patch.object(freezerctld.Gio, "dbus_address_get_for_bus_sync", return_value="unix:path=/tmp/fake"),
            mock.patch.object(freezerctld.Gio.DBusConnection, "new_for_address_sync", return_value=conn),
        ):
            daemon._start_dbus_wake_monitor()

        self.assertTrue(daemon._wake_monitor_active, f"Monitor failed: {daemon._wake_monitor_error}")
        # Once active, incoming monitored METHOD_CALL must return None so GIO never sends an error reply
        mon_msg = _FakeMsg(
            freezerctld.Gio.DBusMessageType.METHOD_CALL,
            "org.kde.StatusNotifierItem",
            "Activate",
            "/StatusNotifierItem",
            ":1.50",
        )
        self.assertIsNone(daemon._on_wake_dbus_message(conn, mon_msg, True))

        # Stale closed signal from an older connection must NOT clobber the active _wake_bus!
        old_conn = object()
        daemon._on_wake_bus_closed(old_conn, True, RuntimeError("old conn closed"))
        self.assertTrue(daemon._wake_monitor_active)
        self.assertIs(daemon._wake_bus, conn)

    def test_systemd_unit_new_and_start_job_new_actually_thaw_frozen_unit(self) -> None:
        import freezerctld

        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(tmp, allowlist=("discord",), dry_run=False)
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"

            daemon = object.__new__(freezerctld.FreezerCTLDaemon)
            daemon.controller = ctrl
            daemon._systemd_reloading = False
            daemon._systemd_reloading_until = 0.0

            # 1. Reloading(False) sets grace window cleanly (requires `import time`)
            daemon._on_systemd_reloading(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "Reloading", _FakeVariant((False,)),
            )
            self.assertGreater(daemon._systemd_reloading_until, 0.0)
            daemon._systemd_reloading_until = 0.0

            # 2. New instance UnitNew actually thaws the frozen unit
            daemon._on_systemd_unit_or_job_new(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "UnitNew", _FakeVariant(("app-discord-202.scope", "/org/freedesktop/systemd1/unit/new")),
            )
            self.assertNotIn(u_scope, ctrl.frozen_units)

            # 3. Start JobNew actually thaws the frozen unit
            ctrl.frozen_units.add(u_scope)
            be.freezer_state[u_scope] = "frozen"

            class _StartJobBus:
                def call_sync(self, *_args: Any, **_kwargs: Any) -> Any:
                    return _FakeVariant(("start",))

            daemon.bus = _StartJobBus()  # type: ignore[assignment]
            daemon._on_systemd_unit_or_job_new(
                None, "", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                "JobNew", _FakeVariant((55, "/org/freedesktop/systemd1/job/55", "app-discord-303.scope")),
            )
            self.assertNotIn(u_scope, ctrl.frozen_units)

    def test_non_blocking_guards_postpone_instead_of_failing_open_on_stale_cache(self) -> None:
        from unittest import mock
        from freezer_core import PipeWireAudioInspector

        with tempfile.TemporaryDirectory() as tmp:
            be = FakeSystemdBackend()
            u_scope = "app-discord-101.scope"
            be.register_app(101, u_scope)
            be.register_app(200, "app-kitty-200.scope")

            nb_audio = PipeWireAudioInspector(cache_ttl=2.0, non_blocking=True)
            # Cold cache (_cache_ts == 0.0)
            self.assertFalse(nb_audio.is_cache_fresh())

            sched = FakeScheduler()
            ctrl = FreezerController(
                config=Config(
                    allowlist=("discord",),
                    trigger_mode="unfocused",
                    debounce_seconds=10,
                    skip_if_playing_audio=True,
                    skip_if_busy=False,
                    skip_if_inhibited=False,
                    skip_tray_only_apps=False,
                    dry_run=False,
                ),
                backend=be,
                audio_inspector=nb_audio,
                state_store=StateStore(Path(tmp) / "state"),
                scheduler=sched,
            )
            ctrl.on_focus_changed(200, "kitty", False)
            with mock.patch("freezer_core.threading.Thread"):
                outcome = ctrl._freeze_if_safe(u_scope, "discord", reason="unfocused")
            # Must postpone briefly to let background refresh finish rather than freezing blindly!
            self.assertEqual(outcome, "postponed")
            self.assertNotIn(u_scope, ctrl.frozen_units)
            self.assertIn("refreshing", ctrl.postponed_units.get(u_scope, "").lower())

    def test_plasma65_active_inhibitions_5tuple_parsed_correctly(self) -> None:
        from freezer_core import extract_powerdevil_inhibitors

        # Plasma 6.5+ ActiveInhibitions returns a(ssssu): (what, who, why, mode, flags)
        pd = extract_powerdevil_inhibitors(
            [
                ("sleep:idle", "com.discordapp.Discord.desktop", "Voice call", "block", 3),
                ("sleep", "NetworkManager", "delay lock", "delay", 1),
            ]
        )
        self.assertIn("discord", pd)
        self.assertIn("com.discordapp.discord", pd)
        self.assertNotIn("sleep:idle", pd)
        self.assertNotIn("networkmanager", pd)

    def test_flatpak_generic_leaf_apps_remain_eligible_and_match_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(
                tmp, allowlist=("spotify", "telegram", "brave", "bitwarden"), dry_run=False
            )
            cases = [
                ("app-flatpak-com.spotify.Client-101.scope", "spotify"),
                ("app-flatpak-org.telegram.desktop-102.scope", "telegram"),
                ("app-flatpak-com.brave.Browser-103.scope", "brave"),
                ("app-flatpak-com.bitwarden.desktop-104.scope", "bitwarden"),
            ]
            for idx, (unit, cls) in enumerate(cases, start=101):
                be.register_app(idx, unit)
                self.assertTrue(ctrl.is_unit_eligible(unit, cls), f"{unit} should be eligible for {cls}")
                self.assertTrue(ctrl.is_unit_eligible(unit, ""), f"{unit} should be eligible by slug alone")
                self.assertIn(unit, ctrl._matching_app_units(None, cls))

    def test_collect_candidate_scopes_stale_pid2_does_not_wipe_other_flatpak_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, be, _sched, _store = _make_controller(tmp, allowlist=("discord",), dry_run=False)
            u_disc = "app-flatpak-com.discordapp.Discord-101.scope"
            be.register_app(101, u_disc)

            # Both Discord and another unmatched Flatpak report container PID 2
            ctrl.on_window_tracked(2, "discord", window_id="w-discord")
            ctrl.on_window_tracked(2, "ghost-flatpak", window_id="w-ghost")
            ctrl.visible_pids.add(2)

            candidates = ctrl._collect_candidate_scopes()
            self.assertIn(u_disc, candidates)
            self.assertIn("w-discord", ctrl._tracked_window_entries)
            self.assertNotIn("w-ghost", ctrl._tracked_window_entries)
            self.assertIn(2, ctrl.visible_pids)

    def test_kwin_connects_decoration_changed_and_geometry_debounce_keeps_active_transition(self) -> None:
        js = (REPO_ROOT / "kwin-script" / "contents" / "code" / "main.js").read_text(encoding="utf-8")
        self.assertIn("decorationChanged", js)
        self.assertIn("decorationPolicyChanged", js)

        result = _run_main_js_harness("""
            const w1 = makeWindow({
                pid: 101,
                resourceClass: 'discord',
                internalId: 'w1',
                frameGeometry: { x: 0, y: 0, width: 800, height: 600 },
            });
            const w2 = makeWindow({
                pid: 202,
                resourceClass: 'kitty',
                internalId: 'w2',
                frameGeometry: { x: 0, y: 0, width: 800, height: 600 },
            });
            windows.push(w1, w2);
            workspace.activeWindow = w1;
            vm.runInContext(code, sandbox);
            dbusCalls.length = 0;

            // Active window goes borderless fullscreen, then background window resizes within 150ms!
            w1.noBorder = true;
            w1.frameGeometry = { x: 0, y: 0, width: 1920, height: 1080 };
            w1.frameGeometryChanged.emit();
            w2.frameGeometry = { x: 10, y: 10, width: 700, height: 500 };
            w2.frameGeometryChanged.emit();

            for (const t of timers) {
                if (t.singleShot && t.active) t.trigger();
            }
            const focusCalls = dbusCalls.filter(c => c.method === 'OnFocusChanged');
            console.log(JSON.stringify({ focusCalls }));
        """)
        self.assertEqual(len(result["focusCalls"]), 1)
        self.assertEqual(result["focusCalls"][0]["args"][2], True)

    def test_minor_fixes_autostart_thaw_all_and_proc_net_unix_unconnected_stream(self) -> None:
        import importlib.machinery
        import importlib.util
        from unittest import mock
        import freezer_core

        # 1. Unconnected SOCK_STREAM with path is NOT classified as bound SOCK_DGRAM (state 7)
        sample = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000000000000000: 00000002 00000000 00000000 0001 01 55555 /tmp/unconnected.sock\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "unix"
            fp.write_text(sample, encoding="utf-8")
            parsed = freezer_core.read_proc_net_unix(fp)
            self.assertNotEqual(parsed[55555][0], 7)
            self.assertNotEqual(parsed[55555][0], 10)

        # 2. Offline thaw-all prunes exited @autostart.service reporting FreezerState=running
        cli_path = REPO_ROOT / "src" / "freezerctl"
        loader = importlib.machinery.SourceFileLoader("freezerctl_cli_mod2", str(cli_path))
        spec = importlib.util.spec_from_loader("freezerctl_cli_mod2", loader)
        assert spec is not None
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state"
            store = StateStore(state_path)
            store.save({"app-com.discordapp.Discord@autostart.service"})
            with (
                mock.patch.object(cli_mod, "_call_daemon", return_value=None),
                mock.patch.object(cli_mod, "_emergency_thaw_unit", return_value=False),
                mock.patch.object(cli_mod, "_systemd_freezer_state", return_value="running"),
            ):
                ok, _msg, _thawed = cli_mod._thaw_all_action(state_path, sweep_systemd=False)
            self.assertTrue(ok)
            self.assertEqual(store.load(), set())

    def test_reload_kwin_script_action_unloads_before_reconfigure_and_start(self) -> None:
        from freezer_doctor import reload_kwin_script_action

        for tool_name in ("qdbus6", "gdbus"):
            cmds: list[list[str]] = []

            def fake_run(cmd: list[str]) -> tuple[int, str, str]:
                cmds.append(cmd)
                return 0, "", ""

            ok, _msg = reload_kwin_script_action(
                run_cmd=fake_run,
                which=lambda name, t=tool_name: f"/usr/bin/{name}" if name in ("kwriteconfig6", t) else None,
            )
            self.assertTrue(ok)
            dbus_cmds = [c for c in cmds if c[0] == tool_name]
            self.assertEqual(len(dbus_cmds), 3, f"expected unload+reconfigure+start for {tool_name}, got {dbus_cmds}")
            self.assertTrue(any("unloadScript" in arg for arg in dbus_cmds[0]), dbus_cmds)
            self.assertIn("freezerctl", dbus_cmds[0])
            self.assertTrue(any("reconfigure" in arg for arg in dbus_cmds[1]), dbus_cmds)
            self.assertTrue(any("start" in arg for arg in dbus_cmds[2]), dbus_cmds)

    def test_doctor_dependency_hints_are_distro_agnostic(self) -> None:
        from freezer_doctor import run_doctor
        from freezer_icons import TerminalCapabilities

        cases = [
            ("apt-get", "sudo apt install", "python3-gi", ("pacman", "dnf", "zypper", "CachyOS")),
            ("dnf", "sudo dnf install", "python3-gobject", ("pacman", "apt ", "zypper", "CachyOS")),
            ("zypper", "sudo zypper install", "python3-gobject", ("pacman", "apt ", "dnf", "CachyOS")),
            ("pacman", "sudo pacman -S", "python-gobject", ("apt ", "dnf", "zypper", "CachyOS")),
            (None, "package manager", "PyGObject", ("pacman", "apt ", "dnf", "zypper", "CachyOS")),
        ]
        for pm_bin, expected_cmd, expected_pkg, forbidden in cases:
            with tempfile.TemporaryDirectory() as tmp:
                cg_missing = Path(tmp) / "missing_cgroup.controllers"
                svc = Path(tmp) / "freezerctl.service"
                svc.write_text("[Unit]\n", encoding="utf-8")
                kwinrc = Path(tmp) / "kwinrc"
                kwinrc.write_text("[Plugins]\nfreezerctlEnabled=true\n", encoding="utf-8")
                cfg = Path(tmp) / "config.toml"
                cfg.write_text('trigger_mode = "unfocused"\nallowlist = ["firefox"]\n', encoding="utf-8")

                def fake_which(name: str, pm: str | None = pm_bin) -> str | None:
                    if pm and name == pm:
                        return f"/usr/bin/{name}"
                    return None

                report = run_doctor(
                    cfg_path=cfg,
                    state_file=Path(tmp) / "state",
                    probe_tty=False,
                    detected_caps=TerminalCapabilities(protocol="none", truecolor=True, unicode=True),
                    env={"XDG_SESSION_TYPE": "wayland", "KDE_SESSION_VERSION": "6", "XDG_CURRENT_DESKTOP": "KDE"},
                    cgroup_controllers_path=cg_missing,
                    service_unit_path=svc,
                    kwinrc_path=kwinrc,
                    which=fake_which,
                    run_cmd=lambda cmd: (1, "", "missing"),
                    probe_gi=lambda: (False, "No module named 'gi'"),
                    probe_pillow=lambda: (False, ""),
                    fetch_daemon_status=lambda: None,
                    systemd_backend=FakeSystemdBackend(),
                )
                hints = "\n".join(c.fix_hint for c in report.checks if c.fix_hint)
                self.assertIn(expected_cmd, hints, f"pm={pm_bin}: {hints}")
                self.assertIn(expected_pkg, hints, f"pm={pm_bin}: {hints}")
                for bad in forbidden:
                    self.assertNotIn(bad, hints, f"pm={pm_bin} leaked {bad!r} in hints: {hints}")

if __name__ == "__main__":
    unittest.main()
