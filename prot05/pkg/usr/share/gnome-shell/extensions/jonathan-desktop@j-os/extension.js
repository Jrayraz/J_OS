// J_OS Desktop -- GNOME Shell 50 extension entry point (v2.1.0-beta1 — prot04).
//
// Owns:
//  - Background card surface (NOW PLAYING, NODE, CLIPBOARD, SCRATCH)
//  - Bottom-row desktop surface widgets (behind application windows):
//      * Bottom-left   : Desktop Selection switcher (|BASE| |2| |3| |4| <-> |1| |PULSE| |3| |4|)
//      * Bottom-center : J_OS Control Center (Memory Manager, Network Manager, System Debugger)
//      * Bottom-right  : Digital Clock & Calendar widget (+ Google Calendar Sync)
//  - Optional non-destructive desktop-specific application window scoping (prot04)
//  - BASE desktop:
//      * WS1 & WS2: existing BASE home cards + attached center webapps (unchanged)
//      * WS3 (optional `chrome-workspace-enabled`): dedicated full-area Google Chrome
//      * WS4 (optional `ubuntu-classic-workspace-enabled`): familiar Ubuntu/GNOME desktop
//  - PULSE desktop: live news webapps across Workspaces 1-4 (100% unchanged)
//  - Dynamic Ubuntu Dock icon filter hiding attached BASE WS1/2 & PULSE webapps
//  - Optional Ubuntu Dock Google Chrome click -> BASE WS3 focus (`chrome-dock-focus-enabled`)
//  - Pinned terminal & scratch helper windows
//  - Bottom machine vitals rail + bottom-right Gear settings menu
//  - Live customizable theme colors & desktop snapshot support
//  - Lock-screen PIN-protected widget cards

import Gio from 'gi://Gio';
import GioUnix from 'gi://GioUnix';
import GLib from 'gi://GLib';

const DesktopAppInfo = GioUnix?.DesktopAppInfo ?? Gio.DesktopAppInfo;
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {computeLayout, getDockSettings} from './lib/layout.js';
import {ensureOptimalDisplay} from './lib/displayConfig.js';
import {PinnedWindow} from './lib/pinnedWindow.js';
import {DockFilter} from './lib/dockFilter.js';
import {readTheme} from './lib/theme.js';
import {
    readWorkspacePolicy,
    resolveWorkspaceMode,
    shouldInstantiateHomeCards,
    computeChromeBounds,
} from './lib/workspacePolicy.js';
import {ChromeWorkspaceManager, isActualGoogleChromeWindow} from './lib/chromeWorkspace.js';
import {ChromeDockFocusController} from './lib/chromeDockFocus.js';
import {ClassicWorkspaceController} from './lib/classicWorkspace.js';
import {DesktopAppGroupsController} from './lib/desktopAppGroups.js';
import {ResourceLifecycleManager} from './lib/resourceLifecycle.js';
import {OverviewDesktopIsolation} from './lib/overviewIsolation.js';
import {DesktopWindowScopeManager} from './lib/desktopWindowScope.js';
import {RadarGuardController} from './lib/radarGuard.js';

import {ScratchWidget} from './widgets/scratch.js';
import {ClipboardWidget, ClipboardHistoryService} from './widgets/clipboard.js';
import {MediaWidget} from './widgets/media.js';
import {NodeWidget} from './widgets/node.js';
import {VitalsBar} from './widgets/vitals.js';
import {GearMenuButton} from './widgets/gearMenu.js';
import {LockWidgetsOverlay} from './widgets/lockOverlay.js';
import {DesktopSwitcherWidget, showDesktopSwitchError} from './widgets/desktopSwitcher.js';
import {ClockCalendarWidget} from './widgets/clockCalendar.js';
import {ControlCenterWidget} from './widgets/controlCenter.js';

const TERMINAL_APP_ID = 'org.jos.Terminal';
const SCRATCH_APP_ID = 'org.jos.Scratch';
const RADAR_SLOT_APP_ID = 'org.jos.RadarSlot';
const SECVAULT_SLOT_APP_ID = 'org.jos.SecVaultSlot';

const WIDGETS = {
    media: {key: 'media-enabled', slot: 'topLeft'},
    node: {key: 'node-enabled', slot: 'bottomLeft'},
    clipboard: {key: 'clipboard-enabled', slot: 'topRight'},
    scratch: {key: 'scratch-enabled', slot: 'bottomRight'},
};

const PULSE_SLOTS = [
    {wsNum: 1, workspaceIndex: 0, stem: 'jos-pulse-ws1', titleToken: 'j_os pulse ws1'},
    {wsNum: 2, workspaceIndex: 1, stem: 'jos-pulse-ws2', titleToken: 'j_os pulse ws2'},
    {wsNum: 3, workspaceIndex: 2, stem: 'jos-pulse-ws3', titleToken: 'j_os pulse ws3'},
    {wsNum: 4, workspaceIndex: 3, stem: 'jos-pulse-ws4', titleToken: 'j_os pulse ws4'},
];

const PROT03_KEYS = new Set([
    'chrome-workspace-enabled',
    'ubuntu-classic-workspace-enabled',
    'workspace-ui-visibility-enabled',
    'chrome-dock-focus-enabled',
    'chrome-workspace-index',
    'ubuntu-classic-workspace-index',
    'chrome-desktop-id',
    'chrome-binary',
    'ws3-browser-startup-url',
    'ws3-browser-open-copilot',
    'chrome-auto-recover-crash',
]);

const PROT04_KEYS = new Set([
    'clock-calendar-enabled',
    'clock-use-24h',
    'clock-show-seconds',
    'control-center-enabled',
    'desktop-scoped-windows-enabled',
    'desktop-scope-exempt-apps',
    'desktop-app-groups-enabled',
]);

function windowIds(win) {
    return [win.get_wm_class?.(), win.get_wm_class_instance?.(), win.get_gtk_application_id?.()]
        .filter(Boolean).map(v => String(v).toLowerCase());
}

