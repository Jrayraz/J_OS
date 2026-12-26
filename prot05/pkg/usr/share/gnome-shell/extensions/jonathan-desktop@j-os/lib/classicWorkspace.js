// Familiar Ubuntu Desktop Icons controller for BASE Workspace 4 (prot03 — `ubuntu-classic-workspace`).
//
// Enables Ubuntu's built-in Desktop Icons NG (`ding@rastersoft.com`) ONLY when
// `ubuntu-classic-workspace-enabled` is true, and scopes DING's desktop-icons
// window strictly to BASE layout + the configured classic Ubuntu workspace
// (default Workspace 4, index 3).
//
// Result:
//  - BASE WS4 renders real Ubuntu desktop icons (Home dir, ~/Desktop files &
//    .desktop launchers, Trash/volumes, right-click menu, drag-and-drop) honoring
//    all Ubuntu Settings toggles under `org.gnome.shell.extensions.ding`.
//  - BASE WS1, WS2, WS3 and ALL Pulse WS1–4 never show DING icons or lose focus
//    to DING.
//  - DING's own modal/settings/rename/properties dialogs are NEVER hidden or trapped.
//  - Disabling restores DING's reactivity & `_showInAllDesktops` cleanly, and only
//    disables `ding@rastersoft.com` when J_OS enabled it (`_managedDing`).

import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const DING_UUID = 'ding@rastersoft.com';

