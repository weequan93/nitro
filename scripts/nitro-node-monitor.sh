#!/usr/bin/env bash
# Standalone Nitro + Linux hardware monitor. Embedded Python collector below.
set -euo pipefail
action="${1:-start}"
output_dir="${2:-/var/tmp/nitro-node-monitor}"
session="${NITRO_MONITOR_SESSION:-nitro-monitor}"
if [[ "$action" == "help" || "$action" == "--help" ]]; then
  cat <<'HELP'
Usage: bash nitro-node-monitor.sh [check|start|status|stop|capture] [output-directory]

Run on the Linux Docker host as root. Requires Python 3, Docker, GNU screen,
host curl and nsenter (util-linux); no Python packages are needed.

Defaults for this Deriw node:
  HTTP RPC: http://127.0.0.1:8449
  Metrics:  http://127.0.0.1:6070
  pprof:    http://127.0.0.1:6071 INSIDE container node-nitro-1
  Hardware/metrics interval: 5 seconds
  Halt trigger: 10 seconds; capture cooldown: 300 seconds
  Goroutine baseline: every 60 seconds
  Output: /var/tmp/nitro-node-monitor

Override with NITRO_MONITOR_RPC, NITRO_MONITOR_METRICS, NITRO_MONITOR_PPROF,
NITRO_MONITOR_CONTAINER, NITRO_MONITOR_DISK_PATH, NITRO_MONITOR_INTERVAL,
NITRO_MONITOR_STALL_SECONDS, NITRO_MONITOR_CPU_SECONDS, NITRO_MONITOR_COOLDOWN,
NITRO_MONITOR_BASELINE_INTERVAL, NITRO_MONITOR_SESSION, NITRO_MONITOR_REFERENCE_RPC,
NITRO_MONITOR_PARENT_RPC (optional parent-chain RPC).

Writes compressed daily metrics/hardware JSONL, snapshot directories,
goroutine baselines, incident profiles and node/kernel logs. Runs in screen,
survives SSH logout, and needs starting again after host reboot/process exit.
It does not restart or reconfigure Nitro. Profiles use the current Docker PID's
network namespace; no published pprof port or container curl is required.
HELP
  exit 0
fi
[[ "$session" =~ ^[a-zA-Z0-9_-]+$ ]] || { echo "Invalid screen session name." >&2; exit 1; }
session_exists() {
  local sessions
  sessions="$(screen -ls 2>/dev/null || true)"
  awk -v name="$session" '$1 ~ /^[0-9]+\./ { entry=$1; sub(/^[0-9]+\./,"",entry); if(entry==name) found=1 } END {exit !found}' <<< "$sessions"
}
if [[ "$action" == "status" ]]; then
  screen -ls || true
  tail -n 10 "$output_dir/collector.log" 2>/dev/null || true
  exit 0
fi
if [[ "$action" == "stop" ]]; then
  command -v screen >/dev/null || { echo "GNU screen is required." >&2; exit 1; }
  screen -wipe "$session" >/dev/null 2>&1 || true
  if ! session_exists; then
    echo "Screen session $session is already stopped."
    exit 0
  fi
  screen -S "$session" -X quit
  echo "Waiting for screen session $session to stop (up to 60 seconds)..."
  for ((attempt=0; attempt<60; attempt++)); do
    screen -wipe "$session" >/dev/null 2>&1 || true
    if ! session_exists; then
      echo "Stopped screen session: $session"
      exit 0
    fi
    sleep 1
  done
  echo "Screen session $session still exists. Inspect screen -ls and collector.log before restarting." >&2
  exit 1
fi
case "$action" in check|start|capture) ;; *) echo "Use check, start, status, stop, capture or help." >&2; exit 1 ;; esac
for program in python3 docker nsenter curl; do
  command -v "$program" >/dev/null || { echo "Missing host command: $program" >&2; exit 1; }
done
if [[ "$action" == "start" ]]; then
  command -v screen >/dev/null || { echo "GNU screen is required." >&2; exit 1; }
  screen -wipe "$session" >/dev/null 2>&1 || true
  if session_exists; then
    echo "Screen session $session already exists. Use status or stop first." >&2
    exit 1
  fi
