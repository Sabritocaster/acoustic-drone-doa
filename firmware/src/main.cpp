// Step 3 of the test plan: stream 4-channel audio over UDP.
//
//   reader_task (core 1): I2S0 master (M1+M2) + I2S1 slave (M3+M4) -> int16
//                         packets from a static pool -> ready queue
//   sender_task (core 0): ready queue -> sendto() -> free queue
//   loop():               diagnostics every STATS_REPORT_MS, control commands
//                         (UDP CTRL_PORT or Serial): "HPF 1" / "HPF 0" / "HPF?"
//
// No Serial output and no heap allocation in reader/sender tasks.

#include <Arduino.h>
#include <WiFi.h>
#include <lwip/sockets.h>
#include <esp_timer.h>
#include <esp_rom_gpio.h>
#include <soc/gpio_sig_map.h>
#include <soc/io_mux_reg.h>
#include <soc/gpio_periph.h>
#include <atomic>
#include "config.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#error "Copy include/secrets.example.h to include/secrets.h and fill in your Wi-Fi / host settings."
#endif

static constexpr int kWarmupMs = 300;   // INMP441 start-up garbage

// ---------------------------------------------------------------- packet
struct __attribute__((packed)) PacketHeader {
    uint32_t magic;
    uint32_t seq;
    uint32_t t_us;
    uint16_t sample_rate;
    uint16_t frames;
    uint8_t  channels;
    uint8_t  bits;
    uint16_t reserved;
};
static_assert(sizeof(PacketHeader) == 20, "header must be 20 bytes");

struct __attribute__((packed)) Packet {
    PacketHeader h;
    int16_t      pcm[PKT_FRAMES * PKT_CHANNELS];   // interleaved [M1, M2, M3, M4]
};
static_assert(sizeof(Packet) == 20 + PKT_FRAMES * PKT_CHANNELS * 2, "packet size");
static_assert(sizeof(Packet) <= 1472, "packet must fit in one UDP datagram without fragmentation");

static Packet        pool[PKT_POOL_SIZE];
static QueueHandle_t q_free;    // indices of free packets
static QueueHandle_t q_ready;   // indices of filled packets

static int32_t rx0[PKT_FRAMES * 2];
static int32_t rx1[PKT_FRAMES * 2];

// ---------------------------------------------------------------- stats
static std::atomic<uint32_t> st_packets{0};     // packets produced by reader
static std::atomic<uint32_t> st_pool_drop{0};   // reader found no free packet
static std::atomic<uint32_t> st_read_err0{0}, st_read_err1{0};
static std::atomic<uint32_t> st_sent{0};
static std::atomic<uint32_t> st_send_err{0};
static std::atomic<uint32_t> st_clip{0};
static std::atomic<uint32_t> st_ready_max{0};   // max queue depth seen

static std::atomic<bool> hpf_on{HPF_DEFAULT_ON != 0};
static std::atomic<bool> sync_req{false};       // set by "SYNC" command, served by reader
static std::atomic<uint32_t> st_resync{0};

// ---------------------------------------------------------------- I2S
static void i2s_port_init(i2s_port_t port, bool master, int bclk, int ws, int din) {
    i2s_config_t cfg = {};
    cfg.mode                 = (i2s_mode_t)((master ? I2S_MODE_MASTER : I2S_MODE_SLAVE) | I2S_MODE_RX);
    cfg.sample_rate          = SAMPLE_RATE_HZ;
    cfg.bits_per_sample      = I2S_BITS_PER_SAMPLE_32BIT;
    cfg.channel_format       = I2S_CHANNEL_FMT_RIGHT_LEFT;
    cfg.communication_format = I2S_COMM_FORMAT_STAND_I2S;
    cfg.intr_alloc_flags     = ESP_INTR_FLAG_LEVEL1;
    cfg.dma_buf_count        = DMA_BUF_COUNT;
    cfg.dma_buf_len          = DMA_BUF_LEN;
    cfg.use_apll             = master;     // only the clock master needs the APLL
    cfg.tx_desc_auto_clear   = false;
    cfg.fixed_mclk           = 0;

    i2s_pin_config_t pins = {};
    pins.mck_io_num   = I2S_PIN_NO_CHANGE;
    pins.bck_io_num   = bclk;
    pins.ws_io_num    = ws;
    pins.data_out_num = I2S_PIN_NO_CHANGE;
    pins.data_in_num  = din;

    esp_err_t err = i2s_driver_install(port, &cfg, 0, nullptr);
    if (err != ESP_OK) Serial.printf("I2S%d driver_install failed: %d\n", port, err);
    err = i2s_set_pin(port, &pins);
    if (err != ESP_OK) Serial.printf("I2S%d set_pin failed: %d\n", port, err);
}

