// Bottom-left Desktop Selection switcher widget (prot04).
//
// Sits in the bottom-left corner in exact horizontal symmetry with the left-column
// widgets (NOW PLAYING:// and NODE://) above it.
//
// Mounted on J_OS's desktop background surface (`_surface` inside
// `Main.layoutManager._backgroundGroup`) so it naturally falls BEHIND normal
// application windows (chat/design GUIs, editors, browsers, terminals, etc.)
// instead of floating over them.
//
// Displays four static, uniform-width buttons inside a themed J_OS card frame:
//   BASE selected     -> |BASE| |2| |3| |4|
//   PULSE selected    -> |1| |PULSE| |3| |4|
//   J_OS-Sec selected -> |1| |2| |J_OS-Sec| |4|

import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as ModalDialog from 'resource:///org/gnome/shell/ui/modalDialog.js';

import {button} from './common.js';

const DESKTOPS = [
    {slot: 1, id: 'base', activeLabel: 'BASE', inactiveLabel: '1', target: 'base'},
    {slot: 2, id: 'pulse', activeLabel: 'PULSE', inactiveLabel: '2', target: 'pulse'},
    {slot: 3, id: 'sec', activeLabel: 'J_OS-Sec', inactiveLabel: '3', target: 'sec'},
    {slot: 4, id: 'desk4', activeLabel: '4', inactiveLabel: '4', target: 'base'},
];

function normalizeDesktopId(id) {
    if (id === 'pulse') return 'pulse';
    if (id === 'sec') return 'sec';
    return 'base';
}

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
    constructor({activeDesktop = 'base', onSelectDesktop, surface = null}) {
        this._active = normalizeDesktopId(activeDesktop);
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

        // Mount on desktop background surface so application windows naturally render above it
        if (surface)
            surface.add_child(this.actor);

        this.setActiveDesktop(this._active);
    }

    relayout(rect, monitorOrigin = null) {
        if (this._destroyed || this._actorDestroyed || !this.actor || !rect) return;
        const x = monitorOrigin ? rect.x - monitorOrigin.x : rect.x;
        const y = monitorOrigin ? rect.y - monitorOrigin.y : rect.y;
        if (this.actor.x !== x || this.actor.y !== y)
            this.actor.set_position(x, y);
        if (this.actor.width !== rect.width || this.actor.height !== rect.height)
            this.actor.set_size(rect.width, rect.height);
    }

    setActiveDesktop(desktopId) {
        this._active = normalizeDesktopId(desktopId);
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
            try { this.actor.destroy(); } catch (_) {}
        }
        this.actor = null;
    }
}
