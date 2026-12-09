"""Phase 5: the gateway firmware (firmware/gateway/gateway.ino) on a LAPTOP.

gateway.ino is compiled unchanged against stand-in libraries (firmware/tests/host/mock/) and
  * run in closed loop against the Python simulated vehicle (software in the loop, tools/sil.py),
  * fed replay traces through its own serial replay mode,
and every JSON line it prints is checked with the backend's contract validator.
This checks the integration logic before the bench; it proves nothing about the real MCP2515,
wiring or timing (Check on your machine). Skipped when no C++ compiler is available.
"""
import importlib.util
import json
from pathlib import Path

import pytest

from core import can_codec as codec
from core import catalogue as C
from core.model import MODEL_PATH, SvmModel
from sim import trace as T
from sim.runner import run_closed_loop

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SIL = _load("sil")
CMP = SIL.CMP
pytestmark = [pytest.mark.skipif(CMP.find_compiler() is None, reason="no C++ compiler (pip install ziglang)"),
              pytest.mark.skipif(not MODEL_PATH.exists(), reason="ml/models/model.json missing")]


@pytest.fixture(scope="module")
def exe():
    # Always the SIMULATION model: these tests drive the simulator, whatever model is deployed
    # in firmware/gateway (a hardware model would rightly flag the simulator's cleaner timing).
    return SIL.build_gateway(model_path=MODEL_PATH)


@pytest.fixture(scope="module")
def model():
    return SvmModel.load(MODEL_PATH)                  # the model inside the test build


def events_of(evs):
    return [(e["kind"], e["detail"]) for e in evs]


# ----- closed loop against the simulated vehicle ---------------------------------------------------
@pytest.mark.parametrize("name", ["healthy", "flood", "hang", "hang_persistent", "test_burst"])
def test_gateway_in_closed_loop_decides_like_the_python_reference(exe, model, name):
    """Same vehicle, same faults: the firmware must take the same decisions as the Python
    closed loop (sim/runner.py). Times may differ by a step or two (real loop timing)."""
    scenario, duration = T.SCENARIOS[name]
    res = SIL.run_sil(scenario, duration, seed=1, exe=exe)
    ref = run_closed_loop(scenario, duration, seed=1, detector=model)
    assert not res["invalid"], res["invalid"][:3]
    assert events_of(res["events"]) == events_of(ref.events)
    for got, want in zip(res["events"], ref.events):
        assert abs(got["t_ms"] - want["t_ms"]) <= 300, (got, want)


def test_default_scenario_without_reference_imu(exe, model):
    """Flood, hang and test burst are handled as in Python. Drift is NOT detected: the gateway
    has no reference IMU yet (USE_REF_IMU 0), so the drift monitor has nothing to compare with."""
    scenario, duration = SIL.SIL_SCENARIOS["default"]
    res = SIL.run_sil(scenario, duration, seed=1, exe=exe)
    no_drift = [e for e in scenario if e[1] not in ("drift", "clear")]
    ref = run_closed_loop(no_drift, duration, seed=1, detector=model)
    assert events_of(res["events"]) == events_of(ref.events)
    assert not [e for e in res["events"] if "drift" in e["detail"]]
    assert len(res["telemetry"]) >= int(duration * 10) - 15 and not res["invalid"]


def test_actions_reach_the_bus_and_the_en_relay(exe):
    res = SIL.run_sil(*T.SCENARIOS["hang"], seed=1, exe=exe)
    cmds = [codec.decode_sup_cmd(d) for t, cid, d in res["frames"] if cid == C.ID_SUP_CMD]
    assert [c["cmd_code"] for c in cmds] == [C.CMD_SOFT_RESET]          # soft reset first ...
    pulses = [(t, lvl) for t, pin, lvl in res["pins"] if pin == SIL.EN_RELAY_PIN]
    assert [lvl for _, lvl in pulses] == [1, 0]                        # ... then one EN pulse
    assert 350_000 <= pulses[1][0] - pulses[0][0] <= 450_000          # 400 ms, released again
    assert 22_000_000 <= pulses[0][0] <= 22_600_000                   # hard_reset_after_s (2 s) after the soft reset


