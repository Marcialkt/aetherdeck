"""RDS (Radio Data System): the station name and text that FM broadcasters send with the audio.

RdsDecoder takes the demodulated FM signal (before the audio filter), extracts the 57 kHz
subcarrier (1187.5 bit/s, biphase, differential) and returns the station name (PS), the radio
text (RT) and the programme type (PTY). Numpy only and cheap enough for a Raspberry Pi 3.

encode_groups() and baseband() do the opposite: demo mode and the tests use them.
Reference: EN 50067 / IEC 62106.
"""
import math

import numpy as np
from scipy.signal import upfirdn as _upfirdn

BITRATE = 1187.5
CARRIER = 57000.0
POLY = 0x5B9
OFFSETS = {"A": 0x0FC, "B": 0x198, "C": 0x168, "C'": 0x350, "D": 0x1B4}
POSITION = {0x0FC: 0, 0x198: 1, 0x168: 2, 0x350: 2, 0x1B4: 3}  # offset word -> block number in the group

PTY = ["", "News", "Current affairs", "Information", "Sport", "Education", "Drama", "Culture", "Science", "Varied",
       "Pop music", "Rock music", "Easy listening", "Light classical", "Serious classical", "Other music", "Weather",
       "Finance", "Children's programmes", "Social affairs", "Religion", "Phone-in", "Travel", "Leisure", "Jazz music",
       "Country music", "National music", "Oldies music", "Folk music", "Documentary", "Alarm test", "Alarm"]

# upper half of the EBU Latin character set (0x80-0xFF); the lower half is ASCII
_HIGH = ("áàéèíìóòúùÑÇŞßİĲ" "âäêëîïôöûüñçşğıĳ" "ªα©‰Ğěňőπ€£$←↑→↓" "º¹²³±İńűµ¿÷°¼½¾§"
         "ÁÀÉÈÍÌÓÒÚÙŘČŠŽÐĿ" "ÂÄÊËÎÏÔÖÛÜřčšžđŀ" "ÃÅÆŒŷÝÕØÞŊŔĆŚŹŦð" "ãåæœŵýõøþŋŕćśźŧ ")


def char(b):
    if b >= 0x80:
        return _HIGH[b - 0x80]
    return chr(b) if 32 <= b < 127 else " "


def _remainder(word):
    """Remainder of a 26-bit word divided by the generator polynomial."""
    for i in range(25, 9, -1):
        if word >> i & 1:
            word ^= POLY << (i - 10)
    return word


_LOW = [_remainder(i) for i in range(1 << 13)]
_TOP = [_remainder(i << 13) for i in range(1 << 13)]


def syndrome(word):
    """Without errors it is the offset word of the block (A, B, C, C' or D)."""
    return _LOW[word & 0x1FFF] ^ _TOP[word >> 13]


def _wrap(x, period):
    """x moved to the range -period/2 .. period/2"""
    return (x + period / 2) % period - period / 2


