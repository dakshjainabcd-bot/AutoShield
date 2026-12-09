// AutoShield - TARGET ECU firmware, version 1 (roadmap step 5.7, contract version 1)
// Board: ESP32 Dev Module (classic ESP32). Library: "mcp2515" by autowp (Section 2.4 of the roadmap).
// MPU-6050 (USE_MPU6050 = 1): raw I2C on Wire (no extra IMU library needed).
//
// What it does (contracts/can_catalogue.md):
//   0x100 NODE1_HB      every 100 ms  [node id, counter, state, bank, uptime ms (uint32 LE)]
//   0x110 NODE1_FWINFO  every 1 s and at boot  [major, minor, patch, OTA state, build id (uint16 LE), 0, 0]
//   0x200 NODE1_IMU     every 20 ms   [gyro_z cdps, ax, ay, az milli-g] (int16 LE)
//   0x010 SUP_CMD       from the gateway: SOFT_RESET, SILENCE, RESUME, FW_COMMIT, FW_ROLLBACK,
//                       TEST_BURST (0x1F0 frames for <ms>), SAFE_MODE
// Fault injection (decision D6) arrives as text lines on THIS board's USB serial, 115200 baud
// (contracts/harness_commands.md):
//   INJECT FLOOD <ms>   send ID 0x050 as fast as possible for <ms>
//   INJECT HANG [n]     stop sending and listening until reset; optional n = also hang on the
//                       next n boots (persistent hang, roadmap 6.3 escalation test)
//   INJECT DRIFT <s>    add an offset to gyro_z growing by <s> centi-deg/s per second
//   CLEAR               remove flood, drift and any persistent hang
//   OTA FAULTY          emulated dual-bank deploy of the faulty image (see "Emulated OTA" below)
//   OTA <url>           real image download: Phase 7 (prints a notice for now)
//   STATUS              version, bank, OTA state, faults, CAN counters
// Every line this board prints starts with '#', so the backend never mistakes it for data.
//
// Check on your machine: this sketch was written without the ESP32 toolchain. Compile it,
// upload it, and confirm with the Serial Monitor (STATUS) and the gateway before relying on it.
// Library function names can differ between versions: compare with the autowp examples.

#include <SPI.h>
#include <mcp2515.h>
#include <Preferences.h>
#include <esp_ota_ops.h>
#include <math.h>

// ======================= SETTINGS: edit these lines only =======================
// Pins from your working target sketch (ESP32 Dev Module + MCP2515 module).
const int PIN_CAN_CS   = 5;
const int PIN_CAN_SCK  = 18;
const int PIN_CAN_MISO = 19;
const int PIN_CAN_MOSI = 23;
const int PIN_LED_BANK_A = 26;   // on while running from the first app slot (bank A)
const int PIN_LED_BANK_B = 27;   // on while running from the second app slot (bank B)
const int PIN_IMU_SDA = 21;      // only used when USE_MPU6050 is 1
const int PIN_IMU_SCL = 22;

#define CAN_CRYSTAL     MCP_8MHZ     // the crystal printed on YOUR module: MCP_8MHZ or MCP_16MHZ
#define CAN_SPI_HZ      500000UL     // 500 kHz worked reliably on your breadboard
#define USE_MPU6050     1            // 1 = probe real MPU-6050 (0x68/0x69) over I2C, fallback if absent
#define SERIAL_BAUD     115200

const uint8_t  FW_MAJOR = 1, FW_MINOR = 0, FW_PATCH = 0;
const uint16_t FW_BUILD_ID = 1;
#define EMULATED_OTA    1            // 1 = OTA FAULTY switches to an emulated bank B (no second image needed)
// ===============================================================================

#if USE_MPU6050
#include <Wire.h>
uint8_t imuAddr = 0x68;
bool imuOk = false;
uint8_t imuFail = 0;
float gzBiasRaw = 0.0f;
uint32_t lastImuRetry = 0;
#endif

// Contract constants
const uint8_t  NODE_ID = 1;
const uint16_t ID_SUP_CMD = 0x010, ID_SPAM = 0x050, ID_NODE_HB = 0x100, ID_NODE_FWINFO = 0x110,
               ID_TEST_BURST = 0x1F0, ID_NODE_IMU = 0x200;
