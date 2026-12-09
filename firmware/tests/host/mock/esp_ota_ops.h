// Stand-in for ESP-IDF esp_ota_ops.h (only what target.ino uses). The test chooses the slot and
// OTA state; the rollback functions record that they were called.
#pragma once
#include "Arduino.h"

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
typedef enum { ESP_PARTITION_SUBTYPE_APP_OTA_0 = 0x10, ESP_PARTITION_SUBTYPE_APP_OTA_1 = 0x11 } esp_partition_subtype_t;
typedef struct { esp_partition_subtype_t subtype; const char* label; } esp_partition_t;
typedef enum { ESP_OTA_IMG_NEW = 0, ESP_OTA_IMG_PENDING_VERIFY = 1, ESP_OTA_IMG_VALID = 2,
               ESP_OTA_IMG_INVALID = 3, ESP_OTA_IMG_ABORTED = 4,
               ESP_OTA_IMG_UNDEFINED = -1 } esp_ota_img_states_t;

namespace mock {
extern esp_partition_t running;
extern esp_ota_img_states_t ota_state;
extern int marked_valid, rollbacks;
}

inline const esp_partition_t* esp_ota_get_running_partition() { return &mock::running; }
inline esp_err_t esp_ota_get_state_partition(const esp_partition_t*, esp_ota_img_states_t* st) {
  if (mock::ota_state == ESP_OTA_IMG_UNDEFINED) return ESP_FAIL;
  *st = mock::ota_state;
  return ESP_OK;
}
inline esp_err_t esp_ota_mark_app_valid_cancel_rollback() {
  mock::marked_valid++;
  mock::ota_state = ESP_OTA_IMG_VALID;
  return ESP_OK;
}
inline esp_err_t esp_ota_mark_app_invalid_rollback_and_reboot() {
  mock::rollbacks++;
  mock::running.subtype = mock::running.subtype == ESP_PARTITION_SUBTYPE_APP_OTA_1
                          ? ESP_PARTITION_SUBTYPE_APP_OTA_0 : ESP_PARTITION_SUBTYPE_APP_OTA_1;
  mock::ota_state = ESP_OTA_IMG_VALID;
  throw mock::Reboot();
}
