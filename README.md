# FreezerCTL

Automatic background app freezer for **KDE Plasma 6** using Linux **cgroup v2** (`systemd --user` `FreezeUnit` / `ThawUnit`).

FreezerCTL pauses allowlisted background desktop apps (browsers, Electron/Flatpak apps, chat clients, etc.) when you switch away or enter fullscreen, freeing CPU cycles and battery without killing your tabs or app state—and thaws them immediately when you return focus, unminimize a window, or click a system tray icon.

> [!NOTE]
> This project was written entirely by AI with human oversight, testing, and review.

---

## Features & Safety Guards

FreezerCTL is **strictly opt-in** (`allowlist = []` and `dry_run = true` by default) and protects critical system units with a hard denylist (`plasma-*`, `kwin*`, `pipewire*`, `wireplumber*`, `dbus*`, `systemd*`, etc.).

- **Trigger modes:**
  - `fullscreen` *(default)* — freeze allowlisted background apps while a non-allowlisted app is fullscreen (e.g., games, media players)
  - `unfocused` — freeze allowlisted apps after they lose focus for `debounce_seconds`
  - Per-app trigger mode overrides (`[app_modes]`) and per-app delay overrides (`[app_delays]`)
- **Flatpak & multi-process app support:** Resolves and thaws all sibling systemd units for an app (`app-<id>@<uuid>.service`, `app-flatpak-<id>-*.scope`, and secondary Zypak scopes) so Chromium/Electron/Flatpak apps restore cleanly.
- **Audio guard (`skip_if_playing_audio`):** Detects active PipeWire and PulseAudio playback/capture streams (music, voice calls, mic capture) and postpones freezing.
- **Activity / Busy guard (`skip_if_busy`):** Checks sustained CPU usage, disk write throughput, and active download/temp files (`.part`, `.crdownload`, etc.) before freezing.
- **Inhibitor guard (`skip_if_inhibited`):** Respects active KDE PowerDevil, ScreenSaver, and `systemd-logind` blocking inhibitors.
- **System tray & Smart Wake IPC guard (`skip_tray_only_apps`, `ipc_guard_mode`):**
  - Protects apps closed to the system tray (no open window, owned tray icon).
  - Monitors session D-Bus (`BecomeMonitor`) and local/LAN IPC sockets to automatically thaw minimized tray/service apps on tray clicks, notifications/D-Bus calls, or incoming connections (e.g., Discord, KeePassXC, Syncthing, LocalSend, KDE Connect).
- **Multi-monitor & visibility guards:** Keeps fullscreen/maximized apps on secondary monitors awake (`keep_other_monitor_fullscreen`), and optionally skips freezing visible uncovered windows (`skip_visible_windows`).
- **FUSE deadlock protection (`skip_fuse_mounts`):** Refuses to freeze cgroups hosting `/dev/fuse` daemons (e.g., Type-2 AppImages, `sshfs`, `rclone`, VeraCrypt) to prevent kernel `D`-state stalls.
- **Interactive TUI, Live Monitor, Picker & System Doctor:**
  - `freezerctl` — interactive terminal dashboard with themes (`frost`, `kde`, `catppuccin`, `nord`, `gruvbox`, `tokyo-night`, `dracula`, `rose-pine`, `terminal`, `monochrome`)
  - `freezerctl monitor` — `btop`-inspired live CPU/RAM & savings monitor
  - `freezerctl doctor` — live diagnostics for cgroup v2, KWin script, D-Bus `BecomeMonitor`, audio, tray, inhibitors, and power profiles
  - `freezerctl pick` — KDE `kdialog` (or TUI) app checklist picker
- **Automatic AC / Battery profiles:** Optional switching between `plugged_in`, `battery`, `gaming`, or custom profiles.
- **Fail-safe recovery:** `ExecStopPost` runs `freezerctl thaw-all` whenever the daemon stops, and `freezerctl thaw-all` works offline directly via systemd even if the daemon is down.

---

## Requirements

- **KDE Plasma 6** (KWin 6, `kpackagetool6`, `kwriteconfig6`, and one of `qdbus6`, `qdbus-qt6`, `qdbus`, or `gdbus`)
- **systemd user session** with **cgroup v2** (`FreezerState` support)
- **Python 3.11+** with **PyGObject** (`python3-gi` + `gir1.2-glib-2.0` on Debian/Ubuntu, `python3-gobject` on Fedora/openSUSE, `python-gobject` on Arch)
- **Optional (recommended):**
  - `pipewire` (`pw-dump`) or `pulseaudio-utils` (`pactl`) for the audio guard
  - `kdialog` for the graphical app picker (`freezerctl pick --tui` works without it)
  - **Pillow** (`python3-pil` / `python3-pillow` / `python-pillow`) and **librsvg** (`rsvg-convert`) for crisp app icons in terminals supporting graphics protocols (Kitty, Ghostty, Konsole, Foot, etc.)

