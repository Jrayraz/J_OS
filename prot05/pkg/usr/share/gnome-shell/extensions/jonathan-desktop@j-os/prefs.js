import Adw from 'gi://Adw';
import Gdk from 'gi://Gdk';
import Gtk from 'gi://Gtk';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import {ExtensionPreferences} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';
import {hashPin} from './lib/theme.js';

const MAX_PIN_LEN = 64;

function spinRow(settings, key, title, subtitle, lower, upper) {
    const props = {
        title,
        adjustment: new Gtk.Adjustment({lower, upper, step_increment: 1, page_increment: 5, value: settings.get_int(key)}),
    };
    if (subtitle) props.subtitle = subtitle;
    const row = new Adw.SpinRow(props);
    settings.bind(key, row, 'value', Gio.SettingsBindFlags.DEFAULT);
    return row;
}

function colorRow(settings, key, title, subtitle, trackSignal) {
    const row = new Adw.ActionRow({title, subtitle});
    const rgba = new Gdk.RGBA();
    if (!rgba.parse(settings.get_string(key))) rgba.parse('#55e6ff');

    const dialog = new Gtk.ColorDialog({with_alpha: true});
    const btn = new Gtk.ColorDialogButton({dialog, rgba, valign: Gtk.Align.CENTER});
    let syncing = false;
    btn.connect('notify::rgba', () => {
        if (syncing) return;
        const c = btn.get_rgba();
        const r = Math.round(c.red * 255);
        const g = Math.round(c.green * 255);
        const b = Math.round(c.blue * 255);
        const val = c.alpha < 0.995
            ? `rgba(${r}, ${g}, ${b}, ${c.alpha.toFixed(2)})`
            : `#${[r, g, b].map(v => v.toString(16).padStart(2, '0')).join('')}`;
        settings.set_string(key, val);
    });
    trackSignal(settings.connect(`changed::${key}`, () => {
        const next = new Gdk.RGBA();
        if (next.parse(settings.get_string(key))) {
            syncing = true;
            btn.set_rgba(next);
            syncing = false;
        }
    }));
    row.add_suffix(btn);
    row.activatable_widget = btn;
    return row;
}

