// AutoShield - GATEWAY firmware, version 1 (roadmap Phase 5, contract version 1)
// Board: ESP32S3 Dev Module. Libraries: "mcp2515" by autowp; for the OLED (USE_OLED 1):
// Adafruit GFX + Adafruit SH110X; for a reference IMU (USE_REF_IMU 1): Adafruit MPU6050.
//
// The gateway is the supervisor. Every 100 ms it runs the C++ port of the Python reference
// (autoshield_supervisor.h: features, monitors, SVM, policy), acts on the target, and sends one
// telemetry JSON line (plus event lines) to the laptop over USB serial. The backend reads them
// with backend/bridge_serial.py, so every line must follow contracts/telemetry_schema.md.
// Debug text always starts with '#'.
//
// Commands from the laptop (one JSON line each):
//   {"type":"cmd","cmd":"auto_recovery","on":false}
//   {"type":"cmd","cmd":"test_burst","node":1,"ms":2000}
//   {"type":"cmd","cmd":"reset_bench"}
//   {"type":"cmd","cmd":"fw_deploy","node":1}  the laptop is deploying firmware to the target now
//   {"type":"cmd","cmd":"replay","on":true}     then trace lines F/R/B/D/A (tools/replay.py send)
// In replay mode the CAN bus is ignored and NO action reaches the target: decisions are only
// reported, so a replay can never reset or isolate the real node.
//
// The files config.h, model_params.h, model_test_vectors.h and autoshield_supervisor.h in this
// folder are COPIES made by tools/export_header.py. Never edit them here.
//
// Check on your machine: written and tested on a laptop against stand-in libraries
// (firmware/tests/host), not compiled for the ESP32 here. Compile, upload, and check the
// Serial Monitor before connecting the backend.

#include <SPI.h>
#include <Wire.h>
#include <mcp2515.h>
#include "autoshield_supervisor.h"

// ======================= SETTINGS: edit these lines only =======================
// Pins from your working gateway sketch (ESP32-S3 + MCP2515 + SH1106 OLED + relay).
const int PIN_CAN_CS   = 10;
const int PIN_CAN_SCK  = 12;
const int PIN_CAN_MISO = 13;
const int PIN_CAN_MOSI = 11;
const int PIN_CAN_INT  = -1;     // MCP2515 INT through a 5V->3.3V divider; -1 = not wired (poll every 1 ms)
const int PIN_I2C_SDA  = 8;      // OLED (and the reference IMU at 0x69, if fitted)
const int PIN_I2C_SCL  = 9;
const int PIN_LED_GREEN = 16;
const int PIN_LED_RED   = 18;
const int PIN_BUZZER    = 17;    // passive buzzer
const int PIN_EN_RELAY  = 21;    // relay that pulls the TARGET's EN pin to GND = hard reset
const bool RELAY_ACTIVE_HIGH = true;
const uint32_t EN_PULSE_MS = 400;  // 400 ms worked on your bench (roadmap suggests ~100 ms)

// Isolation (policy action ISOLATE). Your relay is wired to EN (reset), so isolation defaults to
// SOFTWARE: the gateway sends SILENCE and later RESUME (roadmap Section 9 fallback, say so in the
// demo). If a second relay cuts the target MCP2515's 5 V, put its pin here (it is then used instead).
const int PIN_ISOLATION_RELAY = -1;

#define CAN_CRYSTAL   MCP_8MHZ      // the crystal printed on YOUR module
#define CAN_SPI_HZ    500000UL      // 500 kHz worked reliably on your breadboard
#define USE_OLED      1             // SH1106 128x64 at 0x3C
#define USE_REF_IMU   0             // 1 = second MPU-6050 at 0x69 on the gateway (drift reference)
#ifndef REST_REFERENCE
#define REST_REFERENCE 1            // USE_REF_IMU 0 only: 1 = bench at rest, reference = target gyro_z learned after arming
#endif
#define REST_BASELINE_FRAMES 50     // target IMU frames averaged into the resting baseline (1 s at 50 Hz)
#define SERIAL_BAUD   115200        // must match AUTOSHIELD_BAUD in the backend
#define DEPLOY_GRACE_S 3.0f         // fw_deploy: heartbeat gap and SVM ignored this long (bench boot ~1.4 s + 1 s window)
// ===============================================================================

#if USE_OLED
#include <Adafruit_GFX.h>
#include <Adafruit_SH110X.h>
Adafruit_SH1106G display(128, 64, &Wire, -1);
#endif
#if USE_REF_IMU
#include <Adafruit_MPU6050.h>
#include <Adafruit_Sensor.h>
Adafruit_MPU6050 refImu;
float refBias = 0.0f;
#endif

// ---------------------------------------------------------------- shared state
struct RxFrame { int64_t t_us; uint16_t id; uint8_t dlc; uint8_t data[8]; };

