#!/usr/bin/env python3
"""
locator.py - web GUI for radio-location.

Runs the two-RTL-SDR phase measurement (dual_sdr_phase.py), works out your
position and heading from the transmitters you place on the map (solver.py)
and serves the map at http://localhost:8080.

Sources
    (default)              live, two RTL-SDR dongles
    --files 0.iq 1.iq      replay rtl_sdr recordings in real time (looping)
    --demo                 no radio at all: a simulated person walks around
                           your layout (try calibration and the GUI anywhere)

All receiver options of dual_sdr_phase.py work here too (--gain, --offsets,
--sync-baud, ...). The map, names and calibration are saved in layout.json.

Examples
    python locator.py --demo
    python locator.py --gain 29.7
    python locator.py --files captures/0.iq captures/1.iq
"""

from __future__ import annotations

import json
import math
import os
import queue
import random
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

import dual_sdr_phase as dsp
from recorder import Recording
from solver import (CAL_VERSION, Calibration, Measurement, PoseSolver, angle_curve, average_phases,
                    calibrate, confidence, predict,
                    relative_angles, triangulate, bearing_of)

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
SLOT_TOL_KHZ = 15.0
DOT_SECONDS = 5.0                # angle measurements shown in the panel's graphs
CALIBRATION_SECONDS = 6.0        # measurements averaged by the Calibrate button


def default_layout():
    w, h = 8.0, 6.0
    return {
        "room": {"width": w, "height": h},
        "settings": {
            "antenna_spacing_cm": 14.0,
            "sync_mhz": 869.850,
            "average_seconds": 1.5,
            "averaging": "phases",
            "trace_seconds": 20.0,
            "heading_locked": False,
            "locked_heading_deg": 0.0,
            "level_sigma_db": 8.0,
            "phase_sigma_deg": 25.0,
            "method": "phases",          # bold position: "phases" or "angles"
            "record_seconds": 6.0,
            "show_other": True,          # draw the other method's position too
        },
        "objects": [
            {"id": "me", "type": "laptop", "name": "me", "x": w / 2, "y": h / 2},
            {"id": "tx1", "type": "transmitter", "name": "transmitter 1",
             "x": 0.5, "y": h - 0.5, "freq_mhz": 869.730},
            {"id": "tx2", "type": "transmitter", "name": "transmitter 2",
             "x": w - 0.5, "y": h - 0.5, "freq_mhz": 869.780},
            {"id": "tx3", "type": "transmitter", "name": "transmitter 3",
             "x": w - 0.5, "y": 0.5, "freq_mhz": 869.920},
            {"id": "tx4", "type": "transmitter", "name": "transmitter 4",
             "x": 0.5, "y": 0.5, "freq_mhz": 869.970},
            {"id": "door1", "type": "marker", "name": "door 1", "x": 0.0, "y": h / 2},
        ],
        "calibration": None,
        "plan": PLAN_VERSION,
    }


# Frequency plans: layouts saved with an older plan are moved to the current
# one once (names, positions and other objects are kept).
PLAN_VERSION = 2
OLD_PLAN_1 = {"sync": 869.830, "map": {869.730: 869.730, 869.905: 869.920, 869.955: 869.970}}


