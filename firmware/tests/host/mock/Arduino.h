// Minimal Arduino-ESP32 stand-in so firmware/target/target.ino compiles and runs on a laptop
// (firmware/tests/host/target_host.cpp). Time is simulated; nothing here talks to hardware.
#pragma once
#include <math.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <string>
#include <deque>

#include <ctype.h>
#include <functional>
#include <map>
#include <vector>

#define HIGH 1
#define LOW 0
#define OUTPUT 1
#define INPUT 0
#define INPUT_PULLUP 2
#define FALLING 2
#define IRAM_ATTR

namespace mock {
extern uint64_t now_us;          // simulated clock (never resets)
extern uint64_t boot_us;         // when the board last booted: millis()/micros() count from here
extern bool hung;               // set when the sketch parks itself in an endless delay loop
struct Reboot {};                // thrown by ESP.restart()
struct Stop {};                  // thrown to leave a hang
extern int pin_level[64];
}

inline unsigned long millis() { return (unsigned long)((mock::now_us - mock::boot_us) / 1000); }
inline unsigned long micros() { return (unsigned long)(mock::now_us - mock::boot_us); }
inline void delay(unsigned long ms) {
  if (ms >= 1000) { mock::hung = true; throw mock::Stop(); }   // the sketch's hang loop
  mock::now_us += (uint64_t)ms * 1000;
}
inline void delayMicroseconds(unsigned int us) { mock::now_us += us; }
inline void pinMode(int, int) {}
namespace mock {
struct PinChange { uint64_t t_us; int pin; int level; };
extern std::vector<PinChange> pin_log;   // every digitalWrite that changed a level
struct Tone { uint64_t t_us; int pin; unsigned freq; unsigned long ms; };
extern std::vector<Tone> tones;
}
inline void digitalWrite(int pin, int v) {
  if (pin < 0 || pin >= 64) return;
  if (mock::pin_level[pin] != v) mock::pin_log.push_back({mock::now_us, pin, v});
  mock::pin_level[pin] = v;
}
inline int digitalRead(int pin) { return (pin >= 0 && pin < 64) ? mock::pin_level[pin] : 0; }
inline void tone(int pin, unsigned freq, unsigned long ms = 0) { mock::tones.push_back({mock::now_us, pin, freq, ms}); }
inline int digitalPinToInterrupt(int p) { return p; }
inline void attachInterrupt(int, void (*)(), int) {}
inline int64_t esp_timer_get_time() { return (int64_t)(mock::now_us - mock::boot_us); }

// ----- FreeRTOS stand-ins: tasks are NOT run (the host driver calls the work functions);
// queues are plain FIFOs; mutexes do nothing (everything runs on one thread).
typedef int BaseType_t;
typedef unsigned UBaseType_t;
typedef uint32_t TickType_t;
typedef void* TaskHandle_t;
typedef void* SemaphoreHandle_t;
#define pdTRUE 1
#define pdFALSE 0
#define pdPASS 1
#define portMAX_DELAY 0xFFFFFFFFu
#define pdMS_TO_TICKS(ms) ((TickType_t)(ms))
#define portYIELD_FROM_ISR()
struct MockQueue { std::deque<std::vector<uint8_t>> items; size_t len, size; };
typedef MockQueue* QueueHandle_t;
inline QueueHandle_t xQueueCreate(UBaseType_t len, UBaseType_t size) { return new MockQueue{{}, len, size}; }
inline BaseType_t xQueueSend(QueueHandle_t q, const void* item, TickType_t) {
  if (q->items.size() >= q->len) return pdFALSE;
  const uint8_t* p = (const uint8_t*)item;
  q->items.emplace_back(p, p + q->size);
  return pdTRUE;
}
inline BaseType_t xQueueReceive(QueueHandle_t q, void* item, TickType_t) {
  if (q->items.empty()) return pdFALSE;
  memcpy(item, q->items.front().data(), q->size);
  q->items.pop_front();
  return pdTRUE;
}
inline BaseType_t xQueueReset(QueueHandle_t q) { q->items.clear(); return pdTRUE; }
inline SemaphoreHandle_t xSemaphoreCreateMutex() { static int m; return &m; }
inline BaseType_t xSemaphoreTake(SemaphoreHandle_t, TickType_t) { return pdTRUE; }
inline BaseType_t xSemaphoreGive(SemaphoreHandle_t) { return pdTRUE; }
inline BaseType_t xTaskCreatePinnedToCore(void (*)(void*), const char*, uint32_t, void*, UBaseType_t,
                                          TaskHandle_t* h, BaseType_t) { if (h) *h = (TaskHandle_t)1; return pdPASS; }
inline void vTaskDelay(TickType_t) {}
inline uint32_t ulTaskNotifyTake(BaseType_t, TickType_t) { return 0; }
inline void vTaskNotifyGiveFromISR(TaskHandle_t, BaseType_t*) {}
inline uint32_t esp_random() { static uint32_t s = 12345; s = s * 1103515245u + 12345u; return s >> 8; }

class MockSerial {
 public:
  std::deque<char> in;
  std::string out;
  void begin(unsigned long) {}
  void setTxBufferSize(size_t) {}
  int available() { return (int)in.size(); }
  int read() { if (in.empty()) return -1; char c = in.front(); in.pop_front(); return (unsigned char)c; }
  void flush() {}
  size_t print(const char* s) { out += s; return strlen(s); }
  size_t println(const char* s) { out += s; out += "\n"; return strlen(s) + 1; }
  size_t printf(const char* fmt, ...) __attribute__((format(printf, 2, 3))) {
    char buf[512];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    out += buf;
    return n > 0 ? (size_t)n : 0;
  }
};
extern MockSerial Serial;

// esp_system.h (ESP-IDF): why the chip last reset.
typedef enum { ESP_RST_UNKNOWN, ESP_RST_POWERON, ESP_RST_EXT, ESP_RST_SW, ESP_RST_PANIC,
               ESP_RST_INT_WDT, ESP_RST_TASK_WDT, ESP_RST_WDT, ESP_RST_DEEPSLEEP, ESP_RST_BROWNOUT,
               ESP_RST_SDIO } esp_reset_reason_t;
inline esp_reset_reason_t esp_reset_reason() { return ESP_RST_POWERON; }

class MockESP {
 public:
  void restart() { throw mock::Reboot(); }
};
extern MockESP ESP;
