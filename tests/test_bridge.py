"""Phase 5: the serial bridge (roadmap step 5.6), tested with a FAKE serial port.

No board is needed. FakePort plays the USB cable: tests push lines the "gateway" sends
and read back what the backend wrote to it.
"""
import copy
import json
import queue
import threading
import time
from pathlib import Path

import pytest
import serial
from fastapi.testclient import TestClient

from backend import bridge_serial as B
from backend.main import create_app

ROOT = Path(__file__).resolve().parent.parent
TELEMETRY = json.loads((ROOT / "contracts" / "examples" / "telemetry.json").read_text())
EVENT = json.loads((ROOT / "contracts" / "examples" / "event.json").read_text())


# ----- a fake serial port -------------------------------------------------------------------
class FakePort:
    def __init__(self):
        self.incoming = queue.Queue()     # bytes the board "sends"
        self.written = []                 # lines the backend wrote
        self.available = True             # False = cable unplugged
        self.fail_reads = 0               # next N readline() calls raise (port vanished)
        self.opens = 0

    def send(self, text):
        self.incoming.put(text.encode() + b"\n")

    def written_lines(self):
        return [w.decode().rstrip("\n") for w in self.written]


class FakeSerial:
    def __init__(self, port, timeout):
        self.port, self.timeout = port, timeout
        self.closed = False

    def readline(self):
        if self.closed:
            raise serial.SerialException("port closed")
        if self.port.fail_reads > 0:
            self.port.fail_reads -= 1
            raise serial.SerialException("device disconnected")
        try:
            return self.port.incoming.get(timeout=self.timeout)
        except queue.Empty:
            return b""

    def write(self, data):
        if self.closed:
            raise serial.SerialException("port closed")
        self.port.written.append(data)
        return len(data)

    def close(self):
        self.closed = True


class FakeBench:
    def __init__(self, *names):
        self.ports = {n: FakePort() for n in names}

    def opener(self, name, baudrate, timeout):
        p = self.ports.get(name)
        if p is None or not p.available:
            raise serial.SerialException(f"could not open port {name}")
        p.opens += 1
        return FakeSerial(p, timeout)


def wait_until(cond, timeout=3.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.01)
    return False


def hw_telemetry(**changes):
    m = copy.deepcopy(TELEMETRY)
    m.update(changes)
    return m


# ----- validation ---------------------------------------------------------------------------
def test_contract_examples_are_valid():
    assert B.parse_line(json.dumps(TELEMETRY)) == ("msg", TELEMETRY)
    assert B.parse_line(json.dumps(EVENT)) == ("msg", EVENT)


@pytest.mark.parametrize("line", ["", "   ", "# debug: heap 123456", "#STATUS v1.0.0"])
def test_debug_and_blank_lines_are_ignored(line):
    assert B.parse_line(line) == ("ignore", None)


def test_unknown_extra_fields_are_allowed():
    m = hw_telemetry(extra_field=1)
    m["bus"]["something_new"] = True
    assert B.parse_line(json.dumps(m))[0] == "msg"


def _bad(path, value):
    m = hw_telemetry()
    node = m
    for key in path[:-1]:
        node = node[key]
    if value is KeyError:
        del node[path[-1]]
    else:
        node[path[-1]] = value
    return m


@pytest.mark.parametrize("msg", [
    _bad(["v"], 2),                            # unknown major version
    _bad(["mode"], "sim"),                     # serial data is always hardware
    _bad(["type"], "cmd"),
    _bad(["features"], [1, 2, 3, 4, 5]),       # must be 6 numbers
    _bad(["features"], [1, 2, 3, 4, 5, "x"]),
    _bad(["severity"], "SEVERE"),
    _bad(["bus", "fps"], "71"),
    _bad(["bus", "rx_overflow"], 1.5),
    _bad(["ml", "anomaly"], 1),                # bool, not a number
    _bad(["monitors", "drift_state"], "bad"),
    _bad(["nodes"], []),
    _bad(["nodes", 0, "state"], "HUNG"),        # simulator-only state, never on the wire
    _bad(["context"], KeyError),
    _bad(["action"], KeyError),
    _bad(["t_ms"], True),
])
def test_invalid_telemetry_is_a_parse_error(msg):
    kind, reason = B.parse_line(json.dumps(msg))
    assert kind == "error" and reason


