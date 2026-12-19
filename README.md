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

---

## Repository Structure

| Path | Description |
|---|---|
| `J_OS-prot02/` | Latest Prot02 package tree (`pkg/`), `build-deb.sh`, `J_OS-prot02-all.deb`, and minimal fast-layer ISO builder (`bake-prot02-iso.py`). |
| `j-os-desktop-2.0.7-pulse/` | Isolated `2.0.7` BASE + PULSE `.deb` workspace and helper installers (`install-chrome.sh`, `setup-jos.sh`). |
| `j-os-desktop-2.0.6-base/` | Intact unmodified extraction of the verified Prot01 `2.0.6` `.deb`. |
| `JOS_DEBS/` | Ready-to-install `.deb`s (`2.0.6` & `2.0.7`) and Chrome/setup scripts. |
| `vm/` | QEMU/KVM UEFI OVMF VM launcher (`launch-ubuntu-vm.sh`) and config. |
| `dev-design (1).md` | Phase 2 specification for Desktop Selection & PULSE News Desktop. |
| `restore-isos.sh` | Downloads, reassembles, and SHA-256 verifies Prot01, Prot02, and Ubuntu 26.04.1 ISOs. |
| `j_os_history.db.enc` | AES-256-CBC (PBKDF2) encrypted SQLite archive of J_OS build & development history. |
| `build-history-db (1).py` | SQLite history database schema & ingestion builder. |
| `license` | Project license. |

---

## Quick Start

### Install `J_OS-prot02-all.deb` on Ubuntu 26.04 LTS
```bash
sudo apt update && sudo apt install -y ./J_OS-prot02/J_OS-prot02-all.deb
j-os-apply-user-config --force
```
*(Log out and back in once if GNOME Shell was already running before installation.)*

### Rebuild `J_OS-prot02-all.deb` from Source
```bash
./J_OS-prot02/build-deb.sh
```

### Download & Restore Bootable ISOs (GitHub Releases)
Because GitHub caps single release assets at 2 GiB, the 4.2 GB Prot01 and Prot02 ISOs are hosted on [GitHub Releases](https://github.com/Jrayraz/J_OS/releases) in `< 1.8 GB` split parts with `SHA256SUMS.txt`.

```bash
./restore-isos.sh            # restores Prot01, Prot02, and official Ubuntu 26.04.1 ISOs
./restore-isos.sh --prot02   # restores J_OS-prot02/J_OS-prot02-amd64.iso only
./restore-isos.sh --prot01   # restores J_OS-stable-Prot01-amd64.iso only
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
