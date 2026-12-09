"""Replay parity test (roadmap step 5.2): does the firmware give the same answers as Python?

The same trace goes through the Python reference (core/supervisor.py) and through the C++
port (firmware/shared/autoshield_supervisor.h). Features and anomaly scores must agree within
a small tolerance (the firmware uses single-precision floats); severities, actions, flags and
the event sequence must be identical.

    python tools/compare.py --scenario default --host        # simulator trace, C++ on the laptop
    python tools/compare.py --trace run.trace --host         # your own trace
    python tools/compare.py --trace run.trace --firmware-output capture.jsonl
                                                             # output captured from the real gateway
    python tools/compare.py --all --host                     # every built-in scenario

--host compiles firmware/tests/host/replay_host.cpp with a C++ compiler: $CXX, g++, clang++,
or the 'ziglang' pip package (pip install ziglang). Exit code 0 = parity, 1 = mismatch.
"""
import argparse
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.model import SvmModel, firmware_model_path  # noqa: E402
from sim import trace as T                    # noqa: E402

HOST_SRC = ROOT / "firmware" / "tests" / "host" / "replay_host.cpp"
SHARED = ROOT / "firmware" / "shared"
BUILD_DIR = ROOT / "firmware" / "tests" / "host" / "build"

# Tolerances: absolute + relative (single-precision floats on the ESP32).
TOL = {"features": (1e-3, 1e-5), "anomaly_score": (1e-3, 1e-5), "hb_age_ms": (1e-3, 1e-6),
       "drift_ewma": (1e-3, 1e-5), "trust": (1e-4, 0.0), "fps": (1e-3, 0.0), "load_pct": (1e-3, 0.0)}


# ----- building and running the C++ harness ---------------------------------------------------
def find_compiler():
    """A command list for a C++ compiler, or None."""
    if os.environ.get("CXX"):
        return os.environ["CXX"].split()
    for name in ("g++", "clang++", "c++"):
        if shutil.which(name):
            return [name]
    try:
        import ziglang  # noqa: F401
        return [sys.executable, "-m", "ziglang", "c++"]
    except ImportError:
        return None


def build_cpp(src, name, include_dirs, depends, std="c++11", force=False, defines=()):
    """Compile one laptop test program (warnings are errors) if it is missing or older than
    any of its sources. Returns the exe path."""
    cxx = find_compiler()
    if cxx is None:
        raise RuntimeError("no C++ compiler found: install one, or run  pip install ziglang")
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    exe = BUILD_DIR / (name + (".exe" if os.name == "nt" else ""))
    sources = [Path(src)] + [Path(p) for p in depends]
    if exe.exists() and not force and exe.stat().st_mtime >= max(p.stat().st_mtime for p in sources):
        return exe
    cmd = cxx + ["-O2", f"-std={std}", "-Wall", "-Wextra", "-Werror"]
    for d in include_dirs:
        cmd += ["-I", str(d)]
    cmd += [f"-D{d}" for d in defines]
    cmd += [str(src), "-o", str(exe)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"compiling {Path(src).name} failed:\n" + r.stdout + r.stderr)
    return exe


