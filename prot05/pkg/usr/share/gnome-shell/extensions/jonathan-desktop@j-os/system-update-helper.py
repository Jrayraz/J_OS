#!/usr/bin/env python3
"""J_OS System Update Manager (prot05)

Interactive graphical APT, DPKG, and Snap update assistant:
- Refresh APT package indexes
- Upgrade installed APT packages & handle dependency upgrades safely
- Detect and complete pending DPKG configuration (`dpkg --audit` / `dpkg --configure -a`)
- Inspect and refresh installed Snap packages
- Streams live progress and errors into a responsive UI without blocking GNOME Shell
- Requires explicit authentication (pkexec) and confirmation before every modifying operation
"""

import datetime
import os
import shutil
import subprocess
import sys
import threading

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
if EXT_DIR not in sys.path:
    sys.path.insert(0, EXT_DIR)

from jos_theme import escape_markup, install_live_theme, load_jos_settings

APP_ID = "org.jos.SystemUpdate"


def _update_ctl_path() -> str:
    ctl = "/usr/bin/j-os-update-ctl"
    if not os.path.isfile(ctl):
        local = os.path.abspath(os.path.join(EXT_DIR, "..", "..", "..", "..", "bin", "j-os-update-ctl"))
        if os.path.isfile(local):
            ctl = local
    return ctl


def probe_system_update_status() -> dict:
    """Read-only inspection of upgradable APT packages, DPKG audit, Snap refreshes & reboot flag."""
    apt_upgradable = []
    try:
        cp = subprocess.run(["apt", "list", "--upgradable"], capture_output=True, text=True, timeout=15)
        for ln in cp.stdout.splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("Listing"):
                continue
            parts = ln.split()
            pkg_repo = parts[0]
            pkg_name = pkg_repo.split("/", 1)[0]
            new_ver = parts[1] if len(parts) > 1 else ""
            old_ver = ""
            if "[upgradable from:" in ln:
                old_ver = ln.split("[upgradable from:", 1)[1].rstrip("]").strip()
            apt_upgradable.append({
                "name": pkg_name,
                "new_ver": new_ver,
                "old_ver": old_ver,
                "raw": ln,
            })
    except Exception:
        pass

    dpkg_audit = ""
    try:
        cp2 = subprocess.run(["dpkg", "--audit"], capture_output=True, text=True, timeout=10)
        dpkg_audit = (cp2.stdout or "").strip()
    except Exception:
        pass

    # Simulate full-upgrade to see whether dependency upgrades or removals exist
    full_sim_summary = ""
    full_removals = []
    try:
        cp3 = subprocess.run(["apt-get", "-s", "full-upgrade"], capture_output=True, text=True, timeout=15)
        for ln in cp3.stdout.splitlines():
            if ln.startswith("Remv "):
                full_removals.append(ln.split()[1])
            elif "upgraded," in ln and "newly installed," in ln:
                full_sim_summary = ln.strip()
    except Exception:
        pass

    snap_available = bool(shutil.which("snap"))
    snap_installed = []
    snap_pending = []
    if snap_available:
        try:
            cp4 = subprocess.run(["snap", "list"], capture_output=True, text=True, timeout=12)
            for ln in cp4.stdout.splitlines()[1:]:
                cols = ln.split()
                if len(cols) >= 4:
                    snap_installed.append({
                        "name": cols[0],
                        "version": cols[1],
                        "rev": cols[2],
                        "tracking": cols[3],
                        "publisher": cols[4] if len(cols) > 4 else "",
                    })
        except Exception:
            pass
        try:
            cp5 = subprocess.run(["snap", "refresh", "--list"], capture_output=True, text=True, timeout=15)
            for ln in cp5.stdout.splitlines()[1:]:
                cols = ln.split()
                if len(cols) >= 3:
                    snap_pending.append({
                        "name": cols[0],
                        "version": cols[1],
                        "rev": cols[2],
                        "raw": ln,
                    })
        except Exception:
            pass

    reboot_required = os.path.exists("/var/run/reboot-required")
    return {
        "apt_upgradable": apt_upgradable,
        "dpkg_audit": dpkg_audit,
        "full_sim_summary": full_sim_summary,
        "full_removals": full_removals,
        "snap_available": snap_available,
        "snap_installed": snap_installed,
        "snap_pending": snap_pending,
        "reboot_required": reboot_required,
    }


class SystemUpdateWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, initial_tab: str = "overview"):
        super().__init__(application=app, title="J_OS System Update")
        self.add_css_class("jos-app")
        self.set_default_size(1080, 740)

        self._busy = False
        self._status: dict = {}
        self._pulse_id = 0
        self.connect("close-request", self._on_close_request)

        self._toast_overlay = Adw.ToastOverlay()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._toast_overlay.set_child(root)
        self.set_content(self._toast_overlay)

        header = Adw.HeaderBar()
        self._stack = Adw.ViewStack(vexpand=True)
        switcher = Adw.ViewSwitcher(stack=self._stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        self._spinner = Gtk.Spinner()
        header.pack_start(self._spinner)

        scan_btn = Gtk.Button(label="Scan Local State", tooltip_text="Re-scan APT, DPKG, and Snap status without modifying anything")
        scan_btn.connect("clicked", lambda _b: self._probe_status_async())
        header.pack_end(scan_btn)

        copy_log_btn = Gtk.Button(label="Copy Log")
        copy_log_btn.connect("clicked", self._on_copy_log)
        header.pack_end(copy_log_btn)
        root.append(header)

        self._stack.add_titled_with_icon(self._build_overview_tab(), "overview", "Overview & Updates", "software-update-available-symbolic")
        self._stack.add_titled_with_icon(self._build_apt_tab(), "apt", "APT Packages", "package-x-generic-symbolic")
        self._stack.add_titled_with_icon(self._build_snap_tab(), "snap", "Snap Packages", "application-x-executable-symbolic")
        root.append(self._stack)

        self._footer = Gtk.Label(label="Ready. Modifying actions require confirmation and pkexec authentication.", xalign=0)
        self._footer.add_css_class("caption")
        self._footer.set_margin_start(12)
        self._footer.set_margin_end(12)
        self._footer.set_margin_top(4)
        self._footer.set_margin_bottom(6)
        root.append(self._footer)

        if initial_tab in ("overview", "apt", "snap"):
            self._stack.set_visible_child_name(initial_tab)

        GLib.idle_add(lambda: (self._probe_status_async(), False)[1])
        if initial_tab == "check":
            GLib.timeout_add(400, lambda: (self._confirm_and_run("apt-update", "Refresh APT Package Indexes?", "Runs 'apt-get update' via pkexec to fetch the latest package metadata without modifying installed packages."), False)[1])

    def handle_tab(self, tab: str):
        if tab == "check":
            self._stack.set_visible_child_name("overview")
            self._confirm_and_run(
                "apt-update",
                "Refresh APT Package Indexes?",
                "Runs 'apt-get update' via pkexec to fetch the latest package metadata without modifying installed packages.",
            )
        elif tab in ("overview", "apt", "snap"):
            self._stack.set_visible_child_name(tab)

    def _on_close_request(self, *_):
        if self._busy:
            self.toast("Wait for the active package update to complete before closing.")
            return True
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = 0
        return False

    def toast(self, msg: str):
        self._toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=4))
        self._footer.set_text(msg)

    # ------------------------------------------------------------------
    # Tab 1: Overview, Actions & Live Output Stream
    # ------------------------------------------------------------------
    def _build_overview_tab(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                        margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)

        # Status summary cards
        cards = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, homogeneous=True)
        self._card_apt = self._make_stat_card("APT UPGRADES", "Scanning…")
        self._card_dpkg = self._make_stat_card("DPKG HEALTH", "Scanning…")
        self._card_snap = self._make_stat_card("SNAP REFRESHES", "Scanning…")
        self._card_reboot = self._make_stat_card("SYSTEM STATE", "Scanning…")
        for c in (self._card_apt, self._card_dpkg, self._card_snap, self._card_reboot):
            cards.append(c[0])
        outer.append(cards)

        # Action buttons grid
        act_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        act_panel.add_css_class("jos-panel")
        act_lbl = Gtk.Label(label="System Update Actions (all modifying steps require confirmation + pkexec)", xalign=0)
        act_lbl.add_css_class("jos-title")
        act_panel.append(act_lbl)

        self._action_buttons = []
        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, homogeneous=True)
        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, homogeneous=True)

        b_refresh = Gtk.Button(label="1. Refresh APT Indexes")
        b_refresh.connect("clicked", lambda _b: self._confirm_and_run(
            "apt-update",
            "Refresh APT Package Indexes?",
            "Runs 'apt-get update' via pkexec to refresh available package lists (no packages installed or removed).",
        ))
        b_upgrade = Gtk.Button(label="2. Upgrade APT Packages")
        b_upgrade.add_css_class("suggested-action")
        b_upgrade.connect("clicked", self._on_click_apt_upgrade)

        b_dep = Gtk.Button(label="3. Dependency Upgrade (Preview)")
        b_dep.connect("clicked", self._on_click_dep_upgrade)

        b_dpkg = Gtk.Button(label="4. Fix Pending DPKG Config")
        b_dpkg.connect("clicked", lambda _b: self._confirm_and_run(
            "dpkg-configure",
            "Complete Pending DPKG Configuration?",
            "Runs 'dpkg --configure -a' followed by 'apt-get -f install -y' via pkexec to complete interrupted package setups.",
        ))

        b_snap = Gtk.Button(label="5. Refresh Snap Packages")
        b_snap.connect("clicked", self._on_click_snap_refresh)

        b_all = Gtk.Button(label="Run Full Safe Update (APT + Snap)")
        b_all.add_css_class("suggested-action")
        b_all.connect("clicked", lambda _b: self._confirm_and_run(
            "safe-all",
            "Run Full Safe System Update?",
            "Runs a single authenticated pkexec session:\n"
            "• Completes pending DPKG configuration (if any)\n"
            "• Refreshes APT indexes (apt-get update)\n"
            "• Upgrades APT packages including safe new dependencies (no package removals)\n"
            "• Refreshes installed Snap packages",
        ))

        for b in (b_refresh, b_upgrade, b_dep):
            row1.append(b)
            self._action_buttons.append(b)
        for b in (b_dpkg, b_snap, b_all):
            row2.append(b)
            self._action_buttons.append(b)

        act_panel.append(row1)
        act_panel.append(row2)
        outer.append(act_panel)

        # Progress bar + live console output
        self._progress = Gtk.ProgressBar(show_text=True, text="Idle")
        outer.append(self._progress)

        log_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lh = Gtk.Label(label="Live Update Output & Diagnostics", xalign=0, hexpand=True)
        lh.add_css_class("heading")
        clear_btn = Gtk.Button(label="Clear Output")
        clear_btn.connect("clicked", lambda _b: self._log_buf.set_text(""))
        log_hdr.append(lh)
        log_hdr.append(clear_btn)
        outer.append(log_hdr)

        sc = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self._log_view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._log_buf = self._log_view.get_buffer()
        self._log_buf.set_text("Live APT, DPKG, and Snap command output will stream here.\n")
        sc.set_child(self._log_view)
        outer.append(sc)
        return outer

    def _make_stat_card(self, title: str, value: str):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("jos-panel")
        t = Gtk.Label(label=title, xalign=0)
        t.add_css_class("caption")
        t.add_css_class("jos-muted")
        v = Gtk.Label(label=value, xalign=0, wrap=True)
        v.add_css_class("heading")
        box.append(t)
        box.append(v)
        return box, v

    # ------------------------------------------------------------------
    # Tab 2: APT Upgradable Packages List
    # ------------------------------------------------------------------
    def _build_apt_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self._apt_summary = Gtk.Label(label="Scanning upgradable APT packages…", xalign=0, wrap=True)
        self._apt_summary.add_css_class("jos-muted")
        box.append(self._apt_summary)

        sc = Gtk.ScrolledWindow(vexpand=True)
        self._apt_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._apt_list.add_css_class("boxed-list")
        sc.set_child(self._apt_list)
        box.append(sc)
        return box

    # ------------------------------------------------------------------
    # Tab 3: Snap Packages List
    # ------------------------------------------------------------------
    def _build_snap_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        self._snap_summary = Gtk.Label(label="Scanning Snap packages…", xalign=0, wrap=True)
        self._snap_summary.add_css_class("jos-muted")
        box.append(self._snap_summary)

        sc = Gtk.ScrolledWindow(vexpand=True)
        self._snap_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._snap_list.add_css_class("boxed-list")
        sc.set_child(self._snap_list)
        box.append(sc)
        return box

    # ------------------------------------------------------------------
    # Status Probing & Action Execution
    # ------------------------------------------------------------------
    def _probe_status_async(self):
        self._spinner.start()
        self._footer.set_text("Scanning APT, DPKG, and Snap status…")

        def worker():
            st = probe_system_update_status()
            GLib.idle_add(self._on_status_ready, st)

        threading.Thread(target=worker, daemon=True).start()

    def _on_status_ready(self, st: dict):
        if not self._busy:
            self._spinner.stop()
        self._status = st

        apt_cnt = len(st["apt_upgradable"])
        self._card_apt[1].set_text(f"{apt_cnt} upgradable" if apt_cnt else "Up to date (0)")

        if st["dpkg_audit"]:
            self._card_dpkg[1].set_text("Pending config!")
            self._card_dpkg[1].add_css_class("jos-sev-warn")
        else:
            self._card_dpkg[1].set_text("Clean (OK)")
            self._card_dpkg[1].remove_css_class("jos-sev-warn")

        if not st["snap_available"]:
            self._card_snap[1].set_text("Snap not installed")
        else:
            sp = len(st["snap_pending"])
            self._card_snap[1].set_text(f"{sp} pending / {len(st['snap_installed'])} total")

        self._card_reboot[1].set_text("Reboot recommended" if st["reboot_required"] else "No reboot pending")

        # Populate APT list
        while (c := self._apt_list.get_first_child()) is not None:
            self._apt_list.remove(c)
        sim_note = f"  •  Full-upgrade simulation: {st['full_sim_summary']}" if st["full_sim_summary"] else ""
        self._apt_summary.set_text(f"{apt_cnt} APT package(s) currently upgradable.{sim_note}")
        if not st["apt_upgradable"]:
            self._apt_list.append(Adw.ActionRow(title="All APT packages are up to date", subtitle="Click 'Refresh APT Indexes' on Overview to check remote repositories"))
        else:
            for pkg in st["apt_upgradable"]:
                sub = f"{pkg['old_ver']}  →  {pkg['new_ver']}" if pkg["old_ver"] else pkg["new_ver"]
                self._apt_list.append(Adw.ActionRow(title=escape_markup(pkg["name"]), subtitle=escape_markup(sub)))

        # Populate Snap list
        while (c := self._snap_list.get_first_child()) is not None:
            self._snap_list.remove(c)
        if not st["snap_available"]:
            self._snap_summary.set_text("Snapd is not installed on this system.")
            self._snap_list.append(Adw.ActionRow(title="Snap unavailable", subtitle="No snap binary found"))
        else:
            pend_names = {s["name"]: s for s in st["snap_pending"]}
            self._snap_summary.set_text(f"{len(st['snap_installed'])} installed Snap(s), {len(st['snap_pending'])} pending refresh(es).")
            for sn in st["snap_installed"]:
                pend = pend_names.get(sn["name"])
                extra = f"  •  UPDATE AVAILABLE → {pend['version']}" if pend else ""
                sub = f"Version {sn['version']} (rev {sn['rev']}) • channel {sn['tracking']}{extra}"
                self._snap_list.append(Adw.ActionRow(title=escape_markup(sn["name"]), subtitle=escape_markup(sub)))

        if not self._busy:
            self._footer.set_text(f"Scan complete at {datetime.datetime.now().strftime('%H:%M:%S')}.")
        return False

    def _on_click_apt_upgrade(self, *_):
        cnt = len(self._status.get("apt_upgradable", []))
        self._confirm_and_run(
            "apt-upgrade",
            "Upgrade Installed APT Packages?",
            f"Runs 'apt-get upgrade -y' via pkexec ({cnt} package(s) currently listed as upgradable). No packages will be removed.",
        )

    def _on_click_dep_upgrade(self, *_):
        sim = self._status.get("full_sim_summary") or "(run Refresh APT Indexes first to inspect latest dependencies)"
        rems = self._status.get("full_removals") or []
        dlg = Adw.AlertDialog(
            heading="Dependency Upgrade Options",
            body=(
                f"Simulated full-upgrade summary:\n{sim}\n\n"
                + (f"⚠ Packages that full-upgrade would REMOVE: {', '.join(rems)}\n\n" if rems else "No package removals detected in simulation.\n\n")
                + "Choose 'Safe With New Deps' (upgrade --with-new-pkgs, zero removals) or 'Full Upgrade' (full-upgrade)."
            ),
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("safe", "Safe With New Deps")
        dlg.add_response("full", "Full Upgrade")
        dlg.set_response_appearance("safe", Adw.ResponseAppearance.SUGGESTED)
        if rems:
            dlg.set_response_appearance("full", Adw.ResponseAppearance.DESTRUCTIVE)

        def _resp(_d, r):
            if r == "safe":
                self._start_update_action("apt-dep-upgrade")
            elif r == "full":
                self._start_update_action("apt-full-upgrade")

        dlg.connect("response", _resp)
        dlg.present(self)

    def _on_click_snap_refresh(self, *_):
        if not self._status.get("snap_available", True):
            self.toast("Snap is not installed on this system.")
            return
        pend = len(self._status.get("snap_pending", []))
        self._confirm_and_run(
            "snap-refresh",
            "Refresh Installed Snap Packages?",
            f"Runs 'snap refresh' via pkexec ({pend} pending refresh(es) detected).",
        )

    def _confirm_and_run(self, action: str, heading: str, body: str):
        if self._busy:
            self.toast("An update operation is already running.")
            return
        dlg = Adw.AlertDialog(heading=heading, body=body)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("run", "Authenticate & Run")
        dlg.set_response_appearance("run", Adw.ResponseAppearance.SUGGESTED)
        dlg.connect("response", lambda _d, r: self._start_update_action(action) if r == "run" else None)
        dlg.present(self)

    def _append_log(self, text: str):
        end_it = self._log_buf.get_end_iter()
        self._log_buf.insert(end_it, text)
        mark = self._log_buf.get_mark("jos-log-end")
        if mark is None:
            mark = self._log_buf.create_mark("jos-log-end", self._log_buf.get_end_iter(), False)
        else:
            self._log_buf.move_mark(mark, self._log_buf.get_end_iter())
        self._log_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)
        return False

    def _start_update_action(self, action: str):
        if self._busy:
            return
        self._busy = True
        self._spinner.start()
        for b in self._action_buttons:
            b.set_sensitive(False)
        self._progress.set_text(f"Running {action}…")
        self._pulse_id = GLib.timeout_add(120, self._pulse_progress)
        self._append_log(f"\n[{datetime.datetime.now().strftime('%H:%M:%S')}] Starting '{action}' via pkexec…\n")
        self._footer.set_text(f"Running {action}…")

        ctl = _update_ctl_path()

        def worker():
            try:
                proc = subprocess.Popen(
                    ["pkexec", ctl, action],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                )
                assert proc.stdout is not None
                for line in proc.stdout:
                    GLib.idle_add(self._append_log, line)
                rc = proc.wait()
            except Exception as exc:
                GLib.idle_add(self._append_log, f"ERROR: {exc}\n")
                rc = 1
            GLib.idle_add(self._on_action_finished, action, rc)

        threading.Thread(target=worker, daemon=True).start()

    def _pulse_progress(self):
        if not self._busy:
            return False
        self._progress.pulse()
        return True

    def _on_action_finished(self, action: str, rc: int):
        self._busy = False
        self._spinner.stop()
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = 0
        for b in self._action_buttons:
            b.set_sensitive(True)

        if rc == 0:
            self._progress.set_fraction(1.0)
            self._progress.set_text(f"Completed: {action}")
            self.toast(f"'{action}' completed successfully.")
        elif rc in (126, 127):
            self._progress.set_fraction(0.0)
            self._progress.set_text("Authentication cancelled")
            self.toast("Authentication was cancelled.")
        else:
            self._progress.set_fraction(0.0)
            self._progress.set_text(f"Failed (exit {rc})")
            self.toast(f"'{action}' finished with errors (exit {rc}) — inspect output log.")

        self._probe_status_async()
        return False

    def _on_copy_log(self, *_):
        s = self._log_buf.get_start_iter()
        e = self._log_buf.get_end_iter()
        txt = self._log_buf.get_text(s, e, False)
        Gdk.Display.get_default().get_clipboard().set(txt)
        self.toast("Copied update log to clipboard.")