enum { CMD_SOFT_RESET = 0x01, CMD_SILENCE = 0x02, CMD_RESUME = 0x03, CMD_FW_COMMIT = 0x04,
       CMD_FW_ROLLBACK = 0x05, CMD_TEST_BURST = 0x06, CMD_SAFE_MODE = 0x07 };
enum { STATE_BOOT = 0, STATE_RUN = 1, STATE_CANARY = 2, STATE_SAFE = 3 };
enum { OTA_UNKNOWN = 0, OTA_NEW = 1, OTA_PENDING_VERIFY = 2, OTA_VALID = 3, OTA_INVALID = 4 };
const uint32_t HB_PERIOD_MS = 100, IMU_PERIOD_MS = 20, FWINFO_PERIOD_MS = 1000;
const uint32_t BURST_INTERVAL_US = 2000;     // 500 frames per second during a TEST_BURST
const uint32_t SOFT_RESET_DELAY_MS = 100;

// Phase 7 (dual-bank OTA): keep a freshly updated image in the PENDING_VERIFY state until the
// gateway sends FW_COMMIT or FW_ROLLBACK. Without this override the Arduino core would mark
// every new image valid at boot. It has no effect on an image uploaded over USB.
// Off until Phase 7 OTA exists, so initArduino() runs the stock pre-setup() path.
#define OTA_HOLD_PENDING_VERIFY 0
#if OTA_HOLD_PENDING_VERIFY
extern "C" bool verifyRollbackLater() { return true; }
#endif

// Emulated OTA (bench, until Phase 7 ships real images): this sketch plays both images. OTA FAULTY
// stores "bank B, faulty image 1.1.1, not yet confirmed" in NVS and reboots, like a real OTA. The
// next boot runs as the canary (CANARY, bank B, OTA PENDING_VERIFY) and behaves like the
// simulator's faulty image (sim/params.py): heartbeats delayed by up to 50 ms, and from 3 s after
// boot a burst of 30 frames of ID 0x3A0 (not in the catalogue) every second. The bootloader rule
// is emulated too: FW_ROLLBACK, or any reset before FW_COMMIT, boots bank A (1.0.0) again.
const uint8_t  FAULTY_VER[3] = {1, 1, 1};
const uint16_t FAULTY_BUILD_ID = 3;
const uint16_t ID_FAULTY_BURST = 0x3A0;
const uint32_t FAULTY_HB_DELAY_MAX_MS = 50, FAULTY_BURST_AFTER_MS = 3000, FAULTY_BURST_EVERY_MS = 1000;
const uint32_t FAULTY_BURST_FRAMES = 30, FAULTY_BURST_GAP_US = 1667;   // 30 frames in 50 ms
enum { EMU_NONE = 0, EMU_NEW = 1, EMU_PENDING = 2, EMU_VALID = 3 };   // NVS key "emu_ota"

MCP2515* mcp = nullptr;
Preferences prefs;

uint8_t nodeState = STATE_BOOT;
uint8_t bank = 0, otaState = OTA_UNKNOWN;
uint8_t hbCounter = 0;
bool silenced = false;
uint32_t nextHb = 0, nextImu = 0, nextFwInfo = 0;
uint32_t floodUntil = 0;             // millis() deadline, 0 = no flood
uint32_t burstUntil = 0, nextBurstUs = 0;
bool driftOn = false;
float driftSlope = 0.0f;
uint32_t driftStartMs = 0;
uint32_t resetAtMs = 0;              // pending soft reset, 0 = none
uint32_t txOk = 0, txBusy = 0, txFail = 0, rxCmds = 0, spamSent = 0, canReinits = 0;
uint8_t fwVer[3] = {FW_MAJOR, FW_MINOR, FW_PATCH};   // the image running (emulated OTA can change it)
uint16_t fwBuild = FW_BUILD_ID;
bool emuActive = false;              // running the emulated bank-B image
bool faultyFw = false;               // ... and it is the faulty one
uint32_t hbExtraMs = 0;              // faulty image: delay of the next heartbeat
uint32_t faultyBurstAt = 0, faultyBurstLeft = 0, nextFaultyUs = 0;
char lineBuf[96];
size_t lineLen = 0;

