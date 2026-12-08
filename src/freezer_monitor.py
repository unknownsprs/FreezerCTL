# SPDX-License-Identifier: GPL-3.0-or-later
"""btop-inspired live CPU/RAM resource & savings monitor view for FreezerCTL."""

from __future__ import annotations

import curses
from typing import Any, Callable

# 2x4 Braille dot bitmasks (row 0 = top, row 3 = bottom)
_BRAILLE_LEFT = (0x01, 0x02, 0x04, 0x40)
_BRAILLE_RIGHT = (0x08, 0x10, 0x20, 0x80)


def format_bytes(num_bytes: int | float) -> str:
    """Format byte counts concisely (B, KiB, MiB, GiB)."""
    val = max(0.0, float(num_bytes))
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024 * 1024:
        return f"{val / 1024:.0f} KiB"
    if val < 1024 * 1024 * 1024:
        mib = val / (1024 * 1024)
        return f"{mib:.1f} MiB" if mib < 100 else f"{mib:.0f} MiB"
    return f"{val / (1024 * 1024 * 1024):.2f} GiB"


def format_duration(seconds: float) -> str:
    """Format elapsed seconds cleanly (e.g. 42s, 3m 18s, 1h 12m)."""
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m {secs:02d}s"
    hours, rem_mins = divmod(mins, 60)
    return f"{hours}h {rem_mins:02d}m"


def format_cycles(cycles: int | float) -> str:
    """Format estimated CPU cycles compactly (K / M / G / T cyc)."""
    val = max(0.0, float(cycles))
    if val < 1_000:
        return f"{int(val)} cyc"
    if val < 1_000_000:
        return f"{val / 1_000:.1f}K cyc"
    if val < 1_000_000_000:
        return f"{val / 1_000_000:.1f}M cyc"
    if val < 1_000_000_000_000:
        return f"{val / 1_000_000_000:.1f}G cyc"
    return f"{val / 1_000_000_000_000:.2f}T cyc"


def render_braille_graph(
    values: list[float],
    width: int,
    height: int,
    *,
    max_val: float | None = None,
    unicode_ok: bool = True,
) -> list[str]:
    """Render a btop-style filled Braille 2x4 time-series graph (top row -> bottom row)."""
    if width <= 0 or height <= 0:
        return []

    max_points = width * (2 if unicode_ok else 1)
    trimmed = [max(0.0, float(v)) for v in values[-max_points:]]
    peak = max_val if (max_val is not None and max_val > 0) else max(trimmed, default=1.0)
    if peak <= 0:
        peak = 1.0

    # Right-align samples so live history scrolls right-to-left like btop
    padded = [0.0] * (max_points - len(trimmed)) + trimmed

    if not unicode_ok:
        levels = " .:-=+*#"
        rows_out = [[" "] * width for _ in range(height)]
        for col, val in enumerate(padded):
            ratio = min(1.0, val / peak)
            filled = ratio * height
            for row in range(height):
                row_from_bottom = height - 1 - row
                cell_fill = max(0.0, min(1.0, filled - row_from_bottom))
                if cell_fill > 0:
                    idx = min(len(levels) - 1, max(1, int(round(cell_fill * (len(levels) - 1)))))
                    rows_out[row][col] = levels[idx]
        return ["".join(r) for r in rows_out]

    total_dots_y = height * 4
    grid: list[list[int]] = [[0] * width for _ in range(height)]

    for col in range(width):
        v_left = padded[col * 2]
        v_right = padded[col * 2 + 1]
        dots_l = int(round(min(1.0, v_left / peak) * total_dots_y))
        dots_r = int(round(min(1.0, v_right / peak) * total_dots_y))
        if v_left > 0 and dots_l == 0:
            dots_l = 1
        if v_right > 0 and dots_r == 0:
            dots_r = 1

        for row in range(height):
            base_dot = (height - 1 - row) * 4
            bits = 0
            for sub in range(4):  # sub=0 top of cell, sub=3 bottom of cell
                dot_level = base_dot + (3 - sub) + 1
                if dots_l >= dot_level:
                    bits |= _BRAILLE_LEFT[sub]
                if dots_r >= dot_level:
                    bits |= _BRAILLE_RIGHT[sub]
            grid[row][col] = 0x2800 | bits

    return ["".join(chr(code) for code in row) for row in grid]


