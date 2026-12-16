"""Live DOA visualization (and raw recording in parallel).

    python viz.py                       # live view + records to recordings/<ts>_live.wav
    python viz.py --hpf on --label demo
    python viz.py --no-record

Panels:
  - Polar view seen from above: 0 deg = M1 (front) at the top, clockwise.
    Blue curve = SRP-PHAT power per direction, red arrow = estimated azimuth
    (grey when the sound is too quiet to trust).
  - Azimuth vs time (last 30 s).
  - Spectrogram (mean of the 4 channels).
  - Level per channel (dBFS) and stream status.
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import deque

import numpy as np
import pyqtgraph as pg
from pyqtgraph.Qt import QtCore, QtGui, QtWidgets

from doa import ArrayModel, SrpPhat, bandpass, circular_median
from receiver import Receiver, load_config
from recorder import WavRecorder, setup_hpf

RING_S = 4.0            # seconds of audio kept for processing
HISTORY_S = 30.0        # azimuth-vs-time span
SPEC_NFFT = 512
SPEC_COLS = 300


class StreamThread(threading.Thread):
    """Receives packets into a ring buffer; optionally records them."""

    def __init__(self, rx: Receiver, rec: WavRecorder | None, hpf: str | None, ctrl_port: int):
        super().__init__(daemon=True)
        self.rx, self.rec, self.hpf_arg, self.ctrl_port = rx, rec, hpf, ctrl_port
        self.lock = threading.Lock()
        self.fs = None
        self.ring = None
        self.total = 0                  # frames written (incl. zero fill)
        self.gap_until = 0              # windows ending before this index contain zeros
        self.hpf_state = None
        self.source = None
        self.pkt_times: deque = deque(maxlen=200)
        self.running = True
        self.restarts_seen = 0

    def run(self):
        for p in self.rx.packets():
            if not self.running:
                break
            if p is None:
                continue
            if self.fs is None:
                self.source = p.addr[0]
                self.hpf_state = setup_hpf(p.addr[0], self.hpf_arg, self.ctrl_port)
                if self.rec is not None:
                    self.rec.extra["hpf"] = self.hpf_state
                with self.lock:
                    self.fs = p.sample_rate
                    self.ring = np.zeros((int(RING_S * self.fs), p.data.shape[1]), np.float32)
            restarted = self.rx.restarts != self.restarts_seen
            self.restarts_seen = self.rx.restarts
            if self.rec is not None and not self.rec.write(p, restarted):
                print("Stream format changed; recording stopped.")
                self.rec = None
            with self.lock:
                if p.lost_before and not restarted:
                    n = min(p.lost_before * p.data.shape[0], len(self.ring))
                    self._push(np.zeros((n, self.ring.shape[1]), np.float32))
                    self.gap_until = self.total
                self._push(p.data.astype(np.float32))
            self.pkt_times.append(time.monotonic())

    def _push(self, x: np.ndarray):
        n, R = len(x), len(self.ring)
        i = self.total % R
        k = min(n, R - i)
        self.ring[i:i + k] = x[:k]
        self.ring[: n - k] = x[k:]
        self.total += n

    def latest(self, n: int):
        """Return (end_index, last n frames) or (None, None)."""
        with self.lock:
            if self.ring is None or self.total < n:
                return None, None
            R = len(self.ring)
            idx = (np.arange(self.total - n, self.total)) % R
            return self.total, self.ring[idx].copy()


class PolarView(pg.PlotWidget):
    def __init__(self, model: ArrayModel):
        super().__init__()
        self.setAspectLocked(True)
        self.hideAxis("left")
        self.hideAxis("bottom")
        self.setMouseEnabled(False, False)
        self.setRange(xRange=(-1.25, 1.25), yRange=(-1.25, 1.25), padding=0)
        grid = pg.mkPen((90, 90, 90), width=1)
        th = np.linspace(0, 2 * np.pi, 361)
        for r in (0.25, 0.5, 0.75, 1.0):
            self.plot(r * np.sin(th), r * np.cos(th), pen=grid)
        for a in range(0, 360, 30):
            s, c = np.sin(np.radians(a)), np.cos(np.radians(a))
            self.plot([0, s], [0, c], pen=grid)
            t = pg.TextItem(f"{a}°", color=(170, 170, 170), anchor=(0.5, 0.5))
            t.setPos(1.12 * s, 1.12 * c)
            self.addItem(t)
        # Mic markers (scaled into the inner circle)
        pos = model.positions[:, :2]
        scale = 0.12 / max(np.abs(pos).max(), 1e-9)
        for i, (x, y) in enumerate(pos * scale):
            self.plot([x], [y], pen=None, symbol="o", symbolSize=9, symbolBrush=(255, 200, 0))
            t = pg.TextItem(f"M{i + 1}", color=(255, 200, 0), anchor=(0.5, 0.5))
            d = np.hypot(x, y) or 1.0
            t.setPos(x + 0.07 * x / d, y + 0.07 * y / d)
            self.addItem(t)
        self.curve = self.plot([], [], pen=pg.mkPen((80, 160, 255), width=2),
                               fillLevel=None)
        self.arrow = self.plot([], [], pen=pg.mkPen((255, 60, 60), width=4))
        self.label = pg.TextItem("", color=(255, 255, 255), anchor=(0.5, 0.5))
        self.label.setFont(QtGui.QFont("Helvetica", 22, QtGui.QFont.Weight.Bold))
        self.label.setPos(0, -1.38)
        self.addItem(self.label)
        self.setRange(xRange=(-1.3, 1.3), yRange=(-1.5, 1.3), padding=0)

    def update_view(self, az_grid: np.ndarray, p: np.ndarray | None, az: float | None, valid: bool):
        if p is not None:
            pn = (p - p.min()) / max(p.max() - p.min(), 1e-12)
            r = 0.15 + 0.85 * pn
            th = np.radians(np.append(az_grid, az_grid[0]))
            r = np.append(r, r[0])
            self.curve.setData(r * np.sin(th), r * np.cos(th))
        if az is None:
            self.arrow.setData([], [])
            self.label.setText("--")
            return
        s, c = np.sin(np.radians(az)), np.cos(np.radians(az))
        color = (255, 60, 60) if valid else (120, 120, 120)
        self.arrow.setData([0, s], [0, c])
        self.arrow.setPen(pg.mkPen(color, width=5))
        self.label.setText(f"{az:5.1f}°" if valid else f"({az:5.1f}°) quiet")
        self.label.setColor(color)


class MainWindow(QtWidgets.QWidget):
    def __init__(self, args, cfg):
        super().__init__()
        self.args, self.cfg = args, cfg
        self.model = ArrayModel.from_config(cfg)
        pc = cfg["processing"]
        self.window = args.window or pc["window"]
        self.hop = pc["hop"]
        self.az_step = pc["azimuth_step_deg"]
        self.min_rms = 32768 * 10 ** (args.min_dbfs / 20)

        self.rx = Receiver(args.port, cfg["network"]["rcvbuf_bytes"])
        self.rec = None if args.no_record else WavRecorder(cfg, args.label)
        self.stream = StreamThread(self.rx, self.rec, args.hpf, cfg["network"]["ctrl_port"])
        self.stream.start()

        self.srp = None
        self.last_end = 0
        self.recent_az: deque = deque(maxlen=args.smooth)
        self.hist_t: deque = deque()
        self.hist_az: deque = deque()
        self.hist_ok: deque = deque()
        self.t0 = time.monotonic()
        self.spec = np.full((SPEC_COLS, SPEC_NFFT // 2 + 1), -120.0, np.float32)

        self.setWindowTitle("Acoustic DOA - ESP32 + 4x INMP441")
        self.setStyleSheet("background-color: rgb(18, 18, 22); color: rgb(220, 220, 220);")
        self.resize(1400, 850)
        lay = QtWidgets.QGridLayout(self)

        self.polar = PolarView(self.model)
        lay.addWidget(self.polar, 0, 0, 3, 1)

        self.azplot = pg.PlotWidget(title="Azimuth vs time")
        self.azplot.setYRange(0, 360)
        self.azplot.getAxis("left").setTicks([[(a, f"{a}°") for a in range(0, 361, 45)]])
        self.azplot.showGrid(x=True, y=True, alpha=0.3)
        self.azplot.setLabel("bottom", "time (s)")
        self.az_ok = self.azplot.plot([], [], pen=None, symbol="o", symbolSize=5,
                                      symbolBrush=(255, 80, 80), symbolPen=None)
        self.az_bad = self.azplot.plot([], [], pen=None, symbol="o", symbolSize=4,
                                       symbolBrush=(110, 110, 110), symbolPen=None)
        lay.addWidget(self.azplot, 0, 1)

        self.specplot = pg.PlotWidget(title="Spectrogram (mean of channels)")
        self.specimg = pg.ImageItem()
        self.specimg.setColorMap(pg.colormap.get("viridis"))
        self.specplot.addItem(self.specimg)
        self.specplot.setLabel("left", "Hz")
        self.specplot.setLabel("bottom", "seconds ago")
        self.band_lines = [pg.InfiniteLine(angle=0, pen=pg.mkPen((255, 255, 255, 120), style=QtCore.Qt.PenStyle.DashLine))
                           for _ in range(2)]
        for ln in self.band_lines:
            self.specplot.addItem(ln)
        lay.addWidget(self.specplot, 1, 1)

        bottom = QtWidgets.QHBoxLayout()
        self.levels = pg.PlotWidget(title="Level (dBFS)")
        self.levels.setYRange(-90, 0)
        self.levels.getAxis("bottom").setTicks([[(i, f"M{i + 1}") for i in range(4)]])
        self.bars = pg.BarGraphItem(x=np.arange(4), height=np.zeros(4), y0=-90, width=0.6, brush=(80, 160, 255))
        self.levels.addItem(self.bars)
        self.levels.setMaximumWidth(330)
        bottom.addWidget(self.levels)
        self.status = QtWidgets.QLabel("waiting for stream ...")
        self.status.setStyleSheet("font-family: Menlo, monospace; font-size: 13px;")
        self.status.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop | QtCore.Qt.AlignmentFlag.AlignLeft)
        bottom.addWidget(self.status, 1)
        w = QtWidgets.QWidget()
        w.setLayout(bottom)
        lay.addWidget(w, 2, 1)
        lay.setColumnStretch(0, 5)
        lay.setColumnStretch(1, 6)

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(50)

        if args.screenshot:
            QtCore.QTimer.singleShot(int(args.run_seconds * 1000), self.snap_and_quit)

    def snap_and_quit(self):
        self.grab().save(self.args.screenshot)
        print(f"screenshot: {self.args.screenshot}")
        self.close()

    def tick(self):
        st = self.stream
        if st.fs is None:
            return
        fs = st.fs
        if self.srp is None:
            self.srp = SrpPhat(self.model, fs, 2 * self.window, self.az_step)
            for ln, f in zip(self.band_lines, self.model.band):
                ln.setPos(f)
            self.specplot.setYRange(0, fs / 2)
            self.specplot.setXRange(-SPEC_COLS * self.hop / fs, 0)

        end, x = st.latest(self.window)
        if end is None or end - self.last_end < self.hop:
            return
        self.last_end = end
        now = time.monotonic() - self.t0

        # Spectrogram column (mean of channels, last SPEC_NFFT samples)
        seg = x[-SPEC_NFFT:] - x[-SPEC_NFFT:].mean(axis=0)
        S = np.abs(np.fft.rfft(seg * np.hanning(SPEC_NFFT)[:, None], axis=0)).mean(axis=1)
        self.spec = np.roll(self.spec, -1, axis=0)
        self.spec[-1] = 20 * np.log10(S / (SPEC_NFFT * 8192) + 1e-9)
        self.specimg.setImage(self.spec, autoLevels=False, levels=(-110, -30))
        span = SPEC_COLS * self.hop / fs
        self.specimg.setRect(QtCore.QRectF(-span, 0, span, fs / 2))

        lv = 20 * np.log10(np.maximum(np.sqrt(np.mean((x[-self.hop:] - x[-self.hop:].mean(0)) ** 2, axis=0)), 1e-3) / 32768)
        self.bars.setOpts(height=lv + 90)

        gap = end - self.window < st.gap_until
        xb = bandpass(x.astype(np.float64), fs, self.model.band)
        band_rms = np.sqrt(np.mean(xb ** 2))
        p = None if gap else self.srp.azimuth_map(xb)
        az_s, valid = None, False
        if p is not None:
            az = float(self.srp.az[int(np.argmax(p))])
            valid = band_rms >= self.min_rms
            if valid:
                self.recent_az.append(az)
            az_s = circular_median(np.array(self.recent_az)) if (valid and self.recent_az) else az
            self.hist_t.append(now)
            self.hist_az.append(az)
            self.hist_ok.append(valid)
            while self.hist_t and now - self.hist_t[0] > HISTORY_S:
                self.hist_t.popleft(); self.hist_az.popleft(); self.hist_ok.popleft()
            t = np.array(self.hist_t) - now
            a = np.array(self.hist_az)
            ok = np.array(self.hist_ok, bool)
            self.az_ok.setData(t[ok], a[ok])
            self.az_bad.setData(t[~ok], a[~ok])
            self.azplot.setXRange(-HISTORY_S, 0)
        if p is not None:                      # keep the last view across packet-loss gaps
            self.polar.update_view(self.srp.az, p, az_s, valid)

        pt = st.pkt_times
        rate = (len(pt) - 1) / (pt[-1] - pt[0]) if len(pt) > 2 and pt[-1] > pt[0] else 0.0
        tot = self.rx.received + self.rx.lost
        rec = f"{self.rec.wav_path.name}  ({self.rec.seconds:6.1f} s)" if self.rec else "off"
        hpf = {True: "ON", False: "OFF", None: "?"}[st.hpf_state]
        self.status.setText(
            f"source      {st.source}   fs {fs} Hz   {rate:5.1f} pkt/s\n"
            f"lost        {self.rx.lost} pkts ({100.0 * self.rx.lost / max(tot, 1):.3f}%)   restarts {self.rx.restarts}\n"
            f"HPF 20 Hz   {hpf}\n"
            f"band        {self.model.band[0]:.0f}-{self.model.band[1]:.0f} Hz, level {20 * np.log10(band_rms / 32768 + 1e-12):6.1f} dBFS"
            f"  (threshold {self.args.min_dbfs:.0f})\n"
            f"window      {self.window} samples ({1000 * self.window / fs:.0f} ms), smoothing {self.args.smooth}\n"
            f"calibration delays {self.model.channel_delay.tolist()}\n"
            f"recording   {rec}"
        )

    def closeEvent(self, ev):
        self.stream.running = False
        if self.rec is not None:
            meta = self.rec.close(self.rx)
            if meta:
                print(f"Saved {self.rec.wav_path.name} ({meta['duration_s']:.1f} s, "
                      f"{meta['packets_lost']} packets lost)")
        super().closeEvent(ev)


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=cfg["network"]["udp_port"])
    ap.add_argument("--label", default="live")
    ap.add_argument("--no-record", action="store_true")
    ap.add_argument("--hpf", choices=["on", "off"], default=None, help="switch firmware 20 Hz high-pass filter")
    ap.add_argument("--min-dbfs", type=float, default=-50.0, help="band level below which the angle is greyed out")
    ap.add_argument("--window", type=int, default=None, help="samples per DOA window (default from config)")
    ap.add_argument("--smooth", type=int, default=5, help="median over the last N angle estimates")
    ap.add_argument("--screenshot", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--run-seconds", type=float, default=8.0, help=argparse.SUPPRESS)
    args = ap.parse_args()

    pg.setConfigOptions(antialias=True, background=(18, 18, 22), foreground=(220, 220, 220))
    app = QtWidgets.QApplication(sys.argv)
    win = MainWindow(args, cfg)
    win.show()
    app.exec()


if __name__ == "__main__":
    main()
