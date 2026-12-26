#!/usr/bin/python3
"""Jonathan-DAR: Zero-Bloat Native Acoustic Radar & RF Proximity for J_OS-Sec.

Rewritten natively for J_OS with ZERO extra dependencies:
  - Pure NumPy DSP (Tukey LFM chirp, zero-phase FFT bandpass, FFT matched-filter
    cross-correlation, Marple FFT Hilbert analytic envelope/phase, O(N) cumsum
    CA-CFAR peak detection, Alpha-Beta tracker, spectral H(f) material estimator)
  - Native PipeWire audio I/O (pw-record / pw-play), active ONLY while scanning
  - Native GTK4 + Cairo displays (tactical radar, waterfall buffer, oscilloscope,
    A-scope + CFAR, FFT echo footprint) matching J_OS live theme
  - Optional Bluetooth RF RSSI approach tracker (graceful when BT is offline)
  - Real measurable physics only (dead synthetic heartbeat heuristics removed)

Safety & Lifecycle:
  - ALWAYS starts in STANDBY (OFF) — never auto-activates.
  - Confirmation modal before toggling ON and before toggling OFF.
  - Publishes atomic state to $XDG_RUNTIME_DIR/j-os-radar-state.json for
    GNOME Shell's J_OS-Sec desktop-switch persistence prompt and Media Guard.
  - Handles SIGUSR1 from J_OS to immediately stop scanning cleanly without
    closing the widget.
"""

import argparse
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave

import cairo
import numpy as np
import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gdk, GLib, Gtk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from jos_theme import escape_markup, install_live_theme, load_jos_settings, read_palette

RUNTIME_DIR = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
STATE_PATH = os.path.join(RUNTIME_DIR, 'j-os-radar-state.json')
SPEED_OF_SOUND = 343.0  # m/s at ~20 C
SAMPLE_RATE = 48000


def write_radar_state(scanning: bool, session_id: str):
    payload = {
        'pid': os.getpid(),
        'scanning': bool(scanning),
        'session_id': session_id or '',
        'updated_at': time.time(),
    }
    try:
        os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.jos-radar-', dir=RUNTIME_DIR)
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh)
        os.replace(tmp, STATE_PATH)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Pure-NumPy DSP Primitives (replaces scipy.signal completely)
# ---------------------------------------------------------------------------

def tukey_window(n: int, alpha: float = 0.1) -> np.ndarray:
    if n <= 1:
        return np.ones(max(0, n), dtype=np.float32)
    if alpha <= 0.0:
        return np.ones(n, dtype=np.float32)
    if alpha >= 1.0:
        return np.hanning(n).astype(np.float32)
    x = np.linspace(0.0, 1.0, n, dtype=np.float64)
    w = np.ones(n, dtype=np.float64)
    first = x < alpha / 2.0
    last = x >= (1.0 - alpha / 2.0)
    w[first] = 0.5 * (1.0 + np.cos(2.0 * np.pi / alpha * (x[first] - alpha / 2.0)))
    w[last] = 0.5 * (1.0 + np.cos(2.0 * np.pi / alpha * (x[last] - 1.0 + alpha / 2.0)))
    return w.astype(np.float32)


def generate_tapered_chirp(min_f: float, max_f: float, duration: float, fs: int, gain: float) -> np.ndarray:
    n = max(16, int(round(duration * fs)))
    t = np.linspace(0.0, duration, n, endpoint=False, dtype=np.float64)
    f0 = min(min_f, max_f)
    f1 = max(min_f, max_f)
    phase = 2.0 * np.pi * (f0 * t + 0.5 * (f1 - f0) / max(1e-6, duration) * (t ** 2))
    sig = np.sin(phase).astype(np.float32) * tukey_window(n, 0.1) * float(gain)
    return sig.astype(np.float32)


def fft_bandpass(sig: np.ndarray, low_hz: float, high_hz: float, fs: int) -> np.ndarray:
    n = len(sig)
    if n < 8:
        return sig.astype(np.float32)
    spec = np.fft.rfft(sig.astype(np.float64))
    freqs = np.fft.rfftfreq(n, d=1.0 / fs)
    mask = np.zeros_like(freqs, dtype=np.float64)
    in_band = (freqs >= low_hz) & (freqs <= high_hz)
    mask[in_band] = 1.0
    # Smooth 200 Hz cosine skirt on both edges to prevent Gibbs ringing
    skirt = 200.0
    lo_edge = (freqs >= max(0.0, low_hz - skirt)) & (freqs < low_hz)
    hi_edge = (freqs > high_hz) & (freqs <= high_hz + skirt)
    if np.any(lo_edge):
        mask[lo_edge] = 0.5 * (1.0 + np.cos(np.pi * (low_hz - freqs[lo_edge]) / skirt))
    if np.any(hi_edge):
        mask[hi_edge] = 0.5 * (1.0 + np.cos(np.pi * (freqs[hi_edge] - high_hz) / skirt))
    return np.fft.irfft(spec * mask, n=n).astype(np.float32)


