#!/usr/bin/python3
"""J_OS Network Manager — Connections, Per-Process Controls, Ports & Python Servers.

Reads live Linux socket & TCP info (`ss -tunapi`, `ss -tulnp`), distinguishes firewall
rules (`ufw`/`nft`) from listening services, implements honest per-cgroup network
blocking & rate limiting via `/usr/bin/j-os-net-ctl` (`nftables socket cgroupv2`),
and manages user-configured Python servers (`j-os-pyserver`).

Usage:
  network-manager-helper.py [--tab connections|ports|servers]
"""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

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

APP_ID = 'org.jos.NetworkManager'
DATA_DIR = os.path.join(os.environ.get('XDG_DATA_HOME', os.path.expanduser('~/.local/share')), 'j-os')
SERVERS_PATH = os.path.join(DATA_DIR, 'python-servers.json')
SERVERS_LOG_DIR = os.path.join(DATA_DIR, 'servers')
AUTOSTART_DIR = os.path.expanduser('~/.config/autostart')
NET_CTL_BIN = '/usr/bin/j-os-net-ctl'
PYSERVER_BIN = '/usr/bin/j-os-pyserver'


def fmt_bytes(n):
    if n is None:
        return 'N/A'
    n = max(0, int(n))
    if n >= 1024 ** 3:
        return f'{n / (1024 ** 3):.2f} GiB'
    if n >= 1024 ** 2:
        return f'{n / (1024 ** 2):.1f} MiB'
    if n >= 1024:
        return f'{n / 1024:.0f} KiB'
    return f'{n} B'


def fmt_rate(bps):
    if bps is None:
        return 'N/A'
    bps = max(0.0, float(bps))
    if bps >= 1024 ** 2:
        return f'{bps / (1024 ** 2):.1f} MB/s'
    if bps >= 1024:
        return f'{bps / 1024:.1f} KB/s'
    return f'{bps:.0f} B/s'


def split_addr_port(raw):
    raw = raw.strip()
    if raw.startswith('['):
        m = re.match(r'^\[([^\]]+)\]:(.*)$', raw)
        if m:
            return m.group(1), m.group(2)
    idx = raw.rfind(':')
    if idx != -1:
        return raw[:idx], raw[idx + 1:]
    return raw, '*'


def read_rel_cgroup(pid):
    try:
        with open(f'/proc/{pid}/cgroup', 'r', encoding='utf-8') as fh:
            for ln in fh:
                if '::' in ln:
                    return ln.split('::', 1)[1].strip().lstrip('/')
    except OSError:
        pass
    return ''


def is_isolated_app_cgroup(rel_cg):
    base = os.path.basename(rel_cg or '')
    return base.endswith('.scope') and not base.startswith('session-')


def parse_ss_connections():
    """Parse `ss -tunapi` into structured live socket records with real TCP byte counters."""
    try:
        res = subprocess.run(['ss', '-tunapi'], capture_output=True, text=True, timeout=3)
        lines = res.stdout.splitlines()
    except Exception:
        return []

    records = []
    cur = None
    for line in lines[1:]:
        if not line.strip():
            continue
        if line[0].isspace():
            # TCP info line belonging to `cur`
            if cur is not None:
                m_sent = re.search(r'bytes_sent:(\d+)', line) or re.search(r'bytes_acked:(\d+)', line)
                m_recv = re.search(r'bytes_received:(\d+)', line)
                if m_sent:
                    cur['bytes_sent'] = int(m_sent.group(1))
                if m_recv:
                    cur['bytes_recv'] = int(m_recv.group(1))
                cur['tcp_info'] = line.strip()
            continue

        parts = line.split(None, 6)
        if len(parts) < 6:
            cur = None
            continue
        proto, state, _rq, _sq, local_raw, remote_raw = parts[:6]
        proc_col = parts[6] if len(parts) > 6 else ''
        laddr, lport = split_addr_port(local_raw)
        raddr, rport = split_addr_port(remote_raw)
        m_proc = re.search(r'\("([^"]+)",pid=(\d+)', proc_col)
        pname = m_proc.group(1) if m_proc else '(system/kernel)'
        pid = int(m_proc.group(2)) if m_proc else 0
        cur = {
            'proto': proto.upper(),
            'state': state,
            'local_addr': laddr,
            'local_port': lport,
            'remote_addr': raddr,
            'remote_port': rport,
            'proc_name': pname,
            'app_name': pname,
            'pid': pid,
            'bytes_sent': None,
            'bytes_recv': None,
            'up_bps': None,
            'down_bps': None,
            'tcp_info': '',
            'cgroup': read_rel_cgroup(pid) if pid else '',
            'key': f'{proto}:{laddr}:{lport}->{raddr}:{rport}:{pid}',
        }
        records.append(cur)
    return records


def parse_listening_ports():
    """Return ONLY currently open/listening ports from `ss -tulnp`."""
    try:
        res = subprocess.run(['ss', '-tulnp'], capture_output=True, text=True, timeout=3)
        lines = res.stdout.splitlines()
    except Exception:
        return []
    out = []
    for line in lines[1:]:
        parts = line.split(None, 6)
        if len(parts) < 6:
            continue
        proto, state, _rq, _sq, local_raw, _peer = parts[:6]
        proc_col = parts[6] if len(parts) > 6 else ''
        laddr, lport = split_addr_port(local_raw)
        m_proc = re.search(r'\("([^"]+)",pid=(\d+)', proc_col)
        pname = m_proc.group(1) if m_proc else '(root/system)'
        pid = int(m_proc.group(2)) if m_proc else 0
        out.append({
            'proto': proto.upper(),
            'state': state,
            'addr': laddr,
            'port': lport,
            'proc': pname,
            'pid': pid,
        })
    out.sort(key=lambda x: (int(x['port']) if x['port'].isdigit() else 99999, x['proto']))
    return out


