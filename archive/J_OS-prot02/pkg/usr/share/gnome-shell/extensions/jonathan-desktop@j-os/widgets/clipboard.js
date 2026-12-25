import Clutter from 'gi://Clutter';
import Meta from 'gi://Meta';
import St from 'gi://St';
import {button, card, vbox, clampText, Sources} from './common.js';

// Password managers (KeePassXC, KDE, many others) mark secrets with this.
const SENSITIVE_MIMES = ['x-kde-passwordManagerHint'];

/**
 * Numbered clipboard history.
 *  - Event driven via Meta.Selection 'owner-changed' (no 1 s polling).
 *  - Skips clipboard content flagged as sensitive by password managers.
 *  - History survives layout / settings changes (widget is not rebuilt).
 *  - Click a row to copy it back; CLEAR wipes the history.
 */
export class ClipboardWidget {
    constructor({limit = 8}) {
        this._limit = limit;
        this._history = [];
        this._clipboard = St.Clipboard.get_default();
        this._sources = new Sources();
        this._flashId = 0;
        this._flashRestore = null;
        this._ignoreNext = null;
        this._destroyed = false;

        const ui = card('CLIPBOARD://', 'jos-clipboard-card');
        this.actor = ui.box;
        this._titleLabel = ui.titleLabel;
        this._count = new St.Label({text: '', style_class: 'jos-chip-text', y_align: Clutter.ActorAlign.CENTER});
        ui.header.add_child(this._count);
        ui.header.add_child(button('CLEAR', () => this.clear(), 'jos-chip'));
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

        this._selection = global.display.get_selection();
        this._ownerId = this._selection.connect('owner-changed', (_sel, type, source) => {
            if (type === Meta.SelectionType.SELECTION_CLIPBOARD) this._onOwnerChanged(source);
        });
        this._capture();
        this._render();
    }

    applyTheme(theme) {
        if (!theme || this._destroyed) return;
        this.actor.set_style(`background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
        this._titleLabel.set_style(`color: ${theme.accentColor};`);
    }

    getHistory() {
        return [...this._history];
    }

    setLimit(limit) {
        this._limit = limit;
        this._history = this._history.slice(0, limit);
        this._render();
    }

    clear() {
        this._history = [];
        this._render();
    }

    _onOwnerChanged(source) {
        if (!source) return;
        let mimes = [];
        try { mimes = source.get_mimetypes() ?? []; } catch (_) {}
        if (mimes.some(m => SENSITIVE_MIMES.includes(m))) return;
        if (!mimes.some(m => m.startsWith('text/') || m === 'UTF8_STRING' || m === 'STRING')) return;
        this._capture();
    }

    _capture() {
        this._clipboard.get_text(St.ClipboardType.CLIPBOARD, (_clip, text) => {
            if (this._destroyed) return;
            const value = String(text ?? '').trim();
            if (!value) return;
            if (this._ignoreNext !== null && value === this._ignoreNext) {
                this._ignoreNext = null;
                return;
            }
            this._ignoreNext = null;
            if (value === this._history[0]) return;
            this._history = [value, ...this._history.filter(item => item !== value)].slice(0, this._limit);
            this._render();
        });
    }

    _clearFlash(restore = true) {
        this._flashId = this._sources.remove(this._flashId);
        const fn = this._flashRestore;
        this._flashRestore = null;
        if (restore && fn) fn();
    }

    _copy(value, row) {
        this._clearFlash(true);
        this._ignoreNext = value;
        this._clipboard.set_text(St.ClipboardType.CLIPBOARD, value);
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
        this._count.text = this._history.length ? `${this._history.length}/${this._limit}` : '';
        if (!this._history.length) {
            this._list.add_child(new St.Label({text: 'Copy something. History starts here.', style_class: 'jos-muted'}));
            return;
        }
        this._history.forEach((value, index) => {
            const lines = value.split('\n');
            const extra = lines.length > 1 ? `  ⏎+${lines.length - 1}` : '';
            const text = `${String(index + 1).padStart(2, ' ')}  ${clampText(lines[0], 120)}${extra}`;
            const row = button(text, () => this._copy(value, row), 'jos-clipboard-row', {align: 'start', x_expand: true});
            this._list.add_child(row);
        });
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        if (this._ownerId) this._selection.disconnect(this._ownerId);
        this.actor.destroy();
    }
}
