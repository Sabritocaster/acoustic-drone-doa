# Acoustic Drone Direction-of-Arrival (DOA) — ESP32 + 4x INMP441

Communicate with the user in **Turkish**. Code, comments, identifiers and commit messages in English.

## Goal

Detect the **direction** (azimuth, and elevation if feasible) of drones from their sound using a low-cost 4-microphone array, stream raw audio to a Mac over **UDP (Wi-Fi)**, and visualize and record it there. Distance is **out of scope** for a single array (see "Non-goals"). Recordings are always saved raw (4-channel WAV) for offline analysis. (A comparison against the advisor's ReSpeaker array was dropped on 2026-11-06.)

Target range is 50 m, but treat that as a stretch goal. Validate at 10–20 m first.

## Hardware

- MCU: **ESP32-WROOM-32** (original ESP32, not S3). Board has a CP2102 USB-UART (programming + logs only).
- Mics: 4x **INMP441** (I2S, 24-bit in a 32-bit slot, left-justified), square layout. Specified as 3.75 cm diameter. Acoustic calibration on 2026-11-13 measured **r ≈ 2.0 cm** (consistent with the spec); a 2026-11-06 fit gave r ≈ 4.05 cm and is no longer valid (setup may have changed). `host/config.yaml` stores the fitted position of each RECORDED channel (keys M1..M4 = WAV channel order), so channel order/orientation quirks are absorbed there; on 2026-11-13 the channels sat at ch1 ≈ left, ch2 ≈ back, ch3 ≈ right, ch4 ≈ front relative to the 0° used in the calibration recordings. Spacing is meant to become adjustable later (10–20 cm gives much better angular resolution), so never hardcode geometry; keep it in config.
- Axis convention: azimuth 0° = toward M1 (front), positive clockwise seen from above. Mic positions with radius r: M1 (0, +r), M2 (+r, 0), M3 (0, -r), M4 (-r, 0).

### Wiring (do not change without asking the user)

| Line | M1 Front | M2 Right | M3 Back | M4 Left |
|---|---|---|---|---|
| VDD | 3V3 | 3V3 | 3V3 | 3V3 |
| GND | GND | GND | GND | GND |
| SCK | GPIO26 | GPIO26 | GPIO26 | GPIO26 |
| WS | GPIO25 | GPIO25 | GPIO25 | GPIO25 |
| SD | GPIO33 | GPIO33 | GPIO32 | GPIO32 |
| L/R | GND | 3V3 | GND | 3V3 |

- 100 kΩ pull-down from each SD line (GPIO33, GPIO32) to GND.
- Second I2S port gets BCLK/WS from GPIO26/GPIO25 **inside the chip** (GPIO matrix, `I2S1_CLK_INTERNAL = 1`, since 2026-11-13). The former external jumpers GPIO26 → GPIO27 and GPIO25 → GPIO14 are no longer needed; if still fitted they are harmless (GPIO27/14 stay unconfigured inputs). Flaky jumpers were the likely cause of the slave port losing clock and drifting out of sync.

## I2S architecture (important)

An ESP32 I2S port has one data-in pin, so two ports are needed:

- **I2S_NUM_0 = master RX**: drives BCLK=GPIO26, WS=GPIO25, data in = GPIO33. Slot L = M1, slot R = M2.
- **I2S_NUM_1 = slave RX**: BCLK/WS internally from GPIO26/GPIO25 (GPIO matrix), data in = GPIO32. Slot L = M3, slot R = M4. (Legacy option `I2S1_CLK_INTERNAL = 0`: BCLK in = GPIO27, WS in = GPIO14 via jumpers.)
- Both share the same physical clock, so the 4 channels are sample-synchronous. Verify with a clap test: all 4 channels should show the onset at the same sample index (± expected acoustic delay). Correct any fixed 1-sample offset in firmware if found.
- Format: 32-bit slots, 24-bit data. Convert to int16 with a **configurable shift + clamp** (start with `>> 14`, tune). The INMP441 output level is low, so don't blindly take the top 16 bits.
- INMP441 on original ESP32 sometimes needs MSB-format / channel-swap tweaks instead of pure Philips. Check with test tones/claps, don't assume.
- **Measured on this hardware (2026-11-06, known-azimuth recordings + `tools/calibrate.py`):** on both ports the even buffer index holds the R mic and the odd index the L mic, and the odd slot is one frame early. Fixed in firmware with `I2S*_SWAP_LR = 1` and `I2S_ODD_SLOT_DELAY = 1`. On 2026-11-06 the two ports started on the same frame; on 2026-11-13 they were 909–1228 frames apart (always < DMA_BUF_COUNT×DMA_BUF_LEN), caused by the two RX queues being paired one or more DMA buffers apart (hardware frame phase was equal). `i2s_resync()` (at boot, after any read error, and on the `SYNC` command) stops/drains/restarts both ports, timestamps DMA buffer completions for 400 ms, then drains both queues at the instant halfway between completions so the next buffers pair correctly; a measured sub-buffer phase ≥ 2.5 frames is compensated by delaying one port in software (smaller values are timing-measurement bias, ~1 frame, and are only printed as `ALIGN`). Verified 2026-11-13: 3 resets all aligned (0–1 frame), stable over 40 s. Check alignment of any recording with `tools/inspect_wav.py` ("I2S port alignment" line).

Channel order in all data: `[M1, M2, M3, M4]` = `[I2S0-L, I2S0-R, I2S1-L, I2S1-R]`.

## Firmware stack

- VS Code + **PlatformIO**, Arduino framework.
- Use Arduino-ESP32 **core 2.0.x** (legacy `driver/i2s.h`, `I2S_MODE_SLAVE` on `I2S_NUM_1`). Verify in `pio` output that `framework-arduinoespressif32` is 2.0.x. Do not migrate to core 3.x / `i2s_std` unless the user asks.
- Commands: `pio run`, `pio run -t upload`, `pio device monitor -b 115200`.
- Wi-Fi credentials and Mac IP/port in `firmware/include/secrets.h` (gitignored). Provide `secrets.example.h`.

## Data path: UDP

- Sample rate is a compile-time config. Bring-up at **16 kHz**, then **32 kHz**, goal **48 kHz** (3 Mbps payload at 48 kHz, which is near the practical ESP32 Wi-Fi UDP limit; 32 kHz has comfortable margin).
- 16-bit samples, 4 channels interleaved per frame.
- `WiFi.setSleep(false)`, 2.4 GHz only. Prefer a dedicated router; ESP32 soft-AP is an alternative.
- Two FreeRTOS tasks with a queue/ring buffer: I2S reader (core 1) and UDP sender (core 0). **No `Serial.print` and no heap allocation in the streaming path.**
- All 4 channels of a frame ALWAYS travel in the same packet so packet loss never misaligns channels.

### Packet format (little-endian, packed)

```
offset size field
0      4    magic        = 0xD0A0A001
4      4    seq          (uint32, increments per packet)
8      4    t_us         (uint32, esp_timer µs at first frame of packet)
12     2    sample_rate  (Hz)
14     2    frames       (frames in this packet, default 160)
16     1    channels     (= 4)
17     1    bits         (= 16)
18     2    reserved
20     ...  payload: frames * channels * int16, interleaved [M1,M2,M3,M4]
```

Default 160 frames x 4 ch x 2 B = 1280 B payload + 20 B header (< MTU). UDP port 5005.

Receiver detects loss from `seq` gaps. Lost packets are zero-filled in recordings and the corresponding DOA windows are skipped, not processed.

(A wired UART transport was considered; if added later, reuse the exact same frame format.)

### Control channel and high-pass filter

- The firmware applies an optional 20 Hz high-pass (two cascaded 1st-order DC blockers, identical on all channels) before the int16 conversion, so sub-audio drift does not clip. Default on (`HPF_DEFAULT_ON`).
- Text commands over UDP to the ESP32 on port **5006** (`CTRL_PORT`), or typed into the serial monitor: `HPF 1`, `HPF 0`, `HPF?`, `SYNC` (re-align the two I2S ports). The reply is the new state, e.g. `HPF 1`, or `SYNC OK`.
- Host: `recorder.py` / `viz.py` take `--hpf on|off`. The state is always queried and stored as `"hpf"` in the recording's JSON metadata. The stream packet format is unchanged.

## Mac side (Python 3.11+)

Dependencies: numpy, scipy, soundfile, pyroomacoustics, pyqtgraph + PyQt (or matplotlib), pyyaml, pyserial (only if wired transport is added).

```
host/
  config.yaml     # fs, mic geometry, ports, filter band, window/hop
  receiver.py     # UDP socket (SO_RCVBUF >= 4 MB), seq/loss tracking
  recorder.py     # raw 4-channel WAV (int16) into ../recordings/
  doa.py          # GCC-PHAT, SRP-PHAT (and MUSIC) on mic geometry
  viz.py          # live polar plot, angle-vs-time, spectrogram
  tools/          # offline DOA on WAV, packet-loss stats, calibration
```

Processing defaults: band-pass ~200 Hz–4 kHz (below Nyquist), windows ~4096 samples with 50% hop, SRP-PHAT over a 1° azimuth grid (add elevation grid for source above the array plane), sub-sample interpolation in GCC-PHAT, then median/Kalman smoothing of the angle. Always record raw audio in parallel with live processing.

## Expected performance (set expectations)

- Angular resolution depends strongly on aperture. At 3.75 cm the raw one-sample angular step is about 11° at 48 kHz and 33° at 16 kHz (worst case); sub-sample interpolation improves this several-fold at good SNR. Increasing spacing to 10–20 cm helps more than raising the sample rate.
- INMP441 SNR (~61 dB) and low sensitivity limit range. 50 m may not be reachable for small drones.
- A planar array resolves a source above the plane; below-plane sources are mirrored.

## Non-goals (for now)

- **Distance estimation** from a single array is not feasible. A later option is triangulation with two arrays/nodes separated by a baseline (bearing intersection).
- No on-device DOA processing; the ESP32 only captures and streams.

## Test plan (follow in order, one step at a time)

1. M1+M2 only on I2S0: confirm both channels toggle with sound, check levels.
2. Add I2S1 slave (M3+M4): clap test for sample alignment and channel order.
3. Stream over UDP at 16 kHz with sequence counters: measure packet loss over 10 minutes.
4. Host receiver + WAV recorder; verify recorded channels in an audio editor.
5. Offline DOA on recordings with a phone playing drone sound from known angles (0°, 90°, 180°, 270°); calibrate mic order and sign conventions.
6. Live visualization.
7. Raise sample rate (32/48 kHz), widen mic spacing, test with a real drone at increasing distance.

## Working rules for Claude

- You cannot see or touch the hardware. After each firmware step, tell the user exactly what to run and what output to paste back. Don't assume it worked.
- Make small, incremental changes; keep the project compiling after every step.
- Ask before changing pin assignments, sample rate defaults or the packet format. If the packet format changes, update this file in the same change.
- Never commit `secrets.h` or large recordings (use `.gitignore`).
- When unsure about an ESP32/INMP441 quirk, propose a quick experiment rather than guessing.