// Stand-in for the I2C (Wire) library (laptop test only).
#pragma once
#include "Arduino.h"

namespace mock {
inline bool imu_present = false;
inline int16_t imu_raw[7] = {0, 0, 16384, 0, 0, 0, 0};
}

class TwoWire {
 public:
  int sda = -1, scl = -1;
  uint8_t tx_addr = 0;
  uint8_t tx_reg = 0;
  int tx_count = 0;
  uint8_t rx_buf[16] = {0};
  size_t rx_idx = 0, rx_len = 0;

  bool begin(int s = -1, int c = -1) { sda = s; scl = c; return true; }
  void setClock(uint32_t) {}
  void beginTransmission(uint8_t addr) { tx_addr = addr; tx_count = 0; }
  size_t write(uint8_t val) {
    if (tx_count == 0) tx_reg = val;
    tx_count++;
    return 1;
  }
  uint8_t endTransmission(bool = true) {
    return (mock::imu_present && tx_addr == 0x68) ? 0 : 2;
  }
  size_t requestFrom(uint8_t addr, size_t n, bool = true) {
    rx_idx = 0;
    if (!mock::imu_present || addr != 0x68 || n > sizeof(rx_buf)) {
      rx_len = 0;
      return 0;
    }
    rx_len = n;
    if (tx_reg == 0x75 && n >= 1) {
      rx_buf[0] = 0x68;
    } else if (tx_reg == 0x3B && n == 14) {
      for (int i = 0; i < 7; i++) {
        uint16_t u = (uint16_t)mock::imu_raw[i];
        rx_buf[2 * i] = (uint8_t)(u >> 8);
        rx_buf[2 * i + 1] = (uint8_t)(u & 0xFF);
      }
    }
    return rx_len;
  }
  int available() { return (int)(rx_len - rx_idx); }
  int read() { return (rx_idx < rx_len) ? (int)rx_buf[rx_idx++] : -1; }
};
extern TwoWire Wire;
