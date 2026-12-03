"""Core audio tests: resampling/drift, panning, subwoofer routing, auto-upmix, mic auto-sync.
Run with:  python -m pytest tests
"""
import os
import sys
import threading
import time

import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import surroundsplit as ss  # noqa: E402

if ss.pyaudio is None:                      # lets the DSP be tested without the audio library
    ss.pyaudio = type("FakePyAudio", (), {"paContinue": 0})


class FakeEngine(ss.Engine):
    """Engine with no audio devices: feed it blocks through _capture_cb directly."""
    def __init__(self, layouts, in_ch=8, crossover=True):
        self.in_ch, self.in_rate = in_ch, 48000
        self.rear_mode, self.calibrating = "ambience", False
        self.speakers = [{"name": f"spk{k}"} for k in range(len(layouts))]
        self.names = [f"spk{k}" for k in range(len(layouts))]
        self.layouts = layouts
        self.auto, self.auto_upmix = ss.AutoUpmix(48000), False
        self.master = self._master_now = 1.0
        self.sos = self.zi = None
        if crossover:
            self._design_crossover()
        self._rebuild()
        self.channels = [ss.SpeakerChannel(48000, 48000, len(l["angles"])) for l in layouts]


def feed(eng, channel, freq, seconds=1.0, extra=None):
    for c in eng.channels:
        c.buf = c.buf[:0]
    t = np.arange(int(48000 * seconds)) / 48000
    for i in range(0, len(t), 480):
        x = np.zeros((480, eng.in_ch), np.float32)
        x[:, channel] = 0.5 * np.sin(2 * np.pi * freq * t[i:i + 480])
        if extra is not None:
            extra(x)
        eng._capture_cb(x.tobytes(), 480, None, 0)
    return [np.sqrt(np.mean(c.buf[-24000:] ** 2, axis=0)) for c in eng.channels]


