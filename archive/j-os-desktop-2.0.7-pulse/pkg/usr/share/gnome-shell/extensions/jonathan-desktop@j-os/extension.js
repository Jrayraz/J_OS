// J_OS Desktop -- GNOME Shell 50 extension entry point (v2.0.7 — BASE + PULSE).
//
// Owns:
//  - Background card surface (NOW PLAYING, NODE, CLIPBOARD, SCRATCH)
//  - Bottom-left symmetric Desktop Selection switcher (|BASE| |2| |3| |4| <-> |1| |PULSE| |3| |4|)
//  - BASE desktop: attached center webapps on Workspace 1 & Workspace 2
//  - PULSE desktop: live news webapps across Workspaces 1-4
//      (WS1 Country headlines, WS2 State news, WS3 Local news, WS4 5-Topic tabs)
//  - Dynamic Ubuntu Dock icon filter hiding attached BASE & PULSE webapps
//  - Pinned terminal & scratch helper windows
//  - Bottom machine vitals rail + bottom-right Gear settings menu
//  - Live customizable theme colors & desktop snapshot support
//  - Lock-screen PIN-protected widget cards

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {computeLayout, getDockSettings} from './lib/layout.js';
import {ensureOptimalDisplay} from './lib/displayConfig.js';
import {PinnedWindow} from './lib/pinnedWindow.js';
import {DockFilter} from './lib/dockFilter.js';
import {readTheme} from './lib/theme.js';

import {ScratchWidget} from './widgets/scratch.js';
import {ClipboardWidget} from './widgets/clipboard.js';
import {MediaWidget} from './widgets/media.js';
import {NodeWidget} from './widgets/node.js';
import {VitalsBar} from './widgets/vitals.js';
import {GearMenuButton} from './widgets/gearMenu.js';
import {LockWidgetsOverlay} from './widgets/lockOverlay.js';
import {DesktopSwitcherWidget, showDesktopSwitchError} from './widgets/desktopSwitcher.js';

const TERMINAL_APP_ID = 'org.jos.Terminal';
const SCRATCH_APP_ID = 'org.jos.Scratch';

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

function windowIds(win) {
    return [win.get_wm_class?.(), win.get_wm_class_instance?.(), win.get_gtk_application_id?.()]
        .filter(Boolean).map(v => String(v).toLowerCase());
}

export default class JonathanDesktopExtension extends Extension {
    enable() {
        this._settings = this.getSettings();
        this._dockSettings = getDockSettings();
        this._widgets = {};
        this._pulsePins = [null, null, null, null];
        this._desktopSwitcher = null;
        this._activeDesktop = this._readActiveDesktop();
        this._layout = null;
        this._theme = null;
        this._closing = false;
        this._relayoutId = 0;
        this._lateRelayoutId = 0;
        this._wsLaunchId = 0;
        this._pulseReloadId = 0;
        this._displayReady = false;

        this._settingsId = this._settings.connect('changed', (_s, key) => this._onSettingChanged(key));
        this._dockId = this._dockSettings?.connect('changed', () => this._queueRelayout()) ?? 0;
        this._workareasId = global.display.connect('workareas-changed', () => this._queueRelayout());
        this._closingId = global.display.connect('closing', () => {
            this._closing = true;
            this._clearTimers();
        });
        this._monitorsId = Main.layoutManager.connect('monitors-changed', () => this._queueRelayout());
        this._sessionId = Main.sessionMode.connect('updated', () => this._syncLocked());
        this._wsChangedId = global.workspace_manager.connect('active-workspace-changed', () => {
            this._onActiveWorkspaceChanged();
        });

        // Dynamically determine & apply optimal safe display resolution/scale for this
        // device BEFORE launching webapps, then relayout if resolution changed.
        ensureOptimalDisplay(changed => {
            if (this._closing || !this._settings) return;
            this._displayReady = true;
            if (changed) this._relayout();
            this._scheduleActiveDesktopAutoLaunch(changed ? 900 : 1200);
        });

        this._build();

        // Dock & Chrome PWAs may finish settling slightly after shell startup.
        this._lateRelayoutId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 3, () => {
            this._lateRelayoutId = 0;
            this._relayout();
            this._dockFilter?.refresh();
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
        if (this._wsChangedId) global.workspace_manager.disconnect(this._wsChangedId);
        this._settingsId = this._dockId = this._workareasId = this._closingId =
            this._monitorsId = this._sessionId = this._wsChangedId = 0;
        this._settings = null;
        this._dockSettings = null;
    }

    _clearTimers() {
        for (const prop of ['_relayoutId', '_lateRelayoutId', '_wsLaunchId', '_pulseReloadId']) {
            if (this[prop]) { GLib.source_remove(this[prop]); this[prop] = 0; }
        }
    }

    _readActiveDesktop() {
        try {
            const raw = this._settings?.get_string('active-desktop') ?? 'base';
            return raw === 'pulse' ? 'pulse' : 'base';
        } catch (_) {
            return 'base';
        }
    }

    // ---- build / teardown ---------------------------------------------------

    _build() {
        if (!this._settings.get_boolean('master-enabled')) return;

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
        });

