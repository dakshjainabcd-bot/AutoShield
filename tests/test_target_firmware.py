"""Phase 5: the target ECU firmware (firmware/target/target.ino) on a LAPTOP.

target.ino is compiled unchanged against small stand-ins for the Arduino, SPI, autowp mcp2515,
Preferences and OTA libraries (firmware/tests/host/mock/) and run in simulated time. Every frame
it sends is decoded with the PYTHON contract code (core/can_codec.py), and its commands are
the ones the backend sends (backend/bridge_serial.py). This proves the sketch compiles as C++
and follows the contract. It proves nothing about the real MCP2515, the wiring or real timing:
that still needs the board (Check on your machine).

Skipped when no C++ compiler is available (pip install ziglang).
"""
import importlib.util
from pathlib import Path

import numpy as np
import pytest

from backend.bridge_serial import harness_command
from core import can_codec as codec
from core import catalogue as C
from sim import trace as T

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("compare", ROOT / "tools" / "compare.py")
CMP = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CMP)

HOST = ROOT / "firmware" / "tests" / "host"
pytestmark = pytest.mark.skipif(CMP.find_compiler() is None, reason="no C++ compiler (pip install ziglang)")


@pytest.fixture(scope="module")
def exe():
    deps = list((HOST / "mock").glob("*.h")) + [ROOT / "firmware" / "target" / "target.ino"]
    return CMP.build_cpp(HOST / "target_host.cpp", "target_host", [HOST / "mock"], deps, std="c++17")


class Run:
    """Output of one simulated session."""

    def __init__(self, text):
        self.frames, self.lines, self.marks, self.meta = [], [], [], {}
        for ln in text.splitlines():
            kind, _, rest = ln.partition(",")
            if kind == "F":
                t, cid, dlc, data = rest.split(",")
                self.frames.append((int(t), int(cid, 16), int(dlc), bytes.fromhex(data)))
            elif kind == "L":
                t, _, msg = rest.partition(",")
                self.lines.append((int(t), msg))
            elif kind == "X":
                t, what = rest.split(",")
                self.marks.append((int(t), what))
            elif kind == "M":
                self.meta = dict(kv.split("=") for kv in rest.split(",") if kv) | \
                    dict(kv.split("=") for kv in ln[2:].split(","))

    def of(self, can_id, t0_ms=0, t1_ms=10 ** 9):
        return [f for f in self.frames if f[1] == can_id and t0_ms * 1000 <= f[0] < t1_ms * 1000]

    def said(self, text):
        return [m for _, m in self.lines if text in m]


