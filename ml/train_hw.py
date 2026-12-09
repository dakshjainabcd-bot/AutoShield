"""Retrain the One-Class SVM on REAL bench data (roadmap step 5.8) -> ml/models/model_hw.json.

    python -m ml.train_hw                               # runs labelled 'healthy' in autoshield.db
    python -m ml.train_hw --runs 4 7                    # these run ids
    python -m ml.train_hw --nu 0.02 --gamma 0.1         # skip the grid, use these settings
    python -m ml.train_hw --write docs/phase5_hw_model.md
    python tools/export_header.py                       # the firmware now uses model_hw.json

Where the data comes from: in HARDWARE mode the gateway sends the six features of every 100 ms window
in its telemetry, and the backend stores every message of a recorded run in SQLite. So a healthy
hardware run (dashboard: start a run labelled 'healthy', leave the bench healthy for 30 to 60
minutes, stop the run) is the training set. No raw CAN log and no real IMU are needed: the six
features are CAN timing only.

What it does
  1. Reads the telemetry of the chosen runs (mode 'hw' only). Drops windows that are not healthy
     bench operation: warm-up after (re)arming or a gap, node not RUN, isolated, test burst, flood,
     or a corrective action in progress (severity MEDIUM or above).
  2. Splits by TIME, not by window: consecutive 60 s blocks go to train / validation / test
     (7 / 2 / 1 of every 10 blocks) with a guard band at every edge, because neighbouring windows
     overlap by 90 % (data leakage otherwise).
  3. Chooses nu and gamma on the validation blocks: fewest false-positive episodes per hour, as long
     as simulated flood, hang and faulty-firmware windows are still flagged (sanity check: those
     faults change the features far more than any timing noise), then fewest support vectors.
  4. Trains on the train blocks, proves the hand-written formula equals scikit-learn, writes
     model_hw.json, and reports false positives on the untouched test blocks.

The simulation model (ml/models/model.json) is not changed.
"""
import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from core.config import load_config
from core.features import FEATURE_NAMES
from core.model import HW_MODEL_PATH, MODEL_PATH, SvmModel
from ml import evaluation as E
from ml import train as TR

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "autoshield.db"
NUS = [0.005, 0.01, 0.02, 0.05]
GAMMAS = [0.05, 0.1, 1.0 / 6, 0.5]
BLOCK_WINDOWS = 600          # 60 s of 100 ms windows
GUARD_WINDOWS = 10           # dropped at each block edge (1 s window overlap)
WARMUP_WINDOWS = 20          # dropped after the start of a run or a gap in the telemetry
GAP_MS = 250                 # a jump in t_ms larger than this = the stream restarted
MIN_WINDOWS = 3000           # 5 minutes of clean windows at least
SANITY_FAULTS = ("flood", "hang", "faulty_fw")


# ----- 1. data --------------------------------------------------------------------------------
def list_runs(db):
    con = sqlite3.connect(str(db))
    try:
        rows = con.execute("SELECT id, label, mode, start_utc, end_utc FROM runs ORDER BY id").fetchall()
    finally:
        con.close()
    return [dict(zip(("id", "label", "mode", "start", "end"), r)) for r in rows]


