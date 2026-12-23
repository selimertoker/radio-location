# radio-location

Find your position and heading indoors with two RTL-SDR dongles and a few cheap
CC1101 transmitters at known places.

The two dongles' antennas sit on your laptop. Every transmitter's signal arrives
at the two antennas with a slightly different phase, which depends on where the
transmitter is relative to you. A **sync transmitter** between the antennas
corrects for the dongles' independent clocks. With three or more transmitters
on the map, the GUI works out where you are and which way you face.

![GUI](docs/gui.png)

## Hardware

| Part | Notes |
|---|---|
| 2 × RTL-SDR | e.g. RTL-SDR Blog V3/V4. Fixed gain, **never `-g 0`** (auto) |
| 2 antennas on the laptop | **≤ 17 cm apart** (half a wavelength at 869 MHz), else directions become ambiguous |
| 1 × CC1101 + ESP32/Arduino (or an ADALM-Pluto) as **sync** | midway between the two antennas |
| 4 × CC1101 + ESP32/Arduino as **targets** | at fixed places in the room (3 is the minimum) |

**ADALM-Pluto as the sync**: instead of a CC1101, an ADALM-Pluto can be the sync
transmitter: `python pluto_sync.py` (pyadi-iio). It sends the same 513-bit PN9 on-off
keyed pattern from its cyclic buffer; see `python pluto_sync.py --help` for power and
frequency correction. Start with `--gain -40` and raise it until the receiver shows the
sync clearly without clipping. The receiver prints the sync's repeat period at start:
it should be 51.3 ms (a shorter one can give steady but wrong phases, and is reported). `--cw` turns it into a plain-carrier target instead.

Firmware: [`firmware/cc1101_beacon`](firmware/cc1101_beacon) (ESP32) and
[`firmware/cc1101_beacon_avr`](firmware/cc1101_beacon_avr) (Uno / Nano / Mini / Pro Mini,
wiring and 3.3 V level-shifting notes inside). Set `ROLE_SYNC` and `TX_FREQ_HZ` per board.

Frequency plan (EU 869.7–870.0 MHz, continuous transmission ≤ 5 mW allowed;
check your local rules):

| Role | Frequency | Offset |
|---|---|---|
| sync | 869.850 MHz | 0 |
| target | 869.730 MHz | −120 kHz |
| target | 869.780 MHz | −70 kHz |
| target | 869.920 MHz | +70 kHz |
| target | 869.970 MHz | +120 kHz |

The plan is symmetric around the sync, so the intermodulation product
2·sync − target of each target lands on the mirrored target's slot. That only
matters if the receiver is overloaded: keep the gain moderate (the GUI flags
lines that look like intermodulation ghosts).

## Install

```sh
pip install -r requirements.txt     # numpy, pyrtlsdr (+ librtlsdr from your package manager)
```

## Run the GUI

```sh
python locator.py --demo                        # no radio: simulated walk, try everything
python locator.py --gain 29.7                   # live with two dongles
python locator.py --files 0.iq 1.iq             # replay rtl_sdr recordings (looped, real time)
```

Then open <http://localhost:8080>. Add `--host 0.0.0.0` to open it from another device.
All options of `dual_sdr_phase.py` (`--gain`, `--offsets`, `--sync-baud`, …) work here too.

### Using it

1. **Room**: set the room size in *Settings*. North is up on the map.
2. **Transmitters**: drag each one to where it really is; set its frequency.
   Add **markers** (doors, desks…) as references. Double-click anything to rename it,
   select it and press *Del* to delete it. Hover over or drag any object (or hover over
   *you*) to see the distance and bearing to everything else.
3. **Calibrate**: drag **me** to where you stand, hold the laptop facing **north (up on
   the map)**, press **Calibrate** and stand still until the 6 s countdown ends. This measures
   the sync's phase offset, the antennas' mounting angle and which side dongle 0's antenna is on.