class SystemUpdateApp(Adw.Application):
    def __init__(self, initial_tab: str = "overview"):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self._initial_tab = initial_tab
        self._win = None
        self._theme_provider = None

    def do_command_line(self, command_line):
        args = command_line.get_arguments()[1:]
        tab = None
        for i, a in enumerate(args):
            if a == "--tab" and i + 1 < len(args):
                tab = args[i + 1].strip().lower()
            elif a.startswith("--tab="):
                tab = a.split("=", 1)[1].strip().lower()
        if tab in ("overview", "apt", "snap", "check"):
            self._initial_tab = tab
        was_open = self._win is not None
        self.activate()
        if was_open and self._win is not None and tab:
            self._win.handle_tab(tab)
        return 0

    def do_activate(self):
        if not self._theme_provider:
            self._settings = load_jos_settings()
            self._theme_provider = install_live_theme(self._settings)
        if self._win is None:
            self._win = SystemUpdateWindow(self, initial_tab=self._initial_tab)
        self._win.present()


def main():
    tab = "overview"
    for i, a in enumerate(sys.argv[1:], 1):
        if a == "--tab" and i + 1 < len(sys.argv):
            tab = sys.argv[i + 1].strip().lower()
        elif a.startswith("--tab="):
            tab = a.split("=", 1)[1].strip().lower()
    return SystemUpdateApp(initial_tab=tab).run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
