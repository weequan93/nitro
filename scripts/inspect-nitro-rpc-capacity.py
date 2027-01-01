#!/usr/bin/env python3
"""Read two snapshots of RPC rates and inherited resource limits; change nothing."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import time
import urllib.request


VERSION = '2026-11-03.1'
NODES = {'main': ('main-nitro-1', 6070), 'forwarder': ('forwarder-nitro-1', 6270)}
METHOD = re.compile(r'rpc_duration_([A-Za-z][A-Za-z0-9_]{0,79})_(success|failure)_count')
PRIORITY = ('eth_call', 'eth_sendRawTransaction', 'eth_getLogs', 'eth_estimateGas', 'debug_traceTransaction')


def read(path, limit=65536):
    with Path(path).open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Read limit reached')
    return data.decode().strip()


def identity(container):
    template = ('{"pid":{{.State.Pid}},"started":{{json .State.StartedAt}},'
                '"running":{{.State.Running}},"container_id":{{json .Id}},'
                '"oom_killed":{{.State.OOMKilled}},"restarts":{{.RestartCount}},'
                '"metrics_ports":{{json (index .NetworkSettings.Ports "6070/tcp")}}}')
    result = subprocess.run(['docker', 'inspect', '--format', template, container],
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('Docker inspection failed')
    row = json.loads(result.stdout)
    if not row.get('running') or row.get('pid', 0) <= 0:
        raise ValueError('Container is not running')
    return row


def instance(row):
    return row['container_id'], row['pid'], row['started']


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Metrics redirect rejected')


def metrics(port, parse):
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with client.open(f'http://127.0.0.1:{port}/debug/metrics/prometheus', timeout=5) as response:
        data = response.read(8 * 1024**2 + 1)
    if len(data) > 8 * 1024**2:
        raise ValueError('Metrics response exceeded 8 MiB')
    selected = {key: value for key, value in parse(data.decode()).items()
                if METHOD.fullmatch(key) or key in (
                    'chain_head_block', 'arb_sequencer_queue_length', 'arb_sequencer_backlog',
                    'l2chaindata_compact_inprogress', 'l2chaindata_compact_debt')}
    if not selected:
        raise ValueError('Selected Nitro metrics unavailable')
    return selected


def resources(info, health):
    row = health['io_limits'](info)
    for scope in row['scopes']:
        directory = Path(scope['path']).parent
        for filename in ('cpu.max', 'memory.current', 'memory.max'):
            try:
                raw = read(directory / filename)
                if filename == 'cpu.max':
                    if not re.fullmatch(r'(max|[0-9]+) [0-9]+', raw):
                        raise ValueError('Invalid CPU quota')
                    scope[filename] = raw
                elif raw == 'max' or raw.isdecimal():
                    scope[filename] = int(raw) if raw.isdecimal() else raw
                else:
                    raise ValueError('Invalid memory counter')
            except (OSError, ValueError):
                scope[filename] = None
    return row


def node_snapshot(name, helper, health):
    container, port = NODES[name]
    row = {}
    try:
        info = row['identity'] = identity(container)
        bindings = info.get('metrics_ports') or []
        if not any(b.get('HostPort') == str(port) and b.get('HostIp') in ('', '0.0.0.0', '127.0.0.1') for b in bindings):
            raise ValueError('Expected loopback metrics port mapping unavailable')
        row['metrics'] = metrics(port, helper['parse_metrics'])
        row['metrics_monotonic'] = time.monotonic()
        try:
            row['resources'] = resources(info, health)
            row['resources_monotonic'] = time.monotonic()
        except (OSError, ValueError, StopIteration):
            row['resources_error'] = 'Resource controls unavailable (requires readable host cgroup v2)'
        if instance(identity(container)) != instance(info):
            row['error'] = 'Container changed during snapshot; no counter comparison'
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        row['error'] = 'Container/metrics inspection unavailable; no counter comparison'
    return row


def snapshot(helper, health):
    row = {'utc': datetime.now(timezone.utc).isoformat(), 'nodes': {}}
    try:
        fields = dict((p[0].rstrip(':'), int(p[1]) * 1024)
                      for line in read('/proc/meminfo').splitlines()
                      if (p := line.split()) and p[0] in ('MemTotal:', 'MemAvailable:', 'SwapTotal:', 'SwapFree:'))
        row['host_memory_bytes'] = fields
    except (OSError, ValueError, IndexError):
        row['host_memory_bytes'] = None
    row['disk_monotonic'] = time.monotonic()
    row['disks'] = {device: helper['read_host_counters'](device) for device in ('vdb', 'vdc')}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {name: pool.submit(node_snapshot, name, helper, health) for name in NODES}
        for name, future in futures.items():
            row['nodes'][name] = future.result()
    return row


def delta(before, after):
    if any(not isinstance(v, (float, int)) or isinstance(v, bool) or not math.isfinite(v) or v < 0
           for v in (before, after)) or after < before:
        return None
    return after - before


def method_rates(before, after, elapsed):
    methods = sorted(set(PRIORITY) | {m[1] for key in (*before, *after) if (m := METHOD.fullmatch(key))})
    rows = []
    for method in methods:
        row = {'method': method}
        for outcome in ('success', 'failure'):
            key = f'rpc_duration_{method}_{outcome}_count'
            value = delta(before.get(key), after.get(key))
            row[outcome + '_completed'] = value
            row[outcome + '_per_second'] = round(value / elapsed, 3) if value is not None and elapsed > 0 else None
        rows.append(row)
    return sorted(rows, key=lambda r: (r['method'] not in PRIORITY,
                  -sum(r.get(k + '_completed') or 0 for k in ('success', 'failure')), r['method']))[:15]


def scope_summary(scope):
    row = dict(scope)
    current, maximum = (scope.get(key) for key in ('memory.current', 'memory.max'))
    row['memory_current_GiB'] = round(current / 2**30, 3) if isinstance(current, int) else None
    row['memory_limit_GiB'] = round(maximum / 2**30, 3) if isinstance(maximum, int) else maximum
    row['shared_memory_margin_GiB'] = round((maximum - current) / 2**30, 3) if isinstance(maximum, int) and isinstance(current, int) else None
    quota = (scope.get('cpu.max') or '').split()
    row['cpu_quota_cores'] = (round(int(quota[0]) / int(quota[1]), 3)
                              if len(quota) == 2 and quota[0].isdecimal() and quota[1].isdecimal() and int(quota[1]) > 0
                              else 'max' if len(quota) == 2 and quota[0] == 'max' else None)
    return row


def report(before, after, helper):
    print('Observed UTC:', before['utc'], 'to', after['utc'])
    print('Host memory GiB:', json.dumps({key: round(value / 2**30, 3) for key, value in after['host_memory_bytes'].items()}
                                        if after['host_memory_bytes'] is not None else None))
    elapsed = after['disk_monotonic'] - before['disk_monotonic']
    for device in ('vdb', 'vdc'):
        print(device, json.dumps(helper['host_rates'](before['disks'][device], after['disks'][device], elapsed)))
    complete = True
    for name in NODES:
        old, new = before['nodes'][name], after['nodes'][name]
        print('\nNODE:', name)
        if old.get('error') or new.get('error') or instance(old['identity']) != instance(new['identity']):
            print('Unavailable/instance changed:', old.get('error') or new.get('error') or 'container restart/replacement')
            complete = False
            continue
        print('Identity:', json.dumps({k: new['identity'][k] for k in ('pid', 'started', 'oom_killed', 'restarts')}))
        interval = new['metrics_monotonic'] - old['metrics_monotonic']
        print('RPC interval seconds:', round(interval, 3))
        print('Completed method counters; null=missing/reset, not zero. Up to 15 methods:')
        for row in method_rates(old['metrics'], new['metrics'], interval):
            print(json.dumps(row))
        print('Latest gauges:', json.dumps({k: v for k, v in new['metrics'].items() if not METHOD.fullmatch(k)}))
        old_head, new_head = (node['metrics'].get('chain_head_block') for node in (old, new))
        advanced = delta(old_head, new_head) if old_head and new_head else None
        print('Blocks advanced:', advanced)
        previous, current = old.get('resources', {}), new.get('resources', {})
        if not previous or not current:
            print(old.get('resources_error') or new.get('resources_error') or 'Resource counters unavailable')
            complete = False
            continue
        if previous['scopes'][0]['path'] != current['scopes'][0]['path']:
            print('Cgroup changed; resource counter increments unavailable')
            complete = False
            for scope in current['scopes']:
                print('Resource scope:', json.dumps(scope_summary(scope)))
            continue
        resource_interval = new['resources_monotonic'] - old['resources_monotonic']
        cpu = {key: delta(previous.get('cpu.stat', {}).get(key), current.get('cpu.stat', {}).get(key))
               for key in ('usage_usec', 'nr_throttled', 'throttled_usec')}
        cpu['average_cores'] = round(cpu['usage_usec'] / resource_interval / 1e6, 3) if cpu['usage_usec'] is not None and resource_interval > 0 else None
        print('Leaf CPU counter increments:', json.dumps(cpu))
        print('Leaf memory/OOM counters:', json.dumps({k: current.get(k) for k in ('memory.current', 'memory.max', 'memory.swap.current', 'memory.events')}))
        print('OOM counter increments:', json.dumps({k: delta(previous.get('memory.events', {}).get(k), current.get('memory.events', {}).get(k)) for k in ('oom', 'oom_kill')}))
        for scope in current['scopes']:
            print('Resource scope:', json.dumps(scope_summary(scope)))
    print('\nCompleted request rates do not measure concurrency, duration, request identity or duplicate parameters.')
    print('Memory usage includes reclaimable cache; current headroom does not prove capacity under additional traffic.')
    print('Cloud/device provisioning limits are not established by local io.max or the measured throughput.')
    print('Read-only inspection finished; no synthetic JSON-RPC calls, CPU profiles or setting changes.')
    return 0 if complete else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--sample-seconds', type=float, default=30)
    args = parser.parse_args()
    if not math.isfinite(args.sample_seconds) or not 5 <= args.sample_seconds <= 60:
        parser.error('sample-seconds must be finite and in 5..60')
    if os.geteuid() != 0:
        parser.exit(2, 'Run on the Nitro host as root to read the container resource controls.\n')
    directory = Path(__file__).resolve().parent
    try:
        helper = runpy.run_path(str(directory / 'watch-rpc-timeouts.py'))
        health = runpy.run_path(str(directory / 'nitro_health.py'))
    except (OSError, ImportError):
        parser.exit(2, 'Existing watch-rpc-timeouts.py and nitro_health.py must be beside this file.\n')
    print('RPC capacity inspection', VERSION, '; taking two snapshots', flush=True)
    before = snapshot(helper, health)
    remaining = args.sample_seconds
    while remaining > 0:
        step = min(5, remaining)
        time.sleep(step)
        remaining -= step
        if remaining > 0:
            print(f'Sampling existing traffic; {remaining:g}s until second snapshot...', flush=True)
    after = snapshot(helper, health)
    return report(before, after, helper)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
