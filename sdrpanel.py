#!/usr/bin/env python3
"""AetherDeck - full control of an SDR (HackRF / RTL-SDR) from your phone's browser.

One aiohttp process:
  * hot-plug detection of the USB dongle (sysfs, no lsusb)
  * live receiver with SoapySDR: spectrum + waterfall + WFM/NFM/AM/USB/LSB audio
  * wideband sweep (hackrf_sweep / fast hopping sweep for RTL-SDR)
  * ISM sensor decoder (rtl_433) and amateur packet / APRS decoder (multimon-ng)
  * IQ (.cs8) and audio (.wav) recording, file manager
  * full web terminal (pty) and quick tools
By default it only listens on 127.0.0.1. Publish it on your tailnet with `tailscale serve`:
then only the tailnet owner (Tailscale-User-Login header) is let in.
"""
import asyncio
import collections
import glob
import json
import logging
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import threading
import time
import wave
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
from aiohttp import web, WSMsgType
import scipy.fft as _sfft
from scipy.signal import upfirdn as _upfirdn, lfilter as _lfilter, butter as _butter, sosfilt as _sosfilt, sosfilt_zi as _sosfilt_zi

import rds

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
DATA = Path(os.environ.get("SDR_DATA_DIR") or BASE)  # settings.json + recordings/
REC = DATA / "recordings"
SETTINGS_FILE = DATA / "settings.json"
HOST = os.environ.get("SDR_HOST", "127.0.0.1")
PORT = int(os.environ.get("SDR_PORT", "8091"))
NOAUTH = os.environ.get("SDR_DEV_NOAUTH") == "1"
# extra host names accepted when the login check is off (SDR_DEV_NOAUTH=1)
HOSTS = {x.strip().lower() for x in os.environ.get("SDR_HOSTS", "").split(",") if x.strip()}
LOOPBACK = HOST in ("127.0.0.1", "::1", "localhost")
# the web terminal is a real shell: off with SDR_TERMINAL=0, and always off when there is
# no login check and the panel listens on the network
TERMINAL = os.environ.get("SDR_TERMINAL", "1") != "0" and not (NOAUTH and not LOOPBACK)
VERSION = "2.4.0"

DBMIN, DBMAX = -160.0, 20.0  # rango fijo del cuantizado uint8 de espectro
STARTED = time.time()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sdr")

KNOWN_USB = {
    ("1d50", "6089"): ("hackrf", "HackRF One"),
    ("1d50", "cc15"): ("hackrf", "rad1o"),
    ("1d50", "604b"): ("hackrf", "HackRF Jawbreaker"),
    ("0bda", "2838"): ("rtlsdr", "RTL-SDR"),
    ("0bda", "2832"): ("rtlsdr", "RTL-SDR (2832)"),
    ("1d50", "60a1"): ("airspy", "Airspy"),
    ("03eb", "800c"): ("airspyhf", "Airspy HF+"),
    ("1df7", "3000"): ("sdrplay", "SDRplay RSP1"),
    ("1df7", "3010"): ("sdrplay", "SDRplay RSP2"),
    ("0456", "b673"): ("plutosdr", "ADALM-PLUTO"),
    ("1d50", "6108"): ("lime", "LimeSDR"),
    ("2cf0", "5250"): ("bladerf", "bladeRF 2.0"),
    ("2500", "0020"): ("uhd", "USRP B2xx"),
}
DEMO = os.environ.get("SDR_DEMO") == "1"
SUPPORTED = ("hackrf", "rtlsdr", "demo") if DEMO else ("hackrf", "rtlsdr")
# SDR_ONLY=hackrf: only use this kind of SDR (e.g. leave every RTL-SDR to another program)
ONLY = {x.strip() for x in os.environ.get("SDR_ONLY", "").split(",") if x.strip()}
if ONLY:
    SUPPORTED = tuple(k for k in SUPPORTED if k in ONLY or k == "demo")
# SDR_EXCLUDE=SERIAL,PRODUCT: serials or USB product names the panel never touches
# (useful when another program, e.g. an ADS-B decoder, owns one of your dongles)
EXCLUDE = {x.strip() for x in os.environ.get("SDR_EXCLUDE", "").split(",") if x.strip()}


def rtl_index(serial):
    """librtlsdr index for a serial, WITHOUT opening any dongle (reads the USB strings only).
    Needed because rtl_power -d 00000001 reads '00000001' as index 1, not as a serial."""
    import ctypes
    import ctypes.util
    try:
        lib = ctypes.CDLL(ctypes.util.find_library("rtlsdr") or "librtlsdr.so.2")
    except OSError:
        try:
            lib = ctypes.CDLL("librtlsdr.so.0")
        except OSError:
            return None
    lib.rtlsdr_get_device_count.restype = ctypes.c_uint32
    for i in range(lib.rtlsdr_get_device_count()):
        m, p, s = (ctypes.create_string_buffer(256) for _ in range(3))
        if lib.rtlsdr_get_device_usb_strings(ctypes.c_uint32(i), m, p, s) == 0 and s.value.decode(errors="replace") == serial:
            return i
    return None


def rtl_sel(dev):
    """-d selector for rtl_power: the real index of this dongle's serial. Raises an error
    (better than grabbing a dongle another program is using) if it can't be found."""
    s = dev.get("serial") or ""
    i = rtl_index(s) if s else 0
    if i is None:
        raise RuntimeError(f"RTL-SDR with serial {s} not found")
    return str(i)

SAMPLE_RATES = {
    "hackrf": [2_000_000, 2_400_000, 4_000_000, 8_000_000, 10_000_000, 12_500_000, 16_000_000, 20_000_000],
    "rtlsdr": [250_000, 1_024_000, 1_536_000, 1_800_000, 2_048_000, 2_400_000, 2_560_000, 2_880_000, 3_200_000],
    "demo": [1_024_000],
}
DEMOD_MAX_SR = 3_200_000  # por encima, solo espectro (CPU de la Pi 3)
MODES = ["WFM", "NFM", "AM", "USB", "LSB", "RAW"]
# solo modos de radioaficionado: nada de buscapersonas ni llamadas selectivas de empresas
MM_DECODERS = ["AFSK1200", "AFSK2400", "FSK9600", "MORSE_CW"]
# decodificadores de datos que el modo automatico deja siempre escuchando (baratos de CPU)
AUTO_MM = ["AFSK1200", "FSK9600"]
MM_KIND = [("AFSK1200", "APRS / Packet"), ("AFSK2400", "Packet 2400"), ("FSK9600", "Packet 9600"),
           ("MORSE", "Morse")]
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# ---- buscador de voces: solo bandas de radioaficionado (Espana/Europa)
# (nombre, desde, hasta, modo, ancho de canal, rejilla, desplazamiento de la rejilla, activa por defecto)
HUNT_BANDS = [
    ("Amateur 2 m", 144.600e6, 146.000e6, "NFM", 12500, 12500, 0, True),
    ("Amateur 70 cm", 430.000e6, 440.000e6, "NFM", 12500, 12500, 0, True),
]
HUNT_NAMES = [b[0] for b in HUNT_BANDS]
_VOICE_SOS = {}


