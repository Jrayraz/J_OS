// Machine vitals rail (bottom strut).
//
// Everything is read from /proc and /sys (kernel pseudo-files, instant) or
// via async APIs. No subprocesses inside gnome-shell.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {hbox, vbox, Sources} from './common.js';

export const VITALS_HEIGHT = 56;
const SPARK_POINTS = 40;
const ACCENT = [0.333, 0.902, 1.0];   // #55e6ff

function readText(path) {
    try {
        const [ok, bytes] = GLib.file_get_contents(path);
        return ok ? new TextDecoder().decode(bytes).trim() : '';
    } catch (_) { return ''; }
}

function listDir(path) {
    try {
        const out = [];
        const en = Gio.File.new_for_path(path).enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let info;
        while ((info = en.next_file(null))) out.push(info.get_name());
        en.close(null);
        return out;
    } catch (_) { return []; }
}

function fmtRate(bytesPerSec) {
    const n = Number.isFinite(bytesPerSec) ? Math.max(0, bytesPerSec) : 0;
    if (n >= 1048576) return `${(n / 1048576).toFixed(1)}M`;
    if (n >= 1024) return `${(n / 1024).toFixed(0)}K`;
    return `${Math.round(n)}B`;
}

function fmtBytes(n) {
    if (n >= 1e12) return `${(n / 1e12).toFixed(1)}T`;
    if (n >= 1e9) return `${(n / 1e9).toFixed(0)}G`;
    return `${(n / 1e6).toFixed(0)}M`;
}

function fmtUptime(sec) {
    const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}

class Sparkline {
    constructor() {
        this.values = [];
        this.rgb = ACCENT;
        this.actor = new St.DrawingArea({style_class: 'jos-spark', width: 72, height: 20, y_align: Clutter.ActorAlign.CENTER});
        this._repaintId = this.actor.connect('repaint', area => this._paint(area));
    }

    setColor(rgb) {
        if (rgb) { this.rgb = rgb; this.actor.queue_repaint(); }
    }

    push(v) {
        this.values.push(Math.max(0, Math.min(1, Number.isFinite(v) ? v : 0)));
        if (this.values.length > SPARK_POINTS) this.values.shift();
        this.actor.queue_repaint();
    }

    _paint(area) {
        const cr = area.get_context();
        const [w, h] = area.get_surface_size();
        const n = this.values.length;
        if (n > 1 && w > 0 && h > 0) {
            const step = w / (SPARK_POINTS - 1);
            const x0 = w - (n - 1) * step;
            const y = v => h - 1 - v * (h - 2);
            cr.moveTo(x0, h);
            this.values.forEach((v, i) => cr.lineTo(x0 + i * step, y(v)));
            cr.lineTo(w, h);
            cr.closePath();
            cr.setSourceRGBA(...this.rgb, 0.18);
            cr.fill();
            this.values.forEach((v, i) => (i ? cr.lineTo : cr.moveTo).call(cr, x0 + i * step, y(v)));
            cr.setSourceRGBA(...this.rgb, 0.9);
            cr.setLineWidth(1.5);
            cr.stroke();
        }
        cr.$dispose();
    }
}

export class VitalsBar {
    constructor() {
        this._sources = new Sources();
        this._cancellable = new Gio.Cancellable();
        this._sections = [];
        this._cpuPrev = null;
        this._netPrevIfaces = null; // Map(iface -> {rx, tx})
        this._netPrevTime = 0;
        this._netMax = 64 * 1024;
        this._netName = '…';
        this._theme = null;
        this._tempHot = null;
        this._batHot = null;
        this._destroyed = false;

        this._tempPath = this._findTempSensor();
        this._batPath = listDir('/sys/class/power_supply')
            .filter(n => /^BAT/.test(n)).map(n => `/sys/class/power_supply/${n}`)[0] ?? null;

        this.actor = hbox({style_class: 'jos-vitals', reactive: false});
        this.actor.connect('destroy', () => {
            this._destroyed = true;
            this._sources.clear();
            this._cancellable.cancel();
        });
        this._host = this._addSection('HOST', 1.2);
        this._cpu = this._addSection('CPU', 0.9, true);
        if (this._tempPath) this._temp = this._addSection('TEMP', 0.55);
        this._ram = this._addSection('RAM', 1.25, true);
        this._net = this._addSection('NET', 1.65, true);
        this._disk = this._addSection('DISK', 1.0);
        if (this._batPath) this._bat = this._addSection('BATTERY', 0.65);

        Main.layoutManager.addChrome(this.actor, {affectsStruts: true, trackFullscreen: true});
        this.relayout();

        this._tick();
        this._updateNetName();
        this._updateDisk();
        this._sources.seconds(3, () => { this._tick(); return true; });
        this._sources.seconds(15, () => { this._updateNetName(); return true; });
        this._sources.seconds(30, () => { this._updateDisk(); return true; });
    }