def test_invalid_event_and_garbage_are_parse_errors():
    assert B.parse_line(json.dumps(dict(EVENT, kind="explode")))[0] == "error"
    assert B.parse_line(json.dumps(dict(EVENT, severity="LOUD")))[0] == "error"
    assert B.parse_line('{"type":"telemetry", "v":1')[0] == "error"       # cut-off line
    assert B.parse_line("Guru Meditation Error: Core 1 panic'ed")[0] == "error"
    assert B.parse_line("[1, 2, 3]")[0] == "error"


# ----- command formats ------------------------------------------------------------------------
def test_harness_commands_follow_the_contract():
    assert B.harness_command("flood", 3000) == "INJECT FLOOD 3000"
    assert B.harness_command("flood") == "INJECT FLOOD 5000"
    assert B.harness_command("hang") == "INJECT HANG"
    assert B.harness_command("drift", slope=25) == "INJECT DRIFT 25"
    assert B.harness_command("drift") == "INJECT DRIFT 50"
    assert B.harness_command("clear") == "CLEAR"
    assert B.harness_command("faulty_fw") == "OTA FAULTY"
    with pytest.raises(ValueError):
        B.harness_command("crashing_fw")


def test_gateway_commands_follow_the_contract():
    assert json.loads(B.gateway_command("test_burst", ms=2000)) == \
        {"type": "cmd", "cmd": "test_burst", "node": 1, "ms": 2000}
    assert json.loads(B.gateway_command("auto_recovery", on=False)) == \
        {"type": "cmd", "cmd": "auto_recovery", "on": False}
    assert json.loads(B.gateway_command("reset_bench")) == {"type": "cmd", "cmd": "reset_bench"}
    assert json.loads(B.gateway_command("fw_deploy")) == {"type": "cmd", "cmd": "fw_deploy", "node": 1}
    assert "\n" not in B.gateway_command("reset_bench")
    with pytest.raises(ValueError):
        B.gateway_command("self_destruct")


def test_list_ports_returns_plain_dicts():
    for p in B.list_ports():
        assert set(p) == {"device", "description", "hwid"}


# ----- the serial link --------------------------------------------------------------------------
def test_bridge_delivers_valid_messages_and_counts_the_rest():
    bench = FakeBench("COM7")
    got = []
    br = B.GatewayBridge("COM7", 115200, got.append, opener=bench.opener)
    br.start()
    try:
        p = bench.ports["COM7"]
        p.send("# booting")
        p.send(json.dumps(TELEMETRY))
        p.send("not json at all")
        p.send(json.dumps(EVENT))
        assert wait_until(lambda: len(got) == 2 and br.parse_errors == 1)
        assert [m["type"] for m in got] == ["telemetry", "event"]
        s = br.status()
        assert s["messages"] == 2 and s["parse_errors"] == 1 and s["ignored"] == 1
        assert s["debug_tail"] == ["# booting"] and "not valid JSON" in s["last_parse_error"]
    finally:
        br.stop()


def test_a_line_split_across_reads_is_joined():
    bench = FakeBench("COM7")
    got = []
    br = B.GatewayBridge("COM7", 115200, got.append, opener=bench.opener)
    br.start()
    try:
        text = json.dumps(TELEMETRY).encode()
        bench.ports["COM7"].incoming.put(text[:40])          # a read timeout mid-line
        time.sleep(0.3)
        bench.ports["COM7"].incoming.put(text[40:] + b"\n")
        assert wait_until(lambda: len(got) == 1)
        assert br.parse_errors == 0
    finally:
        br.stop()


def test_link_reconnects_after_the_port_disappears():
    bench = FakeBench("COM7")
    got = []
    br = B.GatewayBridge("COM7", 115200, got.append, opener=bench.opener)
    br.link.reconnect_s = 0.05
    br.start()
    try:
        p = bench.ports["COM7"]
        p.available = False          # unplugged: reads fail and reopening fails for a while
        p.fail_reads = 1
        assert wait_until(lambda: not br.link.connected)
        p.available = True           # plugged back in
        assert wait_until(lambda: br.link.connected)
        p.send(json.dumps(TELEMETRY))
        assert wait_until(lambda: len(got) == 1)
        assert br.link.reconnects >= 1
    finally:
        br.stop()


def test_wrong_port_fails_immediately_with_a_helpful_message():
    bench = FakeBench("COM7")
    br = B.GatewayBridge("COM99", 115200, lambda m: None, opener=bench.opener)
    with pytest.raises(B.SerialLinkError, match="Serial Monitor"):
        br.start()


def test_hardware_source_rejects_the_same_port_twice():
    with pytest.raises(ValueError):
        B.HardwareSource("COM7", "COM7", lambda m: None)


# ----- the API in hardware mode -----------------------------------------------------------------
@pytest.fixture
def bench():
    return FakeBench("COM7", "COM8")


