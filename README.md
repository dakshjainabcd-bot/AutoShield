# AutoShield

Embedded safety and health supervisor for autonomous vehicles.
RVCE Experiential Learning project, EC cluster.

AutoShield watches a (simulated or real) CAN bus and catches faults that are
*valid on the wire but wrong in behaviour*: CAN flooding, ECU dropout, sensor
drift and faulty firmware. It decides on a response, acts, and verifies it.

> **Status:** Phases 0, 1, 2 and 3 are done (EL Review 2 showcase: landing page, live
> dashboard in SIMULATION mode, and the two-board CAN smoke test).
> **Phase 5 (gateway firmware and serial bridge) is the current phase.** Both firmwares exist and
> were integrated on the laptop against the simulated vehicle (Section 4.9). Next: the bench
> (`docs/phase5_bench_guide.md`) and retraining on real data.
> This README only promises what exists today; sections marked **(later)** describe
> things that arrive in a later phase.
>
> | Phase | Name | State |
> | --- | --- | --- |
> | 0 | Foundations and environment | done |
> | 1 | Contracts and simulation core | done (contracts frozen as `contracts-v1`) |
> | 2 | Machine learning and backend core | done (`ml/models/model.json`, 44 support vectors) |
> | 3 | Landing page, dashboard, EL Review 2 showcase | done |
> | 4 | Hardware bring-up (no integration) | hardware reported working by the team; open items in `docs/phase5_progress.md` |
> | 5 | Gateway firmware and serial bridge | **in progress**: bridge, C++ port, parity tools, target and gateway firmware done and integrated on the laptop (software in the loop); bench tests next (`docs/phase5_bench_guide.md`) |
> | 6 to 9 | Fault injection on hardware, dual-bank OTA, sensor drift and metrics, hardening and EL Review 3 | not started |

---

## 1. Prerequisites: what every teammate needs

### 1.1 Everyone (all roles)

| Item | Version | Why | Check it with |
| --- | --- | --- | --- |
| Git | any recent | version control | `git --version` |
| GitHub account | - | shared repository | you must be added as a collaborator |
| Python | **3.12 recommended** (tested with 3.12.3; 3.10 or newer should work) | simulator, ML, backend, tests | `python --version` (`python3 --version` on macOS/Linux) |
| pip + venv | come with Python | isolated packages | `python -m pip --version` |
| Text editor | VS Code + Python extension is recommended | editing | optional |
| Modern browser | Chrome, Edge or Firefox | landing page and dashboard | - |
| Disk space | about 1 GB free | Python packages and the generated training data (about 4 MB) | - |
| Internet | needed once to install packages; also used by the landing page font and the dashboard map | packages, fonts, map tiles | - |
| Free network port | 8000 | the backend server | if busy, use `--port 8001` |

**Python packages** (all in `requirements.txt`, installed in Section 3).

| Package | Used for | From phase |
| --- | --- | --- |
| numpy | simulator, features, monitors, the SVM formula | 1 |
| pytest | all tests | 1 |
| scikit-learn | **training** the One-Class SVM (not needed to run it) | 2 |
| fastapi, uvicorn[standard], websockets | backend server and WebSocket | 2 |
| httpx | API tests and the one-line API examples | 2 |
| pandas | not used yet (installed for later analysis) | later |
| python-can, pyserial | serial bridge and virtual CAN bus | 5 |

`uvicorn[standard]` (with the brackets) matters: without it the server refuses WebSocket connections.

**You do NOT need** the Arduino IDE, any board, or any hardware to run the Python side
(simulator, model, backend, landing page and dashboard).

**Only to rebuild the landing page** (normally not needed; the built page is already in `web/`):
Node 22 and pnpm 10.15.1, see `docs/phase3_frontend.md`.

### 1.2 Firmware people only (R1, and R2 for the C++ port later)

