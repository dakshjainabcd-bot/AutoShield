# Phase 5 bench guide: first hardware integration

Follow these steps in order with both boards on the bench. Write down every result: the
table at the end is the Phase 5 evidence. Everything up to here was checked on a laptop only
(`python tools/sil.py`, `tests/test_gateway_firmware.py`); this is the first time the real boards,
the real MCP2515 modules and the real timing are involved.

> **Important: keep auto-recovery OFF until the model is retrained (step 7).**
> The SVM was trained on simulator timing (heartbeat-gap spread only 0.09 ms). Real ESP32 timing is
> noisier, so the model will probably flag healthy traffic. With auto-recovery on, the gateway would
> then restart the target after 5 s of "anomaly". Detection and display still work with it off.

## 0. Before you start

* Arduino IDE 2.x with the Espressif ESP32 package (the team uses core **3.3.12**). Libraries: autowp
  `mcp2515` (zip install, see README Section 5), Adafruit GFX, Adafruit SH110X (OLED). The earlier
  sketches used `mcp_can` 1.5.1; it can stay installed, the new sketches do not use it.
  Only if used later: Adafruit MPU6050 + Unified Sensor + BusIO.
* **Measure the termination first** (power off): CANH to CANL about 60 ohm = both 120 ohm jumpers fitted
  (correct); about 120 ohm = only one; open = none. Write the value in `docs/hardware_inventory.md`.
* Wiring exactly as in your working sketches: target MCP2515 on CS 5 / SCK 18 / MISO 19 / MOSI 23,
  gateway MCP2515 on CS 10 / SCK 12 / MISO 13 / MOSI 11, OLED on SDA 8 / SCL 9, LEDs 16 / 18, buzzer 17,
  relay on GPIO 21 pulling the target's EN to GND, common ground, 120 ohm at both bus ends (about 60 ohm
  between CANH and CANL with power off).
* Close every Serial Monitor before the backend opens a port.

## 1. Compile both sketches

1. Open `firmware/target/target.ino`, board **ESP32 Dev Module**, click Verify.
2. Open `firmware/gateway/gateway.ino`, board **ESP32S3 Dev Module**, click Verify.
3. If `MCP2515 mcp(PIN_CAN_CS, CAN_SPI_HZ)` does not compile, your library version has no SPI-clock
   argument: change it to `MCP2515 mcp(PIN_CAN_CS)` in that sketch.
4. If `mcp.clearRXnOVR()` does not compile (gateway), look in your `mcp2515.h` for the function that clears
   the RX overflow flags (for example `clearRXnOVRFlags()`) and use that name.

Record: both compile? Sketch sizes?

## 2. Target alone

1. Upload `target.ino`. Serial Monitor 115200. Expected: `# AutoShield target v1.0.0 (build 1) booting`,
   then `# ready: bank A ...`.
2. Type `STATUS`. Expected: three `# STATUS` lines, `tx_fail` stays 0 after a few seconds **once the gateway
   is on the bus** (alone, nobody acknowledges frames, so `tx_busy`/`tx_fail` rise; that is normal).

## 3. Gateway alone, then together

1. Upload `gateway.ino`. Serial Monitor 115200. Expected: `# ready: isolation=software (SILENCE), CAN
   INT=polled, reference IMU=no`, then `# waiting for the target's heartbeat ...` every 2 s.
2. Power the target. Expected: `# target heartbeat heard: supervision ARMED`, then one JSON line every
   100 ms. The OLED shows `Node: RUN`, FPS about 71.
3. In the JSON check: `"fps"` about 71, `"hb_age_ms"` below 150, `"state":"RUN"`, `"rx_overflow":0`.
4. Type `{"type":"cmd","cmd":"auto_recovery","on":false}` and press Enter. Expected: `# auto recovery OFF`.

Record: fps, hb_age_ms range, rx_overflow, anomaly_score range on healthy traffic.

## 3b. Does the relay really reset the target? (do this before anything relies on it)

The hang recovery (soft reset, then **hard reset through the relay on the target's EN pin**) and the bench
reset depend on this, and it has never been confirmed on this bench.

1. Keep the target's Serial Monitor open (a second IDE window), close the gateway's.
2. On the gateway's port send `{"type":"cmd","cmd":"reset_bench"}` (the gateway pulses the relay for
   400 ms). Or use the dashboard's **Reset bench** button once step 4 works.
3. Expected on the target's monitor: `# AutoShield target v1.0.0 (build 1) booting`. Expected on the
   gateway: `# bench reset ...`, then `# target heartbeat heard: supervision ARMED` again.
4. Repeat 10 times (roadmap gate: 10 out of 10).

If the target does **not** reboot: listen for the relay click; check with a multimeter that the relay's
contact connects the target's EN pin to GND while energised (COM to EN, NO to GND), that grounds are
shared, and whether the module is active-low (then set `RELAY_ACTIVE_HIGH = false` in `gateway.ino`).
Until this works, a hung target cannot be recovered automatically.

Record: relay resets the target N / 10.

## 3c. Soak test (30 minutes, auto-recovery OFF)

Earlier sessions showed intermittent SPI dropouts (reads of 0xFF), so run this before trusting any result.

