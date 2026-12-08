# SPDX-License-Identifier: GPL-3.0-or-later
"""Terminal graphics capability detection, XDG app icon lookup, and safe TUI image rendering.

Supports:
  - Kitty graphics protocol (Kitty, Ghostty, WezTerm, modern Konsole)
  - Sixel graphics protocol (Konsole, Foot, WezTerm, XTerm)
  - Clean Unicode fallback for text-only terminals and SSH/TTY sessions

All external tools (Pillow, rsvg-convert, img2sixel, magick) are optional and
gracefully degrade when absent.
"""

from __future__ import annotations

import base64
import collections
import dataclasses
import errno
import fcntl
import io
import math
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import tty
from pathlib import Path
from typing import Any, Mapping


@dataclasses.dataclass(frozen=True)
class TerminalCapabilities:
    """Detected terminal display capabilities."""

    protocol: str = "none"  # "kitty" | "sixel" | "none"
    truecolor: bool = False
    unicode: bool = True
    term_name: str = ""

    @property
    def has_graphics(self) -> bool:
        return self.protocol in ("kitty", "sixel")

    @property
    def label(self) -> str:
        if self.protocol == "kitty":
            return "Kitty GFX"
        if self.protocol == "sixel":
            return "Sixel GFX"
        if self.truecolor:
            return "Unicode+Color"
        return "Unicode" if self.unicode else "ASCII"


def _probe_tty_protocols(timeout_sec: float = 0.09) -> tuple[bool, bool]:
    """Send a quick, non-blocking Kitty + DA1 query to the controlling TTY.

    Returns (supports_kitty, supports_sixel).
    """
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return False, False

    fd = sys.stdin.fileno()
    old_attrs = None
    buf = bytearray()
    try:
        old_attrs = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        query = b"\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[c"
        os.write(sys.stdout.fileno(), query)

        deadline = time.monotonic() + timeout_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            rlist, _, _ = select.select([fd], [], [], remaining)
            if not rlist:
                break
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf.extend(chunk)
            if re.search(rb"\x1b\[\?[0-9;]*c", buf):
                break
    except Exception:
        return False, False
    finally:
        if old_attrs is not None:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            except Exception:
                pass

    text = buf.decode("latin1", errors="ignore")
    supports_kitty = "\x1b_Gi=31" in text and "OK" in text
    da1_match = re.search(r"\x1b\[\?([0-9;]+)c", text)
    supports_sixel = False
    if da1_match:
        attrs = set(da1_match.group(1).split(";"))
        supports_sixel = "4" in attrs
    return supports_kitty, supports_sixel


def detect_terminal_capabilities(
    env: Mapping[str, str] | None = None,
    *,
    probe_tty: bool = True,
    disable_graphics: bool = False,
) -> TerminalCapabilities:
    """Detect whether the current terminal supports Kitty/Sixel graphics and color."""
    e = env if env is not None else os.environ
    term = (e.get("TERM") or "").strip()
    term_low = term.lower()
    term_prog = (e.get("TERM_PROGRAM") or "").strip().lower()
    colorterm = (e.get("COLORTERM") or "").strip().lower()
    locale_str = (e.get("LC_ALL") or e.get("LC_CTYPE") or e.get("LANG") or "").lower()

    unicode_ok = "utf" in locale_str or not locale_str
    truecolor = (
        colorterm in ("truecolor", "24bit")
        or "direct" in term_low
        or "kitty" in term_low
        or "ghostty" in term_low
        or "wezterm" in term_prog
        or bool(e.get("KONSOLE_VERSION"))
    )

    if disable_graphics or term_low in ("", "dumb", "linux", "vt100", "vt220"):
        return TerminalCapabilities(
            protocol="none",
            truecolor=truecolor,
            unicode=unicode_ok,
            term_name=term_prog or term,
        )

    in_tmux = bool(e.get("TMUX"))
    in_screen = term_low.startswith("screen") and not in_tmux

    protocol = "none"
    if probe_tty and not in_tmux and not in_screen:
        kitty_ok, sixel_ok = _probe_tty_protocols()
        if kitty_ok:
            protocol = "kitty"
        elif sixel_ok:
            protocol = "sixel"

    if protocol == "none" and not in_tmux and not in_screen:
        if (
            e.get("KITTY_WINDOW_ID")
            or "kitty" in term_low
            or e.get("GHOSTTY_RESOURCES_DIR")
            or "ghostty" in term_low
            or term_prog == "wezterm"
            or e.get("WEZTERM_EXECUTABLE")
        ):
            protocol = "kitty"
        elif e.get("KONSOLE_VERSION") or term_low.startswith("foot"):
            if not probe_tty:
                protocol = "sixel"

    if protocol == "sixel" and not _can_encode_sixel():
        protocol = "none"

    return TerminalCapabilities(
        protocol=protocol,
        truecolor=truecolor,
        unicode=unicode_ok,
        term_name=term_prog or term,
    )