// ---------------------------------------------------------------- port alignment
// The two RX ports share BCLK/WS, but their DMA streams can start at different
// frames (measured 2026-11-13: 909-1228 frames apart; i2s_stop/zero_dma do not
// empty the driver's RX queue, and the slave can start later than the master).
// i2s_resync():
//   1. stop both, drain both RX queues, start slave then master;
//   2. busy-poll both queues for ALIGN_MEASURE_US, timestamping every completed
//      DMA buffer; this also keeps both queues empty;
//   3. phase of port1 buffers relative to port0 (circular mean) -> offset in
//      frames, modulo one buffer;
//   4. re-pair the queues so the next buffers read from each port belong
//      together, and delay one port by |offset| frames in software.
#define ALIGN_MEASURE_US 400000
#define ALIGN_MAX_STAMPS 64

struct AlignState {
    int delay_port = -1;     // port whose samples are delayed (-1 = none)
    int delay_frames = 0;    // 0 .. DMA_BUF_LEN/2
    float offset_frames = 0; // measured port1-vs-port0 phase, frames
    int n0 = 0, n1 = 0;      // buffers seen per port during measurement
    int32_t first0_us = -1, first1_us = -1;   // first buffer after start
    uint32_t count = 0;      // number of alignments done
};
static AlignState g_align;
static int32_t prev_raw0[DMA_BUF_LEN * 2], prev_raw1[DMA_BUF_LEN * 2];
static int32_t align_tmp[DMA_BUF_LEN * 2];

static float circ_phase(const int64_t* t, int n, int64_t t0, float period_us) {
    float c = 0, s = 0;
    for (int k = 0; k < n; k++) {
        float th = 2.0f * (float)M_PI * fmodf((float)(t[k] - t0), period_us) / period_us;
        c += cosf(th); s += sinf(th);
    }
    return atan2f(s, c) / (2.0f * (float)M_PI) * period_us;   // -T/2 .. T/2
}