| Item | Notes |
| --- | --- |
| Arduino IDE **2.x** | from arduino.cc (needed for all hardware work, Phase 4 onwards) |
| ESP32 board package by Espressif Systems | installed through Boards Manager (Section 5) |
| Arduino libraries (Phase 4) | `mcp2515` by autowp, Adafruit SSD1306 + Adafruit GFX, Adafruit MPU6050 (Section 5) |
| USB-serial driver | only if no port appears; use a **data** cable |
| Hardware | see `docs/hardware_inventory.md` |
| Multimeter | termination, voltage and relay checks in Phase 4 |

### 1.3 Operating system notes

* **Windows:** use *Command Prompt* or *PowerShell*. When you install Python, tick **Add python.exe to PATH**.
  If `python` is not found, try `py -3.12`. Paths with `/` in commands (for example `python tools/check_env.py`) work on Windows too.
* **macOS / Linux:** use `python3` where this README says `python` *before* the virtual environment is active.
  After activation, `python` works.
* The code was tested on Linux with Python 3.12.3. The Windows and macOS commands are standard but were not run
  by the author: if one fails, see Section 8 and tell the team.

---

## 2. Get the code

```bash
git clone <REPOSITORY URL>
cd autoshield
```

Use the URL from the green **Code** button on GitHub. GitHub no longer accepts
your account password for HTTPS pushes: use the **GitHub Desktop** app, the
**GitHub CLI** (`gh auth login`), or a Personal Access Token when Git asks for
a password.

One-time Git identity (use the same email as your GitHub account):

```bash
git config --global user.name "Your Name"
git config --global user.email "you@example.com"
```

Already cloned earlier? Update instead:

```bash
git checkout main
git pull
```

---

## 3. Python environment (step by step)

Run every command from the repository root (the folder that contains
`requirements.txt`).

### 3.1 Create the virtual environment (once)

| OS | Command |
| --- | --- |
| Windows | `python -m venv .venv` |
| macOS / Linux | `python3 -m venv .venv` |

Linux only: if that fails with "ensurepip is not available", run
`sudo apt install python3-venv python3-pip` and try again.

### 3.2 Activate it (every new terminal)

| OS / shell | Command |
| --- | --- |
| Windows, Command Prompt | `.venv\Scripts\activate.bat` |
| Windows, PowerShell | `.venv\Scripts\Activate.ps1` |
| macOS / Linux | `source .venv/bin/activate` |

You should now see `(.venv)` at the start of your prompt. If PowerShell says
"running scripts is disabled", run this once in that window and activate again:
`Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned`
(or just use Command Prompt).

### 3.3 Install the packages

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

If the team has already created `requirements.lock.txt`, use it instead so that
everybody has identical versions: `pip install -r requirements.lock.txt`.

### 3.4 Verify (must all say OK)

```bash
python tools/check_env.py
python -m pytest -q
```

Expected:

* `check_env.py`: ten lines starting with `OK`, then "Environment is ready".
  Version numbers may differ from your teammates' (that is fine until the lock file exists).
* `pytest`: **`238 passed`** if the trained model file `ml/models/model.json` is in the repository (it is
  committed at the end of Phase 2) **and** a C++ compiler is available for the firmware tests (Section 4.9).
  Without a compiler you see `196 passed, 42 skipped`: that is fine, the firmware tests just did not run.
  If other tests are skipped, the model file is missing: run `git pull`, or train it yourself (Section 4.2).
  If only `test_committed_headers_are_up_to_date` fails, the firmware headers are older than the model or
  `core/config.json`: run `python tools/export_header.py` (Section 4.5).
  A harmless `StarletteDeprecationWarning` about `httpx` may appear; ignore it.
* On a Phase 1 only checkout you will see `81 passed`; on Phase 0 files only, `2 passed`.

If a line says `FAIL` or a test fails, see Section 8.

### 3.5 Lock versions (done once by the team lead, then everyone uses it)

After the whole team's environments work, one person runs:

```bash
pip freeze > requirements.lock.txt
```

and commits it. From then on everyone installs with
`pip install -r requirements.lock.txt`.