MCP2515* mcp = nullptr;
SemaphoreHandle_t spiLock;          // the MCP2515 library is not thread-safe
QueueHandle_t rxQueue;              // CAN receive task -> supervisor (loop)
TaskHandle_t rxTask = NULL;
volatile uint32_t rxOverflow = 0, rxQueueFull = 0;

static AsSupervisor sup;            // large: static storage, never on a task stack
static AsStep out;

int64_t nextStepUs = 0;
uint8_t gwCounter = 0;
bool autoRecovery = true;
bool replayMode = false;
// Supervision starts ("arms") when the target's first heartbeat (0x100) is heard: after power-up
// and after a bench reset the target may still be booting, and that is not a fault.
bool armed = false;
int64_t armNotBeforeUs = 0;         // heartbeats older than this cannot arm (stale, from before a reset)
int64_t replayNextEnd = 0;
bool canOk = false;
uint32_t enPulseUntil = 0;          // millis() when the EN relay is released, 0 = idle
uint32_t parseErrors = 0;

// What the gateway has learned about the node from its frames (backend/telemetry.py NodeTracker).
struct NodeInfo {
  uint8_t state = 255;              // 255 = not heard yet (reported as BOOT)
  uint8_t bank = 0;
  uint8_t ver[3] = {0, 0, 0};
  uint8_t ota = 0;
  int16_t gz = 0;
} node;
float lastRefGz = 0.0f;
// Re-arm after a reset the gateway started (reset_bench, drift recovery): if the target has not
// sent a heartbeat by rearmFallbackAt, the EN relay is pulsed (once).
uint32_t rearmFallbackAt = 0;       // millis(), 0 = none
bool rearmAnnounce = false;         // report node_restored when the target is back

#if !USE_REF_IMU && REST_REFERENCE
// Resting reference (single-IMU bench): the target's own gyro_z at rest. A real MPU-6050 keeps a
// bias (this bench: about -473 cdps), so 0 cdps would read as drift. Learned from
// REST_BASELINE_FRAMES consecutive frames that are provably at rest (no jump between frames, no
// ramp between the first and second half), so a boot transient or an active drift ramp is never
// learned. Re-learned after every (re)arm and every target reboot (its bias is re-calibrated at
// boot). Once learned it follows slow thermal bias changes, but only while the residual is below
// the drift warning level, so an injected drift is never absorbed.
#define REST_SKIP_FRAMES    5       // frames ignored after (re)arm or a reboot
#define REST_MAX_STEP_CDPS  60      // frame-to-frame jump above this restarts the block
#define REST_MAX_SLOPE_CDPS 10.0f   // |mean(first half) - mean(second half)| above this = ramp
#define REST_TRACK_GAIN     0.0003f // per frame: ~65 s time constant at 50 Hz
#define REST_MAX_RAMPS      3       // blocks rejected as a ramp before the earliest one is used
int32_t restSumA = 0, restSumB = 0;
int restCount = 0, restSkip = REST_SKIP_FRAMES;
int16_t restPrev = 0;
uint32_t restRejects = 0;
int restRamps = 0;                  // consecutive blocks rejected as a ramp
float restFirstRamp = 0.0f;         // start of the earliest of them
bool restReady = false;
float restBaseline = 0.0f;
uint32_t lastUptimeMs = 0;
bool haveUptime = false;

void restRelearn(const char* why) {
  restSumA = restSumB = 0;
  restCount = 0;
  restSkip = REST_SKIP_FRAMES;
  restRejects = 0;
  restRamps = 0;
  restReady = false;
  if (why) Serial.printf("# resting reference: re-learning (%s)\n", why);
}

void restFrame(int16_t gz) {
  if (restReady) {
    float r = (float)gz - restBaseline;
    if (fabsf(r) < CFG_DRIFT_WARN_CDPS) restBaseline += REST_TRACK_GAIN * r;
    return;
  }
  if (restSkip > 0) { restSkip--; restPrev = gz; return; }
  bool bad = gz == 32767 || gz == -32768 || abs((int)gz - (int)restPrev) > REST_MAX_STEP_CDPS;
  restPrev = gz;
  if (bad) { restSumA = restSumB = 0; restCount = 0; restRejects++; return; }
  const int half = REST_BASELINE_FRAMES / 2;
  if (restCount < half) restSumA += gz; else restSumB += gz;
  if (++restCount < REST_BASELINE_FRAMES) return;
  float mA = (float)restSumA / half, mB = (float)restSumB / (REST_BASELINE_FRAMES - half);
  restSumA = restSumB = 0;
  restCount = 0;
  if (fabsf(mA - mB) > REST_MAX_SLOPE_CDPS) {
    if (restRamps++ == 0) restFirstRamp = mA;
    Serial.printf("# resting reference: target gyro not at rest (%.1f -> %.1f cdps), waiting\n", mA, mB);
    if (restRamps >= REST_MAX_RAMPS) {
      // Still ramping (drift already active when supervision started): use the earliest reading
      // as the reference, so the drift monitor sees the ramp instead of having no reference.
      restBaseline = restFirstRamp;
      restReady = true;
      Serial.printf("# resting reference: gyro keeps ramping, using its earliest reading %.1f cdps\n", restBaseline);
    }
    return;
  }
  restRamps = 0;
  restBaseline = (mA + mB) / 2.0f;
  restReady = true;
  Serial.printf("# resting reference learned: %.1f cdps (%d stable frames)\n", restBaseline,
                REST_BASELINE_FRAMES);
}

