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
from test_freezer import FakeAudioInspector, FakeScheduler, FakeSystemdBackend  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
