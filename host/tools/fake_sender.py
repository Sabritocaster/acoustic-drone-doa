"""Send synthetic packets in the ESP32 format, to test the host side without hardware.

A band-limited noise source is simulated in the far field at azimuth --az
(optionally rotating at --rotate deg/s), using the mic geometry from config.yaml.

    python tools/fake_sender.py --seconds 5 --drop 0.01
    python tools/fake_sender.py --port 5015 --rotate 30 --seconds 60
"""

import argparse
import random
import socket
import struct
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from receiver import load_config  # noqa: E402

HEADER = struct.Struct("<IIIHHBBH")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5005)
    ap.add_argument("--fs", type=int, default=16000)
    ap.add_argument("--frames", type=int, default=160)
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--drop", type=float, default=0.0, help="fraction of packets to skip")
    ap.add_argument("--az", type=float, default=0.0, help="source azimuth, deg")
    ap.add_argument("--rotate", type=float, default=0.0, help="deg/s")
    ap.add_argument("--level", type=float, default=3000.0, help="source amplitude (int16 units)")
    ap.add_argument("--noise", type=float, default=30.0, help="independent sensor noise (int16 units)")
    args = ap.parse_args()

    cfg = load_config()
    mics = cfg["array"]["mics"]
    pos = np.array([mics[k] for k in sorted(mics)], float)
    c = float(cfg["array"]["speed_of_sound"])

    fs, F = args.fs, args.frames
    period = F / fs
    n_pkts = int(args.seconds / period)
    rng = np.random.default_rng(0)
    # Source signal: smoothed noise, generated in chunks, kept with margin for delays.
    src = np.zeros(0)
    src_start = -64            # sample index of src[0]
    kernel = np.hanning(5) / np.hanning(5).sum()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    t0 = time.monotonic()
    for seq in range(n_pkts):
        n0 = seq * F
        need_end = n0 + F + 64
        if src_start + len(src) < need_end:
            new = np.convolve(rng.standard_normal(fs), kernel, mode="same")
            src = np.concatenate([src, new])
        if n0 - src_start > 2 * fs:        # drop old samples
            cut = n0 - src_start - fs
            src, src_start = src[cut:], src_start + cut

        n = n0 + np.arange(F)
        az = np.radians(args.az + args.rotate * n / fs)
        u = np.stack([np.sin(az), np.cos(az), np.zeros_like(az)], axis=1)    # (F, 3)
        delay = -(u @ pos.T) / c * fs                                          # (F, M) samples
        data = np.empty((F, len(pos)))
        for m in range(len(pos)):
            tpos = n - delay[:, m] - src_start
            i = np.floor(tpos).astype(int)
            fr = tpos - i
            data[:, m] = (1 - fr) * src[i] + fr * src[i + 1]
        data = data * args.level + args.noise * rng.standard_normal(data.shape)
        data = np.clip(data, -32768, 32767).astype("<i2")

        if random.random() >= args.drop:
            hdr = HEADER.pack(0xD0A0A001, seq, int(seq * period * 1e6) & 0xFFFFFFFF,
                              fs, F, len(pos), 16, 0)
            sock.sendto(hdr + data.tobytes(), (args.host, args.port))
        delay_s = t0 + (seq + 1) * period - time.monotonic()
        if delay_s > 0:
            time.sleep(delay_s)


if __name__ == "__main__":
    main()
