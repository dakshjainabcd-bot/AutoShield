"""Serial bridge between the real bench and the backend (roadmap step 5.6).

Two USB serial links, both 115200 baud by default (set AUTOSHIELD_BAUD to change it):

  gateway link  The ESP32-S3 gateway sends JSON lines (contracts/telemetry_schema.md).
                Each line is validated; good telemetry and events go into the same hub and
                database the simulator feeds. Lines starting with '#' are debug text and are
                ignored. Anything else is counted as a parse error (shown in Settings).
                Commands to the gateway are JSON lines: {"type":"cmd","cmd":...}.
  harness link  The target ECU's own USB serial (decision D6): fault injection commands
                as text lines, contracts/harness_commands.md (INJECT FLOOD <ms>, ...).

Each link reads in a background thread and reconnects by itself if the cable is pulled.
Only one program can hold a serial port: close the Arduino Serial Monitor first.
"""
import collections
import json
import math
import re
import threading
import time

import serial
from serial.tools import list_ports as _list_ports

from core.catalogue import SEVERITIES
from core.features import FEATURE_NAMES, bus_load_pct

SCHEMA_MAJOR = 1

EVENT_KINDS = {
    "fault_detected", "severity_change", "action_taken", "verify_ok", "verify_failed",
    "escalate", "node_isolated", "node_restored", "test_burst_started", "test_burst_ended",
    "sensor_flagged", "fw_deploy_started", "canary_started", "fw_commit", "fw_rollback",
    "mode_change",
}
NODE_STATES = {"BOOT", "RUN", "CANARY", "SAFE", "MISSING"}
DRIFT_STATES = {"ok", "warn", "fault"}

# Required fields of a telemetry message: name -> type check (sub-dicts are checked below).
_NUM = (int, float)
_TELEMETRY_GROUPS = {
    "bus": {"fps": _NUM, "load_pct": _NUM, "rx_overflow": int},
    "ml": {"anomaly_score": _NUM, "threshold": _NUM, "anomaly": bool, "model": str},
    "monitors": {"hb_age_ms": _NUM, "flood": bool, "drift_ewma": _NUM, "drift_state": str},
    "sensor": {"node": int, "gz_cdps": _NUM, "ref_gz_cdps": _NUM, "trust": _NUM},
    "context": {"test_burst": bool, "auto_recovery": bool},
}
_NODE_FIELDS = {"id": int, "state": str, "bank": str, "fw": str, "ota_state": str,
                "isolated": bool}


class MessageError(ValueError):
    """A line from the gateway does not follow the contract."""


class SerialLinkError(RuntimeError):
    """A serial port could not be opened or written."""


# ----- validation ---------------------------------------------------------------------------
def _is(value, types):
    # bool is a subclass of int in Python: a number field must not accept true/false
    if types is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if types is _NUM:
        return isinstance(value, _NUM) and not isinstance(value, bool) and math.isfinite(value)
    return isinstance(value, types)


def _check_fields(obj, spec, where):
    if not isinstance(obj, dict):
        raise MessageError(f"{where} must be an object")
    for key, types in spec.items():
        if key not in obj:
            raise MessageError(f"{where}.{key} is missing")
        if not _is(obj[key], types):
            raise MessageError(f"{where}.{key} has the wrong type")


