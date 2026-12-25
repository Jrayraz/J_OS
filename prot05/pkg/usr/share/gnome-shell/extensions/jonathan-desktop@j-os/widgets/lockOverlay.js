// Lock screen widgets overlay.
//
// Mounted on Main.layoutManager.screenShieldGroup when the session is locked.
// Outer container is non-reactive so GNOME's lock-screen clock and password
// prompt stay untouched in the center column.
//
// Each enabled widget starts SOLID BLACK with a lock icon. Pressing the lock
// icon opens a PIN entry pad (clickable digits + full printable ASCII keyboard
// input up to 64 chars). Entering the PIN configured in J_OS Desktop Settings
// reveals THAT widget's live data. Closing/locking cleanly returns keyboard
// focus to GNOME's ScreenShield unlock dialog.

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {hbox, vbox, button, clampText, Sources} from './common.js';
import {MediaWidget} from './media.js';
import {NodeWidget} from './node.js';
import {ScratchWidget} from './scratch.js';
import {verifyPin} from '../lib/theme.js';

const MAX_PIN_LEN = 64;
const MAX_FAILED_BEFORE_BACKOFF = 5;

const TITLES = {
    media: 'NOW PLAYING://',
    node: 'NODE://',
    clipboard: 'CLIPBOARD://',
    scratch: 'SCRATCH://',
};

const SLOTS = {
    media: 'topLeft',
    node: 'bottomLeft',
    clipboard: 'topRight',
    scratch: 'bottomRight',
};

function returnFocusToScreenShield() {
    try {
        if (Main.screenShield?._dialog && typeof Main.screenShield._dialog.grab_key_focus === 'function')
            Main.screenShield._dialog.grab_key_focus();
        else
            global.stage.set_key_focus(null);
    } catch (_) { /* ignore */ }
}