// ---------------------------------------------------------------- CAN helpers
bool canInit() {
  if (mcp->reset() != MCP2515::ERROR_OK) return false;
  if (mcp->setBitrate(CAN_500KBPS, CAN_CRYSTAL) != MCP2515::ERROR_OK) return false;
  return mcp->setNormalMode() == MCP2515::ERROR_OK;
}

// Never blocks: if all three TX buffers are busy the frame is skipped and counted.
bool canSend(uint16_t id, const uint8_t* data) {
  struct can_frame f;
  f.can_id = id;
  f.can_dlc = 8;
  memcpy(f.data, data, 8);
  MCP2515::ERROR e = mcp->sendMessage(&f);
  if (e == MCP2515::ERROR_OK) { txOk++; return true; }
  if (e == MCP2515::ERROR_ALLTXBUSY) txBusy++; else txFail++;
  return false;
}

void put16(uint8_t* p, int32_t v) {          // little-endian int16, clamped
  if (v > 32767) v = 32767;
  if (v < -32768) v = -32768;
  p[0] = (uint8_t)(v & 0xFF);
  p[1] = (uint8_t)((v >> 8) & 0xFF);
}

// ---------------------------------------------------------------- OTA state (bank, state)
void readOtaState() {
  const esp_partition_t* run = esp_ota_get_running_partition();
  bank = (run != NULL && run->subtype == ESP_PARTITION_SUBTYPE_APP_OTA_1) ? 1 : 0;
  esp_ota_img_states_t st;
  otaState = OTA_UNKNOWN;
  if (run != NULL && esp_ota_get_state_partition(run, &st) == ESP_OK) {
    if (st == ESP_OTA_IMG_NEW) otaState = OTA_NEW;
    else if (st == ESP_OTA_IMG_PENDING_VERIFY) otaState = OTA_PENDING_VERIFY;
    else if (st == ESP_OTA_IMG_VALID) otaState = OTA_VALID;
    else if (st == ESP_OTA_IMG_INVALID || st == ESP_OTA_IMG_ABORTED) otaState = OTA_INVALID;
  }
  digitalWrite(PIN_LED_BANK_A, bank == 0 ? HIGH : LOW);
  digitalWrite(PIN_LED_BANK_B, bank == 1 ? HIGH : LOW);
}

// Called at boot after readOtaState(): apply the emulated bank (see "Emulated OTA" above).
void applyEmulatedOta() {
#if EMULATED_OTA
  uint8_t emu = prefs.getUChar("emu_ota", EMU_NONE);
  if (emu == EMU_PENDING) {
    // Bootloader rule: a reset before the new image was confirmed rolls back.
    prefs.putUChar("emu_ota", EMU_NONE);
    Serial.println("# emulated OTA: bank B was reset before FW_COMMIT, rolled back to bank A");
    emu = EMU_NONE;
  } else if (emu == EMU_NEW) {
    prefs.putUChar("emu_ota", EMU_PENDING);        // first boot of the new image: canary
    emu = EMU_PENDING;
  }
  if (emu == EMU_NONE) return;
  emuActive = true;
  faultyFw = true;
  bank = 1;
  otaState = emu == EMU_PENDING ? OTA_PENDING_VERIFY : OTA_VALID;
  memcpy(fwVer, FAULTY_VER, 3);
  fwBuild = FAULTY_BUILD_ID;
  digitalWrite(PIN_LED_BANK_A, LOW);
  digitalWrite(PIN_LED_BANK_B, HIGH);
  Serial.printf("# emulated OTA: running bank B, faulty image %u.%u.%u (%s)\n", fwVer[0], fwVer[1],
                fwVer[2], emu == EMU_PENDING ? "canary, pending verify" : "committed");
#endif
}

// Leave the emulated bank B: back to bank A on the next boot (FW_ROLLBACK, CLEAR).
void emulatedRollback(const char* why) {
  prefs.putUChar("emu_ota", EMU_NONE);
  Serial.printf("# %s: rolling back to bank A and rebooting\n", why);
  Serial.flush();
  ESP.restart();
}

// ---------------------------------------------------------------- frames
void sendHeartbeat() {
  uint8_t d[8];
  uint32_t up = millis();
  d[0] = NODE_ID; d[1] = hbCounter++; d[2] = nodeState; d[3] = bank;
  d[4] = up & 0xFF; d[5] = (up >> 8) & 0xFF; d[6] = (up >> 16) & 0xFF; d[7] = (up >> 24) & 0xFF;
  canSend(ID_NODE_HB, d);
}

