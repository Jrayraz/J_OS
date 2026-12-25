#!/usr/bin/env python3
"""J_OS Systemd Manager (prot05)

Interactive graphical System (root) & User systemd service manager:
- Inspect system and user services (load, active/sub, enabled/disabled state, description)
- Start, stop, restart, reload, enable, and disable services
- Uses direct `systemctl --user` for user services and on-demand `pkexec /usr/bin/j-os-systemd-ctl`
  for system/root services
- Protects critical system services with explicit confirmation prompts
- Live `systemctl status` and recent `journalctl` unit logs
"""

import os
import re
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

APP_ID = "org.jos.SystemdManager"
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:\\-]+$")

CRITICAL_UNITS = {
    "dbus.service",
    "dbus-broker.service",
    "gdm.service",
    "gdm3.service",
    "networkmanager.service",
    "polkit.service",
    "systemd-journald.service",
    "systemd-logind.service",
    "systemd-udevd.service",
    "systemd-resolved.service",
    "org.gnome.shell@wayland.service",
    "org.gnome.shell@x11.service",
    "org.gnome.shell@ubuntu.service",
    "pipewire.service",
    "wireplumber.service",
}


def is_critical_unit(unit: str) -> bool:
    return (unit or "").strip().lower() in CRITICAL_UNITS


def list_services(user_scope: bool = False) -> list[dict]:
    """Return merged list of systemd services with runtime state and unit-file boot state."""
    base_cmd = ["systemctl"] + (["--user"] if user_scope else [])
    units: dict[str, dict] = {}

    # 1. Runtime units
    try:
        cp = subprocess.run(
            base_cmd + ["list-units", "--type=service", "--all", "--no-pager", "--no-legend", "--plain"],
            capture_output=True, text=True, timeout=10,
        )
        for ln in cp.stdout.splitlines():
            parts = ln.strip().split(None, 4)
            if len(parts) >= 4:
                name = parts[0]
                units[name] = {
                    "unit": name,
                    "load": parts[1],
                    "active": parts[2],
                    "sub": parts[3],
                    "description": parts[4] if len(parts) > 4 else "",
                    "unit_file_state": "unknown",
                    "scope": "user" if user_scope else "system",
                }
    except Exception:
        pass

    # 2. Installed unit files (catches disabled/stopped services not yet loaded)
    try:
        cp2 = subprocess.run(
            base_cmd + ["list-unit-files", "--type=service", "--no-pager", "--no-legend", "--plain"],
            capture_output=True, text=True, timeout=10,
        )
        for ln in cp2.stdout.splitlines():
            parts = ln.strip().split()
            if len(parts) >= 2:
                name, state = parts[0], parts[1]
                if name in units:
                    units[name]["unit_file_state"] = state
                elif "@" not in name:
                    units[name] = {
                        "unit": name,
                        "load": "unloaded",
                        "active": "inactive",
                        "sub": "dead",
                        "description": "(not loaded)",
                        "unit_file_state": state,
                        "scope": "user" if user_scope else "system",
                    }
    except Exception:
        pass

    rows = list(units.values())
    rows.sort(
        key=lambda r: (
            0 if r["active"] == "failed" else (1 if r["active"] == "active" else 2),
            r["unit"].lower(),
        )
    )
    return rows


def fetch_service_details(unit: str, user_scope: bool) -> tuple[str, str]:
    """Return (systemctl_status_text, journal_logs_text)."""
    base = ["systemctl"] + (["--user"] if user_scope else [])
    try:
        cp = subprocess.run(base + ["status", "--no-pager", "--full", unit], capture_output=True, text=True, timeout=8)
        status_txt = ((cp.stdout or "") + (("\n" + cp.stderr) if cp.stderr else "")).strip() or "(no status output)"
    except Exception as exc:
        status_txt = f"Failed to inspect status: {exc}"

    jcmd = ["journalctl"] + (["--user"] if user_scope else []) + ["-u", unit, "-n", "60", "--no-pager"]
    try:
        cp2 = subprocess.run(jcmd, capture_output=True, text=True, timeout=8)
        logs_txt = ((cp2.stdout or "") + (("\n" + cp2.stderr) if cp2.stderr else "")).strip() or "(no recent logs for this unit)"
    except Exception as exc:
        logs_txt = f"Failed to read unit logs: {exc}"

    return status_txt, logs_txt