def test_isolation_is_software_silence_then_resume_and_reset(exe):
    res = SIL.run_sil(*T.SCENARIOS["flood"], seed=1, exe=exe)
    codes = [codec.decode_sup_cmd(d)["cmd_code"] for t, cid, d in res["frames"] if cid == C.ID_SUP_CMD]
    assert codes == [C.CMD_SILENCE, C.CMD_RESUME]
    assert [lvl for t, pin, lvl in res["pins"] if pin == SIL.EN_RELAY_PIN] == [1, 0]


def test_gateway_heartbeat_and_arming(exe):
    res = SIL.run_sil([], 3.0, seed=1, exe=exe)
    hb = [d for t, cid, d in res["frames"] if cid == C.ID_SUP_HB and t >= 0]
    assert 29 <= len(hb) <= 31                               # 10 per second over 3 s
    assert {codec.decode_sup_hb(d)["mode"] for d in hb} == {1}   # 1 = auto-recovery on
    assert any("supervision ARMED" in d for d in res["debug"])
    assert res["telemetry"] and res["telemetry"][0]["t_ms"] >= 0   # nothing before the target was heard
    assert all(m["mode"] == "hw" and m["nodes"][0]["state"] == "RUN" for m in res["telemetry"][15:])


def test_auto_recovery_off_detects_but_never_acts(exe):
    off = {"type": "cmd", "cmd": "auto_recovery", "on": False}
    res = SIL.run_sil(*T.SCENARIOS["flood"], seed=1, exe=exe, commands=[(5.0, off)])
    kinds = [e["kind"] for e in res["events"]]
    assert "fault_detected" in kinds and "action_taken" not in kinds
    assert not [1 for t, cid, d in res["frames"] if cid == C.ID_SUP_CMD]
    assert codec.decode_sup_hb([d for t, cid, d in res["frames"] if cid == C.ID_SUP_HB][-1])["mode"] == 0
    assert res["telemetry"][-1]["context"]["auto_recovery"] is False


def test_reset_bench_restarts_the_target_and_rearms_without_false_alarms(exe):
    res = SIL.run_sil([], 15.0, seed=1, exe=exe, commands=[(5.0, {"type": "cmd", "cmd": "reset_bench"})])
    assert [lvl for t, pin, lvl in res["pins"] if pin == SIL.EN_RELAY_PIN] == [1, 0]
    assert sum("supervision ARMED" in d for d in res["debug"]) == 2
    assert not [e for e in res["events"] if e["kind"] == "fault_detected"]


def test_unknown_lines_are_reported_not_fatal(exe):
    gw = SIL.Gateway(exe)
    try:
        gw.sync()
        gw.serial('{"type":"cmd","cmd":"self_destruct"}')
        gw.serial("hello")
        gw.send("T 500000")
        frames, pins, msgs, debug, bad = SIL.parse_output(gw.sync())
    finally:
        gw.close()
    assert any("unknown command" in d for d in debug) and any("ignored line" in d for d in debug)


# ----- replay mode through the gateway firmware ----------------------------------------------------
@pytest.mark.parametrize("name", ["flood", "drift", "faulty_fw", "hang_persistent"])
def test_replay_through_the_gateway_matches_python(exe, model, name):
    lines = T.record_named(name, seed=2, detector=model)
    gw = SIL.Gateway(exe)
    try:
        gw.sync()                                    # boot output
        gw.serial(json.dumps({"type": "cmd", "cmd": "replay", "on": True}))
        for ln in lines:
            gw.serial(ln)
        gw.send("T 2000000")
        frames, pins, msgs, debug, bad = SIL.parse_output(gw.sync())
    finally:
        gw.close()
    assert not bad
    rep = CMP.compare(T.python_reference(lines, detector=model), msgs)
    assert rep["ok"], {k: rep[k] for k in ("mismatches", "event_context", "max_diff")}
    assert rep["steps_compared"] == rep["steps_reference"]
    assert any(e["kind"] in ("action_taken", "sensor_flagged") for e in msgs if e["type"] == "event")
    # the policy decided, but nothing reached the bus or the EN relay (the status LEDs may change)
    assert frames == [] and not [p for p in pins if p[1] == SIL.EN_RELAY_PIN]
    assert any("replay mode ON" in d for d in debug)


