# Acoustic Drone Direction Finding with ESP32 and 4 MEMS Microphones

A low-cost system that estimates the **direction** of a drone from the sound it makes. Four INMP441 microphones feed an ESP32, which streams raw synchronized audio over Wi-Fi to a computer. The computer calculates the azimuth, shows it live, and records the audio for offline analysis.

[Detailed guide](docs/GUIDE.md) · [Türkçe README](README.tr.md)

```
4x INMP441 ──I2S──> ESP32 ──UDP / Wi-Fi──> Computer
                    capture                receiver.py    packets, loss tracking
                    and stream             recorder.py    WAV + JSON metadata
                                           doa.py         GCC-PHAT, SRP-PHAT
                                           viz.py         live display
```

## How it works

1. **Capture.** A sound reaches each microphone at a slightly different time. The ESP32 samples all four microphones on one shared clock, so those differences are preserved.
2. **Stream.** Samples are sent as UDP packets. Every packet carries all four channels, so a lost packet never shifts one channel against another.
3. **Estimate.** For each microphone pair, GCC-PHAT compares the phase of the two signals. SRP-PHAT combines all six pairs and scores every azimuth in 1° steps; the best score is the estimated direction.
4. **Display and record.** The live view shows the angle, its history, a spectrogram and channel levels. Raw audio is saved at the same time, so any recording can be reprocessed later.

The ESP32 only captures and streams. All direction finding runs on the computer.

## Current status

This is a research prototype. It has **not been tested with a real drone yet**.

| Item | Status |
|---|---|
| 4-channel capture and UDP streaming at 16 kHz | Working. 0.22% packet loss in a 60 s test; the planned 10-minute test is still to do |
| WAV recording and live display | Working |
| Azimuth accuracy | 1–6° error indoors, with white noise played 40–50 cm from the array |
| 32/48 kHz sampling, wider microphone spacing | Not done |
| Outdoor range | Not measured. First target is 10–20 m; 50 m is a stretch goal |

## Limitations

- **Direction only, no distance.** One small array cannot measure distance. That would need a second array and triangulation.
- **Azimuth only.** Elevation is not estimated.
- **Small array.** The microphones sit about 2 cm from the center, which limits angular resolution. Wider spacing should help more than a higher sample rate.
- **Microphone noise** limits the range at which a small drone can be heard.

## Hardware

- ESP32-WROOM-32 board (the original ESP32, not the S3)
- 4x INMP441 I2S microphones in a square
- 2x 100 kΩ resistors, one from each data line to GND

| Line | M1 (front) | M2 (right) | M3 (back) | M4 (left) |
|---|---|---|---|---|
| VDD | 3V3 | 3V3 | 3V3 | 3V3 |
| GND | GND | GND | GND | GND |
| SCK | GPIO26 | GPIO26 | GPIO26 | GPIO26 |
| WS | GPIO25 | GPIO25 | GPIO25 | GPIO25 |
| SD | GPIO33 | GPIO33 | GPIO32 | GPIO32 |
| L/R | GND | 3V3 | GND | 3V3 |

## Quick start

You need Python 3.11+, and [PlatformIO](https://platformio.org/) to build the firmware. The host software was developed on macOS.

### Try it without hardware

Install the dependencies and open the live display:

```bash
cd host
python3 -m pip install -r requirements.txt
python3 viz.py --port 5015 --no-record
```

In a second terminal, send a simulated sound source that rotates around the array:

```bash
cd host
python3 tools/fake_sender.py --port 5015 --rotate 30 --seconds 60
```

### Run it with the ESP32

1. Create your settings file, then enter your 2.4 GHz Wi-Fi details and the computer's IP address. `secrets.h` is ignored by git.

   ```bash
   cp firmware/include/secrets.example.h firmware/include/secrets.h
   ```

2. Build and upload the firmware:

   ```bash
   cd firmware
   pio run -t upload
   pio device monitor -b 115200
   ```

3. Start the live display from the `host/` folder:

   ```bash
   python3 viz.py --hpf on --label demo
   ```

The microphone positions in `host/config.yaml` were measured on one specific array. If you build your own, [calibrate it](docs/GUIDE.md#calibration) before trusting the angles.

## Repository layout

```
firmware/            ESP32 firmware (PlatformIO, Arduino core 2.0.x)
host/                Python receiver, recorder, direction finding, live display
  config.yaml        microphone positions, ports, processing settings
  tools/             calibration, recording checks, offline analysis, simulator
docs/GUIDE.md        setup, configuration, calibration, packet format, troubleshooting
recordings/          local recordings (not included in the repository)
CLAUDE.md            engineering notes and measured hardware behavior
```