export default class JonathanDesktopExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._dockSettings = getDockSettings();
        this._policy = readWorkspacePolicy(this._settings);
        this._widgets = {};
        this._widgetGlows = {};
        this._clipboardService = null;
        this._savedClipboardHistory = [];
        this._pulsePins = [null, null, null, null];
        this._chromeWorkspace = null;
        this._chromeDockFocus = null;
        this._classicWorkspace = null;
        this._resourceLifecycle = null;
        this._overviewIsolation = null;
        this._lastKnownWindows = {
            'base-ws1': null,
            'base-ws2': null,
            'base-ws3-chrome': null,
        };
        this._lingeringPulseWindows = new Map(); // slotId -> {win, unsubId}
        this._trackedWinUnsub = new Map();
        this._desktopSwitcher = null;
        this._clockCalendar = null;
        this._clockGlow = null;
        this._controlCenter = null;
        this._controlCenterGlow = null;
        this._desktopWindowScope = null;
        this._activeDesktop = this._readActiveDesktop();
        this._layout = null;
        this._theme = null;
        this._closing = false;
        this._relayoutId = 0;
        this._lateRelayoutId = 0;
        this._wsLaunchId = 0;
        this._pulseReloadId = 0;
        this._pulseStopServerId = 0;
        this._displayEpoch = 0;
        this._displayReady = false;
        this._settingCache = new Map();
        try {
            for (const k of this._settings.settings_schema?.list_keys?.() ?? [])
                this._settingCache.set(k, this._settings.get_value(k).print(true));
        } catch (_) { /* ignore */ }

        this._settingsId = this._settings.connect('changed', (_s, key) => this._onSettingChanged(key));
        this._dockId = this._dockSettings?.connect('changed', () => this._queueRelayout()) ?? 0;
        this._workareasId = global.display.connect('workareas-changed', () => this._queueRelayout());
        this._closingId = global.display.connect('closing', () => {
            this._closing = true;
            this._clearTimers();
            this._resourceLifecycle?.unfreezeAll();
        });
        this._monitorsId = Main.layoutManager.connect('monitors-changed', () => this._queueRelayout());
        this._sessionId = Main.sessionMode.connect('updated', () => this._syncLocked());
        this._overviewShowId = Main.overview.connect('showing', () => this._syncSwitcherVisibility());
        this._overviewHideId = Main.overview.connect('hidden', () => this._syncSwitcherVisibility());
        this._wsChangedId = global.workspace_manager.connect('active-workspace-changed', () => {
            this._onActiveWorkspaceChanged();
        });

        this._build();

        // Dynamically determine & apply optimal safe display resolution/scale for this
        // device BEFORE launching webapps / Chrome, then relayout if resolution changed.
        if (this._settings.get_boolean('master-enabled')) {
            const epoch = ++this._displayEpoch;
            try {
                ensureOptimalDisplay(changed => {
                    if (this._closing || !this._settings || epoch !== this._displayEpoch ||
                        !this._surface || !this._settings.get_boolean('master-enabled'))
                        return;
                    this._displayReady = true;
                    if (changed) this._relayout();
                    this._scheduleActiveDesktopAutoLaunch(changed ? 900 : 1200);
                    if (this._activeDesktop === 'base')
                        this._chromeWorkspace?.scheduleAutoStart(changed ? 1400 : 1800);
                });
            } catch (e) {
                console.error(`[JonathanDesktop] ensureOptimalDisplay failed: ${e.message}`);
                this._displayReady = true;
                this._scheduleActiveDesktopAutoLaunch(1200);
                if (this._activeDesktop === 'base')
                    this._chromeWorkspace?.scheduleAutoStart(1800);
            }
        }

        // Dock & Chrome PWAs may finish settling slightly after shell startup.
        this._lateRelayoutId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 3, () => {
            this._lateRelayoutId = 0;
            this._relayout();
            this._dockFilter?.refresh();
            this._chromeDockFocus?.refresh();
            this._classicWorkspace?.sync();
            this._desktopAppGroups?.sync();
            return GLib.SOURCE_REMOVE;
        });
    }

    disable() {
        this._clearTimers();
        this._teardown();
        if (this._settingsId) this._settings.disconnect(this._settingsId);
        if (this._dockId) this._dockSettings.disconnect(this._dockId);
        if (this._workareasId) global.display.disconnect(this._workareasId);
        if (this._closingId) global.display.disconnect(this._closingId);
        if (this._monitorsId) Main.layoutManager.disconnect(this._monitorsId);
        if (this._sessionId) Main.sessionMode.disconnect(this._sessionId);
        if (this._overviewShowId) Main.overview.disconnect(this._overviewShowId);
        if (this._overviewHideId) Main.overview.disconnect(this._overviewHideId);
        if (this._wsChangedId) global.workspace_manager.disconnect(this._wsChangedId);
        this._settingsId = this._dockId = this._workareasId = this._closingId =
            this._monitorsId = this._sessionId = this._overviewShowId = this._overviewHideId = this._wsChangedId = 0;
        this._settings = null;
        this._dockSettings = null;
        this._policy = null;
        this._settingCache?.clear();
        this._settingCache = null;
    }

    _clearTimers() {
        for (const prop of ['_relayoutId', '_lateRelayoutId', '_wsLaunchId', '_pulseReloadId', '_pulseReloadResyncId', '_pulseStopServerId', '_baseWebappReloadId']) {
            if (this[prop]) { GLib.source_remove(this[prop]); this[prop] = 0; }
        }
    }

    _readActiveDesktop() {
        try {
            const raw = this._settings?.get_string('active-desktop') ?? 'base';
            if (raw === 'pulse') return 'pulse';
            if (raw === 'sec') return 'sec';
            return 'base';
        } catch (_) {
            return 'base';
        }
    }

    // ---- build / teardown ---------------------------------------------------

    _build() {
        if (!this._settings.get_boolean('master-enabled')) return;

        this._policy = readWorkspacePolicy(this._settings);
        this._activeDesktop = this._readActiveDesktop();
        this._theme = readTheme(this._settings);
        this._surface = new St.Widget({name: 'JonathanDesktopSurface', reactive: false});
        (Main.layoutManager._backgroundGroup ?? Main.layoutManager.uiGroup).add_child(this._surface);

        // Themed border frame behind the attached center webapp slot
        this._webappFrame = new St.Widget({style_class: 'jos-webapp-frame', reactive: false});
        this._surface.add_child(this._webappFrame);

        this._syncVitals();
        this._gear = new GearMenuButton({
            settings: this._settings,
            onOpenSettings: () => this.openPreferences(),
            onOpenManager: tab => this._spawnHelper('manager-helper.py', [tab]),
            onOpenWizard: () => this._spawnHelper('onboard-helper.py', ['--force']),
            onOpenPulseWizard: () => this._spawnHelper('pulse-bootstrap-helper.py', ['--force']),
            onOpenClock: (tab = 'clock') => this._spawnHelper('clock-calendar-helper.py', ['--tab', tab]),
            onOpenControlTool: (tool, tab) => this._openControlCenterTool(tool, tab),
        });

        this._layout = computeLayout({
            contentPercent: this._settings.get_int('content-height-percent'),
            dockSettings: this._dockSettings,
        });

        // Persistent clipboard history service stays active across BASE WS3 Chrome / WS4 / PULSE
        if (!this._clipboardService) {
            this._clipboardService = new ClipboardHistoryService({
                limit: this._settings.get_int('clipboard-limit'),
                initialHistory: this._savedClipboardHistory,
            });
        }

        this._syncWidgets();
        this._syncDesktopSwitcher();
        this._syncControlCenter();
        this._syncClockCalendar();
        this._syncActiveDesktopWebapps();
        this._syncChromeWorkspace();
        this._syncClassicWorkspace();
        this._syncDesktopAppGroups();
        this._syncDesktopWindowScope();
        this._syncResourceLifecycle();
        this._syncOverviewIsolation();
        this._syncDockFilter();
        this._syncChromeDockFocus();
        if (!this._radarGuard)
            this._radarGuard = new RadarGuardController();

        this._terminal = new PinnedWindow({
            name: 'terminal',
            match: win => windowIds(win).includes(TERMINAL_APP_ID.toLowerCase()) || win.get_title?.() === 'J_OS TERM',
            launch: () => this._spawnHelper('terminal-helper.py'),
            getRect: () => this._rect('bottomLeft'),
            lock: true,
            autoShow: false,
            onStateChanged: pin => this._widgets.node?.setMode(pin.isVisible, false),
        });
        this._scratch = new PinnedWindow({
            name: 'scratch',
            match: win => windowIds(win).includes(SCRATCH_APP_ID.toLowerCase()) || win.get_title?.() === 'J_OS SCRATCH',
            launch: () => this._spawnHelper('scratch-helper.py'),
            getRect: () => this._rect('bottomRight'),
            lock: true,
            autoShow: false,
        });

        this._relayout();
        this._applyTheme();
        this._syncLocked();
    }

    _teardown() {
        this._displayEpoch++;
        if (this._relayoutId) { GLib.source_remove(this._relayoutId); this._relayoutId = 0; }
        if (this._lateRelayoutId) { GLib.source_remove(this._lateRelayoutId); this._lateRelayoutId = 0; }
        if (this._wsLaunchId) { GLib.source_remove(this._wsLaunchId); this._wsLaunchId = 0; }
        if (this._pulseReloadId) { GLib.source_remove(this._pulseReloadId); this._pulseReloadId = 0; }
        if (this._pulseReloadResyncId) { GLib.source_remove(this._pulseReloadResyncId); this._pulseReloadResyncId = 0; }
        if (this._pulseStopServerId) { GLib.source_remove(this._pulseStopServerId); this._pulseStopServerId = 0; }
        if (this._baseWebappReloadId) { GLib.source_remove(this._baseWebappReloadId); this._baseWebappReloadId = 0; }
        this._lockOverlay?.destroy();
        this._lockOverlay = null;

        this._chromeDockFocus?.destroy();
        this._chromeDockFocus = null;

        this._chromeWorkspace?.destroy();
        this._chromeWorkspace = null;

        this._classicWorkspace?.destroy(false);
        this._classicWorkspace = null;

        this._desktopAppGroups?.destroy(false);
        this._desktopAppGroups = null;

        // Tear down BASE/PULSE/SEC managed apps BEFORE clearing tracked windows & destroying
        // _resourceLifecycle so no fresh unmanaged signals leak after _clearTrackedWindows().
        this._teardownBaseWebapps(true, false);
        this._teardownPulseWebapps(true, false);
        this._teardownSecApps(true);
        this._clearLingeringPulseWindows();

        this._radarGuard?.destroy();
        this._radarGuard = null;

        this._overviewIsolation?.destroy();
        this._overviewIsolation = null;

        this._desktopWindowScope?.destroy();
        this._desktopWindowScope = null;

        this._resourceLifecycle?.destroy();
        this._resourceLifecycle = null;
        this._clearTrackedWindows();

        this._dockFilter?.destroy();
        this._dockFilter = null;

        if (this._clipboardService) {
            this._savedClipboardHistory = this._clipboardService.getHistory();
            this._clipboardService.destroy();
            this._clipboardService = null;
        }
        for (const name of Object.keys(this._widgets)) this._destroyWidget(name);
        for (const glow of Object.values(this._widgetGlows)) {
            try { glow?.destroy(); } catch (_) {}
        }
        this._widgetGlows = {};
        this._desktopSwitcher?.destroy();
        this._desktopSwitcher = null;

        this._destroyControlCenter();
        this._destroyClockCalendar();

        this._vitals?.destroy();
        this._vitals = null;
        this._gear?.destroy();
        this._gear = null;

        for (const pin of [this._terminal, this._scratch]) {
            pin?.close();
            pin?.destroy();
        }
        this._terminal = this._scratch = null;

        this._webappFrame = null;
        try { this._surface?.destroy(); } catch (_) {}
        this._surface = null;
        this._layout = null;
    }

    _syncVitals() {
        const want = this._settings.get_boolean('vitals-enabled');
        if (want && !this._vitals) {
            this._vitals = new VitalsBar();
            if (this._theme) this._vitals.applyTheme(this._theme);
        } else if (!want && this._vitals) {
            this._vitals.destroy();
            this._vitals = null;
        }
    }

    _syncDesktopSwitcher() {
        const want = this._settings.get_boolean('desktop-switcher-enabled');
        if (want && !this._desktopSwitcher && this._surface) {
            this._desktopSwitcher = new DesktopSwitcherWidget({
                activeDesktop: this._activeDesktop,
                onSelectDesktop: target => this._requestDesktopSwitch(target),
                surface: this._surface,
            });
            if (this._theme) this._desktopSwitcher.applyTheme(this._theme);
        } else if (!want && this._desktopSwitcher) {
            this._desktopSwitcher.destroy();
            this._desktopSwitcher = null;
        } else if (this._desktopSwitcher) {
            this._desktopSwitcher.setActiveDesktop(this._activeDesktop);
        }
    }

    _destroyClockCalendar() {
        try { this._clockCalendar?.destroy(); } catch (_) {}
        this._clockCalendar = null;
        try { this._clockGlow?.destroy(); } catch (_) {}
        this._clockGlow = null;
    }

    _syncClockCalendar() {
        if (!this._surface) return;
        const wsIdx = global.workspace_manager.get_active_workspace_index();
        const showCards = shouldInstantiateHomeCards(this._activeDesktop, wsIdx, this._policy);
        const want = showCards && Boolean(this._settings?.get_boolean('clock-calendar-enabled'));
        if (want && !this._clockCalendar) {
            try {
                const glow = new St.Widget({style_class: 'jos-widget-glow', reactive: false});
                const w = new ClockCalendarWidget({
                    settings: this._settings,
                    onOpenTab: tab => this._spawnHelper('clock-calendar-helper.py', ['--tab', tab || 'clock']),
                });
                this._surface.add_child(glow);
                this._surface.add_child(w.actor);
                if (this._theme) {
                    glow.set_style(
                        `border: 2px solid ${this._theme.widgetGlowBorder}; box-shadow: 0 0 22px ${this._theme.widgetGlow};`);
                    w.applyTheme(this._theme);
                }
                this._clockGlow = glow;
                this._clockCalendar = w;
            } catch (e) {
                console.error(`[JonathanDesktop] could not create clockCalendar: ${e.message}`);
            }
        } else if (!want && this._clockCalendar) {
            this._destroyClockCalendar();
        } else if (this._clockCalendar) {
            this._clockCalendar.refresh();
        }
    }

    _destroyControlCenter() {
        try { this._controlCenter?.destroy(); } catch (_) {}
        this._controlCenter = null;
        try { this._controlCenterGlow?.destroy(); } catch (_) {}
        this._controlCenterGlow = null;
    }

    _syncControlCenter() {
        if (!this._surface) return;
        const wsIdx = global.workspace_manager.get_active_workspace_index();
        const showCards = shouldInstantiateHomeCards(this._activeDesktop, wsIdx, this._policy);
        const want = showCards && Boolean(this._settings?.get_boolean('control-center-enabled'));
        if (want && !this._controlCenter) {
            try {
                const glow = new St.Widget({style_class: 'jos-widget-glow', reactive: false});
                const w = new ControlCenterWidget({
                    onOpenTool: (tool, tab) => this._openControlCenterTool(tool, tab),
                });
                this._surface.add_child(glow);
                this._surface.add_child(w.actor);
                if (this._theme) {
                    glow.set_style(
                        `border: 2px solid ${this._theme.widgetGlowBorder}; box-shadow: 0 0 22px ${this._theme.widgetGlow};`);
                    w.applyTheme(this._theme);
                }
                this._controlCenterGlow = glow;
                this._controlCenter = w;
            } catch (e) {
                console.error(`[JonathanDesktop] could not create controlCenter: ${e.message}`);
            }
        } else if (!want && this._controlCenter) {
            this._destroyControlCenter();
        }
    }

    _openControlCenterTool(tool, tab = null) {
        const scriptMap = {
            memory: 'memory-manager-helper.py',
            network: 'network-manager-helper.py',
            debugger: 'system-debugger-helper.py',
            systemd: 'systemd-manager-helper.py',
            cron: 'cron-manager-helper.py',
            update: 'system-update-helper.py',
            cpu: 'cpu-tuner-helper.py',
            vault: 'security-vault-helper.py',
            hardware: 'hardware-inspector-helper.py',
        };
        const script = scriptMap[tool];
        if (!script) return;
        const args = tab ? ['--tab', tab] : [];
        try {
            this._spawnHelper(script, args);
        } catch (e) {
            console.error(`[JonathanDesktop] failed to open ${tool}: ${e.message}`);
        }
    }

    _syncDesktopWindowScope() {
        const want = Boolean(this._settings?.get_boolean('desktop-scoped-windows-enabled'));
        if (want && !this._desktopWindowScope) {
            this._desktopWindowScope = new DesktopWindowScopeManager({
                getActiveDesktop: () => this._activeDesktop,
                getExemptTokens: () => String(this._settings?.get_string('desktop-scope-exempt-apps') ?? '')
                    .split(',')
                    .map(s => s.trim())
                    .filter(Boolean),
                isAlreadyManaged: win =>
                    this._isPulseWindow(win) ||
                    this._isBaseManagedWindow(win) ||
                    this._isSecManagedWindow(win) ||
                    win === this._terminal?.window ||
                    win === this._scratch?.window ||
                    windowIds(win).some(v =>
                        v === TERMINAL_APP_ID.toLowerCase() ||
                        v === SCRATCH_APP_ID.toLowerCase()),
            });
        } else if (!want && this._desktopWindowScope) {
            this._desktopWindowScope.destroy();
            this._desktopWindowScope = null;
        }
    }

    _commitDesktopSwitch(desired) {
        if (this._settings.get_string('active-desktop') !== desired) {
            this._settings.set_string('active-desktop', desired);
        } else if (this._activeDesktop !== desired) {
            this._applyDesktopSwitch(desired);
        }
    }

    _requestDesktopSwitch(target) {
        try {
            const desired = target === 'pulse' ? 'pulse' : (target === 'sec' ? 'sec' : 'base');
            if (desired === 'pulse' && !this._settings.get_boolean('pulse-configured')) {
                this._spawnHelper('pulse-bootstrap-helper.py', ['--force']);
                return;
            }
            if (this._activeDesktop === 'sec' && desired !== 'sec' && this._radarGuard?.isRadarScanning()) {
                this._radarGuard.confirmDesktopSwitchAway(() => this._commitDesktopSwitch(desired));
                return;
            }
            this._commitDesktopSwitch(desired);
        } catch (err) {
            console.error(`[JonathanDesktop] desktop switch error: ${err.message}`);
            showDesktopSwitchError('J_OS Desktop Switch Error', err);
        }
    }

    _applyDesktopSwitch(desired) {
        try {
            const next = desired === 'pulse' ? 'pulse' : (desired === 'sec' ? 'sec' : 'base');
            this._activeDesktop = next;
            this._desktopSwitcher?.setActiveDesktop(next);
            if (next !== 'base') {
                this._rememberWindow('base-ws1', this._centerWs1?.window);
                this._rememberWindow('base-ws2', this._centerWs2?.window);
                this._rememberWindow('base-ws3-chrome', this._chromeWorkspace?.window);
                this._chromeWorkspace?.suspend();
            }
            if (next === 'pulse') {
                if (this._pulseReloadId) { GLib.source_remove(this._pulseReloadId); this._pulseReloadId = 0; }
                if (this._pulseStopServerId) { GLib.source_remove(this._pulseStopServerId); this._pulseStopServerId = 0; }
                this._clearLingeringPulseWindows();
            } else if (next === 'base') {
                // Unfreeze remembered BASE scopes synchronously BEFORE PinnedWindow adopts/places them,
                // then _resourceLifecycle.sync(false) re-schedules inactive workspaces after grace delay.
                for (const id of ['base-ws1', 'base-ws2', 'base-ws3-chrome'])
                    this._resourceLifecycle?.wakeSlot(id, this._resolveSlotWindow(id));
            }
            this._syncWidgets();
            this._syncControlCenter();
            this._syncClockCalendar();
            this._syncActiveDesktopWebapps();
            if (next === 'base') {
                if (this._chromeWorkspace)
                    this._chromeWorkspace.resume();
                else
                    this._syncChromeWorkspace();
            }
            this._desktopWindowScope?.onDesktopSwitched(next);
            this._syncDockFilter();
            this._syncClassicWorkspace();
            this._desktopAppGroups?.sync();
            this._relayout();
            this._dockFilter?.refresh();
            this._chromeDockFocus?.refresh();
            this._resourceLifecycle?.sync(next !== 'base');
        } catch (err) {
            console.error(`[JonathanDesktop] desktop redraw error: ${err.message}`);
            showDesktopSwitchError('J_OS Desktop Redraw Error', err);
        }
    }

    _createWidget(name) {
        switch (name) {
        case 'media': return new MediaWidget();
        case 'node': return new NodeWidget({
            onModeRequest: term => (term ? this._terminal?.show() : this._terminal?.hide()),
            getPriority: () => this._settings.get_int('node-max-priority'),
            setPriority: prio => this._settings.set_int('node-max-priority', prio),
        });
        case 'clipboard': return new ClipboardWidget({
            limit: this._settings.get_int('clipboard-limit'),
            initialHistory: this._savedClipboardHistory,
            service: this._clipboardService,
        });
        case 'scratch': return new ScratchWidget({onOpen: () => this._scratch?.show()});
        }
        return null;
    }

    _destroyWidget(name) {
        if (name === 'clipboard' && this._widgets.clipboard)
            this._savedClipboardHistory = this._widgets.clipboard.getHistory();
        try { this._widgets[name]?.destroy(); } catch (e) { console.error(`[JonathanDesktop] ${name}: ${e.message}`); }
        delete this._widgets[name];
        try { this._widgetGlows[name]?.destroy(); } catch (_) {}
        delete this._widgetGlows[name];
    }

    _syncWidgets() {
        if (!this._surface) return;
        const wsIdx = global.workspace_manager.get_active_workspace_index();
        const showCards = shouldInstantiateHomeCards(this._activeDesktop, wsIdx, this._policy);

        if (!showCards) {
            // Do not keep the 4 home cards instantiated underneath BASE WS3 Chrome or WS4 classic desktop.
            for (const name of Object.keys(this._widgets))
                this._destroyWidget(name);
            if (this._terminal?.isVisible) this._terminal.hide();
            if (this._scratch?.isVisible) this._scratch.hide();
            return;
        }

        for (const [name, {key}] of Object.entries(WIDGETS)) {
            const want = this._settings.get_boolean(key);
            if (want && !this._widgets[name]) {
                try {
                    const glow = new St.Widget({style_class: 'jos-widget-glow', reactive: false});
                    const w = this._createWidget(name);
                    this._surface.add_child(glow);
                    this._surface.add_child(w.actor);
                    if (this._theme) {
                        glow.set_style(
                            `border: 2px solid ${this._theme.widgetGlowBorder}; box-shadow: 0 0 22px ${this._theme.widgetGlow};`);
                        w.applyTheme?.(this._theme);
                    }
                    this._widgetGlows[name] = glow;
                    this._widgets[name] = w;
                } catch (e) {
                    console.error(`[JonathanDesktop] could not create ${name}: ${e.message}`);
                }
            } else if (!want && this._widgets[name]) {
                this._destroyWidget(name);
                if (name === 'node') this._terminal?.close();
                if (name === 'scratch') this._scratch?.close();
            }
        }
    }

    // ---- prot03: BASE WS3 dedicated Google Chrome & Dock focus --------------

    _syncChromeWorkspace() {
        const want = Boolean(this._policy?.chromeWorkspaceEnabled);
        if (!want) {
            this._chromeWorkspace?.destroy();
            this._chromeWorkspace = null;
            this._forgetWindow('base-ws3-chrome');
            return;
        }
        if (this._chromeWorkspace) {
            this._chromeWorkspace.destroy();
            this._chromeWorkspace = null;
        }
        this._chromeWorkspace = new ChromeWorkspaceManager({
            policy: this._policy,
            getRect: () => computeChromeBounds(this._layout),
            isBaseActive: () => this._activeDesktop === 'base',
            getTheme: () => this._theme,
            onOpenSettings: () => this.openPreferences(),
            onBeforeWake: win => {
                this._rememberWindow('base-ws3-chrome', win);
                this._resourceLifecycle?.wakeSlot('base-ws3-chrome', win);
            },
        });
        // Drop the dedicated WS3 system browser from GNOME Dash favorites so it behaves
        // as an embedded system workspace rather than a Dash/Dock app icon.
        try {
            const shellSettings = new Gio.Settings({schema_id: 'org.gnome.shell'});
            const favs = shellSettings.get_strv('favorite-apps');
            const targetId = String(this._policy?.chromeDesktopId ?? 'microsoft-edge.desktop').toLowerCase();
            const filtered = favs.filter(id => String(id).toLowerCase() !== targetId);
            if (filtered.length !== favs.length)
                shellSettings.set_strv('favorite-apps', filtered);
        } catch (_) { /* ignore */ }
        if (this._activeDesktop !== 'base') {
            this._chromeWorkspace.suspend();
        } else if (this._displayReady) {
            this._chromeWorkspace.scheduleAutoStart(1200);
        }
    }

    _syncClassicWorkspace() {
        const want = Boolean(this._policy?.ubuntuClassicWorkspaceEnabled || this._activeDesktop === 'sec');
        if (!want) {
            if (this._classicWorkspace) {
                this._classicWorkspace.destroy(true);
                this._classicWorkspace = null;
            }
            return;
        }
        if (!this._classicWorkspace) {
            this._classicWorkspace = new ClassicWorkspaceController({
                getWorkspaceIndex: () => this._policy?.ubuntuClassicWorkspaceIndex ?? 3,
                isBaseActive: () => this._activeDesktop === 'base',
                shouldShowClassic: wsIdx =>
                    (this._activeDesktop === 'base' &&
                        Boolean(this._policy?.ubuntuClassicWorkspaceEnabled) &&
                        wsIdx === (this._policy?.ubuntuClassicWorkspaceIndex ?? 3)) ||
                    (this._activeDesktop === 'sec' && (wsIdx === 2 || wsIdx === 3)),
            });
        } else {
            this._classicWorkspace.sync();
        }
    }

    _syncDesktopAppGroups() {
        const want = Boolean(
            this._policy?.ubuntuClassicWorkspaceEnabled &&
            this._settings?.get_boolean('desktop-app-groups-enabled')
        );
        if (!want) {
            if (this._desktopAppGroups) {
                this._desktopAppGroups.destroy(true);
                this._desktopAppGroups = null;
            }
            return;
        }
        if (!this._desktopAppGroups) {
            this._desktopAppGroups = new DesktopAppGroupsController({
                getWorkspaceIndex: () => this._policy?.ubuntuClassicWorkspaceIndex ?? 3,
                isBaseActive: () => this._activeDesktop === 'base',
                getWorkArea: () => this._layout?.work ?? null,
                getTheme: () => this._theme,
                onDisableFeature: () => {
                    try { this._settings?.set_boolean('desktop-app-groups-enabled', false); } catch (_) {}
                },
            });
        } else {
            this._desktopAppGroups.sync();
        }
    }

    _rememberWindow(slotId, win) {
        if (!win) return;
        const prev = this._lastKnownWindows[slotId];
        if (prev === win) return;
        if (prev && this._trackedWinUnsub.has(prev)) {
            try { prev.disconnect(this._trackedWinUnsub.get(prev)); } catch (_) {}
            this._trackedWinUnsub.delete(prev);
        }
        this._lastKnownWindows[slotId] = win;
        try {
            const id = win.connect('unmanaged', () => {
                this._trackedWinUnsub.delete(win);
                if (this._lastKnownWindows[slotId] === win)
                    this._lastKnownWindows[slotId] = null;
            });
            this._trackedWinUnsub.set(win, id);
        } catch (_) { /* ignore */ }
    }

    _forgetWindow(slotId) {
        const prev = this._lastKnownWindows[slotId];
        if (prev && this._trackedWinUnsub.has(prev)) {
            try { prev.disconnect(this._trackedWinUnsub.get(prev)); } catch (_) {}
            this._trackedWinUnsub.delete(prev);
        }
        this._lastKnownWindows[slotId] = null;
    }

    _trackLingeringPulseWindow(slotId, win) {
        if (!win) return;
        this._untrackLingeringPulseWindow(slotId);
        let unsubId = 0;
        try {
            unsubId = win.connect('unmanaged', () => {
                this._lingeringPulseWindows.delete(slotId);
            });
        } catch (_) { /* ignore */ }
        this._lingeringPulseWindows.set(slotId, {win, unsubId});
    }

    _untrackLingeringPulseWindow(slotId) {
        const entry = this._lingeringPulseWindows.get(slotId);
        if (!entry) return;
        this._lingeringPulseWindows.delete(slotId);
        if (entry.unsubId) {
            try { entry.win.disconnect(entry.unsubId); } catch (_) {}
        }
    }

    _clearLingeringPulseWindows() {
        for (const slotId of [...this._lingeringPulseWindows.keys()])
            this._untrackLingeringPulseWindow(slotId);
    }

    _clearTrackedWindows() {
        for (const [win, id] of this._trackedWinUnsub) {
            try { win.disconnect(id); } catch (_) {}
        }
        this._trackedWinUnsub.clear();
        this._lastKnownWindows = {
            'base-ws1': null,
            'base-ws2': null,
            'base-ws3-chrome': null,
        };
    }

    _resolveSlotWindow(slotId) {
        if (slotId === 'base-ws1') {
            if (this._centerWs1?.window) this._rememberWindow('base-ws1', this._centerWs1.window);
            return this._centerWs1?.window ?? this._lastKnownWindows['base-ws1'];
        }
        if (slotId === 'base-ws2') {
            if (this._centerWs2?.window) this._rememberWindow('base-ws2', this._centerWs2.window);
            return this._centerWs2?.window ?? this._lastKnownWindows['base-ws2'];
        }
        if (slotId === 'base-ws3-chrome') {
            if (this._chromeWorkspace?.window) this._rememberWindow('base-ws3-chrome', this._chromeWorkspace.window);
            return this._chromeWorkspace?.window ?? this._lastKnownWindows['base-ws3-chrome'];
        }
        return null;
    }

    _wakeActiveSlotForCurrentWorkspace() {
        if (!this._resourceLifecycle) return;
        const idx = global.workspace_manager.get_active_workspace_index();
        if (this._activeDesktop === 'base') {
            if (idx === 0)
                this._resourceLifecycle.wakeSlot('base-ws1', this._resolveSlotWindow('base-ws1'));
            else if (idx === 1)
                this._resourceLifecycle.wakeSlot('base-ws2', this._resolveSlotWindow('base-ws2'));
            else if (this._policy?.chromeWorkspaceEnabled && idx === this._policy.chromeWorkspaceIndex)
                this._resourceLifecycle.wakeSlot('base-ws3-chrome', this._resolveSlotWindow('base-ws3-chrome'));
        } else {
            const pin = this._pulsePins[idx];
            if (pin?.window)
                this._resourceLifecycle.wakeSlot(`pulse-ws${idx + 1}`, pin.window);
        }
    }

    _syncResourceLifecycle() {
        if (!this._resourceLifecycle) {
            this._resourceLifecycle = new ResourceLifecycleManager({
                isFreezeEnabled: () => Boolean(this._settings?.get_boolean('webapp-freeze-reclaim-enabled')),
                getGraceSeconds: () => this._settings?.get_int('webapp-freeze-grace-seconds') ?? 8,
                getSlots: () => {
                    const idx = global.workspace_manager.get_active_workspace_index();
                    const isBase = this._activeDesktop === 'base';
                    const chromeIdx = this._policy?.chromeWorkspaceIndex ?? 2;
                    const slots = [
                        {
                            id: 'base-ws1',
                            active: isBase && idx === 0,
                            win: this._resolveSlotWindow('base-ws1'),
                        },
                        {
                            id: 'base-ws2',
                            active: isBase && idx === 1,
                            win: this._resolveSlotWindow('base-ws2'),
                        },
                    ];
                    if (this._policy?.chromeWorkspaceEnabled || this._lastKnownWindows['base-ws3-chrome']) {
                        slots.push({
                            id: 'base-ws3-chrome',
                            active: isBase && idx === chromeIdx,
                            win: this._resolveSlotWindow('base-ws3-chrome'),
                        });
                    }
                    for (let i = 0; i < this._pulsePins.length; i++) {
                        const pin = this._pulsePins[i];
                        if (pin?.window) {
                            slots.push({
                                id: `pulse-ws${i + 1}`,
                                active: this._activeDesktop === 'pulse' && idx === i,
                                win: pin.window,
                            });
                        }
                    }
                    // Include media-protected PULSE windows left open after leaving PULSE so the 15s sweep
                    // can reclaim/close them automatically once audio/video stops.
                    if (this._activeDesktop !== 'pulse' && this._lingeringPulseWindows.size > 0) {
                        const closeSilent = Boolean(this._settings?.get_boolean('pulse-close-on-desktop-switch-enabled'));
                        for (const [slotId, entry] of this._lingeringPulseWindows) {
                            if (entry?.win) {
                                slots.push({
                                    id: slotId,
                                    active: false,
                                    win: entry.win,
                                    onSilentClose: closeSilent ? () => {
                                        if (this._activeDesktop === 'pulse' || this._closing) return;
                                        this._untrackLingeringPulseWindow(slotId);
                                        try { entry.win.delete(global.get_current_time()); } catch (_) {}
                                        this._schedulePulseServerStop();
                                    } : null,
                                });
                            }
                        }
                    }
                    return slots;
                },
            });
        }
        this._resourceLifecycle.sync(false);
    }

    _isPulseWindow(win) {
        if (!win) return false;
        for (const pin of this._pulsePins) {
            if (pin?.window === win) return true;
        }
        for (const entry of this._lingeringPulseWindows.values()) {
            if (entry?.win === win) return true;
        }
        const ids = windowIds(win);
        if (ids.some(v => v.startsWith('jos-pulse-') || v.startsWith('chrome-127.0.0.1_17420')))
            return true;
        const title = String(win.get_title?.() ?? '').toLowerCase();
        // Never misclassify a normal tabbed browser viewing a page about "J_OS Pulse"
        if (title.endsWith(' - google chrome') || title.endsWith(' - google chrome beta') ||
            title.endsWith(' - microsoft edge') || title.endsWith(' — mozilla firefox') ||
            title.endsWith(' - mozilla firefox') || title.endsWith(' - chromium') ||
            title.endsWith(' - brave'))
            return false;
        return title.includes('j_os pulse');
    }

    _isBaseManagedWindow(win) {
        if (!win) return false;
        if (win === this._centerWs1?.window || win === this._centerWs2?.window ||
            win === this._chromeWorkspace?.window ||
            win === this._lastKnownWindows['base-ws1'] ||
            win === this._lastKnownWindows['base-ws2'] ||
            win === this._lastKnownWindows['base-ws3-chrome']) {
            return true;
        }
        if (this._chromeWorkspace?.ownsWindow?.(win))
            return true;
        const ids = windowIds(win);
        if (ids.some(v => v.startsWith('jos-webapp-')))
            return true;
        return false;
    }

    _isSecManagedWindow(win) {
        if (!win) return false;
        if (win === this._secWs1?.window || win === this._secWs2?.window)
            return true;
        const ids = windowIds(win);
        if (ids.includes(RADAR_SLOT_APP_ID.toLowerCase()) || ids.includes(SECVAULT_SLOT_APP_ID.toLowerCase()))
            return true;
        const title = String(win.get_title?.() ?? '').toLowerCase();
        return title.includes('jonathan-dar') || title === 'j_os-sec vault';
    }

    _syncOverviewIsolation() {
        const want = Boolean(this._settings?.get_boolean('overview-desktop-isolation-enabled'));
        if (want && !this._overviewIsolation) {
            this._overviewIsolation = new OverviewDesktopIsolation({
                shouldHideInOverview: win => {
                    if (this._desktopWindowScope?.shouldHideInOverview(win, this._activeDesktop))
                        return true;
                    if (this._activeDesktop === 'base')
                        return this._isPulseWindow(win) || this._isSecManagedWindow(win);
                    if (this._activeDesktop === 'pulse')
                        return this._isBaseManagedWindow(win) || this._isSecManagedWindow(win);
                    if (this._activeDesktop === 'sec')
                        return this._isBaseManagedWindow(win) || this._isPulseWindow(win);
                    return false;
                },
                shouldHideFromGridAndSwitcher: win => {
                    // Treat BASE WS3 Edge as a locked system workspace surface rather than
                    // a closable/draggable Overview card or Alt+Tab floating app.
                    if (this._activeDesktop === 'base' && this._policy?.chromeWorkspaceEnabled)
                        return Boolean(this._chromeWorkspace?.ownsWindow?.(win));
                    return false;
                },
            });
        } else if (!want && this._overviewIsolation) {
            this._overviewIsolation.destroy();
            this._overviewIsolation = null;
        }
    }

    _syncChromeDockFocus() {
        const want = Boolean(this._policy?.chromeDockFocusEnabled);
        if (want && !this._chromeDockFocus) {
            this._chromeDockFocus = new ChromeDockFocusController({
                getChromeDesktopId: () => this._policy?.chromeDesktopId ?? 'microsoft-edge.desktop',
                onActivateChrome: () => this._activateBaseChromeFromDock(),
            });
        } else if (!want && this._chromeDockFocus) {
            this._chromeDockFocus.destroy();
            this._chromeDockFocus = null;
        } else {
            this._chromeDockFocus?.refresh();
        }
    }

    _activateBaseChromeFromDock() {
        try {
            // Switch J_OS desktop layout to BASE first if currently on Pulse
            if (this._activeDesktop !== 'base') {
                if (this._settings.get_string('active-desktop') !== 'base')
                    this._settings.set_string('active-desktop', 'base');
                else
                    this._applyDesktopSwitch('base');
            }

            if (this._chromeWorkspace) {
                this._resourceLifecycle?.wakeSlot('base-ws3-chrome', this._resolveSlotWindow('base-ws3-chrome'));
                this._chromeWorkspace.activateAndFocus();
                return;
            }

            // Independent fallback if `chrome-dock-focus-enabled` is enabled without `chrome-workspace-enabled`:
            // still switch to BASE / configured Chrome workspace and focus existing actual Chrome window.
            const wsIdx = this._policy?.chromeWorkspaceIndex ?? 2;
            const wm = global.workspace_manager;
            while (wm.get_n_workspaces() <= wsIdx)
                wm.append_new_workspace(false, global.get_current_time());
            const ws = wm.get_workspace_by_index(wsIdx);
            if (ws && wm.get_active_workspace_index() !== wsIdx)
                ws.activate(global.get_current_time());

            const targetId = this._policy?.chromeDesktopId ?? 'microsoft-edge.desktop';
            let existing = null;
            for (const actor of global.get_window_actors()) {
                const win = actor.meta_window;
                if (isActualGoogleChromeWindow(win, targetId)) {
                    existing = win;
                    break;
                }
            }
            if (existing) {
                if (existing.is_on_all_workspaces?.())
                    existing.unstick?.();
                if (existing.get_workspace?.()?.index() !== wsIdx)
                    existing.change_workspace_by_index(wsIdx, false);
                existing.unminimize();
                Main.activateWindow(existing, global.get_current_time(), wsIdx);
            } else {
                const app = Shell.AppSystem.get_default().lookup_app(targetId);
                if (app) app.open_new_window(wsIdx);
            }
        } catch (err) {
            console.error(`[JonathanDesktop] Chrome dock focus failed: ${err.message}`);
        }
    }

    // ---- BASE workspace webapps (WS1 & WS2 — unchanged) ---------------------

    _createWorkspaceWebapp(name, rawId, rawUrl, rawMatch, workspaceIndex) {
        const id = String(rawId ?? '').trim();
        const url = String(rawUrl ?? '').trim();
        const matchStr = String(rawMatch ?? '').trim();
        if (!id && !url) return null;

        const desktopId = id ? (id.endsWith('.desktop') ? id : `${id}.desktop`) : '';
        const bare = desktopId ? desktopId.slice(0, -'.desktop'.length).toLowerCase() : '';
        const crxMatch = bare.match(/(?:chrome-|crx_)([a-z0-9]{20,})/);
        const crxId = crxMatch ? crxMatch[1] : null;
        const hostMatch = url.toLowerCase().match(/^(?:https?:\/\/)?([^\/:?#]+)/);
        const host = hostMatch ? hostMatch[1].replace(/^www\./, '') : null;
        const hostLabels = host ? host.split('.').filter(Boolean) : [];
        // Prefer registrable domain label (e.g. `music.youtube.com` -> `youtube`, `play.spotify.com` -> `spotify`)
        // over generic first-label subdomains (`music`, `play`, `news`, `web`, `app`, etc.).
        const GENERIC_SUBDOMAINS = new Set([
            'mail', 'docs', 'apps', 'chat', 'home', 'auth', 'music', 'play', 'news',
            'open', 'live', 'beta', 'web', 'app', 'studio', 'portal', 'login', 'account',
        ]);
        let hostStem = hostLabels.length >= 2 && GENERIC_SUBDOMAINS.has(hostLabels[0])
            ? hostLabels[hostLabels.length - 2]
            : (hostLabels[0] ?? null);
        if (hostStem && GENERIC_SUBDOMAINS.has(hostStem))
            hostStem = null;

        const tokens = new Set();
        const titleTokens = new Set();
        if (bare) tokens.add(bare);
        if (crxId) tokens.add(crxId);
        if (host) {
            tokens.add(`chrome-${host}`);
            tokens.add(`chrome-www.${host}`);
            titleTokens.add(host);
        }
        if (hostStem && hostStem.length >= 4)
            titleTokens.add(hostStem);

        for (const t of matchStr.split(',')) {
            const rawTok = t.trim().toLowerCase();
            if (rawTok.startsWith('title:')) {
                const tt = rawTok.slice(6).trim();
                if (tt.length >= 3) titleTokens.add(tt);
            } else if (rawTok.length >= 4) {
                tokens.add(rawTok);
            }
        }
        const tokenList = [...tokens];
        const titleList = [...titleTokens];
        const tracker = Shell.WindowTracker.get_default();

        const isWebappSurface = win => {
            const ids = windowIds(win);
            if (ids.some(v => v.startsWith('jos-pulse-') || v.includes('microsoft-edge') || v === 'msedge')) return false;
            if (!ids.some(v => v.startsWith('jos-webapp-') || v.startsWith('chrome-') || v.includes('chrome-beta') || v.includes('chromium')))
                return false;
            const title = String(win.get_title?.() ?? '').replace(/[\u200e\u200f\u200b]/g, '').toLowerCase();
            if (title.includes('j_os pulse')) return false;
            if (title.endsWith(' - google chrome') || title.endsWith(' - google chrome beta') ||
                title.endsWith(' - chromium') || title.endsWith(' - microsoft edge'))
                return false;
            return true;
        };

        const expectedSlotClass = `jos-webapp-ws${workspaceIndex + 1}`;
        const matchesOwnIdentity = win => {
            const ids = windowIds(win);
            if (ids.some(v => v.startsWith('jos-pulse-') || v.includes('microsoft-edge') || v === 'msedge')) return false;
            // Never adopt another J_OS webapp slot's dedicated window
            if (ids.some(v => v.startsWith('jos-webapp-ws') && v !== expectedSlotClass))
                return false;
            if (ids.includes(expectedSlotClass))
                return true;
            const exactOwnClass = bare && ids.includes(bare) && (
                !bare.startsWith('jos-webapp-ws') ||
                !titleList.length ||
                win.get_workspace?.()?.index() === workspaceIndex ||
                titleList.some(tt => String(win.get_title?.() ?? '').toLowerCase().includes(tt))
            );
            if (exactOwnClass) return true;
            const nonSlotTokens = tokenList.filter(tok => !tok.startsWith('jos-webapp-ws'));
            if (nonSlotTokens.some(tok => ids.some(v => v.includes(tok)))) return true;
            if (desktopId && !desktopId.startsWith('jos-webapp-ws') && tracker.get_window_app(win)?.get_id() === desktopId)
                return true;
            if (isWebappSurface(win) && titleList.length) {
                const title = String(win.get_title?.() ?? '').replace(/[\u200e\u200f\u200b]/g, '').toLowerCase();
                if (titleList.some(tt => title.includes(tt)))
                    return true;
            }
            return false;
        };

        return new PinnedWindow({
            name,
            workspaceIndex,
            match: matchesOwnIdentity,
            claim: matchesOwnIdentity,
            launch: () => {
                // When an explicit URL is configured for a J_OS slot desktop entry, launch via
                // j-os-webapp directly so updated URLs in GSettings take effect immediately.
                if (url && (!desktopId || desktopId.startsWith('jos-webapp-ws'))) {
                    try {
                        Gio.Subprocess.new(
                            ['/usr/bin/j-os-webapp', String(workspaceIndex + 1), url, crxId ?? ''],
                            Gio.SubprocessFlags.NONE);
                        return;
                    } catch (e) {
                        console.error(`[JonathanDesktop] j-os-webapp launch failed: ${e.message}`);
                    }
                }
                if (desktopId) {
                    const app = Shell.AppSystem.get_default().lookup_app(desktopId);
                    if (app) { app.open_new_window(workspaceIndex); return; }
                    const info = DesktopAppInfo.new(desktopId);
                    if (info) { info.launch([], global.create_app_launch_context(0, workspaceIndex)); return; }
                }
                if (url) {
                    try {
                        Gio.Subprocess.new(
                            ['/usr/bin/j-os-webapp', String(workspaceIndex + 1), url, crxId ?? ''],
                            Gio.SubprocessFlags.NONE);
                    } catch (e) {
                        console.error(`[JonathanDesktop] j-os-webapp fallback failed: ${e.message}`);
                    }
                }
            },
            getRect: () => this._rect('center'),
            lock: true,
            autoShow: true,
            focusOnShow: false,
            onStateChanged: pin => {
                if (pin.window) {
                    const slotId = workspaceIndex === 0 ? 'base-ws1' : 'base-ws2';
                    this._rememberWindow(slotId, pin.window);
                    this._resourceLifecycle?.sync(false);
                }
            },
        });
    }

    _teardownBaseWebapps(minimize = true, remember = true) {
        if (remember) {
            this._rememberWindow('base-ws1', this._centerWs1?.window);
            this._rememberWindow('base-ws2', this._centerWs2?.window);
        }
        for (const pin of [this._centerWs1, this._centerWs2]) {
            if (minimize) {
                try { pin?.window?.minimize(); } catch (_) {}
            }
            pin?.destroy();
        }
        this._centerWs1 = this._centerWs2 = null;
    }

    // ---- PULSE news webapps (WS1..WS4 — unchanged) --------------------------

    _ensurePulseServer() {
        if (this._pulseStopServerId) {
            GLib.source_remove(this._pulseStopServerId);
            this._pulseStopServerId = 0;
        }
        try {
            this._spawnHelper('pulse-news-server.py');
        } catch (e) {
            console.error(`[JonathanDesktop] pulse server start failed: ${e.message}`);
        }
    }

    _schedulePulseServerStop() {
        if (this._pulseStopServerId) {
            GLib.source_remove(this._pulseStopServerId);
            this._pulseStopServerId = 0;
        }
        this._pulseStopServerId = GLib.timeout_add(GLib.PRIORITY_LOW, 1500, () => {
            this._pulseStopServerId = 0;
            if (this._closing || this._activeDesktop === 'pulse')
                return GLib.SOURCE_REMOVE;
            const anyPulseOpen = global.get_window_actors().some(a => this._isPulseWindow(a.meta_window));
            if (!anyPulseOpen)
                this._stopPulseServer();
            return GLib.SOURCE_REMOVE;
        });
    }

    _createPulseWebapp({wsNum, workspaceIndex, stem, titleToken}) {
        const desktopId = `${stem}.desktop`;
        const tracker = Shell.WindowTracker.get_default();
        const isOtherPulseSlot = win => {
            const ids = windowIds(win);
            if (ids.some(v => v.startsWith('jos-pulse-ws') && !v.includes(stem)))
                return true;
            const title = String(win.get_title?.() ?? '').toLowerCase();
            return /j_os pulse ws[1-4]/.test(title) && !title.includes(titleToken);
        };
        const isPulseSurface = win => {
            if (isOtherPulseSlot(win)) return false;
            const ids = windowIds(win);
            if (ids.some(v => v.includes(stem))) return true;
            const title = String(win.get_title?.() ?? '').toLowerCase();
            return title.includes(titleToken);
        };

        return new PinnedWindow({
            name: stem,
            workspaceIndex,
            match: win => {
                if (isOtherPulseSlot(win)) return false;
                const ids = windowIds(win);
                if (ids.some(v => v === stem || v.includes(stem))) return true;
                if (tracker.get_window_app(win)?.get_id() === desktopId) return true;
                const title = String(win.get_title?.() ?? '').toLowerCase();
                if (title.includes(titleToken)) return true;
                return false;
            },
            claim: win => !isOtherPulseSlot(win) && (
                isPulseSurface(win) ||
                windowIds(win).some(v => v.startsWith('chrome-127.0.0.1_17420'))
            ),
            launch: () => {
                Gio.Subprocess.new(
                    ['/usr/bin/j-os-pulse-webapp', String(wsNum)],
                    Gio.SubprocessFlags.NONE);
            },
            getRect: () => this._rect('center'),
            lock: true,
            autoShow: true,
            focusOnShow: false,
            onStateChanged: pin => {
                if (pin.window)
                    this._resourceLifecycle?.sync(false);
            },
        });
    }

    _teardownPulseWebapps(minimize = true, closeWindows = false) {
        const closeSilentOnSwitch = closeWindows ||
            (minimize && !this._closing && Boolean(this._settings?.get_boolean('pulse-close-on-desktop-switch-enabled')));
        for (let i = 0; i < this._pulsePins.length; i++) {
            const pin = this._pulsePins[i];
            if (!pin) continue;
            const win = pin.window;
            pin.destroy();
            this._pulsePins[i] = null;
            if (!win) continue;
            if (closeWindows) {
                try { win.delete(global.get_current_time()); } catch (_) {}
            } else if (closeSilentOnSwitch && this._resourceLifecycle) {
                const slotId = `pulse-ws${i + 1}`;
                // Minimize immediately so PULSE tiles never flash over BASE during async media check
                try { win.minimize(); } catch (_) {}
                this._resourceLifecycle.wakeSlot(slotId, win);
                this._resourceLifecycle.checkWindowMediaAndAct(
                    slotId,
                    win,
                    () => {
                        if (this._activeDesktop === 'pulse' || this._closing) return;
                        this._untrackLingeringPulseWindow(slotId);
                        try { win.delete(global.get_current_time()); } catch (_) {}
                        this._schedulePulseServerStop();
                    },
                    () => {
                        if (this._activeDesktop === 'pulse' || this._closing) return;
                        this._trackLingeringPulseWindow(slotId, win);
                        try { win.minimize(); } catch (_) {}
                    }
                );
            } else if (minimize) {
                try { win.minimize(); } catch (_) {}
            }
        }
        // Stop idle local PULSE HTTP server (~43MB) when leaving PULSE
        // ONLY after verifying no media-protected PULSE windows remain open.
        if (closeSilentOnSwitch && !closeWindows && this._activeDesktop !== 'pulse')
            this._schedulePulseServerStop();
    }

    // ---- J_OS-Sec pinned workspace apps (WS1 = Jonathan-DAR, WS2 = Security Vault) ----

    _createSecWorkspaceApp({name, workspaceIndex, appId, titleMatch, helperScript, helperArgs}) {
        const idLower = appId.toLowerCase();
        const matchFn = win => {
            const ids = windowIds(win);
            if (ids.includes(idLower)) return true;
            const title = String(win.get_title?.() ?? '').toLowerCase();
            return Boolean(titleMatch && title.includes(titleMatch));
        };
        return new PinnedWindow({
            name,
            workspaceIndex,
            match: matchFn,
            claim: matchFn,
            launch: () => this._spawnHelper(helperScript, helperArgs),
            getRect: () => this._rect('center'),
            lock: true,
            autoShow: true,
            focusOnShow: false,
        });
    }

    _teardownSecApps(minimize = true) {
        for (const pin of [this._secWs1, this._secWs2]) {
            if (minimize) {
                try { pin?.window?.minimize(); } catch (_) {}
            }
            pin?.destroy();
        }
        this._secWs1 = this._secWs2 = null;
    }

    _syncActiveDesktopWebapps() {
        if (this._wsLaunchId) { GLib.source_remove(this._wsLaunchId); this._wsLaunchId = 0; }

        if (this._activeDesktop === 'pulse') {
            this._teardownBaseWebapps(true);
            this._teardownSecApps(true);
            this._teardownPulseWebapps(false, false);

            if (!this._settings.get_boolean('pulse-configured')) {
                this._updateWebappFrameVisibility();
                return;
            }
            this._ensurePulseServer();
            this._pulsePins = PULSE_SLOTS.map(slot => this._createPulseWebapp(slot));
            this._updateWebappFrameVisibility();
            if (this._displayReady)
                this._scheduleActiveDesktopAutoLaunch(700);
        } else if (this._activeDesktop === 'sec') {
            this._teardownBaseWebapps(true);
            this._teardownPulseWebapps(true, false);
            this._teardownSecApps(false);

            this._secWs1 = this._createSecWorkspaceApp({
                name: 'sec-ws1-radar',
                workspaceIndex: 0,
                appId: RADAR_SLOT_APP_ID,
                titleMatch: 'jonathan-dar',
                helperScript: 'jonathan-dar-helper.py',
                helperArgs: ['--pinned'],
            });
            this._secWs2 = this._createSecWorkspaceApp({
                name: 'sec-ws2-vault',
                workspaceIndex: 1,
                appId: SECVAULT_SLOT_APP_ID,
                titleMatch: 'j_os-sec vault',
                helperScript: 'security-vault-helper.py',
                helperArgs: ['--pinned', '--tab', 'vault'],
            });
            this._updateWebappFrameVisibility();
            if (this._displayReady)
                this._scheduleActiveDesktopAutoLaunch(500);
        } else {
            this._teardownPulseWebapps(true, false);
            this._teardownSecApps(true);
            this._teardownBaseWebapps(false);

            this._centerWs1 = this._createWorkspaceWebapp(
                'ws1-webapp',
                this._settings.get_string('center-app-id'),
                this._settings.get_string('center-app-url'),
                this._settings.get_string('center-app-match'),
                0);
            this._centerWs2 = this._createWorkspaceWebapp(
                'ws2-webapp',
                this._settings.get_string('workspace2-app-id'),
                this._settings.get_string('workspace2-app-url'),
                this._settings.get_string('workspace2-app-match'),
                1);
            this._updateWebappFrameVisibility();
            if (this._displayReady)
                this._scheduleActiveDesktopAutoLaunch(1200);
        }
    }

    _scheduleActiveDesktopAutoLaunch(delayMs = 1200) {
        if (this._wsLaunchId) { GLib.source_remove(this._wsLaunchId); this._wsLaunchId = 0; }
        this._wsLaunchId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
            this._wsLaunchId = 0;
            if (this._closing) return GLib.SOURCE_REMOVE;
            const idx = global.workspace_manager.get_active_workspace_index();
            if (this._activeDesktop === 'pulse') {
                const pin = this._pulsePins[idx];
                if (pin && !pin.window && !pin.adoptExisting())
                    pin.launch();
                else
                    pin?.place();
            } else if (this._activeDesktop === 'sec') {
                if (idx === 0 && this._secWs1) {
                    if (!this._secWs1.window && !this._secWs1.adoptExisting())
                        this._secWs1.launch();
                    else
                        this._secWs1.place();
                } else if (idx === 1 && this._secWs2) {
                    if (!this._secWs2.window && !this._secWs2.adoptExisting())
                        this._secWs2.launch();
                    else
                        this._secWs2.place();
                }
            } else {
                if (idx === 0 && this._centerWs1 && !this._centerWs1.window && !this._centerWs1.adoptExisting())
                    this._centerWs1.launch();
                else if (idx === 1 && this._centerWs2 && !this._centerWs2.window && !this._centerWs2.adoptExisting())
                    this._centerWs2.launch();
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    _onActiveWorkspaceChanged() {
        const idx = global.workspace_manager.get_active_workspace_index();
        // Wake newly active workspace synchronously BEFORE unminimizing/focusing,
        // and schedule media-guarded freeze+reclaim for inactive workspaces.
        this._resourceLifecycle?.sync(false);
        this._syncWidgets();
        this._syncControlCenter();
        this._syncClockCalendar();
        this._classicWorkspace?.sync();
        this._desktopAppGroups?.sync();
        this._chromeWorkspace?.syncSurfaceOverlay?.();
        this._relayout();
        this._updateWebappFrameVisibility();

        if (this._activeDesktop === 'pulse') {
            const pin = this._pulsePins[idx];
            if (pin) {
                if (!pin.window && !pin.adoptExisting())
                    pin.launch();
                else
                    pin.place();
            }
            return;
        }

        // Keep visible terminal/scratch helper windows synced across BASE WS1 and WS2
        if (shouldInstantiateHomeCards(this._activeDesktop, idx, this._policy)) {
            for (const pin of [this._terminal, this._scratch]) {
                if (pin?.isVisible && pin.window) {
                    try {
                        if (pin.window.get_workspace?.()?.index() !== idx)
                            pin.window.change_workspace_by_index(idx, false);
                        pin.place();
                    } catch (_) { /* ignore */ }
                }
            }
        }

        if (this._activeDesktop === 'sec') {
            if (idx === 0 && this._secWs1) {
                if (!this._secWs1.window && !this._secWs1.adoptExisting())
                    this._secWs1.launch();
                else
                    this._secWs1.place();
            } else if (idx === 1 && this._secWs2) {
                if (!this._secWs2.window && !this._secWs2.adoptExisting())
                    this._secWs2.launch();
                else
                    this._secWs2.place();
            }
            return;
        }

        // BASE layout workspace routing: WS1/WS2 unchanged; WS3 optional Chrome; WS4 optional classic Ubuntu.
        const mode = resolveWorkspaceMode(this._activeDesktop, idx, this._policy);
        if (idx === 0 && this._centerWs1) {
            if (!this._centerWs1.window && !this._centerWs1.adoptExisting())
                this._centerWs1.launch();
            else
                this._centerWs1.place();
        } else if (idx === 1 && this._centerWs2) {
            if (!this._centerWs2.window && !this._centerWs2.adoptExisting())
                this._centerWs2.launch();
            else
                this._centerWs2.place();
        } else if (mode === 'base-chrome' && this._chromeWorkspace) {
            this._chromeWorkspace.onWorkspaceEntered();
        }
    }

    _syncDockFilter() {
        const hideWebapps = Boolean(this._settings?.get_boolean('hide-attached-dock-icons'));
        const hideWs3Browser = Boolean(this._policy?.chromeWorkspaceEnabled);
        const want = hideWebapps || hideWs3Browser;
        if (want && !this._dockFilter) {
            this._dockFilter = new DockFilter(() => {
                if (!this._settings)
                    return [];
                const specs = [];
                if (this._settings.get_boolean('hide-attached-dock-icons')) {
                    const baseSpecs = [
                        {
                            id: this._settings.get_string('center-app-id'),
                            url: this._settings.get_string('center-app-url'),
                            match: this._settings.get_string('center-app-match'),
                        },
                        {
                            id: this._settings.get_string('workspace2-app-id'),
                            url: this._settings.get_string('workspace2-app-url'),
                            match: this._settings.get_string('workspace2-app-match'),
                        },
                    ].filter(s => s.id || s.url || s.match);
                    const pulseSpecs = PULSE_SLOTS.map(s => ({
                        id: s.stem,
                        match: `${s.stem},chrome-127.0.0.1_17420`,
                    }));
                    const secSpecs = [
                        {id: RADAR_SLOT_APP_ID, match: RADAR_SLOT_APP_ID},
                        {id: SECVAULT_SLOT_APP_ID, match: SECVAULT_SLOT_APP_ID},
                    ];
                    specs.push(...baseSpecs, ...pulseSpecs, ...secSpecs);
                }
                // Drop BASE WS3 dedicated browser (e.g. Microsoft Edge) from Ubuntu Dock / Dash
                if (this._policy?.chromeWorkspaceEnabled && this._policy?.chromeDesktopId)
                    specs.push({id: this._policy.chromeDesktopId});
                return specs;
            });
        } else if (!want && this._dockFilter) {
            this._dockFilter.destroy();
            this._dockFilter = null;
        } else {
            this._dockFilter?.refresh();
        }
    }

    _spawnHelper(script, args = []) {
        try {
            Gio.Subprocess.new(
                ['/usr/bin/python3', GLib.build_filenamev([this.path, script]), ...args],
                Gio.SubprocessFlags.NONE);
        } catch (e) {
            console.error(`[JonathanDesktop] Failed to spawn helper ${script}: ${e.message}`);
        }
    }

    // ---- layout & theme -----------------------------------------------------

    _rect(slot) {
        return this._layout?.slots[slot] ?? null;
    }

    _applyTheme() {
        if (this._closing || !this._settings) return;
        this._theme = readTheme(this._settings);
        if (this._surface) this._surface.set_style(`color: ${this._theme.textColor};`);
        for (const glow of Object.values(this._widgetGlows)) {
            glow?.set_style(
                `border: 2px solid ${this._theme.widgetGlowBorder}; box-shadow: 0 0 22px ${this._theme.widgetGlow};`);
        }
        for (const w of Object.values(this._widgets)) w.applyTheme?.(this._theme);
        this._desktopSwitcher?.applyTheme(this._theme);
        this._controlCenterGlow?.set_style(
            `border: 2px solid ${this._theme.widgetGlowBorder}; box-shadow: 0 0 22px ${this._theme.widgetGlow};`);
        this._controlCenter?.applyTheme(this._theme);
        this._clockGlow?.set_style(
            `border: 2px solid ${this._theme.widgetGlowBorder}; box-shadow: 0 0 22px ${this._theme.widgetGlow};`);
        this._clockCalendar?.applyTheme(this._theme);
        this._chromeWorkspace?.applyTheme?.();
        this._desktopAppGroups?.applyTheme();
        this._vitals?.applyTheme(this._theme);
        this._gear?.applyTheme(this._theme);
        if (this._webappFrame) {
            this._webappFrame.set_style(
                `border: 2px solid ${this._theme.webappBorder}; box-shadow: 0 0 22px ${this._theme.webappGlow};`);
        }
    }

    _queueRelayout() {
        if (this._closing || this._relayoutId || !this._surface) return;
        this._relayoutId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._relayoutId = 0;
            this._relayout();
            return GLib.SOURCE_REMOVE;
        });
    }

    _queuePulseReload() {
        if (this._closing || this._pulseReloadId || this._activeDesktop !== 'pulse') return;
        this._pulseReloadId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 350, () => {
            this._pulseReloadId = 0;
            if (this._closing || this._activeDesktop !== 'pulse') return GLib.SOURCE_REMOVE;
            this._teardownPulseWebapps(false, true);
            // Allow async win.delete() to unmanage old PULSE windows before re-creating pins
            if (this._pulseReloadResyncId) {
                GLib.source_remove(this._pulseReloadResyncId);
                this._pulseReloadResyncId = 0;
            }
            this._pulseReloadResyncId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 450, () => {
                this._pulseReloadResyncId = 0;
                if (this._closing || this._activeDesktop !== 'pulse') return GLib.SOURCE_REMOVE;
                this._syncActiveDesktopWebapps();
                this._relayout();
                return GLib.SOURCE_REMOVE;
            });
            return GLib.SOURCE_REMOVE;
        });
    }

    _updateWebappFrameVisibility() {
        if (!this._webappFrame) return;
        const idx = global.workspace_manager.get_active_workspace_index();
        if (this._activeDesktop === 'pulse') {
            this._webappFrame.visible = Boolean(this._pulsePins[idx]);
        } else if (this._activeDesktop === 'sec') {
            this._webappFrame.visible = (idx === 0 && Boolean(this._secWs1)) ||
                (idx === 1 && Boolean(this._secWs2));
        } else {
            this._webappFrame.visible = (idx === 0 && Boolean(this._centerWs1)) ||
                (idx === 1 && Boolean(this._centerWs2));
        }
    }

    _relayout() {
        if (this._closing || !this._surface || !Main.layoutManager?.primaryMonitor) return;
        try {
            this._vitals?.relayout();
            this._gear?.relayout();
        } catch (_) { return; }

        const layout = computeLayout({
            contentPercent: this._settings.get_int('content-height-percent'),
            dockSettings: this._dockSettings,
        });
        if (!layout) return;
        this._layout = layout;

        const m = layout.monitor;
        this._surface.set_position(m.x, m.y);
        this._surface.set_size(m.width, m.height);

        const c = layout.slots.center;
        if (this._webappFrame && c) {
            this._updateWebappFrameVisibility();
            this._webappFrame.set_position(c.x - m.x - 3, c.y - m.y - 3);
            this._webappFrame.set_size(c.width + 6, c.height + 6);
        }

        for (const [name, w] of Object.entries(this._widgets)) {
            const r = layout.slots[WIDGETS[name].slot];
            if (!r) continue;
            const glow = this._widgetGlows[name];
            if (glow) {
                glow.set_position(r.x - m.x - 2, r.y - m.y - 2);
                glow.set_size(r.width + 4, r.height + 4);
            }
            w.actor.set_position(r.x - m.x, r.y - m.y);
            w.actor.set_size(r.width, r.height);
            w.setSize?.(r.width, r.height);
        }

        // Bottom-row widgets are all mounted on _surface (monitor-relative coordinates,
        // so they naturally sit behind application windows)
        const sw = layout.slots.desktopSwitcher;
        if (this._desktopSwitcher && sw)
            this._desktopSwitcher.relayout(sw, m);

        const cc = layout.slots.controlCenter;
        if (this._controlCenter && cc) {
            if (this._controlCenterGlow) {
                this._controlCenterGlow.set_position(cc.x - m.x - 2, cc.y - m.y - 2);
                this._controlCenterGlow.set_size(cc.width + 4, cc.height + 4);
            }
            this._controlCenter.actor.set_position(cc.x - m.x, cc.y - m.y);
            this._controlCenter.actor.set_size(cc.width, cc.height);
        }

        const ck = layout.slots.clockCalendar;
        if (this._clockCalendar && ck) {
            if (this._clockGlow) {
                this._clockGlow.set_position(ck.x - m.x - 2, ck.y - m.y - 2);
                this._clockGlow.set_size(ck.width + 4, ck.height + 4);
            }
            this._clockCalendar.actor.set_position(ck.x - m.x, ck.y - m.y);
            this._clockCalendar.actor.set_size(ck.width, ck.height);
            this._clockCalendar.setSize(ck.width, ck.height);
        }

        if (this._activeDesktop === 'pulse') {
            for (const pin of this._pulsePins) pin?.place();
        } else if (this._activeDesktop === 'sec') {
            this._secWs1?.place();
            this._secWs2?.place();
        } else {
            this._centerWs1?.place();
            this._centerWs2?.place();
            this._chromeWorkspace?.place();
        }
        if (this._terminal?.isVisible) this._terminal.place();
        if (this._scratch?.isVisible) this._scratch.place();
        this._desktopAppGroups?.relayout();
    }

    // ---- settings / session -------------------------------------------------

    _onSettingChanged(key) {
        if (!this._settings) return;
        try {
            const serialized = this._settings.get_value(key).print(true);
            if (this._settingCache?.get(key) === serialized)
                return;
            this._settingCache?.set(key, serialized);
        } catch (_) { /* proceed if schema lookup unavailable */ }

        if (key === 'master-enabled') {
            this._teardown();
            const masterOn = this._settings.get_boolean('master-enabled');
            if (masterOn) {
                const epoch = ++this._displayEpoch;
                this._build();
                try {
                    ensureOptimalDisplay(changed => {
                        if (this._closing || !this._settings || epoch !== this._displayEpoch ||
                            !this._surface || !this._settings.get_boolean('master-enabled'))
                            return;
                        this._displayReady = true;
                        if (changed) this._relayout();
                        this._scheduleActiveDesktopAutoLaunch(changed ? 900 : 1200);
                        if (this._activeDesktop === 'base')
                            this._chromeWorkspace?.scheduleAutoStart(changed ? 1400 : 1800);
                    });
                } catch (e) {
                    console.error(`[JonathanDesktop] ensureOptimalDisplay failed: ${e.message}`);
                    this._displayReady = true;
                    this._scheduleActiveDesktopAutoLaunch(1200);
                    if (this._activeDesktop === 'base')
                        this._chromeWorkspace?.scheduleAutoStart(1800);
                }
            }
            return;
        }
        if (key.startsWith('theme-')) {
            this._applyTheme();
            return;
        }
        if (PROT03_KEYS.has(key)) {
            this._policy = readWorkspacePolicy(this._settings);
            if (this._surface) {
                this._syncWidgets();
                this._syncControlCenter();
                this._syncClockCalendar();
                if (key === 'chrome-workspace-enabled' || key === 'chrome-workspace-index' ||
                    key === 'chrome-desktop-id' || key === 'chrome-binary' ||
                    key === 'ws3-browser-startup-url' || key === 'ws3-browser-open-copilot' ||
                    key === 'chrome-auto-recover-crash') {
                    this._syncChromeWorkspace();
                    this._syncDockFilter();
                }
                if (key === 'chrome-dock-focus-enabled' || key === 'chrome-desktop-id') {
                    this._syncChromeDockFocus();
                }
                if (key === 'ubuntu-classic-workspace-enabled' || key === 'ubuntu-classic-workspace-index') {
                    this._syncClassicWorkspace();
                    this._syncDesktopAppGroups();
                }
                this._resourceLifecycle?.sync(false);
                this._relayout();
            }
            return;
        }
        if (PROT04_KEYS.has(key)) {
            if (!this._surface) return;
            if (key === 'clock-calendar-enabled' || key === 'clock-use-24h' || key === 'clock-show-seconds') {
                this._syncClockCalendar();
                this._relayout();
            } else if (key === 'control-center-enabled') {
                this._syncControlCenter();
                this._relayout();
            } else if (key === 'desktop-scoped-windows-enabled') {
                this._syncDesktopWindowScope();
            } else if (key === 'desktop-scope-exempt-apps') {
                this._desktopWindowScope?.refreshExemptions?.();
            } else if (key === 'desktop-app-groups-enabled') {
                this._syncDesktopAppGroups();
            }
            return;
        }
        switch (key) {
        case 'content-height-percent':
            this._queueRelayout();
            return;
        case 'clipboard-limit':
            this._clipboardService?.setLimit(this._settings.get_int('clipboard-limit'));
            return;
        case 'node-max-priority':
            this._widgets.node?.refresh();
            return;
        case 'hide-attached-dock-icons':
            this._syncDockFilter();
            return;
        case 'lockscreen-widgets-enabled':
            this._syncLocked();
            return;
        case 'lockscreen-pin-hash':
            // If PIN changes/clears while screen is locked, re-lock open cards immediately
            if (this._lockOverlay) {
                this._lockOverlay.destroy();
                this._lockOverlay = null;
            }
            this._syncLocked();
            return;
        case 'active-desktop':
            if (this._surface)
                this._applyDesktopSwitch(this._readActiveDesktop());
            return;
        case 'desktop-switcher-enabled':
            if (this._surface) {
                this._syncDesktopSwitcher();
                this._relayout();
            }
            return;
        case 'webapp-freeze-reclaim-enabled':
        case 'webapp-freeze-grace-seconds':
            this._resourceLifecycle?.sync(false);
            return;
        case 'overview-desktop-isolation-enabled':
            this._syncOverviewIsolation();
            return;
        case 'pulse-close-on-desktop-switch-enabled':
            return;
        }
        if (!this._surface) return;
        if (key === 'vitals-enabled') { this._syncVitals(); this._queueRelayout(); return; }
        if (key === 'center-app-id' || key === 'center-app-url' || key === 'center-app-match' ||
            key === 'workspace2-app-id' || key === 'workspace2-app-url' || key === 'workspace2-app-match') {
            if (this._activeDesktop === 'base') {
                if (!this._baseWebappReloadId) {
                    this._baseWebappReloadId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                        this._baseWebappReloadId = 0;
                        if (!this._closing && this._surface && this._activeDesktop === 'base') {
                            this._syncActiveDesktopWebapps();
                            this._relayout();
                        }
                        this._syncDockFilter();
                        return GLib.SOURCE_REMOVE;
                    });
                }
            } else {
                this._syncDockFilter();
            }
            return;
        }
        if (key === 'pulse-configured') {
            if (this._activeDesktop === 'pulse') {
                this._syncActiveDesktopWebapps();
                this._relayout();
            }
            return;
        }
        if (key.startsWith('pulse-')) {
            this._queuePulseReload();
            return;
        }
        if (key.endsWith('-enabled')) { this._syncWidgets(); this._relayout(); }
    }

    _stopPulseServer() {
        try {
            const user = GLib.get_user_name();
            const argv = user
                ? ['pkill', '-u', user, '-f', 'python3.*pulse-news-server\\.py']
                : ['pkill', '-f', 'python3.*pulse-news-server\\.py'];
            Gio.Subprocess.new(argv, Gio.SubprocessFlags.NONE);
        } catch (_) { /* ignore */ }
    }

    _syncSwitcherVisibility() {
        if (!this._desktopSwitcher?.actor) return;
        const hide = Boolean(Main.sessionMode.isLocked || Main.overview?.visible);
        this._desktopSwitcher.actor.visible = !hide;
    }

    _syncLocked() {
        const locked = Main.sessionMode.isLocked;
        if (this._surface) this._surface.visible = !locked;
        if (this._vitals?.actor) this._vitals.actor.visible = !locked;
        if (this._gear?.actor) {
            if (locked) this._gear.closeMenu();
            this._gear.actor.visible = !locked;
        }
        this._syncSwitcherVisibility();
        this._classicWorkspace?.sync();
        this._desktopAppGroups?.sync();

        const wantLockWidgets = Boolean(this._settings?.get_boolean('lockscreen-widgets-enabled'));
        if (locked && wantLockWidgets) {
            if (!this._lockOverlay && this._layout) {
                this._lockOverlay = new LockWidgetsOverlay({
                    settings: this._settings,
                    layout: this._layout,
                    theme: this._theme,
                    getClipboardHistory: () => this._clipboardService?.getHistory() ?? this._savedClipboardHistory,
                });
            }
        } else if (this._lockOverlay) {
            this._lockOverlay.destroy();
            this._lockOverlay = null;
        }
    }
}