def validate_message(msg):
    """Raise MessageError unless msg is a contract telemetry or event message.
    Unknown extra fields are allowed (contract rule 1)."""
    if not isinstance(msg, dict):
        raise MessageError("not a JSON object")
    kind = msg.get("type")
    if kind not in ("telemetry", "event"):
        raise MessageError(f"unknown message type {kind!r}")
    v = msg.get("v")
    if not _is(v, _NUM) or int(v) != SCHEMA_MAJOR:
        raise MessageError(f"unsupported schema version {v!r}")
    _check_fields(msg, {"t_ms": _NUM, "run_id": int}, "message")
    if kind == "telemetry":
        if msg.get("mode") != "hw":
            raise MessageError("telemetry over serial must have mode 'hw'")
        feats = msg.get("features")
        if not isinstance(feats, list) or len(feats) != len(FEATURE_NAMES) \
                or not all(_is(x, _NUM) for x in feats):
            raise MessageError(f"features must be {len(FEATURE_NAMES)} numbers")
        for group, spec in _TELEMETRY_GROUPS.items():
            _check_fields(msg.get(group), spec, group)
        if msg["monitors"]["drift_state"] not in DRIFT_STATES:
            raise MessageError("monitors.drift_state is not ok/warn/fault")
        nodes = msg.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            raise MessageError("nodes must be a non-empty list")
        for i, node in enumerate(nodes):
            _check_fields(node, _NODE_FIELDS, f"nodes[{i}]")
            if node["state"] not in NODE_STATES:
                raise MessageError(f"nodes[{i}].state {node['state']!r} is not a contract state")
        if msg.get("severity") not in SEVERITIES:
            raise MessageError(f"severity {msg.get('severity')!r} is not a contract severity")
        if "action" not in msg or not (msg["action"] is None or isinstance(msg["action"], str)):
            raise MessageError("action must be a string or null")
    elif kind == "event":
        _check_fields(msg, {"node": int, "severity": str, "detail": str}, "event")
        if msg.get("kind") not in EVENT_KINDS:
            raise MessageError(f"unknown event kind {msg.get('kind')!r}")
        if msg["severity"] not in SEVERITIES:
            raise MessageError(f"severity {msg['severity']!r} is not a contract severity")
    else:
        raise MessageError(f"unknown message type {kind!r}")


def parse_line(line):
    """One line from the gateway. Returns ('ignore', None) for blank and '#' debug lines,
    ('msg', dict) for a valid message, ('error', reason) otherwise."""
    line = line.strip()
    if not line or line.startswith("#"):
        return "ignore", None
    try:
        msg = json.loads(line)
    except ValueError:
        return "error", "not valid JSON"
    try:
        validate_message(msg)
    except MessageError as e:
        return "error", str(e)
    return "msg", msg


# ----- commands ------------------------------------------------------------------------------
def harness_command(fault, duration_ms=None, slope=None):
    """Text line for the target's harness link (contracts/harness_commands.md)."""
    if fault == "flood":
        return f"INJECT FLOOD {int(duration_ms or 5000)}"
    if fault == "hang":
        return "INJECT HANG"
    if fault == "drift":
        s = 50.0 if slope is None else float(slope)
        return f"INJECT DRIFT {s:g}"
    if fault == "clear":
        return "CLEAR"
    if fault == "faulty_fw":
        return "OTA FAULTY"            # emulated dual-bank deploy (firmware/target/target.ino)
    raise ValueError(f"no harness command for {fault!r}")


def gateway_command(cmd, **kw):
    """JSON line for the gateway (contracts/telemetry_schema.md, 'Commands from the laptop')."""
    if cmd == "test_burst":
        body = {"type": "cmd", "cmd": "test_burst", "node": int(kw.get("node", 1)),
                "ms": int(kw.get("ms") or 2000)}
    elif cmd == "auto_recovery":
        body = {"type": "cmd", "cmd": "auto_recovery", "on": bool(kw["on"])}
    elif cmd in ("reset_bench",):
        body = {"type": "cmd", "cmd": cmd}
    elif cmd == "fw_deploy":
        body = {"type": "cmd", "cmd": "fw_deploy", "node": int(kw.get("node", 1))}
    elif cmd == "replay":
        body = {"type": "cmd", "cmd": "replay", "on": bool(kw["on"])}
    else:
        raise ValueError(f"unknown gateway command {cmd!r}")
    return json.dumps(body, separators=(",", ":"))


# ----- ports ---------------------------------------------------------------------------------
def list_ports():
    """Serial ports found on this computer."""
    return [{"device": p.device, "description": p.description or "", "hwid": p.hwid or ""}
            for p in sorted(_list_ports.comports(), key=lambda p: p.device)]


def default_opener(port, baudrate, timeout):
    """Open a port WITHOUT asserting DTR/RTS: on ESP32 boards those lines drive EN and BOOT
    through the auto-reset circuit, so asserting them could reset the board or hold it in
    the bootloader. Check on your machine: opening the port must not reboot the board."""
    s = serial.serial_for_url(port, baudrate=baudrate, timeout=timeout, do_not_open=True)
    s.dtr = False
    s.rts = False
    s.open()
    return s