def execute_service_action(action: str, unit: str, user_scope: bool) -> tuple[bool, str]:
    """Run start/stop/restart/reload/enable/disable/daemon-reload safely."""
    if action != "daemon-reload" and (not unit or not UNIT_RE.match(unit)):
        return False, f"Invalid systemd unit name: {unit}"

    if user_scope:
        cmd = ["systemctl", "--user", action] + ([] if action == "daemon-reload" else [unit])
    else:
        ctl = "/usr/bin/j-os-systemd-ctl"
        if not os.path.isfile(ctl):
            local_ctl = os.path.abspath(os.path.join(EXT_DIR, "..", "..", "..", "..", "bin", "j-os-systemd-ctl"))
            if os.path.isfile(local_ctl):
                ctl = local_ctl
        cmd = ["pkexec", ctl, action] + ([] if action == "daemon-reload" else [unit])

    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        out = ((cp.stdout or "") + ("\n" + cp.stderr if cp.stderr else "")).strip()
        if cp.returncode == 0:
            return True, out or f"Completed '{action}' on {unit or 'systemd'}."
        if cp.returncode in (126, 127) and not user_scope:
            return False, "Authentication was cancelled or pkexec is unavailable."
        return False, out or f"Command exited with status {cp.returncode}."
    except subprocess.TimeoutExpired:
        return False, f"Timed out running '{action}' on {unit}."
    except Exception as exc:
        return False, str(exc)


class SystemdManagerWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, initial_mode: str = "system"):
        super().__init__(application=app, title="J_OS Systemd Manager")
        self.add_css_class("jos-app")
        self.set_default_size(1160, 740)

        self._user_scope = (initial_mode == "user")
        self._state_filter = "failed" if initial_mode == "failed" else "all"
        self._services: list[dict] = []
        self._selected: dict | None = None
        self._load_token = 0

        self._toast_overlay = Adw.ToastOverlay()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._toast_overlay.set_child(root)
        self.set_content(self._toast_overlay)

        # HeaderBar
        header = Adw.HeaderBar()
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        t = Gtk.Label(label="J_OS Systemd Manager")
        t.add_css_class("heading")
        s = Gtk.Label(label="Manage System (root via pkexec) and User systemd services")
        s.add_css_class("caption")
        s.add_css_class("dim-label")
        title_box.append(t)
        title_box.append(s)
        header.set_title_widget(title_box)

        self._spinner = Gtk.Spinner()
        header.pack_start(self._spinner)

        # Scope toggle buttons (System root vs User)
        scope_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        scope_box.add_css_class("linked")
        self._btn_sys = Gtk.ToggleButton(label="System (root)", active=not self._user_scope)
        self._btn_usr = Gtk.ToggleButton(label="User (--user)", group=self._btn_sys, active=self._user_scope)
        self._btn_sys.connect("toggled", self._on_scope_toggled)
        scope_box.append(self._btn_sys)
        scope_box.append(self._btn_usr)
        header.pack_start(scope_box)

        reload_daemon_btn = Gtk.Button(label="Daemon Reload", tooltip_text="Run systemctl daemon-reload")
        reload_daemon_btn.connect("clicked", lambda _b: self._run_action("daemon-reload", ""))
        header.pack_end(reload_daemon_btn)

        refresh_btn = Gtk.Button(label="Refresh")
        refresh_btn.connect("clicked", lambda _b: self._refresh_list())
        header.pack_end(refresh_btn)
        root.append(header)

        # Filter bar
        fbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        fbar.set_margin_start(12)
        fbar.set_margin_end(12)
        fbar.set_margin_top(8)
        fbar.set_margin_bottom(6)

        self._search = Gtk.SearchEntry(placeholder_text="Filter services by name, state, or description…", hexpand=True)
        self._search.connect("search-changed", lambda _e: self._render_list())
        fbar.append(self._search)

        self._filter_opts = [
            ("all", "All Services"),
            ("active", "Active"),
            ("failed", "Failed"),
            ("inactive", "Inactive"),
            ("enabled", "Enabled"),
            ("disabled", "Disabled"),
        ]
        self._filter_dd = Gtk.DropDown.new_from_strings([o[1] for o in self._filter_opts])
        init_idx = next((i for i, o in enumerate(self._filter_opts) if o[0] == self._state_filter), 0)
        self._filter_dd.set_selected(init_idx)
        self._filter_dd.connect("notify::selected", self._on_filter_changed)
        fbar.append(self._filter_dd)

        self._summary_lbl = Gtk.Label(label="Loading…")
        self._summary_lbl.add_css_class("caption")
        self._summary_lbl.add_css_class("dim-label")
        fbar.append(self._summary_lbl)
        root.append(fbar)

        # Main split pane: left service list, right actions + status/logs
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True, hexpand=True)
        paned.set_margin_start(12)
        paned.set_margin_end(12)
        paned.set_margin_bottom(8)
        paned.set_position(520)

        left_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self._listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self._listbox.connect("row-selected", self._on_row_selected)
        left_scroll.set_child(self._listbox)
        paned.set_start_child(left_scroll)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        right.set_margin_start(10)

        self._sel_title = Gtk.Label(label="Select a systemd service", xalign=0)
        self._sel_title.add_css_class("jos-title")
        self._sel_meta = Gtk.Label(label="", xalign=0, wrap=True)
        self._sel_meta.add_css_class("jos-muted")
        right.append(self._sel_title)
        right.append(self._sel_meta)

        # Service control button row
        act_bar = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6, row_spacing=6, column_spacing=6)
        self._action_btns = {}
        for act_id, label, css in [
            ("start", "Start", "suggested-action"),
            ("stop", "Stop", "destructive-action"),
            ("restart", "Restart", None),
            ("reload", "Reload", None),
            ("enable", "Enable at Boot", None),
            ("disable", "Disable at Boot", "destructive-action"),
        ]:
            b = Gtk.Button(label=label)
            if css:
                b.add_css_class(css)
            b.set_sensitive(False)
            b.connect("clicked", lambda _btn, a=act_id: self._request_selected_action(a))
            act_bar.append(b)
            self._action_btns[act_id] = b
        right.append(act_bar)

        # Details view switcher: Status vs Recent Logs
        d_stack = Adw.ViewStack(vexpand=True)
        d_switch = Adw.ViewSwitcher(stack=d_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        right.append(d_switch)

        st_scroll = Gtk.ScrolledWindow(vexpand=True)
        self._status_view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._status_buf = self._status_view.get_buffer()
        self._status_buf.set_text("Select any service on the left to inspect its live systemd status and recent journal logs.")
        st_scroll.set_child(self._status_view)
        d_stack.add_titled(st_scroll, "status", "Service Status")

        lg_scroll = Gtk.ScrolledWindow(vexpand=True)
        self._logs_view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self._logs_buf = self._logs_view.get_buffer()
        lg_scroll.set_child(self._logs_view)
        d_stack.add_titled(lg_scroll, "logs", "Recent Unit Logs")

        right.append(d_stack)
        paned.set_end_child(right)
        root.append(paned)

        # Status bar
        self._footer = Gtk.Label(label="Ready.", xalign=0)
        self._footer.add_css_class("caption")
        self._footer.set_margin_start(12)
        self._footer.set_margin_end(12)
        self._footer.set_margin_bottom(6)
        root.append(self._footer)

        GLib.idle_add(lambda: (self._refresh_list(), False)[1])

    def set_mode(self, mode: str):
        if mode == "user":
            self._btn_usr.set_active(True)
        elif mode == "system":
            self._btn_sys.set_active(True)
        elif mode == "failed":
            idx = next((i for i, o in enumerate(self._filter_opts) if o[0] == "failed"), 0)
            self._filter_dd.set_selected(idx)

    def toast(self, msg: str):
        self._toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=3))
        self._footer.set_text(msg)

    def _on_scope_toggled(self, _btn):
        self._user_scope = self._btn_usr.get_active()
        self._selected = None
        for b in self._action_btns.values():
            b.set_sensitive(False)
        self._refresh_list()

    def _on_filter_changed(self, dd, _pspec):
        idx = dd.get_selected()
        if 0 <= idx < len(self._filter_opts):
            self._state_filter = self._filter_opts[idx][0]
            self._render_list()

    def _refresh_list(self, reselect_unit: str = ""):
        self._load_token += 1
        tok = self._load_token
        user_scope = self._user_scope
        self._spinner.start()
        self._footer.set_text(f"Loading {'user' if user_scope else 'system'} systemd services…")

        def worker():
            rows = list_services(user_scope=user_scope)
            GLib.idle_add(self._on_list_loaded, tok, rows, reselect_unit)

        threading.Thread(target=worker, daemon=True).start()

    def _on_list_loaded(self, tok: int, rows: list[dict], reselect_unit: str):
        if tok != self._load_token:
            return False
        self._spinner.stop()
        self._services = rows
        self._render_list(reselect_unit=reselect_unit)
        return False

    def _render_list(self, reselect_unit: str = ""):
        while (row := self._listbox.get_row_at_index(0)) is not None:
            self._listbox.remove(row)

        q = self._search.get_text().strip().lower()
        flt = self._state_filter
        shown = 0
        failed_cnt = sum(1 for s in self._services if s["active"] == "failed")
        active_cnt = sum(1 for s in self._services if s["active"] == "active")
        target_row = None

        for svc in self._services:
            if flt == "active" and svc["active"] != "active":
                continue
            if flt == "failed" and svc["active"] != "failed":
                continue
            if flt == "inactive" and svc["active"] in ("active", "failed"):
                continue
            if flt == "enabled" and svc["unit_file_state"] != "enabled":
                continue
            if flt == "disabled" and svc["unit_file_state"] != "disabled":
                continue
            if q and q not in f"{svc['unit']} {svc['active']} {svc['sub']} {svc['unit_file_state']} {svc['description']}".lower():
                continue

            shown += 1
            row = Gtk.ListBoxRow()
            row._jos_svc = svc
            hb = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            hb.set_margin_start(6)
            hb.set_margin_end(6)
            hb.set_margin_top(4)
            hb.set_margin_bottom(4)

            st = Gtk.Label(label=f"{svc['active']}/{svc['sub']}", xalign=0)
            st.set_size_request(112, -1)
            if svc["active"] == "failed":
                st.add_css_class("jos-sev-err")
            elif svc["active"] == "active":
                st.add_css_class("jos-sev-ok")
            else:
                st.add_css_class("jos-muted")
            hb.append(st)

            vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, hexpand=True)
            nm = Gtk.Label(label=svc["unit"], xalign=0)
            nm.set_ellipsize(3)
            ds = Gtk.Label(label=svc["description"], xalign=0)
            ds.add_css_class("caption")
            ds.add_css_class("dim-label")
            ds.set_ellipsize(3)
            vb.append(nm)
            vb.append(ds)
            hb.append(vb)

            boot_lbl = Gtk.Label(label=svc["unit_file_state"], xalign=1)
            boot_lbl.add_css_class("caption")
            boot_lbl.add_css_class("jos-badge")
            hb.append(boot_lbl)

            row.set_child(hb)
            gest = Gtk.GestureClick.new()
            gest.set_button(3)
            gest.connect("pressed", self._on_row_right_click, row, svc)
            row.add_controller(gest)
            self._listbox.append(row)

            if reselect_unit and svc["unit"] == reselect_unit:
                target_row = row

        scope_txt = "User" if self._user_scope else "System"
        self._summary_lbl.set_text(f"{shown} shown · {active_cnt} active · {failed_cnt} failed ({scope_txt})")
        self._footer.set_text(f"Loaded {len(self._services)} {scope_txt.lower()} services.")
        if target_row is not None:
            self._listbox.select_row(target_row)

    def _on_row_right_click(self, _gesture, _n_press, x, y, row, svc):
        self._listbox.select_row(row)
        self._selected = svc
        pop = Gtk.Popover()
        pop.set_parent(row)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_start=6, margin_end=6, margin_top=6, margin_bottom=6)
        for act_id, lbl in [
            ("start", "Start Service"),
            ("stop", "Stop Service"),
            ("restart", "Restart Service"),
            ("reload", "Reload Service"),
            ("enable", "Enable at Boot"),
            ("disable", "Disable at Boot"),
        ]:
            b = Gtk.Button(label=lbl)
            b.add_css_class("flat")
            b.set_halign(Gtk.Align.FILL)
            b.connect("clicked", lambda _b, a=act_id, p=pop: (p.popdown(), self._request_selected_action(a)))
            box.append(b)
        pop.set_child(box)
        pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
        pop.popup()

    def _on_row_selected(self, _lb, row):
        if row is None:
            return
        svc = getattr(row, "_jos_svc", None)
        if not svc:
            return
        self._selected = svc
        self._sel_title.set_text(svc["unit"])
        self._sel_meta.set_text(
            f"Scope: {'User (--user)' if svc['scope'] == 'user' else 'System (root)'}  •  "
            f"State: {svc['active']}/{svc['sub']}  •  Boot: {svc['unit_file_state']}"
            + ("  •  ⚠ Critical system service" if is_critical_unit(svc["unit"]) else "")
        )
        for b in self._action_btns.values():
            b.set_sensitive(True)
        self._load_selected_details(svc)

    def _load_selected_details(self, svc: dict):
        self._spinner.start()
        unit = svc["unit"]
        user_scope = (svc["scope"] == "user")

        def worker():
            st_txt, lg_txt = fetch_service_details(unit, user_scope)
            GLib.idle_add(self._on_details_ready, unit, st_txt, lg_txt)

        threading.Thread(target=worker, daemon=True).start()

    def _on_details_ready(self, unit: str, st_txt: str, lg_txt: str):
        self._spinner.stop()
        if self._selected and self._selected["unit"] == unit:
            self._status_buf.set_text(st_txt)
            self._logs_buf.set_text(lg_txt)
        return False

    def _request_selected_action(self, action: str):
        if not self._selected:
            return
        unit = self._selected["unit"]
        critical = is_critical_unit(unit)
        destructive = action in ("stop", "disable") or (critical and action in ("restart", "stop", "disable"))
        if destructive:
            warn = (
                f"WARNING: '{unit}' is a critical system/desktop service. "
                f"Running '{action}' may interrupt your active desktop session or networking."
                if critical else
                f"Confirm running 'systemctl {action} {unit}'?"
            )
            dlg = Adw.AlertDialog(heading=f"{action.capitalize()} {unit}?", body=warn)
            dlg.add_response("cancel", "Cancel")
            dlg.add_response("confirm", f"{action.capitalize()} Service")
            dlg.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.connect("response", lambda _d, r: self._run_action(action, unit) if r == "confirm" else None)
            dlg.present(self)
        else:
            self._run_action(action, unit)

    def _run_action(self, action: str, unit: str):
        user_scope = self._user_scope
        self._spinner.start()
        self._footer.set_text(f"Running {action} {unit} ({'user' if user_scope else 'root via pkexec'})…")

        def worker():
            ok, msg = execute_service_action(action, unit, user_scope)
            GLib.idle_add(self._on_action_done, ok, msg, unit)

        threading.Thread(target=worker, daemon=True).start()

    def _on_action_done(self, ok: bool, msg: str, unit: str):
        self._spinner.stop()
        if ok:
            self.toast(msg.splitlines()[0] if msg else "Action succeeded.")
            self._refresh_list(reselect_unit=unit)
        else:
            self.toast(f"Action failed: {msg.splitlines()[0] if msg else 'unknown error'}")
        return False


class SystemdManagerApp(Adw.Application):
    def __init__(self, initial_tab: str = "system"):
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
        if tab in ("system", "user", "failed"):
            self._initial_tab = tab
        was_open = self._win is not None
        self.activate()
        if was_open and self._win is not None and tab in ("system", "user", "failed"):
            self._win.set_mode(tab)
        return 0

    def do_activate(self):
        if not self._theme_provider:
            self._settings = load_jos_settings()
            self._theme_provider = install_live_theme(self._settings)
        if self._win is None:
            self._win = SystemdManagerWindow(self, initial_mode=self._initial_tab)
        self._win.present()


def main():
    tab = "system"
    for i, a in enumerate(sys.argv[1:], 1):
        if a == "--tab" and i + 1 < len(sys.argv):
            tab = sys.argv[i + 1].strip().lower()
        elif a.startswith("--tab="):
            tab = a.split("=", 1)[1].strip().lower()
    return SystemdManagerApp(initial_tab=tab).run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