def load_servers():
    try:
        if os.path.isfile(SERVERS_PATH):
            with open(SERVERS_PATH, 'r', encoding='utf-8') as fh:
                return json.load(fh)
    except Exception:
        pass
    return []


def save_servers(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SERVERS_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(items, fh, indent=2)
    os.replace(tmp, SERVERS_PATH)


def is_pid_running(pid):
    if not pid or pid <= 1:
        return False
    try:
        p = psutil.Process(int(pid))
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


class NetworkManagerApp(Adw.Application):
    def __init__(self, initial_tab='connections'):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.initial_tab = initial_tab
        self.settings = load_jos_settings()
        self.win = None
        self.stack = None
        self.toast_overlay = None
        self._prev_bytes = {}  # key -> (sent, recv, ts)
        self._loading = False
        self._connections = []
        self._listening = []
        self._search_text = ''
        self._active_popover = None
        self.servers = load_servers()

    def do_command_line(self, command_line):
        args = command_line.get_arguments()
        for i, a in enumerate(args[1:], 1):
            if a == '--tab' and i + 1 < len(args):
                self.initial_tab = args[i + 1].strip().lower()
            elif a.startswith('--tab='):
                self.initial_tab = a.split('=', 1)[1].strip().lower()
            elif a in ('connections', 'ports', 'servers'):
                self.initial_tab = a
        self.activate()
        return 0

    def do_activate(self):
        if self.win:
            if self.stack and self.initial_tab in ('connections', 'ports', 'servers'):
                self.stack.set_visible_child_name(self.initial_tab)
            self._trigger_refresh()
            self.win.present()
            return

        install_live_theme(self.settings)

        self.win = Adw.ApplicationWindow(
            application=self,
            title='J_OS Network Manager',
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

        ref_btn = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Refresh')
        ref_btn.connect('clicked', lambda _b: self._trigger_refresh())
        header.pack_end(ref_btn)
        toolbar.add_top_bar(header)

        self.stack.add_titled_with_icon(self._build_connections_tab(), 'connections', 'Connections', 'network-transmit-receive-symbolic')
        self.stack.add_titled_with_icon(self._build_ports_tab(), 'ports', 'Ports & Firewall', 'security-high-symbolic')
        self.stack.add_titled_with_icon(self._build_servers_tab(), 'servers', 'Python Servers', 'network-server-symbolic')
        if self.initial_tab in ('connections', 'ports', 'servers'):
            self.stack.set_visible_child_name(self.initial_tab)

        toolbar.set_content(self.stack)
        self.toast_overlay.set_child(toolbar)
        self.win.set_content(self.toast_overlay)

        self._trigger_refresh()
        GLib.timeout_add_seconds(3, self._periodic_refresh)
        self.win.present()

    def toast(self, msg):
        if self.toast_overlay:
            self.toast_overlay.add_toast(Adw.Toast(title=escape_markup(msg), timeout=4))

    def _periodic_refresh(self):
        if not self.win:
            return False
        self._trigger_refresh()
        return True

    def _run_net_ctl(self, args, ok_msg):
        def worker():
            try:
                res = subprocess.run(['pkexec', NET_CTL_BIN, *args], capture_output=True, text=True, timeout=60)
            except Exception as exc:
                GLib.idle_add(self.toast, f'Network control failed: {str(exc)[:140]}')
                return
            if res.returncode == 0:
                GLib.idle_add(self.toast, ok_msg)
                GLib.idle_add(self._trigger_refresh)
            else:
                err = (res.stderr or res.stdout or 'Authentication cancelled').strip()
                GLib.idle_add(self.toast, f'Network control failed: {err[:140]}')

        threading.Thread(target=worker, daemon=True).start()

    # -----------------------------------------------------------------------
    # Tab 1: Active Process Network Connections & Per-Cgroup Controls
    # -----------------------------------------------------------------------
    def _build_connections_tab(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       margin_top=12, margin_bottom=12, margin_start=14, margin_end=14)

        info_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        info_box.add_css_class('jos-panel')
        self.net_summary_lbl = Gtk.Label(
            label='Live sockets via Linux ss -tunapi  •  Per-app blocking & bandwidth limits use nftables socket cgroupv2 on isolated app scopes (pkexec).',
            xalign=0, wrap=True, hexpand=True,
        )
        clear_rules_b = Gtk.Button(label='Restore All Blocked/Limited Apps', valign=Gtk.Align.CENTER)
        clear_rules_b.connect('clicked', self._confirm_flush_rules)
        info_box.append(self.net_summary_lbl)
        info_box.append(clear_rules_b)
        root.append(info_box)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.conn_search = Gtk.SearchEntry(placeholder_text='Filter by process, PID, IP address, port, or protocol…', hexpand=True)
        self.conn_search.connect('search-changed', lambda e: (setattr(self, '_search_text', e.get_text().strip().lower()), self._render_connections()))
        bar.append(self.conn_search)
        hint = Gtk.Label(label='Right-click any row for block / pause / limit controls')
        hint.add_css_class('jos-badge')
        bar.append(hint)
        root.append(bar)

        self.conn_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.conn_list.add_css_class('boxed-list')
        root.append(Gtk.ScrolledWindow(child=self.conn_list, vexpand=True, hexpand=True))
        return root

    def _confirm_flush_rules(self, *_):
        dlg = Adw.AlertDialog(
            heading='Restore All App Network Rules?',
            body='Removes the dedicated J_OS nftables table (`inet jos_netctl`), restoring full network access and clearing all per-app bandwidth limits.',
        )
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('flush', 'Restore All')
        dlg.set_response_appearance('flush', Adw.ResponseAppearance.SUGGESTED)
        dlg.connect('response', lambda _d, r: self._run_net_ctl(['flush-all'], 'Cleared all J_OS per-app network rules.') if r == 'flush' else None)
        dlg.present(self.win)

    def _trigger_refresh(self):
        if self._loading or not self.win:
            return
        self._loading = True

        def worker():
            now = time.monotonic()
            conns = parse_ss_connections()
            active_keys = set()
            for c in conns:
                active_keys.add(c['key'])
                prev = self._prev_bytes.get(c['key'])
                if prev and c['bytes_sent'] is not None and c['bytes_recv'] is not None:
                    dt = now - prev[2]
                    if dt >= 0.2:
                        c['up_bps'] = max(0.0, (c['bytes_sent'] - prev[0]) / dt)
                        c['down_bps'] = max(0.0, (c['bytes_recv'] - prev[1]) / dt)
                if c['bytes_sent'] is not None and c['bytes_recv'] is not None:
                    self._prev_bytes[c['key']] = (c['bytes_sent'], c['bytes_recv'], now)
            # Prune closed socket keys so _prev_bytes never grows unboundedly
            for k in list(self._prev_bytes.keys()):
                if k not in active_keys:
                    del self._prev_bytes[k]
            listening = parse_listening_ports()
            GLib.idle_add(self._apply_net_snapshot, conns, listening)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_net_snapshot(self, conns, listening):
        self._loading = False
        if not self.win:
            return False
        self._connections = conns
        self._listening = listening
        self._render_connections()
        self._render_ports()
        self._render_servers()
        return False

    def _render_connections(self):
        if not getattr(self, 'conn_list', None):
            return
        if self._active_popover and self._active_popover.get_visible():
            return
        while (c := self.conn_list.get_first_child()) is not None:
            self.conn_list.remove(c)
        q = self._search_text
        shown = []
        for c in self._connections:
            if c['state'] == 'LISTEN':
                continue
            blob = f"{c['proc_name']} {c['pid']} {c['proto']} {c['local_addr']}:{c['local_port']} {c['remote_addr']}:{c['remote_port']} {c['state']}".lower()
            if not q or q in blob:
                shown.append(c)

        self.net_summary_lbl.set_text(
            f"Active Connections: {len(shown)}   •   Listening Ports: {len(self._listening)}   •   "
            f"TCP byte counters from Linux kernel tcp_info; UDP counters shown as N/A when unexposed."
        )

        if not shown:
            self.conn_list.append(Adw.ActionRow(title='No active network connections match filter'))
            return

        for c in shown[:90]:
            total = (c['bytes_sent'] + c['bytes_recv']) if (c['bytes_sent'] is not None and c['bytes_recv'] is not None) else None
            title = f"{c['proc_name']} (PID {c['pid'] or '?'})  •  {c['proto']} {c['state']}"
            sub = (
                f"{c['local_addr']}:{c['local_port']}  →  {c['remote_addr']}:{c['remote_port']}   |   "
                f"↑ {fmt_rate(c['up_bps'])}  ↓ {fmt_rate(c['down_bps'])}  •  Total: {fmt_bytes(total)}"
            )
            row = Adw.ActionRow(title=escape_markup(title), subtitle=escape_markup(sub))
            menu_btn = Gtk.Button(icon_name='view-more-symbolic', valign=Gtk.Align.CENTER, tooltip_text='Network actions')
            menu_btn.connect('clicked', lambda b, rec=c: self._show_conn_popover(b, rec))
            row.add_suffix(menu_btn)
            click = Gtk.GestureClick(button=3)
            click.connect('pressed', lambda _g, _n, _x, _y, w=row, rec=c: self._show_conn_popover(w, rec))
            row.add_controller(click)
            self.conn_list.append(row)

    def _show_conn_popover(self, anchor, rec):
        if self._active_popover:
            try:
                self._active_popover.popdown()
            except Exception:
                pass
        pop = Gtk.Popover()
        pop.set_parent(anchor)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        isolated = is_isolated_app_cgroup(rec['cgroup'])

        def add_item(label, cb, destructive=False, sensitive=True):
            b = Gtk.Button(label=label, halign=Gtk.Align.FILL)
            b.add_css_class('flat')
            if destructive:
                b.add_css_class('destructive-action')
            b.set_sensitive(sensitive)
            b.connect('clicked', lambda _btn: (pop.popdown(), cb()))
            box.append(b)

        add_item('Inspect Active Connections for PID', lambda: self._inspect_pid_connections(rec))
        box.append(Gtk.Separator())
        add_item('Pause / Block Application Network (cgroupv2)…',
                 lambda: self._confirm_block_app(rec), destructive=True, sensitive=isolated)
        add_item('Resume / Restore Application Network',
                 lambda: self._run_net_ctl(['unblock-cgroup', rec['cgroup']], f"Restored network for {rec['proc_name']}"),
                 sensitive=isolated)
        add_item('Set Upload / Download Bandwidth Limit…',
                 lambda: self._open_bandwidth_dialog(rec), sensitive=isolated)
        add_item('Clear Bandwidth Limit & Rules',
                 lambda: self._run_net_ctl(['clear-cgroup', rec['cgroup']], f"Cleared limits for {rec['proc_name']}"),
                 sensitive=isolated)

        if not isolated:
            note = Gtk.Label(
                label='Per-app nftables controls require an isolated systemd .scope cgroup\n'
                      f"(PID {rec['pid']} is in: {rec['cgroup'] or 'root/unknown'})",
                xalign=0, wrap=True,
            )
            note.add_css_class('jos-sev-warn')
            box.append(note)

        pop.set_child(box)

        def _on_pop_closed(p):
            if self._active_popover is p:
                self._active_popover = None
            GLib.idle_add(lambda: (p.unparent(), False)[1])

        pop.connect('closed', _on_pop_closed)
        self._active_popover = pop
        pop.popup()

    def _inspect_pid_connections(self, rec):
        pid = rec['pid']
        same = [c for c in self._connections if c['pid'] == pid]
        lines = [
            f"Process: {rec['proc_name']} (PID {pid})",
            f"Cgroup v2: /{rec['cgroup'] or '(unknown)'}",
            f"Isolated App Scope: {'YES (supports nftables cgroupv2 rules)' if is_isolated_app_cgroup(rec['cgroup']) else 'NO (shared slice)'}",
            f"Active Sockets: {len(same)}",
            '',
        ]
        for c in same:
            lines.append(
                f"  [{c['proto']} {c['state']}] {c['local_addr']}:{c['local_port']} -> {c['remote_addr']}:{c['remote_port']}\n"
                f"    Sent: {fmt_bytes(c['bytes_sent'])}  Recv: {fmt_bytes(c['bytes_recv'])}  {c['tcp_info'][:120]}"
            )
        self._show_info_modal(f"Network Inspector — {rec['proc_name']} (PID {pid})", '\n'.join(lines))

    def _confirm_block_app(self, rec):
        dlg = Adw.AlertDialog(
            heading=f"Block Network for {rec['proc_name']}?",
            body=(
                f"Adds an nftables `socket cgroupv2` drop rule in table `inet jos_netctl` for:\n"
                f"  {rec['cgroup']}\n\n"
                f"Active transfers in this app scope will pause/fail until restored."
            ),
        )
        dlg.add_response('cancel', 'Cancel')
        dlg.add_response('block', 'Block Network')
        dlg.set_response_appearance('block', Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.connect('response', lambda _d, r: self._run_net_ctl(
            ['block-cgroup', rec['cgroup']], f"Blocked network access for {rec['proc_name']}"
        ) if r == 'block' else None)
        dlg.present(self.win)

    def _open_bandwidth_dialog(self, rec):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=440, default_height=310,
                         title=f"Bandwidth Limit — {rec['proc_name']}")
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)
        lbl = Gtk.Label(
            label=f"Apply Linux nftables cgroupv2 rate-limit rules to:\n{rec['cgroup']}\n(0 = unlimited)",
            xalign=0, wrap=True,
        )
        grp = Adw.PreferencesGroup()
        up_row = Adw.SpinRow(title='Upload Limit (KB/s)', adjustment=Gtk.Adjustment(lower=0, upper=1000000, step_increment=50, value=500))
        dn_row = Adw.SpinRow(title='Download Limit (KB/s)', adjustment=Gtk.Adjustment(lower=0, upper=1000000, step_increment=50, value=1000))
        grp.add(up_row)
        grp.add(dn_row)
        box.append(lbl)
        box.append(grp)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda _b: dlg.close())
        ab = Gtk.Button(label='Apply Limit')
        ab.add_css_class('suggested-action')

        def on_apply(_b):
            up = int(up_row.get_value())
            dn = int(dn_row.get_value())
            dlg.close()
            self._run_net_ctl(
                ['limit-cgroup', rec['cgroup'], str(up), str(dn)],
                f"Applied bandwidth limit to {rec['proc_name']} (↑{up} KB/s, ↓{dn} KB/s)",
            )

        ab.connect('clicked', on_apply)
        btns.append(cb)
        btns.append(ab)
        box.append(btns)
        tb.set_content(box)
        dlg.set_content(tb)
        dlg.present()

    # -----------------------------------------------------------------------
    # Tab 2: Listening Ports & Firewall Management
    # -----------------------------------------------------------------------
    def _build_ports_tab(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)

        note = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        note.add_css_class('jos-panel')
        nt = Gtk.Label(label='LISTENING SERVICES vs FIREWALL PORTS', xalign=0)
        nt.add_css_class('jos-title')
        nb = Gtk.Label(
            label=(
                'Only currently open/listening sockets are shown below to avoid clutter. '
                'Opening a firewall port (UFW/nftables) allows inbound traffic through the firewall, '
                'while starting a listening service (such as a Python Server) actually binds and serves a port.'
            ),
            xalign=0, wrap=True,
        )
        note.append(nt)
        note.append(nb)
        root.append(note)

        # Primary 4 Port Management buttons — EACH opens an interactive GUI AND has a right-click menu!
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, homogeneous=True)
        btn_specs = [
            ('Open Port', self._open_port_dialog, [
                ('Open TCP Port (Firewall)…', lambda: self._open_port_dialog(default_proto='tcp')),
                ('Open UDP Port (Firewall)…', lambda: self._open_port_dialog(default_proto='udp')),
                ('View Current Firewall Rules (UFW/nft)', self._inspect_firewall_rules),
            ]),
            ('Close Port', self._close_port_dialog, [
                ('Close / Deny Port in Firewall…', lambda: self._close_port_dialog()),
                ('View Current Firewall Rules (UFW/nft)', self._inspect_firewall_rules),
            ]),
            ('Inspect Port', self._inspect_port_dialog, [
                ('Inspect Specific Port Number…', lambda: self._inspect_port_dialog()),
                ('Inspect UFW & J_OS nftables Rules', self._inspect_firewall_rules),
            ]),
            ('Create Python Server', self._create_server_dialog, [
                ('Create Static HTTP File Server…', lambda: self._create_server_dialog('static')),
                ('Create JSON API Dev Server…', lambda: self._create_server_dialog('json-api')),
                ('Create HTTPS Self-Signed Dev Server…', lambda: self._create_server_dialog('https-static')),
                ('Open Python Servers Tab', lambda: self.stack.set_visible_child_name('servers')),
            ]),
        ]
        for label, cb, rclick_items in btn_specs:
            b = Gtk.Button(label=label)
            if label == 'Create Python Server':
                b.add_css_class('suggested-action')
            b.connect('clicked', lambda _btn, fn=cb: fn())
            self._attach_button_rclick(b, rclick_items)
            actions.append(b)
        root.append(actions)

        self.ports_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.ports_list.add_css_class('boxed-list')
        root.append(Gtk.ScrolledWindow(child=self.ports_list, vexpand=True, hexpand=True))
        return root

    def _attach_button_rclick(self, btn, items):
        click = Gtk.GestureClick(button=3)

        def on_press(_g, _n, _x, _y):
            pop = Gtk.Popover()
            pop.set_parent(btn)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                          margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
            for lbl, fn in items:
                mb = Gtk.Button(label=lbl, halign=Gtk.Align.FILL)
                mb.add_css_class('flat')
                mb.connect('clicked', lambda _b, f=fn, p=pop: (p.popdown(), f()))
                box.append(mb)
            pop.set_child(box)
            pop.connect('closed', lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
            pop.popup()

        click.connect('pressed', on_press)
        btn.add_controller(click)

    def _render_ports(self):
        if not getattr(self, 'ports_list', None):
            return
        while (c := self.ports_list.get_first_child()) is not None:
            self.ports_list.remove(c)
        if not self._listening:
            self.ports_list.append(Adw.ActionRow(title='No listening sockets detected'))
            return
        for p in self._listening:
            title = f"Port {p['port']} / {p['proto']}   •   Listening Service: {p['proc']} (PID {p['pid'] or 'root'})"
            sub = f"Bind Address: {p['addr']}  •  Socket State: {p['state']}"
            row = Adw.ActionRow(title=escape_markup(title), subtitle=escape_markup(sub))
            insp = Gtk.Button(label='Inspect', valign=Gtk.Align.CENTER)
            insp.connect('clicked', lambda _b, port=p['port']: self._inspect_port_number(port))
            close_b = Gtk.Button(label='Close…', valign=Gtk.Align.CENTER)
            close_b.connect('clicked', lambda _b, port=p['port'], pr=p['proto'].lower(): self._close_port_dialog(port, pr))
            row.add_suffix(insp)
            row.add_suffix(close_b)
            self.ports_list.append(row)

    def _inspect_firewall_rules(self):
        def worker():
            try:
                res = subprocess.run(['pkexec', NET_CTL_BIN, 'firewall-status'], capture_output=True, text=True, timeout=60)
            except Exception as exc:
                GLib.idle_add(self.toast, f'Firewall inspection failed: {exc}')
                return
            if res.returncode == 0:
                try:
                    data = json.loads(res.stdout)
                    body = f"=== UFW Firewall Rules ===\n{data.get('ufw', '')}\n\n=== J_OS nftables (inet jos_netctl) ===\n{data.get('jos_nft', '')}"
                except Exception:
                    body = res.stdout
                GLib.idle_add(self._show_info_modal, 'Firewall & J_OS Net Rules', body)
            else:
                GLib.idle_add(self.toast, f'Firewall inspection cancelled or failed: {res.stderr.strip()}')

        threading.Thread(target=worker, daemon=True).start()

    def _open_port_dialog(self, default_proto='tcp'):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=480, default_height=380, title='Open Firewall Port')
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)

        warn = Gtk.Label(
            label='Note: Opening a firewall port permits inbound packets through UFW. '
                  'It does NOT start a listening service — use "Create Python Server" if you want a service listening on this port.',
            xalign=0, wrap=True,
        )
        warn.add_css_class('jos-muted')
        box.append(warn)

        grp = Adw.PreferencesGroup()
        port_row = Adw.SpinRow(title='Port Number (1–65535)', adjustment=Gtk.Adjustment(lower=1, upper=65535, step_increment=1, value=8080))
        proto_opts = ['tcp', 'udp', 'both']
        proto_row = Adw.ComboRow(title='Protocol', model=Gtk.StringList.new(['TCP', 'UDP', 'Both (TCP + UDP)']))
        proto_row.set_selected(proto_opts.index(default_proto) if default_proto in proto_opts else 0)
        scope_opts = ['lan', 'local', 'any']
        scope_row = Adw.ComboRow(title='Allowed Source Scope', model=Gtk.StringList.new(['Local LAN (192.168.0.0/16)', 'Localhost (lo only)', 'Any interface']))
        grp.add(port_row)
        grp.add(proto_row)
        grp.add(scope_row)
        box.append(grp)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda _b: dlg.close())
        ab = Gtk.Button(label='Open Firewall Port')
        ab.add_css_class('suggested-action')

        def on_apply(_b):
            port = int(port_row.get_value())
            proto = proto_opts[proto_row.get_selected()]
            scope = scope_opts[scope_row.get_selected()]
            dlg.close()
            self._run_net_ctl(['open-port', str(port), proto, scope], f'Opened firewall port {port}/{proto} ({scope})')

        ab.connect('clicked', on_apply)
        btns.append(cb)
        btns.append(ab)
        box.append(btns)
        tb.set_content(box)
        dlg.set_content(tb)
        dlg.present()

    def _close_port_dialog(self, default_port='8080', default_proto='tcp'):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=500, default_height=390, title='Close Port / Stop Listener')
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)

        grp = Adw.PreferencesGroup()
        p_val = int(default_port) if str(default_port).isdigit() else 8080
        port_row = Adw.SpinRow(title='Port Number', adjustment=Gtk.Adjustment(lower=1, upper=65535, step_increment=1, value=p_val))
        proto_opts = ['tcp', 'udp', 'both']
        proto_row = Adw.ComboRow(title='Protocol', model=Gtk.StringList.new(['TCP', 'UDP', 'Both']))
        if default_proto in proto_opts:
            proto_row.set_selected(proto_opts.index(default_proto))
        grp.add(port_row)
        grp.add(proto_row)
        box.append(grp)

        status_lbl = Gtk.Label(label='', xalign=0, wrap=True)
        status_lbl.add_css_class('jos-mono')
        box.append(status_lbl)

        def refresh_match(*_):
            pstr = str(int(port_row.get_value()))
            matches = [x for x in self._listening if x['port'] == pstr]
            if matches:
                desc = ', '.join(f"{m['proc']} (PID {m['pid']}, {m['addr']})" for m in matches)
                status_lbl.set_text(f'Active listener(s) on port {pstr}: {desc}')
            else:
                status_lbl.set_text(f'No active listening process currently bound on port {pstr}.')

        port_row.connect('notify::value', refresh_match)
        refresh_match()

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda _b: dlg.close())
        fw_b = Gtk.Button(label='Block Port in UFW Firewall')
        fw_b.add_css_class('destructive-action')

        def on_fw(_b):
            port = int(port_row.get_value())
            proto = proto_opts[proto_row.get_selected()]
            dlg.close()
            self._run_net_ctl(['close-port', str(port), proto], f'Closed/denied firewall port {port}/{proto}')

        fw_b.connect('clicked', on_fw)
        btns.append(cb)
        btns.append(fw_b)
        box.append(btns)
        tb.set_content(box)
        dlg.set_content(tb)
        dlg.present()

    def _inspect_port_dialog(self):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=380, default_height=190, title='Inspect Port')
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)
        grp = Adw.PreferencesGroup()
        port_row = Adw.SpinRow(title='Port Number', adjustment=Gtk.Adjustment(lower=1, upper=65535, step_increment=1, value=8080))
        grp.add(port_row)
        box.append(grp)
        go = Gtk.Button(label='Inspect Port', halign=Gtk.Align.END)
        go.add_css_class('suggested-action')
        go.connect('clicked', lambda _b: (dlg.close(), self._inspect_port_number(str(int(port_row.get_value())))))
        box.append(go)
        tb.set_content(box)
        dlg.set_content(tb)
        dlg.present()

    def _inspect_port_number(self, port_str):
        listeners = [x for x in self._listening if x['port'] == str(port_str)]
        conns = [c for c in self._connections if c['local_port'] == str(port_str) or c['remote_port'] == str(port_str)]
        lines = [f'=== Port {port_str} Inspection ===\n', f'Listening Sockets ({len(listeners)}):']
        if not listeners:
            lines.append('  None — no service is currently listening on this port.')
        for l in listeners:
            cmd = ''
            if l['pid']:
                try:
                    cmd = ' '.join(psutil.Process(l['pid']).cmdline())
                except Exception:
                    cmd = '(permission denied)'
            lines.append(f"  {l['proto']} {l['addr']}:{l['port']}  —  {l['proc']} (PID {l['pid']})\n    Cmd: {cmd}")
        lines.append(f'\nActive Connections Using Port {port_str} ({len(conns)}):')
        for c in conns[:30]:
            lines.append(f"  [{c['proto']} {c['state']}] {c['local_addr']}:{c['local_port']} -> {c['remote_addr']}:{c['remote_port']} ({c['proc_name']} PID {c['pid']})")
        self._show_info_modal(f'Port {port_str} Details', '\n'.join(lines))

    # -----------------------------------------------------------------------
    # Tab 3: Managed Python Servers
    # -----------------------------------------------------------------------
    def _build_servers_tab(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_top=14, margin_bottom=14, margin_start=14, margin_end=14)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        lbl = Gtk.Label(label='Managed Python servers run under your user account (no root required).', xalign=0, hexpand=True, wrap=True)
        lbl.add_css_class('jos-muted')
        add_btn = Gtk.Button(label='+ Create Python Server')
        add_btn.add_css_class('suggested-action')
        add_btn.connect('clicked', lambda _b: self._create_server_dialog())
        top.append(lbl)
        top.append(add_btn)
        root.append(top)

        self.servers_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.servers_list.add_css_class('boxed-list')
        root.append(Gtk.ScrolledWindow(child=self.servers_list, vexpand=True, hexpand=True))
        self._render_servers()
        return root

    def _render_servers(self):
        if not getattr(self, 'servers_list', None):
            return
        while (c := self.servers_list.get_first_child()) is not None:
            self.servers_list.remove(c)
        if not self.servers:
            self.servers_list.append(Adw.ActionRow(
                title='No Python servers configured yet',
                subtitle='Click "+ Create Python Server" to launch a static HTTP, JSON API, or HTTPS dev server',
            ))
            return
        for srv in self.servers:
            running = is_pid_running(srv.get('pid'))
            proto = 'https' if srv['type'] == 'https-static' else 'http'
            url = f"{proto}://{srv['bind']}:{srv['port']}"
            status = f"RUNNING (PID {srv['pid']})" if running else 'STOPPED'
            row = Adw.ActionRow(
                title=escape_markup(f"{srv['name']}  —  {status}"),
                subtitle=escape_markup(f"{url}  •  Type: {srv['type']}  •  Dir: {srv['dir']}  •  Autostart: {'Yes' if srv.get('autostart') else 'No'}"),
            )
            btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, valign=Gtk.Align.CENTER)
            if running:
                stop_b = Gtk.Button(label='Stop')
                stop_b.add_css_class('destructive-action')
                stop_b.connect('clicked', lambda _b, s=srv: self._stop_server(s))
                rest_b = Gtk.Button(label='Restart')
                rest_b.connect('clicked', lambda _b, s=srv: self._restart_server(s))
                open_b = Gtk.Button(label='Open', tooltip_text=url)
                open_b.connect('clicked', lambda _b, u=url: subprocess.Popen(['xdg-open', u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                btns.append(open_b)
                btns.append(rest_b)
                btns.append(stop_b)
            else:
                start_b = Gtk.Button(label='Start')
                start_b.add_css_class('suggested-action')
                start_b.connect('clicked', lambda _b, s=srv: self._start_server(s))
                btns.append(start_b)
            log_b = Gtk.Button(label='Logs')
            log_b.connect('clicked', lambda _b, s=srv: self._view_server_logs(s))
            del_b = Gtk.Button(icon_name='user-trash-symbolic', tooltip_text='Delete server config')
            del_b.connect('clicked', lambda _b, s=srv: self._delete_server(s))
            btns.append(log_b)
            btns.append(del_b)
            row.add_suffix(btns)
            self.servers_list.append(row)

    def _create_server_dialog(self, default_type='static'):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=520, default_height=540, title='Create Python Server')
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        tb.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=16, margin_start=16, margin_end=16)

        grp = Adw.PreferencesGroup(title='Server Configuration')
        name_row = Adw.EntryRow(title='Server Name')
        name_row.set_text(f'Dev Server {len(self.servers) + 1}')

        type_keys = ['static', 'json-api', 'https-static']
        type_row = Adw.ComboRow(
            title='Server Type',
            model=Gtk.StringList.new(['Static HTTP File Server', 'JSON API / Echo Server', 'HTTPS Self-Signed Static Server']),
        )
        type_row.set_selected(type_keys.index(default_type) if default_type in type_keys else 0)

        bind_row = Adw.EntryRow(title='Bind Address (127.0.0.1 = local only, 0.0.0.0 = LAN)')
        bind_row.set_text('127.0.0.1')

        port_row = Adw.SpinRow(title='Port', adjustment=Gtk.Adjustment(lower=1024, upper=65535, step_increment=1, value=8080 + len(self.servers)))
        dir_row = Adw.EntryRow(title='Working Directory')
        dir_row.set_text(os.path.expanduser('~'))
        browse_b = Gtk.Button(label='Browse…', valign=Gtk.Align.CENTER)

        def on_browse(_b):
            fd = Gtk.FileDialog(title='Select Server Directory')
            def done(d, res):
                try:
                    f = d.select_folder_finish(res)
                    if f and f.get_path():
                        dir_row.set_text(f.get_path())
                except Exception:
                    pass
            fd.select_folder(dlg, None, done)

        browse_b.connect('clicked', on_browse)
        dir_row.add_suffix(browse_b)

        start_now_row = Adw.SwitchRow(title='Start Server Immediately', active=True)
        autostart_row = Adw.SwitchRow(title='Autostart on Login (XDG user autostart)', active=False)
        log_row = Adw.SwitchRow(title='Enable Request Access Logging', subtitle=f'Logs saved under {SERVERS_LOG_DIR}', active=True)

        for r in (name_row, type_row, bind_row, port_row, dir_row, start_now_row, autostart_row, log_row):
            grp.add(r)
        box.append(grp)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cb = Gtk.Button(label='Cancel')
        cb.connect('clicked', lambda _b: dlg.close())
        ok_b = Gtk.Button(label='Create Server')
        ok_b.add_css_class('suggested-action')

        def on_create(_b):
            sid = uuid.uuid4().hex[:8]
            name = name_row.get_text().strip() or f'Server-{sid}'
            stype = type_keys[type_row.get_selected()]
            bind = bind_row.get_text().strip() or '127.0.0.1'
            port = int(port_row.get_value())
            sdir = os.path.abspath(os.path.expanduser(dir_row.get_text().strip() or '~'))
            if not os.path.isdir(sdir):
                self.toast(f'Directory does not exist: {sdir}')
                return
            os.makedirs(SERVERS_LOG_DIR, exist_ok=True)
            log_path = os.path.join(SERVERS_LOG_DIR, f'server-{sid}.log')
            srv = {
                'id': sid,
                'name': name,
                'type': stype,
                'bind': bind,
                'port': port,
                'dir': sdir,
                'log': log_path,
                'quiet': not log_row.get_active(),
                'autostart': autostart_row.get_active(),
                'pid': 0,
            }
            self.servers.append(srv)
            self._sync_autostart(srv)
            save_servers(self.servers)
            dlg.close()
            if start_now_row.get_active():
                self._start_server(srv)
            self.stack.set_visible_child_name('servers')
            self._render_servers()

        ok_b.connect('clicked', on_create)
        btns.append(cb)
        btns.append(ok_b)
        box.append(btns)
        tb.set_content(Gtk.ScrolledWindow(child=box))
        dlg.set_content(tb)
        dlg.present()

    def _server_cmd(self, srv):
        cmd = [PYSERVER_BIN, '--type', srv['type'], '--bind', srv['bind'], '--port', str(srv['port']), '--dir', srv['dir'], '--log', srv['log']]
        if srv.get('quiet'):
            cmd.append('--quiet')
        return cmd

    def _sync_autostart(self, srv):
        os.makedirs(AUTOSTART_DIR, exist_ok=True)
        path = os.path.join(AUTOSTART_DIR, f"jos-pyserver-{srv['id']}.desktop")
        if srv.get('autostart'):
            def _esc_desktop_arg(a):
                s = str(a).replace('\r', '').replace('\n', '').replace('%', '%%')
                if any(ch in s for ch in ' \t"\\$`'):
                    s = '"' + s.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$').replace('`', '\\`') + '"'
                return s
            cmd_str = ' '.join(_esc_desktop_arg(a) for a in self._server_cmd(srv))
            safe_name = str(srv['name']).replace('\r', ' ').replace('\n', ' ').strip()
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(f"[Desktop Entry]\nType=Application\nName=J_OS Python Server ({safe_name})\nExec={cmd_str}\nX-GNOME-Autostart-enabled=true\n")
        elif os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _restart_server(self, srv):
        old_pid = srv.get('pid')
        self._stop_server(srv)

        def _wait_and_start():
            deadline = time.monotonic() + 2.5
            while old_pid and is_pid_running(old_pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            GLib.idle_add(self._start_server, srv)

        threading.Thread(target=_wait_and_start, daemon=True).start()

    def _start_server(self, srv):
        if is_pid_running(srv.get('pid')):
            self.toast(f"{srv['name']} is already running.")
            return
        try:
            proc = subprocess.Popen(
                self._server_cmd(srv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            srv['pid'] = proc.pid
            save_servers(self.servers)
            self.toast(f"Started {srv['name']} on {srv['bind']}:{srv['port']} (PID {proc.pid})")
            self._render_servers()
            self._trigger_refresh()
        except Exception as exc:
            self.toast(f"Failed to start {srv['name']}: {exc}")

    def _stop_server(self, srv):
        pid = srv.get('pid')
        if is_pid_running(pid):
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass
        srv['pid'] = 0
        save_servers(self.servers)
        self.toast(f"Stopped {srv['name']}")
        self._render_servers()
        self._trigger_refresh()

    def _delete_server(self, srv):
        self._stop_server(srv)
        srv['autostart'] = False
        self._sync_autostart(srv)
        self.servers = [s for s in self.servers if s['id'] != srv['id']]
        save_servers(self.servers)
        self.toast(f"Deleted {srv['name']}")
        self._render_servers()

    def _view_server_logs(self, srv):
        path = srv.get('log', '')
        text = '(No log file yet)'
        if path and os.path.isfile(path):
            try:
                with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                    text = fh.read()[-32768:] or '(Log file is empty)'
            except OSError as exc:
                text = f'Could not read log: {exc}'
        self._show_info_modal(f"Logs — {srv['name']}", text)

    def _show_info_modal(self, title, body):
        dlg = Adw.Window(transient_for=self.win, modal=True, default_width=680, default_height=500, title=title)
        dlg.add_css_class('jos-app')
        tb = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        copy_b = Gtk.Button(label='Copy')
        copy_b.connect('clicked', lambda _b: (
            Gdk.Display.get_default().get_clipboard().set(body),
            self.toast('Copied to clipboard'),
        ))
        hb.pack_end(copy_b)
        tb.add_top_bar(hb)
        tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                          left_margin=14, right_margin=14, top_margin=12, bottom_margin=12)
        tv.get_buffer().set_text(body)
        tb.set_content(Gtk.ScrolledWindow(child=tv))
        dlg.set_content(tb)
        dlg.present()


def main():
    tab = 'connections'
    for i, a in enumerate(sys.argv[1:], 1):
        if a == '--tab' and i + 1 < len(sys.argv):
            tab = sys.argv[i + 1].strip().lower()
    return NetworkManagerApp(tab).run(sys.argv)


if __name__ == '__main__':
    sys.exit(main())