@pytest.fixture
def client(tmp_path, bench):
    app = create_app(speed=50.0, db_path=str(tmp_path / "hw.db"), seed=1,
                     serial_opener=bench.opener)
    with TestClient(app) as c:
        yield c


def go_hw(client, target="COM8"):
    body = {"source": "hw", "gateway_port": "COM7"}
    if target:
        body["target_port"] = target
    r = client.post("/api/mode", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_mode_starts_in_simulation(client):
    s = client.get("/api/mode").json()
    assert s["mode"] == "sim" and s["hw"] is None
    assert isinstance(client.get("/api/ports").json(), list)


def test_mode_validation(client):
    assert client.post("/api/mode", json={"source": "hw"}).status_code == 422
    assert client.post("/api/mode", json={"source": "usb"}).status_code == 422
    r = client.post("/api/mode", json={"source": "hw", "gateway_port": "COM7", "target_port": "COM7"})
    assert r.status_code == 422


def test_unknown_port_gives_409_and_stays_in_simulation(client):
    r = client.post("/api/mode", json={"source": "hw", "gateway_port": "COM42"})
    assert r.status_code == 409 and "COM42" in r.json()["detail"]
    assert client.get("/api/mode").json()["mode"] == "sim"


def test_hardware_telemetry_reaches_the_websocket_with_the_backend_run_id(client, bench):
    with client.websocket_connect("/ws") as ws:
        status = go_hw(client)
        assert status["mode"] == "hw" and status["hw"]["gateway"]["connected"]
        hw_run = client.get("/api/runs").json()[-1]
        assert hw_run["mode"] == "hw"
        bench.ports["COM7"].send(json.dumps(hw_telemetry(run_id=999, t_ms=5000)))
        seen = []
        for _ in range(500):
            m = ws.receive_json()
            seen.append(m)
            if m["type"] == "telemetry" and m["mode"] == "hw":
                break
        hw_msg = seen[-1]
        assert hw_msg["mode"] == "hw" and hw_msg["t_ms"] == 5000
        assert hw_msg["run_id"] == hw_run["id"]                 # backend owns run ids
        assert any(m["type"] == "event" and m["kind"] == "mode_change" and m["detail"] == "sim->hw"
                   for m in seen)
    assert client.get("/api/state").json()["mode"] == "hw"


def test_simulation_is_paused_in_hardware_mode(client, bench):
    go_hw(client)
    time.sleep(0.3)                                  # 0.3 s at 50x = 150 simulator steps
    assert client.get("/api/state").status_code == 404   # the simulator published nothing
    bench.ports["COM7"].send(json.dumps(hw_telemetry()))
    assert wait_until(lambda: client.get("/api/state").status_code == 200)
    time.sleep(0.3)                                  # the simulator would overwrite it at 50x
    assert client.get("/api/state").json()["mode"] == "hw"


def test_parse_errors_are_counted_in_the_mode_status(client, bench):
    go_hw(client)
    bench.ports["COM7"].send("{broken json")
    bench.ports["COM7"].send("# debug line")
    assert wait_until(lambda: client.get("/api/mode").json()["hw"]["gateway"]["parse_errors"] == 1)
    gw = client.get("/api/mode").json()["hw"]["gateway"]
    assert gw["ignored"] == 1 and gw["messages"] == 0


def test_inject_goes_to_the_target_harness_link(client, bench):
    go_hw(client)
    r = client.post("/api/inject", json={"fault": "flood", "duration_ms": 3000})
    assert r.status_code == 200 and r.json()["sent"] == "INJECT FLOOD 3000"
    client.post("/api/inject", json={"fault": "drift", "slope": 20})
    client.post("/api/inject", json={"fault": "hang"})
    # the first line is the harness status probe sent on connect ("s", protocol detection)
    assert bench.ports["COM8"].written_lines() == ["s", "INJECT FLOOD 3000", "INJECT DRIFT 20", "INJECT HANG"]
    assert bench.ports["COM7"].written == []          # nothing goes to the gateway


def test_deploy_faulty_firmware_on_hardware_tells_the_gateway_then_the_target(client, bench):
    """POST /api/firmware/deploy in hardware mode: the gateway gets fw_deploy first (deploy grace),
    then the target gets OTA FAULTY (emulated bank B canary). The gateway's policy rolls it back
    over CAN 0x010 (tests/test_gateway_firmware.py checks that part)."""
    go_hw(client)
    r = client.post("/api/firmware/deploy", json={"image": "faulty"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "image": "faulty", "sent": "OTA FAULTY",
                        "gateway_sent": '{"type":"cmd","cmd":"fw_deploy","node":1}'}
    assert bench.ports["COM8"].written_lines() == ["s", "OTA FAULTY"]
    assert [json.loads(x) for x in bench.ports["COM7"].written_lines()] == \
        [{"type": "cmd", "cmd": "fw_deploy", "node": 1}]
    # the dashboard's "Deploy faulty firmware" button posts /api/inject faulty_fw: same path
    r = client.post("/api/inject", json={"fault": "faulty_fw"})
    assert r.status_code == 200 and r.json()["sent"] == "OTA FAULTY"
    assert bench.ports["COM8"].written_lines()[-1] == "OTA FAULTY"
    assert len(bench.ports["COM7"].written_lines()) == 2


def test_deploy_on_hardware_is_refused_without_a_target_or_for_other_images(client, bench):
    go_hw(client, target=None)
    r = client.post("/api/firmware/deploy", json={"image": "faulty"})
    assert r.status_code == 409 and "target_port" in r.json()["detail"]
    assert bench.ports["COM7"].written == []          # the gateway was not told either
    go_hw(client)
    r = client.post("/api/firmware/deploy", json={"image": "good"})
    assert r.status_code == 409 and "Phase 7" in r.json()["detail"]
    assert client.post("/api/firmware/deploy", json={"image": "evil"}).status_code == 422


def test_inject_without_a_target_port_is_refused(client, bench):
    go_hw(client, target=None)
    r = client.post("/api/inject", json={"fault": "flood"})
    assert r.status_code == 409 and "target_port" in r.json()["detail"]


def test_control_commands_go_to_the_gateway(client, bench):
    go_hw(client)
    assert client.post("/api/control", json={"cmd": "auto_recovery", "on": False}).status_code == 200
    client.post("/api/control", json={"cmd": "test_burst", "ms": 1500})
    client.post("/api/control", json={"cmd": "reset_bench"})
    sent = [json.loads(x) for x in bench.ports["COM7"].written_lines()]
    assert sent == [{"type": "cmd", "cmd": "auto_recovery", "on": False},
                    {"type": "cmd", "cmd": "test_burst", "node": 1, "ms": 1500},
                    {"type": "cmd", "cmd": "reset_bench"}]
    assert client.post("/api/control", json={"cmd": "auto_recovery"}).status_code == 422


def test_hardware_events_are_stored_and_listed(client, bench):
    go_hw(client)
    bench.ports["COM7"].send(json.dumps(dict(EVENT, kind="fault_detected", detail="flood")))
    assert wait_until(lambda: any(e["kind"] == "fault_detected" and e["detail"] == "flood"
                                  for e in client.get("/api/events").json()))
    run_id = client.get("/api/runs").json()[-1]["id"]
    csv = client.get(f"/api/export.csv?run_id={run_id}&what=events").text
    assert "fault_detected" in csv and "mode_change" in csv


def test_reset_bench_clears_the_target_harness_then_resets_through_the_gateway(client, bench):
    go_hw(client)
    r = client.post("/api/control", json={"cmd": "reset_bench"}).json()
    assert r["ok"] and r["target_sent"] == "CLEAR"
    assert bench.ports["COM8"].written_lines()[-1] == "CLEAR"
    assert json.loads(bench.ports["COM7"].written_lines()[-1]) == {"type": "cmd", "cmd": "reset_bench"}


def test_switching_back_to_simulation_closes_the_ports_and_resumes(client, bench):
    go_hw(client)
    r = client.post("/api/mode", json={"source": "sim"})
    assert r.status_code == 200 and r.json()["mode"] == "sim" and r.json()["hw"] is None
    assert wait_until(lambda: client.get("/api/state").status_code == 200
                      and client.get("/api/state").json()["mode"] == "sim")
    # in simulation, inject drives the simulator again (no serial write)
    assert client.post("/api/inject", json={"fault": "flood"}).json()["params"] == {"duration_s": 5.0}
    assert bench.ports["COM8"].written == [b"s\n"]   # only the status probe sent on connect
    # a late line from the old gateway is not published as current data
    bench.ports["COM7"].send(json.dumps(hw_telemetry()))
    time.sleep(0.2)
    assert client.get("/api/state").json()["mode"] == "sim"


def test_dashboard_has_the_data_source_controls(client):
    html = client.get("/dashboard/").text
    for element_id in ("src-select", "src-gateway", "src-target", "src-apply", "src-refresh",
                       "src-parse", "parse-errors", "rx-overflow"):
        assert f'id="{element_id}"' in html
    assert '"/api/ports"' in html and '"/api/mode"' in html


def test_switching_hw_to_hw_reopens_the_ports(client, bench):
    go_hw(client)
    go_hw(client)
    assert bench.ports["COM7"].opens == 2 and bench.ports["COM8"].opens == 2
    assert client.get("/api/mode").json()["hw"]["gateway"]["connected"]


def test_auditor_text_lines_convert_to_valid_contract_telemetry_and_events():
    bench = FakeBench("COM7")
    got = []
    br = B.GatewayBridge("COM7", 115200, got.append, opener=bench.opener)
    br.start()
    try:
        p = bench.ports["COM7"]
        p.send("=== SECUFOTA GATEWAY AUDITOR (ESP32-S3) ===")
        p.send("[OK] Gateway CAN Initialized (8 MHz, 500 kbps)")
        p.send("[WAIT] rx=10 stable=5/15")
        p.send("[ARMED] Stable telemetry confirmed - monitoring Canary B")
        p.send("[NOMINAL] dt=20ms | Ax=-125 | Gz=18 | Score=0.050")
        p.send("[NOMINAL] broken line")
        p.send(">> ROLLBACK TRIGGERED: F2: SENSOR DRIFT")
        p.send("[REARM] Gateway re-armed, waiting for clean frames...")
        assert wait_until(lambda: br.parse_errors == 1 and len(got) >= 8)
        for m in got:
            B.validate_message(m)
        nominal = [m for m in got if m["type"] == "telemetry" and m["sensor"]["gz_cdps"] == 1800][0]
        assert nominal["mode"] == "hw"
        assert nominal["bus"]["fps"] == 50.0
        assert nominal["monitors"]["hb_age_ms"] == 20
        assert nominal["sensor"]["ax_mg"] == -125
        assert nominal["ml"]["model"] == "auditor-3faults"
        kinds = [(m["kind"], m["detail"]) for m in got if m["type"] == "event"]
        assert ("canary_started", "armed") in kinds
        assert ("fault_detected", "sensor_drift_fault") in kinds
        assert ("action_taken", "fw_rollback") in kinds
        assert ("node_restored", "rearmed") in kinds
        assert br.status()["protocol"] == "auditor"
        assert br.status()["ignored"] == 2
    finally:
        br.stop()


def test_auditor_gateway_and_legacy_target_work_through_api_and_websocket(client, bench):
    with client.websocket_connect("/ws") as ws:
        go_hw(client)
        p_gw = bench.ports["COM7"]
        p_tg = bench.ports["COM8"]
        p_tg.send("=== AUTOSHIELD TARGET ECU (CANARY BANK B) ===")
        p_gw.send("[NOMINAL] dt=20ms | Ax=42 | Gz=-7 | Score=0.050")
        seen = []
        for _ in range(500):
            m = ws.receive_json()
            seen.append(m)
            if m["type"] == "telemetry" and m["mode"] == "hw":
                break
        tel = seen[-1]
        assert tel["sensor"]["gz_cdps"] == -700
        assert tel["bus"]["fps"] == 50.0
        assert wait_until(lambda: client.get("/api/mode").json()["hw"]["target"]["protocol"] == "legacy_char")
        assert client.post("/api/inject", json={"fault": "flood"}).json()["sent"] == "1"
        assert client.post("/api/inject", json={"fault": "drift"}).json()["sent"] == "2"
        assert client.post("/api/inject", json={"fault": "hang"}).json()["sent"] == "3"
        assert p_tg.written_lines() == ["s", "1", "2", "3"]          # "s": status probe on connect
        assert client.post("/api/control", json={"cmd": "reset_bench"}).json()["sent"] == "tr"
        assert p_gw.written_lines() == ["tr"]
        assert p_tg.written_lines()[-1] == "0"                     # reset bench also clears the target
        assert client.post("/api/control", json={"cmd": "auto_recovery", "on": False}).status_code == 503


def test_runs_start_in_hw_mode_records_hw_run(client, bench):
    go_hw(client)
    rid = client.post("/api/runs/start", json={"label": "healthy"}).json()["run_id"]
    runs = client.get("/api/runs").json()
    mine = [r for r in runs if r["id"] == rid][0]
    assert mine["mode"] == "hw" and mine["label"] == "healthy"
    bench.ports["COM7"].send(json.dumps(hw_telemetry(t_ms=4200)))
    assert wait_until(lambda: client.get("/api/state").status_code == 200)
    client.post("/api/runs/stop")
    csv = client.get(f"/api/export.csv?run_id={rid}").text
    assert "4200" in csv
