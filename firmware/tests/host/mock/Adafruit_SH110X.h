// Stand-in for the Adafruit SH110X OLED driver (laptop test only).
#pragma once
#include "Arduino.h"
#include "Wire.h"

#define SH110X_WHITE 1

class Adafruit_SH1106G {
 public:
  std::string screen, shown;
  int refreshes = 0;
  Adafruit_SH1106G(int, int, TwoWire*, int) {}
  bool begin(uint8_t, bool) { return true; }
  void clearDisplay() { screen.clear(); }
  void setTextSize(int) {}
  void setTextColor(int) {}
  void setCursor(int, int) {}
  size_t printf(const char* fmt, ...) __attribute__((format(printf, 2, 3))) {
    char buf[128];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    screen += buf;
    return n > 0 ? (size_t)n : 0;
  }
  void display() { shown = screen; refreshes++; }
};
