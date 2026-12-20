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
front from back. With 3 transmitters there are usually a few poses that fit
the phases exactly (3 transmitters = 3 equations for x, y and heading), so
the phases alone cannot tell them apart. Two things break the tie:
  - received power: a weak free-space model (level falls 20 dB per decade
    of distance from the level recorded at calibration, +/- level_sigma dB);
  - continuity: the pose closest to the previous estimate is preferred.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict

import numpy as np

C_LIGHT = 299_792_458.0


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


def _level_terms(meas, cal):
    """(index, measured level, reference level, reference distance) for the
    transmitters that have a level and a calibrated reference."""
    out = []
    for i, m in enumerate(meas):
        ref = cal.ref_levels.get(m.name)
        if m.level_db is not None and ref:
            out.append((i, m.level_db, ref[0], max(ref[1], 0.2)))
    return out


def _level_cost(dist, terms, sigma):
    """dist: (..., K) distances. Returns (...) cost."""
    c = 0.0
    for i, lev, ref, rd in terms:
        pred = ref - 20 * np.log10(np.maximum(dist[..., i], 0.2) / rd)
        c = c + (lev - pred) ** 2 / (2 * sigma ** 2)
    return c


def _cost(x, y, heading, meas, spacing, cal, w, terms=(), level_sigma=6.0):
    r = wrap(np.radians([m.dphi_deg for m in meas]) - predict(x, y, heading, meas, spacing, cal))
    c = float(np.sum(w * (1 - np.cos(r))))
    if terms:
        d = np.array([math.hypot(m.x - x, m.y - y) for m in meas])
        c += float(_level_cost(d, terms, level_sigma))
    return c