void sendFwInfo() {
  uint8_t d[8] = {fwVer[0], fwVer[1], fwVer[2], otaState,
                  (uint8_t)(fwBuild & 0xFF), (uint8_t)(fwBuild >> 8), 0, 0};
  canSend(ID_NODE_FWINFO, d);
}

// ---------------------------------------------------------------- MPU-6050 (raw I2C)
#if USE_MPU6050
bool imuWrite(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(imuAddr);
  Wire.write(reg);
  Wire.write(val);
  return Wire.endTransmission() == 0;
}

// r[0..6] = ax, ay, az, temp, gx, gy, gz (raw int16)
bool imuReadRaw(int16_t* r) {
  Wire.beginTransmission(imuAddr);
  Wire.write((uint8_t)0x3B);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((uint8_t)imuAddr, (size_t)14, true) != 14) return false;
  for (int i = 0; i < 7; i++) {
    uint8_t h = (uint8_t)Wire.read();
    uint8_t l = (uint8_t)Wire.read();
    r[i] = (int16_t)((h << 8) | l);
  }
  return true;
}

bool imuBegin() {
  const uint8_t addrs[2] = {0x68, 0x69};
  for (int i = 0; i < 2; i++) {
    imuAddr = addrs[i];
    Wire.beginTransmission(imuAddr);
    if (Wire.endTransmission() != 0) continue;
    Wire.beginTransmission(imuAddr);
    Wire.write((uint8_t)0x75);                        // WHO_AM_I
    Wire.endTransmission(false);
    Wire.requestFrom((uint8_t)imuAddr, (size_t)1, true);
    uint8_t who = Wire.available() ? (uint8_t)Wire.read() : 0;
    Serial.printf("# IMU found at 0x%02X, WHO_AM_I=0x%02X\n", imuAddr, who);
    if (!imuWrite(0x6B, 0x00)) continue;              // wake up
    delay(100);
    imuWrite(0x6B, 0x01);                             // clock = gyro X PLL
    imuWrite(0x1A, 0x03);                             // low-pass filter ~44 Hz
    imuWrite(0x1B, 0x00);                             // gyro  +-250 deg/s (131.0 LSB per deg/s)
    imuWrite(0x1C, 0x00);                             // accel +-2 g       (16384 LSB per g)
    delay(50);
    return true;
  }
  return false;
}

void imuCalibrate() {
  long sum = 0;
  int n = 0;
  int16_t r[7];
  for (int i = 0; i < 150; i++) {
    if (imuReadRaw(r)) { sum += r[6]; n++; }
    delay(3);
  }
  if (n > 50) {
    gzBiasRaw = (float)sum / n;
    Serial.printf("# MPU6050 ready at 0x%02X, gyro_z bias %.1f cdps (subtracted)\n",
                  imuAddr, gzBiasRaw * 100.0f / 131.0f);
  } else {
    Serial.println("# MPU6050 calibration failed (no readings)");
  }
}
#endif

// gyro_z in centi-degrees per second; ax, ay, az in milli-g.
void readImu(int32_t* gz, int32_t* ax, int32_t* ay, int32_t* az) {
#if USE_MPU6050
  int16_t r[7];
  if (imuOk && imuReadRaw(r)) {
    imuFail = 0;
    *ax = (int32_t)r[0] * 1000 / 16384;
    *ay = (int32_t)r[1] * 1000 / 16384;
    *az = (int32_t)r[2] * 1000 / 16384;
    *gz = (int32_t)lroundf(((float)r[6] - gzBiasRaw) * 100.0f / 131.0f);
    return;
  }
  if (imuOk && ++imuFail >= 5) {
    imuOk = false;
    Serial.println("# IMU stopped answering - using fallback until reconnected");
  }
  if (!imuOk && (uint32_t)(millis() - lastImuRetry) >= 5000) {
    lastImuRetry = millis();
    if (imuBegin()) {
      imuOk = true;
      imuFail = 0;
      imuCalibrate();
      if (imuReadRaw(r)) {
        *ax = (int32_t)r[0] * 1000 / 16384;
        *ay = (int32_t)r[1] * 1000 / 16384;
        *az = (int32_t)r[2] * 1000 / 16384;
        *gz = (int32_t)lroundf(((float)r[6] - gzBiasRaw) * 100.0f / 131.0f);
        return;
      }
    }
  }
#endif
  // Fallback at rest when no physical IMU is connected.
  *gz = (int32_t)(esp_random() % 17) - 8;
  *ax = 0; *ay = 0; *az = 1000;
}

