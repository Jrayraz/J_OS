// Dedicated persistent browser manager for BASE layout / Ubuntu Workspace 3 (prot04).
//
// Defaults to Microsoft Edge (`microsoft-edge.desktop` / `/usr/bin/microsoft-edge-stable`),
// automatically opening the configured startup URL (default: user's signed-in Suno profile)
// in the Default Edge profile and triggering Edge's Copilot Side Pane (`Ctrl+Shift+.`)
// once on first focus so Copilot can inspect the active page right alongside the user.
//
// Also continues to support Google Chrome if the user switches `chrome-desktop-id`
// and `chrome-binary` back in J_OS Desktop Settings.
//
// Strictly excludes Chrome Beta, J_OS BASE/PULSE webapps, standalone PWAs, and dialogs.
// Placement uses GNOME Shell / Mutter's monitor work area without exclusive fullscreen.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GioUnix from 'gi://GioUnix';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {PinnedWindow} from './pinnedWindow.js';

const DesktopAppInfo = GioUnix?.DesktopAppInfo ?? Gio.DesktopAppInfo;

const CRASH_RELAUNCH_COOLDOWN_US = 6 * 1e6;
const EXIT_CHECK_POLL_MS = 800;
const EXIT_CHECK_MAX_ATTEMPTS = 5; // up to ~4s for slow browser shutdown flushes
const COPILOT_OPEN_SETTLE_MS = 1200;
const COPILOT_MODIFIER_RETRY_MS = 400;
const COPILOT_MODIFIER_MAX_RETRIES = 4;
const VKBD_HOLD_MS = 35;
const VKBD_DISPOSE_DELAY_MS = 50;
// Covers Microsoft Edge's Linux CSD top-right Minimize/Maximize/Close button cluster
const WS3_CONTROL_CAP_W = 144;
const WS3_CONTROL_CAP_H = 38;

// Linux evdev keycodes for Edge's built-in Copilot sidebar toggle: Ctrl+Shift+.
const EVDEV_KEY_LEFTCTRL = 29;
const EVDEV_KEY_LEFTSHIFT = 42;
const EVDEV_KEY_DOT = 52;
const ACTIVE_MODIFIER_MASK =
    Clutter.ModifierType.SHIFT_MASK |
    Clutter.ModifierType.CONTROL_MASK |
    Clutter.ModifierType.MOD1_MASK |
    Clutter.ModifierType.SUPER_MASK;

const EXCLUDED_BROWSER_TITLE_RE =
    /^(devtools\b|picture[\s-]in[\s-]picture$|task manager - (google chrome|microsoft\u200b? edge)$)/i;

function windowIds(win) {
    return [win.get_wm_class?.(), win.get_wm_class_instance?.(), win.get_gtk_application_id?.()]
        .filter(Boolean).map(v => String(v).toLowerCase());
}

export function isEdgeTarget(desktopId = '', binary = '') {
    const id = String(desktopId || '').toLowerCase();
    const bin = String(binary || '').toLowerCase();
    return id.includes('edge') || bin.includes('edge');
}

function browserConfigDirName(desktopId, binary) {
    if (isEdgeTarget(desktopId, binary)) {
        const lower = `${desktopId} ${binary}`.toLowerCase();
        if (lower.includes('edge-beta')) return 'microsoft-edge-beta';
        if (lower.includes('edge-dev')) return 'microsoft-edge-dev';
        return 'microsoft-edge';
    }
    return 'google-chrome';
}

/**
 * Match ONLY normal tabbed windows belonging to the configured BASE Workspace 3
 * browser (Microsoft Edge by default, or Google Chrome if configured), excluding
 * Chrome Beta, J_OS BASE/PULSE webapps, standalone PWAs, and dialogs/DevTools/PiP.
 */
