"""
SurroundSplit - play different surround channels on different Bluetooth speakers (Windows).

Captures audio from a source (normally a virtual 7.1 device such as VB-CABLE set as the
Windows default) and sends it to 1-8 speakers placed anywhere around you: each source
channel is panned to the speakers nearest its own direction. Every speaker has its own delay + volume, and each output stream
uses an adaptive resampler so the speakers don't drift apart over a long movie.

Requires: Windows 10/11, Python 3.9+, `pip install pyaudiowpatch numpy`
"""

import hmac
import json
import logging
import os
import queue
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tkinter as tk
from tkinter import ttk, messagebox

import numpy as np

import webui

try:
    from scipy.signal import butter, sosfilt
except ImportError:          # bass redirect is skipped without scipy; LFE still goes to the sub
    butter = sosfilt = None

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # lets the DSP part be imported/tested on non-Windows machines
    pyaudio = None

if getattr(sys, "frozen", False):          # packaged .exe: keep settings/log next to it
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "surroundsplit.json")
LOG_PATH = os.path.join(APP_DIR, "surroundsplit.log")
log = logging.getLogger("surroundsplit")
STALL_SECONDS = 2.0       # a speaker that hasn't asked for audio this long gets restarted
RESTART_EVERY = 5.0
REMOTE_PORT = 8642        # phone remote: http://<this PC>:8642
VOL_MATCH_MIN = 40        # auto volume match never sets a speaker below / above these
VOL_MATCH_MAX = 150

MAX_SPEAKERS = 8
SPEAKER_COLORS = ["#e8590c", "#1c7ed6", "#2f9e44", "#ae3ec9", "#f08c00", "#0ca678", "#e64980", "#5f3dc4"]
BASE_LATENCY_MS = 60      # safety buffer on top of each speaker's own delay
JUMP_MS = 60              # buffer error larger than this is fixed instantly (pad/drop)
DRIFT_GAIN = 0.05         # proportional gain of the clock-drift controller
MAX_CORRECTION = 0.005    # never bend playback speed more than 0.5 %
C = 0.7071
CROSSOVER_HZ = 80         # bass below this from every channel goes to the subwoofer device

CHANNEL_LAYOUTS = {1: "mono", 2: "stereo", 4: "quad", 6: "5.1", 8: "7.1"}


# --------------------------------------------------------------------------------------
# Channel mixing
# --------------------------------------------------------------------------------------
# Where each Windows source channel "lives", in degrees: 0 = straight ahead (the screen),
# positive = to your right, +-180 = directly behind. None = LFE (no direction).
# Windows channel order: FL FR FC LFE BL BR SL SR (5.1 uses the first six, quad FL FR BL BR).
SOURCE_ANGLES = {
    1: [0],
    2: [-30, 30],
    4: [-30, 30, -135, 135],
    6: [-30, 30, 0, None, -110, 110],
    8: [-30, 30, 0, None, -150, 150, -90, 90],
}
CHANNEL_GUIDES = [("FL", -30), ("FR", 30), ("C", 0), ("SL", -90), ("SR", 90),
                  ("BL", -150), ("BR", 150)]


def wrap180(a):
    """Normalise an angle to (-180, 180]."""
    a = (a + 180.0) % 360.0 - 180.0
    return 180.0 if a == -180.0 else a


def source_angles(channels):
    if channels in SOURCE_ANGLES:
        return SOURCE_ANGLES[channels]
    return [-30, 30] + [180] * max(0, channels - 2)


def pan_gains(angle, speaker_angles):
    """Constant-power pan of a sound at `angle` between the two speakers on either side of it
    (2-D VBAP-style). Speakers at the same spot share equally."""
    n = len(speaker_angles)
    g = np.zeros(n, dtype=np.float32)
    if n == 0:
        return g
    groups = {}                                   # speakers at (nearly) the same angle
    for i, a in enumerate(speaker_angles):
        key = round((a % 360.0) * 2) / 2 % 360.0
        groups.setdefault(key, []).append(i)
    spots = sorted(groups)
    if len(spots) == 1:
        weights = {spots[0]: 1.0}
    else:
        src = angle % 360.0
        weights = {}
        for j, lo in enumerate(spots):
            hi = spots[(j + 1) % len(spots)]
            arc = (hi - lo) % 360.0 or 360.0
            off = (src - lo) % 360.0
            if off < arc:
                frac = off / arc
                weights[lo] = float(np.cos(frac * np.pi / 2))
                weights[hi] = weights.get(hi, 0.0) + float(np.sin(frac * np.pi / 2))
                break
    for spot, w in weights.items():
        members = groups[spot]
        for i in members:
            g[i] = w / np.sqrt(len(members))
    return g


def has_rear(speaker_angles):
    """Any speaker beside or behind you (a surround speaker)."""
    return any(abs(wrap180(a)) >= 75 for a in speaker_angles)




def has_center(speaker_angles):
    return any(abs(wrap180(a)) <= 15 for a in speaker_angles)


def upmix_matrix(channels, speaker_angles, rear_mode="ambience", center_fill=True):
    """Stereo (the source's first two channels) spread over the speakers: L/R at -+30 degrees,
    a derived centre (L + R) if a speaker sits in front of you, and derived left/right
    ambience (or mono) spread over the speakers beside and behind you."""
    n = len(speaker_angles)
    m = np.zeros((channels, n), dtype=np.float32)
    if n == 0:
        return m
    if channels == 1:
        m[0] = pan_gains(0, speaker_angles)
        return m
    m[0] = pan_gains(-30, speaker_angles)
    m[1] = pan_gains(30, speaker_angles)
    if center_fill and has_center(speaker_angles):
        # Like a receiver's stereo-to-centre mode: what L and R share (voices, anything mixed
        # in the middle) also comes from the centre speaker, so it isn't left silent.
        front = pan_gains(0, speaker_angles)
        m[0] = 0.85 * m[0] + 0.5 * front
        m[1] = 0.85 * m[1] + 0.5 * front
    if rear_mode != "off" and has_rear(speaker_angles):
        surround = [i for i, a in enumerate(speaker_angles) if abs(wrap180(a)) >= 75]
        g = 0.7 / np.sqrt(max(1.0, len(surround) / 2.0))     # same total level for any count
        for i in surround:
            a = wrap180(speaker_angles[i])
            if rear_mode == "mono":
                m[0, i] += g * 0.7
                m[1, i] += g * 0.7
                continue
            # Ambience. A speaker at your side gets its own side, mostly: L - 0.7 R on the left,
            # R - 0.7 L on the right. Towards directly behind it becomes the classic L - R.
            # Anything common to both sides (voices) is mostly or fully removed, and
            # front speakers get none of it.
            t = min(max((abs(a) - 90.0) / 90.0, 0.0), 1.0)
            k = 0.7 + 0.3 * t
            if a < 0 or a == 180.0:      # left side (and dead centre behind)
                m[0, i] += g
                m[1, i] -= g * k
            else:
                m[1, i] += g
                m[0, i] -= g * k
    return m


def layout_matrix(channels, speaker_angles, rear_mode="ambience", spread_lfe=True, center_fill=True):
    """(channels x speakers) matrix: every source channel is panned to the speakers nearest
    its own direction. Stereo sources use the upmix."""
    n = len(speaker_angles)
    if channels <= 2:
        return upmix_matrix(channels, speaker_angles, rear_mode, center_fill)
    m = np.zeros((channels, n), dtype=np.float32)
    if n == 0:
        return m
    for c, ang in enumerate(source_angles(channels)):
        if ang is None:                      # LFE: a little bass everywhere (unless a sub has it)
            if spread_lfe:
                m[c] = 0.7 / np.sqrt(n)
        else:
            m[c] = pan_gains(ang, speaker_angles)
    return m


def standard_angles(n):
    """A sensible default layout for n speakers."""
    return {1: [0], 2: [-30, 30], 3: [-30, 30, 180], 4: [-45, 45, -135, 135],
            5: [-30, 30, 0, -110, 110], 6: [-30, 30, -90, 90, -150, 150],
            7: [-30, 30, 0, -90, 90, -150, 150],
            8: [-30, 30, 0, -70, 70, -125, 125, 180]}.get(n, [i * 360.0 / n for i in range(n)])


class AutoUpmix:
    """Notices when a multichannel source only carries stereo (front L/R) - e.g. YouTube on a
    7.1 device - and fades the speakers over to the stereo upmix so the rear isn't silent.
    Fades back as soon as real surround channels show up."""
    ENGAGE_AFTER = 3.0     # seconds of silent surrounds (with sound in front) before upmixing
    FADE = 0.3             # seconds for the crossfade either way
    SILENT_RATIO = 1e-4    # surrounds 40 dB below fronts counts as "no surround"
    ACTIVE_RATIO = 1e-3    # surrounds within 30 dB of fronts counts as real surround

    def __init__(self, rate):
        self.rate = rate
        self.enabled = True
        self.front = 0.0
        self.surr = 0.0
        self.quiet_for = 0.0
        self.amount = 0.0      # 0 = native surround mix, 1 = stereo upmix

    def update(self, data):
        n = len(data)
        dt = n / self.rate
        e = np.mean(data * data, axis=0)
        a = min(1.0, dt / 0.2)
        self.front += a * (float(e[0] + e[1]) - self.front)
        self.surr += a * (float(e[2:].sum()) - self.surr)
        if self.front > 1e-8:                          # only judge while something plays
            if self.surr < self.front * self.SILENT_RATIO:
                self.quiet_for += dt
            elif self.surr > self.front * self.ACTIVE_RATIO:
                self.quiet_for = 0.0
        want = 1.0 if (self.enabled and self.quiet_for >= self.ENGAGE_AFTER) else 0.0
        step = dt / self.FADE
        self.amount = min(want, self.amount + step) if want > self.amount else max(want, self.amount - step)
        return self.amount