static void i2s_resync(bool restart) {
    static int32_t scratch[DMA_BUF_LEN * 2];
    static int64_t ts0[ALIGN_MAX_STAMPS], ts1[ALIGN_MAX_STAMPS];
    const size_t blk = sizeof(scratch);
    const float period_us = 1e6f * DMA_BUF_LEN / SAMPLE_RATE_HZ;

    // Stopping/starting the ports is done only at boot: at runtime it was seen
    // to stall the stream or halve the buffer rate (2026-11-13). Runtime
    // re-alignment only re-pairs the queues (steps 2-4).
    if (restart) {
        i2s_stop(I2S0_PORT);
        i2s_stop(I2S1_PORT);
        for (i2s_port_t port : {I2S0_PORT, I2S1_PORT}) {
            for (int k = 0; k < 4 * DMA_BUF_COUNT; k++) {
                size_t bytes = 0;
                i2s_read(port, scratch, blk, &bytes, 0);
                if (bytes == 0) break;
            }
            i2s_zero_dma_buffer(port);
        }
        i2s_start(I2S1_PORT);
        i2s_start(I2S0_PORT);
    }

    // 2. measure (busy poll; also keeps both queues drained)
    const int64_t t_start = esp_timer_get_time();
    int n0 = 0, n1 = 0;
    int32_t f0 = -1, f1 = -1;
    while (esp_timer_get_time() - t_start < ALIGN_MEASURE_US) {
        size_t b = 0;
        i2s_read(I2S0_PORT, scratch, blk, &b, 0);
        if (b == blk) {
            int64_t t = esp_timer_get_time();
            if (f0 < 0) f0 = (int32_t)(t - t_start);
            if (n0 < ALIGN_MAX_STAMPS) ts0[n0] = t;
            n0++;
        }
        b = 0;
        i2s_read(I2S1_PORT, scratch, blk, &b, 0);
        if (b == blk) {
            int64_t t = esp_timer_get_time();
            if (f1 < 0) f1 = (int32_t)(t - t_start);
            if (n1 < ALIGN_MAX_STAMPS) ts1[n1] = t;
            n1++;
        }
    }
    // Use only the second half of the stamps (start-up transients excluded).
    int m0 = n0 < ALIGN_MAX_STAMPS ? n0 : ALIGN_MAX_STAMPS;
    int m1 = n1 < ALIGN_MAX_STAMPS ? n1 : ALIGN_MAX_STAMPS;
    float ph0 = circ_phase(ts0 + m0 / 2, m0 - m0 / 2, t_start, period_us);
    float ph1 = circ_phase(ts1 + m1 / 2, m1 - m1 / 2, t_start, period_us);
    float d_us = ph1 - ph0;                       // port1 buffers complete d_us later
    if (d_us > period_us / 2)  d_us -= period_us;
    if (d_us < -period_us / 2) d_us += period_us;
    float d_frames = d_us * SAMPLE_RATE_HZ / 1e6f;
    // Poll order and ISR latency bias this estimate by about one frame, so only
    // offsets that are clearly real are compensated; small ones are reported only.
    int D = fabsf(d_frames) >= 2.5f ? (int)lrintf(d_frames) : 0;

    // 4. re-pair: wait until the moment halfway between the two ports' buffer
    //    completions (both have just delivered, neither is about to), then drain
    //    both queues. The next buffer from each port then belongs together.
    {
        float target = 0.5f * (ph0 + ph1) + 0.5f * period_us;      // relative to t_start
        target = fmodf(target + 2 * period_us, period_us);
        const int64_t deadline = esp_timer_get_time() + 3 * (int64_t)period_us;
        while (esp_timer_get_time() < deadline) {
            float ph = fmodf((float)(esp_timer_get_time() - t_start), period_us);
            float e = ph - target;
            if (e > period_us / 2) e -= period_us;
            if (e < -period_us / 2) e += period_us;
            if (fabsf(e) < 150.0f) break;
        }
        for (i2s_port_t port : {I2S0_PORT, I2S1_PORT}) {
            for (int k = 0; k < DMA_BUF_COUNT; k++) {
                size_t b = 0;
                i2s_read(port, scratch, blk, &b, 0);
                if (b == 0) break;
            }
        }
    }

    // Port whose samples belong to later times gets delayed.
    memset(prev_raw0, 0, sizeof(prev_raw0));
    memset(prev_raw1, 0, sizeof(prev_raw1));
    g_align.delay_port   = D > 0 ? 1 : (D < 0 ? 0 : -1);
    g_align.delay_frames = D > 0 ? D : -D;
    g_align.offset_frames = d_frames;
    g_align.n0 = n0; g_align.n1 = n1;
    g_align.first0_us = f0; g_align.first1_us = f1;
    g_align.count++;
}

// Delay a raw stereo block by D frames using the previous raw block.
static void delay_block(int32_t* cur, int32_t* prev, int D) {
    if (D <= 0) return;
    const int F = DMA_BUF_LEN;
    memcpy(align_tmp, prev + 2 * (F - D), sizeof(int32_t) * 2 * D);
    memcpy(align_tmp + 2 * D, cur, sizeof(int32_t) * 2 * (F - D));
    memcpy(prev, cur, sizeof(int32_t) * 2 * F);
    memcpy(cur, align_tmp, sizeof(int32_t) * 2 * F);
}

