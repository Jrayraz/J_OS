// PinnedWindow: find (or launch) one application window and keep it at a
// given rectangle. Used for the center app (Copilot), the node terminal, and
// the scratch editor -- replaces three hand-copied versions of this logic.
//
// Event driven: reacts to the window's own position/size signals instead of
// polling, never touches a window that has been closed, and snaps back after
// a user drag instead of fighting the drag frame-by-frame.

import GLib from 'gi://GLib';
import Meta from 'gi://Meta';

const MAX_CORRECTIONS_PER_SECOND = 4;
// Fractional scaling (e.g. 1.25x) causes Wayland/Chrome clients to round window
// geometry by 1-3 logical px. Without tolerance, _isCorrect() fails forever and
// hammers Mutter + Chrome with move_resize_frame on every tick.
const GEOMETRY_TOLERANCE_PX = 4;
// Never relaunch the same app more often than this (stops duplicate spawns
// when a launched window is slow to appear or fails to match).
const RELAUNCH_COOLDOWN_US = 45 * 1e6;
// After launch(), the next new window from the same app family is claimed
// by this pin even if its app_id is wrong (Chromium reuses one browser
// process per profile, so extra --app windows inherit the FIRST --class).
const CLAIM_WINDOW_US = 30 * 1e6;

// Global exclusive ownership: one Meta.Window can belong to only one pin.
// WeakMap ensures destroyed Meta.Window GObjects can never leak if teardown is interrupted.
const OWNERS = new WeakMap(); // Meta.Window -> PinnedWindow

export class PinnedWindow {
    /**
     * @param {object} opts
     * @param {string} opts.name                 for log messages
     * @param {(win: Meta.Window) => boolean} opts.match
     * @param {() => void} opts.launch           start the app
     * @param {() => object|null} opts.getRect   {x,y,width,height} absolute
     * @param {boolean} [opts.lock]              keep it there continuously
     * @param {boolean} [opts.autoShow]          unminimize on adopt even without show()
     * @param {boolean} [opts.focusOnShow]
     * @param {number|null} [opts.workspaceIndex] keep window pinned to this 0-based workspace
     * @param {(pin: PinnedWindow) => void} [opts.onStateChanged]
     */
    constructor({
        name, match, launch, getRect,
        lock = false, autoShow = false, focusOnShow = true,
        workspaceIndex = null, onStateChanged = null, claim = null,
        maximize = false, hardLock = false, preventMinimize = null,
    }) {
        this._name = name;
        this._match = match;
        this._claim = claim;
        this._claimUntil = 0;
        this._lastLaunchAt = 0;
        this._launch = launch;
        this._getRect = getRect;
        this._lock = lock;
        this._maximize = Boolean(maximize);
        this._hardLock = Boolean(hardLock);
        this._preventMinimize = typeof preventMinimize === 'function' ? preventMinimize : null;
        this._autoShow = autoShow;
        this._focusOnShow = focusOnShow;
        this._workspaceIndex = workspaceIndex;
        this._onStateChanged = onStateChanged;

        this._window = null;
        this._windowIds = [];
        this._displayIds = [];
        this._wmIds = [];
        this._pendingWindows = new Map(); // Meta.Window -> {winIds, actor, actorIds}
        this._sources = new Set();
        this._enforceId = 0;
        this._fallbackId = 0;
        this._launchGuardId = 0;
        this._corrections = [];
        this._inGrab = false;
        this._wantVisible = false;
        this._destroyed = false;

        this._displayIds.push(global.display.connect('window-created', (_d, win) => this._onWindowCreated(win)));
        try {
            if (global.window_manager) {
                this._wmIds.push(global.window_manager.connect('map', (_wm, actor) => {
                    const win = actor?.meta_window;
                    if (!this._destroyed && !this._window && win && this._wants(win))
                        this._adopt(win);
                }));
            }
        } catch (_) { /* ignore */ }
        if (lock) {
            this._displayIds.push(global.display.connect('grab-op-begin', (_d, win) => {
                if (win && win === this._window) {
                    if (this._hardLock) {
                        this._inGrab = false;
                        this._scheduleEnforce();
                    } else {
                        this._inGrab = true;
                    }
                }
            }));
            this._displayIds.push(global.display.connect('grab-op-end', (_d, win) => {
                if (win && win === this._window) {
                    this._inGrab = false;
                    this._scheduleEnforce();
                }
            }));
        }
        this._adoptExisting();
    }

