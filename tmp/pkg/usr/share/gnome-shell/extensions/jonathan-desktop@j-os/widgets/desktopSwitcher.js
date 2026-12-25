// Bottom-left Desktop Selection switcher widget.
//
// Sits in the bottom-left corner in exact horizontal symmetry with the left-column
// widgets (NOW PLAYING:// and NODE://) above it.
//
// Mounted as always-on-top GNOME Shell chrome (`affectsStruts: false`,
// `trackFullscreen: true`) so its buttons remain visible and clickable even when
// BASE Workspace 3's full-area Google Chrome or BASE Workspace 4's windows occupy
// the lower-left region of the screen.
//
// Displays four static, uniform-width buttons inside a themed J_OS card frame:
//   BASE selected  -> |BASE| |2| |3| |4|
//   PULSE selected -> |1| |PULSE| |3| |4|
//
// Desktops 3 and 4 currently link to the BASE desktop layout until designed.
// Desktops are completely independent of Ubuntu's 4 GNOME workspaces.

import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as ModalDialog from 'resource:///org/gnome/shell/ui/modalDialog.js';

import {button} from './common.js';

const DESKTOPS = [
    {slot: 1, id: 'base', activeLabel: 'BASE', inactiveLabel: '1', target: 'base'},
    {slot: 2, id: 'pulse', activeLabel: 'PULSE', inactiveLabel: '2', target: 'pulse'},
    {slot: 3, id: 'desk3', activeLabel: '3', inactiveLabel: '3', target: 'base'},
    {slot: 4, id: 'desk4', activeLabel: '4', inactiveLabel: '4', target: 'base'},
];

let _activeErrorDialog = null;

/**
 * Show an error modal with a one-click Copy Error button if desktop switching fails.
 */
export function showDesktopSwitchError(title, err) {
    if (_activeErrorDialog) {
        try { _activeErrorDialog.close(); } catch (_) {}
        _activeErrorDialog = null;
    }
    const details = err?.stack
        ? `${err.message ?? err}\n\n${err.stack}`
        : String(err?.message ?? err ?? 'Unknown desktop switch error');
    const dialog = new ModalDialog.ModalDialog({styleClass: 'jos-modal'});
    _activeErrorDialog = dialog;
    dialog.connect('closed', () => {
        if (_activeErrorDialog === dialog) _activeErrorDialog = null;
    });
    const box = new St.BoxLayout({
        orientation: Clutter.Orientation.VERTICAL,
        style_class: 'jos-modal-box',
    });
    box.add_child(new St.Label({
        text: title || 'J_OS Desktop Switch Error',
        style_class: 'jos-modal-title',
    }));
    const errLabel = new St.Label({
        text: details,
        style_class: 'jos-error-text',
    });
    errLabel.clutter_text.line_wrap = true;
    errLabel.clutter_text.line_wrap_mode = Pango.WrapMode.WORD_CHAR;
    const scroll = new St.ScrollView({
        hscrollbar_policy: St.PolicyType.NEVER,
        vscrollbar_policy: St.PolicyType.AUTOMATIC,
        style_class: 'jos-error-scroll',
    });
    scroll.set_child(errLabel);
    box.add_child(scroll);
    dialog.contentLayout.add_child(box);

    dialog.setButtons([
        {
            label: 'Copy Error',
            action: () => {
                St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, details);
            },
        },
        {
            label: 'Close',
            action: () => dialog.close(),
            key: Clutter.KEY_Escape,
            default: true,
        },
    ]);
    dialog.open();
}

export class DesktopSwitcherWidget {
    constructor({activeDesktop = 'base', onSelectDesktop}) {
        this._active = activeDesktop === 'pulse' ? 'pulse' : 'base';
        this._onSelectDesktop = onSelectDesktop;
        this._theme = null;
        this._buttons = [];
        this._actorDestroyed = false;
        this._destroyed = false;

        this.actor = new St.BoxLayout({
            orientation: Clutter.Orientation.HORIZONTAL,
            style_class: 'jos-card jos-desktop-switcher',
            reactive: true,
        });
        this.actor.connect('destroy', () => {
            this._actorDestroyed = true;
        });

        // Homogeneous row keeps all 4 buttons identically sized and static when
        // switching between |BASE| |2| |3| |4| and |1| |PULSE| |3| |4|.
        this._row = new St.Widget({
            layout_manager: new Clutter.BoxLayout({
                orientation: Clutter.Orientation.HORIZONTAL,
                homogeneous: true,
                spacing: 8,
            }),
            style_class: 'jos-desktop-switcher-row',
            x_expand: true,
            y_expand: true,
        });

        for (const desk of DESKTOPS) {
            const btn = button(
                desk.inactiveLabel,
                () => this._onSelectDesktop?.(desk.target, desk.slot),
                'jos-desktop-btn',
                {align: 'center', x_expand: true, y_expand: true}
            );
            btn.josLabel.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
            this._row.add_child(btn);
            this._buttons.push({desk, btn});
        }

        this.actor.add_child(this._row);

        // Mount as always-on-top Shell chrome without reserving struts so it floats
        // above normal windows (e.g. BASE WS3 Chrome) and stays clickable.
        Main.layoutManager.addChrome(this.actor, {
            affectsStruts: false,
            trackFullscreen: true,
        });

        this.setActiveDesktop(this._active);
    }

    relayout(rect) {
        if (this._destroyed || this._actorDestroyed || !this.actor || !rect) return;
        if (this.actor.x !== rect.x || this.actor.y !== rect.y)
            this.actor.set_position(rect.x, rect.y);
        if (this.actor.width !== rect.width || this.actor.height !== rect.height)
            this.actor.set_size(rect.width, rect.height);
    }

    setActiveDesktop(desktopId) {
        this._active = desktopId === 'pulse' ? 'pulse' : 'base';
        if (this._destroyed || this._actorDestroyed) return;
        for (const {desk, btn} of this._buttons) {
            const isActive = desk.id === this._active;
            btn.josLabel.text = isActive ? desk.activeLabel : desk.inactiveLabel;
            btn.style_class = isActive
                ? 'jos-button jos-desktop-btn jos-desktop-btn-active'
                : 'jos-button jos-desktop-btn';
        }
        this._applyButtonTheme();
    }

    applyTheme(theme) {
        if (!theme || this._destroyed || this._actorDestroyed) return;
        this._theme = theme;
        this.actor.set_style(
            `background-color: ${theme.widgetBg}; border: 2px solid ${theme.widgetGlowBorder}; box-shadow: 0 0 22px ${theme.widgetGlow}; color: ${theme.textColor};`
        );
        this._applyButtonTheme();
    }

    _applyButtonTheme() {
        if (!this._theme || this._destroyed || this._actorDestroyed) return;
        const theme = this._theme;
        for (const {desk, btn} of this._buttons) {
            const isActive = desk.id === this._active;
            if (isActive) {
                btn.set_style(
                    `background-color: ${theme.accentColor}; border-color: ${theme.accentColor}; color: #061016;`
                );
                btn.josLabel.set_style('color: #061016;');
            } else {
                btn.set_style(
                    `border-color: ${theme.accentBorder}; color: ${theme.textColor};`
                );
                btn.josLabel.set_style(`color: ${theme.textColor};`);
            }
        }
    }

    destroy() {
        if (this._destroyed) return;
        this._destroyed = true;
        this._buttons = [];
        if (!this._actorDestroyed && this.actor) {
            try { Main.layoutManager.removeChrome(this.actor); } catch (_) {}
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
