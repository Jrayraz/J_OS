// Non-destructive desktop-specific application window scoping (prot04 — Section 2).
//
// Tracks which J_OS desktop (`base` | `pulse`) and workspace index (`0..3`)
// each normal user application window belongs to, WITHOUT terminating, signalling,
// or altering application processes.
//
// - Safe exemptions: sticky windows (`is_on_all_workspaces`), modal/transient
//   dialogs, non-NORMAL window types, DING desktop grids, J_OS managed webapps
//   and helpers, and any user-configured `desktop-scope-exempt-apps`.
// - Switching BASE <-> PULSE minimizes only non-exempt windows owned by the
//   departing desktop that were NOT already minimized by the user, and restores
//   them cleanly on their assigned workspace upon returning.
// - Disabling or destroying restores every window minimized by this controller.

import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

function windowIds(win) {
    return [win.get_wm_class?.(), win.get_wm_class_instance?.(), win.get_gtk_application_id?.()]
        .filter(Boolean).map(v => String(v).toLowerCase());
}

export class DesktopWindowScopeManager {
    /**
     * @param {object} opts
     * @param {() => string} opts.getActiveDesktop       returns 'base' | 'pulse'
     * @param {() => string[]} opts.getExemptTokens      user-configured exempt app tokens
     * @param {(win: Meta.Window) => boolean} opts.isAlreadyManaged  true for J_OS webapps/helpers/WS3 Chrome
     */
    constructor({getActiveDesktop, getExemptTokens, isAlreadyManaged}) {
        this._getActiveDesktop = getActiveDesktop;
        this._getExemptTokens = getExemptTokens;
        this._isAlreadyManaged = isAlreadyManaged;
        this._destroyed = false;

        this._assignments = new Map(); // Meta.Window -> {desktop, workspaceIndex, unsubId, wsSubId}
        this._minimizedByScope = new Set(); // Meta.Window minimized solely due to desktop switch
        this._pendingTrackIds = new Set();

        this._createdId = global.display.connect('window-created', (_d, win) => {
            if (this._destroyed || !win) return;
            const desktop = this._getActiveDesktop();
            // Defer one idle tick so Wayland wm_class / gtk_application_id commit before exemption check
            const sid = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                this._pendingTrackIds.delete(sid);
                if (!this._destroyed)
                    this._trackWindow(win, desktop);
                return GLib.SOURCE_REMOVE;
            });
            this._pendingTrackIds.add(sid);
        });

        // Tag existing normal windows with the currently active J_OS desktop
        const curDesktop = this._getActiveDesktop();
        for (const actor of global.get_window_actors())
            this._trackWindow(actor.meta_window, curDesktop);
    }

    _isExempt(win) {
        if (!win) return true;
        try {
            if (win.get_window_type?.() !== Meta.WindowType.NORMAL)
                return true;
            if (win.is_skip_taskbar?.() || win.get_transient_for?.())
                return true;
            if (win.is_on_all_workspaces?.())
                return true;
            if (win.customJS_ding)
                return true;
            if (this._isAlreadyManaged?.(win))
                return true;

            const exempt = (this._getExemptTokens?.() ?? [])
                .map(t => String(t).trim().toLowerCase())
                .filter(Boolean);
            if (exempt.length > 0) {
                const ids = windowIds(win);
                const appId = String(Shell.WindowTracker.get_default().get_window_app(win)?.get_id?.() ?? '').toLowerCase();
                if (appId && exempt.some(tok => appId === tok || appId.includes(tok)))
                    return true;
                if (ids.some(id => exempt.some(tok => id === tok || id.includes(tok))))
                    return true;
            }
        } catch (_) {
            return true;
        }
        return false;
    }

    _trackWindow(win, desktop) {
        if (!win || this._assignments.has(win) || this._isExempt(win))
            return;
        const wsIdx = win.get_workspace?.()?.index?.() ?? global.workspace_manager.get_active_workspace_index();
        let unsubId = 0;
        let wsSubId = 0;
        try {
            unsubId = win.connect('unmanaged', () => {
                this._untrackWindow(win);
            });
            wsSubId = win.connect('workspace-changed', () => {
                const rec = this._assignments.get(win);
                if (!rec || this._destroyed) return;
                if (win.is_on_all_workspaces?.()) {
                    // User explicitly made window sticky -> respect & release from scoping
                    this._untrackWindow(win);
                    return;
                }
                const nextIdx = win.get_workspace?.()?.index?.();
                if (Number.isInteger(nextIdx) && nextIdx >= 0)
                    rec.workspaceIndex = nextIdx;
            });
        } catch (_) { /* ignore */ }
        this._assignments.set(win, {desktop, workspaceIndex: wsIdx, unsubId, wsSubId});
    }

    _untrackWindow(win) {
        const rec = this._assignments.get(win);
        if (rec) {
            if (rec.unsubId) { try { win.disconnect(rec.unsubId); } catch (_) {} }
            if (rec.wsSubId) { try { win.disconnect(rec.wsSubId); } catch (_) {} }
            this._assignments.delete(win);
        }
        this._minimizedByScope.delete(win);
    }

    /**
     * Reconcile user windows after a J_OS desktop switch (`base` <-> `pulse`).
     * Never terminates or modifies processes.
     */
    onDesktopSwitched(activeDesktop) {
        if (this._destroyed) return;
        const wm = global.workspace_manager;
        for (const [win, rec] of [...this._assignments.entries()]) {
            if (this._isExempt(win)) {
                this._untrackWindow(win);
                continue;
            }
            try {
                if (rec.desktop !== activeDesktop) {
                    if (!win.minimized) {
                        this._minimizedByScope.add(win);
                        win.minimize();
                    }
                } else if (this._minimizedByScope.has(win)) {
                    this._minimizedByScope.delete(win);
                    if (Number.isInteger(rec.workspaceIndex) && rec.workspaceIndex >= 0 &&
                        rec.workspaceIndex < wm.get_n_workspaces() &&
                        win.get_workspace?.()?.index?.() !== rec.workspaceIndex) {
                        win.change_workspace_by_index(rec.workspaceIndex, false);
                    }
                    if (win.minimized)
                        win.unminimize();
                }
            } catch (_) { /* window may have closed */ }
        }
    }

    /** Used by OverviewDesktopIsolation to hide inactive-desktop scoped windows in Overview & Alt+Tab. */
    shouldHideInOverview(win, activeDesktop) {
        if (this._destroyed || !win) return false;
        const rec = this._assignments.get(win);
        if (!rec) return false;
        if (this._isExempt(win)) return false;
        return rec.desktop !== activeDesktop;
    }

    /** Re-evaluate exemptions when `desktop-scope-exempt-apps` changes, releasing any newly exempt windows. */
    refreshExemptions() {
        if (this._destroyed) return;
        for (const win of [...this._assignments.keys()]) {
            if (this._isExempt(win)) {
                if (this._minimizedByScope.has(win)) {
                    try { if (win.minimized) win.unminimize(); } catch (_) {}
                }
                this._untrackWindow(win);
            }
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        for (const sid of this._pendingTrackIds)
            try { GLib.source_remove(sid); } catch (_) {}
        this._pendingTrackIds.clear();
        if (this._createdId) {
            try { global.display.disconnect(this._createdId); } catch (_) {}
            this._createdId = 0;
        }
        // Restore any windows we minimized so disabling leaves user's windows untouched
        for (const win of [...this._minimizedByScope]) {
            try { if (win.minimized) win.unminimize(); } catch (_) {}
        }
        this._minimizedByScope.clear();
        for (const win of [...this._assignments.keys()])
            this._untrackWindow(win);
    }
}