    get window() { return this._window; }
    get isVisible() { return !!this._window && !this._window.minimized; }

    // ---- public actions -------------------------------------------------

    show() {
        this._wantVisible = true;
        if (!this._window) { this.launch(); return; }
        this.place();
        this._window.unminimize();
        if (this._focusOnShow) this._window.activate(global.get_current_time());
    }

    hide() {
        this._wantVisible = false;
        this._window?.minimize();
    }

    toggle() {
        if (this.isVisible) this.hide(); else this.show();
    }

    close() {
        this._wantVisible = false;
        try { this._window?.delete(global.get_current_time()); } catch (_) { /* already gone */ }
    }

    launch() {
        if (this._window || this._launchGuardId) return;
        // Prefer adopting an already-open window over spawning a duplicate.
        if (this._adoptExisting()) return;
        const now = GLib.get_monotonic_time();
        if (this._lastLaunchAt && now - this._lastLaunchAt < RELAUNCH_COOLDOWN_US) return;
        this._lastLaunchAt = now;
        this._claimUntil = now + CLAIM_WINDOW_US;
        // Guard against double launches while the app is starting up.
        this._launchGuardId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 30, () => {
            this._launchGuardId = 0;
            return GLib.SOURCE_REMOVE;
        });
        try {
            this._launch();
        } catch (e) {
            console.error(`[JonathanDesktop] ${this._name}: launch failed: ${e.message}`);
        }
    }

    _ensureWorkspace(win) {
        if (this._workspaceIndex === null || !win) return;
        try {
            const wm = global.workspace_manager;
            while (wm.get_n_workspaces() <= this._workspaceIndex)
                wm.append_new_workspace(false, global.get_current_time());
            if (win.is_on_all_workspaces?.())
                win.unstick?.();
            if (win.get_workspace?.()?.index() !== this._workspaceIndex)
                win.change_workspace_by_index(this._workspaceIndex, false);
        } catch (e) {
            console.error(`[JonathanDesktop] ${this._name}: workspace move failed: ${e.message}`);
        }
    }

    adoptExisting() {
        return this._adoptExisting();
    }

    place() {
        const win = this._window;
        if (!win) return;
        try {
            this._ensureWorkspace(win);
            if (win.is_fullscreen?.()) win.unmake_fullscreen();
            if (this._maximize) {
                if (!win.is_maximized?.()) {
                    try {
                        win.maximize();
                    } catch (_) {
                        try {
                            win.set_maximize_flags?.(
                                Meta.MaximizeFlags.HORIZONTAL | Meta.MaximizeFlags.VERTICAL);
                        } catch (_) {}
                    }
                }
                return;
            }
            const r = this._getRect?.();
            if (!r) return;
            if (win.get_maximize_flags?.() || win.is_maximized?.()) {
                try {
                    win.unmaximize();
                } catch (_) {
                    try {
                        win.set_unmaximize_flags?.(
                            Meta.MaximizeFlags.HORIZONTAL | Meta.MaximizeFlags.VERTICAL);
                    } catch (_) {}
                }
            }
            win.move_resize_frame(true, r.x, r.y, r.width, r.height);
        } catch (e) {
            console.error(`[JonathanDesktop] ${this._name}: place failed: ${e.message}`);
        }
    }

    destroy() {
        this._destroyed = true;
        this._forget(false);
        this._clearPendingWindows();
        for (const id of this._displayIds) global.display.disconnect(id);
        this._displayIds = [];
        for (const id of this._wmIds) {
            try { global.window_manager.disconnect(id); } catch (_) {}
        }
        this._wmIds = [];
        for (const id of this._sources) GLib.source_remove(id);
        this._sources.clear();
        if (this._launchGuardId) GLib.source_remove(this._launchGuardId);
        this._launchGuardId = 0;
    }

    // ---- internals ------------------------------------------------------

    _isOwnedByOther(win) {
        const owner = OWNERS.get(win);
        return Boolean(owner && owner !== this);
    }

    _safeMatch(win) {
        if (!win || this._isOwnedByOther(win)) return false;
        try { return !!this._match(win); } catch (_) { return false; }
    }

    _wants(win) {
        if (!win || this._isOwnedByOther(win)) return false;
        if (this._safeMatch(win)) return true;
        if (this._claim && this._claimUntil > 0 && GLib.get_monotonic_time() <= this._claimUntil) {
            try { return !!this._claim(win); } catch (_) { return false; }
        }
        return false;
    }

    _adoptExisting() {
        if (this._window || this._destroyed) return !!this._window;
        for (const actor of global.get_window_actors()) {
            const win = actor.meta_window;
            if (this._wants(win)) { this._adopt(win); return true; }
        }
        return false;
    }

    _idle(fn, priority = GLib.PRIORITY_DEFAULT_IDLE) {
        const id = GLib.idle_add(priority, () => {
            this._sources.delete(id);
            if (!this._destroyed) fn();
            return GLib.SOURCE_REMOVE;
        });
        this._sources.add(id);
    }

    _delay(ms, fn) {
        const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
            this._sources.delete(id);
            if (!this._destroyed) fn();
            return GLib.SOURCE_REMOVE;
        });
        this._sources.add(id);
    }

    _dropPending(win) {
        const entry = this._pendingWindows.get(win);
        if (!entry) return;
        this._pendingWindows.delete(win);
        for (const id of entry.winIds) { try { win.disconnect(id); } catch (_) {} }
        if (entry.actor) {
            for (const id of entry.actorIds) { try { entry.actor.disconnect(id); } catch (_) {} }
        }
        for (const sid of entry.sourceIds ?? []) {
            if (this._sources.delete(sid)) {
                try { GLib.source_remove(sid); } catch (_) {}
            }
        }
    }

    _clearPendingWindows() {
        for (const win of [...this._pendingWindows.keys()])
            this._dropPending(win);
    }

    _onWindowCreated(win) {
        if (this._window || this._destroyed || !win || this._isOwnedByOther(win) || this._pendingWindows.has(win)) return;
        const check = () => {
            if (this._destroyed || this._window || this._isOwnedByOther(win)) {
                this._dropPending(win);
                return;
            }
            if (this._wants(win)) {
                this._dropPending(win);
                this._adopt(win, true);
            }
        };

        if (this._wants(win)) {
            this._adopt(win, true);
            return;
        }

        // On Wayland, Chrome creates the Meta.Window before its compositor actor,
        // wm_class, and gtk_application_id are committed. Watch property changes,
        // first-frame, and short delayed checks instead of giving up after 1 idle tick.
        const winIds = [];
        for (const sig of ['notify::wm-class', 'notify::gtk-application-id', 'notify::title', 'shown']) {
            try { winIds.push(win.connect(sig, check)); } catch (_) {}
        }
        try { winIds.push(win.connect('unmanaged', () => this._dropPending(win))); } catch (_) {}

        const actor = win.get_compositor_private?.() ?? null;
        const actorIds = [];
        if (actor) {
            try { actorIds.push(actor.connect('first-frame', check)); } catch (_) {}
            try { actorIds.push(actor.connect('destroy', () => this._dropPending(win))); } catch (_) {}
        }
        const sourceIds = [];
        const addScopedIdle = fn => {
            const id = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                this._sources.delete(id);
                if (!this._destroyed) fn();
                return GLib.SOURCE_REMOVE;
            });
            this._sources.add(id);
            sourceIds.push(id);
        };
        const addScopedDelay = (ms, fn) => {
            const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
                this._sources.delete(id);
                if (!this._destroyed) fn();
                return GLib.SOURCE_REMOVE;
            });
            this._sources.add(id);
            sourceIds.push(id);
        };
        this._pendingWindows.set(win, {winIds, actor, actorIds, sourceIds});

        addScopedIdle(check);
        addScopedDelay(250, check);
        addScopedDelay(900, check);
        // Stop watching unrelated windows once startup identity has had plenty of time to commit
        addScopedDelay(5000, () => this._dropPending(win));
    }

    _adopt(win, deferInitialPlace = false) {
        if (this._isOwnedByOther(win)) return;
        this._clearPendingWindows();
        this._window = win;
        this._claimUntil = 0;
        this._lastLaunchAt = 0;
        OWNERS.set(win, this);
        if (this._launchGuardId) { GLib.source_remove(this._launchGuardId); this._launchGuardId = 0; }
        console.warn(`[JonathanDesktop] ${this._name}: adopted "${win.get_title?.() ?? ''}" (${win.get_wm_class?.() ?? ''})`);

        this._windowIds.push(win.connect('unmanaged', () => this._forget(true)));
        this._windowIds.push(win.connect('notify::minimized', () => {
            if (!this._destroyed && this._window === win && win.minimized && this._preventMinimize?.()) {
                this._idle(() => {
                    if (this._destroyed || this._window !== win || !this._preventMinimize?.()) return;
                    try { win.unminimize(); } catch (_) {}
                    this.place();
                });
                return;
            }
            this._onStateChanged?.(this);
        }));
        if (this._lock) {
            this._windowIds.push(win.connect('position-changed', () => this._scheduleEnforce()));
            this._windowIds.push(win.connect('size-changed', () => this._scheduleEnforce()));
            if (this._maximize) {
                for (const sig of ['notify::maximized-horizontally', 'notify::maximized-vertically', 'notify::fullscreen']) {
                    try { this._windowIds.push(win.connect(sig, () => this._scheduleEnforce())); } catch (_) {}
                }
            }
            if (this._workspaceIndex !== null)
                this._windowIds.push(win.connect('workspace-changed', () => this._scheduleEnforce()));
            // Cheap safety net (no subprocesses, just a rect compare every 10s).
            this._fallbackId = GLib.timeout_add_seconds(GLib.PRIORITY_LOW, 10, () => {
                if (!this._destroyed && this._isOnActiveWorkspace())
                    this._scheduleEnforce();
                return GLib.SOURCE_CONTINUE;
            });
        }

        // For newly created Wayland windows, defer move_resize_frame slightly until
        // the client commits its first configure/frame to avoid Mutter invalid-geometry warnings.
        if (deferInitialPlace) {
            this._ensureWorkspace(win);
            this._delay(120, () => this.place());
        } else {
            this.place();
            this._idle(() => this.place());
        }
        if (this._autoShow || this._wantVisible) {
            win.unminimize();
            const onActiveWs = this._workspaceIndex === null ||
                this._workspaceIndex === global.workspace_manager.get_active_workspace_index();
            if (this._wantVisible && this._focusOnShow && onActiveWs)
                win.activate(global.get_current_time());
        } else {
            win.minimize();
        }
        // Wayland Chrome windows often re-assert saved bounds shortly after mapping.
        this._delay(240, () => this.place());
        this._delay(700, () => this.place());
        this._onStateChanged?.(this);
    }

    _forget(notify) {
        const win = this._window;
        if (win) {
            if (OWNERS.get(win) === this) OWNERS.delete(win);
            for (const id of this._windowIds) { try { win.disconnect(id); } catch (_) {} }
        }
        this._windowIds = [];
        this._window = null;
        this._inGrab = false;
        if (this._enforceId) { GLib.source_remove(this._enforceId); this._enforceId = 0; }
        if (this._fallbackId) { GLib.source_remove(this._fallbackId); this._fallbackId = 0; }
        if (notify && !this._destroyed) this._onStateChanged?.(this);
    }

    _isOnActiveWorkspace() {
        if (this._workspaceIndex === null) return true;
        return global.workspace_manager.get_active_workspace_index() === this._workspaceIndex;
    }

    _isCorrect() {
        const win = this._window;
        if (!win) return true;
        if (win.minimized) return !this._preventMinimize?.();
        if (this._workspaceIndex !== null && win.get_workspace?.()?.index() !== this._workspaceIndex)
            return false;
        if (win.is_fullscreen?.()) return false;
        if (this._maximize)
            return Boolean(win.is_maximized?.());
        const r = this._getRect?.();
        if (!r) return true;
        const f = win.get_frame_rect();
        return Math.abs(f.x - r.x) <= GEOMETRY_TOLERANCE_PX &&
            Math.abs(f.y - r.y) <= GEOMETRY_TOLERANCE_PX &&
            Math.abs(f.width - r.width) <= GEOMETRY_TOLERANCE_PX &&
            Math.abs(f.height - r.height) <= GEOMETRY_TOLERANCE_PX;
    }

    _scheduleEnforce() {
        if (!this._lock || this._inGrab || this._enforceId || !this._window) return;
        this._enforceId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._enforceId = 0;
            if (this._isCorrect()) return GLib.SOURCE_REMOVE;
            // Rate limit: a client that refuses the size must not spin us.
            const now = GLib.get_monotonic_time();
            this._corrections = this._corrections.filter(t => now - t < 1e6);
            if (this._corrections.length >= MAX_CORRECTIONS_PER_SECOND) return GLib.SOURCE_REMOVE;
            this._corrections.push(now);
            this.place();
            return GLib.SOURCE_REMOVE;
        });
    }
}