        this._layout = computeLayout({
            contentPercent: this._settings.get_int('content-height-percent'),
            dockSettings: this._dockSettings,
        });

        this._syncWidgets();
        this._syncDesktopSwitcher();
        this._syncActiveDesktopWebapps();
        this._syncDockFilter();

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
        if (this._relayoutId) { GLib.source_remove(this._relayoutId); this._relayoutId = 0; }
        if (this._wsLaunchId) { GLib.source_remove(this._wsLaunchId); this._wsLaunchId = 0; }
        if (this._pulseReloadId) { GLib.source_remove(this._pulseReloadId); this._pulseReloadId = 0; }
        this._lockOverlay?.destroy();
        this._lockOverlay = null;

        this._dockFilter?.destroy();
        this._dockFilter = null;

        for (const name of Object.keys(this._widgets)) this._destroyWidget(name);
        this._desktopSwitcher?.destroy();
        this._desktopSwitcher = null;

        this._vitals?.destroy();
        this._vitals = null;
        this._gear?.destroy();
        this._gear = null;

        this._teardownBaseWebapps(true);
        this._teardownPulseWebapps(true, false);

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
            });
            this._surface.add_child(this._desktopSwitcher.actor);
            if (this._theme) this._desktopSwitcher.applyTheme(this._theme);
        } else if (!want && this._desktopSwitcher) {
            this._desktopSwitcher.destroy();
            this._desktopSwitcher = null;
        } else if (this._desktopSwitcher) {
            this._desktopSwitcher.setActiveDesktop(this._activeDesktop);
        }
    }

    _requestDesktopSwitch(target) {
        try {
            const desired = target === 'pulse' ? 'pulse' : 'base';
            if (desired === 'pulse' && !this._settings.get_boolean('pulse-configured')) {
                // First time opening PULSE: run the PULSE Desktop GUI bootstrap
                this._spawnHelper('pulse-bootstrap-helper.py', ['--force']);
                return;
            }
            if (this._settings.get_string('active-desktop') !== desired) {
                this._settings.set_string('active-desktop', desired);
            } else {
                this._applyDesktopSwitch(desired);
            }
        } catch (err) {
            console.error(`[JonathanDesktop] desktop switch error: ${err.message}`);
            showDesktopSwitchError('J_OS Desktop Switch Error', err);
        }
    }

    _applyDesktopSwitch(desired) {
        try {
            const next = desired === 'pulse' ? 'pulse' : 'base';
            this._activeDesktop = next;
            this._desktopSwitcher?.setActiveDesktop(next);
            this._syncActiveDesktopWebapps();
            this._syncDockFilter();
            this._relayout();
            this._dockFilter?.refresh();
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
        case 'clipboard': return new ClipboardWidget({limit: this._settings.get_int('clipboard-limit')});
        case 'scratch': return new ScratchWidget({onOpen: () => this._scratch?.show()});
        }
        return null;
    }

    _destroyWidget(name) {
        try { this._widgets[name]?.destroy(); } catch (e) { console.error(`[JonathanDesktop] ${name}: ${e.message}`); }
        delete this._widgets[name];
    }

    _syncWidgets() {
        for (const [name, {key}] of Object.entries(WIDGETS)) {
            const want = this._settings.get_boolean(key);
            if (want && !this._widgets[name]) {
                try {
                    const w = this._createWidget(name);
                    this._surface.add_child(w.actor);
                    if (this._theme) w.applyTheme?.(this._theme);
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

    // ---- BASE workspace webapps (WS1 & WS2) ---------------------------------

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
        const hostStem = host ? host.split('.')[0] : null;

        const tokens = new Set();
        const titleTokens = new Set();
        if (bare) tokens.add(bare);
        if (crxId) tokens.add(crxId);
        if (host) {
            tokens.add(`chrome-${host}`);
            tokens.add(`chrome-www.${host}`);
            titleTokens.add(host);
        }
        if (hostStem && hostStem.length >= 4 && !['mail', 'docs', 'apps', 'chat', 'home', 'auth'].includes(hostStem))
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
            if (ids.some(v => v.startsWith('jos-pulse-'))) return false;
            if (!ids.some(v => v.startsWith('jos-webapp-') || v.startsWith('chrome-') || v.includes('chrome-beta') || v.includes('chromium')))
                return false;
            const title = String(win.get_title?.() ?? '').toLowerCase();
            if (title.includes('j_os pulse')) return false;
            if (title.endsWith(' - google chrome') || title.endsWith(' - google chrome beta') || title.endsWith(' - chromium'))
                return false;
            return true;
        };

        return new PinnedWindow({
            name,
            workspaceIndex,
            match: win => {
                const ids = windowIds(win);
                if (ids.some(v => v.startsWith('jos-pulse-'))) return false;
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
            },
            claim: win => isWebappSurface(win),
            launch: () => {
                if (desktopId) {
                    const app = Shell.AppSystem.get_default().lookup_app(desktopId);
                    if (app) { app.open_new_window(workspaceIndex); return; }
                    const info = Gio.DesktopAppInfo.new(desktopId);
                    if (info) { info.launch([], global.create_app_launch_context(0, workspaceIndex)); return; }
                }
                if (url) {
                    Gio.Subprocess.new(
                        ['/usr/bin/j-os-webapp', String(workspaceIndex + 1), url, crxId ?? ''],
                        Gio.SubprocessFlags.NONE);
                }
            },
            getRect: () => this._rect('center'),
            lock: true,
            autoShow: true,
            focusOnShow: false,
        });
    }

    _teardownBaseWebapps(minimize = true) {
        for (const pin of [this._centerWs1, this._centerWs2]) {
            if (minimize) {
                try { pin?.window?.minimize(); } catch (_) {}
            }
            pin?.destroy();
        }
        this._centerWs1 = this._centerWs2 = null;
    }

    // ---- PULSE news webapps (WS1..WS4) --------------------------------------

    _ensurePulseServer() {
        try {
            this._spawnHelper('pulse-news-server.py');
        } catch (e) {
            console.error(`[JonathanDesktop] pulse server start failed: ${e.message}`);
        }
    }

    _createPulseWebapp({wsNum, workspaceIndex, stem, titleToken}) {
        const desktopId = `${stem}.desktop`;
        const tracker = Shell.WindowTracker.get_default();
        const isPulseSurface = win => {
            const ids = windowIds(win);
            if (ids.some(v => v.includes(stem))) return true;
            const title = String(win.get_title?.() ?? '').toLowerCase();
            return title.includes(titleToken);
        };

        return new PinnedWindow({
            name: stem,
            workspaceIndex,
            match: win => {
                const ids = windowIds(win);
                if (ids.some(v => v === stem || v.includes(stem))) return true;
                if (tracker.get_window_app(win)?.get_id() === desktopId) return true;
                const title = String(win.get_title?.() ?? '').toLowerCase();
                if (title.includes(titleToken)) return true;
                return false;
            },
            claim: win => isPulseSurface(win) || windowIds(win).some(v => v.startsWith('chrome-127.0.0.1')),
            launch: () => {
                Gio.Subprocess.new(
                    ['/usr/bin/j-os-pulse-webapp', String(wsNum)],
                    Gio.SubprocessFlags.NONE);
            },
            getRect: () => this._rect('center'),
            lock: true,
            autoShow: true,
            focusOnShow: false,
        });
    }

    _teardownPulseWebapps(minimize = true, closeWindows = false) {
        for (let i = 0; i < this._pulsePins.length; i++) {
            const pin = this._pulsePins[i];
            if (!pin) continue;
            if (closeWindows) {
                pin.close();
            } else if (minimize) {
                try { pin.window?.minimize(); } catch (_) {}
            }
            pin.destroy();
            this._pulsePins[i] = null;
        }
    }

    _syncActiveDesktopWebapps() {
        if (this._wsLaunchId) { GLib.source_remove(this._wsLaunchId); this._wsLaunchId = 0; }

        if (this._activeDesktop === 'pulse') {
            this._teardownBaseWebapps(true);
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
        } else {
            this._teardownPulseWebapps(true, false);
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
            } else {
                if (idx === 0 && this._centerWs1 && !this._centerWs1.window)
                    this._centerWs1.launch();
                else if (idx === 1 && this._centerWs2 && !this._centerWs2.window)
                    this._centerWs2.launch();
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    _onActiveWorkspaceChanged() {
        const idx = global.workspace_manager.get_active_workspace_index();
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

        if (idx === 0 && this._centerWs1) {
            if (!this._centerWs1.window) this._centerWs1.adoptExisting();
            this._centerWs1.place();
        } else if (idx === 1 && this._centerWs2) {
            if (!this._centerWs2.window && !this._centerWs2.adoptExisting())
                this._centerWs2.launch();
            else
                this._centerWs2.place();
        }
    }

    _syncDockFilter() {
        const want = this._settings.get_boolean('hide-attached-dock-icons');
        if (want && !this._dockFilter) {
            this._dockFilter = new DockFilter(() => {
                if (!this._settings || !this._settings.get_boolean('hide-attached-dock-icons'))
                    return [];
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
                return [...baseSpecs, ...pulseSpecs];
            });
        } else if (!want && this._dockFilter) {
            this._dockFilter.destroy();
            this._dockFilter = null;
        } else {
            this._dockFilter?.refresh();
        }
    }

    _spawnHelper(script, args = []) {
        Gio.Subprocess.new(
            ['/usr/bin/python3', GLib.build_filenamev([this.path, script]), ...args],
            Gio.SubprocessFlags.NONE);
    }

    // ---- layout & theme -----------------------------------------------------

    _rect(slot) {
        return this._layout?.slots[slot] ?? null;
    }

    _applyTheme() {
        if (this._closing || !this._settings) return;
        this._theme = readTheme(this._settings);
        if (this._surface) this._surface.set_style(`color: ${this._theme.textColor};`);
        for (const w of Object.values(this._widgets)) w.applyTheme?.(this._theme);
        this._desktopSwitcher?.applyTheme(this._theme);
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
            this._syncActiveDesktopWebapps();
            this._relayout();
            return GLib.SOURCE_REMOVE;
        });
    }

    _updateWebappFrameVisibility() {
        if (!this._webappFrame) return;
        const idx = global.workspace_manager.get_active_workspace_index();
        if (this._activeDesktop === 'pulse') {
            this._webappFrame.visible = Boolean(this._pulsePins[idx]);
        } else {
            this._webappFrame.visible = (idx === 0 && Boolean(this._centerWs1)) ||
                (idx === 1 && Boolean(this._centerWs2));
        }
    }

    _relayout() {
        if (this._closing || !this._surface) return;
        this._vitals?.relayout();
        this._gear?.relayout();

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
            w.actor.set_position(r.x - m.x, r.y - m.y);
            w.actor.set_size(r.width, r.height);
            w.setSize?.(r.width, r.height);
        }

        const sw = layout.slots.desktopSwitcher;
        if (this._desktopSwitcher && sw) {
            this._desktopSwitcher.actor.set_position(sw.x - m.x, sw.y - m.y);
            this._desktopSwitcher.actor.set_size(sw.width, sw.height);
        }

        if (this._activeDesktop === 'pulse') {
            for (const pin of this._pulsePins) pin?.place();
        } else {
            this._centerWs1?.place();
            this._centerWs2?.place();
        }
        if (this._terminal?.isVisible) this._terminal.place();
        if (this._scratch?.isVisible) this._scratch.place();
    }

    // ---- settings / session -------------------------------------------------

    _onSettingChanged(key) {
        if (key === 'master-enabled') {
            this._teardown();
            ensureOptimalDisplay(changed => {
                if (this._closing || !this._settings) return;
                this._displayReady = true;
                if (changed) this._relayout();
                this._scheduleActiveDesktopAutoLaunch(changed ? 900 : 1200);
            });
            this._build();
            return;
        }
        if (key.startsWith('theme-')) {
            this._applyTheme();
            return;
        }
        switch (key) {
        case 'content-height-percent':
            this._queueRelayout();
            return;
        case 'clipboard-limit':
            this._widgets.clipboard?.setLimit(this._settings.get_int('clipboard-limit'));
            return;
        case 'node-max-priority':
            this._widgets.node?.refresh();
            return;
        case 'hide-attached-dock-icons':
            this._syncDockFilter();
            return;
        case 'lockscreen-widgets-enabled':
        case 'lockscreen-pin-hash':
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
        }
        if (!this._surface) return;
        if (key === 'vitals-enabled') { this._syncVitals(); this._queueRelayout(); return; }
        if (key === 'center-app-id' || key === 'center-app-url' || key === 'center-app-match' ||
            key === 'workspace2-app-id' || key === 'workspace2-app-url' || key === 'workspace2-app-match') {
            if (this._activeDesktop === 'base') {
                this._syncActiveDesktopWebapps();
                this._relayout();
            }
            this._syncDockFilter();
            return;
        }
        if (key.startsWith('pulse-')) {
            this._queuePulseReload();
            return;
        }
        if (key.endsWith('-enabled')) { this._syncWidgets(); this._relayout(); }
    }

    _syncLocked() {
        const locked = Main.sessionMode.isLocked;
        if (this._surface) this._surface.visible = !locked;
        if (this._vitals?.actor) this._vitals.actor.visible = !locked;
        if (this._gear?.actor) this._gear.actor.visible = !locked;

        const wantLockWidgets = Boolean(this._settings?.get_boolean('lockscreen-widgets-enabled'));
        if (locked && wantLockWidgets) {
            if (!this._lockOverlay && this._layout) {
                this._lockOverlay = new LockWidgetsOverlay({
                    settings: this._settings,
                    layout: this._layout,
                    theme: this._theme,
                    getClipboardHistory: () => this._widgets.clipboard?.getHistory() ?? [],
                });
            }
        } else if (this._lockOverlay) {
            this._lockOverlay.destroy();
            this._lockOverlay = null;
        }
    }
}
