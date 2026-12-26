// Bottom-center J_OS Control Center desktop widget (prot05).
//
// Sits in `layout.slots.controlCenter` (preserving the exact bottom anchor,
// horizontal column alignment, and bottom band bounds — never touching cards
// above or the clock/switcher on either side) with three rows of three tools:
//
//   Row 1: Memory Manager  | Network Manager | System Debugger
//   Row 2: Systemd Manager | Cron Manager    | System Update
//   Row 3: CPU & Power     | Security Vault  | Hardware Inspector
//
// Mounted on J_OS's desktop background surface (`_surface`) so it falls cleanly
// behind application windows. Each button supports left-click launch and a
// right-click quick-action context menu.

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {hbox, vbox} from './common.js';

const TOOL_ROWS = [
    // Row 1 — Existing Controls
    [
        {
            id: 'memory',
            label: 'Memory Manager',
            icon: 'utilities-system-monitor-symbolic',
            menuActions: [
                {label: 'Open Process & Memory Tree', arg: 'processes'},
                {label: 'Open Kernel Memory & Cgroup Controls', arg: 'kernel'},
            ],
        },
        {
            id: 'network',
            label: 'Network Manager',
            icon: 'network-wired-symbolic',
            menuActions: [
                {label: 'Open Active Process Connections', arg: 'connections'},
                {label: 'Open Listening Ports & Firewall', arg: 'ports'},
                {label: 'Open Python Server Manager', arg: 'servers'},
            ],
        },
        {
            id: 'debugger',
            label: 'System Debugger',
            icon: 'utilities-terminal-symbolic',
            menuActions: [
                {label: 'Open Journal Log Search', arg: 'search'},
                {label: 'Open Guided Interactive Diagnostics', arg: 'diagnostics'},
                {label: 'Open Service Inspector', arg: 'services'},
            ],
        },
    ],
    // Row 2 — New Controls (prot05)
    [
        {
            id: 'systemd',
            label: 'Systemd Manager',
            icon: 'system-run-symbolic',
            menuActions: [
                {label: 'Open System Services (root)', arg: 'system'},
                {label: 'Open User Services', arg: 'user'},
                {label: 'Show Failed Services', arg: 'failed'},
            ],
        },
        {
            id: 'cron',
            label: 'Cron Manager',
            icon: 'alarm-symbolic',
            menuActions: [
                {label: 'Open User Crontab', arg: 'user'},
                {label: 'Open System & Root Cron', arg: 'system'},
                {label: 'Create New Cron Job…', arg: 'new'},
            ],
        },
        {
            id: 'update',
            label: 'System Update',
            icon: 'software-update-available-symbolic',
            menuActions: [
                {label: 'Open System Update Center', arg: 'overview'},
                {label: 'Check for Updates Now', arg: 'check'},
                {label: 'View Snap Packages', arg: 'snap'},
            ],
        },
    ],
    // Row 3 — Hardware, Security & Extensible Slot (prot05)
    [
        {
            id: 'cpu',
            label: 'CPU & Power',
            icon: 'speedometer-symbolic',
            menuActions: [
                {label: 'Open Per-Core Frequencies', arg: 'cores'},
                {label: 'Open Governors & Power Profiles', arg: 'profiles'},
            ],
        },
        {
            id: 'vault',
            label: 'Security Vault',
            icon: 'security-high-symbolic',
            menuActions: [
                {label: 'Open Vault Folders (DirKrypt)', arg: 'vault'},
                {label: 'Open File Locker (KryptLock .krypt)', arg: 'kryptlock'},
                {label: 'Open PassSave Vault', arg: 'passsave'},
            ],
        },
        {
            id: 'hardware',
            label: 'Hardware Inspector',
            icon: 'computer-symbolic',
            menuActions: [
                {label: 'Open System Health Report', arg: 'system'},
                {label: 'Open Hardware Tree & SMART', arg: 'hardware'},
                {label: 'Open Core Firmware / BIOS / EFI', arg: 'firmware'},
                {label: 'Open Network HW Capabilities', arg: 'network'},
            ],
        },
    ],
];

