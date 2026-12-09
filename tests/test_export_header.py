"""Phase 5 prep: tools/export_header.py turns model.json and config.json into C headers.

The ESP32 compiler is not available in these tests, so the headers are checked by parsing
the numbers back out of the generated text and re-doing the firmware maths in float32.
"""
import importlib.util
import json
import re
from pathlib import Path

import numpy as np
import pytest

from core.config import load_config
from core.features import FEATURE_NAMES
from core.model import MODEL_PATH, SvmModel, firmware_model_path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("export_header", ROOT / "tools" / "export_header.py")
EH = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(EH)

needs_model = pytest.mark.skipif(not MODEL_PATH.exists(), reason="ml/models/model.json missing")

_FLOAT = r"-?(?:\d+\.\d*|\d*\.\d+|\d+)(?:e[-+]?\d+)?f"


def c_array(text, name):
    """All float literals inside `NAME[...] = { ... };` as a float32 numpy array."""
    m = re.search(rf"{name}\[[^\]]*\](?:\[[^\]]*\])?\s*=\s*\{{(.*?)\}};", text, re.S)
    assert m, f"{name} not found"
    body = re.sub(r"//[^\n]*", "", m.group(1))
    return np.array([float(v[:-1]) for v in re.findall(_FLOAT, body)], dtype=np.float32)


def c_scalar(text, name):
    m = re.search(rf"\b{name}\s*=\s*({_FLOAT})\s*;", text)
    assert m, f"{name} not found"
    return np.float32(float(m.group(1)[:-1]))


def decision_float32(x, mean, scale, sv, dual, gamma, intercept):
    """The firmware formula with every operation in single precision."""
    xs = (np.asarray(x, dtype=np.float32) - mean) / scale
    d2 = ((sv - xs) ** 2).sum(axis=1, dtype=np.float32)
    return float((dual * np.exp(-gamma * d2)).sum(dtype=np.float32) + intercept)


# ----- formatting --------------------------------------------------------------------------
@pytest.mark.parametrize("value, literal", [
    (1.0, "1.0f"), (0.0, "0.0f"), (-3.0, "-3.0f"), (0.5, "0.5f"), (1e-05, "9.99999975e-06f"),
    (300, "300.0f"),
])
def test_c_float_literals_are_valid_c(value, literal):
    assert EH.c_float(value) == literal
    assert re.fullmatch(_FLOAT, literal)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_c_float_rejects_non_finite(bad):
    with pytest.raises(ValueError):
        EH.c_float(bad)


def test_c_float_round_trips_float32_exactly():
    rng = np.random.default_rng(0)
    for x in rng.normal(0, 1e3, 500).tolist() + rng.normal(0, 1e-4, 500).tolist():
        assert np.float32(float(EH.c_float(x)[:-1])) == np.float32(x)


# ----- config.h ----------------------------------------------------------------------------
def test_config_header_has_every_value_of_config_json():
    cfg = load_config()
    text = EH.config_header(cfg, "0" * 64)
    leaves = {"CFG_VERSION": cfg["version"], "CFG_STEP_S": cfg["step_s"],
              "CFG_WINDOW_S": cfg["window_s"]}
    for section in ("monitors", "policy"):
        for k, v in cfg[section].items():
            if isinstance(v, dict):
                leaves.update({f"CFG_{k}_{kk}".upper(): vv for kk, vv in v.items()})
            else:
                leaves[f"CFG_{k}".upper()] = v
    for name, val in leaves.items():
        if isinstance(val, int):
            assert f"static const int32_t {name} = {val};" in text
        else:
            assert c_scalar(text, name) == np.float32(val)
    assert len(re.findall(r"static const ", text)) == len(leaves)


def test_config_header_rejects_duplicate_names_and_bad_types():
    with pytest.raises(ValueError):
        EH.config_header({"monitors": {"x": 1}, "policy": {"x": 2}}, "0" * 64)
    with pytest.raises(ValueError):
        EH.config_header({"name": "text"}, "0" * 64)


