"""Direction-of-arrival estimation for the planar mic array.

Conventions (see CLAUDE.md):
  x = right, y = front, z = up. Azimuth 0 deg = toward M1 (front), positive
  clockwise seen from above, so az 90 = toward M2 (right).
  Lag / TDOA of pair (i, j) = t_i - t_j: positive means mic i hears the sound later.

Main entry points:
  ArrayModel.from_config(cfg)        geometry + calibration from config.yaml
  gcc_phat_lags(frame, model)        per-pair sub-sample lags (samples)
  SrpPhat(model, fs, nfft).azimuth_map(frame) / .estimate(frame)
  frames_from_wav(...)               windowing that skips zero-filled packet gaps
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.signal import butter, sosfiltfilt


@dataclass
class ArrayModel:
    positions: np.ndarray            # (M, 3) metres
    c: float                         # speed of sound, m/s
    band: tuple[float, float]        # Hz
    channel_delay: np.ndarray        # (M,) samples at delay_fs; measured extra delay per channel, compensated
    delay_fs: float = 16000.0        # sample rate at which channel_delay was measured

    @classmethod
    def from_config(cls, cfg: dict) -> "ArrayModel":
        mics = cfg["array"]["mics"]
        pos = np.array([mics[k] for k in sorted(mics)], dtype=float)   # M1..M4
        cal_cfg = cfg.get("calibration") or {}
        cal = cal_cfg.get("channel_delay_samples") or [0.0] * len(pos)
        return cls(pos, float(cfg["array"]["speed_of_sound"]),
                   tuple(cfg["processing"]["bandpass_hz"]), np.asarray(cal, dtype=float),
                   float(cal_cfg.get("sample_rate", 16000)))

    @property
    def n_mics(self) -> int:
        return len(self.positions)

    @property
    def pairs(self) -> list[tuple[int, int]]:
        return list(itertools.combinations(range(self.n_mics), 2))

    def expected_lags(self, az_deg, el_deg=0.0, fs: float = 16000) -> np.ndarray:
        """TDOA t_i - t_j in samples for each pair, for far-field source(s). Shape (..., n_pairs)."""
        u = unit_vector(np.asarray(az_deg, float), np.asarray(el_deg, float))
        t = -(u @ self.positions.T) / self.c * fs        # arrival time per mic, samples
        return np.stack([t[..., i] - t[..., j] for i, j in self.pairs], axis=-1)

    def max_lag(self, fs: float) -> float:
        d = max(np.linalg.norm(self.positions[i] - self.positions[j]) for i, j in self.pairs)
        return d / self.c * fs


def unit_vector(az_deg, el_deg=0.0) -> np.ndarray:
    az, el = np.radians(az_deg), np.radians(el_deg)
    return np.stack([np.sin(az) * np.cos(el), np.cos(az) * np.cos(el), np.sin(el) * np.ones_like(az)], axis=-1)


def bandpass(x: np.ndarray, fs: float, band: tuple[float, float], order: int = 4) -> np.ndarray:
    nyq = fs / 2
    sos = butter(order, [band[0] / nyq, min(band[1], 0.95 * nyq) / nyq], btype="band", output="sos")
    return sosfiltfilt(sos, x, axis=0)


def _spectra(frame: np.ndarray, model: ArrayModel, fs: float, nfft: int):
    """Windowed spectra with per-channel delay compensation, restricted to the band."""
    n = frame.shape[0]
    X = np.fft.rfft(frame * np.hanning(n)[:, None], nfft, axis=0)       # (F, M)
    f = np.fft.rfftfreq(nfft, 1 / fs)
    X = X * np.exp(2j * np.pi * f[:, None] * model.channel_delay[None, :] / model.delay_fs)
    m = (f >= model.band[0]) & (f <= model.band[1])
    return f[m], X[m]


def _phat_cross(X: np.ndarray, pairs) -> np.ndarray:
    G = np.stack([X[:, i] * np.conj(X[:, j]) for i, j in pairs], axis=0)  # (P, F)
    return G / (np.abs(G) + 1e-12)


def gcc_phat_lags(frame: np.ndarray, model: ArrayModel, fs: float, interp: int = 16,
                  max_lag: float | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Per-pair lag (samples, sub-sample by spectral zero padding) and normalized peak height."""
    n = frame.shape[0]
    nfft = 2 * n
    f, X = _spectra(frame, model, fs, nfft)
    G = _phat_cross(X, model.pairs)
    full = np.zeros((G.shape[0], nfft // 2 + 1), complex)
    bins = np.round(f * nfft / fs).astype(int)
    full[:, bins] = G
    r = np.fft.irfft(full, nfft * interp, axis=1)
    m = int(np.ceil((max_lag if max_lag is not None else model.max_lag(fs) + 3) * interp))
    r = np.concatenate([r[:, -m:], r[:, : m + 1]], axis=1)
    k = np.argmax(r, axis=1)
    return (k - m) / interp, r[np.arange(len(k)), k] / max(len(bins), 1) * nfft * interp / 2


class SrpPhat:
    """SRP-PHAT over an azimuth grid (elevation fixed, default in-plane)."""

    def __init__(self, model: ArrayModel, fs: float, nfft: int, az_step: float = 1.0, el_deg: float = 0.0):
        self.model, self.fs, self.nfft = model, fs, nfft
        self.az = np.arange(0.0, 360.0, az_step)
        f = np.fft.rfftfreq(nfft, 1 / fs)
        f = f[(f >= model.band[0]) & (f <= model.band[1])]
        tau = model.expected_lags(self.az, el_deg, fs) / fs                  # (A, P) seconds
        self.steer = np.exp(2j * np.pi * tau[:, :, None] * f[None, None, :])  # (A, P, F)

    def azimuth_map(self, frame: np.ndarray) -> np.ndarray:
        _, X = _spectra(frame, self.model, self.fs, self.nfft)
        G = _phat_cross(X, self.model.pairs)                                  # (P, F)
        p = np.real(np.einsum("apf,pf->a", self.steer, G)) / G.size
        return p

    def estimate(self, frame: np.ndarray) -> tuple[float, float]:
        p = self.azimuth_map(frame)
        k = int(np.argmax(p))
        # parabolic refinement on the circular grid
        y0, ym, yp = p[k], p[k - 1], p[(k + 1) % len(p)]
        d = ym - 2 * y0 + yp
        frac = 0.5 * (ym - yp) / d if abs(d) > 1e-12 else 0.0
        step = self.az[1] - self.az[0]
        return float((self.az[k] + frac * step) % 360.0), float(y0)


def load_gaps(wav_path: Path) -> list[tuple[int, int]]:
    meta = Path(wav_path).with_suffix(".json")
    if not meta.exists():
        return []
    return [tuple(g) for g in json.loads(meta.read_text()).get("gaps", [])]


def frames_from_wav(x: np.ndarray, window: int, hop: int, gaps=(), min_rms: float = 0.0):
    """Yield (start_sample, frame) for windows that do not touch a zero-filled gap."""
    for s in range(0, len(x) - window + 1, hop):
        e = s + window
        if any(s < g0 + gn and g0 < e for g0, gn in gaps):
            continue
        fr = x[s:e]
        if min_rms and np.sqrt(np.mean(fr ** 2)) < min_rms:
            continue
        yield s, fr


def circular_median(deg: np.ndarray) -> float:
    """Angle minimizing the sum of circular distances (robust 'median' for angles)."""
    deg = np.asarray(deg) % 360
    cand = np.arange(0, 360, 0.5)
    d = np.abs((deg[None, :] - cand[:, None] + 180) % 360 - 180)
    return float(cand[np.argmin(d.sum(axis=1))])
