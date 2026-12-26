# J_OS Desktop

Custom **Ubuntu 26.04.1 LTS (GNOME Shell 50 / Mutter 18)** desktop environment featuring modular background widgets, pinned workspace webapps, dynamic per-device display optimization, and multi-desktop switching between **BASE** and **PULSE**.

---

## Highlights

### BASE Desktop (`Prot01` / `j-os-desktop 2.0.6`)
- **Background Surface Cards** (upper 2/3 of the screen, reserving the bottom 1/3 for future layers via `content-height-percent = 67`):
  - **`NOW PLAYING://`** — MPRIS2 media artwork, transport controls, interactive seek slider, and GNOME `MixerControl` system volume/mute bar.
  - **`NODE://`** — Live `journalctl --user -b` feed with `ALL`/`WARN`/`ERR` level cycling, one-click `COPY`, and `LOG`/`TERM` overlay toggle (borderless GTK4 + VTE 3.91 terminal).
  - **`CLIPBOARD://`** — Event-driven numbered clipboard history (`Meta.Selection`, automatically skips password-manager secrets).
  - **`SCRATCH://`** — Live `GFileMonitor` note preview with borderless autosaving GTK4 scratch editor.
- **Machine Vitals Rail & Corner Gear Menu** — Bottom strut reading `/proc`, `/sys`, and NetworkManager D-Bus with Cairo sparklines + bottom-right Gear menu for **Snapshots** (save, load, backup, delete), **Live Theme Editor** (5 presets + custom colors), **Setup Wizards**, **Settings**, and **Reset**.
- **Dynamic Onboarding & Pinned Webapps** — Zero hardcoded webapp URLs on fresh installs; first-boot GTK4/Adwaita onboarding wizard guides Chrome / Chrome Beta setup and dynamically attaches Workspace 1 & Workspace 2 webapps while hiding their icons from Ubuntu Dock via `DockFilter`.
- **Dynamic Per-Device Display Setup** — Queries `org.gnome.Mutter.DisplayConfig`, validates via `VERIFY` (`method=0`), and applies optimal resolution/scale before layout.
- **Lock-Screen PIN Widgets** — Solid-black PIN-protected widget cards mounted on `screenShieldGroup`.

### Prot02 Additions (`J_OS-prot02-all.deb` / `j-os-desktop 2.0.7`)
- **Bottom-Left Symmetric Desktop Selection Switcher** — Static, uniform 4-button `.jos-card` frame aligned with the left widget column:
  - BASE active: `|BASE| |2| |3| |4|`
  - PULSE active: `|1| |PULSE| |3| |4|`
  - Buttons `3` and `4` temporarily link to the BASE layout; desktops stay independent from Ubuntu's 4 GNOME workspaces.
- **PULSE News Desktop**:
  - **Bootstrap GUI** (`j-os-pulse-bootstrap`) — Prompts for ZIP/postal code (online lookup + offline US ZIP3 prefix fallback, e.g. `65793` → *Willow Springs, Missouri, United States*) and **five custom news topics**.
  - **4 Dedicated Live News Workspaces** served locally by a stdlib-only loopback server (`127.0.0.1:17420`, 5-minute RSS cache, live J_OS theme sync) in isolated per-workspace Chrome profiles (`j-os-pulse-webapp`):
    - **Workspace 1**: Country headlines
    - **Workspace 2**: State news
    - **Workspace 3**: Local news
    - **Workspace 4**: 5-tab custom topic news reader (1 tab per topic, keyboard shortcuts `1`–`5`)

### Prot03 / Prot04 / Prot05 Additions (`prot05/jos_prot05.deb` / `j-os-desktop 2.2.14-prot05`)
- **BASE Workspaces 3 & 4**:
  - **Workspace 3 (Locked System Workspace)**: Persistent, flush-maximized Microsoft Edge (Suno + Copilot sidebar with safe virtual-keyboard injection) integrated as a native J_OS system surface — dropped from Ubuntu Dash/Dock and Overview/Alt+Tab window grid, protected from accidental close/minimize/unmaximize by a `WS3 · SYSTEM` lock cap (click for Copilot toggle, Startup Page, Re-lock Surface, or WS3 Settings), with self-healing relaunch if closed.
  - **Workspace 4**: Classic Ubuntu/GNOME desktop (DING) enhanced with **Desktop Application Groups** (strictly isolated to BASE WS4 — pointer-capture left-click open & drag-to-reposition, Desktop-to-Group drag-and-drop, non-destructive `~/Desktop/.hidden` duplicate hiding).
- **Desktop 3 — `J_OS-Sec` (`|1| |2| |J_OS-Sec| |4|`)**:
  - **Workspace 1 (Pinned Center Slot)**: **Jonathan-DAR** (`j-os-radar`) — zero-bloat native acoustic sonar & RF proximity tracker built on pure NumPy DSP + PipeWire + Cairo inside the exact same widget geometry and symmetry as BASE WS1/WS2. Always starts in STANDBY (never auto-activates), requires confirmation before toggling ON or OFF, asks once per active run whether to keep persistent or kill when switching desktops, and intercepts MPRIS2 media playback with a **Kill Radar & Start Media / Keep Radar** guard when running persistently.
  - **Workspace 2 (Pinned Center Slot)**: **J_OS Security Vault** (`j-os-security-vault --pinned`) — DirKrypt (`gocryptfs` FUSE AES-256-GCM vault folders), KryptLock (chunked `.krypt` AES-256-GCM + legacy `.krypt`/`.key` compat), and RAM-only PassSave vault + GPG keys.
  - **Workspaces 3 & 4**: Clean classic Ubuntu desktop stubs ready for future security tools (with BASE WS4 App Groups strictly isolated to BASE WS4).
