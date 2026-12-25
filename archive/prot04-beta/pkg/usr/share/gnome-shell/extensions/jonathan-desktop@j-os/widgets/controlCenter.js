// Bottom-center J_OS Control Center desktop widget (prot04 — Section 3).
//
// Mounted on the J_OS desktop background surface (`_surface`) symmetrically
// between Desktop Selection (bottom-left) and Clock & Calendar (bottom-right),
// falling cleanly behind application windows.
//
// Provides three primary tools, each with left-click launch and right-click
// context menu:
//   1. Memory Manager
//   2. Network Manager
//   3. System Debugger

import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {hbox, vbox} from './common.js';

const TOOLS = [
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
        ],
    },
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
        this._menu = null;
        this._menuManager = null;
        this._actorDestroyed = false;
        this._destroyed = false;

        this.actor = vbox({
            style_class: 'jos-card jos-control-center',
            reactive: true,
            clip_to_allocation: true,
        });
        this.actor.connect('destroy', () => {
            this._actorDestroyed = true;
            this._destroyMenu();
        });

        this._headerLbl = new St.Label({
            text: 'CONTROL CENTER://',
            style_class: 'jos-cc-title',
            x_align: Clutter.ActorAlign.CENTER,
        });
        this.actor.add_child(this._headerLbl);

        this._row = new St.Widget({
            layout_manager: new Clutter.BoxLayout({
                orientation: Clutter.Orientation.HORIZONTAL,
                homogeneous: true,
                spacing: 10,
            }),
            style_class: 'jos-cc-row',
            x_expand: true,
            y_expand: true,
        });

        for (const tool of TOOLS) {
            const inner = hbox({
                style_class: 'jos-cc-btn-inner',
                x_align: Clutter.ActorAlign.CENTER,
                y_align: Clutter.ActorAlign.CENTER,
                x_expand: true,
            });
            const icon = new St.Icon({icon_name: tool.icon, icon_size: 16, style_class: 'jos-cc-icon'});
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
                style_class: 'jos-button jos-cc-btn',
                reactive: true,
                can_focus: true,
                track_hover: true,
                x_expand: true,
                y_expand: true,
            });
            btn.connect('button-press-event', (_a, event) => {
                if (event.get_button() === 3) {
                    this._openToolMenu(btn, tool);
                    return Clutter.EVENT_STOP;
                }
                return Clutter.EVENT_PROPAGATE;
            });
            btn.connect('clicked', () => this._onOpenTool?.(tool.id));
            this._row.add_child(btn);
            this._buttons.push({tool, btn, icon, lbl});
        }

        this.actor.add_child(this._row);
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
        this._menu.open(true);
    }

    _destroyMenu() {
        try { this._menu?.close(false); } catch (_) {}
        try { this._menu?.destroy(); } catch (_) {}
        this._menu = null;
        this._menuManager = null;
    }

    applyTheme(theme) {
        if (!theme || this._destroyed || this._actorDestroyed) return;
        this._theme = theme;
        this.actor.set_style(
            `background-color: ${theme.widgetBg}; border-color: ${theme.accentBorder}; color: ${theme.textColor};`
        );
        this._headerLbl.set_style(`color: ${theme.accentMuted};`);
        for (const {btn, icon, lbl} of this._buttons) {
            btn.set_style(`border-color: ${theme.accentBorder}; color: ${theme.textColor};`);
            icon.set_style(`color: ${theme.accentColor};`);
            lbl.set_style(`color: ${theme.textColor};`);
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._destroyMenu();
        this._buttons = [];
        if (!this._actorDestroyed && this.actor) {
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
