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
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {PinnedWindow} from './pinnedWindow.js';

const CRASH_RELAUNCH_COOLDOWN_US = 20 * 1e6;
const EXIT_CHECK_POLL_MS = 800;
const EXIT_CHECK_MAX_ATTEMPTS = 5; // up to ~4s for slow browser shutdown flushes
const COPILOT_OPEN_SETTLE_MS = 1200;

// Linux evdev keycodes for Edge's built-in Copilot sidebar toggle: Ctrl+Shift+.
const EVDEV_KEY_LEFTCTRL = 29;
const EVDEV_KEY_LEFTSHIFT = 42;
const EVDEV_KEY_DOT = 52;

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
        if (ids.some(v => v.includes('microsoft-edge-beta') || v.includes('microsoft-edge-dev')))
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

/**
 * Send Ctrl+Shift+. via Mutter's Clutter virtual keyboard device to open
 * Microsoft Edge's built-in Copilot Side Pane (which has page-inspection context).
 */
function sendEdgeCopilotShortcut() {
    try {
        const seat = Clutter.get_default_backend().get_default_seat();
        const vkbd = seat.create_virtual_device(Clutter.InputDeviceType.KEYBOARD_DEVICE);
        const t = GLib.get_monotonic_time();
        vkbd.notify_key(t, EVDEV_KEY_LEFTCTRL, Clutter.KeyState.PRESSED);
        vkbd.notify_key(t + 1000, EVDEV_KEY_LEFTSHIFT, Clutter.KeyState.PRESSED);
        vkbd.notify_key(t + 2000, EVDEV_KEY_DOT, Clutter.KeyState.PRESSED);
        vkbd.notify_key(t + 25000, EVDEV_KEY_DOT, Clutter.KeyState.RELEASED);
        vkbd.notify_key(t + 26000, EVDEV_KEY_LEFTSHIFT, Clutter.KeyState.RELEASED);
        vkbd.notify_key(t + 27000, EVDEV_KEY_LEFTCTRL, Clutter.KeyState.RELEASED);
        return true;
    } catch (e) {
        console.error(`[JonathanDesktop] Failed to send Edge Copilot shortcut (Ctrl+Shift+.): ${e.message}`);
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
    constructor({policy, getRect, isBaseActive, onBeforeWake = null}) {
        this._policy = policy;
        this._getRect = getRect;
        this._isBaseActive = isBaseActive;
        this._onBeforeWake = onBeforeWake;
        this._suspended = false;
        this._manuallyClosed = false;
        this._lastCrashRelaunchUs = 0;
        this._crashCheckId = 0;
        this._autoStartId = 0;
        this._copilotTimerId = 0;
        this._pendingCopilotOpen = false;
        this._hadWindow = false;
        this._destroyed = false;

        this._focusWinId = global.display.connect('notify::focus-window', () => {
            this._maybeScheduleCopilotOpen();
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
            autoShow: true,
            focusOnShow: false,
            onStateChanged: pin => this._onPinStateChanged(pin),
        });

        this._hadWindow = Boolean(this._pin.window);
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
            if (this._destroyed || this._suspended || !this._isBaseActive() || this._manuallyClosed)
                return GLib.SOURCE_REMOVE;
            if (!this._pin.window && !this._pin.adoptExisting())
                this._pin.launch();
            else
                this._pin.place();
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
            return;
        }
        if (this._pin.adoptExisting()) {
            this._onBeforeWake?.(this._pin.window);
            this._pin.place();
            if (this._pendingCopilotOpen && this._pin.window)
                Main.activateWindow(this._pin.window, global.get_current_time(), this.workspaceIndex);
            this._maybeScheduleCopilotOpen();
            return;
        }
        // Respect a deliberate manual close; do not force-relaunch unexpectedly unless
        // user clicks the browser in the Dock (which calls activateAndFocus()).
        if (!this._manuallyClosed)
            this._pin.launch();
    }

    /**
     * Explicitly activate BASE Workspace 3 and focus (or launch) the dedicated
     * WS3 browser window — used by Dock icon focus routing.
     */
    activateAndFocus() {
        if (this._destroyed) return;
        this._suspended = false;
        this._manuallyClosed = false;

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
            this._launchBrowser(false);
        }
    }

    place() {
        if (this._destroyed || this._suspended || !this._isBaseActive()) return;
        this._pin?.place();
    }

    /** Suspend when switching away from BASE to Pulse (minimizes all WS3 browser windows). */
    suspend() {
        this._suspended = true;
        this._clearTimers();
        try { this._pin?.window?.minimize(); } catch (_) {}
        try {
            const targetId = this._policy?.chromeDesktopId ?? 'microsoft-edge.desktop';
            for (const actor of global.get_window_actors()) {
                const win = actor.meta_window;
                if (win && win !== this._pin?.window && !win.minimized &&
                    isActualGoogleChromeWindow(win, targetId)) {
                    try { win.minimize(); } catch (_) {}
                }
            }
        } catch (_) { /* ignore */ }
    }

    /** Resume when returning from Pulse to BASE. */
    resume() {
        if (this._destroyed) return;
        this._suspended = false;
        if (global.workspace_manager.get_active_workspace_index() === this.workspaceIndex) {
            this.onWorkspaceEntered();
        } else if (this._pin?.window) {
            this._pin.place();
        }
    }

    _maybeScheduleCopilotOpen() {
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

        this._copilotTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, COPILOT_OPEN_SETTLE_MS, () => {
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
            // Clear BEFORE sending so we never accidentally double-toggle Copilot closed
            this._pendingCopilotOpen = false;
            sendEdgeCopilotShortcut();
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
            const info = Gio.DesktopAppInfo.new(this._policy.chromeDesktopId);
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
            this._manuallyClosed = false;
            // If user is already on WS3 when Edge finishes mapping, focus it so
            // the one-shot Copilot sidebar open runs immediately.
            if (this._pendingCopilotOpen &&
                global.workspace_manager.get_active_workspace_index() === this.workspaceIndex) {
                Main.activateWindow(pin.window, global.get_current_time(), this.workspaceIndex);
            }
            this._maybeScheduleCopilotOpen();
            return;
        }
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
                if (exitType === 'Crashed' && this._policy.chromeAutoRecoverCrash) {
                    const now = GLib.get_monotonic_time();
                    if (now - this._lastCrashRelaunchUs >= CRASH_RELAUNCH_COOLDOWN_US) {
                        this._lastCrashRelaunchUs = now;
                        console.warn(`[JonathanDesktop] BASE WS3 browser (${cfgDir}) crashed — auto-recovering session`);
                        this._launchBrowser(true);
                    }
                } else {
                    this._manuallyClosed = true;
                    console.warn(`[JonathanDesktop] BASE WS3 browser (${cfgDir}) closed cleanly (${exitType}) — awaiting explicit reopen`);
                }
            });
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearTimers() {
        if (this._crashCheckId) { GLib.source_remove(this._crashCheckId); this._crashCheckId = 0; }
        if (this._autoStartId) { GLib.source_remove(this._autoStartId); this._autoStartId = 0; }
        if (this._copilotTimerId) { GLib.source_remove(this._copilotTimerId); this._copilotTimerId = 0; }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._clearTimers();
        if (this._focusWinId) {
            try { global.display.disconnect(this._focusWinId); } catch (_) {}
            this._focusWinId = 0;
        }
        this._pin?.destroy();
        this._pin = null;
    }
}
