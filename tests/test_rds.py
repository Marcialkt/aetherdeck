"""RDS: the station name and text must survive the whole path, from radio signal to decoder."""
import numpy as np
import pytest

import rds
import sdrpanel as sp

TEXT = "Ahora suena: Canción de prueba"


def station(fs, seconds, level=0.04, snr_db=None, drift=0.0, seed=1):
    """FM station at 0 Hz with stereo-like audio, a pilot tone and RDS. drift: clock error (ppm)."""
    n = int(fs * seconds)
    t = np.arange(n) / fs * (1 + drift * 1e-6)
    loop = rds.baseband(rds.encode_groups("RADIO Ñ1", TEXT), fs)
    data = np.interp(t * fs % len(loop), np.arange(len(loop) + 1), np.append(loop, loop[0]))
    left_right = np.sin(2 * np.pi * 3100 * t) * np.sin(2 * np.pi * 38000 * t)
    mpx = 0.35 * np.sin(2 * np.pi * 800 * t) + 0.2 * left_right + 0.09 * np.sin(2 * np.pi * 19000 * t) + level * data
    x = np.exp(2j * np.pi * 75000 * np.cumsum(mpx) / fs)
    if snr_db is not None:
        g = np.random.default_rng(seed)
        x = x + (g.standard_normal(n) + 1j * g.standard_normal(n)) * 10 ** (-snr_db / 20) / np.sqrt(2)
    return x.astype(np.complex64)


def listen(x, fs):
    d = sp.DSP(fs)
    d.configure("WFM", 180000)
    for i in range(0, len(x) - d.block + 1, d.block):
        d.demod(x[i:i + d.block])
    return d.rds


@pytest.mark.parametrize("fs", [1_024_000, 2_048_000, 2_400_000])
def test_name_and_text_from_the_radio_signal(fs):
    r = listen(station(fs, 6), fs)
    assert r.info() == {"ps": "RADIO Ñ1", "rt": TEXT, "pty": "Pop music", "pi": "E0DE"}


def test_works_with_noise_and_clock_error():
    r = listen(station(1_024_000, 8, snr_db=12, drift=60), 1_024_000)
    assert (r.ps, r.rt) == ("RADIO Ñ1", TEXT)


def test_noise_never_invents_a_station():
    g = np.random.default_rng(3)
    n = 1_024_000 * 10
    x = (g.standard_normal(n) + 1j * g.standard_normal(n)).astype(np.complex64)
    r = listen(x, 1_024_000)
    assert (r.ps, r.rt, r.pi) == ("", "", None)


def test_blocks_of_any_size_give_the_same_result():
    fs = 256_000
    loop = rds.baseband(rds.encode_groups("SIZES", "ok"), fs)
    x = np.tile(loop, 6)
    r = rds.RdsDecoder(fs)
    i, g = 0, np.random.default_rng(5)
    while i < len(x):
        k = int(g.integers(1000, 9000))
        r.feed(x[i:i + k])
        i += k
    assert (r.ps, r.rt) == ("SIZES", "ok")


def test_reset_forgets_the_station():
    r = listen(station(1_024_000, 5), 1_024_000)
    assert r.ps
    r.reset()
    assert r.info() == {"ps": "", "rt": "", "pty": "", "pi": ""}
