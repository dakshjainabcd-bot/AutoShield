# Team pin sheet (starts in Phase 0, finished in Phase 4)

## Pins you must NOT use

| Board | Do not use | Reason |
| --- | --- | --- |
| ESP32-S3 | GPIO0, GPIO3, GPIO45, GPIO46 | strapping pins (affect boot) |
| ESP32-S3 | GPIO26 to GPIO32 | flash / PSRAM |
| ESP32-S3 | GPIO35, GPIO36, GPIO37 | octal flash / PSRAM on some variants; never use, whichever variant you have |
| ESP32-S3 | GPIO43, GPIO44 | console serial (TX/RX) |
| ESP32-S3 | GPIO19, GPIO20 | native USB D- / D+ (check on your machine; avoid if you use the native USB port) |
| ESP32 classic | GPIO6 to GPIO11 | flash |
| ESP32 classic | GPIO0, 2, 5, 12, 15 | strapping pins; use with care |
| ESP32 classic | GPIO34 to GPIO39 | input only (cannot drive outputs) |

Check every pin against your own board's pin diagram before wiring.

## Assignments (confirmed from the team's working sketches, 2026-12-06)

These are the pins in `firmware/gateway/gateway.ino` and `firmware/target/target.ino` (named constants at
the top of each sketch).

| Function | Gateway (ESP32-S3 Dev Module) | Target (ESP32 Dev Module) |
| --- | --- | --- |
| MCP2515 CS / MOSI / MISO / SCK | 10 / 11 / 13 / 12 | 5 / 23 / 19 / 18 |
| MCP2515 INT (via 5 V to 3.3 V divider) | not wired (`PIN_CAN_INT = -1`, polled every 1 ms) | not used |
| I2C SDA / SCL | 8 / 9 (SH1106 OLED at 0x3C; reference IMU 0x69 later) | 21 / 22 free (MPU-6050 later, not fitted) |
| Relay | 21, active HIGH, pulls the target's EN to GND (hard reset), 400 ms pulse | n/a |
| Isolation relay (cuts the target MCP2515's 5 V) | none yet (`PIN_ISOLATION_RELAY = -1`: software SILENCE) | n/a |
| LEDs | 16 green (normal), 18 red (HIGH / CRITICAL) | 26 blue (bank A), 27 yellow (bank B) |
| Buzzer | 17 (passive) | n/a |

Notes
* Target GPIO5 is a strapping pin; it is the board's default SPI SS and worked on this bench.
* The relay on GPIO21 has **not yet been confirmed to reset the target** (bench guide step 3b).
* Isolation for a babbling node needs a hardware cut (relay in series with the target MCP2515's VCC,
  or in CANH/CANL). Until then the gateway isolates in software (SILENCE), which only works for a
  node that still obeys commands. Say this in the demo.
