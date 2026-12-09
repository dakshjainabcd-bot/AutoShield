// AutoShield - target_host: runs firmware/target/target.ino UNCHANGED on a laptop against the
// stand-in libraries in mock/, in simulated time. tests/test_target_firmware.py drives it.
// It proves the sketch compiles as C++ and that its frames, commands and harness lines follow
// the contract. It does NOT prove anything about the real MCP2515, SPI wiring or timing.
//
// Script on stdin, one command per line:
//   T <ms>             run the sketch until the simulated clock reaches <ms>
//   S <text>           a line typed on the target's USB serial (harness link)
//   C <hex>            a CAN frame with ID 0x010 (SUP_CMD) arriving from the gateway
//   K <id hex> <hex>   any other CAN frame arriving
//   R                  pull EN low: hard reset (works even when the sketch is hung)
//   O <slot> <state>   set the OTA mock before a reset: slot 0|1, state NEW|PENDING|VALID|NONE
//   E <hex>            set the MCP2515 error flags (e.g. 20 = bus-off)
// Output: F,<t_us>,<id hex>,<dlc>,<data hex> for every frame sent; L,<t_us>,<text> for every
// serial line printed; X,<t_us>,<what> for reboots and hangs; M,<key>=<value> at the end.
#include "Arduino.h"
#include "SPI.h"
#include "Wire.h"
#include "mcp2515.h"
#include "Preferences.h"
#include "esp_ota_ops.h"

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
std::map<std::string, uint8_t> nvs;
esp_partition_t running = {ESP_PARTITION_SUBTYPE_APP_OTA_0, "app0"};
esp_ota_img_states_t ota_state = ESP_OTA_IMG_UNDEFINED;
int marked_valid = 0, rollbacks = 0;
}
MockSerial Serial;
MockESP ESP;
SPIClass SPI;
TwoWire Wire;

#include "../../target/target.ino"

// A real reset clears RAM. Put the sketch's globals back to their start values.
static void reset_sketch_globals() {
  nodeState = STATE_BOOT; bank = 0; otaState = OTA_UNKNOWN; hbCounter = 0; silenced = false;
  nextHb = nextImu = nextFwInfo = 0; floodUntil = 0; burstUntil = 0; nextBurstUs = 0;
  driftOn = false; driftSlope = 0.0f; driftStartMs = 0; resetAtMs = 0;
  txOk = txBusy = txFail = rxCmds = spamSent = canReinits = 0; lineLen = 0;
  fwVer[0] = FW_MAJOR; fwVer[1] = FW_MINOR; fwVer[2] = FW_PATCH; fwBuild = FW_BUILD_ID;
  emuActive = faultyFw = false; hbExtraMs = 0; faultyBurstAt = faultyBurstLeft = nextFaultyUs = 0;
#if USE_MPU6050
  imuAddr = 0x68; imuOk = false; imuFail = 0; gzBiasRaw = 0.0f; lastImuRetry = 0;
#endif
}

static size_t printed_frames = 0;
static void flush_output() {
  for (; printed_frames < mock::sent.size(); printed_frames++) {
    const mock::SentFrame& f = mock::sent[printed_frames];
    printf("F,%llu,%X,%u,", (unsigned long long)f.t_us, (unsigned)f.id, f.dlc);
    for (int i = 0; i < f.dlc; i++) printf("%02X", f.data[i]);
    printf("\n");
  }
  size_t start = 0;
  std::string& out = Serial.out;
  while (true) {
    size_t nl = out.find('\n', start);
    if (nl == std::string::npos) break;
    printf("L,%llu,%s\n", (unsigned long long)mock::now_us, out.substr(start, nl - start).c_str());
    start = nl + 1;
  }
  out.erase(0, start);
}

static void boot() {
  reset_sketch_globals();
  mock::boot_us = mock::now_us;
  mock::hung = false;
  mock::rx.clear();
  for (int b = 0; b < 3; b++) mock::tx_free_at[b] = mock::now_us;
  Serial.in.clear();
  try {
    setup();
  } catch (mock::Stop&) {
    printf("X,%llu,hung\n", (unsigned long long)mock::now_us);
  } catch (mock::Reboot&) {
    printf("X,%llu,reboot\n", (unsigned long long)mock::now_us);
    flush_output();
    boot();
  }
  flush_output();
}