def _nelder_mead(f, x0, steps, iters=120):
    n = len(x0)
    pts = [np.array(x0, float)] + [np.array(x0, float) + np.eye(n)[i] * steps[i] for i in range(n)]
    vals = [f(p) for p in pts]
    for _ in range(iters):
        order = np.argsort(vals)
        pts = [pts[i] for i in order]
        vals = [vals[i] for i in order]
        centroid = np.mean(pts[:-1], axis=0)
        xr = centroid + (centroid - pts[-1])
        fr = f(xr)
        if fr < vals[0]:
            xe = centroid + 2 * (centroid - pts[-1])
            fe = f(xe)
            pts[-1], vals[-1] = (xe, fe) if fe < fr else (xr, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = xr, fr
        else:
            xc = centroid + 0.5 * (pts[-1] - centroid)
            fcv = f(xc)
            if fcv < vals[-1]:
                pts[-1], vals[-1] = xc, fcv
            else:
                pts = [pts[0] + 0.5 * (p - pts[0]) for p in pts]
                vals = [f(p) for p in pts]
    i = int(np.argmin(vals))
    return pts[i], vals[i]


class PoseSolver:
    """Grid search over the room, local refinement, continuity with the
    previous estimate."""

    def __init__(self):
        self.prev = None              # (x, y, heading, t)

    def reset(self):
        self.prev = None

    def solve(self, meas, bounds, spacing, cal: Calibration, t, prior_xy=None,
              level_sigma=6.0, fixed_heading=None):
        """meas: list of Measurement (>= 2). bounds: (xmin, xmax, ymin, ymax).
        fixed_heading: if set (degrees), only x and y are solved for.
        Returns a dict or None."""
        if len(meas) < 2:
            return None
        sig = np.radians([max(m.std_deg, 3.0) for m in meas])
        w = 1.0 / sig ** 2
        mvec = np.radians([m.dphi_deg for m in meas])
        xmin, xmax, ymin, ymax = bounds
        area = (xmax - xmin) * (ymax - ymin)
        step = max(0.08, math.sqrt(area / 6000))
        xs = np.arange(xmin, xmax + 1e-9, step)
        ys = np.arange(ymin, ymax + 1e-9, step)
        gx, gy = np.meshgrid(xs, ys)
        P = np.stack([gx.ravel(), gy.ravel()], axis=1)                  # (Np, 2)
        H = (np.arange(0, 360, 5.0) if fixed_heading is None
             else np.array([float(fixed_heading)]))                    # (Nh,)
        S = np.array([[m.x, m.y] for m in meas])                       # (K, 2)
        kk = np.array([2 * np.pi * m.freq / C_LIGHT for m in meas])    # (K,)

        V = S[None, :, :] - P[:, None, :]                              # (Np, K, 2)
        dist = np.linalg.norm(V, axis=2)
        Uhat = V / (dist[..., None] + 1e-9)
        too_close = (dist < 0.15).any(axis=1)
        Ub = unit(baseline_bearing(H, cal))                            # (Nh, 2)
        cosang = np.einsum("pkd,hd->phk", Uhat, Ub)                    # (Np, Nh, K)
        pred = np.radians(cal.phase_offset_deg) + kk * spacing * cosang
        J = np.sum(w * (1 - np.cos(mvec - pred)), axis=2)              # (Np, Nh)
        terms = _level_terms(meas, cal) if level_sigma else []
        if terms:
            J = J + _level_cost(dist, terms, level_sigma)[:, None]
        J[too_close] = np.inf

        # Distinct local minima: best cells with non-maximum suppression.
        flat = np.argsort(J, axis=None)[:4000]
        cands = []
        for idx in flat:
            pi, hi = np.unravel_index(idx, J.shape)
            x, y, h = P[pi, 0], P[pi, 1], H[hi]
            if any(math.hypot(x - c[0], y - c[1]) < 0.5 and
                   abs((h - c[2] + 180) % 360 - 180) < 30 for c in cands):
                continue
            cands.append((x, y, h))
            if len(cands) >= 8:
                break

        # Continuity prior.
        if self.prev is not None:
            px, py, ph, pt = self.prev
            dt = max(0.0, t - pt)
            sp, sh = 0.5 + 1.5 * dt, 30.0 + 90.0 * dt
            prior = lambda x, y, h: ((x - px) ** 2 + (y - py) ** 2) / (2 * sp ** 2) + \
                ((h - ph + 180) % 360 - 180) ** 2 / (2 * sh ** 2)
        elif prior_xy is not None:
            prior = lambda x, y, h: ((x - prior_xy[0]) ** 2 + (y - prior_xy[1]) ** 2) / (2 * 3.0 ** 2)
        else:
            prior = lambda x, y, h: 0.0

        refined = []
        for x0, y0, h0 in cands:
            if fixed_heading is None:
                f = lambda v: _cost(v[0], v[1], v[2], meas, spacing, cal, w, terms, level_sigma)
                v, j = _nelder_mead(f, [x0, y0, h0], [step / 2, step / 2, 3.0])
                refined.append((v[0], v[1], v[2] % 360, j))
            else:
                f = lambda v: _cost(v[0], v[1], h0, meas, spacing, cal, w, terms, level_sigma)
                v, j = _nelder_mead(f, [x0, y0], [step / 2, step / 2])
                refined.append((v[0], v[1], h0 % 360, j))
        if not refined:
            return None
        best_fit = min(r[3] for r in refined)
        # Poses that fit about as well as the best (within ~2 sigma overall).
        plausible = [r for r in refined if r[3] <= best_fit + 2.0]
        x, y, h, j = min(plausible, key=lambda r: r[3] + prior(r[0], r[1], r[2]))
        self.prev = (x, y, h, t)

        resid = np.degrees(wrap(mvec - predict(x, y, h, meas, spacing, cal)))
        # Other poses that fit about as well, more than 0.5 m from the chosen one.
        alts = []
        for r in sorted(plausible, key=lambda r: r[3]):
            if math.hypot(r[0] - x, r[1] - y) <= 0.5:
                continue
            if any(math.hypot(r[0] - a[0], r[1] - a[1]) <= 0.5 for a in alts):
                continue
            alts.append(r)
        return {"x": float(x), "y": float(y), "heading": float(h), "t": t,
                "cost": float(j), "rms_deg": float(np.sqrt(np.mean(resid ** 2))),
                "residuals_deg": {m.name: float(r) for m, r in zip(meas, resid)},
                "alternatives": 1 + len(alts), "n_tx": len(meas),
                "alternative_poses": [{"x": float(a[0]), "y": float(a[1]),
                                       "heading": float(a[2]), "cost": float(a[3])} for a in alts]}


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
                       {m.name: float(np.degrees(v)) for m, v in zip(meas, r)}, levels, True)
