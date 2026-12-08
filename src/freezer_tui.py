# SPDX-License-Identifier: GPL-3.0-or-later
"""Modern interactive TUI and KDE kdialog app picker for FreezerCTL."""

from __future__ import annotations

import curses
import dataclasses
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

from freezer_core import (
    DEFAULT_PROFILES,
    PER_APP_DELAY_PRESETS,
    Config,
    extract_scope_slug,
    is_denylisted,
    load_config,
)
from freezer_doctor import (
    DoctorReport,
    _default_daemon_status,
    reload_kwin_script_action,
    restart_daemon_action,
    run_doctor,
)
from freezer_icons import (
    TerminalCapabilities,
    TerminalImageRenderer,
    detect_terminal_capabilities,
)
from freezer_monitor import (
    format_bytes,
    format_cycles,
    format_duration,
    render_braille_graph,
    run_resource_monitor_view,
)
from freezer_themes import (
    DEFAULT_THEME_NAME,
    ThemeSpec,
    default_themes_dir,
    get_theme_spec,
    list_themes,
)

DESKTOP_SKIP_CATEGORIES = frozenset({"ConsoleOnly", "Settings", "Screensaver"})
DEBOUNCE_PRESETS = (3, 5, 10, 15)
TOAST_TTL_SECONDS = 4.0

# Big 3-line banner split into ("Freezer", "CTL") for two-tone coloring.
BANNER_LEFT = (
    "█▀▀ █▀█ █▀▀ █▀▀ ▀▀█ █▀▀ █▀█",
    "█▀  █▀▄ █▀▀ █▀▀ ▄▀  █▀▀ █▀▄",
    "▀   ▀ ▀ ▀▀▀ ▀▀▀ ▀▀▀ ▀▀▀ ▀ ▀",
)
BANNER_RIGHT = (
    "█▀▀ ▀█▀ █  ",
    "█    █  █  ",
    "▀▀▀  ▀  ▀▀▀",
)


@dataclasses.dataclass(frozen=True)
class SelectableApp:
    resource_class: str
    display_name: str
    running: bool = False
    selected: bool = False
    icon_name: str = ""
    has_tray: bool = False
    is_autostart: bool = False


@dataclasses.dataclass(frozen=True)
class TrackedUnitItem:
    unit: str
    resource_class: str
    display_name: str
    icon_name: str
    kind: str  # "frozen" | "dry_run" | "postponed"
    detail: str  # FreezerState or postpone reason
    units: tuple[str, ...] = ()
    process_count: int = 1

    @property
    def all_units(self) -> tuple[str, ...]:
        return self.units if self.units else (self.unit,)


