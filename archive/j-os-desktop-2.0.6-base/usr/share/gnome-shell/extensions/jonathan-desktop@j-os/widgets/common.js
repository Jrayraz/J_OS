import St from 'gi://St';
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';

export const vbox = (params = {}) => new St.BoxLayout({orientation: Clutter.Orientation.VERTICAL, ...params});
export const hbox = (params = {}) => new St.BoxLayout({orientation: Clutter.Orientation.HORIZONTAL, ...params});

/** A card with a header row (title + optional actions on the right). */
export function card(title, styleClass = '') {
    const box = vbox({
        style_class: `jos-card ${styleClass}`.trim(),
        reactive: true,
        clip_to_allocation: true,
    });
    const header = hbox({style_class: 'jos-card-header'});
    const titleLabel = new St.Label({
        text: title,
        style_class: 'jos-title',
        x_expand: true,
        reactive: true,
        y_align: Clutter.ActorAlign.CENTER,
    });
    header.add_child(titleLabel);
    box.add_child(header);
    return {box, header, titleLabel};
}

/**
 * Text button. Uses an explicit child label so alignment is controllable
 * (St.Button centres its own label, which made short rows look misaligned).
 */
export function button(text, callback, styleClass = '', {align = 'center', ...params} = {}) {
    const label = new St.Label({
        text,
        x_expand: true,
        x_align: align === 'start' ? Clutter.ActorAlign.START : Clutter.ActorAlign.CENTER,
        y_align: Clutter.ActorAlign.CENTER,
    });
    const actor = new St.Button({
        child: label,
        style_class: `jos-button ${styleClass}`.trim(),
        reactive: true,
        can_focus: true,
        track_hover: true,
        ...params,
    });
    actor.josLabel = label;
    actor.connect('clicked', () => callback?.(actor));
    return actor;
}

export function iconButton(iconName, callback, styleClass = '', size = 16) {
    const icon = new St.Icon({icon_name: iconName, icon_size: size});
    const actor = new St.Button({
        child: icon,
        style_class: `jos-button jos-icon-button ${styleClass}`.trim(),
        reactive: true,
        can_focus: true,
        track_hover: true,
    });
    actor.josIcon = icon;
    actor.connect('clicked', () => callback?.(actor));
    return actor;
}

export function clampText(text, max = 78) {
    const clean = String(text ?? '').replace(/\s+/g, ' ').trim();
    return clean.length <= max ? clean : `${clean.slice(0, max - 1)}…`;
}

export function escapeMarkup(text) {
    return GLib.markup_escape_text(String(text ?? ''), -1);
}

/** Tracks GLib sources so a widget can always clean up every timer. */
export class Sources {
    constructor() { this._ids = new Set(); }
    timeout(ms, fn) {
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            const keep = fn();
            if (!keep) this._ids.delete(id);
            return keep ? GLib.SOURCE_CONTINUE : GLib.SOURCE_REMOVE;
        });
        this._ids.add(id);
        return id;
    }
    seconds(sec, fn) {
        const id = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, sec, () => {
            const keep = fn();
            if (!keep) this._ids.delete(id);
            return keep ? GLib.SOURCE_CONTINUE : GLib.SOURCE_REMOVE;
        });
        this._ids.add(id);
        return id;
    }
    remove(id) {
        if (id && this._ids.delete(id)) GLib.source_remove(id);
        return 0;
    }
    clear() {
        for (const id of this._ids) GLib.source_remove(id);
        this._ids.clear();
    }
}

export {St, Clutter};
