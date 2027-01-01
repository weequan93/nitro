#!/usr/bin/env python3
"""Read-only Nitro lag and resource sampler; Python 3.8+ on Linux."""
import argparse
import collections
import concurrent.futures
import datetime as dt
import fcntl
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

SGT = dt.timezone(dt.timedelta(hours=8))
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HASH = re.compile(r"0x[0-9a-fA-F]{64}")
LOG_TYPES = {
    "feed_connect_failed": r"failed connect to sequencer broadcast|fatal feed connection error|server connection timed out without receiving data",
    "feed_reconnected": r"feed connected",
    "feed_gap": r"missing messages|feed.*gap|blockhash from feed doesn't match",
    "inbox_error": r"error reading inbox|missing mentioned batch|sequencer batch.*not found",
    "batch_poster_error": r"error posting batch|transaction from batch poster reverted",
    "db_write_pressure": r"database compacting|write stall|stalling writes",
    "state_recovery": r"rebuilding state snapshot|generating state snapshot|setting up validation",
    "state_snapshot_done": r"generated state snapshot",
    "log_index": r"log index (head|tail) rendering|indexing transactions",
    "sequencer_slow": r"took over 5 seconds to sequence|transaction sequencing hit abort deadline",
    "validator_error": r"error while validating|wasmroot doesn't match|unexpected wasmmoduleroot|error while recording",
    "timeout": r"context deadline exceeded|i/o timeout",
    "fatal": r"\bCRIT\b|fatal error|out of memory|no space left on device",
}
LOG_TYPES = {k: re.compile(v, re.I) for k, v in LOG_TYPES.items()}
METRIC = re.compile(
    r"^(?:chain_head_(?:block|header|safe|finalized)|arb_feed_sources_(?:connected|disconnected)|"
    r"estimated_pending_execution|arb_(?:inbox_latest_batch(?:_message)?|"
    r"sequencer_(?:active|backlog|queue_length|block_successful)|"
    r"batchposter_estimated_batch_backlog|validator_(?:msg_count_\w+|memory_limit_exceeded|validations_\w+))|"
    r"l2chaindata_(?:compact_(?:debt|inprogress|input|output|writedelay_(?:counter|duration)|pacing_(?:output|wait|bypass))|"
    r"stall_count_\w+|tables_level0_sublevels|cache_block_(?:hit|miss))|"
    r"rpc_duration_(?:eth_call|eth_getLogs|eth_sendRawTransaction)_(?:success|failure)_count)$"
)
PROFILES = re.compile(r'^arb_validator_profile_(wait_to_record|recording|wait_to_launch|running)\s*\{quantile="0\.95"\}\s+(\S+)')
SEQUENCER_LATENCY = re.compile(
    r'^(arb_sequencer_block_creation|rpc_duration_eth_sendRawTransaction_success)'
    r'\s*\{quantile="0\.95"\}\s+(\S+)'
)
NUM = re.compile(r"^[0-9]+$")
SEGMENT = re.compile(r"^samples-\d{10}\.jsonl$")
EVENT_SEGMENT = re.compile(r"^events-\d{8}\.jsonl$")
STOP = False


def stamp(t, timezone=dt.timezone.utc):
    return dt.datetime.fromtimestamp(t, timezone).isoformat(timespec="milliseconds")


def read(path):
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def numeric(value):
    if NUM.fullmatch(value):
        return int(value)
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except ValueError:
        return None


def kv(path):
    return {parts[0].rstrip(":"): int(parts[1])
            for line in read(path).splitlines()
            if len(parts := line.split()) >= 2 and NUM.fullmatch(parts[1])}


