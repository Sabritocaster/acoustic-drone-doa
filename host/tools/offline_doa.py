"""Offline DOA (SRP-PHAT) on a recording.

    python tools/offline_doa.py ../recordings/<file>.wav [--start 5 --end 20] [--plot]

Prints the azimuth over time (1 line per second), the overall circular median,
and the median GCC-PHAT lag per mic pair next to the lag expected for that
azimuth. --plot saves <file>_doa.png (azimuth vs time + SRP map).
"""

import argparse
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doa import ArrayModel, SrpPhat, bandpass, circular_median, frames_from_wav, gcc_phat_lags, load_gaps  # noqa: E402
from receiver import load_config  # noqa: E402


def main():
    cfg = load_config()
    pc = cfg["processing"]
    ap = argparse.ArgumentParser()
    ap.add_argument("wav", type=Path)
    ap.add_argument("--start", type=float, default=0.0)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--window", type=int, default=pc["window"])
    ap.add_argument("--hop", type=int, default=pc["hop"])
    ap.add_argument("--min-dbfs", type=float, default=-45.0, help="skip quieter windows (band-passed)")
    ap.add_argument("--plot", action="store_true")
    args = ap.parse_args()

    x, fs = sf.read(args.wav, dtype="int16", always_2d=True)
    model = ArrayModel.from_config(cfg)
    xb = bandpass(x.astype(float), fs, model.band)
    a = int(args.start * fs)
    b = int(args.end * fs) if args.end else len(xb)
    gaps = [(g0 - a, gn) for g0, gn in load_gaps(args.wav)]
    min_rms = 32768 * 10 ** (args.min_dbfs / 20)

    srp = SrpPhat(model, fs, nfft=2 * args.window, az_step=pc["azimuth_step_deg"])
    t, az, lags, maps = [], [], [], []
    for s, fr in frames_from_wav(xb[a:b], args.window, args.hop, gaps, min_rms):
        p = srp.azimuth_map(fr)
        k = int(np.argmax(p))
        t.append((a + s + args.window / 2) / fs)
        az.append(srp.az[k])
        maps.append(p)
        lags.append(gcc_phat_lags(fr, model, fs)[0])
    if not az:
        sys.exit("no windows above threshold; lower --min-dbfs")
    t, az, lags = np.array(t), np.array(az), np.array(lags)

    print(f"{args.wav.name}: {len(az)} windows ({args.window} @ {fs} Hz, hop {args.hop}), "
          f"band {model.band[0]:.0f}-{model.band[1]:.0f} Hz, channel_delay {model.channel_delay.tolist()} @ {model.delay_fs:.0f} Hz\n")
    print("  time   az(deg)  spread")
    for sec in np.unique(np.floor(t).astype(int)):
        m = np.floor(t).astype(int) == sec
        med = circular_median(az[m])
        spread = np.median(np.abs((az[m] - med + 180) % 360 - 180))
        print(f"  {sec:4d}s  {med:6.1f}   ±{spread:4.1f}  " + "#" * int(m.sum()))

    med = circular_median(az)
    mad = np.median(np.abs((az - med + 180) % 360 - 180))
    print(f"\nOverall: azimuth {med:.1f} deg (median abs deviation {mad:.1f} deg)")
    exp = model.expected_lags(med, 0.0, fs)
    print("\npair    measured(median)  expected@az   diff")
    for (i, j), mm, ee in zip(model.pairs, np.median(lags, axis=0), exp):
        print(f"M{i + 1}-M{j + 1}   {mm:+8.2f}         {ee:+8.2f}    {mm - ee:+6.2f}")

    if args.plot:
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(2, 1, figsize=(10, 7), sharex=True)
        ax[0].plot(t, az, ".", ms=3)
        ax[0].set_ylim(0, 360)
        ax[0].set_yticks(range(0, 361, 45))
        ax[0].set_ylabel("azimuth (deg)")
        ax[0].grid(alpha=0.3)
        ax[1].imshow(np.array(maps).T, aspect="auto", origin="lower", extent=[t[0], t[-1], 0, 360])
        ax[1].set_ylabel("SRP-PHAT map (deg)")
        ax[1].set_xlabel("time (s)")
        out = args.wav.with_name(args.wav.stem + "_doa.png")
        fig.tight_layout()
        fig.savefig(out, dpi=120)
        print(f"\nPlot: {out}")


if __name__ == "__main__":
    main()