# ----- one serial link ---------------------------------------------------------------------
class SerialLink:
    """Reads text lines in a background thread and reconnects when the port disappears."""

    def __init__(self, port, baudrate, on_line, opener=None, name="serial",
                 read_timeout_s=0.2, reconnect_s=1.0):
        self.port, self.baudrate, self.name = port, baudrate, name
        self.on_line = on_line
        self.opener = opener or default_opener
        self.read_timeout_s, self.reconnect_s = read_timeout_s, reconnect_s
        self._ser = None
        self._stop = threading.Event()
        self._io_lock = threading.Lock()
        self._thread = None
        self.lines = 0
        self.reconnects = 0
        self.last_error = None

    @property
    def connected(self):
        return self._ser is not None

    def _open(self):
        self._ser = self.opener(self.port, self.baudrate, self.read_timeout_s)

    def start(self):
        """Opens the port now (so a wrong port fails immediately), then starts reading."""
        try:
            self._open()
        except Exception as e:
            raise SerialLinkError(
                f"cannot open {self.name} port {self.port}: {e}. Is the board plugged in, and is "
                "the Arduino Serial Monitor (or another program) closed?") from e
        self._thread = threading.Thread(target=self._run, name=f"bridge-{self.name}", daemon=True)
        self._thread.start()

    def _drop(self, err):
        self.last_error = f"{type(err).__name__}: {err}"
        ser, self._ser = self._ser, None
        try:
            if ser is not None:
                ser.close()
        except Exception:
            pass

    def _run(self):
        buf = b""
        while not self._stop.is_set():
            if self._ser is None:
                try:
                    self._open()
                    self.reconnects += 1
                    buf = b""
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {e}"
                    self._stop.wait(self.reconnect_s)
                continue
            try:
                chunk = self._ser.readline()
            except Exception as e:          # cable pulled, board reset, port closed by stop()
                if not self._stop.is_set():
                    self._drop(e)
                continue
            if not chunk:
                continue
            buf += chunk
            if not buf.endswith(b"\n"):     # timeout in the middle of a line: keep the part
                if len(buf) > 4096:         # never grow forever on a stream with no newlines
                    self._deliver(buf)
                    buf = b""
                continue
            self._deliver(buf)
            buf = b""

    def _deliver(self, raw):
        line = raw.decode("utf-8", errors="replace").strip()
        if line:
            self.lines += 1
            try:
                self.on_line(line)
            except Exception as e:          # a bug in the consumer must not kill the reader
                self.last_error = f"consumer: {type(e).__name__}: {e}"

    def write_line(self, text):
        ser = self._ser
        if ser is None:
            raise SerialLinkError(f"{self.name} port {self.port} is not connected")
        try:
            with self._io_lock:
                ser.write((text.rstrip("\n") + "\n").encode("utf-8"))
        except Exception as e:
            self._drop(e)
            raise SerialLinkError(f"writing to {self.name} port {self.port} failed: {e}") from e

    def stop(self):
        self._stop.set()
        self._drop(RuntimeError("stopped"))
        self.last_error = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def status(self):
        return {"port": self.port, "connected": self.connected, "lines": self.lines,
                "reconnects": self.reconnects, "last_error": self.last_error}