export class ControlCenterWidget {
    /**
     * @param {object} opts
     * @param {(toolId: string, tab?: string) => void} opts.onOpenTool
     */
    constructor({onOpenTool}) {
        this._onOpenTool = onOpenTool;
        this._theme = null;
        this._buttons = [];
        this._rows = [];
        this._menu = null;
        this._menuManager = null;
        this._actorDestroyed = false;
        this._destroyed = false;

        this.actor = vbox({
            style_class: 'jos-card jos-control-center',
            reactive: true,
            clip_to_allocation: true,
            accessible_name: 'J_OS Control Center',
        });
        this.actor.connect('destroy', () => {
            this._actorDestroyed = true;
            this._destroyMenu();
        });

        // Three evenly split rows inside the bottom-center Control Center band
        this._gridBox = new St.Widget({
            layout_manager: new Clutter.BoxLayout({
                orientation: Clutter.Orientation.VERTICAL,
                homogeneous: true,
                spacing: 3,
            }),
            style_class: 'jos-cc-grid',
            x_expand: true,
            y_expand: true,
        });

        for (const rowTools of TOOL_ROWS) {
            const row = new St.Widget({
                layout_manager: new Clutter.BoxLayout({
                    orientation: Clutter.Orientation.HORIZONTAL,
                    homogeneous: true,
                    spacing: 6,
                }),
                style_class: 'jos-cc-row',
                x_expand: true,
                y_expand: true,
            });

            for (const tool of rowTools) {
                const inner = hbox({
                    style_class: 'jos-cc-btn-inner',
                    x_align: Clutter.ActorAlign.CENTER,
                    y_align: Clutter.ActorAlign.CENTER,
                    x_expand: true,
                });
                const icon = new St.Icon({
                    icon_name: tool.icon,
                    icon_size: 13,
                    style_class: 'jos-cc-icon',
                });
                const lbl = new St.Label({
                    text: tool.label,
                    style_class: 'jos-cc-label',
                    y_align: Clutter.ActorAlign.CENTER,
                });
                lbl.clutter_text.ellipsize = Pango.EllipsizeMode.END;
                inner.add_child(icon);
                inner.add_child(lbl);

                const btn = new St.Button({
                    child: inner,
                    style_class: tool.isTemplate
                        ? 'jos-button jos-cc-btn jos-cc-btn-template'
                        : 'jos-button jos-cc-btn',
                    reactive: true,
                    can_focus: true,
                    track_hover: true,
                    x_expand: true,
                    y_expand: true,
                    accessible_name: tool.label,
                });
                btn.connect('button-press-event', (_a, event) => {
                    if (event.get_button() === 3) {
                        this._openToolMenu(btn, tool);
                        return Clutter.EVENT_STOP;
                    }
                    return Clutter.EVENT_PROPAGATE;
                });
                btn.connect('clicked', () => this._onOpenTool?.(tool.id));
                row.add_child(btn);
                this._buttons.push({tool, btn, icon, lbl});
            }

            this._gridBox.add_child(row);
            this._rows.push(row);
        }

        this.actor.add_child(this._gridBox);
    }

    _openToolMenu(anchorBtn, tool) {
        if (this._destroyed || this._actorDestroyed) return;
        this._destroyMenu();
        this._menu = new PopupMenu.PopupMenu(anchorBtn, 0.5, St.Side.BOTTOM);
        this._menu.actor.add_style_class_name('jos-gear-menu');
        Main.uiGroup.add_child(this._menu.actor);
        this._menuManager = new PopupMenu.PopupMenuManager(anchorBtn);
        this._menuManager.addMenu(this._menu);

        const hdr = new PopupMenu.PopupMenuItem(tool.label.toUpperCase(), {reactive: false, can_focus: false});
        hdr.label.add_style_class_name('jos-menu-header');
        if (this._theme) hdr.label.set_style(`color: ${this._theme.accentColor};`);
        this._menu.addMenuItem(hdr);
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        for (const act of tool.menuActions) {
            this._menu.addAction(act.label, () => this._onOpenTool?.(tool.id, act.arg));
        }
        const menuRef = this._menu;
        this._menu.connect('open-state-changed', (_m, isOpen) => {
            if (!isOpen && this._menu === menuRef)
                this._destroyMenu(false);
        });
        this._menu.open(true);
    }

    _destroyMenu(immediate = false) {
        const menu = this._menu;
        this._menu = null;
        this._menuManager = null;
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

    applyTheme(theme) {
        if (!theme || this._destroyed || this._actorDestroyed) return;
        this._theme = theme;
        this.actor.set_style(
            `background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`
        );
        for (const {btn, icon, lbl} of this._buttons) {
            btn.set_style(`border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
            icon.set_style(`color: ${theme.accentColor};`);
            lbl.set_style(`color: ${theme.textColor};`);
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._destroyMenu(true);
        this._buttons = [];
        this._rows = [];
        if (!this._actorDestroyed && this.actor) {
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