def compact(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def append(path, obj):
    with path.open("a", encoding="utf-8") as f:
        f.write(compact(obj) + "\n")


def publish(path, obj):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    temp.replace(path)


def request(url, timeout, data=None, limit=8 * 1024 * 1024):
    # These are explicit node addresses. Do not pick up an environment proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("response_too_large")
    return data


def error_name(exc):
    return "http_" + str(exc.code) if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__


def rpc(url, timeout):
    start = time.monotonic()
    try:
        payload = [
            {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
            {"jsonrpc": "2.0", "id": 2, "method": "eth_getBlockByNumber", "params": ["latest", False]},
        ]
        response = json.loads(request(url, timeout, compact(payload).encode(), limit=4 * 1024 * 1024))
        results = {row["id"]: row["result"] for row in response if isinstance(row, dict) and "result" in row}
        h = results[2]
        if not HASH.fullmatch(h["hash"]):
            raise ValueError("bad_hash")
        return {"chain_id": int(results[1], 16), "height": int(h["number"], 16),
                "block_ts": int(h["timestamp"], 16), "hash": h["hash"].lower(),
                "ms": round((time.monotonic() - start) * 1000, 1)}
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"error": error_name(exc), "ms": round((time.monotonic() - start) * 1000, 1)}


def metrics(url, timeout):
    try:
        values = {}
        for line in request(url, timeout).decode("utf-8", "replace").splitlines():
            if line.startswith("#") or not line:
                continue
            parts = line.split()
            if len(parts) == 2 and METRIC.fullmatch(parts[0]):
                v = numeric(parts[1])
                if v is not None:
                    values[parts[0]] = v
            elif match := PROFILES.match(line):
                v = numeric(match[2])
                if v is not None:
                    values["validator_" + match[1] + "_p95_ms"] = v
            elif match := SEQUENCER_LATENCY.match(line):
                nanoseconds = numeric(match[2])
                if nanoseconds is not None:
                    values[match[1] + "_p95_ms"] = nanoseconds / 1_000_000
        return values, None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return {}, error_name(exc)


def inspect(container):
    try:
        s = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.Id}}|{{.State.Pid}}|{{.State.Status}}|{{.State.StartedAt}}|"
             "{{.State.OOMKilled}}|{{.RestartCount}}|{{.Config.Image}}", container],
            text=True, stderr=subprocess.DEVNULL, timeout=2).strip().split("|")
        return dict(id=s[0][:12], pid=int(s[1]), status=s[2], started=s[3],
                    oom=s[4] == "true", restarts=int(s[5]), image=s[6])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return {"error": error_name(exc)}


def pressure(kind):
    return {f[0]: int(f[-1].split("=")[-1])
            for line in read("/proc/pressure/" + kind).splitlines()
            if len(f := line.split()) >= 2 and f[-1].startswith("total=") and NUM.fullmatch(f[-1][6:])}


def resource(data, process, now, prev):
    base = {}
    mem = kv("/proc/meminfo")
    for k in ("MemAvailable", "MemTotal", "SwapFree", "SwapTotal"):
        if k in mem:
            base[k + "_kib"] = mem[k]
    cpu = read("/proc/stat").splitlines()
    fields = [int(n) for n in cpu[0].split()[1:9]] if cpu and cpu[0].startswith("cpu ") else None
    counters = {"time": now, "cpu": fields, "psi": {k: pressure(k) for k in ("cpu", "io", "memory")}}
    seconds = now - prev.get("time", now)
    if seconds > 0:
        old = prev.get("cpu")
        if old and fields and all(y >= x for x, y in zip(old, fields)):
            d = [y - x for x, y in zip(old, fields)]
            if sum(d):
                base.update(cpu_busy_pct=round(100 * (sum(d) - d[3] - d[4]) / sum(d), 2),
                            cpu_iowait_pct=round(100 * d[4] / sum(d), 2),
                            cpu_steal_pct=round(100 * d[7] / sum(d), 2))
        base["psi_stall_pct"] = {
            k + "_" + label: round((value - old_value) / (seconds * 10000), 3)
            for k, values in counters["psi"].items() for label, value in values.items()
            if (old_value := prev.get("psi", {}).get(k, {}).get(label)) is not None and value >= old_value
        }
    try:
        fs = os.statvfs(data)
        base.update(disk_free_gib=round(fs.f_bavail * fs.f_frsize / 1024**3, 2),
                    disk_free_pct=round(100 * fs.f_bavail / fs.f_blocks, 2) if fs.f_blocks else None)
        dev = os.stat(data).st_dev
        major, minor = str(os.major(dev)), str(os.minor(dev))
        base["mount_device"] = major + ":" + minor
        for line in read("/proc/diskstats").splitlines():
            f = line.split()
            if f[:2] == [major, minor] and len(f) >= 14:
                v = [int(x) for x in f[3:14]]
                counters["disk"] = (base["mount_device"], v)
                disk = base["disk"] = {"name": f[2], "inflight": v[8]}
                old_disk = prev.get("disk")
                if seconds > 0 and old_disk and old_disk[0] == counters["disk"][0]:
                    d = [a-b for a,b in zip(v, old_disk[1])]
                    if all(d[i] >= 0 for i in (0, 2, 3, 4, 6, 7, 9, 10)):
                        disk.update(read_iops=round(d[0]/seconds, 1), write_iops=round(d[4]/seconds, 1),
                                    read_mib_s=round(d[2]/2048/seconds, 2), write_mib_s=round(d[6]/2048/seconds, 2),
                                    read_await_ms=round(d[3]/d[0], 2) if d[0] else None,
                                    write_await_ms=round(d[7]/d[4], 2) if d[4] else None,
                                    busy_pct=round(d[9]/seconds/10, 2), queue=round(d[10]/seconds/1000, 2))
                break
    except OSError as exc:
        base["disk_error"] = error_name(exc)
    pid = process.get("pid", 0)
    if pid > 0:
        proc_cg = read("/proc/%d/cgroup" % pid)
        rel = next((s[3:].lstrip("/") for s in proc_cg.splitlines() if s.startswith("0::")), None)
        if rel is not None:
            path = Path("/sys/fs/cgroup") / rel
            stats = {k: numeric(read(path / k).strip()) for k in ("memory.current", "memory.max")}
            limit = read(path / "cpu.max").split()
            stats["cpu_cap_cores"] = (int(limit[0]) / int(limit[1])
                                       if len(limit) == 2 and all(NUM.fullmatch(x) and int(x) for x in limit) else None)
            events = kv(path / "memory.events")
            cpu = kv(path / "cpu.stat")
            if cpu or events or stats["memory.current"] is not None:
                stats.update({k: events[k] for k in ("oom", "oom_kill", "high") if k in events})
                counters["cg"] = (process.get("started"), cpu, events)
                last = prev.get("cg")
                if seconds > 0 and last and last[0] == counters["cg"][0]:
                    for key, scale, out in (("usage_usec", 1000000, "cpu_cores"),
                                            ("throttled_usec", 1000, "throttled_ms"),
                                            ("nr_throttled", 1, "throttled_periods")):
                        if key in last[1] and key in cpu and cpu[key] >= last[1][key]:
                            stats[out] = round((cpu[key] - last[1][key]) / (seconds if out == "cpu_cores" else 1) / scale, 3)
                    if "oom_kill" in events and "oom_kill" in last[2] and events["oom_kill"] >= last[2]["oom_kill"]:
                        stats["oom_kill_delta"] = events["oom_kill"] - last[2]["oom_kill"]
                base["container_cgroup_v2"] = stats
    return base, counters


