#!/usr/bin/python3
"""J_OS CPU & Power Tuner (modernized successor to CPU_Freak).

GTK4/Adwaita native J_OS Control Center tool for real Linux cpufreq,
intel_pstate / amd-pstate / acpi-cpufreq, EPP, turbo boost, and power-profiles-daemon.
Uses /usr/bin/j-os-cpu-ctl via pkexec on demand for privileged sysfs writes.
"""

import argparse
import os
import shutil
import subprocess
import sys
import threading

import psutil
import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, GLib, Gtk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jos_theme import escape_markup, install_live_theme, load_jos_settings

CPU_ROOT = '/sys/devices/system/cpu'
INTEL_PSTATE = os.path.join(CPU_ROOT, 'intel_pstate')
AMD_BOOST = os.path.join(CPU_ROOT, 'cpufreq', 'boost')
CTL_BIN = '/usr/bin/j-os-cpu-ctl'


def read_text(path, default=''):
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return fh.read().strip()
    except OSError:
        return default


def read_int(path, default=0):
    val = read_text(path, '')
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def read_cpu_model():
    try:
        with open('/proc/cpuinfo', 'r', encoding='utf-8') as fh:
            for line in fh:
                if line.lower().startswith('model name'):
                    parts = line.split(':', 1)
                    if len(parts) == 2:
                        return ' '.join(parts[1].strip().split())
    except OSError:
        pass
    return 'Unknown CPU'


def read_cpu_temp():
    try:
        temps = psutil.sensors_temperatures() or {}
        for key in ('coretemp', 'k10temp', 'zenpower', 'acpitz', 'x86_pkg_temp'):
            entries = temps.get(key)
            if entries:
                cur = entries[0].current
                if cur is not None:
                    return f'{cur:.0f} °C'
        for entries in temps.values():
            if entries and entries[0].current is not None:
                return f'{entries[0].current:.0f} °C'
    except Exception:
        pass
    return 'N/A'


def list_cores():
    cores = []
    if not os.path.isdir(CPU_ROOT):
        return cores
    for name in os.listdir(CPU_ROOT):
        if name.startswith('cpu') and name[3:].isdigit():
            idx = int(name[3:])
            if os.path.isdir(os.path.join(CPU_ROOT, name, 'cpufreq')):
                cores.append(idx)
    return sorted(cores)