_MAX_ICON_FILE_BYTES = 4 * 1024 * 1024
_WHICH_CACHE: dict[tuple[str, str], str | None] = {}


def _cached_which(name: str) -> str | None:
    key = (name, os.environ.get("PATH", ""))
    if key not in _WHICH_CACHE:
        _WHICH_CACHE[key] = shutil.which(name)
    return _WHICH_CACHE[key]


def _is_safe_rel_icon_segment(value: str) -> bool:
    if not value or value in (".", ".."):
        return False
    if "\x00" in value or "/" in value or "\\" in value or ".." in value:
        return False
    return True


def _default_trusted_absolute_icon_roots() -> list[Path]:
    home = Path.home()
    return [
        home / ".local/share/icons",
        home / ".local/share/pixmaps",
        home / ".local/share/applications",
        home / ".local/share/flatpak",
        home / ".icons",
        Path("/usr/share/icons"),
        Path("/usr/share/pixmaps"),
        Path("/usr/share/applications"),
        Path("/usr/local/share/icons"),
        Path("/usr/local/share/pixmaps"),
        Path("/var/lib/flatpak"),
        Path("/var/lib/snapd"),
        Path("/snap"),
        Path("/opt"),
    ]


def _can_encode_sixel() -> bool:
    """Return True if we can encode PNG icons to Sixel (Pillow built-in or ImageMagick)."""
    try:
        import PIL.Image  # noqa: F401

        return True
    except ImportError:
        pass
    return bool(_cached_which("magick") or _cached_which("convert"))


def get_terminal_cell_pixels() -> tuple[float, float]:
    """Return (cell_width_px, cell_height_px) from TIOCGWINSZ, fallback (9.0, 18.0)."""
    try:
        if sys.stdout.isatty():
            packed = fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\x00" * 8)
            rows, cols, xpix, ypix = struct.unpack("HHHH", packed)
            if rows > 0 and cols > 0 and xpix > 0 and ypix > 0:
                cell_w = xpix / cols
                cell_h = ypix / rows
                if 3.0 <= cell_w <= 64.0 and 6.0 <= cell_h <= 128.0:
                    ratio = cell_w / cell_h
                    if 0.25 <= ratio <= 1.2:
                        return cell_w, cell_h
    except Exception:
        pass
    return 9.0, 18.0


def get_terminal_cell_aspect() -> float:
    """Return approximate (cell_width / cell_height) ratio from TIOCGWINSZ, fallback 0.5."""
    cell_w, cell_h = get_terminal_cell_pixels()
    return cell_w / cell_h


def compute_icon_cell_box(
    img_w: int,
    img_h: int,
    *,
    max_cols: int = 10,
    max_rows: int = 5,
    cell_aspect: float = 0.5,
) -> tuple[int, int]:
    """Compute (cols, rows) fitting (img_w, img_h) proportionally inside (max_cols, max_rows)."""
    if img_w <= 0 or img_h <= 0 or max_cols <= 0 or max_rows <= 0:
        return max(1, min(max_cols, 6)), max(1, min(max_rows, 3))

    # Measure box in normalized cell-height units (1 row = 1.0, 1 col = cell_aspect)
    max_w_units = max_cols * cell_aspect
    max_h_units = float(max_rows)
    img_aspect = img_w / img_h

    if img_aspect >= (max_w_units / max_h_units):
        # Width-limited
        draw_w_units = max_w_units
        draw_h_units = draw_w_units / img_aspect
    else:
        # Height-limited
        draw_h_units = max_h_units
        draw_w_units = draw_h_units * img_aspect

    cols = max(2, min(max_cols, int(round(draw_w_units / cell_aspect))))
    rows = max(1, min(max_rows, int(round(draw_h_units))))
    return cols, rows


def read_active_kde_icon_theme(kdeglobals_path: Path | None = None) -> str:
    """Read the user's configured KDE icon theme name from kdeglobals."""
    path = kdeglobals_path or (Path.home() / ".config" / "kdeglobals")
    if not path.exists():
        return "breeze-dark"
    try:
        in_icons = False
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line.startswith("["):
                in_icons = line == "[Icons]"
                continue
            if in_icons and "=" in line:
                key, val = line.split("=", 1)
                if key.strip() == "Theme" and val.strip():
                    candidate_theme = val.strip()
                    if _is_safe_rel_icon_segment(candidate_theme):
                        return candidate_theme
    except OSError:
        pass
    return "breeze-dark"


def _default_icon_roots() -> list[Path]:
    return [
        Path.home() / ".local/share/icons",
        Path.home() / ".local/share/flatpak/exports/share/icons",
        Path("/var/lib/flatpak/exports/share/icons"),
        Path("/usr/share/icons"),
    ]


