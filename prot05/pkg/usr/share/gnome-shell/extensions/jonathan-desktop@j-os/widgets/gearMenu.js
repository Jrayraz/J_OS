// Bottom-right Gear button + J_OS Desktop Settings popup menu.
// Sits in the corner square where the fixed right dock meets the vitals rail.

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as ModalDialog from 'resource:///org/gnome/shell/ui/modalDialog.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {VITALS_HEIGHT} from './vitals.js';
import {listSnapshots, saveSnapshot, loadSnapshot, resetDesktop} from '../lib/snapshots.js';

function openSaveSnapshotDialog(settings) {
    const dialog = new ModalDialog.ModalDialog({styleClass: 'jos-modal'});
    const box = new St.BoxLayout({orientation: Clutter.Orientation.VERTICAL, style_class: 'jos-modal-box'});
    box.add_child(new St.Label({text: 'Save Desktop Snapshot', style_class: 'jos-modal-title'}));
    box.add_child(new St.Label({
        text: 'Saves all J_OS widgets, attached webapps, theme colors, dock, and workspace settings.',
        style_class: 'jos-muted',
    }));
    const defaultName = `snapshot-${GLib.DateTime.new_now_local().format('%Y%m%d-%H%M')}`;
    const entry = new St.Entry({
        text: defaultName,
        hint_text: 'Snapshot name',
        can_focus: true,
        style_class: 'jos-modal-entry',
    });
    box.add_child(entry);
    dialog.contentLayout.add_child(box);

    const doSave = () => {
        try {
            const res = saveSnapshot(settings, entry.get_text());
            Main.notify('J_OS Desktop', `Saved snapshot "${res.name}"`);
        } catch (e) {
            Main.notify('J_OS Desktop', `Save failed: ${e.message}`);
        } finally {
            dialog.close();
        }
    };

    entry.clutter_text.connect('activate', doSave);
    dialog.setButtons([
        {label: 'Cancel', action: () => dialog.close(), key: Clutter.KEY_Escape},
        {label: 'Save Snapshot', action: doSave, default: true},
    ]);
    dialog.open();
    entry.grab_key_focus();
}

function openResetDialog(settings) {
    const dialog = new ModalDialog.ModalDialog({styleClass: 'jos-modal'});
    const box = new St.BoxLayout({orientation: Clutter.Orientation.VERTICAL, style_class: 'jos-modal-box'});
    box.add_child(new St.Label({text: 'Reset J_OS Desktop?', style_class: 'jos-modal-title'}));
    box.add_child(new St.Label({
        text: 'Restores all J_OS settings, theme colors, layout, and attached webapps to defaults. Saved snapshots are kept.',
        style_class: 'jos-muted',
    }));
    dialog.contentLayout.add_child(box);
    dialog.setButtons([
        {label: 'Cancel', action: () => dialog.close(), key: Clutter.KEY_Escape},
        {
            label: 'Reset Desktop',
            action: () => {
                try {
                    resetDesktop(settings);
                    Main.notify('J_OS Desktop', 'Desktop settings reset to defaults');
                } catch (e) {
                    Main.notify('J_OS Desktop', `Reset failed: ${e.message}`);
                } finally {
                    dialog.close();
                }
            },
        },
    ]);
    dialog.open();
}

export class GearMenuButton {
    constructor({
        settings,
        onOpenSettings,
        onOpenManager,
        onOpenWizard,
        onOpenPulseWizard,
        onOpenClock,
        onOpenControlTool,
    }) {
        this._settings = settings;
        this._onOpenSettings = onOpenSettings;
        this._onOpenManager = onOpenManager;
        this._onOpenWizard = onOpenWizard;
        this._onOpenPulseWizard = onOpenPulseWizard;
        this._onOpenClock = onOpenClock;
        this._onOpenControlTool = onOpenControlTool;
        this._destroyed = false;
        this._actorDestroyed = false;
        this._theme = null;

        this._icon = new St.Icon({
            icon_name: 'emblem-system-symbolic',
            icon_size: 24,
            style_class: 'jos-gear-icon',
        });
        this.actor = new St.Button({
            child: this._icon,
            style_class: 'jos-gear-button',
            reactive: true,
            can_focus: true,
            track_hover: true,
            accessible_name: 'J_OS Desktop Settings Menu',
        });
        this.actor.connect('destroy', () => {
            this._actorDestroyed = true;
            this._destroyMenu();
        });

        Main.layoutManager.addChrome(this.actor, {trackFullscreen: true});

        this._menu = new PopupMenu.PopupMenu(this.actor, 1.0, St.Side.BOTTOM);
        this._menu.actor.add_style_class_name('jos-gear-menu');
        this._menu.actor.hide();
        Main.uiGroup.add_child(this._menu.actor);
        this._menuManager = new PopupMenu.PopupMenuManager(this.actor);
        this._menuManager.addMenu(this._menu);

        this.actor.connect('clicked', () => {
            if (!this._menu.isOpen) this._populateMenu();
            this._menu.toggle();
        });

        this.relayout();
    }

    applyTheme(theme) {
        if (!theme || this._destroyed || this._actorDestroyed || !this.actor) return;
        this._theme = theme;
        this.actor.set_style(
            `background-color: ${theme.vitalsBg}; border-top-color: ${theme.accentBorder}; border-left-color: ${theme.accentBorder}; color: ${theme.accentColor};`);
        this._icon.set_style(`color: ${theme.accentColor};`);
    }

