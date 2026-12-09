"""Software-in-the-loop integration: the REAL gateway firmware against the SIMULATED vehicle.

firmware/gateway/gateway.ino (compiled for the laptop by firmware/tests/host/gateway_host.cpp)
supervises the Python simulated vehicle (sim/vehicle_sim.py) in closed loop:

    simulator frames  ---> gateway (receive task, supervisor, policy)
    gateway CAN commands (0x010) ---> simulated node (SOFT_RESET, SILENCE, RESUME, ...)
    gateway EN relay pulse        ---> simulated hard reset
    gateway JSON lines            ---> checked with the backend's contract validator

    python tools/sil.py                       # the default scenario (flood, hang, drift, test burst)
    python tools/sil.py --scenario hang_persistent --seed 3

It checks the firmware's integration logic (timing, actions, JSON, arming) before the bench.
It says nothing about the real MCP2515, wiring or electrical behaviour.
"""
import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.bridge_serial import parse_line                 # noqa: E402
from core import can_codec as codec                          # noqa: E402
from core import catalogue as C                              # noqa: E402
from sim.trace import SCENARIOS                               # noqa: E402
from sim.vehicle_sim import VehicleSim                       # noqa: E402

_spec = importlib.util.spec_from_file_location("compare", ROOT / "tools" / "compare.py")
CMP = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CMP)

HOST = ROOT / "firmware" / "tests" / "host"
EN_RELAY_PIN = 21            # firmware/gateway/gateway.ino PIN_EN_RELAY
GATEWAY_OFFSET_MS = 1000     # the gateway boots 1 s before the simulation (gateway_host.cpp OFFSET_US)
CMD_NAMES = {v: k for k, v in C.CMD_CODES.items()}
# Faulty firmware needs the laptop's fw_deploy command at the deploy time, which the scenarios do not
# carry: tests/test_gateway_firmware.py sends it (commands=) for the faulty firmware runs.
SIL_SCENARIOS = {k: v for k, v in SCENARIOS.items() if not any(e[1] == "faulty_fw" for e in v[0])}
SIL_SCENARIOS["default"] = ([e for e in SCENARIOS["default"][0] if e[1] != "faulty_fw"],
                            SCENARIOS["default"][1])


def build_gateway(force=False, model_path=None, bench=False):
    """Compile gateway.ino for the laptop. model_path=None: exactly the firmware/gateway folder
    (the deployed model). Otherwise a copy of gateway.ino with headers made from that model, in a
    separate build folder; the tests use the simulation model so they do not depend on what is deployed.
    bench=True: built with REST_REFERENCE=1 like the single-IMU bench (drive it with a still vehicle,
    sim_params={"motion_amp_cdps": 0})."""
    extra = ["REST_REFERENCE=1"] if bench else []
    suffix = "_bench" if bench else ""
    gw_dir = ROOT / "firmware" / "gateway"
    mocks = list((HOST / "mock").glob("*.h")) + [HOST / "gateway_host.cpp"]
    if model_path is None:
        return CMP.build_cpp(HOST / "gateway_host.cpp", "gateway_host" + suffix, [HOST / "mock"],
                             mocks + list(gw_dir.glob("*")), std="c++17", force=force, defines=extra)
    tag = Path(model_path).stem
    var = CMP._export_header().write_variant(CMP.BUILD_DIR / f"gateway_{tag}", model_path,
                                             [gw_dir / "gateway.ino"])
    ino = (var / "gateway.ino").as_posix()
    return CMP.build_cpp(HOST / "gateway_host.cpp", f"gateway_host_{tag}{suffix}", [HOST / "mock"],
                         mocks + list(var.glob("*")), std="c++17", force=force,
                         defines=[f'GATEWAY_INO="{ino}"'] + extra)


class Gateway:
    """The gateway firmware running in a child process, driven line by line."""

    def __init__(self, exe=None):
        self.p = subprocess.Popen([str(exe or build_gateway())], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, bufsize=1)

    def send(self, line):
        """A driver line (K, T, S, SYNC); see gateway_host.cpp."""
        self.p.stdin.write(line + "\n")

    def serial(self, text):
        """A line the laptop writes to the gateway's USB serial (JSON command or replay line)."""
        self.send("S " + text)

    def sync(self):
        self.send("SYNC")
        self.p.stdin.flush()
        out = []
        for ln in self.p.stdout:
            ln = ln.rstrip("\n")
            if ln == "OK":
                return out
            out.append(ln)
        raise RuntimeError("the gateway process ended")

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except Exception:
            self.p.kill()


def parse_output(lines):
    """Split gateway output into frames sent, pin changes, JSON messages and debug lines."""
    frames, pins, msgs, debug, bad = [], [], [], [], []
    for ln in lines:
        kind, _, rest = ln.partition(",")
        if kind == "F":
            t, cid, dlc, data = rest.split(",")
            frames.append((int(t), int(cid, 16), bytes.fromhex(data)))
        elif kind == "P":
            t, pin, level = rest.split(",")
            pins.append((int(t), int(pin), int(level)))
        elif kind == "L":
            t, _, text = rest.partition(",")
            if text.startswith("#"):
                debug.append(text)
            else:
                k, payload = parse_line(text)          # the backend's contract validator
                (msgs.append(payload) if k == "msg" else bad.append((text, payload)))
    return frames, pins, msgs, debug, bad