static void run_until(uint64_t t_us) {
  while (mock::now_us < t_us) {
    if (mock::hung) { mock::now_us = t_us; break; }   // a hung board does nothing
    try {
      loop();
      mock::now_us += 50;                              // one pass of loop() takes some time
    } catch (mock::Reboot&) {
      flush_output();
      printf("X,%llu,reboot\n", (unsigned long long)mock::now_us);
      boot();
    } catch (mock::Stop&) {
      flush_output();
      printf("X,%llu,hung\n", (unsigned long long)mock::now_us);
    }
    flush_output();
  }
}

static bool parse_hex(const char* s, uint8_t* out, int max, int* n) {
  *n = 0;
  while (*s == ' ') s++;
  while (s[0] && s[1] && *n < max) {
    unsigned v;
    if (sscanf(s, "%2x", &v) != 1) return false;
    out[(*n)++] = (uint8_t)v;
    s += 2;
  }
  return true;
}

int main() {
  boot();
  char line[256];
  while (fgets(line, sizeof line, stdin)) {
    line[strcspn(line, "\r\n")] = '\0';
    if (!line[0] || line[0] == '#') continue;
    const char* arg = line + (line[1] ? 2 : 1);
    if (line[0] == 'T') {
      run_until((uint64_t)strtoull(arg, NULL, 10) * 1000);
    } else if (line[0] == 'S') {
      if (!mock::hung) for (const char* p = arg; *p; p++) Serial.in.push_back(*p);
      if (!mock::hung) Serial.in.push_back('\n');
    } else if (line[0] == 'C' || line[0] == 'K') {
      can_frame f;
      memset(&f, 0, sizeof f);
      unsigned id = 0x010;
      if (line[0] == 'K') { id = (unsigned)strtoul(arg, (char**)&arg, 16); }
      int n = 0;
      parse_hex(arg, f.data, 8, &n);
      f.can_id = id;
      f.can_dlc = (uint8_t)n;
      if (!mock::hung) mock::rx.push_back(f);
    } else if (line[0] == 'R') {
      printf("X,%llu,en_reset\n", (unsigned long long)mock::now_us);
      boot();
    } else if (line[0] == 'O') {
      int slot = 0;
      char st[16] = "";
      sscanf(arg, "%d %15s", &slot, st);
      mock::running.subtype = slot ? ESP_PARTITION_SUBTYPE_APP_OTA_1 : ESP_PARTITION_SUBTYPE_APP_OTA_0;
      mock::ota_state = !strcmp(st, "NEW") ? ESP_OTA_IMG_NEW : !strcmp(st, "PENDING") ? ESP_OTA_IMG_PENDING_VERIFY
                      : !strcmp(st, "VALID") ? ESP_OTA_IMG_VALID : ESP_OTA_IMG_UNDEFINED;
    } else if (line[0] == 'E') {
      mock::eflg = (uint8_t)strtoul(arg, NULL, 16);
    } else if (line[0] == 'I') {
      int ax = 0, ay = 0, az = 16384, gz = 0;
      if (sscanf(arg, "%d %d %d %d", &ax, &ay, &az, &gz) == 4) {
        mock::imu_present = true;
        mock::imu_raw[0] = (int16_t)ax;
        mock::imu_raw[1] = (int16_t)ay;
        mock::imu_raw[2] = (int16_t)az;
        mock::imu_raw[6] = (int16_t)gz;
      } else {
        mock::imu_present = false;
      }
    }
  }
  flush_output();
  printf("M,rollbacks=%d,marked_valid=%d,spi_sck=%d,spi_miso=%d,spi_mosi=%d,spi_cs=%d,crystal=%d,spi_hz=%u,mcp_resets=%d,led_a=%d,led_b=%d\n",
         mock::rollbacks, mock::marked_valid, SPI.sck, SPI.miso, SPI.mosi, SPI.ss, (int)mcp->clock,
         (unsigned)mcp->spi_hz, mcp->resets, mock::pin_level[PIN_LED_BANK_A], mock::pin_level[PIN_LED_BANK_B]);
  return 0;
}
