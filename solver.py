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
therefore a grid search over (x, y, heading) with a realistic error model:
  - the input is each transmitter's phase averaged over the last second or so
    (average_phases), with its circular spread;
  - phases are trusted to phase_sigma degrees (default 25) plus their spread,
    and one badly reflected phase can only cost so much;
  - received power (mean of both antennas, relative to calibration, 20 dB per
    decade of distance, +/- level_sigma dB) is used alongside the phases;
  - places near the previous position are preferred (about 1 m), so the
    position does not jump between poses that fit about equally well.
There is no other smoothing over time: the phase average does that.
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


def angle_curve(mean_deg, std_deg, freq, spacing, cal: Calibration, n=41):
    """The Gaussian fitted to the phase, drawn over the front angle:
    [[angle, height 0..1], ...]. It is a slightly skewed bell, because
    angle = asin(phase) stretches towards +/-90 degrees."""
    kd = math.degrees(2 * np.pi * freq / C_LIGHT * spacing)
    centre = math.degrees(float(wrap(math.radians(mean_deg - cal.phase_offset_deg))))
    std = max(std_deg, 0.3)
    s = (centre + np.linspace(-4, 4, n) * std) / kd
    z = np.linspace(-4, 4, n)[np.abs(s) < 1]
    s = s[np.abs(s) < 1]
    if len(s) < 2:
        return []
    height = np.exp(-z ** 2 / 2) * np.sqrt(1 - s ** 2)       # density per degree of angle
    a = cal.mount_deg - np.degrees(np.arcsin(s)) * (1 if cal.a_left else -1)
    order = np.argsort(a)
    return [[round(float(a[i]), 2), round(float(height[i] / height.max()), 3)] for i in order]


def average_phases(phases_deg, stds_deg):
    """Mean and spread (degrees) of phases, fitted as a wrapped Gaussian: the
    mean direction and circular standard deviation, including the spread
    inside each input. (A plain mean fails at the +/-180 wrap.)"""
    ph, sd = np.radians(phases_deg), np.radians(stds_deg)
    z = np.mean(np.exp(1j * ph - sd ** 2 / 2))
    r = min(max(abs(z), 1e-9), 1.0)
    return float(np.degrees(np.angle(z))), float(np.degrees(np.sqrt(-2 * np.log(r))))


def confidence(residual_deg, spread_deg, phase_sigma=25.0):
    """0..1 for one phase. Steadiness alone is not enough (a reflected signal
    is steady and wrong), so disagreement with the position counts as well."""
    return math.exp(-(residual_deg ** 2 + spread_deg ** 2) / (2 * phase_sigma ** 2))