// Bench drift recovery (auto_recovery on). The policy only flags a drifting sensor (FLAG_SENSOR,
// MEDIUM, trust 0). On this bench the drift is injected in the target's RAM, so a restart clears
// it: SOFT_RESET over CAN, the EN relay if the target does not come back, then a full re-arm
// (supervisor latches cleared, reference re-learned). A drift that is back within
// DRIFT_RETRY_MS of such a restart is a real sensor fault: it stays flagged until Reset bench.
#define DRIFT_RETRY_MS 30000
bool driftRecovered = false, driftGaveUp = false;
uint32_t lastDriftRecoveryMs = 0;
#endif

char lineBuf[160];
size_t lineLen = 0;
char json[1100];

// ---------------------------------------------------------------- small helpers
void relayWrite(int pin, bool on) {
  if (pin < 0) return;
  digitalWrite(pin, (on == RELAY_ACTIVE_HIGH) ? HIGH : LOW);
}

void observeNode(uint16_t id, const uint8_t* d, uint8_t dlc) {
  if (dlc < 8) return;
  if (id == AS_ID_NODE_HB) { node.state = d[2]; node.bank = d[3]; }
  else if (id == AS_ID_NODE_FWINFO) { node.ver[0] = d[0]; node.ver[1] = d[1]; node.ver[2] = d[2]; node.ota = d[3]; }
  else if (id == AS_ID_NODE_IMU) { node.gz = (int16_t)(d[0] | (d[1] << 8)); }
}

// A frame that is on the bus, either received or sent by the gateway itself: the supervisor
// must see the whole bus, exactly like the simulator (the MCP2515 does not receive its own frames).
void resetSupervisor();
#if !USE_REF_IMU && REST_REFERENCE
void maybeRecoverDrift(const AsStep& s);
#endif

void printEvent(const char* kind, const char* severity, const char* detail) {
  Serial.printf("{\"type\":\"event\",\"v\":1,\"t_ms\":%lld,\"run_id\":0,\"kind\":\"%s\",\"node\":1,"
                "\"severity\":\"%s\",\"detail\":\"%s\"}\n",
                (long long)as_us_to_ms_rounded(esp_timer_get_time()), kind, severity, detail);
}

void busFrame(int64_t t_us, uint16_t id, uint8_t dlc, const uint8_t* d) {
  if (!armed && !replayMode && id == AS_ID_NODE_HB && t_us >= armNotBeforeUs) {
    armed = true;
    rearmFallbackAt = 0;
    resetSupervisor();                 // supervision starts now, with this heartbeat
    Serial.println("# target heartbeat heard: supervision ARMED");
    if (rearmAnnounce) { rearmAnnounce = false; printEvent("node_restored", "NORMAL", "rearmed"); }
  }
  sup.addFrame(t_us, id, dlc, d);
  observeNode(id, d, dlc);
#if !USE_REF_IMU && REST_REFERENCE
  if (armed && !replayMode && dlc >= 8 && d != NULL) {
    if (id == AS_ID_NODE_HB) {                     // uptime went backwards: the target rebooted
      uint32_t up = (uint32_t)d[4] | ((uint32_t)d[5] << 8) | ((uint32_t)d[6] << 16) | ((uint32_t)d[7] << 24);
      if (haveUptime && up + 500 < lastUptimeMs) restRelearn("target rebooted");
      lastUptimeMs = up;
      haveUptime = true;
    } else if (id == AS_ID_NODE_IMU) {
      restFrame((int16_t)(d[0] | (d[1] << 8)));
    }
  }
#endif
}

bool canSend(uint16_t id, const uint8_t* d) {
  if (replayMode) return false;     // never touch the bus during a replay
  struct can_frame f;
  f.can_id = id;
  f.can_dlc = 8;
  memcpy(f.data, d, 8);
  xSemaphoreTake(spiLock, portMAX_DELAY);
  bool ok = mcp->sendMessage(&f) == MCP2515::ERROR_OK;
  xSemaphoreGive(spiLock);
  if (ok) busFrame(esp_timer_get_time(), id, 8, d);
  return ok;
}

void sendSupCmd(uint8_t code, uint16_t arg) {
  uint8_t d[8] = {1, code, (uint8_t)(arg & 0xFF), (uint8_t)(arg >> 8), 0, 0, 0, 0};
  if (!canSend(AS_ID_SUP_CMD, d)) Serial.printf("# could not send command 0x%02X\n", code);
}

