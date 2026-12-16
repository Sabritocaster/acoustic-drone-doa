"""Calibrate channel order and per-channel delay from recordings at known azimuths.

    python tools/calibrate.py ../recordings/*_az000.wav ../recordings/*_az090.wav \
                              ../recordings/*_az180.wav ../recordings/*_az270.wav

The true azimuth is taken from 'azNNN' in each file name (or pass file:angle).
For each file, the median GCC-PHAT lag per mic pair is compared with the lag the
geometry predicts. Then, for every possible channel order (24 permutations), a
per-channel constant delay d is fitted by least squares:

    measured_ij = expected_ij(true az, permuted mics) + d_i - d_j

The permutation with the smallest residual tells which recorded channel is
which physical mic; d shows fixed offsets between channels (e.g. an I2S
start-up misalignment would show up as a near-integer value).

It also fits the mic POSITIONS freely (plus d) by linear least squares. This
needs no assumption about geometry or channel order and is the most direct
check: each recorded channel's fitted azimuth/radius tells where it really is.
Calibration in config.yaml is ignored here (raw data is analysed).
"""

import argparse
import itertools
import re
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doa import ArrayModel, bandpass, frames_from_wav, gcc_phat_lags, load_gaps  # noqa: E402
from receiver import load_config  # noqa: E402


def parse_item(s: str) -> tuple[Path, float]:
    if ":" in s and not Path(s).exists():
        p, a = s.rsplit(":", 1)
        return Path(p), float(a)
    m = re.search(r"az(\d{1,3})", Path(s).name)
    if not m:
        sys.exit(f"{s}: no 'azNNN' in name; use file:angle")
    return Path(s), float(m.group(1))