---

## 4. Run the project

Everything in this section needs only the Python environment from Section 3. Run from the repository root.

### 4.1 Run the tests

```bash
python -m pytest -q                       # everything
python -m pytest tests/test_policy.py -q  # one file
python -m pytest -q -k flood              # tests with "flood" in the name
```

### 4.2 Phase 2: train the model (R2; teammates can skip if `model.json` is committed)

```bash
python -m ml.dataset          # makes ml/data/raw/features.npz (about 30 s, ignored by Git)
python -m ml.grid_search      # compare nu and gamma on the VALIDATION runs
python -m ml.train            # writes ml/models/model.json (nu 0.01, gamma 0.05 by default)
python -m ml.evaluate --split val
```

`python -m ml.evaluate --split test --write docs/phase2_results.md` is run **once**, at the very end.
Always use `python -m ml.xxx` from the repository root, not `python ml/xxx.py`.

### 4.3 Run the scripted scenario and read the timeline

```bash
python tools/run_scenario.py          # rules only (Phase 1 behaviour)
python tools/run_scenario.py --svm    # with the trained SVM plugged in (Phase 2)
```

It simulates 190 seconds of a vehicle network with four injected faults and a test burst, and prints
what the supervisor did. A healthy-looking result has, in this order: a flood that is detected and
isolated (around 60 s), a hang that is detected and restarted (around 90 s), a drift that is flagged
(around 121 s), a faulty firmware that is rolled back (around 152 to 154 s), and **no alarm** during the test
burst at 170 s.

Options:

```bash
python tools/run_scenario.py --seed 7 --duration 120   # different random seed, shorter run
python tools/run_scenario.py --no-auto-recovery        # detect and report only, never act
```

The same seed always gives the same run, so teammates can compare outputs.

### 4.4 Start the backend and open the landing page and dashboard

```bash
python -m uvicorn backend.main:app --port 8000
```

| Open in the browser | You should see |
| --- | --- |
| <http://127.0.0.1:8000/> | the landing page (interactive car scene); **Explore Dashboard** opens the dashboard |
| <http://127.0.0.1:8000/dashboard/> | the live dashboard: SIMULATION badge, severity, KPI cards, live chart, timeline, fault controls, firmware panel, logs, settings, light/dark theme |
| <http://127.0.0.1:8000/dashboard/?replay=1> | the dashboard playing the saved sample run (REPLAY badge), works without the backend |
| <http://127.0.0.1:8000/docs> | automatic API documentation of every endpoint |

Stop with **Ctrl+C**. If the backend stops, the dashboard reconnects by itself and falls back to
REPLAY after a few failed attempts. Details of the frontend: `docs/phase3_frontend.md`.

Optional settings (environment variables): `AUTOSHIELD_SPEED` (simulation speed, 1 = real time),
`AUTOSHIELD_SEED`, `AUTOSHIELD_DB`, `AUTOSHIELD_BAUD` (serial speed in hardware mode, default 115200). Windows Command Prompt: `set AUTOSHIELD_SPEED=10`, then start the server.
macOS/Linux: `AUTOSHIELD_SPEED=10 python -m uvicorn backend.main:app --port 8000`.
To open the page from another laptop add `--host 0.0.0.0` and allow port 8000 in the firewall.

Try the API (works on every OS, server running):

```bash
python -c "import httpx; print(httpx.get('http://127.0.0.1:8000/api/health').json())"
python -c "import httpx; print(httpx.post('http://127.0.0.1:8000/api/inject', json={'fault':'flood','duration_ms':3000}).json())"
```

#### Hardware mode (serial bridge, Phase 5)

The backend can take its data from the real gateway instead of the simulator. The gateway
sends one JSON message per line over USB (`contracts/telemetry_schema.md`); the bridge
(`backend/bridge_serial.py`) checks every line against the contract, ignores lines starting
with `#`, and counts everything else as a parse error. In hardware mode the simulator pauses,
`/api/inject` sends `INJECT ...` lines to the **target's** USB port (the harness link), and
`/api/control` sends `{"type":"cmd",...}` lines to the **gateway**.