    closeMenu() {
        try { this._menu?.close(false); } catch (_) {}
    }

    relayout() {
        if (this._destroyed || this._actorDestroyed || !this.actor) return;
        const m = Main.layoutManager.primaryMonitor;
        const primaryIdx = Main.layoutManager.primaryIndex;
        if (!m || primaryIdx < 0) return;
        const work = Main.layoutManager.getWorkAreaForMonitor(primaryIdx);
        if (!work) return;
        const rightGap = (m.x + m.width) - (work.x + work.width);
        let x, w;
        if (rightGap >= 36) {
            x = work.x + work.width;
            w = rightGap;
        } else {
            w = VITALS_HEIGHT;
            x = work.x + work.width - w;
        }
        const y = m.y + m.height - VITALS_HEIGHT;
        if (this.actor.x !== x || this.actor.y !== y) this.actor.set_position(x, y);
        if (this.actor.width !== w || this.actor.height !== VITALS_HEIGHT) this.actor.set_size(w, VITALS_HEIGHT);
    }

    _populateMenu() {
        this._menu.removeAll();

        const header = new PopupMenu.PopupMenuItem('J_OS DESKTOP MENU', {reactive: false, can_focus: false});
        header.label.add_style_class_name('jos-menu-header');
        if (this._theme) header.label.set_style(`color: ${this._theme.accentColor};`);
        this._menu.addMenuItem(header);
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        // a. Save Desktop Snapshot
        this._menu.addAction('Save Desktop Snapshot…', () => {
            openSaveSnapshotDialog(this._settings);
        });

        // b. Load Desktop Snapshot (submenu)
        const loadSub = new PopupMenu.PopupSubMenuMenuItem('Load Desktop Snapshot');
        const snaps = listSnapshots();
        if (!snaps.length) {
            loadSub.menu.addMenuItem(new PopupMenu.PopupMenuItem('No snapshots saved yet', {reactive: false}));
        } else {
            for (const snap of snaps) {
                loadSub.menu.addAction(snap.name, () => {
                    try {
                        const ok = loadSnapshot(this._settings, snap.file);
                        Main.notify('J_OS Desktop', ok ? `Loaded snapshot "${snap.name}"` : `Failed to load "${snap.name}"`);
                    } catch (e) {
                        Main.notify('J_OS Desktop', `Failed to load "${snap.name}": ${e.message}`);
                    }
                });
            }
        }
        this._menu.addMenuItem(loadSub);

        // c. Manage Desktop Snapshots
        this._menu.addAction('Manage Desktop Snapshots…', () => {
            this._onOpenManager?.('snapshots');
        });

        // d. Configure Desktop Theme
        this._menu.addAction('Configure Desktop Theme…', () => {
            this._onOpenManager?.('theme');
        });

        // Webapp Setup Wizard (BASE)
        this._menu.addAction('BASE Webapp Setup Wizard…', () => {
            this._onOpenWizard?.();
        });

        // PULSE News Desktop Setup
        this._menu.addAction('PULSE News Desktop Setup…', () => {
            this._onOpenPulseWizard?.();
        });

        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        // Prot04: Clock, Alarm, Google Calendar Sync & Control Center
        this._menu.addAction('Alarm Clock…', () => {
            this._onOpenClock?.('alarm');
        });
        this._menu.addAction('Google Calendar Sync…', () => {
            this._onOpenClock?.('gcal');
        });
        this._menu.addAction('Clock & Calendar…', () => {
            this._onOpenClock?.('clock');
        });

        const ccSub = new PopupMenu.PopupSubMenuMenuItem('J_OS Control Center');
        ccSub.menu.addAction('Memory Manager…', () => this._onOpenControlTool?.('memory', 'processes'));
        ccSub.menu.addAction('Network Manager…', () => this._onOpenControlTool?.('network', 'connections'));
        ccSub.menu.addAction('System Debugger…', () => this._onOpenControlTool?.('debugger', 'search'));
        ccSub.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        ccSub.menu.addAction('Systemd Manager…', () => this._onOpenControlTool?.('systemd', 'system'));
        ccSub.menu.addAction('Cron Manager…', () => this._onOpenControlTool?.('cron', 'user'));
        ccSub.menu.addAction('System Update…', () => this._onOpenControlTool?.('update', 'overview'));
        ccSub.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        ccSub.menu.addAction('CPU & Power Tuner…', () => this._onOpenControlTool?.('cpu', 'cores'));
        ccSub.menu.addAction('Security Vault…', () => this._onOpenControlTool?.('vault', 'vault'));
        ccSub.menu.addAction('Hardware Inspector…', () => this._onOpenControlTool?.('hardware', 'system'));
        this._menu.addMenuItem(ccSub);

        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        // e. J_OS Desktop Settings
        this._menu.addAction('J_OS Desktop Settings', () => {
            this._onOpenSettings?.();
        });

        // f. Reset J_OS Desktop
        this._menu.addAction('Reset J_OS Desktop…', () => {
            openResetDialog(this._settings);
        });
    }

    _destroyMenu() {
        try { this._menu?.close(false); } catch (_) {}
        try { this._menu?.destroy(); } catch (_) {}
        this._menu = null;
        this._menuManager = null;
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._destroyMenu();
        if (!this._actorDestroyed && this.actor) {
            try { Main.layoutManager.removeChrome(this.actor); } catch (_) {}
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