def run_sil(scenario, duration, seed=1, exe=None, step_s=0.1, commands=(), sim_params=None):
    """Closed loop. commands: [(t_s, dict)] JSON commands the laptop sends to the gateway.
    sim_params: overrides for sim/params.py (for example more timing jitter, like real boards).
    Returns a dict with telemetry, events, frames, pins, debug and invalid lines. Message times
    (t_ms) are converted from the gateway clock to simulation time."""
    sim = VehicleSim(seed=seed, params=sim_params)
    gw = Gateway(exe)
    res = {"telemetry": [], "events": [], "frames": [], "pins": [], "debug": [], "invalid": [],
           "bench": []}

    def absorb(out):
        frames, pins, msgs, debug, bad = parse_output(out)
        res["frames"] += frames
        res["pins"] += pins
        res["debug"] += debug
        res["invalid"] += bad
        for m in msgs:
            m["t_ms"] -= GATEWAY_OFFSET_MS
            res["telemetry" if m["type"] == "telemetry" else "events"].append(m)
        # the gateway acts on the simulated node
        for t, cid, data in frames:
            if cid == C.ID_SUP_CMD and not sim.isolated:
                d = codec.decode_sup_cmd(data)
                if d["target"] in (1, 0xFF) and d["cmd_code"] in CMD_NAMES:
                    sim.node.can_command(sim.t, CMD_NAMES[d["cmd_code"]], d["arg"])
        for t, pin, level in pins:
            if pin == EN_RELAY_PIN and level == 1:       # EN pulled low: hard reset
                sim.command("HARD_RESET")

    try:
        absorb(gw.sync())                               # boot messages
        events = sorted(scenario, key=lambda e: e[0])
        bursts = [e for e in events if e[1] == "test_burst"]       # the laptop asks the gateway
        faults = [e for e in events if e[1] != "test_burst"]       # done to the simulated node
        laptop = sorted(commands, key=lambda c: c[0])
        held = []

        def inject_faults(t):
            while faults and faults[0][0] <= t + 1e-9:
                _, kind, params = faults.pop(0)
                res["bench"].append((t, kind, params))
                sim.inject(kind, **params)

        inject_faults(0.0)
        for k in range(1, int(round(duration / step_s)) + 1):
            t_prev, t_end = round((k - 1) * step_s, 6), round(k * step_s, 6)
            while laptop and laptop[0][0] <= t_prev + 1e-9:
                res["bench"].append((t_prev, "laptop", laptop[0][1]))
                gw.serial(json.dumps(laptop.pop(0)[1]))
            while bursts and bursts[0][0] <= t_prev + 1e-9:
                _, kind, params = bursts.pop(0)
                res["bench"].append((t_prev, kind, params))
                ms = int(round(params["duration_s"] * 1000))
                gw.serial(json.dumps({"type": "cmd", "cmd": "test_burst", "node": 1, "ms": ms}))
            # The simulator makes a jittered frame in the tick of its NOMINAL time, so a frame due
            # just before t_end may only appear in the next tick. Run the simulator one tick
            # ahead and deliver only frames before t_end, keeping the rest: like real hardware,
            # every frame then reaches the gateway at its own time. Faults due at t_end are
            # injected exactly at t_end, before the look-ahead tick (same instant as sim/runner.py).
            new, _ref = sim.advance(t_end)
            inject_faults(t_end)
            more, _ref = sim.advance(t_end + sim.dt)
            new = new + more
            frames = sorted(held + new, key=lambda f: f.t)
            held = [f for f in frames if f.t >= t_end]
            for f in frames:
                if f.t >= t_end or f.can_id in (C.ID_SUP_HB, C.ID_SUP_CMD):  # later / sent by the gateway
                    continue
                gw.send(f"K {int(round(f.t * 1e6))} {f.can_id:X} {f.data.hex()}")
            # Run just past t_end so the step at t_end runs now and its actions reach the
            # simulator before the next interval. Keep this short: frames of the next interval
            # that fall inside it get the receive time, not their own (heartbeats sit within
            # ~0.5 ms of the step boundaries, so 1 ms here would erase their jitter).
            gw.send(f"T {int(round(t_end * 1e6)) + 100}")
            absorb(gw.sync())
    finally:
        gw.close()
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--scenario", choices=sorted(SIL_SCENARIOS), default="default")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    scenario, duration = SIL_SCENARIOS[args.scenario]
    res = run_sil(scenario, duration, seed=args.seed)
    rows = [(t, "BENCH", "", f"{kind} {params}") for t, kind, params in res["bench"]]
    rows += [(e["t_ms"] / 1000.0, e["kind"], e["severity"], e["detail"]) for e in res["events"]]
    rows += [(t / 1e6, "EN pulse", "", "relay") for t, pin, lvl in res["pins"] if pin == EN_RELAY_PIN and lvl]
    print(f"AutoShield SIL run: gateway firmware vs simulated vehicle, scenario '{args.scenario}', seed {args.seed}")
    for t, kind, sev, detail in sorted(rows, key=lambda r: r[0]):
        print(f"{t:9.1f}  {kind:<18} {sev:<9} {detail}")
    print(f"{len(res['telemetry'])} telemetry lines, {len(res['events'])} events, "
          f"{len(res['invalid'])} lines rejected by the contract validator")
    sys.exit(1 if res["invalid"] else 0)


if __name__ == "__main__":
    main()
