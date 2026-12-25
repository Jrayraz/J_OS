#!/usr/bin/python3
"""J_OS Alarm & Countdown Audio Synthesis + PipeWire Background Audio Muting.

Pure Python 3 stdlib + PipeWire (`pw-dump`, `wpctl`, `pw-play`) — zero pip deps.

Features:
  - Synthesizes clean, unmistakable PCM WAV alarm and countdown completion chimes
    in `$XDG_RUNTIME_DIR/j-os-sounds/`.
  - Mutes all OTHER active PipeWire audio playback streams (`Stream/Output/Audio`)
    via `wpctl set-mute <node_id> 1` while an alarm or countdown sound plays so
    music/video/browser audio never drowns it out.
  - Temporarily unmutes the default output sink if it was muted (and ensures an
    audible minimum volume), then restores the EXACT previous stream mute states
    and sink state cleanly when dismissed or finished.
  - Persists muted node IDs to `$XDG_RUNTIME_DIR/j-os-alarm-muted.json` so crash
    recovery can always restore background audio safely.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import struct
import subprocess
import threading
import time
import wave
from pathlib import Path

SAMPLE_RATE = 44100
ALARM_APP_NAME = "J_OS Alarm"
ALARM_NODE_NAME = "j-os-alarm-audio"
SYSTEM_ALARM_OGA = "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga"
SYSTEM_COMPLETE_OGA = "/usr/share/sounds/freedesktop/stereo/complete.oga"

SOUND_CATALOG = [
    ("classic", "Classic Urgent Alarm"),
    ("cyber", "J_OS Cyber Pulse"),
    ("chime", "Harmonic Bell Chime"),
    ("system", "System Freedesktop Alarm"),
]


def _runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    p = Path(base)
    if not p.is_dir():
        p = Path("/tmp")
    return p


def sounds_dir() -> Path:
    d = _runtime_dir() / "j-os-sounds"
    d.mkdir(parents=True, exist_ok=True)
    return d


def muted_state_path() -> Path:
    return _runtime_dir() / "j-os-alarm-muted.json"


def _write_wav(path: Path, samples: list[float]) -> Path:
    tmp = path.with_suffix(".wav.tmp")
    with wave.open(str(tmp), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        frames = bytearray(len(samples) * 2)
        for i, s in enumerate(samples):
            val = max(-0.98, min(0.98, s))
            struct.pack_into("<h", frames, i * 2, int(val * 32767))
        wf.writeframes(bytes(frames))
    os.replace(tmp, path)
    return path


def _synth_tone(freq_hz: float, dur_sec: float, amp: float = 0.72, harmonics: tuple[tuple[float, float], ...] = ((1.0, 1.0), (2.0, 0.25), (3.0, 0.12))) -> list[float]:
    n = int(SAMPLE_RATE * dur_sec)
    att = max(1, int(SAMPLE_RATE * 0.008))
    rel = max(1, int(SAMPLE_RATE * 0.020))
    out = []
    for i in range(n):
        t = i / SAMPLE_RATE
        env = 1.0
        if i < att:
            env = i / att
        elif i > n - rel:
            env = max(0.0, (n - i) / rel)
        v = 0.0
        for mult, weight in harmonics:
            v += weight * math.sin(2.0 * math.pi * freq_hz * mult * t)
        out.append(v * amp * env)
    return out


def _synth_bell(freq_hz: float, dur_sec: float, amp: float = 0.72) -> list[float]:
    n = int(SAMPLE_RATE * dur_sec)
    att = max(1, int(SAMPLE_RATE * 0.006))
    out = []
    for i in range(n):
        t = i / SAMPLE_RATE
        env = (i / att) if i < att else math.exp(-3.4 * t)
        v = (
            1.0 * math.sin(2.0 * math.pi * freq_hz * t)
            + 0.45 * math.sin(2.0 * math.pi * freq_hz * 2.0 * t)
            + 0.20 * math.sin(2.0 * math.pi * freq_hz * 3.01 * t)
        ) / 1.65
        out.append(v * amp * env)
    return out


def _silence(dur_sec: float) -> list[float]:
    return [0.0] * int(SAMPLE_RATE * dur_sec)


def ensure_sound_file(kind: str = "classic") -> Path:
    """Return path to an existing audio file for `kind` (generating WAV if needed)."""
    kind = (kind or "classic").strip().lower()
    if kind == "system" and os.path.isfile(SYSTEM_ALARM_OGA):
        return Path(SYSTEM_ALARM_OGA)

    d = sounds_dir()
    if kind == "countdown":
        target = d / "jos-countdown-v1.wav"
        if not target.is_file():
            # Crisp 4-note ascending completion fanfare (C5-E5-G5-C6), repeated cleanly twice
            phrase: list[float] = []
            for f, dur in [(523.25, 0.14), (659.25, 0.14), (783.99, 0.14), (1046.50, 0.42)]:
                phrase.extend(_synth_bell(f, dur, amp=0.82))
                phrase.extend(_silence(0.03))
            samples = phrase + _silence(0.32) + phrase + _silence(0.15)
            _write_wav(target, samples)
        return target

    if kind == "cyber":
        target = d / "jos-alarm-cyber-v1.wav"
        if not target.is_file():
            phrase = []
            for f in (660.0, 880.0, 1108.73, 1318.51):
                phrase.extend(_synth_tone(f, 0.10, amp=0.72, harmonics=((1.0, 1.0), (2.0, 0.35))))
                phrase.extend(_silence(0.03))
            samples = phrase + _silence(0.18) + phrase + _silence(0.45)
            _write_wav(target, samples)
        return target

    if kind == "chime":
        target = d / "jos-alarm-chime-v1.wav"
        if not target.is_file():
            phrase = []
            for f, dur in [(587.33, 0.28), (739.99, 0.28), (880.00, 0.45)]:
                phrase.extend(_synth_bell(f, dur, amp=0.78))
                phrase.extend(_silence(0.04))
            samples = phrase + _silence(0.40) + phrase + _silence(0.45)
            _write_wav(target, samples)
        return target

    # Default: classic unmistakable 4-pulse alarm clock beep pattern
    target = d / "jos-alarm-classic-v1.wav"
    if not target.is_file():
        beep = _synth_tone(960.0, 0.11, amp=0.78, harmonics=((1.0, 1.0), (2.0, 0.30), (3.0, 0.15)))
        burst = (beep + _silence(0.08)) * 4
        samples = burst + _silence(0.38) + burst + _silence(0.42)
        _write_wav(target, samples)
    return target


def _run_cmd(cmd: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None


def list_other_audio_stream_ids() -> list[int]:
    """List active PipeWire Stream/Output/Audio node IDs excluding J_OS Alarm."""
    cp = _run_cmd(["pw-dump"], timeout=2.5)
    if not cp or cp.returncode != 0 or not cp.stdout:
        return []
    try:
        objs = json.loads(cp.stdout)
    except Exception:
        return []

    ids: list[int] = []
    for obj in objs:
        if obj.get("type") != "PipeWire:Interface:Node":
            continue
        info = obj.get("info") or {}
        props = info.get("props") or {}
        mclass = str(props.get("media.class") or "")
        if not mclass.startswith("Stream/Output/Audio"):
            continue
        app_name = str(props.get("application.name") or "")
        node_name = str(props.get("node.name") or "")
        media_role = str(props.get("media.role") or "")
        if app_name == ALARM_APP_NAME or node_name == ALARM_NODE_NAME or (
            "j-os-alarm" in node_name.lower() or "j_os alarm" in app_name.lower()
        ):
            continue
        if media_role == "Alarm" and "pw-play" in str(props.get("application.process.binary") or ""):
            continue
        nid = obj.get("id")
        if isinstance(nid, int) and nid > 0:
            ids.append(nid)
    return ids


def _get_wpctl_vol_mute(target: str) -> tuple[float | None, bool | None]:
    cp = _run_cmd(["wpctl", "get-volume", str(target)], timeout=1.5)
    if not cp or cp.returncode != 0:
        return None, None
    txt = (cp.stdout or "").strip()
    # Example: "Volume: 1.00" or "Volume: 0.65 [MUTED]"
    muted = "[MUTED]" in txt
    vol = None
    for tok in txt.split():
        try:
            vol = float(tok)
            break
        except ValueError:
            continue
    return vol, muted


class BackgroundAudioMuter:
    """Mutes all non-J_OS PipeWire playback streams while an alarm/countdown sounds,
    then cleanly restores their exact previous mute/volume state.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._muted_stream_ids: set[int] = set()
        self._sink_was_muted: bool = False
        self._sink_prev_vol: float | None = None
        self._active: bool = False

    def _save_state(self):
        try:
            payload = {
                "muted_stream_ids": sorted(self._muted_stream_ids),
                "sink_was_muted": self._sink_was_muted,
                "sink_prev_vol": self._sink_prev_vol,
                "pid": os.getpid(),
                "ts": time.time(),
            }
            p = muted_state_path()
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, p)
        except OSError:
            pass

    def _clear_state_file(self):
        try:
            muted_state_path().unlink(missing_ok=True)
        except OSError:
            pass

    def mute_background(self) -> int:
        """Mute all currently running non-alarm PipeWire playback streams.
        Also ensures default output sink is unmuted & audible so the chime is heard.
        Returns count of streams muted.
        """
        if not shutil.which("wpctl"):
            return 0
        with self._lock:
            self._active = True

            # Ensure default output sink is audible while alarm/countdown plays
            if self._sink_prev_vol is None and not self._sink_was_muted:
                vol, muted = _get_wpctl_vol_mute("@DEFAULT_AUDIO_SINK@")
                if muted is True:
                    self._sink_was_muted = True
                    _run_cmd(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
                if vol is not None and vol < 0.55:
                    self._sink_prev_vol = vol
                    _run_cmd(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "0.75"])

            newly_muted = 0
            for nid in list_other_audio_stream_ids():
                if nid in self._muted_stream_ids:
                    continue
                _vol, is_muted = _get_wpctl_vol_mute(str(nid))
                if is_muted is True:
                    # Already muted by user — don't claim ownership so we don't unmute it later
                    continue
                cp = _run_cmd(["wpctl", "set-mute", str(nid), "1"])
                if cp and cp.returncode == 0:
                    self._muted_stream_ids.add(nid)
                    newly_muted += 1

            self._save_state()
            return newly_muted

    def restore(self):
        """Restore every stream and sink setting we modified."""
        with self._lock:
            if not self._active and not self._muted_stream_ids and not self._sink_was_muted and self._sink_prev_vol is None:
                return
            self._active = False
            if shutil.which("wpctl"):
                for nid in list(self._muted_stream_ids):
                    _run_cmd(["wpctl", "set-mute", str(nid), "0"])
                self._muted_stream_ids.clear()
                if self._sink_prev_vol is not None:
                    _run_cmd(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{self._sink_prev_vol:.2f}"])
                    self._sink_prev_vol = None
                if self._sink_was_muted:
                    _run_cmd(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"])
                    self._sink_was_muted = False
            self._clear_state_file()


def recover_stale_muted_audio():
    """If a previous alarm process crashed abruptly, restore any streams it muted."""
    p = muted_state_path()
    if not p.is_file():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        if pid > 1 and os.path.isdir(f"/proc/{pid}"):
            return  # Another alarm is actively ringing right now
        if shutil.which("wpctl"):
            for nid in data.get("muted_stream_ids") or []:
                _run_cmd(["wpctl", "set-mute", str(int(nid)), "0"])
            if data.get("sink_prev_vol") is not None:
                _run_cmd(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{float(data['sink_prev_vol']):.2f}"])
            if data.get("sink_was_muted"):
                _run_cmd(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"])
        p.unlink(missing_ok=True)
    except Exception:
        pass


def build_play_cmd(audio_path: Path) -> list[str] | None:
    """Return command to play `audio_path` through PipeWire (or ALSA fallback)."""
    pw_play = shutil.which("pw-play")
    if pw_play:
        props_json = json.dumps({
            "application.name": ALARM_APP_NAME,
            "node.name": ALARM_NODE_NAME,
        })
        return [
            pw_play,
            "--media-role=Alarm",
            "--volume=1.0",
            f"--properties={props_json}",
            str(audio_path),
        ]
    paplay = shutil.which("paplay")
    if paplay:
        return [paplay, f"--client-name={ALARM_APP_NAME}", str(audio_path)]
    aplay = shutil.which("aplay")
    if aplay and str(audio_path).lower().endswith(".wav"):
        return [aplay, "-q", str(audio_path)]
    return None


def play_once_blocking(kind: str = "countdown", mute_background: bool = True) -> bool:
    """Play a sound once (muting background audio during playback, then restoring)."""
    recover_stale_muted_audio()
    audio_path = ensure_sound_file(kind)
    cmd = build_play_cmd(audio_path)
    if not cmd:
        return False
    muter = BackgroundAudioMuter()
    try:
        if mute_background:
            muter.mute_background()
            time.sleep(0.08)
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        return True
    except Exception:
        return False
    finally:
        if mute_background:
            muter.restore()