export function isActualGoogleChromeWindow(win, browserDesktopId = 'microsoft-edge.desktop') {
    if (!win) return false;
    try {
        if (win.get_window_type?.() !== Meta.WindowType.NORMAL)
            return false;
        if (win.is_skip_taskbar?.() || win.get_transient_for?.())
            return false;
    } catch (_) { /* ignore */ }

    const ids = windowIds(win);
    const rawTitle = String(win.get_title?.() ?? '').replace(/[\u200b\u200e\u200f]/g, '').trim();
    const title = rawTitle.toLowerCase();

    // Hard-exclude J_OS BASE/PULSE webapps, Chrome Beta, and standalone Chromium/Edge PWAs
    if (ids.some(v =>
        v.includes('chrome-beta') ||
        v.startsWith('jos-webapp-') ||
        v.startsWith('jos-pulse-') ||
        v.startsWith('chrome-127.0.0.1') ||
        v.startsWith('msedge-127.0.0.1') ||
        /^(?:chrome|msedge)-[a-p]{32}-/.test(v) ||
        /^(?:chrome|msedge)-[a-z0-9.-]+__/.test(v)
    )) {
        return false;
    }

    if (EXCLUDED_BROWSER_TITLE_RE.test(rawTitle))
        return false;
    if (title.endsWith(' - google chrome beta'))
        return false;

    const targetId = String(browserDesktopId || 'microsoft-edge.desktop').toLowerCase();
    const targetBare = targetId.endsWith('.desktop') ? targetId.slice(0, -'.desktop'.length) : targetId;
    const targetingEdge = isEdgeTarget(targetId);

    // Exclude 'j_os pulse' windows unless it's a normal tabbed browser window
    if (title.includes('j_os pulse') &&
        !title.endsWith(' - microsoft edge') &&
        !title.endsWith(' - google chrome')) {
        return false;
    }

    if (targetingEdge) {
        const allowBeta = targetId.includes('beta');
        const allowDev = targetId.includes('dev');
        if ((!allowBeta && ids.some(v => v.includes('microsoft-edge-beta'))) ||
            (!allowDev && ids.some(v => v.includes('microsoft-edge-dev'))))
            return false;
        try {
            const appId = Shell.WindowTracker.get_default().get_window_app(win)?.get_id()?.toLowerCase();
            if (appId && appId === targetId)
                return true;
        } catch (_) { /* ignore */ }
        if (ids.some(v => v === 'microsoft-edge' || v === 'microsoft-edge-stable' || v === 'msedge' || v === targetBare))
            return true;
        return false;
    }

    // Legacy Google Chrome Stable matching
    try {
        const appId = Shell.WindowTracker.get_default().get_window_app(win)?.get_id()?.toLowerCase();
        if (appId && appId === targetId)
            return true;
    } catch (_) { /* ignore */ }

    if (ids.some(v => v === 'google-chrome' || v === targetBare))
        return true;

    return false;
}

export const isDedicatedWorkspaceBrowserWindow = isActualGoogleChromeWindow;

/**
 * Check whether the WS3 browser's main process is still shutting down
 * (holding its SingletonLock symlink to a live PID).
 */
function isBrowserProcessStillAlive(configDirName) {
    try {
        const lockPath = GLib.build_filenamev([GLib.get_user_config_dir(), configDirName, 'SingletonLock']);
        const target = GLib.file_read_link(lockPath);
        const m = String(target ?? '').match(/-(\d+)$/);
        if (!m) return false;
        const pid = Number(m[1]);
        return Number.isInteger(pid) && pid > 1 && GLib.file_test(`/proc/${pid}`, GLib.FileTest.IS_DIR);
    } catch (_) {
        return false;
    }
}

/**
 * Asynchronously inspect the browser's Default/Preferences `profile.exit_type`
 * using proper JSON parsing without blocking the GNOME Shell main thread.
 */
function readBrowserExitTypeAsync(configDirName, callback) {
    try {
        const path = GLib.build_filenamev([GLib.get_user_config_dir(), configDirName, 'Default', 'Preferences']);
        const file = Gio.File.new_for_path(path);
        file.load_contents_async(null, (f, res) => {
            try {
                const [ok, bytes] = f.load_contents_finish(res);
                if (!ok) { callback('Unknown'); return; }
                const text = new TextDecoder().decode(bytes);
                const parsed = JSON.parse(text);
                const exitType = parsed?.profile?.exit_type;
                callback(typeof exitType === 'string' ? exitType : 'Unknown');
            } catch (_) {
                callback('Unknown');
            }
        });
    } catch (_) {
        callback('Unknown');
    }
}

function hasPhysicalModifierHeld() {
    try {
        const [, , mods] = global.get_pointer();
        return (mods & ACTIVE_MODIFIER_MASK) !== 0;
    } catch (_) {
        return false;
    }
}

