#!/usr/bin/python3
"""J_OS Hardware Inspector (modernized GUI successor to system_test/*.sh).

Provides 4 structured diagnostic report views inside a live-themed GTK4/Adwaita window:
  1. System Health   (CPU, RAM, drives, USB, PCIe, network, thermals + optional root SMART/hdparm)
  2. Hardware Tree   (PCIe -nnvv, USB topology, block serials, GPU bindings, kernel modules, ACPI)
  3. Firmware / EFI  (microcode, cmdline, UEFI vars, bootloader, ACPI tables + optional root DMI/efibootmgr)
  4. Network HW      (interfaces, PCIe link speed/width, ethtool capabilities, routes, DNS)
"""

import argparse
import datetime
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, GLib, Gtk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jos_theme import install_live_theme, load_jos_settings

CTL_BIN = '/usr/bin/j-os-hw-ctl'


def run_cmd(cmd, timeout=15):
    if not shutil.which(cmd[0]):
        return f'[{cmd[0]} not installed]'
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (cp.stdout or '').strip()
        err = (cp.stderr or '').strip()
        return out if out else (err or '(no output)')
    except subprocess.TimeoutExpired:
        return f'[{cmd[0]} timed out]'
    except Exception as exc:
        return f'[{cmd[0]} error: {exc}]'


def read_file_safe(path, default='(unavailable)'):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            return fh.read().strip() or '(empty)'
    except OSError:
        return default


def fmt_section(title, body):
    return f'===== {title} =====\n{(body or "(no data)").strip()}\n'


def collect_system_report():
    parts = [
        f'Generated: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        fmt_section('CPU INFO', run_cmd(['lscpu'])),
        fmt_section('CPU LOAD / UPTIME', run_cmd(['uptime'])),
        fmt_section('MEMORY INFO', run_cmd(['free', '-h'])),
        fmt_section('BLOCK DEVICES', run_cmd(['lsblk', '-o', 'NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL'])),
        fmt_section('USB DEVICES', run_cmd(['lsusb'])),
        fmt_section('PCIe DEVICES', run_cmd(['lspci', '-nn'])),
        fmt_section('NETWORK INTERFACES', run_cmd(['ip', '-br', 'addr'])),
        fmt_section('THERMALS / SENSORS', run_cmd(['sensors'])),
        fmt_section('KERNEL & OS', f'{platform.platform()}\n{read_file_safe("/etc/os-release")}'),
    ]
    return '\n'.join(parts)


def collect_hardware_report():
    gpu = run_cmd(['lspci', '-nnk'])
    gpu_lines = []
    lines = gpu.splitlines()
    for i, ln in enumerate(lines):
        if any(tok in ln.lower() for tok in ('vga', '3d controller', 'display controller')):
            gpu_lines.extend(lines[i:i + 4])
            gpu_lines.append('')
    acpi_devs = '(unavailable)'
    if os.path.isdir('/sys/bus/acpi/devices'):
        acpi_devs = '\n'.join(sorted(os.listdir('/sys/bus/acpi/devices'))[:120])

    parts = [
        f'Generated: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        fmt_section('GPU & DRIVER BINDING', '\n'.join(gpu_lines) or '(none matched)'),
        fmt_section('BLOCK DEVICES (MODELS & SERIALS)', run_cmd(['lsblk', '-o', 'NAME,SIZE,TYPE,MOUNTPOINT,MODEL,SERIAL,TRAN'])),
        fmt_section('USB TOPOLOGY', run_cmd(['lsusb', '-t'])),
        fmt_section('SCSI DEVICES', run_cmd(['lsscsi'])),
        fmt_section('PCIe DETAILED (lspci -nnvv)', run_cmd(['lspci', '-nnvv'], timeout=20)),
        fmt_section('LOADED KERNEL MODULES (lsmod)', run_cmd(['lsmod'])),
        fmt_section('ACPI DEVICES (first 120)', acpi_devs),
        fmt_section('SENSORS', run_cmd(['sensors'])),
    ]
    return '\n'.join(parts)


