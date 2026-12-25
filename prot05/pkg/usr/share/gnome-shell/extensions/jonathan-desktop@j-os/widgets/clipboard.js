import Clutter from 'gi://Clutter';
import Meta from 'gi://Meta';
import St from 'gi://St';
import {button, card, vbox, clampText, Sources} from './common.js';

// Password managers (KeePassXC, KDE, Bitwarden, etc.) mark secrets with these MIME types.
const SENSITIVE_MIMES = ['x-kde-passwordManagerHint', 'application/x-kde-passwordManagerHint'];
const MAX_ENTRY_CHARS = 32768;

/**
 * Persistent clipboard history collector owned by extension.js so copies made on
 * BASE WS3 (Google Chrome), BASE WS4 (Classic Ubuntu), or PULSE are never lost
 * when home cards are hidden, AND password-manager hints are checked on EVERY
 * capture (including startup!).
 */
export class ClipboardHistoryService {
    constructor({limit = 8, initialHistory = []} = {}) {
        this._limit = Math.max(1, Number(limit) || 8);
        this._history = Array.isArray(initialHistory)
            ? initialHistory.slice(0, this._limit)
            : [];
        this._clipboard = St.Clipboard.get_default();
        this._selection = global.display.get_selection();
        this._listeners = new Set();
        this._ignoreNext = null;
        this._destroyed = false;

        this._ownerId = this._selection.connect('owner-changed', (_sel, type, source) => {
            if (type === Meta.SelectionType.SELECTION_CLIPBOARD)
                this._onOwnerChanged(source);
        });
        // Respect sensitivity hints on initial capture too (fixes G4-16 password leak)
        this._captureIfSafe(null);
    }

    getHistory() { return [...this._history]; }
    get limit() { return this._limit; }

    subscribe(fn) {
        this._listeners.add(fn);
        return () => this._listeners.delete(fn);
    }

    _notify() {
        for (const fn of [...this._listeners]) {
            try { fn(); } catch (_) {}
        }
    }

    setLimit(limit) {
        this._limit = Math.max(1, Number(limit) || 8);
        this._history = this._history.slice(0, this._limit);
        this._notify();
    }

    clear() {
        this._history = [];
        this._notify();
    }

    copyBack(value) {
        this._ignoreNext = value;
        this._clipboard.set_text(St.ClipboardType.CLIPBOARD, value);
    }

    _hasSensitiveMime(source) {
        let mimes = [];
        try {
            if (source && typeof source.get_mimetypes === 'function')
                mimes = source.get_mimetypes() ?? [];
            else if (typeof this._selection.get_mimetypes === 'function')
                mimes = this._selection.get_mimetypes(Meta.SelectionType.SELECTION_CLIPBOARD) ?? [];
        } catch (_) {
            mimes = [];
        }
        if (mimes.some(m => SENSITIVE_MIMES.includes(m)))
            return {sensitive: true, hasText: false};
        const hasText = !mimes.length || mimes.some(m => m.startsWith('text/') || m === 'UTF8_STRING' || m === 'STRING');
        return {sensitive: false, hasText};
    }

    _onOwnerChanged(source) {
        if (!source || this._destroyed) return;
        this._captureIfSafe(source);
    }

    _captureIfSafe(source) {
        if (this._destroyed) return;
        const {sensitive, hasText} = this._hasSensitiveMime(source);
        if (sensitive || !hasText) return;

        this._clipboard.get_text(St.ClipboardType.CLIPBOARD, (_clip, text) => {
            if (this._destroyed) return;
            // Re-check sensitivity in case ownership changed before async read returned
            if (this._hasSensitiveMime(null).sensitive) return;
            let value = String(text ?? '').trim();
            if (!value) return;
            if (value.length > MAX_ENTRY_CHARS)
                value = value.slice(0, MAX_ENTRY_CHARS);
            if (this._ignoreNext !== null && value === this._ignoreNext) {
                this._ignoreNext = null;
                return;
            }
            this._ignoreNext = null;
            if (value === this._history[0]) return;
            this._history = [value, ...this._history.filter(item => item !== value)].slice(0, this._limit);
            this._notify();
        });
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._listeners.clear();
        if (this._ownerId) {
            try { this._selection.disconnect(this._ownerId); } catch (_) {}
            this._ownerId = 0;
        }
    }
}