class LockCard {
    constructor({name, settings, theme, getClipboardHistory}) {
        this._name = name;
        this._settings = settings;
        this._theme = theme;
        this._getClipboardHistory = getClipboardHistory;
        this._pinBuffer = '';
        this._pinDisplay = null;
        this._failedAttempts = 0;
        this._lockedUntilUs = 0;
        this._state = 'locked'; // 'locked' | 'pin' | 'unlocked'
        this._liveWidget = null;
        this._width = 320;
        this._height = 240;
        this._sources = new Sources();
        this._destroyed = false;

        this.actor = vbox({
            style_class: 'jos-lock-card',
            reactive: true,
            can_focus: true,
            clip_to_allocation: true,
        });

        this.actor.connect('destroy', () => {
            this._destroyed = true;
            this._pinDisplay = null;
            this._sources.clear();
            if (this._liveWidget) {
                try { this._liveWidget.destroy(); } catch (_) {}
                this._liveWidget = null;
            }
        });

        this.actor.connect('key-press-event', (_a, event) => {
            if (this._state !== 'pin') return Clutter.EVENT_PROPAGATE;
            const sym = event.get_key_symbol();
            if (sym === Clutter.KEY_Escape) { this._showLocked(); return Clutter.EVENT_STOP; }
            if (sym === Clutter.KEY_BackSpace) { this._backspace(); return Clutter.EVENT_STOP; }
            if (sym === Clutter.KEY_Return || sym === Clutter.KEY_KP_Enter) { this._submitPin(); return Clutter.EVENT_STOP; }
            const uni = event.get_key_unicode();
            if (uni >= 0x20 && uni <= 0x7e) {
                this._appendDigit(String.fromCharCode(uni));
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });

        this._showLocked(false);
    }

    setSize(w, h) {
        this._width = w;
        this._height = h;
        this.actor.set_size(w, h);
        this._liveWidget?.setSize?.(w, h - 28);
    }

    _clearContent() {
        this._pinDisplay = null;
        if (this._liveWidget) {
            try { this._liveWidget.destroy(); } catch (_) {}
            this._liveWidget = null;
        }
        this.actor.destroy_all_children();
    }

    _showLocked(releaseFocus = true) {
        this._state = 'locked';
        this._pinBuffer = '';
        this._clearContent();
        this.actor.style_class = 'jos-lock-card jos-lock-card-black';
        this.actor.set_style(null);
        if (releaseFocus) returnFocusToScreenShield();

        const header = hbox({style_class: 'jos-lock-header'});
        const title = new St.Label({text: TITLES[this._name], style_class: 'jos-lock-title', x_expand: true});
        header.add_child(title);
        this.actor.add_child(header);

        const center = vbox({
            style_class: 'jos-lock-center',
            x_expand: true,
            y_expand: true,
            x_align: Clutter.ActorAlign.CENTER,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const lockIcon = new St.Icon({
            icon_name: 'changes-prevent-symbolic',
            icon_size: 36,
            style_class: 'jos-lock-icon',
        });
        const lockBtn = new St.Button({
            child: lockIcon,
            style_class: 'jos-lock-btn',
            reactive: true,
            can_focus: true,
            track_hover: true,
        });
        lockBtn.connect('clicked', () => this._showPinPad());
        center.add_child(lockBtn);
        center.add_child(new St.Label({
            text: 'Press lock to enter PIN',
            style_class: 'jos-lock-hint',
            x_align: Clutter.ActorAlign.CENTER,
        }));
        this.actor.add_child(center);
    }

    _showPinPad() {
        const storedHash = this._settings.get_string('lockscreen-pin-hash');
        this._state = 'pin';
        this._pinBuffer = '';
        this._clearContent();
        this.actor.style_class = 'jos-lock-card jos-lock-card-black';

        const header = hbox({style_class: 'jos-lock-header'});
        header.add_child(new St.Label({text: `${TITLES[this._name]} UNLOCK`, style_class: 'jos-lock-title', x_expand: true}));
        header.add_child(button('✕', () => this._showLocked(), 'jos-chip'));
        this.actor.add_child(header);

        if (!storedHash) {
            const msg = new St.Label({
                text: 'No PIN configured yet.\nSet one in J_OS Desktop Settings.',
                style_class: 'jos-lock-error',
                x_expand: true,
                y_expand: true,
                x_align: Clutter.ActorAlign.CENTER,
                y_align: Clutter.ActorAlign.CENTER,
            });
            msg.clutter_text.line_wrap = true;
            this.actor.add_child(msg);
            return;
        }

        this._pinDisplay = new St.Label({
            text: 'Enter PIN',
            style_class: 'jos-pin-display',
            x_expand: true,
            x_align: Clutter.ActorAlign.CENTER,
        });
        if (this._theme)
            this._pinDisplay.set_style(`color: ${this._theme.accentColor};`);
        this.actor.add_child(this._pinDisplay);

        // Compact clickable digit keypad (+ full printable ASCII keyboard input)
        const pad = vbox({style_class: 'jos-pin-pad', x_expand: true, y_expand: true, y_align: Clutter.ActorAlign.CENTER});
        const rows = [
            ['1', '2', '3', '4', '5'],
            ['6', '7', '8', '9', '0'],
        ];
        for (const digits of rows) {
            const r = hbox({style_class: 'jos-pin-row', x_align: Clutter.ActorAlign.CENTER});
            for (const d of digits) {
                r.add_child(button(d, () => this._appendDigit(d), 'jos-pin-key'));
            }
            pad.add_child(r);
        }
        const actions = hbox({style_class: 'jos-pin-row', x_align: Clutter.ActorAlign.CENTER});
        actions.add_child(button('⌫', () => this._backspace(), 'jos-pin-action'));
        const unlockBtn = button('UNLOCK', () => this._submitPin(), 'jos-pin-action jos-chip-active');
        if (this._theme) {
            unlockBtn.set_style(`background-color: ${this._theme.accentColor}; border-color: ${this._theme.accentColor}; color: #061016;`);
            unlockBtn.josLabel.set_style('color: #061016;');
        }
        actions.add_child(unlockBtn);
        pad.add_child(actions);
        this.actor.add_child(pad);
        this.actor.grab_key_focus();
    }

    _updatePinDisplay() {
        if (!this._pinDisplay) return;
        this._pinDisplay.remove_style_class_name('jos-lock-error');
        const dots = this._pinBuffer.length <= 16
            ? '● '.repeat(this._pinBuffer.length).trim()
            : `${'●'.repeat(14)} (${this._pinBuffer.length})`;
        this._pinDisplay.text = this._pinBuffer ? dots : 'Enter PIN';
    }

    _appendDigit(d) {
        if (this._pinBuffer.length >= MAX_PIN_LEN) return;
        this._pinBuffer += d;
        this._updatePinDisplay();
    }

    _backspace() {
        this._pinBuffer = this._pinBuffer.slice(0, -1);
        this._updatePinDisplay();
    }

    _submitPin() {
        const now = GLib.get_monotonic_time();
        if (now < this._lockedUntilUs) {
            const remSec = Math.max(1, Math.ceil((this._lockedUntilUs - now) / 1e6));
            if (this._pinDisplay) {
                this._pinDisplay.text = `Wait ${remSec}s…`;
                this._pinDisplay.add_style_class_name('jos-lock-error');
            }
            return;
        }
        const storedHash = this._settings.get_string('lockscreen-pin-hash');
        if (verifyPin(this._pinBuffer, storedHash)) {
            this._failedAttempts = 0;
            this._lockedUntilUs = 0;
            this._showUnlocked();
        } else {
            this._failedAttempts++;
            this._pinBuffer = '';
            let msg = 'Wrong PIN';
            if (this._failedAttempts >= MAX_FAILED_BEFORE_BACKOFF) {
                const shift = Math.min(4, this._failedAttempts - MAX_FAILED_BEFORE_BACKOFF);
                const backoffSec = Math.min(15, 3 * (2 ** shift));
                this._lockedUntilUs = now + backoffSec * 1e6;
                msg = `Wrong PIN — wait ${backoffSec}s`;
            }
            if (this._pinDisplay) {
                this._pinDisplay.text = msg;
                this._pinDisplay.add_style_class_name('jos-lock-error');
            }
        }
    }

    _showUnlocked() {
        this._state = 'unlocked';
        this._pinBuffer = '';
        this._clearContent();
        returnFocusToScreenShield();
        this.actor.style_class = 'jos-lock-card jos-lock-card-unlocked';
        if (this._theme) {
            this.actor.set_style(
                `background-color: ${this._theme.widgetBg}; border-color: ${this._theme.accentBorder}; color: ${this._theme.textColor};`);
        }

        const topBar = hbox({style_class: 'jos-lock-unlocked-bar'});
        const unlockedLbl = new St.Label({text: 'UNLOCKED', style_class: 'jos-chip-text', x_expand: true, y_align: Clutter.ActorAlign.CENTER});
        if (this._theme) unlockedLbl.set_style(`color: ${this._theme.accentMuted};`);
        topBar.add_child(unlockedLbl);
        topBar.add_child(button('🔒 LOCK', () => this._showLocked(), 'jos-chip'));
        this.actor.add_child(topBar);

        const content = new St.Bin({x_expand: true, y_expand: true, x_align: Clutter.ActorAlign.FILL, y_align: Clutter.ActorAlign.FILL});
        this.actor.add_child(content);

        try {
            if (this._name === 'media') {
                this._liveWidget = new MediaWidget();
                this._liveWidget.applyTheme(this._theme);
                this._liveWidget.setSize(this._width, this._height - 32);
                content.set_child(this._liveWidget.actor);
            } else if (this._name === 'node') {
                this._liveWidget = new NodeWidget({
                    onModeRequest: () => {},
                    getPriority: () => this._settings.get_int('node-max-priority'),
                    readOnly: true,
                });
                this._liveWidget.applyTheme(this._theme);
                this._liveWidget.setSize(this._width, this._height - 32);
                content.set_child(this._liveWidget.actor);
            } else if (this._name === 'scratch') {
                this._liveWidget = new ScratchWidget({onOpen: () => {}, readOnly: true});
                this._liveWidget.applyTheme(this._theme);
                this._liveWidget.setSize(this._width, this._height - 32);
                content.set_child(this._liveWidget.actor);
            } else if (this._name === 'clipboard') {
                const list = vbox({style_class: 'jos-clipboard-list', x_expand: true, y_expand: true});
                const items = this._getClipboardHistory?.() ?? [];
                if (!items.length) {
                    list.add_child(new St.Label({text: 'Clipboard history is empty.', style_class: 'jos-muted'}));
                } else {
                    items.forEach((val, idx) => {
                        const first = val.split('\n')[0];
                        const rowLbl = new St.Label({
                            text: `${String(idx + 1).padStart(2, ' ')}  ${clampText(first, 64)}`,
                            style_class: 'jos-clipboard-row',
                            x_expand: true,
                        });
                        if (this._theme) rowLbl.set_style(`color: ${this._theme.textColor};`);
                        list.add_child(rowLbl);
                    });
                }
                const scroll = new St.ScrollView({
                    hscrollbar_policy: St.PolicyType.NEVER,
                    vscrollbar_policy: St.PolicyType.AUTOMATIC,
                    overlay_scrollbars: true,
                    x_expand: true,
                    y_expand: true,
                });
                scroll.set_child(list);
                content.set_child(scroll);
            }
        } catch (e) {
            content.set_child(new St.Label({text: `Widget unavailable: ${e.message}`, style_class: 'jos-muted'}));
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        this._clearContent();
        try { this.actor.destroy(); } catch (_) {}
    }
}

export class LockWidgetsOverlay {
    constructor({settings, layout, theme, getClipboardHistory}) {
        this._cards = [];
        this._destroyed = false;

        const m = layout?.monitor ?? Main.layoutManager.primaryMonitor;
        if (!m || !layout) return;

        this.actor = new St.Widget({
            name: 'JonathanDesktopLockOverlay',
            reactive: false,
            x: m.x,
            y: m.y,
            width: m.width,
            height: m.height,
        });

        for (const [name, key] of [
            ['media', 'media-enabled'],
            ['node', 'node-enabled'],
            ['clipboard', 'clipboard-enabled'],
            ['scratch', 'scratch-enabled'],
        ]) {
            if (!settings.get_boolean(key)) continue;
            const r = layout.slots[SLOTS[name]];
            if (!r) continue;
            const card = new LockCard({name, settings, theme, getClipboardHistory});
            card.actor.set_position(r.x - m.x, r.y - m.y);
            card.setSize(r.width, r.height);
            this.actor.add_child(card.actor);
            this._cards.push(card);
        }

        try {
            Main.layoutManager.screenShieldGroup.add_child(this.actor);
        } catch (e) {
            console.error(`[JonathanDesktop] lock overlay mount failed: ${e.message}`);
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        for (const card of this._cards) card.destroy();
        this._cards = [];
        if (this.actor) {
            try { this.actor.destroy(); } catch (_) {}
            this.actor = null;
        }
    }
}