# --------------------------------------------------------------------------------------
# Per-speaker buffer with delay + adaptive resampling
# --------------------------------------------------------------------------------------
class SpeakerChannel:
    """FIFO (1 column for a single speaker, 2 for a stereo pair) filled at the source rate
    and drained at the speaker's rate.

    The fill level is held at (BASE_LATENCY_MS + delay_ms). Big errors (delay slider moved,
    a dropout) are fixed by padding/dropping; small errors (clock drift between devices)
    are fixed by nudging the resampling ratio, which is inaudible.
    """

    def __init__(self, in_rate, out_rate, width=1):
        self.width = int(width)
        self.in_rate = float(in_rate)
        self.out_rate = float(out_rate)
        self.base_ratio = self.in_rate / self.out_rate
        self.lock = threading.Lock()
        self.buf = np.zeros((0, self.width), np.float32)
        self.frac = 0.0
        self.starving = True
        self.fill_ema = 0.0
        self.correction = 0.0
        self.underruns = 0
        self.delay_ms = 0.0
        self.gain = 1.0
        self.cal_override = None     # (delay_ms, gain) while auto-sync runs
        self.pulls = 0
        self.overlay = np.zeros(0, np.float32)   # test tones, at the output rate
        self.max_frames = int(self.in_rate * 4)
        self._applied_delay = None
        self.last_pull = None
        self.level = np.zeros(self.width, np.float32)   # what's being sent right now (RMS)

    def target_frames(self):
        return (BASE_LATENCY_MS + self._delay()) * self.in_rate / 1000.0

    def _delay(self):
        o = self.cal_override
        return o[0] if o else self.delay_ms

    def _gain(self):
        o = self.cal_override
        return o[1] if o else self.gain

    def _realign(self, target):
        """Pad or drop audio so the buffer sits exactly at the target delay."""
        diff = int(round(target - len(self.buf)))
        if diff > 0:
            self.buf = np.concatenate((np.zeros((diff, self.width), np.float32), self.buf))
        elif diff < 0:
            self.buf = self.buf[-diff:]
        self.fill_ema = float(len(self.buf))
        self._applied_delay = self._delay()

    def push(self, x):
        x = np.asarray(x, dtype=np.float32)
        if x.ndim == 1:
            x = x[:, None]
        if x.shape[1] != self.width:             # mono into a pair (test sweeps): both sides
            x = np.repeat(x[:, :1], self.width, axis=1)
        with self.lock:
            self.buf = np.concatenate((self.buf, x))
            if len(self.buf) > self.max_frames:
                self.buf = self.buf[-self.max_frames:]

    def schedule_overlay(self, signal_out_rate):
        """Play a test signal on this speaker, delayed like real audio would be."""
        with self.lock:
            lead = np.zeros(int(self.target_frames() / self.base_ratio), np.float32)
            sig = np.concatenate((lead, signal_out_rate.astype(np.float32)))
            n = max(len(sig), len(self.overlay))
            mixed = np.zeros(n, np.float32)
            mixed[:len(self.overlay)] += self.overlay
            mixed[:len(sig)] += sig
            self.overlay = mixed

    def pull(self, n):
        self.last_pull = time.monotonic()
        self.pulls += 1
        with self.lock:
            out = np.zeros((n, self.width), np.float32)
            target = self.target_frames()
            fill = len(self.buf)

            if self.starving and fill >= target:
                self.starving = False
                self.fill_ema = float(fill)
                self.frac = 0.0
                self._applied_delay = self._delay()

            if not self.starving and self._delay() != self._applied_delay:
                self._realign(target)            # delay changed: apply it instantly
                fill = len(self.buf)

            if not self.starving:
                self.fill_ema += 0.02 * (fill - self.fill_ema)
                err = self.fill_ema - target
                if abs(err) > JUMP_MS * self.in_rate / 1000.0:
                    if err > 0:
                        self.buf = self.buf[int(err):]
                    else:
                        self.buf = np.concatenate((np.zeros((int(-err), self.width), np.float32), self.buf))
                    fill = len(self.buf)
                    self.fill_ema = float(fill)
                    err = self.fill_ema - target

                self.correction = float(np.clip(err / self.in_rate * DRIFT_GAIN,
                                                -MAX_CORRECTION, MAX_CORRECTION))
                ratio = self.base_ratio * (1.0 + self.correction)
                need = int(self.frac + n * ratio) + 2
                if fill < need:
                    self.starving = True
                    self.underruns += 1
                else:
                    pos = self.frac + np.arange(n) * ratio
                    i = pos.astype(np.int64)
                    f = (pos - i).astype(np.float32)[:, None]
                    out = self.buf[i] * (1.0 - f) + self.buf[i + 1] * f
                    adv = self.frac + n * ratio
                    k = int(adv)
                    self.frac = adv - k
                    self.buf = self.buf[k:]

            if len(self.overlay):
                m = min(n, len(self.overlay))
                out[:m] += self.overlay[:m, None]
                self.overlay = self.overlay[m:]

            out *= self._gain()
            out = np.clip(out, -1.0, 1.0)
            # metered as it leaves: after delay, volume, mute/solo; falls back over ~0.3 s
            self.level = np.maximum(np.sqrt(np.mean(out * out, axis=0)), self.level * 0.8)
            return out

    def status(self):
        with self.lock:
            if self.starving:
                return "waiting for audio"
            ms = len(self.buf) / self.in_rate * 1000.0
            peak = float(self.level.max()) if len(self.level) else 0.0
            lvl = f"{20 * np.log10(peak):4.0f} dB" if peak > 1e-5 else "silent"
            return (f"level {lvl}   buffer {ms:4.0f} ms   speed {self.correction * 100:+.3f}%   "
                    f"dropouts {self.underruns}")


def beep(rate, freq=880.0, seconds=0.35):
    t = np.arange(int(rate * seconds)) / rate
    env = np.minimum(1.0, np.minimum(t, seconds - t) * 40)
    return (0.5 * np.sin(2 * np.pi * freq * t) * env).astype(np.float32)


def clicks(rate, count=4, spacing=0.5):
    out = np.zeros(int(rate * spacing * count), np.float32)
    click_len = int(rate * 0.004)
    for c in range(count):
        s = int(c * spacing * rate)
        out[s:s + click_len] = 0.9 * np.sign(np.sin(np.arange(click_len) * 2 * np.pi * 2000 / rate))
    return out


def sweep(rate, f0=300.0, f1=7000.0, dur=0.3):
    """Exponential sine sweep - easy to find precisely in a noisy mic recording."""
    n = int(rate * dur)
    t = np.arange(n) / rate
    L = dur / np.log(f1 / f0)
    s = np.sin(2 * np.pi * f0 * L * (np.exp(t / L) - 1.0))
    fade = int(rate * 0.01)
    w = np.ones(n)
    w[:fade] = np.linspace(0, 1, fade)
    w[-fade:] = np.linspace(1, 0, fade)
    return (0.7 * s * w).astype(np.float32)


# --------------------------------------------------------------------------------------
# Microphone auto-sync
# --------------------------------------------------------------------------------------
class CalibrationError(Exception):
    pass


