# Detailed Guide

Setup, operation, calibration and reference for the acoustic direction-finding system. For an overview, see the [README](../README.md).

- [Hardware](#hardware)
- [Firmware setup](#firmware-setup)
- [Running the host software](#running-the-host-software)
- [Configuration](#configuration)
- [Calibration](#calibration)
- [Packet format](#packet-format)
- [Control commands](#control-commands)
- [Troubleshooting](#troubleshooting)

## Hardware

The wiring table is in the [README](../README.md#hardware). Also connect a 100 kΩ pull-down resistor from GPIO33 to GND and another from GPIO32 to GND.

### Why two I2S ports

An ESP32 I2S port has one data input, and each data line carries two microphones. Four microphones therefore need both ports. The L/R pin selects which half of the frame a microphone uses.

| Port | Role | BCLK | WS | Data | Microphones |
|---|---|---|---|---|---|
| I2S_NUM_0 | Master RX | GPIO26 (output) | GPIO25 (output) | GPIO33 | M1, M2 |
| I2S_NUM_1 | Slave RX | GPIO26 (internal) | GPIO25 (internal) | GPIO32 | M3, M4 |

The second port takes its clock from the first one inside the chip, so no clock jumpers are needed. The firmware aligns the two ports at every boot.

### Layout and angle convention

Place the microphones in a square, all facing the same way, with the sound ports uncovered.

```
        Seen from above

              0°
              M1 (front)
               ●
   270° M4 ●   +   ● M2  90°
               ●
              M3 (back)
             180°
```

- Azimuth increases clockwise when seen from above.
- Axes: x points right, y points front, z points up.
- Channel order in all data is `[M1, M2, M3, M4]`.

`host/config.yaml` stores the measured position of each **recorded channel**, which may differ from the nominal layout above. In the calibration of 16 December 2026, the channels matched the nominal layout, about 4 cm from the center. Reported angles are relative to the direction used as 0° during calibration.

## Firmware setup

Connect the board by USB, then build and upload:

```bash
cd firmware
pio run -t upload
```

Close any program that uses the serial port before uploading. Then check the stream from the `host/` folder (install the dependencies first, see below):

```bash
python3 receiver.py --duration 20
```

The output should include lines like these:

```
Stream: fs=10000 Hz, 160 frames x 4 ch
  [esp32] t=   6399 ms | pkts 170 sent 170 | poolDrop 0 | rdErr 0 0 | resync 0 | clip 0 | qMax 1 | HPF 1
[    2.0s]   62.5 pkt/s  lost    0 (total 0, 0.000%, max burst 0)  badCRC 0 restarts 0 | dBFS M1 ...
```

The port carries binary audio, so the PlatformIO serial monitor shows unreadable characters. Use `receiver.py` instead; it prints the ESP32 status lines.

The firmware uses the legacy I2S driver and needs Arduino-ESP32 **core 2.0.x**. `platformio.ini` pins `espressif32@6.9.0` for this reason; do not upgrade it without migrating the I2S code.

## Running the host software

Install the dependencies once:

```bash
cd host
python3 -m pip install -r requirements.txt
```

Run all commands below from `host/`. The scripts find the board by its CP2102 chip; use `--port` to choose a device yourself. `viz.py`, `recorder.py` and `receiver.py` share one serial port, so **run only one of them at a time**.

### Live display

```bash
python3 viz.py --hpf on --label demo
```

Raw audio is recorded while the window is open. Add `--no-record` to turn that off.

| Panel | Meaning |
|---|---|
| Polar plot | The array seen from above. The red arrow is the estimated azimuth; it turns gray when the sound is too quiet |
| Blue curve | SRP-PHAT score for each direction. Farther from the center means more likely; it does not show loudness |
| Azimuth over time | Estimates from the last 30 seconds |
| Spectrogram | Average of the four channels. Dashed lines mark the frequency band in use |
| Levels and status | Channel levels, packet loss, filter state and recording file |

| Option | Default | Meaning |
|---|---|---|
| `--min-dbfs` | -50 | Level below which the angle is shown in gray |
| `--smooth` | 5 | Median over the last N estimates |
| `--window` | from `config.yaml` | Samples per direction estimate |

### Quick direction check

Do this before any important measurement or demo. Run `python3 viz.py --no-record` and play white noise from a phone near the array.

1. Hold the phone in the direction used as 0° during calibration. The arrow should point to about 0°.
2. Move it a quarter turn clockwise, seen from above. The arrow should point to about 90°.

If the angles are offset or mirrored, [recalibrate](#calibration).

### Recording

```bash
python3 recorder.py --duration 60 --label test --hpf on
```

This writes two files to `recordings/`:

- `<timestamp>_<label>.wav`: four channels, 16-bit
- `<timestamp>_<label>.json`: sample rate, microphone positions, packet loss, gaps and filter state

Lost packets are filled with zeros to keep the timeline intact, and offline direction finding skips those sections.

### Tools

| Command | Purpose |
|---|---|
| `python3 receiver.py --duration 600` | Measures packet loss and prints a summary |
| `python3 tools/inspect_wav.py <wav>` | Checks channel levels, clipping, correlation and I2S port alignment |
| `python3 tools/offline_doa.py <wav> --plot` | Estimates azimuth over a recording and saves a PNG plot |
| `python3 tools/calibrate.py <wav...>` | Measures channel order, channel delays and microphone positions |
| `python3 tools/fake_sender.py --rotate 30 --seconds 60` | Simulates a rotating source without hardware |

The simulator waits for a client. To view it, run `python3 viz.py --port socket://localhost:5015 --no-record` in another terminal.

## Configuration

### Firmware: `firmware/include/config.h`

Upload the firmware again after changing any of these.

| Setting | Value | Meaning |
|---|---|---|
| `SAMPLE_RATE_HZ` | 10000 | Sample rate. Uses 88% of the serial line; the build fails if a rate does not fit |
| `SERIAL_BAUD` | 921600 | Serial speed. The CP2102 supports up to about 1 Mbaud |
| `SAMPLE_SHIFT` | 14 | Right shift from 32-bit samples to int16. Increase it if clipping is frequent |
| `I2S0_SWAP_LR`, `I2S1_SWAP_LR` | 1 | Left/right channel mapping of each port |
| `I2S_ODD_SLOT_DELAY` | 1 | Delays the odd slot by one sample to align the channels |
| `I2S1_CLK_INTERNAL` | 1 | Routes the second port's clock inside the chip |
| `HPF_DEFAULT_ON` | 1 | High-pass filter state at boot |
| `HPF_CUTOFF_HZ` | 20 | High-pass cutoff frequency |
| `DMA_BUF_LEN` | 160 | Frames per DMA buffer and per packet |

The 20 Hz high-pass filter stops very low-frequency drift from clipping the int16 samples. It is identical on all channels, so it does not affect direction finding.

### Host: `host/config.yaml`

| Setting | Meaning |
|---|---|
| `serial.port` | `auto`, or a device such as `/dev/cu.usbserial-0001` |
| `serial.baudrate` | Must match `SERIAL_BAUD` in the firmware |
| `array.mics` | Position of each recorded channel, in meters |
| `array.speed_of_sound` | Speed of sound in m/s, default 343 |
| `processing.bandpass_hz` | Frequency band used for direction finding, default 200–4000 Hz |
| `processing.window`, `processing.hop` | Window length and step, default 4096 and 2048 samples |
| `processing.azimuth_step_deg` | Azimuth search step, default 1° |
| `calibration.channel_delay_samples` | Remaining delay of each channel, normally close to zero |
| `calibration.sample_rate` | Sample rate of the recordings used for that calibration |
| `recording.dir` | Output folder for recordings |

## Calibration

Calibrate when you build a new array, change the microphone positions, or get wrong angles.

1. Lay the array flat on a table and do not touch it while recording.
2. Place a phone 40–50 cm from the center, at the same height, with its speaker facing the array. Stay away from walls and large objects; at 1 m, echoes dominated in our indoor tests.
3. Play white noise and record 15 seconds from each direction. The `azNNN` label tells the tool the true angle.

   ```bash
   python3 recorder.py --duration 15 --label az000 --hpf on
   python3 recorder.py --duration 15 --label az090 --hpf on
   python3 recorder.py --duration 15 --label az180 --hpf on
   python3 recorder.py --duration 15 --label az270 --hpf on
   ```

4. Move older `az` recordings out of `recordings/`, then run:

   ```bash
   python3 tools/calibrate.py ../recordings/*_az000.wav ../recordings/*_az090.wav ../recordings/*_az180.wav ../recordings/*_az270.wav
   ```

5. Read the **Free geometry fit** section of the output:

   | Value | Expected | Otherwise |
   |---|---|---|
   | `residual` | Below 0.5 samples | The room may be too reverberant or the source may have moved; record again |
   | `x cm`, `y cm`, `radius cm` | Match `config.yaml` | Update `array.mics`, converting to meters |
   | `delay d` | Close to zero | Put small values in `calibration.channel_delay_samples` and set `calibration.sample_rate`; fix whole-sample offsets in the firmware |

6. Record one more known angle, such as 45°, and check it with `tools/offline_doa.py`.

## Packet format

The serial line runs at 921600 baud, 8N1. All values are little-endian. An audio packet holds a 20-byte header and, by default, 1280 bytes of audio.

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | `magic` = `0xD0A0A001` |
| 4 | 4 | `seq`, increases by one per packet |
| 8 | 4 | `t_us`, time of the first frame in µs |
| 12 | 2 | `sample_rate` in Hz |
| 14 | 2 | `frames` in this packet, default 160 |
| 16 | 1 | `channels` = 4 |
| 17 | 1 | `bits` = 16 |
| 18 | 2 | `crc` of bytes 0–17 and the audio |
| 20 | … | int16 samples, interleaved `[M1, M2, M3, M4]` |

Status lines and command replies use a shorter text packet:

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | `magic` = `0xD0A0A002` |
| 4 | 2 | `len`, number of text bytes |
| 6 | 2 | `crc` of bytes 0–5 and the text |
| 8 | … | text, starting with `R:` (reply) or `L:` (status line) |

The checksum is CRC-16/CCITT-FALSE. The receiver drops packets with a wrong checksum and detects loss from gaps in `seq`.

## Control commands

Send these with `receiver.py`, for example `python3 receiver.py --cmd SYNC --duration 10`.

| Command | Effect | Reply |
|---|---|---|
| `HPF 1` / `HPF 0` | Turns the high-pass filter on or off until the next reboot | New state |
| `HPF?` | Reads the filter state | `HPF 1` or `HPF 0` |
| `SYNC` | Realigns the two I2S ports, leaving a gap of about 0.4 s in the stream | `SYNC OK` |

`recorder.py` and `viz.py` can also set the filter with `--hpf on` or `--hpf off`.

## Troubleshooting

| Symptom | What to check |
|---|---|
| `No CP2102 serial port found` | Use a USB data cable, not a charge-only one, and try another USB port |
| `Cannot open ...` | Another program is using the port. Close `viz.py`, `recorder.py`, `receiver.py` or the serial monitor |
| The port opens but no data arrives | Upload the current firmware, and check that `serial.baudrate` matches `SERIAL_BAUD` |
| `badCRC` or lost packets keep rising | Bytes are lost on the USB side. Use a shorter cable and avoid USB hubs |
| `poolDrop` keeps rising | The serial line is too slow for the sample rate. Check `SAMPLE_RATE_HZ` and `SERIAL_BAUD` |
| The second `rdErr` number rises | The second I2S port is not receiving data. Check GPIO32 and the M3/M4 wiring |
| `inspect_wav.py` reports `OUT OF SYNC` | Press EN to restart the ESP32; the ports are realigned at boot |
| One channel is unusually loud | Something may be touching the microphone or vibrating. Use `--hpf on` and run `inspect_wav.py` |
| Angles are offset or mirrored | Do the [quick direction check](#quick-direction-check), then [recalibrate](#calibration) |
| Angles jump around | The room may be reverberant or the sound too quiet. Move the source closer or make it louder |