def main():
    cfg = load_config()
    pc = cfg["processing"]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("items", nargs="+")
    ap.add_argument("--window", type=int, default=pc["window"])
    ap.add_argument("--hop", type=int, default=pc["hop"])
    ap.add_argument("--min-dbfs", type=float, default=-45.0)
    ap.add_argument("--skip", type=float, default=1.0, help="seconds to skip at start/end of each file")
    args = ap.parse_args()

    model = ArrayModel.from_config(cfg)
    model.channel_delay = np.zeros(model.n_mics)
    pairs = model.pairs
    M = model.n_mics

    files, measured, truth, spread = [], [], [], []
    for it in args.items:
        path, az = parse_item(it)
        x, fs = sf.read(path, dtype="int16", always_2d=True)
        xb = bandpass(x.astype(float), fs, model.band)
        k = int(args.skip * fs)
        xb = xb[k: len(xb) - k]
        gaps = [(g0 - k, gn) for g0, gn in load_gaps(path)]
        L = np.array([gcc_phat_lags(fr, model, fs)[0] for _, fr in
                      frames_from_wav(xb, args.window, args.hop, gaps, 32768 * 10 ** (args.min_dbfs / 20))])
        if len(L) < 3:
            sys.exit(f"{path.name}: too few loud windows ({len(L)}); lower --min-dbfs")
        files.append(path.name)
        truth.append(az)
        measured.append(np.median(L, axis=0))
        spread.append(np.median(np.abs(L - np.median(L, axis=0)), axis=0))
    measured, truth, spread = np.array(measured), np.array(truth), np.array(spread)

    print(f"fs={fs} Hz, max physical lag {model.max_lag(fs):.2f} samples\n")
    print("Measured median lag per pair (± median abs deviation) vs expected, identity channel order:")
    print("file".ljust(36) + "  az   " + "".join(f"   M{i + 1}-M{j + 1}       " for i, j in pairs))
    for n, az, m, s in zip(files, truth, measured, spread):
        e = model.expected_lags(az, 0.0, fs)
        print(n[:36].ljust(36) + f" {az:4.0f}  " + "".join(f"{mm:+5.2f}±{ss:3.1f} ({ee:+4.1f}) " for mm, ss, ee in zip(m, s, e)))

    # Fit per permutation.
    A = np.zeros((len(files) * len(pairs), M - 1))
    for f in range(len(files)):
        for p, (i, j) in enumerate(pairs):
            r = f * len(pairs) + p
            if i > 0: A[r, i - 1] += 1
            if j > 0: A[r, j - 1] -= 1
    results = []
    for perm in itertools.permutations(range(M)):
        # recorded channel c is physical mic perm[c]
        pos = model.positions[list(perm)]
        sub = ArrayModel(pos, model.c, model.band, np.zeros(M))
        exp = np.array([sub.expected_lags(az, 0.0, fs) for az in truth])
        y = (measured - exp).ravel()
        d, *_ = np.linalg.lstsq(A, y, rcond=None)
        res = y - A @ d
        results.append((np.sqrt(np.mean(res ** 2)), perm, np.concatenate([[0.0], d]),
                        np.sqrt(np.mean(y ** 2))))
    results.sort(key=lambda r: r[0])

    print("\nBest channel orders (recorded ch -> physical mic), with fitted per-channel delay:")
    print("  rank  mapping                       residual  (no-delay residual)  delay d [M1..M4] samples")
    for rank, (rr, perm, d, r0) in enumerate(results[:5], 1):
        mp = " ".join(f"ch{c + 1}->M{perm[c] + 1}" for c in range(M))
        print(f"  {rank:4d}  {mp}  {rr:7.2f}   ({r0:6.2f})            " + " ".join(f"{v:+5.2f}" for v in d))
    ident = next(r for r in results if r[1] == tuple(range(M)))
    print(f"\nIdentity order: residual {ident[0]:.2f} (no-delay {ident[3]:.2f}), delay "
          + " ".join(f"{v:+5.2f}" for v in ident[2]))
    # Free geometry fit: lag_ij = -((p_i - p_j) . u) fs/c + d_i - d_j, with p_1 = 0 and d_1 = 0.
    rows, yv = [], []
    for f, az in enumerate(truth):
        u = np.array([np.sin(np.radians(az)), np.cos(np.radians(az))])
        for p, (i, j) in enumerate(pairs):
            r = np.zeros(3 * (M - 1))
            for idx, sgn in ((i, 1), (j, -1)):
                if idx > 0:
                    r[idx - 1] -= sgn * u[0] * fs / model.c
                    r[(M - 1) + idx - 1] -= sgn * u[1] * fs / model.c
                    r[2 * (M - 1) + idx - 1] += sgn
            rows.append(r)
            yv.append(measured[f, p])
    A2, yv = np.array(rows), np.array(yv)
    if np.linalg.matrix_rank(A2) == A2.shape[1]:
        sol, *_ = np.linalg.lstsq(A2, yv, rcond=None)
        res = yv - A2 @ sol
        P = np.vstack([[0.0, 0.0], np.c_[sol[: M - 1], sol[M - 1: 2 * (M - 1)]]])
        P -= P.mean(axis=0)
        dg = np.concatenate([[0.0], sol[2 * (M - 1):]])
        print(f"\nFree geometry fit (residual {np.sqrt(np.mean(res ** 2)):.2f} samples):")
        print("  ch   x cm    y cm    radius cm  azimuth  delay d   | config mic at that azimuth")
        cfg_az = np.degrees(np.arctan2(model.positions[:, 0], model.positions[:, 1])) % 360
        for c in range(M):
            az_c = np.degrees(np.arctan2(P[c, 0], P[c, 1])) % 360
            near = int(np.argmin(np.abs((cfg_az - az_c + 180) % 360 - 180)))
            print(f"  ch{c + 1} {100 * P[c, 0]:+6.2f}  {100 * P[c, 1]:+6.2f}   {100 * np.hypot(*P[c]):6.2f}"
                  f"    {az_c:6.1f}   {dg[c]:+5.2f}     M{near + 1}")
    else:
        print("\nFree geometry fit needs at least two non-opposite azimuths.")

    print("\nA good fit has residual well below 0.5 samples. If identity is best, put its delay into\n"
          "config.yaml -> calibration.channel_delay_samples (relative values; M1 = 0)\n"
          f"and set calibration.sample_rate to {fs}.")


if __name__ == "__main__":
    main()
