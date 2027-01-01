#!/usr/bin/env python3
"""Summarize per-node and time-aligned total Nitro disk I/O from TSV exports."""
import argparse
import collections
import gzip
import json
import math
from pathlib import Path
from typing import NamedTuple


class Sample(NamedTuple):
    epoch: float
    sgt: str
    state: str
    read: int
    write: int

    @property
    def total(self):
        return self.read + self.write


def load(path):
    reader = gzip.open if path.suffix == ".gz" else open
    rows = []
    with reader(path, "rt", encoding="utf-8") as src:
        for line_no, line in enumerate(src, 1):
            try:
                epoch, sgt, state, read, write = line.rstrip("\n").split("\t")
                numbers = tuple(float(x) for x in (epoch, read, write))
                if not all(math.isfinite(n) and n >= 0 for n in numbers) or not sgt or not state:
                    raise ValueError
                t, r, w = numbers
                # The collector publishes rates to hundredths of a MiB/s.
                rows.append(Sample(t, sgt, state, round(r * 100), round(w * 100)))
            except ValueError as exc:
                raise ValueError(f"{path.name}:{line_no}: invalid I/O sample") from exc
    rows.sort(key=lambda row: row.epoch)
    if not rows or any(x.epoch == y.epoch for x, y in zip(rows, rows[1:])):
        raise ValueError(f"{path.name}: missing samples or duplicate timestamps")
    return rows


def align(left, right, tolerance):
    i = j = 0
    while i < len(left) and j < len(right):
        a, b = left[i], right[j]
        diff = a.epoch - b.epoch
        if abs(diff) <= tolerance:
            yield a, b
            i += 1
            j += 1
        elif diff < 0:
            i += 1
        else:
            j += 1


def describe(sample):
    return {"sgt": sample.sgt, "state": sample.state, "read_mib_s": sample.read / 100,
            "write_mib_s": sample.write / 100, "total_mib_s": sample.total / 100}


def report(kind, rows, threshold):
    info = {"scope": kind, "samples": len(rows), "threshold_mib_s": threshold / 100}
    if not rows:
        return info
    totals = sorted(s.total for s in rows)
    over = [s for s in rows if s.total >= threshold]
    over_ok = [s for s in over if s.state == "ok"]
    info.update(first_sgt=rows[0].sgt, last_sgt=rows[-1].sgt,
                gaps_over_4s=sum(b.epoch - a.epoch > 4.05 for a, b in zip(rows, rows[1:])),
                p95_total_mib_s=totals[math.ceil(0.95 * len(totals)) - 1] / 100,
                p99_total_mib_s=totals[math.ceil(0.99 * len(totals)) - 1] / 100,
                read_peak=describe(max(rows, key=lambda s: s.read)),
                write_peak=describe(max(rows, key=lambda s: s.write)),
                total_peak=describe(max(rows, key=lambda s: s.total)),
                at_or_above_threshold=len(over),
                at_or_above_threshold_by_state=dict(collections.Counter(s.state for s in over)),
                ok_samples=sum(s.state == "ok" for s in rows),
                highest_ok_at_or_above_threshold=describe(max(over_ok, key=lambda s: s.total)) if over_ok else None)
    return info


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("files", type=Path, nargs="+", help="one or two nodes' TSV or TSV.gz files")
    p.add_argument("--pair-seconds", type=float, default=1.0, help="maximum clock skew between paired samples")
    p.add_argument("--single-threshold", type=float, default=195.16, metavar="MIB/S")
    p.add_argument("--pair-threshold", type=float, default=337.09, metavar="MIB/S")
    a = p.parse_args()
    if len(a.files) > 2 or len({p.resolve() for p in a.files}) != len(a.files):
        p.error("supply one or two distinct files")
    if not 0 < a.pair_seconds <= 1 or not all(math.isfinite(x) and 0 < x < 10**7
                                             for x in (a.single_threshold, a.pair_threshold)):
        p.error("pair tolerance must be in (0,1] seconds and thresholds must be positive")
    try:
        sets = [load(f) for f in a.files]
    except (OSError, EOFError, ValueError) as exc:
        p.exit(1, f"{exc}\n")
    for f, rows in zip(a.files, sets):
        print(json.dumps(report(f.name, rows, round(a.single_threshold * 100))))
    if len(sets) == 2:
        pairs = list(align(*sets, a.pair_seconds))
        joint = [Sample(max(x.epoch, y.epoch), max(x.sgt, y.sgt),
                        "ok" if x.state == y.state == "ok" else f"{x.state}/{y.state}",
                        x.read + y.read, x.write + y.write) for x, y in pairs]
        info = report("paired", joint, round(a.pair_threshold * 100))
        info.update(left=a.files[0].name, right=a.files[1].name,
                    pair_tolerance_s=a.pair_seconds,
                    unpaired_left=len(sets[0])-len(pairs), unpaired_right=len(sets[1])-len(pairs))
        if pairs:
            peak = max(pairs, key=lambda pair: pair[0].total + pair[1].total)
            info["peak_components"] = [describe(s) for s in peak]
            info["peak_pair_skew_s"] = round(abs(peak[0].epoch-peak[1].epoch), 3)
        print(json.dumps(info))


if __name__ == "__main__":
    main()