class _BtopPalette:
    """Gradient color helper layered on top of FreezerCTL's curses theme."""

    def __init__(self, theme: Any) -> None:
        self.theme = theme
        self.heat: tuple[int, ...] = (theme.ok, theme.ok, theme.warn, theme.err)
        self.frost: tuple[int, ...] = (theme.banner3, theme.banner2, theme.ice, theme.accent)
        self.mem_frozen = theme.ice
        self.mem_active = theme.ok
        self.mem_reclaimed = theme.accent
        self.mem_swap = theme.warn

        spec = getattr(theme, "spec", None)
        colors_avail = getattr(curses, "COLORS", 8)
        use_spec_stops = curses.has_colors() and (
            colors_avail >= 256
            or (spec is not None and getattr(spec, "use_ansi16", False) and colors_avail >= 16)
        )
        if use_spec_stops:
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK

            def _p(idx: int, fg: int) -> int:
                try:
                    curses.init_pair(idx, fg, bg)
                    return curses.color_pair(idx)
                except curses.error:
                    return 0

            heat_stops = getattr(spec, "heat", (48, 118, 220, 208, 196))
            frost_stops = getattr(spec, "frost", (33, 39, 51, 141, 177))

            # Pairs 20..29 reserved for btop gradients
            h0 = _p(20, heat_stops[0])
            h1 = _p(21, heat_stops[1])
            h2 = _p(22, heat_stops[2])
            h3 = _p(23, heat_stops[3])
            h4 = _p(24, heat_stops[4])
            self.heat = (h0, h1, h2, h3, h4)

            f0 = _p(25, frost_stops[0])
            f1 = _p(26, frost_stops[1])
            f2 = _p(27, frost_stops[2])
            f3 = _p(28, frost_stops[3])
            f4 = _p(29, frost_stops[4])
            self.frost = (f0, f1, f2, f3, f4)
            self.mem_frozen = f2
            self.mem_active = h0
            self.mem_reclaimed = f4
            self.mem_swap = h2

    def pick_gradient(self, ratio: float, kind: str = "heat") -> int:
        palette = self.heat if kind == "heat" else self.frost
        clamped = max(0.0, min(1.0, ratio))
        idx = min(len(palette) - 1, int(clamped * len(palette)))
        return palette[idx]


def _draw_btop_panel(
    win: Any,
    y: int,
    x: int,
    h: int,
    w: int,
    *,
    title: str,
    right_title: str = "",
    border_attr: int,
    title_attr: int,
    right_attr: int,
    unicode_ok: bool,
    safe_addstr: Callable[..., None],
    display_width: Callable[[str], int],
) -> None:
    if h < 2 or w < 6:
        return
    tl, tr, bl, br, hz, vt = ("╭", "╮", "╰", "╯", "─", "│") if unicode_ok else ("+", "+", "+", "+", "-", "|")
    inner_w = w - 2
    safe_addstr(win, y, x, tl + hz * inner_w + tr, border_attr)
    for row in range(y + 1, y + h - 1):
        safe_addstr(win, row, x, vt, border_attr)
        safe_addstr(win, row, x + w - 1, vt, border_attr)
    safe_addstr(win, y + h - 1, x, bl + hz * inner_w + br, border_attr)

    if title and w > 8:
        t_left = f"[{title}]"
        safe_addstr(win, y, x + 2, t_left, title_attr)

    if right_title:
        r_tag = f"[{right_title}]"
        rw = display_width(r_tag)
        lw = display_width(f"[{title}]") if title else 0
        if w > lw + rw + 6:
            safe_addstr(win, y, x + w - rw - 2, r_tag, right_attr)