1. Both boards on the bench, gateway connected to the backend (step 4) or to a Serial Monitor.
2. On the target's monitor type `STATUS` at the start and after 30 minutes. `tx_fail` and `reinit` must
   stay flat; `tx_busy` may grow slowly.
3. On the gateway: no `# gateway MCP2515 not answering on SPI` or `# CAN bus-off` lines; `rx_overflow`
   stays 0; telemetry keeps arriving (about 18,000 lines in 30 minutes); FPS stays near 71.
4. If `not answering on SPI` appears: reseat the jumper wires on that board's SPI pins and 5 V/GND first,
   then shorten them; both firmwares recover by themselves, but the cause is physical.

Record: reinit count, SPI warnings, rx_overflow, telemetry lines.

## 4. Backend and dashboard in HARDWARE mode

1. Close both Serial Monitors. Start the backend: `python -m uvicorn backend.main:app --port 8000`.
2. Dashboard > **Settings > Data source**: Refresh serial ports, choose *Hardware*, gateway port and target
   port, **Apply**. (Or `POST /api/mode`, README "Hardware mode".)
3. Expected: badge **HARDWARE**, Gateway link and Target link "Connected", Parse errors 0, Valid
   messages rising by 10 per second. **Check:** opening the ports must not reboot either board.
4. Opening the gateway port resets nothing, but the gateway keeps auto-recovery as you last set it. Send
   auto-recovery OFF again from the dashboard switch (Fault injection section) to be sure.

Record: parse errors after 5 minutes (target: 0), reboots on port open (target: none).

## 5. Faults with auto-recovery OFF (detection only)

Use the dashboard buttons (they send the harness commands to the target port).

| Fault | Button | Expected on the dashboard |
| --- | --- | --- |
| Flood | Inject CAN flood | `fault_detected flood` within a few hundred ms, severity HIGH, FPS jumps, heartbeat and IMU rates drop, possibly `rx_overflow` > 0 |
| Hang | Inject node hang | node state MISSING after 300 ms, `fault_detected heartbeat_missed`; press the target's EN/RESET button to recover |
| Drift | Inject sensor drift | nothing yet: no reference IMU (USE_REF_IMU 0). Expected and fine for now |
| Test burst | Run test burst | severity stays NORMAL (context rule) |

Record: detection time of flood and hang (timeline), the real flood rate (FPS), rx_overflow during the flood.

## 6. Replay parity on the real gateway (proves the firmware maths on the ESP32)

```bash
python tools/replay.py make --scenario default --out traces/default.trace
python tools/replay.py send --port COM7 --trace traces/default.trace --capture out.jsonl --speed 4
python tools/compare.py --trace traces/default.trace --firmware-output out.jsonl
```

Use the gateway's port and stop the backend first (it holds the port). Expected: `[PASS]`. During a replay
the gateway sends nothing on CAN and never pulses the relay. Also upload
`firmware/tests/svm_parity/svm_parity.ino` once: expected `RESULT: PASS`; note the inference time.

## 7. Healthy data and retraining (roadmap 5.8)

This does **not** need a real IMU. The six SVM features are all CAN timing (frame rate, ID dominance,
heartbeat gaps, IMU-frame gaps); the IMU *values* are used only by the drift monitor. The simulated IMU
sends its frames with real ESP32 timing, which is exactly what the model must learn. Record now; a real
MPU-6050 later changes nothing for this model.

1. In the dashboard, start a recorded run labelled `healthy` (Metrics, or `POST /api/runs/start`) and leave
   the bench healthy for at least 30 minutes, ideally 60, across: idle, target board moved, laptop busy.
2. Stop the run. The telemetry in `autoshield.db` holds the real feature vectors of every 100 ms window.
3. Retrain, export, and flash the gateway again:
   ```bash
   python -m ml.train_hw --list
   python -m ml.train_hw --write docs/phase5_hw_model.md     # writes ml/models/model_hw.json
   python tools/export_header.py                             # copies it into firmware/gateway/
   ```
   Check the report: the hardware model's restart-length false alarms should be 0, and the simulated
   flood / hang / faulty_fw sanity checks all flagged. Then upload `gateway.ino` again; the telemetry now
   says `"model":"2.0-hw"`.
4. Then turn auto-recovery ON and repeat step 5: flood should be isolated (SILENCE) and restored
   (RESUME + EN pulse); hang should be soft-reset, then hard-reset through the relay.

## 8. Results table (copy into docs/phase5_results.md)

| Check | Result | Notes |
| --- | --- | --- |
| target.ino compiles / uploads | | |
| gateway.ino compiles / uploads | | |
| ARMED on first heartbeat | | |
| CANH-CANL resistance, power off | | |
| Relay resets the target (out of 10) | | |
| 30 min soak: reinit / SPI warnings / rx_overflow | | |
| Healthy fps, hb_age range | | |
| rx_overflow on healthy bus | | |
| Parse errors after 5 min | | |
| Port open reboots a board? | | |
| Flood detected (ms) / real flood fps | | |
| Hang detected (ms) | | |
| Test burst stays NORMAL | | |
| Replay parity on the ESP32 | | |
| svm_parity RESULT / inference us | | |
| Healthy log minutes recorded | | |