# ----- single-IMU bench mode (REST_REFERENCE 1) against a still vehicle ------------------------------
# The real bench: one MPU-6050 on the target, no reference IMU on the gateway, nothing moves. The
# gateway learns the target's resting gyro_z as the reference and recovers injected faults itself.
STILL = {"motion_amp_cdps": 0.0}
AUTO_OFF = {"type": "cmd", "cmd": "auto_recovery", "on": False}
AUTO_ON = {"type": "cmd", "cmd": "auto_recovery", "on": True}
RESET = {"type": "cmd", "cmd": "reset_bench"}


@pytest.fixture(scope="module")
def bench_exe():
    return SIL.build_gateway(model_path=MODEL_PATH, bench=True)


def bench(exe, scenario, duration, commands=()):
    res = SIL.run_sil(scenario, duration, seed=1, exe=exe, sim_params=STILL, commands=commands)
    assert not res["invalid"], res["invalid"][:3]
    return res


def tel_between(res, t0_s, t1_s):
    return [m for m in res["telemetry"] if t0_s * 1000 <= m["t_ms"] < t1_s * 1000]


def settled(res, t0_s):
    """Every telemetry line from t0_s on is NORMAL with full trust and a negative anomaly score."""
    tail = tel_between(res, t0_s, 1e9)
    return tail and all(m["severity"] == "NORMAL" and m["sensor"]["trust"] == 1.0
                        and m["ml"]["anomaly_score"] < 0 for m in tail)


def test_bench_idle_learns_the_resting_reference_and_stays_normal(bench_exe):
    res = bench(bench_exe, [], 30.0)
    assert any("resting reference learned" in d for d in res["debug"])
    assert not [e for e in res["events"] if e["kind"] == "fault_detected"]
    assert not [p for p in res["pins"] if p[1] == SIL.EN_RELAY_PIN]                  # no relay clicks
    assert settled(res, 3.0)


def test_bench_test_burst_is_expected_traffic(bench_exe):
    res = bench(bench_exe, [(10.0, "test_burst", {"duration_s": 2.0})], 20.0)
    assert events_of(res["events"]) == [("test_burst_started", "2 s"), ("test_burst_ended", "")]
    assert all(m["severity"] == "NORMAL" for m in res["telemetry"])


def test_bench_flood_is_isolated_then_restored_to_normal(bench_exe):
    res = bench(bench_exe, [(10.0, "flood", {"duration_s": 5.0})], 40.0)
    kinds = events_of(res["events"])
    assert ("fault_detected", "flood") in kinds and ("action_taken", "isolate") in kinds
    assert ("node_restored", "relay on, hard reset") in kinds
    assert settled(res, 30.0)


def test_bench_hang_restart_ladder_pulses_en_and_returns_to_normal(bench_exe):
    res = bench(bench_exe, [(10.0, "hang", {})], 30.0)
    kinds = events_of(res["events"])
    assert ("fault_detected", "heartbeat_missed") in kinds and ("action_taken", "hard_reset") in kinds
    assert ("verify_ok", "restart") in kinds and ("escalate", "restart->isolate") not in kinds
    assert [lvl for t, pin, lvl in res["pins"] if pin == SIL.EN_RELAY_PIN] == [1, 0]
    assert any("re-learning (target rebooted)" in d for d in res["debug"])
    assert settled(res, 20.0)


def test_bench_drift_with_auto_recovery_restarts_the_target_and_rearms(bench_exe):
    res = bench(bench_exe, [(10.0, "drift", {"slope": 50.0})], 30.0)
    kinds = events_of(res["events"])
    assert ("fault_detected", "sensor_drift_warn") in kinds and ("sensor_flagged", "trust=0") in kinds
    assert ("action_taken", "soft_reset (sensor drift)") in kinds and ("node_restored", "rearmed") in kinds
    soft = [f for f in res["frames"] if f[1] == C.ID_SUP_CMD and codec.decode_sup_cmd(f[2])["cmd_code"] == C.CMD_SOFT_RESET]
    assert len(soft) == 1
    assert settled(res, 20.0)


def test_bench_drift_without_auto_recovery_stays_latched_until_reset_bench(bench_exe):
    res = bench(bench_exe, [(10.0, "drift", {"slope": 50.0})], 40.0, commands=[(1.0, AUTO_OFF), (30.0, RESET)])
    latched = tel_between(res, 12.0, 30.0)
    assert latched and all(m["severity"] == "MEDIUM" and m["sensor"]["trust"] == 0.0 for m in latched)
    assert not [e for e in res["events"] if e["kind"] == "action_taken"]              # nothing acted
    assert ("node_restored", "rearmed") in events_of(res["events"])
    assert settled(res, 33.0)                                                          # within 3 s