def _draw_btop_meter(
    win: Any,
    y: int,
    x: int,
    width: int,
    ratio: float,
    palette: _BtopPalette,
    *,
    kind: str = "heat",
    unicode_ok: bool = True,
    safe_addstr: Callable[..., None],
    dim_attr: int,
) -> None:
    if width <= 0:
        return
    filled_ch = "■" if unicode_ok else "#"
    empty_ch = "·" if unicode_ok else "-"
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    if clamped > 0 and filled == 0:
        filled = 1
    for i in range(width):
        if i < filled:
            pos_ratio = i / max(1, width - 1)
            attr = palette.pick_gradient(pos_ratio, kind=kind) | curses.A_BOLD
            safe_addstr(win, y, x + i, filled_ch, attr)
        else:
            safe_addstr(win, y, x + i, empty_ch, dim_attr)


def run_resource_monitor_view(
    stdscr: Any,
    *,
    cfg_path: Any,
    theme: Any,
    caps: Any,
    renderer: Any,
    desktop_map: dict[str, tuple[str, str]],
    status_cache: Any,
    do_thaw_unit: Callable[[str], tuple[bool, str]],
    do_freeze_now: Callable[[], tuple[bool, str]],
    do_reset_stats: Callable[[], tuple[bool, str]],
    do_enable_monitor: Callable[[], tuple[bool, str]],
    safe_addstr: Callable[..., None],
    display_width: Callable[[str], int],
    format_friendly_app_name: Callable[[str, dict[str, tuple[str, str]]], str],
    compute_scroll_window: Callable[[int, int, int, int], tuple[int, int]],
    draw_scrollbar: Callable[..., None],
    draw_footer: Callable[..., None],
    toast_cls: type,
) -> None:
    """Interactive btop-inspired Live CPU/RAM & Savings Monitor."""
    renderer.clear_all()
    palette = _BtopPalette(theme)
    tabs = ("all", "frozen", "active")
    tab_idx = 0
    sort_modes = ("cpu", "ram", "saved", "state", "name")
    sort_idx = 0
    cursor = 0
    scroll = 0
    toast = toast_cls()
    status_cache.invalidate()

    while True:
        stdscr.timeout(2000)
        status = status_cache.get()
        mon = status.get("monitor") or {}
        mon_enabled = bool(mon.get("enabled"))
        summary = mon.get("summary") or {}
        history = mon.get("history") or {}
        raw_units = list(mon.get("units") or [])

        stdscr.erase()
        max_y, max_x = stdscr.getmaxyx()

        # Header bar (btop-inspired sleek top strip)
        prof = str(status.get("active_profile") or "default")
        power = status.get("power") or {}
        pwr_src = str(power.get("source") or "desktop")
        pwr_tag = "BAT" if pwr_src == "battery" else ("AC" if pwr_src == "ac" else "PC")
        cpu_ghz = float(mon.get("cpu_hz") or 2.5e9) / 1e9
        hdr_left = f" FreezerCTL — Live Resource Monitor  │  profile: {prof} ({pwr_tag}) "
        safe_addstr(stdscr, 0, 0, hdr_left.ljust(max(0, max_x - 1)), theme.badge_ice)
        hdr_right = f" {cpu_ghz:.2f} GHz │ 2s "
        if max_x > display_width(hdr_left) + display_width(hdr_right) + 2:
            safe_addstr(
                stdscr,
                0,
                max_x - display_width(hdr_right) - 1,
                hdr_right,
                theme.badge_accent,
            )

        if not mon_enabled:
            box_w = min(max(36, max_x - 6), 72)
            box_h = 9
            by = max(2, (max_y - box_h) // 2)
            bx = max(1, (max_x - box_w) // 2)
            _draw_btop_panel(
                stdscr,
                by,
                bx,
                box_h,
                box_w,
                title="Live Monitor Disabled",
                border_attr=theme.border,
                title_attr=theme.warn | curses.A_BOLD,
                right_attr=theme.dim,
                unicode_ok=caps.unicode,
                safe_addstr=safe_addstr,
                display_width=display_width,
            )
            safe_addstr(
                stdscr,
                by + 2,
                bx + 3,
                "Live CPU/RAM & Savings monitoring is currently OFF.",
                curses.A_BOLD,
            )
            safe_addstr(
                stdscr,
                by + 4,
                bx + 3,
                "Press [e] to enable the lightweight 2s cgroup sampler now,",
                theme.ice,
            )
            safe_addstr(
                stdscr,
                by + 5,
                bx + 3,
                "or toggle it anytime in Settings.",
                theme.dim,
            )
            draw_footer(
                stdscr,
                max_y,
                max_x,
                toast,
                "[e] Enable Live Monitor  [q/Esc] Back",
                theme,
            )
            stdscr.refresh()
            ch = stdscr.getch()
            if ch == -1:
                status_cache.invalidate()
                continue
            if ch == curses.KEY_RESIZE:
                continue
            if ch in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
                return
            if ch in (ord("e"), ord("E"), 10, 13):
                ok, msg = do_enable_monitor()
                status_cache.invalidate()
                toast.show(msg, "ok" if ok else "err")
            continue

        # Layout: Top btop metric panels + Bottom scrollable process list
        footer_rows = 2 if max_y >= 10 else 1
        avail_h = max(8, max_y - 1 - footer_rows)
        top_h = min(11, max(7, avail_h // 2)) if avail_h >= 15 else 0
        split_top = top_h > 0 and max_x >= 84

        active_cpu = float(summary.get("active_cpu_percent") or 0.0)
        saved_cpu_rate = float(summary.get("est_saved_cpu_percent") or 0.0)
        total_frozen_sec = float(summary.get("total_frozen_seconds") or 0.0)
        saved_cpu_sec = float(summary.get("est_saved_cpu_seconds") or 0.0)
        saved_cycles = int(summary.get("est_saved_cycles") or 0)
        frozen_ram = int(summary.get("frozen_ram_bytes") or 0)
        active_ram = int(summary.get("active_ram_bytes") or 0)
        total_ram = max(1, frozen_ram + active_ram)
        reclaimed_ram = int(summary.get("reclaimed_ram_bytes") or 0)
        total_swap = int(summary.get("total_swap_bytes") or 0)
        frozen_cnt = int(summary.get("frozen_count") or 0)
        active_cnt = int(summary.get("active_count") or 0)
        total_cnt = max(1, frozen_cnt + active_cnt)

        next_y = 2
        if top_h > 0:
            if split_top:
                left_w = (max_x - 3) // 2
                right_w = max_x - 3 - left_w
                rx = 2 + left_w
            else:
                left_w = max(28, max_x - 2)
                right_w = 0
                rx = 1

            # --- Panel 1: CPU & Savings (btop Braille graph + gradient meters) ---
            cpu_right = f"active {active_cpu:.1f}% │ saved ~{saved_cpu_rate:.1f}%"
            _draw_btop_panel(
                stdscr,
                next_y,
                1,
                top_h,
                left_w,
                title="CPU & Savings",
                right_title=cpu_right,
                border_attr=theme.border,
                title_attr=palette.heat[0] | curses.A_BOLD,
                right_attr=theme.ice,
                unicode_ok=caps.unicode,
                safe_addstr=safe_addstr,
                display_width=display_width,
            )

            inner_lw = max(12, left_w - 4)
            graph_h = max(2, top_h - 6)
            cpu_hist = [float(x) for x in (history.get("active_cpu") or [])]
            saved_hist = [float(x) for x in (history.get("saved_cpu") or [])]
            # Combine or plot saved CPU when active CPU is quiet
            plot_vals = cpu_hist if any(v > 0.2 for v in cpu_hist) else saved_hist
            plot_kind = "heat" if any(v > 0.2 for v in cpu_hist) else "frost"
            peak_cpu = max(20.0, max(plot_vals, default=0.0) * 1.15)
            graph_rows = render_braille_graph(
                plot_vals,
                inner_lw,
                graph_h,
                max_val=peak_cpu,
                unicode_ok=caps.unicode,
            )
            for gi, gline in enumerate(graph_rows):
                # Vertical btop gradient: top row hottest/brightest, bottom row coolest
                v_ratio = 1.0 - (gi / max(1, len(graph_rows) - 1)) if len(graph_rows) > 1 else 0.5
                g_attr = palette.pick_gradient(v_ratio, kind=plot_kind)
                safe_addstr(stdscr, next_y + 1 + gi, 3, gline, g_attr)

            my = next_y + 1 + len(graph_rows)
            meter_w = max(8, inner_lw - 22)
            if my < next_y + top_h - 1:
                safe_addstr(stdscr, my, 3, "Active CPU", theme.dim)
                _draw_btop_meter(
                    stdscr,
                    my,
                    14,
                    meter_w,
                    min(1.0, active_cpu / 100.0),
                    palette,
                    kind="heat",
                    unicode_ok=caps.unicode,
                    safe_addstr=safe_addstr,
                    dim_attr=theme.dim,
                )
                safe_addstr(
                    stdscr,
                    my,
                    15 + meter_w,
                    f"{active_cpu:5.1f}%",
                    palette.pick_gradient(min(1.0, active_cpu / 80.0), kind="heat") | curses.A_BOLD,
                )
            if my + 1 < next_y + top_h - 1:
                safe_addstr(stdscr, my + 1, 3, "Frozen    ", theme.dim)
                _draw_btop_meter(
                    stdscr,
                    my + 1,
                    14,
                    meter_w,
                    frozen_cnt / total_cnt,
                    palette,
                    kind="frost",
                    unicode_ok=caps.unicode,
                    safe_addstr=safe_addstr,
                    dim_attr=theme.dim,
                )
                safe_addstr(
                    stdscr,
                    my + 1,
                    15 + meter_w,
                    f"{frozen_cnt}/{frozen_cnt + active_cnt} apps",
                    theme.ice | curses.A_BOLD,
                )
            if my + 2 < next_y + top_h - 1:
                bolt = "⚡" if caps.unicode else "*"
                saved_str = (
                    f"{bolt} Est. Saved: {format_duration(saved_cpu_sec)} "
                    f"({format_cycles(saved_cycles)})"
                )
                safe_addstr(stdscr, my + 2, 3, saved_str, theme.ice | curses.A_BOLD)
            if my + 3 < next_y + top_h - 1:
                frz_sym = "❄" if caps.unicode else "*"
                safe_addstr(
                    stdscr,
                    my + 3,
                    3,
                    f"{frz_sym} Frozen Time: {format_duration(total_frozen_sec)}   "
                    f"(frozen apps: 0.0% CPU)",
                    theme.accent,
                )

            # --- Panel 2: Memory & Reclaim (btop meters + Braille RAM graph) ---
            if split_top:
                mem_right = f"total {format_bytes(frozen_ram + active_ram)}"
                _draw_btop_panel(
                    stdscr,
                    next_y,
                    rx,
                    top_h,
                    right_w,
                    title="Memory & Reclaim",
                    right_title=mem_right,
                    border_attr=theme.border,
                    title_attr=theme.accent | curses.A_BOLD,
                    right_attr=theme.ice,
                    unicode_ok=caps.unicode,
                    safe_addstr=safe_addstr,
                    display_width=display_width,
                )
                inner_rw = max(12, right_w - 4)
                ram_hist = [float(x) for x in (history.get("frozen_ram_mb") or [])]
                act_ram_hist = [float(x) for x in (history.get("active_ram_mb") or [])]
                r_plot = ram_hist if any(v > 0.1 for v in ram_hist) else act_ram_hist
                r_peak = max(128.0, max(r_plot, default=0.0) * 1.15)
                r_rows = render_braille_graph(
                    r_plot,
                    inner_rw,
                    graph_h,
                    max_val=r_peak,
                    unicode_ok=caps.unicode,
                )
                for gi, gline in enumerate(r_rows):
                    v_ratio = 1.0 - (gi / max(1, len(r_rows) - 1)) if len(r_rows) > 1 else 0.5
                    g_attr = palette.pick_gradient(v_ratio, kind="frost")
                    safe_addstr(stdscr, next_y + 1 + gi, rx + 2, gline, g_attr)

                rm_w = max(8, inner_rw - 23)
                mem_rows = [
                    ("Frozen RAM", frozen_ram / total_ram, format_bytes(frozen_ram), "frost", palette.mem_frozen),
                    ("Active RAM", active_ram / total_ram, format_bytes(active_ram), "heat", palette.mem_active),
                    ("Reclaimed ", min(1.0, reclaimed_ram / max(1, frozen_ram or total_ram)), format_bytes(reclaimed_ram), "frost", palette.mem_reclaimed),
                    ("Swap/ZRAM ", min(1.0, total_swap / total_ram), format_bytes(total_swap), "heat", palette.mem_swap),
                ]
                for idx_m, (lbl, m_ratio, m_val, m_kind, m_attr) in enumerate(mem_rows):
                    ry_m = my + idx_m
                    if ry_m >= next_y + top_h - 1:
                        break
                    safe_addstr(stdscr, ry_m, rx + 2, lbl, theme.dim)
                    _draw_btop_meter(
                        stdscr,
                        ry_m,
                        rx + 13,
                        rm_w,
                        m_ratio,
                        palette,
                        kind=m_kind,
                        unicode_ok=caps.unicode,
                        safe_addstr=safe_addstr,
                        dim_attr=theme.dim,
                    )
                    safe_addstr(stdscr, ry_m, rx + 14 + rm_w, m_val, m_attr | curses.A_BOLD)

            next_y += top_h

        # --- Lower Panel: Sortable & Filterable App Units Table ---
        active_tab = tabs[tab_idx]
        if active_tab == "frozen":
            filtered_units = [u for u in raw_units if u.get("state") in ("frozen", "dry_run")]
        elif active_tab == "active":
            filtered_units = [u for u in raw_units if u.get("state") not in ("frozen", "dry_run")]
        else:
            filtered_units = list(raw_units)

        sort_key = sort_modes[sort_idx]
        if sort_key == "cpu":
            filtered_units.sort(
                key=lambda u: (-float(u.get("cpu_percent") or 0.0), -int(u.get("mem_bytes") or 0))
            )
        elif sort_key == "ram":
            filtered_units.sort(key=lambda u: -int(u.get("mem_bytes") or 0))
        elif sort_key == "saved":
            filtered_units.sort(
                key=lambda u: (
                    -float(u.get("est_saved_cpu_seconds") or 0.0),
                    -float(u.get("frozen_for_seconds") or 0.0),
                )
            )
        elif sort_key == "state":
            order = {"frozen": 0, "dry_run": 1, "postponed": 2, "focused": 3, "active": 4}
            filtered_units.sort(
                key=lambda u: (order.get(str(u.get("state") or ""), 9), str(u.get("resource_class") or ""))
            )
        else:
            filtered_units.sort(
                key=lambda u: format_friendly_app_name(
                    str(u.get("resource_class") or u.get("unit") or ""), desktop_map
                ).lower()
            )

        table_h = max(5, max_y - next_y - footer_rows)
        table_w = max(28, max_x - 2)
        viewport_h = max(1, table_h - 3)  # border top/bottom + column header row
        cursor, scroll = compute_scroll_window(len(filtered_units), cursor, scroll, viewport_h)

        tab_title = f"Tab:{active_tab.title()} │ Sort:{sort_key.upper()}▼"
        if len(filtered_units) > viewport_h:
            tab_title += f" │ {cursor + 1}/{len(filtered_units)}"
        _draw_btop_panel(
            stdscr,
            next_y,
            1,
            table_h,
            table_w,
            title=f"Allowlisted Units ({len(filtered_units)})",
            right_title=tab_title,
            border_attr=theme.border,
            title_attr=theme.ice | curses.A_BOLD,
            right_attr=theme.key,
            unicode_ok=caps.unicode,
            safe_addstr=safe_addstr,
            display_width=display_width,
        )

        # Column header row
        inner_tw = max(20, table_w - 4)
        wide_cols = inner_tw >= 88
        hdr_y = next_y + 1
        if wide_cols:
            col_hdr = (
                f"{'APP':<20} {'STATE':<12} {'CPU%':>12}  {'RAM':>9}  {'SWAP':>8}  "
                f"{'RECLAIMED':>9}  {'FROZEN':>7}  {'EST. SAVED':>12}"
            )
        else:
            col_hdr = f"{'APP':<18} {'STATE':<11} {'CPU%':>6}  {'RAM':>9}  {'SAVED':>10}"
        safe_addstr(stdscr, hdr_y, 3, col_hdr, theme.dim | curses.A_BOLD)

        if not filtered_units:
            safe_addstr(
                stdscr,
                hdr_y + 2,
                4,
                "Waiting for running allowlisted apps (samples update every 2s)...",
                theme.dim,
            )
        else:
            for row_i in range(viewport_h):
                idx = scroll + row_i
                if idx >= len(filtered_units):
                    break
                u = filtered_units[idx]
                ry = hdr_y + 1 + row_i
                is_sel = idx == cursor
                raw_cls = str(u.get("resource_class") or u.get("unit") or "")
                app_name = format_friendly_app_name(raw_cls, desktop_map)
                st = str(u.get("state") or "active")
                cpu_p = float(u.get("cpu_percent") or 0.0)
                mem_b = int(u.get("mem_bytes") or 0)
                swap_b = int(u.get("swap_bytes") or 0)
                rec_b = int(u.get("reclaimed_bytes") or 0)
                frz_s = float(u.get("frozen_for_seconds") or 0.0)
                sav_s = float(u.get("est_saved_cpu_seconds") or 0.0)
                sav_c = int(u.get("est_saved_cycles") or 0)

                if st == "frozen":
                    st_lbl = "❄ FROZEN" if caps.unicode else "* FROZEN"
                    st_attr = theme.ice | curses.A_BOLD
                elif st == "dry_run":
                    st_lbl = "◉ DRY-RUN" if caps.unicode else "~ DRY-RUN"
                    st_attr = theme.accent | curses.A_BOLD
                elif st == "focused":
                    st_lbl = "● FOCUSED" if caps.unicode else "@ FOCUSED"
                    st_attr = theme.ok | curses.A_BOLD
                elif st == "postponed":
                    st_lbl = "⏳ GUARDED" if caps.unicode else "! GUARDED"
                    st_attr = theme.warn | curses.A_BOLD
                else:
                    st_lbl = "○ ACTIVE" if caps.unicode else "o ACTIVE"
                    st_attr = theme.dim

                saved_disp = (
                    f"{format_duration(sav_s)}/{format_cycles(sav_c).replace(' cyc', '')}"
                    if sav_s >= 1.0
                    else (format_cycles(sav_c) if sav_c > 0 else "—")
                )
                frz_disp = format_duration(frz_s) if frz_s > 0 else "—"
                rec_disp = format_bytes(rec_b) if rec_b > 0 else "—"
                swp_disp = format_bytes(swap_b) if swap_b > 0 else "—"

                if wide_cols:
                    name_col = app_name[:19].ljust(20)
                    st_pad = max(1, 12 - display_width(st_lbl))
                    if is_sel:
                        mini = "■" * min(5, int(round((min(100.0, cpu_p) / 100.0) * 5))) if caps.unicode else ""
                        line = (
                            f" {name_col} {st_lbl}{' ' * st_pad} {mini:<5} {cpu_p:5.1f}%  "
                            f"{format_bytes(mem_b):>9}  {swp_disp:>8}  {rec_disp:>9}  "
                            f"{frz_disp:>7}  {saved_disp:>12}"
                        )
                        pad = max(0, inner_tw - display_width(line))
                        safe_addstr(stdscr, ry, 2, line + (" " * pad), theme.selected)
                    else:
                        safe_addstr(stdscr, ry, 3, name_col, curses.A_BOLD if st == "frozen" else 0)
                        safe_addstr(stdscr, ry, 24, st_lbl, st_attr)
                        _draw_btop_meter(
                            stdscr,
                            ry,
                            37,
                            5,
                            min(1.0, cpu_p / 50.0),
                            palette,
                            kind="heat",
                            unicode_ok=caps.unicode,
                            safe_addstr=safe_addstr,
                            dim_attr=theme.dim,
                        )
                        cpu_attr = (
                            theme.ice
                            if st == "frozen"
                            else palette.pick_gradient(min(1.0, cpu_p / 50.0), kind="heat")
                        )
                        safe_addstr(stdscr, ry, 43, f"{cpu_p:5.1f}%", cpu_attr)
                        safe_addstr(stdscr, ry, 51, f"{format_bytes(mem_b):>9}", palette.mem_frozen if st == "frozen" else 0)
                        safe_addstr(stdscr, ry, 62, f"{swp_disp:>8}", palette.mem_swap if swap_b > 0 else theme.dim)
                        safe_addstr(stdscr, ry, 72, f"{rec_disp:>9}", palette.mem_reclaimed if rec_b > 0 else theme.dim)
                        safe_addstr(stdscr, ry, 83, f"{frz_disp:>7}", theme.ice if frz_s > 0 else theme.dim)
                        safe_addstr(stdscr, ry, 92, f"{saved_disp:>12}", theme.accent if sav_c > 0 else theme.dim)
                else:
                    name_col = app_name[:17].ljust(18)
                    st_pad = max(1, 11 - display_width(st_lbl))
                    line = (
                        f" {name_col} {st_lbl}{' ' * st_pad} {cpu_p:5.1f}%  "
                        f"{format_bytes(mem_b):>9}  {saved_disp:>10}"
                    )
                    if is_sel:
                        pad = max(0, inner_tw - display_width(line))
                        safe_addstr(stdscr, ry, 2, line + (" " * pad), theme.selected)
                    else:
                        safe_addstr(stdscr, ry, 3, name_col, curses.A_BOLD if st == "frozen" else 0)
                        safe_addstr(stdscr, ry, 22, st_lbl, st_attr)
                        safe_addstr(stdscr, ry, 34, f"{cpu_p:5.1f}%  {format_bytes(mem_b):>9}  {saved_disp:>10}", theme.dim)

            draw_scrollbar(
                stdscr,
                hdr_y + 1,
                1 + table_w - 2,
                viewport_h,
                len(filtered_units),
                scroll,
                theme,
                unicode_ok=caps.unicode,
            )

        hints = "[↑/↓] Scroll  [Tab] Filter  [s] Sort  [u] Thaw  [f] Freeze Now  [c] Reset Saved  [q/Esc] Back"
        draw_footer(stdscr, max_y, max_x, toast, hints, theme)
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == -1:
            status_cache.invalidate()
            continue
        if ch == curses.KEY_RESIZE:
            continue
        if ch in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
            return
        if ch in (9, curses.KEY_RIGHT, ord("l")):
            tab_idx = (tab_idx + 1) % len(tabs)
            cursor = scroll = 0
        elif ch in (curses.KEY_LEFT, ord("h")):
            tab_idx = (tab_idx - 1) % len(tabs)
            cursor = scroll = 0
        elif ch in (ord("s"), ord("S")):
            sort_idx = (sort_idx + 1) % len(sort_modes)
            toast.show(f"Sorted by {sort_modes[sort_idx].upper()}.", "info", ttl=2.0)
        elif ch in (curses.KEY_UP, ord("k")):
            cursor = max(0, cursor - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            cursor = min(max(0, len(filtered_units) - 1), cursor + 1)
        elif ch == curses.KEY_PPAGE:
            cursor = max(0, cursor - viewport_h)
        elif ch == curses.KEY_NPAGE:
            cursor = min(max(0, len(filtered_units) - 1), cursor + viewport_h)
        elif ch == curses.KEY_HOME:
            cursor = 0
        elif ch == curses.KEY_END:
            cursor = max(0, len(filtered_units) - 1)
        elif ch in (ord("c"), ord("C")):
            ok, msg = do_reset_stats()
            status_cache.invalidate()
            toast.show(msg, "ok" if ok else "err")
        elif ch in (ord("f"), ord("F")):
            ok, msg = do_freeze_now()
            status_cache.invalidate()
            toast.show(msg, "ok" if ok else "warn")
        elif ch in (ord("r"), ord("R")):
            status_cache.invalidate()
            toast.show("Refreshed live metrics.", "info", ttl=2.0)
        elif ch in (ord("u"), ord("U"), 10, 13):
            if filtered_units:
                sel_u = filtered_units[cursor]
                if sel_u.get("state") in ("frozen", "dry_run"):
                    ok, msg = do_thaw_unit(str(sel_u.get("unit") or ""))
                    status_cache.invalidate()
                    toast.show(msg, "ok" if ok else "warn")
                else:
                    toast.show("Selected app is already running (not frozen).", "info", ttl=2.0)