def _default_pixmap_dirs() -> list[Path]:
    return [
        Path.home() / ".local/share/pixmaps",
        Path("/usr/share/pixmaps"),
    ]


class IconResolver:
    """Resolves freedesktop Icon= names from .desktop entries to real image files."""

    _PREFERRED_SIZES = (
        "128x128",
        "64x64",
        "96x96",
        "256x256",
        "512x512",
        "48x48",
        "scalable",
        "1024x1024",
        "72x72",
        "32x32",
        "24x24",
        "22x22",
        "16x16",
        "128",
        "64",
        "48",
        "32",
    )
    _PREFERRED_CONTEXTS = (
        "apps",
        "places",
        "categories",
        "status",
        "actions",
        "devices",
        "mimetypes",
    )
    _EXTENSIONS = (".png", ".svg", ".webp", ".xpm", ".jpg")
    _GENERIC_FALLBACKS = (
        "application-x-executable",
        "applications-other",
        "applications-system",
        "exec",
    )

    def __init__(
        self,
        icon_roots: list[Path] | None = None,
        pixmap_dirs: list[Path] | None = None,
        active_theme: str | None = None,
    ) -> None:
        self._icon_roots = icon_roots if icon_roots is not None else _default_icon_roots()
        self._pixmap_dirs = pixmap_dirs if pixmap_dirs is not None else _default_pixmap_dirs()
        theme = active_theme if active_theme is not None else read_active_kde_icon_theme()
        ordered_themes = [
            theme,
            "breeze-dark",
            "breeze",
            "Papirus-Dark",
            "Papirus",
            "Adwaita",
            "hicolor",
        ]
        self._themes = list(dict.fromkeys(t for t in ordered_themes if _is_safe_rel_icon_segment(t)))
        self._cache: collections.OrderedDict[str, Path | None] = collections.OrderedDict()
        self._max_cache_size: int = 512
        self._generic_cached: Path | None = None
        self._generic_checked = False
        self._index: dict[str, Path] | None = None
        self._index_lower: dict[str, Path] | None = None
        trusted: list[Path] = []
        for r in (*self._icon_roots, *self._pixmap_dirs, *_default_trusted_absolute_icon_roots()):
            try:
                trusted.append(r.resolve())
            except OSError:
                trusted.append(r)
        self._trusted_abs_roots: tuple[Path, ...] = tuple(dict.fromkeys(trusted))

    def _build_index(self) -> None:
        """Scan configured icon themes and pixmap directories once in priority order."""
        index: dict[str, Path] = {}
        index_lower: dict[str, Path] = {}
        ext_rank = {ext: idx for idx, ext in enumerate(self._EXTENSIONS)}

        def _scan_dir(d: Path) -> None:
            try:
                with os.scandir(d) as it:
                    dir_best: dict[str, tuple[int, Path]] = {}
                    for entry in it:
                        name = entry.name
                        dot = name.rfind(".")
                        if dot <= 0:
                            continue
                        ext = name[dot:].lower()
                        rank = ext_rank.get(ext)
                        if rank is None:
                            continue
                        stem = name[:dot]
                        prev = dir_best.get(stem)
                        if prev is not None and prev[0] <= rank:
                            continue
                        try:
                            if not entry.is_file(follow_symlinks=True):
                                continue
                        except OSError:
                            continue
                        dir_best[stem] = (rank, Path(entry.path))
            except OSError:
                return
            for stem, (_, path) in dir_best.items():
                if stem not in index:
                    index[stem] = path
                low = stem.lower()
                if low not in index_lower:
                    index_lower[low] = path

        for theme in self._themes:
            for root in self._icon_roots:
                theme_dir = root / theme
                if not theme_dir.is_dir():
                    continue
                for size in self._PREFERRED_SIZES:
                    size_dir = theme_dir / size
                    if size_dir.is_dir():
                        for ctx in self._PREFERRED_CONTEXTS:
                            _scan_dir(size_dir / ctx)
                    for ctx in self._PREFERRED_CONTEXTS:
                        _scan_dir(theme_dir / ctx / size)

        for pdir in self._pixmap_dirs:
            if pdir.is_dir():
                _scan_dir(pdir)

        self._index = index
        self._index_lower = index_lower

    def _resolve_absolute(self, candidate: Path) -> Path | None:
        if candidate.suffix.lower() not in self._EXTENSIONS:
            return None
        try:
            resolved = candidate.resolve(strict=True)
            if resolved.suffix.lower() not in self._EXTENSIONS or not resolved.is_file():
                return None
            if resolved.stat().st_size > _MAX_ICON_FILE_BYTES:
                return None
        except OSError:
            return None
        if not any(resolved.is_relative_to(root) for root in self._trusted_abs_roots):
            return None
        return resolved

    def resolve(self, icon_name: str, *, allow_generic_fallback: bool = False) -> Path | None:
        key = icon_name.strip()
        found: Path | None = None
        if key:
            if key in self._cache:
                found = self._cache[key]
                self._cache.move_to_end(key)
            else:
                found = self._resolve_uncached(key)
                # Try lowercase or last dotted segment if exact stem missed (relative safe names only)
                if found is None and _is_safe_rel_icon_segment(key):
                    if key != key.lower():
                        found = self._resolve_uncached(key.lower())
                    if found is None and "." in key:
                        short = key.rsplit(".", 1)[-1]
                        if short and short != key:
                            found = self._resolve_uncached(short)
                self._cache[key] = found
                self._cache.move_to_end(key)
                while len(self._cache) > self._max_cache_size:
                    self._cache.popitem(last=False)

        if found is not None or not allow_generic_fallback:
            return found

        if not self._generic_checked:
            self._generic_checked = True
            for fallback_name in self._GENERIC_FALLBACKS:
                p = self._resolve_uncached(fallback_name)
                if p is not None:
                    self._generic_cached = p
                    break
        return self._generic_cached

    def _resolve_uncached(self, icon_name: str) -> Path | None:
        if "\x00" in icon_name:
            return None
        candidate = Path(icon_name)
        if candidate.is_absolute():
            return self._resolve_absolute(candidate)
        if not _is_safe_rel_icon_segment(icon_name):
            return None

        stem = icon_name
        for ext in self._EXTENSIONS:
            if stem.lower().endswith(ext):
                stem = stem[: -len(ext)]
                break
        if not _is_safe_rel_icon_segment(stem):
            return None

        if self._index is None:
            self._build_index()
        assert self._index is not None and self._index_lower is not None
        found = self._index.get(stem) or self._index_lower.get(stem.lower())
        if found is not None:
            try:
                if found.stat().st_size > _MAX_ICON_FILE_BYTES:
                    return None
            except OSError:
                return None
        return found


