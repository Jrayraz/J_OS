#!/usr/bin/python3
"""J_OS Memory Manager — Interactive Linux Process & Memory Inspector/Controller.

Reads real kernel /proc, /sys/fs/cgroup, PSI (/proc/pressure/memory), and psutil data.
Groups child processes beneath parent applications, protects critical system processes
from accidental termination, requires explicit confirmation before destructive actions,
and exposes ONLY legitimate Linux kernel-supported memory controls.

Usage:
  memory-manager-helper.py [--tab processes|kernel]
"""

import os
import signal
import subprocess
import sys
import threading

import psutil
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
if EXT_DIR not in sys.path:
    sys.path.insert(0, EXT_DIR)

from jos_theme import escape_markup, install_live_theme, load_jos_settings

APP_ID = 'org.jos.MemoryManager'

CRITICAL_PROCESS_NAMES = {
    'systemd', 'init', 'kthreadd', 'gnome-shell', 'xwayland', 'mutter',
    'dbus-daemon', 'dbus-broker', 'dbus-broker-launch', 'systemd-journald',
    'systemd-udevd', 'systemd-logind', 'systemd-resolved', 'networkmanager',
    'gdm', 'gdm3', 'gdm-session-worker', 'gdm-wayland-session', 'pipewire',
    'wireplumber', 'pipewire-pulse', 'polkitd', 'upowerd', 'udisksd',
}


def fmt_bytes(n):
    n = max(0, int(n or 0))
    if n >= 1024 ** 3:
        return f'{n / (1024 ** 3):.2f} GiB'
    if n >= 1024 ** 2:
        return f'{n / (1024 ** 2):.1f} MiB'
    if n >= 1024:
        return f'{n / 1024:.0f} KiB'
    return f'{n} B'


def read_text(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            return fh.read().strip()
    except OSError:
        return ''


def read_mem_overview():
    info = {}
    for line in read_text('/proc/meminfo').splitlines():
        if ':' not in line:
            continue
        k, rest = line.split(':', 1)
        parts = rest.strip().split()
        if parts and parts[0].isdigit():
            info[k] = int(parts[0]) * 1024

    total = info.get('MemTotal', 0)
    avail = info.get('MemAvailable', 0)
    used = max(0, total - avail)
    cached = info.get('Cached', 0) + info.get('SReclaimable', 0)
    buffers = info.get('Buffers', 0)
    swap_total = info.get('SwapTotal', 0)
    swap_free = info.get('SwapFree', 0)
    swap_used = max(0, swap_total - swap_free)

    psi_raw = read_text('/proc/pressure/memory')
    psi_summary = 'Unavailable on this kernel'
    if psi_raw:
        lines = [l.strip() for l in psi_raw.splitlines() if l.strip()]
        psi_summary = '  |  '.join(lines[:2])

    return {
        'total': total,
        'avail': avail,
        'used': used,
        'cached': cached,
        'buffers': buffers,
        'swap_total': swap_total,
        'swap_used': swap_used,
        'swap_free': swap_free,
        'psi': psi_summary,
        'swappiness': read_text('/proc/sys/vm/swappiness') or '?',
        'vfs_cache_pressure': read_text('/proc/sys/vm/vfs_cache_pressure') or '?',
    }


def is_critical_process(pid, ppid, name):
    if pid in (0, 1, 2, os.getpid()):
        return True
    if ppid == 2:
        return True
    if (name or '').lower() in CRITICAL_PROCESS_NAMES:
        return True
    return False


def read_proc_swap_bytes(pid):
    for line in read_text(f'/proc/{pid}/status').splitlines():
        if line.startswith('VmSwap:'):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) * 1024
    return 0


def read_proc_cgroup(pid):
    for line in read_text(f'/proc/{pid}/cgroup').splitlines():
        if '::' in line:
            rel = line.split('::', 1)[1].strip()
            if rel:
                return '/sys/fs/cgroup' + rel
    return ''


def classify_role(name, cmdline):
    low_name = (name or '').lower()
    cmd = ' '.join(cmdline or [])
    if 'chrome' in low_name or 'chromium' in low_name or 'msedge' in low_name or 'electron' in low_name:
        if '--type=renderer' in cmd:
            if '--extension-process' in cmd:
                return 'Extension process'
            return 'Renderer process'
        if '--type=gpu-process' in cmd:
            return 'GPU process'
        if '--type=utility' in cmd:
            return 'Utility process'
        if '--type=zygote' in cmd:
            return 'Zygote process'
        if '--type=crashpad' in cmd:
            return 'Crashpad handler'
        return 'Browser process'
    return ''


def pretty_app_name(name, exe, cmdline):
    low = (name or '').lower()
    e_low = (exe or '').lower()
    if 'chrome-beta' in e_low:
        return 'Google Chrome Beta'
    if 'microsoft-edge' in e_low or 'msedge' in low or 'msedge' in e_low:
        return 'Microsoft Edge'
    if 'google/chrome' in e_low or low == 'chrome':
        return 'Google Chrome'
    if 'antigravity' in low or 'antigravity' in e_low:
        return 'Antigravity'
    if 'firefox' in low:
        return 'Firefox'
    if 'gnome-shell' in low:
        return 'GNOME Shell'
    if 'ptyxis' in low:
        return 'Ptyxis Terminal'
    if 'python' in low and len(cmdline) >= 2:
        script = os.path.basename(cmdline[1])
        if script.endswith('.py') or script.startswith('j-os'):
            return f'Python ({script})'
    return name or 'unknown'


