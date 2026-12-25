// Dynamically hides attached J_OS desktop webapps (Workspace 1 & Workspace 2,
// whether Chrome Beta PWAs or dynamic --app=URL windows) from Ubuntu Dock and
// GNOME Shell's Overview dash without patching system files.
//
// IMPORTANT: Ubuntu Dock's DockDash pre-binds `this._redisplay.bind(this)` once
// inside `Main.initializeDeferredWork` during _init(), so monkey-patching
// `dash._redisplay` alone is bypassed by deferred redraws. Replacing
// `dash._appSystem` with a forwarding Proxy (restored on destroy) ensures EVERY
// deferred `_redisplay()` filters out attached webapps cleanly, AND listening on
// `dash._box` 'child-added' schedules a safe debounced scan over live children.

import GLib from 'gi://GLib';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const PROTECTED_BROWSER_IDS = new Set([
    'google-chrome.desktop',
    'google-chrome-beta.desktop',
    'microsoft-edge.desktop',
    'microsoft-edge-beta.desktop',
    'microsoft-edge-dev.desktop',
]);

function normalizeDesktopId(raw) {
    const id = String(raw ?? '').trim().toLowerCase();
    if (!id) return null;
    return id.endsWith('.desktop') ? id : `${id}.desktop`;
}

function extractCrxId(str) {
    const m = String(str ?? '').toLowerCase().match(/(?:chrome-|crx_)([a-z0-9]{20,})/);
    return m ? m[1] : null;
}