def _export_header():
    spec = importlib.util.spec_from_file_location("export_header", ROOT / "tools" / "export_header.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_host(force=False, model_path=None):
    """The C++ supervisor harness (replay_host.cpp). model_path=None: the headers in
    firmware/shared (the deployed model). Otherwise the headers are made from that model in a
    separate build folder, so the deployed firmware is never touched."""
    if model_path is None:
        return build_cpp(HOST_SRC, "replay_host", [SHARED], sorted(SHARED.glob("*.h")), force=force)
    tag = Path(model_path).stem
    inc = _export_header().write_variant(BUILD_DIR / f"variant_{tag}", model_path)
    return build_cpp(HOST_SRC, f"replay_host_{tag}", [inc], sorted(inc.glob("*.h")), force=force)


def run_host(lines, exe=None):
    exe = exe or build_host()
    r = subprocess.run([str(exe)], input="\n".join(lines) + "\n", capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"replay_host failed ({r.returncode}): {r.stderr}")
    return [json.loads(x) for x in r.stdout.splitlines() if x.strip()]


def read_capture(path):
    """JSON lines captured from the gateway's serial port; '#' debug lines are skipped."""
    out = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for ln in fh:
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                try:
                    m = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(m, dict) and m.get("type") in ("telemetry", "event"):
                    out.append(m)
    return out


# ----- the comparison --------------------------------------------------------------------------
def _close(a, b, key):
    atol, rtol = TOL[key]
    if a is None or b is None:
        return a is b
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= atol + rtol * abs(b)


def _flat(m):
    """The compared fields of one telemetry message."""
    mon, ml = m.get("monitors", {}), m.get("ml", {})
    nodes = m.get("nodes") or [{}]
    return {
        "numbers": {"anomaly_score": ml.get("anomaly_score"), "hb_age_ms": mon.get("hb_age_ms"),
                    "drift_ewma": mon.get("drift_ewma"), "trust": m.get("sensor", {}).get("trust"),
                    "fps": m.get("bus", {}).get("fps"), "load_pct": m.get("bus", {}).get("load_pct")},
        "exact": {"anomaly": ml.get("anomaly"), "flood": mon.get("flood"),
                  "drift_state": mon.get("drift_state"), "test_burst": m.get("context", {}).get("test_burst"),
                  "isolated": nodes[0].get("isolated"), "severity": m.get("severity"),
                  "action": m.get("action")},
        "features": m.get("features") or [],
    }


def compare(reference, firmware, max_report=10):
    """Returns a report dict. 'ok' is True when everything matches."""
    ref_tel = {m["t_ms"]: m for m in reference if m["type"] == "telemetry"}
    fw_tel = {m["t_ms"]: m for m in firmware if m["type"] == "telemetry"}
    common = sorted(set(ref_tel) & set(fw_tel))
    mismatches, max_diff = [], {}
    for t in common:
        a, b = _flat(fw_tel[t]), _flat(ref_tel[t])
        for i, (x, y) in enumerate(zip(a["features"], b["features"])):
            max_diff["features"] = max(max_diff.get("features", 0.0), abs(x - y))
            if not _close(x, y, "features"):
                mismatches.append((t, f"features[{i}]", x, y))
        if len(a["features"]) != len(b["features"]):
            mismatches.append((t, "features length", len(a["features"]), len(b["features"])))
        for k, y in b["numbers"].items():
            x = a["numbers"][k]
            if x is not None and y is not None:
                max_diff[k] = max(max_diff.get(k, 0.0), abs(x - y))
            if not _close(x, y, k):
                mismatches.append((t, k, x, y))
        for k, y in b["exact"].items():
            if a["exact"][k] != y:
                mismatches.append((t, k, a["exact"][k], y))
    lo, hi = (common[0], common[-1]) if common else (0, -1)

    def evs(msgs):
        return [(m["t_ms"], m["kind"], m["severity"], m.get("detail", ""))
                for m in msgs if m["type"] == "event" and lo <= m["t_ms"] <= hi]

    ev_ref, ev_fw = evs(reference), evs(firmware)
    first_bad_event = next((i for i, (x, y) in enumerate(zip(ev_fw, ev_ref)) if x != y), None)
    if first_bad_event is None and len(ev_fw) != len(ev_ref):
        first_bad_event = min(len(ev_fw), len(ev_ref))
    return {"ok": bool(common) and not mismatches and first_bad_event is None,
            "steps_compared": len(common), "steps_reference": len(ref_tel),
            "steps_firmware": len(fw_tel), "events_reference": len(ev_ref),
            "events_firmware": len(ev_fw), "max_diff": max_diff,
            "mismatches": mismatches[:max_report], "n_mismatches": len(mismatches),
            "first_bad_event": first_bad_event,
            "event_context": (ev_fw[first_bad_event:first_bad_event + 3],
                              ev_ref[first_bad_event:first_bad_event + 3])
            if first_bad_event is not None else None}


def print_report(name, rep):
    status = "PASS" if rep["ok"] else "FAIL"
    print(f"[{status}] {name}: {rep['steps_compared']} steps compared "
          f"(reference {rep['steps_reference']}, firmware {rep['steps_firmware']}), "
          f"events {rep['events_firmware']}/{rep['events_reference']}")
    if rep["max_diff"]:
        print("        largest differences: " +
              ", ".join(f"{k} {v:.2g}" for k, v in sorted(rep["max_diff"].items())))
    for t, field, fw, ref in rep["mismatches"]:
        print(f"        t={t} ms  {field}: firmware {fw!r}  python {ref!r}")
    if rep["n_mismatches"] > len(rep["mismatches"]):
        print(f"        ... {rep['n_mismatches'] - len(rep['mismatches'])} more telemetry mismatches")
    if rep["first_bad_event"] is not None:
        fw, ref = rep["event_context"]
        print(f"        events differ from #{rep['first_bad_event']}:\n          firmware {fw}\n          python   {ref}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--trace", help="trace file (tools/replay.py make / from-csv)")
    src.add_argument("--scenario", choices=sorted(T.SCENARIOS), help="record this simulator scenario")
    src.add_argument("--all", action="store_true", help="every built-in scenario")
    fw = ap.add_mutually_exclusive_group(required=True)
    fw.add_argument("--host", action="store_true", help="run the C++ port on this laptop")
    fw.add_argument("--firmware-output", help="JSON lines captured from the gateway (tools/replay.py send)")
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args()
    if args.all and not args.host:
        sys.exit("--all needs --host")

    path = firmware_model_path()            # the model the firmware headers were made from
    if not path.exists():
        sys.exit(f"No model file at {path}. Run:  python -m ml.train")
    model = SvmModel.load(path)
    jobs = []
    if args.trace:
        jobs.append((args.trace, T.read(args.trace)))
    else:
        for name in (sorted(T.SCENARIOS) if args.all else [args.scenario]):
            jobs.append((f"{name} (seed {args.seed})", T.record_named(name, args.seed, model)))
    exe = build_host() if args.host else None
    ok = True
    for name, lines in jobs:
        ref = T.python_reference(lines, detector=model)
        got = run_host(lines, exe) if args.host else read_capture(args.firmware_output)
        rep = compare(ref, got)
        print_report(name, rep)
        ok &= rep["ok"]
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