1. Close the Arduino Serial Monitor (only one program can hold a port).
2. Easiest: on the dashboard, open **Settings > Data source**, press **Refresh serial ports**, choose
   *Hardware*, the gateway port and (optionally) the target port, then **Apply data source**. The same
   card shows the link status, valid messages, parse errors, reconnects and the gateway's debug lines;
   **Data logs > Stream diagnostics** shows `rx_overflow` and the parse-error count.
3. Or from the command line (server running):

```bash
python -c "import httpx; print(httpx.get('http://127.0.0.1:8000/api/ports').json())"
python -c "import httpx; print(httpx.post('http://127.0.0.1:8000/api/mode', json={'source':'hw','gateway_port':'COM7','target_port':'COM8'}).json())"
python -c "import httpx; print(httpx.get('http://127.0.0.1:8000/api/mode').json())"          # bridge statistics
python -c "import httpx; print(httpx.post('http://127.0.0.1:8000/api/mode', json={'source':'sim'}).json())"   # back to simulation
```

Use your own port names (`COM7`, `/dev/ttyUSB0`, ...). `target_port` is optional; without it,
faults cannot be injected on hardware. A wrong or busy port gives HTTP 409 and the backend stays in
simulation. If a cable is pulled, the bridge reconnects by itself. Each switch starts a new recorded
run and sends a `mode_change` event. The backend owns run ids, so it replaces the gateway's `run_id`.
**Deploy faulty firmware** works on hardware (`POST /api/firmware/deploy` or `/api/inject` with
`faulty_fw`, needs `target_port`): the target switches to an emulated bank B with the faulty image,
the gateway rolls it back over CAN (0x010) when auto recovery is on. Real OTA images are Phase 7.
**Check on your machine:** opening a port must not reboot the board (the bridge opens it with DTR
and RTS off). The gateway firmware that sends these JSON lines is built later in Phase 5, so until
then hardware mode only shows the bridge statistics.

Data is stored in `autoshield.db` (ignored by Git). Download a run as CSV from
`http://127.0.0.1:8000/api/export.csv?run_id=1`.

### 4.5 Phase 2: tools

```bash
python tools/metrics.py --svm --seeds 5 --healthy-minutes 30   # latencies and false alarms (simulation)
python tools/make_sample_run.py                                # rewrites web/assets/sample_run.jsonl (dashboard replay)
python tools/export_header.py                                  # model.json + config.json -> C headers for the firmware
python tools/export_header.py --check                          # exit 1 if those headers are out of date
```

`export_header.py` writes `model_params.h`, `config.h` and `model_test_vectors.h` into `firmware/shared/`
and copies them into each sketch that needs them (Arduino IDE cannot include files from another folder).
**Run it again every time you retrain the model or change `core/config.json`**, and never edit those
headers by hand. To check the SVM on a real board, upload `firmware/tests/svm_parity/svm_parity.ino`
(ESP32-S3, no wiring) and read the Serial Monitor at 115200: it prints the largest difference from Python,
the inference time and `RESULT: PASS` or `FAIL`.

### 4.9 Phase 5: firmware checks on the laptop (C++ port, replay parity, target firmware)

The supervisor is ported to C++ in `firmware/shared/autoshield_supervisor.h` (header-only, used later by the
gateway firmware). The target ECU firmware is `firmware/target/target.ino`. Both can be checked **without a
board**:

```bash
pip install ziglang                                   # once: a C++ compiler as a pip package (optional)
python tools/compare.py --all --host                  # C++ supervisor vs Python on 8 simulated scenarios
python tools/compare.py --scenario flood --host --seed 4
python -m pytest -q tests/test_target_firmware.py     # target.ino compiled and run on the laptop
python tools/sil.py                                   # gateway.ino in closed loop with the simulated vehicle
```