    _addSection(name, weight = 1, spark = false) {
        const section = vbox({style_class: 'jos-vital-section', y_align: Clutter.ActorAlign.CENTER});
        const nameLabel = new St.Label({text: name, style_class: 'jos-vital-name'});
        section.add_child(nameLabel);
        const row = hbox({style_class: 'jos-vital-row'});
        const value = new St.Label({text: '…', style_class: 'jos-vital-value', x_expand: true, y_align: Clutter.ActorAlign.CENTER});
        value.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        row.add_child(value);
        const s = {section, nameLabel, value, weight, spark: null};
        if (spark) { s.spark = new Sparkline(); row.add_child(s.spark.actor); }
        section.add_child(row);
        this.actor.add_child(section);
        this._sections.push(s);
        return s;
    }

    applyTheme(theme) {
        if (!theme || this._destroyed || !this.actor) return;
        this._theme = theme;
        this.actor.set_style(`background-color: ${theme.vitalsBg}; border-top-color: ${theme.accentBorder};`);
        this._tempHot = null;
        this._batHot = null;
        for (const s of this._sections) {
            s.nameLabel.set_style(`color: ${theme.accentMuted};`);
            if (!s.value.has_style_class_name('jos-vital-hot'))
                s.value.set_style(`color: ${theme.textColor};`);
            s.spark?.setColor(theme.accentRgb);
        }
    }

    _findTempSensor() {
        const preferred = ['coretemp', 'k10temp', 'zenpower', 'cpu_thermal', 'acpitz'];
        const candidates = new Map(preferred.map(n => [n, []]));
        for (const dir of listDir('/sys/class/hwmon').sort()) {
            const name = readText(`/sys/class/hwmon/${dir}/name`);
            if (!candidates.has(name)) continue;
            const inputs = listDir(`/sys/class/hwmon/${dir}`)
                .filter(f => /^temp\d+_input$/.test(f))
                .sort((a, b) => parseInt(a.slice(4), 10) - parseInt(b.slice(4), 10));
            for (const f of inputs)
                candidates.get(name).push(`/sys/class/hwmon/${dir}/${f}`);
        }
        for (const name of preferred) {
            for (const path of candidates.get(name) ?? []) {
                const raw = readText(path);
                if (raw && Number.isFinite(Number(raw)) && Number(raw) > 0)
                    return path;
            }
        }
        return null;
    }

    relayout() {
        if (this._destroyed || !this.actor) return;
        const m = Main.layoutManager.primaryMonitor;
        const primaryIdx = Main.layoutManager.primaryIndex;
        if (!m || primaryIdx < 0) return;
        const work = Main.layoutManager.getWorkAreaForMonitor(primaryIdx);
        if (!work) return;
        // If there is no right-dock gap for the Gear button, reserve a square on our right end.
        const rightGap = (m.x + m.width) - (work.x + work.width);
        const w = rightGap >= 36 ? work.width : Math.max(200, work.width - VITALS_HEIGHT);
        const x = work.x, y = m.y + m.height - VITALS_HEIGHT;
        if (this.actor.x !== x || this.actor.y !== y) this.actor.set_position(x, y);
        if (this.actor.width !== w || this.actor.height !== VITALS_HEIGHT) this.actor.set_size(w, VITALS_HEIGHT);
        // Proportional section widths normalized across active sections.
        const sparkW = w <= 1360 ? 48 : 72;
        const totalWeight = this._sections.reduce((acc, s) => acc + s.weight, 0);
        let used = 0;
        this._sections.forEach((s, i) => {
            const sw = i === this._sections.length - 1 ? w - used : Math.floor(w * s.weight / totalWeight);
            used += sw;
            s.section.width = sw;
            if (s.spark) s.spark.actor.width = sparkW;
        });
    }

    _setLabelText(label, text) {
        if (label && label.text !== text) label.text = text;
    }

