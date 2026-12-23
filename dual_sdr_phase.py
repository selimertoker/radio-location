#!/usr/bin/env python3
"""
dual_sdr_phase.py - phase differences of CC1101 beacons seen by two RTL-SDRs,
corrected with a sync transmitter placed midway between the antennas.

Transmitters (see cc1101_beacon.ino / cc1101_beacon_avr.ino)
    sync     OOK keyed by the CC1101's PN9 test generator (~10 kBaud). Its
             spectrum is a carrier line plus PN9 sidebands; the pattern repeats
             every 513 bits (~51 ms).
    targets  unmodulated carriers (CW) at fixed offsets from the sync.
             Default plan (869.7-870.0 MHz band):
                 sync 869.850 MHz, targets 869.730 / 869.780 / 869.920 / 869.970 MHz
                 = offsets -120, -70, +70, +120 kHz (see --offsets).
             Because the plan is symmetric, the intermodulation product
             2*sync - target of each target lands on the mirrored target's
             slot. It is harmless while the receiver is not overloaded (keep
             the gain moderate); such lines are flagged as possible ghosts.

Finding the sync
    A sync candidate must be a strong line whose envelope is keyed AND repeats
    with the expected PN9 period (513 bits at --sync-baud). Ghosts, spurs and
    CW transmitters fail that test, so the script waits until the real sync
    appears. If the sync disappears for ~1 s while running, it searches again.

Finding the targets
    Only in a window of +/- --offset-tol around each planned offset from the
    sync; the strongest narrow line in the window is the target. Sync
    sidebands, transmitter spurs and other signals outside the windows are
    ignored. A line more than --spur-db below the strongest target is taken
    as a spur (e.g. of another target) and ignored, so a switched-off target
    is reported as "not seen". Lines that look like intermodulation between
    stronger signals (2*f1 - f2) are flagged.

Phase correction, per block of 65536 samples (32 ms)
    dphi_k = angle(zT) - angle(zS) + 2*pi*(f_k - f_sync)*D/fs
    zX = a_A,X * conj(a_B,X)  (complex amplitudes at the block centre)
    D  = sample offset of B relative to A. It is measured from the slope of
         the cross-spectrum phase across the sync's sidebands, then smoothed,
         with the drift predicted from the dongles' frequency offset.
    dphi_k = phi_A - phi_B, from geometry only. A positive value means the
    transmitter is closer to antenna A.
    Each sample of error in D costs 0.18 deg per kHz of sync-target spacing
    (13 deg at 70 kHz), so D has to be accurate to a fraction of a sample.

Requirements
    pip install numpy pyrtlsdr      (pyrtlsdr only for live use)

Examples
    python dual_sdr_phase.py --simulate
    python dual_sdr_phase.py --files 0.iq 1.iq          # rtl_sdr recordings
    python dual_sdr_phase.py --gain 29.7 --offsets -100 75 125
"""

from __future__ import annotations

import argparse
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np

# --------------------------------------------------------------------------
# Defaults
# --------------------------------------------------------------------------
CENTER_FREQ = 869.60e6     # Hz (beacons at 869.73-869.97 -> +130..+370 kHz)
SAMPLE_RATE = 2.048e6      # Hz
BLOCK_SIZE = 2 ** 16       # samples per analysis block (32 ms)
CHUNK_SIZE = 2 ** 14       # samples per USB transfer / file read
GAIN_DB = 29.7             # fixed, identical on both dongles (never 0 = auto)
SYNC_BAUD = 9992.6         # PN9 bit rate printed by the sync transmitter
PN_PERIOD_BITS = 513       # measured repeat length of the CC1101 PN9 test mode
OFFSETS_KHZ = [-120, -70, 70, 120]   # planned target offsets from the sync
SPUR_DB = 35.0             # ignore targets this far below the strongest target
OFFSET_TOL = 15e3          # Hz; crystal errors of the transmitters
SYNC_BW = 50e3             # Hz; sync band (+/-) for the timing (narrower bands gave biased timing)
DC_GUARD = 5e3             # Hz around 0 ignored (RTL-SDR DC spike)
MAX_LO_OFFSET = 60e3       # Hz; larger sync mismatch between dongles = error
SETTLE_SECONDS = 0.3       # discarded after start-up
REALIGN_SAMPLES = 64       # re-align streams when |D| reaches this
DELAY_GAIN = 0.02          # final smoothing of the per-block delay measurements
DELAY_OUTLIER = 5.0        # samples; larger jumps are ignored (unless repeated)
SYNC_LOST_BLOCKS = 30      # ~1 s without a valid sync -> search again
MAX_BACKLOG_CHUNKS = 24    # drop data if processing falls this far behind
CLIP_LEVEL = 0.99          # |I| or |Q| above this counts as clipped


# --------------------------------------------------------------------------
# Sample sources: live dongles, rtl_sdr files, simulation
# --------------------------------------------------------------------------
def feed_tap(stream, data, first):
    """Give data to the stream's tap (used by recorder.py), if there is one.
    first: index of data's first sample since the stream started."""
    tap = stream.tap                # read once: another thread may clear it
    if tap is not None:
        tap(data, first)