* Any C++ compiler works (`g++`, `clang++`, or `$CXX`); `ziglang` is just the easiest on Windows.
  **The first build with ziglang takes 15 to 25 minutes** (it builds its C++ library once); after that a few seconds.
* `compare.py` feeds the same **replay trace** to the Python reference and to the C++ port and checks that
  features and scores agree within 0.001 and that severities, actions, flags and every event are identical.
* `tests/test_target_firmware.py` compiles `target.ino` **unchanged** against small stand-ins for the
  Arduino, SPI, mcp2515, Preferences and OTA libraries (`firmware/tests/host/mock/`), runs it in simulated
  time, and decodes every frame with the Python contract code. It proves the sketch compiles as C++ and
  follows the contract; **it proves nothing about the real MCP2515, the wiring or real timing.**

Replay traces (`tools/replay.py`, format in `sim/trace.py`):

```bash
python tools/replay.py make --scenario default --out traces/default.trace    # from the simulator
python tools/replay.py from-csv healthy_log.csv --out traces/real.trace      # from a Phase 4 CAN log
python tools/replay.py send --port COM7 --trace traces/default.trace --capture out.jsonl   # needs the gateway firmware
python tools/compare.py --trace traces/default.trace --firmware-output out.jsonl
```

#### Uploading the target firmware (Check on your machine)

1. Install the autowp `mcp2515` library (Section 5). Open `firmware/target/target.ino`, board **ESP32 Dev Module**.
2. Check the settings block at the top: pins (CS 5, SCK 18, MISO 19, MOSI 23, LEDs 26/27 from your working
   sketch), `CAN_CRYSTAL` (`MCP_8MHZ`), and `USE_MPU6050` (0 = simulated IMU at rest, 1 = real MPU-6050).
3. Upload, open the Serial Monitor at 115200 and type `STATUS`. Every line it prints starts with `#`.
4. Harness commands (the backend sends the same ones in hardware mode): `INJECT FLOOD 3000`, `INJECT HANG`,
   `INJECT HANG 2` (hang again on the next 2 boots), `INJECT DRIFT 50`, `CLEAR`, `STATUS`.

The frames follow `contracts/can_catalogue.md` (0x100, 0x110, 0x200, commands on 0x010). Your earlier
sketches used 0x102/0x103; flash **both** new sketches together.

#### The gateway firmware and software-in-the-loop integration

