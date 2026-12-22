"""
solver.py - position and heading from the phase differences of known
transmitters, measured with two antennas on the laptop.

Coordinates: metres, x to the right (east), y up (north). Angles are compass
bearings in degrees: 0 = up/north, 90 = right/east, clockwise.

Model. The laptop is at p = (x, y), facing `heading`. Antenna A (dongle 0)
and antenna B (dongle 1) sit spacing/2 either side of p on a baseline
perpendicular to the facing direction (rotated by the calibrated `mount`
angle). For a transmitter at s with wavelength lam:

    dphi = c + 2*pi/lam * (|s - B| - |s - A|)        (wrapped to +/-180 deg)

c is a constant phase offset (mostly from the sync not being exactly midway
between the antennas). Calibration measures c, the mount angle and which
side antenna A is on while the user stands at a known spot facing north.
It also records each transmitter's received power and distance there.

With antennas closer than half a wavelength (17 cm at 869 MHz) the phase
difference is unambiguous in angle, but a pair of antennas cannot tell
front from back, and indoors reflections shift the phases by tens of degrees
from this model even when they are measured to within 1 degree. PoseSolver is
therefore a grid Bayes filter over (x, y, heading):
  - phases are trusted to phase_sigma degrees (default 25), not to their
    measurement noise, and one badly reflected phase can only cost so much;
  - received power (mean of both antennas, relative to calibration, 20 dB per
    decade of distance, +/- level_sigma dB) is used alongside the phases;
  - the belief is carried from one update to the next and spreads at walking
    speed, so the position moves instead of jumping between poses that fit.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict

import numpy as np

C_LIGHT = 299_792_458.0
CAL_VERSION = 2                       # 2: ref_levels hold the mean power of both antennas


def wrap(a):
    """Wrap radians to (-pi, pi]."""
    return np.angle(np.exp(1j * np.asarray(a)))


def unit(bearing_deg):
    b = np.radians(bearing_deg)
    return np.stack([np.sin(b), np.cos(b)], axis=-1)


def bearing_of(dx, dy):
    """Compass bearing of a vector, degrees in [0, 360)."""
    return float(np.degrees(np.arctan2(dx, dy)) % 360)


@dataclass
class Calibration:
    phase_offset_deg: float = 0.0     # c
    mount_deg: float = 0.0            # baseline rotation relative to facing
    a_left: bool = True               # antenna A (dongle 0) on the left
    residuals_deg: dict = field(default_factory=dict)
    ref_levels: dict = field(default_factory=dict)   # name -> [level_db, distance_m]
    valid: bool = False
    time: str = ""
    version: int = 1                  # see CAL_VERSION

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(**{k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__})


@dataclass
class Measurement:
    name: str
    x: float                          # transmitter position, m
    y: float
    freq: float                       # Hz
    dphi_deg: float
    std_deg: float = 5.0
    level_db: float | None = None


def baseline_bearing(heading, cal: Calibration):
    """Bearing of the unit vector from B to A."""
    return heading + cal.mount_deg + (-90.0 if cal.a_left else 90.0)


def predict(x, y, heading, meas, spacing, cal: Calibration, exact=True):
    """Predicted dphi (radians, wrapped) for each measurement."""
    u = unit(baseline_bearing(heading, cal))
    p = np.array([x, y])
    a_pos, b_pos = p + spacing / 2 * u, p - spacing / 2 * u
    out = []
    for m in meas:
        s = np.array([m.x, m.y])
        k = 2 * np.pi * m.freq / C_LIGHT
        if exact:
            diff = np.linalg.norm(s - b_pos) - np.linalg.norm(s - a_pos)
        else:
            v = s - p
            diff = spacing * float(np.dot(v / (np.linalg.norm(v) + 1e-9), u))
        out.append(np.radians(cal.phase_offset_deg) + k * diff)
    return wrap(np.array(out))


def relative_angles(dphi_deg, freq, spacing, cal: Calibration):
    """Angle of arrival from the phase alone, relative to the facing direction
    (0 = straight ahead, + = to the right). Returns (front, back, clipped)."""
    k = 2 * np.pi * freq / C_LIGHT
    s = math.radians(dphi_deg - cal.phase_offset_deg)
    s = math.atan2(math.sin(s), math.cos(s)) / (k * spacing)
    clipped = abs(s) > 1
    s = max(-1.0, min(1.0, s))
    # dphi > 0 means closer to A. A on the left -> source to the left (negative).
    left = math.degrees(math.asin(s)) * (1 if cal.a_left else -1)
    front = cal.mount_deg - left
    back = 180.0 + left + cal.mount_deg
    norm = lambda a: (a + 180) % 360 - 180
    return norm(front), norm(back), clipped


def _blur(p, axis, sigma_cells, circular=False):
    """Gaussian-like blur along one axis (repeated 3-point averages)."""
    n = max(1, int(math.ceil(2 * sigma_cells ** 2)))
    if p.shape[axis] < 3 or sigma_cells <= 0:
        return p
    q = sigma_cells ** 2 / (2 * n)                 # weight of each neighbour
    for _ in range(n):
        up, down = np.roll(p, 1, axis), np.roll(p, -1, axis)
        if not circular:                           # reflect at the walls
            first = [slice(None)] * p.ndim
            last = list(first)
            first[axis], last[axis] = 0, -1
            up[tuple(first)] = p[tuple(first)]
            down[tuple(last)] = p[tuple(last)]
        p = (1 - 2 * q) * p + q * (up + down)
    return p


class PoseSolver:
    """Grid Bayes filter over position and heading (see the module text)."""

    WALK = 0.5                 # m per sqrt(s): how fast the position may spread
    TURN = 45.0                # degrees per sqrt(s)
    MEMORY = 0.5               # s: updates closer than this are not independent
    OUTLIER = 0.05             # share of phases / levels that fit nothing

    def __init__(self):
        self.reset()

    def reset(self):
        self.belief = None
        self.key = None
        self.t = None

    def _grid(self, bounds, fixed_heading):
        xmin, xmax, ymin, ymax = bounds
        step = max(0.1, math.sqrt((xmax - xmin) * (ymax - ymin) / 6000))
        xs, ys = np.arange(xmin, xmax + 1e-9, step), np.arange(ymin, ymax + 1e-9, step)
        hs = (np.arange(0, 360, 7.5) if fixed_heading is None
              else np.array([float(fixed_heading) % 360]))
        return xs, ys, hs, step

    def solve(self, meas, bounds, spacing, cal: Calibration, t, prior_xy=None,
              level_sigma=8.0, fixed_heading=None, phase_sigma=25.0):
        """meas: list of Measurement (>= 2). bounds: (xmin, xmax, ymin, ymax).
        prior_xy: rough position to start from. fixed_heading: if set
        (degrees), only x and y are solved for. Returns a dict or None."""
        if len(meas) < 2:
            return None
        xs, ys, hs, step = self._grid(bounds, fixed_heading)
        key = (tuple(bounds), fixed_heading)
        X, Y = np.meshgrid(xs, ys, indexing="ij")
        if self.belief is None or key != self.key:
            b = np.ones((len(xs), len(ys), len(hs)), np.float64)
            if prior_xy is not None:
                b *= np.exp(-((X - prior_xy[0]) ** 2 + (Y - prior_xy[1]) ** 2) / 2.0)[..., None]
            self.belief, self.key, dt = b / b.sum(), key, self.MEMORY
        else:
            dt = min(max(t - self.t, 0.02), 5.0)
            b = _blur(self.belief, 0, self.WALK * math.sqrt(dt) / step)
            b = _blur(b, 1, self.WALK * math.sqrt(dt) / step)
            self.belief = _blur(b, 2, self.TURN * math.sqrt(dt) / 7.5, circular=True)
        self.t = t

        Ub = unit(baseline_bearing(hs, cal))                           # (Nh, 2)
        logl = np.zeros(self.belief.shape)
        for m in meas:
            dx, dy = m.x - X, m.y - Y
            dist = np.hypot(dx, dy)
            sig = math.radians(math.hypot(phase_sigma, m.std_deg))
            k = 2 * np.pi * m.freq / C_LIGHT * spacing
            ux, uy = dx / np.maximum(dist, 0.1), dy / np.maximum(dist, 0.1)
            pred = math.radians(cal.phase_offset_deg) + k * (
                ux[..., None] * Ub[:, 0] + uy[..., None] * Ub[:, 1])
            fit = np.exp((np.cos(math.radians(m.dphi_deg) - pred) - 1) / sig ** 2)
            logl += np.log((1 - self.OUTLIER) * fit + self.OUTLIER)
            ref = cal.ref_levels.get(m.name)
            if level_sigma and ref and m.level_db is not None:
                want = ref[0] - 20 * np.log10(np.maximum(dist, 0.3) / max(ref[1], 0.3))
                fit = np.exp(-(m.level_db - want) ** 2 / (2 * level_sigma ** 2))
                logl += np.log((1 - self.OUTLIER) * fit + self.OUTLIER)[..., None]
        # Reflections are the same from one update to the next, so an update
        # only counts for the share of new information it brings.
        post = self.belief * np.exp(min(dt / self.MEMORY, 1.0) * (logl - logl.max()))
        total = post.sum()
        if not np.isfinite(total) or total <= 0:
            self.reset()
            return None
        self.belief = post = post / total

        modes = self._modes(post, X, Y, hs)
        x, y, h, share = modes[0]
        resid = np.degrees(wrap(np.radians([m.dphi_deg for m in meas]) -
                                predict(x, y, h, meas, spacing, cal)))
        alts = [m for m in modes[1:] if m[3] > 0.25 * share]
        pxy = post.sum(axis=2)
        spread = math.sqrt(float((pxy * ((X - x) ** 2 + (Y - y) ** 2)).sum()))
        return {"x": x, "y": y, "heading": h, "t": t, "spread_m": spread,
                "rms_deg": float(np.sqrt(np.mean(resid ** 2))),
                "residuals_deg": {m.name: float(r) for m, r in zip(meas, resid)},
                "alternatives": 1 + len(alts), "n_tx": len(meas),
                "alternative_poses": [{"x": a[0], "y": a[1], "heading": a[2],
                                       "share": a[3]} for a in alts]}

    @staticmethod
    def _modes(post, X, Y, hs, radius=0.6, n=4):
        """Separate places holding belief: (x, y, heading, share), best first."""
        pxy = post.sum(axis=2)
        left, out = pxy.copy(), []
        for _ in range(n):
            i, j = np.unravel_index(np.argmax(left), left.shape)
            if left[i, j] <= 0:
                break
            near = np.hypot(X - X[i, j], Y - Y[i, j]) <= radius
            w = np.where(near, left, 0)
            share = float(w.sum())
            if share < 0.03:
                break
            z = np.sum(post[near].sum(axis=0) * np.exp(1j * np.radians(hs)))
            out.append((float((w * X).sum() / share), float((w * Y).sum() / share),
                        float(np.degrees(np.angle(z)) % 360), share))
            left[np.hypot(X - X[i, j], Y - Y[i, j]) <= 1.5 * radius] = 0
        return sorted(out, key=lambda m: -m[3])


def calibrate(x, y, meas, spacing, heading=0.0, fit_mount=True, max_mount=25.0):
    """Find the phase offset, mount angle and antenna side that make the
    measurements match the known pose. Needs >= 1 transmitter (mount angle
    and side need >= 3 to be meaningful)."""
    if not meas:
        raise ValueError("no transmitters measured")
    w = 1.0 / np.radians([max(m.std_deg, 3.0) for m in meas]) ** 2
    mvec = np.radians([m.dphi_deg for m in meas])
    mounts = np.arange(-max_mount, max_mount + 1e-9, 0.5) if (fit_mount and len(meas) >= 3) else [0.0]
    sides = (True, False) if len(meas) >= 3 else (True,)
    best = None
    for a_left in sides:
        for mount in mounts:
            cal = Calibration(0.0, float(mount), a_left)
            g = predict(x, y, heading, meas, spacing, cal)
            c = np.angle(np.sum(w * np.exp(1j * (mvec - g))))
            r = wrap(mvec - g - c)
            cost = float(np.sum(w * (1 - np.cos(r))))
            if best is None or cost < best[0] - 1e-9:
                best = (cost, c, mount, a_left, r)
    cost, c, mount, a_left, r = best
    levels = {m.name: [float(m.level_db), float(math.hypot(m.x - x, m.y - y))]
              for m in meas if m.level_db is not None}
    return Calibration(float(np.degrees(c)), float(mount), a_left,
                       {m.name: float(np.degrees(v)) for m, v in zip(meas, r)}, levels, True,
                       version=CAL_VERSION)
