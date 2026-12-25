// Dedicated actual Google Chrome manager for BASE layout / Ubuntu Workspace 3 (prot03).
//
// Strictly uses actual Google Chrome (google-chrome.desktop / google-chrome-stable),
// never Chrome Beta, Chromium, or embedded webviews, and never touches BASE WS1/WS2
// webapps or Pulse desktop webapps.
//
// Placement uses GNOME Shell / Mutter's monitor work area (which already excludes
// the top system bar, fixed right Ubuntu Dock, and J_OS bottom vitals bar), without
// exclusive fullscreen or kiosk mode so tabs, address bar, and protected Shell chrome
// (including the always-on-top bottom-left Desktop Selection frame) remain accessible.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

import {PinnedWindow} from './pinnedWindow.js';

const CRASH_RELAUNCH_COOLDOWN_US = 20 * 1e6;
const EXIT_CHECK_POLL_MS = 800;
const EXIT_CHECK_MAX_ATTEMPTS = 5; // up to ~4s for slow Chrome shutdown flushes

const EXCLUDED_CHROME_TITLE_RE = /^(devtools\b|picture[\s-]in[\s-]picture$|task manager - google chrome$)/i;

function windowIds(win) {
    return [win.get_wm_class?.(), win.get_wm_class_instance?.(), win.get_gtk_application_id?.()]
        .filter(Boolean).map(v => String(v).toLowerCase());
}

/**
 * Match ONLY normal tabbed windows belonging to actual Google Chrome (Stable),
 * excluding Chrome Beta, J_OS webapps (jos-webapp-*, jos-pulse-*), Chrome PWAs
 * (chrome-<crx>-<profile>), and dialogs/popups/DevTools/PiP/Task Manager.
 */
export function isActualGoogleChromeWindow(win, chromeDesktopId = 'google-chrome.desktop') {
    if (!win) return false;
    try {
        if (win.get_window_type?.() !== Meta.WindowType.NORMAL)
            return false;
        if (win.is_skip_taskbar?.() || win.get_transient_for?.())
            return false;
    } catch (_) { /* ignore */ }

    const ids = windowIds(win);
    const rawTitle = String(win.get_title?.() ?? '').trim();
    const title = rawTitle.toLowerCase();

    // Hard-exclude Chrome Beta, J_OS BASE/PULSE webapps, and standalone Chrome PWAs (any profile)
    if (ids.some(v =>
        v.includes('chrome-beta') ||
        v.startsWith('jos-webapp-') ||
        v.startsWith('jos-pulse-') ||
        v.startsWith('chrome-127.0.0.1') ||
        /^chrome-[a-p]{32}-/.test(v) ||
        /^chrome-[a-z0-9.-]+__/.test(v)
    )) {
        return false;
    }

    if (EXCLUDED_CHROME_TITLE_RE.test(rawTitle))
        return false;
    if (title.endsWith(' - google chrome beta'))
        return false;
    // Only exclude 'j_os pulse' titles when not a normal tabbed Google Chrome browser window
    if (title.includes('j_os pulse') && !title.endsWith(' - google chrome'))
        return false;

    const targetId = String(chromeDesktopId || 'google-chrome.desktop').toLowerCase();
    const targetBare = targetId.endsWith('.desktop') ? targetId.slice(0, -'.desktop'.length) : targetId;

    try {
        const appId = Shell.WindowTracker.get_default().get_window_app(win)?.get_id()?.toLowerCase();
        if (appId && appId === targetId)
            return true;
    } catch (_) { /* ignore */ }

    if (ids.some(v => v === 'google-chrome' || v === targetBare))
        return true;

    return false;
}

/**
 * Check whether Chrome Stable's main browser process is still shutting down
 * (holding its SingletonLock symlink to a live PID).
 */
