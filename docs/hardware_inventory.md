# Hardware inventory and Phase 0 notes

Fill this in during Phase 0 (steps 0.4 and 0.5). Attach photos in the shared folder.

## Software versions (write the real ones)

| Item | Version |
| --- | --- |
| Python | 3.14.3 on the laptop that ran the Phase 5 checks (3.12 recommended) |
| Arduino IDE | 2.x (check) |
| Arduino ESP32 core (Espressif) | 3.3.12 |
| CAN library | autowp `mcp2515` for the Phase 5 sketches (earlier sketches: `mcp_can` 1.5.1) |
| OLED library | Adafruit GFX + Adafruit SH110X (SH1106, 0x3C) |

Bus: 500 kbit/s, MCP2515 crystal 8 MHz (`MCP_8MHZ`), modules powered from 5 V, SPI at 500 kHz.
Not fitted yet: MPU-6050 (target), reference MPU-6050 (gateway), isolation relay.

## Boards

| Item | Gateway (ESP32-S3) | Target (ESP32 WROOM-32) |
| --- | --- | --- |
| Module marking (e.g. N8R2, N16R8) | | n/a |
| Flash size printed by board_info (MB) | | |
| PSRAM printed by board_info (bytes) | | |
| Board chosen in Arduino IDE | ESP32S3 Dev Module | ESP32 Dev Module |
| USB port used (UART or native) | | |
| Port name today (COMx or /dev/ttyUSBx) | | |
| Default SS / MOSI / MISO / SCK | | |
| Default SDA / SCL | | |
| Headers soldered? | | |
| Upload works? | | |

## MCP2515 modules

| Module | Crystal marking (MHz) | Library setting (MCP_8MHZ / MCP_16MHZ) | Headers soldered? | 120 ohm jumper present? |
| --- | --- | --- | --- | --- |
| Gateway side | 8.000 | MCP_8MHZ | yes | check: measure CANH-CANL (60 ohm = both ends fitted) |
| Target side | 8.000 | MCP_8MHZ | yes | check |

S3 module marking: read it on the metal shield (for example ESP32-S3-WROOM-1-N8R2). The IDE setting
FlashSize=8M is a choice, not proof of the variant.

## Item-by-item check against the Bill of Materials

| Item | Ordered | Received | Works / notes |
| --- | --- | --- | --- |
| ESP32-S3 board | | | |
| ESP32 board | | | |
| MCP2515 module x2 | | | |
| Level shifter | | | |
| MPU-6050 (x2 if reference IMU ordered) | | | |
| OLED 0.96 inch | | | |
| Relay module | | | |
| LEDs, resistors, buzzer, NPN transistor, button | | | |
| USB data cables | | | |
| Breadboards, jumper wires, twisted pair | | | |
| Multimeter | | | |