def collect_firmware_report():
    micro = []
    try:
        with open('/proc/cpuinfo', 'r', encoding='utf-8') as fh:
            for ln in fh:
                if 'microcode' in ln.lower():
                    micro.append(ln.strip())
    except OSError:
        pass
    efivars = 'System not booted in UEFI mode.'
    if os.path.isdir('/sys/firmware/efi/efivars'):
        v = sorted(os.listdir('/sys/firmware/efi/efivars'))
        efivars = f'{len(v)} EFI variables:\n' + '\n'.join(v[:100])
    acpi_tables = 'ACPI tables directory not present.'
    if os.path.isdir('/sys/firmware/acpi/tables'):
        acpi_tables = '\n'.join(sorted(os.listdir('/sys/firmware/acpi/tables')))
    bootloader = 'Unknown'
    if os.path.isfile('/boot/grub/grub.cfg'):
        bootloader = 'GRUB (/boot/grub/grub.cfg detected)'
    elif os.path.isdir('/sys/firmware/efi'):
        bootloader = 'UEFI boot detected'

    dmi_lines = []
    dmi_dir = '/sys/class/dmi/id'
    if os.path.isdir(dmi_dir):
        for fn in ('bios_vendor', 'bios_version', 'bios_date', 'board_vendor', 'board_name', 'product_name', 'sys_vendor'):
            p = os.path.join(dmi_dir, fn)
            if os.path.isfile(p):
                dmi_lines.append(f'{fn}: {read_file_safe(p)}')

    parts = [
        f'Generated: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        fmt_section('SYSFS DMI / BIOS SUMMARY', '\n'.join(dmi_lines) or '(unavailable)'),
        fmt_section('PROCESSOR MICROCODE', '\n'.join(micro[:16]) or '(unavailable)'),
        fmt_section('KERNEL BOOT PARAMETERS (/proc/cmdline)', read_file_safe('/proc/cmdline')),
        fmt_section('BOOTLOADER DETECTION', bootloader),
        fmt_section('EFI VARIABLES', efivars),
        fmt_section('ACPI TABLES', acpi_tables),
        fmt_section('KERNEL & OS RELEASE', f'{run_cmd(["uname", "-a"])}\n\n{read_file_safe("/etc/os-release")}'),
    ]
    return '\n'.join(parts)


def collect_network_report():
    ifaces = sorted(os.listdir('/sys/class/net')) if os.path.isdir('/sys/class/net') else []
    pci_blocks = []
    eth_blocks = []
    for iface in ifaces:
        if iface == 'lo':
            continue
        dev_link = f'/sys/class/net/{iface}/device'
        if os.path.exists(dev_link):
            pci = os.path.realpath(dev_link)
            info = [f'---- {iface} ----', f'PCI Path: {pci}']
            for fn, label in (
                ('current_link_speed', 'Current PCIe Speed'),
                ('current_link_width', 'Current PCIe Width'),
                ('max_link_speed', 'Max PCIe Speed'),
                ('max_link_width', 'Max PCIe Width'),
            ):
                fp = os.path.join(pci, fn)
                if os.path.isfile(fp):
                    info.append(f'{label}: {read_file_safe(fp)}')
            pci_blocks.append('\n'.join(info))
        if shutil.which('ethtool'):
            eth_blocks.append(f'---- {iface} ----\n{run_cmd(["ethtool", iface])}\n\n{run_cmd(["ethtool", "-i", iface])}')

    parts = [
        f'Generated: {datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        fmt_section('INTERFACE LIST (ip -br link)', run_cmd(['ip', '-br', 'link'])),
        fmt_section('INTERFACE ADDRESSES (ip -br addr)', run_cmd(['ip', '-br', 'addr'])),
        fmt_section('ETHTOOL INTERFACE & DRIVER DETAILS', '\n\n'.join(eth_blocks) or '(ethtool not installed or no non-lo NICs)'),
        fmt_section('PCIe NIC LINK SPEEDS', '\n\n'.join(pci_blocks) or '(no PCIe NICs)'),
        fmt_section('ROUTING TABLE', run_cmd(['ip', 'route', 'show'])),
        fmt_section('DNS CONFIGURATION (/etc/resolv.conf)', read_file_safe('/etc/resolv.conf')),
    ]
    return '\n'.join(parts)


COLLECTORS = {
    'system': collect_system_report,
    'hardware': collect_hardware_report,
    'firmware': collect_firmware_report,
    'network': collect_network_report,
}