void sendImu() {
  int32_t gz, ax, ay, az;
  readImu(&gz, &ax, &ay, &az);
  if (driftOn) gz += (int32_t)lroundf(driftSlope * (millis() - driftStartMs) / 1000.0f);
  uint8_t d[8];
  put16(d, gz); put16(d + 2, ax); put16(d + 4, ay); put16(d + 6, az);
  canSend(ID_NODE_IMU, d);
}

// ---------------------------------------------------------------- commands from the gateway
void handleSupCmd(const struct can_frame& f) {
  if (f.can_dlc < 4) return;
  uint8_t target = f.data[0], cmd = f.data[1];
  uint16_t arg = (uint16_t)(f.data[2] | (f.data[3] << 8));
  if (target != NODE_ID && target != 0xFF) return;
  rxCmds++;
  switch (cmd) {
    case CMD_SOFT_RESET:
      Serial.println("# CAN command: SOFT_RESET");
      resetAtMs = millis() + SOFT_RESET_DELAY_MS;
      if (resetAtMs == 0) resetAtMs = 1;
      break;
    case CMD_SILENCE: silenced = true; Serial.println("# CAN command: SILENCE"); break;
    case CMD_RESUME: silenced = false; Serial.println("# CAN command: RESUME"); break;
    case CMD_FW_COMMIT:
      if (emuActive && otaState == OTA_PENDING_VERIFY) {
        prefs.putUChar("emu_ota", EMU_VALID);
        otaState = OTA_VALID;
        if (nodeState == STATE_CANARY) nodeState = STATE_RUN;
        Serial.println("# CAN command: FW_COMMIT, emulated bank B marked valid");
      } else if (otaState == OTA_PENDING_VERIFY) {
        esp_ota_mark_app_valid_cancel_rollback();
        readOtaState();
        if (nodeState == STATE_CANARY) nodeState = STATE_RUN;
        Serial.println("# CAN command: FW_COMMIT, image marked valid");
      } else {
        Serial.println("# CAN command: FW_COMMIT ignored (image is not pending verify)");
      }
      break;
    case CMD_FW_ROLLBACK:
      if (emuActive && otaState == OTA_PENDING_VERIFY) {
        emulatedRollback("CAN command: FW_ROLLBACK (emulated OTA)");
      } else if (otaState == OTA_PENDING_VERIFY) {
        Serial.println("# CAN command: FW_ROLLBACK, rolling back and rebooting");
        Serial.flush();
        esp_ota_mark_app_invalid_rollback_and_reboot();   // returns only if it failed
        Serial.println("# FW_ROLLBACK failed (no previous valid image?)");
      } else {
        Serial.println("# CAN command: FW_ROLLBACK ignored (image is not pending verify)");
      }
      break;
    case CMD_TEST_BURST:
      burstUntil = millis() + arg;
      if (burstUntil == 0) burstUntil = 1;
      nextBurstUs = micros();
      Serial.printf("# CAN command: TEST_BURST %u ms\n", arg);
      break;
    case CMD_SAFE_MODE:
      nodeState = STATE_SAFE;
      Serial.println("# CAN command: SAFE_MODE (heartbeat only)");
      break;
    default:
      Serial.printf("# unknown CAN command 0x%02X\n", cmd);
  }
}

void pollCan() {
  struct can_frame f;
  for (int i = 0; i < 4; i++) {          // drain both RX buffers
    if (mcp->readMessage(&f) != MCP2515::ERROR_OK) break;
    if ((f.can_id & 0x7FF) == ID_SUP_CMD && !(f.can_id & CAN_EFF_FLAG)) handleSupCmd(f);
  }
}