export class ClassicWorkspaceController {
    /**
     * @param {object} opts
     * @param {() => number} opts.getWorkspaceIndex       0-based index (default 3 = WS4)
     * @param {() => boolean} opts.isBaseActive           true when J_OS desktop is BASE
     * @param {(wsIdx: number) => boolean} [opts.shouldShowClassic] optional multi-desktop classic check
     */
    constructor({getWorkspaceIndex, isBaseActive, shouldShowClassic = null}) {
        this._getWorkspaceIndex = getWorkspaceIndex;
        this._isBaseActive = isBaseActive;
        this._shouldShowClassic = shouldShowClassic;
        this._destroyed = false;
        this._managedDing = false;

        this._patchedManager = null;
        this._origAddWindow = null;
        this._origRefreshWindows = null;
        this._watchedActors = new Map(); // MetaWindowActor -> {visId, destroyId}
        this._retryIds = new Set();

        this._extChangedId = Main.extensionManager.connect('extension-state-changed', (_mgr, ext) => {
            if (!this._destroyed && ext?.uuid === DING_UUID) {
                this._attachDing();
                this.sync();
            }
        });

        this._ensureDingEnabled();
        this._attachDing();
        this.sync();

        // DING enables & spawns its Wayland client asynchronously; retry briefly so we hook immediately.
        for (const ms of [350, 1200, 3000]) {
            const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
                this._retryIds.delete(id);
                if (!this._destroyed) {
                    this._attachDing();
                    this.sync();
                }
                return GLib.SOURCE_REMOVE;
            });
            this._retryIds.add(id);
        }
    }

    _targetWsIndex() {
        const activeIdx = global.workspace_manager.get_active_workspace_index();
        if (this._shouldShowClassic && this._shouldShowClassic(activeIdx))
            return activeIdx;
        const raw = Number(this._getWorkspaceIndex?.() ?? 3);
        return Number.isInteger(raw) && raw >= 2 && raw <= 3 ? raw : 3;
    }

    _shouldShow() {
        if (this._destroyed) return false;
        if (Main.sessionMode.isLocked) return false;
        const activeIdx = global.workspace_manager.get_active_workspace_index();
        if (this._shouldShowClassic)
            return Boolean(this._shouldShowClassic(activeIdx));
        if (!this._isBaseActive()) return false;
        return activeIdx === this._targetWsIndex();
    }

    _isDesktopGridWindow(win) {
        // DING marks only desktop icon grids with `_keepAtBottom === true`.
        // Modal dialogs (Properties, Rename, New Folder, Settings) have `_keepAtBottom === false`.
        return Boolean(win?.customJS_ding?._keepAtBottom);
    }

    _ensureDingEnabled() {
        try {
            const ext = Main.extensionManager.lookup(DING_UUID);
            if (!ext) {
                console.warn('[JonathanDesktop] ding@rastersoft.com is not installed; BASE WS4 icons unavailable');
                return;
            }
            const enabledList = global.settings.get_strv('enabled-extensions');
            const disabledList = global.settings.get_strv('disabled-extensions');
            const alreadyEnabled = enabledList.includes(DING_UUID) && !disabledList.includes(DING_UUID);
            if (!alreadyEnabled) {
                Main.extensionManager.enableExtension(DING_UUID);
                this._managedDing = true;
            }
        } catch (e) {
            console.error(`[JonathanDesktop] Failed to enable DING for BASE WS4: ${e.message}`);
        }
    }

    _attachDing() {
        if (this._destroyed) return;
        let x11Manager = null;
        try {
            const ext = Main.extensionManager.lookup(DING_UUID);
            x11Manager = ext?.stateObj?.data?.x11Manager ?? null;
        } catch (_) {
            return;
        }
        if (!x11Manager || x11Manager === this._patchedManager)
            return;

        this._detachDing(false);

        const self = this;
        const origAddWindow = x11Manager.addWindow;
        const origRefreshWindows = x11Manager._refreshWindows;

        x11Manager.addWindow = function (window) {
            const res = origAddWindow.call(this, window);
            if (!self._destroyed) {
                const win = window?.get_meta_window ? window.get_meta_window() : window;
                self._applyToWindow(win, self._targetWsIndex(), self._shouldShow());
            }
            return res;
        };

        x11Manager._refreshWindows = function (checkWorkspace) {
            if (self._destroyed)
                return origRefreshWindows.call(this, checkWorkspace);
            // Coalesce without ever losing a `checkWorkspace = true` request
            this._josPendingCheckWorkspace = Boolean(this._josPendingCheckWorkspace || checkWorkspace);
            if (this._activate_window_ID)
                return;
            this._activate_window_ID = GLib.idle_add(GLib.PRIORITY_LOW, () => {
                this._activate_window_ID = null;
                const doCheckWorkspace = Boolean(this._josPendingCheckWorkspace);
                this._josPendingCheckWorkspace = false;
                if (self._destroyed || !this._enableRefresh)
                    return GLib.SOURCE_REMOVE;

                const showOnCurrent = self._shouldShow();
                const targetWsIdx = self._targetWsIndex();
                for (const win of this._windowList ?? [])
                    self._applyToWindow(win, targetWsIdx, showOnCurrent);

                // Only allow DING's desktop-fallback activation when actively on BASE WS4.
                if (doCheckWorkspace && showOnCurrent) {
                    const activeWs = global.workspace_manager.get_active_workspace();
                    const windows = global.display.get_tab_list(Meta.TabList.NORMAL_ALL, activeWs);
                    let anyActive = false;
                    for (const w of windows) {
                        if ((!w.customJS_ding || !w.customJS_ding._keepAtBottom) && !w.minimized) {
                            Main.activateWindow(w);
                            anyActive = true;
                            break;
                        }
                    }
                    if (!anyActive) {
                        for (const w of this._windowList ?? []) {
                            if (w.customJS_ding && w.customJS_ding._keepAtBottom && !w.minimized) {
                                Main.activateWindow(w);
                                break;
                            }
                        }
                    }
                }
                return GLib.SOURCE_REMOVE;
            });
        };

        this._patchedManager = x11Manager;
        this._origAddWindow = origAddWindow;
        this._origRefreshWindows = origRefreshWindows;
    }

    _detachDing(restoreDingState = true) {
        if (!this._patchedManager) return;
        const mgr = this._patchedManager;
        try {
            if (this._origAddWindow)
                mgr.addWindow = this._origAddWindow;
            if (this._origRefreshWindows)
                mgr._refreshWindows = this._origRefreshWindows;
            delete mgr._josPendingCheckWorkspace;
            if (restoreDingState) {
                for (const win of mgr._windowList ?? []) {
                    if (this._isDesktopGridWindow(win))
                        win.customJS_ding._showInAllDesktops = true;
                }
            }
        } catch (_) { /* ignore */ }
        this._patchedManager = null;
        this._origAddWindow = null;
        this._origRefreshWindows = null;
    }

    _watchActor(actor) {
        if (!actor || this._watchedActors.has(actor)) return;
        let visId = 0;
        let destroyId = 0;
        try {
            visId = actor.connect('notify::visible', () => {
                if (!this._destroyed && actor.visible && !this._shouldShow())
                    actor.hide();
            });
            destroyId = actor.connect('destroy', () => {
                this._watchedActors.delete(actor);
            });
            this._watchedActors.set(actor, {visId, destroyId});
        } catch (_) { /* ignore */ }
    }

    _unwatchAllActors(restoreVisible = false) {
        for (const [actor, info] of this._watchedActors) {
            try { if (info.visId) actor.disconnect(info.visId); } catch (_) {}
            try { if (info.destroyId) actor.disconnect(info.destroyId); } catch (_) {}
            try { actor.reactive = true; } catch (_) {}
            if (restoreVisible) {
                try { actor.show(); } catch (_) {}
            }
        }
        this._watchedActors.clear();
    }

    _applyToWindow(win, targetWsIdx, showOnCurrent) {
        if (!win || this._destroyed) return;
        // Strictly scope to DING desktop icon grid windows; leave Properties/Rename/Settings dialogs untouched.
        if (!this._isDesktopGridWindow(win)) return;
        try {
            // Never let DING follow the user onto WS1, WS2, or WS3
            win.customJS_ding._showInAllDesktops = false;

            const wm = global.workspace_manager;
            while (wm.get_n_workspaces() <= targetWsIdx)
                wm.append_new_workspace(false, global.get_current_time());

            if (win.is_on_all_workspaces?.())
                win.unstick?.();
            if (win.get_workspace?.()?.index() !== targetWsIdx)
                win.change_workspace_by_index(targetWsIdx, false);

            const actor = win.get_compositor_private?.() ?? null;
            if (actor) {
                this._watchActor(actor);
                if (showOnCurrent) {
                    actor.show();
                    actor.reactive = true;
                } else {
                    actor.hide();
                    actor.reactive = false;
                }
            }

            if (showOnCurrent)
                win.lower();
        } catch (e) {
            console.error(`[JonathanDesktop] BASE WS4 DING sync failed: ${e.message}`);
        }
    }

    sync() {
        if (this._destroyed) return;
        this._attachDing();
        const mgr = this._patchedManager;
        if (!mgr) return;
        const showOnCurrent = this._shouldShow();
        const targetWsIdx = this._targetWsIndex();
        for (const win of mgr._windowList ?? [])
            this._applyToWindow(win, targetWsIdx, showOnCurrent);
    }

    /**
     * @param {boolean} disableDing  true when user explicitly toggles off `ubuntu-classic-workspace-enabled`
     */
    destroy(disableDing = false) {
        if (this._destroyed) return;
        const willDisableDing = Boolean(disableDing && this._managedDing);
        this._destroyed = true;

        for (const id of this._retryIds)
            GLib.source_remove(id);
        this._retryIds.clear();

        if (this._extChangedId) {
            try { Main.extensionManager.disconnect(this._extChangedId); } catch (_) {}
            this._extChangedId = 0;
        }

        // Always restore actor.reactive = true and restore visibility whenever DING remains active
        // (even if J_OS is disabling while on WS1–WS3, so desktop icons are never left hidden).
        this._unwatchAllActors(!willDisableDing);
        this._detachDing(!willDisableDing);

        if (willDisableDing) {
            try {
                Main.extensionManager.disableExtension(DING_UUID);
            } catch (e) {
                console.error(`[JonathanDesktop] Failed to disable DING on toggle-off: ${e.message}`);
            }
        }
    }
}