4. Walk around. Each transmitter's phase is averaged over the last 1.5 s (*Average phases
   over*) and the bold compass is the position worked out from those averages. Small fading
   dots use only the latest phases. Other positions that fit nearly as well are drawn faintly
   as dashed "also fits" rings. Each transmitter has a **confidence**: high only if its phase
   is steady *and* agrees with the position (a reflected signal can be steady but wrong).
5. **Angle graphs**: each transmitter has a graph of its angle from straight ahead (left −,
   right +; the mirrored angle behind you looks the same). Dots are the last 5 s of
   measurements (red rings: phase out of range), the curve is the fitted Gaussian and the blue
   triangle is the angle expected at your calculated position. Click a graph to zoom in.
6. **Position from** (Settings): *phases + power* or *angles only*. The other method's position
   is drawn in yellow for comparison.
7. **Record**: saves the raw samples of both dongles for the chosen number of seconds while
   everything keeps running (8.2 MB per second in total). The folder is named like
   `/tmp/radio-location_2026-12-24_18-30-05_869.600MHz_2.048Msps_6s` and holds `0.iq`, `1.iq`
   (same format as `rtl_sdr`) and `info.json` (gain, map, settings, calibration). Most systems
   empty `/tmp` on restart, so copy recordings you want to keep.

If the estimate jumps to a wrong place, drag **me** roughly to where you are: the solver
restarts from there.

## How it works

* `dual_sdr_phase.py` – the receiver. Finds the sync by its PN9 keying, aligns the two
  dongles' sample streams to a fraction of a sample using the sync's sidebands, and
  measures each target's phase difference between antenna A (dongle 0) and B (dongle 1).
  Can also be run on its own and prints the phases. It is multithreaded: each dongle
  streams in its own thread, a reader thread prepares aligned blocks, the processing
  loop runs the two dongles' FFTs on a small thread pool (`--threads`, 1 = single
  thread) and a reporter thread hands results to the printer or the GUI, so a slow
  consumer never holds up the measurement. One 32 ms block takes ~10 ms to process.
* `solver.py` – position and heading. Fits each transmitter's recent phases with a wrapped
  Gaussian (mean and spread), then searches a grid of (x, y, heading) for the pose whose
  predicted phases (`2π/λ · (|s−B| − |s−A|) + offset`) and powers match best. Phases are
  trusted to ±25° (*Phase trust σ*) plus their spread, because reflections shift them by
  tens of degrees, and places near the previous position are preferred.
  `triangulate()` is the second method: angles only, no power and no previous position. Each
  angle gives a line through its transmitter; for every heading and front/back choice it
  finds the point closest to all lines and keeps the best. With 4 transmitters and exact
  angles the answer is the true position, but it reacts more strongly to wrong angles.
* `locator.py` – web server: runs the receiver and solver, stores the map and
  calibration in `layout.json`, streams results to the page (`web/`).

### Limits worth knowing

* With only **3 transmitters** there are exactly as many measurements as unknowns
  (x, y, heading); use 4. Other poses that still fit are drawn faintly as "also fits".
* **Heading locked** (Settings): if you always face one direction, only x, y are solved for,
  which avoids front/back mix-ups.
* A lower *Phase trust σ* reacts faster but jumps more when there are reflections.
* A pair of antennas cannot tell front from back; the panel shows both possible angles
  for each transmitter.
* Indoors, reflections distort the phases. In recordings from a 4.8 × 2.3 m setup the phases
  were within 20° of the geometry at the calibration spot but up to 130° off elsewhere,
  which moved the estimate by up to ~1.7 m. The GUI warns when the phases fit no position.

## Command-line receiver

```sh
python dual_sdr_phase.py --gain 29.7            # live, prints phases twice a second
python dual_sdr_phase.py --files 0.iq 1.iq      # recordings made with rtl_sdr -f 869600000 -s 2048000 -g 29.7
                                                # (recorded at another -f? add e.g. --fc 869.0)
python dual_sdr_phase.py --simulate             # synthetic IQ data
```
