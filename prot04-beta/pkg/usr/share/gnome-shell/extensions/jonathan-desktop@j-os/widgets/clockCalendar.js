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
    {id: 'timer', label: 'Timer'},
    {id: 'countdown', label: 'Countdown'},
    {id: 'calendar', label: 'Calendar'},
    {id: 'clock', label: 'Clock'},
    {id: 'world', label: 'World'},
];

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
        this._monitor = null;
        this._monitorId = 0;
        this._menu = null;
        this._menuManager = null;
        this._actorDestroyed = false;
        this._destroyed = false;

        this._stateFile = Gio.File.new_for_path(
            GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'clock-state.json'])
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

        // Top navigation bar: Timer | Countdown | Calendar | Clock | World
        this._navRow = new St.Widget({
            layout_manager: new Clutter.BoxLayout({
                orientation: Clutter.Orientation.HORIZONTAL,
                homogeneous: false,
                spacing: 4,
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

        // Watch shared timer/countdown state written by clock-calendar-helper.py
        try {
            const parent = this._stateFile.get_parent();
            try { parent.make_directory_with_parents(null); } catch (_) {}
            this._monitor = this._stateFile.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, null);
            this._monitorId = this._monitor.connect('changed', () => this._loadState());
        } catch (_) { /* ignore */ }
        this._loadState();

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
            const title = tab.id === 'world' ? 'Open World Clock…' : `Open ${tab.label}…`;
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
        this._menu.open(true);
    }

    _destroyMenu() {
        try { this._menu?.close(false); } catch (_) {}
        try { this._menu?.destroy(); } catch (_) {}
        this._menu = null;
        this._menuManager = null;
    }

    _loadState() {
        if (this._destroyed) return;
        try {
            const path = this._stateFile.get_path();
            if (!path || !GLib.file_test(path, GLib.FileTest.IS_REGULAR)) {
                this._state = {timer: null, countdown: null};
                return;
            }
            const [ok, bytes] = GLib.file_get_contents(path);
            if (ok)
                this._state = JSON.parse(new TextDecoder().decode(bytes)) || {};
        } catch (_) {
            /* ignore partial writes */
        }
    }

    _formatLivePill() {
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
            if (rem > 0 || cd.running)
                parts.push(`⏳ ${fmtDuration(rem)}${cd.running ? '' : ' (paused)'}`);
        }
        return parts.join('  •  ');
    }

    _tick() {
        if (this._destroyed || this._actorDestroyed || !this.actor) return;
        const now = GLib.DateTime.new_now_local();
        if (!now) return;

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

        const pill = this._formatLivePill();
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
        this._destroyMenu();
        if (this._monitor) {
            if (this._monitorId) { try { this._monitor.disconnect(this._monitorId); } catch (_) {} }
            try { this._monitor.cancel(); } catch (_) {}
            this._monitor = null;
        }
        if (!this._actorDestroyed && this.actor) {
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