class RtlSdrStream:
    """One RTL-SDR streaming in a background thread."""

    tap = None                      # function called with every chunk (recorder.py)

    def __init__(self, name, fc, fs, gain, ppm=0, device_index=0, serial=None):
        from rtlsdr import RtlSdr

        if serial is not None:
            device_index = RtlSdr.get_device_index_by_serial(serial)
        self.name, self.fs = name, fs
        self.sdr = RtlSdr(device_index=device_index)
        self.sdr.sample_rate = fs
        self.sdr.center_freq = fc
        if ppm:                     # setting 0 raises on some versions
            self.sdr.freq_correction = ppm
        self.sdr.gain = gain        # numeric -> manual gain
        self.queue = queue.Queue()
        self.error = None
        self.count = 0
        self.t0 = float("inf")      # estimated host time of sample 0
        self._thread = None
        print(f"[{name}] device {device_index}: fc={self.sdr.center_freq / 1e6:.4f} MHz "
              f"fs={self.sdr.sample_rate / 1e6:.4f} MS/s gain={self.sdr.gain} dB")

    def _callback(self, samples, _ctx):
        now = time.monotonic()
        self.count += len(samples)
        self.t0 = min(self.t0, now - self.count / self.fs)
        chunk = np.asarray(samples, dtype=np.complex64).copy()
        self.queue.put(chunk)
        feed_tap(self, chunk, self.count - len(chunk))

    def _run(self):
        try:
            self.sdr.read_samples_async(self._callback, CHUNK_SIZE)
        except Exception as exc:
            self.error = exc

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def get_chunk(self):
        while True:
            if self.error:
                raise RuntimeError(f"{self.name} stream failed: {self.error}")
            try:
                return self.queue.get(timeout=0.5)
            except queue.Empty:
                continue

    def backlog(self):
        return self.queue.qsize()

    def first_sample_time(self):
        return self.t0

    def stop(self):
        try:
            self.sdr.cancel_read_async()
        except Exception:
            pass
        if self._thread:
            self._thread.join(timeout=2)
        self.sdr.close()


