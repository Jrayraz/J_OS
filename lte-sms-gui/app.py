#!/usr/bin/env python3
"""J_OS LTE Companion — Native GTK4/Libadwaita GUI for Joytutus 4G LTE USB Dongle."""

from __future__ import annotations

import threading
import webbrowser
from collections import defaultdict
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Notify", "0.7")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Notify, Pango

from dongle_client import (
    DongleClient,
    DongleStatus,
    SMSMessage,
    format_bytes,
    load_config,
    normalize_number,
    save_config,
)


APP_ID = "org.jos.LteCompanion"
APP_NAME = "J_OS LTE Companion"

APP_CSS = """
.status-pill {
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
}
.status-online {
    background-color: alpha(@success_color, 0.20);
    color: @success_color;
}
.status-offline {
    background-color: alpha(@error_color, 0.20);
    color: @error_color;
}
.thread-row {
    padding: 10px 12px;
}
.unread-badge {
    background-color: @accent_bg_color;
    color: @accent_fg_color;
    border-radius: 999px;
    padding: 1px 7px;
    font-size: 11px;
    font-weight: 700;
    min-width: 18px;
}
.bubble-in {
    background-color: alpha(@window_fg_color, 0.10);
    border-radius: 14px 14px 14px 4px;
    padding: 9px 13px;
}
.bubble-out {
    background-color: @accent_bg_color;
    color: @accent_fg_color;
    border-radius: 14px 14px 4px 14px;
    padding: 9px 13px;
}
.bubble-fail {
    background-color: alpha(@error_color, 0.25);
    border: 1px solid @error_color;
    border-radius: 14px 14px 4px 14px;
    padding: 9px 13px;
}
.bubble-meta {
    font-size: 11px;
    opacity: 0.65;
}
.chat-header {
    padding: 10px 14px;
    border-bottom: 1px solid alpha(@window_fg_color, 0.10);
}
.compose-bar {
    padding: 10px 14px;
    border-top: 1px solid alpha(@window_fg_color, 0.10);
}
"""


def signal_bars_text(bars: int) -> str:
    bars = max(0, min(5, bars))
    return "▂▄▆█"[: min(4, bars)] if bars > 0 else "—"


class LTECompanionWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(940, 640)

        self.config = load_config()
        self.client = DongleClient(
            base_url=self.config["base_url"],
            password=self.config["password"],
        )

        self.messages: list[SMSMessage] = []
        self.threads: dict[str, list[SMSMessage]] = {}
        self.thread_display_number: dict[str, str] = {}
        self.selected_thread: str | None = None
        self.known_incoming_ids: set[tuple[str, str]] = set()
        self.initial_load_done = False
        self.poll_source_id: int | None = None
        self._poll_in_flight = False
        self._last_msg_signature: tuple[tuple[str, str, str], ...] = ()

        self._build_ui()
        self._start_polling()
        self.refresh_all_async(manual=False)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(root_box)

        # Header Bar
        header = Adw.HeaderBar()
        root_box.append(header)

        # View stack + switcher
        self.view_stack = Adw.ViewStack()
        self.view_switcher = Adw.ViewSwitcher(
            stack=self.view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        header.set_title_widget(self.view_switcher)

        # Left header button: Refresh
        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh now")
        self.refresh_btn.connect("clicked", lambda *_: self.refresh_all_async(manual=True))
        header.pack_start(self.refresh_btn)

        # Right header status pill
        self.status_pill = Gtk.Label(label="Connecting…")
        self.status_pill.add_css_class("status-pill")
        self.status_pill.add_css_class("status-offline")
        header.pack_end(self.status_pill)

        # Pages
        messages_page = self._build_messages_page()
        status_page = self._build_status_page()
        settings_page = self._build_settings_page()

        p_msg = self.view_stack.add_titled_with_icon(
            messages_page, "messages", "Messages", "mail-unread-symbolic"
        )
        self.messages_stack_page = p_msg

        self.view_stack.add_titled_with_icon(
            status_page, "status", "LTE Status", "network-cellular-signal-good-symbolic"
        )
        self.view_stack.add_titled_with_icon(
            settings_page, "settings", "Settings", "emblem-system-symbolic"
        )

        root_box.append(self.view_stack)
        self.view_stack.set_vexpand(True)

    def _build_messages_page(self) -> Gtk.Widget:
        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(290)
        paned.set_shrink_start_child(False)
        paned.set_shrink_end_child(False)

        # Left sidebar: conversation list
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar.set_size_request(250, -1)

        sidebar_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sidebar_top.set_margin_top(10)
        sidebar_top.set_margin_bottom(8)
        sidebar_top.set_margin_start(12)
        sidebar_top.set_margin_end(12)

        sidebar_title = Gtk.Label(label="Conversations", xalign=0)
        sidebar_title.add_css_class("title-4")
        sidebar_title.set_hexpand(True)
        sidebar_top.append(sidebar_title)

        new_msg_btn = Gtk.Button(label="New", icon_name="list-add-symbolic")
        new_msg_btn.add_css_class("suggested-action")
        new_msg_btn.connect("clicked", self._on_new_message_clicked)
        sidebar_top.append(new_msg_btn)

        sidebar.append(sidebar_top)
        sidebar.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        self.thread_list = Gtk.ListBox()
        self.thread_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.thread_list.connect("row-selected", self._on_thread_selected)

        sidebar_scroll = Gtk.ScrolledWindow(vexpand=True)
        sidebar_scroll.set_child(self.thread_list)
        sidebar.append(sidebar_scroll)

        paned.set_start_child(sidebar)

        # Right pane: active chat
        chat_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)

        # Chat header
        chat_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        chat_header.add_css_class("chat-header")

        self.chat_title = Gtk.Label(label="Select or start a conversation", xalign=0)
        self.chat_title.add_css_class("title-4")
        self.chat_title.set_hexpand(True)
        chat_header.append(self.chat_title)

        self.delete_thread_btn = Gtk.Button(
            icon_name="user-trash-symbolic",
            tooltip_text="Delete all messages in this conversation",
        )
        self.delete_thread_btn.set_sensitive(False)
        self.delete_thread_btn.connect("clicked", self._on_delete_thread_clicked)
        chat_header.append(self.delete_thread_btn)

        chat_box.append(chat_header)

        # Recipient entry (shown when composing to a new number)
        self.recipient_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.recipient_bar.set_margin_start(14)
        self.recipient_bar.set_margin_end(14)
        self.recipient_bar.set_margin_top(8)
        self.recipient_bar.set_margin_bottom(4)
        self.recipient_bar.append(Gtk.Label(label="To:"))
        self.recipient_entry = Gtk.Entry(
            placeholder_text="Phone number (e.g. 14178559555)",
            hexpand=True,
        )
        self.recipient_bar.append(self.recipient_entry)
        self.recipient_bar.set_visible(False)
        chat_box.append(self.recipient_bar)

        # Messages scroll area
        self.chat_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.chat_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self.bubble_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.bubble_box.set_margin_top(14)
        self.bubble_box.set_margin_bottom(14)
        self.bubble_box.set_margin_start(16)
        self.bubble_box.set_margin_end(16)
        self.chat_scroll.set_child(self.bubble_box)

        chat_box.append(self.chat_scroll)

        # Compose bar
        compose_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        compose_bar.add_css_class("compose-bar")

        self.msg_entry = Gtk.Entry(
            placeholder_text="Type an SMS message… (Enter to send)",
            hexpand=True,
        )
        self.msg_entry.connect("activate", self._on_send_clicked)
        self.msg_entry.connect("changed", self._on_msg_entry_changed)
        compose_bar.append(self.msg_entry)

        self.char_count_label = Gtk.Label(label="0")
        self.char_count_label.add_css_class("dim-label")
        compose_bar.append(self.char_count_label)

        self.send_btn = Gtk.Button(label="Send")
        self.send_btn.add_css_class("suggested-action")
        self.send_btn.connect("clicked", self._on_send_clicked)
        compose_bar.append(self.send_btn)

        chat_box.append(compose_bar)
        paned.set_end_child(chat_box)

        return paned

    def _build_status_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Cellular Group
        cell_group = Adw.PreferencesGroup(
            title="Cellular Connection",
            description="Live radio &amp; WAN status from the Joytutus 4G LTE dongle",
        )
        page.add(cell_group)

        self.row_conn = Adw.ActionRow(title="Connection State", subtitle="Checking…")
        self.conn_toggle_btn = Gtk.Button(label="Disconnect", valign=Gtk.Align.CENTER)
        self.conn_toggle_btn.connect("clicked", self._on_toggle_cellular)
        self.row_conn.add_suffix(self.conn_toggle_btn)
        cell_group.add(self.row_conn)

        self.row_carrier = Adw.ActionRow(title="Carrier &amp; Network", subtitle="—")
        cell_group.add(self.row_carrier)

        self.row_signal = Adw.ActionRow(title="Signal &amp; Radio Band", subtitle="—")
        cell_group.add(self.row_signal)

        self.row_wan = Adw.ActionRow(title="Cellular WAN IP", subtitle="—")
        cell_group.add(self.row_wan)

        # Traffic & Hotspot Group
        net_group = Adw.PreferencesGroup(title="Traffic, Wi-Fi Hotspot &amp; Device")
        page.add(net_group)

        self.row_throughput = Adw.ActionRow(title="Live Throughput", subtitle="—")
        net_group.add(self.row_throughput)

        self.row_monthly = Adw.ActionRow(title="Monthly Data Usage", subtitle="—")
        net_group.add(self.row_monthly)

        self.row_wifi = Adw.ActionRow(title="Dongle Wi-Fi Hotspot", subtitle="—")
        net_group.add(self.row_wifi)

        self.row_sim = Adw.ActionRow(title="SIM IMSI / Device IMEI", subtitle="—")
        net_group.add(self.row_sim)

        # USSD Group
        ussd_group = Adw.PreferencesGroup(
            title="USSD Code",
            description="Send carrier USSD codes (e.g. balance checks)",
        )
        page.add(ussd_group)

        self.ussd_entry = Adw.EntryRow(title="USSD Code")
        self.ussd_send_btn = Gtk.Button(label="Send", valign=Gtk.Align.CENTER)
        self.ussd_send_btn.add_css_class("suggested-action")
        self.ussd_send_btn.connect("clicked", self._on_ussd_send)
        self.ussd_entry.add_suffix(self.ussd_send_btn)
        ussd_group.add(self.ussd_entry)

        self.row_ussd_result = Adw.ActionRow(title="Last Response", subtitle="—")
        ussd_group.add(self.row_ussd_result)

        # Web UI shortcut
        web_group = Adw.PreferencesGroup(title="Advanced Dongle Admin")
        page.add(web_group)
        web_row = Adw.ActionRow(
            title="Dongle Web Interface",
            subtitle="Open full APN, Wi-Fi, and band settings in your browser",
        )
        open_btn = Gtk.Button(label="Open 192.168.100.1", valign=Gtk.Align.CENTER)
        open_btn.connect("clicked", lambda *_: webbrowser.open(f"{self.client.base_url}/index.html"))
        web_row.add_suffix(open_btn)
        web_group.add(web_row)

        return page

    def _build_settings_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        conn_group = Adw.PreferencesGroup(
            title="Dongle Connection",
            description="Configure how J_OS LTE Companion talks to your USB dongle",
        )
        page.add(conn_group)

        self.pref_url = Adw.EntryRow(title="Dongle Gateway URL")
        self.pref_url.set_text(str(self.config.get("base_url", "http://192.168.100.1")))
        conn_group.add(self.pref_url)

        self.pref_pw = Adw.PasswordEntryRow(title="Admin Password")
        self.pref_pw.set_text(str(self.config.get("password", "admin")))
        conn_group.add(self.pref_pw)

        behavior_group = Adw.PreferencesGroup(title="Monitoring &amp; Notifications")
        page.add(behavior_group)

        adj = Gtk.Adjustment(
            value=float(self.config.get("poll_interval", 5)),
            lower=3,
            upper=60,
            step_increment=1,
            page_increment=5,
        )
        self.pref_poll = Adw.SpinRow(
            title="Poll Interval (seconds)",
            subtitle="How often to check for new SMS and signal updates",
            adjustment=adj,
        )
        behavior_group.add(self.pref_poll)

        self.pref_notify = Adw.SwitchRow(
            title="Desktop Notifications",
            subtitle="Show native Ubuntu notifications when new SMS messages arrive",
        )
        self.pref_notify.set_active(bool(self.config.get("notifications", True)))
        behavior_group.add(self.pref_notify)

        save_group = Adw.PreferencesGroup()
        page.add(save_group)
        save_btn = Gtk.Button(label="Save & Reconnect")
        save_btn.add_css_class("suggested-action")
        save_btn.add_css_class("pill")
        save_btn.set_halign(Gtk.Align.START)
        save_btn.connect("clicked", self._on_save_settings)
        save_group.add(save_btn)

        return page

    # ------------------------------------------------------------------
    # Polling & Notifications
    # ------------------------------------------------------------------
    def _start_polling(self) -> None:
        if self.poll_source_id is not None:
            GLib.source_remove(self.poll_source_id)
            self.poll_source_id = None
        interval = max(3, int(self.config.get("poll_interval", 5)))
        self.poll_source_id = GLib.timeout_add_seconds(interval, self._on_poll_tick)

    def _on_poll_tick(self) -> bool:
        self.refresh_all_async(manual=False)
        return True

    def refresh_all_async(self, manual: bool = False) -> None:
        if self._poll_in_flight:
            return
        self._poll_in_flight = True
        if manual:
            self.refresh_btn.set_sensitive(False)

        def worker() -> None:
            status = self.client.get_status()
            messages: list[SMSMessage] | None = None
            msg_err = ""
            if status.reachable:
                try:
                    messages = self.client.get_messages(include_sim=True)
                except Exception as exc:
                    msg_err = str(exc)
            GLib.idle_add(self._apply_refresh_result, status, messages, msg_err, manual)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_refresh_result(
        self,
        status: DongleStatus,
        messages: list[SMSMessage] | None,
        msg_err: str,
        manual: bool,
    ) -> bool:
        self._poll_in_flight = False
        self.refresh_btn.set_sensitive(True)
        self._update_status_ui(status)

        if messages is not None:
            self._handle_new_notifications(messages)
            self._update_messages_ui(messages)
            if manual:
                self.show_toast("Refreshed status and messages")
        elif manual:
            self.show_toast(msg_err or status.error or "Could not reach dongle")

        return False

    def _handle_new_notifications(self, messages: list[SMSMessage]) -> None:
        incoming = [m for m in messages if m.is_incoming]
        if not self.initial_load_done:
            self.known_incoming_ids = {(m.store, m.id) for m in incoming}
            self.initial_load_done = True
            return

        new_msgs = [m for m in incoming if (m.store, m.id) not in self.known_incoming_ids]
        for m in new_msgs:
            self.known_incoming_ids.add((m.store, m.id))
            if self.config.get("notifications", True):
                self._send_desktop_notification(m)

    def _send_desktop_notification(self, msg: SMSMessage) -> None:
        try:
            n = Notify.Notification.new(
                f"SMS from {msg.number}",
                msg.content or "(empty message)",
                "mail-unread-symbolic",
            )
            n.show()
        except Exception:
            pass

    def show_toast(self, text: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=text, timeout=3))

    # ------------------------------------------------------------------
    # Status UI Updates
    # ------------------------------------------------------------------
    def _update_status_ui(self, st: DongleStatus) -> None:
        self.status_pill.remove_css_class("status-online")
        self.status_pill.remove_css_class("status-offline")

        if not st.reachable:
            self.status_pill.set_label("Dongle Offline")
            self.status_pill.add_css_class("status-offline")
            self.row_conn.set_subtitle(
                GLib.markup_escape_text(f"Unreachable ({st.error or 'check USB'})")
            )
            self.conn_toggle_btn.set_sensitive(False)
            return

        self.conn_toggle_btn.set_sensitive(True)
        if st.is_connected:
            carrier = st.network_provider or "LTE"
            net = st.network_type or "4G"
            self.status_pill.set_label(f"{carrier} · {net} {signal_bars_text(st.signalbar)}")
            self.status_pill.add_css_class("status-online")
            self.row_conn.set_subtitle(GLib.markup_escape_text(f"Connected ({st.ppp_status})"))
            self.conn_toggle_btn.set_label("Disconnect")
        else:
            self.status_pill.set_label(st.network_type or "Disconnected")
            self.status_pill.add_css_class("status-offline")
            self.row_conn.set_subtitle(
                GLib.markup_escape_text(f"Disconnected ({st.ppp_status or 'offline'})")
            )
            self.conn_toggle_btn.set_label("Connect")

        self.row_carrier.set_subtitle(
            GLib.markup_escape_text(f"{st.network_provider or 'Unknown'} · {st.network_type or '—'}")
        )
        sig_parts = [f"{st.signalbar}/5 bars"]
        if st.lte_rsrp:
            sig_parts.append(f"RSRP {st.lte_rsrp} dBm")
        if st.lte_band:
            sig_parts.append(f"Band {st.lte_band}")
        self.row_signal.set_subtitle(GLib.markup_escape_text(" · ".join(sig_parts)))
        self.row_wan.set_subtitle(GLib.markup_escape_text(st.wan_ipaddr or "—"))

        self.row_throughput.set_subtitle(
            GLib.markup_escape_text(
                f"↓ {format_bytes(st.rx_thrpt)}/s   ↑ {format_bytes(st.tx_thrpt)}/s"
            )
        )
        self.row_monthly.set_subtitle(
            GLib.markup_escape_text(
                f"↓ {format_bytes(st.monthly_rx_bytes)}   ↑ {format_bytes(st.monthly_tx_bytes)}"
            )
        )
        wifi_label = st.ssid or "Unknown"
        if st.station_num:
            wifi_label += f" ({st.station_num} client(s))"
        self.row_wifi.set_subtitle(GLib.markup_escape_text(wifi_label))
        self.row_sim.set_subtitle(
            GLib.markup_escape_text(f"IMSI: {st.sim_imsi or '—'}   ·   IMEI: {st.imei or '—'}")
        )

    # ------------------------------------------------------------------
    # Messages UI Updates
    # ------------------------------------------------------------------
    def _update_messages_ui(self, messages: list[SMSMessage]) -> None:
        self.messages = messages

        # Update unread badge on Messages tab
        unread_total = sum(1 for m in messages if m.is_unread)
        self.messages_stack_page.set_badge_number(unread_total)

        sig = tuple((m.store, m.id, m.tag) for m in messages)
        if sig == self._last_msg_signature:
            return
        self._last_msg_signature = sig

        grouped: dict[str, list[SMSMessage]] = defaultdict(list)
        display_num: dict[str, str] = {}
        for m in messages:
            key = m.thread_key
            grouped[key].append(m)
            display_num[key] = m.number

        # Order threads by latest message descending
        ordered_keys = sorted(
            grouped.keys(),
            key=lambda k: grouped[k][-1].sort_key,
            reverse=True,
        )
        self.threads = {k: grouped[k] for k in ordered_keys}
        self.thread_display_number = display_num

        # Rebuild sidebar rows
        while (child := self.thread_list.get_first_child()) is not None:
            self.thread_list.remove(child)

        row_to_select: Gtk.ListBoxRow | None = None
        if not ordered_keys:
            empty_row = Gtk.ListBoxRow(selectable=False, activatable=False)
            lbl = Gtk.Label(label="No messages yet.\nClick '+ New' to send an SMS.")
            lbl.add_css_class("dim-label")
            lbl.set_margin_top(24)
            lbl.set_margin_bottom(24)
            lbl.set_justify(Gtk.Justification.CENTER)
            empty_row.set_child(lbl)
            self.thread_list.append(empty_row)
        else:
            for key in ordered_keys:
                msgs = self.threads[key]
                last = msgs[-1]
                unread = sum(1 for m in msgs if m.is_unread)

                row = Gtk.ListBoxRow()
                row.thread_key = key  # type: ignore[attr-defined]

                vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
                vbox.add_css_class("thread-row")

                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                num_lbl = Gtk.Label(label=display_num[key], xalign=0, hexpand=True)
                num_lbl.add_css_class("heading")
                top.append(num_lbl)

                if unread > 0:
                    badge = Gtk.Label(label=str(unread))
                    badge.add_css_class("unread-badge")
                    top.append(badge)

                vbox.append(top)

                preview_text = (last.content or "").replace("\n", " ")
                preview = Gtk.Label(label=preview_text, xalign=0)
                preview.set_ellipsize(Pango.EllipsizeMode.END)
                preview.add_css_class("dim-label")
                vbox.append(preview)

                ts = Gtk.Label(label=last.timestamp, xalign=0)
                ts.add_css_class("bubble-meta")
                vbox.append(ts)

                row.set_child(vbox)
                self.thread_list.append(row)

                if self.selected_thread == key:
                    row_to_select = row

        if row_to_select is not None:
            self.thread_list.select_row(row_to_select)
            self._render_thread(self.selected_thread)
        elif self.selected_thread is None and ordered_keys and not self.recipient_bar.get_visible():
            first_row = self.thread_list.get_row_at_index(0)
            if first_row is not None:
                self.thread_list.select_row(first_row)

    def _render_thread(self, key: str | None) -> None:
        while (child := self.bubble_box.get_first_child()) is not None:
            self.bubble_box.remove(child)

        if not key or key not in self.threads:
            self.delete_thread_btn.set_sensitive(False)
            return

        msgs = self.threads[key]
        self.chat_title.set_label(self.thread_display_number.get(key, key))
        self.recipient_bar.set_visible(False)
        self.delete_thread_btn.set_sensitive(True)

        unread_ids = [m.id for m in msgs if m.is_unread and m.store == "device"]
        if unread_ids:
            threading.Thread(
                target=self._mark_read_and_refresh, args=(unread_ids,), daemon=True
            ).start()

        for m in msgs:
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            outer.set_halign(Gtk.Align.START if m.is_incoming else Gtk.Align.END)

            bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            if m.is_incoming:
                bubble.add_css_class("bubble-in")
            elif m.is_failed:
                bubble.add_css_class("bubble-fail")
            else:
                bubble.add_css_class("bubble-out")

            text_lbl = Gtk.Label(label=m.content or "(empty)", xalign=0)
            text_lbl.set_wrap(True)
            text_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            text_lbl.set_max_width_chars(46)
            text_lbl.set_selectable(True)
            bubble.append(text_lbl)
            outer.append(bubble)

            status_suffix = " · Failed" if m.is_failed else (" · SIM" if m.store == "sim" else "")
            meta = Gtk.Label(label=f"{m.timestamp}{status_suffix}")
            meta.add_css_class("bubble-meta")
            meta.set_halign(Gtk.Align.START if m.is_incoming else Gtk.Align.END)
            outer.append(meta)

            self.bubble_box.append(outer)

        GLib.idle_add(self._scroll_chat_to_bottom)

    def _scroll_chat_to_bottom(self) -> bool:
        adj = self.chat_scroll.get_vadjustment()
        adj.set_value(adj.get_upper() - adj.get_page_size())
        return False

    def _mark_read_and_refresh(self, ids: list[str]) -> None:
        if self.client.mark_read(ids):
            GLib.idle_add(self.refresh_all_async, False)

    # ------------------------------------------------------------------
    # User Actions
    # ------------------------------------------------------------------
    def _on_thread_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None or not hasattr(row, "thread_key"):
            return
        self.selected_thread = row.thread_key  # type: ignore[attr-defined]
        self._render_thread(self.selected_thread)

    def _on_new_message_clicked(self, _btn: Gtk.Button) -> None:
        self.thread_list.unselect_all()
        self.selected_thread = None
        while (child := self.bubble_box.get_first_child()) is not None:
            self.bubble_box.remove(child)
        self.chat_title.set_label("New Message")
        self.delete_thread_btn.set_sensitive(False)
        self.recipient_bar.set_visible(True)
        self.recipient_entry.set_text("")
        self.recipient_entry.grab_focus()

    def _on_msg_entry_changed(self, entry: Gtk.Entry) -> None:
        self.char_count_label.set_label(str(len(entry.get_text())))

    def _on_send_clicked(self, *_args: Any) -> None:
        text = self.msg_entry.get_text().strip()
        if not text:
            return

        if self.recipient_bar.get_visible():
            number = self.recipient_entry.get_text().strip()
        elif self.selected_thread:
            number = self.thread_display_number.get(self.selected_thread, self.selected_thread)
        else:
            self.show_toast("Click 'New' and enter a phone number first")
            return

        if not number:
            self.show_toast("Please enter a recipient phone number")
            return

        self.send_btn.set_sensitive(False)
        self.msg_entry.set_sensitive(False)

        def worker() -> None:
            ok, info = self.client.send_sms(number, text)
            GLib.idle_add(self._on_send_done, ok, info, number)

        threading.Thread(target=worker, daemon=True).start()

    def _on_send_done(self, ok: bool, info: str, number: str) -> bool:
        self.send_btn.set_sensitive(True)
        self.msg_entry.set_sensitive(True)
        if ok:
            self.msg_entry.set_text("")
            self.selected_thread = normalize_number(number)
            self.recipient_bar.set_visible(False)
            self.show_toast(f"SMS sent to {number}")
            self._last_msg_signature = ()
            self.refresh_all_async(manual=False)
        else:
            self.show_toast(f"Send failed: {info}")
        return False

    def _on_delete_thread_clicked(self, _btn: Gtk.Button) -> None:
        key = self.selected_thread
        if not key or key not in self.threads:
            return
        ids = [m.id for m in self.threads[key]]
        num = self.thread_display_number.get(key, key)

        dialog = Adw.AlertDialog(
            heading=f"Delete conversation with {num}?",
            body=f"This permanently removes {len(ids)} message(s) from the dongle.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_delete_confirm, ids)
        dialog.present(self)

    def _on_delete_confirm(self, _dialog: Adw.AlertDialog, response: str, ids: list[str]) -> None:
        if response != "delete":
            return

        def worker() -> None:
            ok, info = self.client.delete_sms(ids)
            GLib.idle_add(self._on_delete_done, ok, info)

        threading.Thread(target=worker, daemon=True).start()

    def _on_delete_done(self, ok: bool, info: str) -> bool:
        if ok:
            self.selected_thread = None
            self._last_msg_signature = ()
            self.show_toast("Conversation deleted")
            self.refresh_all_async(manual=False)
        else:
            self.show_toast(f"Delete failed: {info}")
        return False

    def _on_toggle_cellular(self, _btn: Gtk.Button) -> None:
        connect = self.conn_toggle_btn.get_label() == "Connect"
        self.conn_toggle_btn.set_sensitive(False)

        def worker() -> None:
            ok, info = self.client.set_cellular_connected(connect)
            GLib.idle_add(self._on_toggle_done, ok, info, connect)

        threading.Thread(target=worker, daemon=True).start()

    def _on_toggle_done(self, ok: bool, info: str, connect: bool) -> bool:
        self.conn_toggle_btn.set_sensitive(True)
        if ok:
            self.show_toast("Connecting LTE…" if connect else "Disconnecting LTE…")
            GLib.timeout_add_seconds(2, lambda: (self.refresh_all_async(False), False)[1])
        else:
            self.show_toast(f"Failed: {info}")
        return False

    def _on_ussd_send(self, _btn: Gtk.Button) -> None:
        code = self.ussd_entry.get_text().strip()
        if not code:
            return
        self.ussd_send_btn.set_sensitive(False)
        self.row_ussd_result.set_subtitle(f"Sending {code}…")

        def worker() -> None:
            ok, resp = self.client.send_ussd(code)
            GLib.idle_add(self._on_ussd_done, ok, resp)

        threading.Thread(target=worker, daemon=True).start()

    def _on_ussd_done(self, ok: bool, resp: str) -> bool:
        self.ussd_send_btn.set_sensitive(True)
        self.row_ussd_result.set_subtitle(GLib.markup_escape_text(resp))
        if not ok:
            self.show_toast(resp)
        return False

    def _on_save_settings(self, _btn: Gtk.Button) -> None:
        self.config["base_url"] = self.pref_url.get_text().strip() or "http://192.168.100.1"
        self.config["password"] = self.pref_pw.get_text()
        self.config["poll_interval"] = int(self.pref_poll.get_value())
        self.config["notifications"] = self.pref_notify.get_active()
        save_config(self.config)

        self.client.configure(self.config["base_url"], self.config["password"])
        self._start_polling()
        self._last_msg_signature = ()
        self.refresh_all_async(manual=True)
        self.show_toast("Settings saved")


class LTECompanionApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window: LTECompanionWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Notify.init(APP_NAME)

        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(APP_CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def do_activate(self) -> None:
        if self.window is None:
            self.window = LTECompanionWindow(self)
        self.window.present()


def main() -> int:
    app = LTECompanionApp()
    return app.run(None)


if __name__ == "__main__":
    raise SystemExit(main())
