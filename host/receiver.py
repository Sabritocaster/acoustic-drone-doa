"""UDP receiver for the ESP32 4-mic stream.

Packet format (little-endian, see CLAUDE.md):
    magic u32 | seq u32 | t_us u32 | sample_rate u16 | frames u16 |
    channels u8 | bits u8 | reserved u16 | payload int16[frames * channels]

As a library: `Receiver(...).packets()` yields Packet objects with `lost_before`
(number of packets missing right before this one) so callers can zero-fill.

As a script: prints loss / rate / level statistics, e.g. for the 10-minute test:
    python receiver.py --duration 600
"""

from __future__ import annotations

import argparse
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml

MAGIC = 0xD0A0A001
HEADER = struct.Struct("<IIIHHBBH")
assert HEADER.size == 20

CONFIG_PATH = Path(__file__).with_name("config.yaml")


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def esp_command(ip: str, cmd: str, port: int = 5006, timeout: float = 0.5, retries: int = 3) -> str | None:
    """Send a text command to the ESP32 control port; return its reply or None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        for _ in range(retries):
            s.sendto(cmd.encode(), (ip, port))
            try:
                return s.recvfrom(256)[0].decode(errors="replace").strip()
            except socket.timeout:
                continue
    return None


def apply_hpf_option(ip: str, hpf: str | None, port: int = 5006) -> bool | None:
    """Set ('on'/'off') or just query (None) the firmware high-pass filter. Returns its state."""
    cmd = {"on": "HPF 1", "off": "HPF 0", None: "HPF?"}[hpf]
    r = esp_command(ip, cmd, port)
    if r is None or not r.startswith("HPF"):
        return None
    return r.endswith("1")


@dataclass
class Packet:
    seq: int
    t_us: int
    sample_rate: int
    data: np.ndarray        # shape (frames, channels), int16
    lost_before: int        # packets missing between the previous packet and this one
    addr: tuple


class Receiver:
    # Larger seq jumps are treated as a stream restart instead of a loss to zero-fill.
    MAX_GAP_PACKETS = 1000

    def __init__(self, port: int, rcvbuf: int = 8 << 20, bind: str = "0.0.0.0"):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        self.rcvbuf = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        self.sock.bind((bind, port))
        self.sock.settimeout(1.0)
        self.expected_seq: int | None = None
        self.source: str | None = None      # locked to the first sender's IP
        # Counters
        self.received = 0
        self.lost = 0
        self.out_of_order = 0
        self.bad = 0
        self.foreign = 0                    # packets from other senders, ignored
        self.restarts = 0

    def packets(self):
        """Yield Packet objects; yields None on a 1 s timeout so callers can report."""
        while True:
            try:
                buf, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                yield None
                continue
            if len(buf) < HEADER.size:
                self.bad += 1
                continue
            magic, seq, t_us, fs, frames, ch, bits, _ = HEADER.unpack_from(buf)
            if magic != MAGIC or bits != 16 or len(buf) != HEADER.size + frames * ch * 2:
                self.bad += 1
                continue
            if self.source is None:
                self.source = addr[0]
            elif addr[0] != self.source:
                self.foreign += 1
                continue

            lost = 0
            if self.expected_seq is not None:
                gap = (seq - self.expected_seq) & 0xFFFFFFFF
                if gap == 0:
                    pass
                elif gap <= self.MAX_GAP_PACKETS:
                    lost = gap
                elif gap >= 0x80000000 and (0x100000000 - gap) <= self.MAX_GAP_PACKETS:
                    self.out_of_order += 1      # late / duplicate packet: drop it
                    continue
                else:
                    self.restarts += 1          # reboot or long outage: resync, no zero-fill
            self.expected_seq = (seq + 1) & 0xFFFFFFFF
            self.lost += lost
            self.received += 1

            data = np.frombuffer(buf, dtype="<i2", offset=HEADER.size).reshape(frames, ch)
            yield Packet(seq, t_us, fs, data, lost, addr)


def dbfs(x: np.ndarray) -> np.ndarray:
    """Per-channel AC RMS in dBFS (int16 full scale)."""
    x = x.astype(np.float64)
    rms = np.sqrt(np.mean((x - x.mean(axis=0)) ** 2, axis=0))
    return 20 * np.log10(np.maximum(rms, 1e-9) / 32768.0)


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=cfg["network"]["udp_port"])
    ap.add_argument("--duration", type=float, default=0, help="seconds, 0 = until Ctrl+C")
    ap.add_argument("--interval", type=float, default=2.0, help="report interval, seconds")
    args = ap.parse_args()

    rx = Receiver(args.port, cfg["network"]["rcvbuf_bytes"])
    print(f"Listening on UDP :{args.port}  (SO_RCVBUF = {rx.rcvbuf} B)")

    t_start = None
    t_last = time.monotonic()
    win_rx = win_lost = 0
    win_chunks: list[np.ndarray] = []
    max_gap = 0
    sender = None
    fs = None
    t_us_first = seq_first = None
    last_pkt = None

    try:
        for p in rx.packets():
            now = time.monotonic()
            if p is not None:
                if t_start is None:
                    t_start = now
                    sender, fs = p.addr[0], p.sample_rate
                    t_us_first, seq_first = p.t_us, p.seq
                    print(f"Stream from {sender}: fs={fs} Hz, {p.data.shape[0]} frames x {p.data.shape[1]} ch")
                win_rx += 1
                win_lost += p.lost_before
                max_gap = max(max_gap, p.lost_before)
                win_chunks.append(p.data)
                last_pkt = p

            if now - t_last >= args.interval:
                dt = now - t_last
                if win_chunks:
                    lv = dbfs(np.concatenate(win_chunks))
                    lv_s = " ".join(f"M{i + 1} {v:6.1f}" for i, v in enumerate(lv))
                else:
                    lv_s = "-- no data --"
                tot = rx.received + rx.lost
                loss_pct = 100.0 * rx.lost / tot if tot else 0.0
                el = now - t_start if t_start else 0.0
                print(f"[{el:7.1f}s] {win_rx / dt:6.1f} pkt/s  lost {win_lost:4d} (total {rx.lost}, "
                      f"{loss_pct:.3f}%, max burst {max_gap})  ooo {rx.out_of_order} bad {rx.bad} foreign {rx.foreign} "
                      f"restarts {rx.restarts} | dBFS {lv_s}")
                t_last, win_rx, win_lost, win_chunks = now, 0, 0, []

            if args.duration and t_start and now - t_start >= args.duration:
                break
    except KeyboardInterrupt:
        pass

    # Summary
    print("\n=== Summary ===")
    if t_start is None:
        print("No packets received.")
        return
    el = time.monotonic() - t_start
    tot = rx.received + rx.lost
    print(f"duration        : {el:.1f} s")
    print(f"received        : {rx.received} packets")
    print(f"lost            : {rx.lost} packets ({100.0 * rx.lost / tot:.4f}%), max burst {max_gap}")
    print(f"out-of-order    : {rx.out_of_order}   bad: {rx.bad}   foreign: {rx.foreign}   restarts: {rx.restarts}")
    if last_pkt is not None and last_pkt.seq > seq_first and fs:
        # Compare ESP32 clock (t_us) against the nominal sample count -> effective fs.
        n_frames = (last_pkt.seq - seq_first) * last_pkt.data.shape[0]
        dt_dev = ((last_pkt.t_us - t_us_first) & 0xFFFFFFFF) / 1e6
        if dt_dev > 0:
            print(f"effective fs    : {n_frames / dt_dev:.2f} Hz (by ESP32 timer, nominal {fs})")


if __name__ == "__main__":
    main()
