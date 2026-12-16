"""USB serial receiver for the ESP32 4-mic stream.

Frames on the wire (little-endian, see CLAUDE.md):
  audio  magic 0xD0A0A001 u32 | seq u32 | t_us u32 | sample_rate u16 | frames u16 |
         channels u8 | bits u8 | crc u16 | payload int16[frames * channels]
  text   magic 0xD0A0A002 u32 | len u16 | crc u16 | "R:<command reply>" or "L:<log line>"
CRC-16/CCITT-FALSE covers the header bytes before the crc field plus the payload.

As a library: `Receiver(...).packets()` yields Packet objects with `lost_before`
(number of packets missing right before this one) so callers can zero-fill.

As a script: prints loss / rate / level statistics and the ESP32 log lines, e.g.
for the 10-minute test:
    python receiver.py --duration 600
    python receiver.py --cmd SYNC --duration 10     # send a command first
"""

from __future__ import annotations

import argparse
import queue
import struct
import sys
import threading
import time
from binascii import crc_hqx
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import serial
import yaml
from serial.tools import list_ports

MAGIC_AUDIO = 0xD0A0A001
MAGIC_TEXT = 0xD0A0A002
HEADER = struct.Struct("<IIIHHBBH")
TEXT_HEADER = struct.Struct("<IHH")
assert HEADER.size == 20 and TEXT_HEADER.size == 8
MAGIC_TAIL = b"\xa0\xa0\xd0"      # both magics on the wire: <01|02> a0 a0 d0
MAX_FRAMES, MAX_CHANNELS, MAX_TEXT = 512, 8, 512   # sanity limits for a header

USB_IDS = {(0x10C4, 0xEA60)}        # CP2102

CONFIG_PATH = Path(__file__).with_name("config.yaml")


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def find_port() -> str:
    """Device name of the only connected CP2102 board."""
    found = [p.device for p in list_ports.comports() if (p.vid, p.pid) in USB_IDS]
    if len(found) == 1:
        return found[0]
    if not found:
        sys.exit("No CP2102 serial port found. Is the ESP32 plugged in? Otherwise pass --port.")
    sys.exit(f"Several CP2102 ports found ({', '.join(found)}); choose one with --port.")


def encode_audio(seq: int, t_us: int, fs: int, data: np.ndarray) -> bytes:
    """Audio frame from int16 data of shape (frames, channels). Used by the simulator."""
    payload = data.astype("<i2").tobytes()
    head = HEADER.pack(MAGIC_AUDIO, seq, t_us, fs, data.shape[0], data.shape[1], 16, 0)[:-2]
    return head + struct.pack("<H", crc_hqx(payload, crc_hqx(head, 0xFFFF))) + payload


def encode_text(text: str) -> bytes:
    payload = text.encode()
    head = TEXT_HEADER.pack(MAGIC_TEXT, len(payload), 0)[:-2]
    return head + struct.pack("<H", crc_hqx(payload, crc_hqx(head, 0xFFFF))) + payload


