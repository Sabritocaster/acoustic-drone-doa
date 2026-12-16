// CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF). Same as Python binascii.crc_hqx(data, 0xFFFF).
#pragma once
#include <stddef.h>
#include <stdint.h>

static inline uint16_t crc16_ccitt(const void* data, size_t len, uint16_t crc = 0xFFFF) {
    const uint8_t* p = (const uint8_t*)data;
    while (len--) {
        uint8_t x = (uint8_t)(crc >> 8) ^ *p++;
        x ^= x >> 4;
        crc = (uint16_t)((crc << 8) ^ ((uint16_t)x << 12) ^ ((uint16_t)x << 5) ^ x);
    }
    return crc;
}