def _trim_and_resize_rgba(raw_png_or_path: bytes | Path, max_px: int = 128) -> tuple[bytes, int, int] | None:
    """Trim empty transparent margins and resize proportionally without padding to a square."""
    try:
        from PIL import Image

        src = io.BytesIO(raw_png_or_path) if isinstance(raw_png_or_path, bytes) else raw_png_or_path
        with Image.open(src) as img:
            rgba = img.convert("RGBA")
            # Ignore barely-visible alpha noise (<= 8) so transparent borders trim cleanly
            alpha = rgba.getchannel("A")
            mask = alpha.point(lambda p: 255 if p > 8 else 0)
            bbox = mask.getbbox()
            if bbox:
                rgba = rgba.crop(bbox)

            rgba.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
            w, h = rgba.size
            if w <= 0 or h <= 0:
                return None

            out = io.BytesIO()
            rgba.save(out, format="PNG")
            return out.getvalue(), w, h
    except Exception:
        return None


def _rasterize_icon_to_png(icon_path: Path, size_px: int = 128) -> tuple[bytes, int, int] | None:
    """Convert an SVG/PNG/XPM icon into a trimmed, aspect-ratio-preserving PNG."""
    try:
        if icon_path.stat().st_size > _MAX_ICON_FILE_BYTES:
            return None
    except OSError:
        return None
    suffix = icon_path.suffix.lower()

    if suffix == ".svg":
        raw_png: bytes | None = None
        rsvg = _cached_which("rsvg-convert")
        if rsvg:
            try:
                proc = subprocess.run(
                    [rsvg, "-w", str(size_px), "-h", str(size_px), "--keep-aspect-ratio", "--", str(icon_path.resolve())],
                    capture_output=True,
                    timeout=3,
                    check=True,
                )
                if proc.stdout:
                    raw_png = proc.stdout
            except Exception:
                pass
        if raw_png is None:
            magick = _cached_which("magick") or _cached_which("convert")
            if magick:
                try:
                    proc = subprocess.run(
                        [
                            magick,
                            "-background",
                            "none",
                            f"svg:{icon_path.resolve()}",
                            "-resize",
                            f"{size_px}x{size_px}",
                            "png:-",
                        ],
                        capture_output=True,
                        timeout=3,
                        check=True,
                    )
                    if proc.stdout:
                        raw_png = proc.stdout
                except Exception:
                    pass
        if not raw_png:
            return None
        trimmed = _trim_and_resize_rgba(raw_png, max_px=size_px)
        return trimmed if trimmed is not None else (raw_png, size_px, size_px)

    trimmed = _trim_and_resize_rgba(icon_path, max_px=size_px)
    if trimmed is not None:
        return trimmed

    if suffix == ".png":
        try:
            import PIL.Image  # noqa: F401
            # Pillow is installed and rejected this file -> do not pass raw unvalidated bytes.
            return None
        except ImportError:
            pass
        try:
            data = icon_path.read_bytes()
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                return data, size_px, size_px
        except OSError:
            return None
    return None