class FrameParser:
    """Finds frames in a byte stream; resynchronizes on the magic after garbage."""

    def __init__(self):
        self.buf = bytearray()
        self.bad = 0            # frames with a wrong CRC
        self.skipped = 0        # bytes outside of any valid frame (boot text, damaged frames)

    def _skip(self, n: int):
        self.skipped += n
        del self.buf[:n]

    def feed(self, chunk: bytes):
        """Yield (header tuple, payload) for audio frames and (None, text) for text frames."""
        buf = self.buf
        buf += chunk
        while True:
            i = buf.find(MAGIC_TAIL, 1)
            if i < 0:
                if len(buf) > 3:
                    self._skip(len(buf) - 3)    # the end may hold the start of a magic
                return
            if i > 1:
                self._skip(i - 1)
            kind = buf[0]
            hs = HEADER if kind == 1 else TEXT_HEADER
            if kind not in (1, 2):
                self._skip(1)
                continue
            if len(buf) < hs.size:
                return
            h = hs.unpack_from(buf)
            if kind == 1:
                ok = h[6] == 16 and 1 <= h[4] <= MAX_FRAMES and 1 <= h[5] <= MAX_CHANNELS
                total = hs.size + h[4] * h[5] * 2
            else:
                ok = 1 <= h[1] <= MAX_TEXT
                total = hs.size + h[1]
            if not ok:
                self._skip(1)
                continue
            if len(buf) < total:
                return
            frame = bytes(buf[:total])
            if crc_hqx(frame[hs.size:], crc_hqx(frame[: hs.size - 2], 0xFFFF)) != h[-1]:
                self.bad += 1
                self._skip(1)       # rescan: the next frame may start inside this one
                continue
            del buf[:total]
            if kind == 1:
                yield h, frame[hs.size:]
            else:
                yield None, frame[hs.size:].decode(errors="replace")


@dataclass
class Packet:
    seq: int
    t_us: int
    sample_rate: int
    data: np.ndarray        # shape (frames, channels), int16
    lost_before: int        # packets missing between the previous packet and this one


class Receiver:
    """Reads the serial port in a background thread, so slow callers do not lose data."""

    # Larger seq jumps are treated as a stream restart instead of a loss to zero-fill.
    MAX_GAP_PACKETS = 1000

    def __init__(self, port: str = "auto", baudrate: int = 921600):
        self.port = find_port() if port == "auto" else port
        try:
            # Accepts pyserial URLs too (socket://host:port for tools/fake_sender.py).
            # exclusive: a second program on the same port would steal bytes.
            self.ser = serial.serial_for_url(self.port, baudrate=baudrate, timeout=0.2, exclusive=True)
            self.ser.reset_input_buffer()
        except (serial.SerialException, OSError) as e:
            sys.exit(f"Cannot open {self.port}: {e}\nOnly one program can use the port at a time.")
        self.parser = FrameParser()
        self.frames: queue.Queue = queue.Queue()    # (header, payload); None = port closed
        self.replies: queue.Queue = queue.Queue()
        self.logs: deque = deque(maxlen=100)        # unread ESP32 log lines
        self.expected_seq: int | None = None
        # Counters
        self.received = 0
        self.lost = 0
        self.restarts = 0
        self.error: str | None = None               # set when the port is lost
        threading.Thread(target=self._read_loop, daemon=True).start()

    @property
    def bad(self) -> int:
        return self.parser.bad

    def _read_loop(self):
        try:
            while True:
                for h, body in self.parser.feed(self.ser.read(512)):
                    if h is not None:
                        self.frames.put((h, body))
                    elif body.startswith("R:"):
                        self.replies.put(body[2:])
                    else:
                        self.logs.append(body[2:])
        except Exception as e:      # unplugged, simulator finished, ...
            self.error = str(e) or type(e).__name__
            self.frames.put(None)

    def command(self, cmd: str, timeout: float = 0.5, retries: int = 3) -> str | None:
        """Send a text command to the ESP32; return its reply or None."""
        while not self.replies.empty():
            self.replies.get_nowait()
        for _ in range(retries):
            try:
                self.ser.write(f"\n{cmd}\n".encode())
                return self.replies.get(timeout=timeout)
            except queue.Empty:
                continue
            except (serial.SerialException, OSError):
                return None
        return None

    def apply_hpf_option(self, hpf: str | None) -> bool | None:
        """Set ('on'/'off') or just query (None) the firmware high-pass filter. Returns its state."""
        r = self.command({"on": "HPF 1", "off": "HPF 0", None: "HPF?"}[hpf])
        if r is None or not r.startswith("HPF"):
            return None
        return r.endswith("1")

    def packets(self):
        """Yield Packet objects; yields None after 1 s without data so callers can
        report. Ends when the port is lost (see `error`)."""
        while True:
            try:
                item = self.frames.get(timeout=1.0)
            except queue.Empty:
                yield None
                continue
            if item is None:
                print(f"Serial port lost: {self.error}")
                return
            (_, seq, t_us, fs, frames, ch, _, _), payload = item

            lost = 0
            if self.expected_seq is not None:
                gap = (seq - self.expected_seq) & 0xFFFFFFFF
                if gap <= self.MAX_GAP_PACKETS:
                    lost = gap
                else:
                    # A serial line cannot reorder, so a backward jump is always a reboot.
                    self.restarts += 1
            self.expected_seq = (seq + 1) & 0xFFFFFFFF
            self.lost += lost
            self.received += 1

            data = np.frombuffer(payload, dtype="<i2").reshape(frames, ch)
            yield Packet(seq, t_us, fs, data, lost)


