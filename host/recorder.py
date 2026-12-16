"""Record the ESP32 UDP stream to a raw 4-channel int16 WAV.

    python recorder.py --duration 60 --label m4_test [--hpf on|off]

Writes into recordings/ (see config.yaml):
    <timestamp>[_label].wav    4 ch, int16, channel order [M1, M2, M3, M4]
    <timestamp>[_label].json   metadata: fs, geometry, loss stats, gap list, HPF state

Lost packets are zero-filled so the timeline stays intact; their sample ranges
are listed under "gaps" so offline DOA can skip those windows.

--hpf switches the firmware 20 Hz high-pass filter before recording starts
(without it, the current state is only queried and stored in the metadata).
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import soundfile as sf

from receiver import CONFIG_PATH, Packet, Receiver, apply_hpf_option, dbfs, load_config

HPF_SETTLE_S = 0.5   # packets discarded after switching the filter (transient)


class WavRecorder:
    """Writes packets to <stem>.wav with zero-filled gaps, and <stem>.json on close."""

    def __init__(self, cfg: dict, label: str = ""):
        self.cfg = cfg
        out_dir = (CONFIG_PATH.parent / cfg["recording"]["dir"]).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{label}" if label else "")
        self.wav_path, self.meta_path = out_dir / f"{stem}.wav", out_dir / f"{stem}.json"
        self.label = label
        self.wav = None
        self.fs = self.ch = self.frames_per_pkt = None
        self.n_written = 0
        self.gaps: list[list[int]] = []
        self.restarts: list[int] = []
        self.started = None
        self.extra: dict = {}

    def write(self, p: Packet, restarted: bool = False) -> bool:
        """Append a packet. Returns False if the stream format changed (caller should stop)."""
        if self.wav is None:
            self.fs, self.frames_per_pkt, self.ch = p.sample_rate, p.data.shape[0], p.data.shape[1]
            self.wav = sf.SoundFile(self.wav_path, "w", samplerate=self.fs, channels=self.ch, subtype="PCM_16")
            self.started = datetime.now().isoformat(timespec="seconds")
        elif p.sample_rate != self.fs or p.data.shape != (self.frames_per_pkt, self.ch):
            return False
        if restarted:
            self.restarts.append(self.n_written)
        elif p.lost_before:
            n_zero = p.lost_before * self.frames_per_pkt
            self.gaps.append([self.n_written, n_zero])
            self.wav.write(np.zeros((n_zero, self.ch), dtype=np.int16))
            self.n_written += n_zero
        self.wav.write(p.data)
        self.n_written += self.frames_per_pkt
        return True

    @property
    def seconds(self) -> float:
        return self.n_written / self.fs if self.fs else 0.0

    def close(self, rx: Receiver) -> dict | None:
        if self.wav is None:
            return None
        self.wav.close()
        tot = rx.received + rx.lost
        meta = {
            "file": self.wav_path.name,
            "started": self.started,
            "sample_rate": self.fs,
            "channels": self.ch,
            "channel_order": ["M1", "M2", "M3", "M4"][: self.ch],
            "frames_per_packet": self.frames_per_pkt,
            "duration_s": self.seconds,
            "packets_received": rx.received,
            "packets_lost": rx.lost,
            "loss_pct": 100.0 * rx.lost / tot if tot else 0.0,
            "gaps": self.gaps,
            "stream_restarts_at_sample": self.restarts,
            "array": self.cfg["array"],
            "label": self.label,
            **self.extra,
        }
        self.meta_path.write_text(json.dumps(meta, indent=2))
        return meta


def setup_hpf(source_ip: str, hpf: str | None, ctrl_port: int) -> bool | None:
    state = apply_hpf_option(source_ip, hpf, ctrl_port)
    txt = {True: "ON", False: "OFF", None: "unknown (no reply on control port; old firmware?)"}[state]
    print(f"Firmware 20 Hz high-pass filter: {txt}")
    return state


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=cfg["network"]["udp_port"])
    ap.add_argument("--duration", type=float, default=0, help="seconds, 0 = until Ctrl+C")
    ap.add_argument("--label", default="", help="appended to the file name")
    ap.add_argument("--hpf", choices=["on", "off"], default=None, help="switch firmware 20 Hz high-pass filter")
    ap.add_argument("--interval", type=float, default=2.0, help="status interval, seconds")
    args = ap.parse_args()

    rx = Receiver(args.port, cfg["network"]["rcvbuf_bytes"])
    rec = WavRecorder(cfg, args.label)
    print(f"Listening on UDP :{args.port}, waiting for stream ...")

    t0 = t_last = None
    settle_until = None
    win: list[np.ndarray] = []
    restarts_seen = 0

    try:
        for p in rx.packets():
            now = time.monotonic()
            if p is not None and settle_until is None:
                rec.extra["hpf"] = setup_hpf(p.addr[0], args.hpf, cfg["network"]["ctrl_port"])
                settle_until = now + (HPF_SETTLE_S if args.hpf else 0.0)
            if p is None or now < settle_until:
                if p is None and t0 is None:
                    continue
            else:
                if t0 is None:
                    t0 = t_last = now
                    print(f"Recording {p.sample_rate} Hz x {p.data.shape[1]} ch from {p.addr[0]} -> {rec.wav_path}")
                restarted = rx.restarts != restarts_seen
                restarts_seen = rx.restarts
                if not rec.write(p, restarted):
                    print("Stream format changed (fs/frames/channels); stopping this recording.")
                    break
                win.append(p.data)

            if t0 is not None and now - t_last >= args.interval:
                lv = " ".join(f"M{i + 1} {v:6.1f}" for i, v in enumerate(dbfs(np.concatenate(win)))) if win else "--"
                print(f"[{now - t0:7.1f}s] {rec.seconds:7.1f}s audio | lost {rx.lost} pkts "
                      f"({len(rec.gaps)} gaps) | dBFS {lv}")
                t_last, win = now, []

            if args.duration and t0 is not None and now - t0 >= args.duration:
                break
    except KeyboardInterrupt:
        pass

    meta = rec.close(rx)
    if meta is None:
        print("No packets received, nothing written.")
        return
    print(f"\nSaved {rec.wav_path.name} ({rec.seconds:.1f} s), lost {rx.lost} packets "
          f"({meta['loss_pct']:.3f}%) in {len(rec.gaps)} gaps\nMetadata: {rec.meta_path.name}")


if __name__ == "__main__":
    main()