def classify(row, expected, threshold):
    local = row["local"]
    refs = {k: v for k, v in row["refs"].items() if v.get("chain_id") == expected}
    row["ref_heads"] = {k: v["height"] for k, v in refs.items()}
    row["ref_chain_mismatch"] = sorted(k for k, v in row["refs"].items()
                                       if "chain_id" in v and v["chain_id"] != expected)
    if "error" in local:
        return "local_rpc_failed"
    if local["chain_id"] != expected:
        return "local_wrong_chain"
    if not refs:
        return "reference_unavailable"
    heights = sorted(v["height"] for v in refs.values())
    # Second-highest requires a second reference to corroborate a lead when possible.
    ref_height = heights[-2] if len(heights) > 1 else heights[-1]
    row.update(gap=ref_height - local["height"], max_ref_gap=heights[-1] - local["height"],
               ref_spread=heights[-1] - heights[0], ref_count=len(heights))
    hashes = collections.defaultdict(set)
    for v in refs.values():
        hashes[v["height"]].add(v["hash"])
    if any(len(x) > 1 for x in hashes.values()):
        return "reference_hash_disagreement"
    # Only compare hashes at the same height; never compare two different blocks.
    same = hashes.get(local["height"])
    if same and local["hash"] not in same:
        return "same_height_hash_mismatch"
    if row["gap"] >= threshold:
        return "lag"
    if row["max_ref_gap"] >= threshold or row["ref_spread"] >= threshold:
        return "reference_height_disagreement"
    if row["gap"] <= -threshold:
        return "local_ahead_of_reference"
    return "ok"


