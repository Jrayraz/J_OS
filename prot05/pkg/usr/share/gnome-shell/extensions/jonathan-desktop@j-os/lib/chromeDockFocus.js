// Ubuntu Dock Google Chrome click interceptor (prot03 — `chrome-dock-focus`).
//
// Strictly scopes interception to the configured actual Google Chrome desktop ID
// (default `google-chrome.desktop`). Leaves Ubuntu Dock globally unchanged for
// every other application, preserves Ctrl+Click / right-click menus, and restores
// all original DockAppIcon.activate methods cleanly on destroy().

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

export class ChromeDockFocusController {
    /**
     * @param {object} opts
     * @param {() => string} opts.getChromeDesktopId   e.g. () => 'google-chrome.desktop'
     * @param {() => void} opts.onActivateChrome       switches to BASE / WS3 and focuses Chrome
     */
    constructor({getChromeDesktopId, onActivateChrome}) {
        this._getChromeDesktopId = getChromeDesktopId;
        this._onActivateChrome = onActivateChrome;
        this._watchedDashes = new Map(); // dash -> {boxAddedId, destroyId}
        this._patchedIcons = new Map();  // icon -> {origActivate, destroyId}
        this._scanId = 0;
        this._destroyed = false;
        this._closing = false;
        this._closingId = global.display?.connect('closing', () => { this._closing = true; }) ?? 0;

        this._uiAddedId = Main.layoutManager.uiGroup.connect('child-added', (_g, child) => {
            if (child?.name === 'dashtodockContainer')
                this._scheduleScan();
        });

        this.refresh();
    }

    _targetId() {
        const raw = String(this._getChromeDesktopId?.() ?? 'microsoft-edge.desktop').trim().toLowerCase();
        return raw.endsWith('.desktop') ? raw : `${raw}.desktop`;
    }

    _findDashes() {
        const dashes = [];
        if (this._closing || this._destroyed) return dashes;
        try {
            const uiGroup = Main.layoutManager?.uiGroup;
            for (const child of uiGroup?.get_children() ?? []) {
                if (child?.name === 'dashtodockContainer' && child.dash)
                    dashes.push(child.dash);
            }
        } catch (_) { /* ignore */ }
        if (Main.overview?.dash && !dashes.includes(Main.overview.dash))
            dashes.push(Main.overview.dash);
        return dashes;
    }

    _watchDash(dash) {
        if (!dash || this._watchedDashes.has(dash)) return;
        let boxAddedId = 0;
        if (dash._box) {
            boxAddedId = dash._box.connect('child-added', () => {
                this._scheduleScan();
            });
        }
        const destroyId = dash.connect('destroy', () => {
            this._watchedDashes.delete(dash);
        });
        this._watchedDashes.set(dash, {boxAddedId, destroyId});
    }

    _resolveIconDelegate(actor) {
        const candidates = [actor?.child?._delegate, actor?.child, actor?._delegate, actor];
        for (const c of candidates) {
            if (c && c.app && typeof c.activate === 'function')
                return c;
        }
        return null;
    }

    _inspectActor(actor) {
        if (!actor || this._destroyed) return;
        const icon = this._resolveIconDelegate(actor);
        if (!icon) return;

        const appId = String(icon.app?.get_id?.() ?? '').toLowerCase();
        if (appId !== this._targetId()) {
            // If previously patched for a different target ID, restore it
            if (this._patchedIcons.has(icon))
                this._restoreIcon(icon);
            return;
        }
        this._patchIcon(icon);
    }

    _patchIcon(icon) {
        if (!icon || this._patchedIcons.has(icon)) return;
        // Skip actors already disposed by Ubuntu Dock during rapid rebuilds
        try {
            if (typeof icon.get_parent === 'function' && !icon.get_parent())
                return;
        } catch (_) {
            return;
        }
        const origActivate = icon.activate;
        const self = this;

        icon.activate = function (button) {
            try {
                const event = Clutter.get_current_event();
                const mods = event
                    ? (event.get_state() & (Clutter.ModifierType.SHIFT_MASK | Clutter.ModifierType.CONTROL_MASK))
                    : 0;
                // Intercept unmodified primary click (or keyboard activation where button is undefined/1)
                const isPrimary = button === undefined || button === 1;
                if (isPrimary && mods === 0 && !self._destroyed) {
                    if (Main.overview?.visible)
                        Main.overview.hide();
                    self._onActivateChrome?.();
                    return;
                }
            } catch (e) {
                console.error(`[JonathanDesktop] chrome-dock-focus intercept failed: ${e.message}`);
            }
            return origActivate.call(this, button);
        };

        let destroyId = 0;
        if (typeof icon.connect === 'function') {
            try {
                destroyId = icon.connect('destroy', () => {
                    this._patchedIcons.delete(icon);
                });
            } catch (_) { /* ignore */ }
        }
        this._patchedIcons.set(icon, {origActivate, destroyId});
    }

    _restoreIcon(icon) {
        const info = this._patchedIcons.get(icon);
        if (!info) return;
        this._patchedIcons.delete(icon);
        try {
            if (info.destroyId && typeof icon.disconnect === 'function')
                icon.disconnect(info.destroyId);
            icon.activate = info.origActivate;
        } catch (_) { /* already destroyed */ }
    }

    _scheduleScan() {
        if (this._scanId || this._destroyed) return;
        this._scanId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._scanId = 0;
            if (!this._destroyed) this.refresh();
            return GLib.SOURCE_REMOVE;
        });
    }

    refresh() {
        if (this._destroyed) return;
        for (const dash of this._findDashes()) {
            this._watchDash(dash);
            try {
                for (const actor of dash._box?.get_children() ?? [])
                    this._inspectActor(actor);
            } catch (_) { /* ignore */ }
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        if (this._scanId) { GLib.source_remove(this._scanId); this._scanId = 0; }
        if (this._closingId) {
            try { global.display?.disconnect(this._closingId); } catch (_) {}
            this._closingId = 0;
        }
        if (this._uiAddedId) {
            if (!this._closing) {
                try { Main.layoutManager?.uiGroup?.disconnect(this._uiAddedId); } catch (_) {}
            }
            this._uiAddedId = 0;
        }
        for (const icon of [...this._patchedIcons.keys()])
            this._restoreIcon(icon);
        this._patchedIcons.clear();

        for (const [dash, info] of this._watchedDashes) {
            try { dash.disconnect(info.destroyId); } catch (_) {}
            if (info.boxAddedId && dash._box) {
                try { dash._box.disconnect(info.boxAddedId); } catch (_) {}
            }
        }
        this._watchedDashes.clear();
    }
}
