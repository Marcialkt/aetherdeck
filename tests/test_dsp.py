"""Signal processing: the demodulators must recover a known tone from a synthetic radio signal."""
import numpy as np
import pytest

import sdrpanel as sp

FS = 1_024_000.0


def tone_freq(audio, rate):
    """Strongest frequency in an audio buffer (Hz)."""
    a = audio[len(audio) // 4:]  # skip the filters' start-up
    spec = np.abs(np.fft.rfft(a * np.hanning(len(a))))
    return np.fft.rfftfreq(len(a), 1 / rate)[int(np.argmax(spec[5:])) + 5]


def run(dsp, x):
    out = []
    for i in range(0, len(x) - dsp.block + 1, dsp.block):
        a, _ = dsp.demod(x[i:i + dsp.block])
        out.append(a)
    return np.concatenate(out)


def test_rates_are_consistent():
    d = sp.DSP(2_048_000)
    assert d.fs1 == pytest.approx(d.fs / d.d1)
    assert 40_000 <= d.ar <= 60_000  # audio near 48 kHz
    assert d.block % (d.d1 * d.d2) == 0


@pytest.mark.parametrize("mode,bw", [("NFM", 12500), ("WFM", 180000)])
def test_fm_demod_recovers_tone(mode, bw):
    t = np.arange(int(FS * 0.6)) / FS
    dev = 3000 if mode == "NFM" else 50000
    x = np.exp(1j * (2 * np.pi * 1000 * t + dev / 1000 * np.sin(2 * np.pi * 1000 * t))).astype(np.complex64)
    d = sp.DSP(FS)
    d.configure(mode, bw)
    d.offset = 1000  # the station sits 1 kHz above the tuned centre
    a = run(d, x)
    assert tone_freq(a, d.ar) == pytest.approx(1000, abs=30)


def test_am_demod_recovers_tone():
    t = np.arange(int(FS * 0.6)) / FS
    x = ((1 + 0.5 * np.sin(2 * np.pi * 700 * t)) * np.exp(2j * np.pi * 20000 * t)).astype(np.complex64)
    d = sp.DSP(FS)
    d.configure("AM", 8000)
    d.offset = 20000
    a = run(d, x)
    assert tone_freq(a, d.ar) == pytest.approx(700, abs=30)


def test_spectrum_peak_at_signal():
    F = 1024
    t = np.arange(F * 4) / FS
    x = np.exp(2j * np.pi * 100_000 * t).astype(np.complex64)
    d = sp.DSP(FS)
    db = d.spectrum(x, F)
    k = int(np.argmax(db))
    assert (k - F // 2) * FS / F == pytest.approx(100_000, abs=FS / F)
    assert db[k] == pytest.approx(0, abs=1)  # full-scale tone = 0 dBFS


def test_voice_detector_rejects_noise_and_steady_tone():
    ar = 48000
    rng = np.random.default_rng(1)
    noise = rng.normal(0, 0.3, ar * 2).astype(np.float32)
    assert sp.voice_features(noise, ar, car=0.1)["verdict"] == "no"  # no carrier
    t = np.arange(ar * 2) / ar
    tone = (0.5 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
    f = sp.voice_features(tone, ar, car=1.0)
    assert f["verdict"] == "no"


def test_voice_detector_accepts_syllables():
    """A buzzy 'voice' (harmonics at 150 Hz) switched on and off 4 times a second, like syllables."""
    ar = 48000
    t = np.arange(ar * 2) / ar
    rng = np.random.default_rng(2)
    buzz = sum(np.sin(2 * np.pi * 150 * k * t) / k for k in range(2, 12))
    env = (np.sin(2 * np.pi * 4 * t) > 0) * (0.6 + 0.4 * np.sin(2 * np.pi * 0.7 * t))
    a = (0.3 * buzz * env + rng.normal(0, 0.005, len(t))).astype(np.float32)
    f = sp.voice_features(a, ar, car=1.0)
    assert f["verdict"] in ("voice", "maybe"), f