`firmware/gateway/gateway.ino` runs the C++ supervisor every 100 ms, prints contract telemetry and events as
JSON lines (the backend's serial bridge reads them), acts on the target (CAN commands, EN-relay pulse) and
has a replay mode. Settings at the top: pins from your gateway sketch, `PIN_CAN_INT` (-1 = polled),
`PIN_ISOLATION_RELAY` (-1 = software isolation with SILENCE/RESUME, because your relay drives EN), and
`USE_REF_IMU`. It **arms** on the target's first heartbeat, so a target that boots later is not a fault.

`python tools/sil.py` compiles `gateway.ino` unchanged for the laptop and runs it in closed loop against the
simulated vehicle: simulator frames go in, the gateway's CAN commands and EN pulses go back to the simulated
node, and every JSON line is checked with the backend's contract validator. Across 5 scenarios x 8 seeds the
firmware took the same decisions as the Python closed loop. Drift is not detected yet: there is no reference
IMU on the gateway (`USE_REF_IMU 0`).

#### Retraining on bench data (roadmap 5.8)

The simulation model was trained on simulator timing, which is far cleaner than real ESP32 timing, so it
will flag healthy bench traffic. Record a healthy run in HARDWARE mode (dashboard: start a run labelled
`healthy`, 30 to 60 minutes, stop it), then:

```bash
python -m ml.train_hw --list                         # runs in autoshield.db
python -m ml.train_hw --write docs/phase5_hw_model.md  # -> ml/models/model_hw.json + a report
python tools/export_header.py                        # the gateway firmware now uses model_hw.json
```

No real IMU is needed: the six features are CAN timing only. `model.json` (simulation) is never changed;
the backend keeps it for SIMULATION mode, and the firmware headers come from `model_hw.json` once it exists.
The laptop firmware tests always build their own copy with the simulation model, so they keep passing.
On a stand-in 'noisy bench' (the gateway firmware on a simulator with 3x the timing jitter) the simulation
model flagged 100 % of healthy windows; the retrained model 3.7 %, with no restart-length false alarm, while
simulated flood, hang and faulty firmware were still flagged.

For the first run on the real boards follow `docs/phase5_bench_guide.md` (keep auto-recovery OFF until the
model is retrained on real data). See `docs/phase5_progress.md` for what is done, untested and to approve.

### 4.6 Try the simulator by hand

Start `python`, then:

```python
from sim.vehicle_sim import VehicleSim
sim = VehicleSim(seed=1)
frames, ref = sim.advance(10.0)      # simulate 10 seconds
print(len(frames) / 10)              # about 71 frames per second
sim.inject("flood", duration_s=2)    # inject a CAN flood for 2 seconds
```

### 4.7 Where is what

Read `docs/phase0_roadmap.md`, `docs/phase1_roadmap.md` and `docs/phase2_roadmap.md` for the step-by-step guides,
the design decisions and the checklists, and `docs/phase3_frontend.md` for the landing page and dashboard.
The full plan for Phases 4 to 9 is the team's Software Roadmap document.
The four contract files in `contracts/` are the single source of truth for every message; do not change
them without a version bump and a message to the whole team.

### 4.8 Phase 4: hardware bring-up (R1; reported working, see docs/phase5_progress.md)

Every part is tested **on its own**. Nothing is connected to the backend or dashboard yet (that is Phase 5).
Test sketches go under `firmware/tests/`, one folder per test. Work in this order:

| Step | What | Done when |
| --- | --- | --- |
| 4.1 | Pin map in `docs/pinmap.md` (use the pins printed by `firmware/tests/board_info`, never the forbidden pins) | pin map matches the wiring |
| 4.2 | Power and grounding checklist | all grounds joined, one supply per board |
| 4.3 | CAN bus: loopback, then two nodes with the real catalogue traffic (0x100 100 ms, 0x200 20 ms, 0x110 1 s from the target; 0x020 100 ms from the gateway), timestamps from `esp_timer_get_time()` | about 60 ohm between CANH and CANL powered off; 30 min run with zero lost counters |
| 4.4 | Interrupt-driven receive (ISR wakes a task, no SPI in the ISR), `rx_overflow` counter | you know what an overflow looks like in the counters |
| 4.5 | MPU-6050 (0x68, reference slot 0x69), OLED (0x3C), 50 Hz reads in contract units, bias recorded | sensible readings, I2C addresses confirmed |
| 4.6 | OLED, LEDs, buzzer, button each alone | each works |
| 4.7 | Relay isolation of the target's MCP2515 module, back-feeding check, re-init after power returns | 10 out of 10 |
| 4.8 | EN-pin hard reset (pull low about 100 ms, then release as input) | 10 out of 10 |
| 4.9 | 60 min healthy CAN log as CSV (time in microseconds, ID, DLC, data hex) across idle, shaking, laptop busy, serial printing on/off | log and heartbeat-gap standard deviation handed to R2 |
| 4.10 | Soak test with everything running | 30 min, no reboot, hang or lost frames |

**Gate:** the soak test passes, and the relay and EN tests pass 10 out of 10.
Deliverables: `docs/pinmap.md`, wiring notes and photo, one test sketch per part, a results table, the 60 minute log note.
Fill in `docs/hardware_inventory.md` (crystal frequency of each MCP2515 module, board variants, ports) as you go.

---

## 5. Arduino IDE setup (firmware people only)

1. Install Arduino IDE 2.x.
2. **File > Preferences** (macOS: **Arduino IDE > Settings**). In
   *Additional boards manager URLs* paste:
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
3. **Tools > Board > Boards Manager**, search `esp32`, install the one by
   **Espressif Systems**. **Write down the version number** in
   `docs/hardware_inventory.md`; the whole team's firmware uses one version.
4. Boards: classic ESP32 (WROOM-32) = **ESP32 Dev Module**;
   the S3 board = **ESP32S3 Dev Module**.
5. Phase 4 libraries: **Sketch > Include Library > Add .ZIP Library** with the autowp
   `arduino-mcp2515` zip (`https://github.com/autowp/arduino-mcp2515/archive/master.zip`),
   and from **Library Manager**: Adafruit SSD1306, Adafruit GFX, Adafruit MPU6050 (accept the
   dependencies). Check function names against each library's own example sketches.
6. Test sketches live in `firmware/tests/`. Open
   `firmware/tests/hello_serial/hello_serial.ino`, pick board and port, click
   Upload, open Serial Monitor at **115200** baud.
7. Upload will not start? Hold **BOOT**, tap **RESET**, release **BOOT**, retry.
8. No port appears? Change the USB cable first (many are charge-only).
9. Linux: `sudo usermod -a -G dialout $USER`, then log out and back in.

---

## 6. Folder layout

```
autoshield/
  README.md   requirements.txt   pytest.ini   .gitignore
  contracts/   can_catalogue.md, telemetry_schema.md, harness_commands.md, api.md, examples/
  docs/        hardware_inventory.md, pinmap.md, decisions.md, phase0_roadmap.md,
               phase1_roadmap.md, phase2_roadmap.md, phase2_results.md, phase3_frontend.md,
               phase5_progress.md, phase5_bench_guide.md
  sim/         vehicle_sim.py, params.py, scenarios.py, runner.py, trace.py   simulated vehicle, replay traces
  core/        config.json, config.py, frames.py, catalogue.py, can_codec.py,
               features.py, monitors.py, policy.py, supervisor.py,
               model.py                                                  reference algorithms + SVM formula
  ml/          dataset.py, evaluation.py, grid_search.py, train.py, evaluate.py,
               models/model.json, data/raw/ (generated, ignored by Git)  machine learning (Phase 2)
               train_hw.py -> models/model_hw.json                       retraining on bench data (Phase 5)
  backend/     main.py, gateway.py, telemetry.py, hub.py, store.py       FastAPI server (Phase 2)
               bridge_serial.py                                          serial bridge, hardware mode (Phase 5)
  web/         index.html (built landing page), dashboard/index.html, assets/ (incl. sample_run.jsonl),
               media/, vendor/                                           served by the backend (Phase 3)
  landing/     source of the landing page (Vite + React); only needed to rebuild it (Phase 3)
  firmware/    target/target.ino (target ECU firmware v1), gateway/gateway.ino (gateway firmware v1
               + copies of the shared headers),
               shared/ (autoshield_supervisor.h = C++ port; generated: model_params.h, config.h,
               model_test_vectors.h),
               tests/ (hello_serial, board_info, svm_parity; host/ = laptop harnesses + mock/ libraries),
               bin/                                                      (Phases 4 to 7)
  tools/       check_env.py, make_layout.py, run_scenario.py, metrics.py, make_sample_run.py,
               deploy_landing.py, export_header.py, replay.py, compare.py, sil.py
  tests/       pytest tests: test_smoke, test_codec, test_features, test_sim, test_monitors,
               test_policy, test_scenarios, test_contracts (Phase 1);
               test_model, test_dataset, test_svm_loop, test_gateway, test_store, test_api (Phase 2);
               test_export_header, test_bridge, test_replay_parity, test_target_firmware,
               test_gateway_firmware, test_train_hw (Phase 5)
```

Git does not keep empty folders, so each empty folder holds a `.gitkeep` file.
If a folder ever goes missing, run `python tools/make_layout.py` (safe to repeat).

---

## 7. Team workflow

- `main` always works. After the Phase 0 first commit, nobody pushes to it
  directly.
- One branch per task: `git checkout -b r2-features` (role + topic).
- Small commits, then open a pull request; another person reviews and merges.
- Pull before you start work: `git pull`.
- Large raw logs go on the shared drive, **not** in Git. (The generated training data and `autoshield.db` are already ignored.)
- Contract changes (CAN catalogue, telemetry, API) need a version bump and a
  message to the whole team. The current contract is tagged `contracts-v1`.

| Role | Owns |
| --- | --- |
| R1 | Firmware and hardware |
| R2 | Data, ML, simulator, monitors, policy |
| R3 | Repository, contracts, backend, integration |
| R4 | Landing page and dashboard |

Fill in names and backups in `docs/decisions.md`.

---

## 8. Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `python` not found (Windows) | Reinstall Python and tick **Add python.exe to PATH**, or use `py -3.12` |
| `FAIL` lines in `check_env.py` | venv not activated (no `(.venv)` in prompt), or `pip install` did not finish; activate and reinstall |
| `externally-managed-environment` error | You are installing outside the venv. Activate `.venv` first; do not use `--break-system-packages` |
| `pytest: command not found` | venv not active; use `python -m pytest` |
| `ModuleNotFoundError: No module named 'core'` (or `sim`, `ml`, `backend`) | You are not in the repository root, or you ran `python ml/train.py`. `cd` to the folder that contains `pytest.ini` and use `python -m ml.train` |
| `ModuleNotFoundError: No module named 'numpy'` or `'sklearn'` | venv not active, or packages not installed (Section 3) |
| pytest says `no tests ran` | You are not in the repository root, or `pytest.ini` is missing |
| `120 passed, 4 skipped` | `ml/models/model.json` is missing. `git pull`, or run Section 4.2 |
| `81 passed` only | Phase 2 files not copied or merged yet |
| Server: "no supported WebSocket library" or WebSocket refused | `uvicorn` installed without `[standard]`. Run `pip install -r requirements.txt` again |
| Server: `Address already in use` | Port 8000 is taken. Stop the other program, or use `--port 8001` |
| Dashboard says "Reconnecting" or switches to REPLAY | Server not running, or you opened the HTML file directly. Start the backend and use `http://127.0.0.1:8000/dashboard/` |
| `/api/...` shows the landing page | The static-files mount is no longer the last line in `backend/main.py` |
| `database is locked` | Two servers use the same `autoshield.db`; stop one |
| A test passes sometimes and fails sometimes | An unseeded random generator in new code. Use `np.random.default_rng(seed)` |
| Different results on different laptops | Different package versions; use `requirements.lock.txt` |
| Upload fails / port vanishes | Bad cable, or another program (e.g. Serial Monitor) holds the port |
| Two boards, unsure which port is which | Unplug one; the port that disappears is that board. Or run `hello_serial`, which prints the chip model |

---

## 9. Running the full system

Works now (after Phase 3): backend, API, WebSocket, simulation with the SVM, the landing page,
and the live dashboard in SIMULATION mode (with REPLAY as a fallback).
Ready for Phase 5 (checked on the laptop, not yet on the boards): the serial bridge and hardware mode
(`/api/ports`, `/api/mode`, Settings > Data source), the C++ supervisor with replay parity, and the target
firmware v1, the gateway firmware v1 (integrated with the simulator, `python tools/sil.py`). Not yet: the
first bench run (`docs/phase5_bench_guide.md`), retraining on real data, fault series on the real bench
(Phase 6), real dual-bank OTA delivery (Phase 7), hardware metrics (Phase 8).

```bash
python -m uvicorn backend.main:app --port 8000
# landing page: http://127.0.0.1:8000/
# dashboard:    http://127.0.0.1:8000/dashboard/
```

All thresholds in the project are starting values to be tuned from data, not
measured results. Everything printed by the simulator, the model evaluation and the backend is
simulation, not hardware.