// ---------------------------------------------------------------- harness (USB serial)
// A hung node sends and receives nothing on CAN; only EN/power-cycle recovers it, or a CLEAR
// line on this harness port (Reset bench), which also removes a persistent hang.
void hangForever(const char* why) {
  Serial.printf("# HANG (%s): no CAN traffic until reset\n", why);
  Serial.flush();
  for (;;) {
    delay(1000);
    while (Serial.available()) {
      char c = (char)Serial.read();
      if (c == '\r') continue;
      if (c != '\n') { if (lineLen < sizeof(lineBuf) - 1) lineBuf[lineLen++] = c; continue; }
      lineBuf[lineLen] = '\0';
      lineLen = 0;
      if (strcasecmp(lineBuf, "CLEAR") == 0) {
        prefs.putUChar("hang_boots", 0);
        Serial.println("# CLEAR while hung: hang removed, restarting");
        Serial.flush();
        ESP.restart();
      }
    }
  }
}

const char* resetReasonName() {
  switch (esp_reset_reason()) {
    case ESP_RST_POWERON: return "POWERON/EN";     // the EN relay reads as a power-on reset
    case ESP_RST_SW: return "SOFTWARE";
    case ESP_RST_PANIC: return "PANIC";
    case ESP_RST_BROWNOUT: return "BROWNOUT";
    case ESP_RST_INT_WDT: case ESP_RST_TASK_WDT: case ESP_RST_WDT: return "WATCHDOG";
    default: return "OTHER";
  }
}

void printStatus() {
  uint8_t eflg = mcp->getErrorFlags();
  Serial.printf("# STATUS fw=%u.%u.%u build=%u bank=%c ota=%u state=%u silenced=%d uptime=%lus%s\n",
                fwVer[0], fwVer[1], fwVer[2], fwBuild, bank ? 'B' : 'A', otaState, nodeState,
                silenced, (unsigned long)(millis() / 1000), emuActive ? " emulated_ota" : "");
  Serial.printf("# STATUS flood=%d drift=%d slope=%.2f hang_boots=%u imu=%s\n",
                floodUntil != 0, driftOn, driftSlope, prefs.getUChar("hang_boots", 0),
#if USE_MPU6050
                imuOk ? "MPU6050" : "not_found"
#else
                "simulated"
#endif
                );
  Serial.printf("# STATUS tx_ok=%lu tx_busy=%lu tx_fail=%lu spam=%lu cmds=%lu reinit=%lu EFLG=0x%02X\n",
                (unsigned long)txOk, (unsigned long)txBusy, (unsigned long)txFail,
                (unsigned long)spamSent, (unsigned long)rxCmds, (unsigned long)canReinits, eflg);
}

void handleLine(char* line) {
  char* cmd = strtok(line, " \t");
  if (cmd == NULL) return;
  char* arg = strtok(NULL, " \t");
  if (strcasecmp(cmd, "STATUS") == 0) {
    printStatus();
  } else if (strcasecmp(cmd, "CLEAR") == 0) {
    // Back to nominal (Reset bench): faults, test burst, silence and safe mode.
    floodUntil = 0; driftOn = false; burstUntil = 0; silenced = false;
    prefs.putUChar("hang_boots", 0);
    if (nodeState == STATE_SAFE) nodeState = (otaState == OTA_PENDING_VERIFY) ? STATE_CANARY : STATE_RUN;
    Serial.println("# CLEAR: flood, drift, persistent hang, burst, silence and safe mode removed");
    if (emuActive || prefs.getUChar("emu_ota", EMU_NONE) != EMU_NONE)
      emulatedRollback("CLEAR: emulated bank B active");    // Reset bench: back to the factory image
  } else if (strcasecmp(cmd, "OTA") == 0) {
#if EMULATED_OTA
    if (arg != NULL && strcasecmp(arg, "FAULTY") == 0) {
      if (emuActive && otaState == OTA_PENDING_VERIFY) {
        Serial.println("# OTA FAULTY ignored: a canary is already running (FW_ROLLBACK or CLEAR first)");
        return;
      }
      prefs.putUChar("emu_ota", EMU_NEW);
      Serial.printf("# OTA FAULTY: image %u.%u.%u written to bank B (emulated), rebooting into it\n",
                    FAULTY_VER[0], FAULTY_VER[1], FAULTY_VER[2]);
      Serial.flush();
      ESP.restart();
    }
#endif
    Serial.println("# OTA <url> arrives in Phase 7 (use OTA FAULTY for the emulated deploy)");
  } else if (strcasecmp(cmd, "INJECT") == 0 && arg != NULL) {
    char* val = strtok(NULL, " \t");
    if (strcasecmp(arg, "FLOOD") == 0) {
      long ms = val ? atol(val) : 5000;
      if (ms < 1) ms = 1;
      floodUntil = millis() + (uint32_t)ms;
      if (floodUntil == 0) floodUntil = 1;
      Serial.printf("# INJECT FLOOD %ld ms\n", ms);
    } else if (strcasecmp(arg, "DRIFT") == 0) {
      driftSlope = val ? (float)atof(val) : 50.0f;
      driftStartMs = millis();
      driftOn = true;
      Serial.printf("# INJECT DRIFT %.2f cdps per second\n", driftSlope);
    } else if (strcasecmp(arg, "HANG") == 0) {
      long boots = val ? atol(val) : 0;
      if (boots < 0) boots = 0;
      if (boots > 20) boots = 20;
      prefs.putUChar("hang_boots", (uint8_t)boots);
      hangForever(boots ? "injected, persistent" : "injected");
    } else {
      Serial.printf("# unknown fault '%s' (FLOOD, HANG, DRIFT)\n", arg);
    }
  } else {
    Serial.printf("# unknown command '%s' (INJECT, CLEAR, OTA FAULTY, STATUS)\n", cmd);
  }
}

