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

`host/config.yaml` stores the measured position of each **recorded channel**, which may differ from the nominal layout above. In the calibration of 13 November 2026, channel 1 was on the left, 2 at the back, 3 on the right and 4 at the front, all about 2 cm from the center. Reported angles are relative to the direction used as 0° during calibration.

## Firmware setup

1. Copy `firmware/include/secrets.example.h` to `firmware/include/secrets.h` and fill it in:

   ```c
   #define WIFI_SSID "your-ssid"       // 2.4 GHz only
   #define WIFI_PASS "your-password"
   #define HOST_IP   "192.168.1.100"   // IP address of the receiving computer
   #define HOST_PORT 5005
   ```

   On macOS, `ipconfig getifaddr en0` usually prints the Wi-Fi IP address.

2. Build, upload and open the serial monitor:

   ```bash
   cd firmware
   pio run -t upload
   pio device monitor -b 115200
   ```

The output should include lines like these:

```
Wi-Fi: connected, IP 192.168.1.x, RSSI -58 dBm, channel 6
UDP  : -> 192.168.1.100:5005, 1300 B/packet, 100.0 packets/s
t=   6399 ms | pkts 170 sent 170 | poolDrop 0 sendErr 0 | rdErr 0 0 | resync 0 | clip 0 | qMax 1 | HPF 1 | RSSI -59
```

The firmware uses the legacy I2S driver and needs Arduino-ESP32 **core 2.0.x**. `platformio.ini` pins `espressif32@6.9.0` for this reason; do not upgrade it without migrating the I2S code.

## Running the host software

Install the dependencies once:

```bash
cd host
python3 -m pip install -r requirements.txt
```

Run all commands below from `host/`. The computer and the ESP32 must be on the same network. `viz.py`, `recorder.py` and `receiver.py` listen on the same UDP port, so **run only one of them at a time**.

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
| `python3 tools/fake_sender.py --port 5015 --rotate 30 --seconds 60` | Simulates a rotating source without hardware |

To view the simulator, run `python3 viz.py --port 5015 --no-record` in another terminal.

## Configuration

### Firmware: `firmware/include/config.h`

Upload the firmware again after changing any of these.

| Setting | Value | Meaning |
|---|---|---|
| `SAMPLE_RATE_HZ` | 16000 | Sample rate. 32000 and 48000 are planned; 48 kHz is close to the practical Wi-Fi limit |
| `SAMPLE_SHIFT` | 14 | Right shift from 32-bit samples to int16. Increase it if clipping is frequent |
| `I2S0_SWAP_LR`, `I2S1_SWAP_LR` | 1 | Left/right channel mapping of each port |
| `I2S_ODD_SLOT_DELAY` | 1 | Delays the odd slot by one sample to align the channels |
| `I2S1_CLK_INTERNAL` | 1 | Routes the second port's clock inside the chip |
| `HPF_DEFAULT_ON` | 1 | High-pass filter state at boot |
| `HPF_CUTOFF_HZ` | 20 | High-pass cutoff frequency |
| `DMA_BUF_LEN` | 160 | Frames per DMA buffer and per packet |
| `CTRL_PORT` | 5006 | UDP port for control commands |

The 20 Hz high-pass filter stops very low-frequency drift from clipping the int16 samples. It is identical on all channels, so it does not affect direction finding.

### Host: `host/config.yaml`

| Setting | Meaning |
|---|---|
| `network.udp_port`, `network.ctrl_port` | Must match the firmware |
| `array.mics` | Position of each recorded channel, in meters |
| `array.speed_of_sound` | Speed of sound in m/s, default 343 |
| `processing.bandpass_hz` | Frequency band used for direction finding, default 200–4000 Hz |
| `processing.window`, `processing.hop` | Window length and step, default 4096 and 2048 samples |
| `processing.azimuth_step_deg` | Azimuth search step, default 1° |
| `calibration.channel_delay_samples` | Remaining delay of each channel, normally close to zero |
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
   | `delay d` | Close to zero | Put small values in `calibration.channel_delay_samples`; fix whole-sample offsets in the firmware |

6. Record one more known angle, such as 45°, and check it with `tools/offline_doa.py`.

## Packet format

Packets are little-endian and sent to UDP port 5005. Each one holds a 20-byte header and, by default, 1280 bytes of audio.

| Offset | Size | Field |
|---|---|---|
| 0 | 4 | `magic` = `0xD0A0A001` |
| 4 | 4 | `seq`, increases by one per packet |
| 8 | 4 | `t_us`, time of the first frame in µs |
| 12 | 2 | `sample_rate` in Hz |
| 14 | 2 | `frames` in this packet, default 160 |
| 16 | 1 | `channels` = 4 |
| 17 | 1 | `bits` = 16 |
| 18 | 2 | reserved |
| 20 | … | int16 samples, interleaved `[M1, M2, M3, M4]` |

The receiver detects loss from gaps in `seq`.

## Control commands

Send these as UDP text to port 5006 on the ESP32, or type them in the serial monitor.

| Command | Effect | Reply |
|---|---|---|
| `HPF 1` / `HPF 0` | Turns the high-pass filter on or off until the next reboot | New state |
| `HPF?` | Reads the filter state | `HPF 1` or `HPF 0` |
| `SYNC` | Realigns the two I2S ports, leaving a gap of about 0.4 s in the stream | `SYNC OK` |

`recorder.py` and `viz.py` can also set the filter with `--hpf on` or `--hpf off`.

## Troubleshooting

| Symptom | What to check |
|---|---|
| ESP32 does not join Wi-Fi | The network must be 2.4 GHz. Check the name and password, and upload again after editing `secrets.h` |
| iPhone hotspot is not found | Turn on "Maximize Compatibility". Default iPhone names contain a curly apostrophe (`’`); copy it exactly into `secrets.h` |
| Wi-Fi works but no data arrives | `HOST_IP` must be the computer's current address, which can change with the network |
| `poolDrop` or `sendErr` keeps rising | The ESP32 cannot send fast enough. Improve the signal or lower the sample rate |
| The computer reports loss but the ESP32 shows no errors | Packets are lost on the network. Move closer to the router and aim for an RSSI above -70 dBm |
| The second `rdErr` number rises | The second I2S port is not receiving data. Check GPIO32 and the M3/M4 wiring |
| `inspect_wav.py` reports `OUT OF SYNC` | Press EN to restart the ESP32; the ports are realigned at boot |
| One channel is unusually loud | Something may be touching the microphone or vibrating. Use `--hpf on` and run `inspect_wav.py` |
| Angles are offset or mirrored | Do the [quick direction check](#quick-direction-check), then [recalibrate](#calibration) |
| Angles jump around | The room may be reverberant or the sound too quiet. Move the source closer or make it louder |