    _tick() {
        if (this._destroyed || !this.actor?.visible) return;

        // HOST + uptime
        const up = Number(readText('/proc/uptime').split(' ')[0] || 0);
        this._setLabelText(this._host.value, `${GLib.get_host_name()} · up ${fmtUptime(up)}`);

        // CPU % from /proc/stat deltas
        const f = readText('/proc/stat').split('\n')[0].trim().split(/\s+/).slice(1).map(Number);
        if (f.length >= 4) {
            const idle = f[3] + (f[4] || 0);
            const total = f.slice(0, 8).reduce((a, b) => a + (b || 0), 0);
            if (this._cpuPrev) {
                const dt = total - this._cpuPrev.total;
                const pct = dt > 0 ? 1 - (idle - this._cpuPrev.idle) / dt : 0;
                this._setLabelText(this._cpu.value, `${Math.round(pct * 100)}%`);
                this._cpu.spark.push(pct);
            }
            this._cpuPrev = {idle, total};
        }

        // TEMP
        if (this._temp) {
            const milli = Number(readText(this._tempPath));
            const hot = milli >= 85000;
            this._setLabelText(this._temp.value, milli ? `${Math.round(milli / 1000)}°C` : '?');
            if (hot !== this._tempHot) {
                this._tempHot = hot;
                this._temp.value.style_class = `jos-vital-value${hot ? ' jos-vital-hot' : ''}`;
                this._temp.value.set_style(hot ? 'color: #ff7b89;' : (this._theme ? `color: ${this._theme.textColor};` : null));
            }
        }

        // RAM
        const mem = readText('/proc/meminfo');
        const total = Number(mem.match(/MemTotal:\s+(\d+)/)?.[1] ?? 0) * 1024;
        const avail = Number(mem.match(/MemAvailable:\s+(\d+)/)?.[1] ?? 0) * 1024;
        if (total) {
            const used = total - avail;
            this._setLabelText(this._ram.value, `${Math.round(used / total * 100)}% · ${(used / 1073741824).toFixed(1)}/${(total / 1073741824).toFixed(0)}G`);
            this._ram.spark.push(used / total);
        }

        // NET from /proc/net/dev — per-interface deltas skip newly appeared interfaces for 1 tick
        const curIfaces = new Map();
        for (const line of readText('/proc/net/dev').split('\n').slice(2)) {
            const [rawIface, rest] = line.split(':');
            if (!rest) continue;
            const iface = rawIface.trim();
            if (!iface || iface === 'lo') continue;
            const cols = rest.trim().split(/\s+/).map(Number);
            curIfaces.set(iface, {rx: cols[0] || 0, tx: cols[8] || 0});
        }
        const now = GLib.get_monotonic_time();
        if (this._netPrevIfaces && this._netPrevTime > 0) {
            const sec = (now - this._netPrevTime) / 1e6;
            if (sec >= 0.2) {
                let drx = 0, dtx = 0;
                for (const [iface, cur] of curIfaces) {
                    const prev = this._netPrevIfaces.get(iface);
                    if (!prev) continue; // Newly appeared interface (e.g. VPN/Wi-Fi): avoid fake spike
                    if (cur.rx >= prev.rx) drx += (cur.rx - prev.rx);
                    if (cur.tx >= prev.tx) dtx += (cur.tx - prev.tx);
                }
                const down = drx / sec;
                const upRate = dtx / sec;
                this._netMax = Math.max(64 * 1024, this._netMax * 0.97, down, upRate);
                this._setLabelText(this._net.value, `${this._netName}  ↓${fmtRate(down)} ↑${fmtRate(upRate)}`);
                this._net.spark.push(Math.max(down, upRate) / this._netMax);
            }
        }
        this._netPrevIfaces = curIfaces;
        this._netPrevTime = now;

        // BATTERY
        if (this._bat) {
            const cap = readText(`${this._batPath}/capacity`);
            const status = readText(`${this._batPath}/status`);
            const hot = Boolean(cap && Number(cap) <= 15 && status !== 'Charging');
            const icon = status === 'Charging' ? ' ⚡' : status === 'Full' ? ' ✓' : '';
            this._setLabelText(this._bat.value, cap ? `${cap}%${icon}` : '?');
            if (hot !== this._batHot) {
                this._batHot = hot;
                this._bat.value.style_class = `jos-vital-value${hot ? ' jos-vital-hot' : ''}`;
                this._bat.value.set_style(hot ? 'color: #ff7b89;' : (this._theme ? `color: ${this._theme.textColor};` : null));
            }
        }
    }

    _getProp(path, iface, prop, cb) {
        Gio.DBus.system.call('org.freedesktop.NetworkManager', path, 'org.freedesktop.DBus.Properties', 'Get',
            new GLib.Variant('(ss)', [iface, prop]), new GLib.VariantType('(v)'), Gio.DBusCallFlags.NONE,
            2000, this._cancellable, (conn, res) => {
                if (this._destroyed) return;
                try { cb(conn.call_finish(res).recursiveUnpack()[0]); } catch (_) { cb(null); }
            });
    }

    _updateNetName() {
        if (this._destroyed || !this.actor?.visible) return;
        const apply = name => {
            this._netName = name;
            if (!this._netPrevIfaces && this._net) this._net.value.text = name;
        };
        this._getProp('/org/freedesktop/NetworkManager', 'org.freedesktop.NetworkManager', 'PrimaryConnection', path => {
            if (!path || path === '/') { apply('offline'); return; }
            this._getProp(path, 'org.freedesktop.NetworkManager.Connection.Active', 'Id', id => {
                apply(id || 'online');
            });
        });
    }

    _updateDisk() {
        if (this._destroyed || !this.actor?.visible) return;
        Gio.File.new_for_path('/').query_filesystem_info_async('filesystem::size,filesystem::free',
            GLib.PRIORITY_DEFAULT, this._cancellable, (file, res) => {
                if (this._destroyed) return;
                try {
                    const info = file.query_filesystem_info_finish(res);
                    const size = info.get_attribute_uint64('filesystem::size');
                    const free = info.get_attribute_uint64('filesystem::free');
                    this._disk.value.text = size ? `${Math.round((1 - free / size) * 100)}% · ${fmtBytes(free)} free` : '?';
                } catch (_) { this._disk.value.text = '?'; }
            });
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        this._cancellable.cancel();
        try { Main.layoutManager.removeChrome(this.actor); } catch (_) {}
        try { this.actor.destroy(); } catch (_) {}
        this.actor = null;
    }
}