void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      lineBuf[lineLen] = '\0';
      handleLine(lineBuf);
      lineLen = 0;
    } else if (lineLen < sizeof(lineBuf) - 1) {
      lineBuf[lineLen++] = c;
    }
  }
}

// ---------------------------------------------------------------- Arduino
void setup() {
  Serial.begin(SERIAL_BAUD);
  Serial.println("# setup() reached");          // printed before anything else can hang
  pinMode(PIN_LED_BANK_A, OUTPUT);
  pinMode(PIN_LED_BANK_B, OUTPUT);
  pinMode(PIN_CAN_CS, OUTPUT);
  digitalWrite(PIN_CAN_CS, HIGH);
  delay(200);
  Serial.printf("# AutoShield target v%u.%u.%u (build %u) booting, reset reason %s\n",
                FW_MAJOR, FW_MINOR, FW_PATCH, FW_BUILD_ID, resetReasonName());

  prefs.begin("autoshield", false);
  uint8_t hangBoots = prefs.getUChar("hang_boots", 0);
  if (hangBoots > 0) {                                 // persistent hang test (roadmap 6.3)
    prefs.putUChar("hang_boots", hangBoots - 1);
    hangForever("persistent, re-applied at boot");
  }

  readOtaState();
  applyEmulatedOta();
  // Make sure SPI uses the pins above (the library may already have started SPI with defaults).
  SPI.end();
  SPI.begin(PIN_CAN_SCK, PIN_CAN_MISO, PIN_CAN_MOSI, PIN_CAN_CS);
  mcp = new MCP2515(PIN_CAN_CS, CAN_SPI_HZ, &SPI);   // &SPI: stop the library re-running SPI.begin() on default pins
  bool ok = false;
  for (int attempt = 1; attempt <= 5 && !ok; attempt++) {
    ok = canInit();
    if (!ok) { Serial.printf("# MCP2515 init failed (attempt %d/5)\n", attempt); delay(200); }
  }
  if (!ok) {
    Serial.println("# ERROR: MCP2515 not responding. Check 5V, GND, CS/SCK/MISO/MOSI and CAN_CRYSTAL.");
  }

#if USE_MPU6050
  Wire.begin(PIN_IMU_SDA, PIN_IMU_SCL);
  Wire.setClock(100000);
  lastImuRetry = millis();
  imuOk = imuBegin();
  if (imuOk) {
    imuCalibrate();
    Serial.println("# MPU6050 active - sending REAL sensor data");
  } else {
    Serial.println("# WARN: MPU6050 not found at 0x68/0x69 - using fallback until connected");
  }
#endif

  nodeState = (otaState == OTA_PENDING_VERIFY) ? STATE_CANARY : STATE_RUN;
  uint32_t now = millis();
  nextHb = now + HB_PERIOD_MS;
  nextImu = now + IMU_PERIOD_MS;
  nextFwInfo = now;                                    // firmware info is sent at boot
  faultyBurstAt = faultyFw ? now + FAULTY_BURST_AFTER_MS : 0;
  if (faultyFw && faultyBurstAt == 0) faultyBurstAt = 1;
  Serial.printf("# ready: bank %c, OTA state %u, node state %u. Type STATUS for details.\n",
                bank ? 'B' : 'A', otaState, nodeState);
}