function isChromeProcessStillAlive() {
    try {
        const lockPath = GLib.build_filenamev([GLib.get_user_config_dir(), 'google-chrome', 'SingletonLock']);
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
 * Asynchronously inspect Chrome Stable's Default/Preferences `profile.exit_type`
 * using proper JSON parsing (avoids blocking the Shell main thread and avoids
 * matching unrelated extension `exit_type` keys).
 */
function readChromeExitTypeAsync(callback) {
    try {
        const path = GLib.build_filenamev([GLib.get_user_config_dir(), 'google-chrome', 'Default', 'Preferences']);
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
        this._hadWindow = false;
        this._destroyed = false;

        this._pin = new PinnedWindow({
            name: 'base-ws3-chrome',
            workspaceIndex: policy.chromeWorkspaceIndex,
            match: win => !this._suspended && this._isBaseActive() &&
                isActualGoogleChromeWindow(win, this._policy.chromeDesktopId),
            claim: win => !this._suspended && this._isBaseActive() &&
                isActualGoogleChromeWindow(win, this._policy.chromeDesktopId),
            launch: () => this._launchChrome(false),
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

    /**
     * Auto-start persistent Chrome in the background on BASE Workspace 3 without
     * stealing focus from whichever workspace the user is currently using.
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
            return;
        }
        if (this._pin.adoptExisting()) {
            this._onBeforeWake?.(this._pin.window);
            this._pin.place();
            return;
        }
        // Respect a deliberate manual close; do not force-relaunch unexpectedly unless
        // user clicks Chrome in the Dock (which calls activateAndFocus()).
        if (!this._manuallyClosed)
            this._pin.launch();
    }

    /**
     * Explicitly activate BASE Workspace 3 and focus (or launch) the dedicated
     * Google Chrome window — used by chrome-dock-focus on Dock icon clicks.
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
        } else {
            this._launchChrome(false);
        }
    }

    place() {
        if (this._destroyed || this._suspended || !this._isBaseActive()) return;
        this._pin?.place();
    }

    /** Suspend when switching away from BASE to Pulse (minimizes all Chrome Stable windows). */
    suspend() {
        this._suspended = true;
        this._clearTimers();
        try { this._pin?.window?.minimize(); } catch (_) {}
        // Also minimize any secondary Google Chrome windows (e.g. Ctrl+Click / Ctrl+N)
        // so they do not stay visible on PULSE while hidden from Activities Overview.
        try {
            const targetId = this._policy?.chromeDesktopId ?? 'google-chrome.desktop';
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

    _launchChrome(restoreSession = false) {
        const wsIdx = this.workspaceIndex;
        const bin = this._policy.chromeBinary || '/usr/bin/google-chrome-stable';

        // Launch Google Chrome Stable directly (Chrome 130+ creates its own
        // `app-com.google.Chrome-<pid>.scope`, avoiding double-cgroup crashpad leaks).
        try {
            if (GLib.file_test(bin, GLib.FileTest.IS_EXECUTABLE)) {
                const argv = [bin, '--profile-directory=Default'];
                if (restoreSession) argv.push('--restore-last-session');
                Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE);
                return;
            }
        } catch (e) {
            console.error(`[JonathanDesktop] Chrome binary launch failed: ${e.message}`);
        }

        // Fallback to google-chrome.desktop via GNOME Shell AppSystem
        try {
            const app = Shell.AppSystem.get_default().lookup_app(this._policy.chromeDesktopId);
            if (app) {
                app.open_new_window(wsIdx);
                return;
            }
            const info = Gio.DesktopAppInfo.new(this._policy.chromeDesktopId);
            if (info) {
                info.launch([], global.create_app_launch_context(0, wsIdx));
                return;
            }
        } catch (e) {
            console.error(`[JonathanDesktop] Chrome desktop launch failed: ${e.message}`);
        }
    }

    _onPinStateChanged(pin) {
        if (this._destroyed) return;
        if (pin.window) {
            this._hadWindow = true;
            this._manuallyClosed = false;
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

            // Another Google Chrome window might still exist (e.g. user closed 1 of 2 windows)
            if (this._pin.adoptExisting()) {
                this._hadWindow = true;
                return GLib.SOURCE_REMOVE;
            }

            // Wait while Chrome's browser process is still flushing Preferences on clean shutdown
            if (isChromeProcessStillAlive() && attempt + 1 < EXIT_CHECK_MAX_ATTEMPTS) {
                this._scheduleExitCheck(attempt + 1);
                return GLib.SOURCE_REMOVE;
            }

            readChromeExitTypeAsync(exitType => {
                if (this._destroyed || this._suspended || !this._isBaseActive() || this._pin?.window)
                    return;
                if (exitType === 'Crashed' && this._policy.chromeAutoRecoverCrash) {
                    const now = GLib.get_monotonic_time();
                    if (now - this._lastCrashRelaunchUs >= CRASH_RELAUNCH_COOLDOWN_US) {
                        this._lastCrashRelaunchUs = now;
                        console.warn('[JonathanDesktop] BASE WS3 Chrome crashed — auto-recovering session');
                        this._launchChrome(true);
                    }
                } else {
                    // Deliberate user close: respect it until user explicitly activates Chrome again
                    this._manuallyClosed = true;
                    console.warn(`[JonathanDesktop] BASE WS3 Chrome closed cleanly (${exitType}) — awaiting explicit reopen`);
                }
            });
            return GLib.SOURCE_REMOVE;
        });
    }

    _clearTimers() {
        if (this._crashCheckId) { GLib.source_remove(this._crashCheckId); this._crashCheckId = 0; }
        if (this._autoStartId) { GLib.source_remove(this._autoStartId); this._autoStartId = 0; }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._clearTimers();
        this._pin?.destroy();
        this._pin = null;
    }
}
