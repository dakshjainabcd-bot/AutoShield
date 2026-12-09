// Stand-in for the ESP32 SPI library (laptop test only).
#pragma once
#include "Arduino.h"

class SPIClass {
 public:
  int sck = -1, miso = -1, mosi = -1, ss = -1;
  void begin(int s = -1, int mi = -1, int mo = -1, int c = -1) { sck = s; miso = mi; mosi = mo; ss = c; }
  void end() {}
};
extern SPIClass SPI;