# ----- model_params.h ----------------------------------------------------------------------
@needs_model
def test_model_header_holds_the_model_as_float32():
    params = json.loads(firmware_model_path().read_text(encoding="utf-8"))
    text = EH.model_header(params, "0" * 64)
    n_sv = len(params["dual_coef"])
    assert f"#define MODEL_N_SV {n_sv}" in text
    assert f'#define MODEL_VERSION "{params["version"]}"' in text
    for i, name in enumerate(FEATURE_NAMES):
        assert f"FEAT_{name.upper()} = {i}," in text
    np.testing.assert_array_equal(c_array(text, "MODEL_MEAN"), np.float32(params["scaler_mean"]))
    np.testing.assert_array_equal(c_array(text, "MODEL_SCALE"), np.float32(params["scaler_scale"]))
    np.testing.assert_array_equal(c_array(text, "MODEL_DUAL"), np.float32(params["dual_coef"]))
    np.testing.assert_array_equal(c_array(text, "MODEL_SV").reshape(n_sv, 6),
                                  np.float32(params["support_vectors"]))
    assert c_scalar(text, "MODEL_GAMMA") == np.float32(params["gamma"])
    assert c_scalar(text, "MODEL_INTERCEPT") == np.float32(params["intercept"])


@needs_model
def test_model_header_rejects_wrong_feature_order():
    params = json.loads(firmware_model_path().read_text(encoding="utf-8"))
    params["feature_names"] = list(reversed(params["feature_names"]))
    with pytest.raises(ValueError):
        EH.model_header(params, "0" * 64)


# ----- the generated files on disk ---------------------------------------------------------
@needs_model
def test_float32_firmware_maths_matches_python_on_the_test_vectors():
    """What the ESP32 will compute (float32, header values) vs what Python expects."""
    shared = EH.SHARED_DIR
    mp = (shared / EH.MODEL_H).read_text(encoding="utf-8")
    tv = (shared / EH.VECTORS_H).read_text(encoding="utf-8")
    n_sv = int(re.search(r"#define MODEL_N_SV (\d+)", mp).group(1))
    args = (c_array(mp, "MODEL_MEAN"), c_array(mp, "MODEL_SCALE"),
            c_array(mp, "MODEL_SV").reshape(n_sv, 6), c_array(mp, "MODEL_DUAL"),
            c_scalar(mp, "MODEL_GAMMA"), c_scalar(mp, "MODEL_INTERCEPT"))
    X = c_array(tv, "TV_X").reshape(-1, 6)
    expected = c_array(tv, "TV_EXPECTED")
    tol = float(c_scalar(tv, "TV_TOLERANCE"))
    assert len(X) == int(re.search(r"#define TV_COUNT (\d+)", tv).group(1)) >= 20
    got = np.array([decision_float32(x, *args) for x in X])
    assert np.max(np.abs(got - expected)) <= tol
    assert np.array_equal(-got > 0.0, -expected > 0.0)          # same anomaly verdicts
    # the vectors must cover both healthy and anomalous windows to be a useful test
    assert (-expected > 0).any() and (-expected <= 0).any()


@needs_model
def test_test_vector_expectations_come_from_the_model():
    tv = (EH.SHARED_DIR / EH.VECTORS_H).read_text(encoding="utf-8")
    model = SvmModel.load(firmware_model_path())
    X = c_array(tv, "TV_X").reshape(-1, 6).astype(float)
    np.testing.assert_allclose(c_array(tv, "TV_EXPECTED"),
                               np.float32([model.decision(x) for x in X]), rtol=0, atol=1e-6)


@needs_model
def test_committed_headers_are_up_to_date():
    """Fails after a retrain or a config change until `python tools/export_header.py` is run."""
    stale = EH.stale_files(EH.build_all())
    assert not stale, "stale headers: " + ", ".join(str(p.relative_to(ROOT)) for p in stale)