def snapshot_processes():
    """Collect real process table and group child processes beneath parent apps."""
    # Map PID -> socket count quickly via psutil.net_connections (best effort)
    sock_counts = {}
    try:
        for conn in psutil.net_connections(kind='inet'):
            if conn.pid:
                sock_counts[conn.pid] = sock_counts.get(conn.pid, 0) + 1
    except Exception:
        pass

    procs = {}
    attrs = ['pid', 'ppid', 'name', 'username', 'status', 'num_threads', 'cpu_percent', 'memory_info', 'exe', 'cmdline', 'nice']
    for p in psutil.process_iter(attrs=attrs):
        try:
            info = p.info
            pid = int(info['pid'])
            ppid = int(info['ppid'] or 0)
            if pid <= 2 or ppid == 2:
                continue  # skip kernel threads from interactive table
            name = info['name'] or ''
            mem = info['memory_info']
            rss = int(mem.rss) if mem else 0
            swap = read_proc_swap_bytes(pid)
            exe = info['exe'] or ''
            cmdline = info['cmdline'] or []
            role = classify_role(name, cmdline)
            procs[pid] = {
                'pid': pid,
                'ppid': ppid,
                'name': name,
                'role': role,
                'app': pretty_app_name(name, exe, cmdline),
                'user': info['username'] or '?',
                'state': info['status'] or '?',
                'threads': int(info['num_threads'] or 1),
                'cpu': float(info['cpu_percent'] or 0.0),
                'rss': rss,
                'swap': swap,
                'nice': int(info['nice']) if info['nice'] is not None else 0,
                'exe': exe,
                'cmdline': ' '.join(cmdline[:12]),
                'net_conns': sock_counts.get(pid, 0),
                'cgroup': read_proc_cgroup(pid),
                'critical': is_critical_process(pid, ppid, name),
            }
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    # Group related processes under their parent application (same app label or parent chain)
    groups = {}
    for pid, rec in procs.items():
        # Walk up to find a top-level ancestor with the same executable / app family
        cur = rec
        seen = {pid}
        while cur['ppid'] in procs and cur['ppid'] not in seen:
            parent = procs[cur['ppid']]
            if parent['app'] == cur['app'] or (parent['exe'] and parent['exe'] == cur['exe']):
                seen.add(parent['pid'])
                cur = parent
            else:
                break
        gkey = (cur['app'], cur['pid'] if cur['app'].startswith('Python') else 0)
        grp = groups.setdefault(gkey, {
            'app': cur['app'],
            'leader_pid': cur['pid'],
            'rss': 0,
            'swap': 0,
            'cpu': 0.0,
            'threads': 0,
            'net_conns': 0,
            'children': [],
        })
        grp['rss'] += rec['rss']
        grp['swap'] += rec['swap']
        grp['cpu'] += rec['cpu']
        grp['threads'] += rec['threads']
        grp['net_conns'] += rec['net_conns']
        grp['children'].append(rec)

    for grp in groups.values():
        grp['children'].sort(key=lambda r: (r['pid'] != grp['leader_pid'], -r['rss']))
    return list(groups.values()), procs


def list_user_cgroup_scopes():
    uid = os.getuid()
    app_slice = f'/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice'
    out = []
    if not os.path.isdir(app_slice):
        return out
    for entry in sorted(os.listdir(app_slice)):
        if not entry.endswith('.scope'):
            continue
        full = os.path.join(app_slice, entry)
        if not os.path.isdir(full):
            continue
        cur = int(read_text(os.path.join(full, 'memory.current')) or 0)
        swp = int(read_text(os.path.join(full, 'memory.swap.current')) or 0)
        writable = os.access(os.path.join(full, 'memory.reclaim'), os.W_OK)
        if cur > 0:
            out.append({'name': entry, 'path': full, 'current': cur, 'swap': swp, 'writable': writable})
    out.sort(key=lambda x: x['current'], reverse=True)
    return out