class HardwareInspectorWindow(Adw.ApplicationWindow):
    def __init__(self, app, initial_tab='system'):
        super().__init__(application=app, title='J_OS Hardware Inspector')
        self.set_default_size(980, 740)
        self.add_css_class('jos-app')

        self._settings = load_jos_settings()
        self._theme_provider = install_live_theme(self._settings)
        self._buffers = {}
        self._deep_data = {}
        self._busy = False

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_content(root)

        header = Adw.HeaderBar()
        self._stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self._stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        export_btn = Gtk.Button(label='Export .md…')
        export_btn.connect('clicked', self._on_export)
        header.pack_end(export_btn)

        copy_btn = Gtk.Button(label='Copy Tab')
        copy_btn.connect('clicked', self._on_copy_current)
        header.pack_end(copy_btn)
        root.append(header)

        # Toolbar strip
        tbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        tbar.add_css_class('jos-panel')
        tbar.set_margin_start(12)
        tbar.set_margin_end(12)
        tbar.set_margin_top(10)
        tbar.set_margin_bottom(6)

        hint = Gtk.Label(
            label='Quick scan runs unprivileged. Use Deep Root Audit (pkexec) for DMI/BIOS, SMART drive health, hdparm, NVMe, and efibootmgr.',
            xalign=0, hexpand=True, wrap=True,
        )
        hint.add_css_class('jos-muted')
        tbar.append(hint)

        self._acpi_hex_chk = Gtk.CheckButton(label='ACPI Hex')
        self._acpi_hex_chk.set_tooltip_text('Include first 2 KiB hexdump of ACPI tables during Firmware Deep Audit')
        tbar.append(self._acpi_hex_chk)

        ref_btn = Gtk.Button(label='Refresh')
        ref_btn.connect('clicked', lambda *_: self._refresh_tab(self._stack.get_visible_child_name()))
        tbar.append(ref_btn)

        self._deep_btn = Gtk.Button(label='Deep Root Audit (pkexec)')
        self._deep_btn.add_css_class('jos-accent-btn')
        self._deep_btn.connect('clicked', self._on_deep_audit)
        tbar.append(self._deep_btn)
        root.append(tbar)

        for key, title, icon in (
            ('system', 'System Health', 'computer-symbolic'),
            ('hardware', 'Hardware Tree', 'drive-harddisk-symbolic'),
            ('firmware', 'Firmware / EFI', 'emblem-system-symbolic'),
            ('network', 'Network HW', 'network-wired-symbolic'),
        ):
            scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
            scroll.set_margin_start(12)
            scroll.set_margin_end(12)
            scroll.set_margin_top(4)
            scroll.set_margin_bottom(4)
            tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            tv.add_css_class('jos-panel')
            buf = tv.get_buffer()
            buf.set_text('Scanning…')
            self._buffers[key] = buf
            scroll.set_child(tv)
            self._stack.add_titled_with_icon(scroll, key, title, icon)

        self._stack.set_vexpand(True)
        root.append(self._stack)

        sbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sbar.set_margin_start(14)
        sbar.set_margin_end(14)
        sbar.set_margin_top(4)
        sbar.set_margin_bottom(10)
        self._status_lbl = Gtk.Label(label='Scanning local hardware…', xalign=0, hexpand=True, ellipsize=3)
        self._status_lbl.add_css_class('jos-muted')
        sbar.append(self._status_lbl)
        root.append(sbar)

        if initial_tab in COLLECTORS:
            self._stack.set_visible_child_name(initial_tab)

        # Populate all 4 unprivileged tabs cleanly in background
        threading.Thread(target=self._populate_all_worker, daemon=True).start()

    def _set_status(self, msg, sev='muted'):
        for c in ('jos-muted', 'jos-sev-ok', 'jos-sev-err', 'jos-sev-warn'):
            self._status_lbl.remove_css_class(c)
        self._status_lbl.add_css_class({'ok': 'jos-sev-ok', 'err': 'jos-sev-err', 'warn': 'jos-sev-warn'}.get(sev, 'jos-muted'))
        self._status_lbl.set_text(msg)

    def _populate_all_worker(self):
        for key, fn in COLLECTORS.items():
            txt = fn()
            GLib.idle_add(self._set_tab_text, key, txt)
        GLib.idle_add(self._set_status, 'Hardware scan complete. Click "Deep Root Audit (pkexec)" for SMART/DMI/EFI details.', 'ok')

    def _set_tab_text(self, key, text):
        deep = self._deep_data.get(key)
        full = text if not deep else f'{text}\n\n================ DEEP ROOT AUDIT ================\n{deep}'
        self._buffers[key].set_text(full)
        return GLib.SOURCE_REMOVE

    def _refresh_tab(self, key):
        if key not in COLLECTORS:
            return
        self._set_status(f'Refreshing {key} report…', 'warn')

        def _worker():
            txt = COLLECTORS[key]()
            GLib.idle_add(lambda: (self._set_tab_text(key, txt), self._set_status(f'Refreshed {key} report.', 'ok')))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_deep_audit(self, *_args):
        if self._busy:
            return
        key = self._stack.get_visible_child_name() or 'system'
        if not os.path.exists(CTL_BIN):
            self._set_status(f'Helper {CTL_BIN} not installed yet.', 'err')
            return
        self._busy = True
        self._deep_btn.set_sensitive(False)
        self._set_status(f'Requesting pkexec for deep {key} audit…', 'warn')
        cmd = ['pkexec', CTL_BIN, key]
        if key == 'firmware' and self._acpi_hex_chk.get_active():
            cmd.append('--acpi-hex')

        def _worker():
            try:
                cp = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if cp.returncode == 0:
                    self._deep_data[key] = (cp.stdout or '').strip()
                    base = COLLECTORS[key]()
                    GLib.idle_add(self._finish_deep, key, True, base, f'Deep {key} audit complete.')
                else:
                    err = (cp.stderr or cp.stdout or f'Exit {cp.returncode}').strip()
                    GLib.idle_add(self._finish_deep, key, False, None, err)
            except Exception as exc:
                GLib.idle_add(self._finish_deep, key, False, None, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _finish_deep(self, key, ok, base_txt, msg):
        self._busy = False
        self._deep_btn.set_sensitive(True)
        if ok and base_txt is not None:
            self._set_tab_text(key, base_txt)
        self._set_status(msg, 'ok' if ok else 'err')
        return GLib.SOURCE_REMOVE

    def _get_buffer_text(self, key):
        buf = self._buffers[key]
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    def _on_copy_current(self, *_args):
        key = self._stack.get_visible_child_name() or 'system'
        display = Gdk.Display.get_default()
        if display:
            display.get_clipboard().set(self._get_buffer_text(key))
            self._set_status(f'Copied {key} report to clipboard.', 'ok')

    def _on_export(self, *_args):
        stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        fdlg = Gtk.FileDialog(title='Export J_OS Hardware Report', initial_name=f'jos-hardware-report-{stamp}.md')

        def _on_save(d, res):
            try:
                path = d.save_finish(res).get_path()
            except Exception:
                return
            if not path:
                return
            md = [
                '# J_OS Hardware Inspector Report',
                f'- Generated: {datetime.datetime.now().isoformat(timespec="seconds")}',
                f'- Host: {socket.gethostname()} ({platform.platform()})',
                '',
            ]
            for key, heading in (
                ('system', 'System Health'),
                ('hardware', 'Hardware Enumeration'),
                ('firmware', 'Core Firmware / BIOS / EFI'),
                ('network', 'Network Interface Capabilities'),
            ):
                md.append(f'## {heading}\n```text\n{self._get_buffer_text(key)}\n```\n')
            try:
                with open(path, 'w', encoding='utf-8') as fh:
                    fh.write('\n'.join(md))
                self._set_status(f'Exported full hardware report to {path}', 'ok')
            except Exception as exc:
                self._set_status(f'Export failed: {exc}', 'err')

        fdlg.save(self, None, _on_save)


class HardwareInspectorApp(Adw.Application):
    def __init__(self, initial_tab='system'):
        super().__init__(application_id='org.jos.HardwareInspector')
        self._initial_tab = initial_tab

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = HardwareInspectorWindow(self, initial_tab=self._initial_tab)
        win.present()


def main():
    parser = argparse.ArgumentParser(description='J_OS Hardware Inspector')
    parser.add_argument('--tab', default='system', choices=list(COLLECTORS.keys()))
    args, unknown = parser.parse_known_args()
    app = HardwareInspectorApp(initial_tab=args.tab)
    return app.run([sys.argv[0]] + unknown)


if __name__ == '__main__':
    sys.exit(main())
