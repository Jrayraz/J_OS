// Bottom-right digital Clock & Calendar desktop widget (prot04 — Section 1).
//
// Mounted on the J_OS desktop background surface (`_surface`) symmetrically with
// CLIPBOARD:// and SCRATCH:// above it, falling cleanly behind application windows.
//
// Layout:
//   - Top row: 5 interactive navigation chips (Timer, Countdown, Calendar, Clock, World)
//   - Center:  Prominent current system time (+ live running Timer/Countdown pill)
//   - Bottom:  Current date in smaller text
//   - Right-click context menu for quick format toggles & Google Calendar sync

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {button, hbox, vbox, Sources} from './common.js';

const NAV_TABS = [
    {id: 'alarm', label: 'Alarm'},
    {id: 'timer', label: 'Timer'},
    {id: 'countdown', label: 'Countdown'},
    {id: 'calendar', label: 'Calendar'},
    {id: 'clock', label: 'Clock'},
    {id: 'world', label: 'World'},
];

function spawnAlertHelper(args) {
    try {
        Gio.Subprocess.new(['/usr/bin/j-os-alarm-alert', ...args], Gio.SubprocessFlags.NONE);
    } catch (e) {
        console.error(`[JonathanDesktop] Failed to launch j-os-alarm-alert: ${e.message}`);
    }
}

function fmtDuration(totalSec) {
    const s = Math.max(0, Math.floor(totalSec));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    const pad = n => String(n).padStart(2, '0');
    return h > 0 ? `${h}:${pad(m)}:${pad(sec)}` : `${pad(m)}:${pad(sec)}`;
}