static void i2s_all_init() {
#if I2S1_CLK_INTERNAL
    // Slave clocks are not routed to any pad; they are connected to the master's
    // clock pads below, inside the GPIO matrix.
    i2s_port_init(I2S1_PORT, false, I2S_PIN_NO_CHANGE, I2S_PIN_NO_CHANGE, I2S1_PIN_DIN);
    i2s_port_init(I2S0_PORT, true,  I2S0_PIN_BCLK, I2S0_PIN_WS, I2S0_PIN_DIN);
    // Enable the input buffer of the master's (output) clock pads and feed them
    // to the slave's clock inputs.
    PIN_INPUT_ENABLE(GPIO_PIN_MUX_REG[I2S0_PIN_BCLK]);
    PIN_INPUT_ENABLE(GPIO_PIN_MUX_REG[I2S0_PIN_WS]);
    esp_rom_gpio_connect_in_signal(I2S0_PIN_BCLK, I2S1I_BCK_IN_IDX, false);
    esp_rom_gpio_connect_in_signal(I2S0_PIN_WS,   I2S1I_WS_IN_IDX,  false);
#else
    i2s_port_init(I2S1_PORT, false, I2S1_PIN_BCLK, I2S1_PIN_WS, I2S1_PIN_DIN);
    i2s_port_init(I2S0_PORT, true,  I2S0_PIN_BCLK, I2S0_PIN_WS, I2S0_PIN_DIN);
#endif

    i2s_resync(true);

    Serial.printf("I2S0 master: fs=%d (actual %.1f) BCLK=%d WS=%d DIN=%d\n",
                  SAMPLE_RATE_HZ, i2s_get_clk(I2S0_PORT),
                  I2S0_PIN_BCLK, I2S0_PIN_WS, I2S0_PIN_DIN);
#if I2S1_CLK_INTERNAL
    Serial.printf("I2S1 slave : BCLK/WS internal from GPIO%d/GPIO%d, DIN=%d (no jumpers needed)\n",
                  I2S0_PIN_BCLK, I2S0_PIN_WS, I2S1_PIN_DIN);
#else
    Serial.printf("I2S1 slave : BCLK=%d WS=%d DIN=%d (jumpers)\n",
                  I2S1_PIN_BCLK, I2S1_PIN_WS, I2S1_PIN_DIN);
#endif
}

// Reads exactly one block; returns false (and zero-fills) on timeout.
static bool read_block(i2s_port_t port, int32_t* buf) {
    size_t bytes = 0;
    const size_t want = sizeof(int32_t) * 2 * PKT_FRAMES;
    i2s_read(port, buf, want, &bytes, pdMS_TO_TICKS(100));
    if (bytes < want) {
        memset((uint8_t*)buf + bytes, 0, want - bytes);
        return false;
    }
    return true;
}

static inline int16_t to_i16(int32_t raw32, uint32_t& clip) {
    int32_t s = raw32 >> SAMPLE_SHIFT;
    if (s > 32767)  { clip++; return 32767; }
    if (s < -32768) { clip++; return -32768; }
    return (int16_t)s;
}

// Two cascaded DC blockers, y[n] = x[n] - x[n-1] + a*y[n-1], on 24-bit values.
struct Hpf {
    float x1 = 0, y1 = 0, y2 = 0, z2 = 0;
    void reset(float x) { x1 = x; y1 = 0; y2 = 0; z2 = 0; }
    inline float run(float x, float a) {
        float y = x - x1 + a * y1;  x1 = x;  y1 = y;
        float z = y - y2 + a * z2;  y2 = y;  z2 = z;
        return z;
    }
};

static inline int16_t f24_to_i16(float v24, uint32_t& clip) {
    constexpr float kScale = 1.0f / (float)(1 << (SAMPLE_SHIFT - 8));   // 24-bit -> int16, same gain as to_i16
    float s = v24 * kScale;
    if (s > 32767.0f)  { clip++; return 32767; }
    if (s < -32768.0f) { clip++; return -32768; }
    return (int16_t)lrintf(s);
}