def _encode_kitty_image(
    png_bytes: bytes,
    *,
    row: int,
    col: int,
    cols: int | None = None,
    rows: int | None = None,
    image_id: int = 1,
) -> bytes:
    """Build Kitty graphics protocol escape sequence placing a PNG at (row, col).

    Passes only ONE of c= or r= so the terminal always preserves exact pixel aspect ratio
    without stretching.
    """
    b64 = base64.b64encode(png_bytes)
    chunk_size = 4096
    chunks = [b64[i : i + chunk_size] for i in range(0, len(b64), chunk_size)] or [b""]

    dim_parts: list[str] = []
    if cols is not None:
        dim_parts.append(f"c={cols}")
    if rows is not None:
        dim_parts.append(f"r={rows}")
    dim_str = (",".join(dim_parts) + ",") if dim_parts else ""

    parts: list[bytes] = [
        b"\x1b7",
        f"\x1b[{row + 1};{col + 1}H".encode("ascii"),
    ]
    for idx, chunk in enumerate(chunks):
        more = 1 if idx < len(chunks) - 1 else 0
        if idx == 0:
            header = (
                f"\x1b_Ga=T,f=100,t=d,i={image_id},p=1,"
                f"{dim_str}C=1,q=2,m={more};"
            ).encode("ascii")
        else:
            header = f"\x1b_Gm={more},q=2;".encode("ascii")
        parts.append(header + chunk + b"\x1b\\")
    parts.append(b"\x1b8")
    return b"".join(parts)


def _fit_png_to_pixel_box(png_bytes: bytes, target_w: int, target_h: int) -> bytes | None:
    """Resize trimmed icon proportionally and center it on an exact transparent (target_w, target_h) canvas.

    This guarantees zero stretching when both c= and r= are passed (fixing Konsole's oversized
    single-axis Kitty bug while keeping exact aspect ratio on Kitty and Ghostty) and exact pixel
    alignment for Sixel terminals like Foot.
    """
    if target_w <= 0 or target_h <= 0:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            rgba = img.convert("RGBA")
            w, h = rgba.size
            if w <= 0 or h <= 0:
                return None
            scale = min(target_w / w, target_h / h)
            new_w = max(1, min(target_w, int(round(w * scale))))
            new_h = max(1, min(target_h, int(round(h * scale))))
            if (new_w, new_h) != (w, h):
                rgba = rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
            ox = (target_w - new_w) // 2
            oy = (target_h - new_h) // 2
            canvas.paste(rgba, (ox, oy), rgba)
            out = io.BytesIO()
            canvas.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return None


