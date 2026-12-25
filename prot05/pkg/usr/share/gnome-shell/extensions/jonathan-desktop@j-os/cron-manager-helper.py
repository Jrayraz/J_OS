#!/usr/bin/env python3
"""J_OS Cron Manager (prot05)

Interactive graphical Cron scheduler:
- View, create, edit, enable/disable, and delete (with confirmation) user cron jobs
- Preserves ALL existing crontab comments, blank lines, and environment variables verbatim
- Automatically backs up existing crontab to ~/.local/share/j-os/crontab-backups/ before writing
- Inspects system cron (/etc/crontab, /etc/cron.d/*, /etc/cron.{hourly,daily,weekly,monthly})
  and supports authenticated root crontab editing via pkexec
"""

import datetime
import glob
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
if EXT_DIR not in sys.path:
    sys.path.insert(0, EXT_DIR)

from jos_theme import escape_markup, install_live_theme, load_jos_settings

APP_ID = "org.jos.CronManager"
BACKUP_DIR = Path.home() / ".local" / "share" / "j-os" / "crontab-backups"
DISABLED_PREFIX = "# [J_OS_DISABLED] "
SPECIAL_SCHEDULES = {"@reboot", "@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly"}

ENV_LINE_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*=")
CRON_FIELD_RE = re.compile(r"^[0-9A-Za-z*,/-]+$")


def validate_cron_schedule(schedule: str) -> tuple[bool, str]:
    s = (schedule or "").strip()
    if not s:
        return False, "Schedule cannot be empty."
    if s.startswith("@"):
        if s.lower() in SPECIAL_SCHEDULES:
            return True, describe_schedule(s)
        return False, f"Unknown @schedule '{s}'. Valid: {', '.join(sorted(SPECIAL_SCHEDULES))}"
    parts = s.split()
    if len(parts) != 5:
        return False, "Standard cron schedule must have exactly 5 fields: Min Hour DayOfMonth Month DayOfWeek."
    for idx, field in enumerate(parts):
        if not CRON_FIELD_RE.match(field):
            return False, f"Invalid characters in field #{idx + 1} ('{field}')."
    return True, describe_schedule(s)


def describe_schedule(schedule: str) -> str:
    s = (schedule or "").strip()
    low = s.lower()
    specials = {
        "@reboot": "Run once at system startup",
        "@hourly": "Every hour (at minute 0)",
        "@daily": "Every day at 00:00",
        "@midnight": "Every day at 00:00",
        "@weekly": "Every Sunday at 00:00",
        "@monthly": "1st of every month at 00:00",
        "@yearly": "Every January 1st at 00:00",
        "@annually": "Every January 1st at 00:00",
    }
    if low in specials:
        return specials[low]
    parts = s.split()
    if len(parts) != 5:
        return s
    mi, hr, dom, mon, dow = parts
    if mi == "*" and hr == "*" and dom == "*" and mon == "*" and dow == "*":
        return "Every minute"
    if mi.startswith("*/") and hr == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"Every {mi[2:]} minutes"
    if mi.isdigit() and hr.startswith("*/") and dom == "*" and mon == "*" and dow == "*":
        return f"Every {hr[2:]} hours at minute {int(mi):02d}"
    if mi.isdigit() and hr.isdigit() and dom == "*" and mon == "*" and dow == "*":
        return f"Daily at {int(hr):02d}:{int(mi):02d}"
    if mi.isdigit() and hr.isdigit() and dom == "*" and mon == "*" and dow != "*":
        return f"At {int(hr):02d}:{int(mi):02d} on weekday(s) {dow}"
    return f"Min={mi} Hour={hr} Day={dom} Mon={mon} Dow={dow}"


def _parse_job_body(body: str):
    """Parse an active cron job line (without disabled prefix) into (schedule, command) or None."""
    s = body.strip()
    if not s or s.startswith("#") or ENV_LINE_RE.match(s):
        return None
    if s.startswith("@"):
        parts = s.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in SPECIAL_SCHEDULES:
            return parts[0], parts[1].strip()
        return None
    parts = s.split(None, 5)
    if len(parts) == 6 and all(CRON_FIELD_RE.match(p) for p in parts[:5]):
        return " ".join(parts[:5]), parts[5].strip()
    return None


