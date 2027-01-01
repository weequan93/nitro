#!/usr/bin/env python3
"""Compare sustained Nitro data-disk load with L0 stalls in sync-watch history."""
import argparse
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
from typing import NamedTuple

SGT = timezone(timedelta(hours=8))
SEGMENT = re.compile(r"samples-\d{10}\.jsonl")
GIB = 1024 ** 3


class Sample(NamedTuple):
    t: float
    state: str
    instance: str
    device: str
    io: dict
    m: dict
    gap: float
    head: float
    io_psi: float


def num(x):
    return x if type(x) in (int, float) and math.isfinite(x) else None


def sgt(t):
    return datetime.fromtimestamp(t, SGT).isoformat(timespec="milliseconds")


def parse_time(text):
    t = datetime.fromisoformat(text)
    return (t if t.tzinfo else t.replace(tzinfo=SGT)).timestamp()


def parse_window(value):
    name, start, end = value.split(",", 2)
    start, end = parse_time(start), parse_time(end)
    if not name or start >= end:
        raise ValueError("window must be name,start,end, with start < end")
    return name, start, end


def load(root):
    stats = {"segments": 0, "malformed": 0, "duplicate_timestamps": 0, "rotated_during_read": 0}
    rows = {}
    for f in sorted(root.glob("samples-*.jsonl")):
        if not SEGMENT.fullmatch(f.name):
            continue
        try:
            with f.open(encoding="utf-8") as stream:
                stats["segments"] += 1
                for line in stream:
                    try:
                        v = json.loads(line)
                        t = num(v["t"])
                        if t is None or t <= 0:
                            raise ValueError
                        disk = v.get("resources", {}).get("disk") or {}
                        m = v.get("metrics") or {}
                        if t in rows:
                            stats["duplicate_timestamps"] += 1
                            continue
                        rows[t] = Sample(
                            t, v["state"], (v.get("docker") or {}).get("started"),
                            disk.get("name"), disk, m, num(v.get("gap")),
                            num((v.get("local") or {}).get("height")),
                            num((v.get("resources", {}).get("psi_stall_pct") or {}).get("io_some")))
                    except (AttributeError, KeyError, TypeError, ValueError):
                        stats["malformed"] += 1
        except FileNotFoundError:
            stats["rotated_during_read"] += 1
    return [rows[t] for t in sorted(rows)], stats


def metric(row, key):
    return num(row.m.get("l2chaindata_" + key))


def interval_rate(prev, row, max_step):
    r, w = num(row.io.get("read_mib_s")), num(row.io.get("write_mib_s"))
    elapsed = row.t - prev.t
    if (not 0 < elapsed <= max_step or not row.device or prev.device != row.device
            or prev.instance != row.instance or r is None or w is None or min(r, w) < 0):
        return None
    return r, w


def healthy(prev, row):
    l0 = metric(row, "tables_level0_sublevels")
    last, current = metric(prev, "compact_writedelay_counter"), metric(row, "compact_writedelay_counter")
    return prev.state == row.state == "ok" and l0 is not None and l0 < 8 and last == current and last is not None


def rolling(rows, max_step, durations):
    # A stored rate applies to the disk counter interval ending at that sample.
    # Integrate each complete duration without crossing missing samples or a restart.
    result = {s: [] for s in durations}
    times, reads, writes, unclean = [], [], [], []
    for prev, row in zip(rows, rows[1:]):
        rates = interval_rate(prev, row, max_step)
        if rates is None:
            times = []
            continue
        if not times:
            times, reads, writes, unclean = [prev.t], [0.0], [0.0], [0]
        elapsed = row.t - prev.t
        times.append(row.t)
        reads.append(reads[-1] + rates[0] * elapsed)
        writes.append(writes[-1] + rates[1] * elapsed)
        unclean.append(unclean[-1] + (not healthy(prev, row)))
        for seconds in durations:
            start = row.t - seconds
            if start < times[0]:
                continue
            j = bisect_right(times, start) - 1
            fraction = (start - times[j]) / (times[j + 1] - times[j])
            def avg(cumulative):
                return (cumulative[-1] - cumulative[j] -
                        fraction * (cumulative[j + 1] - cumulative[j])) / seconds
            result[seconds].append((row.t, avg(reads), avg(writes), unclean[-1] == unclean[j]))
    return result


def max_peak(points):
    if not points:
        return None
    t, r, w, _ = max(points, key=lambda p: p[1] + p[2])
    return {"end_sgt": sgt(t), "read": round(r, 2), "write": round(w, 2), "total": round(r + w, 2)}


def dist(values):
    vs = sorted(x for x in values if x is not None)
    if not vs:
        return None
    return [round(vs[math.ceil(len(vs) * p) - 1], 3) for p in (0.5, 0.95, 1)]


def total_io(row, unit):
    r, w = num(row.io.get("read_" + unit)), num(row.io.get("write_" + unit))
    return r + w if r is not None and w is not None else None


def ranges(rows):
    return {
        "samples": len(rows),
        "r_ms_p50_p95_max": dist(num(x.io.get("read_await_ms")) for x in rows),
        "w_ms_p50_p95_max": dist(num(x.io.get("write_await_ms")) for x in rows),
        "queue_p50_p95_max": dist(num(x.io.get("queue")) for x in rows),
        "total_iops_p50_p95_max": dist(total_io(x, "iops") for x in rows),
        "total_mib_s_p50_p95_max": dist(total_io(x, "mib_s") for x in rows),
        "io_psi_p50_p95_max": dist(x.io_psi for x in rows),
        "l0_p50_p95_max": dist(metric(x, "tables_level0_sublevels") for x in rows),
    }