class MicCalibrator:
    """Plays a sweep on each speaker in turn, records the mic, and measures how late each
    speaker's sound arrives at the listening position.

    The sweeps are pushed into the speakers' normal audio buffers (not a side path), so the
    measurement includes everything real audio goes through: buffering, resampling, Bluetooth
    and the distance to the mic. Only *differences* between speakers matter, so the mic's own
    latency cancels out.
    """
    SPACING = 1.5        # seconds between sweeps
    LEAD = 1.0           # silence before the first sweep
    TAIL = 1.5
    ROUNDS = 3           # every speaker is measured this many times; the median is used
    CAL_DELAY_MS = 100   # same extra buffer on every speaker during the run
    MIN_SNR = 10.0
    MAX_SPREAD = 0.08    # seconds; real speakers stay well inside this

    def __init__(self, engine, pa=None, mic_dev=None):
        self.engine = engine
        self.pa = pa
        self.mic_dev = mic_dev
        self.chunks = []
        self.progress = 0.0
        self.mic_stream = None
        self.mic_rate = None
        self.mark = 0

    def open_mic(self):
        """Open and start the mic. Call this on the GUI (main) thread: Windows refuses to
        start an audio stream from a different thread than the one that set up audio."""
        def make_cb(n_ch, rate):
            def cb(in_data, frame_count, time_info, status):
                x = np.frombuffer(in_data, dtype=np.float32).reshape(-1, n_ch)
                self.chunks.append(x.mean(axis=1).copy())
                return (None, pyaudio.paContinue)
            return cb

        try:
            self.mic_stream, _, self.mic_rate, _ = open_robust(
                self.pa, self.mic_dev, True, make_cb, 10, start=True)
        except OSError as e:
            raise CalibrationError(
                f"{e}\n\nIf the mic works in other apps, check Windows Settings > Privacy > "
                f"Microphone > 'Let desktop apps access your microphone', and close any app "
                f"using the mic in exclusive mode.\n\nDetails: {LOG_PATH}")

    def close_mic(self):
        """Call on the GUI (main) thread when run() has finished."""
        _close(self.mic_stream)
        self.mic_stream = None

    def run(self):
        eng = self.engine
        active = [k for k, ch in enumerate(eng.channels) if ch is not None]
        if not active:
            raise CalibrationError("No speakers are running.")
        rate = eng.in_rate
        sig = sweep(rate)

        plan, t = [], self.LEAD
        for _ in range(self.ROUNDS):
            for k in active:
                plan.append((k, t))
                t += self.SPACING
        total = int((t + self.TAIL) * rate)
        tracks = {k: np.zeros(total, np.float32) for k in active}
        for k, ts in plan:
            s0 = int(ts * rate)
            tracks[k][s0:s0 + len(sig)] = sig

        if self.mic_rate is None:
            raise CalibrationError("Microphone isn't open.")
        chans = {k: eng.channels[k] for k in active}
        log.info("auto-sync start: speakers %s, mic '%s' @ %d Hz",
                 {eng.names[k]: eng.speakers[k]["name"] for k in active}, self.mic_dev["name"], self.mic_rate)
        before = {k: (c.pulls, c.underruns) for k, c in chans.items()}
        try:
            for c in chans.values():
                c.cal_override = (self.CAL_DELAY_MS, 1.0)
            eng.calibrating = True                 # pause the normal audio feed
            self.mark = sum(len(c) for c in list(self.chunks))   # mic sample at t0
            t0 = time.perf_counter()
            pos, blk = 0, rate // 100
            while pos < total:
                wait = t0 + pos / rate - time.perf_counter()
                if wait > 0:
                    time.sleep(min(wait, 0.005))
                    continue
                for k in active:
                    chans[k].push(tracks[k][pos:pos + blk])
                pos += blk
                self.progress = pos / total
            time.sleep(0.3)                    # let the last sweep reach the mic
        finally:
            eng.calibrating = False
            for c in chans.values():
                c.cal_override = None
            for k, c in chans.items():
                log.info("auto-sync %s: %d audio requests, %d dropouts during run%s", self.engine.names[k],
                         c.pulls - before[k][0], c.underruns - before[k][1],
                         "" if eng.channels[k] is c else " (speaker was restarted mid-run!)")
        return self._analyse(self.mic_rate, plan, active)

    def _analyse(self, mic_rate, plan, active):
        chunks = list(self.chunks)
        rec = np.concatenate(chunks)[self.mark:] if chunks else np.zeros(0, np.float32)
        if len(rec) < mic_rate * (plan[-1][1] + 0.5):
            raise CalibrationError("The microphone didn't record anything. Check the mic "
                                   "choice and Windows microphone privacy settings.")
        ref = sweep(mic_rate)
        n = len(rec) + len(ref)
        N = 1 << (n - 1).bit_length()
        X = np.fft.rfft(rec, N) * np.conj(np.fft.rfft(ref, N))
        Z = np.zeros(N, dtype=complex)            # analytic signal -> smooth envelope
        Z[0] = X[0]
        Z[1:N // 2] = 2 * X[1:N // 2]
        Z[N // 2] = X[N // 2]
        env = np.abs(np.fft.ifft(Z))[:len(rec)]

        lat = {k: [] for k in active}
        lvl = {k: [] for k in active}
        for k, ts in plan:
            a = int(ts * mic_rate)
            b = min(len(env), int((ts + self.SPACING) * mic_rate))
            seg = env[a:b]
            if len(seg) == 0:
                continue
            p = int(np.argmax(seg))
            # In a room an echo can be louder than the direct sound. The direct sound is the
            # *first* strong arrival, so take the first point that reaches half the peak,
            # then its local maximum.
            first = int(np.argmax(seg >= 0.5 * seg[p]))
            win = int(0.003 * mic_rate)
            p_direct = first + int(np.argmax(seg[first:first + win + 1]))
            guard = int(0.03 * mic_rate)
            noise = np.concatenate((seg[:max(0, p - guard)], seg[p + guard:]))
            noise_rms = float(np.sqrt(np.mean(noise ** 2))) if len(noise) else 1e-12
            snr = float(seg[p] / (noise_rms + 1e-12))
            w = int(0.005 * mic_rate)
            level = float(np.sqrt(np.mean(seg[max(0, p - w):p + w] ** 2)))
            arrival = (a + p_direct) / mic_rate - ts
            heard = snr >= self.MIN_SNR
            log.info("  sweep %-5s at %5.2fs: arrival %7.1f ms  snr %6.1f  level %6.1f dB  %s",
                     self.engine.names[k], ts, arrival * 1000, snr, 20 * np.log10(level + 1e-12),
                     "OK" if heard else "not heard")
            if heard:
                lat[k].append(arrival)
                lvl[k].append(level)

        for k in active:
            # A real speaker arrives at about the same time every round (Bluetooth wobbles a
            # little); a false detection lands somewhere random. Drop a single odd reading,
            # and give up only if what's left still disagrees wildly.
            if len(lat[k]) >= 3:
                med = float(np.median(lat[k]))
                keep = [i for i, t in enumerate(lat[k]) if abs(t - med) <= self.MAX_SPREAD / 2]
                if len(keep) >= 2:
                    lat[k] = [lat[k][i] for i in keep]
                    lvl[k] = [lvl[k][i] for i in keep]
            if len(lat[k]) < 2 or (max(lat[k]) - min(lat[k])) > self.MAX_SPREAD:
                log.info("  %s rejected: arrivals %s", self.engine.names[k],
                         [round(t * 1000) for t in lat[k]])
                lat[k] = []
        missing = [k for k in active if not lat[k]]
        if missing:
            names = ", ".join(self.engine.names[k] for k in missing)
            raise CalibrationError(
                f"Couldn't clearly hear: {names}.\n\nWhile auto-sync runs, every speaker should "
                f"play 3 sweeps. If one stays silent, check its own volume and its Windows volume. "
                f"If it's headphones, the mic can't hear it. Otherwise move the mic closer and "
                f"keep the room quiet.\n\nDetails: {LOG_PATH}")
        result = {}
        for k in active:
            result[k] = {
                "latency_ms": float(np.median(lat[k]) * 1000.0),
                "spread_ms": float((max(lat[k]) - min(lat[k])) * 1000.0),
                "level_db": float(20 * np.log10(np.median(lvl[k]) + 1e-12)),
                "hits": len(lat[k]),
            }
        latest = max(r["latency_ms"] for r in result.values())
        # Match loudness to the *middle* speaker, not the quietest, so one quiet outlier
        # can't drag the others down to nothing. Changes are capped at about -8 dB / +3.5 dB.
        ref = float(np.median([r["level_db"] for r in result.values()]))
        for r in result.values():
            r["delay_ms"] = round(latest - r["latency_ms"])
            r["rel_db"] = r["level_db"] - ref
            want = 100 * 10 ** (-r["rel_db"] / 20)
            r["volume"] = int(round(min(max(want, VOL_MATCH_MIN), VOL_MATCH_MAX)))
            r["capped"] = abs(want - r["volume"]) > 1
        log.info("auto-sync result: %s", {self.engine.names[k]: {a: (round(b, 1) if isinstance(b, float) else b)
                                                     for a, b in r.items()} for k, r in result.items()})
        return result


# --------------------------------------------------------------------------------------
# Audio engine (pyaudiowpatch / WASAPI)
# --------------------------------------------------------------------------------------
class Engine:
    def __init__(self, pa, source, speakers, layouts, names, rear_mode):
        """speakers: list of device info dicts (None = slot not used), one per speaker.
        layouts: per speaker {"angles": [a] or [left_a, right_a], "sub": bool}.
        names: labels for logs/messages."""
        self.pa = pa
        self.source = source
        self.rear_mode = rear_mode
        self.layouts = [dict(l) for l in layouts]
        self.names = list(names)
        self.in_ch = int(source["maxInputChannels"])
        self.in_rate = int(source["defaultSampleRate"])
        n = len(speakers)
        self.speakers = speakers
        self.channels = [None] * n
        self.out_ch = [0] * n
        self.out_streams = [None] * n
        self.out_api = [""] * n
        self.restarts = [0] * n
        self.last_restart = [0.0] * n
        self.started_at = [0.0] * n
        self.cap_stream = None
        self.calibrating = False
        self.auto = AutoUpmix(self.in_rate)
        self.auto_upmix = True
        self.master = 1.0          # follows the source device's Windows volume / mute
        self._master_now = 1.0
        self.sos = None
        self.zi = None
        self._design_crossover()
        self._rebuild()

    def _design_crossover(self):
        """4th-order Linkwitz-Riley low-pass (two cascaded 2nd-order Butterworths)."""
        if butter is None:
            self.sos = None
            return
        half = butter(2, CROSSOVER_HZ, btype="low", fs=self.in_rate, output="sos")
        self.sos = np.concatenate((half, half))
        self.zi = np.zeros((self.sos.shape[0], 2))

    def _rebuild(self):
        """Pan only between speaker positions that actually have a device."""
        n = len(self.speakers)
        live = [k for k in range(n) if self.speakers[k] is not None]
        positions, cols = [], [[] for _ in range(n)]
        for k in live:
            for a in self.layouts[k]["angles"]:
                cols[k].append(len(positions))
                positions.append(a)
        subs = [k for k in live if self.layouts[k].get("sub")]
        cf = getattr(self, "center_fill", True)
        m = layout_matrix(self.in_ch, positions, self.rear_mode, spread_lfe=not subs, center_fill=cf)
        u = upmix_matrix(self.in_ch, positions, self.rear_mode, cf)
        src = source_angles(self.in_ch) if self.in_ch > 2 else []
        lfe = src.index(None) if None in src else None
        # bass that goes to the sub: all full-range channels, plus LFE at full level
        w = np.full(self.in_ch, 0.5, dtype=np.float32)
        if lfe is not None:
            w[lfe] = 1.0
            if subs and self.sos is None:        # no crossover available: LFE straight to the sub
                for k in subs:
                    for c in cols[k]:
                        m[lfe, c] = 0.7 / np.sqrt(len(cols[k]))
        self.bass_weights = w
        self.cols = cols
        self.subs = subs
        self.up_matrix = u
        self.matrix = m

    def set_rear_mode(self, mode):
        self.rear_mode = mode
        self._rebuild()

    def levels(self):
        """Live levels for the visualiser: what each speaker position is playing, and how
        much is arriving on each source channel. 'disp' is 0..1 on a 60 dB scale."""
        def disp(x):
            return [round(float(np.clip((20 * np.log10(v + 1e-9) + 60) / 60, 0, 1)), 3) for v in x]
        spk = []
        for k, ch in enumerate(self.channels):
            if ch is None:
                spk.append(None)
                continue
            lv = ch.level
            spk.append({"lin": [round(float(v), 5) for v in lv], "disp": disp(lv),
                        "angles": list(self.layouts[k]["angles"])})
        il = getattr(self, "in_level", np.zeros(self.in_ch))
        return {"in": disp(il), "in_angles": source_angles(self.in_ch), "spk": spk,
                "upmix": bool(self.upmixing())}

    def set_center_fill(self, on):
        self.center_fill = bool(on)
        self._rebuild()

    def set_layouts(self, layouts):
        """Live update of positions / subwoofer choice (same number of columns per device)."""
        self.layouts = [dict(l) for l in layouts]
        self._rebuild()

    def upmixing(self):
        return self.in_ch >= 4 and self.auto.amount > 0.5

    def _capture_cb(self, in_data, frame_count, time_info, status):
        if self.calibrating:
            return (None, pyaudio.paContinue)
        try:
            data = np.frombuffer(in_data, dtype=np.float32).reshape(-1, self.in_ch)
            m = self.matrix
            if self.in_ch >= 4:
                self.auto.enabled = self.auto_upmix
                amt = self.auto.update(data)
                if amt > 0:
                    m = m * (1.0 - amt) + self.up_matrix * amt
            feeds = data @ m
            prev = getattr(self, "in_level", None)
            if prev is None or len(prev) != self.in_ch:
                prev = np.zeros(self.in_ch, np.float32)
            self.in_level = np.maximum(np.sqrt(np.mean(data * data, axis=0)) * self._master_now,
                                       prev * 0.85)
            subs, cols = self.subs, self.cols
            if subs and self.sos is not None:
                bass, self.zi = sosfilt(self.sos, data @ self.bass_weights, zi=self.zi)
                for k in subs:
                    for c in cols[k]:
                        feeds[:, c] += bass / np.sqrt(len(cols[k]))
            g0, g1 = self._master_now, self.master
            if g0 != g1 or g1 != 1.0:              # ramp over the block: no clicks
                feeds *= np.linspace(g0, g1, len(feeds), dtype=np.float32)[:, None]
                self._master_now = g1
            for k, ch in enumerate(self.channels):
                if ch is not None:
                    ch.push(feeds[:, cols[k]])
        except Exception:
            pass
        return (None, pyaudio.paContinue)

    def _make_output_cb(self, k):
        def cb(in_data, frame_count, time_info, status):
            n_ch = self.out_ch[k]
            try:
                y = self.channels[k].pull(frame_count)          # (frames, 1 or 2)
                if n_ch == 1:
                    out = y.mean(axis=1)
                elif y.shape[1] == 1:
                    out = np.repeat(y, n_ch, axis=1)
                else:
                    out = np.zeros((frame_count, n_ch), np.float32)
                    out[:, :2] = y[:, :2]
                return (out.astype(np.float32).tobytes(), pyaudio.paContinue)
            except Exception:
                return (np.zeros(frame_count * n_ch, np.float32).tobytes(), pyaudio.paContinue)
        return cb

    def _open_output(self, k, old=None):
        dev = self.speakers[k]
        holder = {}

        def make_cb(n_ch, rate):
            holder["ch"], holder["rate"] = n_ch, rate
            return self._make_output_cb(k)

        stream, n_ch, rate, api = open_robust(self.pa, dev, False, make_cb, 20)
        ch = SpeakerChannel(self.in_rate, rate, width=len(self.layouts[k]["angles"]))
        if old is not None:
            ch.delay_ms, ch.gain = old.delay_ms, old.gain
        self.out_ch[k] = n_ch
        self.channels[k] = ch
        self.out_streams[k] = stream
        self.out_api[k] = api
        self.started_at[k] = time.monotonic()
        stream.start_stream()

    def start(self):
        try:
            def make_cap_cb(n_ch, rate):
                self.in_ch, self.in_rate = n_ch, rate
                self._design_crossover()
                self._rebuild()
                self.auto = AutoUpmix(rate)
                return self._capture_cb
            self.cap_stream, _, _, _ = open_robust(self.pa, self.source, True, make_cap_cb, 10)
            for k, dev in enumerate(self.speakers):
                if dev is not None:
                    self._open_output(k)
            self.cap_stream.start_stream()
        except Exception:
            self.stop()
            raise

    def watchdog(self):
        """Restart any speaker whose stream has stopped asking for audio."""
        if self.calibrating:
            return
        now = time.monotonic()
        for k, ch in enumerate(self.channels):
            if ch is None:
                continue
            last = ch.last_pull or self.started_at[k]
            if now - last < STALL_SECONDS or now - self.last_restart[k] < RESTART_EVERY:
                continue
            self.restarts[k] += 1
            self.last_restart[k] = now
            log.warning("speaker %s (%s) stalled - restart #%d", self.names[k],
                        self.speakers[k]["name"], self.restarts[k])
            _close(self.out_streams[k])
            self.out_streams[k] = None
            try:
                self._open_output(k, old=ch)
            except Exception as e:
                log.error("restart of %s failed: %s", self.names[k], e)

    def stalled(self, k):
        ch = self.channels[k]
        if ch is None:
            return False
        last = ch.last_pull or self.started_at[k]
        return time.monotonic() - last > 1.0

    def stop(self):
        for s in [self.cap_stream] + self.out_streams:
            _close(s)
        self.cap_stream = None
        self.out_streams = [None] * len(self.out_streams)


def _close(stream):
    if stream is None:
        return
    try:
        stream.stop_stream()
    except Exception:
        pass
    try:
        stream.close()
    except Exception:
        pass


def _api_name(pa, index):
    try:
        return pa.get_host_api_info_by_index(index)["name"]
    except Exception:
        return "?"


def _fallback_devices(pa, dev, is_input):
    """The same physical device under DirectSound / MME, which convert formats for us."""
    if dev.get("isLoopbackDevice"):
        return []                         # only WASAPI can capture what's playing
    base = dev["name"]
    key = "maxInputChannels" if is_input else "maxOutputChannels"
    found = []
    for api_name in ("paDirectSound", "paMME"):
        try:
            api = pa.get_host_api_info_by_type(getattr(pyaudio, api_name))
        except Exception:
            continue
        for i in range(pa.get_device_count()):
            d = pa.get_device_info_by_index(i)
            if d["hostApi"] != api["index"] or d[key] <= 0:
                continue
            n = d["name"]
            if n == base or (len(n) >= 20 and base.startswith(n)):   # MME cuts names at 31 chars
                found.append(d)
                break
    return found


def open_robust(pa, dev, is_input, make_cb, block_ms, start=False):
    """Open a stream, trying the device's own format first, then other channel counts /
    rates, then the same device through DirectSound and MME.

    make_cb(channels, rate) must return the stream callback. Returns
    (stream, channels, rate, host_api_name). With start=True the stream is also started,
    and a stream that opens but won't start counts as a failure.
    """
    key = "maxInputChannels" if is_input else "maxOutputChannels"
    errors = []
    for d in [dev] + _fallback_devices(pa, dev, is_input):
        maxch = max(1, int(d[key]))
        first = maxch if is_input else min(2, maxch)
        chans = [first] + [c for c in (2, 1) if c != first and (is_input or c <= maxch)]
        rate0 = int(d["defaultSampleRate"])
        rates = [rate0] + [r for r in (48000, 44100) if r != rate0]
        api = _api_name(pa, d["hostApi"])
        for n_ch in chans:
            for rate in rates:
                kw = dict(format=pyaudio.paFloat32, channels=n_ch, rate=rate, start=False,
                          frames_per_buffer=max(64, rate * block_ms // 1000),
                          stream_callback=make_cb(n_ch, rate))
                if is_input:
                    kw.update(input=True, input_device_index=d["index"])
                else:
                    kw.update(output=True, output_device_index=d["index"])
                try:
                    s = pa.open(**kw)
                    if start:
                        try:
                            s.start_stream()
                        except Exception:
                            _close(s)
                            raise
                    log.info("opened %s '%s' via %s: %d ch @ %d Hz",
                             "input" if is_input else "output", d["name"], api, n_ch, rate)
                    return s, n_ch, rate, api
                except Exception as e:
                    msg = f"{api} {n_ch}ch@{rate}: {e}"
                    errors.append(msg)
                    log.warning("open/start '%s' failed: %s", d["name"], msg)
    raise OSError(f"Couldn't open '{dev['name']}' ({errors[0] if errors else 'no attempts'}).")


def slider_gain(scalar):
    """Windows volume slider (0..1) -> amplitude gain, using the curve Windows uses for
    ordinary sound cards (50 % = about -10 dB, 10 % = about -33 dB). Virtual devices such
    as VB-CABLE can report a much wider dB scale, which made the slider far too strong."""
    scalar = min(max(float(scalar), 0.0), 1.0)
    return 0.0 if scalar <= 0 else float(scalar ** 1.66)


class SourceVolume:
    """Reads a playback device's Windows volume slider and mute (e.g. CABLE Input), so the
    volume keys keep working: WASAPI loopback captures audio *before* that volume is applied.
    Needs pycaw; without it (or for a device it can't find) read() returns None."""

    def __init__(self, device_name):
        self.name = device_name.replace(" [Loopback]", "")
        self.vol = None
        self.error = None
        self._last_pct = None
        self.endpoints = []                           # names of the playback devices seen
        try:
            import comtypes
            from ctypes import cast, POINTER
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume, IMMDeviceEnumerator
            from pycaw.constants import CLSID_MMDeviceEnumerator
            try:
                comtypes.CoInitialize()
            except OSError:
                pass                                  # already initialised on this thread
            enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator,
                                             comtypes.CLSCTX_INPROC_SERVER)
            coll = enum.EnumAudioEndpoints(0, 1)      # eRender, DEVICE_STATE_ACTIVE
            for i in range(coll.GetCount()):
                imm = coll.Item(i)
                name = AudioUtilities.CreateDevice(imm).FriendlyName
                self.endpoints.append(name)
                if name == self.name:
                    iface = imm.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
                    self.vol = cast(iface, POINTER(IAudioEndpointVolume))
                    try:
                        lo, hi, step = self.vol.GetVolumeRange()
                        log.info("source volume range: %.1f to %.1f dB", lo, hi)
                    except Exception:
                        pass
                    break
            log.info("source volume control for '%s': %s", self.name,
                     "found" if self.vol else "not found")
        except Exception as e:
            self.error = repr(e)
            log.warning("can't follow the source volume (%s): %s", self.name, e)

    def set_pct(self, pct):
        if self.vol is not None:
            try:
                self.vol.SetMasterVolumeLevelScalar(min(max(float(pct), 0.0), 100.0) / 100.0, None)
            except Exception as e:
                log.warning("set volume failed: %s", e)

    def set_mute(self, on):
        if self.vol is not None:
            try:
                self.vol.SetMute(1 if on else 0, None)
            except Exception as e:
                log.warning("set mute failed: %s", e)

    def read(self):
        """(gain, slider 0-100, muted) or None."""
        if self.vol is None:
            return None
        try:
            muted = bool(self.vol.GetMute())
            scalar = float(self.vol.GetMasterVolumeLevelScalar())
            pct = round(scalar * 100)
            gain = 0.0 if muted else slider_gain(scalar)
            if pct != self._last_pct:              # record what the device reports, for the log
                self._last_pct = pct
                try:
                    db = float(self.vol.GetMasterVolumeLevel())
                except Exception:
                    db = float("nan")
                log.info("source volume %d%% (device reports %.1f dB) -> gain %.1f dB",
                         pct, db, 20 * np.log10(gain + 1e-9))
            return gain, pct, muted
        except Exception:
            return None


def local_ip():
    """This PC's address on the home network (no packets are sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class RemoteServer:
    """Serves the phone remote. Runs on its own thread and never touches the GUI: commands go
    into `commands` (handled on the GUI thread) and state is read from a snapshot the GUI
    thread refreshes."""

    def __init__(self, port, key):
        self.port = port
        self.key = key
        self.commands = queue.Queue()
        self.state = {}
        self.levels_fn = lambda: {}
        self.httpd = None
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _authorised(self):
                given = self.headers.get("X-Key", "")
                return hmac.compare_digest(given.encode(), server.key.encode())

            def _send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path in ("/", "/index.html"):
                    self._send(200, webui.PAGE, "text/html; charset=utf-8")
                elif path == "/api/state":
                    if not self._authorised():
                        return self._send(403, '{"error": "key"}')
                    self._send(200, json.dumps(server.state))
                elif path == "/api/levels":
                    if not self._authorised():
                        return self._send(403, '{"error": "key"}')
                    try:
                        body = json.dumps(server.levels_fn())
                    except Exception:
                        body = "{}"
                    self._send(200, body)
                else:
                    self._send(404, '{"error": "not found"}')

            def do_POST(self):
                if self.path.split("?")[0] != "/api/cmd":
                    return self._send(404, '{"error": "not found"}')
                if not self._authorised():
                    return self._send(403, '{"error": "key"}')
                try:
                    n = min(int(self.headers.get("Content-Length", 0)), 10000)
                    cmd = json.loads(self.rfile.read(n) or b"{}")
                    if not isinstance(cmd, dict):
                        raise ValueError
                except (ValueError, json.JSONDecodeError):
                    return self._send(400, '{"error": "bad json"}')
                server.commands.put(cmd)
                self._send(200, '{"ok": true}')

        self.handler = Handler

    def start(self):
        self.httpd = ThreadingHTTPServer(("0.0.0.0", self.port), self.handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        log.info("phone remote listening on port %d", self.port)

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def url(self):
        return f"http://{local_ip()}:{self.port}/?k={self.key}"


def list_devices(pa):
    wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    sources, outputs, mics = [], [], []
    for i in range(pa.get_device_count()):
        d = pa.get_device_info_by_index(i)
        if d["hostApi"] != wasapi["index"]:
            continue
        if d.get("isLoopbackDevice"):
            sources.append(d)
        elif d["maxOutputChannels"] > 0:
            outputs.append(d)
        elif d["maxInputChannels"] > 0:
            sources.append(d)
            mics.append(d)
    return sources, outputs, mics, wasapi.get("defaultOutputDevice", -1), wasapi.get("defaultInputDevice", -1)


def source_label(d):
    ch = int(d["maxInputChannels"])
    kind = "" if d.get("isLoopbackDevice") else "  (input)"
    return f"{d['name']}{kind}  [{CHANNEL_LAYOUTS.get(ch, f'{ch} ch')}]"


# --------------------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------------------
def short_name(device_name):
    """'Speakers (JBL Clip 4 Stereo)' -> 'JBL Clip 4'."""
    n = device_name
    if "(" in n and n.endswith(")"):
        n = n[n.index("(") + 1:-1]
    for suffix in (" Stereo", " Hands-Free AG Audio", " Hands-Free"):
        if n.endswith(suffix):
            n = n[:-len(suffix)]
    return n.strip() or device_name


class SpeakerMap(tk.Canvas):
    """Top-down room view: you in the middle, screen at the top, speakers on a ring.
    Drag a speaker to move it; hold Shift for 1-degree steps instead of 5."""
    SIZE = 340
    RING = 118
    DOT = 15

    def __init__(self, parent, app):
        super().__init__(parent, width=self.SIZE, height=self.SIZE, highlightthickness=0,
                         background="#f7f7f7")
        self.app = app
        self.drag = None
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)

    def _xy(self, angle, r):
        c = self.SIZE / 2
        rad = np.radians(angle)
        return c + r * np.sin(rad), c - r * np.cos(rad)

    def redraw(self):
        self.delete("all")
        c, R = self.SIZE / 2, self.RING
        # screen
        self.create_rectangle(c - 45, 8, c + 45, 15, fill="#444", outline="")
        self.create_text(c, 24, text="screen / front", fill="#666", font=("Segoe UI", 8))
        # ring + channel guides
        self.create_oval(c - R, c - R, c + R, c + R, outline="#bbb", width=2, dash=(4, 3))
        for label, ang in CHANNEL_GUIDES:
            x1, y1 = self._xy(ang, R - 6)
            x2, y2 = self._xy(ang, R + 6)
            self.create_line(x1, y1, x2, y2, fill="#bbb", width=2)
            tx, ty = self._xy(ang, R - 22)
            self.create_text(tx, ty, text=label, fill="#aaa", font=("Segoe UI", 8))
        # listener
        self.create_oval(c - 14, c - 14, c + 14, c + 14, fill="#ddd", outline="#888")
        self.create_polygon(c - 6, c - 12, c + 6, c - 12, c, c - 22, fill="#888", outline="")
        self.create_text(c, c + 26, text="you", fill="#888", font=("Segoe UI", 8))
        # speakers (selected one on top)
        order = sorted(range(len(self.app.spk)), key=lambda k: k == self.app.selected)
        for k in order:
            sp = self.app.spk[k]
            d = self.DOT
            used = sp["dev_var"].get() != "(none)"
            color = SPEAKER_COLORS[k % len(SPEAKER_COLORS)]
            spots = self.app.positions(k)
            if len(spots) == 2:                  # stereo pair: link the two dots
                (x1, y1), (x2, y2) = (self._xy(a, R) for _, a in spots)
                self.create_line(x1, y1, x2, y2, fill=color, width=2, dash=(3, 3))
            name = (short_name(sp["dev_var"].get()) if used else "unassigned")[:18]
            for j, a in spots:
                x, y = self._xy(a, R)
                self.create_oval(x - d, y - d, x + d, y + d, fill=color if used else "#fff",
                                 outline="#222" if k == self.app.selected else color,
                                 width=3 if k == self.app.selected else 2)
                tag = str(k + 1) + ("" if len(spots) == 1 else "LR"[j])
                self.create_text(x, y, text=tag, fill="#fff" if used else color,
                                 font=("Segoe UI", 10 if len(tag) == 1 else 9, "bold"))
                if j == 1:
                    continue                     # a pair is labelled once, under its L dot
                label = name + (" + SUB" if sp["sub_var"].get() else "")
                half = 4 + 3.2 * len(label)      # keep the label inside the view
                lx = min(max(x, half), self.SIZE - half)
                ly = y + d + 2 if y < self.SIZE - 30 else y - d - 14
                self.create_text(lx, ly, text=label, fill="#333", anchor="n", font=("Segoe UI", 8))

    @staticmethod
    def _tint(color, amount, bg="#f7f7f7"):
        """Blend a colour towards the background (tk has no transparency)."""
        c = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
        b = [int(bg[i:i + 2], 16) for i in (1, 3, 5)]
        return "#%02x%02x%02x" % tuple(int(bb + (cc - bb) * amount) for cc, bb in zip(c, b))

    def draw_levels(self, lv):
        """Glow around each speaker = what it's playing; dot inside = where the sound is;
        small glows on the channel labels = what's arriving on each source channel."""
        self.delete("meter")
        if not lv or not lv.get("spk"):
            return
        R, c = self.RING, self.SIZE / 2
        for lvl, ang in zip(lv.get("in", []), lv.get("in_angles", [])):
            if ang is None or lvl <= 0.02:
                continue
            x, y = self._xy(ang, R - 22)
            r = 4 + 9 * lvl
            self.create_oval(x - r, y - r, x + r, y + r, outline="", tags="meter",
                             fill=self._tint("#868e96", 0.25 + 0.5 * lvl))
        vx = vy = total = 0.0
        loudest = 0.0
        for k, entry in enumerate(lv["spk"]):
            if not entry:
                continue
            color = SPEAKER_COLORS[k % len(SPEAKER_COLORS)]
            for a, d, lin in zip(entry["angles"], entry["disp"], entry["lin"]):
                if d > 0.02:
                    x, y = self._xy(a, R)
                    r = self.DOT + 3 + 15 * d
                    self.create_oval(x - r, y - r, x + r, y + r, outline="", tags="meter",
                                     fill=self._tint(color, 0.15 + 0.45 * d))
                loudest = max(loudest, d)
                p = lin * lin
                vx += p * np.sin(np.radians(a))
                vy += p * np.cos(np.radians(a))
                total += p
        if total > 0 and loudest > 0.05:          # only when a speaker is visibly glowing
            mag = min(1.0, np.hypot(vx, vy) / total)
            ang = np.degrees(np.arctan2(vx, vy))
            x, y = self._xy(ang, R * 0.8 * mag)
            self.create_line(c, c, x, y, fill="#adb5bd", width=2, tags="meter")
            self.create_oval(x - 6, y - 6, x + 6, y + 6, fill="#212529", outline="", tags="meter")
        self.tag_lower("meter")

    def _hit(self, x, y):
        best, best_d = None, self.DOT + 6
        for k in range(len(self.app.spk)):
            for j, a in self.app.positions(k):
                sx, sy = self._xy(a, self.RING)
                d = np.hypot(sx - x, sy - y)
                if d <= best_d:
                    best, best_d = (k, j), d
        return best

    def _press(self, e):
        hit = self._hit(e.x, e.y)
        if hit is not None:
            self.drag = hit
            self.app.select(hit[0])

    def _motion(self, e):
        if self.drag is None:
            return
        c = self.SIZE / 2
        ang = float(np.degrees(np.arctan2(e.x - c, c - e.y)))
        step = 1 if (e.state & 0x0001) else 5        # Shift = fine steps
        k, j = self.drag
        self.app.set_angle(k, wrap180(round(ang / step) * step), j)

    def _release(self, e):
        if self.drag is not None:
            self.drag = None
            self.app._save_config()


class App:
    def __init__(self, root):
        self.root = root
        self.pa = pyaudio.PyAudio()
        self.engine = None
        self.cfg = self._load_config()
        self.spk = []
        self.selected = 0
        self.output_labels = ["(none)"]
        self.cal = None
        self.cal_thread = None
        self.cal_result = None
        self.cal_remote = False
        self.from_remote = False
        self.remote_msg = ""
        self.remote = None
        self._poll_gen = 0
        self.src_volume = None

        root.title("SurroundSplit")
        root.resizable(False, False)
        pad = {"padx": 6, "pady": 4}

        top = ttk.Frame(root)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", **pad)
        ttk.Label(top, text="Source (what you hear):").grid(row=0, column=0, sticky="w")
        self.source_var = tk.StringVar()
        self.source_box = ttk.Combobox(top, textvariable=self.source_var, width=62, state="readonly")
        self.source_box.grid(row=0, column=1, sticky="w")
        ttk.Button(top, text="Refresh", command=self.refresh).grid(row=0, column=2, padx=4)

        ttk.Label(top, text="Rear from stereo:").grid(row=1, column=0, sticky="w")
        rear_row = ttk.Frame(top)
        rear_row.grid(row=1, column=1, sticky="w")
        self.rear_var = tk.StringVar(value=self.cfg.get("rear_mode", "ambience"))
        rear = ttk.Combobox(rear_row, textvariable=self.rear_var, width=12, state="readonly",
                            values=["ambience", "mono", "off"])
        rear.pack(side="left")
        rear.bind("<<ComboboxSelected>>", lambda e: self.engine and self.engine.set_rear_mode(self.rear_var.get()))
        self.auto_var = tk.BooleanVar(value=self.cfg.get("auto_upmix", True))
        ttk.Checkbutton(rear_row, text="Auto: use this when 5.1/7.1 audio is only stereo (YouTube, music...)",
                        variable=self.auto_var, command=self._set_auto).pack(side="left", padx=8)
        self.center_var = tk.BooleanVar(value=self.cfg.get("center_fill", True))
        ttk.Checkbutton(rear_row, text="Centre speaker plays stereo too",
                        variable=self.center_var, command=self._set_center).pack(side="left", padx=8)

        ttk.Label(top, text="Microphone (auto-sync):").grid(row=2, column=0, sticky="w")
        self.mic_var = tk.StringVar()
        self.mic_box = ttk.Combobox(top, textvariable=self.mic_var, width=62, state="readonly")
        self.mic_box.grid(row=2, column=1, sticky="w")
        self.match_vol_var = tk.BooleanVar(value=self.cfg.get("match_volumes", False))
        ttk.Checkbutton(top, text="Also match volumes", variable=self.match_vol_var).grid(row=3, column=1, sticky="w")
        self.follow_var = tk.BooleanVar(value=self.cfg.get("follow_volume", True))
        ttk.Checkbutton(top, text="Windows volume of the source controls all speakers (volume keys, mute)",
                        variable=self.follow_var).grid(row=4, column=1, sticky="w")
        self.src_volume = None
        self.vol_text = ""

        left = ttk.Frame(root)
        left.grid(row=1, column=0, sticky="n", **pad)
        self.map = SpeakerMap(left, self)
        self.map.pack()
        ttk.Label(left, text="Drag speakers to where they are in the room. Shift = fine steps.\n"
                             "While playing: glow = what each speaker plays, dot = where the sound is.",
                  foreground="#666", justify="center").pack(pady=(4, 0))
        btns = ttk.Frame(left)
        btns.pack(pady=4)
        self.add_btn = ttk.Button(btns, text="+ Add speaker", command=self.add_speaker)
        self.add_btn.pack(side="left", padx=2)
        ttk.Button(btns, text="Auto-arrange", command=self.auto_arrange).pack(side="left", padx=2)

        self.rows = ttk.Frame(root)
        self.rows.grid(row=1, column=1, sticky="nw", **pad)

        bottom = ttk.Frame(root)
        bottom.grid(row=2, column=0, columnspan=2, sticky="ew", **pad)
        self.start_btn = ttk.Button(bottom, text="Start", command=self.toggle)
        self.start_btn.pack(side="left")
        ttk.Button(bottom, text="Sync clicks (all speakers)", command=self.sync_clicks).pack(side="left", padx=6)
        self.auto_btn = ttk.Button(bottom, text="Auto-sync with mic", command=self.auto_sync)
        self.auto_btn.pack(side="left")
        ttk.Button(bottom, text="Phone remote", command=self.show_remote).pack(side="left", padx=6)
        self.info_var = tk.StringVar(value="Stopped")
        ttk.Label(bottom, textvariable=self.info_var).pack(side="left", padx=10)

        saved = self.cfg.get("speakers") or [{}, {}, {}]
        defaults = standard_angles(len(saved))
        for i, s in enumerate(saved[:MAX_SPEAKERS]):
            self._new_speaker(s.get("device", "(none)"), s.get("angle", defaults[i]),
                              s.get("delay_ms", 0), s.get("volume", 100),
                              s.get("pair", False), s.get("angle2"), s.get("sub", False))
        self.refresh()
        self._build_rows()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._tick()
        self._levels_tick()
        if self.cfg.get("remote_enabled", True):
            self.start_remote()

    # ---- speaker model ----
    def _new_speaker(self, device="(none)", angle=0.0, delay=0, volume=100,
                     pair=False, angle2=None, sub=False):
        angle2 = wrap180(angle + 50) if angle2 is None else angle2
        self.spk.append({
            "dev_var": tk.StringVar(value=device),
            "angle": float(angle),
            "angle_var": tk.DoubleVar(value=round(angle)),
            "angle2": float(angle2),
            "angle2_var": tk.DoubleVar(value=round(angle2)),
            "pair_var": tk.BooleanVar(value=pair),
            "sub_var": tk.BooleanVar(value=sub),
            "mute": False,
            "solo": False,
            "delay_var": tk.DoubleVar(value=delay),
            "vol_var": tk.DoubleVar(value=volume),
            "status_var": tk.StringVar(value=""),
        })

    def positions(self, k):
        """[(0, angle)] for a single speaker, [(0, left), (1, right)] for a stereo pair."""
        sp = self.spk[k]
        if sp["pair_var"].get():
            return [(0, sp["angle"]), (1, sp["angle2"])]
        return [(0, sp["angle"])]

    def layouts(self):
        return [{"angles": [a for _, a in self.positions(k)], "sub": bool(sp["sub_var"].get())}
                for k, sp in enumerate(self.spk)]

    def name(self, k):
        dev = self.spk[k]["dev_var"].get()
        return f"#{k + 1} {short_name(dev)}" if dev != "(none)" else f"#{k + 1}"

    def _build_rows(self):
        for w in self.rows.winfo_children():
            w.destroy()
        g = self.rows
        for c, h in [(1, "Device"), (2, "Angle"), (3, "Delay (ms)"), (5, "Volume (%)")]:  # angle = left one for a pair
            ttk.Label(g, text=h, font=("Segoe UI", 9, "bold")).grid(row=0, column=c, sticky="w", padx=4)
        self.dev_boxes = []
        for k, sp in enumerate(self.spk):
            r = 1 + k * 2
            color = SPEAKER_COLORS[k % len(SPEAKER_COLORS)]
            tk.Label(g, text=str(k + 1), bg=color, fg="white", width=2,
                     font=("Segoe UI", 9, "bold")).grid(row=r, column=0, padx=(0, 4))
            box = ttk.Combobox(g, textvariable=sp["dev_var"], width=30, state="readonly",
                               values=self.output_labels)
            box.grid(row=r, column=1, padx=4)
            box.bind("<<ComboboxSelected>>", lambda e, k=k: self._device_changed(k))
            self.dev_boxes.append(box)
            ang = ttk.Spinbox(g, from_=-180, to=180, increment=5, width=5, wrap=True,
                              textvariable=sp["angle_var"], command=lambda k=k: self._angle_typed(k))
            ang.grid(row=r, column=2, padx=4)
            for ev in ("<Return>", "<FocusOut>", "<KP_Enter>"):
                ang.bind(ev, lambda e, k=k: self._angle_typed(k))
            for col, key, hi, length, step in ((3, "delay_var", 1000, 120, 5), (5, "vol_var", 150, 90, 1)):
                var = sp[key]
                ttk.Scale(g, from_=0, to=hi, variable=var, length=length,
                          command=lambda v, k=k, var=var: self._slid(k, var)).grid(row=r, column=col, padx=(4, 0))
                spin = ttk.Spinbox(g, from_=0, to=hi, increment=step, width=5, textvariable=var,
                                   command=lambda k=k: self._apply(k))
                spin.grid(row=r, column=col + 1, padx=(2, 6))
                for ev in ("<Return>", "<FocusOut>", "<KP_Enter>"):
                    spin.bind(ev, lambda e, k=k, var=var, hi=hi, key=key: self._typed(k, var, hi, key))
            ttk.Button(g, text="Test", width=5, command=lambda k=k: self.test(k)).grid(row=r, column=7, padx=2)
            rm = ttk.Button(g, text="Remove", width=7, command=lambda k=k: self.remove_speaker(k))
            rm.grid(row=r, column=8, padx=2)
            if len(self.spk) <= 1:
                rm.state(["disabled"])
            line2 = ttk.Frame(g)
            line2.grid(row=r + 1, column=1, columnspan=8, sticky="w", padx=4, pady=(0, 4))
            ttk.Checkbutton(line2, text="Stereo pair", variable=sp["pair_var"],
                            command=lambda k=k: self._pair_toggled(k)).pack(side="left")
            if sp["pair_var"].get():
                ttk.Label(line2, text="right speaker angle").pack(side="left", padx=(6, 2))
                a2 = ttk.Spinbox(line2, from_=-180, to=180, increment=5, width=5, wrap=True,
                                 textvariable=sp["angle2_var"], command=lambda k=k: self._angle_typed(k, 1))
                a2.pack(side="left")
                for ev in ("<Return>", "<FocusOut>", "<KP_Enter>"):
                    a2.bind(ev, lambda e, k=k: self._angle_typed(k, 1))
            ttk.Checkbutton(line2, text="Has subwoofer", variable=sp["sub_var"],
                            command=lambda k=k: self._sub_toggled(k)).pack(side="left", padx=(12, 0))
            ttk.Label(line2, textvariable=sp["status_var"], foreground="#666").pack(side="left", padx=(12, 0))
        self.add_btn.state(["disabled"] if len(self.spk) >= MAX_SPEAKERS else ["!disabled"])
        self.map.redraw()

    def select(self, k):
        self.selected = k
        self.map.redraw()

    def set_angle(self, k, angle, j=0):
        sp = self.spk[k]
        key = "angle" if j == 0 else "angle2"
        sp[key] = wrap180(angle)
        sp[key + "_var"].set(round(sp[key]))
        self._push_layout()
        self.map.redraw()

    def _push_layout(self):
        if self.engine:
            self.engine.set_layouts(self.layouts())

    def _angle_typed(self, k, j=0):
        key = "angle" if j == 0 else "angle2"
        try:
            a = float(self.spk[k][key + "_var"].get())
        except (tk.TclError, ValueError):
            a = self.spk[k][key]
        self.set_angle(k, a, j)
        self._save_config()

    def _pair_toggled(self, k):
        sp = self.spk[k]
        if sp["pair_var"].get():          # split one dot into L/R either side of it
            mid = sp["angle"]
            sp["angle"], sp["angle2"] = wrap180(mid - 25), wrap180(mid + 25)
        else:                             # merge back to the midpoint
            mid = np.degrees(np.arctan2(np.sin(np.radians(sp["angle"])) + np.sin(np.radians(sp["angle2"])),
                                        np.cos(np.radians(sp["angle"])) + np.cos(np.radians(sp["angle2"]))))
            sp["angle"] = wrap180(round(mid))
        sp["angle_var"].set(round(sp["angle"]))
        sp["angle2_var"].set(round(sp["angle2"]))
        self.select(k)
        self._build_rows()
        self._save_config()
        self._restart_if_running()        # the device's channel count changed

    def _sub_toggled(self, k):
        if self.spk[k]["sub_var"].get() and butter is None:
            self.notify("SurroundSplit", "scipy isn't installed, so only the movie's LFE "
                                "channel goes to the subwoofer (not the bass from the other "
                                "channels). Run start.bat again to install it.")
        self._push_layout()
        self.map.redraw()
        self._save_config()

    def add_speaker(self):
        if len(self.spk) >= MAX_SPEAKERS or self.cal_thread:
            return
        # put the new speaker in the middle of the biggest empty gap
        angs = sorted(a % 360 for k in range(len(self.spk)) for _, a in self.positions(k))
        if angs:
            gaps = [((angs[(i + 1) % len(angs)] - a) % 360 or 360, a) for i, a in enumerate(angs)]
            size, start = max(gaps)
            new = wrap180(start + size / 2)
        else:
            new = 0.0
        self._new_speaker("(none)", new)
        self.selected = len(self.spk) - 1
        self._build_rows()
        self._save_config()
        self._restart_if_running()

    def remove_speaker(self, k):
        if len(self.spk) <= 1 or self.cal_thread:
            return
        del self.spk[k]
        self.selected = min(self.selected, len(self.spk) - 1)
        self._build_rows()
        self._save_config()
        self._restart_if_running()

    def auto_arrange(self):
        for k, a in enumerate(standard_angles(len(self.spk))):
            if self.spk[k]["pair_var"].get():
                self.set_angle(k, a - 25, 0)
                self.set_angle(k, a + 25, 1)
            else:
                self.set_angle(k, a)
        self._save_config()

    def _device_changed(self, k):
        self.select(k)
        self._save_config()
        self._restart_if_running()

    def _restart_if_running(self):
        if self.engine and not self.cal_thread:
            self.stop()
            self.start()

    # ---- config ----
    def _load_config(self):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_config(self):
        cfg = {
            "source": self.source_var.get(),
            "rear_mode": self.rear_var.get(),
            "auto_upmix": bool(self.auto_var.get()),
            "center_fill": bool(self.center_var.get()),
            "mic": self.mic_var.get(),
            "match_volumes": bool(self.match_vol_var.get()),
            "follow_volume": bool(self.follow_var.get()),
            "remote_enabled": self.cfg.get("remote_enabled", True),
            "remote_port": int(self.cfg.get("remote_port", REMOTE_PORT)),
            "remote_key": self.remote.key if self.remote else self.cfg.get("remote_key"),
            "speakers": [{"device": sp["dev_var"].get(),
                          "angle": round(sp["angle"], 1),
                          "pair": bool(sp["pair_var"].get()),
                          "angle2": round(sp["angle2"], 1),
                          "sub": bool(sp["sub_var"].get()),
                          "delay_ms": round(self._num(sp["delay_var"], 0)),
                          "volume": round(self._num(sp["vol_var"], 100))} for sp in self.spk],
        }
        self.cfg = cfg
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    @staticmethod
    def _num(var, default):
        try:
            return float(var.get())
        except (tk.TclError, ValueError):
            return default

    # ---- devices ----
    def refresh(self):
        if self.engine:
            return
        self.pa.terminate()
        self.pa = pyaudio.PyAudio()
        self.sources, self.outputs, self.mics, default_out, default_in = list_devices(self.pa)
        for d in self.sources + self.outputs:
            log.info("device %d [%s] '%s' in=%d out=%d rate=%d", d["index"], _api_name(self.pa, d["hostApi"]),
                     d["name"], d["maxInputChannels"], d["maxOutputChannels"], int(d["defaultSampleRate"]))
        self.mic_labels = [d["name"] for d in self.mics]
        self.mic_box["values"] = self.mic_labels
        want_mic = self.cfg.get("mic") or self.mic_var.get()
        if want_mic in self.mic_labels:
            self.mic_var.set(want_mic)
        else:
            default_mic = [d["name"] for d in self.mics if d["index"] == default_in]
            self.mic_var.set(default_mic[0] if default_mic else (self.mic_labels[0] if self.mic_labels else ""))
        self.source_labels = [source_label(d) for d in self.sources]
        self.output_labels = ["(none)"] + [d["name"] for d in self.outputs]
        self.output_labels = [l + "  - call mode, low quality" if "Hands-Free" in l else l
                              for l in self.output_labels]
        self.source_box["values"] = self.source_labels
        for box in getattr(self, "dev_boxes", []):
            box["values"] = self.output_labels

        want = self.cfg.get("source") or self.source_var.get()
        if want in self.source_labels:
            self.source_var.set(want)
        else:  # default: loopback of the current Windows default output
            default_name = next((d["name"] for d in self.outputs if d["index"] == default_out), "")
            match = [l for l in self.source_labels if default_name and l.startswith(default_name)]
            self.source_var.set(match[0] if match else (self.source_labels[0] if self.source_labels else ""))

        for sp in self.spk:      # a saved device that's gone (not paired) shows as unassigned
            if sp["dev_var"].get() not in self.output_labels:
                sp["dev_var"].set("(none)")
        self.map.redraw()

    def _slid(self, k, var):
        """Slider moved: keep the number box showing whole numbers."""
        try:
            var.set(round(var.get()))
        except tk.TclError:
            pass
        self._apply(k)

    def _typed(self, k, var, hi, key):
        """Number typed into a box: clamp it to the valid range, or undo a bad entry."""
        try:
            var.set(int(round(min(max(float(var.get()), 0), hi))))
        except (tk.TclError, ValueError):
            ch = self.engine.channels[k] if self.engine else None
            is_vol = key == "vol_var"
            if ch:
                var.set(round(ch.gain * 100) if is_vol else round(ch.delay_ms))
            else:
                var.set(100 if is_vol else 0)
        self._apply(k)

    def _set_center(self):
        if self.engine:
            self.engine.set_center_fill(self.center_var.get())
        self._save_config()

    def _set_auto(self):
        if self.engine:
            self.engine.auto_upmix = bool(self.auto_var.get())

    def _apply(self, k):
        if self.engine and k < len(self.engine.channels) and self.engine.channels[k]:
            sp = self.spk[k]
            soloing = any(s["solo"] for s in self.spk)
            audible = not sp["mute"] and (sp["solo"] or not soloing)
            try:
                self.engine.channels[k].delay_ms = float(sp["delay_var"].get())
                self.engine.channels[k].gain = float(sp["vol_var"].get()) / 100.0 * audible
            except (tk.TclError, ValueError):
                pass

    def _apply_all(self):
        for k in range(len(self.spk)):
            self._apply(k)

    # ---- messages: a popup when used on the PC, shown on the phone when it came from there ----
    def notify(self, title, text, error=False):
        if self.from_remote:
            self.remote_msg = text
        elif error:
            messagebox.showerror(title, text)
        else:
            messagebox.showinfo(title, text)

    def ask(self, title, text, remote_default):
        if self.from_remote:
            return remote_default
        return messagebox.askokcancel(title, text)

    # ---- run ----
    def toggle(self):
        if self.engine:
            self.stop()
        else:
            self.start()

    def start(self):
        try:
            src = self.sources[self.source_labels.index(self.source_var.get())]
        except ValueError:
            self.notify("SurroundSplit", "Pick a source first.", True)
            return
        speakers = []
        for sp in self.spk:
            name = sp["dev_var"].get()
            speakers.append(self.outputs[self.output_labels.index(name) - 1]
                            if name in self.output_labels and name != "(none)" else None)
        if not any(speakers):
            self.notify("SurroundSplit", "Pick a device for at least one speaker.", True)
            return
        src_name = src["name"].replace(" [Loopback]", "")
        if any(s and s["name"] == src_name for s in speakers):
            if not self.ask(
                    "SurroundSplit",
                    "One of your speakers is also the source device, so it will play the full "
                    "mix *and* its own channel.\n\nSet the Windows default output to a virtual "
                    "device (e.g. CABLE Input) instead. Start anyway?", False):
                self.notify("SurroundSplit", "Not started: a speaker is also the source device. "
                            "Change it on the PC.", True)
                return
        layouts = self.layouts()
        names = [self.name(k) for k in range(len(self.spk))]
        try:
            self.engine = Engine(self.pa, src, speakers, layouts, names, self.rear_var.get())
            self.engine.set_center_fill(self.center_var.get())
            self.engine.start()
        except Exception as e:
            if self.engine:
                self.engine.stop()
            self.engine = None
            log.exception("start failed")
            self.notify("SurroundSplit", f"Could not start audio:\n{e}\n\nDetails: {LOG_PATH}", True)
            return
        for k in range(len(self.spk)):
            self._apply(k)
        self._set_auto()
        self.src_volume = SourceVolume(src["name"]) if src.get("isLoopbackDevice") else None
        self.remote_msg = ""
        self._poll_gen += 1
        self._poll_volume(self._poll_gen)
        layout = CHANNEL_LAYOUTS.get(self.engine.in_ch, f"{self.engine.in_ch} ch")
        self.info_var.set(f"Running - source {layout} @ {self.engine.in_rate} Hz")
        log.info("started: source %s; %s", layout, {
            names[k]: (speakers[k]["name"], layouts[k],
                       round(self._num(self.spk[k]["delay_var"], 0)), round(self._num(self.spk[k]["vol_var"], 100)))
            for k in range(len(speakers)) if speakers[k]})
        self.start_btn.config(text="Stop")
        self._save_config()

    def stop(self):
        if self.engine:
            self.engine.stop()
            self.engine = None
        self.start_btn.config(text="Start")
        self.info_var.set("Stopped")
        for sp in self.spk:
            sp["status_var"].set("")
        self._save_config()

    def test(self, k):
        if not (self.engine and k < len(self.engine.channels) and self.engine.channels[k]):
            self.notify("SurroundSplit", "Give this speaker a device and press Start first.")
            return
        self.select(k)
        ch = self.engine.channels[k]
        ch.schedule_overlay(beep(ch.out_rate, freq=440.0 * 2 ** (k / 4)))

    def sync_clicks(self):
        if not self.engine:
            self.notify("SurroundSplit", "Start first.")
            return
        for ch in self.engine.channels:
            if ch:
                ch.schedule_overlay(clicks(ch.out_rate))

    def auto_sync(self):
        if not self.engine:
            self.notify("SurroundSplit", "Start first, then run auto-sync.")
            return
        if self.cal_thread:
            return
        if self.mic_var.get() not in self.mic_labels:
            self.notify("SurroundSplit", "Pick a microphone first (on the PC).", True)
            return
        mic = self.mics[self.mic_labels.index(self.mic_var.get())]
        if not self.ask(
                "Auto-sync",
                "Put the microphone where you sit, facing the middle of the room, and keep "
                "quiet for about 20 seconds.\n\nEach speaker will play a few sweep tones.\n\n"
                "Avoid a Bluetooth headset mic - it switches Bluetooth into low-quality call mode.", True):
            return
        self.cal_remote = self.from_remote
        self.remote_msg = "Auto-sync running... keep quiet."
        self.cal = MicCalibrator(self.engine, self.pa, mic)
        self.cal_result = None
        try:
            self.cal.open_mic()
        except CalibrationError as e:
            log.exception("mic open failed")
            self.notify("Auto-sync failed", str(e), True)
            return

        def work():
            try:
                self.cal_result = ("ok", self.cal.run())
            except Exception as e:
                log.exception("auto-sync failed")
                self.cal_result = ("error", str(e))
        self.cal_thread = threading.Thread(target=work, daemon=True)
        self.cal_thread.start()
        self.auto_btn.config(state="disabled")
        self.start_btn.config(state="disabled")

    def _finish_auto_sync(self):
        kind, data = self.cal_result
        self.cal_thread = None
        self.cal.close_mic()
        self.auto_btn.config(state="normal")
        self.start_btn.config(state="normal")
        self.from_remote = self.cal_remote          # report back where it was started
        try:
            self._report_auto_sync(kind, data)
        finally:
            self.from_remote = False

    def _report_auto_sync(self, kind, data):
        if kind == "error":
            self.notify("Auto-sync failed", data, True)
            return
        match = self.match_vol_var.get()
        lines, notes = [], []
        for k, r in data.items():
            sp = self.spk[k]
            sp["delay_var"].set(r["delay_ms"])
            if match:
                sp["vol_var"].set(r["volume"])
            self._apply(k)
            line = f"{self.name(k):18}  delay {r['delay_ms']:4d} ms   loudness {r['rel_db']:+5.1f} dB"
            if match:
                line += f"  ->  volume {r['volume']}%"
            if r["spread_ms"] > 25:
                line += f"   (wobbled {r['spread_ms']:.0f} ms - normal for some Bluetooth gear)"
            lines.append(line)
            if r["rel_db"] < -8:
                notes.append(f"{self.name(k)} is much quieter than the others. Turn up that speaker's "
                             f"own volume and its volume in Windows (click the speaker icon in the "
                             f"taskbar while it's selected, or Volume mixer).")
            elif r["rel_db"] > 8:
                notes.append(f"{self.name(k)} is much louder than the others - turn down its own volume.")
        self._save_config()
        msg = "\n".join(lines)
        if notes:
            msg += "\n\n" + "\n".join(notes)
            if match:
                msg += "\n\nVolume matching was limited so no speaker gets muted. Fix the speaker " \
                       "volumes above and run auto-sync again for an exact match."
        self.notify("Auto-sync done", msg + "\n\nPress 'Sync clicks' to double-check by ear.")

    def _poll_volume(self, gen):
        """Every 100 ms: copy the source device's Windows volume/mute into the mix."""
        eng = self.engine
        if not eng or gen != self._poll_gen:
            return
        r = self.src_volume.read() if (self.src_volume and self.follow_var.get()) else None
        if r is None:
            eng.master = 1.0
            self.vol_text = ""
        else:
            gain, pct, muted = r
            eng.master = gain
            self.vol_text = "  - muted" if muted else f"  - volume {pct}%"
        self.root.after(100, self._poll_volume, gen)

    def _levels_tick(self):
        """~15 times a second: update the live meters on the room map."""
        try:
            if self.engine:
                self.map.draw_levels(self.engine.levels())
                self._meters_on = True
            elif getattr(self, "_meters_on", False):
                self.map.delete("meter")
                self._meters_on = False
        except Exception:
            log.exception("levels")
        self.root.after(66, self._levels_tick)

    def start_remote(self):
        key = self.cfg.get("remote_key") or secrets.token_hex(3)
        self.remote = RemoteServer(int(self.cfg.get("remote_port", REMOTE_PORT)), key)
        try:
            self.remote.start()
        except OSError as e:
            log.warning("phone remote could not start: %s", e)
            self.remote_error = f"Phone remote couldn't start on port {self.remote.port}: {e}"
            self.remote = None
            return
        self.remote.levels_fn = self._levels_snapshot
        self._save_config()
        self._remote_loop()

    def _levels_snapshot(self):
        """Called from the web server's thread: only reads the engine, never touches tk."""
        eng = self.engine
        return eng.levels() if eng else {"spk": []}

    def _remote_loop(self):
        if not self.remote:
            return
        for _ in range(50):
            try:
                cmd = self.remote.commands.get_nowait()
            except queue.Empty:
                break
            self.from_remote = True
            try:
                self._remote_cmd(cmd)
            except Exception:
                log.exception("remote command failed: %s", cmd)
            finally:
                self.from_remote = False
        try:
            self.remote.state = self._remote_state()
        except Exception:
            log.exception("remote state")
        self.root.after(100, self._remote_loop)

    def _remote_cmd(self, c):
        cmd = c.get("cmd")
        if cmd == "start":
            if not self.engine and not self.cal_thread:
                self.start()
        elif cmd == "stop":
            if self.engine and not self.cal_thread:
                self.stop()
        elif cmd == "clicks":
            self.sync_clicks()
        elif cmd == "autosync":
            self.auto_sync()
        elif cmd == "test":
            self.test(int(c["i"]))
        elif cmd == "source_volume" and self.src_volume:
            self.src_volume.set_pct(float(c["pct"]))
        elif cmd == "source_mute" and self.src_volume:
            self.src_volume.set_mute(bool(c["on"]))
        elif cmd == "global":
            key, value = c.get("key"), c.get("value")
            if key == "rear_mode" and value in ("ambience", "mono", "off"):
                self.rear_var.set(value)
                if self.engine:
                    self.engine.set_rear_mode(value)
            elif key == "auto_upmix":
                self.auto_var.set(bool(value))
                self._set_auto()
            elif key == "center_fill":
                self.center_var.set(bool(value))
                self._set_center()
            elif key == "follow_volume":
                self.follow_var.set(bool(value))
            elif key == "match_volumes":
                self.match_vol_var.set(bool(value))
            self._save_config()
        elif cmd == "set":
            k = int(c["i"])
            if not 0 <= k < len(self.spk):
                return
            sp, field, value = self.spk[k], c.get("field"), c.get("value")
            if field == "volume":
                sp["vol_var"].set(int(min(max(float(value), 0), 150)))
                self._apply(k)
            elif field == "delay":
                sp["delay_var"].set(int(min(max(float(value), 0), 1000)))
                self._apply(k)
            elif field in ("angle", "angle2"):
                self.set_angle(k, float(value), 0 if field == "angle" else 1)
            elif field in ("mute", "solo"):
                sp[field] = bool(value)
                self._apply_all()
                self.map.redraw()
                return
            elif field == "sub":
                sp["sub_var"].set(bool(value))
                self._sub_toggled(k)
            elif field == "pair":
                if bool(value) != bool(sp["pair_var"].get()) and not self.cal_thread:
                    sp["pair_var"].set(bool(value))
                    self._pair_toggled(k)
            self._save_config()

    def _remote_state(self):
        eng = self.engine
        vol = self.src_volume.read() if (eng and self.src_volume) else None
        speakers = []
        for k, sp in enumerate(self.spk):
            dev = sp["dev_var"].get()
            speakers.append({
                "name": self.name(k), "device": short_name(dev), "used": dev != "(none)",
                "color": SPEAKER_COLORS[k % len(SPEAKER_COLORS)],
                "angle": round(sp["angle"]), "angle2": round(sp["angle2"]),
                "pair": bool(sp["pair_var"].get()), "sub": bool(sp["sub_var"].get()),
                "volume": round(self._num(sp["vol_var"], 100)), "delay": round(self._num(sp["delay_var"], 0)),
                "mute": sp["mute"], "solo": sp["solo"], "status": sp["status_var"].get(),
            })
        return {
            "running": eng is not None, "info": self.info_var.get(),
            "calibrating": self.cal_thread is not None,
            "cal_progress": self.cal.progress if (self.cal_thread and self.cal) else 0,
            "message": self.remote_msg,
            "source_volume": vol[1] if vol else None, "source_muted": vol[2] if vol else False,
            "rear_mode": self.rear_var.get(), "auto_upmix": bool(self.auto_var.get()),
            "center_fill": bool(self.center_var.get()),
            "follow_volume": bool(self.follow_var.get()), "match_volumes": bool(self.match_vol_var.get()),
            "guides": CHANNEL_GUIDES, "speakers": speakers,
        }

    def show_remote(self):
        """Window with the phone link and a QR code to scan."""
        win = tk.Toplevel(self.root)
        win.title("Phone remote")
        win.resizable(False, False)
        if not self.remote:
            ttk.Label(win, text=getattr(self, "remote_error", "Phone remote is off."), wraplength=360,
                      padding=16).pack()
            return
        url = self.remote.url()
        ttk.Label(win, text="Scan with your phone's camera (same Wi-Fi as this PC):",
                  padding=(16, 12, 16, 4)).pack()
        try:
            import qrcode
            qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(url)
            qr.make(fit=True)
            matrix = qr.get_matrix()
            cell = max(4, 260 // len(matrix))
            size = cell * len(matrix)
            cv = tk.Canvas(win, width=size, height=size, background="white", highlightthickness=0)
            for y, row in enumerate(matrix):
                for x, on in enumerate(row):
                    if on:
                        cv.create_rectangle(x * cell, y * cell, (x + 1) * cell, (y + 1) * cell,
                                            fill="black", outline="")
            cv.pack(padx=16, pady=4)
        except ImportError:
            ttk.Label(win, text="(install the 'qrcode' package to show a QR code here)",
                      foreground="#666").pack()
        e = ttk.Entry(win, width=44, justify="center")
        e.insert(0, url)
        e.state(["readonly"])
        e.pack(padx=16, pady=(8, 2))
        ttk.Label(win, text=f"Key: {self.remote.key}", foreground="#666").pack()
        ttk.Label(win, text="The first time, allow SurroundSplit through Windows Firewall on\n"
                            "Private networks, or the phone can't connect.",
                  foreground="#666", justify="center", padding=(16, 6, 16, 14)).pack()

    def _tick(self):
        if self.engine:
            eng = self.engine
            try:
                eng.watchdog()
            except Exception:
                log.exception("watchdog")
            if not self.cal_thread:
                layout = CHANNEL_LAYOUTS.get(eng.in_ch, f"{eng.in_ch} ch")
                extra = "  - stereo content, rear upmixed" if eng.upmixing() else ""
                self.info_var.set(f"Running - source {layout} @ {eng.in_rate} Hz{self.vol_text}{extra}")
            for k, ch in enumerate(eng.channels):
                if k >= len(self.spk):
                    break
                if ch is None:
                    self.spk[k]["status_var"].set("")
                    continue
                if eng.stalled(k):
                    text = "speaker isn't taking audio - restarting it"
                    if eng.restarts[k] >= 3:
                        text = (f"not responding ({eng.restarts[k]} restarts) - is it connected? "
                                f"Too many BT speakers on one adapter?")
                else:
                    text = ch.status()
                    if eng.restarts[k]:
                        text += f"   restarts {eng.restarts[k]}"
                if eng.out_api[k] and "WASAPI" not in eng.out_api[k]:
                    text += f"   (via {eng.out_api[k]})"
                sp = self.spk[k]
                if sp["mute"]:
                    text = "MUTED  " + text
                elif any(s["solo"] for s in self.spk):
                    text = ("SOLO  " if sp["solo"] else "(silent: another speaker is solo)  ") + text
                self.spk[k]["status_var"].set(text)
        if self.cal_thread:
            if self.cal_result is not None:
                self._finish_auto_sync()
            else:
                self.info_var.set(f"Auto-sync: listening... {self.cal.progress * 100:3.0f}%")
        self.root.after(200 if self.cal_thread else 500, self._tick)

    def close(self):
        if self.remote:
            self.remote.stop()
        if self.cal:
            self.cal.close_mic()
        self.stop()
        self.pa.terminate()
        self.root.destroy()


def main():
    if pyaudio is None:
        raise SystemExit("Missing dependency: run  pip install pyaudiowpatch numpy")
    from logging.handlers import RotatingFileHandler
    handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    log.info("SurroundSplit starting")
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
