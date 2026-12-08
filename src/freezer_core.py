# SPDX-License-Identifier: GPL-3.0-or-later
"""Core logic for FreezerCTL.

Handles configuration loading, per-app modes & delays, power-aware profiles,
allowlist/denylist enforcement, systemd user D-Bus scope resolution and
freeze/thaw calls, PipeWire/PulseAudio active stream inspection, read-only
cgroup CPU/RAM/disk I/O and download activity guards, KDE/systemd inhibitor
guards, tray/visible-window guards, KWin unresponsive auto-thaw, live cgroup
v2 resource telemetry & savings estimation, runtime state persistence, and
state transitions.
"""

from __future__ import annotations

import collections
import dataclasses
import fnmatch
import json
import logging
import math
import os
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
import tomllib
from pathlib import Path
from typing import Any, Callable, Protocol

LOGGER = logging.getLogger("freezerctl")

DBUS_NAME = "org.local.FreezerCTL"
DBUS_PATH = "/FreezerCTL"
DBUS_IFACE = "org.local.FreezerCTL"

SYSTEMD_DBUS_NAME = "org.freedesktop.systemd1"
SYSTEMD_DBUS_PATH = "/org/freedesktop/systemd1"
SYSTEMD_MANAGER_IFACE = "org.freedesktop.systemd1.Manager"
SYSTEMD_UNIT_IFACE = "org.freedesktop.systemd1.Unit"
SYSTEMD_SCOPE_IFACE = "org.freedesktop.systemd1.Scope"
SYSTEMD_SERVICE_IFACE = "org.freedesktop.systemd1.Service"
DBUS_PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"

LOGIND_DBUS_NAME = "org.freedesktop.login1"
LOGIND_DBUS_PATH = "/org/freedesktop/login1"
LOGIND_MANAGER_IFACE = "org.freedesktop.login1.Manager"

POWERDEVIL_DBUS_NAME = "org.kde.Solid.PowerManagement"
POWERDEVIL_POLICY_PATH = "/org/kde/Solid/PowerManagement/PolicyAgent"
POWERDEVIL_POLICY_IFACE = "org.kde.Solid.PowerManagement.PolicyAgent"

UPOWER_DBUS_NAME = "org.freedesktop.UPower"
UPOWER_DBUS_PATH = "/org/freedesktop/UPower"
UPOWER_DBUS_IFACE = "org.freedesktop.UPower"

STATUS_NOTIFIER_WATCHER_NAME = "org.kde.StatusNotifierWatcher"
STATUS_NOTIFIER_WATCHER_PATH = "/StatusNotifierWatcher"
STATUS_NOTIFIER_WATCHER_IFACE = "org.kde.StatusNotifierWatcher"

KWIN_SCRIPT_SECTION = "Script-freezerctl"

VALID_TRIGGER_MODES = ("fullscreen", "unfocused")
VALID_IPC_GUARD_MODES = ("wake", "keep_awake", "off")
PER_APP_DELAY_PRESETS: tuple[int, ...] = (3, 5, 10, 15, 30)
UNRESPONSIVE_COOLDOWN_SECONDS = 15.0
IPC_WAKE_COOLDOWN_SECONDS = 15.0
WINDOW_WAKE_COOLDOWN_SECONDS = 3.0
LAUNCH_WAKE_COOLDOWN_SECONDS = 15.0
RESOURCE_HISTORY_LEN = 60

DEFAULT_ALLOWLIST: tuple[str, ...] = ()

# File extensions indicating an active in-progress download.
ACTIVE_DOWNLOAD_SUFFIXES: tuple[str, ...] = (
    ".part",
    ".crdownload",
    ".aria2",
    ".opdownload",
)

# Hard-coded non-overridable denylist covering distro-agnostic core systemd,
# KDE Plasma, audio, D-Bus, and session infrastructure. Matched against unit
# names, extracted app scope slugs, and KWin resourceClass values.
HARD_DENYLIST_PATTERNS: tuple[str, ...] = (
    "plasma-*",
    "plasmashell*",
    "org.kde.plasmashell*",
    "kwin*",
    "pipewire*",
    "wireplumber*",
    "dbus*",
    "systemd*",
    "init.scope",
    "xdg-*",
    "portal*",
    "freezerctl*",
    "ksmserver*",
    "kded*",
    "sddm*",
    "polkit*",
)

_HEX_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_SCOPE_SUFFIX_RE = re.compile(
    r"(?:@autostart|@[0-9a-fA-F-]+|-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|-[0-9a-fA-F]{16,}|-\d+)$"
)
# KDE Plasma 6 KIO launches .desktop GUI apps as transient app-<id>@<uuid>.service or @autostart.service units.
_TRANSIENT_APP_SERVICE_RE = re.compile(r"^app-.+@(?:autostart|[0-9a-fA-F-]{8,})\.service$")


def is_freezable_app_unit_type(unit_name: str | None) -> bool:
    """Allow only user .scope units or KDE Plasma 6 transient app-<id>@<uuid>.service units."""
    if not unit_name:
        return False
    if unit_name.endswith(".scope"):
        return True
    return bool(_TRANSIENT_APP_SERVICE_RE.match(unit_name))


def default_config_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else (Path.home() / ".config")
    return base / "freezerctl" / "config.toml"


def default_kwinrc_path() -> Path:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else (Path.home() / ".config")
    return base / "kwinrc"


def default_state_path() -> Path:
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime_dir) / "freezerctl.state"


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_GLOB_BRACKET_RE = re.compile(r"\[[^\]]*\]")


def sanitize_terminal_text(text: str) -> str:
    """Strip ANSI/OSC escape sequences and replace C0/C1 control chars with spaces."""
    if not text:
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", str(text))
    cleaned = _CONTROL_CHARS_RE.sub(" ", cleaned)
    return cleaned.strip()


def _is_valid_extra_allowlist_pattern(pattern: str) -> bool:
    if not pattern or len(pattern) > 128:
        return False
    # Reject wildcard-only patterns (e.g. '*', '**', '?', '*.*', '[a-z]*') that match everything
    literal = _GLOB_BRACKET_RE.sub("", pattern)
    literal = literal.replace("*", "").replace("?", "")
    return any(ch.isalnum() for ch in literal)


def parse_extra_allowlist_csv(raw_csv: str) -> tuple[str, ...]:
    """Parse comma-separated window classes from the KWin Script settings field."""
    if not raw_csv:
        return ()
    seen: dict[str, None] = {}
    for item in raw_csv.split(","):
        cleaned = item.strip().lower()
        if not _is_valid_extra_allowlist_pattern(cleaned):
            continue
        seen[cleaned] = None
        if len(seen) >= 256:
            break
    return tuple(seen)


def load_kwin_extra_allowlist(kwinrc_path: Path | None = None) -> tuple[str, ...]:
    """Read optional [Script-freezerctl] ExtraAllowlist from kwinrc.

    Uses a minimal section scanner rather than configparser so KDE-specific
    kwinrc syntax (e.g. [$i], [$e], duplicate keys) never causes parse errors.
    Missing files or sections simply return an empty tuple.
    """
    path = kwinrc_path or default_kwinrc_path()
    if not path.exists():
        return ()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        LOGGER.debug("Could not read %s: %s", path, exc)
        return ()

    in_section = False
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            in_section = section == KWIN_SCRIPT_SECTION
            continue
        if in_section and "=" in line:
            key, val = line.split("=", 1)
            if key.strip() == "ExtraAllowlist":
                return parse_extra_allowlist_csv(val)
    return ()


def unescape_systemd_name(name: str) -> str:
    """Decode systemd \\xHH escape sequences (e.g. \\x2d -> '-')."""
    return _HEX_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), name)


def extract_scope_slug(unit_name: str) -> str:
    """Extract the application identifier from a systemd user app scope/service name."""
    decoded = unescape_systemd_name(unit_name).strip().lower()
    if decoded.endswith(".scope"):
        decoded = decoded[:-6]
    elif decoded.endswith(".service"):
        decoded = decoded[:-8]
    if decoded.startswith("app-flatpak-"):
        decoded = decoded[len("app-flatpak-") :]
    elif decoded.startswith("app-"):
        decoded = decoded[len("app-") :]
    prev = None
    while prev != decoded:
        prev = decoded
        decoded = _SCOPE_SUFFIX_RE.sub("", decoded)
    return decoded.strip("-@.")


_GENERIC_IDENTITY_SEGMENTS: frozenset[str] = frozenset(
    {
        "app",
        "bin",
        "gui",
        "kde",
        "org",
        "com",
        "net",
        "io",
        "desktop",
        "client",
        "browser",
        "launcher",
        "flatpak",
        "service",
        "scope",
        "stable",
        "beta",
        "nightly",
        "canary",
    }
)


def _meaningful_dotted_segment(val: str) -> str | None:
    """Extract the most specific non-generic segment from a reverse-DNS identifier.

    Handles both normal leaves (``com.discordapp.discord`` -> ``discord``) and generic
    leaves (``com.spotify.client`` -> ``spotify``, ``org.telegram.desktop`` -> ``telegram``).
    """
    parts = [p.strip("-@._ ") for p in val.split(".") if p.strip("-@._ ")]
    if len(parts) < 2:
        return None
    # Skip index 0 TLD (com/org/net/io/...) when there are 3+ reverse-DNS parts
    min_idx = 1 if len(parts) >= 3 else 0
    for idx in range(len(parts) - 1, min_idx - 1, -1):
        seg = parts[idx]
        if len(seg) >= 3 and seg not in _GENERIC_IDENTITY_SEGMENTS:
            return seg
    return None


def app_identity_tokens(unit_name: str, resource_class: str = "") -> set[str]:
    """Return normalized app identity tokens for matching new launches against frozen units."""
    tokens: set[str] = set()

    def _add_candidate(raw: str) -> None:
        val = raw.strip().lower()
        if not val:
            return
        if val.endswith(".desktop"):
            val = val[:-8]
        val = val.strip("-@._ ")
        if not val:
            return
        tokens.add(val)
        if "." in val:
            seg = _meaningful_dotted_segment(val)
            if seg:
                tokens.add(seg)
        if "_" in val:
            leaf = val.rsplit("_", 1)[-1].strip("-@._ ")
            if len(leaf) >= 3 and leaf not in _GENERIC_IDENTITY_SEGMENTS:
                tokens.add(leaf)

    if unit_name:
        _add_candidate(extract_scope_slug(unit_name))
    if resource_class:
        _add_candidate(resource_class)
    return tokens


def _candidate_tokens(unit_name: str, resource_class: str = "") -> set[str]:
    tokens: set[str] = set()
    if unit_name:
        lowered = unescape_systemd_name(unit_name).strip().lower()
        tokens.add(lowered)
        if lowered.endswith(".scope"):
            tokens.add(lowered[:-6])
        elif lowered.endswith(".service"):
            tokens.add(lowered[:-8])
        elif "." in lowered:
            tokens.add(lowered.rsplit(".", 1)[0])
        slug = extract_scope_slug(unit_name)
        if slug:
            tokens.add(slug)
            if "." in slug:
                tokens.add(slug.rsplit(".", 1)[-1])
    if resource_class:
        cls = resource_class.strip().lower()
        tokens.add(cls)
        if "." in cls:
            tokens.add(cls.rsplit(".", 1)[-1])
    return {t for t in tokens if t}


def is_denylisted(unit_name: str, resource_class: str = "") -> bool:
    """Return True if unit_name or resource_class matches any hard-denylisted pattern."""
    candidates = _candidate_tokens(unit_name, resource_class)
    for token in candidates:
        for pattern in HARD_DENYLIST_PATTERNS:
            if fnmatch.fnmatchcase(token, pattern):
                return True
    return False


def _allowlist_candidates(raw: str) -> list[str]:
    normalized = raw.strip().lower()
    if not normalized:
        return []
    if normalized.endswith(".desktop"):
        normalized = normalized[:-8].strip()
    if not normalized:
        return []
    candidates = [normalized]
    if "." in normalized:
        seg = _meaningful_dotted_segment(normalized)
        if seg and seg not in candidates:
            candidates.append(seg)
    return candidates


def is_allowlisted(name: str, allowlist: tuple[str, ...]) -> bool:
    """Return True if a KWin resourceClass or scope slug matches the explicit allowlist."""
    if not name or not allowlist:
        return False
    name_candidates = _allowlist_candidates(name)
    if not name_candidates:
        return False

    for raw_entry in allowlist:
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        has_glob = any(ch in entry for ch in "*?[")
        if has_glob:
            for cand in name_candidates:
                if fnmatch.fnmatchcase(cand, entry):
                    return True
            continue
        entry_candidates = _allowlist_candidates(entry)
        for cand in name_candidates:
            if cand in entry_candidates:
                return True
    return False


def _unit_matches_resource_class(unit_name: str, resource_class: str) -> bool:
    """Return True if a systemd app unit's identity relates to the window's resourceClass."""
    u_tokens = app_identity_tokens(unit_name)
    c_tokens = app_identity_tokens("", resource_class)
    if not u_tokens or not c_tokens:
        return False
    if u_tokens & c_tokens:
        return True
    for u in u_tokens:
        if len(u) < 3 or u in _GENERIC_IDENTITY_SEGMENTS:
            continue
        for c in c_tokens:
            if len(c) < 3 or c in _GENERIC_IDENTITY_SEGMENTS:
                continue
            if (
                c.startswith(u + "-")
                or c.startswith(u + "_")
                or u.startswith(c + "-")
                or u.startswith(c + "_")
            ):
                return True
    return False