export class ClockCalendarWidget {
    /**
     * @param {object} opts
     * @param {Gio.Settings} opts.settings
     * @param {(tab: string) => void} opts.onOpenTab
     */
    constructor({settings, onOpenTab}) {
        this._settings = settings;
        this._onOpenTab = onOpenTab;
        this._theme = null;
        this._navButtons = [];
        this._sources = new Sources();
        this._state = {timer: null, countdown: null};
        this._alarms = [];
        this._monitor = null;
        this._monitorId = 0;
        this._alarmsMonitor = null;
        this._alarmsMonitorId = 0;
        this._menu = null;
        this._menuManager = null;
        this._actorDestroyed = false;
        this._destroyed = false;

        this._stateFile = Gio.File.new_for_path(
            GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'clock-state.json'])
        );
        this._alarmsFile = Gio.File.new_for_path(
            GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'alarms.json'])
        );

        this.actor = vbox({
            style_class: 'jos-card jos-clock-card',
            reactive: true,
            clip_to_allocation: true,
        });
        this.actor.connect('destroy', () => {
            this._actorDestroyed = true;
            this._destroyMenu();
        });

        // Top navigation bar: Alarm | Timer | Countdown | Calendar | Clock | World
        this._navRow = new St.Widget({
            layout_manager: new Clutter.BoxLayout({
                orientation: Clutter.Orientation.HORIZONTAL,
                homogeneous: false,
                spacing: 3,
            }),
            style_class: 'jos-clock-nav',
            x_expand: true,
        });
        for (const tab of NAV_TABS) {
            const btn = button(
                tab.label,
                () => this._onOpenTab?.(tab.id),
                'jos-chip jos-clock-nav-btn',
                {align: 'center', x_expand: true}
            );
            btn.josLabel.clutter_text.ellipsize = Pango.EllipsizeMode.END;
            this._navRow.add_child(btn);
            this._navButtons.push({tab, btn});
        }
        this.actor.add_child(this._navRow);

        // Center clickable clock area (clicking opens Clock tab; right-click opens context menu)
        const centerBox = vbox({
            style_class: 'jos-clock-center',
            x_expand: true,
            y_expand: true,
            x_align: Clutter.ActorAlign.CENTER,
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._timeLabel = new St.Label({
            text: '--:--',
            style_class: 'jos-clock-time',
            x_align: Clutter.ActorAlign.CENTER,
        });
        centerBox.add_child(this._timeLabel);

        this._livePill = new St.Label({
            text: '',
            style_class: 'jos-clock-pill',
            x_align: Clutter.ActorAlign.CENTER,
        });
        this._livePill.visible = false;
        centerBox.add_child(this._livePill);

        this._dateLabel = new St.Label({
            text: '',
            style_class: 'jos-clock-date',
            x_align: Clutter.ActorAlign.CENTER,
        });
        this._dateLabel.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        centerBox.add_child(this._dateLabel);

        this._bodyBtn = new St.Button({
            child: centerBox,
            style_class: 'jos-clock-body-btn',
            reactive: true,
            can_focus: true,
            track_hover: true,
            x_expand: true,
            y_expand: true,
        });
        this._bodyBtn.connect('button-press-event', (_a, event) => {
            const btn = event.get_button();
            if (btn === 3) {
                this._openContextMenu();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });
        this._bodyBtn.connect('clicked', () => this._onOpenTab?.('clock'));
        this.actor.add_child(this._bodyBtn);

        // Watch shared timer/countdown state and alarms written by clock-calendar-helper.py
        try {
            const parent = this._stateFile.get_parent();
            try { parent.make_directory_with_parents(null); } catch (_) {}
            this._monitor = this._stateFile.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, null);
            this._monitorId = this._monitor.connect('changed', () => this._loadState());
        } catch (_) { /* ignore */ }
        try {
            this._alarmsMonitor = this._alarmsFile.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, null);
            this._alarmsMonitorId = this._alarmsMonitor.connect('changed', () => this._loadAlarms());
        } catch (_) { /* ignore */ }
        this._loadState();
        this._loadAlarms();

        this._tick();
        this._sources.seconds(1, () => {
            this._tick();
            return true;
        });
    }

    _openContextMenu() {
        if (this._destroyed || this._actorDestroyed) return;
        this._destroyMenu();
        this._menu = new PopupMenu.PopupMenu(this.actor, 0.5, St.Side.BOTTOM);
        this._menu.actor.add_style_class_name('jos-gear-menu');
        Main.uiGroup.add_child(this._menu.actor);
        this._menuManager = new PopupMenu.PopupMenuManager(this.actor);
        this._menuManager.addMenu(this._menu);

        for (const tab of NAV_TABS) {
            const title = tab.id === 'world'
                ? 'Open World Clock…'
                : (tab.id === 'alarm' ? 'Open Alarm Clock…' : `Open ${tab.label}…`);
            this._menu.addAction(title, () => this._onOpenTab?.(tab.id));
        }
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        const use24 = Boolean(this._settings?.get_boolean('clock-use-24h'));
        this._menu.addAction(use24 ? 'Switch to 12-Hour Clock' : 'Switch to 24-Hour Clock', () => {
            this._settings?.set_boolean('clock-use-24h', !use24);
            this._tick();
        });
        const showSec = Boolean(this._settings?.get_boolean('clock-show-seconds'));
        this._menu.addAction(showSec ? 'Hide Seconds' : 'Show Seconds', () => {
            this._settings?.set_boolean('clock-show-seconds', !showSec);
            this._tick();
        });
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._menu.addAction('Google Calendar Sync Settings…', () => this._onOpenTab?.('gcal'));
        const menuRef = this._menu;
        this._menu.connect('open-state-changed', (_m, isOpen) => {
            if (!isOpen && this._menu === menuRef)
                this._destroyMenu(false);
        });
        this._menu.open(true);
    }

    _destroyMenu(immediate = false) {
        const menu = this._menu;
        this._menu = null;
        this._menuManager = null;
        if (!menu) return;
        try { menu.close(false); } catch (_) {}
        if (immediate) {
            try { menu.destroy(); } catch (_) {}
        } else {
            GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                try { menu.destroy(); } catch (_) {}
                return GLib.SOURCE_REMOVE;
            });
        }
    }

    _loadState() {
        if (this._destroyed) return;
        try {
            const path = this._stateFile.get_path();
            if (!path || !GLib.file_test(path, GLib.FileTest.IS_REGULAR)) {
                this._state = {timer: null, countdown: null};
                this._countdownWasActive = false;
                this._tick();
                return;
            }
            const [ok, bytes] = GLib.file_get_contents(path);
            if (ok) {
                this._state = JSON.parse(new TextDecoder().decode(bytes)) || {};
                const cd = this._state?.countdown;
                if (cd?.running && cd?.started_epoch) {
                    const rem = Number(cd.remaining_sec ?? 0) - Math.max(0, (Date.now() / 1000) - Number(cd.started_epoch));
                    this._countdownWasActive = rem > 0;
                } else {
                    this._countdownWasActive = false;
                }
            }
        } catch (_) {
            /* ignore partial writes */
        }
        this._tick();
    }

    _loadAlarms() {
        if (this._destroyed) return;
        try {
            const path = this._alarmsFile.get_path();
            if (!path || !GLib.file_test(path, GLib.FileTest.IS_REGULAR)) {
                this._alarms = [];
                this._tick();
                return;
            }
            const [ok, bytes] = GLib.file_get_contents(path);
            if (ok) {
                const parsed = JSON.parse(new TextDecoder().decode(bytes));
                this._alarms = Array.isArray(parsed) ? parsed : [];
            }
        } catch (_) {
            /* ignore partial writes */
        }
        this._tick();
    }

    _saveAlarms() {
        try {
            const path = this._alarmsFile.get_path();
            if (path)
                GLib.file_set_contents(path, JSON.stringify(this._alarms, null, 2));
        } catch (_) { /* ignore */ }
    }

    _checkAlarmsDue(now) {
        if (!Array.isArray(this._alarms) || !this._alarms.length) return;
        const hh = now.get_hour();
        const mm = now.get_minute();
        // GLib get_day_of_week(): 1=Mon..7=Sun -> match Python weekday 0=Mon..6=Sun
        const wd = now.get_day_of_week() - 1;
        const nowKey = now.format('%Y-%m-%d %H:%M') ?? '';
        let dirty = false;

        for (const al of this._alarms) {
            if (!al || !al.enabled) continue;
            if (Number(al.hour) !== hh || Number(al.minute) !== mm) continue;
            const days = Array.isArray(al.days) ? al.days.map(Number) : [];
            if (days.length > 0 && !days.includes(wd)) continue;
            if (al.last_fired_key === nowKey) continue;

            al.last_fired_key = nowKey;
            dirty = true;
            const pad = n => String(n).padStart(2, '0');
            spawnAlertHelper([
                '--mode', 'alarm',
                '--alarm-id', String(al.id ?? ''),
                '--label', String(al.label ?? 'J_OS Alarm'),
                '--time', `${pad(hh)}:${pad(mm)}`,
                '--sound', String(al.sound ?? 'classic'),
            ]);
        }
        if (dirty)
            this._saveAlarms();
    }

    _nextArmedAlarmBadge(now) {
        if (!Array.isArray(this._alarms) || !this._alarms.length) return '';
        const armed = this._alarms.filter(a => a && a.enabled);
        if (!armed.length) return '';
        const nowMin = (now.get_hour() * 60) + now.get_minute();
        const nowWd = now.get_day_of_week() - 1;
        let best = armed[0];
        let bestDelta = Number.POSITIVE_INFINITY;
        for (const al of armed) {
            const hh = Number(al.hour) || 0;
            const mm = Number(al.minute) || 0;
            const alMin = hh * 60 + mm;
            const days = Array.isArray(al.days) ? al.days.map(Number) : [];
            for (let off = 0; off < 8; off++) {
                const candWd = (nowWd + off) % 7;
                if (days.length > 0 && !days.includes(candWd)) continue;
                const delta = off * 1440 + (alMin - nowMin);
                if (delta > 0 && delta < bestDelta) {
                    bestDelta = delta;
                    best = al;
                    break;
                }
            }
        }
        const use24 = Boolean(this._settings?.get_boolean('clock-use-24h'));
        const hh = Number(best.hour) || 0;
        const mm = Number(best.minute) || 0;
        const pad = n => String(n).padStart(2, '0');
        let tStr;
        if (use24) {
            tStr = `${pad(hh)}:${pad(mm)}`;
        } else {
            const ampm = hh < 12 ? 'AM' : 'PM';
            const h12 = hh % 12 || 12;
            tStr = `${h12}:${pad(mm)} ${ampm}`;
        }
        return armed.length > 1 ? `⏰ ${tStr} (+${armed.length - 1})` : `⏰ ${tStr}`;
    }

    _clearExpiredCountdownState() {
        const cd = this._state?.countdown;
        if (!cd || !cd.running) return;
        cd.running = false;
        cd.remaining_sec = 0;
        cd.started_epoch = 0;
        try {
            const path = this._stateFile.get_path();
            if (path)
                GLib.file_set_contents(path, JSON.stringify(this._state, null, 2));
        } catch (_) { /* ignore */ }
    }

    _formatLivePill(now) {
        const parts = [];
        const nowEpoch = Date.now() / 1000;
        const tm = this._state?.timer;
        if (tm && (tm.running || (tm.elapsed_sec ?? 0) > 0)) {
            let elapsed = Number(tm.elapsed_sec ?? 0);
            if (tm.running && tm.started_epoch)
                elapsed += Math.max(0, nowEpoch - Number(tm.started_epoch));
            parts.push(`⏱ ${fmtDuration(elapsed)}${tm.running ? '' : ' (paused)'}`);
        }
        const cd = this._state?.countdown;
        if (cd && (cd.running || (cd.remaining_sec ?? 0) > 0)) {
            let rem = Number(cd.remaining_sec ?? 0);
            if (cd.running && cd.started_epoch)
                rem = Math.max(0, rem - Math.max(0, nowEpoch - Number(cd.started_epoch)));
            if (rem > 0) {
                if (cd.running) this._countdownWasActive = true;
                parts.push(`⏳ ${fmtDuration(rem)}${cd.running ? '' : ' (paused)'}`);
            } else if (cd.running) {
                // Countdown expired — mute background audio, play completion chime, notify, and clear running flag
                const shouldNotify = Boolean(this._countdownWasActive);
                const cdLabel = String(cd.label || 'Countdown Finished').trim() || 'Countdown Finished';
                this._countdownWasActive = false;
                this._clearExpiredCountdownState();
                if (shouldNotify)
                    spawnAlertHelper(['--mode', 'countdown', '--label', cdLabel]);
            }
        }
        const alarmBadge = now ? this._nextArmedAlarmBadge(now) : '';
        if (alarmBadge)
            parts.push(alarmBadge);
        return parts.join('  •  ');
    }

    _tick() {
        if (this._destroyed || this._actorDestroyed || !this.actor) return;
        const now = GLib.DateTime.new_now_local();
        if (!now) return;

        this._checkAlarmsDue(now);

        const use24 = Boolean(this._settings?.get_boolean('clock-use-24h'));
        const showSec = Boolean(this._settings?.get_boolean('clock-show-seconds'));
        const fmt = use24
            ? (showSec ? '%H:%M:%S' : '%H:%M')
            : (showSec ? '%I:%M:%S %p' : '%I:%M %p');
        let timeStr = now.format(fmt) ?? '--:--';
        if (!use24 && timeStr.startsWith('0'))
            timeStr = timeStr.slice(1);
        if (this._timeLabel.text !== timeStr)
            this._timeLabel.text = timeStr;

        const dateStr = now.format('%A, %B %-d, %Y') ?? '';
        if (this._dateLabel.text !== dateStr)
            this._dateLabel.text = dateStr;

        const pill = this._formatLivePill(now);
        if (pill) {
            if (this._livePill.text !== pill) this._livePill.text = pill;
            if (!this._livePill.visible) this._livePill.visible = true;
        } else if (this._livePill.visible) {
            this._livePill.visible = false;
        }
    }

    refresh() {
        this._tick();
    }

    setSize(_w, h) {
        if (this._destroyed || this._actorDestroyed) return;
        this._fontPx = h >= 140 ? 28 : h >= 120 ? 24 : 20;
        this._timeLabel.set_style(
            `font-size: ${this._fontPx}px; color: ${this._theme?.textColor ?? '#e7fbff'};`
        );
    }

    applyTheme(theme) {
        if (!theme || this._destroyed || this._actorDestroyed) return;
        this._theme = theme;
        this.actor.set_style(
            `background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`
        );
        this._timeLabel.set_style(`font-size: ${this._fontPx ?? 24}px; color: ${theme.textColor};`);
        this._dateLabel.set_style(`color: ${theme.textMuted};`);
        this._livePill.set_style(`color: ${theme.accentColor};`);
        for (const {btn} of this._navButtons) {
            btn.set_style(`border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
            btn.josLabel.set_style(`color: ${theme.textColor};`);
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        this._destroyMenu(true);
        if (this._monitor) {
            if (this._monitorId) { try { this._monitor.disconnect(this._monitorId); } catch (_) {} }
            try { this._monitor.cancel(); } catch (_) {}
            this._monitor = null;
        }
        if (this._alarmsMonitor) {
            if (this._alarmsMonitorId) { try { this._alarmsMonitor.disconnect(this._alarmsMonitorId); } catch (_) {} }
            try { this._alarmsMonitor.cancel(); } catch (_) {}
            this._alarmsMonitor = null;
        }
        if (!this._actorDestroyed && this.actor) {
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