def counter_delta(rows, key):
    if len(rows) < 2 or not rows[0].instance or any(x.instance != rows[0].instance for x in rows):
        return None
    vs = [metric(x, key) for x in rows]
    if any(x is None for x in vs) or any(b < a for a, b in zip(vs, vs[1:])):
        return None
    return vs[-1] - vs[0]


def report_case(rows, curves, max_step, case, emit):
    name, start, end = case
    before = [x for x in rows if start - 60 <= x.t < start]
    inside = [x for x in rows if start <= x.t < end]
    after = [x for x in rows if end <= x.t < end + 60]
    if not inside:
        emit("case_missing", {"case": name, "start_sgt": sgt(start), "end_sgt": sgt(end)})
        return
    context = before + inside + after
    gaps = sum(y.t - x.t > max_step for x, y in zip(context, context[1:]))
    upper = lambda v: max((x for x in v if x is not None), default=None)
    stall = counter_delta(context, "compact_writedelay_duration")
    out = counter_delta(context, "compact_output")
    emit("case", {"case": name, "start_sgt": sgt(start), "end_exclusive_sgt": sgt(end),
                  "max_gap": upper(x.gap for x in inside),
                  "local_head_first": inside[0].head, "local_head_last": inside[-1].head,
                  "context_missing_intervals": gaps, "context_stalls_delta": counter_delta(context, "stall_count_L0"),
                  "context_stall_seconds_delta": round(stall / 1e9, 3) if stall is not None else None,
                  "context_compacted_gib_delta": round(out / GIB, 2) if out is not None else None,
                  "case_max_total": {s: max_peak([p for p in points if start + s <= p[0] < end])
                                     for s, points in curves.items()},
                  "before_60s": ranges(before), "during": ranges(inside), "after_60s": ranges(after)})
    peak = max(inside, key=lambda row: row.gap if row.gap is not None else -math.inf)
    last = None
    last_emit = -math.inf
    for x in context:
        count = metric(x, "stall_count_L0")
        ended = metric(x, "compact_writedelay_duration")
        l0 = metric(x, "tables_level0_sublevels")
        debt, volume = metric(x, "compact_debt"), metric(x, "compact_output")
        changed = last is None or (count, ended, l0) != last
        if x is peak or x is context[-1] or changed or x.t - last_emit >= 10:
            emit("case_sample", {"case": name, "sgt": sgt(x.t)[11:23], "head": x.head,
                  "gap": x.gap, "l0": l0, "l0_stall_count": count,
                  "finished_stall_total_s": round(ended / 1e9, 3) if ended is not None else None,
                  "active_compactions": metric(x, "compact_inprogress"),
                  "debt_gib": round(debt / GIB, 2) if debt is not None else None,
                  "compacted_total_gib": round(volume / GIB, 2) if volume is not None else None,
                  **{k: num(x.io.get(k)) for k in ("read_mib_s", "write_mib_s", "read_await_ms",
                                                   "write_await_ms", "queue")}, "io_psi": x.io_psi})
            last_emit = x.t
        last = (count, ended, l0)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path, help="one node's nitro-sync-watch output directory")
    p.add_argument("--interval", type=float, default=2, help="collector sample interval (seconds)")
    p.add_argument("--threshold", type=float, default=190, help="sustained threshold, combined MiB/s")
    p.add_argument("--window", action="append", default=[], metavar="NAME,START,END",
                   help="incident window in SGT if timezone is omitted; can repeat")
    args = p.parse_args()
    if not (0 < args.interval <= 10 and 0 < args.threshold < 10**7):
        p.error("invalid interval or threshold")
    try:
        cases = [parse_window(v) for v in args.window]
        rows, stats = load(args.directory)
    except (OSError, ValueError, OverflowError) as exc:
        p.exit(1, str(exc) + "\n")
    if not rows:
        p.exit(1, "No valid sync-watch samples found\n")
    max_step = args.interval * 1.75
    curves = rolling(rows, max_step, (10, 30, 60))
    def emit(kind, data):
        print(json.dumps(dict(kind=kind, node=args.directory.name, **data), separators=(",", ":"), allow_nan=False))
    emit("coverage", dict(stats, samples=len(rows), first_sgt=sgt(rows[0].t), last_sgt=sgt(rows[-1].t),
                          devices=sorted({x.device for x in rows if x.device}), max_sample_gap_s=max_step))
    by_time = {x.t: x for x in rows}
    for seconds, points in curves.items():
        clean = [x for x in points if x[3]]
        clean_over = [x for x in clean if x[1] + x[2] + 1e-7 >= args.threshold]
        emit("sustained", {"seconds": seconds, "threshold_mib_s": args.threshold,
              "window_samples": len(points), "healthy_window_samples": len(clean),
              "windows_ge_threshold": sum(p[1] + p[2] + 1e-7 >= args.threshold for p in points),
              "healthy_windows_ge_threshold": len(clean_over),
              "healthy_above_threshold_end_metrics": ranges([by_time[x[0]] for x in clean_over]),
              "peak": max_peak(points), "healthy_peak": max_peak(clean)})
    for case in cases:
        report_case(rows, curves, max_step, case, emit)


if __name__ == "__main__":
    main()