function extractHost(url) {
    const m = String(url ?? '').trim().toLowerCase().match(/^(?:https?:\/\/)?([^\/:?#]+)/);
    return m ? m[1].replace(/^www\./, '') : null;
}

export class DockFilter {
    /**
     * @param {() => Array<{id?: string, url?: string, match?: string}>} getHiddenSpecs
     */
    constructor(getHiddenSpecs) {
        this._getHiddenSpecs = getHiddenSpecs;
        this._patched = new Map(); // dash -> {origAppSystem, destroyId, boxAddedId}
        this._destroyed = false;
        this._closing = false;
        this._closingId = global.display?.connect('closing', () => { this._closing = true; }) ?? 0;

        this._uiAddedId = Main.layoutManager.uiGroup.connect('child-added', (_g, child) => {
            if (child?.name === 'dashtodockContainer')
                this._scheduleScan();
        });
        this._scanId = 0;
        this.refresh();
    }

    _hiddenMatchers() {
        const specs = this._getHiddenSpecs?.() ?? [];
        const desktopIds = new Set();
        const substrings = new Set();

        for (const item of specs) {
            const spec = typeof item === 'string' ? {id: item} : (item ?? {});
            const did = normalizeDesktopId(spec.id);
            if (did) {
                desktopIds.add(did);
                const bare = did.slice(0, -'.desktop'.length);
                substrings.add(bare);
                const crx = extractCrxId(bare);
                if (crx) substrings.add(crx);
            }
            const host = extractHost(spec.url);
            if (host) {
                // Chromium on Wayland sets app_id to chrome-<host>__...-Default
                substrings.add(`chrome-${host}`);
                substrings.add(`chrome-www.${host}`);
            }
            for (const tok of String(spec.match ?? '').split(',')) {
                const t = tok.trim().toLowerCase();
                // Skip `title:` tokens (used only for window-title matching, never app IDs)
                if (!t || t.startsWith('title:')) continue;
                if (t.length >= 4) substrings.add(t);
            }
        }
        return {desktopIds, substrings: [...substrings]};
    }

    _isHiddenApp(app, matchers) {
        if (!app || (!matchers.desktopIds.size && !matchers.substrings.length))
            return false;
        const id = String(app.get_id?.() ?? '').toLowerCase();
        if (id) {
            if (matchers.desktopIds.has(id)) return true;
            // Never hide main Google Chrome / Chrome Beta via broad substring match tokens
            if (PROTECTED_BROWSER_IDS.has(id)) return false;
            if (matchers.substrings.some(sub => id.includes(sub))) return true;
        }
        // Also inspect app's running windows (catches Wayland --app=URL windows
        // whose transient app_id is e.g. chrome-suno.com__-Default).
        try {
            const wins = app.get_windows?.() ?? [];
            if (wins.length > 0 && wins.every(win => {
                const wids = [
                    win.get_wm_class?.(),
                    win.get_wm_class_instance?.(),
                    win.get_gtk_application_id?.(),
                ].filter(Boolean).map(v => String(v).toLowerCase());
                return wids.some(w => matchers.substrings.some(sub => w.includes(sub)));
            })) {
                return true;
            }
        } catch (_) { /* ignore */ }
        return false;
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
        } catch (_) { /* shutting down */ }
        if (Main.overview?.dash && !dashes.includes(Main.overview.dash))
            dashes.push(Main.overview.dash);
        return dashes;
    }

    _patchDash(dash) {
        if (!dash || this._patched.has(dash))
            return;

        const origAppSystem = dash._appSystem;
        const self = this;

        // Permanently wrap dash._appSystem while DockFilter is active so even
        // Main.initializeDeferredWork's pre-bound `this._redisplay.bind(this)`
        // filters out hidden attached webapps on EVERY redraw.
        if (origAppSystem) {
            try {
                dash._appSystem = new Proxy(origAppSystem, {
                    get(target, prop) {
                        if (prop === 'get_running') {
                            return () => {
                                const matchers = self._hiddenMatchers();
                                return target.get_running()
                                    .filter(app => !self._isHiddenApp(app, matchers));
                            };
                        }
                        const val = target[prop];
                        return typeof val === 'function' ? val.bind(target) : val;
                    },
                });
            } catch (e) {
                console.error(`[JonathanDesktop] DockFilter proxy wrap failed: ${e.message}`);
            }
        }

        let boxAddedId = 0;
        if (dash._box) {
            // Hide newly added box children without re-queuing _queueRedisplay (avoids redraw loop)
            boxAddedId = dash._box.connect('child-added', () => {
                this._scheduleHideOnly();
            });
        }

        const destroyId = dash.connect('destroy', () => {
            this._patched.delete(dash);
        });
        this._patched.set(dash, {origAppSystem, destroyId, boxAddedId});
    }

    _hideOneActor(actor, matchers) {
        if (!actor) return;
        try {
            if (typeof actor.get_parent === 'function' && !actor.get_parent())
                return;
            const app = actor?.child?._delegate?.app
                ?? actor?.child?.app
                ?? actor?._delegate?.app
                ?? actor?.app;
            if (!app) return;
            const hide = this._isHiddenApp(app, matchers);
            if (hide) {
                actor._josHidden = true;
                if (actor.visible) actor.hide();
            } else if (actor._josHidden) {
                actor._josHidden = false;
                if (!actor.visible) actor.show();
            }
        } catch (_) { /* ignore */ }
    }

    _hideBoxChildren(dash, matchers) {
        if (!dash?._box) return;
        try {
            for (const actor of dash._box.get_children())
                this._hideOneActor(actor, matchers);
        } catch (_) { /* ignore */ }
    }

    _scheduleHideOnly() {
        if (this._hideId || this._destroyed) return;
        this._hideId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._hideId = 0;
            if (this._destroyed) return GLib.SOURCE_REMOVE;
            const matchers = this._hiddenMatchers();
            for (const dash of this._findDashes())
                this._hideBoxChildren(dash, matchers);
            return GLib.SOURCE_REMOVE;
        });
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
        const matchers = this._hiddenMatchers();
        for (const dash of this._findDashes()) {
            this._patchDash(dash);
            try {
                dash._queueRedisplay?.();
                this._hideBoxChildren(dash, matchers);
            } catch (_) { /* ignore */ }
        }
    }

    destroy() {
        this._destroyed = true;
        if (this._scanId) { GLib.source_remove(this._scanId); this._scanId = 0; }
        if (this._hideId) { GLib.source_remove(this._hideId); this._hideId = 0; }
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
        for (const [dash, info] of this._patched) {
            try { dash.disconnect(info.destroyId); } catch (_) {}
            if (info.boxAddedId && dash._box) {
                try { dash._box.disconnect(info.boxAddedId); } catch (_) {}
            }
            try {
                if (info.origAppSystem) dash._appSystem = info.origAppSystem;
                for (const actor of dash._box?.get_children() ?? []) {
                    if (actor._josHidden) {
                        actor._josHidden = false;
                        actor.show();
                    }
                }
                dash._queueRedisplay?.();
            } catch (_) { /* already destroyed */ }
        }
        this._patched.clear();
    }
}