def run(exe, script):
    import subprocess
    r = subprocess.run([str(exe)], input="\n".join(script) + "\n", capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    return Run(r.stdout)


def sup_cmd(name, arg=0, target=1):
    return "C " + codec.encode_sup_cmd(target, C.CMD_CODES[name], arg).hex()


def gaps_ms(frames):
    return np.diff([f[0] for f in frames]) / 1000.0


# ----- normal operation -------------------------------------------------------------------------
def test_healthy_traffic_follows_the_catalogue(exe):
    r = run(exe, ["T 10200"])
    hb, imu, fw = r.of(C.ID_NODE_HB), r.of(C.ID_NODE_IMU), r.of(C.ID_NODE_FWINFO)
    assert 99 <= len(hb) <= 101 and 495 <= len(imu) <= 505 and 10 <= len(fw) <= 12
    assert np.allclose(gaps_ms(hb), 100.0, atol=1.0)
    assert np.allclose(gaps_ms(imu), 20.0, atol=1.0)
    assert np.allclose(gaps_ms(fw), 1000.0, atol=1.0)
    assert r.frames[0][1] == C.ID_NODE_FWINFO               # firmware info is sent at boot
    assert all(f[2] == 8 and len(f[3]) == 8 for f in r.frames)
    counters = [codec.decode_hb(f[3])["counter"] for f in hb]
    assert all((b - a) % 256 == 1 for a, b in zip(counters, counters[1:]))
    for f in hb:
        d = codec.decode_hb(f[3])
        assert d["node_id"] == 1 and d["state_code"] == C.NODE_STATE_CODES["RUN"] and d["bank"] == 0
        assert abs(d["uptime_ms"] - f[0] / 1000) < 5
    info = codec.decode_fwinfo(fw[0][3])
    assert info["version"] == (1, 0, 0) and info["build_id"] == 1
    for f in imu:
        d = codec.decode_imu(f[3])
        assert d["az_mg"] == 1000 and abs(d["gz_cdps"]) <= 8 and d["ax_mg"] == d["ay_mg"] == 0


def test_pins_crystal_and_serial_hygiene(exe):
    r = run(exe, ["T 500", "S STATUS", "S bogus", "T 700"])
    m = r.meta
    assert (m["spi_sck"], m["spi_miso"], m["spi_mosi"], m["spi_cs"]) == ("18", "19", "23", "5")
    assert m["crystal"] == "2" and m["spi_hz"] == "500000"      # MCP_8MHZ, 500 kHz SPI
    assert m["led_a"] == "1" and m["led_b"] == "0"
    assert len(r.said("# STATUS")) == 3 and r.said("unknown command 'bogus'")
    assert all(msg.startswith("#") for _, msg in r.lines)      # never mistaken for JSON data


def test_the_python_supervisor_accepts_the_target_traffic(exe):
    """Target frames + a gateway heartbeat, through the Python reference (rules only):
    nothing may be flagged on healthy traffic."""
    r = run(exe, ["T 20000"])
    lines = [T.frame_line(t, cid, dlc, data) for t, cid, dlc, data in r.frames]
    lines += [T.frame_line(k * 100000 + 50, C.ID_SUP_HB, 8, codec.encode_sup_hb(k, 0)) for k in range(200)]
    lines.sort(key=lambda ln: int(ln.split(",")[1]))
    out = T.python_reference(lines)
    assert not [e for e in out if e["type"] == "event"]
    tel = [m for m in out if m["type"] == "telemetry" and m["t_ms"] >= 2000]
    assert all(not m["monitors"]["flood"] and m["monitors"]["hb_age_ms"] < 150 for m in tel)


# ----- harness commands (exactly what the backend sends) -----------------------------------------
def test_inject_flood_then_it_stops(exe):
    r = run(exe, ["T 2000", "S " + harness_command("flood", 1000), "T 4000", "S STATUS", "T 4100"])
    spam = r.of(C.ID_SPAM)
    assert len(spam) > 2000                                  # as fast as the bus allows
    assert spam[0][0] >= 2_000_000 and spam[-1][0] <= 3_010_000
    assert r.said("# INJECT FLOOD 1000 ms") and r.said("# flood ended")
    assert int(r.said("tx_busy=")[0].split("tx_busy=")[1].split()[0]) > 0   # TX buffers were full
    # and the Python supervisor (rules only) flags it as a flood from this traffic
    lines = sorted((T.frame_line(t, c, d, x) for t, c, d, x in r.frames), key=lambda s: int(s.split(",")[1]))
    events = [e for e in T.python_reference(lines) if e["type"] == "event"]
    assert any(e["kind"] == "fault_detected" and e["detail"] == "flood" for e in events)


def test_inject_drift_grows_then_clear(exe):
    r = run(exe, ["T 1000", "S " + harness_command("drift", slope=100), "T 4000", "S CLEAR", "T 5000"])
    at = {f[0] // 1000: codec.decode_imu(f[3])["gz_cdps"] for f in r.of(C.ID_NODE_IMU)}
    near = lambda ms: at[min(at, key=lambda k: abs(k - ms))]
    assert abs(near(3000) - 200) <= 12 and abs(near(3900) - 290) <= 12   # +100 cdps per second
    assert abs(near(4900)) <= 8
    assert r.said("# INJECT DRIFT 100.00") and r.said("# CLEAR")


def test_inject_hang_then_en_reset(exe):
    r = run(exe, ["T 1000", "S " + harness_command("hang"), "T 3000", "R", "T 4000"])
    assert not [f for f in r.frames if 1_010_000 < f[0] < 3_000_000]       # silent while hung
    assert r.said("# HANG (injected)")
    after = [f for f in r.frames if f[0] >= 3_000_000]
    assert after and after[0][1] == C.ID_NODE_FWINFO                      # rebooted
    hb = [f for f in after if f[1] == C.ID_NODE_HB]
    assert codec.decode_hb(hb[0][3])["counter"] == 0 and codec.decode_hb(hb[0][3])["uptime_ms"] < 400


def test_persistent_hang_survives_resets_until_its_boots_are_used(exe):
    r = run(exe, ["T 500", "S INJECT HANG 2", "T 1000", "R", "T 1500", "R", "T 2000", "R", "T 3000"])
    hangs = [m for m in r.marks if m[1] == "hung"]
    assert len(hangs) == 3                                       # injected + 2 boots
    assert len(r.said("persistent, re-applied at boot")) == 2
    assert r.of(C.ID_NODE_HB, 2000, 3000)                        # the 3rd reset boots normally


def test_no_hang_is_stored_by_default(exe):
    r = run(exe, ["T 200", "S STATUS", "T 300"])
    assert r.said("hang_boots=0")


# ----- CAN commands from the gateway ------------------------------------------------------------
def test_soft_reset_reboots_and_other_nodes_are_ignored(exe):
    r = run(exe, ["T 1000", sup_cmd("SOFT_RESET", target=2), "T 1500", sup_cmd("SOFT_RESET"), "T 2500"])
    reboots = [t for t, w in r.marks if w == "reboot"]
    assert len(reboots) == 1 and 1_500_000 <= reboots[0] <= 1_700_000   # ~100 ms after the command
    assert r.said("SOFT_RESET")


def test_silence_and_resume(exe):
    r = run(exe, ["T 1000", sup_cmd("SILENCE"), "T 2000", sup_cmd("RESUME"), "T 3000"])
    assert not [f for f in r.frames if 1_010_000 < f[0] < 2_000_000]
    assert 9 <= len(r.of(C.ID_NODE_HB, 2000, 3000)) <= 11               # no backlog burst after RESUME


def test_safe_mode_sends_only_the_heartbeat(exe):
    r = run(exe, ["T 1000", sup_cmd("SAFE_MODE"), "T 2000"])
    late = [f for f in r.frames if f[0] > 1_010_000]
    assert late and all(f[1] == C.ID_NODE_HB for f in late)
    assert all(codec.decode_hb(f[3])["state_code"] == C.NODE_STATE_CODES["SAFE"] for f in late)


def test_test_burst_sends_0x1f0_for_the_given_time(exe):
    r = run(exe, ["T 1000", sup_cmd("TEST_BURST", 500), "T 2000"])
    burst = r.of(C.ID_TEST_BURST)
    assert 240 <= len(burst) <= 260                              # 500 frames/s for 0.5 s
    assert burst[0][0] >= 1_000_000 and burst[-1][0] <= 1_510_000


# ----- dual-bank OTA (Phase 7 behaviour, already wired) --------------------------------------------
def test_canary_image_reports_canary_and_commit_makes_it_valid(exe):
    r = run(exe, ["O 1 PENDING", "R", "T 1000", sup_cmd("FW_COMMIT"), "T 2500"])
    before = [f for f in r.of(C.ID_NODE_HB) if f[0] < 1_000_000]
    after = r.of(C.ID_NODE_HB, 1200, 2500)
    assert all(codec.decode_hb(f[3])["state_code"] == C.NODE_STATE_CODES["CANARY"] for f in before)
    assert all(codec.decode_hb(f[3])["bank"] == 1 for f in before + after)
    assert all(codec.decode_hb(f[3])["state_code"] == C.NODE_STATE_CODES["RUN"] for f in after)
    fw = [codec.decode_fwinfo(f[3])["ota_code"] for f in r.of(C.ID_NODE_FWINFO)]
    assert C.OTA_STATE_CODES["PENDING_VERIFY"] in fw and fw[-1] == C.OTA_STATE_CODES["VALID"]
    assert r.meta["marked_valid"] == "1" and r.meta["led_b"] == "1"


def test_rollback_returns_to_the_other_bank(exe):
    r = run(exe, ["O 1 PENDING", "R", "T 1000", sup_cmd("FW_ROLLBACK"), "T 2000"])
    assert r.meta["rollbacks"] == "1"
    after = r.of(C.ID_NODE_HB, 1100, 2000)
    assert after and all(codec.decode_hb(f[3])["bank"] == 0 for f in after)


def test_commit_and_rollback_are_ignored_on_a_normal_image(exe):
    r = run(exe, ["T 500", sup_cmd("FW_ROLLBACK"), sup_cmd("FW_COMMIT"), "T 1000"])
    assert r.meta["rollbacks"] == "0" and r.meta["marked_valid"] == "0"
    assert len(r.said("ignored (image is not pending verify)")) == 2


# ----- emulated dual-bank OTA (OTA FAULTY, the hardware "Deploy faulty firmware") ---------------
def reboots_ms(r):
    return [t / 1000.0 for t, what in r.marks if what == "reboot"]


def hb_after(r, t0_ms, t1_ms=10 ** 9):
    return [codec.decode_hb(f[3]) for f in r.of(C.ID_NODE_HB, t0_ms, t1_ms)]


def fw_after(r, t0_ms, t1_ms=10 ** 9):
    return [codec.decode_fwinfo(f[3]) for f in r.of(C.ID_NODE_FWINFO, t0_ms, t1_ms)]


def test_ota_faulty_reboots_into_bank_b_as_a_faulty_canary(exe):
    assert harness_command("faulty_fw") == "OTA FAULTY"
    r = run(exe, ["T 1000", "S " + harness_command("faulty_fw"), "T 7500"])
    (tr,) = reboots_ms(r)
    assert 1000 <= tr < 1100
    hb = hb_after(r, tr)
    assert hb and all(h["bank"] == 1 and h["state_code"] == C.NODE_STATE_CODES["CANARY"] for h in hb)
    fw = fw_after(r, tr)
    assert fw and all(f["version"] == (1, 1, 1) and f["build_id"] == 3 and
                      f["ota_code"] == C.OTA_STATE_CODES["PENDING_VERIFY"] for f in fw)
    assert all(codec.decode_hb(f[3])["bank"] == 0 for f in r.of(C.ID_NODE_HB, 0, tr))
    gaps = gaps_ms(r.of(C.ID_NODE_HB, tr))
    assert gaps.max() > 110 and gaps.min() < 90                  # erratic heartbeat timing
    bad = r.of(0x3A0)
    assert len(bad) >= 90 and bad[0][0] / 1000.0 >= tr + 3000     # bursts of an unknown ID
    assert r.meta["led_b"] == "1" and r.meta["rollbacks"] == "0"


def test_fw_rollback_on_the_emulated_canary_returns_to_bank_a(exe):
    r = run(exe, ["T 500", "S OTA FAULTY", "T 4500", sup_cmd("FW_ROLLBACK"), "T 6500"])
    deploy, back = reboots_ms(r)
    assert 4500 <= back < 4600 and r.said("FW_ROLLBACK (emulated OTA): rolling back to bank A")
    hb = hb_after(r, back)
    assert hb and all(h["bank"] == 0 and h["state_code"] == C.NODE_STATE_CODES["RUN"] for h in hb)
    fw = fw_after(r, back)
    assert fw and all(f["version"] == (1, 0, 0) and f["build_id"] == 1 for f in fw)
    assert r.of(0x3A0, deploy, 4500) and not r.of(0x3A0, back)
    assert np.allclose(gaps_ms(r.of(C.ID_NODE_HB, back)), 100.0, atol=1.0)
    assert r.meta["led_b"] == "0"


def test_a_reset_before_commit_rolls_the_emulated_canary_back(exe):
    """Bootloader rule, like the simulator: EN or soft reset while pending verify = rollback."""
    r = run(exe, ["T 500", "S OTA FAULTY", "T 2000", "R", "T 3000"])
    assert r.said("reset before FW_COMMIT, rolled back to bank A")
    assert all(h["bank"] == 0 for h in hb_after(r, 2000))
    assert all(f["version"] == (1, 0, 0) for f in fw_after(r, 2000))


def test_commit_keeps_bank_b_and_clear_restores_bank_a(exe):
    r = run(exe, ["T 500", "S OTA FAULTY", "T 2000", sup_cmd("FW_COMMIT"), "T 2500", "R", "T 3500",
                  "S CLEAR", "T 5000"])
    assert r.said("emulated bank B marked valid")
    committed = hb_after(r, 2100, 3500)
    assert committed and all(h["bank"] == 1 and h["state_code"] == C.NODE_STATE_CODES["RUN"]
                             for h in committed)            # survives a reset once committed
    assert all(h["bank"] == 0 for h in hb_after(r, 3600))   # CLEAR (Reset bench): factory image
    assert r.said("CLEAR: emulated bank B active")


def test_spi_dropout_is_reported_and_recovered(exe):
    """All MCP2515 reads return 0xFF when SPI drops out (seen on this bench): say so, re-init."""
    r = run(exe, ["T 500", "E FF", "T 900"])
    assert len(r.said("not answering on SPI (reads 0xFF)")) == 1       # rate-limited, not spammed
    assert int(r.meta["mcp_resets"]) >= 2


def test_bus_off_is_recovered(exe):
    r = run(exe, ["T 500", "E 20", "T 800"])
    assert r.said("bus-off detected") and int(r.meta["mcp_resets"]) >= 2


def test_real_mpu6050_i2c_readings_are_decoded_and_transmitted(exe):
    """When an MPU-6050 responds on I2C (0x68), target.ino calibrates gyro bias,
    reconnects within 5 s, and transmits the real IMU values instead of placeholders."""
    # Raw at rest with gyro bias = 131 LSB (1.0 deg/s = 100 cdps), ax=8192 (500 mg)
    r = run(exe, [
        "I 8192 -4096 16384 131",
        "T 6000",
        # Now rotate by +10 deg/s above bias: 131 + 1310 = 1441 LSB -> +1000 cdps
        "I 8192 -4096 16384 1441",
        "T 6500",
        "S STATUS",
        "T 6600",
    ])
    assert r.said("MPU6050 ready at 0x68")
    assert r.said("imu=MPU6050")
    late = [codec.decode_imu(f[3]) for f in r.of(C.ID_NODE_IMU, 6100, 6500)]
    assert late
    assert all(d["ax_mg"] == 500 and d["ay_mg"] == -250 and d["az_mg"] == 1000 for d in late)
    assert all(abs(d["gz_cdps"] - 1000) <= 5 for d in late)