export default class JonathanDesktopPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        const settings = this.getSettings();
        const signalIds = [];
        const trackSignal = id => { if (id) signalIds.push(id); };
        window.connect('close-request', () => {
            for (const id of signalIds) {
                try { settings.disconnect(id); } catch (_) {}
            }
            signalIds.length = 0;
            return false;
        });

        const page = new Adw.PreferencesPage({title: 'J_OS Desktop', icon_name: 'preferences-desktop-symbolic'});

        // Components
        const components = new Adw.PreferencesGroup({title: 'Components', description: 'Every layer is independently gated.'});
        page.add(components);
        for (const [key, title] of [
            ['master-enabled', 'Master surface'],
            ['media-enabled', 'Now Playing + album art'],
            ['node-enabled', 'Node log + terminal'],
            ['scratch-enabled', 'Scratch buffer'],
            ['clipboard-enabled', 'Numbered clipboard history'],
            ['vitals-enabled', 'Machine vitals rail'],
            ['desktop-switcher-enabled', 'Bottom-left Desktop Selection frame (BASE / PULSE)'],
            ['control-center-enabled', 'Bottom-center J_OS Control Center widget'],
            ['clock-calendar-enabled', 'Bottom-right Clock & Calendar widget'],
            ['lockscreen-widgets-enabled', 'Lock screen PIN widgets'],
        ]) {
            const row = new Adw.SwitchRow({title});
            settings.bind(key, row, 'active', Gio.SettingsBindFlags.DEFAULT);
            components.add(row);
        }

        // Layout & attached workspace webapps
        const layout = new Adw.PreferencesGroup({
            title: 'Layout &amp; Workspace Webapps',
            description: 'Use the Webapp Setup Wizard to sign in and dynamically attach Workspace 1 and Workspace 2 webapps.',
        });
        page.add(layout);
        layout.add(spinRow(settings, 'content-height-percent', 'Content height',
            '% of screen height used by cards; the rest stays blank', 40, 100));

        const wizardRow = new Adw.ActionRow({
            title: 'Webapp Setup Wizard',
            subtitle: 'Guided Chrome, Chrome Beta, and Workspace 1 &amp; 2 webapp setup',
        });
        const wizardBtn = new Gtk.Button({label: 'Launch Wizard', valign: Gtk.Align.CENTER});
        wizardBtn.add_css_class('suggested-action');
        wizardBtn.connect('clicked', () => {
            try {
                const script = GLib.build_filenamev([this.path, 'onboard-helper.py']);
                Gio.Subprocess.new(['/usr/bin/python3', script, '--force'], Gio.SubprocessFlags.NONE);
            } catch (e) {
                console.error(`[JonathanDesktop] Failed to launch wizard: ${e.message}`);
            }
        });
        wizardRow.add_suffix(wizardBtn);
        wizardRow.activatable_widget = wizardBtn;
        layout.add(wizardRow);

        const makeSyncedEntry = (key, title) => {
            const row = new Adw.EntryRow({title, show_apply_button: true});
            row.text = settings.get_string(key);
            row.connect('apply', () => settings.set_string(key, row.text.trim()));
            trackSignal(settings.connect(`changed::${key}`, () => {
                const v = settings.get_string(key);
                if (row.text !== v) row.text = v;
            }));
            return row;
        };

        layout.add(makeSyncedEntry('center-app-url', 'Workspace 1 webapp URL (empty = none)'));
        layout.add(makeSyncedEntry('center-app-id', 'Workspace 1 webapp desktop ID (auto-managed)'));
        layout.add(makeSyncedEntry('workspace2-app-url', 'Workspace 2 webapp URL (empty = none)'));
        layout.add(makeSyncedEntry('workspace2-app-id', 'Workspace 2 webapp desktop ID (auto-managed)'));

        const hideIcons = new Adw.SwitchRow({
            title: 'Hide attached webapps from dock',
            subtitle: 'Keep BASE and PULSE desktop webapps off the Ubuntu Dock',
        });
        settings.bind('hide-attached-dock-icons', hideIcons, 'active', Gio.SettingsBindFlags.DEFAULT);
        layout.add(hideIcons);

        // PULSE News Desktop
        const pulseGroup = new Adw.PreferencesGroup({
            title: 'PULSE News Desktop',
            description: 'ZIP-driven Country, State, and Local news on Workspaces 1–3 plus five custom topic tabs on Workspace 4.',
        });
        page.add(pulseGroup);

        const formatPulseSummary = () => {
            if (!settings.get_boolean('pulse-configured'))
                return 'Not configured yet — click Configure PULSE to enter your ZIP code and five topics';
            const loc = [
                settings.get_string('pulse-city').trim(),
                settings.get_string('pulse-state').trim(),
                settings.get_string('pulse-country').trim(),
            ].filter(Boolean).join(', ');
            const zip = settings.get_string('pulse-zip').trim();
            let topics = [];
            try { topics = JSON.parse(settings.get_string('pulse-topics') || '[]').filter(Boolean); } catch (_) {}
            const locPart = loc ? `${loc}${zip ? ` (${zip})` : ''}` : (zip || 'Location set');
            const topicPart = topics.length ? `Topics: ${topics.join(', ')}` : 'No topics set';
            return `${locPart} • ${topicPart}`;
        };

        const pulseRow = new Adw.ActionRow({
            title: 'PULSE Bootstrap &amp; Feeds',
            subtitle: GLib.markup_escape_text(formatPulseSummary(), -1),
        });
        const pulseBtn = new Gtk.Button({label: 'Configure PULSE', valign: Gtk.Align.CENTER});
        pulseBtn.add_css_class('suggested-action');
        pulseBtn.connect('clicked', () => {
            try {
                const script = GLib.build_filenamev([this.path, 'pulse-bootstrap-helper.py']);
                Gio.Subprocess.new(['/usr/bin/python3', script, '--force'], Gio.SubprocessFlags.NONE);
            } catch (e) {
                console.error(`[JonathanDesktop] Failed to launch PULSE bootstrap: ${e.message}`);
            }
        });
        pulseRow.add_suffix(pulseBtn);
        pulseRow.activatable_widget = pulseBtn;
        pulseGroup.add(pulseRow);

        for (const k of ['pulse-configured', 'pulse-zip', 'pulse-city', 'pulse-state', 'pulse-country', 'pulse-topics']) {
            trackSignal(settings.connect(`changed::${k}`, () => {
                pulseRow.subtitle = GLib.markup_escape_text(formatPulseSummary(), -1);
            }));
        }

        // Prot03: BASE Workspaces 3 & 4
        const prot03Group = new Adw.PreferencesGroup({
            title: 'BASE Workspaces 3 &amp; 4 (prot03)',
            description: 'Optional BASE-only workspace features (initially disabled). Never alters BASE WS1/WS2 or Pulse.',
        });
        page.add(prot03Group);

        for (const [key, title, subtitle] of [
            [
                'chrome-workspace-enabled',
                'BASE Workspace 3: Dedicated Microsoft Edge',
                'Auto-start and pin persistent Microsoft Edge (Suno + Copilot) full-area on BASE Workspace 3',
            ],
            [
                'ws3-browser-open-copilot',
                'Auto-open Edge Copilot Sidebar on WS3',
                'Automatically opens the Microsoft Edge Copilot side pane (Ctrl+Shift+.) so Copilot can inspect the active page with you',
            ],
            [
                'ubuntu-classic-workspace-enabled',
                'BASE Workspace 4: Familiar Ubuntu Desktop',
                'Use unobstructed Ubuntu/GNOME desktop interaction on BASE Workspace 4',
            ],
            [
                'workspace-ui-visibility-enabled',
                'Hide J_OS Home Cards on BASE WS3 &amp; WS4',
                'Do not instantiate NOW PLAYING, NODE, CLIPBOARD, and SCRATCH on BASE WS3/WS4',
            ],
            [
                'chrome-dock-focus-enabled',
                'Dock Browser Click → Focus BASE Workspace 3',
                'Clicking the configured WS3 browser (Microsoft Edge) in Ubuntu Dock switches to BASE WS3 and focuses the existing window',
            ],
            [
                'chrome-auto-recover-crash',
                'Auto-recover BASE WS3 browser on crash',
                'Restores session if the WS3 browser crashes while respecting manual window closes',
            ],
            [
                'desktop-app-groups-enabled',
                'Desktop Application Groups (BASE Workspace 4 Only)',
                'Add customizable, named application shortcut groups on BASE WS4 without modifying other workspaces or GNOME launcher folders',
            ],
        ]) {
            const row = new Adw.SwitchRow({title, subtitle});
            settings.bind(key, row, 'active', Gio.SettingsBindFlags.DEFAULT);
            prot03Group.add(row);
        }

        prot03Group.add(spinRow(settings, 'chrome-workspace-index',
            'WS3 browser workspace index (0-based)', 'Default 2 = Ubuntu Workspace 3 (WS1/WS2 reserved)', 2, 3));
        prot03Group.add(spinRow(settings, 'ubuntu-classic-workspace-index',
            'Classic Ubuntu workspace index (0-based)', 'Default 3 = Ubuntu Workspace 4 (WS1/WS2 reserved)', 2, 3));

        // Keep WS3 and WS4 indices mutually exclusive in the UI
        let swappingWs = false;
        trackSignal(settings.connect('changed::chrome-workspace-index', () => {
            if (swappingWs) return;
            const c = settings.get_int('chrome-workspace-index');
            if (settings.get_int('ubuntu-classic-workspace-index') === c) {
                swappingWs = true;
                settings.set_int('ubuntu-classic-workspace-index', c === 2 ? 3 : 2);
                swappingWs = false;
            }
        }));
        trackSignal(settings.connect('changed::ubuntu-classic-workspace-index', () => {
            if (swappingWs) return;
            const u = settings.get_int('ubuntu-classic-workspace-index');
            if (settings.get_int('chrome-workspace-index') === u) {
                swappingWs = true;
                settings.set_int('chrome-workspace-index', u === 3 ? 2 : 3);
                swappingWs = false;
            }
        }));

        prot03Group.add(makeSyncedEntry('chrome-desktop-id', 'WS3 browser desktop ID (default: microsoft-edge.desktop)'));
        prot03Group.add(makeSyncedEntry('chrome-binary', 'WS3 browser binary path (default: /usr/bin/microsoft-edge-stable)'));
        prot03Group.add(makeSyncedEntry('ws3-browser-startup-url', 'WS3 startup URL (default: https://suno.com/@jomarham3577)'));

        // Memory & Desktop Isolation
        const resourceGroup = new Adw.PreferencesGroup({
            title: 'Memory &amp; Desktop Isolation',
            description: 'Reclaims cold RAM from inactive workspaces/desktops via live cgroup v2 memory.reclaim while keeping active audio &amp; video streaming uninterrupted.',
        });
        page.add(resourceGroup);

        for (const [key, title, subtitle] of [
            [
                'webapp-freeze-reclaim-enabled',
                'Media-guarded Live RAM Reclaim',
                'Reclaim cold RAM from inactive BASE WS1/WS2 webapps &amp; WS3 browser via cgroup v2 without freezing processes (instant exact resume; skips active audio/video)',
            ],
            [
                'pulse-close-on-desktop-switch-enabled',
                'Close Silent PULSE Windows on BASE Switch',
                'Closes non-media PULSE browsers when switching to BASE and restores scroll/tab when returning',
            ],
            [
                'overview-desktop-isolation-enabled',
                'Isolate Activities Overview &amp; Alt+Tab per Desktop',
                'Overview, workspace thumbnails, and Alt+Tab show only the active J_OS desktop (hides background media players from the other desktop)',
            ],
        ]) {
            const row = new Adw.SwitchRow({title, subtitle});
            settings.bind(key, row, 'active', Gio.SettingsBindFlags.DEFAULT);
            resourceGroup.add(row);
        }

        resourceGroup.add(spinRow(settings, 'webapp-freeze-grace-seconds',
            'Inactive workspace grace delay (seconds)',
            'Wait time after leaving a workspace before reclaiming cold RAM', 2, 300));

        // Prot04: Clock, Calendar & Google Calendar Synchronization
        const clockGroup = new Adw.PreferencesGroup({
            title: 'Clock, Calendar &amp; Google Calendar Sync (prot04)',
            description: 'Configure the bottom-right desktop Clock &amp; Calendar widget and sync Google Calendar via your Secret iCal Address (.ics) or optional OAuth 2.0 (stored in GNOME Keyring, never in source code).',
        });
        page.add(clockGroup);

        for (const [key, title, subtitle] of [
            ['clock-use-24h', 'Use 24-hour clock format', 'Display 00:00–23:59 instead of 12-hour AM/PM'],
            ['clock-show-seconds', 'Show seconds on desktop clock', 'Include seconds in the centered desktop time readout'],
            ['gcal-sync-enabled', 'Enable Google Calendar synchronization', 'Periodically sync selected Google Calendars when authorized'],
        ]) {
            const row = new Adw.SwitchRow({title, subtitle});
            settings.bind(key, row, 'active', Gio.SettingsBindFlags.DEFAULT);
            clockGroup.add(row);
        }

        clockGroup.add(spinRow(settings, 'gcal-sync-interval-minutes',
            'Google Calendar sync interval (minutes)',
            'Automatic background synchronization cadence when enabled', 5, 240));

        const formatGcalSummary = () => {
            const email = settings.get_string('gcal-account-email').trim();
            const status = settings.get_string('gcal-last-sync-status').trim() || 'Not connected';
            return email ? `Connected as ${email} • ${status}` : status;
        };

        const gcalRow = new Adw.ActionRow({
            title: 'Google Calendar Account &amp; Sync',
            subtitle: GLib.markup_escape_text(formatGcalSummary(), -1),
        });
        const gcalBtn = new Gtk.Button({label: 'Configure Google Sync', valign: Gtk.Align.CENTER});
        gcalBtn.add_css_class('suggested-action');
        gcalBtn.connect('clicked', () => {
            try {
                const script = GLib.build_filenamev([this.path, 'clock-calendar-helper.py']);
                Gio.Subprocess.new(['/usr/bin/python3', script, '--tab', 'gcal'], Gio.SubprocessFlags.NONE);
            } catch (e) {
                console.error(`[JonathanDesktop] Failed to open Google Calendar sync: ${e.message}`);
            }
        });
        gcalRow.add_suffix(gcalBtn);
        gcalRow.activatable_widget = gcalBtn;
        clockGroup.add(gcalRow);

        for (const k of ['gcal-account-email', 'gcal-last-sync-status', 'gcal-selected-calendars']) {
            trackSignal(settings.connect(`changed::${k}`, () => {
                gcalRow.subtitle = GLib.markup_escape_text(formatGcalSummary(), -1);
            }));
        }

        // Prot04: Desktop-Specific Application Behavior
        const scopeGroup = new Adw.PreferencesGroup({
            title: 'Desktop-Specific Application Behavior (prot04)',
            description: 'Optionally scope normal user application windows to the J_OS desktop (BASE or PULSE) where they were launched without terminating or altering any process.',
        });
        page.add(scopeGroup);

        const scopeToggle = new Adw.SwitchRow({
            title: 'Scope normal app windows to their assigned J_OS desktop',
            subtitle: 'Non-destructively minimizes/restores windows on BASE ↔ PULSE switch; sticky windows and dialogs stay exempt',
        });
        settings.bind('desktop-scoped-windows-enabled', scopeToggle, 'active', Gio.SettingsBindFlags.DEFAULT);
        scopeGroup.add(scopeToggle);

        scopeGroup.add(makeSyncedEntry('desktop-scope-exempt-apps', 'Exempt applications (comma-separated class or .desktop IDs)'));

        // Prot04: Control Center Quick Launchers
        const ccGroup = new Adw.PreferencesGroup({
            title: 'J_OS Control Center Tools',
            description: 'Launch native system inspection and control interfaces directly.',
        });
        page.add(ccGroup);

        for (const [title, subtitle, script, tab] of [
            ['Memory Manager', 'Grouped process tree, live RAM/Swap/PSI, and honest kernel cgroup v2 controls', 'memory-manager-helper.py', 'processes'],
            ['Network Manager', 'Active connections, per-cgroup nftables controls, listening ports &amp; Python servers', 'network-manager-helper.py', 'connections'],
            ['System Debugger', 'Safe journalctl search, systemd unit inspector &amp; guided diagnostics', 'system-debugger-helper.py', 'search'],
            ['Systemd Manager', 'Manage system (root via pkexec) and user systemd services, boot state &amp; logs', 'systemd-manager-helper.py', 'system'],
            ['Cron Manager', 'Create, edit, enable, disable &amp; delete cron jobs while preserving existing config', 'cron-manager-helper.py', 'user'],
            ['System Update', 'Refresh APT indexes, upgrade APT packages, repair DPKG &amp; refresh Snap packages', 'system-update-helper.py', 'overview'],
        ]) {
            const row = new Adw.ActionRow({title, subtitle});
            const btn = new Gtk.Button({label: 'Open', valign: Gtk.Align.CENTER});
            btn.connect('clicked', () => {
                try {
                    const p = GLib.build_filenamev([this.path, script]);
                    Gio.Subprocess.new(['/usr/bin/python3', p, '--tab', tab], Gio.SubprocessFlags.NONE);
                } catch (e) {
                    console.error(`[JonathanDesktop] Failed to launch ${script}: ${e.message}`);
                }
            });
            row.add_suffix(btn);
            row.activatable_widget = btn;
            ccGroup.add(row);
        }

        // Lock screen PIN
        const lockGroup = new Adw.PreferencesGroup({
            title: 'Lock Screen Widget Security',
            description: 'Set a PIN (digits or printable ASCII up to 64 chars) to reveal individual locked widgets on the lock screen.',
        });
        page.add(lockGroup);

        const pinStatus = new Adw.ActionRow({
            title: 'PIN Status',
            subtitle: settings.get_string('lockscreen-pin-hash') ? 'PIN is configured' : 'No PIN set (widgets stay locked)',
        });
        const clearPinBtn = new Gtk.Button({label: 'Clear PIN', valign: Gtk.Align.CENTER});
        clearPinBtn.add_css_class('destructive-action');
        clearPinBtn.sensitive = Boolean(settings.get_string('lockscreen-pin-hash'));
        const syncPinStatus = () => {
            const hasPin = Boolean(settings.get_string('lockscreen-pin-hash'));
            pinStatus.subtitle = hasPin ? 'PIN is configured' : 'No PIN set (widgets stay locked)';
            clearPinBtn.sensitive = hasPin;
        };
        trackSignal(settings.connect('changed::lockscreen-pin-hash', syncPinStatus));

        clearPinBtn.connect('clicked', () => {
            settings.set_string('lockscreen-pin-hash', '');
        });
        pinStatus.add_suffix(clearPinBtn);
        lockGroup.add(pinStatus);

        const pinEntry = new Adw.PasswordEntryRow({
            title: 'Set / Change Widget PIN (press Enter or Apply)',
            show_apply_button: true,
        });
        pinEntry.connect('apply', () => {
            const raw = pinEntry.text.trim();
            if (!raw) return;
            if (raw.length > MAX_PIN_LEN || !/^[\x20-\x7e]+$/.test(raw)) {
                pinStatus.subtitle = `Invalid PIN — use 1–${MAX_PIN_LEN} printable ASCII characters`;
                return;
            }
            settings.set_string('lockscreen-pin-hash', hashPin(raw));
            pinEntry.text = '';
            pinStatus.subtitle = 'PIN saved and active';
            clearPinBtn.sensitive = true;
        });
        lockGroup.add(pinEntry);

        // Theme colors
        const themeGroup = new Adw.PreferencesGroup({title: 'Desktop Theme Colors'});
        page.add(themeGroup);
        themeGroup.add(colorRow(settings, 'theme-vitals-bg', 'Vitals bar color', 'Background of the bottom vitals bar and gear button', trackSignal));
        themeGroup.add(colorRow(settings, 'theme-widget-bg', 'Widgets color', 'Background fill of J_OS desktop cards', trackSignal));
        themeGroup.add(colorRow(settings, 'theme-webapp-color', 'Attached webapps color', 'Frame accent color around attached Workspace 1 and 2 webapps', trackSignal));
        themeGroup.add(colorRow(settings, 'theme-text-color', 'J_OS text color', 'Primary text color inside J_OS widgets and vitals', trackSignal));
        themeGroup.add(colorRow(settings, 'theme-accent-color', 'J_OS accent color', 'Titles, active chips, sliders, and sparklines', trackSignal));

        // Behaviour
        const behaviour = new Adw.PreferencesGroup({title: 'Behaviour'});
        page.add(behaviour);
        behaviour.add(spinRow(settings, 'clipboard-limit', 'Clipboard slots', null, 1, 20));
        behaviour.add(spinRow(settings, 'node-max-priority', 'Node log level',
            '3 = errors only, 4 = warnings, 6 = everything', 0, 7));

        window.add(page);
    }
}
