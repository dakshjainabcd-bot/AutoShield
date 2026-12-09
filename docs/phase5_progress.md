# Phase 5 progress note

Status of the laptop-side Phase 5 work. Everything below was built and checked **without boards**.
Nothing here has run on an ESP32 yet.

## 1. Done and how it was checked

| # | Piece | Files | Checked by |
| --- | --- | --- | --- |
| 1 | Serial bridge, hardware mode | `backend/bridge_serial.py`, `backend/main.py` (`/api/ports`, `/api/mode`) | `tests/test_bridge.py` with a fake serial port; real server with pyserial's `loop://` port |
| 2 | Model and config as C headers | `tools/export_header.py` -> `firmware/shared/model_params.h`, `config.h`, `model_test_vectors.h` | `tests/test_export_header.py`: float32 maths matches Python within 0.00015 on 40 vectors |
| 3 | Replay traces and parity tool | `sim/trace.py`, `tools/replay.py`, `tools/compare.py` | `tests/test_replay_parity.py` |
| 4 | C++ port of the supervisor | `firmware/shared/autoshield_supervisor.h` | Compiled with `-Wall -Wextra -Werror`; **8 scenarios x 7 seeds = 56 runs identical to Python** (largest score difference 0.0003, tolerance 0.001; every severity, action and event equal) |
| 5 | Target ECU firmware v1 | `firmware/target/target.ino` | Compiled unchanged against stand-in libraries (`firmware/tests/host/mock/`), zero warnings; `tests/test_target_firmware.py` (16 tests) decodes every frame with the Python contract code |
| 6 | Dashboard: data source | `web/dashboard/index.html` (Settings > Data source, RX overflow, parse errors) | headless Chrome, light, dark and narrow widths |
| 7 | Gateway firmware v1 | `firmware/gateway/gateway.ino` | Compiled unchanged against stand-in libraries, zero warnings; `tests/test_gateway_firmware.py` (16 tests); every JSON line passes the backend's contract validator |
| 8 | Software-in-the-loop integration | `tools/sil.py`, `firmware/tests/host/gateway_host.cpp` | gateway.ino in closed loop with the simulated vehicle: **5 scenarios x 8 seeds = 40 runs, same decisions as the Python closed loop** (within 300 ms); replay through the gateway's own serial replay mode matches Python |

Found and fixed during integration (all before any hardware):
* The gateway would have treated a target that boots after it as a fault and escalated to safe mode. It now
  **arms** on the target's first heartbeat, and re-arms after `reset_bench` only on a heartbeat from after the
  EN pulse (a stale queued heartbeat had caused a false SVM alarm).
* The gateway feeds its own transmitted frames (0x020, 0x010) to the supervisor, because the MCP2515 does not
  receive its own frames but the model was trained on the whole bus. The supervisor now keeps frames in time
  order even when a received frame is a few microseconds older than a sent one.
* The gateway's JSON command parser confused the value `"cmd"` in `"type":"cmd"` with the key `"cmd"`.

Bug found and fixed on the way: in the Python reference, `32.7 - 1.0` is `31.700000000000003`, so a
frame stamped exactly on a window edge was dropped, contrary to the contract (`t_end - 1 <= t`).
`core/features.py` now rounds the window start (`window_start()`); the firmware uses whole microseconds.

## 2. Check on your machine (not testable here)

1. **Compile** `firmware/target/target.ino` and `firmware/tests/svm_parity/svm_parity.ino` in the Arduino IDE.
   Library names can differ by version: compare with the autowp `mcp2515` examples. If
   `MCP2515 mcp(PIN_CAN_CS, CAN_SPI_HZ)` does not compile, your library version has no SPI-clock argument:
   use `MCP2515 mcp(PIN_CAN_CS)`.
2. **Upload the target** and type `STATUS`. With the gateway (or any CAN listener) check 0x100 every
   100 ms, 0x200 every 20 ms, 0x110 every 1 s.
3. **Opening a port from the backend must not reboot the board** (DTR/RTS are kept off).
4. **svm_parity** on the ESP32-S3: `RESULT: PASS`, and note the inference time.
5. The **IMU**: set `USE_MPU6050 1` only once the MPU-6050 is wired (SDA 21, SCL 22 on the target).

## 3. Needs a team decision (contract additions)

None of these change an existing message; all are additions. The contract rule says additions need a
version bump and team agreement.

| Addition | Where | Why |
| --- | --- | --- |
| `GET /api/mode` (source + bridge statistics) | `backend/main.py`, used by the dashboard | Settings must show parse errors and link state (roadmap 5.6) |
| Replay lines `R,<t_us>,<gz>`, `B,<t_us>,<ms>`, `D,<t_us>`, `A,<t_us>,<0/1>` | `sim/trace.py`, `replay_host.cpp`, future gateway replay mode | Only `F` lines are in the contract; without these a replay cannot reproduce drift, test bursts, canary deployments or auto-recovery off |
| `INJECT HANG <n>` (optional boot count) | `firmware/target/target.ino` | Roadmap 6.3 escalation test needs a hang that survives resets; plain `INJECT HANG` is unchanged |

## 4. Open items before Phase 5 can close

* **First bench run** of both firmwares: `docs/phase5_bench_guide.md`, with its results table.
* **Hardware answers received (2026-12-06)**, recorded in `docs/pinmap.md` and `docs/hardware_inventory.md`:
  no MPU-6050 fitted (`USE_MPU6050 0`), no reference IMU (`USE_REF_IMU 0`), INT not wired (`PIN_CAN_INT -1`),
  no isolation relay (`PIN_ISOLATION_RELAY -1`, software SILENCE). The sketch defaults already match.
  Still to check on the bench: the relay on GPIO21 actually resets the target (never confirmed), the CAN
  termination, the S3 module marking, and a 30 minute soak (SPI dropouts were seen earlier).
  Both firmwares now report an MCP2515 that stops answering on SPI (reads 0xFF) and re-initialise it.
* **For drift detection and real isolation** (later): a reference MPU-6050 on the gateway (0x69) and a relay
  in series with the target MCP2515's VCC or CANH/CANL.
* **Retraining script: done** (`ml/train_hw.py`, `tests/test_train_hw.py`). It reads the recorded hardware
  telemetry, splits by 60 s blocks, picks nu/gamma on validation (fewest restart-length false alarms, simulated
  faults still flagged) and writes `ml/models/model_hw.json`; the firmware headers follow it automatically.
  Tried on a stand-in noisy bench: simulation model 100 % of healthy windows flagged, retrained model 3.7 %
  and no restart-length alarm; with it inside the gateway firmware, 10 minutes of noisy healthy traffic with
  auto-recovery ON gave 0 actions while flood and hang were still handled. Needs the real healthy log.
  Also fixed: `ml/train.py` crashed when fewer than 200 training windows were left.
* **Retrain on real data.** The current model was trained on simulator timing: its healthy spread of
  heartbeat gaps is only 0.09 ms and of IMU gaps 0.01 ms. Real ESP32 timing is noisier, so this model will
  flag almost everything on the bench until it is retrained on a real healthy log (roadmap 5.8). Then run
  `python tools/export_header.py` again.
* Phase 4 items not yet recorded in the repo: pin map and hardware inventory docs, MPU-6050 readings,
  relay isolation of the target's MCP2515 (the earlier sketch used the relay for the EN reset), the 60
  minute healthy log, the 30 minute soak test.