export class ChromeWorkspaceManager {
    /**
     * @param {object} opts
     * @param {object} opts.policy               workspacePolicy object
     * @param {() => object|null} opts.getRect   returns full usable work area {x,y,width,height}
     * @param {() => boolean} opts.isBaseActive  returns true only when active J_OS desktop is BASE
     */
    constructor({policy, getRect, isBaseActive, onBeforeWake = null, getTheme = null, onOpenSettings = null}) {
        this._policy = policy;
        this._getRect = getRect;
        this._isBaseActive = isBaseActive;
        this._onBeforeWake = onBeforeWake;
        this._getTheme = getTheme;
        this._onOpenSettings = onOpenSettings;
        this._suspended = false;
        this._lastCrashRelaunchUs = 0;
        this._crashCheckId = 0;
        this._autoStartId = 0;
        this._copilotTimerId = 0;
        this._copilotRetryCount = 0;
        this._activeVkbd = null;
        this._vkbdKeysPressed = false;
        this._vkbdReleaseId = 0;
        this._vkbdDisposeId = 0;
        this._pendingCopilotOpen = false;
        this._hadWindow = false;
        this._destroyed = false;

        // System-workspace window control cap (covers Edge's top-right Minimize/Maximize/Close)
        this._cap = null;
        this._capIcon = null;
        this._capLabel = null;
        this._capMenu = null;
        this._capMenuManager = null;
        this._capWin = null;
        this._capWinIds = [];
        this._overviewShowId = Main.overview.connect('showing', () => this.syncSurfaceOverlay());
        this._overviewHideId = Main.overview.connect('hidden', () => this.syncSurfaceOverlay());
        this._restackedId = global.display.connect('restacked', () => this.syncSurfaceOverlay());

        this._focusWinId = global.display.connect('notify::focus-window', () => {
            this._maybeScheduleCopilotOpen();
            this.syncSurfaceOverlay();
        });

        this._pin = new PinnedWindow({
            name: 'base-ws3-chrome',
            workspaceIndex: policy.chromeWorkspaceIndex,
            match: win => !this._suspended && this._isBaseActive() &&
                isActualGoogleChromeWindow(win, this._policy.chromeDesktopId),
            claim: win => !this._suspended && this._isBaseActive() &&
                isActualGoogleChromeWindow(win, this._policy.chromeDesktopId),
            launch: () => this._launchBrowser(false),
            getRect: () => this._getRect(),
            lock: true,
            maximize: true,
            hardLock: true,
            preventMinimize: () => !this._suspended && this._isBaseActive(),
            autoShow: true,
            focusOnShow: false,
            onStateChanged: pin => this._onPinStateChanged(pin),
        });

        this._hadWindow = Boolean(this._pin.window);
        this._bindCapWindow(this._pin.window);
        this.syncSurfaceOverlay();
    }

    get window() { return this._pin?.window ?? null; }
    get workspaceIndex() { return this._policy.chromeWorkspaceIndex; }

    _isEdge() {
        return isEdgeTarget(this._policy.chromeDesktopId, this._policy.chromeBinary);
    }

    _configDirName() {
        return browserConfigDirName(this._policy.chromeDesktopId, this._policy.chromeBinary);
    }