class PoseSolver:
    """Most likely position and heading for one set of averaged phases."""

    NEAR = 1.0                 # m: preference for the previous position
    ANYWHERE = 0.02            # weight of the rest of the room (to recover)
    OUTLIER = 0.05             # share of phases / levels that fit nothing

    def __init__(self):
        self.reset()

    def reset(self):
        self.prev = None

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
        prior_xy: prefer places near this (default: the previous result). fixed_heading: if set
        (degrees), only x and y are solved for. Returns a dict or None."""
        if len(meas) < 2:
            return None
        xs, ys, hs, step = self._grid(bounds, fixed_heading)
        X, Y = np.meshgrid(xs, ys, indexing="ij")
        prior = np.ones(X.shape)
        near = prior_xy if prior_xy is not None else self.prev
        if near is not None:
            d2 = (X - near[0]) ** 2 + (Y - near[1]) ** 2
            prior = np.exp(-d2 / (2 * self.NEAR ** 2)) + self.ANYWHERE

        Ub = unit(baseline_bearing(hs, cal))                           # (Nh, 2)
        logl = np.zeros((len(xs), len(ys), len(hs)))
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
        post = prior[..., None] * np.exp(logl - logl.max())
        post /= post.sum()

        modes = self._modes(post, X, Y, hs)
        x, y, h, share = modes[0]
        self.prev = (x, y)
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


def triangulate(meas, bounds, spacing, cal: Calibration, fixed_heading=None,
                phase_sigma=25.0):
    """Position and heading from the angles alone (no power, no previous
    position), the classic resection problem.

    Each angle puts you somewhere on a line through its transmitter, whose
    direction is heading + angle. For every heading (1 degree steps) and
    every front/back choice, the point closest to all lines is a small linear
    least-squares problem. The choice whose lines meet best, with every
    transmitter on the correct side, wins. With 4 or more transmitters it
    also tries leaving one out, so one bad angle cannot spoil the result.
    Needs 3 transmitters (2 if fixed_heading is set). Returns a dict or None."""
    n = len(meas)
    if n < (3 if fixed_heading is None else 2):
        return None
    ang = [relative_angles(m.dphi_deg, m.freq, spacing, cal) for m in meas]
    fb = np.radians([[a[0], a[1]] for a in ang])                         # (n, 2)
    # An angle error is a phase error / slope; the slope vanishes at +/-90.
    kd = np.array([2 * np.pi * m.freq / C_LIGHT * spacing for m in meas])
    slope = np.maximum(np.abs(np.cos(fb[:, 0] - math.radians(cal.mount_deg))), 0.25)
    sig = np.radians([math.hypot(phase_sigma, m.std_deg) for m in meas]) / (kd * slope)

    hs = np.radians(np.arange(0, 360, 1.0) if fixed_heading is None else [float(fixed_heading)])
    picks = np.array([[(c >> i) & 1 for i in range(n)] for c in range(2 ** n)])
    rel = fb[np.arange(n), picks]                                        # (C, n)
    use = [np.ones(n)]
    if n >= (4 if fixed_heading is None else 3):
        use += [1 - np.eye(n)[i] for i in range(n)]
    use = np.array(use)[None, None]                                      # (1, 1, U, n)
    b = (hs[:, None, None] + rel[None])[:, :, None, :]                   # (H, C, 1, n)
    nx, ny = np.cos(b), -np.sin(b)                                       # normals of the lines
    sx, sy = np.array([m.x for m in meas]), np.array([m.y for m in meas])
    off = nx * sx + ny * sy
    r = np.ones(np.broadcast_shapes(b.shape, use.shape)) * 2.0
    for _ in range(3):                                                   # weights need the distances
        w = use / (sig * np.maximum(r, 0.3)) ** 2
        a11, a22, a12 = (w * nx * nx).sum(-1), (w * ny * ny).sum(-1), (w * nx * ny).sum(-1)
        c1, c2 = (w * nx * off).sum(-1), (w * ny * off).sum(-1)
        det = a11 * a22 - a12 ** 2
        parallel = det < 1e-6 * (a11 + a22) ** 2                         # lines never meet
        det = np.where(parallel, 1.0, det)
        x = np.where(parallel, 1e6, (a22 * c1 - a12 * c2) / det)
        y = np.where(parallel, 1e6, (a11 * c2 - a12 * c1) / det)
        dx, dy = sx - x[..., None], sy - y[..., None]
        r = np.hypot(dx, dy)
    err = wrap(np.arctan2(dx, dy) - b)
    cost = -np.log(0.95 * np.exp(-(err / sig) ** 2 / 2) + 0.05).sum(-1)
    xmin, xmax, ymin, ymax = bounds
    cost = np.where((x >= xmin) & (x <= xmax) & (y >= ymin) & (y <= ymax), cost, np.inf)

    # Best solution, then clearly different places that fit nearly as well.
    out = []
    for i in np.argsort(cost, axis=None)[:3000]:
        h, c, u = np.unravel_index(i, cost.shape)
        if not np.isfinite(cost[h, c, u]) or (out and cost[h, c, u] > out[0]["cost"] + 1.0):
            break
        px, py = float(x[h, c, u]), float(y[h, c, u])
        if all(math.hypot(px - o["x"], py - o["y"]) > 0.6 for o in out):
            out.append({"x": px, "y": py, "heading": float(np.degrees(hs[h]) % 360),
                        "cost": float(cost[h, c, u]), "err": np.degrees(err[h, c, u])})
        if len(out) == 4:
            break
    if not out:
        return None
    best = out[0]
    return {"x": best["x"], "y": best["y"], "heading": best["heading"], "n_tx": n,
            "angle_errors_deg": {m.name: float(e) for m, e in zip(meas, best["err"])},
            "rms_angle_deg": float(np.sqrt(np.mean(best["err"] ** 2))),
            "alternatives": len(out),
            "alternative_poses": [{k: o[k] for k in ("x", "y", "heading")} for o in out[1:]]}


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
