// Stand-in for the ESP32 Preferences (NVS) library. Values survive mock reboots, like flash.
#pragma once
#include <map>
#include <string>
#include "Arduino.h"

namespace mock { extern std::map<std::string, uint8_t> nvs; }

class Preferences {
 public:
  bool begin(const char*, bool) { return true; }
  uint8_t getUChar(const char* key, uint8_t def = 0) {
    auto it = mock::nvs.find(key);
    return it == mock::nvs.end() ? def : it->second;
  }
  size_t putUChar(const char* key, uint8_t v) { mock::nvs[key] = v; return 1; }
};