void enPulse() {                    // hard reset of the target, works even if it is hung
  if (replayMode) return;
  relayWrite(PIN_EN_RELAY, true);
  enPulseUntil = millis() + EN_PULSE_MS;
  if (enPulseUntil == 0) enPulseUntil = 1;
}

// ---------------------------------------------------------------- CAN receive
bool canInit() {
  xSemaphoreTake(spiLock, portMAX_DELAY);
  bool ok = mcp->reset() == MCP2515::ERROR_OK &&
            mcp->setBitrate(CAN_500KBPS, CAN_CRYSTAL) == MCP2515::ERROR_OK &&
            mcp->setNormalMode() == MCP2515::ERROR_OK;
  xSemaphoreGive(spiLock);
  return ok;
}

void IRAM_ATTR onCanInt() {
  BaseType_t woken = pdFALSE;
  if (rxTask) vTaskNotifyGiveFromISR(rxTask, &woken);
  if (woken) portYIELD_FROM_ISR();
}

// One receive pass: read every waiting frame, timestamp it, queue it. SPI is never used in the ISR.
void canRxPoll() {
  struct can_frame f;
  for (int i = 0; i < 8; i++) {
    xSemaphoreTake(spiLock, portMAX_DELAY);
    MCP2515::ERROR e = mcp->readMessage(&f);
    uint8_t eflg = (e == MCP2515::ERROR_OK) ? 0 : mcp->getErrorFlags();
    if (eflg & (MCP2515::EFLG_RX0OVR | MCP2515::EFLG_RX1OVR)) { rxOverflow++; mcp->clearRXnOVR(); }
    xSemaphoreGive(spiLock);
    if (e != MCP2515::ERROR_OK) break;
    if (f.can_id & (CAN_EFF_FLAG | CAN_RTR_FLAG)) continue;   // the catalogue is 11-bit data frames
    RxFrame r;
    r.t_us = esp_timer_get_time();
    r.id = f.can_id & 0x7FF;
    r.dlc = f.can_dlc > 8 ? 8 : f.can_dlc;
    memcpy(r.data, f.data, 8);
    if (xQueueSend(rxQueue, &r, 0) != pdTRUE) rxQueueFull++;
  }
}

void canRxTask(void*) {
  for (;;) {
    if (PIN_CAN_INT >= 0) ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(5));
    else vTaskDelay(1);
    if (!replayMode) canRxPoll();
  }
}

// ---------------------------------------------------------------- telemetry JSON
const char* nodeStateName(float hbAgeMs) {
  if (hbAgeMs > CFG_HB_DEADLINE_MS) return "MISSING";
  switch (node.state) {
    case AS_STATE_RUN: return "RUN";
    case AS_STATE_CANARY: return "CANARY";
    case AS_STATE_SAFE: return "SAFE";
    default: return "BOOT";
  }
}

const char* otaName(uint8_t c) {
  static const char* const names[] = {"UNKNOWN", "NEW", "PENDING_VERIFY", "VALID", "INVALID"};
  return c <= 4 ? names[c] : "UNKNOWN";
}

void printTelemetry(const AsStep& s) {
  int n = snprintf(json, sizeof json,
    "{\"type\":\"telemetry\",\"v\":1,\"mode\":\"hw\",\"t_ms\":%lld,\"run_id\":0,"
    "\"bus\":{\"fps\":%.1f,\"load_pct\":%.3f,\"rx_overflow\":%lu},"
    "\"features\":[%.5f,%.6f,%.5f,%.5f,%.5f,%.5f],"
    "\"ml\":{\"anomaly_score\":%.6f,\"threshold\":%.4f,\"anomaly\":%s,\"model\":\"%s\"},"
    "\"monitors\":{\"hb_age_ms\":%.3f,\"flood\":%s,\"drift_ewma\":%.5f,\"drift_state\":\"%s\"},"
    "\"nodes\":[{\"id\":1,\"state\":\"%s\",\"bank\":\"%s\",\"fw\":\"%u.%u.%u\",\"ota_state\":\"%s\",\"isolated\":%s}],"
    "\"sensor\":{\"node\":1,\"gz_cdps\":%d,\"ref_gz_cdps\":%.0f,\"trust\":%.5f},"
    "\"context\":{\"test_burst\":%s,\"auto_recovery\":%s},"
    "\"severity\":\"%s\",\"action\":",
    (long long)as_us_to_ms_rounded(s.t_us), s.fps, s.load_pct, (unsigned long)rxOverflow,
    s.features[0], s.features[1], s.features[2], s.features[3], s.features[4], s.features[5],
    s.anomaly_score, MODEL_THRESHOLD, s.anomaly_raw ? "true" : "false", MODEL_VERSION,
    s.hb_age_ms, s.flood ? "true" : "false", s.drift_ewma, s.drift_state,
    nodeStateName(s.hb_age_ms), node.bank ? "B" : "A", node.ver[0], node.ver[1], node.ver[2],
    otaName(node.ota), s.isolated ? "true" : "false",
    (int)node.gz, lastRefGz, s.trust,
    s.test_burst ? "true" : "false", autoRecovery ? "true" : "false", s.severity);
  if (n < 0 || n >= (int)sizeof json - 40) { Serial.println("# telemetry line too long"); return; }
  if (s.action) snprintf(json + n, sizeof json - n, "\"%s\"}", s.action);
  else snprintf(json + n, sizeof json - n, "null}");
  Serial.println(json);
  for (int k = 0; k < s.n_events; k++) {
    const AsEvent& e = s.events[k];
    Serial.printf("{\"type\":\"event\",\"v\":1,\"t_ms\":%lld,\"run_id\":0,\"kind\":\"%s\",\"node\":1,"
                  "\"severity\":\"%s\",\"detail\":\"%s\"}\n",
                  (long long)e.t_ms, e.kind, e.severity, e.detail);
  }
}