def migrate_layout(lay):
    """Returns a list of changes made (empty if the layout was current)."""
    changes = []
    if lay.get("plan", 1) >= PLAN_VERSION:
        return changes
    st = lay["settings"]
    if abs(st.get("sync_mhz", 0) - OLD_PLAN_1["sync"]) < 1e-6:
        st["sync_mhz"] = 869.850
        changes.append("sync 869.830 -> 869.850 MHz")
    txs = [o for o in lay["objects"] if o["type"] == "transmitter"]
    for o in txs:
        for old, new in OLD_PLAN_1["map"].items():
            if abs(o.get("freq_mhz", 0) - old) < 1e-6 and old != new:
                o["freq_mhz"] = new
                changes.append(f"{o['name']}: {old:.3f} -> {new:.3f} MHz")
    used = {round(o.get("freq_mhz", 0), 3) for o in txs}
    w, h = lay["room"]["width"], lay["room"]["height"]
    spots = [(0.5, 0.5), (w - 0.5, 0.5), (0.5, h - 0.5), (w - 0.5, h - 0.5)]
    for f in (869.730, 869.780, 869.920, 869.970):
        if len(txs) >= 4:
            break
        if round(f, 3) in used:
            continue
        x, y = spots[len(txs) % 4]
        o = {"id": f"tx-{int(f * 1000) % 1000}", "type": "transmitter",
             "name": f"transmitter {len(txs) + 1}", "x": x, "y": y, "freq_mhz": f}
        lay["objects"].append(o)
        txs.append(o)
        changes.append(f"added {o['name']} at {f:.3f} MHz (drag it to its real place)")
    if changes and lay.get("calibration"):
        lay["calibration"] = None
        changes.append("calibration cleared (recalibrate with the new transmitters)")
    lay["plan"] = PLAN_VERSION
    return changes