# ----- auditor text protocol adapter (gateway_auditor_3faults.ino.ino) ----------------------
_AUDITOR_NOMINAL_RE = re.compile(
    r"^\[NOMINAL\]\s+dt=(-?\d+)ms\s+\|\s+Ax=(-?\d+)\s+\|\s+Gz=(-?\d+)\s+\|\s+Score=([0-9]+(?:\.[0-9]+)?)$"
)
_AUDITOR_WAIT_RE = re.compile(r"^\[WAIT\]\s+rx=(\d+)\s+stable=(\d+)/(\d+)$")
_AUDITOR_ARMED_RE = re.compile(r"^\[ARMED\]\s+(.+)$")
_AUDITOR_ROLLBACK_RE = re.compile(r"^>>\s+ROLLBACK TRIGGERED:\s+(.+)$")
_AUDITOR_SCORE_RE = re.compile(r"^>>\s+Anomaly Score:\s+([0-9]+(?:\.[0-9]+)?)\b")
_AUDITOR_REARM_RE = re.compile(r"^\[REARM\]\s+(.+)$")
_AUDITOR_DEBUG_PREFIXES = (
    "=== SECUFOTA",
    "[OK]",
    "[WARN]",
    "[RETRY",
    "[ERROR]",
    "[DIAG]",
    "[EVT]",
    "[ROLLBACK]",
    "[TEST]",
    "Waiting for stable Target telemetry",
    "Type 'r' here",
    "****",
)