// ---------------------------------------------------------------- acting on the target
void executeAction(const char* a) {
  if (a == NULL || replayMode) return;
  if (!strcmp(a, "SOFT_RESET")) sendSupCmd(0x01, 0);
  else if (!strcmp(a, "HARD_RESET")) enPulse();
  else if (!strcmp(a, "ISOLATE")) {
    if (PIN_ISOLATION_RELAY >= 0) relayWrite(PIN_ISOLATION_RELAY, true);
    else sendSupCmd(0x02, 0);                                    // SILENCE
  } else if (!strcmp(a, "RESTORE")) {                            // then hard reset (roadmap 4.7)
    if (PIN_ISOLATION_RELAY >= 0) relayWrite(PIN_ISOLATION_RELAY, false);
    else sendSupCmd(0x03, 0);                                    // RESUME
    enPulse();
  } else if (!strcmp(a, "FW_ROLLBACK")) sendSupCmd(0x05, 0);
  else if (!strcmp(a, "SAFE_MODE")) sendSupCmd(0x07, 0);
  // FLAG_SENSOR is informational: reported in telemetry only
}

void runStep(int64_t tEnd) {
  sup.step(tEnd, &out);
  printTelemetry(out);
  executeAction(out.action);
#if !USE_REF_IMU && REST_REFERENCE
  maybeRecoverDrift(out);
#endif
  bool alarm = !strcmp(out.severity, "HIGH") || !strcmp(out.severity, "CRITICAL");
  digitalWrite(PIN_LED_RED, alarm ? HIGH : LOW);
  digitalWrite(PIN_LED_GREEN, alarm ? LOW : HIGH);
  static bool wasAlarm = false;
  if (alarm && !wasAlarm && !replayMode) tone(PIN_BUZZER, 2400, 150);
  wasAlarm = alarm;
}

void sendGatewayHeartbeat() {
  uint8_t mode = !autoRecovery ? 0 : (sup.policy.state() == AS_LATCHED ? 2 : 1);
  uint8_t d[8] = {gwCounter++, mode, 0, 0, 0, 0, 0, 0};
  canSend(AS_ID_SUP_HB, d);
}

// ---------------------------------------------------------------- laptop commands
// Tiny JSON helpers for the flat command objects above (no library needed). They accept
// both "key":value and "key" : value.
const char* jsonValue(const char* s, const char* key) {
  char pat[24];
  snprintf(pat, sizeof pat, "\"%s\"", key);
  // The same text can also be a value ({"type":"cmd","cmd":...}): only a match followed by ':' is the key.
  for (const char* p = strstr(s, pat); p != NULL; p = strstr(p + 1, pat)) {
    const char* q = p + strlen(pat);
    while (*q == ' ' || *q == '\t') q++;
    if (*q != ':') continue;
    q++;
    while (*q == ' ' || *q == '\t') q++;
    return q;
  }
  return NULL;
}
bool jsonHas(const char* s, const char* key, const char* value) {
  const char* p = jsonValue(s, key);
  size_t n = strlen(value);
  return p && *p == '"' && !strncmp(p + 1, value, n) && p[1 + n] == '"';
}
long jsonInt(const char* s, const char* key, long def) {
  const char* p = jsonValue(s, key);
  return p ? atol(p) : def;
}
int jsonBool(const char* s, const char* key) {     // 1, 0, or -1 when missing
  const char* p = jsonValue(s, key);
  if (!p) return -1;
  return !strncmp(p, "true", 4) ? 1 : !strncmp(p, "false", 5) ? 0 : -1;
}

void resetSupervisor() {
  int64_t now = esp_timer_get_time();
  int64_t step = as_s_to_us(CFG_STEP_S);
  sup.reset(now);                      // windows and heartbeat age count from now
  sup.setAutoRecovery(autoRecovery);
  nextStepUs = (now / step + 1) * step;
#if !USE_REF_IMU && REST_REFERENCE
  restRelearn(NULL);                   // learn the resting reference again
  haveUptime = false;
  lastRefGz = 0.0f;
#endif
}

