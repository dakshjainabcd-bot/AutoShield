// Stand-in for the autowp "mcp2515" library, with the same names as its README (laptop test).
// It models the three TX buffers draining at the speed of a 500 kbit/s bus, so a flood really
// fills them (ERROR_ALLTXBUSY), and lets the test put frames into the RX side.
#pragma once
#include <deque>
#include <vector>
#include "Arduino.h"
#include "SPI.h"

#define CAN_EFF_FLAG 0x80000000UL
#define CAN_RTR_FLAG 0x40000000UL
typedef uint32_t canid_t;
struct can_frame {
  canid_t can_id;
  uint8_t can_dlc;
  uint8_t data[8];
};
enum CAN_SPEED { CAN_125KBPS, CAN_250KBPS, CAN_500KBPS, CAN_1000KBPS };
enum CAN_CLOCK { MCP_20MHZ, MCP_16MHZ, MCP_8MHZ };

namespace mock {
struct SentFrame { uint64_t t_us; uint32_t id; uint8_t dlc; uint8_t data[8]; };
extern std::vector<SentFrame> sent;      // frames that went out on the bus, with their time
extern std::deque<can_frame> rx;         // frames the test delivers to the sketch
extern bool can_ok;                      // false = module not answering
extern uint8_t eflg;                     // error flags the test can set
extern uint64_t tx_free_at[3];           // when each TX buffer becomes free again
const uint64_t FRAME_US = 222;           // 8-byte frame (111 bits + stuffing) at 500 kbit/s
}

class MCP2515 {
 public:
  enum ERROR { ERROR_OK = 0, ERROR_FAIL = 1, ERROR_ALLTXBUSY = 2, ERROR_FAILINIT = 3,
               ERROR_FAILTX = 4, ERROR_NOMSG = 5 };
  enum EFLG : uint8_t { EFLG_RX1OVR = (1 << 7), EFLG_RX0OVR = (1 << 6), EFLG_TXBO = (1 << 5),
                        EFLG_TXEP = (1 << 4), EFLG_RXEP = (1 << 3), EFLG_TXWAR = (1 << 2),
                        EFLG_RXWAR = (1 << 1), EFLG_EWARN = (1 << 0) };
  uint8_t cs;
  uint32_t spi_hz;
  CAN_CLOCK clock = MCP_16MHZ;
  int resets = 0;
  explicit MCP2515(uint8_t c, uint32_t hz = 10000000, SPIClass* = nullptr) : cs(c), spi_hz(hz) {}
  ERROR reset() { resets++; mock::eflg = 0; return mock::can_ok ? ERROR_OK : ERROR_FAIL; }
  ERROR setBitrate(CAN_SPEED, CAN_CLOCK c) { clock = c; return mock::can_ok ? ERROR_OK : ERROR_FAIL; }
  ERROR setNormalMode() { return mock::can_ok ? ERROR_OK : ERROR_FAIL; }
  ERROR sendMessage(const struct can_frame* f) {
    if (!mock::can_ok) return ERROR_FAILTX;
    // The bus sends one frame at a time: a buffer is free once its frame has gone out.
    for (int b = 0; b < 3; b++) {
      if (mock::tx_free_at[b] <= mock::now_us) {
        uint64_t busy_until = mock::now_us;
        for (int k = 0; k < 3; k++) if (mock::tx_free_at[k] > busy_until) busy_until = mock::tx_free_at[k];
        uint64_t done = busy_until + mock::FRAME_US;
        mock::tx_free_at[b] = done;
        mock::SentFrame s;
        s.t_us = done; s.id = f->can_id; s.dlc = f->can_dlc;
        memcpy(s.data, f->data, 8);
        mock::sent.push_back(s);
        return ERROR_OK;
      }
    }
    return ERROR_ALLTXBUSY;
  }
  ERROR readMessage(struct can_frame* f) {
    if (mock::rx.empty()) return ERROR_NOMSG;
    *f = mock::rx.front();
    mock::rx.pop_front();
    return ERROR_OK;
  }
  uint8_t getErrorFlags() { return mock::eflg; }
  void clearRXnOVR() { mock::eflg &= (uint8_t)~(EFLG_RX0OVR | EFLG_RX1OVR); }
};