class RdsDecoder:
    def __init__(self, fs):
        self.fs = float(fs)
        self.d = max(1, int(round(fs / 16000)))
        self.fs2 = self.fs / self.d
        self.enabled = self.fs > 2 * (CARRIER + 3000)  # the subcarrier must fit in the signal
        n = np.arange(self.d * 12 + 1) - self.d * 6
        h = np.sinc(2 * 2400 / self.fs * n) * np.blackman(len(n))
        self.taps = (h / h.sum()).astype(np.float32)
        self.spb = self.fs2 / BITRATE  # samples per bit (not an integer)
        m = int(round(self.spb))
        self.shape = np.sin(2 * np.pi * (np.arange(m) + 0.5) / m).astype(np.float32)[::-1]  # one biphase bit
        self.reset()

    def reset(self):
        self.ps, self.rt, self.pty, self.pi = "", "", 0, None
        self.groups = 0
        self._hist = np.zeros(len(self.taps) - 1, np.float32)
        self._skip = 0           # samples to skip so the decimation stays aligned between blocks
        self._osc = 0.0          # phase of the 57 kHz oscillator
        self._carrier = None     # carrier phase of the previous block
        self._mhist = np.zeros(len(self.shape) - 1, np.float32)
        self._clock = 0j         # smoothed bit clock
        self._n = 0              # samples of the matched filter so far
        self._last = 0.0
        self._next = None        # time of the next bit
        self._prev = 0
        self._reg = 0
        self._bits = 0
        self._sync = False
        self._seen = {}          # block positions seen while looking for sync
        self._pos = self._count = self._bad = 0
        self._group = [None] * 4
        self._ps_try, self._ps_ok = [None] * 4, [None] * 4
        self._pi_try = self._pty_try = None
        self._rt_flag, self._rt_try, self._rt_ok = None, {}, {}

    def info(self):
        return {"ps": self.ps, "rt": self.rt, "pty": PTY[self.pty], "pi": f"{self.pi:04X}" if self.pi is not None else ""}

    def feed(self, fm):
        """fm: block of demodulated FM. Returns True if there is something new to show."""
        if not self.enabled or not len(fm):
            return False
        before = (self.ps, self.rt, self.pty, self.pi)
        for bit in self._demod(fm):
            d = bit ^ self._prev  # differential coding: it does not matter if the phase is inverted
            self._prev = bit
            self._bit(d)
        return before != (self.ps, self.rt, self.pty, self.pi)

    # ---- signal -> bits
    def _demod(self, fm):
        w = 2 * math.pi * CARRIER / self.fs
        L = len(self.taps)
        x = np.concatenate((self._hist, fm.astype(np.float32, copy=False)))
        # filter first with the taps moved to 57 kHz, then bring the (decimated) result to zero
        if not hasattr(self, "_bptaps"):
            k = np.arange(L) - (L - 1) / 2
            self._bptaps = (self.taps * np.exp(1j * w * k)).astype(np.complex64)
        y = _upfirdn(self._bptaps, x[self._skip:], down=self.d)
        first = -(-(L - 1) // self.d)
        n_ok = (len(x) - self._skip - 1 - first * self.d) // self.d + 1
        y = y[first:first + max(0, n_ok)]
        used = len(y) * self.d
        tail = self._skip + used
        self._hist = x[tail:] if len(x) - tail >= L - 1 else x[-(L - 1):]
        self._skip = tail - (len(x) - len(self._hist))
        if len(y) < 4:
            return []
        y = y * np.exp(-1j * (self._osc + w * self.d * np.arange(len(y))))
        self._osc = (self._osc + w * used) % (2 * math.pi)
        # carrier phase: squaring removes the data; follow it from the previous block
        th = float(np.angle(np.sum(y * y))) / 2
        if self._carrier is None:
            self._carrier = th
        step = _wrap(th - self._carrier, math.pi)
        ph = self._carrier + step * (np.arange(len(y)) + 1) / len(y)
        self._carrier = (self._carrier + step) % (2 * math.pi)
        r = (y * np.exp(-1j * ph)).real.astype(np.float32)
        # matched filter
        z = np.concatenate((self._mhist, r))
        self._mhist = z[len(z) - (len(self.shape) - 1):]
        m = np.convolve(z, self.shape, "valid")
        # bit clock: the squared output has a line at the bit rate
        t = self._n + np.arange(len(m))
        e = m * m
        line = np.sum((e - e.mean()) * np.exp(-2j * np.pi * (t % (self.spb * 1000)) / self.spb))
        self._clock = 0.92 * self._clock + 0.08 * line / (float(e.sum()) + 1e-20)
        best = (-np.angle(self._clock) / (2 * math.pi) * self.spb) % self.spb
        if self._next is None:
            self._next = self._n + _wrap(best - self._n, self.spb) % self.spb
        self._next += _wrap(best - self._next, self.spb) * 0.5
        # sample in the middle of each bit (linear interpolation; m0 = last sample of the previous block)
        end = self._n + len(m) - 1
        if self._next > end:
            times = np.empty(0)
        else:
            times = self._next + self.spb * np.arange(int((end - self._next) // self.spb) + 1)
            self._next = float(times[-1]) + self.spb
        v = np.interp(times - self._n + 1, np.arange(len(m) + 1), np.concatenate(([self._last], m)))
        self._last = float(m[-1])
        self._n += len(m)
        return (v > 0).astype(int).tolist()

    # ---- bits -> blocks -> groups
    def _bit(self, b):
        self._reg = (self._reg << 1 | b) & 0x3FFFFFF
        self._bits += 1
        if not self._sync:
            pos = POSITION.get(syndrome(self._reg))
            if pos is None or self._bits < 26:
                return
            # two good blocks at the right distance: in sync
            for at, p in self._seen.items():
                gap = self._bits - at
                if gap % 26 == 0 and (p + gap // 26) % 4 == pos:
                    self._sync, self._count, self._bad = True, 0, 0
                    self._pos = (pos + 1) % 4
                    self._group = [None] * 4
                    self._seen = {}
                    return
            self._seen = {a: p for a, p in self._seen.items() if self._bits - a < 26 * 8}
            self._seen[self._bits] = pos
            return
        self._count += 1
        if self._count < 26:
            return
        self._count = 0
        good = POSITION.get(syndrome(self._reg)) == self._pos
        self._group[self._pos] = self._reg >> 10 if good else None
        self._bad = max(0, self._bad - 1) if good else self._bad + 2
        if self._bad > 24:  # more bad blocks than good ones: search again
            self._sync = False
            return
        self._pos = (self._pos + 1) % 4
        if self._pos == 0:
            self._read(self._group)
            self._group = [None] * 4

    # ---- groups -> texts
    def _read(self, g):
        a, b, c, d = g
        if a is not None:
            if a == self._pi_try:
                self.pi = a
            self._pi_try = a
        if b is None:
            return
        self.groups += 1
        kind, version_b, pty = b >> 12, b >> 11 & 1, b >> 5 & 31
        if pty == self._pty_try:
            self.pty = pty
        self._pty_try = pty
        if kind == 0 and d is not None:
            seg = b & 3
            if self._ps_try[seg] == d:  # the same letters twice: it is not a reception error
                self._ps_ok[seg] = d
            self._ps_try[seg] = d
            if None not in self._ps_ok:
                self.ps = "".join(char(v >> 8) + char(v & 255) for v in self._ps_ok).strip()
        elif kind == 2:
            flag, seg = b >> 4 & 1, b & 15
            if flag != self._rt_flag:  # the flag changes when a new text starts
                self._rt_flag, self._rt_try, self._rt_ok = flag, {}, {}
            size = 2 if version_b else 4
            part = (d,) if version_b else (c, d)
            if None in part:
                return
            if self._rt_try.get(seg) == part:
                self._rt_ok[seg] = part
            self._rt_try[seg] = part
            raw = []
            for i in range(16):
                if i not in self._rt_ok:
                    return
                for v in self._rt_ok[i]:
                    raw += [v >> 8, v & 255]
                if 13 in raw or len(raw) >= size * 16:  # carriage return = end of the text
                    break
            if 13 in raw:
                raw = raw[:raw.index(13)]
            self.rt = " ".join("".join(char(v) for v in raw).split())


# ----------------------------------------------------------------------------- encoder (demo and tests)
def _block(data, offset):
    return data << 10 | (_remainder(data << 10) ^ OFFSETS[offset])


def _byte(c):
    return _HIGH.index(c) + 0x80 if c in _HIGH[:-1] else ord(c)


def encode_groups(ps, rt, pi=0xE0DE, pty=10, repeat_ps=2):
    """Bits (0/1) of a sequence with the station name and the text, ready to be repeated in a loop."""
    p = [_byte(c) for c in ps[:8].ljust(8)]
    r = [_byte(c) for c in rt[:63]] + [13]
    r += [32] * (-len(r) % 4)
    groups = [(0 << 12 | pty << 5 | k, 0xE0E0, p[2 * k] << 8 | p[2 * k + 1]) for _ in range(repeat_ps) for k in range(4)]
    groups += [(2 << 12 | pty << 5 | k, r[4 * k] << 8 | r[4 * k + 1], r[4 * k + 2] << 8 | r[4 * k + 3])
               for k in range(len(r) // 4)]

    def bits(gs):
        out = []
        for b, c, d in gs:
            for w in (_block(pi, "A"), _block(b, "B"), _block(c, "C"), _block(d, "D")):
                out += [w >> i & 1 for i in range(25, -1, -1)]
        return out
    out = bits(groups)
    spare = 0
    while sum(out) % 2:  # an even number of ones lets the differential coding close the loop
        spare += 1
        groups[0] = (groups[0][0], 0xE0E0 ^ spare, groups[0][2])
        out = bits(groups)
    return out


def baseband(bits, fs):
    """RDS signal at 57 kHz (peak 1) for a sequence of bits; it can be repeated without a jump."""
    n = int(round(len(bits) / BITRATE * fs))
    sym = np.cumsum(bits) % 2 * 2.0 - 1
    x = np.zeros(n)
    at = np.arange(len(bits)) * fs / BITRATE
    np.add.at(x, np.round(at).astype(int) % n, sym)
    np.add.at(x, np.round(at + fs / BITRATE / 2).astype(int) % n, -sym)
    f = np.fft.rfftfreq(n, 1 / fs)
    X = np.fft.rfft(x) * np.where(f <= 2 * BITRATE, np.cos(np.pi * f / (4 * BITRATE)), 0)  # shape of the standard
    x = np.fft.irfft(X, n)
    cycles = round(CARRIER * n / fs)
    return (x / np.abs(x).max() * np.cos(2 * np.pi * cycles * np.arange(n) / n)).astype(np.float32)