    /**
     * Auto-start the persistent WS3 browser (Microsoft Edge by default) in the background
     * on BASE Workspace 3 without stealing focus from whichever workspace the user is using.
     */
    scheduleAutoStart(delayMs = 1500) {
        if (this._destroyed || this._suspended || !this._isBaseActive()) return;
        if (this._autoStartId) { GLib.source_remove(this._autoStartId); this._autoStartId = 0; }
        this._autoStartId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._autoStartId = 0;
            if (this._destroyed || this._suspended || !this._isBaseActive())
                return GLib.SOURCE_REMOVE;
            if (!this._pin.window && !this._pin.adoptExisting())
                this._pin.launch();
            else
                this._pin.place();
            this.syncSurfaceOverlay();
            return GLib.SOURCE_REMOVE;
        });
    }

    /** Called when user enters BASE Workspace 3 directly. */
    onWorkspaceEntered() {
        if (this._destroyed || this._suspended || !this._isBaseActive()) return;
        if (this._pin.window) {
            this._onBeforeWake?.(this._pin.window);
            this._pin.place();
            this._pin.window.unminimize();
            if (this._pendingCopilotOpen)
                Main.activateWindow(this._pin.window, global.get_current_time(), this.workspaceIndex);
            this._maybeScheduleCopilotOpen();
            this.syncSurfaceOverlay();
            return;
        }
        if (this._pin.adoptExisting()) {
            this._onBeforeWake?.(this._pin.window);
            this._pin.place();
            if (this._pendingCopilotOpen && this._pin.window)
                Main.activateWindow(this._pin.window, global.get_current_time(), this.workspaceIndex);
            this._maybeScheduleCopilotOpen();
            this.syncSurfaceOverlay();
            return;
        }
        // System workspace is always-available: respawn automatically if not currently mapped
        this._pin.launch();
    }

    /**
     * Explicitly activate BASE Workspace 3 and focus (or launch) the dedicated
     * WS3 browser window.
     */
    activateAndFocus() {
        if (this._destroyed) return;
        this._suspended = false;

        const wm = global.workspace_manager;
        while (wm.get_n_workspaces() <= this.workspaceIndex)
            wm.append_new_workspace(false, global.get_current_time());
        const ws = wm.get_workspace_by_index(this.workspaceIndex);
        if (ws && wm.get_active_workspace_index() !== this.workspaceIndex)
            ws.activate(global.get_current_time());

        if (!this._pin.window)
            this._pin.adoptExisting();

        if (this._pin.window) {
            this._onBeforeWake?.(this._pin.window);
            this._pin.place();
            this._pin.window.unminimize();
            Main.activateWindow(this._pin.window, global.get_current_time(), this.workspaceIndex);
            this._maybeScheduleCopilotOpen();
        } else {
            this._pin.launch();
        }
    }

    place() {
        if (this._destroyed || this._suspended || !this._isBaseActive()) return;
        this._pin?.place();
        this.syncSurfaceOverlay();
    }

    ownsWindow(win) {
        if (!win) return false;
        if (win === this._pin?.window) return true;
        return Boolean(this._suspendedWindows?.has(win));
    }

    /** Suspend when switching away from BASE to Pulse (minimizes all WS3 browser windows). */
    suspend() {
        this._suspended = true;
        this._clearTimers();
        this._hideCap();
        if (!this._suspendedWindows) this._suspendedWindows = new Set();
        this._suspendedWindows.clear();
        if (this._pin?.window) {
            this._suspendedWindows.add(this._pin.window);
            try { this._pin.window.minimize(); } catch (_) {}
        }
        try {
            const targetId = this._policy?.chromeDesktopId ?? 'microsoft-edge.desktop';
            for (const actor of global.get_window_actors()) {
                const win = actor.meta_window;
                if (win && win !== this._pin?.window && !win.minimized &&
                    isActualGoogleChromeWindow(win, targetId)) {
                    this._suspendedWindows.add(win);
                    try { win.minimize(); } catch (_) {}
                }
            }
        } catch (_) { /* ignore */ }
    }

    /** Resume when returning from Pulse to BASE. */
    resume() {
        if (this._destroyed) return;
        this._suspended = false;
        this._suspendedWindows?.clear();
        if (global.workspace_manager.get_active_workspace_index() === this.workspaceIndex) {
            this.onWorkspaceEntered();
        } else if (this._pin?.window) {
            this._pin.place();
        }
        this.syncSurfaceOverlay();
    }

    // ---- J_OS System Workspace Control Cap (replaces Edge ─ □ × buttons) ----

    _ensureCap() {
        if (this._cap || this._destroyed) return this._cap;
        const inner = new St.BoxLayout({
            style_class: 'jos-ws3-cap-inner',
            x_align: Clutter.ActorAlign.CENTER,
            y_align: Clutter.ActorAlign.CENTER,
            x_expand: true,
            y_expand: true,
        });
        this._capIcon = new St.Icon({
            icon_name: 'changes-prevent-symbolic',
            icon_size: 13,
            style_class: 'jos-ws3-cap-icon',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._capLabel = new St.Label({
            text: 'WS3 · SYSTEM',
            style_class: 'jos-ws3-cap-label',
            y_align: Clutter.ActorAlign.CENTER,
        });
        inner.add_child(this._capIcon);
        inner.add_child(this._capLabel);

        this._cap = new St.Button({
            style_class: 'jos-ws3-cap',
            child: inner,
            reactive: true,
            can_focus: false,
            track_hover: true,
            visible: false,
        });
        this._cap.connect('button-press-event', (_a, ev) => {
            const btn = ev.get_button();
            if (btn === 1 || btn === 3) {
                this._openCapMenu();
                return Clutter.EVENT_STOP;
            }
            return Clutter.EVENT_STOP;
        });
        this._cap.connect('clicked', () => this._openCapMenu());
        global.window_group.add_child(this._cap);
        this.applyTheme();
        return this._cap;
    }

    _destroyCapMenu(immediate = false) {
        const menu = this._capMenu;
        this._capMenu = null;
        this._capMenuManager = null;
        if (!menu) return;
        try { menu.close(false); } catch (_) {}
        if (immediate) {
            try { menu.destroy(); } catch (_) {}
        } else {
            GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                try { menu.destroy(); } catch (_) {}
                return GLib.SOURCE_REMOVE;
            });
        }
    }

    _openCapMenu() {
        if (this._destroyed || !this._cap || !this._cap.visible) return;
        if (this._capMenu?.isOpen) {
            this._destroyCapMenu(false);
            return;
        }
        this._destroyCapMenu(false);
        const menu = new PopupMenu.PopupMenu(this._cap, 0.85, St.Side.TOP);
        menu.actor.add_style_class_name('jos-gear-menu');
        Main.uiGroup.add_child(menu.actor);
        this._capMenuManager = new PopupMenu.PopupMenuManager(this._cap);
        this._capMenuManager.addMenu(menu);
        this._capMenu = menu;

        const hdr = new PopupMenu.PopupMenuItem('WORKSPACE 3 · SYSTEM SURFACE', {reactive: false, can_focus: false});
        hdr.label.add_style_class_name('jos-menu-header');
        const theme = this._getTheme?.();
        if (theme) hdr.label.set_style(`color: ${theme.accentColor};`);
        menu.addMenuItem(hdr);
        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        if (this._isEdge()) {
            menu.addAction('Toggle Copilot Side Pane', () => {
                const win = this._pin?.window;
                if (win) Main.activateWindow(win, global.get_current_time(), this.workspaceIndex);
                GLib.timeout_add(GLib.PRIORITY_DEFAULT, 180, () => {
                    if (!this._destroyed && !hasPhysicalModifierHeld())
                        this._sendEdgeCopilotShortcut();
                    return GLib.SOURCE_REMOVE;
                });
            });
        }
        const startupUrl = String(this._policy.ws3BrowserStartupUrl ?? '').trim();
        if (startupUrl) {
            menu.addAction('Open Startup Page Tab', () => {
                try {
                    const bin = this._policy.chromeBinary || '/usr/bin/microsoft-edge-stable';
                    if (GLib.file_test(bin, GLib.FileTest.IS_EXECUTABLE)) {
                        Gio.Subprocess.new([bin, '--profile-directory=Default', startupUrl], Gio.SubprocessFlags.NONE);
                    }
                } catch (_) { /* ignore */ }
            });
        }
        menu.addAction('Re-lock Maximized Surface', () => this.place());
        menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        menu.addAction('Workspace 3 Settings…', () => this._onOpenSettings?.());

        menu.connect('open-state-changed', (_m, isOpen) => {
            if (!isOpen && this._capMenu === menu)
                this._destroyCapMenu(false);
        });
        menu.open(true);
    }

    _hideCap() {
        this._destroyCapMenu(false);
        if (this._cap) this._cap.visible = false;
    }

    _unbindCapWindow() {
        if (this._capWin) {
            for (const id of this._capWinIds) {
                try { this._capWin.disconnect(id); } catch (_) {}
            }
        }
        this._capWin = null;
        this._capWinIds = [];
    }

    _bindCapWindow(win) {
        if (this._capWin === win) return;
        this._unbindCapWindow();
        if (!win) return;
        this._capWin = win;
        for (const sig of ['position-changed', 'size-changed', 'notify::minimized', 'notify::fullscreen', 'unmanaged']) {
            try {
                this._capWinIds.push(win.connect(sig, () => this.syncSurfaceOverlay()));
            } catch (_) {}
        }
    }

    applyTheme() {
        const theme = this._getTheme?.();
        if (!theme || !this._cap) return;
        this._cap.set_style(
            `background-color: ${theme.vitalsBg}; border: 1px solid ${theme.accentBorder}; ` +
            `border-top-width: 0; border-right-width: 0; color: ${theme.textColor};`
        );
        this._capIcon?.set_style(`color: ${theme.accentColor};`);
        this._capLabel?.set_style(`color: ${theme.textColor};`);
    }

    syncSurfaceOverlay() {
        if (this._destroyed) return;
        const win = this._pin?.window ?? null;
        const onWs3 = !this._suspended &&
            this._isBaseActive() &&
            !Main.overview?.visible &&
            global.workspace_manager.get_active_workspace_index() === this.workspaceIndex &&
            Boolean(win) &&
            !win.minimized &&
            !win.is_fullscreen?.();

        if (!onWs3) {
            this._hideCap();
            return;
        }

        const actor = win.get_compositor_private?.();
        if (!actor || actor.get_parent?.() !== global.window_group) {
            this._hideCap();
            return;
        }

        const cap = this._ensureCap();
        if (!cap) return;
        try {
            const rect = win.get_frame_rect();
            const capW = Math.min(WS3_CONTROL_CAP_W, Math.max(100, Math.floor(rect.width * 0.25)));
            const capH = WS3_CONTROL_CAP_H;
            cap.set_position(rect.x + rect.width - capW, rect.y);
            cap.set_size(capW, capH);
            // Stack right above Edge's WindowActor so foreground apps/dialogs always render ABOVE this cap
            global.window_group.set_child_above_sibling(cap, actor);
            cap.visible = true;
        } catch (_) {
            this._hideCap();
        }
    }

    _releaseVirtualKeyboard() {
        if (this._vkbdReleaseId) {
            try { GLib.source_remove(this._vkbdReleaseId); } catch (_) {}
            this._vkbdReleaseId = 0;
        }
        if (this._vkbdDisposeId) {
            try { GLib.source_remove(this._vkbdDisposeId); } catch (_) {}
            this._vkbdDisposeId = 0;
        }
        const vkbd = this._activeVkbd;
        const pressed = this._vkbdKeysPressed;
        this._activeVkbd = null;
        this._vkbdKeysPressed = false;
        if (!vkbd) return;
        if (pressed) {
            try {
                const now = GLib.get_monotonic_time();
                vkbd.notify_key(now, EVDEV_KEY_DOT, Clutter.KeyState.RELEASED);
                vkbd.notify_key(now, EVDEV_KEY_LEFTSHIFT, Clutter.KeyState.RELEASED);
                vkbd.notify_key(now, EVDEV_KEY_LEFTCTRL, Clutter.KeyState.RELEASED);
            } catch (_) { /* ignore */ }
        }
        try {
            // Force Mutter to release any virtual keyboard state immediately
            // instead of waiting for GJS GC (matches GNOME Shell ui/keyboard.js).
            vkbd.run_dispose?.();
        } catch (_) { /* ignore */ }
    }

    /**
     * Send Ctrl+Shift+. via Mutter's Clutter virtual keyboard device using real
     * wall-clock timestamps (never future timestamps) and explicit run_dispose()
     * so LeftShift/LeftCtrl can NEVER get stuck latched in Mutter's XKB state.
     */
    _sendEdgeCopilotShortcut() {
        this._releaseVirtualKeyboard();
        try {
            const seat = Clutter.get_default_backend().get_default_seat();
            const vkbd = seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
            this._activeVkbd = vkbd;

            const pressTime = GLib.get_monotonic_time();
            vkbd.notify_key(pressTime, EVDEV_KEY_LEFTCTRL, Clutter.KeyState.PRESSED);
            vkbd.notify_key(pressTime, EVDEV_KEY_LEFTSHIFT, Clutter.KeyState.PRESSED);
            vkbd.notify_key(pressTime, EVDEV_KEY_DOT, Clutter.KeyState.PRESSED);
            this._vkbdKeysPressed = true;

            this._vkbdReleaseId = GLib.timeout_add(GLib.PRIORITY_HIGH, VKBD_HOLD_MS, () => {
                this._vkbdReleaseId = 0;
                if (this._activeVkbd !== vkbd)
                    return GLib.SOURCE_REMOVE;
                try {
                    const relTime = GLib.get_monotonic_time();
                    vkbd.notify_key(relTime, EVDEV_KEY_DOT, Clutter.KeyState.RELEASED);
                    vkbd.notify_key(relTime, EVDEV_KEY_LEFTSHIFT, Clutter.KeyState.RELEASED);
                    vkbd.notify_key(relTime, EVDEV_KEY_LEFTCTRL, Clutter.KeyState.RELEASED);
                } catch (_) { /* ignore */ }
                this._vkbdKeysPressed = false;

                this._vkbdDisposeId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, VKBD_DISPOSE_DELAY_MS, () => {
                    this._vkbdDisposeId = 0;
                    if (this._activeVkbd === vkbd)
                        this._releaseVirtualKeyboard();
                    return GLib.SOURCE_REMOVE;
                });
                return GLib.SOURCE_REMOVE;
            });
            return true;
        } catch (e) {
            console.error(`[JonathanDesktop] Failed to send Edge Copilot shortcut (Ctrl+Shift+.): ${e.message}`);
            this._releaseVirtualKeyboard();
            return false;
        }
    }

    _maybeScheduleCopilotOpen(delayMs = COPILOT_OPEN_SETTLE_MS) {
        if (this._destroyed || this._suspended || !this._pendingCopilotOpen || !this._isBaseActive())
            return;
        if (!this._policy.ws3BrowserOpenCopilot || !this._isEdge()) {
            this._pendingCopilotOpen = false;
            return;
        }
        const win = this._pin?.window;
        if (!win) return;
        const activeWs = global.workspace_manager.get_active_workspace_index();
        if (activeWs !== this.workspaceIndex || global.display.focus_window !== win)
            return;
        if (this._copilotTimerId) return;

        this._copilotTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._copilotTimerId = 0;
            if (this._destroyed || this._suspended || !this._pendingCopilotOpen || !this._isBaseActive())
                return GLib.SOURCE_REMOVE;
            const curWin = this._pin?.window;
            if (!curWin ||
                global.workspace_manager.get_active_workspace_index() !== this.workspaceIndex ||
                global.display.focus_window !== curWin) {
                // Keep _pendingCopilotOpen armed until the user actually focuses Edge on WS3
                return GLib.SOURCE_REMOVE;
            }
            // Never inject synthetic Ctrl+Shift+. while user is physically holding a modifier key
            if (hasPhysicalModifierHeld()) {
                if (this._copilotRetryCount < COPILOT_MODIFIER_MAX_RETRIES) {
                    this._copilotRetryCount++;
                    this._maybeScheduleCopilotOpen(COPILOT_MODIFIER_RETRY_MS);
                } else {
                    this._copilotRetryCount = 0;
                    this._pendingCopilotOpen = false;
                }
                return GLib.SOURCE_REMOVE;
            }
            // Clear BEFORE sending so we never accidentally double-toggle Copilot closed
            this._copilotRetryCount = 0;
            this._pendingCopilotOpen = false;
            this._sendEdgeCopilotShortcut();
            return GLib.SOURCE_REMOVE;
        });
    }

    _launchBrowser(restoreSession = false) {
        const wsIdx = this.workspaceIndex;
        const bin = this._policy.chromeBinary || '/usr/bin/microsoft-edge-stable';
        const startupUrl = String(this._policy.ws3BrowserStartupUrl ?? '').trim();

        if (this._isEdge() && this._policy.ws3BrowserOpenCopilot)
            this._pendingCopilotOpen = true;

        try {
            if (GLib.file_test(bin, GLib.FileTest.IS_EXECUTABLE)) {
                const argv = [bin, '--profile-directory=Default'];
                if (restoreSession) {
                    argv.push('--restore-last-session');
                } else if (startupUrl) {
                    argv.push(startupUrl);
                }
                Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE);
                return;
            }
        } catch (e) {
            console.error(`[JonathanDesktop] WS3 browser binary launch failed: ${e.message}`);
        }

        // Fallback to configured desktop entry via GNOME Shell AppSystem
        try {
            const info = DesktopAppInfo.new(this._policy.chromeDesktopId);
            if (info) {
                const uris = (!restoreSession && startupUrl) ? [startupUrl] : [];
                info.launch_uris(uris, global.create_app_launch_context(0, wsIdx));
                return;
            }
            const app = Shell.AppSystem.get_default().lookup_app(this._policy.chromeDesktopId);
            if (app) {
                app.open_new_window(wsIdx);
                return;
            }
        } catch (e) {
            console.error(`[JonathanDesktop] WS3 browser desktop launch failed: ${e.message}`);
        }
    }

    _onPinStateChanged(pin) {
        if (this._destroyed) return;
        if (pin.window) {
            this._hadWindow = true;
            this._bindCapWindow(pin.window);
            this.syncSurfaceOverlay();
            // If user is already on WS3 when Edge finishes mapping, focus it so
            // the one-shot Copilot sidebar open runs immediately.
            if (this._pendingCopilotOpen &&
                global.workspace_manager.get_active_workspace_index() === this.workspaceIndex) {
                Main.activateWindow(pin.window, global.get_current_time(), this.workspaceIndex);
            }
            this._maybeScheduleCopilotOpen();
            return;
        }
        this._unbindCapWindow();
        this._hideCap();
        // Window just became unmanaged (closed or crashed) while active on BASE
        if (this._hadWindow && !this._suspended && this._isBaseActive()) {
            this._hadWindow = false;
            this._scheduleExitCheck(0);
        }
    }

    _scheduleExitCheck(attempt = 0) {
        if (this._crashCheckId) { GLib.source_remove(this._crashCheckId); this._crashCheckId = 0; }
        this._crashCheckId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, EXIT_CHECK_POLL_MS, () => {
            this._crashCheckId = 0;
            if (this._destroyed || this._suspended || !this._isBaseActive() || this._pin.window)
                return GLib.SOURCE_REMOVE;

            // Another WS3 browser window might still exist (e.g. user closed 1 of 2 windows)
            if (this._pin.adoptExisting()) {
                this._hadWindow = true;
                this._bindCapWindow(this._pin.window);
                this.syncSurfaceOverlay();
                return GLib.SOURCE_REMOVE;
            }

            const cfgDir = this._configDirName();
            if (isBrowserProcessStillAlive(cfgDir) && attempt + 1 < EXIT_CHECK_MAX_ATTEMPTS) {
                this._scheduleExitCheck(attempt + 1);
                return GLib.SOURCE_REMOVE;
            }

            readBrowserExitTypeAsync(cfgDir, exitType => {
                if (this._destroyed || this._suspended || !this._isBaseActive() || this._pin?.window)
                    return;
                // WS3 is a persistent system workspace: self-heal automatically if closed or crashed
                // (rate-limited by CRASH_RELAUNCH_COOLDOWN_US so a broken binary can never spin-loop).
                const onWs3 = global.workspace_manager.get_active_workspace_index() === this.workspaceIndex;
                const crashed = exitType === 'Crashed' && this._policy.chromeAutoRecoverCrash;
                if (!onWs3 && !crashed)
                    return; // will respawn seamlessly on next WS3 entry
                const now = GLib.get_monotonic_time();
                if (now - this._lastCrashRelaunchUs >= CRASH_RELAUNCH_COOLDOWN_US) {
                    this._lastCrashRelaunchUs = now;
                    console.warn(`[JonathanDesktop] BASE WS3 system workspace (${cfgDir}) exited (${exitType}) — restoring surface`);
                    this._launchBrowser(crashed);
                }
            });
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearTimers() {
        if (this._crashCheckId) { GLib.source_remove(this._crashCheckId); this._crashCheckId = 0; }
        if (this._autoStartId) { GLib.source_remove(this._autoStartId); this._autoStartId = 0; }
        if (this._copilotTimerId) { GLib.source_remove(this._copilotTimerId); this._copilotTimerId = 0; }
        this._copilotRetryCount = 0;
        this._releaseVirtualKeyboard();
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._clearTimers();
        this._unbindCapWindow();
        this._destroyCapMenu(true);
        if (this._overviewShowId) { try { Main.overview.disconnect(this._overviewShowId); } catch (_) {} this._overviewShowId = 0; }
        if (this._overviewHideId) { try { Main.overview.disconnect(this._overviewHideId); } catch (_) {} this._overviewHideId = 0; }
        if (this._restackedId) { try { global.display.disconnect(this._restackedId); } catch (_) {} this._restackedId = 0; }
        if (this._cap) {
            try { this._cap.destroy(); } catch (_) {}
            this._cap = null;
        }
        this._capIcon = null;
        this._capLabel = null;
        if (this._focusWinId) {
            try { global.display.disconnect(this._focusWinId); } catch (_) {}
            this._focusWinId = 0;
        }
        this._pin?.destroy();
        this._pin = null;
    }
}