// Stop supervising until the target's next heartbeat (after notBeforeMs), e.g. after a reset the
// gateway started. fallbackMs > 0: pulse the EN relay if the target is not back by then.
void beginRearm(uint32_t notBeforeMs, uint32_t fallbackMs) {
  armed = false;
  armNotBeforeUs = esp_timer_get_time() + (int64_t)notBeforeMs * 1000;
  rearmFallbackAt = fallbackMs ? millis() + fallbackMs : 0;
  if (fallbackMs && rearmFallbackAt == 0) rearmFallbackAt = 1;
  resetSupervisor();
}

#if !USE_REF_IMU && REST_REFERENCE
void maybeRecoverDrift(const AsStep& s) {
  if (!autoRecovery || replayMode || !armed || strcmp(s.drift_state, "fault") != 0) return;
  if (sup.policy.state() != AS_MONITORING) return;          // a policy action is in progress
  if (driftRecovered && (uint32_t)(millis() - lastDriftRecoveryMs) < DRIFT_RETRY_MS) {
    if (!driftGaveUp) {
      driftGaveUp = true;
      Serial.println("# sensor drift is back right after a restart: left flagged (use Reset bench)");
    }
    return;
  }
  driftRecovered = true;
  driftGaveUp = false;
  lastDriftRecoveryMs = millis();
  printEvent("action_taken", "MEDIUM", "soft_reset (sensor drift)");
  Serial.println("# sensor drift fault with auto recovery: restarting the target and re-arming");
  sendSupCmd(0x01, 0);                                       // SOFT_RESET clears the injected drift
  rearmAnnounce = true;
  beginRearm(500, 4000);                                     // EN relay if it is not back in 4 s
}
#endif

void handleCommand(const char* s) {
  if (jsonHas(s, "cmd", "auto_recovery")) {
    int on = jsonBool(s, "on");
    if (on < 0) { Serial.println("# auto_recovery needs \"on\""); return; }
    autoRecovery = on;
    sup.setAutoRecovery(autoRecovery);
    Serial.printf("# auto recovery %s\n", on ? "ON" : "OFF");
  } else if (jsonHas(s, "cmd", "test_burst")) {
    long ms = jsonInt(s, "ms", 2000);
    if (ms < 1 || ms > 60000) ms = 2000;
    sup.startTestBurst(esp_timer_get_time(), (uint32_t)ms);   // context first, then the command
    sendSupCmd(0x06, (uint16_t)ms);
    Serial.printf("# test burst %ld ms\n", ms);
  } else if (jsonHas(s, "cmd", "reset_bench")) {
    relayWrite(PIN_ISOLATION_RELAY, false);
    sendSupCmd(0x03, 0);                                       // RESUME, harmless if not silenced
    sendSupCmd(0x01, 0);                                       // SOFT_RESET: clears RAM faults even
    enPulse();                                                 // if the EN relay does not reset it
#if !USE_REF_IMU && REST_REFERENCE
    driftRecovered = driftGaveUp = false;
#endif
    // Re-arm on the first heartbeat of the rebooted target (latches, drift and reference are
    // cleared now); pulse EN once more if it is not back within 4 s.
    beginRearm(EN_PULSE_MS, EN_PULSE_MS + 4000);
    rearmAnnounce = true;                                      // node_restored when it is back
    Serial.println("# bench reset: target restarting, waiting for its heartbeat");
  } else if (jsonHas(s, "cmd", "fw_deploy")) {
    // Sent just before the laptop tells the target to install an image (harness OTA). The target
    // reboots into the other bank as a CANARY; its boot gap is not a fault (deploy grace). After
    // the grace an unhealthy canary is rolled back by the policy (FW_ROLLBACK on 0x010).
    sup.startDeploy(esp_timer_get_time(), DEPLOY_GRACE_S);
    Serial.printf("# firmware deploy: canary grace %.1f s\n", DEPLOY_GRACE_S);
  } else if (jsonHas(s, "cmd", "replay")) {
    int on = jsonBool(s, "on");
    if (on == 1) {
      replayMode = true;
      sup.reset();
      sup.setAutoRecovery(true);
      replayNextEnd = as_s_to_us(CFG_STEP_S);
      Serial.println("# replay mode ON: CAN ignored, no actions reach the target");
    } else if (on == 0) {
      replayMode = false;
      xQueueReset(rxQueue);
      armed = false;
      resetSupervisor();
      Serial.println("# replay mode OFF: live CAN again");
    }
  } else {
    parseErrors++;
    Serial.println("# unknown command");
  }
}

