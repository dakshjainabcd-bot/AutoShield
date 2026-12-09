// AutoShield - gateway_host: runs firmware/gateway/gateway.ino UNCHANGED on a laptop against the
// stand-in libraries in mock/, in simulated time. Python (tests/test_gateway_firmware.py,
// tools/sil.py) connects it to the simulated vehicle: software-in-the-loop integration.
// It proves the gateway code, its JSON and its actions; it proves nothing about real hardware.
//
// Script on stdin (times are SIMULATION times in microseconds; the gateway has booted 1 s
// earlier, so its own clock is sim time + 1 s):
//   K <t_us> <id hex> <hex>   a frame appears on the bus at t_us (the receive task reads it then)
//   T <t_us>                  run the gateway until t_us
//   S <text>                  a line from the laptop on the gateway's USB serial
//   SYNC                      print everything produced so far, then "OK"
// Output: F,<t>,<id hex>,<dlc>,<hex> frames the gateway sent; P,<t>,<pin>,<level> pin changes;
//         L,<t>,<text> serial lines; OK after each SYNC.
#include "Arduino.h"
#include "SPI.h"
#include "Wire.h"
#include "mcp2515.h"

namespace mock {
uint64_t now_us = 0;
uint64_t boot_us = 0;
bool hung = false;
int pin_level[64];
std::vector<PinChange> pin_log;
std::vector<Tone> tones;
std::vector<SentFrame> sent;
std::deque<can_frame> rx;
bool can_ok = true;
uint8_t eflg = 0;
uint64_t tx_free_at[3] = {0, 0, 0};
}
MockSerial Serial;
MockESP ESP;
SPIClass SPI;
TwoWire Wire;

// tools/sil.py may build a copy of gateway.ino with other model headers (a separate folder).
#ifndef GATEWAY_INO
#define GATEWAY_INO "../../gateway/gateway.ino"
#endif
#ifndef REST_REFERENCE
#define REST_REFERENCE 0   // the simulated vehicle moves; bench-mode tests build with REST_REFERENCE=1
#endif
#include GATEWAY_INO

static const uint64_t OFFSET_US = 1000000;   // the gateway boots 1 s before the simulation starts
static size_t n_frames = 0, n_pins = 0;

static long long sim_t(uint64_t now) { return (long long)now - (long long)OFFSET_US; }

static void flush_output() {
  for (; n_frames < mock::sent.size(); n_frames++) {
    const mock::SentFrame& f = mock::sent[n_frames];
    printf("F,%lld,%X,%u,", sim_t(f.t_us), (unsigned)f.id, f.dlc);
    for (int i = 0; i < f.dlc; i++) printf("%02X", f.data[i]);
    printf("\n");
  }
  for (; n_pins < mock::pin_log.size(); n_pins++) {
    const mock::PinChange& p = mock::pin_log[n_pins];
    printf("P,%lld,%d,%d\n", sim_t(p.t_us), p.pin, p.level);
  }
  std::string& out = Serial.out;
  size_t start = 0;
  while (true) {
    size_t nl = out.find('\n', start);
    if (nl == std::string::npos) break;
    printf("L,%lld,%s\n", sim_t(mock::now_us), out.substr(start, nl - start).c_str());
    start = nl + 1;
  }
  out.erase(0, start);
}

static void run_until(uint64_t t) {
  while (mock::now_us < t) {
    canRxPoll();          // what the receive task does
    loop();
    mock::now_us += 50;   // one pass of loop() takes some time
  }
}

int main() {
  setup();
  run_until(OFFSET_US);
  flush_output();
  char line[512];
  while (fgets(line, sizeof line, stdin)) {
    line[strcspn(line, "\r\n")] = '\0';
    if (!line[0] || line[0] == '#') continue;
    if (!strcmp(line, "SYNC")) { flush_output(); printf("OK\n"); fflush(stdout); continue; }
    const char* arg = line + 2;
    if (line[0] == 'K') {
      char* p;
      long long t = strtoll(arg, &p, 10);
      unsigned id = (unsigned)strtoul(p, &p, 16);
      while (*p == ' ') p++;
      can_frame f;
      memset(&f, 0, sizeof f);
      int n = 0;
      while (p[0] && p[1] && n < 8) {
        unsigned v;
        sscanf(p, "%2x", &v);
        f.data[n++] = (uint8_t)v;
        p += 2;
      }
      f.can_id = id;
      f.can_dlc = (uint8_t)n;
      uint64_t when = (uint64_t)(t + (long long)OFFSET_US);
      run_until(when);
      mock::rx.push_back(f);
      canRxPoll();        // received (and timestamped) right away
    } else if (line[0] == 'T') {
      run_until((uint64_t)(strtoll(arg, NULL, 10) + (long long)OFFSET_US));
    } else if (line[0] == 'S') {
      for (const char* c = arg; *c; c++) Serial.in.push_back(*c);
      Serial.in.push_back('\n');
    }
  }
  flush_output();
  return 0;
}