---

## Installation

```bash
git clone https://github.com/unknownsprs/FreezerCTL.git
cd FreezerCTL
./install.sh
```

The installer:
1. Installs the daemon, CLI/TUI/Monitor/Doctor to `~/.local/lib/freezerctl` and `~/.local/bin/freezerctl`
2. Installs and enables the KWin 6 script (`freezerctl`)
3. Installs, enables, and starts the `systemd --user` service (`freezerctl.service`)
4. Creates `~/.config/freezerctl/config.toml` with **`dry_run = true`** and **`allowlist = []`** (existing configs are preserved on upgrade)

Make sure `~/.local/bin` is in your `PATH`.

---

## Quick Start (Safe First Run)

1. **Verify your environment:**
   ```bash
   freezerctl doctor
   ```
2. **Choose which apps FreezerCTL is allowed to freeze:**
   ```bash
   freezerctl pick
   ```
   *(Or edit `~/.config/freezerctl/config.toml` directly and run `freezerctl reload`.)*
3. **Watch dry-run logs** to confirm everything behaves as expected:
   ```bash
   journalctl --user -u freezerctl -f
   ```
4. **Enable live freezing:**
   Open `freezerctl` (Settings) or set `dry_run = false` in `~/.config/freezerctl/config.toml`, then run:
   ```bash
   freezerctl reload
   ```

---

## CLI Commands

| Command | Description |
| --- | --- |
| `freezerctl` / `freezerctl tui` | Open the interactive terminal dashboard |
| `freezerctl monitor` | Open the live CPU/RAM & savings cgroup v2 monitor |
| `freezerctl doctor [--json]` | Run system health, dependency, daemon, and guard diagnostics |
| `freezerctl status [--json]` | Show daemon status and currently frozen units |
| `freezerctl pick [--tui]` | Open the interactive app allowlist checklist (`kdialog` or TUI) |
| `freezerctl freeze-now` | Immediately freeze eligible running background apps |
| `freezerctl thaw-all` | Force-thaw every frozen app unit immediately (works even if daemon is stopped) |
| `freezerctl toggle` | Pause or resume automatic freezing |
| `freezerctl reload` | Reload `config.toml` without restarting the daemon |

UI commands also accept `--no-graphics` and `--theme <name>`.

---

## Configuration

See [`config/config.toml.example`](config/config.toml.example) for a fully documented list of all options, per-app overrides (`[app_modes]`, `[app_delays]`), and power profiles (`[profiles.*]`).

The active config lives at `~/.config/freezerctl/config.toml`.

---

## Troubleshooting & Emergency Recovery

- **Something looks stuck frozen?** Run:
  ```bash
  freezerctl thaw-all
  ```
- **Check daemon health and active guards:**
  ```bash
  freezerctl doctor
  journalctl --user -u freezerctl -f
  ```
- **Reload the KWin 6 script manually** *(use `qdbus6`, `qdbus-qt6`, or `qdbus` depending on your distro)*:
  ```bash
  qdbus6 org.kde.KWin /Scripting org.kde.kwin.Scripting.unloadScript freezerctl
  qdbus6 org.kde.KWin /KWin reconfigure
  qdbus6 org.kde.KWin /Scripting start
  ```

---

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
node --check kwin-script/contents/code/main.js
bash -n install.sh uninstall.sh
```

---

## Uninstall

```bash
./uninstall.sh
```

Pass `--purge-config` to also delete `~/.config/freezerctl`:

```bash
./uninstall.sh --purge-config
```

`uninstall.sh` automatically runs `freezerctl thaw-all` before stopping the service and removing files.

---

## Screenshots

<p align="center">
  <img width="49%" alt="Screenshot 1" src="https://github.com/user-attachments/assets/2eb5143b-31d3-46b3-b50b-73d4f36caa61" />
  <img width="49%" alt="Screenshot 2" src="https://github.com/user-attachments/assets/7899ccd5-de6a-4e99-8f5a-cf0ec2c069fd" />
  <img width="49%" alt="Screenshot 3" src="https://github.com/user-attachments/assets/8d1eab14-1f81-4fed-9ad2-42c9a864adab" />
  <img width="49%" alt="Screenshot 4" src="https://github.com/user-attachments/assets/e92befb9-1a76-4a07-b1da-c7a2daf1f005" />
</p>

---

## License

GNU General Public License v3.0 or later — see [`LICENSE`](LICENSE).