def _json_default(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    raise TypeError(f"{type(o).__name__} is not JSON serializable")


def to_json(data):
    return json.dumps(data, default=_json_default)


# --------------------------------------------------------------------------
# Demo source: simulated measurements from the current layout
# --------------------------------------------------------------------------
class DemoSource:
    """Generates receiver reports for a simulated person. Standing still at
    the 'me' marker facing north until walking is switched on (so you can
    try calibration), then walking a loop through the room."""

    TRUE_CAL = Calibration(41.0, 3.0, True, valid=True)

    def __init__(self, app, period=0.25):
        self.app, self.period = app, period
        self.walking = False
        self.truth = None
        self.walk_t = 0.0
        self.bias = {}

    def run(self, stop):
        self.app.set_status("Demo: simulated measurements")
        t = 0.0
        while not stop.is_set():
            time.sleep(self.period)
            t += self.period
            self.app.handle_report(self.make_report(t))

    def make_report(self, t):
        lay = self.app.get_layout()
        room, st = lay["room"], lay["settings"]
        objs = lay["objects"]
        me = next(o for o in objs if o["type"] == "laptop")
        if self.walking:
            self.walk_t += self.period
            w, h, u = room["width"], room["height"], self.walk_t
            x = w / 2 + 0.33 * w * math.cos(u / 7)
            y = h / 2 + 0.30 * h * math.sin(u / 4.5)
            vx = -0.33 * w / 7 * math.sin(u / 7)
            vy = 0.30 * h / 4.5 * math.cos(u / 4.5)
            hd = 0.0 if st["heading_locked"] else bearing_of(vx, vy)
            if st["heading_locked"]:
                hd = st["locked_heading_deg"]
        else:
            x, y, hd = me["x"], me["y"], 0.0
        self.truth = {"x": x, "y": y, "heading": hd}
        spacing = st["antenna_spacing_cm"] / 100
        targets = []
        for o in objs:
            if o["type"] != "transmitter":
                continue
            f = o["freq_mhz"] * 1e6
            m = Measurement(o["id"], o["x"], o["y"], f, 0.0)
            ph = math.degrees(float(predict(x, y, hd, [m], spacing, self.TRUE_CAL)[0]))
            ph += random.gauss(0, 3.0)
            ph = (ph + 180) % 360 - 180
            b = self.bias.setdefault(o["id"], random.gauss(0, 3))
            r = max(math.hypot(o["x"] - x, o["y"] - y), 0.2)
            lev = 62 - 20 * math.log10(r) + b + random.gauss(0, 2)
            targets.append({"offset_khz": round((o["freq_mhz"] - st["sync_mhz"]) * 1000),
                            "seen": 8, "of": 8, "present": True, "freq": f,
                            "level_db": lev, "power_db": lev - 100,
                            "dphi_deg": ph, "std_deg": 3.0, "ghost": False})
        return {"t": t, "blocks": 8, "dropped": 0, "realigns": 0, "sync_ok": True,
                "clipping": False, "targets": targets,
                "sync": {"freq": st["sync_mhz"] * 1e6, "level_db": 75.0,
                         "lo_offset_hz": 0.0, "delay_samples": 0.0}}


# --------------------------------------------------------------------------
# Application state
# --------------------------------------------------------------------------
class App:
    def __init__(self, layout_path, mode):
        self.lock = threading.RLock()
        self.layout_path = layout_path
        self.mode = mode
        self.layout = self._load()
        self.solver = PoseSolver()
        self.reports = deque()            # (wall time, summary)
        self.estimates = deque()          # instant estimates
        self.live = {}
        self.status = "Starting"
        self.clients = []
        self.demo = None
        self.receiver = None              # {streams, fc, fs, gain} once running
        self.recording = None

    # -- layout -------------------------------------------------------------
    def _load(self):
        lay = default_layout()
        if os.path.exists(self.layout_path):
            try:
                with open(self.layout_path) as f:
                    saved = json.load(f)
                lay.update({k: v for k, v in saved.items() if k != "settings"})
                lay["settings"].update(saved.get("settings", {}))
                lay["plan"] = saved.get("plan", 1)
                old = saved.get("settings", {})
                if "averaging" not in old and old.get("average_seconds") == 3.0:
                    lay["settings"]["average_seconds"] = 1.5   # old default, averaged positions
                changes = migrate_layout(lay)
                if changes:
                    print("Updated the saved layout to the new frequency plan:\n  " +
                          "\n  ".join(changes))
                    self.layout = lay
                    self._save()
            except Exception as exc:
                print(f"Could not read {self.layout_path}: {exc}; using defaults")
        cal = lay.get("calibration")
        if cal and cal.get("version", 1) < CAL_VERSION:
            lay["calibration"] = None
            print("The saved calibration is from an older version - please calibrate again.")
        if not any(o["type"] == "laptop" for o in lay["objects"]):
            lay["objects"].insert(0, default_layout()["objects"][0])
        return lay

    def _save(self):
        tmp = self.layout_path + ".tmp"
        with open(tmp, "w") as f:
            f.write(json.dumps(json.loads(to_json(self.layout)), indent=2))
        os.replace(tmp, self.layout_path)

    def get_layout(self):
        with self.lock:
            return json.loads(to_json(self.layout))

    def set_layout(self, new, origin=None):
        with self.lock:
            old_me = next(o for o in self.layout["objects"] if o["type"] == "laptop")
            cal = self.layout.get("calibration")
            new["calibration"] = cal                     # only /api/calibrate changes it
            new["plan"] = PLAN_VERSION
            self.layout = new
            me = next((o for o in new["objects"] if o["type"] == "laptop"), None)
            if me is None:
                new["objects"].insert(0, dict(old_me))
            elif (me["x"], me["y"]) != (old_me["x"], old_me["y"]):
                self.solver.reset()                      # re-anchor on the new spot
            self._save()
        self.broadcast("layout", {"layout": self.get_layout(), "origin": origin})

    def calibration(self):
        return Calibration.from_dict(self.layout.get("calibration"))

    # -- measurements ---------------------------------------------------------
    def set_status(self, text):
        with self.lock:
            self.status = text
        print(text)

    def _matches(self, summary):
        """[(transmitter object, target dict)] for targets on the map."""
        st = self.layout["settings"]
        out = []
        for o in self.layout["objects"]:
            if o["type"] != "transmitter":
                continue
            slot = (o["freq_mhz"] - st["sync_mhz"]) * 1000
            best = min(summary.get("targets", []), key=lambda t: abs(t["offset_khz"] - slot),
                       default=None)
            if best is not None and abs(best["offset_khz"] - slot) <= SLOT_TOL_KHZ:
                out.append((o, best))
            else:
                out.append((o, None))
        return out

    def _measurements(self, summaries):
        """Measurements averaged over one or more reports."""
        per = {}
        for s in summaries:
            for o, tg in self._matches(s):
                if tg and tg.get("present"):
                    per.setdefault(o["id"], (o, []))[1].append(tg)
        meas = []
        for oid, (o, tgs) in per.items():
            mean, std = average_phases([t["dphi_deg"] for t in tgs], [t["std_deg"] for t in tgs])
            meas.append(Measurement(oid, o["x"], o["y"], float(np.mean([t["freq"] for t in tgs])),
                                    mean, std, float(np.mean([t["power_db"] for t in tgs]))))
        return meas

    def handle_report(self, summary):
        try:
            self._handle_report(summary)
        except Exception:
            traceback.print_exc()

    def _handle_report(self, summary):
        now = time.time()
        with self.lock:
            st = self.layout["settings"]
            self.reports.append((now, summary))
            while self.reports and now - self.reports[0][0] > 15:
                self.reports.popleft()
            cal = self.calibration()
            spacing = st["antenna_spacing_cm"] / 100
            window = [s for t, s in self.reports if now - t <= st["average_seconds"]] or [summary]
            meas = self._measurements(window)          # phases averaged per transmitter
            now_meas = self._measurements([summary])
            room = self.layout["room"]
            bounds = (-0.5, room["width"] + 0.5, -0.5, room["height"] + 0.5)
            me = next(o for o in self.layout["objects"] if o["type"] == "laptop")
            opts = dict(level_sigma=st["level_sigma_db"], phase_sigma=st["phase_sigma_deg"],
                        fixed_heading=st["locked_heading_deg"] if st["heading_locked"] else None)
            # Bold position: from the averaged phases. Fading dots: from the
            # latest phases alone, near the bold position.
            avg = est = other = None
            by_phase = by_angle = None
            tri = dict(fixed_heading=opts["fixed_heading"], phase_sigma=opts["phase_sigma"])
            if len(meas) >= 2:
                start = None if self.solver.prev else (me["x"], me["y"])
                by_phase = self.solver.solve(meas, bounds, spacing, cal, now, prior_xy=start, **opts)
                by_angle = self._angle_pose(meas, bounds, spacing, cal, now, tri)
            if st["method"] == "angles":
                avg, other = by_angle, by_phase
                est = self._angle_pose(now_meas, bounds, spacing, cal, now, tri) if avg else None
            else:
                avg, other = by_phase, by_angle
                if avg and len(now_meas) >= 2:
                    est = PoseSolver().solve(now_meas, bounds, spacing, cal, now,
                                             prior_xy=(avg["x"], avg["y"]), **opts)
            if est:
                est["alternative_poses"] = avg["alternative_poses"]
                self.estimates.append(est)
            while self.estimates and now - self.estimates[0]["t"] > st["trace_seconds"]:
                self.estimates.popleft()
            by_id = {m.name: m for m in meas}
            conf = {}
            if avg:
                avg["n"] = len(window)
                conf = {k: confidence(r, by_id[k].std_deg, st["phase_sigma_deg"])
                        for k, r in avg["residuals_deg"].items()}
                avg["confidence"] = sum(conf.values()) / len(conf)

            dots = self._angle_dots(now, spacing, cal)
            rows = []
            for o, tg in self._matches(summary):
                row = {"id": o["id"], "name": o["name"], "nominal_mhz": o["freq_mhz"],
                       "slot_khz": round((o["freq_mhz"] - st["sync_mhz"]) * 1000),
                       "present": bool(tg and tg.get("present")), "dots": dots.get(o["id"], [])}
                if row["present"]:
                    m = by_id[o["id"]]
                    front, back, clipped = relative_angles(m.dphi_deg, m.freq, spacing, cal)
                    row.update(freq=tg["freq"], level_db=tg["level_db"], dphi_deg=m.dphi_deg,
                               std_deg=m.std_deg, confidence=conf.get(o["id"]), ghost=tg.get("ghost", False),
                               rel_front=front, rel_back=back, rel_clipped=clipped,
                               curve=angle_curve(m.dphi_deg, m.std_deg, m.freq, spacing, cal))
                    if avg and o["id"] in avg["residuals_deg"]:
                        row["residual_deg"] = avg["residuals_deg"][o["id"]]
                        row["expected_front"] = relative_angles(
                            m.dphi_deg - row["residual_deg"], m.freq, spacing, cal)[0]
                elif tg:
                    row.update(seen=tg.get("seen"), of=tg.get("of"))
                rows.append(row)

            self.live = {
                "mode": self.mode, "status": self.status, "time": now,
                "sync_ok": summary.get("sync_ok", False), "sync": summary.get("sync"),
                "clipping": summary.get("clipping", False), "targets": rows,
                "sync_repeat_ms": summary.get("sync_repeat_ms"),
                "estimate": est, "average": avg, "method": st["method"],
                "other": ({k: other[k] for k in ("x", "y", "heading")} if other else None),
                "traces": [{"x": e["x"], "y": e["y"], "heading": e["heading"],
                            "age": now - e["t"], "alts": e.get("alternative_poses", [])}
                           for e in self.estimates],
                "calibrated": cal.valid,
                "demo": ({"walking": self.demo.walking, "truth": self.demo.truth}
                         if self.demo else None),
            }
        self.broadcast("state", self.live)

    @staticmethod
    def _angle_pose(meas, bounds, spacing, cal, now, tri):
        """triangulate(), with the phase residuals the rest of the GUI uses."""
        p = triangulate(meas, bounds, spacing, cal, **tri)
        if p:
            pred = predict(p["x"], p["y"], p["heading"], meas, spacing, cal)
            res = {m.name: float((m.dphi_deg - math.degrees(q) + 180) % 360 - 180)
                   for m, q in zip(meas, pred)}
            p.update(t=now, residuals_deg=res,
                     rms_deg=math.sqrt(sum(r * r for r in res.values()) / len(res)))
        return p

    def _angle_dots(self, now, spacing, cal):
        """Recent single measurements per transmitter: [[front angle, age, clipped]]."""
        out = {}
        for t, s in self.reports:
            if now - t > DOT_SECONDS:
                continue
            for o, tg in self._matches(s):
                if tg and tg.get("present"):
                    a, _, clip = relative_angles(tg["dphi_deg"], tg["freq"], spacing, cal)
                    out.setdefault(o["id"], []).append([round(a, 2), round(now - t, 2), clip])
        return out

    # -- calibration ------------------------------------------------------------
    def calibrate(self):
        with self.lock:
            st = self.layout["settings"]
            now = time.time()
            recent = [s for t, s in self.reports if now - t <= CALIBRATION_SECONDS]
            meas = self._measurements(recent)
            if not meas:
                raise ValueError("No transmitters on the map are being received.")
            me = next(o for o in self.layout["objects"] if o["type"] == "laptop")
            cal = calibrate(me["x"], me["y"], meas, st["antenna_spacing_cm"] / 100)
            cal.time = time.strftime("%Y-%m-%d %H:%M:%S")
            names = {o["id"]: o["name"] for o in self.layout["objects"]}
            self.layout["calibration"] = cal.to_dict()
            self._save()
            self.solver.reset()
            self.estimates.clear()
            result = dict(cal.to_dict(), names=names, n_reports=len(recent), n_tx=len(meas))
        self.broadcast("layout", {"layout": self.get_layout(), "origin": None})
        return result

    def clear(self):
        with self.lock:
            self.estimates.clear()
            self.solver.reset()

    # -- recording --------------------------------------------------------------
    def record(self, seconds):
        with self.lock:
            rx = self.receiver
            if rx is None:
                raise ValueError("The demo has no radio samples to record." if self.demo
                                 else f"The receiver is not running ({self.status}).")
            if self.recording is not None:
                raise ValueError("A recording is already running.")
            info = {"source": self.mode, "gain_db": rx["gain"], "layout": self.get_layout()}
            self.recording = Recording(rx["streams"], seconds, rx["fc"], rx["fs"], info,
                                       self._recorded)
            return {"path": self.recording.path, "seconds": seconds}

    def cancel_recording(self):
        with self.lock:
            if self.recording is not None:
                self.recording.cancel()

    def _recorded(self, result):
        with self.lock:
            self.recording = None
        if result["ok"]:
            print(f"Recorded {result['seconds']:g} s to {result['path']}")
        self.broadcast("recorded", result)

    # -- clients ----------------------------------------------------------------
    def snapshot(self):
        with self.lock:
            return {"layout": self.get_layout(), "live": self.live, "mode": self.mode,
                    "status": self.status}

    def subscribe(self):
        q = queue.Queue(maxsize=50)
        with self.lock:
            self.clients.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)

    def broadcast(self, event, data):
        msg = f"event: {event}\ndata: {to_json(data)}\n\n".encode()
        with self.lock:
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass                                     # slow client: skip a frame


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
STATIC = {"/": "index.html", "/index.html": "index.html",
          "/app.js": "app.js", "/style.css": "style.css"}
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8"}


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else to_json(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _body(self):
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in STATIC:
                fn = os.path.join(WEB, STATIC[path])
                with open(fn, "rb") as f:
                    self._send(200, f.read(), TYPES[os.path.splitext(fn)[1]])
            elif path == "/api/state":
                self._send(200, app.snapshot())
            elif path == "/events":
                self._events()
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?")[0]
            try:
                body = self._body()
                if path == "/api/layout":
                    app.set_layout(body["layout"], body.get("client"))
                    self._send(200, {"ok": True})
                elif path == "/api/calibrate":
                    self._send(200, {"ok": True, "calibration": app.calibrate()})
                elif path == "/api/clear":
                    app.clear()
                    self._send(200, {"ok": True})
                elif path == "/api/record":
                    self._send(200, dict(app.record(float(body.get("seconds", 6))), ok=True))
                elif path == "/api/record/cancel":
                    app.cancel_recording()
                    self._send(200, {"ok": True})
                elif path == "/api/demo" and app.demo:
                    app.demo.walking = bool(body.get("walking"))
                    self._send(200, {"ok": True})
                else:
                    self._send(404, {"error": "not found"})
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                traceback.print_exc()
                self._send(500, {"ok": False, "error": str(exc)})

        def _events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = app.subscribe()
            try:
                self.wfile.write(b"retry: 2000\n\n")
                while True:
                    try:
                        msg = q.get(timeout=15)
                    except queue.Empty:
                        msg = b": ping\n\n"
                    self.wfile.write(msg)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.unsubscribe(q)
                self.close_connection = True

    return Handler


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    p = dsp.build_parser()
    p.description = __doc__
    p.add_argument("--demo", action="store_true",
                   help="no radio: simulated person walking around your layout")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--host", default="127.0.0.1",
                   help="0.0.0.0 to allow other devices on your network")
    p.add_argument("--layout", default=os.path.join(HERE, "layout.json"),
                   help="file that stores the map, names and calibration")
    p.set_defaults(avg=8)          # ~4 position updates per second
    args = p.parse_args()

    mode = "demo" if args.demo else "files" if args.files else \
        "simulate" if args.simulate else "live"
    app = App(args.layout, mode)
    stop = threading.Event()

    if args.demo:
        app.demo = DemoSource(app)
        worker = threading.Thread(target=app.demo.run, args=(stop,), daemon=True)
    else:
        fc, fs = args.fc * 1e6, args.fs * 1e6
        offsets_hz = [o * 1e3 for o in args.offsets]
        sync_hint = args.sync * 1e6 - fc if args.sync else None

        def measure():
            try:
                a, b = dsp.make_sources(args, realtime_files=True, loop_files=True)
                app.receiver = {"streams": (a, b), "fc": fc, "fs": fs,
                                "gain": args.gain if mode == "live" else None}
                dsp.run(dsp.Aligner(a, b, fs), fs, fc, args, offsets_hz, sync_hint,
                        on_report=app.handle_report, stop=stop, on_status=app.set_status)
            except Exception as exc:
                traceback.print_exc()
                app.set_status(f"Receiver error: {exc}")
            finally:
                app.receiver = None
        worker = threading.Thread(target=measure, daemon=True)
    worker.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    server.daemon_threads = True
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}"
    print(f"radio-location GUI ({mode}) at {url}  - Ctrl-C to quit")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.shutdown()


if __name__ == "__main__":
    main()