void loop() {
  pollSerial();
  pollCan();
  uint32_t now = millis();

  if (resetAtMs != 0 && (int32_t)(now - resetAtMs) >= 0) {
    Serial.println("# soft reset now");
    Serial.flush();
    ESP.restart();
  }
  if (floodUntil != 0 && (int32_t)(now - floodUntil) >= 0) {
    floodUntil = 0;
    Serial.println("# flood ended");
  }
  if (burstUntil != 0 && (int32_t)(now - burstUntil) >= 0) burstUntil = 0;

  // Periodic frames on fixed deadlines (no drift). In SAFE mode only the heartbeat is sent.
  if (!silenced) {
    if ((int32_t)(now - (nextHb + hbExtraMs)) >= 0) {
      nextHb += HB_PERIOD_MS;
      sendHeartbeat();
      hbExtraMs = faultyFw ? esp_random() % (FAULTY_HB_DELAY_MAX_MS + 1) : 0;   // erratic timing
    }
    if (nodeState != STATE_SAFE) {
      if ((int32_t)(now - nextImu) >= 0) { nextImu += IMU_PERIOD_MS; sendImu(); }
      if ((int32_t)(now - nextFwInfo) >= 0) { nextFwInfo += FWINFO_PERIOD_MS; sendFwInfo(); }
      if (burstUntil != 0 && (int32_t)(micros() - nextBurstUs) >= 0) {
        nextBurstUs += BURST_INTERVAL_US;
        static const uint8_t burst[8] = {0xB0, 0xB1, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7};
        canSend(ID_TEST_BURST, burst);
      }
      if (faultyBurstAt != 0 && faultyBurstLeft == 0 && (int32_t)(now - faultyBurstAt) >= 0) {
        faultyBurstAt += FAULTY_BURST_EVERY_MS;        // the faulty image: unknown ID bursts
        if (faultyBurstAt == 0) faultyBurstAt = 1;
        faultyBurstLeft = FAULTY_BURST_FRAMES;
        nextFaultyUs = micros();
      }
      if (faultyBurstLeft != 0 && (int32_t)(micros() - nextFaultyUs) >= 0) {
        static const uint8_t bad[8] = {0xAA, 0xAA, 0xAA, 0xAA, 0xAA, 0xAA, 0xAA, 0xAA};
        nextFaultyUs += FAULTY_BURST_GAP_US;
        faultyBurstLeft--;
        canSend(ID_FAULTY_BURST, bad);
      }
      if (floodUntil != 0) {                          // as fast as the TX buffers allow
        static const uint8_t spam[8] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};
        if (canSend(ID_SPAM, spam)) spamSent++;
      }
    }
  } else {
    // keep the schedule moving so frames do not burst out after RESUME
    if ((int32_t)(now - nextHb) >= 0) nextHb = now + HB_PERIOD_MS;
    if ((int32_t)(now - nextImu) >= 0) nextImu = now + IMU_PERIOD_MS;
    if ((int32_t)(now - nextFwInfo) >= 0) nextFwInfo = now + FWINFO_PERIOD_MS;
  }

  // Every 100 ms: recover from bus-off, and from an MCP2515 that stopped answering on SPI
  // (every register then reads 0xFF: loose wire or 5 V dip, seen on this bench before).
  static uint32_t nextCheck = 0, lastWarn = 0;
  if ((int32_t)(now - nextCheck) >= 0) {
    nextCheck = now + 100;
    uint8_t eflg = mcp->getErrorFlags();
    if (eflg == 0xFF || (eflg & MCP2515::EFLG_TXBO)) {
      canReinits++;
      if ((int32_t)(now - lastWarn) >= 2000 || lastWarn == 0) {
        lastWarn = now;
        Serial.println(eflg == 0xFF
          ? "# MCP2515 not answering on SPI (reads 0xFF): check 5V, GND, CS 5, SCK 18, MISO 19, MOSI 23. Re-initialising"
          : "# CAN bus-off detected, re-initialising the MCP2515");
      }
      canInit();
    }
  }
}
