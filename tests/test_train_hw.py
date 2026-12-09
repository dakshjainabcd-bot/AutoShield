"""Phase 5 (roadmap 5.8): retraining on recorded hardware runs, ml/train_hw.py.

Real bench data does not exist yet, so a 'hardware' run is made with the backend's virtual gateway
switched to mode 'hw' and stored exactly like the backend stores a recorded run.
"""
import json

import numpy as np
import pytest

import core.model as CM
from backend.gateway import VirtualGateway
from backend.store import Store
from core.model import MODEL_PATH, SvmModel
from ml import train_hw as H

pytestmark = pytest.mark.skipif(not MODEL_PATH.exists(), reason="ml/models/model.json missing")


def record(db, label="healthy", steps=2000, seed=3, mode="hw", tweak=None):
    """A recorded run in the backend's database. tweak(k, msg) may change a message."""
    store = Store(db)
    gw = VirtualGateway(seed=seed, model=SvmModel.load(), mode=mode)
    run_id = store.start_run(label, mode, "1.0", {})
    gw.set_run_id(run_id)
    for k in range(steps):
        tel, _ = gw.step()
        if tweak:
            tweak(k, tel)
        store.add_telemetry(tel)
    store.stop_run()
    store.close()
    return run_id


@pytest.fixture
def small_blocks(monkeypatch):
    monkeypatch.setattr(H, "BLOCK_WINDOWS", 100)       # 10 s blocks so a short run has all 3 splits
    monkeypatch.setattr(H, "MIN_WINDOWS", 500)


def msg(t_ms, **over):
    m = {"mode": "hw", "t_ms": t_ms, "features": [71, 0.7, 100, 0.6, 20, 0.4],
         "nodes": [{"state": "RUN", "isolated": False}], "context": {"test_burst": False, "auto_recovery": True},
         "monitors": {"flood": False, "hb_age_ms": 50}, "severity": "NORMAL"}
    for k, v in over.items():
        m[k] = v
    return m


def test_cleaning_drops_warmup_gaps_and_unhealthy_windows():
    ms = [msg(100 * k) for k in range(60)]
    ms[30] = msg(3000, severity="HIGH")                                   # action in progress
    ms[31] = msg(3100, nodes=[{"state": "RUN", "isolated": True}])
    ms[32] = msg(3200, monitors={"flood": True, "hb_age_ms": 50})
    ms[33] = msg(3300, context={"test_burst": True, "auto_recovery": True})
    ms[34] = msg(3400, monitors={"flood": False, "hb_age_ms": 400})       # heartbeat missed
    ms[35] = msg(3500, nodes=[{"state": "MISSING", "isolated": False}])
    ms += [msg(20000 + 100 * k) for k in range(30)]                       # a gap: stream restarted
    segs = H.clean_segments(ms, 300)
    sizes = [len(s) for s in segs]
    assert sizes == [10, 24, 10]          # 20 warm-up dropped, 6 dirty dropped, 20 warm-up after the gap


def test_with_auto_recovery_off_the_old_models_alarms_are_kept_as_training_data():
    ms = [msg(100 * k, severity="MEDIUM", context={"test_burst": False, "auto_recovery": False})
          for k in range(40)]
    assert sum(len(s) for s in H.clean_segments(ms, 300)) == 20
    ms = [msg(100 * k, severity="MEDIUM") for k in range(40)]             # auto-recovery on
    assert H.clean_segments(ms, 300) == []


def test_split_is_by_time_blocks_with_guard_bands(small_blocks):
    seg = np.arange(2000 * 6, dtype=float).reshape(2000, 6)
    parts = H.split_blocks([seg])
    assert len(parts["train"]) == 14 and len(parts["val"]) == 4 and len(parts["test"]) == 2
    seen = np.concatenate([b[:, 0] for p in parts.values() for b in p])
    assert len(seen) == len(set(seen))                                     # no window used twice
    assert all(len(b) == 80 for p in parts.values() for b in p)           # 10 dropped at each edge


def test_end_to_end_training_from_a_recorded_hardware_run(tmp_path, small_blocks):
    db = tmp_path / "bench.db"
    record(db, "warm-up", steps=50)                        # other labels are ignored
    record(db, "healthy", steps=1600)
    out = tmp_path / "model_hw.json"
    res = H.train_from_db(db, nu=0.01, gamma=0.05, out=out, verbose=lambda *a: None)
    assert out.exists() and [r["label"] for r in res["runs"]] == ["healthy"]
    p = json.loads(out.read_text())
    assert p["version"] == "2.0-hw" and p["training"]["source"] == "hardware"
    assert p["training"]["run_ids"] == [2] and p["n_support"] == res["model"].n_sv
    assert all(h == t for h, t in res["sanity"].values())             # simulated faults still flagged
    assert res["test_fp"]["windows"] > 0 and res["baseline_fp"] is not None
    assert "Hardware model" in H.report_markdown(res)


def test_simulation_runs_and_missing_data_are_refused(tmp_path, small_blocks):
    db = tmp_path / "bench.db"
    record(db, "healthy", steps=300, mode="sim")           # simulation run: not hardware data
    with pytest.raises(SystemExit, match="no hardware runs"):
        H.train_from_db(db, out=tmp_path / "m.json", verbose=lambda *a: None)
    record(db, "healthy", steps=300)                       # hardware, but far too short
    with pytest.raises(SystemExit, match="not enough clean data"):
        H.train_from_db(db, out=tmp_path / "m.json", verbose=lambda *a: None)


def test_firmware_uses_the_hardware_model_once_it_exists(tmp_path, monkeypatch):
    hw = tmp_path / "model_hw.json"
    monkeypatch.setattr(CM, "HW_MODEL_PATH", hw)
    assert CM.firmware_model_path() == CM.MODEL_PATH
    hw.write_text("{}")
    assert CM.firmware_model_path() == hw