def read_core_snapshot(idx):
    base = os.path.join(CPU_ROOT, f'cpu{idx}', 'cpufreq')
    return {
        'core': idx,
        'cur_mhz': read_int(os.path.join(base, 'scaling_cur_freq')) // 1000,
        'min_mhz': read_int(os.path.join(base, 'scaling_min_freq')) // 1000,
        'max_mhz': read_int(os.path.join(base, 'scaling_max_freq')) // 1000,
        'hw_min_mhz': max(100, read_int(os.path.join(base, 'cpuinfo_min_freq'), 800000) // 1000),
        'hw_max_mhz': max(1000, read_int(os.path.join(base, 'cpuinfo_max_freq'), 3500000) // 1000),
        'governor': read_text(os.path.join(base, 'scaling_governor'), 'unknown'),
        'epp': read_text(os.path.join(base, 'energy_performance_preference'), ''),
    }


def read_turbo_state():
    intel_no_turbo = os.path.join(INTEL_PSTATE, 'no_turbo')
    if os.path.exists(intel_no_turbo):
        return ('intel', read_text(intel_no_turbo, '0') == '0')
    if os.path.exists(AMD_BOOST):
        return ('amd', read_text(AMD_BOOST, '1') == '1')
    return (None, None)


def get_power_profile():
    if not shutil.which('powerprofilesctl'):
        return None
    try:
        cp = subprocess.run(['powerprofilesctl', 'get'], capture_output=True, text=True, timeout=3)
        if cp.returncode == 0:
            return cp.stdout.strip()
    except Exception:
        pass
    return None


class CpuTunerWindow(Adw.ApplicationWindow):
    def __init__(self, app, initial_tab='cores'):
        super().__init__(application=app, title='J_OS CPU & Power Tuner')
        self.set_default_size(860, 680)
        self.add_css_class('jos-app')

        self._settings = load_jos_settings()
        self._theme_provider = install_live_theme(self._settings)
        self._cores = list_cores()
        self._core_widgets = {}
        self._busy = False
        self._timer_id = 0
        self._syncing_controls = False

        # Prime psutil per-cpu percentage baseline
        try:
            psutil.cpu_percent(interval=None, percpu=True)
        except Exception:
            pass

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_content(root)

        header = Adw.HeaderBar()
        self._stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self._stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        reset_btn = Gtk.Button(label='Restore Defaults')
        reset_btn.set_tooltip_text('Restore full hardware CPU frequency limits, default governor, EPP, and Turbo Boost')
        reset_btn.connect('clicked', self._on_reset_defaults)
        header.pack_end(reset_btn)
        root.append(header)

        # Summary telemetry strip
        self._summary_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._summary_box.add_css_class('jos-panel')
        self._summary_box.set_margin_start(12)
        self._summary_box.set_margin_end(12)
        self._summary_box.set_margin_top(10)
        self._summary_box.set_margin_bottom(6)

        model = read_cpu_model()
        driver = read_text(os.path.join(CPU_ROOT, 'cpu0', 'cpufreq', 'scaling_driver'), 'unavailable')
        left_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        title_lbl = Gtk.Label(xalign=0, ellipsize=3)
        title_lbl.set_markup(f'<span weight="bold">{escape_markup(model)}</span>')
        left_col.append(title_lbl)
        self._meta_lbl = Gtk.Label(
            label=f'Driver: {driver}  |  Cores: {len(self._cores)}',
            xalign=0,
        )
        self._meta_lbl.add_css_class('jos-muted')
        left_col.append(self._meta_lbl)
        self._summary_box.append(left_col)

        self._avg_badge = Gtk.Label(label='Avg: -- MHz')
        self._avg_badge.add_css_class('jos-badge')
        self._summary_box.append(self._avg_badge)

        self._temp_badge = Gtk.Label(label='Temp: --')
        self._temp_badge.add_css_class('jos-badge')
        self._summary_box.append(self._temp_badge)

        self._turbo_badge = Gtk.Label(label='Turbo: --')
        self._turbo_badge.add_css_class('jos-badge')
        self._summary_box.append(self._turbo_badge)
        root.append(self._summary_box)

        # Tabs
        self._stack.add_titled_with_icon(
            self._build_cores_tab(), 'cores', 'Per-Core Frequencies', 'speedometer-symbolic'
        )
        self._stack.add_titled_with_icon(
            self._build_profiles_tab(), 'profiles', 'Governors & Power', 'power-profile-performance-symbolic'
        )
        self._stack.set_vexpand(True)
        root.append(self._stack)

        # Status bar
        status_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status_bar.set_margin_start(14)
        status_bar.set_margin_end(14)
        status_bar.set_margin_top(6)
        status_bar.set_margin_bottom(10)
        self._status_lbl = Gtk.Label(label='Ready.', xalign=0, hexpand=True, ellipsize=3)
        self._status_lbl.add_css_class('jos-muted')
        status_bar.append(self._status_lbl)
        root.append(status_bar)

        if initial_tab in ('cores', 'profiles'):
            self._stack.set_visible_child_name(initial_tab)

        self._refresh_telemetry()
        self._timer_id = GLib.timeout_add(1000, self._on_tick)
        self.connect('close-request', self._on_close)

    def _on_close(self, *_args):
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        return False

    def _on_tick(self):
        self._refresh_telemetry()
        return GLib.SOURCE_CONTINUE

    def _set_status(self, msg, severity='muted'):
        self._status_lbl.remove_css_class('jos-muted')
        self._status_lbl.remove_css_class('jos-sev-ok')
        self._status_lbl.remove_css_class('jos-sev-err')
        self._status_lbl.remove_css_class('jos-sev-warn')
        cls = {
            'ok': 'jos-sev-ok',
            'err': 'jos-sev-err',
            'warn': 'jos-sev-warn',
        }.get(severity, 'jos-muted')
        self._status_lbl.add_css_class(cls)
        self._status_lbl.set_text(msg)

    def _run_ctl(self, args, ok_msg):
        if self._busy:
            self._set_status('Another CPU tuning operation is already running…', 'warn')
            return
        if not os.path.exists(CTL_BIN):
            self._set_status(f'Helper {CTL_BIN} is not installed yet.', 'err')
            return
        self._busy = True
        self._set_status('Requesting privilege authentication…', 'warn')

        def _worker():
            cmd = ['pkexec', CTL_BIN] + args
            try:
                cp = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                if cp.returncode == 0:
                    out = (cp.stdout or '').strip() or ok_msg
                    GLib.idle_add(self._finish_ctl, True, out)
                else:
                    err = (cp.stderr or cp.stdout or f'Exit {cp.returncode}').strip()
                    GLib.idle_add(self._finish_ctl, False, err)
            except Exception as exc:
                GLib.idle_add(self._finish_ctl, False, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_ctl(self, success, message):
        self._busy = False
        self._set_status(message, 'ok' if success else 'err')
        self._refresh_telemetry()
        return GLib.SOURCE_REMOVE

    def _build_cores_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(6)
        box.set_margin_bottom(6)

        if not self._cores:
            lbl = Gtk.Label(label='No Linux cpufreq sysfs interface detected on this machine.')
            lbl.add_css_class('jos-sev-warn')
            box.append(lbl)
            return box

        snaps = [read_core_snapshot(i) for i in self._cores]
        hw_min = min(s['hw_min_mhz'] for s in snaps)
        hw_max = max(s['hw_max_mhz'] for s in snaps)
        cur_min = min(s['min_mhz'] for s in snaps) or hw_min
        cur_max = max(s['max_mhz'] for s in snaps) or hw_max

        # All-cores bulk tuner card
        all_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        all_card.add_css_class('jos-panel')

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        t_lbl = Gtk.Label(label='ALL CORES FREQUENCY CAP', xalign=0, hexpand=True)
        t_lbl.add_css_class('jos-title')
        hdr.append(t_lbl)
        apply_all_btn = Gtk.Button(label='Apply to All Cores')
        apply_all_btn.add_css_class('jos-accent-btn')
        apply_all_btn.connect('clicked', self._on_apply_all_freq)
        hdr.append(apply_all_btn)
        all_card.append(hdr)

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        grid.attach(Gtk.Label(label='Min MHz:', xalign=0), 0, 0, 1, 1)
        self._all_min_adj = Gtk.Adjustment(value=cur_min, lower=hw_min, upper=hw_max, step_increment=50, page_increment=100)
        self._all_min_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._all_min_adj, hexpand=True, digits=0)
        self._all_min_lbl = Gtk.Label(label=f'{cur_min} MHz', width_chars=9, xalign=1)
        self._all_min_lbl.add_css_class('jos-mono')
        grid.attach(self._all_min_scale, 1, 0, 1, 1)
        grid.attach(self._all_min_lbl, 2, 0, 1, 1)

        grid.attach(Gtk.Label(label='Max MHz:', xalign=0), 0, 1, 1, 1)
        self._all_max_adj = Gtk.Adjustment(value=cur_max, lower=hw_min, upper=hw_max, step_increment=50, page_increment=100)
        self._all_max_scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._all_max_adj, hexpand=True, digits=0)
        self._all_max_lbl = Gtk.Label(label=f'{cur_max} MHz', width_chars=9, xalign=1)
        self._all_max_lbl.add_css_class('jos-mono')
        grid.attach(self._all_max_scale, 1, 1, 1, 1)
        grid.attach(self._all_max_lbl, 2, 1, 1, 1)

        def _sync_min(_adj):
            lo = int(self._all_min_adj.get_value())
            hi = int(self._all_max_adj.get_value())
            if lo > hi:
                self._all_max_adj.set_value(lo)
            self._all_min_lbl.set_text(f'{lo} MHz')

        def _sync_max(_adj):
            lo = int(self._all_min_adj.get_value())
            hi = int(self._all_max_adj.get_value())
            if hi < lo:
                self._all_min_adj.set_value(hi)
            self._all_max_lbl.set_text(f'{hi} MHz')

        self._all_min_adj.connect('value-changed', _sync_min)
        self._all_max_adj.connect('value-changed', _sync_max)
        all_card.append(grid)
        box.append(all_card)

        # Scrollable per-core rows
        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        scroll.set_child(rows_box)

        for snap in snaps:
            idx = snap['core']
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.add_css_class('jos-panel')

            c_lbl = Gtk.Label(label=f'Core {idx}', width_chars=8, xalign=0)
            c_lbl.add_css_class('jos-title')
            row.append(c_lbl)

            freq_lbl = Gtk.Label(label=f'{snap["cur_mhz"]} MHz', width_chars=10, xalign=1)
            freq_lbl.add_css_class('jos-mono')
            row.append(freq_lbl)

            cap_lbl = Gtk.Label(label=f'{snap["min_mhz"]}-{snap["max_mhz"]} MHz', width_chars=15, xalign=0)
            cap_lbl.add_css_class('jos-muted')
            row.append(cap_lbl)

            bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER, show_text=True)
            row.append(bar)

            gov_lbl = Gtk.Label(label=snap['governor'], width_chars=13, xalign=0.5)
            gov_lbl.add_css_class('jos-badge')
            row.append(gov_lbl)

            tune_btn = Gtk.Button(label='Tune')
            tune_btn.connect('clicked', lambda _b, c=idx: self._open_core_dialog(c))
            row.append(tune_btn)

            rows_box.append(row)
            self._core_widgets[idx] = {
                'freq': freq_lbl,
                'cap': cap_lbl,
                'bar': bar,
                'gov': gov_lbl,
            }

        box.append(scroll)
        return box

    def _build_profiles_tab(self):
        scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_start(12)
        box.set_margin_end(12)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        scroll.set_child(box)

        # 1. power-profiles-daemon (unprivileged!)
        pp_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        pp_card.add_css_class('jos-panel')
        pp_title = Gtk.Label(label='SYSTEM POWER PROFILE (powerprofilesctl)', xalign=0)
        pp_title.add_css_class('jos-title')
        pp_card.append(pp_title)
        pp_hint = Gtk.Label(
            label='Switches GNOME/Ubuntu power mode immediately without requiring a root password.',
            xalign=0,
            wrap=True,
        )
        pp_hint.add_css_class('jos-muted')
        pp_card.append(pp_hint)

        pp_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, homogeneous=True)
        self._pp_buttons = {}
        for prof, label in (('power-saver', 'Power Saver'), ('balanced', 'Balanced'), ('performance', 'Performance')):
            btn = Gtk.Button(label=label)
            btn.connect('clicked', lambda _b, p=prof: self._on_set_power_profile(p))
            pp_row.append(btn)
            self._pp_buttons[prof] = btn
        if not shutil.which('powerprofilesctl'):
            pp_row.set_sensitive(False)
        pp_card.append(pp_row)
        box.append(pp_card)

        # 2. Kernel scaling governor & EPP
        gov_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        gov_card.add_css_class('jos-panel')
        gov_title = Gtk.Label(label='KERNEL GOVERNOR & ENERGY PERFORMANCE PREFERENCE', xalign=0)
        gov_title.add_css_class('jos-title')
        gov_card.append(gov_title)

        avail_govs = read_text(os.path.join(CPU_ROOT, 'cpu0', 'cpufreq', 'scaling_available_governors')).split()
        cur_gov = read_text(os.path.join(CPU_ROOT, 'cpu0', 'cpufreq', 'scaling_governor'))
        gov_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        gov_row.append(Gtk.Label(label='Scaling Governor:', width_chars=24, xalign=0))
        self._gov_model = Gtk.StringList.new(avail_govs or ['unavailable'])
        self._gov_drop = Gtk.DropDown(model=self._gov_model, hexpand=True)
        if cur_gov in avail_govs:
            self._gov_drop.set_selected(avail_govs.index(cur_gov))
        gov_row.append(self._gov_drop)
        gov_apply = Gtk.Button(label='Apply Governor')
        gov_apply.set_sensitive(bool(avail_govs))
        gov_apply.connect('clicked', self._on_apply_governor)
        gov_row.append(gov_apply)
        gov_card.append(gov_row)

        avail_epp = read_text(os.path.join(CPU_ROOT, 'cpu0', 'cpufreq', 'energy_performance_available_preferences')).split()
        cur_epp = read_text(os.path.join(CPU_ROOT, 'cpu0', 'cpufreq', 'energy_performance_preference'))
        epp_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        epp_row.append(Gtk.Label(label='Energy Perf Preference:', width_chars=24, xalign=0))
        self._epp_model = Gtk.StringList.new(avail_epp or ['not supported'])
        self._epp_drop = Gtk.DropDown(model=self._epp_model, hexpand=True)
        if cur_epp in avail_epp:
            self._epp_drop.set_selected(avail_epp.index(cur_epp))
        epp_row.append(self._epp_drop)
        epp_apply = Gtk.Button(label='Apply EPP')
        epp_apply.set_sensitive(bool(avail_epp))
        epp_apply.connect('clicked', self._on_apply_epp)
        epp_row.append(epp_apply)
        gov_card.append(epp_row)
        box.append(gov_card)

        # 3. Turbo Boost & Intel P-State percentage caps
        turbo_kind, turbo_on = read_turbo_state()
        pstate_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        pstate_card.add_css_class('jos-panel')
        ps_title = Gtk.Label(label='TURBO BOOST & HARDWARE PERFORMANCE CAPS', xalign=0)
        ps_title.add_css_class('jos-title')
        pstate_card.append(ps_title)

        turbo_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        turbo_row.append(Gtk.Label(label='Hardware Turbo / Boost:', xalign=0, hexpand=True))
        self._turbo_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        if turbo_kind is not None:
            self._turbo_switch.set_active(bool(turbo_on))
            self._turbo_switch.connect('state-set', self._on_turbo_toggled)
        else:
            self._turbo_switch.set_sensitive(False)
        turbo_row.append(self._turbo_switch)
        pstate_card.append(turbo_row)

        if os.path.exists(os.path.join(INTEL_PSTATE, 'min_perf_pct')):
            cur_pmin = read_int(os.path.join(INTEL_PSTATE, 'min_perf_pct'), 0)
            cur_pmax = read_int(os.path.join(INTEL_PSTATE, 'max_perf_pct'), 100)
            pgrid = Gtk.Grid(column_spacing=10, row_spacing=6)
            pgrid.attach(Gtk.Label(label='Intel Min Perf %:', xalign=0), 0, 0, 1, 1)
            self._pmin_adj = Gtk.Adjustment(value=cur_pmin, lower=0, upper=100, step_increment=5)
            pgrid.attach(Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._pmin_adj, hexpand=True, digits=0), 1, 0, 1, 1)
            self._pmin_lbl = Gtk.Label(label=f'{cur_pmin}%', width_chars=5, xalign=1)
            pgrid.attach(self._pmin_lbl, 2, 0, 1, 1)

            pgrid.attach(Gtk.Label(label='Intel Max Perf %:', xalign=0), 0, 1, 1, 1)
            self._pmax_adj = Gtk.Adjustment(value=cur_pmax, lower=0, upper=100, step_increment=5)
            pgrid.attach(Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self._pmax_adj, hexpand=True, digits=0), 1, 1, 1, 1)
            self._pmax_lbl = Gtk.Label(label=f'{cur_pmax}%', width_chars=5, xalign=1)
            pgrid.attach(self._pmax_lbl, 2, 1, 1, 1)

            self._pmin_adj.connect('value-changed', lambda a: (
                self._pmax_adj.set_value(a.get_value()) if a.get_value() > self._pmax_adj.get_value() else None,
                self._pmin_lbl.set_text(f'{int(a.get_value())}%'),
            ))
            self._pmax_adj.connect('value-changed', lambda a: (
                self._pmin_adj.set_value(a.get_value()) if a.get_value() < self._pmin_adj.get_value() else None,
                self._pmax_lbl.set_text(f'{int(a.get_value())}%'),
            ))
            pstate_card.append(pgrid)

            p_btn = Gtk.Button(label='Apply P-State % Caps', halign=Gtk.Align.END)
            p_btn.connect('clicked', self._on_apply_pstate_pct)
            pstate_card.append(p_btn)

        box.append(pstate_card)
        return scroll

    def _open_core_dialog(self, core_idx):
        snap = read_core_snapshot(core_idx)
        dlg = Adw.Window(transient_for=self, modal=True, title=f'Tune Core {core_idx}')
        dlg.set_default_size(440, 220)
        dlg.add_css_class('jos-app')

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        outer.set_margin_start(16)
        outer.set_margin_end(16)
        outer.set_margin_top(16)
        outer.set_margin_bottom(16)
        dlg.set_content(outer)

        hdr = Gtk.Label(
            label=f'Core {core_idx} Hardware Range: {snap["hw_min_mhz"]}–{snap["hw_max_mhz"]} MHz',
            xalign=0,
        )
        hdr.add_css_class('jos-title')
        outer.append(hdr)

        grid = Gtk.Grid(column_spacing=10, row_spacing=8)
        min_adj = Gtk.Adjustment(value=snap['min_mhz'], lower=snap['hw_min_mhz'], upper=snap['hw_max_mhz'], step_increment=50)
        max_adj = Gtk.Adjustment(value=snap['max_mhz'], lower=snap['hw_min_mhz'], upper=snap['hw_max_mhz'], step_increment=50)
        min_lbl = Gtk.Label(label=f'{snap["min_mhz"]} MHz', width_chars=9, xalign=1)
        max_lbl = Gtk.Label(label=f'{snap["max_mhz"]} MHz', width_chars=9, xalign=1)
        min_lbl.add_css_class('jos-mono')
        max_lbl.add_css_class('jos-mono')

        grid.attach(Gtk.Label(label='Min MHz:', xalign=0), 0, 0, 1, 1)
        grid.attach(Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=min_adj, hexpand=True, digits=0), 1, 0, 1, 1)
        grid.attach(min_lbl, 2, 0, 1, 1)

        grid.attach(Gtk.Label(label='Max MHz:', xalign=0), 0, 1, 1, 1)
        grid.attach(Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=max_adj, hexpand=True, digits=0), 1, 1, 1, 1)
        grid.attach(max_lbl, 2, 1, 1, 1)

        min_adj.connect('value-changed', lambda a: (
            max_adj.set_value(a.get_value()) if a.get_value() > max_adj.get_value() else None,
            min_lbl.set_text(f'{int(a.get_value())} MHz'),
        ))
        max_adj.connect('value-changed', lambda a: (
            min_adj.set_value(a.get_value()) if a.get_value() < min_adj.get_value() else None,
            max_lbl.set_text(f'{int(a.get_value())} MHz'),
        ))
        outer.append(grid)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label='Cancel')
        cancel_btn.connect('clicked', lambda *_: dlg.close())
        apply_btn = Gtk.Button(label=f'Apply to Core {core_idx}')
        apply_btn.add_css_class('jos-accent-btn')

        def _do_apply(*_):
            lo_khz = int(min_adj.get_value()) * 1000
            hi_khz = int(max_adj.get_value()) * 1000
            dlg.close()
            self._run_ctl(['set-freq', str(core_idx), str(lo_khz), str(hi_khz)], f'Updated Core {core_idx} frequency cap.')

        apply_btn.connect('clicked', _do_apply)
        btns.append(cancel_btn)
        btns.append(apply_btn)
        outer.append(btns)
        dlg.present()

    def _on_apply_all_freq(self, *_args):
        lo_khz = int(self._all_min_adj.get_value()) * 1000
        hi_khz = int(self._all_max_adj.get_value()) * 1000
        self._run_ctl(['set-freq', 'all', str(lo_khz), str(hi_khz)], 'Updated all-core frequency cap.')

    def _on_apply_governor(self, *_args):
        item = self._gov_drop.get_selected_item()
        if not item:
            return
        gov = item.get_string()
        self._run_ctl(['set-governor', 'all', gov], f'Governor set to {gov}.')

    def _on_apply_epp(self, *_args):
        item = self._epp_drop.get_selected_item()
        if not item:
            return
        epp = item.get_string()
        self._run_ctl(['set-epp', 'all', epp], f'EPP set to {epp}.')

    def _on_turbo_toggled(self, _switch, state):
        if self._syncing_controls:
            return False
        self._run_ctl(['set-turbo', 'on' if state else 'off'], f'Turbo Boost {"enabled" if state else "disabled"}.')
        return False

    def _on_apply_pstate_pct(self, *_args):
        lo = int(self._pmin_adj.get_value())
        hi = int(self._pmax_adj.get_value())
        self._run_ctl(['set-pstate-pct', str(lo), str(hi)], f'P-state caps set to {lo}%-{hi}%.')

    def _on_reset_defaults(self, *_args):
        self._run_ctl(['reset-defaults'], 'Hardware CPU defaults restored.')

    def _on_set_power_profile(self, prof):
        def _worker():
            try:
                cp = subprocess.run(['powerprofilesctl', 'set', prof], capture_output=True, text=True, timeout=10)
                if cp.returncode == 0:
                    GLib.idle_add(self._finish_ctl, True, f'Power profile switched to {prof}.')
                else:
                    GLib.idle_add(self._finish_ctl, False, (cp.stderr or cp.stdout or 'Failed').strip())
            except Exception as exc:
                GLib.idle_add(self._finish_ctl, False, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_telemetry(self):
        try:
            loads = psutil.cpu_percent(interval=None, percpu=True)
        except Exception:
            loads = []

        freqs = []
        for idx in self._cores:
            snap = read_core_snapshot(idx)
            freqs.append(snap['cur_mhz'])
            w = self._core_widgets.get(idx)
            if w:
                w['freq'].set_text(f'{snap["cur_mhz"]} MHz')
                w['cap'].set_text(f'{snap["min_mhz"]}-{snap["max_mhz"]} MHz')
                pct = loads[idx] if idx < len(loads) else 0.0
                w['bar'].set_fraction(max(0.0, min(1.0, pct / 100.0)))
                w['bar'].set_text(f'{pct:4.0f}%')
                badge_txt = snap['governor'] if not snap['epp'] else f'{snap["governor"]} · {snap["epp"]}'
                w['gov'].set_text(badge_txt)

        avg = round(sum(freqs) / len(freqs)) if freqs else 0
        self._avg_badge.set_text(f'Avg: {avg} MHz')
        self._temp_badge.set_text(f'Temp: {read_cpu_temp()}')
        turbo_kind, turbo_on = read_turbo_state()
        if turbo_kind is not None:
            self._turbo_badge.set_text(f'Turbo: {"ON" if turbo_on else "OFF"}')
            self._syncing_controls = True
            self._turbo_switch.set_active(bool(turbo_on))
            self._syncing_controls = False
        else:
            self._turbo_badge.set_text('Turbo: N/A')

        active_prof = get_power_profile()
        for prof, btn in self._pp_buttons.items():
            if prof == active_prof:
                btn.add_css_class('jos-accent-btn')
            else:
                btn.remove_css_class('jos-accent-btn')


class CpuTunerApp(Adw.Application):
    def __init__(self, initial_tab='cores'):
        super().__init__(application_id='org.jos.CpuTuner')
        self._initial_tab = initial_tab

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = CpuTunerWindow(self, initial_tab=self._initial_tab)
        win.present()


def main():
    parser = argparse.ArgumentParser(description='J_OS CPU & Power Tuner')
    parser.add_argument('--tab', default='cores', choices=['cores', 'profiles'])
    args, unknown = parser.parse_known_args()
    app = CpuTunerApp(initial_tab=args.tab)
    return app.run([sys.argv[0]] + unknown)


if __name__ == '__main__':
    sys.exit(main())