def parse_crontab_text(text: str) -> tuple[list[str], list[dict]]:
    """Parse crontab into (raw_lines, job_records) while keeping exact line indices.

    Every non-job line (comments, blank lines, env vars) remains untouched in raw_lines.
    """
    lines = text.splitlines()
    jobs = []
    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        enabled = True
        body = raw
        if stripped.startswith(DISABLED_PREFIX.strip()):
            enabled = False
            pos = raw.find(DISABLED_PREFIX.strip())
            body = raw[pos + len(DISABLED_PREFIX.strip()):].strip()
        parsed = _parse_job_body(body)
        if parsed is None:
            continue
        sched, cmd = parsed
        # Optional label comment right above the job if prefixed with '# J_OS_JOB:'
        label = ""
        label_line_idx = None
        if idx > 0 and lines[idx - 1].strip().startswith("# J_OS_JOB:"):
            label = lines[idx - 1].strip()[len("# J_OS_JOB:"):].strip()
            label_line_idx = idx - 1
        jobs.append({
            "line_idx": idx,
            "label_line_idx": label_line_idx,
            "label": label,
            "schedule": sched,
            "command": cmd,
            "enabled": enabled,
        })
    return lines, jobs


def serialize_crontab_lines(lines: list[str]) -> str:
    if not lines:
        return ""
    return "\n".join(lines).rstrip("\n") + "\n"


def read_user_crontab() -> tuple[bool, str]:
    try:
        cp = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=8)
        if cp.returncode == 0:
            return True, cp.stdout
        if "no crontab for" in (cp.stderr or "").lower():
            return True, ""
        return False, (cp.stderr or f"crontab -l exited {cp.returncode}").strip()
    except Exception as exc:
        return False, str(exc)


def backup_crontab(tag: str, raw_text: str):
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        (BACKUP_DIR / f"{tag}-{ts}.crontab").write_text(raw_text, encoding="utf-8")
    except Exception:
        pass


def write_user_crontab(new_text: str, prev_text: str = "") -> tuple[bool, str]:
    if prev_text:
        backup_crontab("user", prev_text)
    try:
        cp = subprocess.run(["crontab", "-"], input=new_text, capture_output=True, text=True, timeout=8)
        if cp.returncode == 0:
            return True, "User crontab saved."
        return False, (cp.stderr or f"crontab install failed (rc={cp.returncode})").strip()
    except Exception as exc:
        return False, str(exc)


def _cron_ctl_path() -> str:
    ctl = "/usr/bin/j-os-cron-ctl"
    if not os.path.isfile(ctl):
        local = os.path.abspath(os.path.join(EXT_DIR, "..", "..", "..", "..", "bin", "j-os-cron-ctl"))
        if os.path.isfile(local):
            ctl = local
    return ctl


def read_root_crontab() -> tuple[bool, str]:
    try:
        cp = subprocess.run(["pkexec", _cron_ctl_path(), "read-root"], capture_output=True, text=True, timeout=30)
        if cp.returncode == 0:
            return True, cp.stdout
        if cp.returncode in (126, 127):
            return False, "Authentication cancelled."
        return False, (cp.stderr or f"Failed to read root crontab (rc={cp.returncode})").strip()
    except Exception as exc:
        return False, str(exc)


def write_root_crontab(new_text: str, prev_text: str = "") -> tuple[bool, str]:
    if prev_text:
        backup_crontab("root", prev_text)
    try:
        cp = subprocess.run(["pkexec", _cron_ctl_path(), "write-root"], input=new_text, capture_output=True, text=True, timeout=30)
        if cp.returncode == 0:
            return True, "Root crontab saved."
        if cp.returncode in (126, 127):
            return False, "Authentication cancelled."
        return False, (cp.stderr or f"Failed to write root crontab (rc={cp.returncode})").strip()
    except Exception as exc:
        return False, str(exc)


