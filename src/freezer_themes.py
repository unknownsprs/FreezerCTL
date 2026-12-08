# SPDX-License-Identifier: GPL-3.0-or-later
"""Theme registry, KDE Plasma color sync, and custom TOML theme loader for FreezerCTL."""

from __future__ import annotations

import dataclasses
import os
import re
import tomllib
from pathlib import Path
from typing import Any

DEFAULT_THEME_NAME = "frost"

_CUBE_LEVELS: tuple[int, ...] = (0, 95, 135, 175, 215, 255)
_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

_NAMED_COLORS: dict[str, int] = {
    "default": -1,
    "black": 0,
    "red": 1,
    "green": 2,
    "yellow": 3,
    "blue": 4,
    "magenta": 5,
    "cyan": 6,
    "white": 7,
    "bright_black": 8,
    "gray": 8,
    "grey": 8,
    "bright_red": 9,
    "bright_green": 10,
    "bright_yellow": 11,
    "bright_blue": 12,
    "bright_magenta": 13,
    "bright_cyan": 14,
    "bright_white": 15,
}

_THEME_ALIASES: dict[str, str] = {
    "": DEFAULT_THEME_NAME,
    "default": DEFAULT_THEME_NAME,
    "auto": "kde",
    "plasma": "kde",
    "breeze": "kde",
    "ansi": "terminal",
    "native": "terminal",
    "tokyonight": "tokyo-night",
    "tokyo_night": "tokyo-night",
    "rosepine": "rose-pine",
    "rose_pine": "rose-pine",
    "mono": "monochrome",
    "catppuccin-mocha": "catppuccin",
    "catppuccin_mocha": "catppuccin",
}

# Precomputed RGB values for xterm-256 indices 16..255
_XTERM_256_RGB: tuple[tuple[int, int, int, int], ...] = tuple(
    [
        (
            16 + 36 * r + 6 * g + b,
            _CUBE_LEVELS[r],
            _CUBE_LEVELS[g],
            _CUBE_LEVELS[b],
        )
        for r in range(6)
        for g in range(6)
        for b in range(6)
    ]
    + [(232 + i, 8 + 10 * i, 8 + 10 * i, 8 + 10 * i) for i in range(24)]
)


def rgb_to_xterm256(r: int, g: int, b: int) -> int:
    """Map an (R, G, B) 0..255 color to the nearest xterm-256 index (16..255)."""
    rc = max(0, min(255, int(r)))
    gc = max(0, min(255, int(g)))
    bc = max(0, min(255, int(b)))

    best_idx = 16
    best_dist = 1 << 30
    for idx, cr, cg, cb in _XTERM_256_RGB:
        dr = rc - cr
        dg = gc - cg
        db = bc - cb
        # Perceptually weighted distance
        dist = 2 * dr * dr + 4 * dg * dg + 3 * db * db
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
            if dist == 0:
                break
    return best_idx


def hex_to_rgb(hex_str: str) -> tuple[int, int, int] | None:
    m = _HEX_RE.match(hex_str.strip())
    if not m:
        return None
    raw = m.group(1)
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def hex_to_xterm256(hex_str: str) -> int:
    rgb = hex_to_rgb(hex_str)
    if rgb is None:
        raise ValueError(f"Invalid hex color: {hex_str!r}")
    return rgb_to_xterm256(*rgb)


def xterm256_to_rgb(index: int) -> tuple[int, int, int]:
    """Return approximate (R, G, B) for an xterm-256 index."""
    idx = max(0, min(255, int(index)))
    if idx < 16:
        base16 = (
            (0, 0, 0),
            (180, 0, 0),
            (0, 180, 0),
            (180, 180, 0),
            (0, 0, 180),
            (180, 0, 180),
            (0, 180, 180),
            (192, 192, 192),
            (128, 128, 128),
            (255, 85, 85),
            (85, 255, 85),
            (255, 255, 85),
            (85, 85, 255),
            (255, 85, 255),
            (85, 255, 255),
            (255, 255, 255),
        )
        return base16[idx]
    if idx < 232:
        v = idx - 16
        r = v // 36
        g = (v % 36) // 6
        b = v % 6
        return _CUBE_LEVELS[r], _CUBE_LEVELS[g], _CUBE_LEVELS[b]
    gray = 8 + 10 * (idx - 232)
    return gray, gray, gray