def hint(row, prev):
    m = row["metrics"]
    out = []
    if row["docker"].get("oom") or row["resources"].get("container_cgroup_v2", {}).get("oom_kill_delta", 0):
        out.append("oom_evidence")
    if row["docker"].get("started") and prev.get("docker", {}).get("started") and (
            row["docker"]["started"] != prev["docker"]["started"]):
        out.append("container_restart")
    if row["role"] != "sequencer" and m.get("arb_feed_sources_connected") == 0:
        out.append("feed_disconnected" if m.get("arb_feed_sources_disconnected", 0) > 0 else "feed_no_registered_source")
    if m.get("estimated_pending_execution", 0) > 0:
        out.append("pending_execution")
    if (prev.get("metrics") and row["docker"].get("started") == prev.get("docker", {}).get("started")
            and any(v > prev["metrics"].get(k, v) for k, v in m.items()
                    if k == "l2chaindata_compact_writedelay_counter" or k.startswith("l2chaindata_stall_count_"))):
        out.append("pebble_write_stall_increased")
    if m.get("l2chaindata_tables_level0_sublevels", 0) >= 8:
        out.append("pebble_l0_pressure")
    if row["resources"].get("cpu_busy_pct", 0) >= 90:
        out.append("high_host_cpu")
    if row["resources"].get("container_cgroup_v2", {}).get("throttled_periods", 0) > 0:
        out.append("cpu_throttling")
    if row["resources"].get("psi_stall_pct", {}).get("io_some", 0) >= 20:
        out.append("host_io_pressure")
    if row["resources"].get("MemAvailable_kib", 2**30) < 1024 * 1024:
        out.append("low_available_memory")
    free_pct = row["resources"].get("disk_free_pct")
    if free_pct is not None and free_pct < 10:
        out.append("low_disk_space")
    return out


def logs(container, path, start, end):
    """Save diagnostic classes and timestamps; never write raw RPC/CLI values."""
    try:
        result = subprocess.run(["docker", "logs", "--timestamps", "--since", stamp(start),
                                 "--until", stamp(end), "--tail", "1500", container],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=12)
        events = []
        first = None
        for line in result.stdout.decode("utf-8", "replace").splitlines():
            if re.match(r"^\d{4}-\d\d-\d\dT", line):
                at = line.split(maxsplit=1)[0]
                if first is None:
                    first = at
                for kind, pattern in LOG_TYPES.items():
                    if pattern.search(line):
                        events.append({"at_utc": at, "kind": kind})
        publish(path, {"since": stamp(start), "until": stamp(end), "docker_exit": result.returncode,
                       "first_retained_log": first, "tail_limit": 1500,
                       "counts": collections.Counter(x["kind"] for x in events), "events": events[-160:]})
    except (OSError, subprocess.SubprocessError) as exc:
        publish(path, {"error": error_name(exc)})


def prune(root, hours, mib, current):
    now = time.time()
    files = sorted(p for p in root.iterdir() if SEGMENT.fullmatch(p.name))
    size = sum(p.stat().st_size for p in files)
    for p in files:
        if p != current and (now - p.stat().st_mtime > hours * 3600 or size > mib * 1024**2):
            size -= p.stat().st_size
            p.unlink()
    # Keep bounded incident context separately from the raw sample budget.
    evidence = sorted(root.glob("incident-*.json"), key=lambda p:p.stat().st_mtime)
    size = sum(p.stat().st_size for p in evidence)
    for p in evidence:
        if now - p.stat().st_mtime > hours * 3600 or size > 128 * 1024**2:
            size -= p.stat().st_size
            p.unlink()
    event_day = current.name[8:16]
    for p in root.glob("events-*.jsonl"):
        if EVENT_SEGMENT.fullmatch(p.name) and p.stem[7:] != event_day and now - p.stat().st_mtime > hours * 3600:
            p.unlink()


