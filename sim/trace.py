"""Replay traces: record them from the simulator, read them, and run the Python reference
supervisor on them (roadmap step 5.2, the replay parity test).

A trace is a text file, one line per item, in time order (times in microseconds):

    F,<t_us>,<id hex>,<dlc>,<data hex>   a CAN frame (the contract's replay line)
    R,<t_us>,<gz_cdps>                   a reference-IMU sample          (proposed addition)
    B,<t_us>,<duration_ms>               the gateway started a test burst (proposed addition)
    D,<t_us>                             a firmware deployment started    (proposed addition)
    A,<t_us>,<0|1>                       auto-recovery off / on           (proposed addition)
    # comment

Only F lines are in the contract (telemetry_schema.md). R, B, D and A carry what the gateway
itself knows (its own reference IMU and the commands it started); without them a replay could
not reproduce drift, test bursts or canary deployments.

Stepping rule, identical in Python and in firmware/tests/host/replay_host.cpp: a step with end
time T runs as soon as a line with time >= T is read, so every frame before T is already in.
"""
from core.config import load_config
from core.frames import Frame
from core.supervisor import Supervisor
from sim.runner import _EXECUTE
from sim.scenarios import DEFAULT_DURATION, DEFAULT_SCENARIO
from sim.vehicle_sim import VehicleSim

# Short single-fault scenarios: 20 s healthy, then the fault (auto-recovery stays ON).
SCENARIOS = {
    "default": (DEFAULT_SCENARIO, DEFAULT_DURATION),
    "healthy": ([], 60.0),
    "flood": ([(20.0, "flood", {"duration_s": 5.0})], 50.0),
    "hang": ([(20.0, "hang", {})], 40.0),
    "hang_persistent": ([(20.0, "hang", {"boots": 3})], 60.0),
    "drift": ([(20.0, "drift", {"slope": 50.0}), (40.0, "clear", {})], 60.0),
    "faulty_fw": ([(20.0, "faulty_fw", {})], 40.0),
    "test_burst": ([(20.0, "test_burst", {"duration_s": 2.0})], 30.0),
}


def _us(t_s):
    return int(round(t_s * 1e6))


def frame_line(t_us, can_id, dlc, data):
    return f"F,{t_us},{can_id:X},{dlc},{bytes(data).hex().upper()}"


def record(scenario, duration, seed=1, detector=None, auto_recovery=True, sim_params=None,
           cfg=None):
    """Run the closed loop (simulator + supervisor, like sim/runner.py) and return
    (trace lines, the supervisor's own events). The trace holds everything the gateway saw."""
    cfg = cfg or load_config()
    step_s = cfg["step_s"]
    sim = VehicleSim(seed=seed, params=sim_params)
    sup = Supervisor(cfg, auto_recovery=auto_recovery, detector=detector)
    items, events = [], []
    order = 0

    def add(t_s, text):
        nonlocal order
        items.append((_us(t_s), order, text))
        order += 1

    if not auto_recovery:
        add(0.0, "A,0,0")
    pending = sorted(scenario, key=lambda e: e[0])
    for k in range(1, int(round(duration / step_s)) + 1):
        t_prev, t_end = round((k - 1) * step_s, 6), round(k * step_s, 6)
        while pending and pending[0][0] <= t_prev + 1e-9:
            _, kind, params = pending.pop(0)
            if kind == "test_burst":
                sup.start_test_burst(t_prev, params["duration_s"])
                add(t_prev, f"B,{_us(t_prev)},{int(round(params['duration_s'] * 1000))}")
                sim.command("TEST_BURST", ms=int(params["duration_s"] * 1000))
            else:
                if kind == "faulty_fw":
                    sup.start_deploy(t_prev)
                    add(t_prev, f"D,{_us(t_prev)}")
                sim.inject(kind, **params)
        frames, ref = sim.advance(t_end)
        for f in frames:
            add(f.t, frame_line(_us(f.t), f.can_id, f.dlc, f.data))
        for t, gz in ref:
            add(t, f"R,{_us(t)},{gz:.3f}")
        r = sup.step(t_end, frames, ref)
        events.extend(r.decision.events)
        if r.decision.action in _EXECUTE:
            sim.command(r.decision.action)
    items.sort(key=lambda x: (x[0], x[1]))
    return [text for _, _, text in items], events


def record_named(name, seed=1, detector=None):
    scenario, duration = SCENARIOS[name]
    lines, _ = record(scenario, duration, seed=seed, detector=detector)
    return lines


def write(path, lines, header=None):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        if header:
            fh.write(f"# {header}\n")
        fh.write("\n".join(lines) + "\n")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]


def parse_line(line):
    """('F', t_us, id, dlc, data) | ('R', t_us, gz) | ('B', t_us, ms) | ('D', t_us) | ('A', t_us, on)."""
    parts = line.split(",")
    kind, t_us = parts[0], int(parts[1])
    if kind == "F":
        can_id = int(parts[2], 16)
        data = bytes.fromhex(parts[4]) if len(parts) > 4 and parts[4] else b""
        return ("F", t_us, can_id, int(parts[3]), data)
    if kind == "R":
        return ("R", t_us, float(parts[2]))
    if kind == "B":
        return ("B", t_us, int(parts[2]))
    if kind == "D":
        return ("D", t_us)
    if kind == "A":
        return ("A", t_us, parts[2].strip() != "0")
    raise ValueError(f"unknown trace line: {line!r}")


def telemetry_of(res):
    """The fields the parity test compares, in the same shape the C++ harness prints."""
    return {"type": "telemetry", "v": 1, "t_ms": int(round(res.t * 1000)),
            "features": list(res.features),
            "bus": {"fps": res.fps, "load_pct": res.load_pct},
            "ml": {"anomaly_score": res.anomaly_score, "anomaly": bool(res.anomaly_raw)},
            "monitors": {"hb_age_ms": res.hb_age_ms, "flood": bool(res.flags.flood),
                         "drift_ewma": res.drift_ewma, "drift_state": res.flags.drift},
            "sensor": {"trust": res.drift_trust},
            "context": {"test_burst": bool(res.context.test_burst)},
            "nodes": [{"isolated": bool(res.context.isolated)}],
            "severity": res.decision.severity, "action": res.decision.action}


def python_reference(lines, detector=None, cfg=None):
    """Run the Python supervisor on a trace. Returns telemetry and event messages in order."""
    cfg = cfg or load_config()
    step_us = _us(cfg["step_s"])
    sup = Supervisor(cfg, detector=detector)
    out, frames, refs = [], [], []
    next_end = step_us
    for line in lines:
        item = parse_line(line)
        t_us = item[1]
        while next_end <= t_us:
            res = sup.step(next_end / 1e6, frames, refs)
            frames, refs = [], []
            out.append(telemetry_of(res))
            out.extend({k: e[k] for k in ("type", "v", "t_ms", "kind", "severity", "detail")}
                       for e in res.decision.events)
            next_end += step_us
        t = t_us / 1e6
        if item[0] == "F":
            frames.append(Frame(t, item[2], item[3], item[4]))
        elif item[0] == "R":
            refs.append((t, item[2]))
        elif item[0] == "B":
            sup.start_test_burst(t, item[2] / 1000.0)
        elif item[0] == "D":
            sup.start_deploy(t)
        elif item[0] == "A":
            sup.policy.auto_recovery = item[2]
    return out
