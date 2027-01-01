#!/usr/bin/env python3
"""Monitor both Nitro nodes, journal peer lag and capture bounded lag diagnostics."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import math
from pathlib import Path
import signal
import subprocess
import threading
import time
from types import SimpleNamespace
import urllib.request

VERSION = '2026-11-03.1'
_health_spec = importlib.util.spec_from_file_location('nitro_health', Path(__file__).with_name('nitro_health.py'))
health = importlib.util.module_from_spec(_health_spec)
_health_spec.loader.exec_module(health)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(target, document):
    temporary = target.with_suffix(target.suffix + '.tmp')
    temporary.write_text(json.dumps(document, indent=2, allow_nan=False) + '\n')
    temporary.replace(target)


def append_json(target, document):
    with target.open('a') as stream:
        stream.write(json.dumps(document, allow_nan=False) + '\n')


def load_helper(filename):
    spec = importlib.util.spec_from_file_location('rpc_timeout_helpers', filename)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    for name in ('capture', 'fetch', 'run', 'parse_metrics', 'read_host_counters', 'host_rates'):
        if not callable(getattr(helper, name, None)):
            raise ValueError(f'Collector helper lacks {name}; update watch-rpc-timeouts.py')
    return helper


def request(url, payload=None):
    headers = {'Content-Type': 'application/json'} if payload is not None else {}
    body = json.dumps(payload).encode() if payload is not None else None
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with client.open(urllib.request.Request(url, body, headers), timeout=3) as response:
        return response.read().decode()


def probe_rpc(url):
    started = time.monotonic()
    methods = ('eth_chainId', 'eth_blockNumber', 'eth_syncing')
    payload = [{'jsonrpc': '2.0', 'id': index, 'method': method, 'params': []}
               for index, method in enumerate(methods)]
    replies = json.loads(request(url, payload))
    if not isinstance(replies, list):
        raise ValueError('Expected JSON-RPC batch response')
    values = {}
    for index, method in enumerate(methods):
        matches = [reply for reply in replies if isinstance(reply, dict) and reply.get('id') == index]
        if len(matches) != 1 or 'error' in matches[0] or 'result' not in matches[0]:
            raise ValueError(f'{method}: missing/error response: {matches}')
        values[method] = matches[0]['result']
    head_observed = time.monotonic()
    height = int(values['eth_blockNumber'], 16)
    block = json.loads(request(url, {'jsonrpc': '2.0', 'id': 10,
                                    'method': 'eth_getBlockByNumber', 'params': [hex(height), False]}))
    header = block.get('result')
    if 'error' in block or not isinstance(header, dict) or int(header['number'], 16) != height:
        raise ValueError('Missing/error block at sampled head')
    return {'chain_id': int(values['eth_chainId'], 16), 'head': height,
            'timestamp': int(header['timestamp'], 16), 'hash': header['hash'],
            'syncing': values['eth_syncing'], 'rpc_seconds': time.monotonic() - started,
            'head_observed_monotonic': head_observed}


def inspect_container(container):
    template = ('{"state":{{json .State}},"image":{{json .Config.Image}},'
                '"container_id":{{json .Id}},"image_id":{{json .Image}},'
                '"restart_count":{{json .RestartCount}}}')
    text = subprocess.check_output(['docker', 'inspect', '-f', template, container],
                                   text=True, timeout=3)
    result = json.loads(text)
    state = result.pop('state')
    return {'instance': f"{state['Pid']} {state['StartedAt']}", 'pid': state['Pid'],
            'running': bool(state.get('Running')) and state.get('Pid', 0) > 0,
            'status': state.get('Status'), 'oom_killed': state.get('OOMKilled'),
            'started_utc': state['StartedAt'], **result}


def select_metrics(text, helper):
    prefixes = ('arb_sequencenumber_', 'arb_feed_', 'arb_block_execution',
                'arb_block_writetodb', 'arb_txstreamer_message_duration',
                'arb_sequencer_queue_length', 'l2chaindata_compact_',
                'l2chaindata_disk_', 'l2chaindata_cache_', 'l2chaindata_stall_count_',
                'l2chaindata_tables_level0_sublevels', 'hashdb_memcache_', 'chain_head_',
                'arb_validator_', 'arb_inbox_latest_batch', 'arb_batchposter_',
                'arb_batchPoster_', 'arb_dataposter_', 'l2chaindata_ancient_')
    values = {key: value for key, value in helper.parse_metrics(text).items()
              if key.startswith(prefixes)}
    latest = values.get('arb_sequencenumber_latest')
    executed = values.get('arb_sequencenumber_inblock')
    pending = latest - executed - 1 if latest is not None and executed is not None and executed > 0 else None
    values['estimated_pending_execution'] = pending if pending is not None and pending >= 0 else None
    return values


def stage_hint(sample):
    comparison = sample.get('comparison', {})
    if not comparison.get('valid'):
        return 'Comparison unavailable: ' + comparison.get('reason', 'missing observations')
    if abs(comparison['blocks']) <= 1 and abs(comparison['timestamp_seconds']) <= 1:
        return 'Heads are aligned within one sampled block and one timestamp second.'
    nodes = sample['nodes']
    main = nodes['main'].get('metrics', {})
    forwarder = nodes['forwarder'].get('metrics', {})
    latest_key = 'arb_sequencenumber_latest'
    if main.get(latest_key) is None or forwarder.get(latest_key) is None:
        return 'Input metrics unavailable; delayed stage unresolved.'
    difference = main[latest_key] - forwarder[latest_key]
    pending = forwarder.get('estimated_pending_execution')
    if difference >= 30:
        return ('Forwarder input progress also trails main; inspect feed delivery and message '
                'persistence/locks. This does not establish a network problem.')
    if pending is not None and pending >= 30:
        return 'Forwarder has pending execution; inspect execution, database I/O and locks.'
    return 'Sample does not isolate the delayed stage; inspect adjacent samples and stacks.'


def compare(sample, max_skew):
    main, forwarder = (sample['nodes'][name] for name in ('main', 'forwarder'))
    if any(node.get('rpc_error') or node.get('identity_error') for node in (main, forwarder)):
        return {'valid': False, 'reason': 'RPC/container identity unavailable'}
    if any(node.get('identity', {}).get('running') is False for node in (main, forwarder)):
        return {'valid': False, 'reason': 'A container is not running'}
    if main['rpc']['chain_id'] != forwarder['rpc']['chain_id']:
        return {'valid': False, 'reason': 'Chain IDs differ'}
    if main['rpc']['head'] == forwarder['rpc']['head'] and main['rpc']['hash'] != forwarder['rpc']['hash']:
        return {'valid': False, 'reason': 'Block hashes differ at the same height'}
    skew = abs(main['rpc']['head_observed_monotonic'] - forwarder['rpc']['head_observed_monotonic'])
    if skew > max_skew:
        return {'valid': False, 'reason': f'Head observations differ by {skew:.3f}s'}
    return {'valid': True, 'blocks': main['rpc']['head'] - forwarder['rpc']['head'],
            'timestamp_seconds': main['rpc']['timestamp'] - forwarder['rpc']['timestamp'],
            'observation_skew_seconds': skew}


class LagTracker:
    def __init__(self, blocks, seconds, confirmations=2):
        self.blocks = blocks
        self.seconds = seconds
        self.confirmations = confirmations
        self.instances = None
        self.consecutive = 0
        self.recovered = 0
        self.active = None
        self.candidate = None

    def update(self, sample):
        events = []
        nodes = sample['nodes']
        instances = tuple(nodes[name].get('identity', {}).get('instance') for name in ('main', 'forwarder'))
        if all(instances) and instances != self.instances:
            if self.active:
                events.append(self.finish(sample, 'container_changed'))
            self.consecutive = self.recovered = 0
            self.candidate = None
            self.instances = instances
        comparison = sample['comparison']
        if not comparison['valid']:
            self.consecutive = self.recovered = 0
            self.candidate = None
            return events
        high = comparison['blocks'] >= self.blocks or comparison['timestamp_seconds'] >= self.seconds
        if high:
            if self.consecutive == 0:
                self.candidate = {'started_utc': sample['utc'], 'started_monotonic': sample['monotonic'],
                                  'peak_blocks': comparison['blocks'],
                                  'peak_timestamp_seconds': comparison['timestamp_seconds']}
            self.consecutive += 1
            self.recovered = 0
            if self.active is None and self.consecutive >= self.confirmations:
                self.active = dict(self.candidate, event='detected', episode_id=self.candidate['started_utc'],
                                   detected_utc=sample['utc'], instances=instances)
                self.active['peak_blocks'] = max(self.active['peak_blocks'], comparison['blocks'])
                self.active['peak_timestamp_seconds'] = max(self.active['peak_timestamp_seconds'], comparison['timestamp_seconds'])
                events.append(dict(self.active))
        else:
            self.consecutive = 0
            self.candidate = None
            self.recovered = self.recovered + 1 if comparison['blocks'] <= 1 and comparison['timestamp_seconds'] <= 1 else 0
        if self.active:
            self.active['peak_blocks'] = max(self.active['peak_blocks'], comparison['blocks'])
            self.active['peak_timestamp_seconds'] = max(self.active['peak_timestamp_seconds'], comparison['timestamp_seconds'])
            if self.recovered >= self.confirmations:
                events.append(self.finish(sample, 'recovered'))
        return events

    def finish(self, sample, event):
        result = dict(self.active, event=event, ended_utc=sample['utc'],
                      observed_seconds=sample['monotonic'] - self.active['started_monotonic'])
        self.active = None
        self.candidate = None
        self.recovered = self.consecutive = 0
        return result


class CaptureGate:
    def __init__(self, cooldown, limit):
        self.cooldown, self.limit = cooldown, limit
        self.last = None
        self.count = 0
        self.future = None

    def reason(self, now):
        if self.future is not None and not self.future.done():
            return 'capture in progress'
        if self.count >= self.limit:
            return 'capture limit reached; lightweight monitoring continues'
        if self.last is not None and now - self.last < self.cooldown:
            return 'capture cooldown'
        return None

    def started(self, now, future):
        self.last = now
        self.count += 1
        self.future = future


def progress_between(previous, sample):
    progress = {}
    if previous is None:
        return progress
    elapsed = sample['monotonic'] - previous['monotonic']
    if elapsed <= 0:
        return progress
    for name in ('main', 'forwarder'):
        current_node, previous_node = sample['nodes'][name], previous['nodes'][name]
        instance = health.active_instance(current_node)
        if not instance or instance != health.active_instance(previous_node):
            continue
        result = {}
        if 'rpc' in current_node and 'rpc' in previous_node:
            result['head_delta'] = current_node['rpc']['head'] - previous_node['rpc']['head']
        cpu_current = current_node.get('io_limits', {}).get('cpu.stat', {}).get('usage_usec')
        cpu_previous = previous_node.get('io_limits', {}).get('cpu.stat', {}).get('usage_usec')
        if health.number(cpu_current) and health.number(cpu_previous) and cpu_current >= cpu_previous:
            result['cpu_percent_one_core_100'] = round((cpu_current - cpu_previous) / elapsed / 10000, 1)
        current_metrics, previous_metrics = current_node.get('metrics', {}), previous_node.get('metrics', {})
        for key in dict.fromkeys(('arb_sequencenumber_latest', 'arb_sequencenumber_inblock',
                    'l2chaindata_compact_input', 'l2chaindata_compact_output',
                    'l2chaindata_disk_write', 'l2chaindata_compact_writedelay_counter',
                    'l2chaindata_cache_block_hit', 'l2chaindata_cache_block_miss',
                    'hashdb_memcache_clean_hit', 'hashdb_memcache_clean_miss',
                    'hashdb_memcache_dirty_hit', 'hashdb_memcache_dirty_miss', *health.PROGRESS_METRICS)):
            if key in current_metrics and key in previous_metrics:
                delta = health.metric_delta(key, previous_metrics[key], current_metrics[key])
                if delta is None:
                    continue
                if delta >= 0:
                    result[key + '_delta'] = delta
                    result[key + '_per_second'] = delta / elapsed
                elif key in health.COUNTERS:
                    result.setdefault('counter_resets', []).append(key)
        progress[name] = dict(result, elapsed_seconds=elapsed)
    return progress


def collect_sample(args, helper, pool):
    started = time.monotonic()
    futures = {}
    for name in ('main', 'forwarder'):
        futures[name, 'rpc'] = pool.submit(probe_rpc, getattr(args, name + '_rpc'))
        futures[name, 'identity'] = pool.submit(inspect_container, getattr(args, name + '_container'))
        url = getattr(args, name + '_metrics').rstrip('/') + '/debug/metrics/prometheus'
        futures[name, 'metrics'] = pool.submit(lambda endpoint: select_metrics(request(endpoint), helper), url)
    nodes = {name: {} for name in ('main', 'forwarder')}
    for (name, field), future in futures.items():
        try:
            nodes[name][field] = future.result()
        except Exception as exc:
            nodes[name][field + '_error'] = str(exc)
    for node in nodes.values():
        if 'identity' in node:
            try:
                node['io_limits'] = health.io_limits(node['identity'])
            except (OSError, ValueError, StopIteration) as exc:
                node['io_limits_error'] = str(exc)
    return {'utc': utc_now(), 'monotonic': time.monotonic(),
            'sample_span_seconds': time.monotonic() - started, 'nodes': nodes,
            'host_counters': {device: helper.read_host_counters(device) for device in args.disk}}


def capture_incident(args, helper, folder, sample, stop):
    diagnostics = folder / 'diagnostics'
    diagnostics.mkdir()
    options = SimpleNamespace(output=diagnostics, container=args.forwarder_container,
                              container_netns=True, pprof=args.pprof,
                              metrics='http://127.0.0.1:6070', rpc=None,
                              seconds=args.profile_seconds, max_block_txs=8)
    statuses = []
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            jobs = [pool.submit(helper.capture, options, 'Forwarder lag: ' + json.dumps(sample['comparison']))]
            for name in ('main', 'forwarder'):
                jobs.append(pool.submit(helper.fetch, folder, name + '-metrics-before.prom',
                                        getattr(args, name + '_metrics').rstrip('/') + '/debug/metrics/prometheus', 5))
            main_identity = inspect_container(args.main_container)
            if main_identity.get('running') is False:
                raise ValueError('Main container stopped before diagnostic capture')
            jobs.append(pool.submit(helper.fetch, folder, 'main-goroutines-before.txt',
                                    args.pprof.rstrip('/') + '/debug/pprof/goroutine?debug=2', 10,
                                    main_identity['pid']))
            jobs.append(pool.submit(helper.run, folder, 'main-logs.txt',
                                    ['docker', 'logs', '--timestamps', '--since', '2m', '--tail', '3000', args.main_container], 15))
            for job in jobs:
                result = job.result()
                statuses.append(str(result))
            refreshed_main = inspect_container(args.main_container)
            if refreshed_main.get('running') is False:
                raise ValueError('Main container stopped during diagnostic capture')
            statuses.append(str(helper.fetch(folder, 'main-goroutines-after.txt',
                                            args.pprof.rstrip('/') + '/debug/pprof/goroutine?debug=2', 10,
                                            refreshed_main['pid'])))
            statuses.append(str(helper.run(folder, 'main-logs-after.txt',
                                            ['docker', 'logs', '--timestamps', '--since', '2m', '--tail', '3000', args.main_container], 15)))
            for name in ('main', 'forwarder'):
                statuses.append(str(helper.fetch(folder, name + '-metrics-after.prom',
                                                getattr(args, name + '_metrics').rstrip('/') + '/debug/metrics/prometheus', 5)))
            identities = {name: inspect_container(getattr(args, name + '_container')) for name in ('main', 'forwarder')}
        write_json(folder / 'capture.json', {'state': 'finished; inspect individual result codes',
                                            'utc': utc_now(), 'results': statuses,
                                            'identities_after': identities,
                                            'identity_changed': any(identities[name]['instance'] != sample['nodes'][name]['identity']['instance'] for name in identities)})
    except Exception as exc:
        write_json(folder / 'capture.json', {'state': 'failed', 'utc': utc_now(), 'error': str(exc), 'results': statuses})
        print('Capture failed:', folder, str(exc), flush=True)
    finally:
        stop.set()


def summary(sample, tracker, gate):
    rows = [f"Nitro main + forwarder monitor {VERSION} UTC {sample['utc']}",
            'Comparison: ' + json.dumps(sample['comparison'])]
    for name, node in sample['nodes'].items():
        rpc = node.get('rpc', {})
        metrics = node.get('metrics', {})
        rows.append(f"{name}: head={rpc.get('head', 'unavailable')} input_count={metrics.get('arb_sequencenumber_latest', 'unavailable')} executed_index={metrics.get('arb_sequencenumber_inblock', 'unavailable')} pending_execution={metrics.get('estimated_pending_execution', 'unavailable')}")
        if metrics.get('arb_sequencenumber_inblock') == 0:
            rows.append('  Execution gauge is zero; pending execution cannot be estimated from this gauge.')
        rows.extend(f'  {key}: {value}' for key, value in node.items() if key.endswith('_error'))
        rows.append(f"  compactions={metrics.get('l2chaindata_compact_inprogress', 'unavailable')} debt_bytes={metrics.get('l2chaindata_compact_debt', 'unavailable')}")
        rows.append(f"  L0_sublevels={metrics.get('l2chaindata_tables_level0_sublevels', 'unavailable')} block_cache_hits={metrics.get('l2chaindata_cache_block_hit', 'unavailable')} block_cache_misses={metrics.get('l2chaindata_cache_block_miss', 'unavailable')}")
        rows.extend(health.node_status_lines(name, node, sample.get('progress', {}).get(name, {})))
    for device, rates in sample.get('host_rates', {}).items():
        rows.append(f"{device}: read_MB_s={rates.get('read_MB_s', 'unavailable')} write_MB_s={rates.get('write_MB_s', 'unavailable')} read_await_ms={rates.get('read_await_ms', 'unavailable')} write_await_ms={rates.get('write_await_ms', 'unavailable')} queue={rates.get('avg_queue', 'unavailable')}")
    rows.extend([stage_hint(sample), f'Captures started: {gate.count}/{gate.limit}; episode active: {tracker.active is not None}',
                 'Light RPC samples do not measure historical/stateful RPC latency. Log counts cover retained logs, not all RPC requests.',
                 'Validation pending=0 and rounded posting backlog=0 do not prove full catch-up. Idle freezer writes alone do not prove a stall.',
                 'Input gauges and cross-node observations are approximate; inspect stored errors and timestamps.',
                 'eth_syncing=false does not exclude peer lag. Recovery means two samples at <=1 block and <=1s.'])
    return '\n'.join(rows) + '\n'


def monitor(args, helper, stop):
    (args.output / 'episodes.jsonl').touch(exist_ok=True)
    tracker = LagTracker(args.lag_blocks, args.lag_seconds)
    gate = CaptureGate(args.cooldown, args.max_captures)
    history = deque(maxlen=max(2, math.ceil(120 / args.interval)))
    previous = None
    captures = []
    folders = {}
    progress_tracker = health.ProgressTracker(max_gap=max(20, args.interval * 3))
    with ThreadPoolExecutor(max_workers=6) as probes, ThreadPoolExecutor(max_workers=1) as profiler, \
            health.LogMonitor(args.output, getattr(args, 'log_interval', 30),
                              getattr(args, 'log_max_lines', 10000), getattr(args, 'slow_rpc_seconds', 5)) as logs:
        while not stop.is_set():
            sampled_at = time.monotonic()
            sample = collect_sample(args, helper, probes)
            sample['collector_version'] = VERSION
            sample['comparison'] = compare(sample, args.max_observation_skew)
            sample['host_rates'] = {device: helper.host_rates(previous['host_counters'].get(device) if previous else None,
                                       counters, sample['monotonic'] - previous['monotonic'] if previous else 0)
                                    for device, counters in sample['host_counters'].items()}
            sample['progress'] = progress_between(previous, sample)
            progress_tracker.update(sample)
            logs.update(sample)
            for notice in health.changes(previous, sample):
                append_json(args.output / 'health-events.jsonl', notice)
                print('health', notice['utc'], notice['node'], notice['event'], flush=True)
            history.append(sample)
            for event in tracker.update(sample):
                if event['event'] == 'detected':
                    folder = args.output / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
                    folder.mkdir()
                    folders[event['episode_id']] = folder
                    event['folder'] = str(folder)
                    reason = gate.reason(time.monotonic())
                    event['capture_status'] = 'skipped: ' + reason if reason else 'started'
                    write_json(folder / 'trigger.json', dict(event, sample=sample))
                    with (folder / 'pre-trigger.jsonl').open('w') as stream:
                        for before in history:
                            stream.write(json.dumps(before, allow_nan=False) + '\n')
                    if reason is None:
                        finished = threading.Event()
                        future = profiler.submit(capture_incident, args, helper, folder, sample, finished)
                        gate.started(time.monotonic(), future)
                        captures.append((folder, finished, sample['monotonic']))
                folder = folders.get(event['episode_id'])
                if folder:
                    write_json(folder / 'episode.json', event)
                append_json(args.output / 'episodes.jsonl', event)
                print(event['event'], event['episode_id'], 'peak blocks=', event['peak_blocks'], event.get('capture_status', ''), flush=True)
            for folder, finished, trigger_time in captures[:]:
                append_json(folder / 'during-capture.jsonl', sample)
                if finished.is_set() and sample['monotonic'] - trigger_time >= 60:
                    captures.remove((folder, finished, trigger_time))
            sample['capture_in_progress'] = gate.future is not None and not gate.future.done()
            append_json(args.output / ('samples-' + sample['utc'][:10] + '.jsonl'), sample)
            write_json(args.output / 'latest.json', sample)
            text = summary(sample, tracker, gate)
            temporary = args.output / 'latest.txt.tmp'
            temporary.write_text(text)
            temporary.replace(args.output / 'latest.txt')
            previous = sample
            stop.wait(max(0, args.interval - (time.monotonic() - sampled_at)))
        if tracker.active:
            event = tracker.finish(previous, 'monitor_stopped; recovery unknown')
            append_json(args.output / 'episodes.jsonl', event)
            write_json(folders[event['episode_id']] / 'episode.json', event)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version='watch-forwarder-lag.py ' + VERSION)
    parser.add_argument('--main-container', default='main-nitro-1')
    parser.add_argument('--forwarder-container', default='forwarder-nitro-1')
    parser.add_argument('--main-rpc', default='http://127.0.0.1:4100')
    parser.add_argument('--forwarder-rpc', default='http://127.0.0.1:4200')
    parser.add_argument('--main-metrics', default='http://127.0.0.1:6070')
    parser.add_argument('--forwarder-metrics', default='http://127.0.0.1:6270')
    parser.add_argument('--pprof', default='http://127.0.0.1:6071', help='Container loopback URL; accessed using nsenter')
    parser.add_argument('--helper', type=Path, default=Path(__file__).with_name('watch-rpc-timeouts.py'))
    parser.add_argument('--output', type=Path, default=Path('/data/forwarder-lag-captures'))
    parser.add_argument('--interval', type=float, default=5)
    parser.add_argument('--lag-blocks', type=int, default=30)
    parser.add_argument('--lag-seconds', type=float, default=5)
    parser.add_argument('--max-observation-skew', type=float, default=1)
    parser.add_argument('--cooldown', type=float, default=300)
    parser.add_argument('--max-captures', type=int, default=20)
    parser.add_argument('--profile-seconds', type=int, default=15)
    parser.add_argument('--log-interval', type=float, default=30, help='Seconds between asynchronous bounded Docker log reads')
    parser.add_argument('--log-max-lines', type=int, default=10000, help='Per-container read bound; reaching it marks log coverage limited')
    parser.add_argument('--slow-rpc-seconds', type=float, default=5, help='Logged served-RPC duration threshold; not an active historical RPC probe')
    parser.add_argument('--disk', action='append', help='Repeat to select disks; default all Linux block devices except partitions/loop/ram/sr')
    args = parser.parse_args()
    if any(not math.isfinite(value) or value <= 0 for value in (args.interval, args.lag_seconds, args.max_observation_skew, args.cooldown)) or args.interval < 2 or args.lag_blocks < 1 or args.max_captures < 1 or not 1 <= args.profile_seconds <= 60:
        parser.error('Use interval >=2, positive thresholds/cooldown/limit and profile seconds 1..60')
    if not math.isfinite(args.log_interval) or args.log_interval < 10 or args.log_max_lines < 100 or not math.isfinite(args.slow_rpc_seconds) or args.slow_rpc_seconds <= 0:
        parser.error('Use log-interval >=10, log-max-lines >=100 and positive finite slow-rpc-seconds')
    if args.disk is None:
        args.disk = [device.name for device in Path('/sys/class/block').glob('*')
                     if not (device / 'partition').exists() and not device.name.startswith(('loop', 'ram', 'sr'))]
    helper = load_helper(args.helper)
    args.output.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    with (args.output / '.watch.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, 'A lag watcher already uses this output directory.\n')
        write_json(args.output / 'watcher.json', {'version': VERSION, 'started_utc': utc_now(),
                                                'settings': {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}})
        print(f'Lag collector {VERSION}: comparing {args.main_container} and {args.forwarder_container} every {args.interval:g}s; '
              f'trigger >= {args.lag_blocks} blocks OR >= {args.lag_seconds:g}s for two valid samples. Output: {args.output}', flush=True)
        monitor(args, helper, stop)


if __name__ == '__main__':
    main()