def run(a, refs):
    global STOP
    root = Path(a.out)
    os.umask(0o077)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise SystemExit("Output directory must be owned by this user and private (0700)")
    with (root / ".lock").open("a") as lock, concurrent.futures.ThreadPoolExecutor(
            max_workers=len(refs) + 2) as pool, concurrent.futures.ThreadPoolExecutor(max_workers=1) as log_pool:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("A collector is already running in this directory")
        def stop(_signum, _frame):
            global STOP
            STOP = True
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        rows = collections.deque(maxlen=math.ceil(60 / a.interval) + a.confirm + 1)
        previous, raw = {}, {}
        current = None
        count = 0
        next_tick = begin = time.monotonic()
        inspect_at, prune_at = -math.inf, -math.inf
        docker, job, active = {}, None, None
        candidate, streak, clean = None, 0, 0
        idle_mark, idle_since = None, None
        publish(root / "meta.json", {"node": a.node, "role": a.role, "chain_id": a.chain_id,
                "interval_s": a.interval, "gap_threshold": a.gap, "confirm": a.confirm,
                "reference_names": list(refs), "started_sgt": stamp(time.time(), SGT)})
        def capture(phase, ep, t):
            nonlocal job
            if not a.container:
                return
            path = root / ("incident-" + ep["id"] + "-" + phase + "-logs.json")
            if job is not None and not job.done():
                publish(path, {"error": "previous_log_capture_busy"})
                return
            if job is not None:
                job.result()
            job = log_pool.submit(logs, a.container, path, t - 90, t)
        while not STOP and (not a.seconds or time.monotonic() - begin < a.seconds):
            tick = time.monotonic()
            t = time.time()
            pending = {k: pool.submit(rpc, u, a.timeout) for k, u in refs.items()}
            local_future = pool.submit(rpc, a.rpc, a.timeout)
            metrics_future = pool.submit(metrics, a.metrics, a.timeout)
            if a.container and tick >= inspect_at:
                docker = inspect(a.container)
                inspect_at = tick + 15
            res, raw = resource(a.data_path, docker, tick, raw)
            m, metric_error = metrics_future.result()
            row = {"t": t, "at_sgt": stamp(t, SGT), "node": a.node, "role": a.role,
                   "local": local_future.result(), "refs": {k:f.result() for k,f in pending.items()},
                   "metrics": m, "metrics_error": metric_error, "resources": res, "docker": docker}
            if "block_ts" in row["local"]:
                row["local_block_age_s"] = round(t - row["local"]["block_ts"], 1)
            event_path = root / ("events-" + dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y%m%d") + ".jsonl")
            what = classify(row, a.chain_id, a.gap)
            if what == "ok" and a.idle_seconds and len(row["ref_heads"]) == len(refs):
                mark = (row["local"]["height"], tuple(sorted(row["ref_heads"].items())))
                if mark != idle_mark:
                    idle_mark, idle_since = mark, tick
                elif tick - idle_since >= a.idle_seconds:
                    what = "no_head_progress"
            elif what != "no_head_progress":
                idle_mark, idle_since = None, None
            row["state"] = what
            row["signals"] = hint(row, previous)
            rows.append(row)
            is_bad = what in {"lag", "local_rpc_failed", "local_wrong_chain",
                              "same_height_hash_mismatch", "no_head_progress"}
            if active is None:
                if is_bad and candidate == what:
                    streak += 1
                else:
                    candidate, streak = (what, 1) if is_bad else (None, 0)
                if streak >= a.confirm:
                    first = list(rows)[-streak]
                    ep_id = dt.datetime.fromtimestamp(first["t"], dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                    active = {"id": ep_id, "node": a.node, "start_sgt": first["at_sgt"], "start_epoch": first["t"],
                              "reason": what, "types": [what], "max_gap": row.get("gap"), "signals": row["signals"]}
                    publish(root / ("incident-" + ep_id + "-before.json"), list(rows))
                    append(event_path, dict(active, event="start"))
                    capture("start", active, time.time())
            if active is not None:
                # Loss of the reference does not mean the node recovered.
                healthy = what in {"ok", "local_ahead_of_reference"}
                clean = clean + 1 if healthy else 0
                active["signals"] = sorted(set(active["signals"] + [s for x in rows for s in x["signals"]]))
                if is_bad and what not in active["types"]:
                    active["types"].append(what)
                gap = row.get("gap")
                if gap is not None:
                    active["max_gap"] = max(gap, active["max_gap"]) if active["max_gap"] is not None else gap
                if clean >= a.confirm:
                    first_good = list(rows)[-clean]
                    append(event_path, dict(active, event="end", end_sgt=first_good["at_sgt"],
                           end_epoch=first_good["t"], duration_s=round(first_good["t"] - active["start_epoch"], 1)))
                    publish(root / ("incident-" + active["id"] + "-end.json"), list(rows))
                    capture("end", active, time.time())
                    active, candidate, streak, clean = None, None, 0, 0
            row["incident_id"] = active["id"] if active else None
            current = root / ("samples-" + dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y%m%d%H") + ".jsonl")
            append(current, row)
            count += 1
            publish(root / "summary.json", dict(row, samples_this_run=count, incident=active, collector="running"))
            previous = row
            if tick >= prune_at:
                prune(root, a.retain_hours, a.max_mib, current)
                prune_at = tick + 300
            next_tick += a.interval
            if next_tick < time.monotonic():
                next_tick = time.monotonic()
            while not STOP and time.monotonic() < next_tick:
                time.sleep(min(0.25, max(0, next_tick - time.monotonic())))
        if count:
            publish(root / "summary.json", dict(previous, samples_this_run=count, incident=active, collector="stopped"))
        if job is not None:
            job.result()


def report(paths, hours):
    cutoff = time.time() - hours * 3600
    episodes = []
    for name in paths:
        p = Path(name)
        info = json.loads((p / "summary.json").read_text())
        print(compact({"node": info["node"], "last_sgt": info["at_sgt"],
              "sample_age_s": round(time.time() - info["t"], 1), "collector": info["collector"],
              "state": info["state"], "local_head": info["local"].get("height"), "local_rpc_error": info["local"].get("error"),
              "metrics_error": info["metrics_error"], "reference_heads": info["ref_heads"],
              "reference_errors": {k:v["error"] for k,v in info["refs"].items() if "error" in v},
              "reference_chain_mismatch": info["ref_chain_mismatch"],
              "gap": info.get("gap"), "signals": info["signals"],
              "active": info["incident"]}))
        events = {}
        for f in sorted(p.glob("events-*.jsonl")):
            if not EVENT_SEGMENT.fullmatch(f.name):
                continue
            try:
                with f.open() as source:
                    for line in source:
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue  # collector may currently be appending a line
                        events[event["id"]] = event
            except FileNotFoundError:
                continue  # retention may have removed the segment
        episodes.extend(e for e in events.values() if e.get("end_epoch", e["start_epoch"]) >= cutoff)
    for e in sorted(episodes, key=lambda x:x["start_epoch"]):
        print(compact(e))


def url(value):
    try:
        u = urllib.parse.urlsplit(value)
        if u.scheme in ("http", "https") and u.hostname and u.username is None and u.password is None:
            _ = u.port
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("supply an http(s) URL without userinfo")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    watch = sub.add_parser("watch")
    watch.add_argument("--node", default=socket.gethostname())
    watch.add_argument("--role", choices=("sequencer", "rpc", "poster", "validator", "relay"), default="rpc")
    watch.add_argument("--chain-id", type=lambda x:int(x, 0), required=True)
    watch.add_argument("--rpc", type=url, default="http://127.0.0.1:8449")
    watch.add_argument("--metrics", type=url, default="http://127.0.0.1:6070/debug/metrics/prometheus")
    watch.add_argument("--ref", action="append", required=True, metavar="NAME=URL")
    watch.add_argument("--container", help="Docker container name (prefer a name that survives recreation)")
    watch.add_argument("--data-path", required=True, help="host path on the Nitro database filesystem")
    watch.add_argument("--out", required=True)
    watch.add_argument("--interval", type=float, default=5)
    watch.add_argument("--timeout", type=float, default=2)
    watch.add_argument("--gap", type=int, default=3)
    watch.add_argument("--confirm", type=int, default=2)
    watch.add_argument("--idle-seconds", type=int, default=120, help="0 disables shared no-progress incidents")
    watch.add_argument("--retain-hours", type=int, default=72)
    watch.add_argument("--max-mib", type=int, default=512, help="sample retention budget, enforced on closed hours")
    watch.add_argument("--seconds", type=int, default=0, help="0 runs until stopped")
    summary = sub.add_parser("report")
    summary.add_argument("--hours", type=int, default=24)
    summary.add_argument("dirs", nargs="+")
    a = p.parse_args()
    if a.command == "report":
        report(a.dirs, a.hours)
        return
    if not NAME.fullmatch(a.node) or (a.container and not NAME.fullmatch(a.container)):
        p.error("invalid node or container name")
    if not (1 <= a.interval <= 300 and 0 < a.timeout <= a.interval and 1 <= a.gap and
            1 <= a.confirm <= 10 and min(a.retain_hours, a.max_mib) >= 1 and
            min(a.seconds, a.idle_seconds) >= 0 and a.chain_id > 0):
        p.error("invalid timing, threshold, chain ID, or retention arguments")
    if not Path(a.data_path).is_dir():
        p.error("--data-path must be an existing host directory on the database filesystem")
    refs = {}
    for raw in a.ref:
        k, sep, v = raw.partition("=")
        if not sep or not NAME.fullmatch(k) or k in refs or k == a.node:
            p.error("each --ref must have a distinct NAME=URL other than the monitored node")
        try:
            refs[k] = url(v)
        except argparse.ArgumentTypeError as exc:
            p.error(str(exc))
    if len(refs) > 3 or a.rpc in refs.values() or len(set(refs.values())) != len(refs):
        p.error("use 1–3 distinct reference URLs; do not reuse --rpc")
    run(a, refs)


if __name__ == "__main__":
    main()