def _encode_sixel_pillow(
    png_bytes: bytes,
    *,
    max_colors: int = 48,
    opaque_bg: bool = False,
) -> bytes | None:
    """Pure-Python Pillow Sixel encoder with explicit raster size.

    Uses P2=1 (transparent background) by default so Foot/Sixel icons never show an opaque
    black rectangle behind circular/shaped icons; pre-refresh DECERA + space wipe inside
    synchronized output prevents any overlapping or stacking.
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            rgba = img.convert("RGBA")
            w, h = rgba.size
            if w <= 0 or h <= 0:
                return None
            alpha = rgba.getchannel("A").tobytes()
            rgb = rgba.convert("RGB")
            pal_img = rgb.quantize(
                colors=max(2, min(64, max_colors)),
                method=Image.Quantize.MEDIANCUT,
                dither=Image.Dither.NONE,
            )
            indices = pal_img.tobytes()
            raw_pal = pal_img.getpalette() or []
    except Exception:
        return None

    used_colors: set[int] = set()
    for i, a in enumerate(alpha):
        if a > 32:
            used_colors.add(indices[i])
    if not used_colors:
        return None

    p2 = 0 if opaque_bg else 1
    out: list[str] = [f'\x1bP0;{p2};0q"1;1;{w};{h}']
    for c in sorted(used_colors):
        r = round(raw_pal[c * 3] * 100 / 255)
        g = round(raw_pal[c * 3 + 1] * 100 / 255)
        b = round(raw_pal[c * 3 + 2] * 100 / 255)
        out.append(f"#{c};2;{r};{g};{b}")

    def _rle(masks: list[int]) -> str:
        end = len(masks)
        while end > 0 and masks[end - 1] == 0:
            end -= 1
        if end == 0:
            return ""
        chunks: list[str] = []
        idx = 0
        while idx < end:
            val = masks[idx]
            run = 1
            while idx + run < end and masks[idx + run] == val:
                run += 1
            ch = chr(63 + val)
            if run >= 4:
                chunks.append(f"!{run}{ch}")
            else:
                chunks.append(ch * run)
            idx += run
        return "".join(chunks)

    num_bands = (h + 5) // 6
    for band in range(num_bands):
        y0 = band * 6
        band_h = min(6, h - y0)
        band_masks: dict[int, list[int]] = {}
        for dy in range(band_h):
            row_off = (y0 + dy) * w
            bit = 1 << dy
            for x in range(w):
                pos = row_off + x
                if alpha[pos] <= 32:
                    continue
                c = indices[pos]
                arr = band_masks.get(c)
                if arr is None:
                    arr = [0] * w
                    band_masks[c] = arr
                arr[x] |= bit

        first = True
        for c, masks in band_masks.items():
            encoded = _rle(masks)
            if not encoded:
                continue
            if not first:
                out.append("$")
            out.append(f"#{c}{encoded}")
            first = False
        if band < num_bands - 1:
            out.append("-")

    out.append("\x1b\\")
    return "".join(out).encode("ascii")


def _encode_sixel_raw(
    png_bytes: bytes,
    *,
    width_px: int = 64,
    height_px: int | None = None,
    already_fitted: bool = False,
) -> bytes | None:
    """Encode PNG bytes to raw Sixel payload (Pillow first, ImageMagick fallback)."""
    target_h = height_px or width_px
    src_bytes = png_bytes if already_fitted else (_fit_png_to_pixel_box(png_bytes, width_px, target_h) or png_bytes)
    sixel_raw = _encode_sixel_pillow(src_bytes)

    if not sixel_raw:
        magick = _cached_which("magick") or _cached_which("convert")
        if magick:
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tf.write(src_bytes)
                    tmp_path = Path(tf.name)
                proc = subprocess.run(
                    [
                        magick,
                        "-background",
                        "none",
                        f"png:{tmp_path}",
                        "-resize",
                        f"{width_px}x{target_h}",
                        "sixel:-",
                    ],
                    capture_output=True,
                    timeout=3,
                    check=True,
                )
                if proc.stdout:
                    sixel_raw = proc.stdout
            except Exception:
                sixel_raw = None
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    return sixel_raw or None


def _encode_sixel_image(
    png_bytes: bytes,
    *,
    row: int,
    col: int,
    width_px: int = 64,
    height_px: int | None = None,
) -> bytes | None:
    """Convert PNG bytes to a positioned Sixel escape sequence (Pillow first, ImageMagick fallback)."""
    sixel_raw = _encode_sixel_raw(png_bytes, width_px=width_px, height_px=height_px)
    if not sixel_raw:
        return None
    return (
        b"\x1b7"
        + f"\x1b[{row + 1};{col + 1}H".encode("ascii")
        + sixel_raw
        + b"\x1b8"
    )


def _write_all_stdout(data: bytes) -> bool:
    """Write the complete byte payload to stdout without allowing short PTY writes."""
    if not data:
        return True
    try:
        sys.stdout.flush()
    except Exception:
        pass
    try:
        fd = sys.stdout.fileno()
    except Exception:
        return False

    offset = 0
    total = len(data)
    while offset < total:
        try:
            n = os.write(fd, data[offset:])
            if n <= 0:
                return False
            offset += n
        except InterruptedError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                try:
                    select.select([], [fd], [], 0.25)
                except Exception:
                    return False
                continue
            return False
    return True


class TerminalImageRenderer:
    """Manages cached icon rendering with dynamic sizing and clean teardown inside curses."""

    _MAX_PNG_CACHE = 64
    _MAX_RENDER_CACHE = 64

    def __init__(
        self,
        caps: TerminalCapabilities,
        resolver: IconResolver | None = None,
    ) -> None:
        self.caps = caps
        self.resolver = resolver or IconResolver()
        self._png_cache: collections.OrderedDict[str, tuple[bytes, int, int] | None] = collections.OrderedDict()
        self._fitted_png_cache: collections.OrderedDict[tuple[str, int, int], bytes | None] = collections.OrderedDict()
        self._sixel_raw_cache: collections.OrderedDict[tuple[str, int, int], bytes | None] = collections.OrderedDict()
        self._last_slot_state: dict[int, tuple[str, int, int, int, int]] = {}
        self._has_drawn = False

    @staticmethod
    def _lru_put(cache: collections.OrderedDict[Any, Any], key: Any, value: Any, max_size: int) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)

    def _get_png(self, icon_key: str) -> tuple[bytes, int, int] | None:
        cache_key = icon_key or "__generic_app__"
        if cache_key in self._png_cache:
            self._png_cache.move_to_end(cache_key)
            return self._png_cache[cache_key]

        path = self.resolver.resolve(icon_key, allow_generic_fallback=True)
        result = _rasterize_icon_to_png(path, size_px=128) if path is not None else None
        self._lru_put(self._png_cache, cache_key, result, self._MAX_PNG_CACHE)
        return result

    def begin_sync_update(self) -> None:
        """Start DEC Mode 2026 synchronized output frame (atomic clear + curses refresh + draw)."""
        if self.caps.protocol == "sixel":
            _write_all_stdout(b"\x1b[?2026h")

    def end_sync_update(self) -> None:
        """Finish DEC Mode 2026 synchronized output frame."""
        if self.caps.protocol == "sixel":
            _write_all_stdout(b"\x1b[?2026l")

    def has_cached_icon(
        self,
        icon_key: str,
        *,
        max_cols: int = 10,
        max_rows: int = 4,
    ) -> bool:
        """Return True if icon_key is already rasterized (and Sixel-encoded when using Sixel)."""
        cache_key = icon_key or "__generic_app__"
        if cache_key not in self._png_cache:
            return False
        if self.caps.protocol != "sixel":
            return True
        cell_w_px, cell_h_px = get_terminal_cell_pixels()
        target_w = max(6, int(math.floor(max_cols * cell_w_px)))
        target_h = max(6, (int(math.floor(max_rows * cell_h_px)) // 6) * 6)
        return (cache_key, target_w, target_h) in self._sixel_raw_cache

    @staticmethod
    def _sixel_clear_rows_bytes(row: int, col: int, cols: int, rows: int) -> bytes:
        c_cnt = max(1, cols)
        r_cnt = max(1, rows)
        blank = " " * c_cnt
        top = row + 1
        left = col + 1
        bottom = row + r_cnt
        right = col + c_cnt
        # Emit DECERA rectangular erase (supported by Foot/XTerm) + space overwrite fallback.
        parts: list[bytes] = [f"\x1b[{top};{left};{bottom};{right}$z".encode("ascii")]
        for r in range(r_cnt):
            parts.append(f"\x1b[{row + r + 1};{col + 1}H{blank}".encode("ascii"))
        return b"".join(parts)

    @classmethod
    def _sixel_clear_box_bytes(
        cls, row: int, col: int, cols: int, rows: int, *, sync_wrap: bool = True
    ) -> bytes:
        body = b"\x1b7\x1b[0m" + cls._sixel_clear_rows_bytes(row, col, cols, rows) + b"\x1b8"
        if sync_wrap:
            return b"\x1b[?2026h" + body + b"\x1b[?2026l"
        return body

    def clear_all(self) -> None:
        """Delete any active terminal images and reset slot cache."""
        if self.caps.protocol == "kitty" and self._has_drawn:
            _write_all_stdout(b"\x1b_Ga=d,d=A,q=2\x1b\\")
        elif self.caps.protocol == "sixel" and self._last_slot_state:
            parts: list[bytes] = [b"\x1b[?2026h\x1b7\x1b[0m"]
            for _, row, col, cols, rows in self._last_slot_state.values():
                parts.append(self._sixel_clear_rows_bytes(row, col, cols, rows))
            parts.append(b"\x1b8\x1b[?2026l")
            _write_all_stdout(b"".join(parts))
        self._last_slot_state.clear()
        self._has_drawn = False

    def clear_slot(self, slot_id: int, *, sync_wrap: bool = True) -> None:
        prev = self._last_slot_state.get(slot_id)
        if prev is None:
            return
        if self.caps.protocol == "kitty":
            _write_all_stdout(f"\x1b_Ga=d,d=I,i={slot_id},q=2\x1b\\".encode("ascii"))
        elif self.caps.protocol == "sixel":
            _, row, col, cols, rows = prev
            _write_all_stdout(self._sixel_clear_box_bytes(row, col, cols, rows, sync_wrap=sync_wrap))
        self._last_slot_state.pop(slot_id, None)

    def draw_icon(
        self,
        icon_key: str,
        *,
        box_row: int,
        box_col: int,
        max_cols: int = 10,
        max_rows: int = 4,
        slot_id: int = 1,
        force: bool = False,
        sync_wrap: bool = True,
    ) -> bool:
        """Render an icon centered inside (box_row, box_col, max_cols, max_rows) preserving aspect ratio."""
        if not self.caps.has_graphics:
            return False

        item = self._get_png(icon_key)
        if item is None:
            self.clear_slot(slot_id)
            return False

        png_bytes, img_w, img_h = item
        cache_key = icon_key or "__generic_app__"
        cell_w_px, cell_h_px = get_terminal_cell_pixels()
        cell_aspect = cell_w_px / cell_h_px
        if self.caps.protocol == "sixel":
            # Keep Sixel raster strictly inside the cell box and aligned to 6-px bands so
            # Foot/Sixel terminals never spill a 1-4 px sliver outside the cleared cell rect.
            target_w = max(6, int(math.floor(max_cols * cell_w_px)))
            target_h = max(6, (int(math.floor(max_rows * cell_h_px)) // 6) * 6)
        else:
            target_w = max(16, int(round(max_cols * cell_w_px)))
            target_h = max(16, int(round(max_rows * cell_h_px)))

        # Fit trimmed icon proportionally into an exact transparent (target_w, target_h) canvas.
        fit_key = (cache_key, target_w, target_h)
        if fit_key not in self._fitted_png_cache:
            # Cap Kitty upload resolution to <= 256px while preserving exact aspect ratio.
            k_w, k_h = target_w, target_h
            if self.caps.protocol == "kitty" and max(k_w, k_h) > 256:
                scale = 256.0 / max(k_w, k_h)
                k_w = max(16, int(round(k_w * scale)))
                k_h = max(16, int(round(k_h * scale)))
            self._lru_put(
                self._fitted_png_cache,
                fit_key,
                _fit_png_to_pixel_box(png_bytes, k_w, k_h),
                self._MAX_RENDER_CACHE,
            )
        else:
            self._fitted_png_cache.move_to_end(fit_key)
        fitted_png = self._fitted_png_cache[fit_key]

        if fitted_png is not None:
            row, col, draw_cols, draw_rows = box_row, box_col, max_cols, max_rows
        else:
            draw_cols, draw_rows = compute_icon_cell_box(
                img_w,
                img_h,
                max_cols=max_cols,
                max_rows=max_rows,
                cell_aspect=cell_aspect,
            )
            row = box_row + max(0, (max_rows - draw_rows) // 2)
            col = box_col + max(0, (max_cols - draw_cols) // 2)

        sig = (cache_key, row, col, draw_cols, draw_rows)
        prev = self._last_slot_state.get(slot_id)
        if not force and prev == sig and self.caps.protocol == "kitty":
            return True

        payload: bytes | None = None
        if self.caps.protocol == "kitty":
            if slot_id in self._last_slot_state:
                self.clear_slot(slot_id)
            if fitted_png is not None:
                # Canvas aspect ratio matches (max_cols * cell_w_px) : (max_rows * cell_h_px),
                # so passing BOTH c= and r= gives zero stretching on Kitty/Ghostty AND exact
                # sizing on Konsole (which ignores single-axis c= or r=).
                payload = _encode_kitty_image(
                    fitted_png,
                    row=row,
                    col=col,
                    cols=draw_cols,
                    rows=draw_rows,
                    image_id=slot_id,
                )
            else:
                img_aspect = (img_w / img_h) if img_h > 0 else 1.0
                box_aspect = (max_cols * cell_aspect) / max(1, max_rows)
                if img_aspect >= box_aspect:
                    k_cols, k_rows = max_cols, None
                else:
                    k_cols, k_rows = None, max_rows
                payload = _encode_kitty_image(
                    png_bytes, row=row, col=col, cols=k_cols, rows=k_rows, image_id=slot_id
                )
        elif self.caps.protocol == "sixel":
            if fit_key not in self._sixel_raw_cache:
                self._lru_put(
                    self._sixel_raw_cache,
                    fit_key,
                    _encode_sixel_raw(
                        fitted_png if fitted_png is not None else png_bytes,
                        width_px=target_w,
                        height_px=target_h,
                        already_fitted=(fitted_png is not None),
                    ),
                    self._MAX_RENDER_CACHE,
                )
            else:
                self._sixel_raw_cache.move_to_end(fit_key)
            sixel_raw = self._sixel_raw_cache[fit_key]
            if sixel_raw:
                # Atomic Synchronized Output: reset SGR, wipe previous + current box cells,
                # emit Sixel at (row, col), and restore cursor in a single complete write.
                parts: list[bytes] = [b"\x1b[?2026h\x1b7\x1b[0m" if sync_wrap else b"\x1b7\x1b[0m"]
                if prev is not None:
                    _, p_row, p_col, p_cols, p_rows = prev
                    if (p_row, p_col, p_cols, p_rows) != (row, col, draw_cols, draw_rows):
                        parts.append(self._sixel_clear_rows_bytes(p_row, p_col, p_cols, p_rows))
                parts.append(self._sixel_clear_rows_bytes(row, col, draw_cols, draw_rows))
                parts.append(f"\x1b[{row + 1};{col + 1}H".encode("ascii"))
                parts.append(sixel_raw)
                parts.append(b"\x1b8\x1b[?2026l" if sync_wrap else b"\x1b8")
                payload = b"".join(parts)

        if not payload:
            return False

        if _write_all_stdout(payload):
            self._last_slot_state[slot_id] = sig
            self._has_drawn = True
            return True
        return False
