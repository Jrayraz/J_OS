#!/usr/bin/python3
"""J_OS Alarm Ringing Popup & Countdown Completion Audio Runner.

Usage:
  alarm-alert-helper.py --mode alarm --alarm-id <id> [--label <txt>] [--time <HH:MM>] [--sound <kind>] [--test]
  alarm-alert-helper.py --mode countdown [--label <txt>]

Behavior:
  - Uses an exclusive flock per alarm/countdown so desktop widget + open Clock GUI
    can never double-trigger audio or popups.
  - Mutes all OTHER active PipeWire audio streams via `jos_alarm_audio.BackgroundAudioMuter`
    so music/video never drowns out the alarm or countdown sound.
  - For alarms: pops up a bold, J_OS-themed ringing dialog with two buttons:
      1) "Disarm"            — stops sound, restores background audio, turns alarm OFF.
      2) "Shut the fux up"   — stops sound, restores background audio, silences this ring.
  - For countdowns: mutes background audio, plays the completion chime, sends a
    desktop notification, and restores all background audio immediately after.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time

EXT_DIR = os.path.dirname(os.path.abspath(__file__))
if EXT_DIR not in sys.path:
    sys.path.insert(0, EXT_DIR)

from jos_alarm_audio import (
    BackgroundAudioMuter,
    build_play_cmd,
    ensure_sound_file,
    play_once_blocking,
    recover_stale_muted_audio,
)

DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")), "j-os")
ALARMS_PATH = os.path.join(DATA_DIR, "alarms.json")
MAX_ALARM_RING_SECONDS = 600  # 10-minute unattended safety cap


def _runtime_lock_path(name: str) -> str:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not os.path.isdir(base):
        base = "/tmp"
    return os.path.join(base, f"j-os-alert-{name}.lock")


def _acquire_lock(name: str):
    path = _runtime_lock_path(name)
    fh = open(path, "w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        return fh
    except OSError:
        fh.close()
        return None


def _send_notification(title: str, body: str):
    try:
        subprocess.Popen(
            ["notify-send", "-u", "critical", "-a", "J_OS Clock & Alarm", str(title), str(body)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def _load_alarms() -> list[dict]:
    try:
        if os.path.isfile(ALARMS_PATH):
            with open(ALARMS_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def _save_alarms(alarms: list[dict]):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = ALARMS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(alarms, fh, indent=2)
        os.replace(tmp, ALARMS_PATH)
    except OSError:
        pass


def _update_alarm_after_action(alarm_id: str, disarm: bool, is_test: bool):
    if not alarm_id or is_test:
        return
    alarms = _load_alarms()
    changed = False
    now_key = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    for al in alarms:
        if al.get("id") == alarm_id:
            al["last_fired_key"] = now_key
            if disarm:
                al["enabled"] = False
            elif not (al.get("days") or []):
                # One-time alarm: turn off after silencing so it doesn't unexpectedly ring again tomorrow
                al["enabled"] = False
            changed = True
            break
    if changed:
        _save_alarms(alarms)


def _format_display_time(hour: int, minute: int, use_24h: bool) -> str:
    if use_24h:
        return f"{hour:02d}:{minute:02d}"
    ampm = "AM" if hour < 12 else "PM"
    h12 = hour % 12 or 12
    return f"{h12}:{minute:02d} {ampm}"


def run_countdown_alert(label: str) -> int:
    lock_fh = _acquire_lock("countdown")
    if lock_fh is None:
        return 0
    try:
        clean_label = (label or "Countdown Finished").strip()
        _send_notification("Countdown Finished", clean_label)
        play_once_blocking("countdown", mute_background=True)
        return 0
    finally:
        try:
            lock_fh.close()
        except Exception:
            pass


def run_alarm_popup(alarm_id: str, label: str, time_str: str, sound_kind: str, is_test: bool) -> int:
    lock_key = f"alarm-{alarm_id or 'custom'}"
    lock_fh = _acquire_lock(lock_key)
    if lock_fh is None:
        return 0

    recover_stale_muted_audio()

    # Resolve latest metadata from alarms.json if alarm_id matches
    alarm_rec = None
    if alarm_id:
        for al in _load_alarms():
            if al.get("id") == alarm_id:
                alarm_rec = al
                break
    if alarm_rec:
        label = label or str(alarm_rec.get("label") or "J_OS Alarm")
        sound_kind = sound_kind or str(alarm_rec.get("sound") or "classic")
        if not time_str:
            h = int(alarm_rec.get("hour", 0))
            m = int(alarm_rec.get("minute", 0))
            time_str = f"{h:02d}:{m:02d}"
    label = (label or "J_OS Alarm").strip()
    sound_kind = (sound_kind or "classic").strip().lower()

    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    from jos_theme import install_live_theme, load_jos_settings

    settings = load_jos_settings()
    use_24h = bool(settings.get_boolean("clock-use-24h")) if settings else False
    if alarm_rec:
        display_time = _format_display_time(int(alarm_rec.get("hour", 0)), int(alarm_rec.get("minute", 0)), use_24h)
    elif ":" in time_str:
        try:
            hh, mm = [int(x) for x in time_str.split(":")[:2]]
            display_time = _format_display_time(hh, mm, use_24h)
        except ValueError:
            display_time = time_str
    else:
        now = datetime.datetime.now()
        display_time = _format_display_time(now.hour, now.minute, use_24h)

    muter = BackgroundAudioMuter()
    stop_event = threading.Event()
    current_proc: dict[str, subprocess.Popen | None] = {"p": None}
    action_taken = {"done": False, "disarm": False}

    def stop_audio_and_restore():
        stop_event.set()
        proc = current_proc.get("p")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if ring_thread is not None and ring_thread is not threading.current_thread() and ring_thread.is_alive():
            ring_thread.join(timeout=1.5)
        muter.restore()

    ring_thread: threading.Thread | None = None

    def _sig_handler(_signum, _frame):
        stop_audio_and_restore()
        os._exit(0)

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    def audio_loop():
        audio_path = ensure_sound_file(sound_kind)
        cmd = build_play_cmd(audio_path)
        if not stop_event.is_set():
            muter.mute_background()
        started = time.monotonic()
        while not stop_event.is_set() and (time.monotonic() - started) < MAX_ALARM_RING_SECONDS:
            if stop_event.is_set():
                break
            muter.mute_background()
            if not cmd:
                stop_event.wait(1.0)
                continue
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                current_proc["p"] = proc
                while proc.poll() is None:
                    if stop_event.wait(0.25):
                        try:
                            proc.terminate()
                            proc.wait(timeout=1.0)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        break
                    # Keep newly spawned background streams muted while ringing
                    if not stop_event.is_set():
                        muter.mute_background()
            except Exception:
                stop_event.wait(0.8)
            if not stop_event.is_set():
                stop_event.wait(0.35)
        muter.restore()

    ring_thread = threading.Thread(target=audio_loop, daemon=True)
    ring_thread.start()

    _send_notification(f"Alarm: {label}", f"{display_time} — Click Disarm or Shut the fux up")

    class AlarmRingApp(Adw.Application):
        def __init__(self):
            super().__init__(application_id=None, flags=Gio.ApplicationFlags.NON_UNIQUE)
            self._win = None
            self._pulse_state = False

        def do_activate(self):
            install_live_theme(settings)
            css = Gtk.CssProvider()
            css.load_from_data(b"""
                .jos-alarm-ring-card {
                    border: 2px solid #ff5f6d;
                    border-radius: 16px;
                    padding: 20px 24px;
                    background: rgba(16, 10, 14, 0.94);
                }
                .jos-alarm-ring-card.pulse {
                    border-color: #ffb84d;
                }
                .jos-alarm-badge {
                    font-size: 12px;
                    font-weight: 800;
                    letter-spacing: 2px;
                    color: #ff6b7a;
                }
                .jos-alarm-big-time {
                    font-family: monospace;
                    font-size: 46px;
                    font-weight: 900;
                    letter-spacing: 2px;
                }
                .jos-alarm-btn {
                    min-height: 46px;
                    font-size: 14px;
                    font-weight: 800;
                    border-radius: 12px;
                    padding: 8px 18px;
                }
            """)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
            )

            win = Adw.ApplicationWindow(
                application=self,
                title=f"J_OS Alarm — {label}",
                default_width=460,
                default_height=290,
                resizable=False,
            )
            win.add_css_class("jos-app")
            win.connect("close-request", self._on_close)
            self._win = win

            outer = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL, spacing=14,
                margin_top=18, margin_bottom=18, margin_start=18, margin_end=18,
            )
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, halign=Gtk.Align.FILL, valign=Gtk.Align.CENTER)
            card.add_css_class("jos-alarm-ring-card")
            self._card = card

            badge = Gtk.Label(label="⏰  ALARM RINGING" + (" (TEST)" if is_test else ""))
            badge.add_css_class("jos-alarm-badge")
            card.append(badge)

            time_lbl = Gtk.Label(label=display_time)
            time_lbl.add_css_class("jos-alarm-big-time")
            card.append(time_lbl)

            name_lbl = Gtk.Label(label=label, wrap=True)
            name_lbl.add_css_class("jos-title")
            card.append(name_lbl)

            mute_note = Gtk.Label(label="🔇 Background audio muted — resumes automatically when silenced", wrap=True)
            mute_note.add_css_class("jos-muted")
            card.append(mute_note)

            btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, homogeneous=True, margin_top=8)

            disarm_btn = Gtk.Button(label="Disarm")
            disarm_btn.add_css_class("suggested-action")
            disarm_btn.add_css_class("jos-alarm-btn")
            disarm_btn.connect("clicked", lambda _b: self._finish(disarm=True))

            stfu_btn = Gtk.Button(label="Shut the fux up")
            stfu_btn.add_css_class("destructive-action")
            stfu_btn.add_css_class("jos-alarm-btn")
            stfu_btn.connect("clicked", lambda _b: self._finish(disarm=False))

            btn_row.append(disarm_btn)
            btn_row.append(stfu_btn)
            card.append(btn_row)

            hint = Gtk.Label(
                label="Disarm turns this alarm off  •  Shut the fux up silences it right now",
                wrap=True,
            )
            hint.add_css_class("jos-muted")
            card.append(hint)

            outer.append(card)
            win.set_content(outer)

            GLib.timeout_add(550, self._pulse_border)
            GLib.timeout_add_seconds(MAX_ALARM_RING_SECONDS, lambda: (self._finish(disarm=False), False)[1])
            win.present()
            stfu_btn.grab_focus()

        def _pulse_border(self):
            if not self._win or stop_event.is_set():
                return False
            self._pulse_state = not self._pulse_state
            if self._pulse_state:
                self._card.add_css_class("pulse")
            else:
                self._card.remove_css_class("pulse")
            return True

        def _finish(self, disarm: bool):
            if not action_taken["done"]:
                action_taken["done"] = True
                action_taken["disarm"] = disarm
                _update_alarm_after_action(alarm_id, disarm=disarm, is_test=is_test)
                stop_audio_and_restore()
            if self._win:
                self._win.close()

        def _on_close(self, *_):
            if not action_taken["done"]:
                action_taken["done"] = True
                _update_alarm_after_action(alarm_id, disarm=False, is_test=is_test)
                stop_audio_and_restore()
            self._win = None
            return False

    try:
        app = AlarmRingApp()
        return app.run([])
    finally:
        stop_audio_and_restore()
        try:
            lock_fh.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="J_OS Alarm & Countdown Alert Runner")
    parser.add_argument("--mode", choices=["alarm", "countdown"], default="alarm")
    parser.add_argument("--alarm-id", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--time", dest="time_str", default="")
    parser.add_argument("--sound", default="classic")
    parser.add_argument("--test", action="store_true")
    args = parser.parse_args()

    if args.mode == "countdown":
        return run_countdown_alert(args.label)
    return run_alarm_popup(args.alarm_id, args.label, args.time_str, args.sound, args.test)


if __name__ == "__main__":
    sys.exit(main())