class FileStream:
    """Replays an rtl_sdr recording (interleaved unsigned 8-bit I/Q).
    realtime: deliver samples at the sample rate; loop: start again at EOF."""

    tap = None

    def __init__(self, path, fs=SAMPLE_RATE, realtime=False, loop=False):
        self.path = path
        self.f = open(path, "rb")
        self.fs, self.realtime, self.loop = fs, realtime, loop
        self.count = 0
        self.t_start = None

    def start(self):
        pass

    def stop(self):
        self.f.close()

    def backlog(self):
        return 0

    def first_sample_time(self):
        return 0.0                  # unknown: assume both started together

    def get_chunk(self):
        if self.realtime:
            if self.t_start is None:
                self.t_start = time.monotonic()
            ahead = self.count / self.fs - (time.monotonic() - self.t_start)
            if ahead > 0:
                time.sleep(ahead)
        raw = np.frombuffer(self.f.read(2 * CHUNK_SIZE), np.uint8)
        if len(raw) < 2 * CHUNK_SIZE and self.loop:
            self.f.seek(0)
            raw = np.frombuffer(self.f.read(2 * CHUNK_SIZE), np.uint8)
        if len(raw) < 2:
            raise EOFError(self.path)
        self.count += len(raw) // 2
        feed_tap(self, raw, self.count - len(raw) // 2)
        raw = raw[: len(raw) // 2 * 2].astype(np.float32)
        return ((raw[0::2] - 127.4) + 1j * (raw[1::2] - 127.4)).astype(np.complex64) / 128


class SampleBuffer:
    def __init__(self):
        self.chunks = deque()
        self.size = 0

    def push(self, c):
        self.chunks.append(c)
        self.size += len(c)

    def pop(self, n, keep=True):
        out = np.empty(n, np.complex64) if keep else None
        filled = 0
        while filled < n:
            c = self.chunks[0]
            take = min(n - filled, len(c))
            if keep:
                out[filled:filled + take] = c[:take]
            if take == len(c):
                self.chunks.popleft()
            else:
                self.chunks[0] = c[take:]
            filled += take
        self.size -= n
        return out


class Aligner:
    """Delivers equal-length, time-aligned blocks from two streams."""

    def __init__(self, a, b, fs):
        self.streams = (a, b)
        self.bufs = (SampleBuffer(), SampleBuffer())
        self.consumed = [0, 0]
        self.fs = fs
        self.dropped = 0
        self.realigns = 0
        self.sync_repeat = None     # seconds, set by acquire()

    def start(self):
        for s in self.streams:      # back-to-back to keep the offset small
            s.start()

    def stop(self):
        for s in self.streams:
            s.stop()

    def _take(self, i, n, keep):
        while self.bufs[i].size < n:
            self.bufs[i].push(self.streams[i].get_chunk())
        self.consumed[i] += n
        return self.bufs[i].pop(n, keep)

    def read(self, n):
        backlog = min(s.backlog() for s in self.streams)
        if backlog > MAX_BACKLOG_CHUNKS:           # same amount from both
            k = (backlog - 2) * CHUNK_SIZE
            self._take(0, k, False)
            self._take(1, k, False)
            self.dropped += k
        return self._take(0, n, True), self._take(1, n, True)

    def shift(self, d):
        """Remove an offset of d samples (B's sample n is A's sample n + d)."""
        if d > 0:
            self._take(0, d, False)
        elif d < 0:
            self._take(1, -d, False)

    def predicted_offset(self):
        ta, tb = (s.first_sample_time() for s in self.streams)
        return (tb - ta) * self.fs + (self.consumed[1] - self.consumed[0])


# --------------------------------------------------------------------------
# Simulation
# --------------------------------------------------------------------------
def pn9_bits(period=PN_PERIOD_BITS):
    reg, bits = 0x1FF, []
    for _ in range(511):
        bits.append(reg & 1)
        fb = (reg ^ (reg >> 5)) & 1
        reg = (reg >> 1) | (fb << 8)
    return np.array((bits + [1, 0])[:period], float)


class SimWorld:
    """Transmitters: (RF freq incl. crystal error, amplitude, true dphi deg, kind).
    kind: 'sync', 'cw', or 'spur' (a weak copy of the previous CW line,
    like the CC1101 spurs seen in the real recordings)."""

    def __init__(self, baud, rng, sync_on=True):
        self.baud = baud
        self.bits = pn9_bits()
        tx = [
            (869.8500e6 + 2.1e3, 0.30, 0.0, "sync"),     # midway
            (869.9200e6 - 4.3e3, 0.01, 177.0, "cw"),     # +70 kHz, far away (-30 dB)
            # spur of that target 2 x 19.43 kHz up: falls in the (empty) +120 window
            (869.9200e6 - 4.3e3 + 38.9e3, 0.0001, 177.0, "spur"),
            (869.7300e6 + 6.0e3, 0.08, -60.0, "cw"),     # -120 kHz, closer
            (869.7800e6 - 2.0e3, 0.04, 95.0, "cw"),      # -70 kHz
        ]
        self.tx = [t for t in tx if sync_on or t[3] != "sync"]
        self.tx_phase = rng.uniform(0, 2 * np.pi, len(self.tx))

    def ook_envelope(self, t, ramp_s=10e-6):
        u = t * self.baud
        k = np.floor(u).astype(np.int64)
        frac_s = (u - k) / self.baud
        n = len(self.bits)
        cur, prev = self.bits[k % n], self.bits[(k - 1) % n]
        return prev + (cur - prev) * np.clip(frac_s / ramp_s, 0, 1)

    def baseband(self, t, lo_hz, dongle):
        x = np.zeros(len(t), complex)
        for (f, a, geo, kind), ph0 in zip(self.tx, self.tx_phase):
            g = np.deg2rad(geo) / 2 * (1 if dongle == 0 else -1)
            env = self.ook_envelope(t) if kind == "sync" else 1.0
            x += a * env * np.exp(1j * (2 * np.pi * (f - lo_hz) * t + ph0 + g))
        return x


class SimStream:
    """One simulated dongle: own crystal error (LO and sample clock), LO phase
    noise, start time and noise."""

    tap = None

    def __init__(self, world, dongle, fc, fs, t_start, ppm, rng,
                 noise=0.003, phase_noise=2e-3, timestamp_error=3e-3):
        self.world, self.dongle = world, dongle
        self.fc, self.fs = fc, fs
        self.t_start, self.eps = t_start, ppm * 1e-6
        self.rng = rng
        self.noise, self.phase_noise = noise, phase_noise
        self.ts_err = rng.uniform(-timestamp_error, timestamp_error)
        self.count = 0
        self.theta = rng.uniform(0, 2 * np.pi)

    def start(self):
        pass

    def stop(self):
        pass

    def backlog(self):
        return 0

    def first_sample_time(self):
        return self.t_start + self.ts_err

    def get_chunk(self):
        n = self.count + np.arange(CHUNK_SIZE)
        t = self.t_start + n / (self.fs * (1 + self.eps))
        theta = self.theta + np.cumsum(self.rng.normal(0, self.phase_noise, CHUNK_SIZE))
        self.theta = theta[-1]
        x = self.world.baseband(t, self.fc * (1 + self.eps), self.dongle) * np.exp(-1j * theta)
        x += self.noise * (self.rng.standard_normal(CHUNK_SIZE) +
                           1j * self.rng.standard_normal(CHUNK_SIZE)) / np.sqrt(2)
        self.count += CHUNK_SIZE
        x = x.astype(np.complex64)
        feed_tap(self, x, self.count - CHUNK_SIZE)
        return x


# --------------------------------------------------------------------------
# Signal processing helpers
# --------------------------------------------------------------------------
def parabolic(a, b, c):
    den = a - 2 * b + c
    return 0.5 * (a - c) / den if den else 0.0


def clip_fraction(x):
    return float(np.mean((np.abs(x.real) >= CLIP_LEVEL) | (np.abs(x.imag) >= CLIP_LEVEL)))


def local_floor(p_db, chunk):
    """Median level of every chunk of bins, repeated to full length: the
    'neighbourhood' noise floor of each bin (one vectorised median)."""
    m = len(p_db) // chunk
    med = np.median(p_db[: m * chunk].reshape(m, chunk), axis=1)
    fl = np.repeat(med, chunk)
    if len(fl) < len(p_db):
        fl = np.concatenate([fl, np.full(len(p_db) - len(fl), med[-1])])
    return fl


def narrow_lines(p_db, freqs, min_db, local_bins, mask=None, floor_local=None,
                 floor=None):
    """Indices of lines that stand out min_db above both the global floor and
    their own neighbourhood (rejects the continuous PN9 sideband spectrum)."""
    if floor_local is None:
        floor_local = local_floor(p_db, 2 * local_bins)
    if floor is None:
        floor = np.median(p_db)
    mid = p_db[1:-1]
    cand = np.nonzero((mid > p_db[:-2]) & (mid >= p_db[2:]) & (mid > floor + min_db))[0] + 1
    if mask is not None:
        cand = cand[mask[cand]]
    return cand[p_db[cand] >= floor_local[cand] + min_db]


def strong_lines(x, fs, n_max=10, min_db=20.0, min_sep=1.5e3):
    """Strongest narrow lines in a long capture: [(freq, level dB above floor)]."""
    n = len(x)
    p = 20 * np.log10(np.abs(np.fft.fft(x * np.hanning(n))) + 1e-12)
    f = np.fft.fftfreq(n, 1 / fs)
    p[np.abs(f) < DC_GUARD] = -np.inf
    floor = np.median(p[np.isfinite(p)])
    out = []
    for i in np.argsort(p)[::-1]:
        if p[i] < floor + min_db or len(out) >= n_max:
            break
        if all(abs(f[i] - q) > min_sep for q, _ in out):
            out.append((f[i], p[i] - floor))
    return out


def envelope(x, fs, f0, half_bw):
    X = np.fft.fft(x)
    f = np.fft.fftfreq(len(x), 1 / fs)
    return np.abs(np.fft.ifft(np.where(np.abs(f - f0) <= half_bw, X, 0)))


def modulation_index(env):
    e = env[len(env) // 20: -len(env) // 20]
    return float(e.std() / (e.mean() + 1e-12))


class SyncNotFound(Exception):
    pass


@dataclass
class SyncInfo:
    freq_a: float            # baseband frequency on A, Hz
    freq_b: float
    period: float            # measured PN9 repeat period, samples
    repeat: float = 0.0      # shortest repeat of the pattern, samples
    delay: float = 0.0       # residual offset after acquisition, samples


def acquire(aligner, fs, fc, baud, sync_hint=None, verbose=True):
    """Find and validate the sync, then align the two streams to the sample."""
    period_nom = PN_PERIOD_BITS / baud * fs
    n_acq = 1 << int(np.ceil(np.log2(3 * period_nom)))      # >= 3 periods
    pred = aligner.predicted_offset()
    xa, xb = aligner.read(n_acq)

    clip = max(clip_fraction(xa), clip_fraction(xb))
    if clip > 1e-3:
        print(f"WARNING: {100 * clip:.1f}% of samples clipped - lower the gain.")

    def divisions(ac, period):
        """How many times the pattern repeats within the expected period (1 if
        the sync sends the full PN9 pattern)."""
        n = len(ac)
        at = lambda lag: ac[int(lag) - 3: int(lag) + 4].max() / (1 - lag / n)
        for m in range(8, 1, -1):
            if all(at(period * i / m) > 0.85 * at(period) for i in range(1, m)):
                return m
        return 1

    def validate(x, name, hint):
        """Return (freq, period, envelope) of the sync on one dongle."""
        lines = strong_lines(x, fs)
        if hint is not None:
            lines.sort(key=lambda q: abs(q[0] - hint))
        report = []
        for f, lev in lines:
            if hint is not None and abs(f - hint) > MAX_LO_OFFSET:
                continue
            # Envelope band: up to 12 kHz, but not reaching another strong line.
            others = [abs(g - f) for g, _ in lines if abs(g - f) > 1.5e3]
            hw = float(np.clip(0.8 * min(others, default=15e3), 1.5e3, 12e3))
            env = envelope(x, fs, f, hw)
            mi = modulation_index(envelope(x, fs, f, 1.5e3))
            e = env - env.mean()
            E = np.fft.rfft(e, 2 * len(e))
            ac = np.fft.irfft(E * np.conj(E))[: len(e)]
            lo, hi = int(0.97 * period_nom), int(1.03 * period_nom)
            k = lo + int(np.argmax(ac[lo:hi]))
            periodicity = ac[k] / (ac[0] + 1e-12)
            report.append(f"{(fc + f) / 1e6:.4f} MHz {lev:.0f} dB mod {mi:.2f} "
                          f"repeat {periodicity:.2f}")
            if mi > 0.2 and periodicity > 0.2:
                period = k + parabolic(ac[k - 1], ac[k], ac[k + 1])
                return f, period, e, period / divisions(ac, period)
        if verbose:
            print(f"  dongle {name}: no valid sync. Lines: " + ("; ".join(report) or "none"))
        raise SyncNotFound

    fa, period, ea, repeat = validate(xa, "A", sync_hint)
    fb, _, eb, _ = validate(xb, "B", fa)

    # Offset between dongles from the envelopes: r[m] = sum ea[n+m] eb[n]
    n = len(ea)
    r = np.fft.irfft(np.fft.rfft(ea, 2 * n) * np.conj(np.fft.rfft(eb, 2 * n)), 2 * n)
    # Every repeat of the pattern matches equally well. The right one is the
    # one nearest to the offset predicted from the streams' start times.
    lags = np.arange(int(pred - repeat / 2), int(pred + repeat / 2) + 1)
    lags = lags[np.abs(lags) < n // 2]
    vals = r[lags % (2 * n)] / (1 - np.abs(lags) / n)        # same weight for all overlaps
    j = int(np.argmax(vals))
    d = int(lags[j])
    quality = vals[j] / (np.median(np.abs(vals)) + 1e-12)
    # Measured at the middle of the capture; carry it to the end with the drift.
    d_end = d + parabolic(*r[np.array([d - 1, d, d + 1]) % (2 * n)]) + (fb - fa) / fc * n / 2
    shift = int(round(d_end))
    print(f"Sync {(fc + fa) / 1e6:.4f} MHz (A) / {(fc + fb) / 1e6:.4f} MHz (B), "
          f"repeat {period / fs * 1e3:.2f} ms = {period / fs * baud:.1f} bits, "
          f"offset B-A {d_end:.1f} samples, peak/median {quality:.0f}")
    if repeat < 0.8 * period:
        print(f"WARNING: the sync pattern repeats every {repeat / fs * 1e3:.1f} ms instead of "
              f"{period / fs * 1e3:.1f} ms, so the dongles can be aligned to the wrong repeat "
              f"(steady but wrong phases). Restart the updated pluto_sync.py.")
    aligner.sync_repeat = repeat / fs
    aligner.shift(shift)
    return SyncInfo(fa, fb, period, repeat, d_end - shift)


# --------------------------------------------------------------------------
# Per-block processing
# --------------------------------------------------------------------------
@dataclass
class SlotResult:
    offset_khz: float
    freq_abs: float
    phasor: complex
    level_db: float
    power_db: float = 0.0        # mean of both antennas, dB re full scale
    ghost: str = ""


@dataclass
class BlockResult:
    sync_ok: bool
    sync_freq_abs: float = 0.0
    sync_level_db: float = 0.0
    lo_offset_hz: float = 0.0
    delay_samples: float = 0.0
    clipped: float = 0.0
    slots: list = field(default_factory=list)


class BlockProcessor:
    """Per-block measurement. With an executor (a thread pool), the two
    dongles' spectra and the timing FFTs are computed in parallel; numpy
    releases the GIL inside FFTs, so this uses two CPU cores."""

    def __init__(self, n, fs, fc, sync: SyncInfo, offsets_hz, offset_tol,
                 threshold_db=12.0, sync_bw=SYNC_BW, spur_db=SPUR_DB, executor=None):
        self.n, self.fs, self.fc = n, fs, fc
        self.sync = sync
        self.offsets = offsets_hz
        self.tol = offset_tol
        self.threshold_db = threshold_db
        self.sync_bw = sync_bw
        self.spur_db = spur_db
        self.win = np.hanning(n)
        self.wsum = self.win.sum()
        self.t_c = (np.arange(n) - (n - 1) / 2) / fs
        self.freqs = np.fft.fftfreq(n, 1 / fs)
        self.bin_hz = fs / n
        self.local = int(3e3 / self.bin_hz)
        self.ex = executor
        # Fast single-frequency DFT: sample n = cols*row + col, so the phase
        # ramp factors into two short vectors (row starts x within a row).
        self.cols = 256 if n % 256 == 0 else None
        if self.cols:
            self.rows = n // self.cols
            self.k_col = np.arange(self.cols)
            self.k_row = np.arange(self.rows) * self.cols
        self.delay = sync.delay          # D, samples
        self.rate = None                 # dD/dn from the LO offset
        self.outliers = 0
        self.bad_sync = 0
        self.blocks = 0
        self.n_delay = 0                 # delay measurements averaged so far

    def _peak(self, p, f0, tol):
        idx = np.nonzero(np.abs(self.freqs - f0) <= tol)[0]
        i = idx[np.argmax(p[idx])]
        n = len(p)
        return self.freqs[i] + parabolic(p[(i - 1) % n], p[i], p[(i + 1) % n]) * self.bin_hz, i

    def _amp(self, xw, f):
        """Complex amplitude at frequency f, phase referenced to the block centre."""
        if not self.cols:
            return np.dot(xw, np.exp(-2j * np.pi * f * self.t_c)) / self.wsum
        w = -2j * np.pi * f / self.fs
        inner = xw.reshape(self.rows, self.cols) @ np.exp(w * self.k_col)
        return np.exp(-w * (self.n - 1) / 2) * (np.exp(w * self.k_row) @ inner) / self.wsum

    def _ramp(self, f):
        """exp(-2j*pi*f*t_c) for the block, built from two short vectors."""
        if not self.cols:
            return np.exp(-2j * np.pi * f * self.t_c)
        w = -2j * np.pi * f / self.fs
        outer = np.exp(w * self.k_row)[:, None] * np.exp(w * self.k_col)[None, :]
        return np.exp(-w * (self.n - 1) / 2) * outer.ravel()

    def _keying(self, X, f):
        """Sync health check: modulation index of the envelope within +/-1.5 kHz
        of f (~0 for a carrier, ~0.5+ for the keyed sync). Taken from the
        block's spectrum X with a small 128-point inverse FFT, which gives the
        band-passed signal every n/128 samples; the window taper is divided
        out and only the middle 60 % of the block is used."""
        half = int(1.5e3 / self.bin_hz)
        m = 128
        while m < 2 * half + 1:
            m *= 2
        k = np.arange(-half, half + 1)
        i0 = int(round(f / self.bin_hz))
        Y = np.zeros(m, complex)
        Y[k % m] = X[(i0 + k) % self.n]
        env = np.abs(np.fft.ifft(Y)) / np.maximum(self.win[:: self.n // m][:m], 1e-3)
        env = env[int(0.2 * m): int(0.8 * m)]
        return float(env.std() / (env.mean() + 1e-12))

    def _run(self, *calls):
        """Run (function, args...) tuples, in parallel when there is a pool."""
        if self.ex is None:
            return [c[0](*c[1:]) for c in calls]
        futures = [self.ex.submit(*c) for c in calls]
        return [f.result() for f in futures]

    def _spectrum(self, x):
        xw = x * self.win
        X = np.fft.fft(xw)
        p = 20 * np.log10(np.abs(X) / self.wsum + 1e-12)
        fl = local_floor(p, 2 * self.local)
        return xw, X, p, fl, float(np.median(fl[:: 2 * self.local]))

    def _measure_delay(self, XA, XBs, p, fsa, fl, floor):
        """Slope of the cross-spectrum phase over the sync band -> D."""
        band = np.abs(self.freqs - fsa) <= self.sync_bw
        band &= np.abs(self.freqs) > DC_GUARD
        # Notch other narrow lines (targets' spurs, other signals) in the band.
        for i in narrow_lines(p, self.freqs, 15.0, self.local, band, fl, floor):
            if abs(self.freqs[i] - fsa) > 500:
                band &= np.abs(self.freqs - self.freqs[i]) > 600
        # Whole samples: cross-correlation peak near the current estimate
        # (r[m] = sum a[n+m] conj(b[n]) peaks at m = D).
        r = np.abs(np.fft.ifft(np.where(band, XA * np.conj(XBs), 0)))
        lags = int(round(self.delay)) + np.arange(-32, 33)
        vals = r[lags % self.n]
        k = int(np.argmax(vals))
        d_int = float(lags[k])
        # Fraction of a sample: slope of the remaining cross-spectrum phase.
        f = self.freqs[band]
        C = XA[band] * np.conj(XBs[band]) * np.exp(2j * np.pi * f * d_int / self.fs)
        ref = C.sum()
        ref /= abs(ref) + 1e-30
        ph = np.angle(C * np.conj(ref))
        w = np.sqrt(np.abs(C))
        x = f - fsa
        A = np.stack([np.ones_like(x), -2 * np.pi * x], axis=1) * w[:, None]
        (_, d_res), *_ = np.linalg.lstsq(A, ph * w, rcond=None)
        return d_int + d_res * self.fs

    def process(self, xa, xb):
        self.blocks += 1
        clipped = max(clip_fraction(xa), clip_fraction(xb))
        (xa_w, XA, pa, fla, floor_a), (xb_w, XB, pb, flb, floor_b) = self._run(
            (self._spectrum, xa), (self._spectrum, xb))

        # Sync carrier on each dongle (follows slow drift) and a health check.
        fsa, ia = self._peak(pa, self.sync.freq_a, 300)
        fsb, _ = self._peak(pb, self.sync.freq_b, 300)
        level = pa[ia] - floor_a
        lo_off = fsb - fsa
        mi = self._keying(XA, fsa)
        if level < 20 or mi < 0.15:
            self.bad_sync += 1
            return BlockResult(False, self.fc + fsa, level, clipped=clipped)
        self.bad_sync = 0
        self.sync.freq_a, self.sync.freq_b = fsa, fsb
        zs = self._amp(xa_w, fsa) * np.conj(self._amp(xb_w, fsb))

        # Timing. LO and sample clock share each dongle's crystal, so the
        # sync's frequency offset between the dongles gives the drift rate.
        r = lo_off / self.fc
        self.rate = r if self.rate is None else 0.9 * self.rate + 0.1 * r
        self.delay += self.rate * self.n
        XBs = np.fft.fft(xb_w * self._ramp(lo_off))       # B moved onto A's frequency grid
        meas = self._measure_delay(XA, XBs, pa, fsa, fla, floor_a)
        if abs(meas - self.delay) < DELAY_OUTLIER or self.outliers >= 5:
            # Clock drift is predicted from the LO offset, so what is left is a
            # constant: average it (gain 1/n), then keep a slow tracking gain.
            if self.outliers >= 5:
                self.n_delay = 0
            self.n_delay += 1
            gain = max(1.0 / self.n_delay, DELAY_GAIN)
            self.delay += gain * (meas - self.delay)
            self.outliers = 0
        else:
            self.outliers += 1

        # Targets: strongest narrow line in each planned window.
        slots = []
        for off in self.offsets:
            centre = fsa + off
            if abs(centre) + self.tol > self.fs / 2 * 0.98:
                continue
            fa, i = self._peak(pa, centre, self.tol)
            if pa[i] - floor_a < self.threshold_db or pa[i] < fla[i] + self.threshold_db:
                continue
            fb, j = self._peak(pb, fa + lo_off, 8 * self.bin_hz)
            if pb[j] - floor_b < self.threshold_db:
                continue
            zt = self._amp(xa_w, fa) * np.conj(self._amp(xb_w, fb))
            z = zt * np.conj(zs) * np.exp(2j * np.pi * (fa - fsa) * self.delay / self.fs)
            slots.append(SlotResult(off / 1e3, self.fc + fa, z / abs(z), float(pa[i] - floor_a),
                                    float(pa[i] + pb[j]) / 2))

        # Spurs: far below the strongest target (e.g. of another transmitter).
        if slots and self.spur_db:
            top = max(sl.level_db for sl in slots)
            slots = [sl for sl in slots if sl.level_db >= top - self.spur_db]

        # Flag intermodulation ghosts: 2*f1 - f2 of two stronger signals.
        sig = [(self.fc + fsa, level)] + [(s.freq_abs, s.level_db) for s in slots]
        for s in slots:
            for f1, l1 in sig:
                for f2, l2 in sig:
                    if f1 == f2 or min(l1, l2) < s.level_db + 20:   # real products are far weaker
                        continue
                    if abs(s.freq_abs - (2 * f1 - f2)) < 2e3:
                        s.ghost = "possible intermod ghost - lower the gain"

        return BlockResult(True, self.fc + fsa, float(level), lo_off, self.delay, clipped, slots)

    def after_shift(self, d):
        self.delay -= d


# --------------------------------------------------------------------------
# Reporting and main loop
# --------------------------------------------------------------------------
def circ_stats(phasors):
    m = np.mean(phasors)
    r = min(abs(m), 1.0)
    return np.angle(m), (np.sqrt(-2 * np.log(r)) if r > 0 else np.pi)


def summarize(t, results, offsets_khz, aligner, presence):
    """One report interval as plain data (used by report() and the GUI)."""
    good = [r for r in results if r.sync_ok]
    out = {"t": t, "blocks": len(results), "dropped": aligner.dropped,
           "realigns": aligner.realigns, "sync_ok": bool(good),
           "clipping": max((r.clipped for r in results), default=0.0) > 1e-3,
           "sync_repeat_ms": aligner.sync_repeat and aligner.sync_repeat * 1e3,
           "sync": None, "targets": []}
    if not good:
        return out
    s = good[-1]
    out["sync"] = {"freq": s.sync_freq_abs, "level_db": s.sync_level_db,
                   "lo_offset_hz": float(np.mean([r.lo_offset_hz for r in good])),
                   "delay_samples": s.delay_samples}
    for off in offsets_khz:
        items = [sl for r in good for sl in r.slots if sl.offset_khz == off]
        tgt = {"offset_khz": off, "seen": len(items), "of": len(good),
               "present": len(items) >= presence * len(good) and len(items) > 0}
        if tgt["present"]:
            mean, std = circ_stats(np.array([sl.phasor for sl in items]))
            tgt.update(freq=items[-1].freq_abs,
                       level_db=float(np.mean([sl.level_db for sl in items])),
                       power_db=float(np.mean([sl.power_db for sl in items])),
                       dphi_deg=float(np.degrees(mean)), std_deg=float(np.degrees(std)),
                       ghost=sum(1 for sl in items if sl.ghost) > len(items) / 2)
        out["targets"].append(tgt)
    return out


def report(summary):
    m = summary
    print(f"\n[t={m['t']:6.1f}s]  blocks={m['blocks']}  dropped={m['dropped']}  "
          f"realigns={m['realigns']}")
    if not m["sync_ok"]:
        print("  sync not valid in this interval")
        return
    s = m["sync"]
    print(f"  SYNC   {s['freq'] / 1e6:9.4f} MHz  {s['level_db']:5.1f} dB  "
          f"LO offset B-A {s['lo_offset_hz']:+7.1f} Hz  B-A delay {s['delay_samples']:+7.2f} smp")
    if m["clipping"]:
        print("  WARNING: samples clipping - lower the gain")
    for tg in m["targets"]:
        label = f"sync{tg['offset_khz']:+.0f} kHz"
        if not tg["present"]:
            print(f"  TX {label:>14s}  not seen ({tg['seen']}/{tg['of']} blocks)")
            continue
        note = "  UNSTABLE" if tg["std_deg"] > 30 else ""
        note += "  (possible intermod ghost - lower the gain)" if tg["ghost"] else ""
        print(f"  TX {label:>14s}  {tg['freq'] / 1e6:9.4f} MHz  {tg['level_db']:5.1f} dB  "
              f"dphi = {tg['dphi_deg']:+7.1f} deg +/- {tg['std_deg']:4.1f}  "
              f"({tg['seen']}/{tg['of']}){note}")


class BlockReader:
    """Reader thread: keeps a short queue of aligned blocks ready, so reading
    and converting samples overlaps with processing. Stream re-alignments
    requested by the processor are applied here; every block carries the
    total shift applied before it was read."""

    def __init__(self, aligner, n, threaded=True, depth=4):
        self.aligner, self.n, self.threaded = aligner, n, threaded
        self.shift_total = 0
        self.requests = queue.Queue()
        self.error = None
        if threaded:
            self.q = queue.Queue(maxsize=depth)
            self.halt = threading.Event()
            self.thread = threading.Thread(target=self._loop, daemon=True, name="block-reader")
            self.thread.start()

    def _apply_shifts(self):
        while True:
            try:
                d = self.requests.get_nowait()
            except queue.Empty:
                return
            self.aligner.shift(d)
            self.shift_total += d
            self.aligner.realigns += 1

    def _loop(self):
        try:
            while not self.halt.is_set():
                self._apply_shifts()
                xa, xb = self.aligner.read(self.n)
                item = (xa, xb, self.shift_total)
                while not self.halt.is_set():
                    try:
                        self.q.put(item, timeout=0.2)
                        break
                    except queue.Full:
                        continue
        except BaseException as exc:            # EOFError at the end of files, too
            self.error = exc

    def get(self):
        if not self.threaded:
            self._apply_shifts()
            xa, xb = self.aligner.read(self.n)
            return xa, xb, self.shift_total
        while True:
            try:
                return self.q.get(timeout=0.2)
            except queue.Empty:
                if not self.thread.is_alive():
                    raise self.error or EOFError()

    def request_shift(self, d):
        self.requests.put(d)

    def close(self):
        """Stop reading (blocks still queued are dropped)."""
        if self.threaded:
            self.halt.set()
            self.thread.join(timeout=5)


class Reporter:
    """Calls on_report in its own thread so a slow consumer (printing, the
    GUI's position solver) never holds up the measurement. If it falls
    behind, the oldest waiting report is dropped."""

    def __init__(self, fn, threaded=True):
        self.fn, self.threaded = fn, threaded
        if threaded:
            self.q = queue.Queue(maxsize=4)
            self.thread = threading.Thread(target=self._loop, daemon=True, name="reporter")
            self.thread.start()

    def _loop(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            try:
                self.fn(item)
            except Exception:
                import traceback
                traceback.print_exc()

    def put(self, summary):
        if not self.threaded:
            self.fn(summary)
            return
        while True:
            try:
                self.q.put_nowait(summary)
                return
            except queue.Full:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass

    def close(self):
        if self.threaded:
            self.q.put(None)
            self.thread.join(timeout=5)


def run(aligner, fs, fc, args, offsets_hz, sync_hint, on_report=None, stop=None,
        on_status=None):
    """Measure until args.duration, EOF, Ctrl-C or stop.is_set().
    on_report(summary_dict) is called for every report interval (default: print).
    on_status(text) gets state changes such as "waiting for sync".

    Threads (unless --threads 1): the dongles' USB streams, a block reader,
    this processing loop with a pool for the parallel FFTs, and a reporter."""
    from concurrent.futures import ThreadPoolExecutor

    threads = max(1, getattr(args, "threads", 2))
    threaded = threads > 1
    pool = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="fft") if threaded else None
    reporter = Reporter(on_report or report, threaded)
    say = on_status or print
    stopped = (lambda: stop is not None and stop.is_set())
    done = (lambda t: (args.duration is not None and t >= args.duration) or stopped())
    aligner.start()
    t_data = 0.0
    try:
        aligner.read(int(SETTLE_SECONDS * fs))
        while not done(t_data):
            # -- search for a valid sync ------------------------------------
            try:
                sync = acquire(aligner, fs, fc, args.sync_baud, sync_hint)
            except SyncNotFound:
                say("Waiting for the sync transmitter...")
                skip = int(fs)                  # look again in ~1 s
                aligner.read(skip)
                t_data += skip / fs
                continue
            proc = BlockProcessor(args.block, fs, fc, sync, offsets_hz,
                                  args.offset_tol * 1e3, args.threshold,
                                  spur_db=args.spur_db, executor=pool)
            # -- track ---------------------------------------------------------
            reader = BlockReader(aligner, proc.n, threaded)
            results, last_tag, shift_pending = [], 0, False
            say("Tracking")
            try:
                while not done(t_data):
                    xa, xb, tag = reader.get()
                    if tag != last_tag:             # a re-alignment took effect
                        proc.after_shift(tag - last_tag)
                        last_tag, shift_pending = tag, False
                    t_data += proc.n / fs
                    res = proc.process(xa, xb)
                    results.append(res)
                    if proc.bad_sync >= SYNC_LOST_BLOCKS:
                        say("Sync lost - searching again.")
                        break
                    d = int(round(proc.delay))
                    if abs(d) >= REALIGN_SAMPLES and not shift_pending:
                        reader.request_shift(d)     # follow the clock drift
                        shift_pending = True
                    if len(results) == args.avg:
                        reporter.put(summarize(t_data, results, args.offsets, aligner,
                                               args.presence))
                        results = []
            finally:
                reader.close()
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        reporter.close()
        if pool:
            pool.shutdown(wait=False)
        aligner.stop()


def build_parser(p=None):
    p = p or argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--fc", type=float, default=CENTER_FREQ / 1e6, help="centre frequency, MHz")
    p.add_argument("--fs", type=float, default=SAMPLE_RATE / 1e6, help="sample rate, MS/s")
    p.add_argument("--block", type=int, default=BLOCK_SIZE, help="samples per block")
    p.add_argument("--gain", type=float, default=GAIN_DB, help="tuner gain, dB (same on both, not 0)")
    p.add_argument("--index-a", type=int, default=0)
    p.add_argument("--index-b", type=int, default=1)
    p.add_argument("--serial-a", help="serial of dongle A (overrides --index-a)")
    p.add_argument("--serial-b", help="serial of dongle B (overrides --index-b)")
    p.add_argument("--ppm-a", type=int, default=0, help="frequency correction A, ppm (leave 0)")
    p.add_argument("--ppm-b", type=int, default=0, help="frequency correction B, ppm (leave 0)")
    p.add_argument("--sync", type=float, help="approximate sync frequency, MHz (optional)")
    p.add_argument("--sync-baud", type=float, default=SYNC_BAUD,
                   help="sync bit rate printed by the sync transmitter")
    p.add_argument("--offsets", type=float, nargs="+", default=OFFSETS_KHZ,
                   help="planned target offsets from the sync, kHz (signed)")
    p.add_argument("--offset-tol", type=float, default=OFFSET_TOL / 1e3,
                   help="search window around each offset, +/- kHz")
    p.add_argument("--threshold", type=float, default=12.0,
                   help="target must stand this many dB above the floor and its surroundings")
    p.add_argument("--spur-db", type=float, default=SPUR_DB,
                   help="ignore targets this many dB below the strongest target (0 = off)")
    p.add_argument("--avg", type=int, default=15, help="blocks per report")
    p.add_argument("--threads", type=int, default=2,
                   help="worker threads for the FFTs (1 = everything in one thread)")
    p.add_argument("--presence", type=float, default=0.5,
                   help="report a target only if seen in this fraction of blocks")
    p.add_argument("--duration", type=float, help="stop after this many seconds of data")
    p.add_argument("--files", nargs=2, metavar=("A.iq", "B.iq"),
                   help="replay two rtl_sdr recordings instead of live dongles")
    p.add_argument("--simulate", action="store_true", help="synthetic data, no hardware")
    p.add_argument("--sim-sync-off", type=float, default=0.0,
                   help="simulation: sync switched off for the first N seconds")
    p.add_argument("--seed", type=int, default=1, help="simulation random seed")
    return p


def make_sources(args, realtime_files=False, loop_files=False):
    """The two sample streams chosen by the command-line arguments."""
    fc, fs = args.fc * 1e6, args.fs * 1e6

    if args.simulate:
        rng = np.random.default_rng(args.seed)
        world = SimWorld(args.sync_baud, rng)
        a = SimStream(world, 0, fc, fs, t_start=0.0, ppm=+12, rng=rng)
        b = SimStream(world, 1, fc, fs, t_start=0.0137, ppm=+11.7, rng=rng)
        if args.sim_sync_off > 0:
            dark = SimWorld(args.sync_baud, np.random.default_rng(args.seed), sync_on=False)
            dark.tx_phase = world.tx_phase[1:]
            for s in (a, b):
                s.world, s.light, s.until = dark, world, args.sim_sync_off
                orig = s.get_chunk

                def chunk(s=s, orig=orig):
                    if s.count / fs >= s.until:
                        s.world = s.light
                    return orig()
                s.get_chunk = chunk
        print("SIMULATION: B starts 13.7 ms late, clocks +12/+11.7 ppm\n"
              "  true dphi: -60 deg @ sync-120, +95 deg @ sync-70, +177 deg @ sync+70 kHz (weak);\n"
              "  sync+120 kHz is off but holds a spur of the +70 kHz target")
    elif args.files:
        a = FileStream(args.files[0], fs, realtime_files, loop_files)
        b = FileStream(args.files[1], fs, realtime_files, loop_files)
    else:
        a = RtlSdrStream("A", fc, fs, args.gain, args.ppm_a, args.index_a, args.serial_a)
        b = RtlSdrStream("B", fc, fs, args.gain, args.ppm_b, args.index_b, args.serial_b)
    return a, b


def main():
    args = build_parser().parse_args()
    fc, fs = args.fc * 1e6, args.fs * 1e6
    offsets_hz = [o * 1e3 for o in args.offsets]
    sync_hint = args.sync * 1e6 - fc if args.sync else None
    a, b = make_sources(args)
    run(Aligner(a, b, fs), fs, fc, args, offsets_hz, sync_hint)


if __name__ == "__main__":
    main()
