#!/usr/bin/env python3
"""
pluto_sync.py - use an ADALM-Pluto as the sync transmitter.

Transmits the same signal as the CC1101 sync (firmware/cc1101_beacon, ROLE_SYNC 1):
on-off keying with a 513-bit PN9 pattern at 10 kBaud, with ramped edges to keep
the sidebands low. The receiver recognises the sync by this pattern and uses
its sidebands to measure the timing offset between the two RTL-SDRs.

The waveform (the 51.3 ms pattern, four times) is computed once and played in a
loop from the Pluto's cyclic transmit buffer, so the timing is exact and no
CPU is needed while it runs. The baseband signal sits at 0 Hz with the LO on
the sync frequency, so the Pluto's LO leakage falls on the sync's own carrier.

Put the Pluto's TX antenna midway between the two receiver antennas.

Requirements: pyadi-iio (import adi), libiio.

Examples
    python pluto_sync.py                      # 869.850 MHz, TX gain -40 dB
    python pluto_sync.py --gain -30           # more power (max 0 dB)
    python pluto_sync.py --offset -2500       # correct the Pluto's frequency error, Hz
    python pluto_sync.py --uri ip:192.168.2.1 # a specific Pluto
    python pluto_sync.py --cw --freq 869.920  # plain carrier: use the Pluto as a target
"""

from __future__ import annotations

import argparse
import signal
import sys
import time

import numpy as np

PN_PERIOD_BITS = 513            # repeat length of the CC1101's PN9 test mode


def pn9_bits(period=PN_PERIOD_BITS):
    """PN9 (x^9 + x^5 + 1), extended to the CC1101's 513-bit repeat length."""
    reg, bits = 0x1FF, []
    for _ in range(511):
        bits.append(reg & 1)
        fb = (reg ^ (reg >> 5)) & 1
        reg = (reg >> 1) | (fb << 8)
    return np.array((bits + [1, 0])[:period], float)


def sync_waveform(fs, baud, ramp=0.5):
    """One period of the keyed sync, as a real envelope 0..1 (complex64).
    ramp: edge duration as a fraction of a bit (raised-cosine shaped).
    The smoothing is circular, so the buffer loops without a glitch."""
    spb = fs / baud
    if abs(spb - round(spb)) > 1e-6:
        raise ValueError(f"sample rate {fs:g} must be a whole multiple of the bit rate {baud:g}")
    spb = int(round(spb))
    env = np.repeat(pn9_bits(), spb).astype(float)
    n_ramp = int(round(ramp * spb))
    if n_ramp >= 2:
        h = np.hanning(n_ramp + 2)[1:-1]
        h /= h.sum()
        kernel = np.zeros(len(env))
        kernel[: len(h)] = h
        env = np.real(np.fft.ifft(np.fft.fft(env) * np.fft.fft(kernel)))
        env = np.clip(np.roll(env, -(len(h) // 2)), 0.0, 1.0)
    return env.astype(np.complex64)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--uri", default="ip:192.168.2.1",
                   help="Pluto address, e.g. ip:192.168.2.1 or usb:1.5.5")
    p.add_argument("--freq", type=float, default=869.850, help="carrier frequency, MHz")
    p.add_argument("--offset", type=float, default=0.0,
                   help="added to the frequency to correct the Pluto's crystal error, Hz")
    p.add_argument("--gain", type=float, default=-40.0,
                   help="TX gain, dB (-89.75 .. 0). Start low: the sync is right next to the antennas")
    p.add_argument("--level", type=float, default=0.5,
                   help="digital amplitude, 0..1 of full scale")
    p.add_argument("--baud", type=float, default=10000.0, help="PN9 bit rate")
    p.add_argument("--ramp", type=float, default=0.5,
                   help="edge ramp as a fraction of a bit (0 = hard keying)")
    p.add_argument("--rate", type=float, default=1e6,
                   help="Pluto sample rate, S/s (a whole multiple of --baud)")
    p.add_argument("--cw", action="store_true", help="plain carrier instead of the sync pattern")
    args = p.parse_args()

    if not -89.75 <= args.gain <= 0:
        p.error("--gain must be between -89.75 and 0 dB")
    if not 0 < args.level <= 1:
        p.error("--level must be in (0, 1]")

    if args.cw:
        wave = np.ones(int(args.rate // 1000), np.complex64)         # 1 ms of carrier
    else:
        # The pattern is sent 4 times per buffer. In recordings of the first
        # version (one pattern per buffer) the Pluto only looped the first
        # quarter of the buffer, so the sync repeated every 12.8 ms instead of
        # 51.3 ms. This way the first quarter is a complete pattern.
        wave = np.tile(sync_waveform(args.rate, args.baud, args.ramp), 4)
    iq = wave * (args.level * 2 ** 14)                               # Pluto full scale = 2^14

    import adi

    sdr = adi.Pluto(args.uri)
    sdr.sample_rate = int(args.rate)
    sdr.tx_rf_bandwidth = int(max(args.rate, 200e3))
    sdr.tx_lo = int(round(args.freq * 1e6 + args.offset))
    sdr.tx_hardwaregain_chan0 = args.gain
    sdr.tx_enabled_channels = [0]
    sdr.tx_cyclic_buffer = True

    stop = {"now": False}

    def on_signal(*_):
        stop["now"] = True
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    sdr.tx(iq)
    what = "plain carrier" if args.cw else (
        f"sync: PN9 on-off keying, {PN_PERIOD_BITS} bits at {args.baud:g} baud "
        f"(repeats every {PN_PERIOD_BITS / args.baud * 1e3:.2f} ms), ramp {args.ramp:g} bit")
    print(f"Pluto transmitting at {sdr.tx_lo / 1e6:.6f} MHz, gain {sdr.tx_hardwaregain_chan0} dB, "
          f"{sdr.sample_rate / 1e6:g} MS/s\n  {what}\nCtrl-C to stop.")
    if not args.cw and abs(args.baud - 9992.6) > 50:
        print(f"  (receiver: add --sync-baud {args.baud:g} if the sync is not found)")
    try:
        while not stop["now"]:
            time.sleep(0.2)
    finally:
        # The cyclic buffer keeps transmitting until it is destroyed.
        sdr.tx_destroy_buffer()
        print("Stopped transmitting.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