class MemoryManagerApp(Adw.Application):
    def __init__(self, initial_tab='processes'):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.initial_tab = initial_tab
        self.settings = load_jos_settings()
        self.win = None
        self.stack = None
        self.toast_overlay = None
        self.groups = []
        self.procs_by_pid = {}
        self.expanded_groups = set()
        self.selected_pid = None
        self.sort_key = 'rss'
        self.search_text = ''
        self._loading = False
        self._active_popover = None

    def do_command_line(self, command_line):
        args = command_line.get_arguments()
        for i, a in enumerate(args[1:], 1):
            if a == '--tab' and i + 1 < len(args):
                self.initial_tab = args[i + 1].strip().lower()
            elif a.startswith('--tab='):
                self.initial_tab = a.split('=', 1)[1].strip().lower()
            elif a in ('processes', 'kernel'):
                self.initial_tab = a
        self.activate()
        return 0

    def do_activate(self):
        if self.win:
            if self.stack and self.initial_tab in ('processes', 'kernel'):
                self.stack.set_visible_child_name(self.initial_tab)
            self._trigger_refresh()
            self.win.present()
            return

        install_live_theme(self.settings)

        self.win = Adw.ApplicationWindow(
            application=self,
            title='J_OS Memory Manager',
            default_width=1080,
            default_height=740,
        )
        self.win.add_css_class('jos-app')
        self.win.connect('close-request', lambda *_: setattr(self, 'win', None) or False)

        self.toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        ref_btn = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Refresh now')
        ref_btn.connect('clicked', lambda _b: self._trigger_refresh())
        header.pack_end(ref_btn)
        toolbar.add_top_bar(header)

        self.stack.add_titled_with_icon(self._build_processes_tab(), 'processes', 'Processes', 'utilities-system-monitor-symbolic')
        self.stack.add_titled_with_icon(self._build_kernel_tab(), 'kernel', 'Memory & Kernel', 'preferences-system-symbolic')
        if self.initial_tab in ('processes', 'kernel'):
            self.stack.set_visible_child_name(self.initial_tab)

        toolbar.set_content(self.stack)
        self.toast_overlay.set_child(toolbar)
        self.win.set_content(self.toast_overlay)

        # Prime psutil CPU deltas once
        try:
            for p in psutil.process_iter():
                p.cpu_percent(None)
        except Exception:
            pass

        self._trigger_refresh()
        GLib.timeout_add_seconds(3, self._periodic_refresh)
        self.win.present()

    def toast(self, msg):
        if self.toast_overlay:
            self.toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=3))

    def _periodic_refresh(self):
        if not self.win:
            return False
        self._trigger_refresh()
        return True

    # -----------------------------------------------------------------------
    # Tab 1: Grouped Process Tree & Right-Click Controls
    # -----------------------------------------------------------------------
    def _build_processes_tab(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       margin_top=12, margin_bottom=12, margin_start=14, margin_end=14)

        # Top telemetry summary strip
        stats_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, homogeneous=True)
        self.ram_card_lbl = Gtk.Label(label='RAM: loading…', xalign=0, wrap=True)
        self.swap_card_lbl = Gtk.Label(label='Swap: loading…', xalign=0, wrap=True)
        self.psi_card_lbl = Gtk.Label(label='Memory Pressure (PSI): loading…', xalign=0, wrap=True)
        for lbl in (self.ram_card_lbl, self.swap_card_lbl, self.psi_card_lbl):
            lbl.add_css_class('jos-mono')
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            box.add_css_class('jos-panel')
            box.append(lbl)
            stats_box.append(box)
        root.append(stats_box)

        # Search + sort bar
        ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search_entry = Gtk.SearchEntry(placeholder_text='Filter by app, process name, PID, or user…', hexpand=True)
        self.search_entry.connect('search-changed', self._on_filter_changed)
        ctrl.append(self.search_entry)

        sort_lbl = Gtk.Label(label='Sort:')
        sort_lbl.add_css_class('jos-muted')
        ctrl.append(sort_lbl)
        self.sort_combo = Gtk.DropDown.new_from_strings(['RAM (RSS)', 'Swap', 'CPU %', 'Name', 'PID'])
        self.sort_combo.connect('notify::selected', self._on_sort_changed)
        ctrl.append(self.sort_combo)

        hint = Gtk.Label(label='Right-click any process for controls')
        hint.add_css_class('jos-badge')
        ctrl.append(hint)
        root.append(ctrl)

        self.proc_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.proc_list.add_css_class('boxed-list')
        scroll = Gtk.ScrolledWindow(child=self.proc_list, vexpand=True, hexpand=True)
        root.append(scroll)
        return root

    def _on_filter_changed(self, entry):
        self.search_text = entry.get_text().strip().lower()
        self._render_process_list()

    def _on_sort_changed(self, dd, _pspec):
        keys = ['rss', 'swap', 'cpu', 'app', 'pid']
        self.sort_key = keys[dd.get_selected()]
        self._render_process_list()

    def _trigger_refresh(self):
        if self._loading or not self.win:
            return
        self._loading = True

        def worker():
            mem = read_mem_overview()
            groups, procs = snapshot_processes()
            scopes = list_user_cgroup_scopes()
            GLib.idle_add(self._apply_snapshot, mem, groups, procs, scopes)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_snapshot(self, mem, groups, procs, scopes):
        self._loading = False
        if not self.win:
            return False
        self.groups = groups
        self.procs_by_pid = procs

        pct = (mem['used'] / mem['total'] * 100.0) if mem['total'] else 0.0
        self.ram_card_lbl.set_text(
            f"PHYSICAL RAM ({pct:.0f}%)\n"
            f"Used: {fmt_bytes(mem['used'])} / {fmt_bytes(mem['total'])}\n"
            f"Avail: {fmt_bytes(mem['avail'])}  •  Cache: {fmt_bytes(mem['cached'])}"
        )
        sw_pct = (mem['swap_used'] / mem['swap_total'] * 100.0) if mem['swap_total'] else 0.0
        self.swap_card_lbl.set_text(
            f"SWAP SPACE ({sw_pct:.0f}%)\n"
            f"Used: {fmt_bytes(mem['swap_used'])} / {fmt_bytes(mem['swap_total'])}\n"
            f"Free: {fmt_bytes(mem['swap_free'])}  •  swappiness={mem['swappiness']}"
        )
        self.psi_card_lbl.set_text(f"LINUX MEMORY PRESSURE (PSI)\n{mem['psi']}")

        self._render_process_list()
        self._render_kernel_panel(mem, scopes)
        return False

    def _render_process_list(self):
        if not getattr(self, 'proc_list', None):
            return
        if self._active_popover and self._active_popover.get_visible():
            return
        while (c := self.proc_list.get_first_child()) is not None:
            self.proc_list.remove(c)

        q = self.search_text
        filtered = []
        for g in self.groups:
            if not q:
                filtered.append(g)
            else:
                if q in g['app'].lower() or any(
                    q in r['name'].lower() or q in str(r['pid']) or q in r['user'].lower() or q in r['role'].lower()
                    for r in g['children']
                ):
                    filtered.append(g)

        if self.sort_key == 'rss':
            filtered.sort(key=lambda g: g['rss'], reverse=True)
        elif self.sort_key == 'swap':
            filtered.sort(key=lambda g: g['swap'], reverse=True)
        elif self.sort_key == 'cpu':
            filtered.sort(key=lambda g: g['cpu'], reverse=True)
        elif self.sort_key == 'app':
            filtered.sort(key=lambda g: g['app'].lower())
        elif self.sort_key == 'pid':
            filtered.sort(key=lambda g: g['leader_pid'])

        for g in filtered[:65]:
            multi = len(g['children']) > 1
            expanded = (g['app'] in self.expanded_groups) or bool(q)
            leader = g['children'][0]

            title = f"{g['app']} ({len(g['children'])} procs)" if multi else f"{g['app']}  [PID {leader['pid']}]"
            sub = (
                f"RAM {fmt_bytes(g['rss'])}  •  Swap {fmt_bytes(g['swap'])}  •  "
                f"CPU {g['cpu']:.1f}%  •  Threads {g['threads']}  •  "
                f"Net Conns {g['net_conns']}  •  User {leader['user']}"
            )
            row = Adw.ActionRow(title=escape_markup(title), subtitle=escape_markup(sub))
            if multi:
                exp_btn = Gtk.Button(
                    icon_name='pan-down-symbolic' if expanded else 'pan-end-symbolic',
                    valign=Gtk.Align.CENTER,
                    tooltip_text='Expand / collapse child processes',
                )
                exp_btn.connect('clicked', lambda _b, app=g['app']: self._toggle_group(app))
                row.add_prefix(exp_btn)
            else:
                self._attach_context_menu(row, leader)
                act_btn = Gtk.Button(icon_name='view-more-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Process actions')
                act_btn.connect('clicked', lambda b, r=leader: self._show_proc_popover(b, r))
                row.add_suffix(act_btn)
            self.proc_list.append(row)

            if multi and expanded:
                for rec in g['children'][:25]:
                    label = rec['role'] or rec['name']
                    prot = ' [PROTECTED]' if rec['critical'] else ''
                    ctitle = f"    ↳ {label}  (PID {rec['pid']}, PPID {rec['ppid']}){prot}"
                    csub = (
                        f"    State: {rec['state']}  •  RAM: {fmt_bytes(rec['rss'])}  •  "
                        f"Swap: {fmt_bytes(rec['swap'])}  •  CPU: {rec['cpu']:.1f}%  •  "
                        f"Threads: {rec['threads']}  •  Nice: {rec['nice']}  •  Net: {rec['net_conns']}"
                    )
                    crow = Adw.ActionRow(title=escape_markup(ctitle), subtitle=escape_markup(csub))
                    act_b = Gtk.Button(icon_name='view-more-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Process actions')
                    act_b.connect('clicked', lambda b, r=rec: self._show_proc_popover(b, r))
                    crow.add_suffix(act_b)
                    self._attach_context_menu(crow, rec)
                    self.proc_list.append(crow)

    def _toggle_group(self, app_name):
        if app_name in self.expanded_groups:
            self.expanded_groups.remove(app_name)
        else:
            self.expanded_groups.add(app_name)
        self._render_process_list()

    def _attach_context_menu(self, widget, rec):
        click = Gtk.GestureClick(button=3)
        click.connect('pressed', lambda _g, _n, _x, _y, w=widget, r=rec: self._show_proc_popover(w, r))
        widget.add_controller(click)

    def _show_proc_popover(self, anchor, rec):
        if self._active_popover:
            try:
                self._active_popover.popdown()
            except Exception:
                pass
        pop = Gtk.Popover()
        pop.set_parent(anchor)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)

        def add_item(label, cb, destructive=False, sensitive=True):
            b = Gtk.Button(label=label, halign=Gtk.Align.FILL)
            b.add_css_class('flat')
            if destructive:
                b.add_css_class('destructive-action')
            b.set_sensitive(sensitive)
            b.connect('clicked', lambda _btn: (pop.popdown(), cb()))
            box.append(b)

        add_item('Inspect Process', lambda: self._inspect_process(rec))
        add_item('Inspect Threads', lambda: self._inspect_threads(rec))
        add_item('View Process Hierarchy', lambda: self._inspect_hierarchy(rec))
        add_item('View Memory Allocation Details', lambda: self._inspect_memory_details(rec))
        if rec['cgroup'] and os.access(os.path.join(rec['cgroup'], 'memory.reclaim'), os.W_OK):
            add_item('Reclaim Cold Cgroup Pages (memory.reclaim)', lambda: self._reclaim_cgroup(rec['cgroup']))
        box.append(Gtk.Separator())
        add_item('Adjust Process Priority (Nice)…', lambda: self._adjust_priority_dialog(rec))
        if rec['state'] == 'stopped':
            add_item('Resume Process (SIGCONT)', lambda: self._send_signal(rec, signal.SIGCONT, 'Resume'))
        else:
            add_item('Pause Process (SIGSTOP)', lambda: self._confirm_signal(rec, signal.SIGSTOP, 'Pause'),
                     sensitive=not rec['critical'])
        box.append(Gtk.Separator())
        add_item('Terminate Process (SIGTERM)…', lambda: self._confirm_signal(rec, signal.SIGTERM, 'Terminate'),
                 destructive=True, sensitive=not rec['critical'])
        add_item('Force Terminate (SIGKILL)…', lambda: self._confirm_signal(rec, signal.SIGKILL, 'Force Terminate'),
                 destructive=True, sensitive=not rec['critical'])
        if rec['critical']:
            warn = Gtk.Label(label='Protected critical system process', xalign=0)
            warn.add_css_class('jos-sev-warn')
            box.append(warn)

        pop.set_child(box)

        def _on_pop_closed(p):
            if self._active_popover is p:
                self._active_popover = None
            GLib.idle_add(lambda: (p.unparent(), False)[1])

        pop.connect('closed', _on_pop_closed)
        self._active_popover = pop
        pop.popup()

    def _show_text_modal(self, title, body):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=640, default_height=480, title=title)
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        copy_b = Gtk.Button(label='Copy')
        copy_b.connect('clicked', lambda _b: (
            Gdk.Display.get_default().get_clipboard().set(body),
            self.toast('Copied details to clipboard'),
        ))
        hb.pack_end(copy_b)
        tb.add_top_bar(hb)
        tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                          left_margin=14, right_margin=14, top_margin=12, bottom_margin=12)
        tv.get_buffer().set_text(body)
        tb.set_content(Gtk.ScrolledWindow(child=tv))
        dlg.set_content(tb)
        dlg.present()

    def _inspect_process(self, rec):
        pid = rec['pid']
        try:
            p = psutil.Process(pid)
            io = p.io_counters() if hasattr(p, 'io_counters') else None
            cwd = ''
            try:
                cwd = p.cwd()
            except Exception:
                cwd = '(permission denied)'
            fds = '?'
            try:
                fds = str(p.num_fds())
            except Exception:
                pass
            lines = [
                f"Application:     {rec['app']}",
                f"Process Name:    {rec['name']}",
                f"Role:            {rec['role'] or 'Standard process'}",
                f"PID / PPID:      {pid} / {rec['ppid']}",
                f"User:            {rec['user']}",
                f"State / Nice:    {rec['state']} / {rec['nice']}",
                f"Threads / FDs:   {rec['threads']} / {fds}",
                f"CPU Usage:       {rec['cpu']:.1f}%",
                f"RAM (RSS):       {fmt_bytes(rec['rss'])}",
                f"Swap (VmSwap):   {fmt_bytes(rec['swap'])}",
                f"Net Sockets:     {rec['net_conns']}",
                f"Executable:      {rec['exe'] or '(unavailable)'}",
                f"Working Dir:     {cwd}",
                f"Cgroup v2:       {rec['cgroup'] or '(unavailable)'}",
                f"Command Line:    {' '.join(p.cmdline())}",
            ]
            if io:
                lines.append(f"Disk I/O Read:   {fmt_bytes(io.read_bytes)}")
                lines.append(f"Disk I/O Write:  {fmt_bytes(io.write_bytes)}")
            self._show_text_modal(f"Inspect Process — {rec['name']} (PID {pid})", '\n'.join(lines))
        except Exception as exc:
            self.toast(f'Process inspection failed: {exc}')

    def _inspect_threads(self, rec):
        pid = rec['pid']
        task_dir = f'/proc/{pid}/task'
        lines = [f"Threads for {rec['name']} (PID {pid}):\n", f"{'TID':>8}  {'STATE':<10}  NAME"]
        lines.append('-' * 52)
        try:
            for tid in sorted(os.listdir(task_dir), key=lambda x: int(x) if x.isdigit() else 0):
                tname = read_text(f'{task_dir}/{tid}/comm')
                tstate = '?'
                for ln in read_text(f'{task_dir}/{tid}/status').splitlines():
                    if ln.startswith('State:'):
                        tstate = ln.split(':', 1)[1].strip().split()[0]
                        break
                lines.append(f'{tid:>8}  {tstate:<10}  {tname}')
        except OSError as exc:
            lines.append(f'Could not read threads: {exc}')
        self._show_text_modal(f"Threads — {rec['name']} (PID {pid})", '\n'.join(lines))

    def _inspect_hierarchy(self, rec):
        pid = rec['pid']
        lines = ['=== Ancestry (PID 1 -> Target) ===']
        chain = []
        cur_pid = pid
        seen = set()
        while cur_pid > 0 and cur_pid not in seen:
            seen.add(cur_pid)
            try:
                p = psutil.Process(cur_pid)
                chain.append((cur_pid, p.name(), p.ppid()))
                cur_pid = p.ppid()
            except Exception:
                break
        for depth, (cpid, cname, _) in enumerate(reversed(chain)):
            mark = '  <-- SELECTED' if cpid == pid else ''
            lines.append(f"{'  ' * depth}└─ {cname} (PID {cpid}){mark}")

        lines.append('\n=== Descendants ===')
        try:
            children = psutil.Process(pid).children(recursive=True)
            if not children:
                lines.append('  (no child processes)')
            for ch in children[:80]:
                try:
                    lines.append(f"  ├─ {ch.name()} (PID {ch.pid}, PPID {ch.ppid()}, RAM {fmt_bytes(ch.memory_info().rss)})")
                except Exception:
                    pass
        except Exception as exc:
            lines.append(f'  (unavailable: {exc})')
        self._show_text_modal(f"Hierarchy — {rec['name']} (PID {pid})", '\n'.join(lines))

    def _inspect_memory_details(self, rec):
        pid = rec['pid']
        rollup = read_text(f'/proc/{pid}/smaps_rollup')
        if not rollup:
            status_mem = [l for l in read_text(f'/proc/{pid}/status').splitlines() if l.startswith(('Vm', 'Rss'))]
            rollup = '\n'.join(status_mem) or '(Permission denied — process belongs to another user)'
        body = (
            f"Memory Allocation Details for {rec['name']} (PID {pid})\n"
            f"Cgroup: {rec['cgroup'] or 'n/a'}\n\n"
            f"{rollup}"
        )
        self._show_text_modal(f"Memory Details — {rec['name']} (PID {pid})", body)

    def _adjust_priority_dialog(self, rec):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=400, default_height=220,
                         title=f"Adjust Priority — PID {rec['pid']}")
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)
        lbl = Gtk.Label(
            label=f"Set scheduling nice value for {rec['name']} (PID {rec['pid']}).\n"
                  f"Higher values (+1..+19) = lower CPU priority; negative values require admin elevation.",
            xalign=0, wrap=True,
        )
        spin = Adw.SpinRow(
            title='Nice Value (-20 to 19)',
            adjustment=Gtk.Adjustment(lower=-20, upper=19, step_increment=1, value=rec['nice']),
        )
        grp = Adw.PreferencesGroup()
        grp.add(spin)
        box.append(lbl)
        box.append(grp)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cbtn = Gtk.Button(label='Cancel')
        cbtn.connect('clicked', lambda _b: dlg.close())
        abtn = Gtk.Button(label='Apply Priority')
        abtn.add_css_class('suggested-action')

        def on_apply(_b):
            val = int(spin.get_value())
            dlg.close()
            try:
                os.setpriority(os.PRIO_PROCESS, rec['pid'], val)
                self.toast(f"Set PID {rec['pid']} nice value to {val}")
                self._trigger_refresh()
            except PermissionError:
                def worker():
                    try:
                        res = subprocess.run(
                            ['pkexec', 'renice', '-n', str(val), '-p', str(rec['pid'])],
                            capture_output=True, text=True, timeout=60,
                        )
                        if res.returncode == 0:
                            GLib.idle_add(self.toast, f"Set PID {rec['pid']} nice value to {val} (elevated)")
                            GLib.idle_add(self._trigger_refresh)
                        else:
                            GLib.idle_add(self.toast, f'Priority change failed: {res.stderr.strip() or "cancelled"}')
                    except Exception as exc:
                        GLib.idle_add(self.toast, f'Priority change failed: {exc}')

                threading.Thread(target=worker, daemon=True).start()
            except OSError as exc:
                self.toast(f'Priority change failed: {exc}')

        abtn.connect('clicked', on_apply)
        btns.append(cbtn)
        btns.append(abtn)
        box.append(btns)
        tb.set_content(box)
        dlg.set_content(tb)
        dlg.present()

    def _confirm_signal(self, rec, sig, label):
        if rec['critical']:
            self.toast(f"Blocked: {rec['name']} (PID {rec['pid']}) is a protected system process.")
            return
        dlg = Adw.AlertDialog(
            heading=f"{label} {rec['name']} (PID {rec['pid']})?",
            body=(
                f"This will send {sig.name} to '{rec['name']}' (PID {rec['pid']}, user {rec['user']}). "
                f"Unsaved work in this process may be lost."
            ),
        )
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('confirm', label)
        dlg.set_response_appearance('confirm', Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response('cancel')
        dlg.connect('response', lambda _d, resp: self._send_signal(rec, sig, label) if resp == 'confirm' else None)
        dlg.present(self.win)

    def _send_signal(self, rec, sig, label):
        if rec['critical'] and sig != signal.SIGCONT:
            self.toast('Protected critical system process.')
            return
        try:
            os.kill(rec['pid'], sig)
            self.toast(f"{label}: sent {sig.name} to PID {rec['pid']}")
            self._trigger_refresh()
        except PermissionError:
            self.toast(f"Permission denied signalling PID {rec['pid']} (owned by {rec['user']}).")
        except ProcessLookupError:
            self.toast(f"PID {rec['pid']} already exited.")
        except OSError as exc:
            self.toast(f"Signal failed: {exc}")

    # -----------------------------------------------------------------------
    # Tab 2: Kernel-Supported Memory Management & Cgroup Scopes
    # -----------------------------------------------------------------------
    def _build_kernel_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                      margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)

        note_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        note_box.add_css_class('jos-panel')
        ntitle = Gtk.Label(label='HOW LINUX MEMORY & SWAP MANAGEMENT WORKS', xalign=0)
        ntitle.add_css_class('jos-title')
        nbody = Gtk.Label(
            label=(
                'The Linux kernel manages virtual memory pages dynamically and does not provide a syscall '
                'to arbitrarily force a single arbitrary process back and forth between RAM and swap.\n'
                'Below are the legitimate, kernel-supported controls available on this system:\n'
                '  • Cgroup v2 memory.reclaim — asks the kernel to proactively reclaim cold pages from a '
                'specific application scope (unprivileged, non-destructive, instant resume).\n'
                '  • vm.swappiness & vm.vfs_cache_pressure — tunes kernel preference between reclaiming '
                'anonymous pages to swap vs filesystem caches (requires admin confirmation).\n'
                '  • Drop Clean Page Cache — frees clean filesystem caches only (never loses process data).'
            ),
            xalign=0, wrap=True,
        )
        note_box.append(ntitle)
        note_box.append(nbody)
        box.append(note_box)

        tune_group = Adw.PreferencesGroup(title='Kernel VM Tuning (Requires Admin Confirmation)')
        self.swappiness_row = Adw.SpinRow(
            title='vm.swappiness (0–200)',
            subtitle='Higher values encourage swapping cold anonymous pages; lower values prefer keeping RAM',
            adjustment=Gtk.Adjustment(lower=0, upper=200, step_increment=5, value=60),
        )
        apply_sw = Gtk.Button(label='Apply', valign=Gtk.Align.CENTER)
        apply_sw.connect('clicked', lambda _b: self._apply_sysctl('vm.swappiness', int(self.swappiness_row.get_value())))
        self.swappiness_row.add_suffix(apply_sw)
        tune_group.add(self.swappiness_row)

        self.vfs_row = Adw.SpinRow(
            title='vm.vfs_cache_pressure (1–500)',
            subtitle='Controls how aggressively the kernel reclaims directory/inode caches (default 100)',
            adjustment=Gtk.Adjustment(lower=1, upper=500, step_increment=10, value=100),
        )
        apply_vfs = Gtk.Button(label='Apply', valign=Gtk.Align.CENTER)
        apply_vfs.connect('clicked', lambda _b: self._apply_sysctl('vm.vfs_cache_pressure', int(self.vfs_row.get_value())))
        self.vfs_row.add_suffix(apply_vfs)
        tune_group.add(self.vfs_row)

        drop_row = Adw.ActionRow(
            title='Drop Clean Page Cache (vm.drop_caches = 1)',
            subtitle='Flushes dirty buffers with sync and releases clean filesystem caches only; active process memory is untouched',
        )
        drop_btn = Gtk.Button(label='Drop Page Cache…', valign=Gtk.Align.CENTER)
        drop_btn.connect('clicked', self._confirm_drop_caches)
        drop_row.add_suffix(drop_btn)
        tune_group.add(drop_row)
        box.append(tune_group)

        self.scopes_group = Adw.PreferencesGroup(
            title='User Application Cgroup v2 Scopes (Live Unfrozen Reclaim)',
            description='Trigger Linux kernel memory.reclaim on cold pages of individual app scopes without freezing.',
        )
        self.scopes_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.scopes_list.add_css_class('boxed-list')
        self.scopes_group.add(self.scopes_list)
        box.append(self.scopes_group)

        return Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=820, child=box))

    def _render_kernel_panel(self, mem, scopes):
        focus_w = self.win.get_focus() if self.win else None
        if getattr(self, 'swappiness_row', None) and str(mem['swappiness']).isdigit():
            editing_sw = self.swappiness_row.has_focus() or (focus_w is not None and focus_w.is_ancestor(self.swappiness_row))
            if not editing_sw:
                self.swappiness_row.set_value(int(mem['swappiness']))
        if getattr(self, 'vfs_row', None) and str(mem['vfs_cache_pressure']).isdigit():
            editing_vfs = self.vfs_row.has_focus() or (focus_w is not None and focus_w.is_ancestor(self.vfs_row))
            if not editing_vfs:
                self.vfs_row.set_value(int(mem['vfs_cache_pressure']))
        if not getattr(self, 'scopes_list', None):
            return
        while (c := self.scopes_list.get_first_child()) is not None:
            self.scopes_list.remove(c)
        if not scopes:
            self.scopes_list.append(Adw.ActionRow(title='No user app.slice scopes detected'))
            return
        for sc in scopes[:20]:
            row = Adw.ActionRow(
                title=escape_markup(sc['name']),
                subtitle=f"RAM: {fmt_bytes(sc['current'])}  •  Swap: {fmt_bytes(sc['swap'])}",
            )
            btn = Gtk.Button(label='Reclaim Cold RAM', valign=Gtk.Align.CENTER)
            btn.set_sensitive(sc['writable'] and sc['current'] > 64 * 1024 * 1024)
            btn.connect('clicked', lambda _b, p=sc['path']: self._reclaim_cgroup(p))
            row.add_suffix(btn)
            self.scopes_list.append(row)

    def _reclaim_cgroup(self, cg_path):
        def worker():
            try:
                cur = int(read_text(os.path.join(cg_path, 'memory.current')) or 0)
                keep = max(64 * 1024 * 1024, int(cur * 0.25))
                target = max(0, cur - keep)
                if target < 16 * 1024 * 1024:
                    GLib.idle_add(self.toast, 'Scope is already below the 64 MiB reclaim floor.')
                    return
                with open(os.path.join(cg_path, 'memory.reclaim'), 'w', encoding='utf-8') as fh:
                    fh.write(str(min(target, 96 * 1024 * 1024)))
                after = int(read_text(os.path.join(cg_path, 'memory.current')) or 0)
                GLib.idle_add(self.toast, f'Reclaimed {os.path.basename(cg_path)}: {fmt_bytes(cur)} → {fmt_bytes(after)}')
                GLib.idle_add(self._trigger_refresh)
            except OSError as exc:
                GLib.idle_add(self.toast, f'Reclaim stopped ({exc.strerror or exc})')

        threading.Thread(target=worker, daemon=True).start()

    def _apply_sysctl(self, key, value):
        dlg = Adw.AlertDialog(
            heading=f'Set {key} = {value}?',
            body=f'This adjusts live kernel parameter {key} using admin authentication (pkexec sysctl -w). Resets on reboot unless persisted in /etc/sysctl.d/.',
        )
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('apply', 'Apply')
        dlg.set_response_appearance('apply', Adw.ResponseAppearance.SUGGESTED)

        def on_resp(_d, resp):
            if resp != 'apply':
                return

            def worker():
                try:
                    res = subprocess.run(
                        ['pkexec', 'sysctl', '-w', f'{key}={value}'],
                        capture_output=True, text=True, timeout=60,
                    )
                    if res.returncode == 0:
                        GLib.idle_add(self.toast, f'Updated {key} = {value}')
                        GLib.idle_add(self._trigger_refresh)
                    else:
                        GLib.idle_add(self.toast, f'Failed: {res.stderr.strip() or "cancelled"}')
                except Exception as exc:
                    GLib.idle_add(self.toast, f'Failed: {exc}')

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect('response', on_resp)
        dlg.present(self.win)

    def _confirm_drop_caches(self, *_):
        dlg = Adw.AlertDialog(
            heading='Drop Clean Page Cache?',
            body='Runs `sync` and writes `1` to `/proc/sys/vm/drop_caches` via pkexec. Only clean filesystem caches are released; active applications keep all data.',
        )
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('drop', 'Drop Page Cache')
        dlg.set_response_appearance('drop', Adw.ResponseAppearance.SUGGESTED)

        def on_resp(_d, resp):
            if resp != 'drop':
                return

            def worker():
                try:
                    res = subprocess.run(
                        ['pkexec', '/bin/sh', '-c', 'sync && echo 1 > /proc/sys/vm/drop_caches'],
                        capture_output=True, text=True, timeout=60,
                    )
                    if res.returncode == 0:
                        GLib.idle_add(self.toast, 'Clean page cache released.')
                        GLib.idle_add(self._trigger_refresh)
                    else:
                        GLib.idle_add(self.toast, f'Cancelled or failed: {res.stderr.strip() or "cancelled"}')
                except Exception as exc:
                    GLib.idle_add(self.toast, f'Failed: {exc}')

            threading.Thread(target=worker, daemon=True).start()

        dlg.connect('response', on_resp)
        dlg.present(self.win)


def main():
    tab = 'processes'
    for i, a in enumerate(sys.argv[1:], 1):
        if a == '--tab' and i + 1 < len(sys.argv):
            tab = sys.argv[i + 1].strip().lower()
    return MemoryManagerApp(tab).run(sys.argv)


if __name__ == '__main__':
    sys.exit(main())