// Replay lines, same stepping rule as firmware/tests/host/replay_host.cpp and sim/trace.py.
void handleReplayLine(char* p) {
  char kind = p[0];
  char* q = p + 2;
  int64_t t = strtoll(q, &q, 10);
  while (replayNextEnd <= t) {
    runStep(replayNextEnd);
    replayNextEnd += as_s_to_us(CFG_STEP_S);
  }
  if (kind == 'F' && *q == ',') {
    uint16_t id = (uint16_t)strtoul(q + 1, &q, 16);
    uint8_t dlc = (uint8_t)strtoul(q + 1, &q, 10);
    uint8_t d[8] = {0};
    int nb = 0;
    if (*q == ',') {
      q++;
      while (nb < 8 && isxdigit((unsigned char)q[0]) && isxdigit((unsigned char)q[1])) {
        char hx[3] = {q[0], q[1], 0};
        d[nb++] = (uint8_t)strtoul(hx, NULL, 16);
        q += 2;
      }
    }
    if (nb >= 8) busFrame(t, id, dlc, d);
    else sup.addFrame(t, id, dlc, NULL);
  } else if (kind == 'R') {
    lastRefGz = strtof(q + 1, NULL);
    sup.addRef(t, lastRefGz);
  } else if (kind == 'B') {
    sup.startTestBurst(t, (uint32_t)strtoul(q + 1, NULL, 10));
  } else if (kind == 'D') {
    sup.startDeploy(t);
  } else if (kind == 'A') {
    sup.setAutoRecovery(strtol(q + 1, NULL, 10) != 0);
  }
}

void handleLine(char* s) {
  while (*s == ' ') s++;
  if (!*s) return;
  if (*s == '{') handleCommand(s);
  else if (replayMode && s[1] == ',' && strchr("FRBDA", s[0])) handleReplayLine(s);
  else { parseErrors++; Serial.printf("# ignored line (%s)\n", replayMode ? "bad replay line" : "not a command"); }
}

void pollSerial() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') { lineBuf[lineLen] = '\0'; handleLine(lineBuf); lineLen = 0; }
    else if (lineLen < sizeof lineBuf - 1) lineBuf[lineLen++] = c;
  }
}

// ---------------------------------------------------------------- OLED (glance-level status)
void oledRefresh() {
#if USE_OLED
  static uint32_t next = 0;
  if ((int32_t)(millis() - next) < 0) return;
  next = millis() + 200;                                      // 5 Hz
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SH110X_WHITE);
  display.setCursor(0, 0);
  display.printf("AUTOSHIELD %s\n", replayMode ? "REPLAY" : "GATEWAY");
  display.printf("Sev: %s\n", out.severity ? out.severity : "-");
  display.printf("Score: %.2f\n", out.anomaly_score);
  display.printf("Node: %s %s\n", nodeStateName(out.hb_age_ms), out.isolated ? "ISOL" : "");
  display.printf("FPS %.0f  Load %.1f%%\n", out.fps, out.load_pct);
  display.printf("HB age %.0f ms\n", out.hb_age_ms);
  display.printf("Drift %s %.1f\n", out.drift_state ? out.drift_state : "-", out.drift_ewma);
  display.printf("Auto %s  ovf %lu\n", autoRecovery ? "ON" : "OFF", (unsigned long)rxOverflow);
  display.display();
#endif
}