def add_port_argument(ap: argparse.ArgumentParser, cfg: dict):
    ap.add_argument("--port", default=cfg["serial"]["port"],
                    help="serial device, 'auto', or socket://host:port (simulator)")


def dbfs(x: np.ndarray) -> np.ndarray:
    """Per-channel AC RMS in dBFS (int16 full scale)."""
    x = x.astype(np.float64)
    rms = np.sqrt(np.mean((x - x.mean(axis=0)) ** 2, axis=0))
    return 20 * np.log10(np.maximum(rms, 1e-9) / 32768.0)


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_port_argument(ap, cfg)
    ap.add_argument("--cmd", default=None, help='command to send first, e.g. "SYNC" or "HPF?"')
    ap.add_argument("--duration", type=float, default=0, help="seconds, 0 = until Ctrl+C")
    ap.add_argument("--interval", type=float, default=2.0, help="report interval, seconds")
    args = ap.parse_args()

    rx = Receiver(args.port, cfg["serial"]["baudrate"])
    print(f"Reading {rx.port} at {cfg['serial']['baudrate']} baud")

    t_start = None
    t_last = time.monotonic()
    win_rx = win_lost = 0
    win_chunks: list[np.ndarray] = []
    max_gap = 0
    fs = None
    t_us_first = seq_first = None
    restarts = 0
    last_pkt = None

    try:
        for p in rx.packets():
            now = time.monotonic()
            if p is not None:
                if t_start is None:
                    t_start = now
                    fs = p.sample_rate
                    t_us_first, seq_first = p.t_us, p.seq
                    print(f"Stream: fs={fs} Hz, {p.data.shape[0]} frames x {p.data.shape[1]} ch")
                    if args.cmd:
                        print(f"{args.cmd} -> {rx.command(args.cmd) or 'no reply'}")
                elif rx.restarts != restarts:       # ESP32 rebooted: restart the clock comparison
                    t_us_first, seq_first = p.t_us, p.seq
                restarts = rx.restarts
                win_rx += 1
                win_lost += p.lost_before
                max_gap = max(max_gap, p.lost_before)
                win_chunks.append(p.data)
                last_pkt = p

            while rx.logs:
                print(f"  [esp32] {rx.logs.popleft()}")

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
                      f"{loss_pct:.3f}%, max burst {max_gap})  badCRC {rx.bad} "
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
    print(f"bad CRC         : {rx.bad} frames   skipped: {rx.parser.skipped} B   restarts: {rx.restarts}")
    if last_pkt is not None and last_pkt.seq > seq_first and fs:
        # Compare ESP32 clock (t_us) against the nominal sample count -> effective fs.
        n_frames = (last_pkt.seq - seq_first) * last_pkt.data.shape[0]
        dt_dev = ((last_pkt.t_us - t_us_first) & 0xFFFFFFFF) / 1e6
        if dt_dev > 0:
            print(f"effective fs    : {n_frames / dt_dev:.2f} Hz (by ESP32 timer, nominal {fs})")


if __name__ == "__main__":
    main()