@dataclasses.dataclass(frozen=True)
class ProfileConfig:
    """Named profile overriding a subset of base Config settings."""

    name: str
    trigger_mode: str | None = None
    debounce_seconds: int | None = None
    dry_run: bool | None = None
    skip_if_playing_audio: bool | None = None
    skip_if_busy: bool | None = None
    busy_cpu_percent: float | None = None
    busy_io_write_kbps: float | None = None
    skip_if_inhibited: bool | None = None
    skip_tray_only_apps: bool | None = None
    skip_visible_windows: bool | None = None
    keep_other_monitor_fullscreen: bool | None = None
    skip_fuse_mounts: bool | None = None
    ipc_guard_mode: str | None = None

    def validate(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("Profile name must be non-empty")
        if self.trigger_mode is not None and self.trigger_mode not in VALID_TRIGGER_MODES:
            raise ValueError(
                f"Invalid profile[{self.name!r}].trigger_mode={self.trigger_mode!r}; expected {VALID_TRIGGER_MODES}"
            )
        if self.debounce_seconds is not None:
            if isinstance(self.debounce_seconds, bool) or not isinstance(self.debounce_seconds, int):
                raise ValueError(f"profile[{self.name!r}].debounce_seconds must be an integer")
            if self.debounce_seconds < 0:
                raise ValueError(f"profile[{self.name!r}].debounce_seconds must be >= 0")
        if self.busy_cpu_percent is not None:
            if (
                not isinstance(self.busy_cpu_percent, (int, float))
                or isinstance(self.busy_cpu_percent, bool)
                or not math.isfinite(self.busy_cpu_percent)
                or self.busy_cpu_percent <= 0
            ):
                raise ValueError(f"profile[{self.name!r}].busy_cpu_percent must be a finite number > 0")
        if self.busy_io_write_kbps is not None:
            if (
                not isinstance(self.busy_io_write_kbps, (int, float))
                or isinstance(self.busy_io_write_kbps, bool)
                or not math.isfinite(self.busy_io_write_kbps)
                or self.busy_io_write_kbps <= 0
            ):
                raise ValueError(f"profile[{self.name!r}].busy_io_write_kbps must be a finite number > 0")
        if self.ipc_guard_mode is not None and self.ipc_guard_mode not in VALID_IPC_GUARD_MODES:
            raise ValueError(
                f"Invalid profile[{self.name!r}].ipc_guard_mode={self.ipc_guard_mode!r}; expected {VALID_IPC_GUARD_MODES}"
            )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for field in (
            "trigger_mode",
            "debounce_seconds",
            "dry_run",
            "skip_if_playing_audio",
            "skip_if_busy",
            "busy_cpu_percent",
            "busy_io_write_kbps",
            "skip_if_inhibited",
            "skip_tray_only_apps",
            "skip_visible_windows",
            "keep_other_monitor_fullscreen",
            "skip_fuse_mounts",
            "ipc_guard_mode",
        ):
            val = getattr(self, field)
            if val is not None:
                out[field] = val
        return out


DEFAULT_PROFILES: dict[str, ProfileConfig] = {
    "plugged_in": ProfileConfig(name="plugged_in", trigger_mode="fullscreen", debounce_seconds=10),
    "battery": ProfileConfig(name="battery", trigger_mode="unfocused", debounce_seconds=3),
    "gaming": ProfileConfig(name="gaming", trigger_mode="fullscreen", debounce_seconds=3),
}


@dataclasses.dataclass(frozen=True)
class PowerState:
    has_battery: bool = False
    on_battery: bool = False
    source: str = "desktop"  # "battery" | "ac" | "desktop"


@dataclasses.dataclass(frozen=True)
class Config:
    trigger_mode: str = "fullscreen"
    debounce_seconds: int = 5
    allowlist: tuple[str, ...] = DEFAULT_ALLOWLIST
    skip_if_playing_audio: bool = True
    skip_if_busy: bool = True
    busy_cpu_percent: float = 15.0
    busy_io_write_kbps: float = 128.0
    skip_if_inhibited: bool = True
    skip_tray_only_apps: bool = True
    skip_visible_windows: bool = False
    keep_other_monitor_fullscreen: bool = True
    skip_fuse_mounts: bool = True
    ipc_guard_mode: str = "wake"
    dry_run: bool = True
    app_modes: tuple[tuple[str, str], ...] = ()
    app_delays: tuple[tuple[str, int], ...] = ()
    active_profile: str = "default"
    auto_power_profiles: bool = False
    ac_profile: str = "plugged_in"
    battery_profile: str = "battery"
    profiles: tuple[ProfileConfig, ...] = ()
    monitor_stats: bool = False
    monitor_prompted: bool = False
    theme: str = "frost"

    def all_profiles(self) -> dict[str, ProfileConfig]:
        merged = dict(DEFAULT_PROFILES)
        for prof in self.profiles:
            merged[prof.name] = prof
        return merged

    def effective_for_power(self, on_battery: bool) -> tuple[Config, str]:
        """Resolve effective Config and active profile name for current power state."""
        prof_map = self.all_profiles()
        if self.auto_power_profiles:
            chosen_name = self.battery_profile if on_battery else self.ac_profile
        else:
            chosen_name = self.active_profile.strip().lower() or "default"

        if chosen_name in ("", "default", "base"):
            return self, "default"

        prof = prof_map.get(chosen_name)
        if prof is None:
            return self, "default"

        updates: dict[str, Any] = {}
        for field in (
            "trigger_mode",
            "debounce_seconds",
            "dry_run",
            "skip_if_playing_audio",
            "skip_if_busy",
            "busy_cpu_percent",
            "busy_io_write_kbps",
            "skip_if_inhibited",
            "skip_tray_only_apps",
            "skip_visible_windows",
            "keep_other_monitor_fullscreen",
            "skip_fuse_mounts",
            "ipc_guard_mode",
        ):
            val = getattr(prof, field)
            if val is not None:
                updates[field] = val
        if not updates:
            return self, chosen_name
        return dataclasses.replace(self, **updates), chosen_name

    def get_app_mode(self, resource_class: str = "", unit_name: str = "") -> str:
        """Return per-app trigger_mode override if configured, else global trigger_mode."""
        if not self.app_modes:
            return self.trigger_mode
        mode_map = dict(self.app_modes)
        cls = resource_class.strip().lower()
        if cls:
            if cls in mode_map:
                return mode_map[cls]
            if "." in cls:
                short = cls.rsplit(".", 1)[-1]
                if short in mode_map:
                    return mode_map[short]
        tokens = _candidate_tokens(unit_name, resource_class) | app_identity_tokens(unit_name, resource_class)
        for token in tokens:
            if token in mode_map:
                return mode_map[token]
        for pattern, mode in self.app_modes:
            if any(ch in pattern for ch in "*?["):
                for token in tokens:
                    if fnmatch.fnmatchcase(token, pattern):
                        return mode
        return self.trigger_mode

    def get_app_delay(self, resource_class: str = "", unit_name: str = "") -> int:
        """Return per-app freeze delay override (seconds) if configured, else global debounce_seconds."""
        if not self.app_delays:
            return self.debounce_seconds
        delay_map = dict(self.app_delays)
        cls = resource_class.strip().lower()
        if cls:
            if cls in delay_map:
                return delay_map[cls]
            if "." in cls:
                short = cls.rsplit(".", 1)[-1]
                if short in delay_map:
                    return delay_map[short]
        tokens = _candidate_tokens(unit_name, resource_class) | app_identity_tokens(unit_name, resource_class)
        for token in tokens:
            if token in delay_map:
                return delay_map[token]
        for pattern, delay in self.app_delays:
            if any(ch in pattern for ch in "*?["):
                for token in tokens:
                    if fnmatch.fnmatchcase(token, pattern):
                        return delay
        return self.debounce_seconds

    def validate(self) -> None:
        if self.trigger_mode not in VALID_TRIGGER_MODES:
            raise ValueError(
                f"Invalid trigger_mode {self.trigger_mode!r}; expected one of {VALID_TRIGGER_MODES}"
            )
        if self.ipc_guard_mode not in VALID_IPC_GUARD_MODES:
            raise ValueError(
                f"Invalid ipc_guard_mode {self.ipc_guard_mode!r}; expected one of {VALID_IPC_GUARD_MODES}"
            )
        if not isinstance(self.debounce_seconds, int) or isinstance(self.debounce_seconds, bool):
            raise ValueError("debounce_seconds must be an integer")
        if self.debounce_seconds < 0:
            raise ValueError("debounce_seconds must be >= 0")
        if (
            not isinstance(self.busy_cpu_percent, (int, float))
            or isinstance(self.busy_cpu_percent, bool)
            or not math.isfinite(self.busy_cpu_percent)
            or self.busy_cpu_percent <= 0
        ):
            raise ValueError("busy_cpu_percent must be a finite positive number")
        if (
            not isinstance(self.busy_io_write_kbps, (int, float))
            or isinstance(self.busy_io_write_kbps, bool)
            or not math.isfinite(self.busy_io_write_kbps)
            or self.busy_io_write_kbps <= 0
        ):
            raise ValueError("busy_io_write_kbps must be a finite positive number")
        for app_key, app_mode in self.app_modes:
            if not isinstance(app_key, str) or not app_key.strip():
                raise ValueError("app_modes keys must be non-empty strings")
            if app_mode not in VALID_TRIGGER_MODES:
                raise ValueError(
                    f"Invalid app_modes[{app_key!r}]={app_mode!r}; expected one of {VALID_TRIGGER_MODES}"
                )
        for app_key, app_delay in self.app_delays:
            if not isinstance(app_key, str) or not app_key.strip():
                raise ValueError("app_delays keys must be non-empty strings")
            if isinstance(app_delay, bool) or not isinstance(app_delay, int) or app_delay < 0:
                raise ValueError(
                    f"Invalid app_delays[{app_key!r}]={app_delay!r}; expected non-negative integer"
                )
        for prof in self.profiles:
            prof.validate()


def _parse_bool_key(raw: dict[str, Any], key: str, default: bool) -> bool:
    val = raw.get(key, default)
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be a boolean")
    return val


def _parse_profiles_table(raw_profiles: Any) -> tuple[ProfileConfig, ...]:
    if raw_profiles is None:
        return ()
    if not isinstance(raw_profiles, dict):
        raise ValueError("profiles must be a table of [profiles.<name>]")
    parsed: list[ProfileConfig] = []
    for raw_name, raw_tbl in sorted(raw_profiles.items()):
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("profile name must be a non-empty string")
        if not isinstance(raw_tbl, dict):
            raise ValueError(f"profiles.{raw_name} must be a TOML table")
        pname = raw_name.strip().lower()
        t_mode = raw_tbl.get("trigger_mode")
        if t_mode is not None:
            t_mode = str(t_mode).strip().lower()
        deb = raw_tbl.get("debounce_seconds")
        dry = raw_tbl.get("dry_run")
        if dry is not None and not isinstance(dry, bool):
            raise ValueError(f"profiles.{pname}.dry_run must be a boolean")
        s_audio = raw_tbl.get("skip_if_playing_audio")
        if s_audio is not None and not isinstance(s_audio, bool):
            raise ValueError(f"profiles.{pname}.skip_if_playing_audio must be a boolean")
        s_busy = raw_tbl.get("skip_if_busy")
        if s_busy is not None and not isinstance(s_busy, bool):
            raise ValueError(f"profiles.{pname}.skip_if_busy must be a boolean")
        b_cpu = raw_tbl.get("busy_cpu_percent")
        if b_cpu is not None and not isinstance(b_cpu, bool) and isinstance(b_cpu, (int, float)):
            b_cpu = float(b_cpu)
        b_io = raw_tbl.get("busy_io_write_kbps")
        if b_io is not None and not isinstance(b_io, bool) and isinstance(b_io, (int, float)):
            b_io = float(b_io)
        s_inh = raw_tbl.get("skip_if_inhibited")
        if s_inh is not None and not isinstance(s_inh, bool):
            raise ValueError(f"profiles.{pname}.skip_if_inhibited must be a boolean")
        s_tray = raw_tbl.get("skip_tray_only_apps")
        if s_tray is not None and not isinstance(s_tray, bool):
            raise ValueError(f"profiles.{pname}.skip_tray_only_apps must be a boolean")
        s_vis = raw_tbl.get("skip_visible_windows")
        if s_vis is not None and not isinstance(s_vis, bool):
            raise ValueError(f"profiles.{pname}.skip_visible_windows must be a boolean")
        k_omon = raw_tbl.get("keep_other_monitor_fullscreen")
        if k_omon is not None and not isinstance(k_omon, bool):
            raise ValueError(f"profiles.{pname}.keep_other_monitor_fullscreen must be a boolean")
        s_fuse = raw_tbl.get("skip_fuse_mounts")
        if s_fuse is not None and not isinstance(s_fuse, bool):
            raise ValueError(f"profiles.{pname}.skip_fuse_mounts must be a boolean")
        ipc_m = raw_tbl.get("ipc_guard_mode")
        if ipc_m is not None:
            if not isinstance(ipc_m, str):
                raise ValueError(f"profiles.{pname}.ipc_guard_mode must be a string")
            ipc_m = ipc_m.strip().lower()
        parsed.append(
            ProfileConfig(
                name=pname,
                trigger_mode=t_mode,
                debounce_seconds=deb,
                dry_run=dry,
                skip_if_playing_audio=s_audio,
                skip_if_busy=s_busy,
                busy_cpu_percent=b_cpu,
                busy_io_write_kbps=b_io,
                skip_if_inhibited=s_inh,
                skip_tray_only_apps=s_tray,
                skip_visible_windows=s_vis,
                keep_other_monitor_fullscreen=k_omon,
                skip_fuse_mounts=s_fuse,
                ipc_guard_mode=ipc_m,
            )
        )
    return tuple(parsed)


def load_config(path: Path | None = None) -> Config:
    """Load and validate TOML configuration, falling back to safe defaults if missing."""
    cfg_path = path or default_config_path()
    if not cfg_path.exists():
        LOGGER.warning("Config file %s not found; using safe defaults (dry_run=true)", cfg_path)
        cfg = Config()
        cfg.validate()
        return cfg

    with cfg_path.open("rb") as fh:
        raw = tomllib.load(fh)

    trigger_mode = str(raw.get("trigger_mode", "fullscreen")).strip().lower()
    debounce_seconds = raw.get("debounce_seconds", 5)

    raw_allowlist = raw.get("allowlist", list(DEFAULT_ALLOWLIST))
    if not isinstance(raw_allowlist, list) or not all(isinstance(x, str) for x in raw_allowlist):
        raise ValueError("allowlist must be a list of strings")
    allowlist = tuple(dict.fromkeys(item.strip().lower() for item in raw_allowlist if item.strip()))

    skip_audio = _parse_bool_key(raw, "skip_if_playing_audio", True)
    skip_busy = _parse_bool_key(raw, "skip_if_busy", True)
    busy_cpu_percent = raw.get("busy_cpu_percent", 15.0)
    busy_io_write_kbps = raw.get("busy_io_write_kbps", 128.0)
    skip_inhibited = _parse_bool_key(raw, "skip_if_inhibited", True)
    skip_tray_only = _parse_bool_key(raw, "skip_tray_only_apps", True)
    skip_visible = _parse_bool_key(raw, "skip_visible_windows", False)
    keep_other_mon_fs = _parse_bool_key(raw, "keep_other_monitor_fullscreen", True)
    skip_fuse_mounts = _parse_bool_key(raw, "skip_fuse_mounts", True)
    raw_ipc_mode = raw.get("ipc_guard_mode", "wake")
    if not isinstance(raw_ipc_mode, str):
        raise ValueError("ipc_guard_mode must be a string")
    ipc_guard_mode = raw_ipc_mode.strip().lower() or "wake"
    dry_run = _parse_bool_key(raw, "dry_run", True)

    raw_app_modes = raw.get("app_modes", {})
    if not isinstance(raw_app_modes, dict):
        raise ValueError("app_modes must be a table of app -> trigger_mode")
    app_modes_dict: dict[str, str] = {}
    for k, v in raw_app_modes.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("app_modes entries must map string -> string")
        nk = k.strip().lower()
        nv = v.strip().lower()
        if nk:
            app_modes_dict[nk] = nv
    app_modes = tuple(sorted(app_modes_dict.items()))

    raw_app_delays = raw.get("app_delays", {})
    if not isinstance(raw_app_delays, dict):
        raise ValueError("app_delays must be a table of app -> integer seconds")
    app_delays_dict: dict[str, int] = {}
    for k, v in raw_app_delays.items():
        if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("app_delays entries must map string -> integer seconds")
        nk = k.strip().lower()
        if nk:
            app_delays_dict[nk] = v
    app_delays = tuple(sorted(app_delays_dict.items()))

    active_profile = str(raw.get("active_profile", "default")).strip().lower() or "default"
    auto_power_profiles = _parse_bool_key(raw, "auto_power_profiles", False)
    ac_profile = str(raw.get("ac_profile", "plugged_in")).strip().lower() or "plugged_in"
    battery_profile = str(raw.get("battery_profile", "battery")).strip().lower() or "battery"
    profiles = _parse_profiles_table(raw.get("profiles"))

    monitor_stats = _parse_bool_key(raw, "monitor_stats", False)
    monitor_prompted = _parse_bool_key(raw, "monitor_prompted", False)
    raw_theme = raw.get("theme", "frost")
    theme_name = raw_theme.strip().lower() if isinstance(raw_theme, str) and raw_theme.strip() else "frost"

    cfg = Config(
        trigger_mode=trigger_mode,
        debounce_seconds=debounce_seconds,
        allowlist=allowlist,
        skip_if_playing_audio=skip_audio,
        skip_if_busy=skip_busy,
        busy_cpu_percent=float(busy_cpu_percent)
        if not isinstance(busy_cpu_percent, bool) and isinstance(busy_cpu_percent, (int, float))
        else busy_cpu_percent,
        busy_io_write_kbps=float(busy_io_write_kbps)
        if not isinstance(busy_io_write_kbps, bool) and isinstance(busy_io_write_kbps, (int, float))
        else busy_io_write_kbps,
        skip_if_inhibited=skip_inhibited,
        skip_tray_only_apps=skip_tray_only,
        skip_visible_windows=skip_visible,
        keep_other_monitor_fullscreen=keep_other_mon_fs,
        skip_fuse_mounts=skip_fuse_mounts,
        ipc_guard_mode=ipc_guard_mode,
        dry_run=dry_run,
        app_modes=app_modes,
        app_delays=app_delays,
        active_profile=active_profile,
        auto_power_profiles=auto_power_profiles,
        ac_profile=ac_profile,
        battery_profile=battery_profile,
        profiles=profiles,
        monitor_stats=monitor_stats,
        monitor_prompted=monitor_prompted,
        theme=theme_name,
    )
    cfg.validate()
    return cfg


class StateStore:
    """Atomic persistence for tracked frozen systemd units (/run/user/$UID/freezerctl.state)."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_state_path()

    def load(self) -> set[str]:
        if not self.path.exists():
            return set()
        try:
            text = self.path.read_text(encoding="utf-8").strip()
            if not text:
                return set()
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("frozen_units"), list):
                return {str(u) for u in data["frozen_units"] if isinstance(u, str) and u.strip()}
        except (OSError, json.JSONDecodeError) as exc:
            LOGGER.warning("Failed to read state file %s: %s", self.path, exc)
        return set()

    def save(self, frozen_units: set[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "frozen_units": sorted(frozen_units),
            "updated_at": int(time.time()),
        }
        fd, tmp_name = tempfile.mkstemp(
            prefix=".freezerctl.",
            suffix=".tmp",
            dir=str(self.path.parent),
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def clear(self) -> None:
        self.save(set())


def parse_cgroup_unit(cgroup_text: str, uid: int | None = None) -> str | None:
    """Parse the user systemd .scope or transient app-@*.service unit from /proc/<pid>/cgroup."""
    target_uid = os.getuid() if uid is None else uid
    marker = f"user@{target_uid}.service/"
    for line in cgroup_text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        cg_path = parts[2].strip()
        idx = cg_path.find(marker)
        if idx == -1:
            continue
        rel = cg_path[idx + len(marker) :].strip("/")
        if not rel:
            continue
        for segment in reversed(rel.split("/")):
            if is_freezable_app_unit_type(segment):
                return segment
    return None


def parse_cpu_stat_usec(text: str) -> int:
    """Parse total CPU usage_usec from a cgroup v2 cpu.stat file."""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "usage_usec":
            try:
                return int(parts[1])
            except ValueError:
                return 0
    return 0


def parse_cgroup_int(text: str) -> int:
    """Parse an integer byte counter from cgroup v2 memory.current / memory.swap.current."""
    val = text.strip()
    if not val or val == "max":
        return 0
    try:
        return max(0, int(val))
    except ValueError:
        return 0


def read_nominal_cpu_hz(cpuinfo_path: Path = Path("/proc/cpuinfo")) -> float:
    """Read average nominal CPU clock speed in Hz from /proc/cpuinfo (fallback 2.5 GHz)."""
    try:
        mhz_values: list[float] = []
        for line in cpuinfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("cpu mhz"):
                parts = line.split(":", 1)
                if len(parts) == 2:
                    try:
                        val = float(parts[1].strip())
                        if val > 100.0:
                            mhz_values.append(val)
                    except ValueError:
                        continue
        if mhz_values:
            return (sum(mhz_values) / len(mhz_values)) * 1_000_000.0
    except OSError:
        pass
    return 2_500_000_000.0


def parse_proc_io_bytes(text: str) -> tuple[int, int]:
    """Parse (read_bytes, write_bytes) from /proc/<pid>/io."""
    read_bytes = 0
    write_bytes = 0
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        try:
            num = int(val.strip())
        except ValueError:
            continue
        if key == "read_bytes":
            read_bytes = num
        elif key == "write_bytes":
            write_bytes = num
    return read_bytes, write_bytes


def is_active_download_path(path: str) -> bool:
    """Return True if an open file path looks like an active in-progress download."""
    lower = path.strip().lower()
    if not lower or lower.endswith(" (deleted)"):
        return False
    return any(lower.endswith(suffix) for suffix in ACTIVE_DOWNLOAD_SUFFIXES)


def _extract_audio_app_ids(props: dict[str, Any]) -> set[str]:
    app_ids: set[str] = set()
    for key in ("flatpak.id", "application.id"):
        raw = props.get(key)
        if isinstance(raw, str) and raw.strip():
            app_ids.add(raw.strip().lower())
    return app_ids


def parse_pw_dump_active_audio_targets(raw_json: str) -> tuple[set[int], set[str]]:
    """Extract active PipeWire audio stream host PIDs and app/Flatpak IDs.

    Prefers kernel-verified ``pipewire.sec.pid`` over container ``application.process.id``,
    coerces string ``client.id`` values, collects ``flatpak.id``/``application.id``, and
    treats ``idle`` input or ``Communication`` streams (e.g. voice calls) as active.
    """
    data = json.loads(raw_json)
    if not isinstance(data, list):
        return set(), set()

    client_sec_pids: dict[int, int] = {}
    client_app_pids: dict[int, int] = {}
    client_app_ids: dict[int, set[str]] = {}
    for obj in data:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Client":
            continue
        client_id = _coerce_pid(obj.get("id"))
        if client_id is None:
            continue
        props = (obj.get("info") or {}).get("props") or {}
        if not isinstance(props, dict):
            continue
        sec_pid = _coerce_pid(props.get("pipewire.sec.pid"))
        app_pid = _coerce_pid(props.get("application.process.id"))
        if sec_pid is not None:
            client_sec_pids[client_id] = sec_pid
        if app_pid is not None:
            client_app_pids[client_id] = app_pid
        c_apps = _extract_audio_app_ids(props)
        if c_apps:
            client_app_ids[client_id] = c_apps

    active_pids: set[int] = set()
    active_app_ids: set[str] = set()
    for obj in data:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        if not isinstance(info, dict):
            continue
        props = info.get("props") or {}
        if not isinstance(props, dict):
            continue
        media_class = str(props.get("media.class", ""))
        is_input = media_class.startswith("Stream/Input/Audio")
        is_output = media_class.startswith("Stream/Output/Audio")
        if not (is_input or is_output):
            continue
        state = str(info.get("state", "")).strip().lower()
        media_role = str(props.get("media.role", "")).strip().lower()
        is_active = state == "running" or (
            state == "idle" and (is_input or media_role == "communication")
        )
        if not is_active:
            continue

        cid = _coerce_pid(props.get("client.id"))
        pid = _coerce_pid(props.get("pipewire.sec.pid"))
        if pid is None and cid is not None:
            pid = client_sec_pids.get(cid)
        if pid is None:
            pid = _coerce_pid(props.get("application.process.id"))
        if pid is None and cid is not None:
            pid = client_app_pids.get(cid)
        if pid is not None:
            active_pids.add(pid)

        active_app_ids.update(_extract_audio_app_ids(props))
        if cid is not None and cid in client_app_ids:
            active_app_ids.update(client_app_ids[cid])

    return active_pids, active_app_ids


def parse_pw_dump_active_audio_pids(raw_json: str) -> set[int]:
    """Extract PIDs with active PipeWire audio input/output streams."""
    pids, _app_ids = parse_pw_dump_active_audio_targets(raw_json)
    return pids


def parse_pactl_active_audio_targets(raw_json: str) -> tuple[set[int], set[str]]:
    """Extract PIDs and app/Flatpak IDs with uncorked PulseAudio/PipeWire-Pulse streams."""
    data = json.loads(raw_json)
    if not isinstance(data, list):
        return set(), set()
    active_pids: set[int] = set()
    active_app_ids: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("corked") is True:
            continue
        props = item.get("properties") or {}
        if not isinstance(props, dict):
            continue
        pid = _coerce_pid(props.get("pipewire.sec.pid")) or _coerce_pid(
            props.get("application.process.id")
        )
        if pid is not None:
            active_pids.add(pid)
        active_app_ids.update(_extract_audio_app_ids(props))
    return active_pids, active_app_ids


def parse_pactl_active_audio_pids(raw_json: str) -> set[int]:
    """Extract PIDs with uncorked PulseAudio/PipeWire-Pulse sink-inputs or source-outputs."""
    pids, _app_ids = parse_pactl_active_audio_targets(raw_json)
    return pids


def extract_blocking_logind_inhibitors(
    raw_inhibitors: list[tuple[str, str, str, str, int, int]],
    target_uid: int | None = None,
) -> list[tuple[int, str, str]]:
    """Filter systemd-logind inhibitors to active user 'block' locks (excluding 'delay' locks)."""
    uid_filter = os.getuid() if target_uid is None else target_uid
    relevant_whats = {"idle", "sleep", "shutdown"}
    results: list[tuple[int, str, str]] = []
    for entry in raw_inhibitors:
        if len(entry) < 6:
            continue
        what, who, why, mode, uid, pid = entry[:6]
        if int(uid) != uid_filter:
            continue
        if str(mode).strip().lower() != "block":
            continue
        what_parts = {p.strip().lower() for p in str(what).split(":") if p.strip()}
        if not (what_parts & relevant_whats):
            continue
        clean_what = sanitize_terminal_text(str(what)) or "block"
        clean_who = sanitize_terminal_text(str(who))
        clean_why = sanitize_terminal_text(str(why)) or "active task"
        results.append((int(pid), clean_who, f"logind block ({clean_what}): {clean_why}"))
    return results


def _inhibitor_app_tokens(raw_app: str) -> set[str]:
    base = os.path.basename(raw_app.strip()) or raw_app.strip()
    tokens = app_identity_tokens("", base)
    return {tok for tok in tokens if tok and tok not in _GENERIC_IDENTITY_SEGMENTS}


def extract_powerdevil_inhibitors(
    raw_inhibitions: list[list[Any] | tuple[Any, ...]],
) -> dict[str, str]:
    """Map normalized app identifiers from KDE PowerDevil/ScreenSaver inhibitions to reasons.

    Supports:
    - Plasma 6.5+ ``ActiveInhibitions`` ``a(ssssu)``: ``(what, who, why, mode, flags)``
    - 3-tuple ``(cookie, app, reason)``
    - Legacy PowerDevil ``ListInhibitions`` ``a(ss)``: ``(app, reason)``
    """
    inhibited: dict[str, str] = {}
    for entry in raw_inhibitions:
        if len(entry) < 2:
            continue
        if (
            len(entry) >= 4
            and isinstance(entry[0], str)
            and isinstance(entry[3], str)
        ):
            mode = str(entry[3]).strip().lower()
            if mode == "delay":
                continue
            raw_app = str(entry[1]).strip()
            raw_reason = str(entry[2]).strip() or "active inhibition"
        elif len(entry) >= 3 and isinstance(entry[0], int) and not isinstance(entry[0], bool):
            raw_app = str(entry[1]).strip()
            raw_reason = str(entry[2]).strip() or "active inhibition"
        else:
            raw_app = str(entry[0]).strip()
            raw_reason = str(entry[1]).strip() or "active inhibition"
        if not raw_app:
            continue
        display_app = sanitize_terminal_text(os.path.basename(raw_app) or raw_app) or "app"
        safe_reason = sanitize_terminal_text(raw_reason) or "active inhibition"
        reason = f"desktop inhibitor ({display_app}: {safe_reason})"
        for tok in _inhibitor_app_tokens(raw_app):
            inhibited[tok] = reason
    return inhibited


@dataclasses.dataclass(frozen=True)
class UnitActivitySnapshot:
    timestamp: float
    cpu_usec: int
    write_bytes: int
    read_bytes: int
    active_download_files: tuple[str, ...] = ()
    io_unreadable_pids: int = 0


@dataclasses.dataclass(frozen=True)
class UnitResourceSample:
    timestamp: float
    cpu_usec: int
    mem_bytes: int
    swap_bytes: int


def evaluate_activity_busy(
    before: UnitActivitySnapshot | None,
    after: UnitActivitySnapshot | None,
    *,
    busy_cpu_percent: float,
    busy_io_write_kbps: float,
) -> str | None:
    """Return a human-readable busy reason if the unit is actively saving/downloading/computing."""
    if after is None:
        return None
    if after.active_download_files:
        return f"active download ({after.active_download_files[0]})"
    if before is None:
        return None

    dt = after.timestamp - before.timestamp
    if dt < 0.25:
        return None

    delta_write = max(0, after.write_bytes - before.write_bytes)
    write_kbps = (delta_write / dt) / 1024.0
    if write_kbps >= busy_io_write_kbps:
        return f"disk write {write_kbps:.1f} KB/s"

    delta_cpu = max(0, after.cpu_usec - before.cpu_usec)
    cpu_pct = (delta_cpu / (dt * 1_000_000.0)) * 100.0
    if cpu_pct >= busy_cpu_percent:
        return f"CPU usage {cpu_pct:.1f}%"

    return None


@dataclasses.dataclass(frozen=True)
class InhibitorSnapshot:
    blocking_pids: dict[int, str] = dataclasses.field(default_factory=dict)
    inhibited_apps: dict[str, str] = dataclasses.field(default_factory=dict)


def _coerce_pid(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        pid = int(value)
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


class SystemdBackend(Protocol):
    def get_unit_by_pid(self, pid: int) -> str | None: ...
    def can_freeze(self, unit_name: str) -> bool: ...
    def get_freezer_state(self, unit_name: str) -> str: ...
    def get_control_group(self, unit_name: str) -> str | None: ...
    def freeze_unit(self, unit_name: str) -> None: ...
    def thaw_unit(self, unit_name: str) -> None: ...
    def list_running_scopes(self) -> list[str]: ...


class AudioInspector(Protocol):
    def get_active_audio_pids(self) -> set[int]: ...


class ActivityInspector(Protocol):
    def snapshot_unit(self, unit_name: str) -> UnitActivitySnapshot | None: ...


class InhibitorInspector(Protocol):
    def get_inhibitors(self) -> InhibitorSnapshot: ...


class PowerInspector(Protocol):
    def get_power_state(self) -> PowerState: ...


class ResourceInspector(Protocol):
    def sample_unit(self, unit_name: str) -> UnitResourceSample | None: ...
    def get_cpu_hz(self) -> float: ...


class TrayInspector(Protocol):
    def get_tray_pids(self) -> set[int]: ...
    def is_available(self) -> bool: ...
    def invalidate(self) -> None: ...


class IpcSocketInspector(Protocol):
    def unit_has_listening_service(self, unit_name: str) -> str | None: ...
    def find_units_with_pending_ipc(self, units: set[str]) -> dict[str, str]: ...


class FuseMountInspector(Protocol):
    def unit_hosts_fuse_mount(self, unit_name: str) -> bool: ...


class TimerScheduler(Protocol):
    def schedule(self, delay_seconds: int, callback: Callable[[], None]) -> Any: ...
    def cancel(self, handle: Any) -> None: ...


class NoOpActivityInspector:
    def snapshot_unit(self, unit_name: str) -> UnitActivitySnapshot | None:
        return None


class NoOpInhibitorInspector:
    def get_inhibitors(self) -> InhibitorSnapshot:
        return InhibitorSnapshot()


class NoOpPowerInspector:
    def get_power_state(self) -> PowerState:
        return PowerState(has_battery=False, on_battery=False, source="desktop")


class NoOpResourceInspector:
    def sample_unit(self, unit_name: str) -> UnitResourceSample | None:
        return None

    def get_cpu_hz(self) -> float:
        return 2_500_000_000.0


class NoOpTrayInspector:
    def get_tray_snapshot(self) -> tuple[set[int], bool]:
        return set(), False

    def get_tray_pids(self) -> set[int]:
        return set()

    def is_available(self) -> bool:
        return False

    def invalidate(self) -> None:
        return None


class NoOpIpcSocketInspector:
    def unit_has_listening_service(self, unit_name: str) -> str | None:
        return None

    def find_units_with_pending_ipc(self, units: set[str]) -> dict[str, str]:
        return {}

    def find_units_with_pending_launch_sockets(self, units: set[str]) -> dict[str, str]:
        return {}


class NoOpFuseMountInspector:
    def unit_hosts_fuse_mount(self, unit_name: str) -> bool:
        return False


@dataclasses.dataclass(frozen=True)
class _UnitFdScan:
    pids: frozenset[int]
    has_fuse: bool
    socket_inodes: frozenset[int]
    active_downloads: tuple[str, ...]
    fd_unreadable_pids: int


def _scan_unit_cgroup_fds(
    backend: SystemdBackend,
    unit_name: str,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_root: Path = Path("/proc"),
    max_fds_per_pid: int | None = None,
) -> _UnitFdScan | None:
    cg_rel = backend.get_control_group(unit_name)
    if not cg_rel:
        return None
    cg_dir = cgroup_root / cg_rel.lstrip("/")
    if not cg_dir.is_dir():
        return None

    pids: set[int] = set()
    try:
        for procs_file in cg_dir.rglob("cgroup.procs"):
            try:
                for line in procs_file.read_text(encoding="utf-8").splitlines():
                    pid = _coerce_pid(line.strip())
                    if pid is not None:
                        pids.add(pid)
            except OSError:
                continue
    except OSError:
        return None

    has_fuse = False
    socket_inodes: set[int] = set()
    downloads: list[str] = []
    fd_unreadable_pids = 0

    for pid in pids:
        fd_dir = proc_root / str(pid) / "fd"
        try:
            with os.scandir(fd_dir) as entries:
                for idx, entry in enumerate(entries):
                    if max_fds_per_pid is not None and idx >= max_fds_per_pid:
                        break
                    try:
                        target = os.readlink(entry.path)
                    except OSError:
                        continue
                    if not has_fuse and (target == "/dev/fuse" or target.startswith("/dev/fuse ")):
                        has_fuse = True
                    elif target.startswith("socket:[") and target.endswith("]"):
                        try:
                            socket_inodes.add(int(target[8:-1]))
                        except ValueError:
                            pass
                    elif not downloads and is_active_download_path(target):
                        downloads.append(sanitize_terminal_text(os.path.basename(target)) or "download")
        except PermissionError:
            fd_unreadable_pids += 1
        except OSError:
            continue

    return _UnitFdScan(
        pids=frozenset(pids),
        has_fuse=has_fuse,
        socket_inodes=frozenset(socket_inodes),
        active_downloads=tuple(downloads),
        fd_unreadable_pids=fd_unreadable_pids,
    )


class LinuxFuseMountInspector:
    """Detects units whose cgroup hosts a live FUSE server (/dev/fuse).

    Freezing a cgroup that contains a FUSE filesystem daemon (e.g. Type-2
    AppImages using squashfuse, sshfs, rclone, veracrypt, gocryptfs) causes
    uninterruptible kernel VFS sleeps (D state) in any process that stats
    or traverses the mountpoint — including plasmashell panels/bars, Solid,
    Dolphin, and Baloo.
    """

    def __init__(
        self,
        backend: SystemdBackend,
        max_fds_per_pid: int | None = None,
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        proc_root: Path = Path("/proc"),
    ) -> None:
        self.backend = backend
        self.max_fds_per_pid = max_fds_per_pid
        self.cgroup_root = cgroup_root
        self.proc_root = proc_root

    def unit_hosts_fuse_mount(self, unit_name: str, *, fd_scan: _UnitFdScan | None = None) -> bool:
        if fd_scan is not None:
            return fd_scan.has_fuse
        cg_rel = self.backend.get_control_group(unit_name)
        if not cg_rel:
            return False
        cg_dir = self.cgroup_root / cg_rel.lstrip("/")
        if not cg_dir.is_dir():
            return False

        pids: set[int] = set()
        try:
            for procs_file in cg_dir.rglob("cgroup.procs"):
                try:
                    for line in procs_file.read_text(encoding="utf-8").splitlines():
                        pid = _coerce_pid(line.strip())
                        if pid is not None:
                            pids.add(pid)
                except OSError:
                    continue
        except OSError:
            return False

        for pid in pids:
            fd_dir = self.proc_root / str(pid) / "fd"
            try:
                with os.scandir(fd_dir) as entries:
                    for idx, entry in enumerate(entries):
                        if self.max_fds_per_pid is not None and idx >= self.max_fds_per_pid:
                            break
                        try:
                            target = os.readlink(entry.path)
                        except OSError:
                            continue
                        if target == "/dev/fuse" or target.startswith("/dev/fuse "):
                            return True
            except OSError:
                continue
        return False


_IGNORED_UNIX_SOCKET_TOKENS: tuple[str, ...] = (
    "wayland-",
    "pipewire-",
    "/pulse/",
    ".x11-unix",
    "at-spi",
    "/dbus/",
    "/bus",
    "singletonsocket",
    "singletonlock",
    "singletoncookie",
    "dconf",
    "gvfs",
    ".ice-unix",
    ".font-unix",
    "systemd/journal",
    "systemd/notify",
    "ibus",
    "fcitx",
)

_IGNORED_UDP_PORTS: frozenset[int] = frozenset(
    {53, 67, 68, 123, 137, 138, 1900, 5353, 5355}
)


_LAUNCH_SINGLETON_SOCKET_TOKENS: tuple[str, ...] = (
    "singletonsocket",
    "singleton-socket",
)


def is_launch_singleton_socket_path(name: str) -> bool:
    """Return True for single-instance app handoff sockets (e.g. Chromium/Electron SingletonSocket)."""
    cleaned = name.lstrip("\x00@").strip().lower()
    if not cleaned:
        return False
    return any(tok in cleaned for tok in _LAUNCH_SINGLETON_SOCKET_TOKENS)


def is_ignored_unix_socket_path(name: str) -> bool:
    """Return True for unnamed client sockets and desktop plumbing/singleton sockets."""
    cleaned = name.lstrip("\x00@").strip().lower()
    if not cleaned:
        return True
    return any(tok in cleaned for tok in _IGNORED_UNIX_SOCKET_TOKENS)


import atexit

_NETLINK_SOCK_LOCAL = threading.local()
_NETLINK_OPEN_SOCKS: set[socket.socket] = set()
_NETLINK_OPEN_LOCK = threading.Lock()


def _close_cached_netlink_sockets() -> None:
    with _NETLINK_OPEN_LOCK:
        socks = list(_NETLINK_OPEN_SOCKS)
        _NETLINK_OPEN_SOCKS.clear()
    for s in socks:
        try:
            s.close()
        except OSError:
            pass


atexit.register(_close_cached_netlink_sockets)


def query_unix_sockets_netlink() -> dict[int, tuple[int, int, str]]:
    """Query AF_UNIX socket states, Recv-Q lengths, and bound paths via NETLINK_SOCK_DIAG.

    Returns {inode: (state, rqueue, path)}. state=10 is TCP_LISTEN, state=1 is TCP_ESTABLISHED.
    """
    NETLINK_SOCK_DIAG = 4
    SOCK_DIAG_BY_FAMILY = 20
    NLM_F_REQUEST = 0x01
    NLM_F_DUMP = 0x300
    NLMSG_DONE = 3
    NLMSG_ERROR = 2
    UDIAG_SHOW_NAME = 0x01
    UDIAG_SHOW_RQLEN = 0x10

    results: dict[int, tuple[int, int, str]] = {}
    sock: socket.socket | None = getattr(_NETLINK_SOCK_LOCAL, "sock", None)
    netlink_failed = False
    completed = False
    try:
        if sock is None:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_SOCK_DIAG)
            sock.settimeout(0.5)
            _NETLINK_SOCK_LOCAL.sock = sock
            with _NETLINK_OPEN_LOCK:
                _NETLINK_OPEN_SOCKS.add(sock)
        req = struct.pack(
            "=BBHIII2I",
            socket.AF_UNIX,
            0,
            0,
            0xFFFFFFFF,
            0,
            UDIAG_SHOW_NAME | UDIAG_SHOW_RQLEN,
            0,
            0,
        )
        nlhdr = struct.pack(
            "=IHHII",
            16 + len(req),
            SOCK_DIAG_BY_FAMILY,
            NLM_F_REQUEST | NLM_F_DUMP,
            1,
            0,
        )
        sock.send(nlhdr + req)
        while True:
            data = sock.recv(65536)
            if not data:
                break
            pos = 0
            done = False
            while pos + 16 <= len(data):
                nlen, ntype, _nflags, _nseq, _npid = struct.unpack_from("=IHHII", data, pos)
                if nlen < 16 or pos + nlen > len(data):
                    break
                if ntype == NLMSG_DONE:
                    completed = True
                    done = True
                    break
                if ntype == NLMSG_ERROR:
                    netlink_failed = True
                    done = True
                    break
                if ntype == SOCK_DIAG_BY_FAMILY and pos + 32 <= pos + nlen:
                    _fam, _stype, state, _pad, ino, _c0, _c1 = struct.unpack_from(
                        "=BBBBIII", data, pos + 16
                    )
                    attr_pos = pos + 32
                    attr_end = pos + nlen
                    rqueue = 0
                    name = ""
                    while attr_pos + 4 <= attr_end:
                        alen, atype = struct.unpack_from("=HH", data, attr_pos)
                        if alen < 4 or attr_pos + alen > attr_end:
                            break
                        val = data[attr_pos + 4 : attr_pos + alen]
                        if atype == 0:  # UNIX_DIAG_NAME
                            name = val.rstrip(b"\x00").decode("utf-8", errors="replace")
                        elif atype == 4 and len(val) >= 8:  # UNIX_DIAG_RQLEN
                            rqueue, _wqueue = struct.unpack_from("=II", val, 0)
                        attr_pos += (alen + 3) & ~3
                    results[int(ino)] = (int(state), int(rqueue), name)
                pos += (nlen + 3) & ~3
            if done:
                break
    except OSError as exc:
        netlink_failed = True
        LOGGER.debug("NETLINK_SOCK_DIAG AF_UNIX query failed: %s", exc)
    finally:
        if (netlink_failed or not completed) and sock is not None:
            _NETLINK_SOCK_LOCAL.sock = None
            with _NETLINK_OPEN_LOCK:
                _NETLINK_OPEN_SOCKS.discard(sock)
            try:
                sock.close()
            except OSError:
                pass
    if netlink_failed and not results:
        return read_proc_net_unix()
    return results


def read_proc_net_unix(path: Path = Path("/proc/net/unix")) -> dict[int, tuple[int, int, str]]:
    """Fallback parser for /proc/net/unix -> {inode: (state, rqueue, path)}.

    Maps listening SOCK_STREAM/SOCK_SEQPACKET (SO_ACCEPTCON flag 0x00010000) to state 10,
    bound SOCK_DGRAM (type 0x0002 with non-empty path) to state 7, and connected sockets to state 1.
    Recv-Q is unavailable in /proc/net/unix so rqueue is reported as 0.
    """
    results: dict[int, tuple[int, int, str]] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return results
    for line in text.splitlines()[1:]:
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        try:
            flags = int(parts[3], 16)
            sock_type = int(parts[4], 16)
            st = int(parts[5], 16)
            inode = int(parts[6])
        except ValueError:
            continue
        if inode <= 0:
            continue
        sock_path = parts[7].strip() if len(parts) >= 8 else ""
        if sock_type in (0x0001, 0x0005) and (flags & 0x00010000):
            state = 10
        elif sock_type == 0x0002 and sock_path:
            state = 7
        elif st == 0x03:
            state = 1
        else:
            state = 0
        results[inode] = (state, 0, sock_path)
    return results


def read_proc_net_sockets() -> tuple[dict[int, tuple[int, int, int]], dict[int, tuple[int, int, int]]]:
    """Parse /proc/net/{tcp,tcp6,udp,udp6} into {inode: (state_int, local_port, rx_queue)}."""
    tcp_map: dict[int, tuple[int, int, int]] = {}
    udp_map: dict[int, tuple[int, int, int]] = {}

    for path_str, target in (
        ("/proc/net/tcp", tcp_map),
        ("/proc/net/tcp6", tcp_map),
        ("/proc/net/udp", udp_map),
        ("/proc/net/udp6", udp_map),
    ):
        try:
            text = Path(path_str).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 10:
                continue
            try:
                local_addr = parts[1]
                local_port = int(local_addr.rsplit(":", 1)[1], 16)
                state_int = int(parts[3], 16)
                _tx_hex, rx_hex = parts[4].split(":", 1)
                rx_queue = int(rx_hex, 16)
                inode = int(parts[9])
            except (ValueError, IndexError):
                continue
            if inode > 0:
                target[inode] = (state_int, local_port, rx_queue)

    return tcp_map, udp_map


class LinuxTrayInspector:
    """Resolves active KDE Plasma system tray items via org.kde.StatusNotifierWatcher."""

    def __init__(
        self,
        session_bus: Any | None = None,
        cache_ttl: float = 2.5,
        *,
        non_blocking: bool = False,
    ) -> None:
        self._bus = session_bus
        self._cache_ttl = max(0.2, float(cache_ttl))
        self._non_blocking = bool(non_blocking)
        self._lock = threading.Lock()
        self._refreshing: bool = False
        self._Gio: Any | None = None
        self._GLib: Any | None = None
        self._cached_pids: set[int] = set()
        self._cache_ts: float = 0.0
        self._available: bool = False
        self._generation: int = 0
        try:
            import gi

            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, GLib

            self._Gio = Gio
            self._GLib = GLib
            if self._bus is None:
                self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception:
            self._bus = None

    def is_cache_fresh(self) -> bool:
        if not bool(getattr(self, "_non_blocking", False)):
            return True
        now = time.monotonic()
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                return self._cache_ts > 0.0 and (now - self._cache_ts) < self._cache_ttl
        return self._cache_ts > 0.0 and (now - self._cache_ts) < self._cache_ttl

    def trigger_refresh(self) -> None:
        if not bool(getattr(self, "_non_blocking", False)):
            return
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._lock = lock
        with lock:
            if not getattr(self, "_refreshing", False):
                self._refreshing = True
                threading.Thread(
                    target=self._bg_refresh,
                    name="freezer-tray-refresh",
                    daemon=True,
                ).start()

    def invalidate(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is not None:
            with lock:
                self._generation = getattr(self, "_generation", 0) + 1
                self._cache_ts = 0.0
        else:
            self._generation = getattr(self, "_generation", 0) + 1
            self._cache_ts = 0.0
        if bool(getattr(self, "_non_blocking", False)):
            self.trigger_refresh()

    def _query_tray_sync(self) -> tuple[set[int], bool]:
        if self._bus is None or self._Gio is None or self._GLib is None:
            return set(), False

        pids: set[int] = set()
        available = False
        try:
            res = self._bus.call_sync(
                STATUS_NOTIFIER_WATCHER_NAME,
                STATUS_NOTIFIER_WATCHER_PATH,
                DBUS_PROPERTIES_IFACE,
                "Get",
                self._GLib.Variant(
                    "(ss)", (STATUS_NOTIFIER_WATCHER_IFACE, "RegisteredStatusNotifierItems")
                ),
                None,
                self._Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            items = res.unpack()[0]
            available = True
            seen_services: set[str] = set()
            for raw_item in items:
                item_str = str(raw_item).strip()
                if not item_str:
                    continue
                svc = item_str.split("/", 1)[0].strip()
                if not svc or svc in seen_services:
                    continue
                seen_services.add(svc)
                try:
                    pid_res = self._bus.call_sync(
                        "org.freedesktop.DBus",
                        "/org/freedesktop/DBus",
                        "org.freedesktop.DBus",
                        "GetConnectionUnixProcessID",
                        self._GLib.Variant("(s)", (svc,)),
                        None,
                        self._Gio.DBusCallFlags.NONE,
                        1000,
                        None,
                    )
                    pid = int(pid_res.unpack()[0])
                    if pid > 0:
                        pids.add(pid)
                except Exception:
                    continue
        except Exception as exc:
            LOGGER.debug("StatusNotifierWatcher query failed: %s", exc)
            return set(), False
        return pids, available

    def _bg_refresh(self) -> None:
        try:
            pids: set[int] = set()
            avail = False
            for _ in range(3):
                with self._lock:
                    gen_before = getattr(self, "_generation", 0)
                pids, avail = self._query_tray_sync()
                end_ts = time.monotonic()
                with self._lock:
                    if getattr(self, "_generation", 0) == gen_before:
                        self._cached_pids = pids
                        self._available = avail
                        self._cache_ts = end_ts
                        break
            else:
                with self._lock:
                    self._cached_pids = pids
                    self._available = avail
                    self._cache_ts = 0.0
        except Exception as exc:
            LOGGER.debug("Background tray refresh failed: %s", exc)
        finally:
            with self._lock:
                self._refreshing = False

    def get_tray_snapshot(self) -> tuple[set[int], bool]:
        """Atomically return (tray_pids, watcher_available) from a single cache view."""
        now = time.monotonic()
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._lock = lock
        non_blocking = bool(getattr(self, "_non_blocking", False))

        with lock:
            if self._cache_ts > 0.0 and (now - self._cache_ts) < self._cache_ttl:
                return set(self._cached_pids), self._available
            if non_blocking:
                snap = (set(self._cached_pids), self._available)
                if not getattr(self, "_refreshing", False):
                    self._refreshing = True
                    threading.Thread(
                        target=self._bg_refresh,
                        name="freezer-tray-refresh",
                        daemon=True,
                    ).start()
                return snap

        pids, avail = self._query_tray_sync()
        end_ts = time.monotonic()
        with lock:
            self._cached_pids = pids
            self._available = avail
            self._cache_ts = end_ts
            return set(self._cached_pids), self._available

    def is_available(self) -> bool:
        if self._cache_ts == 0.0 or (time.monotonic() - self._cache_ts) >= self._cache_ttl:
            self.get_tray_pids()
        return self._available

    def get_tray_pids(self) -> set[int]:
        pids, _ = self.get_tray_snapshot()
        return pids


class LinuxIpcSocketInspector:
    """Inspects unit-owned local Unix and TCP/UDP server sockets for IPC/LAN traffic."""

    def __init__(
        self,
        backend: SystemdBackend,
        max_fds_per_pid: int | None = None,
        inode_cache_ttl: float = 5.0,
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        proc_root: Path = Path("/proc"),
    ) -> None:
        self.backend = backend
        self.max_fds_per_pid = max_fds_per_pid
        self.cgroup_root = cgroup_root
        self.proc_root = proc_root
        self._inode_cache: dict[str, tuple[float, set[int]]] = {}
        self._unit_has_inet: dict[str, bool] = {}
        self._inode_cache_ttl: float = max(0.0, float(inode_cache_ttl))

    def invalidate_unit(self, unit_name: str) -> None:
        self._inode_cache.pop(unit_name, None)
        self._unit_has_inet.pop(unit_name, None)

    def _collect_unit_pids(self, unit_name: str) -> set[int]:
        cg_rel = self.backend.get_control_group(unit_name)
        if not cg_rel:
            return set()
        cg_dir = self.cgroup_root / cg_rel.lstrip("/")
        if not cg_dir.is_dir():
            return set()
        pids: set[int] = set()
        try:
            for procs_file in cg_dir.rglob("cgroup.procs"):
                try:
                    for line in procs_file.read_text(encoding="utf-8").splitlines():
                        pid = _coerce_pid(line.strip())
                        if pid is not None:
                            pids.add(pid)
                except OSError:
                    continue
        except OSError:
            pass
        return pids

    def _collect_unit_socket_inodes(self, unit_name: str, *, frozen: bool = False) -> set[int]:
        now = time.monotonic()
        if frozen or self._inode_cache_ttl > 0.0:
            cached = self._inode_cache.get(unit_name)
            if cached is not None and (frozen or (now - cached[0]) < self._inode_cache_ttl):
                return cached[1]
        pids = self._collect_unit_pids(unit_name)
        inodes: set[int] = set()
        for pid in pids:
            fd_dir = self.proc_root / str(pid) / "fd"
            try:
                with os.scandir(fd_dir) as entries:
                    count = 0
                    for entry in entries:
                        count += 1
                        if self.max_fds_per_pid is not None and count > self.max_fds_per_pid:
                            break
                        try:
                            target = os.readlink(entry.path)
                        except OSError:
                            continue
                        if target.startswith("socket:[") and target.endswith("]"):
                            try:
                                inodes.add(int(target[8:-1]))
                            except ValueError:
                                continue
            except OSError:
                continue
        if (frozen and pids) or (self._inode_cache_ttl > 0.0 and inodes):
            self._inode_cache[unit_name] = (now, inodes)
        return inodes

    def unit_has_listening_service(
        self, unit_name: str, *, fd_scan: _UnitFdScan | None = None
    ) -> str | None:
        inodes = set(fd_scan.socket_inodes) if fd_scan is not None else self._collect_unit_socket_inodes(unit_name)
        if not inodes:
            return None

        tcp_map, _udp_map = read_proc_net_sockets()
        for ino in inodes:
            tcp_info = tcp_map.get(ino)
            if tcp_info is not None:
                state_int, local_port, _rxq = tcp_info
                if state_int == 0x0A and local_port > 0:  # TCP_LISTEN
                    return f"listening TCP :{local_port}"

        unix_map = query_unix_sockets_netlink()
        for ino in inodes:
            u_info = unix_map.get(ino)
            if u_info is not None:
                state_int, _rq, name = u_info
                if state_int in (10, 7) and not is_ignored_unix_socket_path(name):
                    short = sanitize_terminal_text(os.path.basename(name.lstrip("\x00@")) or name.lstrip("\x00@")) or "unix"
                    return f"listening IPC ({short})"

        return None

    @staticmethod
    def _match_pending_ipc(
        unit_inodes: dict[str, set[int]],
        unix_map: dict[int, tuple[int, int, str]],
        tcp_map: dict[int, tuple[int, int, int]],
        udp_map: dict[int, tuple[int, int, int]],
    ) -> dict[str, str]:
        wakes: dict[str, str] = {}
        for unit_name, inodes in unit_inodes.items():
            listening_tcp_ports: set[int] = set()
            listening_unix_paths: set[str] = set()
            for ino in inodes:
                tcp_info = tcp_map.get(ino)
                if tcp_info is not None and tcp_info[0] == 0x0A and tcp_info[1] > 0:
                    listening_tcp_ports.add(tcp_info[1])
                u_info = unix_map.get(ino)
                if (
                    u_info is not None
                    and u_info[0] in (10, 7)
                    and u_info[2]
                    and not is_ignored_unix_socket_path(u_info[2])
                ):
                    listening_unix_paths.add(u_info[2])

            reason: str | None = None
            for ino in inodes:
                tcp_info = tcp_map.get(ino)
                if tcp_info is not None:
                    state_int, local_port, rx_queue = tcp_info
                    if rx_queue > 0:
                        if state_int == 0x0A:
                            reason = f"incoming TCP :{local_port}"
                            break
                        if state_int == 0x01 and local_port in listening_tcp_ports:
                            reason = f"TCP service traffic :{local_port}"
                            break

                u_info = unix_map.get(ino)
                if u_info is not None:
                    u_state, rqueue, name = u_info
                    if (
                        rqueue > 0
                        and not is_ignored_unix_socket_path(name)
                        and (u_state in (10, 7) or (u_state == 1 and name in listening_unix_paths))
                    ):
                        short = sanitize_terminal_text(os.path.basename(name.lstrip("\x00@"))) or "unix"
                        reason = f"local IPC ({short})"
                        break

                udp_info = udp_map.get(ino)
                if udp_info is not None:
                    _udp_state, local_port, rx_queue = udp_info
                    if (
                        rx_queue > 0
                        and local_port > 0
                        and local_port not in _IGNORED_UDP_PORTS
                        and (local_port in listening_tcp_ports or local_port < 32768)
                    ):
                        reason = f"incoming UDP :{local_port}"
                        break

            if reason is not None:
                wakes[unit_name] = reason

        return wakes

    def find_units_with_pending_ipc(self, units: set[str]) -> dict[str, str]:
        if not units:
            return {}
        unit_inodes: dict[str, set[int]] = {}
        for unit_name in units:
            inodes = self._collect_unit_socket_inodes(unit_name)
            if inodes:
                unit_inodes[unit_name] = inodes
        if not unit_inodes:
            return {}

        unix_map = query_unix_sockets_netlink()
        tcp_map, udp_map = read_proc_net_sockets()
        return self._match_pending_ipc(unit_inodes, unix_map, tcp_map, udp_map)

    def find_units_with_pending_launch_sockets(self, units: set[str]) -> dict[str, str]:
        """Detect incoming single-instance launch handoffs (e.g. Chromium/Electron SingletonSocket)."""
        if not units:
            return {}
        unit_inodes: dict[str, set[int]] = {}
        for unit_name in units:
            inodes = self._collect_unit_socket_inodes(unit_name)
            if inodes:
                unit_inodes[unit_name] = inodes
        if not unit_inodes:
            return {}

        unix_map = query_unix_sockets_netlink()
        wakes: dict[str, str] = {}
        for unit_name, inodes in unit_inodes.items():
            for ino in inodes:
                u_info = unix_map.get(ino)
                if u_info is None:
                    continue
                _u_state, rqueue, name = u_info
                if rqueue > 0 and is_launch_singleton_socket_path(name):
                    short = sanitize_terminal_text(os.path.basename(name.lstrip("\x00@"))) or "SingletonSocket"
                    wakes[unit_name] = f"launch_socket:{short}"
                    break
        return wakes

    def poll_units(
        self, units: set[str], *, check_ipc: bool
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Single-pass launch-socket + optional IPC poll sharing inode and netlink snapshots."""
        for stale in list(self._inode_cache):
            if stale not in units:
                self._inode_cache.pop(stale, None)
                self._unit_has_inet.pop(stale, None)
        for stale in list(self._unit_has_inet):
            if stale not in units:
                self._unit_has_inet.pop(stale, None)
        if not units:
            return {}, {}
        unit_inodes: dict[str, set[int]] = {}
        for unit_name in units:
            inodes = self._collect_unit_socket_inodes(unit_name, frozen=True)
            if inodes:
                unit_inodes[unit_name] = inodes
        if not unit_inodes:
            return {}, {}
        unix_map = query_unix_sockets_netlink()
        launch_wakes: dict[str, str] = {}
        for unit_name, inodes in unit_inodes.items():
            for ino in inodes:
                u_info = unix_map.get(ino)
                if u_info is not None and u_info[1] > 0 and is_launch_singleton_socket_path(u_info[2]):
                    short = sanitize_terminal_text(os.path.basename(u_info[2].lstrip("\x00@"))) or "SingletonSocket"
                    launch_wakes[unit_name] = f"launch_socket:{short}"
                    break
        if not check_ipc:
            return launch_wakes, {}
        remaining = {u: inos for u, inos in unit_inodes.items() if u not in launch_wakes}
        if not remaining:
            return launch_wakes, {}
        need_proc_net = any(self._unit_has_inet.get(u, True) for u in remaining)
        if need_proc_net:
            tcp_map, udp_map = read_proc_net_sockets()
            for u, inos in remaining.items():
                if u not in self._unit_has_inet:
                    self._unit_has_inet[u] = any(ino in tcp_map or ino in udp_map for ino in inos)
        else:
            tcp_map, udp_map = {}, {}
        ipc_wakes = self._match_pending_ipc(remaining, unix_map, tcp_map, udp_map)
        return launch_wakes, ipc_wakes


class LinuxPowerInspector:
    """Detects laptop AC vs Battery state via UPower D-Bus with /sys/class/power_supply fallback."""

    def __init__(
        self,
        system_bus: Any | None = None,
        power_supply_dir: Path = Path("/sys/class/power_supply"),
    ) -> None:
        self._system_bus = system_bus
        self._power_supply_dir = power_supply_dir
        self._Gio: Any | None = None
        self._GLib: Any | None = None
        if self._system_bus is None:
            try:
                import gi

                gi.require_version("Gio", "2.0")
                from gi.repository import Gio, GLib

                self._Gio = Gio
                self._GLib = GLib
                self._system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            except Exception:
                self._system_bus = None
        else:
            try:
                import gi

                gi.require_version("Gio", "2.0")
                from gi.repository import Gio, GLib

                self._Gio = Gio
                self._GLib = GLib
            except Exception:
                pass

    def _sysfs_power_state(self) -> PowerState:
        has_battery = False
        ac_online: bool | None = None
        bat_discharging = False
        try:
            if self._power_supply_dir.is_dir():
                for entry in self._power_supply_dir.iterdir():
                    try:
                        ptype = (entry / "type").read_text(encoding="utf-8").strip().lower()
                    except OSError:
                        continue
                    if ptype == "battery":
                        try:
                            scope = (entry / "scope").read_text(encoding="utf-8").strip().lower()
                            if scope == "device":
                                continue
                        except OSError:
                            pass
                        has_battery = True
                        try:
                            status = (entry / "status").read_text(encoding="utf-8").strip().lower()
                            if status == "discharging":
                                bat_discharging = True
                        except OSError:
                            pass
                    elif ptype == "mains":
                        try:
                            online = (entry / "online").read_text(encoding="utf-8").strip()
                            if online == "1":
                                ac_online = True
                            elif online == "0" and ac_online is None:
                                ac_online = False
                        except OSError:
                            pass
        except OSError:
            pass

        if not has_battery:
            return PowerState(has_battery=False, on_battery=False, source="desktop")
        on_bat = bat_discharging if ac_online is None else (not ac_online)
        return PowerState(
            has_battery=True,
            on_battery=on_bat,
            source="battery" if on_bat else "ac",
        )

    def get_power_state(self) -> PowerState:
        sysfs = self._sysfs_power_state()
        if self._system_bus is not None and self._Gio is not None and self._GLib is not None:
            try:
                res = self._system_bus.call_sync(
                    UPOWER_DBUS_NAME,
                    UPOWER_DBUS_PATH,
                    DBUS_PROPERTIES_IFACE,
                    "Get",
                    self._GLib.Variant("(ss)", (UPOWER_DBUS_IFACE, "OnBattery")),
                    None,
                    self._Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                on_bat = bool(res.unpack()[0])
                has_bat = sysfs.has_battery or on_bat
                if not has_bat:
                    return PowerState(has_battery=False, on_battery=False, source="desktop")
                return PowerState(
                    has_battery=True,
                    on_battery=on_bat,
                    source="battery" if on_bat else "ac",
                )
            except Exception as exc:
                LOGGER.debug("UPower OnBattery query failed: %s", exc)
        return sysfs


class PipeWireAudioInspector:
    """Detects PIDs and app IDs with active audio playback/capture via pw-dump (pactl fallback)."""

    def __init__(
        self,
        timeout_seconds: float = 2.0,
        cache_ttl: float = 2.0,
        non_blocking: bool = False,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._non_blocking = bool(non_blocking)
        self._lock = threading.Lock()
        self._refreshing: bool = False
        self._cache_ts: float = 0.0
        self._cached_pids: set[int] = set()
        self._cached_app_ids: set[str] = set()

    def _query_audio_sync(self) -> tuple[set[int], set[str]]:
        try:
            proc = subprocess.run(
                ["pw-dump"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=True,
            )
            return parse_pw_dump_active_audio_targets(proc.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            LOGGER.warning("pw-dump failed (%s); falling back to pactl", exc)

        pids: set[int] = set()
        app_ids: set[str] = set()
        for subcmd in ("sink-inputs", "source-outputs"):
            try:
                proc = subprocess.run(
                    ["pactl", "-f", "json", "list", subcmd],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout_seconds,
                    check=True,
                )
                p_pids, p_apps = parse_pactl_active_audio_targets(proc.stdout)
                pids.update(p_pids)
                app_ids.update(p_apps)
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
                LOGGER.warning("pactl list %s failed: %s", subcmd, exc)
        return pids, app_ids

    def _bg_refresh(self) -> None:
        try:
            pids, app_ids = self._query_audio_sync()
            end_ts = time.monotonic()
            with self._lock:
                self._cached_pids = set(pids)
                self._cached_app_ids = set(app_ids)
                self._cache_ts = end_ts
        except Exception as exc:
            LOGGER.warning("Background audio refresh failed: %s", exc)
            end_ts = time.monotonic()
            with self._lock:
                self._cache_ts = end_ts
        finally:
            with self._lock:
                self._refreshing = False

    def is_cache_fresh(self) -> bool:
        if not self._non_blocking:
            return True
        now = time.monotonic()
        with self._lock:
            return (
                self._cache_ttl > 0.0
                and self._cache_ts > 0.0
                and (now - self._cache_ts) < self._cache_ttl
            )

    def trigger_refresh(self) -> None:
        if not self._non_blocking:
            return
        with self._lock:
            if not self._refreshing:
                self._refreshing = True
                threading.Thread(
                    target=self._bg_refresh,
                    name="freezer-audio-refresh",
                    daemon=True,
                ).start()

    def get_active_audio_targets(self) -> tuple[set[int], set[str]]:
        now = time.monotonic()
        with self._lock:
            if (
                self._cache_ttl > 0.0
                and self._cache_ts > 0.0
                and (now - self._cache_ts) < self._cache_ttl
            ):
                return set(self._cached_pids), set(self._cached_app_ids)
            if self._non_blocking:
                snap = (set(self._cached_pids), set(self._cached_app_ids))
                if not self._refreshing:
                    self._refreshing = True
                    threading.Thread(
                        target=self._bg_refresh,
                        name="freezer-audio-refresh",
                        daemon=True,
                    ).start()
                return snap

        pids, app_ids = self._query_audio_sync()
        end_ts = time.monotonic()
        with self._lock:
            self._cached_pids = set(pids)
            self._cached_app_ids = set(app_ids)
            self._cache_ts = end_ts
            return set(self._cached_pids), set(self._cached_app_ids)

    def get_active_audio_pids(self) -> set[int]:
        pids, _app_ids = self.get_active_audio_targets()
        return pids


class LinuxActivityInspector:
    """Read-only cgroup v2 CPU, /proc/<pid>/io, and open download file inspector."""

    def __init__(
        self,
        backend: SystemdBackend,
        max_fds_per_pid: int | None = None,
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        proc_root: Path = Path("/proc"),
    ) -> None:
        self.backend = backend
        self.max_fds_per_pid = max_fds_per_pid
        self.cgroup_root = cgroup_root
        self.proc_root = proc_root
        self._logged_eacces_units: set[str] = set()

    def snapshot_unit(
        self,
        unit_name: str,
        *,
        check_downloads: bool = True,
        fd_scan: _UnitFdScan | None = None,
    ) -> UnitActivitySnapshot | None:
        cg_rel = self.backend.get_control_group(unit_name)
        if not cg_rel:
            return None
        cg_dir = self.cgroup_root / cg_rel.lstrip("/")
        if not cg_dir.is_dir():
            return None

        cpu_usec = 0
        sample_ts = time.monotonic()
        try:
            cpu_usec = parse_cpu_stat_usec((cg_dir / "cpu.stat").read_text(encoding="utf-8"))
            sample_ts = time.monotonic()
        except OSError:
            pass

        if fd_scan is not None:
            pids: set[int] = set(fd_scan.pids)
        else:
            pids = set()
            try:
                for procs_file in cg_dir.rglob("cgroup.procs"):
                    try:
                        for line in procs_file.read_text(encoding="utf-8").splitlines():
                            pid = _coerce_pid(line.strip())
                            if pid is not None:
                                pids.add(pid)
                    except OSError:
                        continue
            except OSError:
                pass

        total_read = 0
        total_write = 0
        io_unreadable_pids = 0
        fd_unreadable_pids = fd_scan.fd_unreadable_pids if fd_scan is not None else 0
        downloads: list[str] = list(fd_scan.active_downloads) if (fd_scan is not None and check_downloads) else []

        for pid in pids:
            try:
                r_bytes, w_bytes = parse_proc_io_bytes(
                    (self.proc_root / str(pid) / "io").read_text(encoding="utf-8")
                )
                total_read += r_bytes
                total_write += w_bytes
            except PermissionError:
                io_unreadable_pids += 1
            except OSError:
                pass

            if check_downloads and fd_scan is None and not downloads:
                fd_dir = self.proc_root / str(pid) / "fd"
                try:
                    with os.scandir(fd_dir) as entries:
                        for idx, entry in enumerate(entries):
                            if self.max_fds_per_pid is not None and idx >= self.max_fds_per_pid:
                                break
                            try:
                                target = os.readlink(entry.path)
                            except OSError:
                                continue
                            if is_active_download_path(target):
                                downloads.append(sanitize_terminal_text(os.path.basename(target)) or "download")
                                break
                except PermissionError:
                    fd_unreadable_pids += 1
                except OSError:
                    pass

        if (io_unreadable_pids > 0 or fd_unreadable_pids > 0) and unit_name not in self._logged_eacces_units:
            self._logged_eacces_units.add(unit_name)
            LOGGER.debug(
                "Activity inspector encountered EACCES/unreadable proc entries for %s (io_unreadable=%d, fd_unreadable=%d)",
                unit_name,
                io_unreadable_pids,
                fd_unreadable_pids,
            )

        return UnitActivitySnapshot(
            timestamp=sample_ts,
            cpu_usec=cpu_usec,
            write_bytes=total_write,
            read_bytes=total_read,
            active_download_files=tuple(downloads),
            io_unreadable_pids=io_unreadable_pids,
        )


class LinuxResourceInspector:
    """Lightweight read-only cgroup v2 CPU/RAM/Swap sampler for live resource monitoring."""

    def __init__(self, backend: SystemdBackend) -> None:
        self.backend = backend
        self._cpu_hz = read_nominal_cpu_hz()

    def get_cpu_hz(self) -> float:
        return self._cpu_hz

    def sample_unit(self, unit_name: str) -> UnitResourceSample | None:
        cg_rel = self.backend.get_control_group(unit_name)
        if not cg_rel:
            return None
        cg_dir = Path("/sys/fs/cgroup") / cg_rel.lstrip("/")
        if not cg_dir.is_dir():
            return None

        cpu_usec = 0
        mem_bytes = 0
        swap_bytes = 0
        try:
            cpu_usec = parse_cpu_stat_usec((cg_dir / "cpu.stat").read_text(encoding="utf-8"))
        except OSError:
            pass
        try:
            mem_bytes = parse_cgroup_int((cg_dir / "memory.current").read_text(encoding="utf-8"))
        except OSError:
            pass
        try:
            swap_bytes = parse_cgroup_int(
                (cg_dir / "memory.swap.current").read_text(encoding="utf-8")
            )
        except OSError:
            pass

        return UnitResourceSample(
            timestamp=time.monotonic(),
            cpu_usec=cpu_usec,
            mem_bytes=mem_bytes,
            swap_bytes=swap_bytes,
        )


@dataclasses.dataclass
class _UnitTelemetry:
    unit: str
    resource_class: str = ""
    last_sample: UnitResourceSample | None = None
    cpu_percent: float = 0.0
    mem_bytes: int = 0
    swap_bytes: int = 0
    baseline_cpu_percent: float = 1.5  # conservative default background rate until measured
    has_measured_baseline: bool = False
    frozen_since: float | None = None
    ram_at_freeze: int | None = None
    reclaimed_ram_bytes: int = 0
    total_frozen_seconds: float = 0.0
    est_saved_cpu_seconds: float = 0.0
    last_frozen_tick: float | None = None


class ResourceMonitor:
    """Tracks live cgroup v2 CPU/RAM stats, rolling history, and estimated savings."""

    def __init__(self, inspector: ResourceInspector) -> None:
        self.inspector = inspector
        self._units: dict[str, _UnitTelemetry] = {}
        self._archived_frozen_seconds: float = 0.0
        self._archived_saved_cpu_seconds: float = 0.0
        self.history_active_cpu: collections.deque[float] = collections.deque(
            maxlen=RESOURCE_HISTORY_LEN
        )
        self.history_saved_cpu: collections.deque[float] = collections.deque(
            maxlen=RESOURCE_HISTORY_LEN
        )
        self.history_frozen_ram_mb: collections.deque[float] = collections.deque(
            maxlen=RESOURCE_HISTORY_LEN
        )
        self.history_active_ram_mb: collections.deque[float] = collections.deque(
            maxlen=RESOURCE_HISTORY_LEN
        )
        self.history_reclaimed_ram_mb: collections.deque[float] = collections.deque(
            maxlen=RESOURCE_HISTORY_LEN
        )
        self._last_sample_ts: float = 0.0

    def note_frozen(self, unit_name: str, resource_class: str = "", now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        entry = self._units.setdefault(
            unit_name, _UnitTelemetry(unit=unit_name, resource_class=resource_class)
        )
        if resource_class:
            entry.resource_class = resource_class
        entry.frozen_since = ts
        entry.last_frozen_tick = ts
        sample = self.inspector.sample_unit(unit_name)
        if sample is not None:
            entry.mem_bytes = sample.mem_bytes
            entry.swap_bytes = sample.swap_bytes
            entry.ram_at_freeze = sample.mem_bytes
            entry.last_sample = sample
        elif entry.mem_bytes > 0:
            entry.ram_at_freeze = entry.mem_bytes
        entry.cpu_percent = 0.0
        entry.reclaimed_ram_bytes = 0

    def note_thawed(self, unit_name: str, now: float | None = None) -> None:
        entry = self._units.get(unit_name)
        if entry is None:
            return
        ts = time.monotonic() if now is None else now
        if entry.frozen_since is not None and entry.last_frozen_tick is not None:
            dt = max(0.0, ts - entry.last_frozen_tick)
            entry.total_frozen_seconds += dt
            entry.est_saved_cpu_seconds += dt * (entry.baseline_cpu_percent / 100.0)
        entry.frozen_since = None
        entry.last_frozen_tick = None
        entry.ram_at_freeze = None
        entry.reclaimed_ram_bytes = 0

    def reset_counters(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        self._archived_frozen_seconds = 0.0
        self._archived_saved_cpu_seconds = 0.0
        for entry in self._units.values():
            entry.total_frozen_seconds = 0.0
            entry.est_saved_cpu_seconds = 0.0
            if entry.frozen_since is not None:
                entry.frozen_since = ts
                entry.last_frozen_tick = ts
                entry.ram_at_freeze = entry.mem_bytes
                entry.reclaimed_ram_bytes = 0
        self.history_active_cpu.clear()
        self.history_saved_cpu.clear()
        self.history_frozen_ram_mb.clear()
        self.history_active_ram_mb.clear()
        self.history_reclaimed_ram_mb.clear()

    def sample(
        self,
        unit_states: dict[str, tuple[str, str]],
        now: float | None = None,
    ) -> None:
        """Sample all tracked allowlisted units (unit -> (resource_class, state))."""
        ts = time.monotonic() if now is None else now
        self._last_sample_ts = ts

        active_cpu_sum = 0.0
        saved_cpu_sum = 0.0
        frozen_ram_sum = 0
        active_ram_sum = 0
        reclaimed_sum = 0

        # Prune vanished units and archive their accumulated session savings
        for stale in list(self._units):
            if stale not in unit_states:
                entry = self._units.pop(stale)
                if entry.total_frozen_seconds > 0.0:
                    self._archived_frozen_seconds += entry.total_frozen_seconds
                    self._archived_saved_cpu_seconds += entry.est_saved_cpu_seconds

        for unit_name, (rcls, state) in unit_states.items():
            entry = self._units.setdefault(
                unit_name, _UnitTelemetry(unit=unit_name, resource_class=rcls)
            )
            if rcls:
                entry.resource_class = rcls

            sample = self.inspector.sample_unit(unit_name)
            measured_cpu = False
            if sample is not None:
                if entry.last_sample is not None:
                    dt = sample.timestamp - entry.last_sample.timestamp
                    if dt >= 0.2:
                        delta_cpu = max(0, sample.cpu_usec - entry.last_sample.cpu_usec)
                        entry.cpu_percent = (delta_cpu / (dt * 1_000_000.0)) * 100.0
                        measured_cpu = True
                entry.mem_bytes = sample.mem_bytes
                entry.swap_bytes = sample.swap_bytes
                entry.last_sample = sample

            if state == "frozen":
                if entry.frozen_since is None:
                    entry.frozen_since = ts
                    entry.last_frozen_tick = ts
                    entry.ram_at_freeze = entry.mem_bytes
                elif entry.last_frozen_tick is not None:
                    dt = max(0.0, ts - entry.last_frozen_tick)
                    entry.total_frozen_seconds += dt
                    entry.est_saved_cpu_seconds += dt * (entry.baseline_cpu_percent / 100.0)
                    entry.last_frozen_tick = ts
                entry.cpu_percent = 0.0
                if entry.ram_at_freeze is not None:
                    entry.reclaimed_ram_bytes = max(0, entry.ram_at_freeze - entry.mem_bytes)
                frozen_ram_sum += entry.mem_bytes
                reclaimed_sum += entry.reclaimed_ram_bytes
                saved_cpu_sum += entry.baseline_cpu_percent
            else:
                if entry.frozen_since is not None:
                    self.note_thawed(unit_name, now=ts)
                # Update rolling pre-freeze baseline CPU rate (capped at 25% so spikes don't inflate estimates)
                if measured_cpu:
                    clamped = min(25.0, max(0.1, entry.cpu_percent))
                    if not entry.has_measured_baseline:
                        entry.baseline_cpu_percent = clamped
                        entry.has_measured_baseline = True
                    else:
                        entry.baseline_cpu_percent = (entry.baseline_cpu_percent * 0.7) + (
                            clamped * 0.3
                        )
                active_cpu_sum += entry.cpu_percent
                active_ram_sum += entry.mem_bytes

        self.history_active_cpu.append(round(active_cpu_sum, 2))
        self.history_saved_cpu.append(round(saved_cpu_sum, 2))
        self.history_frozen_ram_mb.append(round(frozen_ram_sum / (1024 * 1024), 2))
        self.history_active_ram_mb.append(round(active_ram_sum / (1024 * 1024), 2))
        self.history_reclaimed_ram_mb.append(round(reclaimed_sum / (1024 * 1024), 2))

    def snapshot(
        self,
        unit_states: dict[str, tuple[str, str]],
        *,
        enabled: bool,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not enabled:
            return {"enabled": False}

        ts = time.monotonic() if now is None else now
        cpu_hz = self.inspector.get_cpu_hz()

        units_out: list[dict[str, Any]] = []
        active_cpu_total = 0.0
        saved_cpu_rate = 0.0
        total_frozen_sec = 0.0
        total_saved_cpu_sec = 0.0
        frozen_ram = 0
        active_ram = 0
        reclaimed_ram = 0
        total_swap = 0
        frozen_cnt = 0
        active_cnt = 0

        for unit_name, (rcls, state) in sorted(unit_states.items()):
            entry = self._units.get(unit_name)
            if entry is None:
                entry = _UnitTelemetry(unit=unit_name, resource_class=rcls)

            extra_dt = 0.0
            if state == "frozen" and entry.last_frozen_tick is not None:
                extra_dt = max(0.0, ts - entry.last_frozen_tick)
            frozen_for = (ts - entry.frozen_since) if (state == "frozen" and entry.frozen_since) else 0.0
            saved_sec = entry.est_saved_cpu_seconds + extra_dt * (entry.baseline_cpu_percent / 100.0)
            unit_total_frozen = entry.total_frozen_seconds + extra_dt

            total_frozen_sec += unit_total_frozen
            total_saved_cpu_sec += saved_sec
            total_swap += entry.swap_bytes

            if state == "frozen":
                frozen_cnt += 1
                frozen_ram += entry.mem_bytes
                reclaimed_ram += entry.reclaimed_ram_bytes
                saved_cpu_rate += entry.baseline_cpu_percent
            else:
                active_cnt += 1
                active_ram += entry.mem_bytes
                active_cpu_total += entry.cpu_percent

            units_out.append(
                {
                    "unit": unit_name,
                    "resource_class": rcls or entry.resource_class,
                    "state": state,
                    "cpu_percent": round(0.0 if state == "frozen" else entry.cpu_percent, 2),
                    "baseline_cpu_percent": round(entry.baseline_cpu_percent, 2),
                    "mem_bytes": entry.mem_bytes,
                    "swap_bytes": entry.swap_bytes,
                    "reclaimed_bytes": entry.reclaimed_ram_bytes if state == "frozen" else 0,
                    "frozen_for_seconds": round(frozen_for, 1),
                    "total_frozen_seconds": round(unit_total_frozen, 1),
                    "est_saved_cpu_seconds": round(saved_sec, 2),
                    "est_saved_cycles": int(saved_sec * cpu_hz),
                }
            )

        # Include historical savings from units that have exited during this session
        total_frozen_sec += self._archived_frozen_seconds
        total_saved_cpu_sec += self._archived_saved_cpu_seconds
        for unit_name, entry in self._units.items():
            if unit_name not in unit_states and entry.total_frozen_seconds > 0:
                total_frozen_sec += entry.total_frozen_seconds
                total_saved_cpu_sec += entry.est_saved_cpu_seconds

        return {
            "enabled": True,
            "cpu_hz": cpu_hz,
            "summary": {
                "active_cpu_percent": round(active_cpu_total, 2),
                "est_saved_cpu_percent": round(saved_cpu_rate, 2),
                "total_frozen_seconds": round(total_frozen_sec, 1),
                "est_saved_cpu_seconds": round(total_saved_cpu_sec, 2),
                "est_saved_cycles": int(total_saved_cpu_sec * cpu_hz),
                "frozen_ram_bytes": frozen_ram,
                "active_ram_bytes": active_ram,
                "total_ram_bytes": frozen_ram + active_ram,
                "reclaimed_ram_bytes": reclaimed_ram,
                "total_swap_bytes": total_swap,
                "frozen_count": frozen_cnt,
                "active_count": active_cnt,
            },
            "history": {
                "active_cpu": list(self.history_active_cpu),
                "saved_cpu": list(self.history_saved_cpu),
                "frozen_ram_mb": list(self.history_frozen_ram_mb),
                "active_ram_mb": list(self.history_active_ram_mb),
                "reclaimed_ram_mb": list(self.history_reclaimed_ram_mb),
            },
            "units": units_out,
        }


class DesktopInhibitorInspector:
    """Queries systemd-logind blocking locks, KDE PowerDevil, and ScreenSaver inhibitions."""

    def __init__(
        self,
        session_bus: Any | None = None,
        system_bus: Any | None = None,
        *,
        cache_ttl: float = 2.0,
        non_blocking: bool = False,
    ) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._Gio = Gio
        self._GLib = GLib
        self._session_bus = session_bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
        if system_bus is not None:
            self._system_bus = system_bus
        else:
            try:
                self._system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            except Exception as exc:
                LOGGER.warning("System D-Bus unavailable for logind inhibitor guard: %s", exc)
                self._system_bus = None
        self._unsupported_methods: set[str] = set()
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._cache = (
            _AsyncRefreshCache(
                self._query_inhibitors_sync,
                InhibitorSnapshot(),
                ttl_seconds=self._cache_ttl,
                non_blocking=non_blocking,
                name="freezer-inhibitor-refresh",
            )
            if self._cache_ttl > 0.0
            else None
        )

    @staticmethod
    def _is_permanent_dbus_unsupported(exc: Exception) -> bool:
        msg = str(exc).lower()
        return any(
            tok in msg
            for tok in (
                "unknownmethod",
                "unknowninterface",
                "unknownobject",
                "unknownproperty",
                "no such property",
                "invalidargs",
            )
        )

    def _query_powerdevil_inhibitions(self) -> list[Any]:
        unsupported = getattr(self, "_unsupported_methods", None)
        if unsupported is None:
            unsupported = set()
            self._unsupported_methods = unsupported
        # Prefer Plasma 6.5+ ActiveInhibitions property, falling back to ListInhibitions method.
        if "powerdevil:ActiveInhibitions" not in unsupported:
            try:
                res = self._session_bus.call_sync(
                    POWERDEVIL_DBUS_NAME,
                    POWERDEVIL_POLICY_PATH,
                    DBUS_PROPERTIES_IFACE,
                    "Get",
                    self._GLib.Variant("(ss)", (POWERDEVIL_POLICY_IFACE, "ActiveInhibitions")),
                    None,
                    self._Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                raw = res.unpack()[0]
                if hasattr(raw, "unpack"):
                    raw = raw.unpack()
                if isinstance(raw, (list, tuple)):
                    return list(raw)
            except Exception as exc:
                if self._is_permanent_dbus_unsupported(exc):
                    unsupported.add("powerdevil:ActiveInhibitions")

        if "powerdevil:ListInhibitions" in unsupported:
            return []
        try:
            res = self._session_bus.call_sync(
                POWERDEVIL_DBUS_NAME,
                POWERDEVIL_POLICY_PATH,
                POWERDEVIL_POLICY_IFACE,
                "ListInhibitions",
                None,
                None,
                self._Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            raw_pd = res.unpack()[0]
            return list(raw_pd) if isinstance(raw_pd, (list, tuple)) else []
        except Exception as exc:
            if self._is_permanent_dbus_unsupported(exc):
                unsupported.add("powerdevil:ListInhibitions")
            raise

    def _query_screensaver_inhibitions(self) -> list[Any]:
        unsupported = getattr(self, "_unsupported_methods", None)
        if unsupported is None:
            unsupported = set()
            self._unsupported_methods = unsupported
        for path in ("/org/freedesktop/ScreenSaver", "/ScreenSaver"):
            key = f"screensaver:{path}"
            if key in unsupported:
                continue
            try:
                res = self._session_bus.call_sync(
                    "org.freedesktop.ScreenSaver",
                    path,
                    "org.freedesktop.ScreenSaver",
                    "ListInhibitions",
                    None,
                    None,
                    self._Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                raw = res.unpack()[0]
                if isinstance(raw, (list, tuple)):
                    return list(raw)
            except Exception as exc:
                if self._is_permanent_dbus_unsupported(exc):
                    unsupported.add(key)
                continue
        return []

    def _query_inhibitors_sync(self) -> InhibitorSnapshot:
        blocking_pids: dict[int, str] = {}
        inhibited_apps: dict[str, str] = {}

        if self._system_bus is not None:
            try:
                res = self._system_bus.call_sync(
                    LOGIND_DBUS_NAME,
                    LOGIND_DBUS_PATH,
                    LOGIND_MANAGER_IFACE,
                    "ListInhibitors",
                    None,
                    None,
                    self._Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
                raw = res.unpack()[0]
                for pid, who, reason in extract_blocking_logind_inhibitors(raw):
                    if pid > 0:
                        blocking_pids[pid] = reason
                    if who:
                        for tok in _inhibitor_app_tokens(who):
                            inhibited_apps.setdefault(tok, reason)
            except Exception as exc:
                LOGGER.debug("logind ListInhibitors failed: %s", exc)

        try:
            raw_pd = self._query_powerdevil_inhibitions()
            for app_key, reason in extract_powerdevil_inhibitors(raw_pd).items():
                inhibited_apps.setdefault(app_key, reason)
        except Exception as exc:
            LOGGER.debug("PowerDevil inhibition query failed: %s", exc)

        try:
            raw_ss = self._query_screensaver_inhibitions()
            for app_key, reason in extract_powerdevil_inhibitors(raw_ss).items():
                inhibited_apps.setdefault(app_key, reason)
        except Exception as exc:
            LOGGER.debug("ScreenSaver inhibition query failed: %s", exc)

        return InhibitorSnapshot(blocking_pids=blocking_pids, inhibited_apps=inhibited_apps)

    def is_cache_fresh(self) -> bool:
        if self._cache is not None:
            return self._cache.is_fresh()
        return True

    def trigger_refresh(self) -> None:
        if self._cache is not None:
            self._cache.trigger_refresh()

    def get_inhibitors(self) -> InhibitorSnapshot:
        if self._cache is not None:
            return self._cache.get()
        return self._query_inhibitors_sync()


class _AsyncRefreshCache:
    """Thread-safe TTL cache supporting synchronous (test) and non-blocking (daemon) refresh."""

    def __init__(
        self,
        fetch_fn: Callable[[], Any],
        initial_value: Any,
        *,
        ttl_seconds: float,
        non_blocking: bool = False,
        name: str = "freezer-refresh",
    ) -> None:
        self._fetch_fn = fetch_fn
        self._ttl_seconds = max(0.05, float(ttl_seconds))
        self._non_blocking = bool(non_blocking)
        self._name = name
        self._lock = threading.Lock()
        self._value = initial_value
        self._cache_ts: float = 0.0
        self._refreshing: bool = False

    def is_fresh(self, *, now: float | None = None) -> bool:
        if not self._non_blocking:
            return True
        ts = time.monotonic() if now is None else now
        with self._lock:
            return self._cache_ts > 0.0 and (ts - self._cache_ts) < self._ttl_seconds

    def trigger_refresh(self) -> None:
        if not self._non_blocking:
            return
        with self._lock:
            if not self._refreshing:
                self._refreshing = True
                threading.Thread(
                    target=self._run_background_refresh,
                    name=self._name,
                    daemon=True,
                ).start()

    def get(self, *, now: float | None = None) -> Any:
        ts = time.monotonic() if now is None else now
        with self._lock:
            has_cache = self._cache_ts > 0.0
            fresh = has_cache and (ts - self._cache_ts) < self._ttl_seconds
            if fresh:
                return self._value
            if self._non_blocking:
                cached = self._value
                if not self._refreshing:
                    self._refreshing = True
                    t = threading.Thread(
                        target=self._run_background_refresh,
                        name=self._name,
                        daemon=True,
                    )
                    t.start()
                return cached

        value = self._fetch_fn()
        end_ts = time.monotonic() if now is None else max(ts, time.monotonic())
        with self._lock:
            self._value = value
            self._cache_ts = end_ts
        return value

    def _run_background_refresh(self) -> None:
        try:
            value = self._fetch_fn()
            end_ts = time.monotonic()
            with self._lock:
                self._value = value
                self._cache_ts = end_ts
        except Exception as exc:
            LOGGER.warning("Background refresh %s failed: %s", self._name, exc)
            with self._lock:
                self._cache_ts = time.monotonic()
        finally:
            with self._lock:
                self._refreshing = False


def _is_no_such_unit_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "nosuchunit" in text or "not loaded" in text


class GioSystemdBackend:
    """Session systemd D-Bus client via PyGObject Gio.

    Freezes and thaws units strictly through org.freedesktop.systemd1.Manager
    (FreezeUnit / ThawUnit) so systemd FreezerState always stays synchronized.
    """

    def __init__(self, bus: Any | None = None, pid_cache_ttl: float = 15.0) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._Gio = Gio
        self._GLib = GLib
        self._bus = bus or Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._pid_cache_ttl = max(0.0, float(pid_cache_ttl))
        self._pid_cache: dict[int, tuple[float, str | None]] = {}
        self._pid_cache_lock = threading.Lock()
        self._cgroup_cache: dict[str, str] = {}
        self._cgroup_cache_lock = threading.Lock()

    def invalidate_pid_cache(self, pid: int | None = None) -> None:
        cache = getattr(self, "_pid_cache", None)
        lock = getattr(self, "_pid_cache_lock", None)
        if cache is not None and lock is not None:
            with lock:
                if pid is None:
                    cache.clear()
                else:
                    cache.pop(pid, None)
        if pid is None:
            cg_cache = getattr(self, "_cgroup_cache", None)
            cg_lock = getattr(self, "_cgroup_cache_lock", None)
            if cg_cache is not None and cg_lock is not None:
                with cg_lock:
                    cg_cache.clear()

    def _call_manager(self, method: str, params: Any | None = None, timeout_ms: int = 5000) -> Any:
        return self._bus.call_sync(
            SYSTEMD_DBUS_NAME,
            SYSTEMD_DBUS_PATH,
            SYSTEMD_MANAGER_IFACE,
            method,
            params,
            None,
            self._Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
        )

    def _get_property(self, unit_path: str, iface: str, prop_name: str) -> Any:
        res = self._bus.call_sync(
            SYSTEMD_DBUS_NAME,
            unit_path,
            DBUS_PROPERTIES_IFACE,
            "Get",
            self._GLib.Variant("(ss)", (iface, prop_name)),
            None,
            self._Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        return res.unpack()[0]

    def _get_unit_property(self, unit_path: str, prop_name: str) -> Any:
        return self._get_property(unit_path, SYSTEMD_UNIT_IFACE, prop_name)

    def get_unit_by_pid(self, pid: int) -> str | None:
        if pid <= 0:
            return None
        ttl = getattr(self, "_pid_cache_ttl", 0.0)
        cache = getattr(self, "_pid_cache", None)
        lock = getattr(self, "_pid_cache_lock", None)
        now = time.monotonic()
        if ttl > 0.0 and cache is not None and lock is not None:
            with lock:
                cached = cache.get(pid)
                if cached is not None and (now - cached[0]) < ttl:
                    return cached[1]

        resolved: str | None = None
        cgroup_path = Path(f"/proc/{pid}/cgroup")
        try:
            resolved = parse_cgroup_unit(cgroup_path.read_text(encoding="utf-8"))
        except OSError:
            resolved = None

        if resolved is None:
            try:
                res = self._call_manager("GetUnitByPID", self._GLib.Variant("(u)", (pid,)))
                unit_path = res.unpack()[0]
                unit_id = self._get_unit_property(unit_path, "Id")
                if isinstance(unit_id, str) and unit_id:
                    resolved = unit_id
            except Exception as exc:
                LOGGER.debug("GetUnitByPID(%d) via D-Bus failed: %s", pid, exc)

        if ttl > 0.0 and cache is not None and lock is not None:
            with lock:
                if len(cache) > 1024:
                    cutoff = time.monotonic() - ttl
                    stale = [k for k, (ts, _) in cache.items() if ts < cutoff]
                    for k in stale:
                        cache.pop(k, None)
                cache[pid] = (time.monotonic(), resolved)
        return resolved

    def _evict_cgroup_cache(self, unit_name: str) -> None:
        cg_cache = getattr(self, "_cgroup_cache", None)
        cg_lock = getattr(self, "_cgroup_cache_lock", None)
        if cg_cache is not None and cg_lock is not None:
            with cg_lock:
                cg_cache.pop(unit_name, None)

    def _get_unit_path_status(self, unit_name: str) -> tuple[str | None, str]:
        try:
            res = self._call_manager("GetUnit", self._GLib.Variant("(s)", (unit_name,)))
            return str(res.unpack()[0]), "ok"
        except Exception as exc:
            if _is_no_such_unit_error(exc):
                self._evict_cgroup_cache(unit_name)
                return None, "not-found"
            LOGGER.debug("GetUnit(%s) transient D-Bus error: %s", unit_name, exc)
            return None, "unknown"

    def _get_unit_path(self, unit_name: str) -> str | None:
        unit_path, _ = self._get_unit_path_status(unit_name)
        return unit_path

    def get_control_group(self, unit_name: str) -> str | None:
        cg_cache = getattr(self, "_cgroup_cache", None)
        cg_lock = getattr(self, "_cgroup_cache_lock", None)
        if cg_cache is not None and cg_lock is not None:
            with cg_lock:
                cached = cg_cache.get(unit_name)
                if cached:
                    return cached
        unit_path = self._get_unit_path(unit_name)
        if not unit_path:
            self._evict_cgroup_cache(unit_name)
            return None
        iface = SYSTEMD_SCOPE_IFACE if unit_name.endswith(".scope") else SYSTEMD_SERVICE_IFACE
        try:
            cg = self._get_property(unit_path, iface, "ControlGroup")
            cg_str = str(cg) if cg else None
            if cg_str and cg_cache is not None and cg_lock is not None:
                with cg_lock:
                    if len(cg_cache) >= 512:
                        cg_cache.clear()
                    cg_cache[unit_name] = cg_str
            return cg_str
        except Exception as exc:
            if _is_no_such_unit_error(exc):
                self._evict_cgroup_cache(unit_name)
            LOGGER.debug("ControlGroup lookup failed for %s: %s", unit_name, exc)
            return None

    def can_freeze(self, unit_name: str) -> bool:
        unit_path = self._get_unit_path(unit_name)
        if not unit_path:
            return False
        try:
            val = self._get_unit_property(unit_path, "CanFreeze")
            return bool(val)
        except Exception as exc:
            LOGGER.debug("CanFreeze lookup failed for %s: %s", unit_name, exc)
            return False

    def get_freezer_state_by_path(self, unit_path: str) -> str:
        if not unit_path:
            return "not-found"
        try:
            val = self._get_unit_property(unit_path, "FreezerState")
            return str(val)
        except Exception as exc:
            if _is_no_such_unit_error(exc):
                return "not-found"
            LOGGER.debug("FreezerState lookup failed for path %s: %s", unit_path, exc)
            return "unknown"

    def get_freezer_state(self, unit_name: str) -> str:
        unit_path, status = self._get_unit_path_status(unit_name)
        if not unit_path:
            return status
        try:
            val = self._get_unit_property(unit_path, "FreezerState")
            return str(val)
        except Exception as exc:
            if _is_no_such_unit_error(exc):
                self._evict_cgroup_cache(unit_name)
                return "not-found"
            LOGGER.debug("FreezerState lookup failed for %s: %s", unit_name, exc)
            return "unknown"

    def freeze_unit(self, unit_name: str) -> None:
        self._call_manager("FreezeUnit", self._GLib.Variant("(s)", (unit_name,)))

    def thaw_unit(self, unit_name: str) -> None:
        self._call_manager("ThawUnit", self._GLib.Variant("(s)", (unit_name,)))

    def list_running_scopes(self, *, raise_on_error: bool = False) -> list[str]:
        """List running/abandoned user .scope and KDE transient app-*@*.service units."""
        try:
            res = self._call_manager(
                "ListUnitsByPatterns",
                self._GLib.Variant(
                    "(asas)", (["running", "abandoned"], ["*.scope", "app-*@*.service"])
                ),
            )
            units = res.unpack()[0]
            return [str(u[0]) for u in units if u and is_freezable_app_unit_type(str(u[0]))]
        except Exception as exc:
            LOGGER.debug("ListUnitsByPatterns failed: %s", exc)
            if raise_on_error:
                raise
            return []

    def list_app_units(self, *, raise_on_error: bool = False) -> list[str]:
        """List active, abandoned, or deactivating user .scope and KDE app-*@*.service units."""
        try:
            res = self._call_manager(
                "ListUnitsByPatterns",
                self._GLib.Variant(
                    "(asas)",
                    (
                        ["running", "abandoned", "stop-sigterm", "stop-sigkill", "final-sigterm"],
                        ["*.scope", "app-*@*.service"],
                    ),
                ),
            )
            units = res.unpack()[0]
            return [str(u[0]) for u in units if u and is_freezable_app_unit_type(str(u[0]))]
        except Exception as exc:
            LOGGER.debug("ListUnitsByPatterns (app units) failed: %s", exc)
            if raise_on_error:
                raise
            return self.list_running_scopes()

    def list_app_units_with_paths(self, *, raise_on_error: bool = False) -> list[tuple[str, str]]:
        """List active, abandoned, or deactivating app units along with their D-Bus object paths."""
        try:
            res = self._call_manager(
                "ListUnitsByPatterns",
                self._GLib.Variant(
                    "(asas)",
                    (
                        ["running", "abandoned", "stop-sigterm", "stop-sigkill", "final-sigterm"],
                        ["*.scope", "app-*@*.service"],
                    ),
                ),
            )
            units = res.unpack()[0]
            return [
                (str(u[0]), str(u[6]))
                for u in units
                if u and len(u) > 6 and is_freezable_app_unit_type(str(u[0]))
            ]
        except Exception as exc:
            LOGGER.debug("ListUnitsByPatterns (app units with paths) failed: %s", exc)
            if raise_on_error:
                raise
            return []


class FreezerController:
    """State machine managing allowlisted background app freezing and thawing."""

    FULLSCREEN_TIMER_KEY = "__fullscreen__"
    _FROZEN_SYSTEMD_STATES = frozenset({"frozen", "freezing", "frozen-by-parent"})

    def __init__(
        self,
        config: Config,
        backend: SystemdBackend,
        audio_inspector: AudioInspector,
        state_store: StateStore,
        scheduler: TimerScheduler,
        extra_allowlist: tuple[str, ...] = (),
        activity_inspector: ActivityInspector | None = None,
        inhibitor_inspector: InhibitorInspector | None = None,
        power_inspector: PowerInspector | None = None,
        resource_inspector: ResourceInspector | None = None,
        tray_inspector: TrayInspector | None = None,
        ipc_inspector: IpcSocketInspector | None = None,
        fuse_inspector: FuseMountInspector | None = None,
        on_state_change: Callable[[], None] | None = None,
    ) -> None:
        self.config = config
        self.backend = backend
        self.audio_inspector = audio_inspector
        self.state_store = state_store
        self.scheduler = scheduler
        self.activity_inspector: ActivityInspector = activity_inspector or NoOpActivityInspector()
        self.inhibitor_inspector: InhibitorInspector = (
            inhibitor_inspector or NoOpInhibitorInspector()
        )
        self.power_inspector: PowerInspector = power_inspector or NoOpPowerInspector()
        self.resource_inspector: ResourceInspector = resource_inspector or NoOpResourceInspector()
        self.tray_inspector: TrayInspector = tray_inspector or NoOpTrayInspector()
        self.ipc_inspector: IpcSocketInspector = ipc_inspector or NoOpIpcSocketInspector()
        self.fuse_inspector: FuseMountInspector = fuse_inspector or NoOpFuseMountInspector()
        self.resource_monitor = ResourceMonitor(self.resource_inspector)
        self.power_state: PowerState = self.power_inspector.get_power_state()

        self.extra_allowlist: tuple[str, ...] = tuple(
            dict.fromkeys(item.strip().lower() for item in extra_allowlist if item.strip())
        )

        self.paused: bool = False
        self.tracked_windows: dict[int, str] = {}  # legacy pid -> resource_class mirror
        self._tracked_window_entries: dict[str, tuple[int, str]] = {}  # window_id -> (pid, class)
        self.visible_pids: set[int] = set()
        self.visible_window_classes: set[str] = set()
        self.other_monitor_fullscreen_pids: set[int] = set()
        self.other_monitor_fullscreen_classes: set[str] = set()
        self.visible_fullscreen_classes: set[str] = set()
        self.focused_pid: int | None = None
        self.focused_class: str = ""
        self.focused_unit: str | None = None
        self.focused_units: set[str] = set()
        self.focused_is_fullscreen: bool = False
        self._has_focus_event: bool = False

        # Units actually frozen via systemd (persisted in StateStore)
        self.frozen_units: set[str] = self.state_store.load()
        # Units that WOULD be frozen while dry_run=True (in-memory only)
        self.dry_run_frozen_units: set[str] = set()
        # Units currently postponed by a safety guard (unit -> reason)
        self.postponed_units: dict[str, str] = {}
        self._activity_baselines: dict[str, UnitActivitySnapshot] = {}
        self._pending_timers: dict[str, Any] = {}
        self._unit_classes: dict[str, str] = {}  # unit_name -> resource_class
        self._unresponsive_cooldown_until: dict[str, float] = {}
        self._ipc_cooldown_until: dict[str, float] = {}
        self._postpone_streaks: dict[str, int] = {}
        self._wake_history: dict[str, list[float]] = {}
        self._on_state_change: Callable[[], None] | None = on_state_change

    def _notify_state_change(self) -> None:
        if self._on_state_change is not None:
            try:
                self._on_state_change()
            except Exception:
                LOGGER.debug("on_state_change callback failed", exc_info=True)

    @property
    def effective_config(self) -> Config:
        resolved, _ = self.config.effective_for_power(self.power_state.on_battery)
        return resolved

    @property
    def active_profile_name(self) -> str:
        _, prof_name = self.config.effective_for_power(self.power_state.on_battery)
        return prof_name

    @property
    def effective_allowlist(self) -> tuple[str, ...]:
        """Merged allowlist from config.toml and optional KWin Script Settings."""
        return tuple(dict.fromkeys((*self.config.allowlist, *self.extra_allowlist)))

    def on_power_state_changed(self, new_state: PowerState | None = None) -> bool:
        """Update AC/Battery power state and re-evaluate active profile if needed."""
        old_profile = self.active_profile_name
        old_cfg = self.effective_config
        self.power_state = new_state if new_state is not None else self.power_inspector.get_power_state()
        new_profile = self.active_profile_name
        new_cfg = self.effective_config

        if new_profile == old_profile and new_cfg == old_cfg:
            return False

        LOGGER.info(
            "Power state changed (%s); profile %s -> %s (mode=%s, debounce=%ds)",
            self.power_state.source,
            old_profile,
            new_profile,
            new_cfg.trigger_mode,
            new_cfg.debounce_seconds,
        )
        # Cancel pending timers so new profile delays/modes take effect immediately
        for key in list(self._pending_timers):
            self._cancel_timer(key)
        self._postpone_streaks.clear()
        if old_cfg.dry_run and not new_cfg.dry_run and self.dry_run_frozen_units:
            self.dry_run_frozen_units.clear()
        if new_cfg.dry_run and self.frozen_units:
            for unit_name in sorted(self.frozen_units):
                self._thaw_unit(unit_name, reason="profile_dry_run")
        elif self.frozen_units:
            protected: set[str] = set()
            if new_cfg.skip_visible_windows:
                protected |= self._visible_window_units()
            if new_cfg.keep_other_monitor_fullscreen and (
                self.other_monitor_fullscreen_pids or self.other_monitor_fullscreen_classes
            ):
                protected |= self._other_monitor_fullscreen_units()
            if new_cfg.skip_fuse_mounts:
                for unit_name in list(self.frozen_units):
                    if unit_name not in protected and self.fuse_inspector.unit_hosts_fuse_mount(unit_name):
                        protected.add(unit_name)
            if new_cfg.skip_tray_only_apps or new_cfg.ipc_guard_mode == "keep_awake":
                t_set, t_avail = self._tray_units()
                if t_avail:
                    if new_cfg.ipc_guard_mode == "keep_awake":
                        protected |= t_set
                    elif new_cfg.skip_tray_only_apps:
                        open_set = self._open_window_units()
                        protected |= (t_set - open_set)
                else:
                    if new_cfg.ipc_guard_mode == "keep_awake":
                        protected |= set(self.frozen_units)
                    elif new_cfg.skip_tray_only_apps and self.tracked_windows:
                        open_set = self._open_window_units()
                        if open_set:
                            protected |= (set(self.frozen_units) - open_set)
            if new_cfg.ipc_guard_mode == "keep_awake":
                for unit_name in list(self.frozen_units):
                    if unit_name not in protected and self.ipc_inspector.unit_has_listening_service(unit_name):
                        protected.add(unit_name)
            if new_cfg.skip_if_playing_audio:
                protected |= self._active_audio_units()
            if new_cfg.skip_if_inhibited:
                inh_units, inh_apps = self._collect_inhibitor_context()
                for unit_name in list(self.frozen_units):
                    if unit_name not in protected:
                        cls = self._resolve_unit_class(unit_name)
                        if self._find_inhibitor_reason(unit_name, cls, inh_units, inh_apps):
                            protected.add(unit_name)
            for unit_name in sorted(self.frozen_units & protected):
                self._thaw_unit(unit_name, reason="profile_guard_change")
        if not self.paused and self._has_focus_event:
            self._reconcile_background_units()
        self._notify_state_change()
        return True

    def _prune_stale_unit_state(
        self, active_units: set[str], now_ts: float | None = None
    ) -> None:
        ts = time.monotonic() if now_ts is None else now_ts
        for u in [u for u, until in self._unresponsive_cooldown_until.items() if until <= ts]:
            self._unresponsive_cooldown_until.pop(u, None)
        for u in [u for u, until in self._ipc_cooldown_until.items() if until <= ts]:
            self._ipc_cooldown_until.pop(u, None)
        pending_units = set(self._pending_timers) - {self.FULLSCREEN_TIMER_KEY}
        live_units = (
            set(active_units)
            | set(self.frozen_units)
            | set(self.dry_run_frozen_units)
            | set(self.postponed_units)
            | pending_units
        )
        if self.focused_unit:
            live_units.add(self.focused_unit)
        live_units.update(self.focused_units)
        baseline_keep = set(self.postponed_units) | pending_units
        for u in list(self._activity_baselines):
            if u not in baseline_keep:
                self._activity_baselines.pop(u, None)
        for u in list(self._unit_classes):
            if u not in live_units:
                self._unit_classes.pop(u, None)
        for u in list(self._postpone_streaks):
            if u not in live_units:
                self._postpone_streaks.pop(u, None)
        for u in list(self._wake_history):
            recent = [t for t in self._wake_history[u] if (ts - t) < 300.0]
            if recent and u in live_units:
                self._wake_history[u] = recent
            else:
                self._wake_history.pop(u, None)

    def set_extra_allowlist(self, raw_csv: str) -> tuple[str, ...]:
        """Update additive allowlist entries pushed from KWin Script Settings."""
        updated = parse_extra_allowlist_csv(raw_csv)
        if updated == self.extra_allowlist:
            return self.extra_allowlist

        self.extra_allowlist = updated
        LOGGER.info(
            "Updated KWin extra allowlist: %s (effective=%s)",
            list(self.extra_allowlist),
            list(self.effective_allowlist),
        )

        # Safety: if an app was removed from extra_allowlist while frozen/pending/postponed,
        # thaw it immediately and cancel any pending freeze timers.
        affected_units = (
            set(self.frozen_units)
            | set(self.dry_run_frozen_units)
            | {k for k in self._pending_timers if k != self.FULLSCREEN_TIMER_KEY}
            | set(self.postponed_units.keys())
        )
        for unit_name in sorted(affected_units):
            unit_classes = [
                cls
                for pid, cls in self.tracked_windows.items()
                if self.backend.get_unit_by_pid(pid) == unit_name and cls
            ]
            cached_cls = self._unit_classes.get(unit_name)
            if cached_cls and cached_cls not in unit_classes:
                unit_classes.append(cached_cls)
            still_eligible = (
                any(self.is_unit_eligible(unit_name, cls) for cls in unit_classes)
                if unit_classes
                else self.is_unit_eligible(unit_name, "")
            )
            if not still_eligible:
                self._cancel_timer(unit_name)
                self.postponed_units.pop(unit_name, None)
                if self._is_unit_frozen_live(unit_name):
                    self._thaw_unit(unit_name, reason="removed_from_allowlist")

        if not self.paused and self._has_focus_event:
            self._reconcile_background_units()

        return self.extra_allowlist

    def reload_config(
        self, new_config: Config, extra_allowlist: tuple[str, ...] | None = None
    ) -> None:
        new_config.validate()
        self.thaw_all("config_reload")
        self.config = new_config
        self.power_state = self.power_inspector.get_power_state()
        if extra_allowlist is not None:
            self.extra_allowlist = tuple(
                dict.fromkeys(item.strip().lower() for item in extra_allowlist if item.strip())
            )
        eff = self.effective_config
        LOGGER.info(
            "Reloaded config: profile=%s mode=%s debounce=%ds dry_run=%s skip_audio=%s skip_busy=%s skip_inhibited=%s skip_tray=%s skip_visible=%s monitor=%s allowlist=%s extra=%s",
            self.active_profile_name,
            eff.trigger_mode,
            eff.debounce_seconds,
            eff.dry_run,
            eff.skip_if_playing_audio,
            eff.skip_if_busy,
            eff.skip_if_inhibited,
            eff.skip_tray_only_apps,
            eff.skip_visible_windows,
            eff.monitor_stats,
            list(self.config.allowlist),
            list(self.extra_allowlist),
        )
        if not self.paused and self._has_focus_event:
            self._reconcile_background_units()
        self._notify_state_change()

    def is_unit_eligible(self, unit_name: str | None, resource_class: str = "") -> bool:
        """Strictly verify a unit is safe and explicitly allowlisted to freeze."""
        if not is_freezable_app_unit_type(unit_name):
            return False
        assert unit_name is not None
        if not unit_name.lower().startswith("app-"):
            return False
        if is_denylisted(unit_name, resource_class):
            return False
        allowlist = self.effective_allowlist
        slug = extract_scope_slug(unit_name)
        if resource_class:
            if not is_allowlisted(resource_class, allowlist):
                return False
            if not is_allowlisted(slug, allowlist) and not _unit_matches_resource_class(
                unit_name, resource_class
            ):
                return False
        else:
            if not is_allowlisted(slug, allowlist):
                return False
        return True

    def _is_unit_frozen_live(self, unit_name: str) -> bool:
        """Return True if unit_name is tracked frozen or live systemd reports a frozen state."""
        if unit_name in self.frozen_units or unit_name in self.dry_run_frozen_units:
            return True
        try:
            state = self.backend.get_freezer_state(unit_name).strip().lower()
        except Exception:
            return False
        return state in self._FROZEN_SYSTEMD_STATES

    def _matching_app_units(
        self,
        unit_name: str | None = None,
        resource_class: str = "",
        pool: set[str] | None = None,
    ) -> list[str]:
        """Resolve ALL sibling units sharing the app identity (Flatpak/Zypak multi-unit safe)."""
        target_tokens = app_identity_tokens(unit_name or "", resource_class)
        candidates: set[str] = set()
        if pool is not None:
            candidates.update(pool)
        else:
            candidates.update(self.backend.list_running_scopes())
            candidates.update(self.frozen_units)
            candidates.update(self.dry_run_frozen_units)
            candidates.update(
                k for k in self._pending_timers if k != self.FULLSCREEN_TIMER_KEY
            )
        if unit_name:
            candidates.add(unit_name)

        matched: set[str] = set()
        for cand in candidates:
            if not cand:
                continue
            if unit_name and cand == unit_name:
                matched.add(cand)
                continue
            if not target_tokens:
                continue
            if not is_freezable_app_unit_type(cand):
                continue
            if is_denylisted(cand):
                continue
            cand_tokens = app_identity_tokens(cand, self._unit_classes.get(cand, ""))
            if cand_tokens & target_tokens:
                matched.add(cand)
        return sorted(matched)

    def _sync_tracked_windows_mirror(self) -> None:
        self.tracked_windows = {
            pid: cls for pid, cls in self._tracked_window_entries.values() if pid > 0 and cls
        }

    def on_window_tracked(self, pid: int, resource_class: str, window_id: str = "") -> None:
        cleaned_cls = resource_class.strip()
        cleaned_id = window_id.strip()
        if not cleaned_cls:
            return
        if pid <= 0 and not cleaned_id:
            return
        key = cleaned_id or f"pid:{pid}"
        if key not in self._tracked_window_entries and len(self._tracked_window_entries) >= 1024:
            self._tracked_window_entries.pop(next(iter(self._tracked_window_entries)), None)
        self._tracked_window_entries[key] = (int(pid), cleaned_cls)
        if pid > 0:
            self.tracked_windows[int(pid)] = cleaned_cls

    def on_window_closed(self, pid: int, window_id: str = "") -> None:
        cleaned_id = window_id.strip()
        if cleaned_id:
            removed = self._tracked_window_entries.pop(cleaned_id, None)
            removed_pid = removed[0] if removed is not None else int(pid)
            still_has_pid = removed_pid > 0 and any(
                p == removed_pid for p, _ in self._tracked_window_entries.values()
            )
            if removed_pid > 0 and not still_has_pid:
                self.tracked_windows.pop(removed_pid, None)
                self.visible_pids.discard(removed_pid)
                self.other_monitor_fullscreen_pids.discard(removed_pid)
            elif removed_pid > 0:
                self._sync_tracked_windows_mirror()
            return

        for key in [k for k, (p, _) in self._tracked_window_entries.items() if p == pid]:
            self._tracked_window_entries.pop(key, None)
        self.tracked_windows.pop(pid, None)
        self.visible_pids.discard(pid)
        self.other_monitor_fullscreen_pids.discard(pid)

    def _is_focused_unit(self, unit_name: str) -> bool:
        return unit_name == self.focused_unit or unit_name in self.focused_units

    def on_window_unresponsive(
        self, pid: int, resource_class: str = "", *, now: float | None = None
    ) -> bool:
        """Immediately thaw frozen unit(s) when KWin marks a window unresponsive."""
        cleaned_class = resource_class.strip()
        if pid <= 0 and not cleaned_class:
            return False
        primary = self.backend.get_unit_by_pid(pid) if pid > 0 else None
        targets = self._matching_app_units(primary, cleaned_class)
        if not targets:
            return False
        ts = time.monotonic() if now is None else now
        any_thawed = False
        for unit_name in targets:
            if cleaned_class:
                self._unit_classes[unit_name] = cleaned_class
            self._unresponsive_cooldown_until[unit_name] = ts + UNRESPONSIVE_COOLDOWN_SECONDS
            self._cancel_timer(unit_name)
            if self._is_unit_frozen_live(unit_name):
                LOGGER.warning(
                    "KWin reported window pid=%d (%s) unresponsive; thawing immediately",
                    pid,
                    unit_name,
                )
                if self._thaw_unit(unit_name, reason="kwin_unresponsive"):
                    any_thawed = True
        return any_thawed

    def on_window_wake(
        self,
        pid: int,
        reason: str = "unminimized",
        resource_class: str = "",
        *,
        now: float | None = None,
    ) -> bool:
        """Immediately thaw frozen unit(s) when a window is unminimized or demands attention."""
        cleaned_class = resource_class.strip()
        if pid <= 0 and not cleaned_class:
            return False
        primary = self.backend.get_unit_by_pid(pid) if pid > 0 else None
        targets = self._matching_app_units(primary, cleaned_class)
        if not targets:
            return False
        ts = time.monotonic() if now is None else now
        cleaned_reason = reason.strip() or "unminimized"
        post_reason = (
            "post_wake_unminimized" if cleaned_reason == "unminimized" else "post_wake"
        )
        any_thawed = False
        for unit_name in targets:
            if cleaned_class:
                self._unit_classes[unit_name] = cleaned_class
            self._ipc_cooldown_until[unit_name] = max(
                self._ipc_cooldown_until.get(unit_name, 0.0),
                ts + WINDOW_WAKE_COOLDOWN_SECONDS,
            )
            had_pending = unit_name in self._pending_timers
            self._cancel_timer(unit_name)
            self.postponed_units.pop(unit_name, None)
            if self._is_unit_frozen_live(unit_name):
                LOGGER.info(
                    "Window wake (%s) for pid=%d (%s); thawing immediately",
                    cleaned_reason,
                    pid,
                    unit_name,
                )
                thawed = self._thaw_unit(unit_name, reason=f"window_{cleaned_reason}")
                if thawed:
                    any_thawed = True
                    self._capture_activity_baseline(unit_name)
                    if not self.paused and not self._is_focused_unit(unit_name):
                        cls = cleaned_class or self._resolve_unit_class(unit_name)
                        unit_mode = self._effective_unit_mode(unit_name, cls)
                        if unit_mode == "unfocused" or self._is_fullscreen_trigger_active():
                            recheck = max(
                                int(WINDOW_WAKE_COOLDOWN_SECONDS) + 1,
                                self._effective_unit_delay(unit_name, cls),
                            )
                            self._schedule_timer(
                                unit_name,
                                recheck,
                                lambda u=unit_name, c=cls, r=post_reason: self._execute_single_freeze(
                                    u, c, reason=r
                                ),
                            )
            elif had_pending and not self.paused and not self._is_focused_unit(unit_name):
                cls = cleaned_class or self._resolve_unit_class(unit_name)
                unit_mode = self._effective_unit_mode(unit_name, cls)
                if unit_mode == "unfocused" or self._is_fullscreen_trigger_active():
                    recheck = max(
                        int(WINDOW_WAKE_COOLDOWN_SECONDS) + 1,
                        self._effective_unit_delay(unit_name, cls),
                    )
                    self._schedule_timer(
                        unit_name,
                        recheck,
                        lambda u=unit_name, c=cls, r=post_reason: self._execute_single_freeze(
                            u, c, reason=r
                        ),
                    )
        return any_thawed

    def on_ipc_wake(
        self, unit_name: str, reason: str, *, now: float | None = None
    ) -> bool:
        """Immediately thaw a frozen unit on incoming tray/D-Bus/IPC traffic with cooldown."""
        unit = unit_name.strip()
        if not unit:
            return False
        ts = time.monotonic() if now is None else now
        had_pending = unit in self._pending_timers
        is_frozen = self._is_unit_frozen_live(unit)
        if is_frozen or had_pending:
            recent = [t for t in self._wake_history.get(unit, ()) if (ts - t) < 300.0]
            recent.append(ts)
            self._wake_history[unit] = recent[-6:]
            cooldown = min(
                300.0,
                IPC_WAKE_COOLDOWN_SECONDS * (2 ** max(0, len(recent) - 2)),
            )
        else:
            cooldown = float(IPC_WAKE_COOLDOWN_SECONDS)
        self._ipc_cooldown_until[unit] = max(
            self._ipc_cooldown_until.get(unit, 0.0),
            ts + cooldown,
        )
        self._cancel_timer(unit)
        self.postponed_units.pop(unit, None)
        if is_frozen:
            LOGGER.info(
                "Waking frozen unit %s due to %s (grace=%ds)",
                unit,
                reason,
                int(cooldown),
            )
            thawed = self._thaw_unit(unit, reason=f"ipc_wake:{reason}")
            if thawed:
                self._capture_activity_baseline(unit)
            if thawed and not self.paused and not self._is_focused_unit(unit):
                cls = self._resolve_unit_class(unit)
                unit_mode = self._effective_unit_mode(unit, cls)
                if unit_mode == "unfocused" or self._is_fullscreen_trigger_active():
                    recheck = int(cooldown) + 1
                    self._schedule_timer(
                        unit,
                        recheck,
                        lambda u=unit, c=cls: self._execute_single_freeze(u, c, reason="post_ipc_wake"),
                    )
            return thawed
        if had_pending and not self.paused and not self._is_focused_unit(unit):
            cls = self._resolve_unit_class(unit)
            unit_mode = self._effective_unit_mode(unit, cls)
            if unit_mode == "unfocused" or self._is_fullscreen_trigger_active():
                recheck = int(cooldown) + 1
                self._schedule_timer(
                    unit,
                    recheck,
                    lambda u=unit, c=cls: self._execute_single_freeze(u, c, reason="post_ipc_wake"),
                )
        return False

    def on_app_launch_wake(
        self, unit_name: str, reason: str = "new_instance_launch", *, now: float | None = None
    ) -> bool:
        """Always thaw a frozen unit when a new process/window launch targets it (even if IPC guard is off)."""
        unit = unit_name.strip()
        if not unit:
            return False
        ts = time.monotonic() if now is None else now
        cleaned_reason = reason.strip() or "new_instance_launch"
        self._ipc_cooldown_until[unit] = max(
            self._ipc_cooldown_until.get(unit, 0.0),
            ts + LAUNCH_WAKE_COOLDOWN_SECONDS,
        )
        had_pending = unit in self._pending_timers
        self._cancel_timer(unit)
        self.postponed_units.pop(unit, None)
        if self._is_unit_frozen_live(unit):
            LOGGER.info(
                "App launch wake (%s) for frozen unit %s; thawing immediately (grace=%ds)",
                cleaned_reason,
                unit,
                int(LAUNCH_WAKE_COOLDOWN_SECONDS),
            )
            thawed = self._thaw_unit(unit, reason=f"launch_wake:{cleaned_reason}")
            if thawed:
                self._capture_activity_baseline(unit)
            if thawed and not self.paused and not self._is_focused_unit(unit):
                cls = self._resolve_unit_class(unit)
                unit_mode = self._effective_unit_mode(unit, cls)
                if unit_mode == "unfocused" or self._is_fullscreen_trigger_active():
                    recheck = max(
                        int(LAUNCH_WAKE_COOLDOWN_SECONDS) + 1,
                        self._effective_unit_delay(unit, cls),
                    )
                    self._schedule_timer(
                        unit,
                        recheck,
                        lambda u=unit, c=cls: self._execute_single_freeze(u, c, reason="post_launch_wake"),
                    )
            return thawed
        if had_pending and not self.paused and not self._is_focused_unit(unit):
            cls = self._resolve_unit_class(unit)
            unit_mode = self._effective_unit_mode(unit, cls)
            if unit_mode == "unfocused" or self._is_fullscreen_trigger_active():
                recheck = max(
                    int(LAUNCH_WAKE_COOLDOWN_SECONDS) + 1,
                    self._effective_unit_delay(unit, cls),
                )
                self._schedule_timer(
                    unit,
                    recheck,
                    lambda u=unit, c=cls: self._execute_single_freeze(u, c, reason="post_launch_wake"),
                )
        return False

    def on_app_launch_detected(
        self, launched_unit_or_app: str, *, now: float | None = None
    ) -> list[str]:
        """Thaw any frozen unit belonging to the same app as a newly launching systemd scope/app."""
        frozen_set = set(self.frozen_units) | set(self.dry_run_frozen_units)
        if not frozen_set:
            return []
        launched = launched_unit_or_app.strip()
        if not launched:
            return []
        launch_tokens = app_identity_tokens(launched)
        if not launch_tokens:
            return []
        launched_slug = extract_scope_slug(launched) or launched

        woken: list[str] = []
        for unit_name in sorted(frozen_set):
            if unit_name == launched:
                if self.on_app_launch_wake(unit_name, reason=f"unit_start:{launched_slug}", now=now):
                    woken.append(unit_name)
                continue
            cls = self._resolve_unit_class(unit_name)
            unit_tokens = app_identity_tokens(unit_name, cls)
            if launch_tokens & unit_tokens:
                if self.on_app_launch_wake(unit_name, reason=f"new_launch:{launched_slug}", now=now):
                    woken.append(unit_name)
        return woken

    def poll_frozen_ipc(self, *, now: float | None = None) -> list[str]:
        """Check frozen units for new-instance SingletonSocket handoffs (always) and IPC/LAN wake traffic."""
        if self.paused:
            return []
        frozen_set = set(self.frozen_units)
        if not frozen_set:
            return []
        woken: list[str] = []
        check_ipc = self.effective_config.ipc_guard_mode == "wake"

        poll_fn = getattr(self.ipc_inspector, "poll_units", None)
        if callable(poll_fn):
            launch_pending, ipc_pending = poll_fn(frozen_set, check_ipc=check_ipc)
            for unit_name, reason in sorted(launch_pending.items()):
                if self.on_app_launch_wake(unit_name, reason, now=now):
                    woken.append(unit_name)
            if check_ipc:
                for unit_name, reason in sorted(ipc_pending.items()):
                    if unit_name in self.frozen_units and self.on_ipc_wake(unit_name, reason, now=now):
                        woken.append(unit_name)
            return woken

        # Legacy fallback for custom IpcSocketInspector implementations / test fakes.
        launch_fn = getattr(self.ipc_inspector, "find_units_with_pending_launch_sockets", None)
        if callable(launch_fn):
            launch_pending = launch_fn(frozen_set)
            for unit_name, reason in sorted(launch_pending.items()):
                if self.on_app_launch_wake(unit_name, reason, now=now):
                    woken.append(unit_name)

        if not check_ipc:
            return woken

        remaining_frozen = set(self.frozen_units)
        if not remaining_frozen:
            return woken
        pending = self.ipc_inspector.find_units_with_pending_ipc(remaining_frozen)
        for unit_name, reason in sorted(pending.items()):
            if self.on_ipc_wake(unit_name, reason, now=now):
                woken.append(unit_name)
        return woken

    def on_tray_or_dbus_wake(
        self,
        unit_name: str,
        reason: str,
        *,
        is_launch: bool,
        is_xembed_proxy: bool = False,
        now: float | None = None,
    ) -> list[str]:
        """Wake target unit(s) (plus Flatpak/Zypak siblings & XEmbed fallback) on tray/D-Bus calls."""
        cleaned_unit = unit_name.strip()
        xembed = is_xembed_proxy or ("xembedsniproxy" in cleaned_unit.lower())
        active_pool = (
            set(self.frozen_units)
            | set(self.dry_run_frozen_units)
            | {k for k in self._pending_timers if k != self.FULLSCREEN_TIMER_KEY}
        )
        if not active_pool:
            return []
        targets: list[str] = []
        if xembed:
            targets = sorted(u for u in active_pool if u and not is_denylisted(u))
        elif cleaned_unit:
            targets = [
                u for u in self._matching_app_units(cleaned_unit, pool=active_pool)
                if u in active_pool
            ]

        woken: list[str] = []
        for target in targets:
            if is_launch:
                if self.on_app_launch_wake(target, reason, now=now):
                    woken.append(target)
            else:
                if self.on_ipc_wake(target, reason, now=now):
                    woken.append(target)
        return woken

    def _tray_units(self) -> tuple[set[str], bool]:
        snap_fn = getattr(self.tray_inspector, "get_tray_snapshot", None)
        if callable(snap_fn):
            pids, avail = snap_fn()
        else:
            avail = bool(self.tray_inspector.is_available())
            pids = self.tray_inspector.get_tray_pids() if avail else set()
        if not avail:
            return set(), False
        if not pids:
            return set(), True
        units: set[str] = set()
        pool = (
            set(self.backend.list_running_scopes())
            | set(self.frozen_units)
            | set(self.dry_run_frozen_units)
        )
        for pid in pids:
            unit = self.backend.get_unit_by_pid(pid)
            if unit:
                units.add(unit)
                for sibling in self._matching_app_units(unit, pool=pool):
                    units.add(sibling)
        return units, True

    @staticmethod
    def _parse_window_items(items: Any) -> tuple[set[int], set[str]]:
        pids: set[int] = set()
        classes: set[str] = set()
        for item in items:
            if isinstance(item, dict):
                raw_pid = item.get("pid", 0)
                if isinstance(raw_pid, (int, float)) and not isinstance(raw_pid, bool):
                    p = int(raw_pid)
                    if p > 0:
                        pids.add(p)
                raw_cls = item.get("class") or item.get("resource_class") or ""
                cls_str = str(raw_cls).strip()
                if cls_str:
                    classes.add(cls_str)
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                p = int(item)
                if p > 0:
                    pids.add(p)
        return pids, classes

    def _resolve_units_for_pids_and_classes(
        self, pids: set[int], classes: set[str]
    ) -> set[str]:
        if not pids and not classes:
            return set()
        units: set[str] = set()
        pool = (
            set(self.backend.list_running_scopes())
            | set(self.frozen_units)
            | set(self.dry_run_frozen_units)
        )
        token_to_units: dict[str, set[str]] = {}
        for cand in pool:
            if not cand or not is_freezable_app_unit_type(cand) or is_denylisted(cand):
                continue
            for tok in app_identity_tokens(cand, self._unit_classes.get(cand, "")):
                token_to_units.setdefault(tok, set()).add(cand)
        for pid in list(pids):
            u = self.backend.get_unit_by_pid(pid)
            if u:
                units.add(u)
                for tok in app_identity_tokens(u, ""):
                    units.update(token_to_units.get(tok, ()))
        for cls in list(classes):
            for tok in app_identity_tokens("", cls):
                units.update(token_to_units.get(tok, ()))
        return units

    def on_visible_windows_changed(self, items: Any) -> None:
        """Update set of currently visible on-screen window PIDs/classes (for side-by-side guard)."""
        pids, classes = self._parse_window_items(items)
        if pids == self.visible_pids and classes == self.visible_window_classes:
            return
        self.visible_pids = pids
        self.visible_window_classes = classes
        if self.paused or not self.effective_config.skip_visible_windows:
            return
        self._postpone_streaks.clear()
        vis_units = self._visible_window_units()
        for unit_name in sorted(vis_units):
            if self._is_unit_frozen_live(unit_name):
                self._cancel_timer(unit_name)
                self._thaw_unit(unit_name, reason="became_visible")
        if self._has_focus_event:
            self._reconcile_background_units()

    def on_monitor_state_changed(
        self,
        other_monitor_full: Any,
        fullscreen_classes: list[str] | set[str],
    ) -> None:
        """Update multi-monitor top fullscreen/maximized windows and active fullscreen classes."""
        pids, classes = self._parse_window_items(other_monitor_full)
        norm_fs = {
            str(c).strip().lower() for c in fullscreen_classes if str(c).strip()
        }
        if (
            pids == self.other_monitor_fullscreen_pids
            and classes == self.other_monitor_fullscreen_classes
            and norm_fs == self.visible_fullscreen_classes
        ):
            return
        self.other_monitor_fullscreen_pids = pids
        self.other_monitor_fullscreen_classes = classes
        self.visible_fullscreen_classes = norm_fs
        self._postpone_streaks.clear()
        if self.paused:
            return
        if self.effective_config.keep_other_monitor_fullscreen:
            other_units = self._other_monitor_fullscreen_units()
            for unit_name in sorted(other_units):
                if self._is_unit_frozen_live(unit_name):
                    self._cancel_timer(unit_name)
                    self._thaw_unit(unit_name, reason="other_monitor_fullscreen")
        if self._has_focus_event:
            self._reconcile_background_units()

    def _other_monitor_fullscreen_units(self) -> set[str]:
        return self._resolve_units_for_pids_and_classes(
            self.other_monitor_fullscreen_pids,
            self.other_monitor_fullscreen_classes,
        )

    def on_focus_changed(self, pid: int, resource_class: str, is_fullscreen: bool) -> None:
        cleaned_class = resource_class.strip()
        primary_unit: str | None = None

        self._postpone_streaks.clear()
        if pid > 0:
            if cleaned_class:
                self.tracked_windows[pid] = cleaned_class
            primary_unit = self.backend.get_unit_by_pid(pid)

        focus_pool: set[str] | None = None
        if primary_unit or cleaned_class:
            focus_pool = (
                set(self.backend.list_running_scopes())
                | set(self.frozen_units)
                | set(self.dry_run_frozen_units)
                | {k for k in self._pending_timers if k != self.FULLSCREEN_TIMER_KEY}
            )
            resolved_units = self._matching_app_units(primary_unit, cleaned_class, pool=focus_pool)
        else:
            resolved_units = []
        # Also catch tracked/frozen units whose recorded class exactly matches cleaned_class
        if cleaned_class and focus_pool is not None:
            cls_lower = cleaned_class.lower()
            cls_tokens = app_identity_tokens("", cleaned_class)
            resolved_set = set(resolved_units)
            unit_to_tracked_cls: dict[str, str] | None = None
            for candidate in sorted(focus_pool):
                if candidate in resolved_set or is_denylisted(candidate):
                    continue
                cand_cls = self._unit_classes.get(candidate)
                if not cand_cls:
                    if unit_to_tracked_cls is None:
                        unit_to_tracked_cls = {}
                        for t_pid, t_cls in self.tracked_windows.items():
                            if t_cls:
                                t_u = self.backend.get_unit_by_pid(t_pid)
                                if t_u and t_u not in unit_to_tracked_cls:
                                    unit_to_tracked_cls[t_u] = t_cls
                    cand_cls = unit_to_tracked_cls.get(candidate) or extract_scope_slug(candidate)
                    if candidate in unit_to_tracked_cls:
                        self._unit_classes[candidate] = cand_cls
                if cand_cls.lower() == cls_lower or (
                    cls_tokens and (cls_tokens & app_identity_tokens(candidate, cand_cls))
                ):
                    resolved_units.append(candidate)
                    resolved_set.add(candidate)
            resolved_units = sorted(resolved_set)

        resolved_unit: str | None = (
            primary_unit if primary_unit else (resolved_units[0] if resolved_units else None)
        )

        # IMMEDIATE THAW: never keep any sibling unit of the newly focused app frozen.
        for unit in resolved_units:
            if cleaned_class:
                self._unit_classes[unit] = cleaned_class
            self._cancel_timer(unit)
            self.postponed_units.pop(unit, None)
            self._activity_baselines.pop(unit, None)
            if self._is_unit_frozen_live(unit):
                self._thaw_unit(unit, reason="focus_gained")

        self.focused_pid = pid if pid > 0 else None
        self.focused_class = cleaned_class
        self.focused_unit = resolved_unit
        self.focused_units = set(resolved_units)
        self.focused_is_fullscreen = bool(is_fullscreen)
        self._has_focus_event = True

        LOGGER.debug(
            "Focus changed: pid=%s class=%r unit=%s fullscreen=%s profile=%s mode=%s paused=%s",
            self.focused_pid,
            self.focused_class,
            self.focused_unit,
            self.focused_is_fullscreen,
            self.active_profile_name,
            self.effective_config.trigger_mode,
            self.paused,
        )

        if self.paused:
            return

        self._reconcile_background_units()

    def _is_fullscreen_trigger_active(self) -> bool:
        if self.paused:
            return False
        allowlist = self.effective_allowlist
        if self.focused_is_fullscreen and self.focused_class:
            if not is_allowlisted(self.focused_class, allowlist):
                return True
        for fs_cls in self.visible_fullscreen_classes:
            if fs_cls and not is_allowlisted(fs_cls, allowlist):
                return True
        return False

    def _capture_activity_baseline(self, unit_name: str) -> None:
        if not self.effective_config.skip_if_busy:
            return
        if isinstance(self.activity_inspector, LinuxActivityInspector):
            snap = self.activity_inspector.snapshot_unit(unit_name, check_downloads=False)
        else:
            snap = self.activity_inspector.snapshot_unit(unit_name)
        if snap is not None:
            self._activity_baselines[unit_name] = snap

    def _retry_delay_seconds(self, unit_name: str = "", resource_class: str = "") -> int:
        if unit_name and self.postponed_units.get(unit_name, "").startswith("refreshing "):
            return 1
        base = self._effective_unit_delay(unit_name, resource_class) if unit_name else self.effective_config.debounce_seconds
        streak = self._postpone_streaks.get(unit_name, 0) if unit_name else 0
        return min(60, max(base, 5) * (2 ** min(streak, 4)))

    def _effective_unit_mode(self, unit_name: str, resource_class: str = "") -> str:
        cls = resource_class or self._resolve_unit_class(unit_name)
        return self.effective_config.get_app_mode(cls, unit_name)

    def _effective_unit_delay(self, unit_name: str, resource_class: str = "") -> int:
        cls = resource_class or self._resolve_unit_class(unit_name)
        return self.effective_config.get_app_delay(cls, unit_name)

    def _open_window_units(self) -> set[str]:
        pids = set(self.tracked_windows) | set(self.visible_pids)
        classes = set(self.visible_window_classes)
        for p, cls in self._tracked_window_entries.values():
            if p > 0:
                pids.add(p)
            if cls:
                classes.add(cls)
        return self._resolve_units_for_pids_and_classes(pids, classes)

    def _visible_window_units(self) -> set[str]:
        return self._resolve_units_for_pids_and_classes(
            self.visible_pids,
            self.visible_window_classes,
        )

    def _reconcile_background_units(self) -> None:
        """Evaluate every allowlisted background unit using its effective mode & delay."""
        fs_active = self._is_fullscreen_trigger_active()
        candidates = self._collect_candidate_scopes()
        self._prune_stale_unit_state(set(candidates.keys()))
        self._cancel_timer(self.FULLSCREEN_TIMER_KEY)

        # Thaw any fullscreen-mode unit immediately when fullscreen is no longer active.
        if not fs_active:
            tracked = (
                set(self.frozen_units)
                | set(self.dry_run_frozen_units)
                | set(self.postponed_units)
                | set(self._pending_timers)
            )
            for unit_name in sorted(tracked):
                if unit_name == self.FULLSCREEN_TIMER_KEY:
                    continue
                cls = candidates.get(unit_name) or self._resolve_unit_class(unit_name)
                if self._effective_unit_mode(unit_name, cls) == "fullscreen":
                    self._cancel_timer(unit_name)
                    self.postponed_units.pop(unit_name, None)
                    self._activity_baselines.pop(unit_name, None)
                    if unit_name in self.frozen_units or unit_name in self.dry_run_frozen_units:
                        self._thaw_unit(unit_name, reason="fullscreen_exited")

        for unit_name, cls in candidates.items():
            if self._is_focused_unit(unit_name):
                continue
            unit_mode = self._effective_unit_mode(unit_name, cls)
            if unit_mode == "fullscreen" and not fs_active:
                continue
            if unit_name in self.frozen_units or unit_name in self.dry_run_frozen_units:
                continue
            if unit_name in self._pending_timers:
                continue
            self._capture_activity_baseline(unit_name)
            unit_delay = self._effective_unit_delay(unit_name, cls)
            reason = f"fullscreen:{self.focused_class}" if unit_mode == "fullscreen" else "unfocused"
            LOGGER.info(
                "Scheduling %s freeze for %s (class=%s) in %ds",
                unit_mode,
                unit_name,
                cls,
                unit_delay,
            )
            self._schedule_timer(
                unit_name,
                unit_delay,
                lambda u=unit_name, c=cls, r=reason: self._execute_single_freeze(u, c, reason=r),
            )

    def _collect_candidate_scopes(self) -> dict[str, str]:
        """Resolve all known allowlisted background app units from KWin windows and systemd."""
        candidates: dict[str, str] = {}
        stale_entry_keys: list[str] = []
        stale_legacy_pids: list[int] = []

        running_scopes = self.backend.list_running_scopes()
        running_pool = set(running_scopes)
        seen_entry_pids: set[int] = set()
        for win_key, (pid, cls) in list(self._tracked_window_entries.items()):
            if pid > 0:
                seen_entry_pids.add(pid)
            unit = self.backend.get_unit_by_pid(pid) if pid > 0 else None
            if not unit:
                matched = self._matching_app_units(None, cls, pool=running_pool) if cls else []
                if matched:
                    for m in matched:
                        if self.is_unit_eligible(m, cls):
                            candidates[m] = cls
                elif pid > 0:
                    stale_entry_keys.append(win_key)
                continue
            if self.is_unit_eligible(unit, cls):
                candidates[unit] = cls

        for pid, cls in list(self.tracked_windows.items()):
            if pid in seen_entry_pids:
                continue
            unit = self.backend.get_unit_by_pid(pid) if pid > 0 else None
            if not unit:
                matched = self._matching_app_units(None, cls, pool=running_pool) if cls else []
                if matched:
                    for m in matched:
                        if self.is_unit_eligible(m, cls):
                            candidates[m] = cls
                elif pid > 0:
                    stale_legacy_pids.append(pid)
                continue
            if self.is_unit_eligible(unit, cls):
                candidates[unit] = cls

        if stale_entry_keys:
            removed_pids: set[int] = set()
            for key in stale_entry_keys:
                entry = self._tracked_window_entries.pop(key, None)
                if entry is not None and entry[0] > 0:
                    removed_pids.add(entry[0])
            still_present_pids = {p for p, _ in self._tracked_window_entries.values() if p > 0}
            for pid in removed_pids:
                if pid not in still_present_pids:
                    self.visible_pids.discard(pid)
            self._sync_tracked_windows_mirror()

        for pid in stale_legacy_pids:
            self.tracked_windows.pop(pid, None)
            self.visible_pids.discard(pid)

        # Also discover allowlisted app-* units started before the daemon launched.
        for scope in running_scopes:
            if scope in candidates:
                continue
            if self.is_unit_eligible(scope, ""):
                candidates[scope] = extract_scope_slug(scope)

        return candidates

    def _active_audio_units(self) -> set[str]:
        if not self.effective_config.skip_if_playing_audio:
            return set()
        if hasattr(self.audio_inspector, "get_active_audio_targets"):
            pids, app_ids = self.audio_inspector.get_active_audio_targets()
        else:
            pids, app_ids = self.audio_inspector.get_active_audio_pids(), set()
        return self._resolve_units_for_pids_and_classes(pids, app_ids)

    def _collect_inhibitor_context(self) -> tuple[dict[str, str], dict[str, str]]:
        if not self.effective_config.skip_if_inhibited:
            return {}, {}
        snap = self.inhibitor_inspector.get_inhibitors()
        if not snap.blocking_pids:
            return {}, snap.inhibited_apps
        inhibited_units: dict[str, str] = {}
        pool = (
            set(self.backend.list_running_scopes())
            | set(self.frozen_units)
            | set(self.dry_run_frozen_units)
        )
        for pid, reason in snap.blocking_pids.items():
            unit = self.backend.get_unit_by_pid(pid)
            if unit:
                inhibited_units[unit] = reason
                for sibling in self._matching_app_units(unit, pool=pool):
                    inhibited_units.setdefault(sibling, reason)
        return inhibited_units, snap.inhibited_apps

    def _find_inhibitor_reason(
        self,
        unit_name: str,
        resource_class: str,
        inhibited_units: dict[str, str],
        inhibited_apps: dict[str, str],
    ) -> str | None:
        if unit_name in inhibited_units:
            return inhibited_units[unit_name]
        for token in _candidate_tokens(unit_name, resource_class) | app_identity_tokens(unit_name, resource_class):
            if token in inhibited_apps:
                return inhibited_apps[token]
        return None

    def _execute_single_freeze(self, unit_name: str, resource_class: str, reason: str) -> None:
        self._pending_timers.pop(unit_name, None)
        if self.paused:
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return
        if self._is_focused_unit(unit_name):
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return
        unit_mode = self._effective_unit_mode(unit_name, resource_class)
        if unit_mode == "fullscreen" and not self._is_fullscreen_trigger_active():
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return
        outcome = self._freeze_if_safe(
            unit_name=unit_name,
            resource_class=resource_class,
            reason=reason,
            audio_units=None,
            inhibited_units=None,
            inhibited_apps=None,
        )
        if outcome == "postponed" and not self.paused and not self._is_focused_unit(unit_name):
            delay = self._retry_delay_seconds(unit_name, resource_class)
            self._schedule_timer(
                unit_name,
                delay,
                lambda u=unit_name, c=resource_class: self._execute_single_freeze(
                    u, c, reason=reason
                ),
            )
        else:
            self._postpone_streaks.pop(unit_name, None)

    @staticmethod
    def _postpone_reason_category(reason: str | None) -> str:
        if not reason:
            return ""
        head = reason.split("(", 1)[0].split(":", 1)[0]
        head = re.sub(r"\d+(?:\.\d+)?(?:%|\s*KB/s)?", "", head)
        return " ".join(head.lower().split())

    def _postpone_unit(
        self,
        unit_name: str,
        resource_class: str,
        guard_reason: str,
        fresh_snapshot: UnitActivitySnapshot | None = None,
    ) -> str:
        if resource_class:
            self._unit_classes[unit_name] = resource_class
        prev_reason = self.postponed_units.get(unit_name)
        same_category = (
            prev_reason is not None
            and self._postpone_reason_category(prev_reason)
            == self._postpone_reason_category(guard_reason)
        )
        if same_category:
            self._postpone_streaks[unit_name] = self._postpone_streaks.get(unit_name, 0) + 1
        else:
            self._postpone_streaks[unit_name] = 0
        self.postponed_units[unit_name] = guard_reason
        if fresh_snapshot is not None:
            self._activity_baselines[unit_name] = fresh_snapshot
        elif not (guard_reason.startswith("refreshing ") and unit_name in self._activity_baselines):
            self._capture_activity_baseline(unit_name)

        if not same_category:
            LOGGER.info(
                "Postponing freeze for %s (class=%s): %s; rechecking in %ds",
                unit_name,
                resource_class,
                guard_reason,
                self._retry_delay_seconds(unit_name, resource_class),
            )
        else:
            LOGGER.debug(
                "Still postponing %s (class=%s): %s",
                unit_name,
                resource_class,
                guard_reason,
            )
        return "postponed"

    def _freeze_if_safe(
        self,
        unit_name: str,
        resource_class: str,
        reason: str,
        audio_units: set[str] | None = None,
        inhibited_units: dict[str, str] | None = None,
        inhibited_apps: dict[str, str] | None = None,
        open_window_units: set[str] | None = None,
        visible_window_units: set[str] | None = None,
        tray_units: set[str] | None = None,
    ) -> str:
        eff = self.effective_config
        if self._is_focused_unit(unit_name):
            self.postponed_units.pop(unit_name, None)
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return "skipped"
        if unit_name in self.frozen_units or unit_name in self.dry_run_frozen_units:
            self.postponed_units.pop(unit_name, None)
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return "skipped"
        if not self.is_unit_eligible(unit_name, resource_class):
            LOGGER.debug("Skipping ineligible unit %s (class=%s)", unit_name, resource_class)
            self.postponed_units.pop(unit_name, None)
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return "skipped"
        if self.backend.get_freezer_state(unit_name).strip().lower() == "not-found":
            self.postponed_units.pop(unit_name, None)
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return "skipped"

        now_ts = time.monotonic()
        cooldown_until = self._unresponsive_cooldown_until.get(unit_name, 0.0)
        if cooldown_until > now_ts:
            return self._postpone_unit(unit_name, resource_class, "recovering from KWin ping")
        self._unresponsive_cooldown_until.pop(unit_name, None)

        ipc_cooldown_until = self._ipc_cooldown_until.get(unit_name, 0.0)
        if ipc_cooldown_until > now_ts:
            return self._postpone_unit(unit_name, resource_class, "recent IPC/tray activity")
        self._ipc_cooldown_until.pop(unit_name, None)

        if eff.keep_other_monitor_fullscreen and (
            self.other_monitor_fullscreen_pids or self.other_monitor_fullscreen_classes
        ):
            other_mon_set = self._other_monitor_fullscreen_units()
            if unit_name in other_mon_set:
                return self._postpone_unit(unit_name, resource_class, "fullscreen on other monitor")

        if eff.skip_visible_windows or reason == "post_wake_unminimized":
            vis_set = visible_window_units if visible_window_units is not None else self._visible_window_units()
            if unit_name in vis_set:
                guard_msg = (
                    "visible on screen"
                    if eff.skip_visible_windows
                    else "restored window still visible"
                )
                return self._postpone_unit(unit_name, resource_class, guard_msg)

        # Trigger all stale non-blocking guard caches concurrently in one pass so
        # staggered 2.0s/2.5s TTLs never livelock across 1s retries.
        stale_guards: list[str] = []
        if tray_units is None and (eff.skip_tray_only_apps or eff.ipc_guard_mode == "keep_awake"):
            tray_fresh_fn = getattr(self.tray_inspector, "is_cache_fresh", None)
            if callable(tray_fresh_fn) and not tray_fresh_fn():
                trig = getattr(self.tray_inspector, "trigger_refresh", None)
                if callable(trig):
                    trig()
                stale_guards.append("tray")
        if eff.skip_if_playing_audio and audio_units is None:
            audio_fresh_fn = getattr(self.audio_inspector, "is_cache_fresh", None)
            if callable(audio_fresh_fn) and not audio_fresh_fn():
                trig = getattr(self.audio_inspector, "trigger_refresh", None)
                if callable(trig):
                    trig()
                stale_guards.append("audio")
        if eff.skip_if_inhibited and (inhibited_units is None or inhibited_apps is None):
            inh_fresh_fn = getattr(self.inhibitor_inspector, "is_cache_fresh", None)
            if callable(inh_fresh_fn) and not inh_fresh_fn():
                trig = getattr(self.inhibitor_inspector, "trigger_refresh", None)
                if callable(trig):
                    trig()
                stale_guards.append("inhibitor")
        if stale_guards:
            refresh_msg = (
                f"refreshing {stale_guards[0]} guard"
                if len(stale_guards) == 1
                else "refreshing safety guards"
            )
            return self._postpone_unit(unit_name, resource_class, refresh_msg)

        # Share a single /proc/<pid>/fd walk across FUSE, keep_awake IPC, and download checks.
        shared_fd_scan: _UnitFdScan | None = None
        if eff.skip_fuse_mounts and isinstance(self.fuse_inspector, LinuxFuseMountInspector):
            has_other_fd_guard = (
                (eff.ipc_guard_mode == "keep_awake" and isinstance(self.ipc_inspector, LinuxIpcSocketInspector))
                or (eff.skip_if_busy and isinstance(self.activity_inspector, LinuxActivityInspector))
            )
            if has_other_fd_guard:
                shared_fd_scan = _scan_unit_cgroup_fds(
                    self.fuse_inspector.backend,
                    unit_name,
                    cgroup_root=self.fuse_inspector.cgroup_root,
                    proc_root=self.fuse_inspector.proc_root,
                    max_fds_per_pid=self.fuse_inspector.max_fds_per_pid,
                )

        if eff.skip_fuse_mounts:
            if shared_fd_scan is not None:
                hosts_fuse = self.fuse_inspector.unit_hosts_fuse_mount(unit_name, fd_scan=shared_fd_scan)
            else:
                hosts_fuse = self.fuse_inspector.unit_hosts_fuse_mount(unit_name)
            if hosts_fuse:
                return self._postpone_unit(
                    unit_name, resource_class, "hosts active FUSE mount (AppImage/FUSE)"
                )

        resolved_tray: set[str] | None = tray_units
        if resolved_tray is None and (eff.skip_tray_only_apps or eff.ipc_guard_mode == "keep_awake"):
            t_set, t_avail = self._tray_units()
            resolved_tray = t_set if t_avail else None

        if eff.skip_tray_only_apps and self._has_focus_event:
            open_set = open_window_units if open_window_units is not None else self._open_window_units()
            if resolved_tray is not None:
                if unit_name not in open_set and unit_name in resolved_tray:
                    return self._postpone_unit(unit_name, resource_class, "closed to system tray")
            elif self.tracked_windows and open_set and unit_name not in open_set:
                return self._postpone_unit(unit_name, resource_class, "closed to system tray")

        if eff.ipc_guard_mode == "keep_awake":
            if resolved_tray is None:
                return self._postpone_unit(
                    unit_name, resource_class, "tray watcher unavailable (keep awake)"
                )
            if unit_name in resolved_tray:
                return self._postpone_unit(unit_name, resource_class, "tray app (keep awake)")
            if shared_fd_scan is not None and isinstance(self.ipc_inspector, LinuxIpcSocketInspector):
                svc_reason = self.ipc_inspector.unit_has_listening_service(unit_name, fd_scan=shared_fd_scan)
            else:
                svc_reason = self.ipc_inspector.unit_has_listening_service(unit_name)
            if svc_reason:
                return self._postpone_unit(unit_name, resource_class, f"background service ({svc_reason})")

        if eff.skip_if_playing_audio:
            resolved_audio = audio_units if audio_units is not None else self._active_audio_units()
            if unit_name in resolved_audio:
                return self._postpone_unit(unit_name, resource_class, "active audio stream")

        if eff.skip_if_inhibited:
            if inhibited_units is None or inhibited_apps is None:
                resolved_inh_units, resolved_inh_apps = self._collect_inhibitor_context()
            else:
                resolved_inh_units, resolved_inh_apps = inhibited_units, inhibited_apps
            inh_reason = self._find_inhibitor_reason(
                unit_name, resource_class, resolved_inh_units, resolved_inh_apps
            )
            if inh_reason:
                return self._postpone_unit(unit_name, resource_class, inh_reason)

        if eff.skip_if_busy:
            before = self._activity_baselines.get(unit_name)
            if shared_fd_scan is not None and isinstance(self.activity_inspector, LinuxActivityInspector):
                after = self.activity_inspector.snapshot_unit(unit_name, fd_scan=shared_fd_scan)
            else:
                after = self.activity_inspector.snapshot_unit(unit_name)
            if after is not None:
                if after.active_download_files:
                    return self._postpone_unit(
                        unit_name,
                        resource_class,
                        f"active download ({after.active_download_files[0]})",
                        fresh_snapshot=after,
                    )
                if before is None or (after.timestamp - before.timestamp) < 0.25:
                    return self._postpone_unit(
                        unit_name,
                        resource_class,
                        "collecting activity baseline",
                        fresh_snapshot=after,
                    )
            busy_reason = evaluate_activity_busy(
                before,
                after,
                busy_cpu_percent=eff.busy_cpu_percent,
                busy_io_write_kbps=eff.busy_io_write_kbps,
            )
            if busy_reason:
                return self._postpone_unit(
                    unit_name, resource_class, busy_reason, fresh_snapshot=after
                )

        if not self.backend.can_freeze(unit_name):
            LOGGER.warning("Skipping %s: systemd reports CanFreeze=no", unit_name)
            self.postponed_units.pop(unit_name, None)
            self._activity_baselines.pop(unit_name, None)
            self._postpone_streaks.pop(unit_name, None)
            return "skipped"

        if resource_class:
            self._unit_classes[unit_name] = resource_class
        self.postponed_units.pop(unit_name, None)
        self._activity_baselines.pop(unit_name, None)
        self._postpone_streaks.pop(unit_name, None)

        if eff.dry_run:
            self.dry_run_frozen_units.add(unit_name)
            LOGGER.info(
                "[DRY-RUN] Would freeze %s (class=%s, reason=%s)",
                unit_name,
                resource_class,
                reason,
            )
            return "frozen"

        # Persist intent before freezing so SIGKILL/crash leaves unit recoverable.
        self.frozen_units.add(unit_name)
        try:
            self.state_store.save(self.frozen_units)
        except OSError as exc:
            self.frozen_units.discard(unit_name)
            LOGGER.error("Failed to persist freeze state for %s before freezing: %s", unit_name, exc)
            return "failed"
        try:
            self.backend.freeze_unit(unit_name)
        except Exception as exc:
            LOGGER.error("Failed to freeze %s via systemd: %s", unit_name, exc)
            live_state = self.backend.get_freezer_state(unit_name).strip().lower()
            if live_state in self._FROZEN_SYSTEMD_STATES or live_state == "unknown":
                self._thaw_unit(unit_name, reason="freeze_error_rollback")
            else:
                self.frozen_units.discard(unit_name)
                try:
                    self.state_store.save(self.frozen_units)
                except OSError as save_exc:
                    LOGGER.warning(
                        "Failed to update state store after freeze failure for %s: %s",
                        unit_name,
                        save_exc,
                    )
            return "failed"

        inv_fn = getattr(self.ipc_inspector, "invalidate_unit", None)
        if callable(inv_fn):
            inv_fn(unit_name)
        if eff.monitor_stats:
            self.resource_monitor.note_frozen(unit_name, resource_class=resource_class)
        self._notify_state_change()
        LOGGER.info("Froze %s (class=%s, reason=%s)", unit_name, resource_class, reason)
        return "frozen"

    def _thaw_unit(self, unit_name: str, reason: str) -> bool:
        self.postponed_units.pop(unit_name, None)
        self._activity_baselines.pop(unit_name, None)
        self._postpone_streaks.pop(unit_name, None)

        if self.effective_config.dry_run and unit_name not in self.frozen_units:
            if unit_name in self.dry_run_frozen_units:
                self.dry_run_frozen_units.discard(unit_name)
                LOGGER.info("[DRY-RUN] Would thaw %s (reason=%s)", unit_name, reason)
                return True
            live_state = self.backend.get_freezer_state(unit_name).strip().lower()
            if live_state not in self._FROZEN_SYSTEMD_STATES:
                return False

        try:
            self.backend.thaw_unit(unit_name)
            LOGGER.info("Thawed %s (reason=%s)", unit_name, reason)
        except Exception as exc:
            state = self.backend.get_freezer_state(unit_name).strip().lower()
            if state in self._FROZEN_SYSTEMD_STATES or state == "unknown":
                LOGGER.error(
                    "ThawUnit(%s) failed while unit state=%s: %s",
                    unit_name,
                    state,
                    exc,
                )
                return False
            LOGGER.warning("ThawUnit(%s) reported error (unit may have exited): %s", unit_name, exc)

        self.frozen_units.discard(unit_name)
        self.dry_run_frozen_units.discard(unit_name)
        inv_fn = getattr(self.ipc_inspector, "invalidate_unit", None)
        if callable(inv_fn):
            inv_fn(unit_name)
        try:
            self.state_store.save(self.frozen_units)
        except OSError as exc:
            LOGGER.warning("Failed to persist thawed state for %s: %s", unit_name, exc)
        self.resource_monitor.note_thawed(unit_name)
        self._notify_state_change()
        return True

    def _resolve_unit_class(self, unit_name: str) -> str:
        cached = self._unit_classes.get(unit_name)
        if cached:
            return cached
        for pid, cls in self.tracked_windows.items():
            if self.backend.get_unit_by_pid(pid) == unit_name and cls:
                self._unit_classes[unit_name] = cls
                return cls
        return extract_scope_slug(unit_name)

    def _collect_monitored_unit_states(self) -> dict[str, tuple[str, str]]:
        """Return {unit_name: (resource_class, state)} for all running/frozen allowlisted units."""
        states: dict[str, tuple[str, str]] = {}
        candidates = self._collect_candidate_scopes()
        for unit_name, cls in candidates.items():
            if unit_name in self.frozen_units:
                st = "frozen"
            elif unit_name in self.dry_run_frozen_units:
                st = "dry_run"
            elif self._is_focused_unit(unit_name):
                st = "focused"
            elif unit_name in self.postponed_units:
                st = "postponed"
            else:
                st = "active"
            states[unit_name] = (cls, st)
        vanished: list[str] = []
        for unit_name in list(self.frozen_units):
            if unit_name not in states:
                if self.backend.get_freezer_state(unit_name).strip().lower() == "not-found":
                    vanished.append(unit_name)
                else:
                    states[unit_name] = (self._resolve_unit_class(unit_name), "frozen")
        if vanished:
            inv_fn = getattr(self.ipc_inspector, "invalidate_unit", None)
            for unit_name in vanished:
                self.frozen_units.discard(unit_name)
                if callable(inv_fn):
                    inv_fn(unit_name)
                self.resource_monitor.note_thawed(unit_name)
            self.state_store.save(self.frozen_units)
        return states

    def sample_resources(self, *, now: float | None = None) -> None:
        if not self.effective_config.monitor_stats:
            return
        states = self._collect_monitored_unit_states()
        self._prune_stale_unit_state(set(states.keys()), now_ts=now)
        self.resource_monitor.sample(states, now=now)

    def reset_monitor_stats(self) -> bool:
        self.resource_monitor.reset_counters()
        return True

    def thaw_unit_by_name(self, unit_name: str, reason: str = "manual_single") -> bool:
        """Cancel any pending timer and thaw a single unit cleanly."""
        unit = unit_name.strip()
        if not unit:
            return False
        self._cancel_timer(unit)
        if unit in self.frozen_units or unit in self.dry_run_frozen_units:
            return self._thaw_unit(unit, reason=reason)
        if unit in self.postponed_units:
            self.postponed_units.pop(unit, None)
            self._activity_baselines.pop(unit, None)
            self._postpone_streaks.pop(unit, None)
            return True
        if not (is_freezable_app_unit_type(unit) and unit.lower().startswith("app-")):
            return False
        if unit in self.state_store.load():
            return self._thaw_unit(unit, reason=reason)
        if self.backend.get_freezer_state(unit).strip().lower() in self._FROZEN_SYSTEMD_STATES:
            return self._thaw_unit(unit, reason=reason)
        return False

    def freeze_now(self) -> dict[str, Any]:
        """Immediately freeze all currently eligible apps matching the active trigger_mode."""
        eff = self.effective_config
        if self.paused:
            return {
                "ok": False,
                "reason": "paused",
                "frozen": [],
                "postponed": {},
                "dry_run": eff.dry_run,
            }
        if not self._has_focus_event:
            return {
                "ok": False,
                "reason": "awaiting_focus_sync",
                "frozen": [],
                "postponed": {},
                "dry_run": eff.dry_run,
            }

        fs_active = self._is_fullscreen_trigger_active()
        candidates = self._collect_candidate_scopes()
        eligible_now = [
            (u, c, self._effective_unit_mode(u, c))
            for u, c in sorted(candidates.items())
            if not self._is_focused_unit(u)
            and u not in self.frozen_units
            and u not in self.dry_run_frozen_units
        ]
        matching = [(u, c, m) for u, c, m in eligible_now if m == "unfocused" or fs_active]
        if not matching and eff.trigger_mode == "fullscreen" and not fs_active:
            has_unfocused_override = any(m == "unfocused" for _, m in eff.app_modes)
            if not has_unfocused_override:
                return {
                    "ok": False,
                    "reason": "not_fullscreen",
                    "frozen": [],
                    "postponed": {},
                    "dry_run": eff.dry_run,
                }

        audio_fresh_fn = getattr(self.audio_inspector, "is_cache_fresh", None)
        audio_units = (
            self._active_audio_units()
            if not (callable(audio_fresh_fn) and not audio_fresh_fn())
            else None
        )
        inh_fresh_fn = getattr(self.inhibitor_inspector, "is_cache_fresh", None)
        if callable(inh_fresh_fn) and not inh_fresh_fn():
            inhibited_units, inhibited_apps = None, None
        else:
            inhibited_units, inhibited_apps = self._collect_inhibitor_context()
        open_units = self._open_window_units()
        visible_units = self._visible_window_units() if eff.skip_visible_windows else set()
        tray_fresh_fn = getattr(self.tray_inspector, "is_cache_fresh", None)
        if callable(tray_fresh_fn) and not tray_fresh_fn():
            tray_units_arg: set[str] | None = None
        else:
            tray_units, tray_avail = self._tray_units()
            tray_units_arg = tray_units if tray_avail else None

        frozen_now: list[str] = []
        postponed_now: dict[str, str] = {}

        for unit_name, cls, unit_mode in matching:
            self._cancel_timer(unit_name)
            outcome = self._freeze_if_safe(
                unit_name=unit_name,
                resource_class=cls,
                reason=f"manual_now:{unit_mode}",
                audio_units=audio_units,
                inhibited_units=inhibited_units,
                inhibited_apps=inhibited_apps,
                open_window_units=open_units,
                visible_window_units=visible_units,
                tray_units=tray_units_arg,
            )
            if outcome == "frozen":
                frozen_now.append(unit_name)
            elif outcome == "postponed":
                postponed_now[unit_name] = self.postponed_units.get(unit_name, "postponed")
                retry_reason = f"fullscreen:{self.focused_class}" if unit_mode == "fullscreen" else "unfocused"
                delay = self._retry_delay_seconds(unit_name, cls)
                self._schedule_timer(
                    unit_name,
                    delay,
                    lambda u=unit_name, c=cls, r=retry_reason: self._execute_single_freeze(
                        u, c, reason=r
                    ),
                )

        return {
            "ok": True,
            "reason": "ok",
            "frozen": frozen_now,
            "postponed": postponed_now,
            "dry_run": eff.dry_run,
        }

    def thaw_all(self, reason: str = "manual") -> list[str]:
        """Cancel all pending timers and thaw every tracked unit."""
        for key in list(self._pending_timers):
            self._cancel_timer(key)
        self.postponed_units.clear()
        self._activity_baselines.clear()
        self._postpone_streaks.clear()

        thawed: list[str] = []

        persisted = self.state_store.load()
        real_targets = sorted(self.frozen_units | persisted)
        for unit_name in real_targets:
            if self._thaw_unit(unit_name, reason=reason):
                thawed.append(unit_name)
            else:
                live_state = self.backend.get_freezer_state(unit_name).strip().lower()
                if live_state in self._FROZEN_SYSTEMD_STATES or live_state == "unknown":
                    self.frozen_units.add(unit_name)
                else:
                    self.frozen_units.discard(unit_name)

        if self.dry_run_frozen_units:
            for unit_name in sorted(self.dry_run_frozen_units):
                LOGGER.info("[DRY-RUN] Would thaw %s (reason=%s)", unit_name, reason)
                thawed.append(unit_name)
            self.dry_run_frozen_units.clear()

        try:
            if self.frozen_units:
                self.state_store.save(self.frozen_units)
            else:
                self.state_store.clear()
        except OSError as exc:
            LOGGER.warning("Failed to update state store after thaw_all: %s", exc)
        return thawed

    def toggle_paused(self) -> bool:
        self.paused = not self.paused
        self._notify_state_change()
        if self.paused:
            LOGGER.info("Automatic freezing PAUSED; thawing all tracked units")
            self.thaw_all("paused")
        else:
            LOGGER.info("Automatic freezing RESUMED")
            if self._has_focus_event:
                self._reconcile_background_units()
        return self.paused

    def get_status(self) -> dict[str, Any]:
        eff = self.effective_config
        frozen_details = []
        unit_classes: dict[str, str] = {}
        for unit_name in sorted(self.frozen_units):
            ucls = self._resolve_unit_class(unit_name)
            unit_classes[unit_name] = ucls
            frozen_details.append(
                {
                    "unit": unit_name,
                    "freezer_state": self.backend.get_freezer_state(unit_name),
                    "resource_class": ucls,
                }
            )
        for unit_name in sorted(self.postponed_units.keys() | self.dry_run_frozen_units):
            unit_classes.setdefault(unit_name, self._resolve_unit_class(unit_name))

        monitor_payload = (
            self.resource_monitor.snapshot(self._collect_monitored_unit_states(), enabled=True)
            if eff.monitor_stats
            else {"enabled": False}
        )

        return {
            "paused": self.paused,
            "dry_run": eff.dry_run,
            "trigger_mode": eff.trigger_mode,
            "debounce_seconds": eff.debounce_seconds,
            "skip_if_playing_audio": eff.skip_if_playing_audio,
            "skip_if_busy": eff.skip_if_busy,
            "busy_cpu_percent": eff.busy_cpu_percent,
            "busy_io_write_kbps": eff.busy_io_write_kbps,
            "skip_if_inhibited": eff.skip_if_inhibited,
            "skip_tray_only_apps": eff.skip_tray_only_apps,
            "skip_visible_windows": eff.skip_visible_windows,
            "keep_other_monitor_fullscreen": eff.keep_other_monitor_fullscreen,
            "skip_fuse_mounts": eff.skip_fuse_mounts,
            "ipc_guard_mode": eff.ipc_guard_mode,
            "monitor_stats": eff.monitor_stats,
            "monitor_prompted": self.config.monitor_prompted,
            "active_profile": self.active_profile_name,
            "configured_profile": self.config.active_profile,
            "auto_power_profiles": self.config.auto_power_profiles,
            "ac_profile": self.config.ac_profile,
            "battery_profile": self.config.battery_profile,
            "available_profiles": {
                name: prof.to_dict() for name, prof in sorted(self.config.all_profiles().items())
            },
            "power": {
                "has_battery": self.power_state.has_battery,
                "on_battery": self.power_state.on_battery,
                "source": self.power_state.source,
            },
            "allowlist": list(self.config.allowlist),
            "app_modes": dict(self.config.app_modes),
            "app_delays": dict(self.config.app_delays),
            "extra_allowlist": list(self.extra_allowlist),
            "effective_allowlist": list(self.effective_allowlist),
            "focused": {
                "pid": self.focused_pid,
                "resource_class": self.focused_class,
                "unit": self.focused_unit,
                "is_fullscreen": self.focused_is_fullscreen,
            },
            "frozen_units": frozen_details,
            "dry_run_frozen_units": sorted(self.dry_run_frozen_units),
            "postponed_units": dict(sorted(self.postponed_units.items())),
            "pending_timers": sorted(self._pending_timers.keys()),
            "unit_classes": unit_classes,
            "tracked_classes": sorted(set(self.tracked_windows.values())),
            "tray_units": sorted(self._tray_units()[0]),
            "state_file": str(self.state_store.path),
            "monitor": monitor_payload,
        }

    def _schedule_timer(self, key: str, delay_seconds: int, callback: Callable[[], None]) -> None:
        self._cancel_timer(key)
        handle = self.scheduler.schedule(delay_seconds, callback)
        self._pending_timers[key] = handle

    def _cancel_timer(self, key: str) -> None:
        handle = self._pending_timers.pop(key, None)
        if handle is not None:
            self.scheduler.cancel(handle)
