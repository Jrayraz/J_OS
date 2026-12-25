import Adw from 'gi://Adw';
import Gdk from 'gi://Gdk';
import Gtk from 'gi://Gtk';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import {ExtensionPreferences} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

const PIN_SALT = 'j-os-lock-v1:';

function hashPin(pin) {
    const clean = String(pin ?? '').trim();
    if (!clean) return '';
    const cs = GLib.Checksum.new(GLib.ChecksumType.SHA256);
    cs.update(new TextEncoder().encode(`${PIN_SALT}${clean}`));
    return `sha256:${cs.get_string()}`;
}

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

function colorRow(settings, key, title, subtitle) {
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
    settings.connect(`changed::${key}`, () => {
        const next = new Gdk.RGBA();
        if (next.parse(settings.get_string(key))) {
            syncing = true;
            btn.set_rgba(next);
            syncing = false;
        }
    });
    row.add_suffix(btn);
    row.activatable_widget = btn;
    return row;
}

export default class JonathanDesktopPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        const settings = this.getSettings();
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
            settings.connect(`changed::${key}`, () => {
                const v = settings.get_string(key);
                if (row.text !== v) row.text = v;
            });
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
            settings.connect(`changed::${k}`, () => {
                pulseRow.subtitle = GLib.markup_escape_text(formatPulseSummary(), -1);
            });
        }

        // Lock screen PIN
        const lockGroup = new Adw.PreferencesGroup({
            title: 'Lock Screen Widget Security',
            description: 'Set a PIN to reveal individual locked widgets on the lock screen.',
        });
        page.add(lockGroup);

        const pinStatus = new Adw.ActionRow({
            title: 'PIN Status',
            subtitle: settings.get_string('lockscreen-pin-hash') ? 'PIN is configured' : 'No PIN set (widgets stay locked)',
        });
        const clearPinBtn = new Gtk.Button({label: 'Clear PIN', valign: Gtk.Align.CENTER});
        clearPinBtn.add_css_class('destructive-action');
        clearPinBtn.sensitive = Boolean(settings.get_string('lockscreen-pin-hash'));
        clearPinBtn.connect('clicked', () => {
            settings.set_string('lockscreen-pin-hash', '');
            pinStatus.subtitle = 'No PIN set (widgets stay locked)';
            clearPinBtn.sensitive = false;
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
            settings.set_string('lockscreen-pin-hash', hashPin(raw));
            pinEntry.text = '';
            pinStatus.subtitle = 'PIN saved and active';
            clearPinBtn.sensitive = true;
        });
        lockGroup.add(pinEntry);

        // Theme colors
        const themeGroup = new Adw.PreferencesGroup({title: 'Desktop Theme Colors'});
        page.add(themeGroup);
        themeGroup.add(colorRow(settings, 'theme-vitals-bg', 'Vitals bar color', 'Background of the bottom vitals bar and gear button'));
        themeGroup.add(colorRow(settings, 'theme-widget-bg', 'Widgets color', 'Background fill of J_OS desktop cards'));
        themeGroup.add(colorRow(settings, 'theme-webapp-color', 'Attached webapps color', 'Frame accent color around attached Workspace 1 and 2 webapps'));
        themeGroup.add(colorRow(settings, 'theme-text-color', 'J_OS text color', 'Primary text color inside J_OS widgets and vitals'));
        themeGroup.add(colorRow(settings, 'theme-accent-color', 'J_OS accent color', 'Titles, active chips, sliders, and sparklines'));

        // Behaviour
        const behaviour = new Adw.PreferencesGroup({title: 'Behaviour'});
        page.add(behaviour);
        behaviour.add(spinRow(settings, 'clipboard-limit', 'Clipboard slots', null, 1, 20));
        behaviour.add(spinRow(settings, 'node-max-priority', 'Node log level',
            '3 = errors only, 4 = warnings, 6 = everything', 0, 7));

        window.add(page);
    }
}