def read_system_cron_inventory() -> list[dict]:
    """Read-only inventory of /etc/crontab, /etc/cron.d/*, and /etc/cron.{hourly,daily,weekly,monthly}."""
    items = []
    for path in ["/etc/crontab"] + sorted(glob.glob("/etc/cron.d/*")):
        if not os.path.isfile(path) or os.path.basename(path).startswith("."):
            continue
        try:
            content = Path(path).read_text(encoding="utf-8", errors="replace")
            active_lines = [ln.strip() for ln in content.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            items.append({
                "source": path,
                "kind": "System Cron File",
                "summary": f"{len(active_lines)} active rule(s)",
                "content": content,
            })
        except PermissionError:
            items.append({
                "source": path,
                "kind": "System Cron File",
                "summary": "Root-readable only",
                "content": "(Permission denied without root)",
            })
        except Exception:
            pass

    for period in ("hourly", "daily", "weekly", "monthly"):
        d = f"/etc/cron.{period}"
        if not os.path.isdir(d):
            continue
        scripts = sorted(f for f in os.listdir(d) if not f.startswith(".") and os.path.isfile(os.path.join(d, f)))
        items.append({
            "source": d,
            "kind": f"Periodic ({period})",
            "summary": f"{len(scripts)} script(s): {', '.join(scripts[:6])}" + ("…" if len(scripts) > 6 else ""),
            "content": "\n".join(os.path.join(d, s) for s in scripts) or "(empty)",
        })
    return items


class CronManagerWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, initial_tab: str = "user"):
        super().__init__(application=app, title="J_OS Cron Manager")
        self.add_css_class("jos-app")
        self.set_default_size(1060, 700)

        self._user_lines: list[str] = []
        self._user_jobs: list[dict] = []
        self._root_lines: list[str] = []
        self._root_jobs: list[dict] = []
        self._root_loaded = False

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

        new_btn = Gtk.Button(label="+ New Job")
        new_btn.add_css_class("suggested-action")
        new_btn.connect("clicked", lambda _b: self._open_job_dialog(None, is_root=False))
        header.pack_end(new_btn)

        refresh_btn = Gtk.Button(label="Refresh")
        refresh_btn.connect("clicked", lambda _b: self._refresh_all())
        header.pack_end(refresh_btn)
        root.append(header)

        self._stack.add_titled_with_icon(self._build_user_tab(), "user", "User Crontab", "alarm-symbolic")
        self._stack.add_titled_with_icon(self._build_system_tab(), "system", "System & Root Cron", "emblem-system-symbolic")
        self._stack.add_titled_with_icon(self._build_raw_tab(), "raw", "Raw Crontab", "text-x-generic-symbolic")
        root.append(self._stack)

        self._footer = Gtk.Label(label="Existing comments and environment variables are preserved on every save.", xalign=0)
        self._footer.add_css_class("caption")
        self._footer.set_margin_start(12)
        self._footer.set_margin_end(12)
        self._footer.set_margin_top(4)
        self._footer.set_margin_bottom(6)
        root.append(self._footer)

        if initial_tab in ("user", "system", "raw"):
            self._stack.set_visible_child_name(initial_tab)

        GLib.idle_add(lambda: (self._refresh_all(), False)[1])
        if initial_tab == "new":
            GLib.timeout_add(300, lambda: (self._open_job_dialog(None, is_root=False), False)[1])

    def handle_tab(self, tab: str):
        if tab == "new":
            self._stack.set_visible_child_name("user")
            self._open_job_dialog(None, is_root=False)
        elif tab in ("user", "system", "raw"):
            self._stack.set_visible_child_name(tab)

    def toast(self, msg: str):
        self._toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=3))
        self._footer.set_text(msg)

    # ------------------------------------------------------------------
    # Tab 1: User Crontab
    # ------------------------------------------------------------------
    def _build_user_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                      margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._user_search = Gtk.SearchEntry(placeholder_text="Filter user cron jobs by command, schedule, or label…", hexpand=True)
        self._user_search.connect("search-changed", lambda _e: self._render_user_jobs())
        top.append(self._user_search)

        add_b = Gtk.Button(label="+ Create Cron Job")
        add_b.add_css_class("suggested-action")
        add_b.connect("clicked", lambda _b: self._open_job_dialog(None, is_root=False))
        top.append(add_b)
        box.append(top)

        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self._user_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._user_list.add_css_class("boxed-list")
        scroll.set_child(self._user_list)
        box.append(scroll)
        return box

    def _render_user_jobs(self):
        while (c := self._user_list.get_first_child()) is not None:
            self._user_list.remove(c)
        q = self._user_search.get_text().strip().lower()
        shown = 0
        for job in self._user_jobs:
            hay = f"{job['label']} {job['schedule']} {job['command']}".lower()
            if q and q not in hay:
                continue
            shown += 1
            self._user_list.append(self._make_job_row(job, is_root=False))
        if shown == 0:
            self._user_list.append(Adw.ActionRow(
                title="No user cron jobs scheduled" if not q else "No matching user cron jobs",
                subtitle='Click "+ Create Cron Job" to schedule a command cleanly without disturbing existing config',
            ))

    def _make_job_row(self, job: dict, is_root: bool) -> Adw.ActionRow:
        title = job["label"] or job["command"]
        human = describe_schedule(job["schedule"])
        sub = f"{job['schedule']}  •  {human}"
        if job["label"]:
            sub += f"  •  {job['command']}"
        if not job["enabled"]:
            sub = "[DISABLED]  " + sub

        row = Adw.ActionRow(title=escape_markup(title), subtitle=escape_markup(sub))

        sw = Gtk.Switch(active=job["enabled"], valign=Gtk.Align.CENTER, tooltip_text="Enable / Disable cron job")
        sw.connect("state-set", lambda _s, state, j=job: self._toggle_job(j, state, is_root))
        row.add_suffix(sw)

        edit_b = Gtk.Button(icon_name="document-edit-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Edit Job")
        edit_b.connect("clicked", lambda _b, j=job: self._open_job_dialog(j, is_root=is_root))
        row.add_suffix(edit_b)

        del_b = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Delete Job")
        del_b.add_css_class("destructive-action")
        del_b.connect("clicked", lambda _b, j=job: self._confirm_delete_job(j, is_root=is_root))
        row.add_suffix(del_b)

        gest = Gtk.GestureClick.new()
        gest.set_button(3)
        gest.connect("pressed", self._on_job_right_click, row, job, is_root)
        row.add_controller(gest)
        return row

    def _on_job_right_click(self, _g, _n, x, y, row, job, is_root):
        pop = Gtk.Popover()
        pop.set_parent(row)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_start=6, margin_end=6, margin_top=6, margin_bottom=6)
        for lbl, fn in [
            ("Edit Job…", lambda: self._open_job_dialog(job, is_root=is_root)),
            ("Disable Job" if job["enabled"] else "Enable Job", lambda: self._toggle_job(job, not job["enabled"], is_root)),
            ("Copy Command", lambda: (Gdk.Display.get_default().get_clipboard().set(job["command"]), self.toast("Copied command."))),
            ("Delete Job…", lambda: self._confirm_delete_job(job, is_root=is_root)),
        ]:
            b = Gtk.Button(label=lbl)
            b.add_css_class("flat")
            b.set_halign(Gtk.Align.FILL)
            b.connect("clicked", lambda _b, cb=fn, p=pop: (p.popdown(), cb()))
            box.append(b)
        pop.set_child(box)
        pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
        pop.popup()

    # ------------------------------------------------------------------
    # Tab 2: System & Root Cron
    # ------------------------------------------------------------------
    def _build_system_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)

        root_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        r_lbl = Gtk.Label(label="Root Crontab (requires pkexec authentication)", xalign=0, hexpand=True)
        r_lbl.add_css_class("jos-title")
        load_root_btn = Gtk.Button(label="Load Root Crontab (pkexec)")
        load_root_btn.connect("clicked", lambda _b: self._load_root_crontab())
        self._add_root_btn = Gtk.Button(label="+ New Root Job", sensitive=False)
        self._add_root_btn.add_css_class("suggested-action")
        self._add_root_btn.connect("clicked", lambda _b: self._open_job_dialog(None, is_root=True))
        for w in (r_lbl, load_root_btn, self._add_root_btn):
            root_bar.append(w)
        box.append(root_bar)

        self._root_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self._root_list.add_css_class("boxed-list")
        self._root_list.append(Adw.ActionRow(
            title="Root crontab not loaded",
            subtitle='Click "Load Root Crontab (pkexec)" above to inspect or edit root cron jobs',
        ))
        box.append(self._root_list)

        sys_lbl = Gtk.Label(label="System Cron Files & Periodic Directories (read-only view)", xalign=0)
        sys_lbl.add_css_class("jos-title")
        box.append(sys_lbl)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, vexpand=True)
        paned.set_position(420)

        l_sc = Gtk.ScrolledWindow(vexpand=True)
        self._sys_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self._sys_list.connect("row-selected", self._on_sys_cron_selected)
        l_sc.set_child(self._sys_list)
        paned.set_start_child(l_sc)

        r_sc = Gtk.ScrolledWindow(vexpand=True)
        self._sys_view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.NONE)
        self._sys_buf = self._sys_view.get_buffer()
        self._sys_buf.set_text("Select a system cron file on the left to inspect its contents.")
        r_sc.set_child(self._sys_view)
        paned.set_end_child(r_sc)
        box.append(paned)
        return box

    def _on_sys_cron_selected(self, _lb, row):
        if row is None:
            return
        item = getattr(row, "_jos_item", None)
        if item:
            self._sys_buf.set_text(f"# {item['source']}\n\n{item['content']}")

    def _load_root_crontab(self):
        self._spinner.start()

        def worker():
            ok, out = read_root_crontab()
            GLib.idle_add(self._on_root_loaded, ok, out)

        threading.Thread(target=worker, daemon=True).start()

    def _render_root_jobs(self):
        while (c := self._root_list.get_first_child()) is not None:
            self._root_list.remove(c)
        if not self._root_jobs:
            self._root_list.append(Adw.ActionRow(title="Root crontab is empty", subtitle='Click "+ New Root Job" to add a root scheduled task'))
        else:
            for job in self._root_jobs:
                self._root_list.append(self._make_job_row(job, is_root=True))

    def _on_root_loaded(self, ok: bool, out: str):
        self._spinner.stop()
        if not ok:
            self.toast(out)
            return False
        self._root_loaded = True
        self._add_root_btn.set_sensitive(True)
        self._root_lines, self._root_jobs = parse_crontab_text(out)
        self._render_root_jobs()
        self.toast(f"Loaded {len(self._root_jobs)} root cron job(s).")
        return False

    # ------------------------------------------------------------------
    # Tab 3: Raw Crontab Preview (read-only audit)
    # ------------------------------------------------------------------
    def _build_raw_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                      margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        lbl = Gtk.Label(
            label="Exact current user crontab (all comments, blank lines, and environment variables are preserved verbatim):",
            xalign=0, wrap=True,
        )
        lbl.add_css_class("jos-muted")
        box.append(lbl)
        sc = Gtk.ScrolledWindow(vexpand=True)
        self._raw_view = Gtk.TextView(editable=False, monospace=True)
        self._raw_buf = self._raw_view.get_buffer()
        sc.set_child(self._raw_view)
        box.append(sc)
        return box

    # ------------------------------------------------------------------
    # Refresh & CRUD operations
    # ------------------------------------------------------------------
    def _refresh_all(self):
        self._spinner.start()

        def worker():
            ok, raw = read_user_crontab()
            sys_items = read_system_cron_inventory()
            GLib.idle_add(self._on_refreshed, ok, raw, sys_items)

        threading.Thread(target=worker, daemon=True).start()

    def _on_refreshed(self, ok: bool, raw: str, sys_items: list[dict]):
        self._spinner.stop()
        if ok:
            self._user_lines, self._user_jobs = parse_crontab_text(raw)
            self._render_user_jobs()
            self._raw_buf.set_text(raw or "(user crontab is currently empty)")
        else:
            self.toast(f"Could not read user crontab: {raw}")

        while (r := self._sys_list.get_row_at_index(0)) is not None:
            self._sys_list.remove(r)
        for item in sys_items:
            row = Gtk.ListBoxRow()
            row._jos_item = item
            vb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, margin_start=8, margin_end=8, margin_top=5, margin_bottom=5)
            t = Gtk.Label(label=item["source"], xalign=0)
            s = Gtk.Label(label=f"{item['kind']} • {item['summary']}", xalign=0)
            s.add_css_class("caption")
            s.add_css_class("dim-label")
            s.set_ellipsize(3)
            vb.append(t)
            vb.append(s)
            row.set_child(vb)
            self._sys_list.append(row)
        return False

    def _commit_lines(self, new_lines: list[str], is_root: bool, ok_msg: str):
        prev_text = serialize_crontab_lines(self._root_lines if is_root else self._user_lines)
        new_text = serialize_crontab_lines(new_lines)
        self._spinner.start()

        def worker():
            ok, msg = write_root_crontab(new_text, prev_text) if is_root else write_user_crontab(new_text, prev_text)
            GLib.idle_add(self._on_commit_done, ok, msg, is_root, ok_msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_commit_done(self, ok: bool, msg: str, is_root: bool, ok_msg: str):
        self._spinner.stop()
        if ok:
            self.toast(ok_msg)
            if is_root:
                self._load_root_crontab()
            else:
                self._refresh_all()
        else:
            self.toast(f"Save failed: {msg}")
            if is_root:
                self._render_root_jobs()
            else:
                self._refresh_all()
        return False

    def _toggle_job(self, job: dict, enable: bool, is_root: bool):
        lines = list(self._root_lines if is_root else self._user_lines)
        idx = job["line_idx"]
        if idx < 0 or idx >= len(lines):
            return False
        base = f"{job['schedule']} {job['command']}"
        lines[idx] = base if enable else f"{DISABLED_PREFIX}{base}"
        self._commit_lines(lines, is_root, f"{'Enabled' if enable else 'Disabled'} cron job.")
        return False

    def _confirm_delete_job(self, job: dict, is_root: bool):
        dlg = Adw.AlertDialog(
            heading="Delete Scheduled Cron Job?",
            body=f"Remove '{job['schedule']} {job['command']}'?\nOther jobs, comments, and environment variables will be preserved (a backup is saved automatically).",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete Job")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)

        def _done(_d, resp):
            if resp != "delete":
                return
            lines = list(self._root_lines if is_root else self._user_lines)
            to_remove = {job["line_idx"]}
            if job.get("label_line_idx") is not None:
                to_remove.add(job["label_line_idx"])
            new_lines = [ln for i, ln in enumerate(lines) if i not in to_remove]
            self._commit_lines(new_lines, is_root, "Deleted cron job (backup saved).")

        dlg.connect("response", _done)
        dlg.present(self)

    def _open_job_dialog(self, existing: dict | None, is_root: bool):
        dlg = Adw.Window(
            transient_for=self, modal=True, default_width=540, default_height=470,
            title=("Edit Cron Job" if existing else "Create Cron Job") + (" (Root)" if is_root else " (User)"),
        )
        dlg.add_css_class("jos-app")
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)

        grp = Adw.PreferencesGroup(title="Cron Job Details")
        label_row = Adw.EntryRow(title="Description / Label (optional)")
        label_row.set_text(existing["label"] if existing else "")
        grp.add(label_row)

        sched_row = Adw.EntryRow(title="Cron Schedule (Min Hour DOM Mon DOW or @reboot/@daily)")
        sched_row.set_text(existing["schedule"] if existing else "0 * * * *")
        grp.add(sched_row)

        cmd_row = Adw.EntryRow(title="Command to Execute")
        cmd_row.set_text(existing["command"] if existing else "")
        grp.add(cmd_row)

        en_row = Adw.SwitchRow(title="Enabled", active=existing["enabled"] if existing else True)
        grp.add(en_row)
        box.append(grp)

        # Quick schedule helpers (populate the editable schedule field)
        preset_box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4, row_spacing=6, column_spacing=6)
        for lbl, expr in [
            ("Every 5m", "*/5 * * * *"),
            ("Every 15m", "*/15 * * * *"),
            ("Hourly", "@hourly"),
            ("Daily 00:00", "@daily"),
            ("Daily 03:00", "0 3 * * *"),
            ("Weekly", "@weekly"),
            ("Monthly", "@monthly"),
            ("At Boot", "@reboot"),
        ]:
            b = Gtk.Button(label=lbl)
            b.connect("clicked", lambda _b, e=expr: sched_row.set_text(e))
            preset_box.append(b)
        box.append(preset_box)

        preview_lbl = Gtk.Label(label="", xalign=0, wrap=True)
        preview_lbl.add_css_class("jos-muted")
        box.append(preview_lbl)

        def _update_preview(*_):
            ok, msg = validate_cron_schedule(sched_row.get_text())
            preview_lbl.set_text(f"Schedule preview: {msg}" if ok else f"⚠ {msg}")

        sched_row.connect("changed", _update_preview)
        _update_preview()

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_b = Gtk.Button(label="Cancel")
        cancel_b.connect("clicked", lambda _b: dlg.close())
        save_b = Gtk.Button(label="Save Cron Job")
        save_b.add_css_class("suggested-action")

        def _on_save(_b):
            sched = sched_row.get_text().strip()
            cmd = cmd_row.get_text().strip()
            label = label_row.get_text().replace("\r", " ").replace("\n", " ").strip()
            enabled = en_row.get_active()
            ok, msg = validate_cron_schedule(sched)
            if not ok:
                self.toast(msg)
                return
            if not cmd or "\n" in cmd or "\r" in cmd:
                self.toast("Enter a valid single-line command.")
                return

            lines = list(self._root_lines if is_root else self._user_lines)
            job_line = f"{sched} {cmd}" if enabled else f"{DISABLED_PREFIX}{sched} {cmd}"

            if existing is not None:
                idx = existing["line_idx"]
                lines[idx] = job_line
                l_idx = existing.get("label_line_idx")
                if label:
                    if l_idx is not None:
                        lines[l_idx] = f"# J_OS_JOB: {label}"
                    else:
                        lines.insert(idx, f"# J_OS_JOB: {label}")
                elif l_idx is not None:
                    lines.pop(l_idx)
            else:
                if label:
                    lines.append(f"# J_OS_JOB: {label}")
                lines.append(job_line)

            dlg.close()
            self._commit_lines(lines, is_root, "Saved cron job (backup written).")

        save_b.connect("clicked", _on_save)
        btns.append(cancel_b)
        btns.append(save_b)
        box.append(btns)

        tb.set_content(Gtk.ScrolledWindow(child=box))
        dlg.set_content(tb)
        dlg.present()


class CronManagerApp(Adw.Application):
    def __init__(self, initial_tab: str = "user"):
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
        if tab in ("user", "system", "raw", "new"):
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
            self._win = CronManagerWindow(self, initial_tab=self._initial_tab)
        self._win.present()


def main():
    tab = "user"
    for i, a in enumerate(sys.argv[1:], 1):
        if a == "--tab" and i + 1 < len(sys.argv):
            tab = sys.argv[i + 1].strip().lower()
        elif a.startswith("--tab="):
            tab = a.split("=", 1)[1].strip().lower()
    return CronManagerApp(initial_tab=tab).run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