def voice_features(a, ar, car):
    """a: audio demodulado sin silenciar (~1.3 s), car: fraccion de bloques con portadora.
    Devuelve medidas y si es voz: la voz tiene silabas (la energia sube y baja 2-8 veces/s),
    pausas y la energia concentrada en 300-1500 Hz; los datos/digital son energia constante y
    plana, una portadora muda casi no tiene energia y el ruido no tiene portadora."""
    if ar not in _VOICE_SOS:
        from scipy.signal import butter
        _VOICE_SOS[ar] = butter(4, [300, 3000], btype="bandpass", fs=ar, output="sos")
    v = _sosfilt(_VOICE_SOS[ar], a.astype(np.float64))[int(ar * 0.05):]  # fuera el transitorio del filtro
    fl = int(ar * 0.02)
    n = len(v) // fl
    if n < 20:
        return {"voice": False, "why": "too short"}
    E = (v[: n * fl].reshape(n, fl) ** 2).mean(1) + 1e-12
    rms = float(np.sqrt(E.mean()))
    cv = float(E.std() / E.mean())
    env = np.sqrt(E)
    env = env - env.mean()
    es = np.abs(np.fft.rfft(env * np.hanning(n))) ** 2
    ef = np.fft.rfftfreq(n, 0.02)
    syl = float(es[(ef >= 1.5) & (ef <= 8)].sum() / (es[ef >= 0.5].sum() + 1e-20))
    # pausas: fraccion de tramas 20 ms muy por debajo de la mediana (huecos entre silabas)
    gaps = float(np.mean(E < np.median(E) * 0.15))
    X = np.abs(np.fft.rfft(v[: (len(v) // 2048) * 2048].reshape(-1, 2048) * np.hanning(2048), axis=1)) ** 2
    Xm = X.mean(0)
    xf = np.fft.rfftfreq(2048, 1 / ar)
    lo = Xm[(xf >= 300) & (xf < 1500)].sum()
    hi = Xm[(xf >= 1500) & (xf < 3000)].sum() + 1e-20
    tilt = float(10 * math.log10(lo / hi + 1e-20))
    # planitud espectral 300-3000 (0 = tonos/armonicos, 1 = ruido blanco)
    band = Xm[(xf >= 300) & (xf < 3000)] + 1e-20
    flat = float(np.exp(np.mean(np.log(band))) / np.mean(band))
    tone = float(np.max(np.convolve(band, np.ones(3), "same")) / band.sum())  # un tono fijo = una raya
    # energia por debajo de 250 Hz frente a la de la voz: rafagas de datos/clics viven abajo, la voz no
    r = a.astype(np.float64)[int(ar * 0.05):]
    R = np.abs(np.fft.rfft(r[: (len(r) // 4096) * 4096].reshape(-1, 4096) * np.hanning(4096), axis=1)) ** 2
    rf = np.fft.rfftfreq(4096, 1 / ar)
    Rm = R.mean(0)
    low = float(10 * math.log10(Rm[(rf >= 60) & (rf < 250)].sum() / (Rm[(rf >= 300) & (rf < 3000)].sum() + 1e-20) + 1e-20))
    f = {"car": round(car, 2), "rms": round(rms, 4), "cv": round(cv, 2), "syl": round(syl, 2),
         "gaps": round(gaps, 2), "tilt": round(tilt, 1), "flat": round(flat, 2), "low": round(low, 1),
         "tone": round(tone, 2)}
    # requisitos duros (sin ellos no puede ser una emisora de voz) y rasgos blandos (la voz real
    # a veces falla uno: acentos, ruido de fondo, silencios largos)
    hard, soft = [], []
    if car < VOICE_TH["car"]:
        hard.append("no carrier")
    if rms < VOICE_TH["rms"]:
        hard.append("silent carrier")
    if tone >= 0.3 and cv < 0.4:
        hard.append("steady tone")
    if cv < VOICE_TH["cv"]:
        soft.append("constant energy (data/tone)")
    if syl < VOICE_TH["syl"]:
        soft.append("no syllable rhythm")
    if tilt < VOICE_TH["tilt"]:
        soft.append("data-like spectrum")
    if flat > VOICE_TH["flat"]:
        soft.append("noise")
    if low > VOICE_TH["low"]:
        soft.append("low-pitched bursts (data)")
    why = hard + soft
    f["voice"] = not why
    # voz / quiza (falla un solo rasgo blando: hace falta un poco mas de audio) / no
    f["verdict"] = "voice" if not why else ("maybe" if not hard and len(soft) == 1 else "no")
    f["why"] = ", ".join(why) or "voice"
    return f


# calibrado con senales reales de la antena (voz AM 131.875 vs datos 126.2, balizas, ruido)
VOICE_TH = {"car": 0.7, "rms": 0.02, "cv": 0.6, "syl": 0.35, "tilt": 3.0, "flat": 0.72, "low": 0.0}
HUNT_SNR = 8.0    # dB del canal sobre el suelo de ruido para mirarlo (antes 12: se perdian voces debiles)
HUNT_MEAS = 0.20  # s midiendo cada ventana (antes ~0.7 s + 0.23 s de espera fija)
HUNT_CHECK = 0.75  # s de audio para la primera comprobacion (antes 1.3 s x 2)

DEFAULT_BOOKMARKS = [
    {"name": "FM radio", "freq": 100_000_000, "mode": "WFM", "bw": 180000},
    {"name": "Amateur 2 m", "freq": 145_500_000, "mode": "NFM", "bw": 12500},
    {"name": "APRS Europe", "freq": 144_800_000, "mode": "NFM", "bw": 12500},
    {"name": "Amateur 70 cm", "freq": 433_500_000, "mode": "NFM", "bw": 12500},
    {"name": "Amateur 40 m (LSB)", "freq": 7_100_000, "mode": "LSB", "bw": 2800},
    {"name": "Meteor-M weather satellites", "freq": 137_900_000, "mode": "RAW", "bw": 120000},
    {"name": "ISM 433.92", "freq": 433_920_000, "mode": "AM", "bw": 20000},
    {"name": "LoRa / ISM 868", "freq": 868_100_000, "mode": "RAW", "bw": 125000},
    {"name": "ADS-B 1090", "freq": 1_090_000_000, "mode": "RAW", "bw": 2000000},
    {"name": "Hydrogen line 1420", "freq": 1_420_405_750, "mode": "RAW", "bw": 100000},
    {"name": "WiFi / BT 2.4 GHz", "freq": 2_440_000_000, "mode": "RAW", "bw": 2000000},
]
# names the default memories had up to 2.3.1 (Spanish in every language)
OLD_MEMORY_NAMES = {
    "Radio FM": "FM radio", "Radioaficion 2 m": "Amateur 2 m", "APRS Europa": "APRS Europe",
    "Radioaficion 70 cm": "Amateur 70 cm", "Hidrogeno 1420": "Hydrogen line 1420",
    "Onda corta 40 m (LSB)": "Amateur 40 m (LSB)",
}

DEFAULTS = {
    "freq": 100_000_000.0, "center": 100_000_000.0, "mode": "WFM",
    "bw": {"WFM": 180000, "NFM": 12500, "AM": 10000, "USB": 2800, "LSB": 2800, "RAW": 0},
    "sr": {"hackrf": 2_000_000, "rtlsdr": 2_048_000},
    "gains": {"hackrf": {"LNA": 24, "VGA": 20, "AMP": 0}, "rtlsdr": {"TUNER": 30}},
    "agc": {"hackrf": False, "rtlsdr": False},
    "devset": {"hackrf": {}, "rtlsdr": {}},
    "ppm": 0, "squelch": -150, "fft": 1024, "fps": 40, "dcblock": True,
    "nsq": 6, "voicef": True, "scan_hold": 3.0,  # anti-estatica NFM (0 = apagado, 1 estricto .. 10 permisivo) y filtro de voz
    "bookmarks": DEFAULT_BOOKMARKS,
    "sweep": {"start": 88, "stop": 108, "bin": 100000},
    "ism": {"freqs": "433.92M", "sr": 1_000_000},
    "mm": ["AFSK1200"],
    "autostart": True, "idle_stop": 120,
    "hunt_bands": [b[0] for b in HUNT_BANDS if b[7]], "hunt_hold": 8.0,
}


# ----------------------------------------------------------------------------- utils
def rd(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def scan_usb():
    sdrs, alls = [], []
    for p in sorted(glob.glob("/sys/bus/usb/devices/*")):
        vid, pid = rd(p + "/idVendor"), rd(p + "/idProduct")
        if not vid:
            continue
        prod = rd(p + "/product")
        alls.append({"id": f"{vid}:{pid}", "product": prod, "manufacturer": rd(p + "/manufacturer"),
                     "speed": rd(p + "/speed"), "bus": os.path.basename(p)})
        k = KNOWN_USB.get((vid, pid))
        if k:
            serial = rd(p + "/serial")
            excluded = serial in EXCLUDE or prod in EXCLUDE  # reserved for another program
            sdrs.append({"kind": k[0], "name": prod if excluded else k[1], "id": f"{vid}:{pid}", "serial": serial,
                         "product": prod, "speed": rd(p + "/speed"), "bus": os.path.basename(p),
                         "supported": k[0] in SUPPORTED and not excluded,
                         "note": "excluded (SDR_EXCLUDE)" if excluded else ("" if k[0] in SUPPORTED else "no driver")})
    if DEMO:
        sdrs.append({"kind": "demo", "name": "Demo (synthetic signals)", "id": "0000:0000", "serial": "demo",
                     "product": "demo", "speed": "480", "bus": "demo", "supported": True})
    return sdrs, alls


class _R:
    def __init__(self, a, b, s=0.0):
        self.a, self.b, self.s = a, b, s

    def minimum(self):
        return self.a

    def maximum(self):
        return self.b

    def step(self):
        return self.s


class FakeSDR:
    """Imita la API de SoapySDR con señales sinteticas (SDR_DEMO=1) para probar sin hardware."""
    SIGS = [(100.0e6, "wfm"), (99.7e6, "cw"), (100.35e6, "am"), (100.25e6, "nfm")]
    _fm = {}  # sample rate -> loop of the FM station (music, pilot tone and RDS)

    def __init__(self):
        self.fs, self.fc, self.gain, self.t0, self.n = 1.024e6, 100e6, 20.0, None, 0

    def setSampleRate(self, *a): self.fs = float(a[-1])
    def getSampleRate(self, *a): return self.fs
    def getHardwareKey(self): return "Demo"
    def getHardwareInfo(self): return {"serial": "demo0000"}
    def listAntennas(self, *a): return ["RX"]
    def hasGainMode(self, *a): return False
    def getFrequencyRange(self, *a): return [_R(1e6, 6e9)]
    def listGains(self, *a): return ["GAIN"]
    def getGainRange(self, *a): return _R(0, 40, 1)
    def setGain(self, *a): self.gain = float(a[-1])
    def getGain(self, *a): return self.gain
    def setGainMode(self, *a): pass
    def getSettingInfo(self): return []
    def setFrequency(self, *a): self.fc = float(a[-1])
    def setFrequencyCorrection(self, *a): pass
    def setupStream(self, *a): return 1
    def activateStream(self, *a): self.t0 = time.time()
    def deactivateStream(self, *a): pass
    def closeStream(self, *a): pass

    def station(self):
        """~1.7 s of an FM station at 0 Hz that can be repeated without a jump."""
        if self.fs not in self._fm:
            data = rds.baseband(rds.encode_groups("AETHER", "Demo station with synthetic signals"), self.fs)
            P = len(data)
            t = np.arange(P) / self.fs
            tone = lambda f: np.sin(2 * np.pi * round(f * P / self.fs) * self.fs / P * t)
            beat = 0.55 + 0.45 * tone(2.4)
            music = (tone(262) + tone(330) + tone(392) + 0.5 * tone(1047) * beat + 0.3 * tone(2093)) * beat / 3.8
            mpx = 0.75 * music + 0.09 * tone(19000) + 0.05 * data
            self._fm[self.fs] = (0.05 * np.exp(2j * np.pi * 75000 * np.cumsum(mpx - mpx.mean()) / self.fs)).astype(np.complex64)
        return self._fm[self.fs]

    def readStream(self, st, bufs, n, timeoutUs=0):
        due = self.t0 + (self.n + n) / self.fs
        dt = due - time.time()
        if dt > 0:
            time.sleep(dt)
        key = (round(self.fc), self.fs)
        if getattr(self, "_key", None) != key:  # 1 s periodico precalculado para esta sintonia
            self._key = key
            P = int(self.fs / 4)  # 0.25 s periodico (todas las frecuencias multiplo de 4 Hz)
            t = np.arange(P) / self.fs
            x = ((np.random.randn(P) + 1j * np.random.randn(P)) * 0.002).astype(np.complex64)
            for f, kind in self.SIGS:
                off = round((f - self.fc) / 4) * 4
                if abs(off) > self.fs / 2:
                    continue
                if kind == "wfm":
                    continue  # its loop is longer: added below
                elif kind == "nfm":
                    ph = 2 * np.pi * off * t + (3000 / 800) * np.sin(2 * np.pi * 800 * t)
                    x += 0.01 * np.exp(1j * ph) * (np.sin(2 * np.pi * 4 * t) > -0.5)
                elif kind == "am":
                    x += 0.02 * (1 + 0.6 * np.sin(2 * np.pi * 600 * t)) * np.exp(2j * np.pi * off * t)
                else:
                    x += 0.03 * np.exp(2j * np.pi * off * t)
            self._loop = x.astype(np.complex64)
        P = len(self._loop)
        i = self.n % P
        idx = (i + np.arange(n)) % P if i + n > P else slice(i, i + n)
        x = self._loop[idx].copy()
        for f, kind in self.SIGS:
            if kind == "wfm" and abs(f - self.fc) < self.fs / 2:
                k = self.n + np.arange(n)
                x += self.station()[k % len(self.station())] * np.exp(2j * np.pi * ((f - self.fc) / self.fs * k % 1))
        bufs[0][:n] = x * np.float32(10 ** ((self.gain - 20) / 20))
        self.n += n

        class Ret:
            ret = n
        return Ret()


def owner_logins():
    env = os.environ.get("SDR_ALLOWED")
    if env:
        return {x.strip() for x in env.split(",") if x.strip()}
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10).stdout
        js = json.loads(out)
        uid = str(js["Self"]["UserID"])
        return {js["User"][uid]["LoginName"]}
    except Exception as e:  # noqa
        log.warning("Could not read the tailnet owner: %s", e)
        return set()


def safe_name(name):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", name or "") or name.startswith("."):
        raise web.HTTPBadRequest(text="invalid name")
    return REC / name


def fmt_hz(f):
    return f"{int(round(f))}Hz"


# ----------------------------------------------------------------------------- settings
class Settings:
    def __init__(self):
        self.data = json.loads(json.dumps(DEFAULTS))
        try:
            stored = json.loads(SETTINGS_FILE.read_text())
            for k, v in stored.items():
                if isinstance(v, dict) and isinstance(self.data.get(k), dict):
                    self.data[k].update(v)
                else:
                    self.data[k] = v
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("settings.json unreadable: %s", e)
        # band names from older (Spanish) versions
        old = {"Radioaficionados 2 m": "Amateur 2 m", "Radioaficionados 70 cm": "Amateur 70 cm", "Marina VHF": "Marine VHF",
               "Aviación": "Airband"}
        bands = [old.get(n, n) for n in self.data.get("hunt_bands") or []]
        self.data["hunt_bands"] = [n for n in bands if n in HUNT_NAMES] or DEFAULTS["hunt_bands"]
        for b in self.data["bookmarks"]:
            b["name"] = OLD_MEMORY_NAMES.get(b.get("name"), b.get("name", ""))
        self.dirty = False

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        self.data[k] = v
        self.dirty = True

    def touch(self):
        self.dirty = True

    def save(self):
        if not self.dirty:
            return
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(SETTINGS_FILE)
        self.dirty = False


# ----------------------------------------------------------------------------- DSP
def lowpass(ntaps, cutoff, fs):
    ntaps = int(ntaps) | 1
    n = np.arange(ntaps) - (ntaps - 1) / 2
    h = np.sinc(2 * cutoff / fs * n) * np.blackman(ntaps)
    return (h / h.sum()).astype(np.float32)


class DecimFIR:
    """FIR decimador con estado (scipy.upfirdn en C). len(taps)-1 debe ser multiplo de d."""

    def __init__(self, taps, d, dtype):
        self.h, self.d, self.L = taps, int(d), len(taps)
        assert (self.L - 1) % self.d == 0
        self.n0 = (self.L - 1) // self.d
        self.hist = np.zeros(self.L - 1, dtype=dtype)

    def __call__(self, x):
        xp = np.concatenate((self.hist, x))
        n = len(x) // self.d
        y = _upfirdn(self.h, xp, down=self.d)[self.n0:self.n0 + n]
        self.hist = xp[len(xp) - (self.L - 1):]
        return y.astype(np.complex64 if np.iscomplexobj(y) else np.float32, copy=False)


def taps_for(d, per):
    return d * per + 1


class DSP:
    def __init__(self, fs):
        self.fs = float(fs)
        self.d1 = max(1, int(round(fs / 256000)))
        self.fs1 = self.fs / self.d1
        self.d2 = max(1, int(round(self.fs1 / 48000)))
        self.ar = self.fs1 / self.d2
        q = self.d1 * self.d2
        self.block = max(q, int(fs / 40) // q * q)  # bloques de ~25 ms -> hasta 40 fps
        self.offset = 0.0
        self.phase = 0.0
        self._osc = None
        self._osc_key = None
        self.prev1 = np.complex64(1)
        self.prev2 = np.complex64(1)
        self.agc_g = None
        self.am_dc = None
        self.win = None
        self.mode, self.bw = "WFM", 180000
        self.nm = 0.0
        self.voice_sos = _butter(4, [300, 3000], btype="bandpass", fs=self.ar, output="sos")
        self.voice_zi = _sosfilt_zi(self.voice_sos) * 0
        self.rds = rds.RdsDecoder(self.fs1)
        self.rds_new = False  # the station name or text changed
        self.configure("WFM", 180000)

    def configure(self, mode, bw):
        self.mode, self.bw = mode, float(bw or 10000)
        fs, fs1, d1, d2 = self.fs, self.fs1, self.d1, self.d2
        c1 = min(self.bw / 2, 0.45 * fs1) if mode == "WFM" else 0.42 * fs1
        self.st1 = DecimFIR(lowpass(taps_for(d1, 8), c1, fs), d1, np.complex64) if d1 > 1 else None
        if mode == "WFM":
            self.st2 = DecimFIR(lowpass(taps_for(d2, 12), min(15000, self.ar * 0.45), fs1), d2, np.float32)
        else:
            if mode in ("USB", "LSB"):
                bw = min(self.bw, self.ar * 0.45)
                h = lowpass(taps_for(d2, 16), (bw - 200) / 2, fs1)
                sh = (bw + 200) / 2 * (1 if mode == "USB" else -1)
                n = np.arange(len(h)) - (len(h) - 1) / 2
                h = (h * np.exp(2j * np.pi * sh * n / fs1)).astype(np.complex64)
            else:
                h = lowpass(taps_for(d2, 16), min(self.bw / 2, self.ar * 0.45), fs1)
            self.st2 = DecimFIR(h, d2, np.complex64)
        al = 1 - math.exp(-1 / (self.ar * 50e-6))
        self.deem_b, self.deem_den = np.array([al]), np.array([1.0, -(1 - al)])
        self.deem_zi = np.zeros(1)

    def osc(self, n):
        key = (self.offset, n)
        if self._osc_key != key:
            self._osc = np.exp(-2j * np.pi * self.offset / self.fs * np.arange(n)).astype(np.complex64)
            self._osc_key = key
        return self._osc

    def spectrum(self, x, F):
        if self.win is None or len(self.win) != F:
            self.win = np.blackman(F).astype(np.float32)
            self.wsum_db = 20 * math.log10(float(self.win.sum()))
        segs = max(1, min(4, len(x) // F))
        X = _sfft.fft(x[:segs * F].reshape(segs, F) * self.win, axis=1, overwrite_x=True)  # scipy: ~40% mas rapido en la Pi
        p = (X.real ** 2 + X.imag ** 2).mean(0)
        return 10 * np.log10(np.fft.fftshift(p) + 1e-20) - self.wsum_db

    def _agc(self, a, target=0.3):
        rms = float(np.sqrt(np.mean(a * a))) + 1e-12
        g = min(target / rms, 3e4)
        if self.agc_g is None:
            self.agc_g = g
        self.agc_g += (0.5 if g < self.agc_g else 0.05) * (g - self.agc_g)
        return a * self.agc_g

    def voice(self, a):
        y, self.voice_zi = _sosfilt(self.voice_sos, a, zi=self.voice_zi)
        return (y * 1.4).astype(np.float32)

    def _deemph(self, a):
        y, self.deem_zi = _lfilter(self.deem_b, self.deem_den, a, zi=self.deem_zi)
        return y.astype(np.float32)

    def demod(self, x):
        """x: bloque complejo a fs. Devuelve (audio float32 a self.ar, potencia de canal dBFS)."""
        if self.offset:
            x = x * self.osc(len(x)) * np.complex64(np.exp(-1j * self.phase))
            self.phase = (self.phase + 2 * np.pi * self.offset / self.fs * len(x)) % (2 * np.pi)
        y1 = self.st1(x) if self.st1 is not None else x
        m = self.mode
        if m not in ("NFM", "AM"):
            self.nm = None  # sin detector de portadora (WFM / SSB): se usa la potencia
        if m == "WFM":
            p = float(np.mean(y1.real ** 2 + y1.imag ** 2))
            z = y1 * np.conj(np.concatenate(([self.prev1], y1[:-1])))
            self.prev1 = y1[-1]
            fm = np.angle(z).astype(np.float32) * np.float32(self.fs1 / (2 * np.pi * 75000))
            if self.rds.feed(fm):
                self.rds_new = True
            a = self._deemph(self.st2(fm)) * 0.8
        else:
            y = self.st2(y1)
            p = float(np.mean(y.real ** 2 + y.imag ** 2))
            if m == "NFM":
                z = y * np.conj(np.concatenate(([self.prev2], y[:-1])))
                self.prev2 = y[-1]
                dev = max(2500.0, self.bw * 0.3)
                ph = np.angle(z).astype(np.float32)
                # silenciador de ruido: sin portadora la fase salta mucho entre muestras (~0.7 rad rms),
                # con portadora FM queda en ~0.1-0.2
                self.nm = float(np.sqrt(np.mean(np.diff(ph) ** 2))) if len(ph) > 1 else 1.0
                a = ph * np.float32(self.ar / (2 * np.pi * dev)) * 0.6
            elif m == "AM":
                # detector de portadora en AM: la portadora es una raya fuerte en el espectro del canal
                # (el ruido filtrado reparte la energia). Se traduce a la misma escala que el de NFM.
                Y = np.abs(np.fft.fft(y)) ** 2
                k = int(np.argmax(Y))
                share = float(Y[[k - 1, k, (k + 1) % len(Y)]].sum() / (Y.sum() + 1e-20))
                self.am_share = share
                self.nm = 0.1 if share >= 0.15 else 1.0
                env = np.abs(y).astype(np.float32)
                if self.am_dc is None:
                    self.am_dc = float(env.mean())
                self.am_dc += 0.1 * (float(env.mean()) - self.am_dc)
                a = self._agc(env - self.am_dc)
            else:  # USB / LSB
                a = self._agc(y.real.astype(np.float32))
        return np.clip(a, -1, 1).astype(np.float32), 10 * math.log10(p + 1e-20)


# ----------------------------------------------------------------------------- jobs
class Receiver(threading.Thread):
    kind = "rx"

    def __init__(self, mgr, dev):
        super().__init__(daemon=True, name="rx")
        self.mgr, self.dev = mgr, dev
        self.stop_ev = threading.Event()
        self.lock = threading.Lock()
        self.rec_lock = threading.RLock()  # recordings and multimon: started and stopped from another thread
        self.pending = {}
        self.error = None
        self.overflows = 0
        self.fs = None
        self.ar = None
        self.iq = None      # dict(file, path, until, bytes)
        self.wav = None     # dict(w, path, frames)
        self.mm = None      # dict(proc, pos, prev)
        self.dc = 0j
        self.nsq_until = 0.0
        self.rds_key = None                          # (frequency, mode) the RDS data belongs to
        self.blocks = 0                              # bloques demodulados (para el barrido)
        self.acts = collections.deque(maxlen=200)    # (bloque, hay actividad)
        self.nblk = 0                                # bloques leidos del SDR
        self.hunt_on = False                         # buscador de voces: guarda espectros y audio
        self.hspec = collections.deque(maxlen=48)    # (bloque, centro REAL sintonizado, potencia lineal)
        self.tuned_c = None                          # centro que tiene el SDR de verdad (no el pedido)
        self.retune_blk = 0                          # bloque en el que se aplico el ultimo cambio de centro
        self.settle = 6                              # bloques a descartar tras resintonizar (USB + PLL)
        self._hwin = None
        self.dsp_block = None
        self.abuf = collections.deque(maxlen=160)    # (bloque, audio sin silenciar, portadora)
        self.mute = False                            # no mandar audio (mientras el buscador comprueba)
        self.buf_on = False                          # modo automatico: guarda audio para analizarlo

    # -- llamadas desde el bucle asyncio
    def push(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if isinstance(v, dict) and isinstance(self.pending.get(k), dict):
                    self.pending[k].update(v)
                else:
                    self.pending[k] = v

    def stop(self):
        self.stop_ev.set()

    def status(self):
        iq, wav = self.iq, self.wav  # the receiver thread can finish a recording at any moment
        return {"fs": self.fs, "ar": self.ar, "demod": self.ar is not None,
                "iq": {"path": iq["path"].name, "until": iq["until"], "bytes": iq["bytes"]} if iq else None,
                "wav": {"path": wav["path"].name, "frames": wav["frames"]} if wav else None,
                "mm": bool(self.mm),
                "overflows": self.overflows}

    def start_iq(self, seconds):
        S = self.mgr.st
        path = REC / f"iq_{fmt_hz(S['center'])}_{int(self.fs)}sps_{time.strftime('%Y%m%d-%H%M%S')}.cs8"
        self.stop_iq()  # one at a time (another phone may have started one)
        f = open(path, "wb", buffering=1 << 20)
        self.iq = {"file": f, "path": path, "until": time.time() + float(seconds), "bytes": 0}

    def stop_iq(self):
        with self.rec_lock:
            iq, self.iq = self.iq, None
            if iq:
                iq["file"].close()
        if iq:
            self.mgr.thread_event("toast", f"IQ saved: {iq['path'].name} ({iq['bytes'] / 1e6:.1f} MB)")

    def start_wav(self):
        if not self.ar:
            raise RuntimeError("No audio at this sample rate")
        S = self.mgr.st
        path = REC / f"audio_{fmt_hz(S['freq'])}_{S['mode']}_{time.strftime('%Y%m%d-%H%M%S')}.wav"
        self.stop_wav()
        w = wave.open(str(path), "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(round(self.ar)))
        self.wav = {"w": w, "path": path, "frames": 0}

    def stop_wav(self):
        with self.rec_lock:
            wv, self.wav = self.wav, None
            if wv:
                wv["w"].close()
        if wv:
            self.mgr.thread_event("toast", f"Audio saved: {wv['path'].name}")

    def start_mm(self, decoders):
        self.stop_mm()
        if not self.ar:
            raise RuntimeError("No audio at this sample rate")
        args = ["multimon-ng", "-t", "raw", "-q"]
        for d in decoders:
            if d in MM_DECODERS:
                args += ["-a", d]
        args.append("-")
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, bufsize=0)
        self.mm = {"proc": proc, "pos": 0.0, "prev": 0.0}

        def reader():
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self.mgr.thread_event("decode", {"src": "multimon", "text": line, "ts": time.time()})
            proc.wait()  # leaves no zombie process behind
        threading.Thread(target=reader, daemon=True).start()

    def stop_mm(self):
        with self.rec_lock:
            mm, self.mm = self.mm, None
        if mm:
            mm["proc"].terminate()  # first: if it is stuck, closing its input could block
            try:
                mm["proc"].stdin.close()
            except Exception:
                pass

    def _feed_mm(self, a):
        mm = self.mm
        if not mm:
            return
        ratio = self.ar / 22050.0
        x = np.concatenate(([mm["prev"]], a))
        n = int((len(a) - mm["pos"]) / ratio) + 1
        p = mm["pos"] + np.arange(n) * ratio
        p = p[p <= len(a)]
        if len(p):
            out = np.interp(p, np.arange(len(x)), x)
            mm["pos"] = p[-1] + ratio - len(a)
            try:
                mm["proc"].stdin.write((np.clip(out, -1, 1) * 32767).astype("<i2").tobytes())
            except (BrokenPipeError, OSError):
                if self.mm is mm:
                    self.mm = None
            except ValueError:  # closed from the other thread
                return
        mm["prev"] = float(a[-1])

    # -- hilo
    def run(self):
        try:
            self._run()
        except Exception as e:
            log.exception("receptor")
            self.error = str(e)
        finally:
            for fn in (self.stop_iq, self.stop_wav, self.stop_mm):
                try:
                    fn()
                except Exception:
                    pass
            self.mgr.thread_event("job_ended", {"job": self, "error": self.error})

    def _open(self):
        drv = self.dev["kind"]
        if drv == "demo":
            return FakeSDR()
        import SoapySDR
        # Ojo: el binding de Debian solo acepta argumentos en texto ("k=v,k=v"), no dict
        tries = []
        serial = self.dev.get("serial") or ""
        if re.fullmatch(r"[A-Za-z0-9]+", serial):
            tries.append(f"driver={drv},serial={serial}")
        tries.append(f"driver={drv}")
        last = None
        for attempt in range(3):  # recien enchufado el firmware puede tardar
            for args in tries:
                try:
                    return SoapySDR.Device(args)
                except Exception as e:
                    last = e
            if self.stop_ev.wait(1.0):
                break
        busy = subprocess.run(["sh", "-c", "pgrep -a 'rtl_|hackrf_|SoapySDRUtil|gqrx|readsb|dump1090' | head -3"],
                              capture_output=True, text=True).stdout.strip()
        hint = f" Another program is using it: {busy}" if busy else " Try unplugging it and plugging it back in."
        raise RuntimeError(f"Could not open the {self.dev['name']}.{hint} ({last})")

    def _run(self):
        S, drv = self.mgr.st, self.dev["kind"]
        if drv == "demo":  # demo mode works without SoapySDR installed
            SoapySDR, RX, SOAPY_SDR_CF32 = None, 0, None
        else:
            import SoapySDR
            from SoapySDR import SOAPY_SDR_RX as RX, SOAPY_SDR_CF32
        sdr = self._open()
        stream = None
        try:
            fs = float(S["sr"].get(drv) or SAMPLE_RATES[drv][0])
            sdr.setSampleRate(RX, 0, fs)
            self.fs = fs = sdr.getSampleRate(RX, 0)
            caps = {"driver": drv, "hw": sdr.getHardwareKey(), "info": dict(sdr.getHardwareInfo()),
                    "gains": [], "settings": [], "antennas": list(sdr.listAntennas(RX, 0)),
                    "agc": bool(sdr.hasGainMode(RX, 0)), "rates": SAMPLE_RATES[drv], "fs": fs}
            fr = sdr.getFrequencyRange(RX, 0)
            caps["fmin"] = min(r.minimum() for r in fr)
            caps["fmax"] = max(r.maximum() for r in fr)
            stored = S["gains"].setdefault(drv, {})
            for name in sdr.listGains(RX, 0):
                r = sdr.getGainRange(RX, 0, name)
                v = stored.get(name)
                if v is not None:
                    sdr.setGain(RX, 0, name, float(v))
                caps["gains"].append({"name": name, "min": r.minimum(), "max": r.maximum(),
                                      "step": r.step() or 0.1, "value": sdr.getGain(RX, 0, name)})
            if caps["agc"]:
                sdr.setGainMode(RX, 0, bool(S["agc"].get(drv)))
            devset = S["devset"].setdefault(drv, {})
            for info in sdr.getSettingInfo():
                if info.key in devset:
                    try:
                        sdr.writeSetting(info.key, str(devset[info.key]))
                    except Exception:
                        pass
                try:
                    val = sdr.readSetting(info.key)
                except Exception:
                    val = info.value
                caps["settings"].append({"key": info.key, "name": info.name or info.key,
                                         "desc": info.description, "type": int(info.type),
                                         "value": val, "options": list(info.options)})
            try:
                if S["ppm"]:
                    sdr.setFrequencyCorrection(RX, 0, float(S["ppm"]))
            except Exception:
                pass
            sdr.setFrequency(RX, 0, float(S["center"]))
            self.tuned_c = float(S["center"])
            dsp = None
            if fs <= DEMOD_MAX_SR:
                dsp = DSP(fs)
                self.ar = dsp.ar
                mode = S["mode"]
                if mode != "RAW":
                    dsp.configure(mode, S["bw"].get(mode))
                dsp.offset = float(S["freq"]) - float(S["center"])
            caps["ar"] = self.ar
            self.mgr.thread_event("caps", caps)

            # RTL-SDR: bufferes USB pequenos (21 ms en vez de 85) para que un cambio de frecuencia
            # se note enseguida; mas bufferes para no perder muestras si Python se para un momento
            lat = 131072 / fs
            stream = None
            if drv == "rtlsdr":
                try:
                    stream = sdr.setupStream(RX, SOAPY_SDR_CF32, [0], SoapySDR.KwargsFromString("bufflen=65536,buffers=32"))
                    lat = 32768 / fs
                except Exception as e:
                    log.info("bufferes cortos no disponibles: %s", e)
                    stream = None
            if stream is None:
                stream = sdr.setupStream(RX, SOAPY_SDR_CF32)
            sdr.activateStream(stream)
            N = dsp.block if dsp else max(65536, int(fs / 40) // 4096 * 4096)
            self.settle = int(math.ceil((lat + 0.035) / (N / fs))) + 2
            self.dsp_block = N
            buf = np.empty(N, np.complex64)
            timeouts = 0
            last_spec = last_meter = 0.0
            pdb = -150.0
            while not self.stop_ev.is_set():
                got = 0
                while got < N and not self.stop_ev.is_set():
                    r = sdr.readStream(stream, [buf[got:]], N - got, timeoutUs=1_000_000)
                    if r.ret > 0:
                        got += r.ret
                        timeouts = 0
                    elif r.ret == -4:  # overflow
                        self.overflows += 1
                    elif r.ret == -1:  # timeout
                        timeouts += 1
                        if timeouts > 4:
                            raise RuntimeError("The SDR stopped delivering samples (unplugged?)")
                    else:
                        raise RuntimeError(f"SDR read error ({r.ret})")
                if got < N:
                    break
                self._apply(sdr, dsp, RX)
                S = self.mgr.st
                if self.iq:
                    v = np.clip(buf.view(np.float32) * 127, -127, 127).astype(np.int8)
                    with self.rec_lock:
                        iq = self.iq
                        if iq:
                            iq["file"].write(v.tobytes())
                            iq["bytes"] += v.nbytes
                    if iq and time.time() >= iq["until"]:
                        self.stop_iq()
                        self.mgr.thread_event("refresh", None)  # the button must stop showing "Stop IQ"
                x = buf
                if S["dcblock"]:
                    self.dc += 0.2 * (complex(buf[: min(N, 65536)].mean()) - self.dc)
                    x = buf - np.complex64(self.dc)
                now = time.time()
                self.nblk += 1
                if self.hunt_on:  # buscador: espectro de TODO el bloque, en cada bloque (nada se escapa)
                    self.hspec.append((self.nblk, self.tuned_c, self._hunt_spec(x)))
                if now >= last_spec and self.mgr.clients:
                    per = 1.0 / max(1, S["fps"])
                    last_spec = max(last_spec + per, now - per)  # acumulador: fps exactos aunque no cuadren con el bloque
                    db = dsp.spectrum(x, int(S["fft"])) if dsp else self._spec_raw(x, int(S["fft"]))
                    if self.mgr.clients:
                        q = np.clip((db - DBMIN) * (255.0 / (DBMAX - DBMIN)), 0, 255).astype(np.uint8)
                        self.mgr.thread_frame(struct.pack("<B3xfd", 1, fs, float(S["center"])) + q.tobytes())
                if dsp and dsp.mode != "RAW" and S["mode"] != "RAW":
                    a, pdb = dsp.demod(x)
                    if dsp.rds_new:
                        dsp.rds_new = False
                        self.mgr.thread_event("rds", dsp.rds.info())
                    opened = pdb >= float(S["squelch"])
                    lvl = int(S["nsq"] or 0)
                    nfm = dsp.mode == "NFM"
                    # actividad para el barrido de memorias: portadora (NFM/AM) o potencia (WFM/SSB)
                    if dsp.nm is not None:
                        act = opened and dsp.nm < 0.25 + 0.04 * (lvl or 6)
                    else:
                        act = pdb >= (float(S["squelch"]) if float(S["squelch"]) > -150 else -70.0)
                    self.blocks += 1
                    self.acts.append((self.blocks, act))
                    if self.hunt_on or self.buf_on:
                        car = dsp.nm is not None and dsp.nm < 0.25 + 0.04 * (lvl or 6)
                        self.abuf.append((self.nblk, a.copy(), car, pdb))
                    if opened and nfm and lvl > 0:
                        if dsp.nm < 0.25 + 0.04 * lvl:
                            self.nsq_until = now + 0.3  # cola para no cortar silabas
                        opened = now < self.nsq_until
                    if not opened:
                        a = np.zeros_like(a)
                    elif nfm and S["voicef"]:
                        a = np.clip(dsp.voice(a), -1, 1)
                    pcm = (a * 32767).astype("<i2")
                    if opened and self.mgr.audio_wanted and not self.mute:
                        self.mgr.thread_frame(struct.pack("<B3xf", 2, dsp.ar) + pcm.tobytes(), audio=True)
                    with self.rec_lock:
                        if self.wav:
                            self.wav["w"].writeframesraw(pcm.tobytes())
                            self.wav["frames"] += len(pcm)
                    if self.mm:
                        self._feed_mm(a)
                if now - last_meter >= 0.2:
                    last_meter = now
                    iq, wav = self.iq, self.wav
                    self.mgr.thread_event("meter", {"db": round(pdb, 1), "ovf": self.overflows,
                                                    "nm": round(dsp.nm, 2) if dsp and dsp.nm is not None else None,
                                                    "act": bool(self.acts and self.acts[-1][1]),
                                                    "iq": iq["bytes"] if iq else None,
                                                    "wav": wav["frames"] if wav else None})
        finally:
            try:
                if stream is not None:
                    sdr.deactivateStream(stream)
                    sdr.closeStream(stream)
            except Exception:
                pass
            try:
                close = getattr(sdr, "close", None)  # cierra el USB ya (no esperar al recolector)
                if close:
                    close()
            except Exception:
                pass

    def _spec_raw(self, x, F):
        if not hasattr(self, "_rawdsp"):
            self._rawdsp = DSP.__new__(DSP)
            self._rawdsp.win = None
        return DSP.spectrum(self._rawdsp, x, F)

    def _hunt_spec(self, x):
        """Potencia lineal (fftshift) promediando 8 FFT del bloque: ~1.5 kHz por bin, ~1 ms en la Pi 3."""
        F = 1024 if self.fs <= 2.6e6 else 2048
        if self._hwin is None or len(self._hwin) != F:
            self._hwin = (np.blackman(F) / np.sqrt(np.sum(np.blackman(F) ** 2))).astype(np.float32)
        segs = max(1, min(8, len(x) // F))
        X = _sfft.fft(x[:segs * F].reshape(segs, F) * self._hwin, axis=1, overwrite_x=True)
        return np.fft.fftshift((X.real ** 2 + X.imag ** 2).mean(0)).astype(np.float32)

    def _apply(self, sdr, dsp, RX):
        with self.lock:
            p, self.pending = self.pending, {}
        if not p:
            return
        try:
            if dsp:
                # another station: forget the RDS name (dragging repeats the same frequency many times)
                key = (round((p.get("center") or self.tuned_c) + p.get("offset", dsp.offset)), self.mgr.st["mode"])
                if key != self.rds_key:
                    self.rds_key = key
                    dsp.rds.reset()
                    dsp.rds_new = False
                    self.mgr.thread_event("rds", None)
            if "center" in p:
                sdr.setFrequency(RX, 0, float(p["center"]))
                self.tuned_c = float(p["center"])
                self.retune_blk = self.nblk
            if "offset" in p and dsp:
                dsp.offset = float(p["offset"])
            if ("mode" in p or "bw" in p) and dsp:
                S = self.mgr.st
                if S["mode"] != "RAW":
                    dsp.configure(S["mode"], S["bw"].get(S["mode"]))
            for name, v in p.get("gains", {}).items():
                sdr.setGain(RX, 0, name, float(v))
            if "agc" in p:
                sdr.setGainMode(RX, 0, bool(p["agc"]))
            for k, v in p.get("settings", {}).items():
                sdr.writeSetting(k, str(v))
            if "ppm" in p:
                sdr.setFrequencyCorrection(RX, 0, float(p["ppm"]))
            if "antenna" in p:
                sdr.setAntenna(RX, 0, p["antenna"])
        except Exception as e:
            self.mgr.thread_event("toast", f"Could not apply: {e}")


class ProcJob(threading.Thread):
    """Trabajo basado en un proceso externo que usa el SDR en exclusiva."""
    kind = "proc"

    def __init__(self, mgr, dev, params):
        super().__init__(daemon=True, name=self.kind)
        self.mgr, self.dev, self.params = mgr, dev, params
        self.proc = None
        self.error = None
        self.stopping = False

    def stop(self):
        self.stopping = True
        p = self.proc
        if p and p.poll() is None:
            p.terminate()

    def status(self):
        return {"params": self.params}

    def cmd(self):
        raise NotImplementedError

    def handle_line(self, line):
        pass

    def run(self):
        try:
            args = self.cmd()
            self.mgr.thread_event("log", "$ " + " ".join(args))
            self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=1,
                                         text=True, errors="replace")

            def errs():
                tail = collections.deque(maxlen=6)
                for line in self.proc.stderr:
                    line = line.rstrip()
                    if line:
                        tail.append(line)
                        self.mgr.thread_event("log", line)
                self._tail = list(tail)
            te = threading.Thread(target=errs, daemon=True)
            te.start()
            for line in self.proc.stdout:
                if self.stopping:
                    break
                self.handle_line(line.rstrip("\n"))
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            te.join(timeout=2)
            if not self.stopping and self.proc.returncode not in (0, None, -15):
                tail = " | ".join(getattr(self, "_tail", [])[-2:])
                self.error = f"{args[0]} exited with code {self.proc.returncode}. {tail}"
        except FileNotFoundError as e:
            self.error = f"Missing program: {e.filename}"
        except Exception as e:
            log.exception(self.kind)
            self.error = str(e)
        finally:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
            self.mgr.thread_event("job_ended", {"job": self, "error": self.error})


class SweepJob(ProcJob):
    kind = "sweep"

    def cmd(self):
        p, drv, S = self.params, self.dev["kind"], self.mgr.st
        a, b, w = int(p["start"]), int(p["stop"]), int(p["bin"])
        self.start_hz, self.stop_hz = a * 1e6, b * 1e6
        self.acc = None
        self.binw = None
        self.last_emit = 0
        if drv == "hackrf":
            g = S["gains"].get("hackrf", {})
            args = ["hackrf_sweep", "-f", f"{a}:{b}", "-w", str(max(2445, min(5_000_000, w))),
                    "-l", str(int(g.get("LNA", 24)) // 8 * 8), "-g", str(int(g.get("VGA", 20)) // 2 * 2)]
            if g.get("AMP"):
                args += ["-a", "1"]
            return args
        g = S["gains"].get("rtlsdr", {}).get("TUNER", 30)
        return ["rtl_power", "-d", rtl_sel(self.dev), "-f", f"{a}M:{b}M:{max(1000, min(2_000_000, w))}", "-g", str(g), "-i", "1", "-"]

    def handle_line(self, line):
        parts = line.split(",")
        if len(parts) < 7:
            return
        try:
            lo, w = float(parts[2]), float(parts[4])
            dbs = np.array([float(v) for v in parts[6:] if v.strip() and v.strip() != "nan"], np.float32)
        except ValueError:
            return
        if self.acc is None or self.binw != w:
            self.binw = w
            n = int(math.ceil((self.stop_hz - self.start_hz) / w))
            self.acc = np.full(n, np.nan, np.float32)
            self.first_lo = lo
            self.lines = 0
        if lo <= self.first_lo and self.lines > 1:
            self._emit()
        self.first_lo = min(self.first_lo, lo)
        i = int(round((lo - self.start_hz) / w))
        j0, j1 = max(0, i), min(len(self.acc), i + len(dbs))
        if j1 > j0:
            self.acc[j0:j1] = dbs[j0 - i:j1 - i]
        self.lines += 1

    def _emit(self):
        self.lines = 0
        now = time.time()
        if now - self.last_emit < 0.08:
            return
        self.last_emit = now
        emit_sweep(self.mgr, self.acc, self.start_hz, self.start_hz + len(self.acc) * self.binw, 3)


def emit_sweep(mgr, acc, start_hz, stop_hz, typ):
    """Send a sweep (type 3 = complete, adds a waterfall row; 4 = in progress)."""
    valid = acc[~np.isnan(acc)]
    if not len(valid):
        return
    a = np.where(np.isnan(acc), np.percentile(valid, 10), acc)
    P = 2048
    if len(a) > P:
        k = int(math.ceil(len(a) / P))
        extra = (-len(a)) % k
        stop_hz += (stop_hz - start_hz) * extra / len(a)  # the padding also takes up room on the axis
        a = np.pad(a, (0, extra), constant_values=a.min()).reshape(-1, k).max(1)
    q = np.clip((a - DBMIN) * (255.0 / (DBMAX - DBMIN)), 0, 255).astype(np.uint8)
    span = stop_hz - start_hz
    mgr.thread_frame(struct.pack("<B3xfd", typ, span, start_hz + span / 2) + q.tobytes())


class FastSweep(threading.Thread):
    """Fast sweep for RTL-SDR: hops the tuner with SoapySDR and stitches FFTs.
    ~3 sweeps/s across the FM band (rtl_power: 1/s), draws progressively and removes
    the centre spike of each hop."""
    kind = "sweep"

    def __init__(self, mgr, dev, params):
        super().__init__(daemon=True, name="fastsweep")
        self.mgr, self.dev, self.params = mgr, dev, params
        self.stop_ev = threading.Event()
        self.error = None
        self.rate = 0.0

    def stop(self):
        self.stop_ev.set()

    def status(self):
        return {"params": self.params, "sweeps_per_s": round(self.rate, 1)}

    def run(self):
        try:
            self._run()
        except Exception as e:
            log.exception("barrido")
            self.error = str(e)
        finally:
            self.mgr.thread_event("job_ended", {"job": self, "error": self.error})

    def _run(self):
        S, drv = self.mgr.st, self.dev["kind"]
        if drv == "demo":  # demo mode works without SoapySDR installed
            RX, SOAPY_SDR_CF32 = 0, None
        else:
            from SoapySDR import SOAPY_SDR_RX as RX, SOAPY_SDR_CF32
        p = self.params
        a_hz, b_hz, w = float(p["start"]) * 1e6, float(p["stop"]) * 1e6, float(p["bin"])
        sdr = Receiver._open(self)
        stream = None
        try:
            fs = 2_400_000.0 if drv == "rtlsdr" else 1_024_000.0
            sdr.setSampleRate(RX, 0, fs)
            fs = sdr.getSampleRate(RX, 0)
            for name, v in S["gains"].get(drv, {}).items():
                try:
                    sdr.setGain(RX, 0, name, float(v))
                except Exception:
                    pass
            try:
                if sdr.hasGainMode(RX, 0):
                    sdr.setGainMode(RX, 0, bool(S["agc"].get(drv)))
            except Exception:
                pass
            N = int(2 ** round(math.log2(max(256, min(8192, fs / max(w, 300))))))
            keep = int(N * 0.75) // 2 * 2
            usable = fs * keep / N
            nh = max(1, int(math.ceil((b_hz - a_hz) / usable)))
            centers = [a_hz + usable / 2 + i * usable for i in range(nh)]
            first = (N - keep) // 2
            total = int(round((b_hz - a_hz) / (fs / N)))
            acc = np.full(nh * keep, np.nan, np.float32)
            win = np.blackman(N).astype(np.float32)
            wdb = 20 * math.log10(float(win.sum()))
            stream = sdr.setupStream(RX, SOAPY_SDR_CF32)
            sdr.activateStream(stream)
            flush = np.empty(16384, np.complex64)
            buf = np.empty(4 * N, np.complex64)

            def read(into):
                got, tries = 0, 0
                while got < len(into) and not self.stop_ev.is_set():
                    r = sdr.readStream(stream, [into[got:]], len(into) - got, timeoutUs=500_000)
                    if r.ret > 0:
                        got += r.ret
                    elif r.ret == -1:
                        tries += 1
                        if tries > 4:
                            raise RuntimeError("The SDR stopped delivering samples")
                return got == len(into)

            t_sweep = time.time()
            while not self.stop_ev.is_set():
                last_part = time.time()
                for h, c in enumerate(centers):
                    if self.stop_ev.is_set():
                        break
                    seg = slice(h * keep, (h + 1) * keep)
                    try:
                        sdr.setFrequency(RX, 0, c)
                    except Exception:
                        acc[seg] = np.nan  # e.g. E4000 gap ~1100-1250 MHz
                        continue
                    if not read(flush) or not read(buf):  # discard what was before the jump
                        break
                    x = buf - buf.mean()
                    X = np.fft.fft(x.reshape(4, N) * win, axis=1)
                    db = 10 * np.log10(np.fft.fftshift((X.real ** 2 + X.imag ** 2).mean(0)) + 1e-20) - wdb
                    m = N // 2
                    db[m - 2:m + 3] = (db[m - 4] + db[m + 4]) / 2  # remove the centre spike
                    acc[seg] = db[first:first + keep]
                    if time.time() - last_part > 0.2 and h < nh - 1:
                        last_part = time.time()
                        emit_sweep(self.mgr, acc[:total], a_hz, b_hz, 4)
                else:
                    emit_sweep(self.mgr, acc[:total], a_hz, b_hz, 3)
                    now = time.time()
                    self.rate = 0.7 * self.rate + 0.3 / max(0.01, now - t_sweep) if self.rate else 1 / max(0.01, now - t_sweep)
                    t_sweep = now
        finally:
            try:
                if stream is not None:
                    sdr.deactivateStream(stream)
                    sdr.closeStream(stream)
            except Exception:
                pass
            try:
                close = getattr(sdr, "close", None)
                if close:
                    close()
            except Exception:
                pass


class IsmJob(ProcJob):
    kind = "ism"

    def cmd(self):
        p, drv, S = self.params, self.dev["kind"], self.mgr.st
        args = ["rtl_433", "-F", "json", "-M", "level", "-M", "time:iso", "-M", "protocol"]
        if drv == "hackrf":
            args += ["-d", "driver=hackrf"]
            g = S["gains"].get("hackrf", {})
            args += ["-g", f"LNA={int(g.get('LNA', 24))},VGA={int(g.get('VGA', 20))},AMP={int(g.get('AMP', 0))}"]
        else:
            ser = self.dev.get("serial") or ""
            args += ["-d", f":{ser}" if re.fullmatch(r"[A-Za-z0-9]+", ser) else "0"]  # rtl_433 ':serie' = by exact serial
        freqs = [f.strip() for f in str(p.get("freqs", "433.92M")).split(",") if f.strip()][:6]
        for f in freqs:
            if not re.fullmatch(r"[0-9.]+[kMG]?", f):
                raise RuntimeError(f"Invalid frequency: {f}")
            args += ["-f", f]
        if len(freqs) > 1:
            args += ["-H", str(int(p.get("hop", 30)))]
        args += ["-s", str(int(p.get("sr", 1_000_000)))]
        self.logf = open(REC / f"ism_{time.strftime('%Y%m%d')}.jsonl", "a")
        return args

    def handle_line(self, line):
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except ValueError:
            return
        try:
            self.logf.write(line + "\n")
            self.logf.flush()
        except Exception:
            pass
        self.mgr.thread_event("ism", ev)


# ----------------------------------------------------------------------------- clients
class Client:
    def __init__(self, ws, login):
        self.ws, self.login = ws, login
        self.q = asyncio.Queue(maxsize=96)
        self.audio = False

    def offer(self, kind, data, droppable=False):
        if droppable and self.q.qsize() > 24:
            return
        try:
            self.q.put_nowait((kind, data))
        except asyncio.QueueFull:
            pass

    async def pump(self):
        try:
            while True:
                kind, data = await self.q.get()
                if kind == "b":
                    await self.ws.send_bytes(data)
                else:
                    await self.ws.send_str(data)
        except (ConnectionResetError, RuntimeError, asyncio.CancelledError):
            pass


# ----------------------------------------------------------------------------- manager
class Manager:
    def __init__(self):
        self.st = Settings()
        self.clients = set()
        self.audio_wanted = False
        self.devices, self.usb_all = scan_usb()
        self.job = None
        self.caps = None
        self.rds = None       # station name and text of the FM station being heard
        self.job_lock = asyncio.Lock()
        self.ism = collections.deque(maxlen=300)
        self.decodes = collections.deque(maxlen=300)
        self.logs = collections.deque(maxlen=300)
        self.loop = None
        self.last_client_seen = time.time()
        self.allowed = set() if NOAUTH else owner_logins()
        self.scan = {"on": False, "cur": None, "hit": False}
        self.scan_task = None
        self.scan_skip = False
        self.hunt = {"on": False, "hit": False, "band": None, "info": "", "cands": [], "stats": {}}
        self.hunt_task = None
        self.hunt_skip = False
        self.hunt_cool = {}   # frecuencia -> hasta cuando no volver a mirarla (datos, portadoras)
        self.hunt_hot = collections.Counter()  # frecuencias donde ya se oyo voz
        self.hunt_strikes = collections.Counter()  # veces seguidas que una frecuencia no era voz
        self.hunt_wins = {}
        self.hunt_log = collections.deque(maxlen=40)  # conversaciones encontradas
        self.hunt_cur = None
        self.hunt_stats = {"windows": 0, "wps": 0.0, "cycle": 0.0, "checks": 0, "hits": 0}
        self._thr = ("", 0.0)
        self.auto = {"on": False, "what": None, "detail": ""}
        self.auto_task = None

    # ---- puentes desde hilos
    def thread_event(self, kind, data):
        try:
            self.loop.call_soon_threadsafe(self.on_event, kind, data)
        except RuntimeError:
            pass

    def thread_frame(self, data, audio=False):
        try:
            self.loop.call_soon_threadsafe(self.broadcast_bytes, data, audio)
        except RuntimeError:
            pass

    def broadcast_bytes(self, data, audio=False):
        for c in self.clients:
            if audio and not c.audio:
                continue
            c.offer("b", data, droppable=True)

    def broadcast(self, obj):
        s = json.dumps(obj, default=str)
        for c in self.clients:
            c.offer("j", s)

    def toast(self, text, level="info"):
        self.broadcast({"t": "toast", "text": text, "level": level})

    def on_event(self, kind, data):
        if kind == "rds":
            if data != self.rds:
                self.rds = data
                self.broadcast({"t": "rds", "rds": data})
        elif kind == "refresh":
            self.broadcast(self.state())
        elif kind == "caps":
            self.caps = data
            self.broadcast({"t": "caps", "caps": data})
            self.broadcast(self.state())
        elif kind == "meter":
            self.broadcast({"t": "meter", **data})
        elif kind == "toast":
            self.toast(data)
        elif kind == "log":
            self.logs.append({"ts": time.time(), "text": data})
            self.broadcast({"t": "log", "text": data})
        elif kind == "decode":
            self.decodes.append(data)
            self.broadcast({"t": "decode", "d": data})
            if self.auto["on"] and data.get("src") == "multimon":
                kind_name = next((n for p, n in MM_KIND if data["text"].startswith(p)), "Data")
                self.auto_mm_last = time.time()
                self.set_ident(kind_name, data["text"][:90])
        elif kind == "ism":
            self.ism.append(data)
            self.broadcast({"t": "ism", "d": data})
        elif kind == "job_ended":
            job = data["job"]
            if self.job is job:
                self.job = None
                if job.kind == "rx":
                    self.caps = self.rds = None
            if data["error"]:
                self.toast(data["error"], "error")
                self.logs.append({"ts": time.time(), "text": "ERROR: " + data["error"]})
            self.broadcast(self.state())

    # ---- estado
    def device(self):
        for d in self.devices:
            if d["supported"]:
                return d
        return None

    def state(self):
        S = self.st
        job = None
        if self.job:
            job = {"kind": self.job.kind, "dev": self.job.dev, **self.job.status()}
        return {
            "t": "state", "version": VERSION, "now": time.time(), "devices": self.devices, "job": job, "caps": self.caps,
            "s": {k: S[k] for k in ("freq", "center", "mode", "bw", "sr", "gains", "agc", "devset", "ppm",
                                    "squelch", "fft", "fps", "dcblock", "nsq", "voicef", "bookmarks", "sweep", "ism", "mm",
                                    "autostart", "idle_stop", "scan_hold", "hunt_bands", "hunt_hold")},
            "rds": self.rds, "scan": self.scan, "hunt": self.hunt, "auto": self.auto,
            "hunt_list": [{"name": b[0], "lo": b[1], "hi": b[2], "mode": b[3]} for b in HUNT_BANDS],
            "modes": MODES, "rates": SAMPLE_RATES, "mm_decoders": MM_DECODERS,
            "demod_max": DEMOD_MAX_SR,
        }

    # ---- trabajos
    async def stop_job(self):
        async with self.job_lock:
            await self._stop_job()

    async def _stop_job(self):
        job = self.job
        if not job:
            return
        self.job = None
        job.stop()
        await asyncio.get_running_loop().run_in_executor(None, job.join, 8)
        if job.kind == "rx":
            self.caps = self.rds = None
        await asyncio.sleep(0.3)  # deja que el USB se libere

    async def start_job(self, cls, params=None):
        dev = self.device()
        if not dev:
            raise RuntimeError("No supported SDR is connected")
        async with self.job_lock:  # two phones pressing Start at once must not open the SDR twice
            await self._stop_job()
            job = cls(self, dev) if cls is Receiver else cls(self, dev, params or {})
            self.job = job
            job.start()
        self.broadcast(self.state())
        return job

    def rx(self):
        return self.job if isinstance(self.job, Receiver) and self.job.is_alive() else None

    # ---- sintonia
    def window_ok(self, f, c):
        fs = self.rx().fs if self.rx() and self.rx().fs else float(self.st["sr"].get((self.device() or {}).get("kind", "hackrf"), 2e6))
        mode = self.st["mode"]
        half_bw = 100e3 if mode == "WFM" else float(self.st["bw"].get(mode) or 0) / 2
        return abs(f - c) + half_bw <= fs * 0.45

    def clamp(self, f):
        if self.caps:
            return max(self.caps["fmin"], min(self.caps["fmax"], f))
        return max(100e3, min(7.25e9, f))

    def set_freq(self, f):
        S = self.st
        f = self.clamp(float(f))
        S["freq"] = f
        rx = self.rx()
        if not rx or not self.window_ok(f, S["center"]):
            S["center"] = f
            if rx:
                rx.push(center=f)
        if rx:
            rx.push(offset=f - S["center"])

    def set_center(self, c):
        S = self.st
        c = self.clamp(float(c))
        S["center"] = c
        if not self.window_ok(S["freq"], c):
            S["freq"] = c
        rx = self.rx()
        if rx:
            rx.push(center=c, offset=S["freq"] - c)

    # ---- memorias y barrido de memorias
    def apply_memory(self, b):
        """Sintoniza una memoria (modo, ancho y frecuencia). Devuelve True si movio el centro."""
        S, rx = self.st, self.rx()
        mode = b.get("mode") if b.get("mode") in MODES else "NFM"
        bw = float(b.get("bw") or 0)
        if mode != S["mode"] or (bw and bw != float(S["bw"].get(mode) or 0)):
            S["mode"] = mode
            if bw:
                S["bw"][mode] = bw
            S.touch()
            if rx:
                rx.push(mode=mode)
        c0 = S["center"]
        self.set_freq(b["freq"])
        return S["center"] != c0

    def scan_msg(self):
        S = self.st
        return {"t": "scan", **self.scan, "freq": S["freq"], "center": S["center"], "mode": S["mode"]}

    def scan_start(self):
        if self.scan["on"]:
            return
        self.scan.update(on=True, hit=False)
        self.scan_skip = False
        self.scan_task = asyncio.ensure_future(self.scan_run())

    def scan_stop(self, why=None):
        if not self.scan["on"]:
            return
        self.scan.update(on=False, hit=False)
        if self.scan_task and self.scan_task is not asyncio.current_task():
            self.scan_task.cancel()
        self.scan_task = None
        if why:
            self.toast(why, "warn")
        self.broadcast(self.state())

    async def _wait_blocks(self, rx, target, timeout=1.5):
        t0 = time.time()
        while self.scan["on"] and rx.is_alive() and rx.blocks < target:
            if time.time() - t0 > timeout:
                return False
            await asyncio.sleep(0.02)
        return self.scan["on"] and rx.blocks >= target

    async def scan_run(self):
        S = self.st
        try:
            while self.scan["on"]:
                rx = self.rx()
                if not rx or not rx.ar:
                    await asyncio.sleep(0.5)
                    rx = self.rx()
                    if not rx or not rx.ar:
                        return self.scan_stop("Scan stopped: the receiver is not running")
                mems = [i for i, b in enumerate(S["bookmarks"])
                        if not b.get("skip") and b.get("mode") in MODES and b.get("mode") != "RAW"]
                if not mems:
                    return self.scan_stop("No memories to scan (RAW and excluded ones do not count)")
                cur = self.scan["cur"]
                nxt = next((i for i in mems if cur is None or i > cur), mems[0])
                b = S["bookmarks"][nxt]
                self.scan.update(cur=nxt, hit=False)
                moved = self.apply_memory(b)
                self.broadcast(self.scan_msg())
                b0 = rx.blocks
                settle = 8 if moved else 3  # bloques de ~25 ms para que el SDR y los filtros se asienten
                if not await self._wait_blocks(rx, b0 + settle + 4):
                    continue
                if not any(a for n, a in list(rx.acts) if n > b0 + settle):
                    continue
                # ---- hay actividad: se queda escuchando hasta que lleve scan_hold s en silencio
                self.scan["hit"] = True
                self.broadcast(self.state())
                last = time.time()
                while self.scan["on"] and not self.scan_skip and rx.is_alive():
                    await asyncio.sleep(0.2)
                    if any(a for n, a in list(rx.acts)[-8:]):
                        last = time.time()
                    if time.time() - last > float(S["scan_hold"] or 0):
                        break
                self.scan_skip = False
                self.scan["hit"] = False
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.exception("barrido")
            self.scan.update(on=False, hit=False)
            self.toast(f"Scan stopped: {e}", "error")
            self.broadcast(self.state())

    # ---- audio guardado por el receptor (buscador y modo automatico)
    def recent_audio(self, rx, after=0, secs=1.3):
        items = [it for it in list(rx.abuf) if it[0] > after]
        if not items:
            return None, 0.0, -150.0
        need, sel, tot = int(secs * rx.ar), [], 0
        for it in reversed(items):
            sel.append(it)
            tot += len(it[1])
            if tot >= need:
                break
        sel.reverse()
        return (np.concatenate([it[1] for it in sel]), float(np.mean([it[2] for it in sel])),
                float(np.median([it[3] for it in sel])))

    async def wait_nblk(self, rx, target, alive, timeout=3.0):
        t0 = time.time()
        while alive() and rx.is_alive() and rx.nblk < target:
            if time.time() - t0 > timeout:
                return False
            await asyncio.sleep(0.02)
        return alive() and rx.nblk >= target

    async def classify(self, rx, after=0, secs=1.3):
        a, car, pdb = self.recent_audio(rx, after, secs)
        if a is None or len(a) < rx.ar * 0.6:
            return None
        f = await self.loop.run_in_executor(None, voice_features, a, rx.ar, car)
        f["pdb"] = round(pdb, 1)
        return f

    # ---- buscador de voces v2: un clic y te lleva a gente hablando
    # Ventanas de la anchura del SDR sobre las bandas elegidas. Cada visita: resintoniza, descarta lo
    # justo (bufferes USB + PLL), mide 0.2 s con espectro de bloque completo y busca canales con
    # energia. Los candidatos se comprueban con 0.75 s de audio y si es voz se escucha al momento.
    # Las ventanas donde se ha oido gente se visitan mas a menudo (prioridad = espera x calor).
    def hunt_msg(self):
        S = self.st
        return {"t": "hunt", **self.hunt, "freq": S["freq"], "center": S["center"], "mode": S["mode"]}

    def hunt_start(self):
        if self.hunt["on"]:
            return
        self.scan_stop()
        self.hunt.update(on=True, hit=False, band=None, info="Starting…", cands=[], stats={})
        self.hunt_skip = False
        self.hunt_task = asyncio.ensure_future(self.hunt_run())
        self.broadcast(self.state())

    def hunt_stop(self, why=None):
        if not self.hunt["on"]:
            return
        self.hunt.update(on=False, hit=False, info="", cands=[])
        if self.hunt_task and self.hunt_task is not asyncio.current_task():
            self.hunt_task.cancel()
        self.hunt_task = None
        self._hunt_close_hit()
        rx = self.rx()
        if rx:
            rx.hunt_on = False
            rx.mute = False
        if why:
            self.toast(why, "warn")
        self.broadcast(self.state())

    def _hunt_close_hit(self):
        h = self.hunt_cur
        if h:
            self.hunt_cur = None
            h["dur"] = round(h["t1"] - h["t0"], 1)
            self.broadcast({"t": "hunt_log", "items": list(self.hunt_log)})

    def _hunt_build(self, rx):
        fmin = (self.caps or {}).get("fmin", 0)
        fmax = (self.caps or {}).get("fmax", 7e9)
        on = set(self.st["hunt_bands"] or [])
        u, out = rx.fs * 0.80, []
        for band in HUNT_BANDS:
            lo, hi = band[1], band[2]
            if band[0] not in on or lo < fmin or hi > fmax:
                continue
            if hi - lo < rx.fs * 0.3:  # banda estrecha: toda a un lado del pico DC
                out.append({"band": band, "c": lo - 50e3, "lo": lo, "hi": hi, "dc": False})
                continue
            n = max(1, math.ceil((hi - lo) / u))
            w = (hi - lo) / n
            for k in range(n):
                out.append({"band": band, "c": lo + w * (k + 0.5), "lo": lo + w * k, "hi": lo + w * (k + 1), "dc": True})
        for i, win in enumerate(out):
            old = self.hunt_wins.get((win["band"][0], round(win["c"])))
            win.update(id=i, last=0.0, visits=0, heat=old["heat"] if old else 0.0, heat_t=time.time())
        self.hunt_wins = {(w["band"][0], round(w["c"])): w for w in out}
        return out

    def _hunt_pick(self, wins, now):
        def prio(w):
            w["heat"] *= 0.5 ** ((now - w["heat_t"]) / 900.0)  # el calor se va en ~15 min
            w["heat_t"] = now
            age = (now - w["last"]) if w["last"] else 1e6
            return age * (1.0 + min(6.0, w["heat"]))
        return max(wins, key=prio)

    async def _wait(self, cond, timeout):
        t0 = time.time()
        while self.hunt["on"] and not cond():
            if time.time() - t0 > timeout:
                return False
            await asyncio.sleep(0.015)
        return self.hunt["on"] and cond()

    def _hunt_channels(self, rx, win, c, frames):
        """Potencia por canal (dB sobre el suelo) en cada trama. Devuelve frecuencias, snr medio, snr max, n activas."""
        name, _, _, mode, bw, grid, org = win["band"][:7]
        P = np.stack(frames)  # (tramas, bins) potencia lineal
        n, fs = P.shape[1], rx.fs
        bh = fs / n
        lo = max(win["lo"], c - fs * 0.42)
        hi = min(win["hi"], c + fs * 0.42)
        k0, k1 = math.ceil((lo - org) / grid - 1e-6), math.floor((hi - org) / grid + 1e-6)
        if k1 < k0:
            return None
        fch = org + grid * np.arange(k0, k1 + 1)
        fch = fch[np.abs(fch - c) > bw / 2 + 4e3]  # fuera el pico DC del centro
        if not len(fch):
            return None
        half = max(1.0, bw * 0.4 / bh)
        i0 = np.clip(np.round((fch - c) / bh + n / 2 - half).astype(int), 0, n - 1)
        i1 = np.clip(np.round((fch - c) / bh + n / 2 + half).astype(int) + 1, 1, n)
        cs = np.concatenate((np.zeros((P.shape[0], 1), np.float64), np.cumsum(P, 1, dtype=np.float64)), 1)
        ch = (cs[:, i1] - cs[:, i0]) / np.maximum(1, i1 - i0)
        db = 10 * np.log10(ch + 1e-20)
        floor = float(np.percentile(np.median(db, 0), 35))
        snr = db - floor
        return fch, snr.mean(0), snr.max(0), (snr > HUNT_SNR).sum(0)

    async def _hunt_scan(self, rx, win):
        """Visita una ventana. Devuelve candidatos [(f, snr)] ordenados, mejor primero."""
        band = win["band"]
        self._set_mode(rx, band[3], band[4])
        c = win["c"] + (35e3 if win["dc"] and win["visits"] % 2 else 0)  # visitas alternas tapan el hueco del DC
        win["visits"] += 1
        win["last"] = time.time()
        if abs(c - (rx.tuned_c or 0)) > 1:
            self.set_center(c)
            if not await self._wait(lambda: rx.tuned_c is not None and abs(rx.tuned_c - c) < 1, 1.5):
                return [], None
        b1 = max(rx.nblk, rx.retune_blk + rx.settle)
        need = max(4, int(round(HUNT_MEAS * rx.fs / max(1, rx.dsp_block or rx.fs / 40))))
        if not await self._wait(lambda: rx.nblk >= b1 + need, 1.5):
            return [], None
        frames = [p for nb, cc, p in list(rx.hspec) if nb > b1 and cc is not None and abs(cc - c) < 1]
        if len(frames) < 3:
            return [], None
        r = self._hunt_channels(rx, win, c, frames)
        if r is None:
            return [], c
        fch, smean, smax, nact = r
        now, out = time.time(), []
        for k in range(len(fch)):
            if nact[k] < 2 or smax[k] < HUNT_SNR:
                continue
            # solo el maximo local (una emisora fuerte salpica a los canales de al lado)
            if (k > 0 and smean[k - 1] > smean[k]) or (k + 1 < len(fch) and smean[k + 1] > smean[k]):
                continue
            f = float(fch[k])
            if self.hunt_cool.get(round(f), 0) > now:
                continue
            out.append((f, float(smax[k]), float(smean[k])))
        out.sort(key=lambda x: -(x[1] + 8 * min(3, self.hunt_hot.get(round(x[0]), 0))))
        self.hunt["cands"] = [round(f) for f, _, _ in out[:12]]
        return out[:4], c

    def _still_active(self, rx, c, f, bw):
        """Mira las 3 ultimas tramas del espectro: ¿sigue habiendo senal en f?"""
        fr = [p for nb, cc, p in list(rx.hspec)[-3:] if cc is not None and abs(cc - c) < 1]
        if not fr:
            return True
        M = np.mean(np.stack(fr), 0)
        n = len(M)
        bh = rx.fs / n
        i = int(round((f - c) / bh + n / 2))
        h = max(1, int(bw * 0.4 / bh))
        if i - h < 0 or i + h >= n:
            return True
        floor = float(np.percentile(M, 35))
        return 10 * math.log10(float(M[i - h:i + h + 1].mean()) / (floor + 1e-20) + 1e-20) > HUNT_SNR - 3

    def _strike(self, f, why, grid=0.0):
        k = round(f)
        self.hunt_strikes[k] += 1
        t = min(1800.0, 20.0 * 2 ** self.hunt_strikes[k])  # 40 s, 80 s, 160 s… hasta 30 min
        self.hunt_cool[k] = time.time() + t
        if grid and "no carrier" in why:  # senal ancha (digital/interferencia): tapa tambien los canales vecinos
            for d in (-2, -1, 1, 2):
                kk = round(f + d * grid)
                self.hunt_cool[kk] = max(self.hunt_cool.get(kk, 0), time.time() + t)

    async def _hunt_check(self, rx, band, f):
        """0.75 s de audio. Devuelve 'voice', 'no' o None (no se pudo medir)."""
        self.set_freq(f)
        self.hunt["info"] = f"Checking {f / 1e6:.4f} MHz · {band[0]}"
        self.broadcast(self.hunt_msg())
        b0 = rx.nblk + 1
        per = max(1, rx.dsp_block or rx.fs / 40) / rx.fs
        res = None
        for secs in (HUNT_CHECK, HUNT_CHECK + 0.6):
            if not await self._wait(lambda: rx.nblk >= b0 + 1 + int(math.ceil(secs / per)), secs + 1.5):
                return None
            res = await self.classify(rx, after=b0 + 1, secs=secs)
            if res is None:
                return None
            if res["verdict"] != "maybe":
                break
        self.hunt_stats["checks"] += 1
        log.info("buscador %s %.4f MHz: %s", band[0], f / 1e6, res)
        verdict = res["verdict"]
        if verdict == "maybe":  # 1.35 s y sigue fallando un rasgo: si la portadora es firme, se escucha
            verdict = "voice" if res["car"] >= 0.8 else "no"
        if verdict != "voice":
            self._strike(f, res["why"], band[5])
        return verdict

    async def _hunt_listen(self, rx, win, band, f):
        S = self.st
        k = round(f)
        self.hunt_hot[k] += 1
        self.hunt_strikes[k] = 0
        win["heat"] += 1.0
        self.hunt_stats["hits"] += 1
        rx.mute = False
        now = time.time()
        a, _, pdb = self.recent_audio(rx, 0, 0.5)
        h = {"f": f, "band": band[0], "mode": band[3], "bw": band[4], "t0": now, "t1": now, "dur": 0.0,
             "db": round(pdb, 1)}
        self.hunt_log.appendleft(h)
        self.hunt_cur = h
        self.hunt.update(hit=True, cands=[], info=f"People talking on {f / 1e6:.4f} MHz · {band[0]}")
        self.toast(f"🗣 People talking on {f / 1e6:.4f} MHz ({band[0]})", "ok")
        self.broadcast(self.state())
        self.broadcast(self.hunt_msg())
        self.broadcast({"t": "hunt_log", "items": list(self.hunt_log)})
        last = t_cls = t_gap = time.time()
        bad = 0
        while self.hunt["on"] and not self.hunt_skip and rx.is_alive():
            await asyncio.sleep(0.2)
            items = list(rx.abuf)[-6:]
            if not all(it[2] for it in items):
                t_gap = time.time()  # la portadora ha caido un momento: es gente pasandose el turno
            if time.time() - t_gap > 120:  # 2 min sin soltar nunca: emision continua (ATIS, VOLMET, retransmision)
                self.hunt_cool[k] = time.time() + 900
                self.toast(f"{f / 1e6:.4f} MHz is a continuous transmission (not a conversation): still searching", "warn")
                break
            if any(it[2] for it in items):
                last = time.time()
                h["t1"] = last
                h["db"] = round(max(h["db"], max(it[3] for it in items)), 1)
            if time.time() - last > float(S["hunt_hold"] or 8):  # se acabo la conversacion
                break
            if time.time() - t_cls > 2.5 and time.time() - last < 1.0:
                t_cls = time.time()
                r = await self.classify(rx, secs=2.0)
                if r and r["car"] >= VOICE_TH["car"] and r["verdict"] == "no":
                    bad += 1
                elif r and r["verdict"] == "voice":
                    bad = 0
                if bad >= 2:  # portadora que ya no es voz (datos, tono, canal atascado)
                    self._strike(f, "no longer voice")
                    break
        if self.hunt_skip:
            self.hunt_cool[k] = time.time() + 90  # "Otra": no volver aqui en un rato
        self.hunt_skip = False
        self.hunt["hit"] = False
        self._hunt_close_hit()
        rx.mute = True

    async def hunt_run(self):
        S = self.st
        alive = lambda: self.hunt["on"]
        try:
            if not self.rx():
                await self.start_job(Receiver)
            for _ in range(60):
                rx = self.rx()
                if rx and rx.ar and self.caps:
                    break
                await asyncio.sleep(0.25)
            else:
                return self.hunt_stop("Could not start the receiver to search")
            key, wins, t_rate, n_rate = None, [], time.time(), 0
            while alive():
                rx = self.rx()
                if not rx or not rx.ar:
                    return self.hunt_stop("Search stopped: the receiver was turned off")
                rx.hunt_on, rx.mute = True, True
                k = (tuple(S["hunt_bands"] or []), rx.fs, (self.caps or {}).get("fmax"))
                if k != key:
                    key, wins = k, self._hunt_build(rx)
                    self.hunt_stats["windows"] = len(wins)
                if not wins:
                    return self.hunt_stop("Pick at least one band this SDR covers")
                now = time.time()
                win = self._hunt_pick(wins, now)
                band = win["band"]
                self.hunt.update(band=band[0], info=f"Searching {band[0]} · {win['lo'] / 1e6:.2f}–{win['hi'] / 1e6:.2f} MHz")
                cands, c = await self._hunt_scan(rx, win)
                n_rate += 1
                if time.time() - t_rate >= 2.0:
                    wps = n_rate / (time.time() - t_rate)
                    st = self.hunt_stats
                    st["wps"] = round(wps if not st.get("wps") else 0.6 * st["wps"] + 0.4 * wps, 2)
                    st["cycle"] = round(len(wins) / max(0.05, st["wps"]), 1)
                    t_rate, n_rate = time.time(), 0
                self.hunt["stats"] = dict(self.hunt_stats)
                self.broadcast(self.hunt_msg())
                for f, smax, smean in cands:
                    if not alive() or self.hunt_skip:
                        break
                    if not self._still_active(rx, c, f, band[4]):
                        continue  # ya se callo mientras mirabamos otro: no perder el tiempo
                    verdict = await self._hunt_check(rx, band, f)
                    if verdict == "voice":
                        await self._hunt_listen(rx, win, band, f)
                        break
                    if verdict is None:
                        break
                self.hunt_skip = False
                now = time.time()
                if len(self.hunt_cool) > 500:
                    self.hunt_cool = {f: t for f, t in self.hunt_cool.items() if t > now}
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.exception("buscador")
            self.hunt.update(on=False, hit=False)
            self.toast(f"Search stopped: {e}", "error")
            self.broadcast(self.state())
        finally:
            rx = self.rx()
            if rx and not self.hunt["on"]:
                rx.hunt_on = rx.mute = False

    def _set_mode(self, rx, mode, bw):
        S = self.st
        if S["mode"] != mode or float(S["bw"].get(mode) or 0) != float(bw):
            S["mode"] = mode
            S["bw"][mode] = float(bw)
            S.touch()
            rx.push(mode=mode)

    # ---- modo automatico: identifica lo que suena y lo decodifica solo
    def set_ident(self, what, detail=""):
        if (what, detail) != (self.auto["what"], self.auto["detail"]):
            self.auto.update(what=what, detail=detail)
            self.broadcast({"t": "ident", **self.auto})

    def auto_start(self):
        if self.auto["on"]:
            return
        self.auto.update(on=True, what=None, detail="Analysing…")
        self.auto_mm_last = 0.0
        self.auto_task = asyncio.ensure_future(self.auto_run())
        self.broadcast(self.state())

    def auto_stop(self):
        if not self.auto["on"]:
            return
        self.auto.update(on=False, what=None, detail="")
        if self.auto_task:
            self.auto_task.cancel()
        self.auto_task = None
        rx = self.rx()
        if rx:
            rx.buf_on = False
            if rx.mm and getattr(rx, "mm_auto", False):
                rx.stop_mm()
        self.broadcast(self.state())

    async def auto_run(self):
        S, key = self.st, None
        try:
            while self.auto["on"]:
                await asyncio.sleep(1.0)
                rx = self.rx()
                if not rx or not rx.ar:
                    self.set_ident(None, "Start the receiver")
                    continue
                rx.buf_on = True
                if self.hunt["on"] and not self.hunt["hit"]:
                    continue  # el buscador esta saltando de canal: nada que identificar
                if S["mode"] == "NFM" and not rx.mm:
                    rx.start_mm(AUTO_MM)
                    rx.mm_auto = True
                k = (round(S["freq"] / 1000), S["mode"])
                if k != key:  # nueva frecuencia: empezar de cero
                    key = k
                    self.set_ident(None, "Analysing…")
                    continue
                f = await self.classify(rx, secs=1.3)
                if f is None:
                    continue
                recent_mm = time.time() - getattr(self, "auto_mm_last", 0) < 10
                if f["car"] < 0.5:
                    if not recent_mm:
                        self.set_ident("Nothing", "just noise: nobody is transmitting")
                elif f["voice"]:
                    self.set_ident("Analog voice", f"{S['mode']} · people talking")
                elif f["rms"] < VOICE_TH["rms"]:
                    if not recent_mm:
                        self.set_ident("Carrier", "unmodulated signal (idle or silence)")
                elif recent_mm:
                    pass  # multimon ya dijo lo que es
                elif f["tone"] >= 0.25 and f["cv"] < 0.5:
                    self.set_ident("Continuous tone", "beacon or test signal")
                else:
                    self.set_ident("Data / digital", "not decoded: AetherDeck only decodes amateur packet and APRS")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.exception("automatico")
            self.toast(f"Auto mode stopped: {e}", "error")
            self.auto.update(on=False)
            self.broadcast(self.state())

    # ---- comandos del cliente
    async def command(self, client, m):
        S = self.st
        cmd = m.get("cmd")
        rx = self.rx()
        if self.scan["on"] and cmd in ("freq", "center", "mode", "bm_go", "rx_start", "stop", "sr",
                                       "sweep_start", "ism_start"):
            self.scan_stop()  # el usuario toma el control
        if self.hunt["on"] and cmd in ("freq", "center", "mode", "bm_go", "rx_start", "stop", "sr",
                                       "sweep_start", "ism_start", "scan"):
            self.hunt_stop()
        if cmd == "hello":
            client.offer("j", json.dumps(self.state(), default=str))
            client.offer("j", json.dumps({"t": "history", "ism": list(self.ism)[-100:],
                                          "decodes": list(self.decodes)[-100:],
                                          "logs": list(self.logs)[-100:], "hunt_log": list(self.hunt_log)}, default=str))
            if not self.job and S["autostart"] and self.device():
                await self.start_job(Receiver)
            return
        if cmd == "audio":
            client.audio = bool(m.get("on"))
            self.audio_wanted = any(c.audio for c in self.clients)
            return
        if cmd == "rx_start":
            await self.start_job(Receiver)
        elif cmd == "stop":
            await self.stop_job()
        elif cmd == "freq":
            self.set_freq(m["value"])
        elif cmd == "center":
            self.set_center(m["value"])
        elif cmd == "mode":
            mode = m["value"]
            if mode not in MODES:
                raise RuntimeError("invalid mode")
            S["mode"] = mode
            if "bw" in m and m["bw"]:
                S["bw"][mode] = float(m["bw"])
            if rx:
                rx.push(mode=mode)
            self.set_freq(S["freq"])
        elif cmd == "bw":
            S["bw"][S["mode"]] = max(500.0, float(m["value"]))
            S.touch()
            if rx:
                rx.push(bw=1)
        elif cmd == "gain":
            drv = (self.device() or {}).get("kind", "hackrf")
            S["gains"].setdefault(drv, {})[m["name"]] = float(m["value"])
            S.touch()
            if rx:
                rx.push(gains={m["name"]: float(m["value"])})
        elif cmd == "agc":
            drv = (self.device() or {}).get("kind", "hackrf")
            S["agc"][drv] = bool(m["value"])
            S.touch()
            if rx:
                rx.push(agc=bool(m["value"]))
        elif cmd == "devset":
            drv = (self.device() or {}).get("kind", "hackrf")
            S["devset"].setdefault(drv, {})[m["key"]] = str(m["value"])
            S.touch()
            if rx:
                rx.push(settings={m["key"]: str(m["value"])})
        elif cmd == "ppm":
            S["ppm"] = float(m["value"])
            if rx:
                rx.push(ppm=float(m["value"]))
        elif cmd == "antenna":
            if rx:
                rx.push(antenna=str(m["value"]))
        elif cmd == "sr":
            drv = (self.device() or {}).get("kind", "hackrf")
            S["sr"][drv] = int(m["value"])
            S.touch()
            if rx:
                await self.start_job(Receiver)
        elif cmd in ("squelch", "fft", "fps", "dcblock", "autostart", "idle_stop", "nsq", "voicef"):
            v = m["value"]
            if cmd == "fft":
                v = int(v) if int(v) in (256, 512, 1024, 2048, 4096) else 1024
            elif cmd == "fps":
                v = max(1, min(40, int(v)))
            elif cmd in ("dcblock", "autostart", "voicef"):
                v = bool(v)
            elif cmd == "nsq":
                v = max(0, min(10, int(v)))
            else:
                v = float(v)
            S[cmd] = v
        elif cmd == "bookmarks":
            S["bookmarks"] = [{"name": str(b.get("name", ""))[:60], "freq": float(b["freq"]),
                               "mode": b.get("mode", "NFM") if b.get("mode") in MODES else "NFM",
                               "bw": float(b.get("bw") or 0),
                               "skip": bool(b.get("skip"))} for b in m["value"]][:200]
            if self.scan["cur"] is not None and self.scan["cur"] >= len(S["bookmarks"]):
                self.scan["cur"] = None
        elif cmd == "bm_go":
            i = int(m["i"])
            if not 0 <= i < len(S["bookmarks"]):
                raise RuntimeError("no such memory")
            if not rx:
                S["mode"], S["freq"] = S["bookmarks"][i]["mode"], float(S["bookmarks"][i]["freq"])
                S["center"] = S["freq"]
                bw = float(S["bookmarks"][i].get("bw") or 0)
                if bw:
                    S["bw"][S["mode"]] = bw
                await self.start_job(Receiver)
            else:
                self.apply_memory(S["bookmarks"][i])
            self.scan["cur"] = i
        elif cmd == "scan":
            if m.get("on"):
                if not rx:
                    await self.start_job(Receiver)
                    await asyncio.sleep(1.5)
                self.scan_start()
            else:
                self.scan_stop()
        elif cmd == "scan_skip":
            self.scan_skip = True
        elif cmd == "hunt":
            if m.get("on"):
                self.hunt_start()
            else:
                self.hunt_stop()
        elif cmd == "hunt_skip":
            self.hunt_skip = True
        elif cmd == "hunt_bands":
            names = [n for n in m.get("value", []) if n in HUNT_NAMES]
            S["hunt_bands"] = names
        elif cmd == "hunt_hold":
            S["hunt_hold"] = max(2.0, min(30.0, float(m["value"])))
        elif cmd == "hunt_go":  # volver a una conversacion encontrada
            h = next((x for x in self.hunt_log if abs(x["f"] - float(m["f"])) < 1), None)
            if not h:
                raise RuntimeError("That conversation is no longer in the list")
            self.hunt_stop()
            if not rx:
                await self.start_job(Receiver)
                rx = self.rx()
            S["mode"] = h["mode"]
            S["bw"][h["mode"]] = float(h["bw"])
            S.touch()
            if rx:
                rx.push(mode=h["mode"])
            self.set_freq(h["f"])
        elif cmd == "hunt_clear":
            self.hunt_log.clear()
            self.hunt_hot.clear()
            self.hunt_cool.clear()
            self.hunt_strikes.clear()
            self.broadcast({"t": "hunt_log", "items": []})
        elif cmd == "auto":
            if m.get("on"):
                if not rx:
                    await self.start_job(Receiver)
                self.auto_start()
            else:
                self.auto_stop()
        elif cmd == "scan_hold":
            S["scan_hold"] = max(0.0, min(30.0, float(m["value"])))
        elif cmd == "rec_iq":
            if not rx:
                raise RuntimeError("Start the receiver first")
            if m.get("on"):
                rx.start_iq(max(1, min(3600, float(m.get("seconds", 10)))))
                self.toast(f"Recording IQ {m.get('seconds', 10)} s")
            else:
                rx.stop_iq()
        elif cmd == "rec_audio":
            if not rx:
                raise RuntimeError("Start the receiver first")
            if m.get("on"):
                rx.start_wav()
            else:
                rx.stop_wav()
        elif cmd == "mm":
            if not rx:
                raise RuntimeError("Start the receiver first")
            if m.get("on"):
                decs = [d for d in m.get("decoders", []) if d in MM_DECODERS] or ["AFSK1200"]
                S["mm"] = decs
                rx.start_mm(decs)
                self.toast("Decoding: " + ", ".join(decs))
            else:
                rx.stop_mm()
        elif cmd == "sweep_start":
            a, b, w = float(m["start"]), float(m["stop"]), int(m["bin"])
            dev = self.device()
            hack = bool(dev and dev["kind"] == "hackrf")
            lim = (1, 6000) if hack else (24, 2200)
            a, b = max(lim[0], a), min(lim[1], b)
            if b <= a:
                raise RuntimeError(f"Invalid range ({lim[0]}-{lim[1]} MHz for this SDR)")
            if hack:  # hackrf_sweep works in whole MHz
                a, b = math.floor(a), max(math.floor(a) + 1, math.ceil(b))
            S["sweep"] = {"start": round(a, 3), "stop": round(b, 3), "bin": w}
            await self.start_job(SweepJob if hack else FastSweep, S["sweep"])
        elif cmd == "ism_start":
            S["ism"] = {"freqs": str(m.get("freqs", "433.92M")), "sr": int(m.get("sr", 1_000_000)),
                        "hop": int(m.get("hop", 30))}
            await self.start_job(IsmJob, S["ism"])
        elif cmd == "clear":
            what = m.get("what")
            if what == "ism":
                self.ism.clear()
            elif what == "decodes":
                self.decodes.clear()
            elif what == "logs":
                self.logs.clear()
        else:
            raise RuntimeError(f"unknown command: {cmd}")
        self.broadcast(self.state())

    # ---- tareas de fondo
    async def usb_watch(self):
        while True:
            await asyncio.sleep(1.5)
            try:
                sdrs, alls = await self.loop.run_in_executor(None, scan_usb)
            except Exception:
                continue
            self.usb_all = alls
            old = {(d["id"], d["serial"], d["bus"]) for d in self.devices}
            new = {(d["id"], d["serial"], d["bus"]) for d in sdrs}
            if old == new:
                continue
            added = [d for d in sdrs if (d["id"], d["serial"], d["bus"]) not in old]
            removed = [d for d in self.devices if (d["id"], d["serial"], d["bus"]) not in new]
            self.devices = sdrs
            for d in added:
                self.toast(f"Connected: {d['name']}" + ("" if d["supported"] else " (no driver)"), "ok")
                self.logs.append({"ts": time.time(), "text": f"USB + {d['name']} {d['id']} {d['serial']}"})
            for d in removed:
                self.toast(f"Disconnected: {d['name']}", "warn")
                self.logs.append({"ts": time.time(), "text": f"USB - {d['name']} {d['id']}"})
            if self.job and any(d["bus"] == self.job.dev["bus"] for d in removed):
                await self.stop_job()
            if added and not self.job and self.clients and self.st["autostart"] and self.device():
                await asyncio.sleep(2.0)  # firmware arrancando
                try:
                    await self.start_job(Receiver)
                except Exception as e:
                    self.toast(str(e), "error")
            self.broadcast(self.state())

    async def housekeeping(self):
        while True:
            await asyncio.sleep(2)
            try:
                self.st.save()
            except Exception as e:
                log.warning("guardar ajustes: %s", e)
            if self.clients:
                self.last_client_seen = time.time()
            rx = self.rx()
            idle = float(self.st["idle_stop"] or 0)
            if (rx and idle > 0 and not self.clients and time.time() - self.last_client_seen > idle
                    and not rx.iq and not rx.wav and not rx.mm):
                log.info("No clients: stopping the receiver to save CPU")
                await self.stop_job()
            if self.clients:
                self.broadcast({"t": "sys", **sysinfo()})


def sysinfo():
    temp = rd("/sys/class/thermal/thermal_zone0/temp", "0")
    mem = {}
    for line in rd("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        mem[k] = int(v.split()[0]) if v.split() else 0
    du = shutil.disk_usage(str(REC))
    thr, t = MGR._thr
    if time.time() - t > 30:  # vcgencmd es un proceso nuevo: no lanzarlo cada 2 s
        try:
            thr = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2).stdout.strip()
        except Exception:
            thr = ""
        MGR._thr = (thr, time.time())
    return {"temp": int(temp) / 1000, "load": os.getloadavg(), "mem_total": mem.get("MemTotal", 0),
            "mem_avail": mem.get("MemAvailable", 0), "disk_free": du.free, "disk_total": du.total,
            "throttled": thr.split("=")[-1] if thr else "", "uptime": float(rd("/proc/uptime", "0 0").split()[0]),
            "svc_uptime": time.time() - STARTED}


# ----------------------------------------------------------------------------- HTTP
MGR = Manager()

TOOLS = {
    "hackrf_info": ["hackrf_info"],
    "soapy_find": ["SoapySDRUtil", "--find"],
    "soapy_probe": ["SoapySDRUtil", "--probe"],
    "lsusb": ["sh", "-c", "lsusb; echo; lsusb -t"],
    "kernel_usb": ["sh", "-c", "journalctl -k -n 40 --no-pager | grep -iE 'usb|hackrf|rtl' || true"],
    "hackrf_reset": ["hackrf_spiflash", "-R"],
    "versions": ["sh", "-c", "hackrf_info 2>/dev/null | head -2; rtl_433 -V 2>&1 | head -1; "
                             "SoapySDRUtil --info 2>&1 | head -12; multimon-ng -h 2>&1 | head -1"],
}


def host_ok(host):
    """Without a login check, only accept addresses of this machine: a malicious web page can point its
    own domain at 127.0.0.1 (DNS rebinding) and would otherwise reach the panel and its terminal."""
    try:
        name = urlparse("//" + host).hostname
    except ValueError:
        return False
    return name in ("127.0.0.1", "localhost", "::1") or name in HOSTS


@web.middleware
async def guard(request, handler):
    if NOAUTH and LOOPBACK and not host_ok(request.host):
        return web.Response(status=403, text="Unknown host name (see SDR_HOSTS in the README)")
    if not NOAUTH:
        login = request.headers.get("Tailscale-User-Login", "")
        if not MGR.allowed and time.time() - getattr(MGR, "_owner_try", 0) > 60:
            MGR._owner_try = time.time()  # Tailscale may have logged in after we started
            MGR.allowed = await asyncio.get_running_loop().run_in_executor(None, owner_logins)
        if not MGR.allowed:  # never let everybody in because the owner could not be read
            return web.Response(status=403, text="Could not read the owner of the tailnet. Is Tailscale running? "
                                                 "You can also set SDR_ALLOWED (see the README).")
        if login not in MGR.allowed:
            return web.Response(status=403, text="Only the tailnet owner.")
    # other web sites must not send orders to the panel from your browser (with or without login)
    if request.method not in ("GET", "HEAD") or request.headers.get("Upgrade", "").lower() == "websocket":
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc.lower() != request.host.lower():
            return web.Response(status=403, text="Origin not allowed")
    resp = await handler(request)
    if isinstance(resp, web.StreamResponse) and not isinstance(resp, web.WebSocketResponse):
        resp.headers.setdefault("Cache-Control", "no-cache")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    return resp


async def index(request):
    return web.FileResponse(STATIC / "index.html")


async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20, compress=False)
    await ws.prepare(request)
    client = Client(ws, request.headers.get("Tailscale-User-Login", "local"))
    MGR.clients.add(client)
    pump = asyncio.create_task(client.pump())
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
                await MGR.command(client, m)
            except Exception as e:
                log.info("comando %s: %s", msg.data[:120], e)
                client.offer("j", json.dumps({"t": "toast", "text": str(e), "level": "error"}))
    finally:
        MGR.clients.discard(client)
        MGR.audio_wanted = any(c.audio for c in MGR.clients)
        pump.cancel()
    return ws


async def term_handler(request):
    if not TERMINAL:
        raise web.HTTPForbidden(text="Terminal disabled (SDR_TERMINAL=0 or panel without login on the network)")
    import fcntl
    import termios
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=1 << 20)
    await ws.prepare(request)
    master, slave = os.openpty()
    env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", LANG="C.UTF-8")
    env.pop("SDR_DEV_NOAUTH", None)
    home = os.path.expanduser("~")
    proc = subprocess.Popen(["setsid", "-c", "bash", "-l"], stdin=slave, stdout=slave, stderr=slave,
                            cwd=home, env=env, close_fds=True)
    os.close(slave)
    fl = fcntl.fcntl(master, fcntl.F_GETFL)
    fcntl.fcntl(master, fcntl.F_SETFL, fl | os.O_NONBLOCK)
    loop = asyncio.get_running_loop()
    q = asyncio.Queue()

    def readable():
        try:
            data = os.read(master, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        q.put_nowait(data)
        if not data:
            loop.remove_reader(master)

    loop.add_reader(master, readable)

    async def out():
        while True:
            data = await q.get()
            if not data:
                await ws.close()
                return
            await ws.send_bytes(data)
    t = asyncio.create_task(out())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    m = json.loads(msg.data)
                except ValueError:
                    continue
                if m.get("t") == "i":
                    os.write(master, m["d"].encode())
                elif m.get("t") == "r":
                    fcntl.ioctl(master, termios.TIOCSWINSZ,
                                struct.pack("HHHH", max(2, int(m["r"])), max(2, int(m["c"])), 0, 0))
            elif msg.type == WSMsgType.BINARY:
                os.write(master, msg.data)
    finally:
        t.cancel()
        try:
            loop.remove_reader(master)
        except Exception:
            pass
        try:
            os.killpg(proc.pid, signal.SIGHUP)
        except Exception:
            pass
        os.close(master)
        try:
            await loop.run_in_executor(None, proc.wait, 3)
        except Exception:
            proc.kill()
    return ws


async def api_files(request):
    out = []
    for p in REC.iterdir():
        try:
            if p.is_file() and not p.name.startswith("."):
                s = p.stat()
                out.append({"name": p.name, "size": s.st_size, "mtime": s.st_mtime})
        except FileNotFoundError:  # deleted meanwhile
            pass
    return web.json_response(sorted(out, key=lambda f: f["mtime"], reverse=True))


async def api_file_get(request):
    p = safe_name(request.match_info["name"])
    if not p.is_file():
        raise web.HTTPNotFound()
    inline = request.query.get("inline") == "1"
    return web.FileResponse(p, headers={"Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{p.name}"'})


async def api_file_delete(request):
    p = safe_name(request.match_info["name"])
    rx = MGR.rx()
    if rx and any(r and r["path"] == p for r in (rx.iq, rx.wav)):
        raise web.HTTPConflict(text="Recording in progress")
    p.unlink(missing_ok=True)
    return web.json_response({"ok": True})


async def api_file_analyze(request):
    p = safe_name(request.match_info["name"])
    m = re.search(r"_(\d+)sps_", p.name)
    if not p.is_file() or p.suffix != ".cs8" or not m:
        raise web.HTTPBadRequest(text="Only .cs8 IQ recordings from this panel")
    proc = await asyncio.create_subprocess_exec(
        "rtl_433", "-r", f"cs8:{p}", "-s", m.group(1), "-F", "json", "-M", "level",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 120)
    except asyncio.TimeoutError:
        proc.kill()
        out = b"(timed out)"
    return web.json_response({"output": out.decode("utf-8", "replace")[-20000:]})


async def api_tool(request):
    name = request.match_info["name"]
    args = TOOLS.get(name)
    if not args:
        raise web.HTTPNotFound()
    if name in ("hackrf_info", "rtl_test", "rtl_eeprom", "hackrf_reset", "soapy_probe") and MGR.job:
        return web.json_response({"output": "The SDR is busy. Stop the receiver/current job first "
                                            "(Stop button) and run the tool again."})
    try:
        proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 25)
        text = out.decode("utf-8", "replace")
    except asyncio.TimeoutError:
        proc.kill()
        text = "(timed out)"
    except FileNotFoundError as e:
        text = f"Missing program: {e.filename or args[0]}"
    return web.json_response({"output": text[-30000:]})


async def api_sys(request):
    return web.json_response({**sysinfo(), "usb": MGR.usb_all, "devices": MGR.devices,
                              "logs": list(MGR.logs)[-150:], "login": request.headers.get("Tailscale-User-Login", "")})


def make_icon(path, size):
    import zlib
    y, x = np.mgrid[0:size, 0:size].astype(np.float32) / size
    img = np.zeros((size, size, 3), np.float32)
    img[...] = np.array([10, 14, 20], np.float32)
    g = (1 - y) * 0.6
    img += np.stack([g * 0, g * 30, g * 40], -1)
    t = x * 1.0
    curve = 0.62 - 0.30 * np.exp(-((t - 0.5) ** 2) / 0.004) - 0.08 * np.exp(-((t - 0.25) ** 2) / 0.002) \
        - 0.12 * np.exp(-((t - 0.76) ** 2) / 0.003) + 0.015 * np.sin(t * 90)
    d = np.abs(y - curve)
    line = np.clip(1 - d * size / 7, 0, 1)[..., None]
    fill = ((y > curve) & (y < 0.82))[..., None] * np.clip((y - curve) * 3, 0, 1)[..., None]
    img = img * (1 - line) + line * np.array([0, 240, 200], np.float32)
    img += (1 - fill) * 0 + fill * np.array([0, 60, 70], np.float32) * (1 - line)
    img[(y > 0.84) & (y < 0.86) & (x > 0.12) & (x < 0.88)] = [0, 240, 200]
    px = np.clip(img, 0, 255).astype(np.uint8)
    raw = b"".join(b"\x00" + px[i].tobytes() for i in range(size))

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) + \
        chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")
    path.write_bytes(png)


TASKS = web.AppKey("tasks", list) if hasattr(web, "AppKey") else "tasks"


async def on_startup(app):
    MGR.loop = asyncio.get_running_loop()
    MGR.job_lock = asyncio.Lock()
    app[TASKS] = [asyncio.create_task(MGR.usb_watch()), asyncio.create_task(MGR.housekeeping())]
    log.info("AetherDeck %s on http://%s:%d  (owners: %s)", VERSION, HOST, PORT,
             ", ".join(MGR.allowed) or ("NO AUTH" if NOAUTH else "unknown: nobody gets in yet"))
    if NOAUTH and not LOOPBACK:
        log.warning("SDR_DEV_NOAUTH=1 on %s: anyone on your network can use the panel (terminal disabled)", HOST)


async def on_cleanup(app):
    for t in app[TASKS]:
        t.cancel()
    await MGR.stop_job()
    MGR.st.save()


def make_app():
    REC.mkdir(parents=True, exist_ok=True)
    for name, size in (("icon-512.png", 512), ("icon-180.png", 180)):
        if not (STATIC / name).exists():
            make_icon(STATIC / name, size)
    app = web.Application(middlewares=[guard], client_max_size=4 << 20)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/term", term_handler)
    app.router.add_get("/api/files", api_files)
    app.router.add_get("/api/files/{name}", api_file_get)
    app.router.add_delete("/api/files/{name}", api_file_delete)
    app.router.add_post("/api/files/{name}/analyze", api_file_analyze)
    app.router.add_post("/api/tool/{name}", api_tool)
    app.router.add_get("/api/sys", api_sys)
    app.router.add_static("/static/", STATIC, show_index=False)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    web.run_app(make_app(), host=HOST, port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