def matched_filter_hilbert(sig: np.ndarray, ref_chirp: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """FFT matched-filter cross-correlation + Marple FFT Hilbert analytic envelope & phase."""
    n_sig = len(sig)
    n_ref = len(ref_chirp)
    if n_sig <= n_ref or n_ref < 4:
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty

    ref_norm = ref_chirp.astype(np.float64)
    norm = float(np.linalg.norm(ref_norm))
    if norm > 1e-12:
        ref_norm = ref_norm / norm

    n_fft = 1 << (n_sig + n_ref - 1).bit_length()
    corr_full = np.fft.irfft(
        np.fft.rfft(sig.astype(np.float64), n=n_fft) * np.conj(np.fft.rfft(ref_norm, n=n_fft)),
        n=n_fft,
    )
    # Valid alignment matches scipy.signal.correlate(sig, ref, mode='valid')
    valid_len = n_sig - n_ref + 1
    corr = corr_full[:valid_len]

    # Analytic signal via FFT Hilbert transform (Marple 1999)
    n_h = len(corr)
    h_fft = np.fft.fft(corr)
    h_mult = np.zeros(n_h, dtype=np.float64)
    if n_h % 2 == 0:
        h_mult[0] = 1.0
        h_mult[n_h // 2] = 1.0
        h_mult[1:n_h // 2] = 2.0
    else:
        h_mult[0] = 1.0
        h_mult[1:(n_h + 1) // 2] = 2.0
    analytic = np.fft.ifft(h_fft * h_mult)
    return np.abs(analytic).astype(np.float32), np.angle(analytic).astype(np.float32)


def vectorized_ca_cfar(env: np.ndarray, guard: int = 15, train: int = 40, mult: float = 2.5, noise_floor: float = 1e-4):
    """O(N) cumulative-sum Cell-Averaging CFAR peak detector (~10x faster than Python loops)."""
    n = len(env)
    if n < 2 * (guard + train) + 5:
        return np.zeros(n, dtype=np.float32), []
    pad = guard + train
    padded = np.pad(env.astype(np.float64), pad, mode='constant', constant_values=float(noise_floor))
    cs = np.concatenate(([0.0], np.cumsum(padded)))
    idx = np.arange(n) + pad
    left_sum = cs[idx - guard] - cs[idx - guard - train]
    right_sum = cs[idx + guard + train + 1] - cs[idx + guard + 1]
    local_noise = (left_sum + right_sum) / (2.0 * train)
    thresh = (local_noise * float(mult)).astype(np.float32)

    # Local maxima above both dynamic CA-CFAR threshold and 2.5x noise floor
    is_peak = np.zeros(n, dtype=bool)
    is_peak[1:-1] = (
        (env[1:-1] > env[:-2])
        & (env[1:-1] >= env[2:])
        & (env[1:-1] > thresh[1:-1])
        & (env[1:-1] > noise_floor * 2.5)
    )
    peak_indices = np.flatnonzero(is_peak)
    # Non-maximum suppression within 12 samples so one echo doesn't spawn duplicates
    chosen = []
    for p in peak_indices:
        if chosen and (p - chosen[-1]) < 12:
            if env[p] > env[chosen[-1]]:
                chosen[-1] = int(p)
        else:
            chosen.append(int(p))
    return thresh, chosen


# ---------------------------------------------------------------------------
# PipeWire Native Full-Duplex Play+Record (Zero PortAudio / sounddevice)
# ---------------------------------------------------------------------------

def pipewire_playrec(chirp: np.ndarray, total_rec_samples: int, fs: int, stop_event: threading.Event, active_procs: list):
    """Play chirp through PipeWire while simultaneously recording mono float32 from default mic."""
    if not (shutil.which('pw-play') and shutil.which('pw-record')):
        raise RuntimeError('PipeWire CLI tools (pw-play / pw-record) not found.')

    rec_dur = total_rec_samples / float(fs)
    fd, wav_path = tempfile.mkstemp(prefix='.jos-chirp-', suffix='.wav', dir=RUNTIME_DIR)
    os.close(fd)
    rec_proc = None
    play_proc = None
    try:
        # Write 16-bit PCM WAV for ultra-reliable pw-play compatibility
        pcm16 = np.clip(chirp, -1.0, 1.0)
        pcm16_i16 = (pcm16 * 32767.0).astype('<i2')
        with wave.open(wav_path, 'wb') as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(fs)
            wf.writeframes(pcm16_i16.tobytes())

        rec_proc = subprocess.Popen(
            ['pw-record', '--rate', str(fs), '--channels', '1', '--format', 'f32', '-'],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        active_procs[:] = [rec_proc]
        # Brief 25 ms mic settle so direct path is always captured inside recording buffer
        if stop_event.wait(0.025):
            return np.zeros(0, dtype=np.float32)

        play_proc = subprocess.Popen(
            ['pw-play', '--media-role', 'DSP', wav_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        active_procs[:] = [rec_proc, play_proc]

        target_bytes = total_rec_samples * 4
        chunks = []
        got = 0
        deadline = time.monotonic() + rec_dur + 0.65
        while got < target_bytes and not stop_event.is_set() and time.monotonic() < deadline:
            need = min(16384, target_bytes - got)
            data = rec_proc.stdout.read(need)
            if not data:
                break
            chunks.append(data)
            got += len(data)

        raw = b''.join(chunks)
        n_floats = len(raw) // 4
        if n_floats == 0:
            return np.zeros(0, dtype=np.float32)
        return np.frombuffer(raw[:n_floats * 4], dtype='<f4').copy()
    finally:
        for p in (play_proc, rec_proc):
            if p and p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=0.4)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
        active_procs.clear()
        try:
            os.unlink(wav_path)
        except OSError:
            pass


def pipewire_record_only(duration: float, fs: int) -> np.ndarray:
    if not shutil.which('pw-record'):
        return np.zeros(0, dtype=np.float32)
    target_bytes = int(round(duration * fs)) * 4
    proc = subprocess.Popen(
        ['pw-record', '--rate', str(fs), '--channels', '1', '--format', 'f32', '-'],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    chunks = []
    got = 0
    deadline = time.monotonic() + duration + 0.6
    try:
        while got < target_bytes and time.monotonic() < deadline:
            data = proc.stdout.read(min(16384, target_bytes - got))
            if not data:
                break
            chunks.append(data)
            got += len(data)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.4)
            except Exception:
                proc.kill()
    raw = b''.join(chunks)
    n = len(raw) // 4
    return np.frombuffer(raw[:n * 4], dtype='<f4').copy() if n else np.zeros(0, dtype=np.float32)


# ---------------------------------------------------------------------------
# Real Acoustic Target Tracker (Zero Fake Biometric Heuristics)
# ---------------------------------------------------------------------------

class TrackedEcho:
    def __init__(self, tid: int, dist_m: float, amp: float, snr_db: float, phase: float):
        self.id = tid
        self.distance_m = dist_m
        self.velocity_mps = 0.0
        self.amplitude = amp
        self.snr_db = snr_db
        self.confidence = 30.0
        self.missed_frames = 0
        self.age = 1
        self.last_update = time.monotonic()
        self.phase_history = [phase]
        self.phase_std = 0.0
        self.motion_class = 'Acquiring'
        self.material = 'Analyzing'
        # Fixed display angle within forward acoustic lobe (-18..+18 deg)
        self.angle_rad = math.radians(float(np.random.uniform(-16.0, 16.0)))

    def update_motion_classification(self):
        if len(self.phase_history) < 4:
            self.motion_class = 'Acquiring'
            return
        unwrapped = np.unwrap(np.array(self.phase_history, dtype=np.float64))
        x = np.arange(len(unwrapped), dtype=np.float64)
        slope, intercept = np.polyfit(x, unwrapped, 1)
        detrended = unwrapped - (slope * x + intercept)
        p_std = float(np.std(detrended))
        self.phase_std = 0.75 * self.phase_std + 0.25 * p_std if self.age > 4 else p_std

        if abs(self.velocity_mps) >= 0.25:
            self.motion_class = 'Approaching' if self.velocity_mps < 0 else 'Receding'
        elif self.phase_std < 0.08:
            self.motion_class = 'Static Structure'
        elif self.phase_std < 0.35:
            self.motion_class = 'Micro-Motion'
        else:
            self.motion_class = 'Dynamic Target'


class AcousticRadarEngine:
    def __init__(self, on_frame, on_state_changed):
        self._on_frame = on_frame
        self._on_state_changed = on_state_changed
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._active_procs = []
        self._thread = None

        self.running = False
        self.session_id = ''
        self.min_freq = 1800.0
        self.max_freq = 5200.0
        self.chirp_duration = 0.025
        self.ping_rate = 1.0
        self.gain = 0.15
        self.cfar_mult = 2.6
        self.range_scale_m = 10.0
        self.pet_safe = False
        self.auto_mode = True
        self.clutter_filter = False
        self.sonar_mode = 'SEARCH'

        self.calibrated = False
        self.calibrating = False
        self.cal_offset = 0
        self.noise_floor = 0.001
        self.last_error = ''
        self.envelope_history = []
        self.clutter_map = np.zeros(0, dtype=np.float32)
        self.tracks = []
        self.next_tid = 1
        self.approach_hits = 0
        self.last_mode_switch = 0.0

    def start(self):
        with self._lock:
            if self.running:
                return
            self.running = True
            self.session_id = str(uuid.uuid4())
            self.tracks = []
            self.next_tid = 1
            self.envelope_history = []
            self.clutter_map = np.zeros(0, dtype=np.float32)
            self.last_error = ''
            self._stop_event.clear()
        write_radar_state(True, self.session_id)
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        GLib.idle_add(self._on_state_changed, True, '')

    def stop(self, reason: str = ''):
        with self._lock:
            was = self.running
            self.running = False
            self._stop_event.set()
            procs = list(self._active_procs)
        for p in procs:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        write_radar_state(False, '')
        if was:
            GLib.idle_add(self._on_state_changed, False, reason)

    def trigger_calibration(self):
        with self._lock:
            self.calibrating = True
            self.calibrated = False

    def run_noise_survey(self):
        rec = pipewire_record_only(0.25, SAMPLE_RATE)
        if len(rec) < 256:
            return 1800.0, 5200.0
        fft_v = np.abs(np.fft.rfft(rec.astype(np.float64)))
        freqs = np.fft.rfftfreq(len(rec), 1.0 / SAMPLE_RATE)
        best_f0, best_p = 1800.0, float('inf')
        for f0 in range(1500, 14500, 500):
            idx = (freqs >= f0) & (freqs <= f0 + 3400)
            if np.any(idx):
                p = float(np.mean(fft_v[idx] ** 2))
                if p < best_p:
                    best_p = p
                    best_f0 = float(f0)
        return best_f0, best_f0 + 3400.0

    def _loop(self):
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                with self._lock:
                    min_f = self.min_freq
                    max_f = self.max_freq
                    dur = self.chirp_duration
                    gain = min(0.05, self.gain) if self.pet_safe else self.gain
                    if self.pet_safe:
                        min_f = max(12000.0, min_f)
                        max_f = max(min_f + 3000.0, max_f)
                    cfar_m = self.cfar_mult
                    scale_m = self.range_scale_m
                    clutter_on = self.clutter_filter
                    auto = self.auto_mode
                    rate = max(0.3, min(4.0, self.ping_rate))

                # Round-trip audio time + 220 ms PipeWire latency budget
                rec_dur = min(0.70, max(0.32, (2.0 * scale_m / SPEED_OF_SOUND) + 0.24))
                total_samples = int(round(rec_dur * SAMPLE_RATE))
                chirp = generate_tapered_chirp(min_f, max_f, dur, SAMPLE_RATE, gain)

                rec = pipewire_playrec(chirp, total_samples, SAMPLE_RATE, self._stop_event, self._active_procs)
                if self._stop_event.is_set() or len(rec) <= len(chirp) + 64:
                    continue

                peak_rec = float(np.max(np.abs(rec)))
                if peak_rec > 1e-4:
                    rec_norm = rec / peak_rec
                else:
                    rec_norm = rec

                low_cut = max(200.0, min_f - 400.0)
                high_cut = min(SAMPLE_RATE * 0.48, max_f + 400.0)
                filtered = fft_bandpass(rec_norm, low_cut, high_cut, SAMPLE_RATE)
                env, phase_arr = matched_filter_hilbert(filtered, chirp)
                if len(env) < 128:
                    continue

                # Temporal 4-frame SNR stacking
                if self.envelope_history and len(self.envelope_history[0]) != len(env):
                    self.envelope_history.clear()
                self.envelope_history.append(env)
                if len(self.envelope_history) > 4:
                    self.envelope_history.pop(0)
                env_avg = np.mean(self.envelope_history, axis=0).astype(np.float32)

                # Optional static clutter subtraction
                if clutter_on:
                    if len(self.clutter_map) != len(env_avg):
                        self.clutter_map = env_avg.copy()
                    else:
                        self.clutter_map = (0.97 * self.clutter_map + 0.03 * env_avg).astype(np.float32)
                    env_det = np.maximum(0.0, env_avg - self.clutter_map)
                else:
                    env_det = env_avg

                # Direct-path calibration (speaker -> mic t=0 peak inside first 260 ms)
                cal_win = min(int(0.26 * SAMPLE_RATE), len(env_avg))
                dp_idx = int(np.argmax(env_avg[:cal_win]))
                dp_val = float(env_avg[dp_idx])
                cal_warn = ''
                if dp_val < 0.004:
                    cal_warn = 'Weak direct-path echo (check speaker/mic volume)'
                    if not self.calibrated:
                        self.cal_offset = 0
                elif not self.calibrated or self.calibrating:
                    self.cal_offset = dp_idx
                    self.calibrated = True
                    self.calibrating = False

                guard_s = max(int(0.003 * SAMPLE_RATE), int(1.5 * SAMPLE_RATE / max(200.0, max_f - min_f)))
                start_bin = min(len(env_det) - 1, self.cal_offset + guard_s)
                post_env = env_det[start_bin:]
                post_phase = phase_arr[start_bin:]

                if len(post_env) > 0:
                    nf = float(np.median(post_env))
                    self.noise_floor = max(1e-6, 0.92 * self.noise_floor + 0.08 * nf)

                cfar_arr, peaks = vectorized_ca_cfar(post_env, guard=15, train=40, mult=cfar_m, noise_floor=self.noise_floor)

                dets = []
                for p_idx in peaks:
                    delay_s = (start_bin - self.cal_offset) + p_idx
                    dist_m = (delay_s / float(SAMPLE_RATE)) * SPEED_OF_SOUND / 2.0
                    if 0.25 <= dist_m <= scale_m + 1.5:
                        amp = float(post_env[p_idx])
                        snr_db = 20.0 * math.log10(max(amp, 1e-6) / max(self.noise_floor, 1e-6))
                        dets.append((dist_m, amp, snr_db, float(post_phase[p_idx])))

                self._update_tracks(dets)

                # Spectral footprint H(f) for nearest confirmed target
                confirmed = [t for t in self.tracks if t.confidence >= 45.0]
                footprint = []
                if confirmed:
                    nearest = min(confirmed, key=lambda t: t.distance_m)
                    d_samp = int(round((2.0 * nearest.distance_m / SPEED_OF_SOUND) * SAMPLE_RATE))
                    t_start = self.cal_offset + d_samp
                    if t_start + len(chirp) < len(rec_norm):
                        seg = rec_norm[t_start:t_start + len(chirp)]
                        fe = np.abs(np.fft.rfft(seg))
                        fc = np.abs(np.fft.rfft(chirp))
                        tf = fe / (fc + 1e-5)
                        mtf = float(np.max(tf)) or 1.0
                        ntf = tf / mtf
                        step = max(1, len(ntf) // 48)
                        footprint = ntf[::step][:48].tolist()
                        freqs_tf = np.linspace(min_f, max_f, len(ntf))
                        slope = float(np.polyfit(freqs_tf, ntf, 1)[0])
                        if slope < -2e-5:
                            nearest.material = 'Soft / Absorbent'
                        elif nearest.phase_std > 0.25:
                            nearest.material = 'Scattered / Dynamic'
                        else:
                            nearest.material = 'Hard / Reflective'

                # Autonomous Search <-> Approach mode transitions
                if auto and not self.pet_safe:
                    now_m = time.monotonic()
                    if confirmed:
                        closest = min(t.distance_m for t in confirmed)
                        if closest < 3.5:
                            self.approach_hits += 1
                        else:
                            self.approach_hits = max(0, self.approach_hits - 1)
                        if closest < 3.5 and self.sonar_mode == 'SEARCH' and self.approach_hits >= 3:
                            self.sonar_mode = 'APPROACH'
                            self.last_mode_switch = now_m
                            with self._lock:
                                self.min_freq = 7000.0
                                self.max_freq = 13500.0
                                self.chirp_duration = 0.012
                                self.ping_rate = 2.5
                                self.gain = 0.06
                            self.envelope_history.clear()
                        elif closest > 5.0 and self.sonar_mode == 'APPROACH' and (now_m - self.last_mode_switch > 4.0):
                            self._reset_search_mode(now_m)
                    elif self.sonar_mode == 'APPROACH' and (now_m - self.last_mode_switch > 4.0):
                        self._reset_search_mode(now_m)

                # Downsample profiles for crisp Cairo rendering
                max_bins = min(len(post_env), int(round((2.0 * scale_m / SPEED_OF_SOUND) * SAMPLE_RATE)))
                env_slice = post_env[:max(1, max_bins)]
                cfar_slice = cfar_arr[:max(1, max_bins)]
                step_p = max(1, len(env_slice) // 220)
                env_plot = env_slice[::step_p][:220]
                cfar_plot = cfar_slice[::step_p][:220]
                emax = float(np.max(env_plot)) if len(env_plot) and float(np.max(env_plot)) > 1e-6 else 1.0

                step_o = max(1, len(rec_norm) // 240)
                osc_plot = rec_norm[::step_o][:240].tolist()

                frame = {
                    'sonar_mode': self.sonar_mode,
                    'noise_floor': self.noise_floor,
                    'cal_warn': cal_warn,
                    'scale_m': scale_m,
                    'targets': [
                        {
                            'id': t.id,
                            'distance_m': t.distance_m,
                            'velocity_mps': t.velocity_mps,
                            'snr_db': t.snr_db,
                            'phase_std': t.phase_std,
                            'motion': t.motion_class,
                            'material': t.material,
                            'angle_rad': t.angle_rad,
                        }
                        for t in confirmed
                    ],
                    'waterfall_row': (env_plot / emax).clip(0.0, 1.0).tolist(),
                    'ascope_env': (env_plot / emax).clip(0.0, 1.0).tolist(),
                    'ascope_cfar': (cfar_plot / emax).clip(0.0, 1.2).tolist(),
                    'osc': osc_plot,
                    'footprint': footprint,
                    'error': '',
                }
                GLib.idle_add(self._on_frame, frame)

                elapsed = time.monotonic() - t0
                sleep_s = max(0.05, (1.0 / rate) - elapsed)
                self._stop_event.wait(sleep_s)
            except Exception as exc:
                GLib.idle_add(self._on_frame, {'error': str(exc)})
                self._stop_event.wait(1.0)

    def _reset_search_mode(self, now_m: float):
        self.sonar_mode = 'SEARCH'
        self.last_mode_switch = now_m
        self.approach_hits = 0
        with self._lock:
            self.min_freq = 1800.0
            self.max_freq = 5200.0
            self.chirp_duration = 0.025
            self.ping_rate = 1.0
            self.gain = 0.15
        self.envelope_history.clear()

    def _update_tracks(self, detections):
        now = time.monotonic()
        matched = set()
        for tr in self.tracks:
            dt = max(0.1, now - tr.last_update)
            pred = tr.distance_m + tr.velocity_mps * dt
            best_i, best_d = -1, 1.5
            for i, d in enumerate(detections):
                if i in matched:
                    continue
                diff = abs(d[0] - pred)
                if diff < best_d:
                    best_d = diff
                    best_i = i
            if best_i >= 0:
                matched.add(best_i)
                z, amp, snr_db, ph = detections[best_i]
                res = z - pred
                tr.distance_m = max(0.1, pred + 0.6 * res)
                tr.velocity_mps = float(np.clip(tr.velocity_mps + (0.25 / dt) * res, -8.0, 8.0))
                tr.amplitude = amp
                tr.snr_db = snr_db
                tr.confidence = min(100.0, tr.confidence + 18.0)
                tr.missed_frames = 0
                tr.age += 1
                tr.last_update = now
                tr.phase_history.append(ph)
                if len(tr.phase_history) > 40:
                    tr.phase_history.pop(0)
                tr.update_motion_classification()
            else:
                tr.missed_frames += 1
                tr.confidence = max(0.0, tr.confidence - 14.0)

        self.tracks = [t for t in self.tracks if t.missed_frames < 5 and t.confidence > 5.0]
        for i, d in enumerate(detections):
            if i not in matched:
                self.tracks.append(TrackedEcho(self.next_tid, d[0], d[1], d[2], d[3]))
                self.next_tid += 1


# ---------------------------------------------------------------------------
# Optional Bluetooth RSSI Scanner (Graceful when bluez/adapter offline)
# ---------------------------------------------------------------------------

class BluetoothProximity:
    RSSI_RE = re.compile(r'(?:\[CHG\]|\[NEW\])\s+Device\s+([0-9A-Fa-f:]{17})\s+RSSI:\s+(-?\d+)')

    def __init__(self):
        self.available = False
        self.status_text = 'Checking Bluetooth…'
        self._devices = {}
        self._lock = threading.Lock()
        self._proc = None
        self._running = False

    def start(self):
        if self._running or not shutil.which('bluetoothctl'):
            self.status_text = 'bluetoothctl unavailable (Acoustic-only mode)'
            return
        try:
            cp = subprocess.run(['bluetoothctl', 'show'], capture_output=True, text=True, timeout=2)
            if cp.returncode != 0 or 'Controller' not in (cp.stdout or ''):
                self.available = False
                self.status_text = 'No active Bluetooth adapter (Acoustic-only mode)'
                return
        except Exception:
            self.available = False
            self.status_text = 'Bluetooth daemon inactive (Acoustic-only mode)'
            return

        self.available = True
        self.status_text = 'Bluetooth RSSI monitor active'
        self._running = True
        threading.Thread(target=self._loop, daemon=True).start()

    def stop(self):
        self._running = False
        if self._proc and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=0.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass

    def _loop(self):
        try:
            self._proc = subprocess.Popen(
                ['bluetoothctl'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            self._proc.stdin.write('scan on\n')
            self._proc.stdin.flush()
            while self._running:
                ln = self._proc.stdout.readline()
                if not ln:
                    break
                m = self.RSSI_RE.search(ln)
                if m:
                    mac = m.group(1).upper()
                    rssi = int(m.group(2))
                    self._update(mac, rssi)
        except Exception:
            self.available = False
            self.status_text = 'Bluetooth scanner stopped (Acoustic-only mode)'

    def _update(self, mac: str, rssi: int):
        now = time.monotonic()
        dist_m = 10.0 ** ((-59.0 - float(rssi)) / 24.0)
        with self._lock:
            d = self._devices.get(mac)
            if not d:
                self._devices[mac] = {'mac': mac, 'rssi': rssi, 'dist_m': dist_m, 'vel': 0.0, 'ts': now, 'hist': [(now, dist_m)]}
            else:
                d['rssi'] = rssi
                d['ts'] = now
                d['dist_m'] = 0.6 * d['dist_m'] + 0.4 * dist_m
                d['hist'].append((now, d['dist_m']))
                if len(d['hist']) > 6:
                    d['hist'].pop(0)
                if len(d['hist']) >= 3:
                    ts = np.array([x[0] for x in d['hist']])
                    ds = np.array([x[1] for x in d['hist']])
                    if ts[-1] - ts[0] > 0.1:
                        slope = float(np.polyfit(ts - ts[0], ds, 1)[0])
                        d['vel'] = 0.5 * d['vel'] + 0.5 * slope

    def snapshot(self):
        now = time.monotonic()
        with self._lock:
            stale = [m for m, d in self._devices.items() if now - d['ts'] > 15.0]
            for m in stale:
                del self._devices[m]
            return sorted(
                (dict(d) for d in self._devices.values()),
                key=lambda x: x['dist_m'],
            )


# ---------------------------------------------------------------------------
# GTK4 + Cairo UI
# ---------------------------------------------------------------------------

def parse_hex_rgb(hex_str: str, fallback=(0.33, 0.90, 1.0)):
    s = str(hex_str or '').strip()
    if s.startswith('#') and len(s) == 7:
        try:
            return (int(s[1:3], 16) / 255.0, int(s[3:5], 16) / 255.0, int(s[5:7], 16) / 255.0)
        except ValueError:
            pass
    return fallback


class JonathanDarWindow(Adw.ApplicationWindow):
    def __init__(self, app, pinned=False):
        super().__init__(application=app, title='Jonathan-DAR — J_OS Acoustic Radar')
        self.set_default_size(980, 680)
        self.add_css_class('jos-app')
        if pinned:
            self.set_decorated(False)

        self._settings = load_jos_settings()
        self._theme_provider = install_live_theme(self._settings)
        self._palette = read_palette(self._settings)
        self._accent_rgb = parse_hex_rgb(self._palette['accent'])

        self._sweep_rad = 0.0
        self._last_anim = time.monotonic()
        self._visual_targets = []
        self._latest_frame = None
        self._wf_w = 220
        self._wf_h = 260
        self._wf_buf = bytearray(self._wf_w * self._wf_h * 4)
        self._wf_surface = cairo.ImageSurface.create_for_data(
            self._wf_buf, cairo.FORMAT_ARGB32, self._wf_w, self._wf_h, self._wf_w * 4
        )
        self._clear_waterfall()

        self._engine = AcousticRadarEngine(self._on_engine_frame, self._on_engine_state)
        self._bt = BluetoothProximity()
        self._bt.start()
        self._anim_id = 0

        # Ensure state file starts cleanly as STANDBY
        write_radar_state(False, '')

        # SIGUSR1 handler so GNOME Shell can cleanly stop active radar (desktop switch / media guard)
        try:
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGUSR1, self._on_sigusr1)
        except Exception:
            pass

        self._build_ui()
        self._anim_id = GLib.timeout_add(50, self._on_anim_tick)
        self.connect('close-request', self._on_close)

    def _on_sigusr1(self):
        self._engine.stop('Stopped by J_OS safety guard.')
        return GLib.SOURCE_CONTINUE

    def _on_close(self, *_args):
        if self._anim_id:
            GLib.source_remove(self._anim_id)
            self._anim_id = 0
        self._engine.stop()
        self._bt.stop()
        write_radar_state(False, '')
        return False

    def _clear_waterfall(self):
        for i in range(0, len(self._wf_buf), 4):
            self._wf_buf[i] = 16      # B
            self._wf_buf[i + 1] = 10  # G
            self._wf_buf[i + 2] = 5   # R
            self._wf_buf[i + 3] = 255 # A

    def _build_ui(self):
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for m in ('start', 'end', 'top', 'bottom'):
            getattr(root, f'set_margin_{m}')(10)
        self.set_content(root)

        # Header Strip
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hdr.add_css_class('jos-panel')
        tcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1, hexpand=True)
        tlbl = Gtk.Label(label='JONATHAN-DAR // J_OS-Sec ACOUSTIC RADAR', xalign=0)
        tlbl.add_css_class('jos-title')
        tcol.append(tlbl)
        self._sub_lbl = Gtk.Label(label='STANDBY (OFF) · Manual activation required · Zero background audio/CPU', xalign=0, ellipsize=3)
        self._sub_lbl.add_css_class('jos-muted')
        tcol.append(self._sub_lbl)
        hdr.append(tcol)

        self._state_badge = Gtk.Label(label='STANDBY')
        self._state_badge.add_css_class('jos-badge')
        hdr.append(self._state_badge)

        self._mode_badge = Gtk.Label(label='SEARCH')
        self._mode_badge.add_css_class('jos-badge')
        hdr.append(self._mode_badge)

        self._toggle_btn = Gtk.Button(label='Start Scanner…')
        self._toggle_btn.add_css_class('jos-accent-btn')
        self._toggle_btn.connect('clicked', self._on_toggle_clicked)
        hdr.append(self._toggle_btn)
        root.append(hdr)

        # Body Split (Left: Radar + Waterfall | Right: Targets + Charts + Controls)
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, vexpand=True)
        root.append(body)

        # Left Tactical Column
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        left.add_css_class('jos-panel')
        left.set_size_request(330, -1)

        scale_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        sl = Gtk.Label(label='RADAR & WATERFALL', xalign=0, hexpand=True)
        sl.add_css_class('jos-title')
        scale_row.append(sl)
        self._scale_btns = {}
        for m in (3.0, 10.0, 25.0):
            b = Gtk.Button(label=f'{int(m)}m')
            b.connect('clicked', lambda _b, val=m: self._set_scale(val))
            scale_row.append(b)
            self._scale_btns[m] = b
        left.append(scale_row)

        self._radar_area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self._radar_area.set_content_height(250)
        self._radar_area.set_draw_func(self._draw_radar)
        left.append(self._radar_area)

        wf_lbl = Gtk.Label(label='RANGE WATERFALL', xalign=0)
        wf_lbl.add_css_class('jos-muted')
        left.append(wf_lbl)

        self._wf_area = Gtk.DrawingArea(hexpand=True)
        self._wf_area.set_content_height(155)
        self._wf_area.set_draw_func(self._draw_waterfall)
        left.append(self._wf_area)
        body.append(left)

        # Right Telemetry & Controls Column
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True, vexpand=True)
        body.append(right)

        # Targets + BT Notebook
        nb = Gtk.Notebook()
        nb.set_size_request(-1, 145)
        self._targets_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sc1 = Gtk.ScrolledWindow(vexpand=True)
        sc1.set_child(self._targets_box)
        nb.append_page(sc1, Gtk.Label(label='Acoustic Echo Tracks'))

        self._bt_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sc2 = Gtk.ScrolledWindow(vexpand=True)
        sc2.set_child(self._bt_box)
        nb.append_page(sc2, Gtk.Label(label='Bluetooth RF Proximity'))
        right.append(nb)

        # 3-in-1 Cairo DSP Charts
        chart_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, vexpand=True)
        chart_card.add_css_class('jos-panel')
        clbl = Gtk.Label(label='LIVE DSP: OSCILLOSCOPE  |  A-SCOPE + CA-CFAR  |  FFT SPECTRUM', xalign=0)
        clbl.add_css_class('jos-muted')
        chart_card.append(clbl)
        self._chart_area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self._chart_area.set_content_height(150)
        self._chart_area.set_draw_func(self._draw_charts)
        chart_card.append(self._chart_area)
        right.append(chart_card)

        # Controls Card
        ctrl = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        ctrl.add_css_class('jos-panel')
        top_toggles = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._chk_auto = Gtk.CheckButton(label='Auto Search/Approach', active=True)
        self._chk_clutter = Gtk.CheckButton(label='Static Clutter Filter', active=False)
        self._chk_pet = Gtk.CheckButton(label='Pet-Safe (12kHz+, <=5%)', active=False)
        for chk in (self._chk_auto, self._chk_clutter, self._chk_pet):
            chk.connect('toggled', self._apply_settings)
            top_toggles.append(chk)
        ctrl.append(top_toggles)

        sgrid = Gtk.Grid(column_spacing=10, row_spacing=4)
        self._gain_adj = Gtk.Adjustment(value=15, lower=1, upper=60, step_increment=1)
        self._cfar_adj = Gtk.Adjustment(value=26, lower=15, upper=50, step_increment=1)
        self._minf_adj = Gtk.Adjustment(value=1800, lower=1000, upper=15000, step_increment=200)
        self._maxf_adj = Gtk.Adjustment(value=5200, lower=2000, upper=18000, step_increment=200)

        for r, (l1, a1, l2, a2) in enumerate([
            ('Gain %', self._gain_adj, 'CFAR x0.1', self._cfar_adj),
            ('Min Hz', self._minf_adj, 'Max Hz', self._maxf_adj),
        ]):
            sgrid.attach(Gtk.Label(label=l1, xalign=0), 0, r, 1, 1)
            sc_a = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=a1, hexpand=True, digits=0)
            a1.connect('value-changed', self._apply_settings)
            sgrid.attach(sc_a, 1, r, 1, 1)
            sgrid.attach(Gtk.Label(label=l2, xalign=0), 2, r, 1, 1)
            sc_b = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=a2, hexpand=True, digits=0)
            a2.connect('value-changed', self._apply_settings)
            sgrid.attach(sc_b, 3, r, 1, 1)
        ctrl.append(sgrid)

        act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        cal_btn = Gtk.Button(label='Recalibrate Direct Path')
        cal_btn.connect('clicked', lambda *_: self._engine.trigger_calibration())
        surv_btn = Gtk.Button(label='Quiet-Band Noise Survey')
        surv_btn.connect('clicked', self._on_noise_survey)
        act_row.append(cal_btn)
        act_row.append(surv_btn)
        ctrl.append(act_row)
        right.append(ctrl)

        self._set_scale(10.0)
        self._refresh_target_tables()

    def _set_scale(self, meters: float):
        with self._engine._lock:
            self._engine.range_scale_m = meters
        for m, b in self._scale_btns.items():
            if m == meters:
                b.add_css_class('jos-accent-btn')
            else:
                b.remove_css_class('jos-accent-btn')

    def _apply_settings(self, *_args):
        with self._engine._lock:
            self._engine.auto_mode = self._chk_auto.get_active()
            self._engine.clutter_filter = self._chk_clutter.get_active()
            self._engine.pet_safe = self._chk_pet.get_active()
            self._engine.gain = float(self._gain_adj.get_value()) / 100.0
            self._engine.cfar_mult = float(self._cfar_adj.get_value()) / 10.0
            f0 = float(self._minf_adj.get_value())
            f1 = max(f0 + 1000.0, float(self._maxf_adj.get_value()))
            self._engine.min_freq = f0
            self._engine.max_freq = f1

    def _on_noise_survey(self, btn):
        btn.set_sensitive(False)
        self._sub_lbl.set_text('Running passive 250ms ambient noise survey…')

        def _worker():
            f0, f1 = self._engine.run_noise_survey()
            GLib.idle_add(lambda: (
                self._minf_adj.set_value(f0),
                self._maxf_adj.set_value(f1),
                self._apply_settings(),
                btn.set_sensitive(True),
                self._sub_lbl.set_text(f'Quietest band selected: {int(f0)}–{int(f1)} Hz'),
            ))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_toggle_clicked(self, *_args):
        if self._engine.running:
            dlg = Adw.MessageDialog(
                transient_for=self,
                heading='Stop Jonathan-DAR Scanner?',
                body='Confirm turning OFF active acoustic emission and returning Jonathan-DAR to Standby.',
            )
            dlg.add_response('cancel', 'Cancel')
            dlg.add_response('stop', 'Stop Scanner')
            dlg.set_response_appearance('stop', Adw.ResponseAppearance.DESTRUCTIVE)

            def _resp(_d, r):
                if r == 'stop':
                    self._engine.stop('Stopped by user.')

            dlg.connect('response', _resp)
            dlg.present()
        else:
            dlg = Adw.MessageDialog(
                transient_for=self,
                heading='Start Active Acoustic Scanner?',
                body='Jonathan-DAR will emit acoustic chirp sweeps through your speakers and record reflections via your microphone. Proceed?',
            )
            dlg.add_response('cancel', 'Cancel')
            dlg.add_response('start', 'Start Scanner')
            dlg.set_response_appearance('start', Adw.ResponseAppearance.SUGGESTED)

            def _resp(_d, r):
                if r == 'start':
                    self._apply_settings()
                    self._engine.start()

            dlg.connect('response', _resp)
            dlg.present()

    def _on_engine_state(self, running: bool, reason: str):
        if running:
            self._toggle_btn.set_label('Stop Scanner…')
            self._state_badge.set_text('ACTIVE')
            self._state_badge.add_css_class('jos-sev-ok')
            self._sub_lbl.set_text('Active acoustic sonar running via PipeWire (48 kHz)')
        else:
            self._toggle_btn.set_label('Start Scanner…')
            self._state_badge.set_text('STANDBY')
            self._state_badge.remove_css_class('jos-sev-ok')
            self._sub_lbl.set_text(reason or 'STANDBY (OFF) · Manual activation required')
        return GLib.SOURCE_REMOVE

    def _on_engine_frame(self, frame: dict):
        if frame.get('error'):
            self._sub_lbl.set_text(f'Audio warning: {frame["error"]}')
            return GLib.SOURCE_REMOVE
        self._latest_frame = frame
        self._mode_badge.set_text(frame.get('sonar_mode', 'SEARCH'))
        if frame.get('cal_warn'):
            self._sub_lbl.set_text(frame['cal_warn'])
        else:
            self._sub_lbl.set_text(
                f'ACTIVE · 48 kHz · Noise floor: {frame["noise_floor"]:.5f} · Tracks: {len(frame["targets"])}'
            )

        # Sync visual blips
        for t in frame['targets']:
            ex = next((v for v in self._visual_targets if v['id'] == t['id']), None)
            if ex:
                ex.update({'distance_m': t['distance_m'], 'velocity_mps': t['velocity_mps'], 'life': 1.0})
            else:
                self._visual_targets.append({
                    'id': t['id'],
                    'distance_m': t['distance_m'],
                    'velocity_mps': t['velocity_mps'],
                    'angle_rad': t['angle_rad'],
                    'life': 1.0,
                })

        self._push_waterfall_row(frame.get('waterfall_row', []), frame.get('sonar_mode') == 'APPROACH')
        self._refresh_target_tables()
        self._chart_area.queue_draw()
        self._wf_area.queue_draw()
        return GLib.SOURCE_REMOVE

    def _push_waterfall_row(self, row_vals: list, approach: bool):
        if not row_vals:
            return
        stride = self._wf_w * 4
        # Shift buffer down by 2 rows
        self._wf_buf[stride * 2:] = self._wf_buf[:-stride * 2]
        n_v = len(row_vals)
        for x in range(self._wf_w):
            v = row_vals[min(n_v - 1, int(x * n_v / self._wf_w))]
            inten = min(255, max(0, int(v * 255 * 1.4)))
            if approach:
                r, g, b = inten, int(inten * 0.48), int(inten * 0.12)
            else:
                r, g, b = int(inten * 0.12), int(inten * 0.78), inten
            for ry in (0, 1):
                off = ry * stride + x * 4
                self._wf_buf[off] = b
                self._wf_buf[off + 1] = g
                self._wf_buf[off + 2] = r
                self._wf_buf[off + 3] = 255
        self._wf_surface.mark_dirty()

    def _on_anim_tick(self):
        now = time.monotonic()
        dt = now - self._last_anim
        self._last_anim = now
        if self._engine.running:
            self._sweep_rad = (self._sweep_rad + dt * 2.2) % (2.0 * math.pi)
            for vt in self._visual_targets:
                vt['life'] = max(0.0, vt['life'] - 0.35 * dt)
            self._visual_targets = [v for v in self._visual_targets if v['life'] > 0.05]
            self._radar_area.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _refresh_target_tables(self):
        while (c := self._targets_box.get_first_child()) is not None:
            self._targets_box.remove(c)
        targets = (self._latest_frame or {}).get('targets', [])
        if not targets:
            msg = 'Scanning for acoustic reflections…' if self._engine.running else 'Scanner in STANDBY — click "Start Scanner…" to activate.'
            lbl = Gtk.Label(label=msg, xalign=0)
            lbl.add_css_class('jos-muted')
            lbl.set_margin_start(8)
            lbl.set_margin_top(8)
            self._targets_box.append(lbl)
        else:
            for t in targets:
                line = (
                    f'T#{t["id"]}  |  {t["distance_m"]:.2f} m  |  '
                    f'{t["velocity_mps"]:+.2f} m/s  |  SNR {t["snr_db"]:.1f} dB  |  '
                    f'Phase σ {t["phase_std"]:.2f} rad  |  {t["motion"]} · {t["material"]}'
                )
                l = Gtk.Label(label=line, xalign=0)
                l.add_css_class('jos-mono')
                l.set_margin_start(8)
                self._targets_box.append(l)

        while (c := self._bt_box.get_first_child()) is not None:
            self._bt_box.remove(c)
        if not self._bt.available:
            lbl = Gtk.Label(label=self._bt.status_text, xalign=0)
            lbl.add_css_class('jos-muted')
            lbl.set_margin_start(8)
            lbl.set_margin_top(8)
            self._bt_box.append(lbl)
        else:
            devs = self._bt.snapshot()
            if not devs:
                lbl = Gtk.Label(label='Bluetooth active — listening for nearby RF RSSI signatures…', xalign=0)
                lbl.add_css_class('jos-muted')
                lbl.set_margin_start(8)
                self._bt_box.append(lbl)
            else:
                for d in devs[:12]:
                    tag = 'APPROACHING' if d['vel'] < -0.08 else ('RECEDING' if d['vel'] > 0.08 else 'STATIC')
                    l = Gtk.Label(
                        label=f'{d["mac"]}  |  {d["rssi"]} dBm  |  ~{d["dist_m"]:.1f} m  |  {d["vel"]:+.2f} m/s ({tag})',
                        xalign=0,
                    )
                    l.add_css_class('jos-mono')
                    l.set_margin_start(8)
                    self._bt_box.append(l)

    def _draw_radar(self, _area, cr, w, h):
        cr.set_source_rgb(0.02, 0.04, 0.07)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        cx, cy = w / 2.0, h / 2.0
        radius = max(20.0, min(cx, cy) - 14.0)
        ar, ag, ab = self._accent_rgb
        scale_m = self._engine.range_scale_m

        # Concentric rings + crosshairs
        for i in range(1, 5):
            r = radius * (i / 4.0)
            cr.set_source_rgba(ar, ag, ab, 0.45 if i == 4 else 0.18)
            cr.set_line_width(1.2 if i == 4 else 0.8)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.stroke()
            cr.set_source_rgba(0.75, 0.90, 0.96, 0.55)
            cr.set_font_size(9)
            cr.move_to(cx + 3, cy - r + 10)
            cr.show_text(f'{scale_m * i / 4.0:.1f}m')

        cr.set_source_rgba(ar, ag, ab, 0.12)
        cr.set_line_width(0.8)
        for deg in range(0, 360, 30):
            rad = math.radians(deg)
            cr.move_to(cx, cy)
            cr.line_to(cx + math.cos(rad) * radius, cy + math.sin(rad) * radius)
            cr.stroke()

        # Target blips
        for vt in self._visual_targets:
            tr = (vt['distance_m'] / max(0.5, scale_m)) * radius
            if tr > radius:
                continue
            ang = vt['angle_rad'] - math.pi / 2.0
            tx = cx + math.cos(ang) * tr
            ty = cy + math.sin(ang) * tr
            cr.set_source_rgba(ar, ag, ab, vt['life'])
            cr.arc(tx, ty, 5.0, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(0.95, 0.98, 1.0, vt['life'])
            cr.set_font_size(9)
            cr.move_to(tx + 8, ty + 3)
            cr.show_text(f'T{vt["id"]} {vt["distance_m"]:.1f}m')

        # Sweep line (only animate brightly when active)
        if self._engine.running:
            ang = self._sweep_rad - math.pi / 2.0
            cr.set_source_rgba(ar, ag, ab, 0.95)
            cr.set_line_width(2.0)
            cr.move_to(cx, cy)
            cr.line_to(cx + math.cos(ang) * radius, cy + math.sin(ang) * radius)
            cr.stroke()
        else:
            cr.set_source_rgba(0.8, 0.9, 0.95, 0.45)
            cr.set_font_size(12)
            cr.move_to(cx - 32, cy + 4)
            cr.show_text('STANDBY')

    def _draw_waterfall(self, _area, cr, w, h):
        cr.save()
        cr.scale(w / float(self._wf_w), h / float(self._wf_h))
        cr.set_source_surface(self._wf_surface, 0, 0)
        cr.paint()
        cr.restore()

    def _draw_charts(self, _area, cr, w, h):
        cr.set_source_rgb(0.02, 0.04, 0.07)
        cr.rectangle(0, 0, w, h)
        cr.fill()

        ar, ag, ab = self._accent_rgb
        pw = w / 3.0
        for i in (1, 2):
            cr.set_source_rgba(ar, ag, ab, 0.22)
            cr.set_line_width(1.0)
            cr.move_to(pw * i, 6)
            cr.line_to(pw * i, h - 6)
            cr.stroke()

        f = self._latest_frame or {}
        self._draw_polyline(cr, f.get('osc', []), 6, pw - 6, h, (0.35, 0.95, 0.65), signed=True)
        self._draw_polyline(cr, f.get('ascope_env', []), pw + 6, pw * 2 - 6, h, (ar, ag, ab), signed=False)
        self._draw_polyline(cr, f.get('ascope_cfar', []), pw + 6, pw * 2 - 6, h, (0.98, 0.45, 0.45), signed=False)
        self._draw_polyline(cr, f.get('footprint', []), pw * 2 + 6, w - 6, h, (0.98, 0.80, 0.35), signed=False)

    def _draw_polyline(self, cr, vals, x0, x1, h, rgb, signed=False):
        n = len(vals)
        if n < 2:
            return
        cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.92)
        cr.set_line_width(1.3)
        span = max(1.0, x1 - x0)
        for i, v in enumerate(vals):
            x = x0 + (i / float(n - 1)) * span
            if signed:
                y = (h * 0.5) - max(-1.0, min(1.0, float(v))) * (h * 0.42)
            else:
                y = (h - 10) - max(0.0, min(1.0, float(v))) * (h - 20)
            if i == 0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
        cr.stroke()


class JonathanDarApp(Adw.Application):
    def __init__(self, pinned=False):
        super().__init__(application_id='org.jos.RadarSlot' if pinned else 'org.jos.Radar')
        self._pinned = pinned

    def do_activate(self):
        win = self.props.active_window
        if not win:
            win = JonathanDarWindow(self, pinned=self._pinned)
        win.present()


def main():
    parser = argparse.ArgumentParser(description='Jonathan-DAR — J_OS Native Acoustic Radar')
    parser.add_argument('--pinned', action='store_true', help='Run as embedded J_OS-Sec workspace widget')
    args, unknown = parser.parse_known_args()
    app = JonathanDarApp(pinned=args.pinned)
    return app.run([sys.argv[0]] + unknown)


if __name__ == '__main__':
    sys.exit(main())