- **Bottom-Right Clock, Alarm & Calendar Widget**:
  - Live digital clock + date + 6 navigation chips (**Alarm**, **Timer**, **Countdown**, **Calendar**, **Clock**, **World**).
  - Custom repeating/one-time Alarms + Countdown completion chimes with automatic **PipeWire background audio muting** and **Disarm / Shut the fux up** ringing popup (`j-os-alarm-alert`).
  - **Google Calendar Sync** via Google's **Secret iCal URL** (stored in GNOME Keyring) plus optional two-way OAuth 2.0 PKCE.
- **Bottom-Center 3×3 J_OS Control Center**:
  - Row 1: **Memory Manager** (`j-os-memory-manager`), **Network Manager** (`j-os-network-manager` + `j-os-net-ctl` + `j-os-pyserver`), **System Debugger** (`j-os-debugger`).
  - Row 2: **Systemd Manager** (`j-os-systemd-manager` + `j-os-systemd-ctl`), **Cron Manager** (`j-os-cron-manager` + `j-os-cron-ctl`), **System Update** (`j-os-system-update` + `j-os-update-ctl`).
  - Row 3: **CPU & Power Tuner** (`j-os-cpu-tuner` + `j-os-cpu-ctl`), **Security Vault** (`j-os-security-vault`), **Hardware Inspector** (`j-os-hw-inspector` + `j-os-hw-ctl`).
- **PULSE News Enhancements**: Direct hometown/local publisher feeds, right-click article context menu (**Open**, **Open With**, **Copy Link**, **Save .PDF of Article…** via background headless Chromium/CDP).
- **Media-Guarded Live RAM Reclaim & Overview Isolation**: Reclaims cold cgroup v2 RAM from inactive webapps/browsers without freezing processes, automatically skipping any window playing audio/video, and isolates Activities Overview & Alt+Tab to the active J_OS desktop.

---

## Repository Structure

| Path | Description |
|---|---|
| `prot05/` | **Active canonical build** — Prot05 package tree (`pkg/`), `build-prot05.sh`, `jos_prot05.deb` (`2.2.14-prot05`), and `bug_prot05.txt`. |
| `scripts/` | Active build, ISO, and QA tooling: `bake-jos-iso.py` (fast-layer ISO re-baker targeting `prot05/jos_prot05.deb`), `smoke-test-jos.sh` (post-install live session verification), and `journal-setup.sh`. |
| `archive/` | Deprecated prototypes and historical releases (preserved, never deleted): `j-os-desktop-2.0.6-base/`, `j-os-desktop-2.0.7-pulse/`, `J_OS-prot02/`, `prot03/`, `prot04-beta/`, `JOS_DEBS/`, `debs/`, `docs/`, and `assets/`. |
| `vm/` | QEMU/KVM UEFI OVMF VM launcher (`launch-ubuntu-vm.sh`) and config. |
| `lte-sms-gui/` | Companion LTE SMS GUI tool (kept at top level for live desktop launcher compatibility). |
| `sinowealth-mouse-ctrl/` | Companion Sinowealth Mouse Studio tool (kept at top level for live desktop launcher compatibility). |
| `restore-isos.sh` | Downloads, reassembles, and SHA-256 verifies Prot01/Prot02/Ubuntu ISOs (and supports `--build-latest` to re-bake the newest Prot05 ISO locally). |
| `j_os_history.db.enc` | AES-256-CBC (PBKDF2) encrypted SQLite archive of J_OS build & development history (unencrypted `.db` files are never committed). |
| `build-history-db (1).py` | SQLite history database schema & ingestion builder. |
| `license` | Project license. |

---

## Quick Start

### Install Latest `jos_prot05.deb` on Ubuntu 26.04 LTS
```bash
sudo apt update && sudo apt install -y ./prot05/jos_prot05.deb
j-os-apply-user-config --force
```
*(Log out and back in once if GNOME Shell was already running before installation, then run `./scripts/smoke-test-jos.sh` to verify the live session.)*

### Rebuild `jos_prot05.deb` from Source
```bash
./prot05/build-prot05.sh
sudo apt install /tmp/jos_prot05.deb
```
*(Building also mirrors the `.deb` to `/tmp/jos_prot05.deb` with `0644` permissions so `apt` installs cleanly without the `_apt` sandbox notice.)*

### Post-Install Live Smoke Test
```bash
./scripts/smoke-test-jos.sh
```

### Restore Base ISO & Rebuild Latest Bootable Prot05 ISO Locally
Because GitHub caps single release assets at 2 GiB, base ISOs are hosted on [GitHub Releases](https://github.com/Jrayraz/J_OS/releases) in split parts. Instead of uploading a new 4.5 GB ISO on every build, restore the Prot01 base ISO and re-bake with the newest `.deb` (`prot05/jos_prot05.deb`):

```bash
# One-command restore Prot01 base ISO + bake latest prot05/jos_prot05.deb into prot05/J_OS-prot05-amd64.iso
./restore-isos.sh --build-latest

# Or run the two steps manually:
./restore-isos.sh --prot01
sudo python3 ./scripts/bake-jos-iso.py
```

### Spin Up a Test VM (QEMU/KVM + OVMF)
```bash
./vm/launch-ubuntu-vm.sh
```

### Encrypted Project History Database (`j_os_history.db.enc`)
`j_os_history.db.enc` is encrypted with OpenSSL AES-256-CBC (`-pbkdf2 -iter 200000`). To decrypt with your passphrase:
```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in j_os_history.db.enc -out j_os_history.db
```

---

## License
See [license](license).