// ---------------------------------------------------------------- tasks
static void reader_task(void*) {
    uint32_t seq = 0;
    Hpf hpf[PKT_CHANNELS];
    bool hpf_prev = false;
    int32_t prev_odd0 = 0, prev_odd1 = 0;   // last odd slot of the previous block
    const float hpf_a = 1.0f - 2.0f * (float)M_PI * HPF_CUTOFF_HZ / SAMPLE_RATE_HZ;
    const uint32_t block_us = (uint32_t)((uint64_t)PKT_FRAMES * 1000000ull / SAMPLE_RATE_HZ);

    uint32_t t0 = millis();
    while (millis() - t0 < kWarmupMs) { read_block(I2S0_PORT, rx0); read_block(I2S1_PORT, rx1); }

    for (;;) {
        // A partial/failed read leaves the ports misaligned, so resync after it
        // (and on request). seq keeps counting, so the host sees a gap.
        // A resync takes ~ALIGN_MEASURE_US; advance seq by that many packets so the
        // host zero-fills a gap of about the right length.
        const uint32_t resync_pkts = (uint32_t)((uint64_t)ALIGN_MEASURE_US * SAMPLE_RATE_HZ / 1000000ull / PKT_FRAMES) + 2;
        if (sync_req.exchange(false)) {
            i2s_resync(false);
            st_resync++;
            seq += resync_pkts;
        }
        bool ok0 = read_block(I2S0_PORT, rx0);
        bool ok1 = read_block(I2S1_PORT, rx1);
        if (!ok0) st_read_err0++;
        if (!ok1) st_read_err1++;
        if (!ok0 || !ok1) {
            i2s_resync(false);
            st_resync++;
            seq += resync_pkts;
            continue;
        }
        if (g_align.delay_port == 0) delay_block(rx0, prev_raw0, g_align.delay_frames);
        if (g_align.delay_port == 1) delay_block(rx1, prev_raw1, g_align.delay_frames);
        // Approximate time of the first frame: block just completed.
        uint32_t t_us = (uint32_t)esp_timer_get_time() - block_us;

        uint8_t idx;
        if (xQueueReceive(q_free, &idx, 0) != pdTRUE) {
            st_pool_drop++;     // sender too slow: drop, but keep seq moving so host sees the gap
            seq++;
            prev_odd0 = rx0[2 * PKT_FRAMES - 1];
            prev_odd1 = rx1[2 * PKT_FRAMES - 1];
            continue;
        }

        Packet& p = pool[idx];
        p.h.magic       = PKT_MAGIC;
        p.h.seq         = seq++;
        p.h.t_us        = t_us;
        p.h.sample_rate = SAMPLE_RATE_HZ;
        p.h.frames      = PKT_FRAMES;
        p.h.channels    = PKT_CHANNELS;
        p.h.bits        = 16;
        p.h.reserved    = 0;

        uint32_t clip = 0;
        int16_t* o = p.pcm;
        const bool use_hpf = hpf_on.load();
        for (int i = 0; i < PKT_FRAMES; i++) {
            const int32_t e0 = rx0[2 * i], e1 = rx1[2 * i];
#if I2S_ODD_SLOT_DELAY
            const int32_t o0 = i ? rx0[2 * i - 1] : prev_odd0;
            const int32_t o1 = i ? rx1[2 * i - 1] : prev_odd1;
#else
            const int32_t o0 = rx0[2 * i + 1], o1 = rx1[2 * i + 1];
#endif
            const int32_t raw[PKT_CHANNELS] = {
                I2S0_SWAP_LR ? o0 : e0,   // M1
                I2S0_SWAP_LR ? e0 : o0,   // M2
                I2S1_SWAP_LR ? o1 : e1,   // M3
                I2S1_SWAP_LR ? e1 : o1,   // M4
            };
            if (use_hpf) {
                if (!hpf_prev) for (int c = 0; c < PKT_CHANNELS; c++) hpf[c].reset((float)(raw[c] >> 8));
                for (int c = 0; c < PKT_CHANNELS; c++)
                    *o++ = f24_to_i16(hpf[c].run((float)(raw[c] >> 8), hpf_a), clip);
            } else {
                for (int c = 0; c < PKT_CHANNELS; c++) *o++ = to_i16(raw[c], clip);
            }
            hpf_prev = use_hpf;
        }
        prev_odd0 = rx0[2 * PKT_FRAMES - 1];
        prev_odd1 = rx1[2 * PKT_FRAMES - 1];
        if (clip) st_clip += clip;

        xQueueSend(q_ready, &idx, 0);   // cannot fail: queue holds the whole pool
        st_packets++;
        uint32_t depth = uxQueueMessagesWaiting(q_ready);
        if (depth > st_ready_max.load()) st_ready_max.store(depth);
    }
}