def load_run(db, run_id):
    con = sqlite3.connect(str(db))
    try:
        rows = con.execute("SELECT json FROM telemetry WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    finally:
        con.close()
    return [json.loads(r[0]) for r in rows]


def is_clean(m, hb_deadline_ms):
    """A window of healthy bench operation. Real faults are excluded by the rule-based monitors
    (flood, heartbeat age, isolation, node state). Severity is NOT used when auto-recovery is off:
    then a high severity is only the OLD model's opinion, and those windows are exactly what the new
    model must learn as normal. With auto-recovery on, MEDIUM or above means an action is running."""
    node = (m.get("nodes") or [{}])[0]
    if m.get("mode") != "hw" or len(m.get("features", [])) != 6:
        return False
    if node.get("state") != "RUN" or node.get("isolated") or m["context"]["test_burst"]:
        return False
    if m["monitors"]["flood"] or m["monitors"]["hb_age_ms"] > hb_deadline_ms:
        return False
    if m["context"].get("auto_recovery") and m.get("severity") not in ("NORMAL", "LOW"):
        return False
    return True


def clean_segments(msgs, hb_deadline_ms):
    """Lists of consecutive clean feature vectors. A segment breaks at every dirty window or gap,
    and its first WARMUP_WINDOWS are dropped (the 1 s window is still filling)."""
    segments, cur, last_t, since_start = [], [], None, 0
    for m in msgs:
        t = m["t_ms"]
        if last_t is not None and t - last_t > GAP_MS:
            since_start = 0
        last_t = t
        since_start += 1
        if since_start <= WARMUP_WINDOWS or not is_clean(m, hb_deadline_ms):
            if cur:
                segments.append(cur)
            cur = []
            continue
        cur.append(m["features"])
    if cur:
        segments.append(cur)
    return [np.asarray(s, dtype=float) for s in segments if s]


# ----- 2. split by time ------------------------------------------------------------------------
def split_blocks(segments):
    """Returns {'train': [arrays], 'val': [...], 'test': [...]}; every array is one contiguous block."""
    out = {"train": [], "val": [], "test": []}
    k = 0
    for seg in segments:
        for start in range(0, len(seg), BLOCK_WINDOWS):
            block = seg[start:start + BLOCK_WINDOWS]
            block = block[GUARD_WINDOWS:len(block) - GUARD_WINDOWS]
            if len(block) < 50:
                continue
            part = "train" if k % 10 < 7 else "val" if k % 10 < 9 else "test"
            out[part].append(block)
            k += 1
    return out


def fp_report(model, blocks, medium_windows=None):
    """False positives on healthy blocks.
      episodes       runs of 3+ flagged windows: a LOW alert each (same definition as Phase 2)
      long_episodes  runs of anomaly_medium_s (5 s) or more: each would trigger a RESTART
      flagged        share of flagged windows (an episode count alone hides one endless alarm)"""
    if medium_windows is None:
        cfg = load_config()
        medium_windows = int(round(cfg["policy"]["anomaly_medium_s"] / cfg["step_s"]))
    n_win, n_flag, n_ep, n_long = 0, 0, 0, 0
    for b in blocks:
        flags = model.anomaly_scores(b) > model.threshold
        n_win += len(flags)
        n_flag += int(flags.sum())
        n_ep += E.episodes(flags)
        n_long += E.episodes(flags, min_len=medium_windows)
    hours = max(n_win * 0.1 / 3600.0, 1e-9)
    return {"windows": n_win, "flagged_fraction": n_flag / max(n_win, 1), "episodes": n_ep,
            "long_episodes": n_long, "hours": hours, "episodes_per_hour": n_ep / hours,
            "long_per_hour": n_long / hours}


def _rank(row):
    """Fewest restart-length false alarms, then fewest flagged windows, then fewest SVs."""
    fp, n_sv = row[3], row[2]
    return (fp["long_per_hour"], round(fp["flagged_fraction"], 4), n_sv)


# ----- 3. sanity check with simulated faults ---------------------------------------------------
_SANITY = {}


def sanity_windows():
    """Feature windows of simulated faults, from the moment the fault starts (cached)."""
    if not _SANITY:
        from ml.dataset import FAULT_START, fault_run
        for fault in SANITY_FAULTS:
            Xs = []
            for seed in (2000, 2001):
                t, X = fault_run(fault, seed)
                Xs.append(X[(t > FAULT_START + 0.5) & (t < FAULT_START + 4.0)])
            _SANITY[fault] = Xs
    return _SANITY


def sanity_report(model):
    """Fraction of runs per fault in which the model flags 3 windows in a row."""
    out = {}
    for fault, runs in sanity_windows().items():
        hit = sum(E.episodes(model.anomaly_scores(X) > model.threshold) > 0 for X in runs)
        out[fault] = (hit, len(runs))
    return out


def model_from(scaler, svm, gamma):
    return SvmModel({"version": "candidate", "feature_names": FEATURE_NAMES,
                     "scaler_mean": scaler.mean_.tolist(), "scaler_scale": scaler.scale_.tolist(),
                     "gamma": gamma, "intercept": float(svm.intercept_[0]),
                     "dual_coef": svm.dual_coef_[0].tolist(),
                     "support_vectors": svm.support_vectors_.tolist(), "threshold": 0.0})


# ----- 4. main ---------------------------------------------------------------------------------
def train_from_db(db, run_ids=None, label="healthy", nu=None, gamma=None, stride=10,
                  out=HW_MODEL_PATH, version="2.0-hw", verbose=print):
    cfg = load_config()
    runs = [r for r in list_runs(db) if r["mode"] == "hw" and
            (r["id"] in run_ids if run_ids else (r["label"] or "").lower() == label.lower())]
    if not runs:
        raise SystemExit(f"no hardware runs {'with ids ' + str(run_ids) if run_ids else 'labelled ' + repr(label)} "
                         f"in {db}. Record one in HARDWARE mode first (docs/phase5_bench_guide.md step 7).")
    segments = []
    for r in runs:
        segs = clean_segments(load_run(db, r["id"]), cfg["monitors"]["hb_deadline_ms"])
        verbose(f"run {r['id']} ({r['label']}): {sum(len(s) for s in segs)} clean windows")
        segments += segs
    parts = split_blocks(segments)
    n = {k: sum(len(b) for b in v) for k, v in parts.items()}
    verbose(f"windows: train {n['train']}, validation {n['val']}, test {n['test']}")
    if sum(n.values()) < MIN_WINDOWS or not parts["val"] or not parts["test"]:
        raise SystemExit(f"not enough clean data ({sum(n.values())} windows; at least {MIN_WINDOWS}, "
                         "about 5 minutes, and ideally 30 to 60 minutes)")
    X = np.vstack([b[::stride] for b in parts["train"]])

    grid = [(nu, gamma)] if nu is not None and gamma is not None else [(a, b) for a in NUS for b in GAMMAS]
    rows = []
    for a, b in grid:
        scaler, svm = TR.fit(X, a, b)
        m = model_from(scaler, svm, b)
        fp, san = fp_report(m, parts["val"]), sanity_report(m)
        ok = all(h == t for h, t in san.values())
        rows.append((a, b, m.n_sv, fp, san, ok))
        verbose(f"  nu {a:<6g} gamma {b:<7.4g} SVs {m.n_sv:4d}  val: {100 * fp['flagged_fraction']:5.2f} % flagged, "
                f"{fp['episodes_per_hour']:6.1f} alerts/h, {fp['long_per_hour']:5.1f} restart-length/h  "
                "simulated faults caught: " + " ".join(f"{k} {h}/{t}" for k, (h, t) in san.items())
                + ("" if ok else "  <- misses"))
    good = [r for r in rows if r[5]] or rows
    best = min(good, key=_rank)
    a, b = best[0], best[1]
    verbose(f"chosen: nu {a:g}, gamma {b:.4g}")

    scaler, svm = TR.fit(X, a, b)
    out = Path(out)
    TR.export_model(scaler, svm, a, b, out, version, X, [r["id"] for r in runs], stride)
    params = json.loads(out.read_text(encoding="utf-8"))
    params["training"].update({"source": "hardware", "db": Path(db).name,
                               "run_ids": [r["id"] for r in runs], "windows": n,
                               "trained_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    out.write_text(json.dumps(params), encoding="utf-8")
    model = SvmModel.load(out)
    test_fp, san = fp_report(model, parts["test"]), sanity_report(model)
    baseline = fp_report(SvmModel.load(MODEL_PATH), parts["test"]) if MODEL_PATH.exists() else None
    return {"model": model, "path": out, "runs": runs, "windows": n, "grid": rows,
            "chosen": (a, b), "test_fp": test_fp, "baseline_fp": baseline, "sanity": san}


def report_markdown(res):
    fp, n = res["test_fp"], res["windows"]
    L = ["# Hardware model (trained on bench data)\n",
         f"- Model {res['model'].version}, nu = {res['chosen'][0]:g}, gamma = {res['chosen'][1]:.4g}, "
         f"{res['model'].n_sv} support vectors, file `{res['path'].name}`",
         f"- Runs: {', '.join(str(r['id']) + ' (' + str(r['label']) + ')' for r in res['runs'])}",
         f"- Clean windows: train {n['train']}, validation {n['val']}, test {n['test']} "
         "(split by 60 s blocks, never by window)\n",
         "## False positives on the held-out test blocks (healthy bench)\n",
         f"{fp['windows']} windows ({fp['hours']:.2f} h). An alert = 3+ flagged windows in a row (LOW); "
         "restart-length = 5 s or more (the policy would restart the node).\n",
         "| Model | Flagged % | Alerts | Alerts per hour | Restart-length episodes |",
         "| --- | --- | --- | --- | --- |"]
    rows = [("hardware model (this one)", fp)]
    if res.get("baseline_fp"):
        rows.append(("simulation model (model.json)", res["baseline_fp"]))
    L += [f"| {name} | {100 * f['flagged_fraction']:.2f} | {f['episodes']} | {f['episodes_per_hour']:.1f} | "
          f"{f['long_episodes']} |" for name, f in rows]
    L += ["",
         "## Sanity check: simulated faults still flagged\n",
         "| Fault | Runs flagged |", "| --- | --- |"]
    L += [f"| {k} | {h} / {t} |" for k, (h, t) in res["sanity"].items()]
    L += ["\nThe sanity check uses simulator fault windows: they show the model still separates gross "
          "faults from healthy timing. Real detection latencies come from the Phase 6 and 8 bench runs."]
    return "\n".join(L) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--runs", type=int, nargs="*", help="run ids (default: every hw run labelled --label)")
    ap.add_argument("--label", default="healthy")
    ap.add_argument("--nu", type=float)
    ap.add_argument("--gamma", type=float)
    ap.add_argument("--stride", type=int, default=10, help="keep every Nth training window")
    ap.add_argument("--out", default=str(HW_MODEL_PATH))
    ap.add_argument("--version", default="2.0-hw")
    ap.add_argument("--write", help="also save the report to this markdown file")
    ap.add_argument("--list", action="store_true", help="only list the runs in the database")
    args = ap.parse_args()
    if args.list:
        for r in list_runs(args.db):
            print(f"run {r['id']:4d}  {r['mode']:<4} {str(r['label']):<20} {r['start']} -> {r['end']}")
        return
    res = train_from_db(args.db, args.runs, args.label, args.nu, args.gamma, args.stride, args.out, args.version)
    text = report_markdown(res)
    print("\n" + text)
    print(f"written: {res['path']}\nnext: python tools/export_header.py   (puts it into the gateway firmware)")
    if args.write:
        Path(args.write).write_text(text, encoding="utf-8")
        print(f"saved {args.write}")


if __name__ == "__main__":
    main()
