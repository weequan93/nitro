#!/usr/bin/env python3
"""Bundle existing Nitro evidence around a Singapore-local incident window."""
import argparse
from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tarfile
import tempfile


def instant(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def bundle(roots, start, end, out, container, run_logs=True):
    out.mkdir(parents=True, exist_ok=True)
    report = {"host": socket.gethostname(), "window_start_utc": start.isoformat(),
              "window_end_utc": end.isoformat(), "sources": {}, "logs": {}}
    for index, root in enumerate(roots):
        dest = out / f"source-{index}-{root.name}"
        dest.mkdir()
        status = {"root": str(root), "exists": root.is_dir(), "metric_samples": 0,
                  "incidents": 0, "baselines": 0, "warnings": []}
        report["sources"][str(root)] = status
        with (dest / "metrics-window.jsonl").open("w") as target:
            day = start.date()
            while day <= end.date():
                for suffix in (".jsonl", ".jsonl.gz"):
                    file = root / "metrics" / ("metrics-" + day.isoformat() + suffix)
                    if not file.is_file():
                        continue
                    try:
                        with (gzip.open(file, "rt") if suffix.endswith(".gz") else file.open()) as source:
                            for line in source:
                                try:
                                    record = json.loads(line)
                                    ts = instant(record["timestamp"])
                                except (ValueError, KeyError, TypeError):
                                    continue
                                if start <= ts < end:
                                    target.write(line)
                                    status["metric_samples"] += 1
                    except (OSError, EOFError) as exc:
                        status["warnings"].append(f"{file.name}: {type(exc).__name__}; complete records retained")
                day += timedelta(days=1)
        logfile = root / "collector.log"
        if logfile.is_file():
            with logfile.open(errors="replace") as source, (dest / "collector-window.log").open("w") as target:
                for line in source:
                    try:
                        ts = instant(line.split()[0])
                    except (ValueError, IndexError):
                        continue
                    if start <= ts < end:
                        target.write(line)
        for prefix, counter, metadata in (("incident-", "incidents", "capture.json"),
                                          ("baseline-", "baselines", "status.json")):
            for folder in sorted(root.glob(prefix + "*")):
                if not folder.is_dir() or folder.is_symlink():
                    continue
                meta = folder / metadata
                if prefix == "incident-" and not meta.exists():
                    meta = folder / "initial-sample" / "status.json"
                try:
                    ts = instant(json.loads(meta.read_text())["timestamp"])
                    if start <= ts < end:
                        shutil.copytree(folder, dest / folder.name, symlinks=True)
                        status[counter] += 1
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    status["warnings"].append(f"{folder.name}: {type(exc).__name__}")
    if run_logs:
        def utc_text(value):
            return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        commands = {
            "node.log": ["docker", "logs", "--timestamps", "--since", utc_text(start),
                         "--until", utc_text(end), container],
            "kernel.log": ["journalctl", "-k", "--no-pager", "--output", "short-iso", "--utc",
                           "--since", start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                           "--until", end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")],
        }
        for name, command in commands.items():
            try:
                with (out / name).open("wb") as target:
                    result = subprocess.run(command, stdout=target, stderr=subprocess.STDOUT, timeout=30)
                report["logs"][name] = {"exit_code": result.returncode}
            except (OSError, subprocess.TimeoutExpired) as exc:
                report["logs"][name] = {"error": type(exc).__name__}
    (out / "bundle.json").write_text(json.dumps(report, indent=2) + "\n")
    archive = Path(str(out) + ".tar.gz")
    with tarfile.open(archive, "w:gz") as target:
        target.add(out, arcname=out.name)
    return archive, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-start", required=True, help="Singapore time, e.g. 2026-10-12T22:04:00")
    parser.add_argument("--local-end", required=True)
    parser.add_argument("--padding-minutes", type=int, default=5)
    parser.add_argument("--root", type=Path, action="append")
    parser.add_argument("--container", default="node-nitro-1")
    args = parser.parse_args()
    sg = timezone(timedelta(hours=8))
    first, last = instant(args.local_start), instant(args.local_end)
    first = first.replace(tzinfo=sg) if first.tzinfo is None else first
    last = last.replace(tzinfo=sg) if last.tzinfo is None else last
    if last <= first or args.padding_minutes < 0:
        parser.error("end must be after start; padding must be nonnegative")
    padding = timedelta(minutes=args.padding_minutes)
    start, end = (first-padding).astimezone(timezone.utc), (last+padding).astimezone(timezone.utc)
    roots = args.root or [Path("/var/tmp/nitro-node-monitor"), Path("/var/tmp/nitro-sync-evidence")]
    host = "".join(c if c.isalnum() or c in "-_." else "_" for c in socket.gethostname())
    out = Path(tempfile.mkdtemp(prefix=f"nitro-stall-{first:%Y%m%d-%H%M}-{host}-", dir="/var/tmp"))
    archive, report = bundle(roots, start, end, out, args.container)
    print(f"UTC window: {start.isoformat()} to {end.isoformat()}")
    for root, status in report["sources"].items():
        print(f"{root}: exists={status['exists']} samples={status['metric_samples']} "
              f"incidents={status['incidents']} baselines={status['baselines']}")
    print("Log collection:", json.dumps(report["logs"]))
    print("ARCHIVE:", archive)
    print("Existing evidence copied; the monitor and Nitro were not stopped.")


if __name__ == "__main__":
    main()
