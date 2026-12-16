// Compile-time configuration. Geometry lives on the host side (host/config.yaml).
#pragma once

#include <driver/i2s.h>

// ---- Audio ----
#define SAMPLE_RATE_HZ      16000   // bring-up: 16k, then 32k, goal 48k

// 32-bit slot -> int16 conversion: (raw32 >> SAMPLE_SHIFT), then clamp.
// raw32 >> 8 is the native 24-bit value; >> 14 keeps 6 extra bits of gain vs. top-16.
#define SAMPLE_SHIFT        14

// ---- I2S0 (master RX): M1 (L) + M2 (R) ----
#define I2S0_PORT           I2S_NUM_0
#define I2S0_PIN_BCLK       26
#define I2S0_PIN_WS         25
#define I2S0_PIN_DIN        33

// ---- I2S1 (slave RX): M3 (L) + M4 (R) ----
#define I2S1_PORT           I2S_NUM_1
#define I2S1_PIN_DIN        32
// 1 (default since 2026-11-13): I2S1 takes BCLK/WS from GPIO26/GPIO25 inside the
// chip (GPIO matrix), so no external jumpers are needed. Flaky jumpers made the
// slave port lose clock and drift out of sync with I2S0.
// 0: legacy wiring, clocks via jumpers GPIO26->GPIO27 and GPIO25->GPIO14.
#define I2S1_CLK_INTERNAL   1
#define I2S1_PIN_BCLK       27      // only used when I2S1_CLK_INTERNAL == 0
#define I2S1_PIN_WS         14      // only used when I2S1_CLK_INTERNAL == 0

// Slot mapping, measured with known-azimuth recordings (2026-11-06): on both
// ports the even buffer index holds the R mic (M2 / M4) and the odd index the
// L mic (M1 / M3), and the odd slot belongs to the NEXT frame (1 sample early).
// SWAP_LR = 1: M1/M3 from the odd index. ODD_SLOT_DELAY = 1: delay the odd
// slot by one frame so all four channels are sample-aligned.
#define I2S0_SWAP_LR        1
#define I2S1_SWAP_LR        1
#define I2S_ODD_SLOT_DELAY  1

// ---- DMA ----
#define DMA_BUF_COUNT       8
#define DMA_BUF_LEN         160     // frames per DMA buffer

// ---- UDP stream (packet format: see CLAUDE.md) ----
#define PKT_MAGIC           0xD0A0A001u
#define PKT_FRAMES          DMA_BUF_LEN   // frames per packet
#define PKT_CHANNELS        4
#define PKT_POOL_SIZE       32            // packets buffered between reader and sender (~320 ms @16k)

// ---- High-pass filter (removes sub-audio drift that eats int16 headroom) ----
// Two cascaded 1st-order DC blockers (12 dB/oct), identical on all channels so
// inter-channel delays are unaffected. Switchable at runtime (see CTRL_PORT).
#define HPF_DEFAULT_ON      1
#define HPF_CUTOFF_HZ       20.0f

// ---- Control channel: UDP text commands, e.g. "HPF 1", "HPF 0", "HPF?" ----
#define CTRL_PORT           5006

// ---- Diagnostics ----
#define STATS_REPORT_MS     2000