class AuditorTextAdapter:
    """Translates text lines emitted by gateway_auditor_3faults.ino.ino into valid
    contract v1 telemetry and event dicts so hardware data reaches the Hub/dashboard."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._t0 = clock()
        self._last_rx = None
        self._last_rx_t = None
        self.armed = False
        self.bank = "B"
        self.ota_state = "PENDING_VERIFY"
        self.last_gz_cdps = 0
        self.last_ax_mg = 0
        self.last_dt_ms = 20
        self.last_score = 0.05

    def _t_ms(self):
        return max(0, int(round((self._clock() - self._t0) * 1000)))

    def _make_telemetry(self, t_ms, *, fps, hb_age_ms, score, node_state, severity,
                        action=None, flood=False, drift_state="ok", trust=1.0):
        return {
            "type": "telemetry",
            "v": SCHEMA_MAJOR,
            "mode": "hw",
            "t_ms": t_ms,
            "run_id": 0,
            "bus": {
                "fps": round(fps, 1),
                "load_pct": round(bus_load_pct(fps), 2),
                "rx_overflow": 0,
            },
            "features": [
                round(fps, 3), 1.0,
                float(hb_age_ms), 0.0,
                float(hb_age_ms), 0.0,
            ],
            "ml": {
                "anomaly_score": round(score, 4),
                "threshold": 0.5,
                "anomaly": bool(score > 0.5),
                "model": "auditor-3faults",
            },
            "monitors": {
                "hb_age_ms": int(max(0, hb_age_ms)),
                "flood": bool(flood),
                "drift_ewma": 0.0,
                "drift_state": drift_state,
            },
            "nodes": [{
                "id": 1,
                "state": node_state,
                "bank": self.bank,
                "fw": "1.0.0",
                "ota_state": self.ota_state,
                "isolated": False,
            }],
            "sensor": {
                "node": 1,
                "gz_cdps": int(self.last_gz_cdps),
                "ref_gz_cdps": 0,
                "trust": round(trust, 3),
                "ax_mg": int(self.last_ax_mg),
            },
            "context": {"test_burst": False, "auto_recovery": True},
            "severity": severity,
            "action": action,
        }

    def _make_event(self, t_ms, kind, severity, detail):
        return {
            "type": "event",
            "v": SCHEMA_MAJOR,
            "t_ms": t_ms,
            "run_id": 0,
            "kind": kind,
            "node": 1,
            "severity": severity,
            "detail": detail,
        }

    def feed(self, line):
        """Return ('msgs', [dict, ...]), ('ignore', None), or ('unrecognized', None)."""
        m = _AUDITOR_NOMINAL_RE.match(line)
        if m:
            dt_ms = max(0, int(m.group(1)))
            ax_mg = int(m.group(2))
            gz_dps = int(m.group(3))
            score = float(m.group(4))
            if not math.isfinite(score):
                return "unrecognized", None
            self.last_dt_ms = dt_ms
            self.last_ax_mg = ax_mg
            self.last_gz_cdps = gz_dps * 100
            self.last_score = score
            self.armed = True
            fps = (1000.0 / dt_ms) if dt_ms > 0 else 0.0
            severity = "LOW" if score > 0.5 else "NORMAL"
            tel = self._make_telemetry(
                self._t_ms(), fps=fps, hb_age_ms=dt_ms, score=score,
                node_state="CANARY", severity=severity,
            )
            return "msgs", [tel]

        m = _AUDITOR_WAIT_RE.match(line)
        if m:
            rx = int(m.group(1))
            now = self._clock()
            fps = 0.0
            if self._last_rx is not None and self._last_rx_t is not None and now > self._last_rx_t:
                fps = max(0.0, (rx - self._last_rx) / (now - self._last_rx_t))
            self._last_rx, self._last_rx_t = rx, now
            tel = self._make_telemetry(
                self._t_ms(), fps=fps, hb_age_ms=0, score=self.last_score,
                node_state="BOOT", severity="NORMAL",
            )
            return "msgs", [tel]

        m = _AUDITOR_ARMED_RE.match(line)
        if m:
            self.armed = True
            self.bank = "B"
            self.ota_state = "PENDING_VERIFY"
            return "msgs", [self._make_event(self._t_ms(), "canary_started", "NORMAL", "armed")]

        m = _AUDITOR_ROLLBACK_RE.match(line)
        if m:
            reason = m.group(1).strip()
            t_ms = self._t_ms()
            if "F1" in reason:
                detail, sev, flood, drift_st, trust, node_st, score = (
                    "flood", "HIGH", True, "ok", 1.0, "CANARY", max(self.last_score, 0.7)
                )
            elif "F2" in reason:
                detail, sev, flood, drift_st, trust, node_st, score = (
                    "sensor_drift_fault", "HIGH", False, "fault", 0.0, "CANARY", 0.92
                )
            elif "F3" in reason:
                detail, sev, flood, drift_st, trust, node_st, score = (
                    "heartbeat_missed", "CRITICAL", False, "ok", 1.0, "MISSING", 0.99
                )
            else:
                detail, sev, flood, drift_st, trust, node_st, score = (
                    "svm_anomaly", "HIGH", False, "ok", 1.0, "CANARY", max(self.last_score, 0.8)
                )
            self.armed = False
            self.bank = "A"
            self.ota_state = "INVALID"
            self.last_score = score
            evs = [
                self._make_event(t_ms, "fault_detected", sev, detail),
                self._make_event(t_ms, "action_taken", sev, "fw_rollback"),
                self._make_event(t_ms, "fw_rollback", sev, "bank A"),
                self._make_telemetry(
                    t_ms, fps=0.0 if node_st == "MISSING" else (1000.0 / max(1, self.last_dt_ms)),
                    hb_age_ms=1000 if node_st == "MISSING" else self.last_dt_ms,
                    score=score, node_state=node_st, severity=sev, action="FW_ROLLBACK",
                    flood=flood, drift_state=drift_st, trust=trust,
                ),
            ]
            return "msgs", evs

        if _AUDITOR_REARM_RE.match(line):
            self.armed = False
            self.bank = "B"
            self.ota_state = "PENDING_VERIFY"
            self.last_score = 0.05
            return "msgs", [self._make_event(self._t_ms(), "node_restored", "NORMAL", "rearmed")]

        m = _AUDITOR_SCORE_RE.match(line)
        if m:
            score = float(m.group(1))
            if math.isfinite(score):
                self.last_score = score
            return "ignore", None

        if any(line.startswith(prefix) for prefix in _AUDITOR_DEBUG_PREFIXES):
            return "ignore", None

        return "unrecognized", None


# ----- the gateway bridge and the harness link ------------------------------------------------
class GatewayBridge:
    """Gateway link: validates every line and hands good messages to on_message."""

    def __init__(self, port, baudrate, on_message, opener=None, harness=None):
        self.on_message = on_message
        self.harness = harness
        self.messages = 0
        self.parse_errors = 0
        self.ignored = 0
        self.last_parse_error = None
        self.protocol = "json"
        self.debug_lines = collections.deque(maxlen=50)
        self._auditor = AuditorTextAdapter()
        self.link = SerialLink(port, baudrate, self._on_line, opener, name="gateway")

    def _on_line(self, line):
        kind, payload = parse_line(line)
        if kind == "msg":
            self.protocol = "json"
            self.messages += 1
            self.on_message(payload)
        elif kind == "ignore":
            self.ignored += 1
            if line.startswith("#"):
                self.debug_lines.append(line)
        else:
            auditor_kind, msgs = self._auditor.feed(line)
            if auditor_kind == "msgs":
                self.protocol = "auditor"
                if self.harness is not None:
                    self.harness.protocol = "legacy_char"
                for m in msgs:
                    self.messages += 1
                    self.on_message(m)
            elif auditor_kind == "ignore":
                self.protocol = "auditor"
                if self.harness is not None:
                    self.harness.protocol = "legacy_char"
                self.ignored += 1
                self.debug_lines.append(line)
            else:
                self.parse_errors += 1
                self.last_parse_error = f"{payload}: {line[:120]}"

    def start(self):
        self.link.start()

    def stop(self):
        self.link.stop()

    def send_command(self, cmd, **kw):
        if self.protocol == "auditor":
            if cmd == "reset_bench":
                self.link.write_line("tr")
                return "tr"
            raise SerialLinkError(
                f"gateway firmware (auditor text protocol) does not support command {cmd!r}; "
                "flash firmware/gateway/gateway.ino for full control"
            )
        line = gateway_command(cmd, **kw)
        self.link.write_line(line)
        return line

    def status(self):
        s = self.link.status()
        s.update({"messages": self.messages, "parse_errors": self.parse_errors,
                  "ignored": self.ignored, "last_parse_error": self.last_parse_error,
                  "protocol": self.protocol,
                  "debug_tail": list(self.debug_lines)[-10:]})
        return s


class HarnessLink:
    """Target link: sends INJECT/CLEAR lines and keeps the target's last output lines."""

    def __init__(self, port, baudrate, opener=None):
        self.output = collections.deque(maxlen=50)
        self.sent = 0
        self.protocol = "contract"
        self.link = SerialLink(port, baudrate, self._on_line, opener, name="target")

    def _on_line(self, line):
        self.output.append(line)
        if ("AUTOSHIELD TARGET ECU" in line or "Type 1 (Jitter" in line
                or line.startswith("[STATUS]") or line.startswith("[IMU ")):
            self.protocol = "legacy_char"

    def start(self):
        self.link.start()
        try:
            self.link.write_line("s")
        except Exception:
            pass

    def stop(self):
        self.link.stop()

    def inject(self, fault, duration_ms=None, slope=None):
        if self.protocol == "legacy_char":
            legacy_map = {"flood": "1", "drift": "2", "hang": "3", "clear": "0"}
            if fault not in legacy_map:
                raise ValueError(f"no harness command for {fault!r}")
            line = legacy_map[fault]
        else:
            line = harness_command(fault, duration_ms, slope)
        self.link.write_line(line)
        self.sent += 1
        return line

    def status(self):
        s = self.link.status()
        s.update({"sent": self.sent, "protocol": self.protocol,
                  "output_tail": list(self.output)[-10:]})
        return s


class HardwareSource:
    """The gateway bridge plus the optional harness link. Valid messages are handed to the
    asyncio event loop through a thread-safe call, so the reader threads never touch the hub."""

    def __init__(self, gateway_port, target_port, deliver, baudrate=115200, opener=None):
        """deliver(msg) is called from a reader thread; it must be thread-safe."""
        if target_port and target_port == gateway_port:
            raise ValueError("gateway_port and target_port must be different ports")
        self.gateway_port, self.target_port = gateway_port, target_port
        self.baudrate = baudrate
        self.started_at = None
        self.harness = HarnessLink(target_port, baudrate, opener) if target_port else None
        self.bridge = GatewayBridge(gateway_port, baudrate, deliver, opener, harness=self.harness)

    def start(self):
        self.bridge.start()
        if self.harness is not None:
            try:
                self.harness.start()
            except Exception:
                self.bridge.stop()
                raise
        self.started_at = time.time()

    def stop(self):
        if self.harness is not None:
            self.harness.stop()
        self.bridge.stop()

    def status(self):
        return {"gateway_port": self.gateway_port, "target_port": self.target_port,
                "baudrate": self.baudrate, "gateway": self.bridge.status(),
                "target": self.harness.status() if self.harness else None}