def test_bench_drift_latched_recovers_when_auto_recovery_is_turned_on(bench_exe):
    res = bench(bench_exe, [(10.0, "drift", {"slope": 50.0})], 40.0, commands=[(1.0, AUTO_OFF), (25.0, AUTO_ON)])
    assert all(m["severity"] == "MEDIUM" for m in tel_between(res, 12.0, 25.0))
    assert ("action_taken", "soft_reset (sensor drift)") in events_of(res["events"])
    assert settled(res, 30.0)


def test_bench_reference_is_never_learned_from_a_drift_ramp(bench_exe):
    """Drift already running when supervision starts: the ramp is rejected, the earliest reading
    becomes the reference, and the drift is still detected and recovered."""
    res = bench(bench_exe, [(0.3, "drift", {"slope": 50.0})], 30.0)
    assert any("not at rest" in d for d in res["debug"])
    assert ("action_taken", "soft_reset (sensor drift)") in events_of(res["events"])
    assert settled(res, 20.0)


# ----- faulty firmware deploy on hardware (backend POST /api/firmware/deploy, emulated OTA) -------
DEPLOY = {"type": "cmd", "cmd": "fw_deploy", "node": 1}
SLOW_BOOT = dict(STILL, boot_time_s=1.4)            # the bench target needs ~1.4 s to boot


def node_of(m):
    n = m["nodes"][0]
    return n["state"], n["bank"], n["fw"], n["ota_state"]


@pytest.mark.parametrize("params", [STILL, SLOW_BOOT], ids=["sim_boot", "bench_boot"])
def test_bench_faulty_firmware_is_rolled_back_over_can_and_settles_normal(bench_exe, params):
    """The backend sends fw_deploy to the gateway, then OTA FAULTY to the target (simulated here):
    the canary on bank B is rolled back with FW_ROLLBACK on 0x010, back to bank A 1.0.0, NORMAL."""
    res = SIL.run_sil([(10.0, "faulty_fw", {})], 35.0, seed=1, exe=bench_exe, sim_params=params,
                      commands=[(9.9, DEPLOY)])
    assert not res["invalid"], res["invalid"][:3]
    kinds = events_of(res["events"])
    assert kinds[0] == ("fw_deploy_started", "canary")
    for ev in [("fault_detected", "canary_unhealthy"), ("action_taken", "fw_rollback"),
               ("fw_rollback", "FW_ROLLBACK sent"), ("verify_ok", "fw_rollback")]:
        assert ev in kinds
    assert not [k for k in kinds if k[0] in ("escalate", "verify_failed")]
    t_rb = next(e["t_ms"] for e in res["events"] if e["kind"] == "fw_rollback") / 1000.0
    assert 12.0 <= t_rb <= 16.0                       # after the 3 s deploy grace
    rb = [f for f in res["frames"] if f[1] == C.ID_SUP_CMD
          and codec.decode_sup_cmd(f[2])["cmd_code"] == C.CMD_FW_ROLLBACK]
    assert len(rb) == 1
    assert any(node_of(m)[:3] == ("CANARY", "B", "1.1.1") for m in tel_between(res, 10.0, t_rb))
    tail = tel_between(res, 25.0, 1e9)
    assert tail and all(node_of(m) == ("RUN", "A", "1.0.0", "VALID") for m in tail)
    assert settled(res, 25.0)


def test_bench_faulty_firmware_without_auto_recovery_is_detected_but_kept(bench_exe):
    res = SIL.run_sil([(10.0, "faulty_fw", {})], 25.0, seed=1, exe=bench_exe, sim_params=STILL,
                      commands=[(1.0, AUTO_OFF), (9.9, DEPLOY)])
    kinds = events_of(res["events"])
    assert ("fault_detected", "canary_unhealthy") in kinds and ("action_taken", "fw_rollback") not in kinds
    assert not [f for f in res["frames"] if f[1] == C.ID_SUP_CMD]
    last = res["telemetry"][-1]
    assert last["severity"] == "CRITICAL" and node_of(last)[:2] == ("CANARY", "B")