def contrast_fg_for_rgb(r: int, g: int, b: int) -> int:
    """Choose dark (16) or white (255) foreground for readable contrast on (r, g, b)."""
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return 16 if lum >= 132.0 else 255


def contrast_fg_for_index(bg_index: int) -> int:
    if bg_index < 0:
        return 255
    return contrast_fg_for_rgb(*xterm256_to_rgb(bg_index))


def parse_color_value(value: Any) -> int | None:
    """Parse an xterm-256 int (-1..255), '#RRGGBB' hex string, or basic color name."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if -1 <= value <= 255 else None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        low = s.lower()
        if low in _NAMED_COLORS:
            return _NAMED_COLORS[low]
        rgb = hex_to_rgb(s)
        if rgb is not None:
            return rgb_to_xterm256(*rgb)
        try:
            num = int(s)
            if -1 <= num <= 255:
                return num
        except ValueError:
            return None
    return None


@dataclasses.dataclass(frozen=True)
class ThemeSpec:
    """Complete semantic color specification for FreezerCTL TUI and Live Monitor."""

    name: str
    label: str
    description: str
    source: str = "builtin"  # "builtin" | "dynamic" | "custom"
    use_ansi16: bool = False

    # Foreground-only semantic slots (rendered on terminal default background -1)
    ok: int = 84
    warn: int = 221
    err: int = 203
    ice: int = 117
    accent: int = 177
    banner1: int = 51
    banner2: int = 45
    banner3: int = 39
    border: int = 67
    dim: int = 246
    key: int = 222

    # Foreground + background pairs: (fg, bg)
    selected: tuple[int, int] = (16, 117)
    badge_ok: tuple[int, int] = (16, 84)
    badge_warn: tuple[int, int] = (16, 221)
    badge_err: tuple[int, int] = (255, 196)
    badge_ice: tuple[int, int] = (16, 81)
    badge_accent: tuple[int, int] = (255, 135)
    footer: tuple[int, int] = (253, 236)

    # 5-stop monitor gradients (pairs 20..24 heat, 25..29 frost)
    heat: tuple[int, int, int, int, int] = (48, 118, 220, 208, 196)
    frost: tuple[int, int, int, int, int] = (33, 39, 51, 141, 177)


def _h(hex_color: str) -> int:
    return hex_to_xterm256(hex_color)


def _badge(bg_hex: str, fg_hex: str | None = None) -> tuple[int, int]:
    bg_rgb = hex_to_rgb(bg_hex)
    assert bg_rgb is not None
    bg_idx = rgb_to_xterm256(*bg_rgb)
    fg_idx = _h(fg_hex) if fg_hex is not None else contrast_fg_for_rgb(*bg_rgb)
    return fg_idx, bg_idx


# Exact original FreezerCTL palette — default look is preserved identically.
FROST_THEME = ThemeSpec(
    name="frost",
    label="Frost (Default)",
    description="Original FreezerCTL ice-cyan and orchid palette",
    source="builtin",
    ok=84,
    warn=221,
    err=203,
    ice=117,
    accent=177,
    banner1=51,
    banner2=45,
    banner3=39,
    border=67,
    dim=246,
    key=222,
    selected=(16, 117),
    badge_ok=(16, 84),
    badge_warn=(16, 221),
    badge_err=(255, 196),
    badge_ice=(16, 81),
    badge_accent=(255, 135),
    footer=(253, 236),
    heat=(48, 118, 220, 208, 196),
    frost=(33, 39, 51, 141, 177),
)

TERMINAL_THEME = ThemeSpec(
    name="terminal",
    label="Terminal Native",
    description="Follows your terminal emulator's own 16 ANSI colors",
    source="builtin",
    use_ansi16=True,
    ok=2,
    warn=3,
    err=1,
    ice=6,
    accent=5,
    banner1=6,
    banner2=14,
    banner3=4,
    border=8,
    dim=8,
    key=3,
    selected=(0, 6),
    badge_ok=(0, 2),
    badge_warn=(0, 3),
    badge_err=(15, 1),
    badge_ice=(0, 6),
    badge_accent=(15, 5),
    footer=(0, 7),
    heat=(2, 10, 3, 11, 1),
    frost=(4, 12, 6, 14, 5),
)

CATPPUCCIN_THEME = ThemeSpec(
    name="catppuccin",
    label="Catppuccin Mocha",
    description="Soothing pastel mauve, sky, sapphire, and green",
    source="builtin",
    ok=_h("#a6e3a1"),
    warn=_h("#f9e2af"),
    err=_h("#f38ba8"),
    ice=_h("#89dceb"),
    accent=_h("#cba6f7"),
    banner1=_h("#94e2d5"),
    banner2=_h("#89dceb"),
    banner3=_h("#89b4fa"),
    border=_h("#6c7086"),
    dim=_h("#7f849c"),
    key=_h("#fab387"),
    selected=_badge("#89b4fa", "#11111b"),
    badge_ok=_badge("#a6e3a1", "#11111b"),
    badge_warn=_badge("#f9e2af", "#11111b"),
    badge_err=_badge("#f38ba8", "#11111b"),
    badge_ice=_badge("#89dceb", "#11111b"),
    badge_accent=_badge("#cba6f7", "#11111b"),
    footer=(_h("#cdd6f4"), _h("#313244")),
    heat=(_h("#a6e3a1"), _h("#94e2d5"), _h("#f9e2af"), _h("#fab387"), _h("#f38ba8")),
    frost=(_h("#74c7ec"), _h("#89b4fa"), _h("#89dceb"), _h("#b4befe"), _h("#cba6f7")),
)

NORD_THEME = ThemeSpec(
    name="nord",
    label="Nord",
    description="Arctic frost blues with Polar Night and Aurora accents",
    source="builtin",
    ok=_h("#a3be8c"),
    warn=_h("#ebcb8b"),
    err=_h("#bf616a"),
    ice=_h("#88c0d0"),
    accent=_h("#b48ead"),
    banner1=_h("#8fbcbb"),
    banner2=_h("#88c0d0"),
    banner3=_h("#81a1c1"),
    border=_h("#4c566a"),
    dim=_h("#616e88"),
    key=_h("#ebcb8b"),
    selected=_badge("#88c0d0", "#2e3440"),
    badge_ok=_badge("#a3be8c", "#2e3440"),
    badge_warn=_badge("#ebcb8b", "#2e3440"),
    badge_err=_badge("#bf616a", "#eceff4"),
    badge_ice=_badge("#8fbcbb", "#2e3440"),
    badge_accent=_badge("#5e81ac", "#eceff4"),
    footer=(_h("#d8dee9"), _h("#3b4252")),
    heat=(_h("#a3be8c"), _h("#8fbcbb"), _h("#ebcb8b"), _h("#d08770"), _h("#bf616a")),
    frost=(_h("#5e81ac"), _h("#81a1c1"), _h("#88c0d0"), _h("#8fbcbb"), _h("#b48ead")),
)

GRUVBOX_THEME = ThemeSpec(
    name="gruvbox",
    label="Gruvbox Dark",
    description="Retro warm amber, aqua, sage green, and terracotta",
    source="builtin",
    ok=_h("#b8bb26"),
    warn=_h("#fabd2f"),
    err=_h("#fb4934"),
    ice=_h("#83a598"),
    accent=_h("#d3869b"),
    banner1=_h("#fabd2f"),
    banner2=_h("#fe8019"),
    banner3=_h("#d65d0e"),
    border=_h("#665c54"),
    dim=_h("#928374"),
    key=_h("#fe8019"),
    selected=_badge("#fabd2f", "#282828"),
    badge_ok=_badge("#b8bb26", "#282828"),
    badge_warn=_badge("#fabd2f", "#282828"),
    badge_err=_badge("#cc241d", "#fbf1c7"),
    badge_ice=_badge("#83a598", "#282828"),
    badge_accent=_badge("#b16286", "#fbf1c7"),
    footer=(_h("#ebdbb2"), _h("#3c3836")),
    heat=(_h("#b8bb26"), _h("#8ec07c"), _h("#fabd2f"), _h("#fe8019"), _h("#fb4934")),
    frost=(_h("#458588"), _h("#83a598"), _h("#8ec07c"), _h("#d3869b"), _h("#fe8019")),
)

TOKYO_NIGHT_THEME = ThemeSpec(
    name="tokyo-night",
    label="Tokyo Night",
    description="Electric indigo, neon cyan, lavender, and coral",
    source="builtin",
    ok=_h("#9ece6a"),
    warn=_h("#e0af68"),
    err=_h("#f7768e"),
    ice=_h("#7dcfff"),
    accent=_h("#bb9af7"),
    banner1=_h("#2ac3de"),
    banner2=_h("#7dcfff"),
    banner3=_h("#7aa2f7"),
    border=_h("#565f89"),
    dim=_h("#737aa2"),
    key=_h("#ff9e64"),
    selected=_badge("#7aa2f7", "#1a1b26"),
    badge_ok=_badge("#9ece6a", "#1a1b26"),
    badge_warn=_badge("#e0af68", "#1a1b26"),
    badge_err=_badge("#f7768e", "#1a1b26"),
    badge_ice=_badge("#7dcfff", "#1a1b26"),
    badge_accent=_badge("#9d7cd8", "#1a1b26"),
    footer=(_h("#c0caf5"), _h("#24283b")),
    heat=(_h("#9ece6a"), _h("#73daca"), _h("#e0af68"), _h("#ff9e64"), _h("#f7768e")),
    frost=(_h("#3d59a1"), _h("#7aa2f7"), _h("#7dcfff"), _h("#2ac3de"), _h("#bb9af7")),
)

DRACULA_THEME = ThemeSpec(
    name="dracula",
    label="Dracula",
    description="Vivid purple, electric cyan, pink, and neon green",
    source="builtin",
    ok=_h("#50fa7b"),
    warn=_h("#f1fa8c"),
    err=_h("#ff5555"),
    ice=_h("#8be9fd"),
    accent=_h("#bd93f9"),
    banner1=_h("#8be9fd"),
    banner2=_h("#bd93f9"),
    banner3=_h("#ff79c6"),
    border=_h("#6272a4"),
    dim=_h("#6272a4"),
    key=_h("#ffb86c"),
    selected=_badge("#bd93f9", "#282a36"),
    badge_ok=_badge("#50fa7b", "#282a36"),
    badge_warn=_badge("#f1fa8c", "#282a36"),
    badge_err=_badge("#ff5555", "#f8f8f2"),
    badge_ice=_badge("#8be9fd", "#282a36"),
    badge_accent=_badge("#ff79c6", "#282a36"),
    footer=(_h("#f8f8f2"), _h("#44475a")),
    heat=(_h("#50fa7b"), _h("#8be9fd"), _h("#f1fa8c"), _h("#ffb86c"), _h("#ff5555")),
    frost=(_h("#6272a4"), _h("#8be9fd"), _h("#bd93f9"), _h("#ff79c6"), _h("#50fa7b")),
)

ROSE_PINE_THEME = ThemeSpec(
    name="rose-pine",
    label="Rosé Pine",
    description="Muted pine, foam, iris, gold, and rose elegance",
    source="builtin",
    ok=_h("#9ccfd8"),
    warn=_h("#f6c177"),
    err=_h("#eb6f92"),
    ice=_h("#9ccfd8"),
    accent=_h("#c4a7e7"),
    banner1=_h("#ebbcba"),
    banner2=_h("#c4a7e7"),
    banner3=_h("#9ccfd8"),
    border=_h("#6e6a86"),
    dim=_h("#908caa"),
    key=_h("#f6c177"),
    selected=_badge("#ebbcba", "#191724"),
    badge_ok=_badge("#9ccfd8", "#191724"),
    badge_warn=_badge("#f6c177", "#191724"),
    badge_err=_badge("#eb6f92", "#191724"),
    badge_ice=_badge("#31748f", "#e0def4"),
    badge_accent=_badge("#c4a7e7", "#191724"),
    footer=(_h("#e0def4"), _h("#26233a")),
    heat=(_h("#9ccfd8"), _h("#31748f"), _h("#f6c177"), _h("#ebbcba"), _h("#eb6f92")),
    frost=(_h("#31748f"), _h("#9ccfd8"), _h("#c4a7e7"), _h("#ebbcba"), _h("#f6c177")),
)

MONOCHROME_THEME = ThemeSpec(
    name="monochrome",
    label="Monochrome",
    description="Clean high-contrast grayscale without color distractions",
    source="builtin",
    ok=255,
    warn=250,
    err=255,
    ice=253,
    accent=252,
    banner1=255,
    banner2=250,
    banner3=245,
    border=240,
    dim=244,
    key=255,
    selected=(16, 252),
    badge_ok=(16, 255),
    badge_warn=(16, 248),
    badge_err=(255, 238),
    badge_ice=(16, 250),
    badge_accent=(16, 252),
    footer=(252, 236),
    heat=(242, 245, 248, 252, 255),
    frost=(240, 244, 248, 252, 255),
)

_STATIC_BUILTIN_THEMES: tuple[ThemeSpec, ...] = (
    FROST_THEME,
    TERMINAL_THEME,
    CATPPUCCIN_THEME,
    NORD_THEME,
    GRUVBOX_THEME,
    TOKYO_NIGHT_THEME,
    DRACULA_THEME,
    ROSE_PINE_THEME,
    MONOCHROME_THEME,
)


def default_themes_dir() -> Path:
    xdg_cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return xdg_cfg / "freezerctl" / "themes"


def _parse_kde_rgb(raw: str) -> tuple[int, int, int] | None:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) < 3:
        return None
    try:
        r, g, b = int(parts[0]), int(parts[1]), int(parts[2])
        if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
            return r, g, b
    except ValueError:
        return None
    return None


def _shift_rgb(rgb: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    return (
        max(0, min(255, int(round(rgb[0] * factor)))),
        max(0, min(255, int(round(rgb[1] * factor)))),
        max(0, min(255, int(round(rgb[2] * factor)))),
    )


def build_kde_plasma_theme(kdeglobals_path: Path | None = None) -> ThemeSpec:
    """Build a dynamic ThemeSpec synced to the active KDE Plasma color scheme."""
    path = kdeglobals_path or (
        Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "kdeglobals"
    )
    sections: dict[str, dict[str, str]] = {}
    if path.exists():
        try:
            cur = ""
            for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith(";"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    cur = line[1:-1].strip()
                    sections.setdefault(cur, {})
                    continue
                if "=" in line and cur:
                    k, v = line.split("=", 1)
                    sections[cur][k.strip()] = v.strip()
        except OSError:
            pass

    def _get_rgb(section: str, key: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
        raw = sections.get(section, {}).get(key)
        if raw:
            parsed = _parse_kde_rgb(raw)
            if parsed is not None:
                return parsed
        return fallback

    # Breeze Dark defaults when kdeglobals keys aren't explicitly written
    accent_rgb = _get_rgb(
        "General",
        "AccentColor",
        _get_rgb("Colors:Selection", "BackgroundNormal", (61, 174, 233)),
    )
    sel_bg_rgb = _get_rgb("Colors:Selection", "BackgroundNormal", accent_rgb)
    pos_rgb = _get_rgb("Colors:Window", "ForegroundPositive", (39, 174, 96))
    neu_rgb = _get_rgb("Colors:Window", "ForegroundNeutral", (246, 116, 0))
    neg_rgb = _get_rgb("Colors:Window", "ForegroundNegative", (218, 68, 83))
    link_rgb = _get_rgb("Colors:Window", "ForegroundLink", (41, 128, 185))
    inactive_rgb = _get_rgb("Colors:Window", "ForegroundInactive", (161, 169, 177))
    win_bg_rgb = _get_rgb("Colors:Window", "BackgroundNormal", (42, 46, 50))
    win_fg_rgb = _get_rgb("Colors:Window", "ForegroundNormal", (252, 252, 252))
    focus_rgb = _get_rgb("Colors:View", "DecorationFocus", accent_rgb)

    scheme_name = sections.get("General", {}).get("ColorScheme", "").strip()
    desc = (
        f"Synced to active KDE Plasma scheme ({scheme_name})"
        if scheme_name
        else "Synced to active KDE Plasma colors (~/.config/kdeglobals)"
    )

    ok_idx = rgb_to_xterm256(*pos_rgb)
    warn_idx = rgb_to_xterm256(*neu_rgb)
    err_idx = rgb_to_xterm256(*neg_rgb)
    ice_idx = rgb_to_xterm256(*accent_rgb)
    accent_idx = rgb_to_xterm256(*focus_rgb)
    b1_idx = rgb_to_xterm256(*_shift_rgb(accent_rgb, 1.18))
    b2_idx = ice_idx
    b3_idx = rgb_to_xterm256(*link_rgb)
    border_idx = rgb_to_xterm256(*_shift_rgb(inactive_rgb, 0.72))
    dim_idx = rgb_to_xterm256(*inactive_rgb)
    key_idx = warn_idx

    sel_bg_idx = rgb_to_xterm256(*sel_bg_rgb)
    sel_fg_idx = contrast_fg_for_rgb(*sel_bg_rgb)
    footer_bg_idx = rgb_to_xterm256(*win_bg_rgb)
    footer_fg_idx = rgb_to_xterm256(*win_fg_rgb)
    if footer_bg_idx == footer_fg_idx:
        footer_fg_idx = contrast_fg_for_rgb(*win_bg_rgb)

    return ThemeSpec(
        name="kde",
        label="KDE Plasma Sync",
        description=desc,
        source="dynamic",
        ok=ok_idx,
        warn=warn_idx,
        err=err_idx,
        ice=ice_idx,
        accent=accent_idx,
        banner1=b1_idx,
        banner2=b2_idx,
        banner3=b3_idx,
        border=border_idx,
        dim=dim_idx,
        key=key_idx,
        selected=(sel_fg_idx, sel_bg_idx),
        badge_ok=(contrast_fg_for_rgb(*pos_rgb), ok_idx),
        badge_warn=(contrast_fg_for_rgb(*neu_rgb), warn_idx),
        badge_err=(contrast_fg_for_rgb(*neg_rgb), err_idx),
        badge_ice=(contrast_fg_for_rgb(*accent_rgb), ice_idx),
        badge_accent=(contrast_fg_for_rgb(*focus_rgb), accent_idx),
        footer=(footer_fg_idx, footer_bg_idx),
        heat=(
            ok_idx,
            rgb_to_xterm256(*_shift_rgb(pos_rgb, 1.15)),
            warn_idx,
            rgb_to_xterm256(*_shift_rgb(neu_rgb, 0.9)),
            err_idx,
        ),
        frost=(
            b3_idx,
            rgb_to_xterm256(*_shift_rgb(accent_rgb, 0.85)),
            ice_idx,
            b1_idx,
            accent_idx,
        ),
    )


def _parse_pair_override(
    raw: Any,
    fallback: tuple[int, int],
) -> tuple[int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        fg = parse_color_value(raw[0])
        bg = parse_color_value(raw[1])
        if fg is not None and bg is not None:
            return fg, bg
        return fallback
    single = parse_color_value(raw)
    if single is not None:
        return contrast_fg_for_index(single), single
    return fallback


def _parse_gradient_override(
    raw: Any,
    fallback: tuple[int, int, int, int, int],
) -> tuple[int, int, int, int, int]:
    if not isinstance(raw, (list, tuple)) or not raw:
        return fallback
    parsed = [c for item in raw if (c := parse_color_value(item)) is not None]
    if not parsed:
        return fallback
    while len(parsed) < 5:
        parsed.append(parsed[-1])
    return (parsed[0], parsed[1], parsed[2], parsed[3], parsed[4])


def load_custom_theme_file(
    file_path: Path,
    *,
    base_lookup: dict[str, ThemeSpec] | None = None,
) -> ThemeSpec | None:
    """Load a user custom theme TOML file, inheriting missing fields from its base theme."""
    try:
        with file_path.open("rb") as fh:
            raw = tomllib.load(fh)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None

    slug = file_path.stem.strip().lower()
    if not slug:
        return None

    lookup = base_lookup or {t.name: t for t in _STATIC_BUILTIN_THEMES}
    base_name = str(raw.get("base", DEFAULT_THEME_NAME)).strip().lower()
    base_name = _THEME_ALIASES.get(base_name, base_name)
    base = lookup.get(base_name, FROST_THEME)

    colors: dict[str, Any] = {}
    if isinstance(raw.get("colors"), dict):
        colors.update(raw["colors"])
    for k, v in raw.items():
        if k not in ("label", "description", "base", "colors"):
            colors[k] = v

    def _fg(key: str, default_val: int) -> int:
        parsed = parse_color_value(colors.get(key))
        return parsed if parsed is not None else default_val

    def _pair(key: str, default_val: tuple[int, int]) -> tuple[int, int]:
        if key in colors:
            return _parse_pair_override(colors[key], default_val)
        fg_k = f"{key}_fg"
        bg_k = f"{key}_bg"
        if fg_k in colors or bg_k in colors:
            fg = parse_color_value(colors.get(fg_k))
            bg = parse_color_value(colors.get(bg_k))
            return (
                fg if fg is not None else default_val[0],
                bg if bg is not None else default_val[1],
            )
        return default_val

    label = str(raw.get("label") or slug.replace("-", " ").replace("_", " ").title()).strip()
    desc = str(raw.get("description") or f"Custom theme ({file_path.name})").strip()
    use_ansi16 = bool(raw.get("use_ansi16", base.use_ansi16))

    return ThemeSpec(
        name=slug,
        label=label,
        description=desc,
        source="custom",
        use_ansi16=use_ansi16,
        ok=_fg("ok", base.ok),
        warn=_fg("warn", base.warn),
        err=_fg("err", base.err),
        ice=_fg("ice", base.ice),
        accent=_fg("accent", base.accent),
        banner1=_fg("banner1", base.banner1),
        banner2=_fg("banner2", base.banner2),
        banner3=_fg("banner3", base.banner3),
        border=_fg("border", base.border),
        dim=_fg("dim", base.dim),
        key=_fg("key", base.key),
        selected=_pair("selected", base.selected),
        badge_ok=_pair("badge_ok", base.badge_ok),
        badge_warn=_pair("badge_warn", base.badge_warn),
        badge_err=_pair("badge_err", base.badge_err),
        badge_ice=_pair("badge_ice", base.badge_ice),
        badge_accent=_pair("badge_accent", base.badge_accent),
        footer=_pair("footer", base.footer),
        heat=_parse_gradient_override(colors.get("heat"), base.heat),
        frost=_parse_gradient_override(colors.get("frost"), base.frost),
    )


def list_themes(
    *,
    themes_dir: Path | None = None,
    kdeglobals_path: Path | None = None,
) -> list[ThemeSpec]:
    """Return ordered list of all available built-in, KDE-synced, and custom themes."""
    kde_spec = build_kde_plasma_theme(kdeglobals_path=kdeglobals_path)
    ordered: list[ThemeSpec] = [
        FROST_THEME,
        TERMINAL_THEME,
        kde_spec,
        CATPPUCCIN_THEME,
        NORD_THEME,
        GRUVBOX_THEME,
        TOKYO_NIGHT_THEME,
        DRACULA_THEME,
        ROSE_PINE_THEME,
        MONOCHROME_THEME,
    ]
    by_name: dict[str, ThemeSpec] = {t.name: t for t in ordered}

    tdir = themes_dir if themes_dir is not None else default_themes_dir()
    if tdir.is_dir():
        try:
            for toml_file in sorted(tdir.glob("*.toml")):
                spec = load_custom_theme_file(toml_file, base_lookup=by_name)
                if spec is None:
                    continue
                if spec.name in by_name:
                    ordered = [spec if item.name == spec.name else item for item in ordered]
                else:
                    ordered.append(spec)
                by_name[spec.name] = spec
        except OSError:
            pass
    return ordered


def resolve_theme_name(
    name: str | None,
    *,
    themes_dir: Path | None = None,
    kdeglobals_path: Path | None = None,
) -> str:
    """Normalize a theme name (or alias) to an available theme slug, fallback 'frost'."""
    raw = (name or "").strip().lower()
    normalized = _THEME_ALIASES.get(raw, raw)
    available = {
        t.name
        for t in list_themes(themes_dir=themes_dir, kdeglobals_path=kdeglobals_path)
    }
    if normalized in available:
        return normalized
    return DEFAULT_THEME_NAME


def get_theme_spec(
    name: str | None = None,
    *,
    themes_dir: Path | None = None,
    kdeglobals_path: Path | None = None,
) -> ThemeSpec:
    """Resolve and return the ThemeSpec for name (falling back to Frost if unknown)."""
    themes = list_themes(themes_dir=themes_dir, kdeglobals_path=kdeglobals_path)
    by_name = {t.name: t for t in themes}
    raw = (name or "").strip().lower()
    normalized = _THEME_ALIASES.get(raw, raw)
    return by_name.get(normalized, FROST_THEME)
