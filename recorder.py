"""
recorder.py - record both dongles' raw samples while the receiver keeps running.

Writes the same format as rtl_sdr (interleaved unsigned 8-bit I/Q):
    /tmp/radio-location_2026-12-24_18-30-05_869.600MHz_2.048Msps_10s/
        0.iq, 1.iq     dongle A and B
        info.json      frequency, rate, gain, map, settings and calibration
The streams' callbacks only put the samples in a queue; a separate thread
converts and writes them, so slow disks do not disturb the measurement.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import tempfile
import threading
import time

import numpy as np

MAX_SECONDS = 600
STALL_SECONDS = 5                 # give up when no samples arrive for this long


def recording_dir():
    return "/tmp" if os.path.isdir("/tmp") else tempfile.gettempdir()


def to_bytes(samples):
    """Undo pyrtlsdr's scaling (byte / 127.5 - 1): exact for real samples."""
    iq = np.asarray(samples, np.complex64).view(np.float32)
    return np.clip(np.rint((iq + 1.0) * 127.5), 0, 255).astype(np.uint8)


class Recording:
    """Records `seconds` from both streams. on_done(result dict) is called
    once from the writer thread: {"ok", "path", "error", "cancelled", ...}."""

    def __init__(self, streams, seconds, fc, fs, info, on_done, base=None):
        if not 0 < seconds <= MAX_SECONDS:
            raise ValueError(f"The duration must be between 0 and {MAX_SECONDS} seconds.")
        self.streams, self.seconds, self.on_done = streams, seconds, on_done
        self.need = 2 * int(round(seconds * fs))                 # bytes per file
        base = base or recording_dir()
        free = shutil.disk_usage(base).free
        if free < 2 * self.need + 50e6:
            raise ValueError(f"Not enough space in {base}: {2 * self.need / 1e6:.0f} MB needed, "
                             f"{free / 1e6:.0f} MB free.")
        name = (f"radio-location_{time.strftime('%Y-%m-%d_%H-%M-%S')}_{fc / 1e6:.3f}MHz_"
                f"{fs / 1e6:.3f}Msps_{seconds:g}s")
        self.path = path = os.path.join(base, name)
        n = 2
        while os.path.exists(self.path):
            self.path = f"{path}_{n}"
            n += 1
        os.mkdir(self.path)
        info = dict(info, seconds=seconds, center_freq_hz=fc, sample_rate_hz=fs,
                    format="interleaved unsigned 8-bit I/Q (rtl_sdr)",
                    files={"0.iq": "dongle A (dongle 0)", "1.iq": "dongle B (dongle 1)"},
                    started=time.strftime("%Y-%m-%d %H:%M:%S"),
                    replay=f"python dual_sdr_phase.py --fc {fc / 1e6:g} --fs {fs / 1e6:g} "
                           f"--files 0.iq 1.iq")
        with open(os.path.join(self.path, "info.json"), "w") as f:
            json.dump(info, f, indent=2)
        self.q = queue.Queue()
        self.cancelled = threading.Event()
        self.thread = threading.Thread(target=self._write, daemon=True, name="recorder")
        self.thread.start()
        # Both files start at the same moment, a little in the future: each
        # stream's first sample is found from its start time and sample count.
        start = max(s.first_sample_time() + s.count / fs for s in streams) + 0.1
        self.first = [int(round((start - s.first_sample_time()) * fs)) for s in streams]
        for i, s in enumerate(streams):
            s.tap = lambda data, first, i=i: self.q.put((i, data, first))

    def cancel(self):
        self.cancelled.set()

    def _write(self):
        result = {"ok": False, "path": self.path, "seconds": self.seconds,
                  "cancelled": False, "error": None}
        left, last = [self.need, self.need], [time.monotonic()] * 2
        files = []
        try:
            files = [open(os.path.join(self.path, f"{i}.iq"), "wb") for i in (0, 1)]
            while any(left):
                if self.cancelled.is_set():
                    result["cancelled"] = True
                    break
                try:
                    i, data, first = self.q.get(timeout=0.2)
                    last[i] = time.monotonic()
                    if left[i]:
                        raw = data if data.dtype == np.uint8 else to_bytes(data)
                        raw = raw[2 * max(0, self.first[i] - first):][: left[i]]
                        files[i].write(raw.tobytes())
                        left[i] -= len(raw)
                        if not left[i]:
                            self.streams[i].tap = None
                except queue.Empty:
                    pass
                for i in (0, 1):
                    if left[i] and time.monotonic() - last[i] > STALL_SECONDS:
                        raise RuntimeError(f"no samples from dongle {i}")
            else:
                result["ok"] = True
                result["megabytes"] = 2 * self.need / 1e6
        except Exception as exc:
            result["error"] = str(exc)
        finally:
            for s in self.streams:
                s.tap = None
            for f in files:
                try:
                    f.close()
                except OSError as exc:                           # disk full on flush
                    result.update(ok=False, error=str(exc))
            if not result["ok"]:                                 # no half recordings
                shutil.rmtree(self.path, ignore_errors=True)
            self.on_done(result)