def display_width(text: str) -> int:
    """Estimate terminal cell display width accounting for wide emojis & combining marks."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch) or ch == "\ufe0f":
            continue
        code = ord(ch)
        if (
            unicodedata.east_asian_width(ch) in ("W", "F")
            or 0x1F300 <= code <= 0x1FAFF
            or code in (0x231B, 0x23F3, 0x26A0, 0x26A1, 0x2744)
        ):
            width += 2
        else:
            width += 1
    return width


def cycle_debounce_seconds(current: int) -> int:
    """Cycle global debounce delay cleanly through 3s -> 5s -> 10s -> 15s -> 3s."""
    for preset in DEBOUNCE_PRESETS:
        if preset > current:
            return preset
    return DEBOUNCE_PRESETS[0]


def cycle_app_mode(current: str) -> str:
    """Cycle per-app mode override: default ('') -> fullscreen -> unfocused -> default."""
    cur = current.strip().lower()
    if cur == "":
        return "fullscreen"
    if cur == "fullscreen":
        return "unfocused"
    return ""


def cycle_app_delay(current: int | None) -> int | None:
    """Cycle per-app delay override: default (None) -> 3 -> 5 -> 10 -> 15 -> 30 -> default."""
    if current is None:
        return PER_APP_DELAY_PRESETS[0]
    for preset in PER_APP_DELAY_PRESETS:
        if preset > current:
            return preset
    return None


def cycle_ipc_guard_mode(current: str) -> str:
    """Cycle minimized tray & IPC guard: wake -> keep_awake -> off -> wake."""
    cur = current.strip().lower()
    if cur == "wake":
        return "keep_awake"
    if cur == "keep_awake":
        return "off"
    return "wake"


def format_ipc_guard_badge(mode: str) -> str:
    cur = mode.strip().lower()
    if cur == "keep_awake":
        return "KEEP AWAKE"
    if cur == "off":
        return "OFF"
    return "SMART WAKE"



def format_friendly_app_name(
    resource_class: str,
    desktop_map: dict[str, tuple[str, str]],
) -> str:
    """Resolve an app class (including reverse-DNS IDs) to a short human-readable name."""
    raw = resource_class.strip()
    if not raw:
        return ""
    low = raw.lower()

    if low in desktop_map:
        return desktop_map[low][0]

    for dcls, (dname, _) in desktop_map.items():
        if dcls.endswith(f".{low}") or low.endswith(f".{dcls}"):
            return dname

    short = raw.rsplit(".", 1)[-1] if "." in raw else raw
    if short.lower().endswith("_app"):
        short = short[:-4]
    elif short.lower().endswith("-app"):
        short = short[:-4]
    short = short.replace("_", " ").replace("-", " ").strip()
    return short or raw


def compute_scroll_window(
    total: int,
    cursor: int,
    scroll: int,
    viewport_height: int,
) -> tuple[int, int]:
    """Clamp cursor and adjust scroll offset so cursor stays inside the viewport."""
    if total <= 0 or viewport_height <= 0:
        return 0, 0
    clamped_cursor = max(0, min(cursor, total - 1))
    max_scroll = max(0, total - viewport_height)
    new_scroll = max(0, min(scroll, max_scroll))
    if clamped_cursor < new_scroll:
        new_scroll = clamped_cursor
    elif clamped_cursor >= new_scroll + viewport_height:
        new_scroll = clamped_cursor - viewport_height + 1
    return clamped_cursor, new_scroll


def _default_desktop_dirs() -> list[Path]:
    return [
        Path.home() / ".local/share/applications",
        Path.home() / ".local/share/flatpak/exports/share/applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        Path("/usr/share/applications"),
    ]


def _normalize_app_class(desktop_stem: str, wmclass: str) -> str:
    candidate = (wmclass or desktop_stem).strip().lower()
    if not candidate:
        return ""
    return candidate


def _scan_desktop_entries(
    desktop_dirs: list[Path] | None = None,
) -> dict[str, tuple[str, str]]:
    """Scan .desktop files -> {resource_class: (display_name, icon_name)}."""
    entries: dict[str, tuple[str, str]] = {}
    seen_files: set[str] = set()

    for d in desktop_dirs if desktop_dirs is not None else _default_desktop_dirs():
        if not d.exists():
            continue
        for desktop_file in sorted(d.glob("*.desktop")):
            if desktop_file.name in seen_files:
                continue
            seen_files.add(desktop_file.name)

            name = ""
            wmclass = ""
            icon_name = ""
            nodisplay = False
            hidden = False
            categories: set[str] = set()
            try:
                in_entry = False
                for raw_line in desktop_file.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines():
                    line = raw_line.strip()
                    if line.startswith("["):
                        in_entry = line == "[Desktop Entry]"
                        continue
                    if not in_entry or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    if key == "Name" and not name:
                        name = val.strip()
                    elif key == "StartupWMClass":
                        wmclass = val.strip()
                    elif key == "Icon" and not icon_name:
                        icon_name = val.strip()
                    elif key == "NoDisplay" and val.strip().lower() == "true":
                        nodisplay = True
                    elif key == "Hidden" and val.strip().lower() == "true":
                        hidden = True
                    elif key == "Categories":
                        categories = {c.strip() for c in val.split(";") if c.strip()}
            except OSError:
                continue

            if nodisplay or hidden or not name:
                continue
            if categories & DESKTOP_SKIP_CATEGORIES:
                continue

            cls = _normalize_app_class(desktop_file.stem, wmclass)
            if not cls or is_denylisted("", cls):
                continue

            if cls not in entries:
                entries[cls] = (name, icon_name or desktop_file.stem)

    return entries


def discover_selectable_apps(
    current_allowlist: tuple[str, ...] | list[str],
    tracked_classes: list[str] | set[str] | None = None,
    desktop_dirs: list[Path] | None = None,
    tray_units: list[str] | set[str] | None = None,
    desktop_map: dict[str, tuple[str, str]] | None = None,
) -> list[SelectableApp]:
    """Discover installed GUI apps and currently running KWin classes eligible for freezing."""
    allow_set = {a.strip().lower() for a in current_allowlist if a.strip()}
    running_set = {c.strip().lower() for c in (tracked_classes or ()) if c.strip()}
    tray_tokens: set[str] = set()
    autostart_tokens: set[str] = set()
    for u in tray_units or ():
        u_str = str(u).strip()
        if not u_str:
            continue
        slug = extract_scope_slug(u_str).lower()
        if slug:
            tray_tokens.add(slug)
            if "." in slug:
                tray_tokens.add(slug.rsplit(".", 1)[-1])
            if "@autostart.service" in u_str.lower():
                autostart_tokens.add(slug)
                if "." in slug:
                    autostart_tokens.add(slug.rsplit(".", 1)[-1])

    if desktop_map is None:
        desktop_map = _scan_desktop_entries(desktop_dirs=desktop_dirs)
    entries: dict[str, tuple[str, bool, str]] = {}

    for cls, (name, icon_name) in desktop_map.items():
        is_running = cls in running_set or (
            "." in cls and cls.rsplit(".", 1)[-1] in running_set
        )
        entries[cls] = (name, is_running, icon_name)

    for rcls in sorted(running_set):
        if is_denylisted("", rcls):
            continue
        if rcls not in entries:
            matched_disp = format_friendly_app_name(rcls, desktop_map)
            matched_icon = rcls
            for dcls, (dname, dicon) in desktop_map.items():
                if dcls.endswith(f".{rcls}"):
                    matched_disp = dname
                    matched_icon = dicon or rcls
                    break
            entries[rcls] = (matched_disp, True, matched_icon)
        else:
            disp, _, icon_name = entries[rcls]
            entries[rcls] = (disp, True, icon_name)

    for acls in sorted(allow_set):
        if is_denylisted("", acls):
            continue
        if acls not in entries:
            entries[acls] = (format_friendly_app_name(acls, desktop_map), acls in running_set, acls)

    def _matches_tokens(cls_name: str, token_set: set[str]) -> bool:
        if not token_set:
            return False
        low = cls_name.lower()
        if low in token_set:
            return True
        if "." in low and low.rsplit(".", 1)[-1] in token_set:
            return True
        return False

    apps = [
        SelectableApp(
            resource_class=cls,
            display_name=disp,
            running=is_run,
            selected=(cls in allow_set),
            icon_name=icon,
            has_tray=_matches_tokens(cls, tray_tokens),
            is_autostart=_matches_tokens(cls, autostart_tokens),
        )
        for cls, (disp, is_run, icon) in entries.items()
    ]
    apps.sort(key=lambda a: (not a.selected, not a.running, a.display_name.lower(), a.resource_class))
    return apps


def build_tracked_unit_items(
    status: dict[str, Any],
    desktop_map: dict[str, tuple[str, str]],
) -> list[TrackedUnitItem]:
    """Convert daemon status into a structured list of frozen, dry-run, and postponed items."""
    unit_classes: dict[str, str] = dict(status.get("unit_classes") or {})

    def _lookup_meta(unit_name: str, explicit_cls: str = "") -> tuple[str, str, str]:
        raw_cls = (explicit_cls or unit_classes.get(unit_name) or extract_scope_slug(unit_name)).strip()
        low = raw_cls.lower()
        if low in desktop_map:
            disp, icon = desktop_map[low]
            return raw_cls, disp, icon or low
        for dcls, (dname, dicon) in desktop_map.items():
            if low and (dcls.endswith(f".{low}") or low.endswith(f".{dcls}")):
                return raw_cls, dname, dicon or low
        pretty = format_friendly_app_name(raw_cls, desktop_map) if raw_cls else unit_name
        return raw_cls or unit_name, pretty, low

    raw_entries: list[tuple[str, str, str, str, str, str]] = []

    for entry in status.get("frozen_units") or []:
        unit_name = str(entry.get("unit") or "")
        if not unit_name:
            continue
        ucls, disp, icon = _lookup_meta(unit_name, str(entry.get("resource_class") or ""))
        raw_entries.append(
            ("frozen", unit_name, ucls, disp, icon, str(entry.get("freezer_state") or "frozen"))
        )

    for unit_name in status.get("dry_run_frozen_units") or []:
        u_str = str(unit_name)
        if not u_str:
            continue
        ucls, disp, icon = _lookup_meta(u_str)
        raw_entries.append(("dry_run", u_str, ucls, disp, icon, "simulated dry-run freeze"))

    for unit_name, reason in (status.get("postponed_units") or {}).items():
        u_str = str(unit_name)
        if not u_str:
            continue
        ucls, disp, icon = _lookup_meta(u_str)
        raw_entries.append(("postponed", u_str, ucls, disp, icon, str(reason)))

    # Group multiple processes/scopes belonging to the same app & state into a single row (App xN).
    grouped_order: list[tuple[str, str]] = []
    grouped_meta: dict[tuple[str, str], tuple[str, str, str]] = {}
    grouped_units: dict[tuple[str, str], list[str]] = {}
    grouped_details: dict[tuple[str, str], list[str]] = {}

    for kind, unit_name, ucls, disp, icon, detail in raw_entries:
        gkey = (kind, (ucls.lower() or disp.lower()))
        if gkey not in grouped_units:
            grouped_order.append(gkey)
            grouped_meta[gkey] = (ucls, disp, icon)
            grouped_units[gkey] = []
            grouped_details[gkey] = []
        if unit_name not in grouped_units[gkey]:
            grouped_units[gkey].append(unit_name)
        if detail and detail not in grouped_details[gkey]:
            grouped_details[gkey].append(detail)

    items: list[TrackedUnitItem] = []
    for gkey in grouped_order:
        kind = gkey[0]
        ucls, disp, icon = grouped_meta[gkey]
        units_tuple = tuple(grouped_units[gkey])
        detail_str = "; ".join(grouped_details[gkey]) if grouped_details[gkey] else kind
        items.append(
            TrackedUnitItem(
                unit=units_tuple[0],
                resource_class=ucls,
                display_name=disp,
                icon_name=icon,
                kind=kind,
                detail=detail_str,
                units=units_tuple,
                process_count=len(units_tuple),
            )
        )

    return items


# ---------------------------------------------------------------------------
# Atomic TOML config editing helpers
# ---------------------------------------------------------------------------


def _atomic_write_and_validate_config(cfg_path: Path, new_text: str) -> None:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".config.",
        suffix=".toml.tmp",
        dir=str(cfg_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
            fh.flush()
            os.fsync(fh.fileno())
        load_config(tmp_path)
        os.replace(tmp_path, cfg_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _ensure_config_text(cfg_path: Path) -> str:
    if cfg_path.exists():
        return cfg_path.read_text(encoding="utf-8")
    return (
        'trigger_mode = "unfocused"\n'
        "debounce_seconds = 5\n"
        "allowlist = []\n"
        "skip_if_playing_audio = true\n"
        "skip_if_busy = true\n"
        "busy_cpu_percent = 15.0\n"
        "busy_io_write_kbps = 128.0\n"
        "skip_if_inhibited = true\n"
        "skip_tray_only_apps = true\n"
        "skip_visible_windows = false\n"
        "keep_other_monitor_fullscreen = true\n"
        "skip_fuse_mounts = true\n"
        'ipc_guard_mode = "wake"\n'
        "dry_run = true\n"
    )


_TOML_HEADER_LINE_RE = r"^\[[^\]]+\][ \t]*(?:#[^\n]*)?$"
_PROFILE_NAME_RE = re.compile(r"^[a-z0-9_.-]+$")


def _insert_into_root_toml(text: str, snippet: str) -> str:
    """Insert a root-level TOML key/block above the first [table] header if one exists."""
    m = re.search(rf"(?m){_TOML_HEADER_LINE_RE}", text)
    if m:
        before = text[: m.start()].rstrip()
        after = text[m.start() :]
        return before + "\n" + snippet.strip() + "\n\n" + after
    return text.rstrip() + "\n" + snippet.strip() + "\n"


def _replace_root_allowlist_array(text: str, replacement: str) -> tuple[str, int]:
    """Replace root-level `allowlist = [...]` safely respecting strings and `#` comments."""
    m_table = re.search(rf"(?m){_TOML_HEADER_LINE_RE}", text)
    root_end = m_table.start() if m_table else len(text)
    head = text[:root_end]
    m_start = re.search(r"(?m)^allowlist[ \t]*=[ \t]*\[", head)
    if not m_start:
        return text, 0

    i = m_start.end() - 1
    depth = 0
    in_basic = False
    in_literal = False
    in_comment = False
    escaped = False
    n = len(head)
    while i < n:
        ch = head[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
        elif in_basic:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_basic = False
        elif in_literal:
            if ch == "'":
                in_literal = False
        else:
            if ch == "#":
                in_comment = True
            elif ch == '"':
                in_basic = True
            elif ch == "'":
                in_literal = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return text[: m_start.start()] + replacement + text[i + 1 :], 1
        i += 1
    return text, 0


def _render_toml_scalar(value: bool | str | int | float) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)
    return str(value)


def _apply_app_modes_section(text: str, app_modes: dict[str, str]) -> str:
    """Replace or remove the [app_modes] TOML table cleanly."""
    cleaned = {
        k.strip().lower(): v.strip().lower()
        for k, v in app_modes.items()
        if k.strip() and v.strip().lower() in ("fullscreen", "unfocused")
    }
    without = re.sub(
        rf"(?ms)^\[app_modes\][ \t]*(?:#[^\n]*)?(?:\n.*?|\Z)(?={_TOML_HEADER_LINE_RE}|\Z)",
        "",
        text,
    ).rstrip()
    if not cleaned:
        return without + "\n"
    lines = ["[app_modes]"]
    for app_key in sorted(cleaned):
        lines.append(f"{json.dumps(app_key)} = {json.dumps(cleaned[app_key])}")
    return without + "\n\n" + "\n".join(lines) + "\n"


def _apply_app_delays_section(text: str, app_delays: dict[str, int]) -> str:
    """Replace or remove the [app_delays] TOML table cleanly."""
    cleaned = {
        k.strip().lower(): int(v)
        for k, v in app_delays.items()
        if k.strip() and not isinstance(v, bool) and isinstance(v, int) and v >= 0
    }
    without = re.sub(
        rf"(?ms)^\[app_delays\][ \t]*(?:#[^\n]*)?(?:\n.*?|\Z)(?={_TOML_HEADER_LINE_RE}|\Z)",
        "",
        text,
    ).rstrip()
    if not cleaned:
        return without + "\n"
    lines = ["[app_delays]"]
    for app_key in sorted(cleaned):
        lines.append(f"{json.dumps(app_key)} = {cleaned[app_key]}")
    return without + "\n\n" + "\n".join(lines) + "\n"


def save_profile_override(
    cfg_path: Path,
    profile_name: str,
    key: str,
    value: bool | str | int | float,
) -> None:
    """Create or update a key inside [profiles.<profile_name>] safely with validation."""
    pname = profile_name.strip().lower()
    if not pname or pname in ("default", "base"):
        set_config_key(cfg_path, key, value)
        return
    if not _PROFILE_NAME_RE.match(pname):
        raise ValueError(f"Invalid profile name: {profile_name!r}")

    text = _ensure_config_text(cfg_path)
    if text and not text.endswith("\n"):
        text += "\n"
    header = f"[profiles.{pname}]"
    rendered = _render_toml_scalar(value)
    line = f"{key} = {rendered}"

    section_re = re.compile(
        rf"(?ms)^({re.escape(header)}[ \t]*(?:#[^\n]*)?\n)(.*?)(?={_TOML_HEADER_LINE_RE}|\Z)"
    )
    m = section_re.search(text)
    if m:
        body = m.group(2)
        key_re = rf"(?m)^{re.escape(key)}[ \t]*=.*$"
        new_body, count = re.subn(key_re, lambda _m: line, body, count=1)
        if count == 0:
            new_body = body.rstrip() + ("\n" if body.strip() else "") + line + "\n"
        if not new_body.endswith("\n\n") and m.end() < len(text):
            new_body = new_body.rstrip() + "\n\n"
        updated = text[: m.start(2)] + new_body + text[m.end(2) :]
    else:
        seed: dict[str, Any] = {}
        if pname in DEFAULT_PROFILES:
            seed.update(DEFAULT_PROFILES[pname].to_dict())
        seed[key] = value
        body_lines = "\n".join(f"{k} = {_render_toml_scalar(v)}" for k, v in seed.items())
        updated = text.rstrip() + f"\n\n{header}\n{body_lines}\n"

    _atomic_write_and_validate_config(cfg_path, updated)


def save_allowlist_to_config(cfg_path: Path, allowlist: list[str]) -> list[str]:
    """Update the allowlist array in config.toml while preserving comments and other keys."""
    cleaned = list(dict.fromkeys(a.strip().lower() for a in allowlist if a.strip()))
    if cleaned:
        inner = "\n".join(f"  {json.dumps(item)}," for item in cleaned)
        replacement = f"allowlist = [\n{inner}\n]"
    else:
        replacement = "allowlist = []"

    text = _ensure_config_text(cfg_path)
    updated, count = _replace_root_allowlist_array(text, replacement)
    if count == 0:
        updated = _insert_into_root_toml(text, replacement)
    _atomic_write_and_validate_config(cfg_path, updated)
    return cleaned


def save_allowlist_and_overrides_to_config(
    cfg_path: Path,
    allowlist: list[str],
    app_modes: dict[str, str],
    app_delays: dict[str, int] | None = None,
) -> tuple[list[str], dict[str, str], dict[str, int]]:
    """Atomically save allowlist, [app_modes], and [app_delays] overrides to config.toml."""
    cleaned = list(dict.fromkeys(a.strip().lower() for a in allowlist if a.strip()))
    allow_set = set(cleaned)
    cleaned_modes = {
        k.strip().lower(): v.strip().lower()
        for k, v in app_modes.items()
        if k.strip().lower() in allow_set and v.strip().lower() in ("fullscreen", "unfocused")
    }
    cleaned_delays = {
        k.strip().lower(): int(v)
        for k, v in (app_delays or {}).items()
        if k.strip().lower() in allow_set
        and not isinstance(v, bool)
        and isinstance(v, int)
        and v >= 0
    }

    if cleaned:
        inner = "\n".join(f"  {json.dumps(item)}," for item in cleaned)
        replacement = f"allowlist = [\n{inner}\n]"
    else:
        replacement = "allowlist = []"

    text = _ensure_config_text(cfg_path)
    updated, count = _replace_root_allowlist_array(text, replacement)
    if count == 0:
        updated = _insert_into_root_toml(text, replacement)
    updated = _apply_app_modes_section(updated, cleaned_modes)
    if app_delays is not None:
        updated = _apply_app_delays_section(updated, cleaned_delays)
    _atomic_write_and_validate_config(cfg_path, updated)
    return cleaned, cleaned_modes, cleaned_delays


def save_allowlist_and_modes_to_config(
    cfg_path: Path,
    allowlist: list[str],
    app_modes: dict[str, str],
) -> tuple[list[str], dict[str, str]]:
    """Backward-compatible wrapper saving allowlist and [app_modes]."""
    cleaned, cleaned_modes, _ = save_allowlist_and_overrides_to_config(
        cfg_path, allowlist, app_modes, app_delays=None
    )
    return cleaned, cleaned_modes


def set_config_key(cfg_path: Path, key: str, value: bool | str | int | float) -> None:
    """Update or append a root-level scalar key in config.toml safely with validation."""
    rendered = _render_toml_scalar(value)
    text = _ensure_config_text(cfg_path)
    m_table = re.search(rf"(?m){_TOML_HEADER_LINE_RE}", text)
    head = text[: m_table.start()] if m_table else text
    tail = text[m_table.start() :] if m_table else ""
    pattern = rf"(?m)^{re.escape(key)}[ \t]*=.*$"
    line = f"{key} = {rendered}"
    new_head, count = re.subn(pattern, lambda _m: line, head, count=1)
    if count == 0:
        updated = _insert_into_root_toml(text, line)
    else:
        updated = new_head + tail
    _atomic_write_and_validate_config(cfg_path, updated)


def run_kdialog_picker(
    cfg_path: Path,
    tracked_classes: list[str],
    reload_callback: Callable[[], tuple[bool, str]],
) -> tuple[bool, str]:
    """Open native KDE kdialog checklist to choose allowlisted apps and reload daemon."""
    if not shutil.which("kdialog"):
        return False, "kdialog not found in PATH"

    cfg = load_config(cfg_path)
    apps = discover_selectable_apps(cfg.allowlist, tracked_classes=tracked_classes)
    if not apps:
        return False, "No selectable GUI apps discovered"

    cmd = [
        "kdialog",
        "--title",
        "FreezerCTL — Select Apps",
        "--separate-output",
        "--checklist",
        "Select background apps eligible to be frozen (core system apps are always protected):",
        "--",
    ]
    for app in apps:
        tag = app.resource_class
        suffix = " [running]" if app.running else ""
        label = (
            f"{app.display_name} ({app.resource_class}){suffix}"
            if app.display_name.lower() != app.resource_class.lower()
            else f"{app.display_name}{suffix}"
        )
        cmd.extend([tag, label, "on" if app.selected else "off"])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return False, "Selection cancelled."

    selected = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    saved = save_allowlist_to_config(cfg_path, selected)
    ok, msg = reload_callback()
    if ok:
        return True, f"Updated allowlist ({len(saved)} app(s)) and reloaded daemon."
    return True, f"Saved allowlist ({len(saved)} app(s)) to {cfg_path} ({msg})."


# ---------------------------------------------------------------------------
# Color theme, toast manager & drawing helpers
# ---------------------------------------------------------------------------


class _StatusCache:
    """Throttles D-Bus GetStatus calls so scrolling and Esc/q navigation stay instant."""

    def __init__(self, fetcher: Callable[[], dict[str, Any]], ttl: float = 1.5) -> None:
        self._fetcher = fetcher
        self._ttl = ttl
        self._data: dict[str, Any] | None = None
        self._fetched_at: float = 0.0

    def get(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if force or self._data is None or (now - self._fetched_at) >= self._ttl:
            self._data = self._fetcher()
            self._fetched_at = now
        return self._data

    def invalidate(self) -> None:
        self._data = None
        self._fetched_at = 0.0


def _configure_curses_screen(stdscr: Any) -> None:
    """Configure fast Esc response and disable hardware line-scroll that shifts GFX."""
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    if hasattr(curses, "set_escdelay"):
        try:
            curses.set_escdelay(25)
        except curses.error:
            pass
    try:
        stdscr.idlok(False)
        stdscr.idcok(False)
    except curses.error:
        pass


class _Toast:
    """Auto-expiring status notification shown briefly above the footer."""

    def __init__(self) -> None:
        self.text: str = ""
        self.level: str = "info"
        self.expires_at: float = 0.0

    def show(self, text: str, level: str = "info", ttl: float = TOAST_TTL_SECONDS) -> None:
        self.text = text
        self.level = level
        self.expires_at = time.monotonic() + ttl

    def current(self) -> tuple[str, str]:
        if self.text and time.monotonic() < self.expires_at:
            return self.text, self.level
        self.text = ""
        return "", "info"


def _resolve_initial_theme_name(cfg_path: Path, theme_override: str | None = None) -> str:
    """Resolve theme name from CLI override or config.toml, safely falling back to 'frost'."""
    if theme_override and theme_override.strip():
        return theme_override.strip().lower()
    try:
        return load_config(cfg_path).theme
    except Exception:
        return DEFAULT_THEME_NAME


class _Theme:
    """Live-swappable 256-color / ANSI-16 theme palette with graceful 8-color fallback."""

    def __init__(
        self,
        theme_name: str | None = None,
        *,
        spec: ThemeSpec | None = None,
    ) -> None:
        self.spec: ThemeSpec = spec if spec is not None else get_theme_spec(theme_name)
        self.name: str = self.spec.name
        self.ok = 0
        self.warn = 0
        self.err = 0
        self.ice = 0
        self.accent = 0
        self.banner1 = 0
        self.banner2 = 0
        self.banner3 = 0
        self.border = 0
        self.dim = 0
        self.key = 0
        self.selected = curses.A_REVERSE | curses.A_BOLD
        self.badge_ok = curses.A_REVERSE | curses.A_BOLD
        self.badge_warn = curses.A_REVERSE | curses.A_BOLD
        self.badge_err = curses.A_REVERSE | curses.A_BOLD
        self.badge_ice = curses.A_REVERSE | curses.A_BOLD
        self.badge_accent = curses.A_REVERSE | curses.A_BOLD
        self.footer = curses.A_REVERSE
        self._color_started = False
        self._bg = -1
        self.apply(spec=self.spec)

    def apply(
        self,
        theme_name: str | None = None,
        *,
        spec: ThemeSpec | None = None,
    ) -> None:
        """Apply a ThemeSpec live by updating curses color pairs 1..18 in place."""
        if spec is not None:
            self.spec = spec
        elif theme_name is not None:
            self.spec = get_theme_spec(theme_name)
        self.name = self.spec.name

        if not curses.has_colors():
            return

        if not self._color_started:
            curses.start_color()
            try:
                curses.use_default_colors()
                self._bg = -1
            except curses.error:
                self._bg = curses.COLOR_BLACK
            self._color_started = True

        bg = self._bg
        colors_avail = getattr(curses, "COLORS", 8)
        use_spec = colors_avail >= 256 or (self.spec.use_ansi16 and colors_avail >= 16)

        def _pair(idx: int, fg: int, pbg: int = bg) -> int:
            try:
                curses.init_pair(idx, fg, pbg)
                return curses.color_pair(idx)
            except curses.error:
                return 0

        if use_spec:
            s = self.spec
            self.ok = _pair(1, s.ok)
            self.warn = _pair(2, s.warn)
            self.err = _pair(3, s.err)
            self.ice = _pair(4, s.ice)
            self.accent = _pair(5, s.accent)
            self.banner1 = _pair(6, s.banner1)
            self.banner2 = _pair(7, s.banner2)
            self.banner3 = _pair(8, s.banner3)
            self.border = _pair(9, s.border)
            self.dim = _pair(10, s.dim)
            self.key = _pair(11, s.key)
            self.selected = _pair(12, s.selected[0], s.selected[1]) | curses.A_BOLD
            self.badge_ok = _pair(13, s.badge_ok[0], s.badge_ok[1]) | curses.A_BOLD
            self.badge_warn = _pair(14, s.badge_warn[0], s.badge_warn[1]) | curses.A_BOLD
            self.badge_err = _pair(15, s.badge_err[0], s.badge_err[1]) | curses.A_BOLD
            self.badge_ice = _pair(16, s.badge_ice[0], s.badge_ice[1]) | curses.A_BOLD
            self.badge_accent = _pair(17, s.badge_accent[0], s.badge_accent[1]) | curses.A_BOLD
            self.footer = _pair(18, s.footer[0], s.footer[1])
        else:
            self.ok = _pair(1, curses.COLOR_GREEN)
            self.warn = _pair(2, curses.COLOR_YELLOW)
            self.err = _pair(3, curses.COLOR_RED)
            self.ice = _pair(4, curses.COLOR_CYAN)
            self.accent = _pair(5, curses.COLOR_MAGENTA)
            self.banner1 = self.ice
            self.banner2 = self.ice
            self.banner3 = _pair(6, curses.COLOR_BLUE)
            self.border = _pair(7, curses.COLOR_BLUE)
            self.dim = curses.A_DIM
            self.key = self.warn
            self.selected = _pair(8, curses.COLOR_BLACK, curses.COLOR_CYAN) | curses.A_BOLD
            self.badge_ok = _pair(9, curses.COLOR_BLACK, curses.COLOR_GREEN) | curses.A_BOLD
            self.badge_warn = _pair(10, curses.COLOR_BLACK, curses.COLOR_YELLOW) | curses.A_BOLD
            self.badge_err = _pair(11, curses.COLOR_WHITE, curses.COLOR_RED) | curses.A_BOLD
            self.badge_ice = _pair(12, curses.COLOR_BLACK, curses.COLOR_CYAN) | curses.A_BOLD
            self.badge_accent = _pair(13, curses.COLOR_WHITE, curses.COLOR_MAGENTA) | curses.A_BOLD
            self.footer = curses.A_REVERSE


def _safe_addstr(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x or not text:
        return
    avail = max_x - x - 1
    if avail <= 0:
        return
    if display_width(text) > avail:
        clipped: list[str] = []
        used = 0
        for ch in text:
            w = display_width(ch)
            if used + w > avail:
                break
            clipped.append(ch)
            used += w
        text = "".join(clipped)
    if not text:
        return
    try:
        win.addstr(y, x, text, attr)
    except curses.error:
        pass


def _draw_box(
    win: Any,
    y: int,
    x: int,
    h: int,
    w: int,
    *,
    title: str = "",
    right_title: str = "",
    border_attr: int = 0,
    title_attr: int = 0,
    right_attr: int = 0,
    unicode_ok: bool = True,
) -> None:
    if h < 2 or w < 4:
        return
    tl, tr, bl, br, hz, vt = (
        ("╭", "╮", "╰", "╯", "─", "│") if unicode_ok else ("+", "+", "+", "+", "-", "|")
    )

    inner_w = w - 2
    _safe_addstr(win, y, x, tl + hz * inner_w + tr, border_attr)
    for row in range(y + 1, y + h - 1):
        _safe_addstr(win, row, x, vt, border_attr)
        _safe_addstr(win, row, x + w - 1, vt, border_attr)
    _safe_addstr(win, y + h - 1, x, bl + hz * inner_w + br, border_attr)

    if title and w > 6:
        t = f" {title} "
        _safe_addstr(win, y, x + 2, t, title_attr)

    rt_w = display_width(right_title) + 2
    t_w = display_width(title) + 2
    if right_title and w > rt_w + t_w + 6:
        rt = f" {right_title} "
        _safe_addstr(win, y, x + w - rt_w - 2, rt, right_attr or title_attr)


def _draw_scrollbar(
    win: Any,
    y: int,
    x: int,
    height: int,
    total: int,
    scroll: int,
    theme: _Theme,
    unicode_ok: bool = True,
) -> None:
    if height < 2 or total <= height:
        return
    thumb_h = max(1, int(round((height * height) / total)))
    max_scroll = max(1, total - height)
    thumb_pos = int(round((scroll / max_scroll) * (height - thumb_h)))
    track_ch = "│" if unicode_ok else "|"
    thumb_ch = "┃" if unicode_ok else "#"
    for i in range(height):
        if thumb_pos <= i < thumb_pos + thumb_h:
            _safe_addstr(win, y + i, x, thumb_ch, theme.ice | curses.A_BOLD)
        else:
            _safe_addstr(win, y + i, x, track_ch, theme.dim)


def _draw_footer(
    win: Any,
    max_y: int,
    max_x: int,
    toast: _Toast,
    hints: str,
    theme: _Theme,
) -> None:
    if max_y < 2:
        return
    msg, level = toast.current()
    if max_y >= 10 and msg:
        msg_attr = theme.dim
        if level == "ok":
            msg_attr = theme.ok | curses.A_BOLD
        elif level == "warn":
            msg_attr = theme.warn | curses.A_BOLD
        elif level == "err":
            msg_attr = theme.err | curses.A_BOLD
        _safe_addstr(win, max_y - 2, 2, f"▸ {msg}", msg_attr)
    _safe_addstr(win, max_y - 1, 0, f" {hints} ".ljust(max(0, max_x - 1)), theme.footer)


def _format_guards_summary(
    status: dict[str, Any],
    *,
    unicode_ok: bool,
) -> tuple[str, str]:
    """Return (text, tone) where tone is 'ok' | 'warn' | 'err'.

    Note: Optional skip_visible_windows (OFF by default) intentionally NEVER counts
    as a disabled safety guard so keeping it off still displays a clean checkmark.
    """
    guards: list[tuple[str, bool]] = [
        ("Audio", bool(status.get("skip_if_playing_audio", True))),
        ("Busy", bool(status.get("skip_if_busy", True))),
        ("Inhibitors", bool(status.get("skip_if_inhibited", True))),
    ]
    if "skip_tray_only_apps" in status:
        guards.append(("Tray", bool(status.get("skip_tray_only_apps", True))))
    if "ipc_guard_mode" in status:
        ipc_m = str(status.get("ipc_guard_mode") or "wake").strip().lower()
        guards.append(("IPC", ipc_m != "off"))
    if "keep_other_monitor_fullscreen" in status:
        guards.append(("2nd Monitor", bool(status.get("keep_other_monitor_fullscreen", True))))
    if "skip_fuse_mounts" in status:
        guards.append(("FUSE", bool(status.get("skip_fuse_mounts", True))))

    disabled = [name for name, enabled in guards if not enabled]
    if not disabled:
        return ("✓" if unicode_ok else "OK"), "ok"
    if len(disabled) == len(guards):
        return ("✕ All off" if unicode_ok else "X All off"), "err"
    warn_sym = "⚠" if unicode_ok else "!"
    return f"{warn_sym} {', '.join(disabled)} off", "warn"


_NAV_KEYS = (
    curses.KEY_UP,
    ord("k"),
    curses.KEY_DOWN,
    ord("j"),
    curses.KEY_PPAGE,
    curses.KEY_NPAGE,
    curses.KEY_HOME,
    curses.KEY_END,
)


def _apply_nav_key_and_coalesce(
    stdscr: Any,
    first_ch: int,
    *,
    cursor: int,
    total: int,
    viewport_h: int,
    restore_timeout_ms: int,
) -> int:
    """Apply a navigation key and coalesce any already-queued nav keys to prevent scroll lag."""

    def _step(cur: int, key: int) -> int:
        if key in (curses.KEY_UP, ord("k")):
            return max(0, cur - 1)
        if key in (curses.KEY_DOWN, ord("j")):
            return min(max(0, total - 1), cur + 1)
        if key == curses.KEY_PPAGE:
            return max(0, cur - viewport_h)
        if key == curses.KEY_NPAGE:
            return min(max(0, total - 1), cur + viewport_h)
        if key == curses.KEY_HOME:
            return 0
        if key == curses.KEY_END:
            return max(0, total - 1)
        return cur

    cursor = _step(cursor, first_ch)
    try:
        stdscr.timeout(0)
        for _ in range(32):
            nxt = stdscr.getch()
            if nxt == -1:
                break
            if nxt in _NAV_KEYS:
                cursor = _step(cursor, nxt)
            else:
                curses.ungetch(nxt)
                break
    except Exception:
        pass
    finally:
        try:
            stdscr.timeout(restore_timeout_ms)
        except Exception:
            pass
    return cursor


def _refresh_with_icon(
    stdscr: Any,
    renderer: TerminalImageRenderer,
    caps: TerminalCapabilities,
    *,
    pending_icon: tuple[str, int, int, int, int] | None,
    slot_id: int,
    force_gfx: bool,
    last_drawn_icon: str | None,
    last_raster_mono: float,
    base_timeout_ms: int,
    min_raster_interval_sec: float = 0.065,
    settle_timeout_ms: int = 45,
) -> tuple[bool, str | None, float, bool]:
    """Refresh curses + icon atomically so Sixels never shift/stack and scroll stays ~15 FPS."""
    use_sync = caps.protocol == "sixel"
    if use_sync:
        # Clear any active Sixel BEFORE stdscr.refresh() so ncurses hardware line-scroll
        # (DL/IL, e.g. \x1b[M) can NEVER drag old Sixels into shifted/overlapping rows.
        renderer.begin_sync_update()
        renderer.clear_slot(slot_id, sync_wrap=False)
    try:
        stdscr.refresh()
        if pending_icon is None:
            if not use_sync:
                renderer.clear_slot(slot_id)
            stdscr.timeout(base_timeout_ms)
            return False, None, last_raster_mono, False

        icon_key, brow, bcol, mcols, mrows = pending_icon
        now_mono = time.monotonic()
        is_cached = renderer.has_cached_icon(icon_key, max_cols=mcols, max_rows=mrows)
        can_draw_target = is_cached or (now_mono - last_raster_mono) >= min_raster_interval_sec

        if can_draw_target:
            renderer.draw_icon(
                icon_key,
                box_row=brow,
                box_col=bcol,
                max_cols=mcols,
                max_rows=mrows,
                slot_id=slot_id,
                force=force_gfx or use_sync,
                sync_wrap=not use_sync,
            )
            if not is_cached:
                last_raster_mono = time.monotonic()
            stdscr.timeout(base_timeout_ms)
            return False, icon_key, last_raster_mono, False

        # Target icon is uncached and we just rasterized one < 65ms ago:
        # keep the last cached icon visible (zero blanking!) and settle to target in ~45ms.
        if use_sync and last_drawn_icon is not None:
            renderer.draw_icon(
                last_drawn_icon,
                box_row=brow,
                box_col=bcol,
                max_cols=mcols,
                max_rows=mrows,
                slot_id=slot_id,
                force=True,
                sync_wrap=False,
            )
        stdscr.timeout(settle_timeout_ms)
        return True, last_drawn_icon, last_raster_mono, True
    finally:
        if use_sync:
            renderer.end_sync_update()


# ---------------------------------------------------------------------------
# First-startup prompt for Live CPU/RAM Monitor (asked once, default OFF)
# ---------------------------------------------------------------------------


def _run_monitor_first_run_prompt(
    stdscr: Any,
    *,
    cfg_path: Path,
    theme: _Theme,
    caps: TerminalCapabilities,
    do_reload: Callable[[], tuple[bool, str]],
) -> tuple[bool, str]:
    """Ask once on first startup whether to enable btop-style Live CPU/RAM monitoring."""
    stdscr.timeout(-1)
    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        hdr = " FreezerCTL — First-Time Setup "
        _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_accent)

        box_w = min(max(44, max_x - 6), 74)
        box_h = 13
        by = max(2, (max_y - box_h) // 2)
        bx = max(1, (max_x - box_w) // 2)
        inner_w = box_w - 6

        _draw_box(
            stdscr,
            by,
            bx,
            box_h,
            box_w,
            title="Live CPU / RAM & Savings Monitor",
            border_attr=theme.ice,
            title_attr=theme.ice | curses.A_BOLD,
            unicode_ok=caps.unicode,
        )

        lines = [
            ("Would you like to enable the btop-style Live Resource Monitor?", curses.A_BOLD),
            ("", 0),
            (
                "When ON, FreezerCTL samples tracked cgroups every 2s to show live CPU/RAM graphs, "
                "reclaimed memory, and estimated CPU cycles saved.",
                0,
            ),
            (
                "Default is OFF (zero background sampling). You can toggle this anytime in Settings.",
                theme.dim,
            ),
        ]
        cy = by + 2
        for text, attr in lines:
            if not text:
                cy += 1
                continue
            for wline in textwrap.wrap(text, width=inner_w):
                if cy < by + box_h - 3:
                    _safe_addstr(stdscr, cy, bx + 3, wline, attr)
                    cy += 1

        btn_y = by + box_h - 2
        _safe_addstr(stdscr, btn_y, bx + 3, " [y] Enable Monitor ", theme.badge_ok)
        _safe_addstr(stdscr, btn_y, bx + 26, " [n / Enter] Keep OFF (default) ", theme.badge_ice)

        hints = "[y] Enable Live Monitor   [n/Enter/Esc] Keep OFF (default)"
        _safe_addstr(stdscr, max_y - 1, 0, f" {hints} ".ljust(max(0, max_x - 1)), theme.footer)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == curses.KEY_RESIZE:
            continue
        if ch in (ord("y"), ord("Y")):
            set_config_key(cfg_path, "monitor_stats", True)
            set_config_key(cfg_path, "monitor_prompted", True)
            ok, msg = do_reload()
            return ok, f"Live CPU/RAM Monitor enabled (open in Settings). {msg}"
        if ch in (ord("n"), ord("N"), 10, 13, 27):
            set_config_key(cfg_path, "monitor_stats", False)
            set_config_key(cfg_path, "monitor_prompted", True)
            return True, "Live CPU/RAM Monitor kept OFF (enable anytime in Settings)."


# ---------------------------------------------------------------------------
# Sub-screen 1: Tutorial & Help Guide
# ---------------------------------------------------------------------------


def _run_tutorial_view(
    stdscr: Any,
    *,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
) -> None:
    """Scrollable guide explaining FreezerCTL concepts, profiles, timers, monitor, and guards."""
    renderer.clear_all()
    stdscr.timeout(-1)

    sections: list[tuple[str, list[str]]] = [
        (
            "What is FreezerCTL?",
            [
                "FreezerCTL reduces CPU usage, background wakeups, and battery drain by safely suspending allowlisted background applications via systemd cgroup v2 FreezeUnit / ThawUnit.",
                "The instant you switch back to a frozen window, KWin notifies the daemon and the app thaws immediately.",
            ],
        ),
        (
            "Trigger Modes, Per-App Modes & Per-App Timers",
            [
                "• unfocused: Any allowlisted app that loses focus freezes after its Freeze Delay.",
                "• fullscreen: Allowlisted apps only freeze while another (non-allowlisted) app is fullscreen — ideal for gaming or fullscreen video.",
                "• Per-app overrides ([m] Mode, [t] Timer in Pick Apps): Set any app to follow global defaults or override its mode (fullscreen / unfocused) and delay (3s / 5s / 10s / 15s / 30s). Example: keep Discord on 'fullscreen' with a 15s timer while browsers freeze in 3s.",
            ],
        ),
        (
            "Profiles & Laptop Battery / Plugged-In Auto-Switching",
            [
                "Open Settings -> Profiles & Power to choose presets (plugged_in, battery, gaming, or custom [profiles.<name>] tables in config.toml).",
                "On laptops, enable Auto AC/Battery Switching so unplugging automatically switches to your battery profile (e.g. unfocused + 3s) and plugging back in restores your AC profile.",
            ],
        ),
        (
            "Live CPU/RAM & Savings Monitor (btop-inspired)",
            [
                "Toggle Live CPU/RAM Monitor ON in Settings to view real-time cgroup v2 CPU/RAM Braille graphs, per-app usage, reclaimed memory while frozen, and estimated CPU time & cycles saved.",
                "When toggled OFF (default), the background cgroup sampler pauses completely for zero overhead.",
            ],
        ),
        (
            "Safety Guards & Edge-Case Protection",
            [
                "• Audio Guard: Skips apps actively playing or recording audio (PipeWire / PulseAudio).",
                "• Busy Guard: Skips apps with high CPU, heavy disk writes, or open downloads (.part, .crdownload, .aria2).",
                "• Inhibitor Guard: Respects systemd-logind & KDE PowerDevil sleep/idle locks.",
                "• Closed-to-Tray Guard: Uses Plasma's StatusNotifierWatcher to keep windowless tray-resident apps awake so clicking their tray icon always responds.",
                "• Minimized Tray & IPC Guard (Smart Wake / Keep Awake / Off): Minimized windows still freeze and thaw immediately when clicked in the Task Manager. Smart Wake (default) also wakes frozen apps on tray clicks, D-Bus calls, or incoming local/LAN IPC (e.g. KeePassXC browser extension, Syncthing, LocalSend, KDE Connect) and re-freezes after 15s (brief first-request pause possible). Keep Awake refuses to freeze tray/service apps even when minimized.",
                "• Other-Monitor Fullscreen Guard (ON by default): On multi-monitor setups, keeps a fullscreen or maximized app on top of a second monitor awake while you use your main monitor, while still freezing apps hidden behind it and smaller floating windows.",
                "• FUSE Mount Guard (ON by default): Skips units hosting an active /dev/fuse mount (such as Type-2 AppImages, sshfs, rclone, or VeraCrypt) because freezing an in-cgroup FUSE server deadlocks KDE panels, Solid, and file managers in kernel D state. Tip: launch AppImages with APPIMAGE_EXTRACT_AND_RUN=1 if you want to freeze them safely.",
                "• Skip Visible Windows (optional, OFF by default): Prevents any uncovered window (e.g. side-by-side browsers or floating windows) from freezing while still freezing windows buried behind them.",
                "• KWin Not Responding Auto-Thaw: If KWin ever marks a frozen window unresponsive (e.g. clicking Close on an unfocused window), FreezerCTL thaws it automatically.",
            ],
        ),
        (
            "Dry-Run Mode & Emergency Thaw",
            [
                "Dry-Run simulates all checks and shows which apps WOULD freeze without actually freezing any process.",
                "Core system apps are always protected by a built-in hard denylist. Press [w] or run 'freezerctl thaw-all' anytime to thaw everything.",
            ],
        ),
    ]

    scroll = 0
    while True:
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        hdr = " FreezerCTL — Tutorial & Help "
        _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_accent)

        box_y = 2
        box_h = max(5, max_y - 3)
        box_w = max(28, max_x - 2)
        inner_w = max(16, box_w - 6)

        lines: list[tuple[str, int]] = []
        for heading, paragraphs in sections:
            lines.append((heading, theme.ice | curses.A_BOLD))
            for para in paragraphs:
                for wrapped in textwrap.wrap(para, width=inner_w):
                    lines.append((f"  {wrapped}", 0))
            lines.append(("", 0))

        viewport_h = max(1, box_h - 2)
        max_scroll = max(0, len(lines) - viewport_h)
        scroll = max(0, min(scroll, max_scroll))

        pos_txt = f"{scroll + 1}-{min(len(lines), scroll + viewport_h)}/{len(lines)}" if max_scroll > 0 else ""
        _draw_box(
            stdscr,
            box_y,
            1,
            box_h,
            box_w,
            title="Guide & Reference",
            right_title=pos_txt,
            border_attr=theme.border,
            title_attr=theme.accent | curses.A_BOLD,
            right_attr=theme.dim,
            unicode_ok=caps.unicode,
        )

        for i in range(viewport_h):
            idx = scroll + i
            if idx >= len(lines):
                break
            text, attr = lines[idx]
            if text:
                _safe_addstr(stdscr, box_y + 1 + i, 3, text, attr)

        _draw_scrollbar(
            stdscr,
            box_y + 1,
            1 + box_w - 2,
            viewport_h,
            len(lines),
            scroll,
            theme,
            unicode_ok=caps.unicode,
        )

        hints = "[↑/↓/j/k/PgUp/PgDn] Scroll  [q/Esc/Enter] Back"
        _safe_addstr(stdscr, max_y - 1, 0, f" {hints} ".ljust(max(0, max_x - 1)), theme.footer)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == curses.KEY_RESIZE:
            continue
        if ch in (ord("q"), ord("Q"), 27, 10, 13, curses.KEY_BACKSPACE, 127, 8):
            return
        if ch in (curses.KEY_UP, ord("k")):
            scroll = max(0, scroll - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            scroll = min(max_scroll, scroll + 1)
        elif ch == curses.KEY_PPAGE:
            scroll = max(0, scroll - viewport_h)
        elif ch == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + viewport_h)
        elif ch == curses.KEY_HOME:
            scroll = 0
        elif ch == curses.KEY_END:
            scroll = max_scroll


# ---------------------------------------------------------------------------
# Sub-screen 2: Dedicated Frozen & Postponed Apps Inspector
# ---------------------------------------------------------------------------


def _build_tracked_display_rows(
    visible: list[TrackedUnitItem],
    active_tab: str,
) -> list[tuple[str, Any]]:
    """Build display rows for Frozen & Postponed view, separating sections in All tab."""
    if not visible:
        return []
    if active_tab != "all":
        return [("item", (idx, item)) for idx, item in enumerate(visible)]

    frozen_rows = [(idx, it) for idx, it in enumerate(visible) if it.kind in ("frozen", "dry_run")]
    postponed_rows = [(idx, it) for idx, it in enumerate(visible) if it.kind == "postponed"]

    rows: list[tuple[str, Any]] = []
    if frozen_rows:
        rows.append(("header", (f"Frozen ({len(frozen_rows)})", "ice")))
        for pair in frozen_rows:
            rows.append(("item", pair))
    if frozen_rows and postponed_rows:
        rows.append(("spacer", None))
    if postponed_rows:
        rows.append(("header", (f"Postponed ({len(postponed_rows)})", "warn")))
        for pair in postponed_rows:
            rows.append(("item", pair))
    return rows


def _run_frozen_postponed_view(
    stdscr: Any,
    *,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
    desktop_map: dict[str, tuple[str, str]],
    status_cache: _StatusCache,
    do_thaw_unit: Callable[[str], tuple[bool, str]],
    do_thaw_all: Callable[[], tuple[bool, str]],
    do_freeze_now: Callable[[], tuple[bool, str]],
) -> None:
    """Full-screen scrollable view for frozen, dry-run, and postponed units."""
    tabs = ("all", "frozen", "postponed")
    tab_idx = 0
    cursor = 0
    scroll = 0
    prev_scroll = -1
    toast = _Toast()
    force_gfx = True
    icon_pending_settle = False
    last_drawn_icon: str | None = None
    last_raster_mono = 0.0

    renderer.clear_all()
    status_cache.invalidate()
    stdscr.timeout(1000)
    pending_status: dict[str, Any] | None = None

    while True:
        status = pending_status if pending_status is not None else status_cache.get()
        pending_status = None
        status_sig = json.dumps(status, sort_keys=True, default=str)
        all_items = build_tracked_unit_items(status, desktop_map)
        mon_units = {
            str(u.get("unit") or ""): u
            for u in ((status.get("monitor") or {}).get("units") or [])
        }

        frozen_count = sum(1 for it in all_items if it.kind in ("frozen", "dry_run"))
        postponed_count = sum(1 for it in all_items if it.kind == "postponed")

        active_tab = tabs[tab_idx]
        if active_tab == "frozen":
            visible = [it for it in all_items if it.kind in ("frozen", "dry_run")]
        elif active_tab == "postponed":
            visible = [it for it in all_items if it.kind == "postponed"]
        else:
            visible = all_items

        display_rows = _build_tracked_display_rows(visible, active_tab)

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        header_txt = " FreezerCTL — Frozen & Postponed Apps "
        _safe_addstr(stdscr, 0, 0, header_txt.ljust(max(0, max_x - 1)), theme.badge_ice)
        gfx_badge = f" {caps.label} "
        if max_x > display_width(header_txt) + display_width(gfx_badge) + 2:
            _safe_addstr(stdscr, 0, max_x - display_width(gfx_badge) - 1, gfx_badge, theme.badge_accent)

        tab_labels = [
            ("all", f" All ({len(all_items)}) "),
            ("frozen", f" Frozen ({frozen_count}) "),
            ("postponed", f" Postponed ({postponed_count}) "),
        ]
        tx = 2
        for idx, (tkey, label) in enumerate(tab_labels):
            if idx == tab_idx:
                t_attr = theme.badge_ice if tkey != "postponed" else theme.badge_warn
            else:
                t_attr = theme.dim
            _safe_addstr(stdscr, 2, tx, label, t_attr)
            tx += display_width(label) + 2
        freeze_btn = " [f] Freeze Eligible Now "
        if max_x - display_width(freeze_btn) - 2 > tx:
            _safe_addstr(
                stdscr,
                2,
                max_x - display_width(freeze_btn) - 2,
                freeze_btn,
                theme.ice | curses.A_BOLD,
            )

        show_preview = max_x >= 84 and max_y >= 15
        content_top = 4
        content_h = max(4, max_y - content_top - 2)
        preview_w = 34 if show_preview else 0
        list_w = max(24, max_x - 2 - (preview_w + 1 if show_preview else 0))

        viewport_h = max(1, content_h - 2)
        if visible:
            cursor = max(0, min(cursor, len(visible) - 1))
            selected_row_idx = next(
                (r_i for r_i, (kind, payload) in enumerate(display_rows) if kind == "item" and payload[0] == cursor),
                0,
            )
            _, scroll = compute_scroll_window(len(display_rows), selected_row_idx, scroll, viewport_h)
            if selected_row_idx > 0 and scroll == selected_row_idx and display_rows[selected_row_idx - 1][0] == "header":
                scroll = selected_row_idx - 1
        else:
            cursor = 0
            scroll = 0

        if scroll != prev_scroll:
            force_gfx = True
            prev_scroll = scroll

        scroll_hint = f"{cursor + 1}/{len(visible)}" if len(display_rows) > viewport_h else ""
        _draw_box(
            stdscr,
            content_top,
            1,
            content_h,
            list_w,
            title="Tracked Apps",
            right_title=scroll_hint,
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=theme.dim,
            unicode_ok=caps.unicode,
        )

        if not visible:
            empty_msg = {
                "all": "No apps are currently frozen or postponed.",
                "frozen": "No apps are currently frozen.",
                "postponed": "No apps are currently postponed by safety guards.",
            }[active_tab]
            _safe_addstr(stdscr, content_top + 2, 4, empty_msg, theme.dim)
            _safe_addstr(stdscr, content_top + 4, 4, "Press [f] to freeze eligible running apps now.", theme.ice)
            if not status.get("daemon_running"):
                _safe_addstr(
                    stdscr,
                    content_top + 5,
                    4,
                    "Daemon is stopped (showing state file only).",
                    theme.err,
                )
        else:
            inner_w = max(10, list_w - 4)
            badge_col_width = 13
            for row_offset in range(viewport_h):
                r_idx = scroll + row_offset
                if r_idx >= len(display_rows):
                    break
                row_kind, payload = display_rows[r_idx]
                ry = content_top + 1 + row_offset

                if row_kind == "spacer":
                    continue
                if row_kind == "header":
                    sec_title, tone = payload
                    bar_ch = "─" if caps.unicode else "-"
                    prefix = f"{bar_ch * 2} {sec_title} "
                    fill = bar_ch * max(2, inner_w - display_width(prefix) - 2)
                    h_attr = (theme.ice | curses.A_BOLD) if tone == "ice" else (theme.warn | curses.A_BOLD)
                    _safe_addstr(stdscr, ry, 3, prefix + fill, h_attr)
                    continue

                item_idx, item = payload
                is_sel = item_idx == cursor
                if item.kind == "frozen":
                    tag = "❄ FROZEN" if caps.unicode else "* FROZEN"
                    tag_attr = theme.ice | curses.A_BOLD
                elif item.kind == "dry_run":
                    tag = "◉ DRY-RUN" if caps.unicode else "~ DRY-RUN"
                    tag_attr = theme.accent | curses.A_BOLD
                else:
                    tag = "⏳ POSTPONED" if caps.unicode else "! POSTPONED"
                    tag_attr = theme.warn | curses.A_BOLD

                pad_spaces = max(2, badge_col_width - display_width(tag))
                x_sym = "×" if caps.unicode else "x"
                count_badge = f" {x_sym}{item.process_count}" if item.process_count > 1 else ""
                if is_sel:
                    summary = f" {tag}{' ' * pad_spaces}{item.display_name}{count_badge} — {item.detail}"
                    pad_end = max(0, inner_w - display_width(summary))
                    _safe_addstr(stdscr, ry, 2, summary + (" " * pad_end), theme.selected)
                else:
                    _safe_addstr(stdscr, ry, 3, tag, tag_attr)
                    name_x = 3 + display_width(tag) + pad_spaces
                    _safe_addstr(stdscr, ry, name_x, item.display_name, curses.A_BOLD)
                    after_name_x = name_x + display_width(item.display_name)
                    if count_badge:
                        _safe_addstr(stdscr, ry, after_name_x, count_badge, theme.accent | curses.A_BOLD)
                        after_name_x += display_width(count_badge)
                    detail_x = after_name_x + 2
                    if detail_x + 4 < 1 + list_w - 2:
                        _safe_addstr(stdscr, ry, detail_x, f"({item.detail})", theme.dim)

            _draw_scrollbar(
                stdscr,
                content_top + 1,
                1 + list_w - 2,
                viewport_h,
                len(display_rows),
                scroll,
                theme,
                unicode_ok=caps.unicode,
            )

        pending_icon: tuple[str, int, int, int, int] | None = None
        if show_preview:
            px = 2 + list_w
            _draw_box(
                stdscr,
                content_top,
                px,
                content_h,
                preview_w,
                title="App Details",
                border_attr=theme.border,
                title_attr=theme.accent | curses.A_BOLD,
                unicode_ok=caps.unicode,
            )
            if visible:
                sel = visible[cursor]
                if caps.has_graphics:
                    max_icols = min(10, preview_w - 6)
                    max_irows = 4
                    box_col = px + (preview_w - max_icols) // 2
                    pending_icon = (sel.icon_name, content_top + 2, box_col, max_icols, max_irows)
                    info_y = content_top + 2 + max_irows + 1
                else:
                    info_y = content_top + 2

                inner_pw = preview_w - 4
                x_sym = "×" if caps.unicode else "x"
                title_name = (
                    f"{sel.display_name} {x_sym}{sel.process_count}"
                    if sel.process_count > 1
                    else sel.display_name
                )
                _safe_addstr(stdscr, info_y, px + 2, title_name[:inner_pw], curses.A_BOLD | theme.ice)
                _safe_addstr(stdscr, info_y + 1, px + 2, f"class: {sel.resource_class}"[:inner_pw], theme.dim)

                state_attr = (
                    theme.badge_ice
                    if sel.kind == "frozen"
                    else (theme.badge_accent if sel.kind == "dry_run" else theme.badge_warn)
                )
                _safe_addstr(stdscr, info_y + 3, px + 2, f" {sel.kind.upper()} ", state_attr)

                detail_y = info_y + 5
                wrapped_detail = textwrap.wrap(sel.detail, width=inner_pw)[:2]
                if detail_y < content_top + content_h - 2:
                    _safe_addstr(stdscr, detail_y, px + 2, "Reason / State:", theme.accent | curses.A_BOLD)
                    for i, wline in enumerate(wrapped_detail):
                        if detail_y + 1 + i < content_top + content_h - 1:
                            _safe_addstr(
                                stdscr,
                                detail_y + 1 + i,
                                px + 2,
                                wline,
                                theme.warn if sel.kind == "postponed" else theme.ok,
                            )

                # Show live CPU/RAM metrics aggregated across all grouped units when monitor is ON
                matched_stats = [mon_units[u] for u in sel.all_units if u in mon_units]
                next_info_y = detail_y + 1 + max(1, len(wrapped_detail)) + 1
                if matched_stats and next_info_y + 2 < content_top + content_h - 1:
                    cpu_v = sum(float(st.get("cpu_percent") or 0.0) for st in matched_stats)
                    mem_v = sum(int(st.get("mem_bytes") or 0) for st in matched_stats)
                    sav_s = sum(float(st.get("est_saved_cpu_seconds") or 0.0) for st in matched_stats)
                    sav_c = sum(int(st.get("est_saved_cycles") or 0) for st in matched_stats)
                    _safe_addstr(
                        stdscr,
                        next_info_y,
                        px + 2,
                        f"CPU: {cpu_v:.1f}%  RAM: {format_bytes(mem_v)}"[:inner_pw],
                        theme.ice,
                    )
                    if sav_c > 0:
                        _safe_addstr(
                            stdscr,
                            next_info_y + 1,
                            px + 2,
                            f"Saved: {format_duration(sav_s)} ({format_cycles(sav_c)})"[:inner_pw],
                            theme.ok,
                        )
                        next_info_y += 3
                    else:
                        next_info_y += 2

                if next_info_y < content_top + content_h - 2:
                    unit_hdr = (
                        f"Systemd Units ({sel.process_count}):"
                        if sel.process_count > 1
                        else "Systemd Unit:"
                    )
                    _safe_addstr(stdscr, next_info_y, px + 2, unit_hdr, theme.dim)
                    if sel.process_count == 1:
                        for i, wline in enumerate(textwrap.wrap(sel.unit, width=inner_pw)[:2]):
                            if next_info_y + 1 + i < content_top + content_h - 1:
                                _safe_addstr(stdscr, next_info_y + 1 + i, px + 2, wline, theme.dim)
                    else:
                        avail_lines = max(1, (content_top + content_h - 1) - (next_info_y + 1))
                        shown = sel.all_units[:avail_lines]
                        for i, uname in enumerate(shown):
                            if i == avail_lines - 1 and len(sel.all_units) > avail_lines:
                                rem = len(sel.all_units) - i
                                _safe_addstr(stdscr, next_info_y + 1 + i, px + 2, f"+{rem} more", theme.dim)
                            else:
                                _safe_addstr(stdscr, next_info_y + 1 + i, px + 2, uname[:inner_pw], theme.dim)
            else:
                _safe_addstr(stdscr, content_top + 2, px + 2, "Nothing selected.", theme.dim)

        hints = "[↑/↓] Scroll  [Tab] Filter  [f] Freeze Now  [u/Enter] Thaw App  [w] Thaw All  [q/Esc] Back"
        _draw_footer(stdscr, max_y, max_x, toast, hints, theme)
        force_gfx, last_drawn_icon, last_raster_mono, icon_pending_settle = _refresh_with_icon(
            stdscr,
            renderer,
            caps,
            pending_icon=pending_icon,
            slot_id=2,
            force_gfx=force_gfx,
            last_drawn_icon=last_drawn_icon,
            last_raster_mono=last_raster_mono,
            base_timeout_ms=1000,
        )

        last_render_key = (status_sig, tab_idx, cursor, scroll, max_y, max_x, toast.current())
        ch = stdscr.getch()
        if ch == -1:
            if icon_pending_settle:
                icon_pending_settle = False
                last_raster_mono = 0.0
                stdscr.timeout(1000)
                continue
            while ch == -1:
                next_status = status_cache.get()
                next_sig = json.dumps(next_status, sort_keys=True, default=str)
                cur_my, cur_mx = stdscr.getmaxyx()
                next_key = (next_sig, tab_idx, cursor, scroll, cur_my, cur_mx, toast.current())
                if next_key != last_render_key:
                    pending_status = next_status
                    break
                ch = stdscr.getch()
            if ch == -1:
                continue
        if ch == curses.KEY_RESIZE:
            renderer.clear_all()
            force_gfx = True
            continue
        if ch in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
            renderer.clear_all()
            return
        if ch in (9, curses.KEY_RIGHT, ord("l")):
            tab_idx = (tab_idx + 1) % len(tabs)
            cursor = scroll = 0
            force_gfx = True
        elif ch in (curses.KEY_LEFT, ord("h")):
            tab_idx = (tab_idx - 1) % len(tabs)
            cursor = scroll = 0
            force_gfx = True
        elif ch == ord("1"):
            tab_idx = 0
            cursor = scroll = 0
            force_gfx = True
        elif ch == ord("2"):
            tab_idx = 1
            cursor = scroll = 0
            force_gfx = True
        elif ch == ord("3"):
            tab_idx = 2
            cursor = scroll = 0
            force_gfx = True
        elif ch in _NAV_KEYS:
            cursor = _apply_nav_key_and_coalesce(
                stdscr,
                ch,
                cursor=cursor,
                total=len(visible),
                viewport_h=viewport_h,
                restore_timeout_ms=1000,
            )
        elif ch in (ord("r"), ord("R")):
            status_cache.invalidate()
            toast.show("Refreshed frozen & postponed list.", "info")
            force_gfx = True
        elif ch in (ord("f"), ord("F")):
            ok, msg = do_freeze_now()
            status_cache.invalidate()
            toast.show(msg, "ok" if ok else "warn")
            force_gfx = True
        elif ch == ord("w"):
            ok, msg = do_thaw_all()
            status_cache.invalidate()
            toast.show(msg, "ok" if ok else "err")
            force_gfx = True
        elif ch in (ord("u"), ord("U"), 10, 13):
            if not visible:
                toast.show("No app selected.", "warn")
            else:
                sel = visible[cursor]
                target_units = sel.all_units
                if len(target_units) == 1:
                    ok, msg = do_thaw_unit(target_units[0])
                    status_cache.invalidate()
                    toast.show(msg, "ok" if ok else "warn")
                else:
                    thawed_ok = 0
                    last_msg = ""
                    for u in target_units:
                        ok, msg = do_thaw_unit(u)
                        if ok:
                            thawed_ok += 1
                        last_msg = msg
                    status_cache.invalidate()
                    if thawed_ok > 0:
                        toast.show(
                            f"Thawed {thawed_ok}/{len(target_units)} {sel.display_name} processes.",
                            "ok",
                        )
                    else:
                        toast.show(last_msg or f"Could not thaw {sel.display_name}.", "warn")
                force_gfx = True


# ---------------------------------------------------------------------------
# Sub-screen 3: Searchable App Picker Checklist (Per-App Mode + Per-App Timer)
# ---------------------------------------------------------------------------


def _format_app_override_badge(mode: str, delay: int | None) -> str:
    parts: list[str] = []
    if mode:
        parts.append(mode)
    if delay is not None:
        parts.append(f"{delay}s")
    if not parts:
        return ""
    return "[" + " · ".join(parts) + "]"


def _run_curses_app_picker(
    stdscr: Any,
    cfg_path: Path,
    tracked_classes: list[str],
    reload_callback: Callable[[], tuple[bool, str]],
    *,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
    tray_units: list[str] | None = None,
    desktop_map: dict[str, tuple[str, str]] | None = None,
) -> tuple[bool, str]:
    cfg = load_config(cfg_path)
    apps = discover_selectable_apps(
        cfg.allowlist,
        tracked_classes=tracked_classes,
        tray_units=tray_units,
        desktop_map=desktop_map,
    )
    selected: set[str] = {a.resource_class for a in apps if a.selected}
    app_modes: dict[str, str] = dict(cfg.app_modes)
    app_delays: dict[str, int] = dict(cfg.app_delays)
    global_mode = cfg.trigger_mode
    global_delay = cfg.debounce_seconds

    cursor = 0
    scroll = 0
    prev_scroll = -1
    filter_text = ""
    filtering = False
    force_gfx = True
    icon_pending_settle = False
    last_drawn_icon: str | None = None
    last_raster_mono = 0.0

    renderer.clear_all()
    stdscr.timeout(-1)

    while True:
        filtered = [
            a
            for a in apps
            if not filter_text
            or filter_text.lower() in a.display_name.lower()
            or filter_text.lower() in a.resource_class.lower()
        ]

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        title = f" FreezerCTL — Pick Allowlisted Apps ({len(selected)} selected) "
        _safe_addstr(stdscr, 0, 0, title.ljust(max(0, max_x - 1)), theme.badge_accent)

        search_label = " ⌕ Filter: " if caps.unicode else " / Filter: "
        _safe_addstr(stdscr, 2, 1, search_label, theme.key | curses.A_BOLD)
        sx = 1 + display_width(search_label)
        if filtering:
            _safe_addstr(stdscr, 2, sx, f"{filter_text}_", theme.ice | curses.A_BOLD)
            _safe_addstr(
                stdscr,
                2,
                sx + display_width(filter_text) + 2,
                "(Enter/Esc to finish typing)",
                theme.dim,
            )
        else:
            shown_filter = filter_text if filter_text else "press / to search..."
            _safe_addstr(
                stdscr,
                2,
                sx,
                shown_filter,
                theme.ice if filter_text else theme.dim,
            )

        show_preview = max_x >= 84 and max_y >= 15
        content_top = 4
        content_h = max(4, max_y - content_top - 2)
        preview_w = 34 if show_preview else 0
        list_w = max(24, max_x - 2 - (preview_w + 1 if show_preview else 0))

        viewport_h = max(1, content_h - 2)
        cursor, scroll = compute_scroll_window(len(filtered), cursor, scroll, viewport_h)
        if scroll != prev_scroll:
            force_gfx = True
            prev_scroll = scroll

        count_hint = f"{cursor + 1}/{len(filtered)}" if filtered else "0/0"
        _draw_box(
            stdscr,
            content_top,
            1,
            content_h,
            list_w,
            title="Installed & Running GUI Apps",
            right_title=count_hint,
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=theme.dim,
            unicode_ok=caps.unicode,
        )

        if not filtered:
            _safe_addstr(stdscr, content_top + 2, 4, "(no matching apps)", theme.dim)
        else:
            inner_w = max(10, list_w - 4)
            for row_offset in range(viewport_h):
                idx = scroll + row_offset
                if idx >= len(filtered):
                    break
                app = filtered[idx]
                ry = content_top + 1 + row_offset
                is_sel = idx == cursor
                checked = app.resource_class in selected

                mark = "[✓]" if (checked and caps.unicode) else ("[x]" if checked else "[ ]")
                run_tag = " ● running" if (app.running and caps.unicode) else (" [running]" if app.running else "")
                if app.has_tray:
                    run_tag += " [Tray]" if not app.is_autostart else " [Tray·Auto]"
                override_mode = app_modes.get(app.resource_class, "") if checked else ""
                override_delay = app_delays.get(app.resource_class) if checked else None
                override_badge = _format_app_override_badge(override_mode, override_delay)
                base_label = (
                    f"{app.display_name} ({app.resource_class})"
                    if app.display_name.lower() != app.resource_class.lower()
                    else app.display_name
                )

                if is_sel:
                    left_part = f" {mark} {base_label}{run_tag}"
                    if override_badge:
                        gap = max(1, inner_w - display_width(left_part) - display_width(override_badge) - 1)
                        line = left_part + (" " * gap) + override_badge + " "
                    else:
                        line = left_part
                    pad = max(0, inner_w - display_width(line))
                    _safe_addstr(stdscr, ry, 2, line + (" " * pad), theme.selected)
                else:
                    _safe_addstr(stdscr, ry, 3, mark, (theme.ok | curses.A_BOLD) if checked else theme.dim)
                    _safe_addstr(
                        stdscr,
                        ry,
                        7,
                        app.display_name,
                        curses.A_BOLD if checked else 0,
                    )
                    pos_x = 7 + display_width(app.display_name)
                    max_label_x = 2 + inner_w - (display_width(override_badge) + 2 if override_badge else 0)
                    if app.display_name.lower() != app.resource_class.lower() and pos_x + 4 < max_label_x:
                        cls_txt = f" ({app.resource_class})"
                        _safe_addstr(stdscr, ry, pos_x, cls_txt, theme.dim)
                        pos_x += display_width(cls_txt)
                    if run_tag and pos_x + 2 < max_label_x:
                        _safe_addstr(stdscr, ry, pos_x, run_tag, theme.ok)
                    if override_badge:
                        b_attr = (
                            (theme.ice | curses.A_BOLD)
                            if override_mode == "fullscreen"
                            else ((theme.accent | curses.A_BOLD) if override_mode == "unfocused" else (theme.key | curses.A_BOLD))
                        )
                        _safe_addstr(
                            stdscr,
                            ry,
                            2 + inner_w - display_width(override_badge) - 1,
                            override_badge,
                            b_attr,
                        )

            _draw_scrollbar(
                stdscr,
                content_top + 1,
                1 + list_w - 2,
                viewport_h,
                len(filtered),
                scroll,
                theme,
                unicode_ok=caps.unicode,
            )

        pending_icon: tuple[str, int, int, int, int] | None = None
        if show_preview:
            px = 2 + list_w
            _draw_box(
                stdscr,
                content_top,
                px,
                content_h,
                preview_w,
                title="App Preview",
                border_attr=theme.border,
                title_attr=theme.accent | curses.A_BOLD,
                unicode_ok=caps.unicode,
            )
            if filtered:
                app = filtered[cursor]
                checked = app.resource_class in selected
                if caps.has_graphics:
                    max_icols = min(10, preview_w - 6)
                    max_irows = 4
                    box_col = px + (preview_w - max_icols) // 2
                    pending_icon = (app.icon_name, content_top + 2, box_col, max_icols, max_irows)
                    info_y = content_top + 2 + max_irows + 1
                else:
                    info_y = content_top + 2

                inner_pw = preview_w - 4
                _safe_addstr(stdscr, info_y, px + 2, app.display_name[:inner_pw], curses.A_BOLD | theme.ice)
                _safe_addstr(stdscr, info_y + 1, px + 2, f"class: {app.resource_class}"[:inner_pw], theme.dim)

                if checked:
                    _safe_addstr(stdscr, info_y + 3, px + 2, " ALLOWLISTED ", theme.badge_ok)
                else:
                    _safe_addstr(stdscr, info_y + 3, px + 2, " NOT SELECTED ", theme.dim)

                override_mode = app_modes.get(app.resource_class, "") if checked else ""
                override_delay = app_delays.get(app.resource_class) if checked else None
                if checked:
                    mode_disp = override_mode if override_mode else f"default ({global_mode})"
                    delay_disp = f"{override_delay}s" if override_delay is not None else f"default ({global_delay}s)"
                    m_attr = (
                        (theme.ice | curses.A_BOLD)
                        if override_mode == "fullscreen"
                        else ((theme.accent | curses.A_BOLD) if override_mode == "unfocused" else theme.dim)
                    )
                    d_attr = (theme.key | curses.A_BOLD) if override_delay is not None else theme.dim
                    _safe_addstr(stdscr, info_y + 5, px + 2, f"Mode:  {mode_disp}"[:inner_pw], m_attr)
                    _safe_addstr(stdscr, info_y + 6, px + 2, f"Timer: {delay_disp}"[:inner_pw], d_attr)
                    if info_y + 8 < content_top + content_h - 1:
                        _safe_addstr(stdscr, info_y + 8, px + 2, "[m] Mode   [t] Timer"[:inner_pw], theme.key)
                    note_y = info_y + 10
                else:
                    run_dot = "●" if caps.unicode else "*"
                    idle_dot = "○" if caps.unicode else "-"
                    if app.running:
                        _safe_addstr(
                            stdscr, info_y + 5, px + 2, f"{run_dot} Currently running in KWin"[:inner_pw], theme.ok
                        )
                    else:
                        _safe_addstr(
                            stdscr, info_y + 5, px + 2, f"{idle_dot} Installed desktop app"[:inner_pw], theme.dim
                        )
                    cur_y = info_y + 6
                    if app.has_tray and cur_y < content_top + content_h - 1:
                        tray_lbl = (
                            f"{run_dot} System tray (autostart)"
                            if app.is_autostart
                            else f"{run_dot} System tray app"
                        )
                        _safe_addstr(stdscr, cur_y, px + 2, tray_lbl[:inner_pw], theme.accent)
                        cur_y += 1
                    cur_y += 1
                    if cur_y < content_top + content_h - 1:
                        _safe_addstr(stdscr, cur_y, px + 2, "[Space] Add to allowlist"[:inner_pw], theme.key)
                    note_y = cur_y + 2

                if note_y < content_top + content_h - 1:
                    _safe_addstr(stdscr, note_y, px + 2, "Core system apps are always"[:inner_pw], theme.dim)
                if note_y + 1 < content_top + content_h - 1:
                    _safe_addstr(stdscr, note_y + 1, px + 2, "protected from freezing."[:inner_pw], theme.dim)

        hints = "[Space] Toggle  [m] App Mode  [t] App Timer  [/] Search  [Enter] Save & Reload  [q/Esc] Cancel"
        _safe_addstr(stdscr, max_y - 1, 0, f" {hints} ".ljust(max(0, max_x - 1)), theme.footer)
        force_gfx, last_drawn_icon, last_raster_mono, icon_pending_settle = _refresh_with_icon(
            stdscr,
            renderer,
            caps,
            pending_icon=pending_icon,
            slot_id=3,
            force_gfx=force_gfx,
            last_drawn_icon=last_drawn_icon,
            last_raster_mono=last_raster_mono,
            base_timeout_ms=-1,
        )

        ch = stdscr.getch()
        if ch == -1:
            if icon_pending_settle:
                icon_pending_settle = False
                last_raster_mono = 0.0
                stdscr.timeout(-1)
            continue
        if ch == curses.KEY_RESIZE:
            renderer.clear_all()
            icon_pending_settle = False
            last_drawn_icon = None
            force_gfx = True
            continue

        if filtering:
            icon_pending_settle = False
            last_raster_mono = 0.0
            if ch in (10, 13, 27):
                filtering = False
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                filter_text = filter_text[:-1]
                cursor = scroll = 0
                force_gfx = True
            elif 32 <= ch <= 126:
                filter_text += chr(ch)
                cursor = scroll = 0
                force_gfx = True
            continue

        if ch in (ord("q"), ord("Q"), 27):
            renderer.clear_all()
            return False, "App picker cancelled."
        if ch == ord("/"):
            filtering = True
            icon_pending_settle = False
        elif ch in _NAV_KEYS:
            cursor = _apply_nav_key_and_coalesce(
                stdscr,
                ch,
                cursor=cursor,
                total=len(filtered),
                viewport_h=viewport_h,
                restore_timeout_ms=-1,
            )
        elif ch == ord(" "):
            icon_pending_settle = False
            if filtered:
                cls = filtered[cursor].resource_class
                if cls in selected:
                    selected.remove(cls)
                    app_modes.pop(cls, None)
                    app_delays.pop(cls, None)
                else:
                    selected.add(cls)
        elif ch in (ord("m"), ord("M")):
            icon_pending_settle = False
            if filtered:
                cls = filtered[cursor].resource_class
                cur_mode = app_modes.get(cls, "") if cls in selected else ""
                nxt = cycle_app_mode(cur_mode)
                if nxt:
                    selected.add(cls)
                    app_modes[cls] = nxt
                else:
                    app_modes.pop(cls, None)
        elif ch in (ord("t"), ord("T")):
            icon_pending_settle = False
            if filtered:
                cls = filtered[cursor].resource_class
                cur_delay = app_delays.get(cls) if cls in selected else None
                nxt_delay = cycle_app_delay(cur_delay)
                if nxt_delay is not None:
                    selected.add(cls)
                    app_delays[cls] = nxt_delay
                else:
                    app_delays.pop(cls, None)
        elif ch in (10, 13):
            renderer.clear_all()
            saved, saved_modes, saved_delays = save_allowlist_and_overrides_to_config(
                cfg_path, sorted(selected), app_modes, app_delays
            )
            ok, msg = reload_callback()
            notes: list[str] = []
            if saved_modes:
                notes.append(f"{len(saved_modes)} mode(s)")
            if saved_delays:
                notes.append(f"{len(saved_delays)} timer(s)")
            override_note = f" ({', '.join(notes)})" if notes else ""
            if ok:
                return True, f"Saved {len(saved)} app(s){override_note} and reloaded daemon."
            return True, f"Saved {len(saved)} app(s){override_note} ({msg})."


def run_tui_picker_only(
    cfg_path: Path,
    tracked_classes: list[str],
    reload_callback: Callable[[], tuple[bool, str]],
    *,
    disable_graphics: bool = False,
    theme_name: str | None = None,
) -> tuple[bool, str]:
    """Run just the curses app picker standalone (used by freezerctl pick --tui)."""
    caps = detect_terminal_capabilities(probe_tty=True, disable_graphics=disable_graphics)
    renderer = TerminalImageRenderer(caps)
    result: list[tuple[bool, str]] = [(False, "Cancelled")]
    init_theme = _resolve_initial_theme_name(cfg_path, theme_name)

    os.environ.setdefault("ESCDELAY", "25")

    def _entry(stdscr: Any) -> None:
        _configure_curses_screen(stdscr)
        theme = _Theme(init_theme)
        try:
            result[0] = _run_curses_app_picker(
                stdscr,
                cfg_path,
                tracked_classes,
                reload_callback,
                theme=theme,
                caps=caps,
                renderer=renderer,
            )
        finally:
            renderer.clear_all()

    curses.wrapper(_entry)
    return result[0]


# ---------------------------------------------------------------------------
# Sub-screen 4: Profiles & Laptop AC/Battery Power Switching
# ---------------------------------------------------------------------------


def _run_profiles_view(
    stdscr: Any,
    *,
    cfg_path: Path,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
    status_cache: _StatusCache,
    do_reload: Callable[[], tuple[bool, str]],
) -> None:
    """Manage general profiles and automatic laptop Plugged-In vs Battery profile switching."""
    renderer.clear_all()
    cursor = 0
    scroll = 0
    toast = _Toast()
    status_cache.invalidate()
    cfg = load_config(cfg_path)
    cfg_dirty = False

    while True:
        stdscr.timeout(1000)
        status = status_cache.get()
        if cfg_dirty:
            cfg = load_config(cfg_path)
            cfg_dirty = False
        all_profs = cfg.all_profiles()
        profile_names = ["default"] + sorted(all_profs.keys())

        power = status.get("power") or {}
        has_bat = bool(power.get("has_battery"))
        on_bat = bool(power.get("on_battery"))
        active_prof = str(status.get("active_profile") or cfg.active_profile or "default")

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        hdr = " FreezerCTL — Profiles & Power "
        _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_accent)

        # Top Power & Auto-Switch Summary Card
        box_w = max(32, max_x - 2)
        pwr_h = 5
        _draw_box(
            stdscr,
            2,
            1,
            pwr_h,
            box_w,
            title="Power & Auto-Switch",
            right_title="Auto AC/Battery: ON" if cfg.auto_power_profiles else "Auto AC/Battery: OFF",
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=(theme.ok | curses.A_BOLD) if cfg.auto_power_profiles else theme.dim,
            unicode_ok=caps.unicode,
        )

        if has_bat:
            pwr_label = (
                ("🔋 On Battery" if caps.unicode else "On Battery")
                if on_bat
                else ("🔌 Plugged In (AC)" if caps.unicode else "Plugged In (AC)")
            )
            pwr_attr = (theme.warn | curses.A_BOLD) if on_bat else (theme.ok | curses.A_BOLD)
        else:
            pwr_label = "🖥 Desktop / AC (no battery detected)" if caps.unicode else "Desktop / AC"
            pwr_attr = theme.dim

        _safe_addstr(stdscr, 3, 3, "Power Source:", theme.dim)
        _safe_addstr(stdscr, 3, 17, pwr_label, pwr_attr)
        _safe_addstr(stdscr, 4, 3, "Active Profile:", theme.dim)
        _safe_addstr(stdscr, 4, 19, active_prof, theme.ice | curses.A_BOLD)
        if cfg.auto_power_profiles:
            _safe_addstr(
                stdscr,
                4,
                21 + display_width(active_prof),
                "(auto-selected by power)",
                theme.ok,
            )
        _safe_addstr(
            stdscr,
            5,
            3,
            f"Plugged-In [1]: {cfg.ac_profile}    |    Battery [2]: {cfg.battery_profile}    |    [a] Toggle Auto-Switch",
            theme.dim,
        )

        # Profiles List Card
        list_y = 2 + pwr_h
        footer_rows = 2 if max_y >= 10 else 1
        list_h = max(5, max_y - list_y - footer_rows)
        viewport_h = max(1, list_h - 2)
        cursor, scroll = compute_scroll_window(len(profile_names), cursor, scroll, viewport_h)

        _draw_box(
            stdscr,
            list_y,
            1,
            list_h,
            box_w,
            title="Profiles (customize [profiles.<name>] in config.toml)",
            right_title=f"{cursor + 1}/{len(profile_names)}",
            border_attr=theme.border,
            title_attr=theme.accent | curses.A_BOLD,
            right_attr=theme.dim,
            unicode_ok=caps.unicode,
        )

        inner_w = max(20, box_w - 4)
        for row_i in range(viewport_h):
            idx = scroll + row_i
            if idx >= len(profile_names):
                break
            pname = profile_names[idx]
            ry = list_y + 1 + row_i
            is_sel = idx == cursor

            if pname == "default":
                p_mode = cfg.trigger_mode
                p_delay = cfg.debounce_seconds
                desc = f"Base config ({p_mode}, {p_delay}s)"
            else:
                prof = all_profs[pname]
                p_mode = prof.trigger_mode or cfg.trigger_mode
                p_delay = prof.debounce_seconds if prof.debounce_seconds is not None else cfg.debounce_seconds
                desc = f"mode={p_mode}, delay={p_delay}s"

            tags: list[str] = []
            if pname == active_prof:
                tags.append("ACTIVE")
            if pname == cfg.ac_profile:
                tags.append("AC")
            if pname == cfg.battery_profile:
                tags.append("BAT")
            badge_str = " ".join(f"[{t}]" for t in tags)

            if is_sel:
                left = f" ▸ {pname:<14} {desc}" if caps.unicode else f" > {pname:<14} {desc}"
                gap = max(1, inner_w - display_width(left) - display_width(badge_str) - 1)
                line = left + (" " * gap) + badge_str + " "
                pad = max(0, inner_w - display_width(line))
                _safe_addstr(stdscr, ry, 2, line + (" " * pad), theme.selected)
            else:
                name_attr = (theme.ice | curses.A_BOLD) if pname == active_prof else curses.A_BOLD
                _safe_addstr(stdscr, ry, 4, f"{pname:<14}", name_attr)
                _safe_addstr(stdscr, ry, 19, desc, theme.dim)
                if badge_str and inner_w > display_width(badge_str) + 34:
                    b_attr = (theme.ok | curses.A_BOLD) if "ACTIVE" in tags else theme.accent
                    _safe_addstr(
                        stdscr,
                        ry,
                        2 + inner_w - display_width(badge_str) - 1,
                        badge_str,
                        b_attr,
                    )

        _draw_scrollbar(
            stdscr,
            list_y + 1,
            1 + box_w - 2,
            viewport_h,
            len(profile_names),
            scroll,
            theme,
            unicode_ok=caps.unicode,
        )

        hints = "[Enter] Activate  [a] Auto AC/Bat  [1] Set AC  [2] Set Battery  [m] Edit Mode  [d] Edit Delay  [q/Esc] Back"
        _draw_footer(stdscr, max_y, max_x, toast, hints, theme)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (-1, curses.KEY_RESIZE):
            continue
        if ch in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
            return
        if ch in (curses.KEY_UP, ord("k")):
            cursor = (cursor - 1) % len(profile_names)
        elif ch in (curses.KEY_DOWN, ord("j")):
            cursor = (cursor + 1) % len(profile_names)
        elif ch in (ord("a"), ord("A")):
            new_auto = not cfg.auto_power_profiles
            set_config_key(cfg_path, "auto_power_profiles", new_auto)
            ok, msg = do_reload()
            cfg_dirty = True
            status_cache.invalidate()
            toast.show(
                f"Auto AC/Battery switching -> {'ON' if new_auto else 'OFF'}. {msg}",
                "ok" if ok else "warn",
            )
        elif ch in (10, 13):
            chosen = profile_names[cursor]
            set_config_key(cfg_path, "auto_power_profiles", False)
            set_config_key(cfg_path, "active_profile", chosen)
            ok, msg = do_reload()
            cfg_dirty = True
            status_cache.invalidate()
            toast.show(f"Activated profile '{chosen}' (manual). {msg}", "ok" if ok else "warn")
        elif ch == ord("1"):
            chosen = profile_names[cursor]
            set_config_key(cfg_path, "ac_profile", chosen)
            ok, msg = do_reload()
            cfg_dirty = True
            status_cache.invalidate()
            toast.show(f"Plugged-In (AC) profile -> '{chosen}'. {msg}", "ok" if ok else "warn")
        elif ch == ord("2"):
            chosen = profile_names[cursor]
            set_config_key(cfg_path, "battery_profile", chosen)
            ok, msg = do_reload()
            cfg_dirty = True
            status_cache.invalidate()
            toast.show(f"Battery profile -> '{chosen}'. {msg}", "ok" if ok else "warn")
        elif ch in (ord("m"), ord("M")):
            chosen = profile_names[cursor]
            cur_mode = (
                cfg.trigger_mode
                if chosen == "default"
                else (all_profs[chosen].trigger_mode or cfg.trigger_mode)
            )
            nxt_mode = "fullscreen" if cur_mode == "unfocused" else "unfocused"
            save_profile_override(cfg_path, chosen, "trigger_mode", nxt_mode)
            ok, msg = do_reload()
            cfg_dirty = True
            status_cache.invalidate()
            toast.show(f"Profile '{chosen}' mode -> {nxt_mode}. {msg}", "ok" if ok else "warn")
        elif ch in (ord("d"), ord("D")):
            chosen = profile_names[cursor]
            cur_del = (
                cfg.debounce_seconds
                if chosen == "default"
                else (
                    all_profs[chosen].debounce_seconds
                    if all_profs[chosen].debounce_seconds is not None
                    else cfg.debounce_seconds
                )
            )
            nxt_del = cycle_app_delay(cur_del) or PER_APP_DELAY_PRESETS[0]
            save_profile_override(cfg_path, chosen, "debounce_seconds", nxt_del)
            ok, msg = do_reload()
            cfg_dirty = True
            status_cache.invalidate()
            toast.show(f"Profile '{chosen}' delay -> {nxt_del}s. {msg}", "ok" if ok else "warn")


# ---------------------------------------------------------------------------
# Sub-screen 4a: Theme & Appearance Picker (Live Preview)
# ---------------------------------------------------------------------------


def _run_theme_picker_view(
    stdscr: Any,
    *,
    cfg_path: Path,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
) -> tuple[bool, str]:
    """Interactive split-pane Theme Picker with live instant TUI preview."""
    renderer.clear_all()
    original_spec = theme.spec
    themes = list_themes()
    if not themes:
        return False, "No themes available."

    cursor = 0
    for idx, spec in enumerate(themes):
        if spec.name == original_spec.name:
            cursor = idx
            break
    scroll = 0
    toast = _Toast()
    sample_wave = [12, 24, 38, 52, 65, 58, 72, 84, 78, 62, 48, 36, 44, 58, 70, 88, 92, 76, 54, 40]

    def _source_tag(src_kind: str) -> str:
        if src_kind == "dynamic":
            return "KDE Sync"
        if src_kind == "custom":
            return "Custom"
        return "Built-in"

    while True:
        preview = themes[cursor]
        theme.apply(spec=preview)

        stdscr.timeout(-1)
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        hdr = f" FreezerCTL — Theme & Appearance  [{preview.label}] "
        _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_accent)

        body_y = 2
        footer_rows = 2 if max_y >= 10 else 1
        body_h = max(6, max_y - body_y - footer_rows)
        split_mode = max_x >= 70

        if split_mode:
            left_w = min(38, max(26, max_x // 3 + 4))
            right_x = 1 + left_w + 1
            right_w = max(24, max_x - right_x - 1)
        else:
            left_w = max(28, max_x - 2)
            right_x = 1
            right_w = 0

        viewport_h = max(1, body_h - 2)
        cursor, scroll = compute_scroll_window(len(themes), cursor, scroll, viewport_h)

        # Left pane: theme list
        _draw_box(
            stdscr,
            body_y,
            1,
            body_h,
            left_w,
            title="Themes (Live Preview)",
            right_title=f"{cursor + 1}/{len(themes)}",
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=theme.key,
            unicode_ok=caps.unicode,
        )

        inner_left_w = max(12, left_w - 4)
        for row_off in range(viewport_h):
            idx = scroll + row_off
            if idx >= len(themes):
                break
            spec = themes[idx]
            ry = body_y + 1 + row_off
            is_sel = idx == cursor
            is_active = spec.name == original_spec.name
            mark = ("● " if caps.unicode else "* ") if is_active else "  "
            tag = _source_tag(spec.source) if spec.source != "builtin" else ""
            if is_sel:
                arrow = "▸ " if caps.unicode else "> "
                left_txt = f" {arrow}{mark}{spec.label}"
                gap = max(1, inner_left_w - display_width(left_txt) - display_width(tag) - 1)
                full = left_txt + (" " * gap) + tag + " "
                pad = max(0, inner_left_w - display_width(full))
                _safe_addstr(stdscr, ry, 2, (full + (" " * pad))[:inner_left_w], theme.selected)
            else:
                _safe_addstr(stdscr, ry, 3, mark, (theme.ok | curses.A_BOLD) if is_active else theme.dim)
                _safe_addstr(stdscr, ry, 5, spec.label, curses.A_BOLD if is_active else 0)
                if tag and inner_left_w > display_width(spec.label) + display_width(tag) + 6:
                    tx = 2 + inner_left_w - display_width(tag) - 1
                    _safe_addstr(stdscr, ry, tx, tag, theme.accent)

        _draw_scrollbar(
            stdscr,
            body_y + 1,
            1 + left_w - 2,
            viewport_h,
            len(themes),
            scroll,
            theme,
            unicode_ok=caps.unicode,
        )

        # Right pane: live preview card
        if split_mode and right_w >= 24:
            _draw_box(
                stdscr,
                body_y,
                right_x,
                body_h,
                right_w,
                title=f"Preview: {preview.label}",
                right_title=_source_tag(preview.source),
                border_attr=theme.border,
                title_attr=theme.accent | curses.A_BOLD,
                right_attr=theme.dim,
                unicode_ok=caps.unicode,
            )
            px = right_x + 2
            pw = max(16, right_w - 4)
            py = body_y + 1
            max_py = body_y + body_h - 2

            # Description
            for line in (textwrap.wrap(preview.description, width=pw) or [preview.description])[:2]:
                if py <= max_py:
                    _safe_addstr(stdscr, py, px, line, theme.dim)
                    py += 1

            # Mini banner preview
            if py + 3 <= max_py and pw >= 41:
                py += 1
                b_attrs = (
                    theme.banner1 | curses.A_BOLD,
                    theme.banner2 | curses.A_BOLD,
                    theme.banner3 | curses.A_BOLD,
                )
                for bi in range(3):
                    if py <= max_py:
                        _safe_addstr(stdscr, py, px, BANNER_LEFT[bi], b_attrs[bi])
                        _safe_addstr(
                            stdscr,
                            py,
                            px + len(BANNER_LEFT[bi]) + 2,
                            BANNER_RIGHT[bi],
                            theme.accent | curses.A_BOLD,
                        )
                        py += 1
            elif py + 1 <= max_py:
                py += 1
                _safe_addstr(stdscr, py, px, "FreezerCTL", theme.banner1 | curses.A_BOLD)
                py += 1

            # Status pills
            if py + 1 <= max_py:
                py += 1
                pills = [
                    (" ● ACTIVE " if caps.unicode else " * ACTIVE ", theme.badge_ok),
                    (" ❄ FROZEN " if caps.unicode else " * FROZEN ", theme.badge_ice),
                    (" ⏳ GUARD " if caps.unicode else " ! GUARD ", theme.badge_warn),
                    (" ✕ ALERT " if caps.unicode else " X ALERT ", theme.badge_err),
                ]
                cx = px
                for txt, attr in pills:
                    w = display_width(txt)
                    if cx + w <= px + pw:
                        _safe_addstr(stdscr, py, cx, txt, attr)
                        cx += w + 1
                py += 1

            # Semantic accents & keys row
            if py + 1 <= max_py:
                py += 1
                _safe_addstr(stdscr, py, px, "[Enter]", theme.key | curses.A_BOLD)
                _safe_addstr(stdscr, py, px + 8, "Apply  ", 0)
                if px + 16 < px + pw:
                    _safe_addstr(stdscr, py, px + 16, "OK", theme.ok | curses.A_BOLD)
                    _safe_addstr(stdscr, py, px + 20, "Warn", theme.warn | curses.A_BOLD)
                    _safe_addstr(stdscr, py, px + 26, "Err", theme.err | curses.A_BOLD)
                    _safe_addstr(stdscr, py, px + 31, "Ice", theme.ice | curses.A_BOLD)
                py += 1

            # Sample selected row
            if py + 1 <= max_py:
                py += 1
                sel_sample = (" ▸ [v] Frozen & Postponed Apps" if caps.unicode else " > [v] Frozen & Postponed Apps")
                sel_line = sel_sample.ljust(pw)[:pw]
                _safe_addstr(stdscr, py, px, sel_line, theme.selected)
                py += 1

            # Sample Braille CPU/RAM graph preview
            if py + 3 <= max_py:
                py += 1
                _safe_addstr(stdscr, py, px, "Monitor Graph Preview:", theme.ice | curses.A_BOLD)
                py += 1
                g_rows = min(3, max_py - py)
                if g_rows >= 1:
                    graph_lines = render_braille_graph(
                        sample_wave,
                        min(pw, 38),
                        g_rows,
                        max_val=100.0,
                        unicode_ok=caps.unicode,
                    )
                    g_attrs = (theme.err, theme.warn, theme.ok)
                    for gi, gline in enumerate(graph_lines):
                        if py <= max_py:
                            _safe_addstr(stdscr, py, px, gline, g_attrs[min(gi, len(g_attrs) - 1)])
                            py += 1

            # Custom themes folder hint
            if max_py >= body_y + body_h - 2 and py <= max_py:
                tdir = str(default_themes_dir()).replace(str(Path.home()), "~")
                _safe_addstr(stdscr, max_py, px, f"Custom themes: {tdir}/*.toml"[:pw], theme.dim)

        hints = "[↑/↓/j/k] Live Preview  [Enter] Save Theme  [r] Reload Custom  [q/Esc] Cancel"
        _draw_footer(stdscr, max_y, max_x, toast, hints, theme)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (-1, curses.KEY_RESIZE):
            continue
        if ch in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
            theme.apply(spec=original_spec)
            return False, "Theme unchanged."
        if ch in (curses.KEY_UP, ord("k")):
            cursor = (cursor - 1) % len(themes)
        elif ch in (curses.KEY_DOWN, ord("j")):
            cursor = (cursor + 1) % len(themes)
        elif ch == curses.KEY_PPAGE:
            cursor = max(0, cursor - viewport_h)
        elif ch == curses.KEY_NPAGE:
            cursor = min(len(themes) - 1, cursor + viewport_h)
        elif ch == curses.KEY_HOME:
            cursor = 0
        elif ch == curses.KEY_END:
            cursor = len(themes) - 1
        elif ch in (ord("r"), ord("R")):
            cur_name = themes[cursor].name
            themes = list_themes()
            cursor = next((i for i, t in enumerate(themes) if t.name == cur_name), 0)
            toast.show(f"Reloaded {len(themes)} theme(s).", "info")
        elif ch in (10, 13):
            chosen = themes[cursor]
            theme.apply(spec=chosen)
            set_config_key(cfg_path, "theme", chosen.name)
            return True, f"Theme -> {chosen.label} (saved to config.toml)."


# ---------------------------------------------------------------------------
# Sub-screen 4b: System Doctor (Health, Dependencies & Quick Fixes)
# ---------------------------------------------------------------------------


def _build_doctor_display_rows(
    report: DoctorReport,
    *,
    max_width: int,
    unicode_ok: bool,
) -> list[tuple[str, str, str]]:
    """Build scrollable display rows: (kind, badge, text).

    kind is one of: 'cat', 'ok', 'warn', 'fail', 'fix', 'blank'.
    """
    rows: list[tuple[str, str, str]] = []
    last_cat = ""
    text_w = max(20, max_width - 12)
    for chk in report.checks:
        if chk.category != last_cat:
            if rows:
                rows.append(("blank", "", ""))
            rows.append(("cat", "", chk.category))
            last_cat = chk.category
        if chk.status == "ok":
            badge = "✓ OK  " if unicode_ok else "[OK]  "
        elif chk.status == "warn":
            badge = "▲ WARN" if unicode_ok else "[WARN]"
        else:
            badge = "✕ FAIL" if unicode_ok else "[FAIL]"
        full_line = f"{chk.name}: {chk.detail}"
        wrapped = textwrap.wrap(full_line, width=text_w) or [full_line]
        for idx, seg in enumerate(wrapped):
            rows.append((chk.status, badge if idx == 0 else "      ", seg))
        if chk.fix_hint and chk.status in ("warn", "fail"):
            arrow = "↳ Fix: " if unicode_ok else "-> Fix: "
            fix_wrapped = textwrap.wrap(f"{arrow}{chk.fix_hint}", width=max(16, text_w - 2)) or [
                f"{arrow}{chk.fix_hint}"
            ]
            for seg in fix_wrapped:
                rows.append(("fix", "      ", f"  {seg}"))
    return rows


def _wait_for_daemon_ready(
    probe_fn: Callable[[], dict[str, Any] | None],
    *,
    timeout: float = 1.5,
    interval: float = 0.1,
) -> bool:
    """Poll daemon D-Bus readiness briefly after a systemd restart."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            if probe_fn() is not None:
                return True
        except Exception:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(max(0.0, interval), remaining))


