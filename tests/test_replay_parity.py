"""Phase 5: replay traces and the parity test between Python and the C++ port (roadmap 5.2).

The C++ part (firmware/shared/autoshield_supervisor.h, run by firmware/tests/host/replay_host.cpp)
is skipped when no C++ compiler is available (pip install ziglang).
"""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

from core.model import MODEL_PATH, SvmModel
from sim import trace as T

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CMP = _load("compare")
REPLAY = _load("replay")
needs_model = pytest.mark.skipif(not MODEL_PATH.exists(), reason="ml/models/model.json missing")
needs_cxx = pytest.mark.skipif(CMP.find_compiler() is None, reason="no C++ compiler (pip install ziglang)")


@pytest.fixture(scope="module")
def model():
    # the simulation model; the C++ harness below is built with the same model (host_exe)
    return SvmModel.load(MODEL_PATH) if MODEL_PATH.exists() else None


@pytest.fixture(scope="module")
def host_exe():
    return CMP.build_host(model_path=MODEL_PATH)


# ----- trace format -----------------------------------------------------------------------------
def test_trace_lines_round_trip(tmp_path):
    line = T.frame_line(1234567, 0x100, 8, bytes([1, 2, 3, 4, 5, 6, 7, 8]))
    assert line == "F,1234567,100,8,0102030405060708"
    assert T.parse_line(line) == ("F", 1234567, 0x100, 8, bytes([1, 2, 3, 4, 5, 6, 7, 8]))
    assert T.parse_line("R,20000,-12.500") == ("R", 20000, -12.5)
    assert T.parse_line("B,170000000,2000") == ("B", 170000000, 2000)
    assert T.parse_line("D,5") == ("D", 5)
    assert T.parse_line("A,0,0") == ("A", 0, False)
    with pytest.raises(ValueError):
        T.parse_line("Z,1")
    T.write(tmp_path / "x.trace", [line, "R,20000,-12.500"], header="test")
    assert T.read(tmp_path / "x.trace") == [line, "R,20000,-12.500"]


def test_recorded_trace_is_in_time_order_and_has_context_lines():
    lines = T.record_named("test_burst")
    times = [int(ln.split(",")[1]) for ln in lines]
    assert times == sorted(times)
    assert any(ln.startswith("B,20000000,2000") for ln in lines)
    assert any(ln.startswith("R,") for ln in lines) and sum(ln.startswith("F,") for ln in lines) > 2000
    assert any(ln.startswith("D,20000000") for ln in T.record_named("faulty_fw"))


@needs_model
def test_python_replay_reproduces_the_closed_loop_decisions(model):
    """Same faults, same actions. Times may move by one step: in the closed loop a frame whose
    jitter puts it before a step boundary is only produced in the next tick (simulator detail);
    a replay, like real hardware, has every frame in time order. The drift EWMA carries such a
    difference forward (most visibly where a slowly decaying EWMA crosses a threshold after
    CLEAR: seed 1 lands 4 steps apart, seeds 2-8 within 3), so allow up to 4 steps."""
    scenario, duration = T.SCENARIOS["default"]
    lines, closed = T.record(scenario, duration, seed=1, detector=model)
    replayed = [e for e in T.python_reference(lines, detector=model) if e["type"] == "event"]
    assert [(e["kind"], e["detail"]) for e in replayed] == [(e["kind"], e["detail"]) for e in closed]
    assert all(abs(a["t_ms"] - b["t_ms"]) <= 400 for a, b in zip(replayed, closed))


def test_csv_log_converts_to_a_trace(tmp_path):
    csv = tmp_path / "log.csv"
    csv.write_text("time_us,id,dlc,data\n5000200,100,8,0101010000000000\n5000000,0x200,8,"
                   "0A00000000000000\n# comment\n", encoding="utf-8")
    lines = REPLAY.csv_to_lines(csv)
    assert lines == ["F,0,200,8,0A00000000000000", "F,200,100,8,0101010000000000"]


# ----- the comparison logic ---------------------------------------------------------------------
@needs_model
def test_compare_passes_on_identical_output_and_catches_differences(model):
    ref = T.python_reference(T.record_named("flood"), detector=model)
    assert CMP.compare(ref, copy.deepcopy(ref))["ok"]
    bad = copy.deepcopy(ref)
    tel = [m for m in bad if m["type"] == "telemetry"]
    tel[100]["features"][2] += 0.01                     # healthy 100 ms gap: above the tolerance
    tel[101]["severity"] = "CRITICAL"
    rep = CMP.compare(ref, bad)
    assert not rep["ok"] and rep["n_mismatches"] == 2
    ok = copy.deepcopy(ref)
    [m for m in ok if m["type"] == "telemetry"][100]["features"][2] += 1e-5   # float32-sized noise
    assert CMP.compare(ref, ok)["ok"]
    no_event = [m for m in copy.deepcopy(ref) if not (m["type"] == "event" and m["kind"] == "verify_ok")]
    assert CMP.compare(ref, no_event)["first_bad_event"] is not None


def test_capture_reader_skips_debug_and_garbage(tmp_path):
    p = tmp_path / "cap.jsonl"
    p.write_text("# boot\n{\"type\":\"telemetry\",\"t_ms\":100}\nnot json\n"
                 "{\"type\":\"event\",\"t_ms\":100,\"kind\":\"x\"}\n{\"type\":\"cmd\"}\n", encoding="utf-8")
    assert [m["type"] for m in CMP.read_capture(p)] == ["telemetry", "event"]


# ----- the C++ port ---------------------------------------------------------------------------------
@needs_cxx
@needs_model
@pytest.mark.parametrize("scenario", sorted(T.SCENARIOS))
def test_cpp_supervisor_matches_python(model, host_exe, scenario):
    lines = T.record_named(scenario, seed=1, detector=model)
    rep = CMP.compare(T.python_reference(lines, detector=model), CMP.run_host(lines, host_exe))
    assert rep["ok"], json.dumps({k: rep[k] for k in ("mismatches", "event_context", "max_diff")}, default=str)
    assert rep["steps_compared"] == rep["steps_reference"]


@needs_cxx
@needs_model
def test_cpp_supervisor_matches_python_with_auto_recovery_off(model, host_exe):
    scenario, duration = T.SCENARIOS["default"]
    lines, _ = T.record(scenario, duration, seed=3, detector=model, auto_recovery=False)
    assert lines[0] == "A,0,0"
    ref = T.python_reference(lines, detector=model)
    rep = CMP.compare(ref, CMP.run_host(lines, host_exe))
    assert rep["ok"]
    assert not [e for e in ref if e["type"] == "event" and e["kind"] == "action_taken"]
