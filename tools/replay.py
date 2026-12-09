"""Make replay traces and send them to the real gateway (roadmap step 5.2).

    python tools/replay.py make --scenario default --out traces/default.trace
    python tools/replay.py from-csv healthy_log.csv --out traces/healthy_real.trace
    python tools/replay.py send --port COM7 --trace traces/default.trace --capture out.jsonl
    python tools/compare.py --trace traces/default.trace --firmware-output out.jsonl

make      records a simulator scenario (sim/trace.py SCENARIOS) as a trace.
from-csv  converts a Phase 4 healthy CAN log (CSV rows: time_us, id, dlc, data hex; a header
          row is allowed) into a trace, so real traffic can be replayed too.
send      puts the gateway into replay mode ({"type":"cmd","cmd":"replay","on":true}), sends
          the trace lines at their original timing (or faster with --speed), saves everything
          the gateway prints to --capture, then switches replay mode off.

Check on your machine: 'send' needs gateway firmware with replay mode (built later in Phase 5)
and was not run against a real board. Close the Arduino Serial Monitor first.
"""
import argparse
import csv
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.model import MODEL_PATH, SvmModel  # noqa: E402
from sim import trace as T                    # noqa: E402


def cmd_make(args):
    model = SvmModel.load() if MODEL_PATH.exists() else None
    lines = T.record_named(args.scenario, seed=args.seed, detector=model)
    out = Path(args.out or f"{args.scenario}_seed{args.seed}.trace")
    out.parent.mkdir(parents=True, exist_ok=True)
    T.write(out, lines, header=f"AutoShield trace: simulator scenario '{args.scenario}', seed {args.seed}")
    print(f"wrote {out} ({len(lines)} lines)")


def csv_to_lines(path):
    lines = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.reader(fh):
            if not row or row[0].strip().startswith("#"):
                continue
            try:
                t_us = int(float(row[0]))
            except ValueError:
                continue                       # header row
            can_id = int(row[1].strip(), 16)          # hex, with or without 0x
            dlc = int(row[2])
            data = bytes.fromhex(row[3].replace(" ", "")) if len(row) > 3 else b""
            lines.append((t_us, T.frame_line(t_us, can_id, dlc, data)))
    lines.sort(key=lambda x: x[0])
    if lines:                                   # start the trace at t = 0
        t0 = lines[0][0]
        lines = [(t - t0, T.frame_line(t - t0, *T.parse_line(ln)[2:])) for t, ln in lines]
    return [ln for _, ln in lines]


def cmd_from_csv(args):
    lines = csv_to_lines(args.csv)
    out = Path(args.out or Path(args.csv).with_suffix(".trace"))
    T.write(out, lines, header=f"AutoShield trace converted from {Path(args.csv).name}")
    print(f"wrote {out} ({len(lines)} frames)")


def cmd_send(args):
    from backend.bridge_serial import default_opener, gateway_command
    lines = T.read(args.trace)
    ser = default_opener(args.port, args.baud, 0.1)
    captured, stop = [], threading.Event()

    def reader():
        buf = b""
        while not stop.is_set():
            chunk = ser.readline()
            if chunk:
                buf += chunk
                if buf.endswith(b"\n"):
                    captured.append(buf.decode("utf-8", errors="replace").rstrip("\r\n"))
                    buf = b""

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    ser.write((gateway_command("replay", on=True) + "\n").encode())
    time.sleep(0.5)
    t_start = time.monotonic()
    t0 = T.parse_line(lines[0])[1] if lines else 0
    for i, ln in enumerate(lines):
        due = (T.parse_line(ln)[1] - t0) / 1e6 / args.speed
        wait = due - (time.monotonic() - t_start)
        if wait > 0:
            time.sleep(wait)
        ser.write((ln + "\n").encode())
        if i % 2000 == 0:
            print(f"  sent {i}/{len(lines)} lines", end="\r")
    time.sleep(1.0)
    ser.write((gateway_command("replay", on=False) + "\n").encode())
    time.sleep(0.5)
    stop.set()
    th.join(timeout=1)
    ser.close()
    Path(args.capture).write_text("\n".join(captured) + "\n", encoding="utf-8")
    print(f"\nsent {len(lines)} lines, captured {len(captured)} lines into {args.capture}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make", help="record a simulator scenario as a trace")
    m.add_argument("--scenario", choices=sorted(T.SCENARIOS), default="default")
    m.add_argument("--seed", type=int, default=1)
    m.add_argument("--out")
    c = sub.add_parser("from-csv", help="convert a Phase 4 CAN log (CSV) into a trace")
    c.add_argument("csv")
    c.add_argument("--out")
    s = sub.add_parser("send", help="replay a trace into the gateway over USB serial")
    s.add_argument("--port", required=True)
    s.add_argument("--trace", required=True)
    s.add_argument("--capture", default="gateway_capture.jsonl")
    s.add_argument("--speed", type=float, default=1.0, help="2 = twice as fast as recorded")
    s.add_argument("--baud", type=int, default=115200)
    args = ap.parse_args()
    {"make": cmd_make, "from-csv": cmd_from_csv, "send": cmd_send}[args.cmd](args)


if __name__ == "__main__":
    main()
