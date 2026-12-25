import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import {card, hbox, vbox, button, escapeMarkup, Sources} from './common.js';

const LINE_HEIGHT = 24;
const PRIORITY_CLASS = ['err', 'err', 'err', 'err', 'warn', 'info', 'info', 'info'];
const LEVEL_CYCLE = [
    {prio: 6, label: 'ALL'},
    {prio: 4, label: 'WARN'},
    {prio: 3, label: 'ERR'},
];

function levelLabel(prio) {
    if (prio <= 3) return 'ERR';
    if (prio <= 4) return 'WARN';
    return 'ALL';
}

export class NodeWidget {
    constructor({onModeRequest, getPriority, setPriority, readOnly = false}) {
        this._onModeRequest = onModeRequest;
        this._getPriority = getPriority ?? (() => 4);
        this._setPriority = setPriority ?? null;
        this._readOnly = readOnly;
        this._termMode = false;
        this._maxLines = 7;
        this._visibleLines = [];
        this._lastRenderKey = null;
        this._copyFlashId = 0;
        this._proc = null;
        this._theme = null;
        this._destroyed = false;
        this._cancellable = new Gio.Cancellable();
        this._sources = new Sources();

        const ui = card('NODE://', 'jos-node-card');
        this.actor = ui.box;
        this._titleLabel = ui.titleLabel;
        this._header = ui.header;

        if (!readOnly) {
            const modes = hbox({style_class: 'jos-mode-switch'});
            this._levelButton = button(levelLabel(this._getPriority()), () => this._cycleLevel(), 'jos-chip');
            this._copyButton = button('COPY', () => this._copyVisible(), 'jos-chip');
            this._logButton = button('LOG', () => this.setMode(false), 'jos-chip jos-chip-active');
            this._termButton = button('TERM', () => this.setMode(true), 'jos-chip');
            modes.add_child(this._levelButton);
            modes.add_child(this._copyButton);
            modes.add_child(this._logButton);
            modes.add_child(this._termButton);
            ui.header.add_child(modes);
        }

        this._list = vbox({style_class: 'jos-log-list', x_expand: true, y_expand: true, clip_to_allocation: true});
        this.actor.add_child(this._list);
        this._setPlaceholder('Reading journal…');

        this._clickId = readOnly ? 0 : this._titleLabel.connect('button-press-event', (_a, event) => {
            if (event.get_state() & Clutter.ModifierType.SHIFT_MASK) {
                this.setMode(!this._termMode);
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_PROPAGATE;
        });

        // Initial fetch runs immediately; periodic 5s timer skips when unmapped (e.g. lock screen)
        this.refresh(true);
        this._sources.seconds(5, () => { this.refresh(false); return true; });
    }

    _cycleLevel() {
        const cur = this._getPriority();
        const curLabel = levelLabel(cur);
        const idx = LEVEL_CYCLE.findIndex(x => x.label === curLabel);
        const next = LEVEL_CYCLE[(idx + 1) % LEVEL_CYCLE.length];
        if (this._setPriority) this._setPriority(next.prio);
        if (this._levelButton) this._levelButton.josLabel.text = next.label;
        this.refresh(true);
    }

    _applyChipTheme() {
        if (!this._theme || this._readOnly || this._destroyed) return;
        const theme = this._theme;
        const activeStyle = `background-color: ${theme.accentColor}; border-color: ${theme.accentColor}; color: #061016;`;
        const idleStyle = `border-color: ${theme.accentBorder}; color: ${theme.textColor};`;
        if (this._levelButton) this._levelButton.set_style(idleStyle);
        if (this._copyButton) this._copyButton.set_style(idleStyle);
        if (this._logButton) {
            this._logButton.set_style(this._termMode ? idleStyle : activeStyle);
            this._logButton.josLabel.set_style(this._termMode ? `color: ${theme.textColor};` : 'color: #061016;');
        }
        if (this._termButton) {
            this._termButton.set_style(this._termMode ? activeStyle : idleStyle);
            this._termButton.josLabel.set_style(this._termMode ? 'color: #061016;' : `color: ${theme.textColor};`);
        }
    }

    applyTheme(theme) {
        if (!theme || this._destroyed) return;
        this._theme = theme;
        this.actor.set_style(`background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
        this._titleLabel.set_style(`color: ${theme.accentColor};`);
        this._applyChipTheme();
    }

    setSize(_width, height) {
        const lines = Math.max(3, Math.floor((height - 76) / LINE_HEIGHT));
        if (lines !== this._maxLines) {
            this._maxLines = lines;
            this.refresh(true);
        }
    }

    /** @param {boolean} term  @param {boolean} notify  ask extension to show/hide terminal */
    setMode(term, notify = true) {
        if (this._readOnly) return;
        this._termMode = term;
        this._logButton.style_class = `jos-button jos-chip${term ? '' : ' jos-chip-active'}`;
        this._termButton.style_class = `jos-button jos-chip${term ? ' jos-chip-active' : ''}`;
        this._applyChipTheme();
        if (!term) this.refresh(true);
        if (notify) this._onModeRequest?.(term);
    }

    _copyVisible() {
        const text = this._visibleLines.join('\n').trim();
        this._copyFlashId = this._sources.remove(this._copyFlashId);
        if (text) {
            St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, text);
            this._copyButton.josLabel.text = '✓ COPIED';
        } else {
            this._copyButton.josLabel.text = 'EMPTY';
        }
        this._copyFlashId = this._sources.timeout(700, () => {
            this._copyFlashId = 0;
            if (!this._destroyed) this._copyButton.josLabel.text = 'COPY';
            return false;
        });
    }

    _setPlaceholder(text) {
        if (this._lastRenderKey === `__placeholder__:${text}`) return;
        this._lastRenderKey = `__placeholder__:${text}`;
        this._visibleLines = [];
        this._list.destroy_all_children();
        this._list.add_child(new St.Label({text, style_class: 'jos-muted'}));
    }

    refresh(force = false) {
        if (this._destroyed || this._proc || this._termMode || !this.actor?.visible) return;
        if (!force && !this.actor.mapped) return;
        const prio = this._getPriority();
        if (this._levelButton && this._levelButton.josLabel.text !== levelLabel(prio))
            this._levelButton.josLabel.text = levelLabel(prio);
        const argv = ['journalctl', '--user', '-b', '-p', String(prio),
            '-n', String(this._maxLines * 4), '--no-pager', '-o', 'json',
            '--output-fields=MESSAGE,SYSLOG_IDENTIFIER,_COMM,PRIORITY'];
        try {
            const proc = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE);
            this._proc = proc;
            proc.communicate_utf8_async(null, this._cancellable, (p, res) => {
                this._proc = null;
                if (this._destroyed) return;
                try {
                    const [, out] = p.communicate_utf8_finish(res);
                    this._render(out ?? '');
                } catch (e) {
                    if (!e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED))
                        this._setPlaceholder(`journal unavailable: ${e.message}`);
                }
            });
        } catch (e) {
            this._proc = null;
            this._setPlaceholder(`journal unavailable: ${e.message}`);
        }
    }

    _render(out) {
        const entries = [];
        for (const line of out.split('\n')) {
            if (!line) continue;
            let j;
            try { j = JSON.parse(line); } catch (_) { continue; }
            let msg = j.MESSAGE;
            if (Array.isArray(msg)) msg = new TextDecoder().decode(new Uint8Array(msg));
            // Strip ANSI escape codes and control chars before rendering in St.Label
            msg = String(msg ?? '').replace(/\x1b\[[0-9;]*[A-Za-z]/g, '').replace(/[\x00-\x08\x0b-\x1f\x7f]/g, '').split('\n')[0].trim();
            if (!msg) continue;
            const usec = Number(j.__REALTIME_TIMESTAMP ?? 0);
            const dt = usec > 0 ? GLib.DateTime.new_from_unix_local(Math.floor(usec / 1e6)) : null;
            const time = dt?.format('%H:%M:%S') ?? '--:--:--';
            const ident = j.SYSLOG_IDENTIFIER ?? j._COMM ?? '?';
            const prio = Number(j.PRIORITY ?? 6);
            const last = entries.at(-1);
            if (last && last.msg === msg && last.ident === ident) { last.count++; last.time = time; continue; }
            entries.push({time, ident, msg, prio, count: 1});
        }

        const shown = entries.slice(-this._maxLines);
        if (!shown.length) {
            this._setPlaceholder('No warnings this boot ✓');
            return;
        }
        const visibleLines = shown.map(e =>
            `${e.time} ${e.ident} ${e.msg}${e.count > 1 ? ` (×${e.count})` : ''}`);
        const renderKey = shown.map(e => `${e.prio}|${e.time}|${e.ident}|${e.msg}|${e.count}`).join('\n');
        if (renderKey === this._lastRenderKey) return;
        this._lastRenderKey = renderKey;
        this._visibleLines = visibleLines;
        this._list.destroy_all_children();

        for (const e of shown) {
            const label = new St.Label({style_class: `jos-log-line jos-log-${PRIORITY_CLASS[e.prio] ?? 'info'}`, x_expand: true});
            label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
            const count = e.count > 1 ? ` <span alpha="60%">×${e.count}</span>` : '';
            label.clutter_text.set_markup(
                `<span alpha="55%">${e.time}</span> <b>${escapeMarkup(e.ident)}</b> ${escapeMarkup(e.msg)}${count}`);
            this._list.add_child(label);
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._sources.clear();
        this._cancellable.cancel();
        if (this._proc) {
            try { this._proc.force_exit(); } catch (_) {}
            this._proc = null;
        }
        if (this._clickId) this._titleLabel.disconnect(this._clickId);
        this.actor.destroy();
    }
}