// ---------------------------------------------------------------- Arduino
void setup() {
  pinMode(PIN_EN_RELAY, OUTPUT);
  relayWrite(PIN_EN_RELAY, false);                            // relay released as early as possible
  if (PIN_ISOLATION_RELAY >= 0) { pinMode(PIN_ISOLATION_RELAY, OUTPUT); relayWrite(PIN_ISOLATION_RELAY, false); }
  pinMode(PIN_LED_GREEN, OUTPUT);
  pinMode(PIN_LED_RED, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  digitalWrite(PIN_LED_GREEN, HIGH);
  digitalWrite(PIN_LED_RED, LOW);
  Serial.setTxBufferSize(4096);                               // a telemetry line is ~700 bytes
  Serial.begin(SERIAL_BAUD);
  delay(300);
  Serial.printf("# AutoShield gateway v1, model %s (%d support vectors)\n", MODEL_VERSION, MODEL_N_SV);

  spiLock = xSemaphoreCreateMutex();
  rxQueue = xQueueCreate(1024, sizeof(RxFrame));
  SPI.end();
  SPI.begin(PIN_CAN_SCK, PIN_CAN_MISO, PIN_CAN_MOSI, PIN_CAN_CS);
  mcp = new MCP2515(PIN_CAN_CS, CAN_SPI_HZ, &SPI);
  for (int attempt = 1; attempt <= 5 && !canOk; attempt++) {
    canOk = canInit();
    if (!canOk) { Serial.printf("# MCP2515 init failed (attempt %d/5)\n", attempt); delay(200); }
  }
  if (!canOk) Serial.println("# ERROR: gateway MCP2515 not responding. Check 5V, GND, pins 10/11/12/13 and CAN_CRYSTAL.");

  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
  Wire.setClock(400000);
#if USE_OLED
  if (!display.begin(0x3C, true)) Serial.println("# OLED not found at 0x3C (continuing without it)");
#endif
#if USE_REF_IMU
  if (refImu.begin(0x69, &Wire)) {
    refImu.setGyroRange(MPU6050_RANGE_250_DEG);
    float sum = 0.0f;
    for (int i = 0; i < 100; i++) { sensors_event_t a, g, t; refImu.getEvent(&a, &g, &t); sum += g.gyro.z * 5729.578f; delay(10); }
    refBias = sum / 100.0f;
    Serial.printf("# reference IMU ready, bias %.1f cdps\n", refBias);
  } else {
    Serial.println("# reference IMU not found at 0x69: drift monitor has no reference");
  }
#endif

  if (PIN_CAN_INT >= 0) {
    pinMode(PIN_CAN_INT, INPUT_PULLUP);
    attachInterrupt(digitalPinToInterrupt(PIN_CAN_INT), onCanInt, FALLING);
  }
  xTaskCreatePinnedToCore(canRxTask, "can_rx", 4096, NULL, 5, &rxTask, 0);
  resetSupervisor();
  Serial.printf("# ready: isolation=%s, CAN INT=%s, reference IMU=%s\n",
                PIN_ISOLATION_RELAY >= 0 ? "relay" : "software (SILENCE)",
                PIN_CAN_INT >= 0 ? "interrupt" : "polled", USE_REF_IMU ? "yes" : "no");
}

void loop() {
  pollSerial();
  if (enPulseUntil != 0 && (int32_t)(millis() - enPulseUntil) >= 0) {
    relayWrite(PIN_EN_RELAY, false);
    enPulseUntil = 0;
  }
  if (!armed && !replayMode && rearmFallbackAt != 0 && (int32_t)(millis() - rearmFallbackAt) >= 0) {
    rearmFallbackAt = 0;                                       // once: then wait for the heartbeat
    Serial.println("# target not back after the reset: pulsing EN");
    enPulse();
    armNotBeforeUs = esp_timer_get_time() + (int64_t)EN_PULSE_MS * 1000;
  }
  if (replayMode) { oledRefresh(); return; }

#if USE_REF_IMU
  static uint32_t nextRef = 0;
  if ((int32_t)(millis() - nextRef) >= 0) {                   // 50 Hz reference samples
    nextRef = millis() + 20;
    sensors_event_t a, g, t;
    refImu.getEvent(&a, &g, &t);
    lastRefGz = g.gyro.z * 5729.578f - refBias;
    sup.addRef(esp_timer_get_time(), lastRefGz);
  }
#elif REST_REFERENCE
  // Single-IMU bench: the vehicle is stationary, so the reference is the target's own resting
  // gyro_z (learned in busFrame after arming). Keeps the drift monitor running for INJECT DRIFT;
  // until the baseline is learned no reference is sent and the drift state stays as it is.
  static uint32_t nextRef = 0;
  if (restReady && (int32_t)(millis() - nextRef) >= 0) {
    nextRef = millis() + 20;
    lastRefGz = restBaseline;
    sup.addRef(esp_timer_get_time(), restBaseline);
  }
#endif

  // Move received frames into the supervisor, in time order.
  RxFrame r;
  while (xQueueReceive(rxQueue, &r, 0) == pdTRUE) busFrame(r.t_us, r.id, r.dlc, r.data);

  int64_t now = esp_timer_get_time();
  if (now >= nextStepUs) {
    sendGatewayHeartbeat();                                   // 0x020 every 100 ms, armed or not
    if (armed) {
      runStep(nextStepUs);
    } else {
      static uint32_t nextWait = 0;
      if ((int32_t)(millis() - nextWait) >= 0) {
        nextWait = millis() + 2000;
        Serial.println("# waiting for the target's heartbeat (0x100) before supervising");
      }
    }
    nextStepUs += as_s_to_us(CFG_STEP_S);
    if (now - nextStepUs > 1000000) {                         // fell far behind: resynchronise
      Serial.println("# supervisor fell behind, resynchronising");
      nextStepUs = (now / 100000 + 1) * 100000;
    }
  }

  // Bus-off recovery, and recovery from an MCP2515 that stopped answering on SPI (all reads
  // 0xFF: loose wire or 5 V dip). That is a gateway-side problem, not a target fault.
  static uint32_t nextCheck = 0, lastWarn = 0;
  static uint32_t spiRecoveries = 0;
  if ((int32_t)(millis() - nextCheck) >= 0) {
    nextCheck = millis() + 500;
    xSemaphoreTake(spiLock, portMAX_DELAY);
    uint8_t eflg = mcp->getErrorFlags();
    xSemaphoreGive(spiLock);
    if (eflg == 0xFF || (eflg & MCP2515::EFLG_TXBO)) {
      if (eflg == 0xFF) spiRecoveries++;
      if ((int32_t)(millis() - lastWarn) >= 2000 || lastWarn == 0) {
        lastWarn = millis();
        if (eflg == 0xFF)
          Serial.printf("# gateway MCP2515 not answering on SPI (reads 0xFF, %lu times): check 5V, GND, "
                        "pins 10/11/12/13. Re-initialising\n", (unsigned long)spiRecoveries);
        else
          Serial.println("# CAN bus-off, re-initialising");
      }
      canInit();
    }
  }
  oledRefresh();
}
