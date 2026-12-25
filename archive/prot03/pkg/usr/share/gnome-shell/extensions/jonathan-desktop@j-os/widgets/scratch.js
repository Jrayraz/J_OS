import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import {button, card, Sources} from './common.js';

/**
 * Scratch preview. Watches the scratch file with a GFileMonitor (no 2 s
 * polling, no blocking reads) and fills the whole card with the note text.
 * Click anywhere on the text (or EDIT) to open the editor window.
 */
export class ScratchWidget {
    constructor({onOpen, readOnly = false}) {
        this._onOpen = onOpen;
        this._readOnly = readOnly;
        this._destroyed = false;
        this._cancellable = new Gio.Cancellable();
        this._sources = new Sources();
        this._reloadId = 0;
        this._maxLines = 10;
        this._text = '';
        this._monitor = null;
        this._monitorId = 0;

        this._file = Gio.File.new_for_path(GLib.build_filenamev([GLib.get_user_data_dir(), 'j-os', 'scratch.txt']));
        try { this._file.get_parent().make_directory_with_parents(null); } catch (_) { /* exists */ }

        const ui = card('SCRATCH://', 'jos-scratch-card');
        this.actor = ui.box;
        this._titleLabel = ui.titleLabel;
        this._meta = new St.Label({text: '', style_class: 'jos-chip-text', y_align: Clutter.ActorAlign.CENTER});
        ui.header.add_child(this._meta);
        this._editBtn = null;
        if (!readOnly) {
            this._editBtn = button('EDIT', () => this._onOpen?.(), 'jos-chip jos-chip-active');
            ui.header.add_child(this._editBtn);
        }

        this._preview = new St.Label({
            text: '',
            style_class: 'jos-scratch-preview',
            x_expand: true,
            y_expand: true,
            x_align: Clutter.ActorAlign.START,
            y_align: Clutter.ActorAlign.START,
        });
        this._preview.clutter_text.line_wrap = true;
        this._body = new St.Button({
            child: this._preview,
            style_class: 'jos-scratch-body',
            x_expand: true,
            y_expand: true,
            reactive: !readOnly,
            track_hover: !readOnly,
        });
        if (!readOnly) this._body.connect('clicked', () => this._onOpen?.());
        this.actor.add_child(this._body);

        try {
            this._monitor = this._file.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, null);
            this._monitorId = this._monitor.connect('changed', () => this._queueLoad());
        } catch (e) {
            console.warn(`[JonathanDesktop] scratch file monitor unavailable: ${e.message}`);
        }
        this._load();
    }

    applyTheme(theme) {
        if (!theme || this._destroyed) return;
        this.actor.set_style(`background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
        this._titleLabel.set_style(`color: ${theme.accentColor};`);
        this._preview.set_style(`color: ${theme.textColor};`);
        this._meta.set_style(`color: ${theme.textMuted};`);
        if (this._editBtn) {
            this._editBtn.set_style(`background-color: ${theme.accentColor}; border-color: ${theme.accentColor}; color: #061016;`);
            this._editBtn.josLabel.set_style('color: #061016;');
        }
    }

    setSize(_width, height) {
        const lines = Math.max(3, Math.floor((height - 76) / 17));
        if (lines !== this._maxLines) { this._maxLines = lines; this._show(); }
    }

    _queueLoad() {
        this._reloadId = this._sources.remove(this._reloadId);
        this._reloadId = this._sources.timeout(200, () => { this._reloadId = 0; this._load(); return false; });
    }

    _load() {
        this._file.load_contents_async(this._cancellable, (file, res) => {
            if (this._destroyed) return;
            try {
                const [, bytes] = file.load_contents_finish(res);
                this._text = new TextDecoder().decode(bytes);
            } catch (e) {
                if (e.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED)) return;
                this._text = '';
            }
            this._show();
        });
    }

    _show() {
        const text = this._text.replace(/\s+$/, '');
        if (!text) {
            this._preview.text = 'Empty. Click to start writing…';
            this._preview.add_style_class_name('jos-muted');
            this._meta.text = '';
            return;
        }
        this._preview.remove_style_class_name('jos-muted');
        const lines = text.split('\n');
        let shown = lines.slice(0, this._maxLines).join('\n');
        if (shown.length > 1200) shown = `${shown.slice(0, 1199)}…`;
        else if (lines.length > this._maxLines) shown += '\n…';
        this._preview.text = shown;
        this._meta.text = `${lines.length} ln`;
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._cancellable.cancel();
        this._sources.clear();
        if (this._monitor) {
            if (this._monitorId) { try { this._monitor.disconnect(this._monitorId); } catch (_) {} }
            try { this._monitor.cancel(); } catch (_) {}
            this._monitor = null;
        }
        this.actor.destroy();
    }
}