# ---------------------------------------------------------------- resampler / drift
def test_drift_and_rate_mismatch_stay_locked():
    in_rate, out_rate = 48000, 44100
    ch = ss.SpeakerChannel(in_rate, out_rate)
    ch.delay_ms = 200
    true_in = in_rate * (1 + 80e-6)                 # source clock 80 ppm fast
    phase, next_in, next_out, sim = 0, 0.0, 0.0, 0.0
    fills, tone = [], []
    while sim < 300:
        if next_in <= next_out:
            t = (phase + np.arange(480)) / in_rate
            phase += 480
            ch.push((0.5 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32))
            next_in += 480 / true_in
        else:
            y = ch.pull(out_rate // 50)[:, 0]
            next_out += (out_rate // 50) / out_rate
            if 200 < sim < 201:
                tone.append(y)
            if sim > 60 and not ch.starving:
                fills.append(len(ch.buf) / in_rate * 1000)
        sim = min(next_in, next_out)
        if 100 < sim < 100.01:
            ch.delay_ms = 450                       # slider moved mid-run
    assert ch.underruns <= 1
    late = np.array(fills[-3000:])
    assert abs(late.mean() - (ss.BASE_LATENCY_MS + 450 - 20)) < 5   # minus one output block
    y = np.concatenate(tone)
    spec = np.abs(np.fft.rfft(y * np.hanning(len(y))))
    peak = np.fft.rfftfreq(len(y), 1 / out_rate)[spec.argmax()]
    assert abs(peak - 1000) < 2


# ---------------------------------------------------------------- panning
def test_pan_keeps_power_and_maps_channels():
    m = ss.layout_matrix(8, [-30, 30, 180])
    np.testing.assert_allclose(m[0], [1, 0, 0], atol=1e-6)            # FL -> left
    np.testing.assert_allclose(m[2], [0.7071, 0.7071, 0], atol=1e-3)  # centre split
    for row in (0, 1, 2, 4, 5, 6, 7):
        assert abs((m[row] ** 2).sum() - 1) < 1e-5                    # constant power


def test_pan_edge_cases():
    np.testing.assert_allclose(ss.pan_gains(123, [50]), [1])
    np.testing.assert_allclose(ss.pan_gains(-30, [-30, -30, 30]), [0.7071, 0.7071, 0], atol=1e-3)
    up = ss.upmix_matrix(2, [-30, 30])            # no rear speaker -> no ambience leak
    np.testing.assert_allclose(up, [[1, 0], [0, 1]], atol=1e-6)


# ---------------------------------------------------------------- pairs + subwoofer
LAYOUT = [{"angles": [-60, -120], "sub": True}, {"angles": [0]}, {"angles": [180]}, {"angles": [90]}]


def test_stereo_pair_gets_separate_signals():
    r = np.concatenate(feed(FakeEngine(LAYOUT), 6, 1000))   # side-left
    assert r[0] > 0.2 and r[1] > 0.2 and r[2:].max() < 0.01  # between the pair's L and R
    r = np.concatenate(feed(FakeEngine(LAYOUT), 0, 1000))   # front-left
    assert r[1] < 0.01                                       # pair's R (at -120) stays quiet


def test_lfe_goes_only_to_sub():
    r = np.concatenate(feed(FakeEngine(LAYOUT), 3, 40))
    assert r[:2].min() > 0.15 and r[2:].max() < 0.01


def test_bass_redirect_only_below_crossover():
    low = np.concatenate(feed(FakeEngine(LAYOUT), 2, 40))     # centre 40 Hz
    high = np.concatenate(feed(FakeEngine(LAYOUT), 2, 1000))  # centre 1 kHz
    assert low[:2].min() > 0.08                               # sub device gets the bass
    assert high[:2].max() < 0.01                              # ...but not the treble


def test_lfe_without_crossover_still_reaches_sub():
    r = np.concatenate(feed(FakeEngine(LAYOUT, crossover=False), 3, 40))
    assert r[:2].min() > 0.1 and r[2:].max() < 0.01


# ---------------------------------------------------------------- auto-upmix
def test_auto_upmix_engages_for_stereo_content_and_releases_for_surround():
    eng = FakeEngine([{"angles": [-30]}, {"angles": [30]}, {"angles": [180]}])
    eng.auto_upmix = True
    rng = np.random.default_rng(0)

    def run(seconds, surround):
        for _ in range(int(seconds * 100)):
            x = np.zeros((480, 8), np.float32)
            x[:, 0], x[:, 1] = rng.normal(0, .2, 480), rng.normal(0, .2, 480)
            if surround:
                x[:, 4], x[:, 5] = rng.normal(0, .2, 480), rng.normal(0, .2, 480)
            for c in eng.channels:
                c.buf = c.buf[-1000:]
            eng._capture_cb(x.tobytes(), 480, None, 0)
    run(5, False)
    assert eng.upmixing()
    run(1, True)
    assert not eng.upmixing()
    run(7, False)
    assert eng.upmixing()


# ---------------------------------------------------------------- mic auto-sync (simulated room)
@pytest.mark.parametrize("gains,echo,silent", [((1, .5, .25), 0.6, False),
                                               ((1, .5, .25), 1.5, False),
                                               ((0, 1, 0), 0.6, True)])
def test_auto_sync(gains, echo, silent):
    class Eng:
        in_rate, calibrating = 48000, False
        speakers = [{"name": n} for n in ("a", "b", "c")]
        names = ["a", "b", "c"]
    eng = Eng()
    out_rates, hidden = [48000, 44100, 48000], [0.180, 0.320, 0.245]
    eng.channels = [ss.SpeakerChannel(48000, r) for r in out_rates]
    played, stop = [[] for _ in range(3)], threading.Event()

    def speaker(k):
        r, blk, start, j = out_rates[k], out_rates[k] // 50, time.perf_counter(), 0
        while not stop.is_set():
            if time.perf_counter() < start + j / r:
                time.sleep(0.001)
                continue
            played[k].append((start + (j + np.arange(blk)) / r, eng.channels[k].pull(blk)[:, 0]))
            j += blk
    for k in range(3):
        threading.Thread(target=speaker, args=(k,), daemon=True).start()
    time.sleep(0.5)

    class SimCal(ss.MicCalibrator):
        def open_mic(self):
            self.mic_rate, self.t_open, self._run = 44100, time.perf_counter(), True

            def rec():
                n = 0
                while self._run:
                    if time.perf_counter() < self.t_open + n / 44100:
                        time.sleep(0.002)
                        continue
                    self.chunks.append(np.zeros(441, np.float32))
                    n += 441
            threading.Thread(target=rec, daemon=True).start()

        def close_mic(self):
            self._run = False

        def _analyse(self, mic_rate, plan, active):
            n = sum(len(c) for c in list(self.chunks))
            grid = self.t_open + np.arange(n) / 44100
            rec = np.random.default_rng(1).normal(0, 0.05, n)
            for k in range(3):
                snap = list(played[k])
                t = np.concatenate([p[0] for p in snap])
                y = np.concatenate([p[1] for p in snap])
                rec += np.interp(grid - hidden[k], t, y, left=0, right=0) * gains[k]
                rec += np.interp(grid - hidden[k] - 0.012, t, y, left=0, right=0) * gains[k] * echo
            self.chunks = [rec.astype(np.float32)]
            return super()._analyse(mic_rate, plan, active)

    cal = SimCal(eng, None, {"name": "mic"})
    cal.open_mic()
    time.sleep(1.0)
    try:
        if silent:
            with pytest.raises(ss.CalibrationError):
                cal.run()
            return
        res = cal.run()
    finally:
        cal.close_mic()
        stop.set()
    expected = [round((max(hidden) - h) * 1000) for h in hidden]
    for k in range(3):
        assert abs(res[k]["delay_ms"] - expected[k]) <= 3


# ---------------------------------------------------------------- source volume (Windows slider)
def test_master_volume_scales_every_speaker_without_clicks():
    eng = FakeEngine([{"angles": [-30]}, {"angles": [30]}, {"angles": [180]}])
    full = np.concatenate(feed(eng, 0, 1000) + feed(eng, 1, 1000))
    eng.master = 0.5
    half = np.concatenate(feed(eng, 0, 1000) + feed(eng, 1, 1000))
    assert np.allclose(half, full * 0.5, atol=1e-3)
    eng.master = 0.0                                     # muted
    assert np.concatenate(feed(eng, 0, 1000)).max() < 1e-6
    # the change is ramped across one block, not a jump
    eng.master = 1.0
    for c in eng.channels:
        c.buf = c.buf[:0]
    eng._capture_cb(np.ones((480, 8), np.float32).tobytes(), 480, None, 0)
    ramp = eng.channels[0].buf[:, 0]
    assert ramp[0] < 0.01 and np.all(np.diff(ramp) >= -1e-6)


def test_source_volume_handles_missing_device():
    # On Windows this runs the real Core Audio lookup; elsewhere pycaw is missing.
    sv = ss.SourceVolume("No Such Device (nowhere) [Loopback]")
    assert sv.name == "No Such Device (nowhere)"
    assert sv.read() is None
    if sys.platform == "win32":                     # the Core Audio lookup itself must work
        assert sv.error is None, sv.error
        print("playback endpoints seen:", sv.endpoints)


# ---------------------------------------------------------------- phone remote server
def test_remote_server_page_auth_and_commands():
    import json
    import urllib.error
    import urllib.request
    srv = ss.RemoteServer(0, "abc123")              # port 0 = any free port
    srv.start()
    port = srv.httpd.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "SurroundSplit Remote" in page and "/api/state" in page
        with pytest.raises(urllib.error.HTTPError) as e:   # no key
            urllib.request.urlopen(base + "/api/state")
        assert e.value.code == 403
        srv.state = {"running": True}
        req = urllib.request.Request(base + "/api/state", headers={"X-Key": "abc123"})
        assert json.loads(urllib.request.urlopen(req).read()) == {"running": True}
        req = urllib.request.Request(base + "/api/cmd", data=b'{"cmd": "set", "i": 0, "field": "delay", "value": 42}',
                                     headers={"X-Key": "wrong", "Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(req)
        assert srv.commands.empty()                   # wrong key -> nothing queued
        req = urllib.request.Request(base + "/api/cmd", data=b'{"cmd": "set", "i": 0, "field": "delay", "value": 42}',
                                     headers={"X-Key": "abc123", "Content-Type": "application/json"})
        assert json.loads(urllib.request.urlopen(req).read()) == {"ok": True}
        assert srv.commands.get_nowait() == {"cmd": "set", "i": 0, "field": "delay", "value": 42}
    finally:
        srv.stop()


# ---------------------------------------------------------------- stereo centre fill
USER_LAYOUT = [-30, 0, 30, 180]     # MPOW (L), Charge 5 (centre), Clip 4 (R), Clip 3 (rear)


def test_centre_speaker_gets_stereo():
    m = ss.upmix_matrix(2, USER_LAYOUT, "ambience")
    assert m[0, 1] > 0.4 and m[1, 1] > 0.4              # centre gets both L and R
    assert m[0, 0] > m[0, 1] and m[1, 2] > m[1, 1]      # but L/R still lead on their side
    mono = m[0] + m[1]                                   # a voice in the middle (L = R)
    assert mono[1] >= mono[0] * 0.9                      # ...is clearly in the centre speaker


def test_centre_fill_can_be_turned_off_and_needs_a_centre_speaker():
    m = ss.upmix_matrix(2, USER_LAYOUT, "ambience", center_fill=False)
    assert m[0, 1] == 0 and m[1, 1] == 0
    m = ss.upmix_matrix(2, [-30, 30, 180], "ambience")   # no speaker in front: unchanged
    np.testing.assert_allclose(m[:, :2], [[1, 0], [0, 1]], atol=1e-6)


def test_centre_fill_applies_to_stereo_on_7_1():
    eng = FakeEngine([{"angles": [a]} for a in USER_LAYOUT])
    assert eng.up_matrix[0, 1] > 0.4                     # auto-upmix path (stereo content on 7.1)
    assert eng.matrix[2, 1] > 0.99                       # real 7.1: FC still goes to the centre


# ---------------------------------------------------------------- stereo ambience on side speakers
SIDE_LAYOUT = [-35, 35, 90, -90, 180]   # hifi pair front, Clips at the sides, Charge 5 behind


@pytest.mark.parametrize("pair", [25, 35])
def test_side_speakers_get_stereo_ambience(pair):
    layout = [-pair, pair, 90, -90, 180]
    m = ss.upmix_matrix(2, layout, "ambience")
    assert m[0, 3] > 0.5 and m[1, 2] > 0.5          # left Clip leans left, right Clip leans right
    assert abs(m[0, 4]) > 0.5                        # the rear speaker isn't left out
    assert abs((m[0] + m[1])[4]) < 1e-6              # voices cancel fully behind you
    assert (m[0] + m[1])[2:4].max() < 0.35           # ...and mostly at the sides


def test_ambience_never_reaches_front_speakers_and_old_layout_unchanged():
    m = ss.upmix_matrix(2, [-30, 30, 180], "ambience")
    np.testing.assert_allclose(m, [[1, 0, 0.7], [0, 1, -0.7]], atol=1e-6)
    m = ss.upmix_matrix(2, [-30, 30, 90, -90], "ambience")
    np.testing.assert_allclose(m[:, :2], [[1, 0], [0, 1]], atol=1e-6)


def test_mono_rear_mode_reaches_all_surround_speakers():
    m = ss.upmix_matrix(2, SIDE_LAYOUT, "mono")
    assert (m[0, 2:] > 0.3).all() and np.allclose(m[0, 2:], m[1, 2:])


# ---------------------------------------------------------------- live visualiser levels
def test_levels_show_where_the_sound_goes():
    import json
    eng = FakeEngine([{"angles": [-30]}, {"angles": [30]}, {"angles": [-90]}, {"angles": [180]}])
    eng.channels = [ss.SpeakerChannel(48000, 48000, 1) for _ in range(4)]
    feed(eng, 6, 1000, seconds=0.5)                 # side-left (SL, -90) only
    for c in eng.channels:
        c.pull(960)                                 # one block, while the tone is still playing
    lv = eng.levels()
    json.dumps(lv)                                  # must be sendable to the phone
    disp = [e["disp"][0] for e in lv["spk"]]
    assert disp[2] > 0.8 and max(disp[0], disp[1], disp[3]) < 0.1   # only the left speaker lights
    assert lv["in"][6] > 0.8 and max(lv["in"][:6]) < 0.05            # and only SL is coming in
    assert lv["in_angles"][6] == -90 and lv["in_angles"][3] is None  # LFE has no direction


def test_levels_endpoint_needs_key():
    import urllib.error
    import urllib.request
    srv = ss.RemoteServer(0, "abc123")
    srv.levels_fn = lambda: {"spk": [], "in": [0.5]}
    srv.start()
    base = f"http://127.0.0.1:{srv.httpd.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/api/levels")
        req = urllib.request.Request(base + "/api/levels", headers={"X-Key": "abc123"})
        assert b'"in": [0.5]' in urllib.request.urlopen(req).read()
    finally:
        srv.stop()


def test_slider_gain_follows_windows_curve():
    assert ss.slider_gain(1.0) == 1.0 and ss.slider_gain(0) == 0
    db = lambda x: 20 * np.log10(ss.slider_gain(x))
    assert -11 < db(0.5) < -9          # half volume is about -10 dB, like Windows
    assert -35 < db(0.1) < -31
    assert db(0.4) > -15               # a mid-low slider is never near-silent