/**
 * Numbered clipboard history card backed by a shared ClipboardHistoryService
 * (or its own internal service when instantiated standalone).
 */
export class ClipboardWidget {
    constructor({limit = 8, initialHistory = [], service = null} = {}) {
        this._ownsService = !service;
        this._service = service ?? new ClipboardHistoryService({limit, initialHistory});
        this._sources = new Sources();
        this._flashId = 0;
        this._flashRestore = null;
        this._theme = null;
        this._destroyed = false;

        const ui = card('CLIPBOARD://', 'jos-clipboard-card');
        this.actor = ui.box;
        this._titleLabel = ui.titleLabel;
        this._count = new St.Label({text: '', style_class: 'jos-chip-text', y_align: Clutter.ActorAlign.CENTER});
        this._clearBtn = button('CLEAR', () => this.clear(), 'jos-chip');
        ui.header.add_child(this._count);
        ui.header.add_child(this._clearBtn);
        this._list = vbox({style_class: 'jos-clipboard-list', x_expand: true});
        const scroll = new St.ScrollView({
            hscrollbar_policy: St.PolicyType.NEVER,
            vscrollbar_policy: St.PolicyType.AUTOMATIC,
            overlay_scrollbars: true,
            x_expand: true,
            y_expand: true,
        });
        scroll.set_child(this._list);
        this.actor.add_child(scroll);

        this._unsub = this._service.subscribe(() => this._render());
        this._render();
    }

    applyTheme(theme) {
        if (!theme || this._destroyed) return;
        this._theme = theme;
        this.actor.set_style(`background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
        this._titleLabel.set_style(`color: ${theme.accentColor};`);
        this._count.set_style(`color: ${theme.textMuted};`);
        this._clearBtn.set_style(`color: ${theme.textColor}; border-color: ${theme.accentBorder};`);
        this._render();
    }

    getHistory() {
        return this._service.getHistory();
    }

    setLimit(limit) {
        this._service.setLimit(limit);
    }

    clear() {
        this._service.clear();
    }

    _clearFlash(restore = true) {
        this._flashId = this._sources.remove(this._flashId);
        const fn = this._flashRestore;
        this._flashRestore = null;
        if (restore && fn) fn();
    }

    _copy(value, row) {
        this._clearFlash(true);
        this._service.copyBack(value);
        const label = row.josLabel;
        const old = label.text;
        label.text = '✓ COPIED';
        this._flashRestore = () => { if (!this._destroyed) label.text = old; };
        this._flashId = this._sources.timeout(600, () => {
            this._flashId = 0;
            this._clearFlash(true);
            return false;
        });
    }

    _render() {
        if (this._destroyed) return;
        this._clearFlash(false);
        this._list.destroy_all_children();
        const history = this._service.getHistory();
        const limit = this._service.limit;
        this._count.text = history.length ? `${history.length}/${limit}` : '';
        if (!history.length) {
            this._list.add_child(new St.Label({text: 'Copy something. History starts here.', style_class: 'jos-muted'}));
            return;
        }
        history.forEach((value, index) => {
            const lines = value.split('\n');
            const extra = lines.length > 1 ? `  ⏎+${lines.length - 1}` : '';
            const text = `${String(index + 1).padStart(2, ' ')}  ${clampText(lines[0], 120)}${extra}`;
            const row = button(text, () => this._copy(value, row), 'jos-clipboard-row', {align: 'start', x_expand: true});
            if (this._theme)
                row.josLabel.set_style(`color: ${this._theme.textColor};`);
            this._list.add_child(row);
        });
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        try { this._unsub?.(); } catch (_) {}
        if (this._ownsService)
            this._service.destroy();
        this.actor.destroy();
    }
}
