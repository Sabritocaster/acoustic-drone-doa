"""Per-channel health check of a recording.

    python tools/inspect_wav.py ../recordings/<file>.wav [--start 30 --end 60]

Prints DC, RMS, sub-50 Hz level, peak, clipping, the share of energy in the speech/drone band and
the inter-channel correlation (200 Hz - 4 kHz). Real mics close together hearing
the same sound correlate strongly; a channel with ~0 correlation to all others
is not hearing the room (dead mic, wiring, or a non-driving SD line).
"""

import argparse
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, correlate, sosfiltfilt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("wav", type=Path)
    ap.add_argument("--start", type=float, default=0.0, help="seconds")
    ap.add_argument("--end", type=float, default=None, help="seconds")
    args = ap.parse_args()

    x, fs = sf.read(args.wav, dtype="int16", always_2d=True)
    a = int(args.start * fs)
    b = int(args.end * fs) if args.end else len(x)
    x = x[a:b].astype(np.float64)
    if len(x) < fs // 10:
        sys.exit("segment too short")
    n, ch = x.shape
    print(f"{args.wav.name}: {fs} Hz, {ch} ch, segment {a / fs:.1f}-{b / fs:.1f} s ({n} samples)\n")

    nyq = fs / 2
    sos = butter(4, [200 / nyq, min(4000, 0.9 * nyq) / nyq], btype="band", output="sos")
    xb = sosfiltfilt(sos, x - x.mean(axis=0), axis=0)
    sos_lf = butter(2, 50 / nyq, btype="low", output="sos")
    xl = sosfiltfilt(sos_lf, x - x.mean(axis=0), axis=0)

    def db(v):
        return 20 * np.log10(np.maximum(v, 1e-9) / 32768.0)

    print("ch   DC        RMS dBFS  <50Hz dBFS  band dBFS  band/total  peak    clip%")
    for c in range(ch):
        s = x[:, c]
        rms = np.sqrt(np.mean((s - s.mean()) ** 2))
        rms_b = np.sqrt(np.mean(xb[:, c] ** 2))
        clip = 100.0 * np.mean((s >= 32767) | (s <= -32768))
        rms_l = np.sqrt(np.mean(xl[:, c] ** 2))
        print(f"M{c + 1}  {s.mean():8.0f}  {db(rms):8.1f}  {db(rms_l):10.1f}  {db(rms_b):9.1f}  {(rms_b / max(rms, 1e-9)) ** 2:9.2f}"
              f"  {np.abs(s).max():6.0f}  {clip:6.2f}")

    print("\nCorrelation (band-passed 200 Hz - 4 kHz):")
    cc = np.corrcoef(xb.T)
    print("      " + "".join(f"   M{c + 1}" for c in range(ch)))
    for i in range(ch):
        print(f"M{i + 1}  " + "".join(f" {cc[i, j]:5.2f}" for j in range(ch)))

    if ch == 4:
        # Inter-port alignment: I2S0 (M1+M2) vs I2S1 (M3+M4). Acoustic lags are at most
        # a few samples, so a large lag means the two I2S ports are out of sync.
        a, b = xb[:, 0] + xb[:, 1], xb[:, 2] + xb[:, 3]
        r = correlate(b, a, mode="full", method="fft") / np.sqrt((a ** 2).sum() * (b ** 2).sum() + 1e-12)
        lags = np.arange(-len(a) + 1, len(a))
        m = np.abs(lags) <= min(4000, len(a) // 2)
        k = int(np.argmax(np.abs(r[m])))
        lag, peak = int(lags[m][k]), float(r[m][k])
        ok = abs(lag) <= 8 and abs(peak) > 0.3
        verdict = "OK" if ok else ("OUT OF SYNC" if abs(peak) > 0.3 else "UNCLEAR (no common sound, or ports unrelated)")
        print(f"\nI2S port alignment (M3+M4 vs M1+M2): lag {lag:+d} samples ({1000 * lag / fs:+.1f} ms), "
              f"correlation {peak:+.2f} -> {verdict}")


if __name__ == "__main__":
    main()
