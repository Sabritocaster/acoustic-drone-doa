"""Simulate the ESP32 serial stream over TCP, to test the host side without hardware.

A band-limited noise source is simulated in the far field at azimuth --az
(optionally rotating at --rotate deg/s), using the mic geometry from config.yaml.

Start this first; it waits for one client and then streams. The "HPF" and "SYNC"
commands are answered like the firmware does (without any effect on the audio).

    python tools/fake_sender.py --rotate 30 --seconds 60
    python viz.py --port socket://localhost:5015 --no-record
"""

import argparse
import random
import socket
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doa import ArrayModel  # noqa: E402
from receiver import encode_audio, encode_text, load_config  # noqa: E402


def answer_commands(conn: socket.socket, state: dict):
    """Reply to complete command lines that have arrived, without blocking."""
    try:
        state["rx"] += conn.recv(256)
    except BlockingIOError:
        return
    *lines, state["rx"] = state["rx"].split(b"\n")
    for ln in lines:
        cmd = ln.decode(errors="replace").strip().upper()
        if not cmd:
            continue
        if cmd in ("HPF 1", "HPF 0"):
            state["hpf"] = cmd
        reply = state["hpf"] if cmd.startswith("HPF") else "SYNC OK" if cmd == "SYNC" else "ERR unknown command"
        send(conn, encode_text("R:" + reply))


def send(conn: socket.socket, data: bytes):
    conn.setblocking(True)
    conn.sendall(data)
    conn.setblocking(False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5015)
    ap.add_argument("--fs", type=int, default=10000)
    ap.add_argument("--frames", type=int, default=160)
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--drop", type=float, default=0.0, help="fraction of packets to skip")
    ap.add_argument("--corrupt", type=float, default=0.0, help="fraction of packets with a damaged byte")
    ap.add_argument("--az", type=float, default=0.0, help="source azimuth, deg")
    ap.add_argument("--rotate", type=float, default=0.0, help="deg/s")
    ap.add_argument("--level", type=float, default=3000.0, help="source amplitude (int16 units)")
    ap.add_argument("--noise", type=float, default=30.0, help="independent sensor noise (int16 units)")
    args = ap.parse_args()

    cfg = load_config()
    model = ArrayModel.from_config(cfg)
    pos, c = model.positions, model.c
    # The real channels have these extra delays and doa.py removes them, so add them here.
    extra = model.channel_delay / model.delay_fs * args.fs

    fs, F = args.fs, args.frames
    period = F / fs
    n_pkts = int(args.seconds / period)
    rng = np.random.default_rng(0)
    # Source signal: smoothed noise, generated in chunks, kept with margin for delays.
    src = np.zeros(0)
    src_start = -64            # sample index of src[0]
    kernel = np.hanning(5) / np.hanning(5).sum()

    srv = socket.create_server(("127.0.0.1", args.port))
    print(f"Waiting for a client: --port socket://localhost:{args.port}")
    conn, _ = srv.accept()
    conn.setblocking(False)
    state = {"rx": b"", "hpf": "HPF 1"}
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
        delay = -(u @ pos.T) / c * fs + extra                                  # (F, M) samples
        data = np.empty((F, len(pos)))
        for m in range(len(pos)):
            tpos = n - delay[:, m] - src_start
            i = np.floor(tpos).astype(int)
            fr = tpos - i
            data[:, m] = (1 - fr) * src[i] + fr * src[i + 1]
        data = data * args.level + args.noise * rng.standard_normal(data.shape)
        data = np.clip(data, -32768, 32767).astype("<i2")

        try:
            if random.random() >= args.drop:
                frame = bytearray(encode_audio(seq, int(seq * period * 1e6) & 0xFFFFFFFF, fs, data))
                if random.random() < args.corrupt:
                    frame[random.randrange(len(frame))] ^= 0x55
                send(conn, frame)
            answer_commands(conn, state)
        except (BrokenPipeError, ConnectionResetError):
            print("Client disconnected.")
            return
        delay_s = t0 + (seq + 1) * period - time.monotonic()
        if delay_s > 0:
            time.sleep(delay_s)


if __name__ == "__main__":
    main()