static void sender_task(void*) {
    int sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    sockaddr_in dst = {};
    dst.sin_family = AF_INET;
    dst.sin_port   = htons(HOST_PORT);
    inet_aton(HOST_IP, &dst.sin_addr);

    for (;;) {
        uint8_t idx;
        xQueueReceive(q_ready, &idx, portMAX_DELAY);
        int r = -1;
        if (sock >= 0 && WiFi.status() == WL_CONNECTED) {
            // Errors are transient (TX buffers full, ARP still resolving right after
            // connect): back off and retry. The pool absorbs ~320 ms of delay.
            for (int attempt = 0; attempt < 5; attempt++) {
                r = sendto(sock, &pool[idx], sizeof(Packet), 0, (sockaddr*)&dst, sizeof(dst));
                if (r >= 0) break;
                vTaskDelay(pdMS_TO_TICKS(2));
            }
        }
        if (r == (int)sizeof(Packet)) st_sent++; else st_send_err++;
        xQueueSend(q_free, &idx, 0);
    }
}

// ---------------------------------------------------------------- Arduino
static void wifi_connect() {
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    Serial.printf("Wi-Fi: connecting to '%s'", WIFI_SSID);
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED) {
        delay(250);
        Serial.print('.');
        if (millis() - t0 > 20000) {
            // Diagnose: status code + which 2.4 GHz networks are actually visible.
            wl_status_t st = WiFi.status();
            Serial.printf("\nWi-Fi: timeout, status %d (%s)\n", st,
                          st == WL_NO_SSID_AVAIL ? "network not found" :
                          st == WL_CONNECT_FAILED ? "connect failed - wrong password?" :
                          st == WL_DISCONNECTED ? "disconnected" : "other");
            WiFi.disconnect();
            int n = WiFi.scanNetworks();
            bool found = false;
            Serial.printf("Wi-Fi: %d networks visible (2.4 GHz only):\n", n);
            for (int i = 0; i < n; i++) {
                bool match = WiFi.SSID(i) == WIFI_SSID;
                found |= match;
                Serial.printf("  %s '%s'  RSSI %d  ch %d\n", match ? "*" : " ",
                              WiFi.SSID(i).c_str(), WiFi.RSSI(i), WiFi.channel(i));
            }
            WiFi.scanDelete();
            Serial.printf("Wi-Fi: '%s' %s, retrying\n", WIFI_SSID,
                          found ? "IS visible (check password)" : "NOT visible (2.4 GHz? hotspot screen open?)");
            WiFi.begin(WIFI_SSID, WIFI_PASS);
            t0 = millis();
        }
    }
    Serial.printf("\nWi-Fi: connected, IP %s, RSSI %d dBm, channel %d\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI(), WiFi.channel());
    Serial.printf("UDP  : -> %s:%d, %u B/packet, %.1f packets/s\n",
                  HOST_IP, HOST_PORT, (unsigned)sizeof(Packet),
                  (float)SAMPLE_RATE_HZ / PKT_FRAMES);
}

// ---------------------------------------------------------------- control
static int ctrl_sock = -1;

static void ctrl_init() {
    ctrl_sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_IP);
    sockaddr_in a = {};
    a.sin_family = AF_INET;
    a.sin_port = htons(CTRL_PORT);
    a.sin_addr.s_addr = htonl(INADDR_ANY);
    if (ctrl_sock < 0 || bind(ctrl_sock, (sockaddr*)&a, sizeof(a)) < 0) {
        Serial.println("CTRL: socket/bind failed");
        ctrl_sock = -1;
        return;
    }
    fcntl(ctrl_sock, F_SETFL, O_NONBLOCK);
    Serial.printf("CTRL : UDP port %d, commands: HPF 1 | HPF 0 | HPF? | SYNC\n", CTRL_PORT);
}

// Returns the reply for a command line, or nullptr if unknown.
static const char* ctrl_handle(const char* cmd) {
    while (*cmd == ' ') cmd++;
    if (!strncasecmp(cmd, "SYNC", 4)) { sync_req.store(true); return "SYNC OK"; }
    if (!strncasecmp(cmd, "HPF 1", 5) || !strncasecmp(cmd, "HPF ON", 6))  hpf_on.store(true);
    else if (!strncasecmp(cmd, "HPF 0", 5) || !strncasecmp(cmd, "HPF OFF", 7)) hpf_on.store(false);
    else if (strncasecmp(cmd, "HPF?", 4) && strncasecmp(cmd, "HPF", 3)) return nullptr;
    return hpf_on.load() ? "HPF 1" : "HPF 0";
}