fi
umask 077
mkdir -p -- "$output_dir/.collector"
output_dir="$(cd -- "$output_dir" && pwd)"
collector="$output_dir/.collector/collector.py"
cat > "$collector" <<'NITRO_EMBEDDED_PYTHON'
#!/usr/bin/env python3
"""Bounded Nitro sync evidence collection. Python standard library only."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request


MAX_RESPONSE = 64 * 1024 * 1024


def command_output(command, timeout, merge_stderr=False):
    """Bound runtime and read size without buffering subprocess output in RAM."""
    started = time.monotonic()
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(command, stdout=output,
                                    stderr=subprocess.STDOUT if merge_stderr else subprocess.DEVNULL,
                                    timeout=timeout, check=False)
            if result.returncode:
                return {"error": "CommandFailed", "exit_code": result.returncode,
                        "seconds": time.monotonic() - started}
            output.seek(0)
            body = output.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            return {"error": "ResponseTooLarge", "seconds": time.monotonic() - started}
        return {"result": body, "seconds": time.monotonic() - started}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": type(exc).__name__, "seconds": time.monotonic() - started}


def docker_state(container, timeout):
    template = ('{"id":{{json .Id}},"pid":{{.State.Pid}},"running":{{.State.Running}},'
                '"started_at":{{json .State.StartedAt}},"restart_count":{{.RestartCount}}}')
    value = command_output(["docker", "inspect", "--format", template, container], timeout)
    body = value.pop("result", None)
    if body is not None:
        try:
            value["state"] = json.loads(body)
        except ValueError:
            value["error"] = "InvalidDockerState"
    return value


def container_processes(container, timeout):
    # This image can run consensus/execution as separate processes. The Docker
    # init PID alone may describe only a wrapper, so retain every process too.
    value = command_output(["docker", "top", container, "-eo", "pid,ppid,comm"], timeout)
    body = value.pop("result", None)
    if body is None:
        return value
    value["processes"] = {}
    for line in body.decode("utf-8", errors="replace").splitlines()[1:129]:
        fields = line.split(None, 2)
        if len(fields) != 3 or not fields[0].isdigit():
            continue
        pid = int(fields[0])
        entry = {"parent_pid": fields[1], "name": fields[2], "raw": {}}
        for name in ("stat", "status", "io"):
            try:
                entry["raw"][name] = Path(f"/proc/{pid}/{name}").read_text()
            except OSError as exc:
                entry["raw"][name] = {"error": type(exc).__name__}
        try:
            entry["fd_count"] = len(list(Path(f"/proc/{pid}/fd").iterdir()))
        except OSError as exc:
            entry["fd_count"] = {"error": type(exc).__name__}
        value["processes"][str(pid)] = entry
    return value


def profile_request(args, path, timeout):
    url = args.pprof.rstrip("/") + "/debug/pprof/" + path
    if not args.pprof_netns:
        return request(url, timeout)
    state = docker_state(args.container, args.timeout)
    pid = state.get("state", {}).get("pid", 0)
    if not state.get("state", {}).get("running") or pid <= 0:
        return {"error": "ContainerUnavailable", "container": state}
    # Enter only the current container network namespace; use the HOST curl.
    # Refresh PID for every request so a container restart is not cached forever.
    value = command_output(["nsenter", "--target", str(pid), "--net", "curl",
                            "--fail", "--silent", "--show-error", "--max-time",
                            str(timeout), "--", url], timeout + 2)
    value["container_id"] = state["state"]["id"]
    value["container_pid"] = pid
    return value


def request(url, timeout, method=None):
    started = time.monotonic()
    try:
        payload = None if method is None else json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": []}
        ).encode()
        req = urllib.request.Request(url, data=payload, headers={
            "Content-Type": "application/json" if payload else "text/plain"
        })
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE + 1)
        if len(body) > MAX_RESPONSE:
            raise ValueError("response exceeds 64 MiB")
        if method:
            body = json.loads(body)
            if "error" in body:
                return {"error": body["error"], "seconds": time.monotonic() - started}
            body = body["result"]
        return {"result": body, "seconds": time.monotonic() - started}
    except Exception as exc:
        # Do not print endpoint URLs, which may contain API credentials.
        result = {"error": type(exc).__name__, "seconds": time.monotonic() - started}
        if isinstance(exc, urllib.error.HTTPError):
            result["http_status"] = exc.code
        elif isinstance(exc, urllib.error.URLError):
            result["reason_type"] = type(exc.reason).__name__
        return result


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def trim(root, prefix, keep):
    # Only remove directories created by this collector, under its output root.
    entries = sorted(p for p in root.glob(prefix + "*") if p.is_dir() and not p.is_symlink())
    for path in entries[:-keep]:
        shutil.rmtree(path)


def new_directory(root, prefix):
    return Path(tempfile.mkdtemp(prefix=prefix + str(time.time_ns()) + "-", dir=root))


def host_snapshot(pid):
    paths = ["/proc/stat", "/proc/loadavg", "/proc/meminfo", "/proc/vmstat", "/proc/diskstats",
             "/proc/net/dev", "/proc/net/snmp", "/proc/net/netstat", "/proc/sys/fs/file-nr",
             "/proc/pressure/cpu", "/proc/pressure/memory", "/proc/pressure/io"]
    if pid:
        paths += [f"/proc/{pid}/{name}" for name in ("stat", "status", "io", "limits", "cgroup")]
    result = {}
    for name in paths:
        try:
            result[name] = Path(name).read_text()
        except OSError as exc:
            result[name] = {"error": type(exc).__name__}
    return result


def cgroup_snapshot(pid):
    """Capture both common cgroup versions from the host PID namespace."""
    result = {}
    try:
        memberships = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
        mounts = Path("/proc/mounts").read_text().splitlines()
        for entry in memberships:
            _, controllers, relative = entry.split(":", 2)
            if not controllers:
                base = Path("/sys/fs/cgroup")
                names = ("cpu.stat", "cpu.max", "cpu.pressure", "memory.current", "memory.max",
                         "memory.swap.current", "memory.swap.max", "memory.events", "memory.stat",
                         "memory.pressure", "io.stat", "io.pressure", "pids.current", "pids.max")
            else:
                base = None
                for mount in mounts:
                    fields = mount.split()
                    if len(fields) > 3 and fields[2] == "cgroup" and set(controllers.split(",")) <= set(fields[3].split(",")):
                        base = Path(fields[1])
                        break
                if base is None:
                    continue
                names = ("cpu.stat", "cpu.cfs_quota_us", "cpu.cfs_period_us", "cpuacct.usage",
                         "memory.usage_in_bytes", "memory.limit_in_bytes", "memory.failcnt",
                         "memory.oom_control", "memory.stat", "pids.current", "pids.max",
                         "blkio.throttle.io_service_bytes", "blkio.throttle.io_serviced")
            directory = (base / relative.lstrip("/")).resolve()
            if directory != base.resolve() and base.resolve() not in directory.parents:
                continue
            files = {}
            for name in names:
                file = directory / name
                if file.is_file():
                    try:
                        files[name] = file.read_text()
                    except OSError as exc:
                        files[name] = {"error": type(exc).__name__}
            result[controllers or "v2"] = {"path": str(directory), "files": files}
    except (OSError, ValueError) as exc:
        result["error"] = type(exc).__name__
    return result


def hardware_snapshot(args, previous):
    now = time.monotonic()
    pid = args.pid
    result = {"timestamp": timestamp()}
    if args.container:
        result["container"] = docker_state(args.container, args.timeout)
        state = result["container"].get("state", {})
        pid = state.get("pid") if state.get("running") else None
        if pid:
            result["container_processes"] = container_processes(args.container, args.timeout)
    raw = host_snapshot(pid)
    result["raw"] = raw
    if pid:
        result["cgroups"] = cgroup_snapshot(pid)
        try:
            result["process_fd_count"] = len(list(Path(f"/proc/{pid}/fd").iterdir()))
        except OSError as exc:
            result["process_fd_count"] = {"error": type(exc).__name__}
    result["filesystems"] = {}
    for name in args.disk_path or ["/"]:
        try:
            usage = os.statvfs(name)
            device = os.stat(name).st_dev
            result["filesystems"][name] = {
                "total_bytes": usage.f_blocks * usage.f_frsize,
                "available_bytes": usage.f_bavail * usage.f_frsize,
                "total_inodes": usage.f_files, "available_inodes": usage.f_favail,
                "device": f"{os.major(device)}:{os.minor(device)}"}
        except OSError as exc:
            result["filesystems"][name] = {"error": type(exc).__name__}
    current = {"time": now, "disks": {}, "networks": {}}
    duration = now - previous.get("time", now)
    try:
        cpu = [int(value) for value in raw["/proc/stat"].splitlines()[0].split()[1:9]]
        current["cpu"] = cpu
        if "cpu" in previous:
            delta = [a-b for a,b in zip(cpu, previous["cpu"])]
            total = sum(delta)
            if total > 0 and min(delta) >= 0:
                result["cpu_percent"] = {"busy": 100*(total-delta[3]-delta[4])/total,
                                         "iowait": 100*delta[4]/total, "steal": 100*delta[7]/total}
    except (AttributeError, KeyError, ValueError, IndexError):
        pass
    result["disk_rates"] = {}
    disk_text = raw.get("/proc/diskstats")
    for line in disk_text.splitlines() if isinstance(disk_text, str) else []:
        fields = line.split()
        if len(fields) < 14 or fields[2].startswith(("loop", "ram")):
            continue
        values = [int(value) for value in fields[3:14]]
        device = fields[2]
        current["disks"][device] = values
        old = previous.get("disks", {}).get(device)
        if old is None or duration <= 0:
            continue
        delta = [a-b for a,b in zip(values, old)]
        if any(delta[i] < 0 for i in (0, 2, 3, 4, 6, 7, 9, 10)):
            continue
        result["disk_rates"][device] = {
            "device": f"{fields[0]}:{fields[1]}", "read_iops": delta[0]/duration,
            "write_iops": delta[4]/duration, "read_bytes_sec": delta[2]*512/duration,
            "write_bytes_sec": delta[6]*512/duration,
            "read_await_ms": delta[3]/delta[0] if delta[0] else None,
            "write_await_ms": delta[7]/delta[4] if delta[4] else None,
            "io_busy_percent": delta[9]/duration/10, "average_queue": delta[10]/duration/1000,
            "inflight": values[8]}
    result["network_rates"] = {}
    net_text = raw.get("/proc/net/dev")
    for line in net_text.splitlines() if isinstance(net_text, str) else []:
        if ":" not in line:
            continue
        name, counters = line.split(":", 1)
        name = name.strip()
        values = [int(value) for value in counters.split()]
        current["networks"][name] = values
        old = previous.get("networks", {}).get(name)
        if old is None or duration <= 0:
            continue
        delta = [a-b for a,b in zip(values, old)]
        if min(delta) < 0:
            continue
        result["network_rates"][name] = {
            "rx_bytes_sec": delta[0]/duration, "tx_bytes_sec": delta[8]/duration,
            "rx_errors_delta": delta[2], "rx_drops_delta": delta[3],
            "tx_errors_delta": delta[10], "tx_drops_delta": delta[11]}
    if pid:
        try:
            text = raw[f"/proc/{pid}/stat"]
            fields = text[text.rfind(")")+2:].split()
            process = {"identity": (pid, fields[19]), "ticks": int(fields[11])+int(fields[12])}
            current["process"] = process
            old = previous.get("process")
            if old and old["identity"] == process["identity"] and duration > 0:
                delta = process["ticks"] - old["ticks"]
                if delta >= 0:
                    result["process_cpu_percent_one_core"] = 100*delta/os.sysconf("SC_CLK_TCK")/duration
        except (AttributeError, KeyError, IndexError, ValueError, OSError):
            pass
    current["cgroups"] = {}
    result["cgroup_counter_deltas"] = {}
    for group in result.get("cgroups", {}).values():
        if not isinstance(group, dict):
            continue
        for name in ("cpu.stat", "memory.events", "memory.oom_control"):
            text = group["files"].get(name)
            if not isinstance(text, str):
                continue
            for line in text.splitlines():
                fields = line.split()
                if len(fields) != 2:
                    continue
                try:
                    value = int(fields[1])
                except ValueError:
                    continue
                key = group["path"] + "/" + name + ":" + fields[0]
                current["cgroups"][key] = value
                old = previous.get("cgroups", {}).get(key)
                if old is not None and value >= old:
                    result["cgroup_counter_deltas"][key] = value-old
    result["interval_seconds"] = duration if duration > 0 else None
    previous.clear()
    previous.update(current)
    return result


def collect_sample(args, root, hardware_state=None):
    folder = new_directory(root, "sample-")
    jobs = [("local." + method, args.rpc, method) for method in (
        "eth_blockNumber", "eth_syncing", "eth_chainId", "web3_clientVersion")]
    if args.reference_rpc:
        jobs += [("reference." + method, args.reference_rpc, method)
                 for method in ("eth_blockNumber", "eth_chainId")]
    if args.parent_rpc:
        jobs.append(("parent.eth_blockNumber", args.parent_rpc, "eth_blockNumber"))
    jobs.append(("metrics", args.metrics.rstrip("/") + "/debug/metrics/prometheus", None))
    data = {"timestamp": timestamp()}
    with ThreadPoolExecutor(max_workers=len(jobs)+1) as pool:
        hardware_future = pool.submit(hardware_snapshot, args, hardware_state if hardware_state is not None else {}) if args.hardware else None
        futures = [(name, pool.submit(request, url, args.timeout, method))
                   for name, url, method in jobs]
        for name, future in futures:
            data[name] = future.result()
        if hardware_future is not None:
            data["hardware"] = hardware_future.result()
    metrics = data["metrics"].pop("result", None)
    if metrics is not None:
        with gzip.open(folder / "metrics.prom.gz", "wb") as output:
            output.write(metrics)
    if args.pid:
        data["host"] = host_snapshot(args.pid)
    if args.metrics_log_dir:
        args.metrics_log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        suffix = ".jsonl.gz" if args.compress_metrics_log else ".jsonl"
        logfile = args.metrics_log_dir / ("metrics-" + data["timestamp"][:10] + suffix)
        record = dict(data)
        record["prometheus"] = metrics.decode("utf-8", errors="replace") if metrics is not None else None
        with (gzip.open(logfile, "at", encoding="utf-8") if args.compress_metrics_log else logfile.open("a")) as output:
            output.write(json.dumps(record) + "\n")
        logs = [path for pattern in ("metrics-????-??-??.jsonl", "metrics-????-??-??.jsonl.gz")
                for path in args.metrics_log_dir.glob(pattern)]
        dates = sorted(set(path.name[8:18] for path in logs))
        for old in logs:
            if old.name[8:18] in dates[:-args.keep_metric_files] and old.is_file() and not old.is_symlink():
                old.unlink()
    write_json(folder / "status.json", data)
    trim(root, "sample-", args.keep_samples)
    return folder, data


def rpc_int(data, key):
    try:
        return int(data[key]["result"], 16)
    except (KeyError, TypeError, ValueError):
        return None


def capture(args, root, sample, reason):
    folder = new_directory(root, "incident-")
    shutil.copytree(sample, folder / "initial-sample")
    data = {"timestamp": timestamp(), "reason": reason, "requests": {}, "logs": {}}

    def save_log(name, command):
        value = command_output(command, args.timeout+5, merge_stderr=True)
        body = value.pop("result", None)
        if body is not None:
            with gzip.open(folder / name, "wb") as output:
                output.write(body)
        value["timestamp"] = timestamp()
        return name, value

    def save(name, path, timeout):
        value = profile_request(args, path, timeout)
        body = value.pop("result", None)
        if body is not None:
            (folder / name).write_bytes(body)
        value["timestamp"] = timestamp()
        return name, value

    def stacks():
        results = []
        for i in range(3):
            if i:
                time.sleep(args.stack_interval)
            results.append(save(f"goroutines-{i}.txt", "goroutine?debug=2", args.timeout))
        return results

    with ThreadPoolExecutor(max_workers=8) as pool:
        stack_future = pool.submit(stacks)
        futures = [pool.submit(save, "heap.pprof", "heap", args.timeout),
                   pool.submit(save, "goroutines.pprof", "goroutine", args.timeout),
                   pool.submit(save, "block.pprof", "block", args.timeout),
                   pool.submit(save, "mutex.pprof", "mutex", args.timeout)]
        if args.cpu_seconds:
            futures.append(pool.submit(save, "cpu.pprof", f"profile?seconds={args.cpu_seconds}",
                                       args.cpu_seconds + args.timeout))
        log_futures = []
        if args.container:
            log_futures.append(pool.submit(save_log, "node-before.log.gz", ["docker", "logs", "--timestamps",
                                           "--since", f"{args.log_seconds}s", "--tail", "5000", args.container]))
        if args.hardware:
            log_futures.append(pool.submit(save_log, "kernel-before.log.gz", ["journalctl", "-k", "--no-pager",
                                           "--output", "short-iso", "--since", f"{args.log_seconds} seconds ago"]))
        for future in futures:
            name, value = future.result()
            data["requests"][name] = value
        for name, value in stack_future.result():
            data["requests"][name] = value
        for future in log_futures:
            name, value = future.result()
            data["logs"][name] = value
    if args.container:
        name, value = save_log("node-after.log.gz", ["docker", "logs", "--timestamps", "--since",
                                                    data["timestamp"], "--tail", "5000", args.container])
        data["logs"][name] = value
    if args.hardware:
        name, value = save_log("kernel-after.log.gz", ["journalctl", "-k", "--no-pager", "--output",
                                                      "short-iso", "--since", data["timestamp"]])
        data["logs"][name] = value
    write_json(folder / "capture.json", data)
    trim(root, "incident-", args.keep_incidents)
    print(f"{timestamp()} captured {folder}", flush=True)


def positive(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def nonnegative(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def baseline(args, root):
    folder = new_directory(root, "baseline-")
    value = profile_request(args, "goroutine?debug=2", args.timeout)
    body = value.pop("result", None)
    if body is not None:
        with gzip.open(folder / "goroutines.txt.gz", "wb") as output:
            output.write(body)
    value["timestamp"] = timestamp()
    write_json(folder / "status.json", value)
    trim(root, "baseline-", args.keep_baselines)
    print(f"{timestamp()} pprof_baseline={'ok' if body is not None else value.get('error')} path={folder}", flush=True)


def main():
    # Service managers stop jobs with SIGTERM. Finish any in-flight capture.
    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, stop)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rpc", default="http://127.0.0.1:8547")
    parser.add_argument("--reference-rpc", help="healthy peer on the SAME chain; enables stall detection")
    parser.add_argument("--parent-rpc", help="parent-chain RPC; record its height and request latency")
    parser.add_argument("--metrics", default="http://127.0.0.1:6070", help="metrics server base URL")
    parser.add_argument("--pprof", default="http://127.0.0.1:6071", help="pprof server base URL")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--interval", type=positive, default=15)
    parser.add_argument("--timeout", type=positive, default=5)
    parser.add_argument("--stall-seconds", type=positive, default=120)
    parser.add_argument("--cooldown", type=positive, default=900)
    parser.add_argument("--stack-interval", type=positive, default=10)
    parser.add_argument("--cpu-seconds", type=int, choices=range(0, 61), default=30, metavar="0..60")
    parser.add_argument("--keep-samples", type=positive, default=5760)
    parser.add_argument("--keep-incidents", type=positive, default=24)
    parser.add_argument("--metrics-log-dir", type=Path,
                        help="also append timestamped metrics/RPC records to daily JSONL files (UTC)")
    parser.add_argument("--keep-metric-files", type=positive, default=7,
                        help="number of daily metrics files to keep")
    parser.add_argument("--pid", type=positive, help="Nitro PID visible to this collector; adds Linux /proc samples")
    parser.add_argument("--hardware", action="store_true", help="collect Linux host and container resource status")
    parser.add_argument("--container", help="Nitro Docker container; discovers host PID each sample")
    parser.add_argument("--disk-path", action="append", help="filesystem to monitor; may be repeated")
    parser.add_argument("--pprof-netns", action="store_true", help="use host nsenter/curl in Docker container network namespace")
    parser.add_argument("--capture-on-idle", action="store_true", help="capture an unchanged head even without a reference")
    parser.add_argument("--capture-on-rpc-error", action="store_true", help="capture sustained RPC failures after a successful height query")
    parser.add_argument("--baseline-interval", type=nonnegative, default=0, help="seconds between goroutine baselines; 0 disables")
    parser.add_argument("--keep-baselines", type=positive, default=1440)
    parser.add_argument("--log-seconds", type=positive, default=300, help="pre-incident log window; node logs also limited to 5000 lines")
    parser.add_argument("--compress-metrics-log", action="store_true", help="append daily records to .jsonl.gz files")
    parser.add_argument("--once", action="store_true", help="one status sample, then exit")
    parser.add_argument("--capture", action="store_true", help="capture profiles now, then exit")
    parser.add_argument("--check", action="store_true", help="test RPC, metrics, hardware and pprof once; exit nonzero on required failures")
    args = parser.parse_args()
    if args.pprof_netns and not args.container:
        parser.error("--pprof-netns requires --container")
    if args.pprof_netns:
        for program in ("docker", "nsenter", "curl"):
            if shutil.which(program) is None:
                parser.error(f"--pprof-netns requires host {program}")
    args.out.mkdir(parents=True, exist_ok=True, mode=0o700)
    if args.check:
        folder, data = collect_sample(args, args.out, {})
        failures = []
        for name in ("local.eth_blockNumber", "local.eth_syncing", "local.eth_chainId", "local.web3_clientVersion", "metrics"):
            value = data[name]
            if "error" in value:
                failures.append(name)
            print(f"{name}: {value.get('error', 'ok')}", flush=True)
        if args.hardware:
            hardware = data["hardware"]
            if not isinstance(hardware["raw"].get("/proc/stat"), str):
                failures.append("Linux /proc")
            container = hardware.get("container", {})
            if args.container and not container.get("state", {}).get("running"):
                failures.append("container")
            for name, value in hardware["filesystems"].items():
                if "error" in value:
                    failures.append("filesystem " + name)
            if args.container and ("error" in hardware.get("cgroups", {}) or not hardware.get("cgroups")):
                failures.append("container cgroup")
        probe = profile_request(args, "goroutine?debug=2", args.timeout)
        body = probe.pop("result", None)
        probe["timestamp"] = timestamp()
        if body is None:
            failures.append("pprof")
        else:
            with gzip.open(folder / "pprof-check.txt.gz", "wb") as output:
                output.write(body)
        write_json(folder / "check.json", {"pprof": probe, "failures": failures})
        print(f"pprof: {probe.get('error', 'ok')} | evidence: {folder}", flush=True)
        if failures:
            raise SystemExit("Check failed: " + ", ".join(failures))
        print("Check passed: RPC, metrics, hardware and pprof are reachable.", flush=True)
        return
    previous_head, unchanged_since, last_capture = None, None, float("-inf")
    pending = None
    pending_baseline = None
    hardware_state = {}
    next_baseline = 0
    rpc_failure_since = None
    have_head = False
    try:
        with ThreadPoolExecutor(max_workers=2) as profiler:
            while True:
                started = time.monotonic()
                folder, data = collect_sample(args, args.out, hardware_state)
                if args.capture:
                    capture(args, args.out, folder, "manual capture")
                    return
                if args.once:
                    print(folder)
                    return
                if pending is not None and pending.done():
                    pending.result()
                    pending = None
                if pending_baseline is not None and pending_baseline.done():
                    pending_baseline.result()
                    pending_baseline = None
                head = rpc_int(data, "local.eth_blockNumber")
                if head is not None:
                    have_head = True
                    rpc_failure_since = None
                elif have_head and rpc_failure_since is None:
                    rpc_failure_since = started
                if head is None or head != previous_head:
                    unchanged_since = started if head is not None else None
                reference = rpc_int(data, "reference.eth_blockNumber")
                local_chain = rpc_int(data, "local.eth_chainId")
                reference_chain = rpc_int(data, "reference.eth_chainId")
                stalled = (head is not None
                           and ((reference is not None and reference > head
                                 and local_chain is not None and local_chain == reference_chain)
                                or (args.capture_on_idle and not args.reference_rpc))
                           and unchanged_since is not None
                           and started - unchanged_since >= args.stall_seconds)
                rpc_stalled = (args.capture_on_rpc_error and rpc_failure_since is not None
                               and started-rpc_failure_since >= args.stall_seconds)
                reason = "sustained RPC failure" if rpc_stalled else "head unchanged"
                if (stalled or rpc_stalled) and pending is None and pending_baseline is None and started - last_capture >= args.cooldown:
                    # Pin the triggering sample before periodic retention can delete it.
                    staging = new_directory(args.out, "capture-source-")
                    shutil.copytree(folder, staging / "sample")

                    def run_capture(source=staging, capture_reason=reason):
                        try:
                            capture(args, args.out, source / "sample", capture_reason)
                        finally:
                            shutil.rmtree(source)

                    pending = profiler.submit(run_capture)
                    last_capture = started
                if args.baseline_interval and started >= next_baseline and pending is None and pending_baseline is None:
                    pending_baseline = profiler.submit(baseline, args, args.out)
                    next_baseline = started + args.baseline_interval
                previous_head = head
                errors = [key for key, value in data.items() if isinstance(value, dict) and "error" in value]
                hardware = data.get("hardware", {})
                cpu = hardware.get("cpu_percent", {})
                disk_wait = max((v["write_await_ms"] for v in hardware.get("disk_rates", {}).values()
                                 if v["write_await_ms"] is not None), default=None)
                extra = (f" cpu_busy={cpu.get('busy')} iowait={cpu.get('iowait')} disk_write_await_ms={disk_wait}"
                         f" container_error={hardware.get('container', {}).get('error')}" if args.hardware else "")
                print(f"{data['timestamp']} head={head} reference={reference} errors={errors}{extra}", flush=True)
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
NITRO_EMBEDDED_PYTHON
args=(
  --rpc "${NITRO_MONITOR_RPC:-http://127.0.0.1:8449}"
  --metrics "${NITRO_MONITOR_METRICS:-http://127.0.0.1:6070}"
  --pprof "${NITRO_MONITOR_PPROF:-http://127.0.0.1:6071}"
  --container "${NITRO_MONITOR_CONTAINER:-node-nitro-1}"
  --pprof-netns --hardware --capture-on-idle --capture-on-rpc-error
  --disk-path "${NITRO_MONITOR_DISK_PATH:-/data/node/config}"
  --disk-path "$output_dir"
  --interval "${NITRO_MONITOR_INTERVAL:-5}"
  --timeout 3
  --stall-seconds "${NITRO_MONITOR_STALL_SECONDS:-10}"
  --cooldown "${NITRO_MONITOR_COOLDOWN:-300}"
  --stack-interval 2
  --cpu-seconds "${NITRO_MONITOR_CPU_SECONDS:-15}"
  --baseline-interval "${NITRO_MONITOR_BASELINE_INTERVAL:-60}"
  --keep-samples 720 --keep-baselines 1440 --keep-incidents 24
  --metrics-log-dir "$output_dir/metrics" --keep-metric-files 7 --compress-metrics-log
  --out "$output_dir"
)
if [[ -n "${NITRO_MONITOR_REFERENCE_RPC:-}" ]]; then
  args+=(--reference-rpc "$NITRO_MONITOR_REFERENCE_RPC")
fi
if [[ -n "${NITRO_MONITOR_PARENT_RPC:-}" ]]; then
  args+=(--parent-rpc "$NITRO_MONITOR_PARENT_RPC")
fi
case "$action" in
  check) exec python3 -u "$collector" "${args[@]}" --check ;;
  capture) exec python3 -u "$collector" "${args[@]}" --capture ;;
  start)
    # Verify all collection paths before detaching the job.
    python3 -u "$collector" "${args[@]}" --check
    export NITRO_DIAG_JOB_LOG="$output_dir/collector.log"
    screen -dmS "$session" bash -c 'exec "$@" >> "$NITRO_DIAG_JOB_LOG" 2>&1' \
      bash python3 -u "$collector" "${args[@]}"
    sleep 1
    if ! session_exists; then
      echo "Job did not stay running. Check $NITRO_DIAG_JOB_LOG." >&2
      exit 1
    fi
    printf 'Started screen: %s\nDaily raw metrics + hardware: %s/metrics/metrics-YYYY-MM-DD.jsonl.gz\nJob log: %s\n' \
      "$session" "$output_dir" "$NITRO_DIAG_JOB_LOG"
    ;;
esac