def _run_doctor_view(
    stdscr: Any,
    *,
    cfg_path: Path,
    state_file: Path | None,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
    status_cache: _StatusCache,
    do_thaw_all: Callable[[], tuple[bool, str]] | None = None,
) -> None:
    """Scrollable System Doctor diagnostics screen with built-in quick fixes."""
    renderer.clear_all()
    scroll = 0
    toast = _Toast()

    def _execute_doctor() -> tuple[DoctorReport, int]:
        t0 = time.monotonic()
        rep = run_doctor(
            cfg_path=cfg_path,
            state_file=state_file,
            probe_tty=False,
            detected_caps=caps,
        )
        elapsed_ms = max(1, int(round((time.monotonic() - t0) * 1000.0)))
        return rep, elapsed_ms

    report, elapsed_ms = _execute_doctor()

    while True:
        stdscr.timeout(-1)
        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        hdr = " FreezerCTL — System Doctor "
        _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_accent)

        box_w = max(32, max_x - 2)

        # Summary card
        sum_h = 3
        _draw_box(
            stdscr,
            2,
            1,
            sum_h,
            box_w,
            title="System Health",
            right_title=f"checked in {elapsed_ms}ms",
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=theme.dim,
            unicode_ok=caps.unicode,
        )
        if report.fail_count > 0:
            ov_txt = " ✕ ISSUES FOUND " if caps.unicode else " X ISSUES FOUND "
            ov_attr = theme.badge_err
        elif report.warn_count > 0:
            ov_txt = " ▲ WARNINGS " if caps.unicode else " ! WARNINGS "
            ov_attr = theme.badge_warn
        else:
            ov_txt = " ● ALL HEALTHY " if caps.unicode else " * ALL HEALTHY "
            ov_attr = theme.badge_ok

        cx = 3
        _safe_addstr(stdscr, 3, cx, ov_txt, ov_attr)
        cx += display_width(ov_txt) + 3
        ok_txt = f"{report.ok_count} OK"
        warn_txt = f"{report.warn_count} Warn"
        fail_txt = f"{report.fail_count} Fail"
        sep = "  ·  " if caps.unicode else "  |  "
        _safe_addstr(stdscr, 3, cx, ok_txt, theme.ok | curses.A_BOLD)
        cx += display_width(ok_txt)
        _safe_addstr(stdscr, 3, cx, sep, theme.dim)
        cx += display_width(sep)
        _safe_addstr(
            stdscr,
            3,
            cx,
            warn_txt,
            (theme.warn | curses.A_BOLD) if report.warn_count else theme.dim,
        )
        cx += display_width(warn_txt)
        _safe_addstr(stdscr, 3, cx, sep, theme.dim)
        cx += display_width(sep)
        _safe_addstr(
            stdscr,
            3,
            cx,
            fail_txt,
            (theme.err | curses.A_BOLD) if report.fail_count else theme.dim,
        )

        # Checks list card
        list_y = 2 + sum_h
        footer_rows = 2 if max_y >= 10 else 1
        list_h = max(5, max_y - list_y - footer_rows)
        viewport_h = max(1, list_h - 2)
        inner_w = max(20, box_w - 4)

        rows = _build_doctor_display_rows(report, max_width=inner_w, unicode_ok=caps.unicode)
        max_scroll = max(0, len(rows) - viewport_h)
        scroll = max(0, min(scroll, max_scroll))

        scroll_label = ""
        if len(rows) > viewport_h:
            end_row = min(len(rows), scroll + viewport_h)
            scroll_label = f"{scroll + 1}-{end_row}/{len(rows)}"

        _draw_box(
            stdscr,
            list_y,
            1,
            list_h,
            box_w,
            title="Diagnostics",
            right_title=scroll_label,
            border_attr=theme.border,
            title_attr=theme.accent | curses.A_BOLD,
            right_attr=theme.key,
            unicode_ok=caps.unicode,
        )

        for offset in range(viewport_h):
            idx = scroll + offset
            if idx >= len(rows):
                break
            kind, badge, text = rows[idx]
            ry = list_y + 1 + offset
            if kind == "blank":
                continue
            if kind == "cat":
                line = f"── {text} ──" if caps.unicode else f"-- {text} --"
                _safe_addstr(stdscr, ry, 3, line[:inner_w], theme.ice | curses.A_BOLD)
            elif kind == "fix":
                _safe_addstr(stdscr, ry, 3, f"{badge} {text}"[:inner_w], theme.warn)
            else:
                b_attr = (
                    (theme.ok | curses.A_BOLD)
                    if kind == "ok"
                    else ((theme.warn | curses.A_BOLD) if kind == "warn" else (theme.err | curses.A_BOLD))
                )
                _safe_addstr(stdscr, ry, 3, badge, b_attr)
                tx = 3 + display_width(badge) + 2
                avail = max(1, inner_w - display_width(badge) - 2)
                if ":" in text and badge.strip():
                    name_part, rest_part = text.split(":", 1)
                    _safe_addstr(stdscr, ry, tx, (name_part + ":")[:avail], curses.A_BOLD)
                    rem_x = tx + display_width(name_part) + 1
                    rem_w = max(0, inner_w - (rem_x - 3))
                    if rem_w > 0:
                        _safe_addstr(stdscr, ry, rem_x, rest_part[:rem_w], 0)
                else:
                    _safe_addstr(stdscr, ry, tx, text[:avail], 0)

        _draw_scrollbar(
            stdscr,
            list_y + 1,
            1 + box_w - 2,
            viewport_h,
            len(rows),
            scroll,
            theme,
            unicode_ok=caps.unicode,
        )

        hints = "[↑/↓/j/k] Scroll  [r] Re-run  [s] Restart Daemon  [l] Reload KWin  [w] Thaw All  [q/Esc] Back"
        _draw_footer(stdscr, max_y, max_x, toast, hints, theme)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (-1, curses.KEY_RESIZE):
            continue
        if ch in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
            return
        if ch in (curses.KEY_UP, ord("k")):
            scroll = max(0, scroll - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            scroll = min(max_scroll, scroll + 1)
        elif ch == curses.KEY_PPAGE:
            scroll = max(0, scroll - viewport_h)
        elif ch == curses.KEY_NPAGE:
            scroll = min(max_scroll, scroll + viewport_h)
        elif ch == curses.KEY_HOME:
            scroll = 0
        elif ch == curses.KEY_END:
            scroll = max_scroll
        elif ch in (ord("r"), ord("R")):
            report, elapsed_ms = _execute_doctor()
            status_cache.invalidate()
            toast.show("System Doctor refreshed.", "info")
        elif ch in (ord("s"), ord("S")):
            ok, msg = restart_daemon_action()
            if ok:
                _wait_for_daemon_ready(_default_daemon_status, timeout=1.5, interval=0.1)
            status_cache.invalidate()
            report, elapsed_ms = _execute_doctor()
            toast.show(msg, "ok" if ok else "err")
        elif ch in (ord("l"), ord("L")):
            ok, msg = reload_kwin_script_action()
            status_cache.invalidate()
            report, elapsed_ms = _execute_doctor()
            toast.show(msg, "ok" if ok else "err")
        elif ch in (ord("w"), ord("W")):
            if do_thaw_all is not None:
                ok, msg = do_thaw_all()
            else:
                ok, msg = False, "Thaw-all callback unavailable."
            status_cache.invalidate()
            report, elapsed_ms = _execute_doctor()
            toast.show(msg, "ok" if ok else "err")


# ---------------------------------------------------------------------------
# Sub-screen 5: Settings & Help Menu (Profiles + Monitor + Guards + Tutorial)
# ---------------------------------------------------------------------------


_PROFILE_OVERRIDABLE_KEYS = frozenset(
    {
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
    }
)


def _apply_settings_key_update(
    cfg_path: Path,
    status: dict[str, Any],
    key: str,
    compute_next: Callable[[Any], Any],
) -> tuple[Any, str]:
    """Update a setting in the active profile if overridden there, else in root config."""
    cfg = load_config(cfg_path)
    _, eff_prof = cfg.effective_for_power(False)
    active_prof = str(status.get("active_profile") or eff_prof or "default").strip().lower()
    if active_prof not in ("", "default", "base") and key in _PROFILE_OVERRIDABLE_KEYS:
        prof = cfg.all_profiles().get(active_prof)
        if prof is not None and getattr(prof, key, None) is not None:
            new_val = compute_next(getattr(prof, key))
            save_profile_override(cfg_path, active_prof, key, new_val)
            return new_val, active_prof
    new_val = compute_next(getattr(cfg, key))
    set_config_key(cfg_path, key, new_val)
    return new_val, "default"


def _build_settings_items(
    status: dict[str, Any],
    *,
    guards_expanded: bool,
    unicode_ok: bool,
    theme_name: str = DEFAULT_THEME_NAME,
    cfg: Config | None = None,
) -> list[tuple[str, str, str, str, bool]]:
    """Build rows: (key, label, badge, action_id, is_subitem)."""
    effective: dict[str, Any] = dict(status)
    if cfg is not None and not status.get("daemon_running"):
        eff_cfg, eff_prof = cfg.effective_for_power(False)
        cfg_defaults: dict[str, Any] = {
            "trigger_mode": eff_cfg.trigger_mode,
            "debounce_seconds": eff_cfg.debounce_seconds,
            "dry_run": eff_cfg.dry_run,
            "skip_if_playing_audio": eff_cfg.skip_if_playing_audio,
            "skip_if_busy": eff_cfg.skip_if_busy,
            "skip_if_inhibited": eff_cfg.skip_if_inhibited,
            "skip_tray_only_apps": eff_cfg.skip_tray_only_apps,
            "ipc_guard_mode": eff_cfg.ipc_guard_mode,
            "keep_other_monitor_fullscreen": eff_cfg.keep_other_monitor_fullscreen,
            "skip_fuse_mounts": eff_cfg.skip_fuse_mounts,
            "skip_visible_windows": eff_cfg.skip_visible_windows,
            "monitor_stats": eff_cfg.monitor_stats,
            "active_profile": eff_prof,
            "auto_power_profiles": eff_cfg.auto_power_profiles,
        }
        for k, v in cfg_defaults.items():
            if k not in effective or effective[k] is None:
                effective[k] = v

    mode = str(effective.get("trigger_mode") or "unfocused")
    raw_debounce = effective.get("debounce_seconds")
    debounce = int(raw_debounce) if raw_debounce is not None else 5
    dry = bool(effective.get("dry_run"))
    audio_on = bool(effective.get("skip_if_playing_audio", True))
    busy_on = bool(effective.get("skip_if_busy", True))
    inh_on = bool(effective.get("skip_if_inhibited", True))
    tray_on = bool(effective.get("skip_tray_only_apps", True))
    ipc_mode = str(effective.get("ipc_guard_mode") or "wake").strip().lower()
    ipc_badge = format_ipc_guard_badge(ipc_mode)
    other_mon_on = bool(effective.get("keep_other_monitor_fullscreen", True))
    fuse_on = bool(effective.get("skip_fuse_mounts", True))
    vis_on = bool(effective.get("skip_visible_windows", False))
    mon_on = bool(effective.get("monitor_stats", False))
    prof = str(effective.get("active_profile") or "default")
    auto_pwr = bool(effective.get("auto_power_profiles", False))
    prof_badge = f"{prof} (auto)" if auto_pwr else prof
    guards_txt, _ = _format_guards_summary(effective, unicode_ok=unicode_ok)
    arrow = ("▾" if guards_expanded else "▸") if unicode_ok else ("v" if guards_expanded else ">")
    nav_arrow = "▸" if unicode_ok else ">"

    items: list[tuple[str, str, str, str, bool]] = [
        ("p", f"Profiles & Power (AC / Battery) {nav_arrow}", prof_badge, "profiles", False),
        ("m", "Trigger Mode (unfocused <-> fullscreen)", mode, "switch_mode", False),
        ("d", "Freeze Delay (cycle 3s / 5s / 10s / 15s)", f"{debounce}s", "cycle_debounce", False),
        ("y", "Dry-Run Simulation Mode", "ON" if dry else "OFF", "toggle_dry_run", False),
        ("l", "Live CPU/RAM & Savings Monitor", "ON" if mon_on else "OFF", "toggle_monitor", False),
        (
            "o",
            f"Open Live Resource Monitor {nav_arrow}",
            "btop" if mon_on else "enable first",
            "open_monitor",
            False,
        ),
        ("g", f"Safety Guards {arrow}", guards_txt, "toggle_guards_group", False),
    ]
    if guards_expanded:
        items.extend(
            [
                ("a", "Audio Stream Guard (PipeWire / Pulse)", "ON" if audio_on else "OFF", "toggle_audio", True),
                ("b", "Busy Guard (CPU / Disk / Downloads)", "ON" if busy_on else "OFF", "toggle_busy", True),
                ("i", "App Inhibitor Guard (logind / PowerDevil)", "ON" if inh_on else "OFF", "toggle_inhibited", True),
                ("t", "Closed-to-Tray Guard (windowless tray apps)", "ON" if tray_on else "OFF", "toggle_tray", True),
                (
                    "c",
                    "Minimized Tray & IPC Guard (Smart Wake/Keep Awake/Off)",
                    ipc_badge,
                    "cycle_ipc_guard",
                    True,
                ),
                (
                    "f",
                    "Other-Monitor Fullscreen Guard (keep 2nd monitor top app awake)",
                    "ON" if other_mon_on else "OFF",
                    "toggle_other_monitor_fs",
                    True,
                ),
                (
                    "u",
                    "FUSE Mount Guard (AppImages / FUSE mounts)",
                    "ON" if fuse_on else "OFF",
                    "toggle_fuse",
                    True,
                ),
                (
                    "v",
                    "Skip Visible Windows (side-by-side / floating, opt.)",
                    "ON" if vis_on else "OFF (opt)",
                    "toggle_visible",
                    True,
                ),
            ]
        )
    items.extend(
        [
            ("T", f"Theme & Appearance {nav_arrow}", theme_name or DEFAULT_THEME_NAME, "theme_picker", False),
            ("D", f"System Doctor (Health & Dependencies) {nav_arrow}", "check", "doctor", False),
            ("R", "Reload config.toml", "live", "reload", False),
            ("?", "Tutorial & Help Guide", "guide", "tutorial", False),
            ("q", "Back to Dashboard", "", "back", False),
        ]
    )
    return items


def _run_settings_view(
    stdscr: Any,
    *,
    cfg_path: Path,
    theme: _Theme,
    caps: TerminalCapabilities,
    renderer: TerminalImageRenderer,
    desktop_map: dict[str, tuple[str, str]],
    status_cache: _StatusCache,
    do_reload: Callable[[], tuple[bool, str]],
    do_thaw_unit: Callable[[str], tuple[bool, str]],
    do_freeze_now: Callable[[], tuple[bool, str]],
    do_reset_stats: Callable[[], tuple[bool, str]],
    do_thaw_all: Callable[[], tuple[bool, str]] | None = None,
    state_file: Path | None = None,
) -> None:
    """Scrollable Settings & Help submenu with Profiles, btop Live Monitor, and Guards."""
    renderer.clear_all()
    cursor = 0
    scroll = 0
    guards_expanded = False
    toast = _Toast()

    def _enable_monitor_now() -> tuple[bool, str]:
        set_config_key(cfg_path, "monitor_stats", True)
        set_config_key(cfg_path, "monitor_prompted", True)
        ok, reload_msg = do_reload()
        return ok, f"Live CPU/RAM Monitor -> ON. {reload_msg}"

    def execute(action_id: str) -> bool:
        nonlocal guards_expanded
        if action_id == "back":
            return False
        if action_id == "toggle_guards_group":
            guards_expanded = not guards_expanded
            return True
        if action_id == "profiles":
            _run_profiles_view(
                stdscr,
                cfg_path=cfg_path,
                theme=theme,
                caps=caps,
                renderer=renderer,
                status_cache=status_cache,
                do_reload=do_reload,
            )
            status_cache.invalidate()
            return True
        if action_id == "open_monitor":
            run_resource_monitor_view(
                stdscr,
                cfg_path=cfg_path,
                theme=theme,
                caps=caps,
                renderer=renderer,
                desktop_map=desktop_map,
                status_cache=status_cache,
                do_thaw_unit=do_thaw_unit,
                do_freeze_now=do_freeze_now,
                do_reset_stats=do_reset_stats,
                do_enable_monitor=_enable_monitor_now,
                safe_addstr=_safe_addstr,
                display_width=display_width,
                format_friendly_app_name=format_friendly_app_name,
                compute_scroll_window=compute_scroll_window,
                draw_scrollbar=_draw_scrollbar,
                draw_footer=_draw_footer,
                toast_cls=_Toast,
            )
            status_cache.invalidate()
            return True
        if action_id == "theme_picker":
            ok, msg = _run_theme_picker_view(
                stdscr,
                cfg_path=cfg_path,
                theme=theme,
                caps=caps,
                renderer=renderer,
            )
            toast.show(msg, "ok" if ok else "info")
            return True
        if action_id == "doctor":
            _run_doctor_view(
                stdscr,
                cfg_path=cfg_path,
                state_file=state_file,
                theme=theme,
                caps=caps,
                renderer=renderer,
                status_cache=status_cache,
                do_thaw_all=do_thaw_all,
            )
            status_cache.invalidate()
            return True
        if action_id == "tutorial":
            _run_tutorial_view(stdscr, theme=theme, caps=caps, renderer=renderer)
            return True
        if action_id == "reload":
            ok, msg = do_reload()
            status_cache.invalidate()
            toast.show(msg, "ok" if ok else "err")
            return True
        cur_status = status_cache.get()
        if action_id == "switch_mode":
            new_mode, _ = _apply_settings_key_update(
                cfg_path,
                cur_status,
                "trigger_mode",
                lambda cur: "fullscreen" if cur == "unfocused" else "unfocused",
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Trigger mode -> {new_mode}. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "cycle_debounce":
            new_sec, _ = _apply_settings_key_update(
                cfg_path,
                cur_status,
                "debounce_seconds",
                cycle_debounce_seconds,
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Freeze delay -> {new_sec}s. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "toggle_dry_run":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "dry_run", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Dry-run -> {'ON' if new_val else 'OFF'}. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "toggle_monitor":
            cfg = load_config(cfg_path)
            new_val = not cfg.monitor_stats
            set_config_key(cfg_path, "monitor_stats", new_val)
            set_config_key(cfg_path, "monitor_prompted", True)
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(
                f"Live CPU/RAM Monitor -> {'ON' if new_val else 'OFF'}. {reload_msg}",
                "ok" if ok else "warn",
            )
            return True
        if action_id == "toggle_audio":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "skip_if_playing_audio", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Audio guard -> {'ON' if new_val else 'OFF'}. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "toggle_busy":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "skip_if_busy", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Busy guard -> {'ON' if new_val else 'OFF'}. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "toggle_inhibited":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "skip_if_inhibited", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Inhibitor guard -> {'ON' if new_val else 'OFF'}. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "toggle_tray":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "skip_tray_only_apps", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(f"Closed-to-tray guard -> {'ON' if new_val else 'OFF'}. {reload_msg}", "ok" if ok else "warn")
            return True
        if action_id == "cycle_ipc_guard":
            new_mode, _ = _apply_settings_key_update(
                cfg_path, cur_status, "ipc_guard_mode", cycle_ipc_guard_mode
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            desc_map = {
                "wake": "Smart Wake (freezes minimized, wakes on tray/IPC/LAN traffic, re-freezes after 15s)",
                "keep_awake": "Keep Awake (never freezes tray/service apps even when minimized)",
                "off": "OFF (no minimized tray/IPC guard)",
            }
            toast.show(
                f"Tray & IPC guard -> {desc_map.get(new_mode, new_mode)}. {reload_msg}",
                "ok" if ok else "warn",
                ttl=5.0,
            )
            return True
        if action_id == "toggle_other_monitor_fs":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "keep_other_monitor_fullscreen", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(
                f"Other-monitor fullscreen guard -> {'ON' if new_val else 'OFF'}. {reload_msg}",
                "ok" if ok else "warn",
            )
            return True
        if action_id == "toggle_fuse":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "skip_fuse_mounts", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(
                f"FUSE mount guard -> {'ON' if new_val else 'OFF'}. {reload_msg}",
                "ok" if ok else "warn",
            )
            return True
        if action_id == "toggle_visible":
            new_val, _ = _apply_settings_key_update(
                cfg_path, cur_status, "skip_visible_windows", lambda cur: not cur
            )
            ok, reload_msg = do_reload()
            status_cache.invalidate()
            toast.show(
                f"Skip visible/side-by-side windows -> {'ON' if new_val else 'OFF'}. {reload_msg}",
                "ok" if ok else "warn",
            )
            return True
        return True

    while True:
        stdscr.timeout(1000)
        status = status_cache.get()
        cfg_fallback: Config | None = None
        if not status.get("daemon_running"):
            try:
                cfg_fallback = load_config(cfg_path)
            except Exception:
                cfg_fallback = None
        items = _build_settings_items(
            status,
            guards_expanded=guards_expanded,
            unicode_ok=caps.unicode,
            theme_name=theme.name,
            cfg=cfg_fallback,
        )

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        hdr = " FreezerCTL — Settings & Help "
        _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_accent)

        box_y = 2
        footer_rows = 2 if max_y >= 10 else 1
        box_h = max(4, max_y - box_y - footer_rows)
        box_w = max(28, max_x - 2)
        viewport_h = max(1, box_h - 2)

        cursor, scroll = compute_scroll_window(len(items), cursor, scroll, viewport_h)

        scroll_label = f"{cursor + 1}/{len(items)}" if len(items) > viewport_h else ""
        _draw_box(
            stdscr,
            box_y,
            1,
            box_h,
            box_w,
            title="Configuration, Profiles & Monitoring",
            right_title=scroll_label,
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=theme.key,
            unicode_ok=caps.unicode,
        )

        inner_w = max(14, box_w - 4)
        for row_offset in range(viewport_h):
            idx = scroll + row_offset
            if idx >= len(items):
                break
            key, label, badge, action_id, is_sub = items[idx]
            ry = box_y + 1 + row_offset
            is_sel = idx == cursor
            indent = "   └─ " if (is_sub and caps.unicode) else ("   - " if is_sub else "")
            badge_txt = f"[{badge}]" if badge else ""

            if is_sel:
                left = f" ▸ {indent}[{key}] {label}" if caps.unicode else f" > {indent}[{key}] {label}"
                gap = max(1, inner_w - display_width(left) - display_width(badge_txt) - 1)
                line = left + (" " * gap) + badge_txt + " "
                pad = max(0, inner_w - display_width(line))
                _safe_addstr(stdscr, ry, 2, line + (" " * pad), theme.selected)
            else:
                kx = 3
                if indent:
                    _safe_addstr(stdscr, ry, kx, indent, theme.border)
                    kx += display_width(indent)
                _safe_addstr(stdscr, ry, kx, f"[{key}]", theme.key | curses.A_BOLD)
                lx = kx + display_width(f"[{key}]") + 1
                lbl_attr = (
                    curses.A_BOLD
                    if action_id in ("profiles", "open_monitor", "toggle_guards_group", "theme_picker", "doctor", "tutorial")
                    else 0
                )
                _safe_addstr(stdscr, ry, lx, label, lbl_attr)
                if badge_txt and inner_w > display_width(label) + display_width(badge_txt) + 12:
                    b_attr = theme.dim
                    if badge in ("ON", "KEEP AWAKE", "✓", "OK"):
                        b_attr = theme.ok | curses.A_BOLD
                    elif badge == "SMART WAKE":
                        b_attr = theme.ice | curses.A_BOLD
                    elif badge == "OFF (opt)" or badge == "enable first":
                        b_attr = theme.dim
                    elif badge == "OFF" or "off" in badge.lower() or "⚠" in badge:
                        b_attr = theme.err if "All off" in badge else theme.warn
                    elif action_id in ("switch_mode", "cycle_debounce", "profiles", "open_monitor"):
                        b_attr = theme.ice | curses.A_BOLD
                    elif action_id == "theme_picker":
                        b_attr = theme.accent | curses.A_BOLD
                    elif action_id == "doctor":
                        b_attr = theme.ok | curses.A_BOLD
                    elif action_id == "tutorial":
                        b_attr = theme.accent | curses.A_BOLD
                    _safe_addstr(
                        stdscr,
                        ry,
                        2 + inner_w - display_width(badge_txt) - 1,
                        badge_txt,
                        b_attr,
                    )

        _draw_scrollbar(
            stdscr,
            box_y + 1,
            1 + box_w - 2,
            viewport_h,
            len(items),
            scroll,
            theme,
            unicode_ok=caps.unicode,
        )

        hints = "[↑/↓/j/k] Scroll  [Enter] Open  [p] Profiles  [T] Themes  [D] Doctor  [g] Guards  [q/Esc] Back"
        _draw_footer(stdscr, max_y, max_x, toast, hints, theme)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch in (-1, curses.KEY_RESIZE):
            continue
        if ch in (27, curses.KEY_BACKSPACE, 127, 8):
            return
        if ch in (curses.KEY_UP, ord("k")):
            cursor = (cursor - 1) % len(items)
        elif ch in (curses.KEY_DOWN, ord("j")):
            cursor = (cursor + 1) % len(items)
        elif ch == curses.KEY_PPAGE:
            cursor = max(0, cursor - viewport_h)
        elif ch == curses.KEY_NPAGE:
            cursor = min(len(items) - 1, cursor + viewport_h)
        elif ch == curses.KEY_HOME:
            cursor = 0
        elif ch == curses.KEY_END:
            cursor = len(items) - 1
        elif ch in (10, 13):
            if not execute(items[cursor][3]):
                return
        elif 0 <= ch <= 127:
            pressed = chr(ch)
            for key, _, _, action_id, _ in items:
                if pressed == key:
                    if not execute(action_id):
                        return
                    break


# ---------------------------------------------------------------------------
# Main Dashboard TUI
# ---------------------------------------------------------------------------


def _build_dashboard_actions(
    status: dict[str, Any],
    *,
    pick_expanded: bool,
    unicode_ok: bool,
) -> list[tuple[str, str, str, str, bool]]:
    """Build compact main menu rows: (key, label, right_badge, action_id, is_subitem)."""
    frozen_n = len(status.get("frozen_units") or []) + len(status.get("dry_run_frozen_units") or [])
    postponed_n = len(status.get("postponed_units") or {})
    allow_n = len(status.get("effective_allowlist") or [])
    paused = bool(status.get("paused"))
    arrow = ("▾" if pick_expanded else "▸") if unicode_ok else ("v" if pick_expanded else ">")
    nav_arrow = "▸" if unicode_ok else ">"

    items: list[tuple[str, str, str, str, bool]] = [
        (
            "v",
            "Frozen & Postponed Apps",
            f"{frozen_n} frozen, {postponed_n} postponed",
            "view_units",
            False,
        ),
        (
            "p",
            f"Pick Apps {arrow}",
            f"{allow_n} selected",
            "toggle_pick_group",
            False,
        ),
    ]
    if pick_expanded:
        items.extend(
            [
                ("1", "Searchable TUI Checklist", "terminal", "pick_tui", True),
                ("2", "KDE GUI Dialog", "kdialog", "pick_kde", True),
            ]
        )
    items.extend(
        [
            (
                "w",
                "Emergency Thaw All",
                f"{frozen_n} frozen" if frozen_n else "idle",
                "thaw_all",
                False,
            ),
            (
                "t",
                "Resume Automatic Freezing" if paused else "Pause Automatic Freezing",
                "PAUSED" if paused else "ACTIVE",
                "toggle_pause",
                False,
            ),
            (
                "s",
                f"Settings & Help {nav_arrow}",
                "",
                "settings",
                False,
            ),
            (
                "q",
                "Quit FreezerCTL",
                "",
                "quit",
                False,
            ),
        ]
    )
    return items


def run_monitor_only(
    *,
    cfg_path: Path,
    fetch_status: Callable[[], dict[str, Any]],
    do_thaw_unit: Callable[[str], tuple[bool, str]],
    do_freeze_now: Callable[[], tuple[bool, str]],
    do_reset_stats: Callable[[], tuple[bool, str]],
    do_reload: Callable[[], tuple[bool, str]],
    disable_graphics: bool = False,
    theme_name: str | None = None,
) -> int:
    """Launch the btop-inspired Live Resource Monitor directly (`freezerctl monitor`)."""
    caps = detect_terminal_capabilities(probe_tty=True, disable_graphics=disable_graphics)
    renderer = TerminalImageRenderer(caps)
    desktop_map = _scan_desktop_entries()
    status_cache = _StatusCache(fetch_status, ttl=0.8)
    init_theme = _resolve_initial_theme_name(cfg_path, theme_name)
    os.environ.setdefault("ESCDELAY", "25")

    def _enable_mon() -> tuple[bool, str]:
        set_config_key(cfg_path, "monitor_stats", True)
        set_config_key(cfg_path, "monitor_prompted", True)
        ok, msg = do_reload()
        return ok, f"Live CPU/RAM Monitor -> ON. {msg}"

    def _entry(stdscr: Any) -> None:
        _configure_curses_screen(stdscr)
        theme = _Theme(init_theme)
        try:
            run_resource_monitor_view(
                stdscr,
                cfg_path=cfg_path,
                theme=theme,
                caps=caps,
                renderer=renderer,
                desktop_map=desktop_map,
                status_cache=status_cache,
                do_thaw_unit=do_thaw_unit,
                do_freeze_now=do_freeze_now,
                do_reset_stats=do_reset_stats,
                do_enable_monitor=_enable_mon,
                safe_addstr=_safe_addstr,
                display_width=display_width,
                format_friendly_app_name=format_friendly_app_name,
                compute_scroll_window=compute_scroll_window,
                draw_scrollbar=_draw_scrollbar,
                draw_footer=_draw_footer,
                toast_cls=_Toast,
            )
        finally:
            renderer.clear_all()

    curses.wrapper(_entry)
    return 0


def run_tui(
    *,
    cfg_path: Path,
    fetch_status: Callable[[], dict[str, Any]],
    do_toggle_pause: Callable[[], tuple[bool, str]],
    do_thaw_all: Callable[[], tuple[bool, str]],
    do_reload: Callable[[], tuple[bool, str]],
    do_thaw_unit: Callable[[str], tuple[bool, str]] | None = None,
    do_freeze_now: Callable[[], tuple[bool, str]] | None = None,
    do_reset_stats: Callable[[], tuple[bool, str]] | None = None,
    state_file: Path | None = None,
    disable_graphics: bool = False,
    theme_name: str | None = None,
) -> int:
    """Run the modern interactive curses TUI for FreezerCTL."""
    caps = detect_terminal_capabilities(probe_tty=True, disable_graphics=disable_graphics)
    renderer = TerminalImageRenderer(caps)
    desktop_map = _scan_desktop_entries()

    def _fallback_thaw_unit(unit_name: str) -> tuple[bool, str]:
        return False, f"Single-unit thaw unavailable for {unit_name}"

    def _fallback_freeze_now() -> tuple[bool, str]:
        return False, "Immediate freeze unavailable."

    def _fallback_reset_stats() -> tuple[bool, str]:
        return False, "Monitor reset unavailable."

    thaw_unit_cb = do_thaw_unit or _fallback_thaw_unit
    freeze_now_cb = do_freeze_now or _fallback_freeze_now
    reset_stats_cb = do_reset_stats or _fallback_reset_stats
    status_cache = _StatusCache(fetch_status, ttl=1.5)
    os.environ.setdefault("ESCDELAY", "25")

    init_theme = _resolve_initial_theme_name(cfg_path, theme_name)

    def _loop(stdscr: Any) -> None:
        _configure_curses_screen(stdscr)
        theme = _Theme(init_theme)

        cursor = 0
        scroll = 0
        pick_expanded = False
        toast = _Toast()

        # First-startup prompt for Live CPU/RAM Monitor (asked once, default OFF)
        try:
            init_cfg = load_config(cfg_path)
            if not init_cfg.monitor_prompted and not init_cfg.monitor_stats:
                ok_p, msg_p = _run_monitor_first_run_prompt(
                    stdscr,
                    cfg_path=cfg_path,
                    theme=theme,
                    caps=caps,
                    do_reload=do_reload,
                )
                status_cache.invalidate()
                toast.show(msg_p, "ok" if ok_p else "info", ttl=5.0)
        except Exception:
            pass

        def execute_action(action_id: str, status: dict[str, Any]) -> bool:
            nonlocal pick_expanded
            if action_id == "quit":
                return False
            if action_id == "toggle_pick_group":
                pick_expanded = not pick_expanded
                return True
            if action_id == "view_units":
                _run_frozen_postponed_view(
                    stdscr,
                    theme=theme,
                    caps=caps,
                    renderer=renderer,
                    desktop_map=desktop_map,
                    status_cache=status_cache,
                    do_thaw_unit=thaw_unit_cb,
                    do_thaw_all=do_thaw_all,
                    do_freeze_now=freeze_now_cb,
                )
                return True
            if action_id == "settings":
                _run_settings_view(
                    stdscr,
                    cfg_path=cfg_path,
                    theme=theme,
                    caps=caps,
                    renderer=renderer,
                    desktop_map=desktop_map,
                    status_cache=status_cache,
                    do_reload=do_reload,
                    do_thaw_unit=thaw_unit_cb,
                    do_freeze_now=freeze_now_cb,
                    do_reset_stats=reset_stats_cb,
                    do_thaw_all=do_thaw_all,
                    state_file=state_file,
                )
                return True
            if action_id == "tutorial":
                _run_tutorial_view(stdscr, theme=theme, caps=caps, renderer=renderer)
                return True
            if action_id == "freeze_now":
                ok, msg = freeze_now_cb()
                status_cache.invalidate()
                toast.show(msg, "ok" if ok else "warn")
                return True
            if action_id == "toggle_pause":
                ok, msg = do_toggle_pause()
                status_cache.invalidate()
                toast.show(msg, "ok" if ok else "err")
                return True
            if action_id == "thaw_all":
                ok, msg = do_thaw_all()
                status_cache.invalidate()
                toast.show(msg, "ok" if ok else "err")
                return True
            if action_id == "pick_tui":
                tracked = list(status.get("tracked_classes") or [])
                tray_u = list(status.get("tray_units") or [])
                ok, msg = _run_curses_app_picker(
                    stdscr,
                    cfg_path,
                    tracked,
                    do_reload,
                    theme=theme,
                    caps=caps,
                    renderer=renderer,
                    tray_units=tray_u,
                    desktop_map=desktop_map,
                )
                status_cache.invalidate()
                toast.show(msg, "ok" if ok else "info")
                return True
            if action_id == "pick_kde":
                tracked = list(status.get("tracked_classes") or [])
                renderer.clear_all()
                curses.def_prog_mode()
                curses.endwin()
                try:
                    ok, msg = run_kdialog_picker(cfg_path, tracked, do_reload)
                    status_cache.invalidate()
                    toast.show(msg, "ok" if ok else "info")
                finally:
                    curses.reset_prog_mode()
                    stdscr.refresh()
                return True
            return True

        try:
            while True:
                stdscr.timeout(1000)
                status = status_cache.get()
                actions = _build_dashboard_actions(
                    status,
                    pick_expanded=pick_expanded,
                    unicode_ok=caps.unicode,
                )

                stdscr.erase()
                max_y, max_x = stdscr.getmaxyx()

                daemon_ok = bool(status.get("daemon_running"))
                paused = bool(status.get("paused"))
                dry = bool(status.get("dry_run"))
                frozen_n = len(status.get("frozen_units") or []) + len(
                    status.get("dry_run_frozen_units") or []
                )
                postponed_n = len(status.get("postponed_units") or {})
                allowlist = list(status.get("effective_allowlist") or [])

                if not daemon_ok:
                    state_badge = " ✕ STOPPED " if caps.unicode else " X STOPPED "
                    state_attr = theme.badge_err
                elif paused:
                    state_badge = " ⏸ PAUSED " if caps.unicode else " || PAUSED "
                    state_attr = theme.badge_warn
                elif dry:
                    state_badge = " ◉ DRY-RUN " if caps.unicode else " ~ DRY-RUN "
                    state_attr = theme.badge_accent
                else:
                    state_badge = " ● ACTIVE " if caps.unicode else " * ACTIVE "
                    state_attr = theme.badge_ok

                # 1. Clean Big FreezerCTL banner
                show_big_banner = max_y >= 20 and max_x >= 52
                if show_big_banner:
                    banner_x = 2
                    banner_attrs = (
                        theme.banner1 | curses.A_BOLD,
                        theme.banner2 | curses.A_BOLD,
                        theme.banner3 | curses.A_BOLD,
                    )
                    for idx in range(3):
                        _safe_addstr(stdscr, 1 + idx, banner_x, BANNER_LEFT[idx], banner_attrs[idx])
                        _safe_addstr(
                            stdscr,
                            1 + idx,
                            banner_x + len(BANNER_LEFT[idx]) + 2,
                            BANNER_RIGHT[idx],
                            theme.accent | curses.A_BOLD,
                        )

                    badge_w = display_width(state_badge)
                    badge_x = max_x - badge_w - 2
                    if badge_x > banner_x + 43:
                        _safe_addstr(stdscr, 1, badge_x, state_badge, state_attr)
                        gfx_lbl = f" {caps.label} "
                        _safe_addstr(
                            stdscr,
                            3,
                            max(banner_x + 43, max_x - display_width(gfx_lbl) - 2),
                            gfx_lbl,
                            theme.dim,
                        )
                    _safe_addstr(
                        stdscr,
                        4,
                        banner_x,
                        "KDE Plasma 6 Background App Freezer",
                        theme.dim,
                    )
                    next_y = 6
                else:
                    hdr = " FreezerCTL "
                    _safe_addstr(stdscr, 0, 0, hdr.ljust(max(0, max_x - 1)), theme.badge_ice)
                    badge_w = display_width(state_badge)
                    if max_x > len(hdr) + badge_w + 1:
                        _safe_addstr(stdscr, 0, max_x - badge_w - 1, state_badge, state_attr)
                    next_y = 2

                # 2. Compact Live Overview Card
                box_w = max(24, max_x - 2)
                show_status_card = max_y >= 13
                if show_status_card:
                    status_h = 5 if max_y >= 17 else 4
                    prof_name = str(status.get("active_profile") or "default")
                    power = status.get("power") or {}
                    pwr_src = str(power.get("source") or "desktop")
                    pwr_icon = (
                        ("🔋" if caps.unicode else "BAT")
                        if pwr_src == "battery"
                        else (("🔌" if caps.unicode else "AC") if pwr_src == "ac" else "")
                    )
                    if prof_name != "default":
                        prof_prefix = f"{prof_name} {pwr_icon} • ".strip() + " "
                        rt_overview = (
                            f"{prof_name}"
                            + (f" ({pwr_icon})" if pwr_icon else "")
                            + f" • {status.get('trigger_mode', '?')} • {status.get('debounce_seconds', '?')}s"
                        )
                    else:
                        rt_overview = f"mode: {status.get('trigger_mode', '?')} • {status.get('debounce_seconds', '?')}s"

                    _draw_box(
                        stdscr,
                        next_y,
                        1,
                        status_h,
                        box_w,
                        title="Live Overview",
                        right_title=rt_overview,
                        border_attr=theme.border,
                        title_attr=theme.ice | curses.A_BOLD,
                        right_attr=theme.accent,
                        unicode_ok=caps.unicode,
                    )

                    if not daemon_ok:
                        _safe_addstr(
                            stdscr,
                            next_y + 1,
                            3,
                            "Daemon not reachable on session D-Bus (org.local.FreezerCTL).",
                            theme.err | curses.A_BOLD,
                        )
                        _safe_addstr(
                            stdscr,
                            next_y + 2,
                            3,
                            f"Tracked frozen units in state file: {frozen_n}",
                            theme.warn,
                        )
                    else:
                        cx = 3
                        f_txt = f"❄ Frozen: {frozen_n}" if caps.unicode else f"Frozen: {frozen_n}"
                        p_txt = f"⏳ Postponed: {postponed_n}" if caps.unicode else f"Postponed: {postponed_n}"
                        a_txt = f"✓ Allowlisted: {len(allowlist)}" if caps.unicode else f"Allowlist: {len(allowlist)}"

                        _safe_addstr(
                            stdscr,
                            next_y + 1,
                            cx,
                            f_txt,
                            (theme.ice | curses.A_BOLD) if frozen_n else theme.dim,
                        )
                        cx += display_width(f_txt) + 3
                        _safe_addstr(
                            stdscr,
                            next_y + 1,
                            cx,
                            p_txt,
                            (theme.warn | curses.A_BOLD) if postponed_n else theme.dim,
                        )
                        cx += display_width(p_txt) + 3
                        _safe_addstr(
                            stdscr,
                            next_y + 1,
                            cx,
                            a_txt,
                            theme.ok | curses.A_BOLD,
                        )

                        guards_txt, guards_tone = _format_guards_summary(status, unicode_ok=caps.unicode)
                        _safe_addstr(stdscr, next_y + 2, 3, "Guards:", theme.dim)
                        g_attr = (
                            (theme.ok | curses.A_BOLD)
                            if guards_tone == "ok"
                            else ((theme.warn | curses.A_BOLD) if guards_tone == "warn" else (theme.err | curses.A_BOLD))
                        )
                        _safe_addstr(stdscr, next_y + 2, 11, guards_txt, g_attr)

                        # Show subtle saved CPU readout on the right of Guards row when monitor is ON
                        mon_sum = (status.get("monitor") or {}).get("summary") or {}
                        if (status.get("monitor") or {}).get("enabled") and mon_sum:
                            sav_s = float(mon_sum.get("est_saved_cpu_seconds") or 0.0)
                            sav_c = int(mon_sum.get("est_saved_cycles") or 0)
                            bolt = "⚡" if caps.unicode else "*"
                            mon_snip = f"{bolt} Saved: {format_duration(sav_s)} ({format_cycles(sav_c)})"
                            mx = 1 + box_w - display_width(mon_snip) - 3
                            if mx > 11 + display_width(guards_txt) + 4:
                                _safe_addstr(stdscr, next_y + 2, mx, mon_snip, theme.ice)

                        if status_h >= 5:
                            focused = status.get("focused") or {}
                            raw_focus = str(focused.get("resource_class") or "")
                            f_name = format_friendly_app_name(raw_focus, desktop_map) if raw_focus else "(none)"
                            f_fs = " [fullscreen]" if focused.get("is_fullscreen") else ""
                            friendly_apps = [
                                format_friendly_app_name(cls, desktop_map) for cls in allowlist
                            ]
                            allow_preview = ", ".join(friendly_apps[:6])
                            if len(friendly_apps) > 6:
                                allow_preview += f" +{len(friendly_apps) - 6} more"
                            if not allow_preview:
                                allow_preview = "(none — press p to pick apps)"
                            info_line = f"Focused: {f_name}{f_fs}   |   Apps: {allow_preview}"
                            _safe_addstr(stdscr, next_y + 3, 3, info_line, theme.dim)

                    next_y += status_h

                # 3. Scrollable Main Actions Card
                footer_rows = 2 if max_y >= 10 else 1
                actions_h = max(3, max_y - next_y - footer_rows)
                viewport_h = max(1, actions_h - 2)
                cursor, scroll = compute_scroll_window(len(actions), cursor, scroll, viewport_h)

                scroll_label = ""
                if len(actions) > viewport_h:
                    up_arrow = "▲" if scroll > 0 else " "
                    dn_arrow = "▼" if scroll + viewport_h < len(actions) else " "
                    scroll_label = f"{up_arrow}{dn_arrow} {cursor + 1}/{len(actions)}"

                _draw_box(
                    stdscr,
                    next_y,
                    1,
                    actions_h,
                    box_w,
                    title="Menu",
                    right_title=scroll_label,
                    border_attr=theme.border,
                    title_attr=theme.accent | curses.A_BOLD,
                    right_attr=theme.key,
                    unicode_ok=caps.unicode,
                )

                inner_w = max(12, box_w - 4)
                for row_offset in range(viewport_h):
                    idx = scroll + row_offset
                    if idx >= len(actions):
                        break
                    key, label, badge, action_id, is_sub = actions[idx]
                    ry = next_y + 1 + row_offset
                    is_sel = idx == cursor
                    indent = "   └─ " if (is_sub and caps.unicode) else ("   - " if is_sub else "")
                    badge_txt = f"[{badge}]" if badge else ""

                    if is_sel:
                        left_txt = (
                            f" ▸ {indent}[{key}] {label}"
                            if caps.unicode
                            else f" > {indent}[{key}] {label}"
                        )
                        gap = max(1, inner_w - display_width(left_txt) - display_width(badge_txt) - 1)
                        full_line = left_txt + (" " * gap) + badge_txt + " "
                        pad = max(0, inner_w - display_width(full_line))
                        _safe_addstr(stdscr, ry, 2, full_line + (" " * pad), theme.selected)
                    else:
                        kx = 3
                        if indent:
                            _safe_addstr(stdscr, ry, kx, indent, theme.border)
                            kx += display_width(indent)
                        _safe_addstr(stdscr, ry, kx, f"[{key}]", theme.key | curses.A_BOLD)
                        lx = kx + display_width(f"[{key}]") + 1
                        label_attr = (
                            curses.A_BOLD
                            if action_id in ("view_units", "toggle_pick_group", "freeze_now", "settings")
                            else 0
                        )
                        _safe_addstr(stdscr, ry, lx, label, label_attr)
                        if badge_txt and inner_w > display_width(label) + display_width(badge_txt) + 12:
                            b_attr = theme.dim
                            if badge == "ACTIVE":
                                b_attr = theme.ok | curses.A_BOLD
                            elif badge == "PAUSED":
                                b_attr = theme.warn | curses.A_BOLD
                            elif action_id == "view_units" and (frozen_n or postponed_n):
                                b_attr = theme.ice | curses.A_BOLD
                            elif action_id in ("toggle_pick_group", "settings"):
                                b_attr = theme.accent
                            elif action_id == "freeze_now":
                                b_attr = theme.ice
                            _safe_addstr(
                                stdscr,
                                ry,
                                2 + inner_w - display_width(badge_txt) - 1,
                                badge_txt,
                                b_attr,
                            )

                _draw_scrollbar(
                    stdscr,
                    next_y + 1,
                    1 + box_w - 2,
                    viewport_h,
                    len(actions),
                    scroll,
                    theme,
                    unicode_ok=caps.unicode,
                )

                hints = "[↑/↓/j/k] Scroll  [Enter] Select  [v] Frozen/Postponed  [p] Pick Apps  [s] Settings  [?] Help  [q] Quit"
                _draw_footer(stdscr, max_y, max_x, toast, hints, theme)
                stdscr.refresh()

                ch = stdscr.getch()
                if ch == -1:
                    continue
                if ch == curses.KEY_RESIZE:
                    renderer.clear_all()
                    continue
                if ch in (curses.KEY_UP, ord("k")):
                    cursor = (cursor - 1) % len(actions)
                elif ch in (curses.KEY_DOWN, ord("j")):
                    cursor = (cursor + 1) % len(actions)
                elif ch == curses.KEY_PPAGE:
                    cursor = max(0, cursor - viewport_h)
                elif ch == curses.KEY_NPAGE:
                    cursor = min(len(actions) - 1, cursor + viewport_h)
                elif ch == curses.KEY_HOME:
                    cursor = 0
                elif ch == curses.KEY_END:
                    cursor = len(actions) - 1
                elif ch in (10, 13):
                    if not execute_action(actions[cursor][3], status):
                        break
                elif ch == ord("?"):
                    execute_action("tutorial", status)
                elif ch in (ord("r"), ord("R")):
                    status_cache.invalidate()
                    toast.show("Refreshed status.", "info")
                elif 0 <= ch <= 127:
                    pressed = chr(ch)
                    for key, _, _, action_id, _ in actions:
                        if pressed == key:
                            if not execute_action(action_id, status):
                                return
                            break
        finally:
            renderer.clear_all()

    curses.wrapper(_loop)
    return 0