static void ctrl_poll() {
    char buf[64];
    if (ctrl_sock >= 0) {
        sockaddr_in from = {};
        socklen_t fl = sizeof(from);
        int n = recvfrom(ctrl_sock, buf, sizeof(buf) - 1, 0, (sockaddr*)&from, &fl);
        if (n > 0) {
            buf[n] = 0;
            const char* r = ctrl_handle(buf);
            if (!r) r = "ERR unknown command";
            sendto(ctrl_sock, r, strlen(r), 0, (sockaddr*)&from, fl);
            Serial.printf("CTRL : '%s' -> %s\n", buf, r);
        }
    }
    static char line[64];
    static size_t len = 0;
    while (Serial.available()) {
        char ch = (char)Serial.read();
        if (ch == '\r' || ch == '\n') {
            if (len) {
                line[len] = 0;
                const char* r = ctrl_handle(line);
                Serial.printf("CTRL : '%s' -> %s\n", line, r ? r : "ERR unknown command");
                len = 0;
            }
        } else if (len < sizeof(line) - 1) {
            line[len++] = ch;
        }
    }
}

void setup() {
    Serial.begin(115200);
    delay(1500);    // give the serial monitor time to attach after reset
    Serial.println();
    Serial.println("=== DOA firmware - UDP streaming ===");
    Serial.printf("Arduino-ESP32 core %d.%d.%d, IDF %s\n",
                  ESP_ARDUINO_VERSION_MAJOR, ESP_ARDUINO_VERSION_MINOR,
                  ESP_ARDUINO_VERSION_PATCH, esp_get_idf_version());
    Serial.printf("SAMPLE_SHIFT=%d  swap I2S0=%d I2S1=%d  oddSlotDelay=%d  HPF %s (%.0f Hz)\n", SAMPLE_SHIFT,
                  I2S0_SWAP_LR, I2S1_SWAP_LR, I2S_ODD_SLOT_DELAY, HPF_DEFAULT_ON ? "on" : "off", HPF_CUTOFF_HZ);

    wifi_connect();
    ctrl_init();

    q_free  = xQueueCreate(PKT_POOL_SIZE, sizeof(uint8_t));
    q_ready = xQueueCreate(PKT_POOL_SIZE, sizeof(uint8_t));
    for (uint8_t i = 0; i < PKT_POOL_SIZE; i++) xQueueSend(q_free, &i, 0);

    i2s_all_init();
    xTaskCreatePinnedToCore(sender_task, "udp_sender", 4096, nullptr, 5,  nullptr, 0);
    xTaskCreatePinnedToCore(reader_task, "i2s_reader", 4096, nullptr, 10, nullptr, 1);
}

void loop() {
    static uint32_t last_ms = 0;
    static uint32_t align_seen = 0;
    ctrl_poll();
    if (g_align.count != align_seen) {
        align_seen = g_align.count;
        Serial.printf("ALIGN #%lu: first buffer port0 %ld us, port1 %ld us | buffers %d / %d | "
                      "port1-port0 offset %.2f frames -> delay port%d by %d frames\n",
                      (unsigned long)align_seen, (long)g_align.first0_us, (long)g_align.first1_us,
                      g_align.n0, g_align.n1, g_align.offset_frames,
                      g_align.delay_port, g_align.delay_frames);
    }
    if (millis() - last_ms < STATS_REPORT_MS) { delay(20); return; }
    last_ms = millis();
    Serial.printf("t=%7lu ms | pkts %lu sent %lu | poolDrop %lu sendErr %lu | rdErr %lu %lu"
                  " | resync %lu | clip %lu | qMax %lu | HPF %d | RSSI %d %s\n",
                  (unsigned long)last_ms,
                  (unsigned long)st_packets.load(), (unsigned long)st_sent.load(),
                  (unsigned long)st_pool_drop.load(), (unsigned long)st_send_err.load(),
                  (unsigned long)st_read_err0.load(), (unsigned long)st_read_err1.load(),
                  (unsigned long)st_resync.load(), (unsigned long)st_clip.load(), (unsigned long)st_ready_max.load(),
                  hpf_on.load() ? 1 : 0, WiFi.RSSI(), WiFi.status() == WL_CONNECTED ? "" : "DISCONNECTED");
}
