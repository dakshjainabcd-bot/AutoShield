# Target harness commands (contract version 1)

Text lines on the **target's own USB serial**, 115200 baud. Faults are injected here,
not through the supervisor, so the supervisor cannot "know" about a fault in advance (decision D6).

| Command | Effect |
| --- | --- |
| `INJECT FLOOD <ms>` | Send ID 0x050 frames as fast as possible for the given duration |
| `INJECT HANG` | Stop transmitting and listening until reset |
| `INJECT DRIFT <slope>` | Add an offset to the reported gyro_z that grows by `slope` (centi-degrees per second per second) until cleared |
| `CLEAR` | Back to nominal: remove all injected faults (including a persistent hang), stop a test burst, leave SILENCE and SAFE mode. A hung target restarts itself on it (within 1 s); the backend sends it on **Reset bench** in hardware mode |
| `OTA FAULTY` | Emulated dual-bank deploy (until real images exist): reboot into "bank B" running the faulty image 1.1.1 build 3 as a CANARY (OTA state PENDING_VERIFY): heartbeats delayed by up to 50 ms, and from 3 s after boot 30 frames of ID 0x3A0 every second, like the simulator. FW_ROLLBACK, or any reset before FW_COMMIT, boots bank A (1.0.0) again; FW_COMMIT keeps bank B; `CLEAR` returns to bank A. Stored in NVS, so it survives the reboots |
| `OTA <url>` | Phase 7: download the image at the URL into the inactive slot and reboot into it |
| `STATUS` | Print version, bank, OTA state and injected faults, each line starting with `#` so the bridge ignores it |

In the simulator (`sim/vehicle_sim.py`) these map to `VehicleSim.inject("flood" | "hang" | "drift" | "clear", ...)`
and `VehicleSim.deploy("good" | "faulty")`.
