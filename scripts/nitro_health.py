"""Read-only health observations used by the existing two-node lag collector."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile
import time


VERSION = '2026-11-04.1'
RPC_DETAIL_LIMIT = 1000
RPC_DETAIL_KINDS = frozenset(('rpc_canceled', 'rpc_deadline', 'rpc_timeout',
                              'rpc_slow', 'rpc_historical_state_unavailable'))
COUNTERS = ('arb_validator_validations_valid', 'arb_validator_validations_failed',
            'l2chaindata_ancient_write', 'l2chaindata_compact_writedelay_counter')
PROGRESS_METRICS = ('chain_head_finalized', 'arb_inbox_latest_batch',
                    'arb_inbox_latest_batch_message', 'arb_validator_msg_count_validated',
                    'arb_validator_msg_count_last_validation_sent', *COUNTERS)
INITIALIZED_GAUGES = frozenset(('arb_sequencenumber_latest', 'arb_sequencenumber_inblock',
                                *(key for key in PROGRESS_METRICS if key not in COUNTERS)))
LOG_KINDS = ('errors', 'critical', 'panic', 'redis_no_sequencer', 'rpc_canceled',
             'rpc_deadline', 'rpc_timeout', 'rpc_slow', 'rpc_reverted',
             'rpc_historical_state_unavailable', 'freezer_batch', 'freezer_slow_batch',
             'freezer_error', 'batch_sent', 'batch_receipt', 'poster_confirmed',
             'poster_nonce_initialized', 'validated_execution')


def stamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Timestamp requires a timezone')
    return result.astimezone(timezone.utc)


def number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def active_instance(node):
    identity = node.get('identity', {})
    pid = identity.get('pid')
    if (node.get('identity_error') or identity.get('running') is False or
            (number(pid) and pid <= 0)):
        return None
    return identity.get('instance')


def metric_delta(key, before, after):
    if not number(before) or not number(after):
        return None
    # A loaded chain position is not work performed during process startup.
    # True counters (bytes written, validations completed) may start at zero.
    if key in INITIALIZED_GAUGES and (before <= 0 or after <= 0):
        return None
    return after - before


def validation_observation(metrics):
    """Require validator activity and a loaded inbox target before reporting its gap."""
    keys = ('arb_validator_msg_count_validated', 'arb_validator_msg_count_created',
            'arb_validator_msg_count_last_validation_sent', 'arb_validator_validations_valid',
            'arb_validator_validations_failed', 'arb_validator_validations_pending')
    present = any(number(metrics.get(key)) for key in keys)
    active = any(number(metrics.get(key)) and metrics[key] > 0 for key in keys)
    inbox, validated = metrics.get('arb_inbox_latest_batch_message'), metrics.get('arb_validator_msg_count_validated')
    gap = inbox - validated if active and number(inbox) and inbox > 0 and number(validated) and validated >= 0 else None
    return {'validation_activity': 'observed' if active else 'not observed' if present else 'unavailable',
            'validation_message_gap': gap}


def io_limits(identity, proc_root=Path('/proc'), cgroup_root=Path('/sys/fs/cgroup')):
    """Read direct and ancestor cgroup-v2 limits; never write controller files."""
    if not identity.get('running') or identity.get('pid', 0) <= 0:
        raise ValueError('Container is not running')
    membership = next((line[3:] for line in
                       (proc_root / str(identity['pid']) / 'cgroup').read_text().splitlines()
                       if line.startswith('0::')), None)
    if membership is None:
        raise ValueError('Unified cgroup membership unavailable')
    root = cgroup_root.resolve()
    directory = (root / membership.lstrip('/')).resolve()
    directory.relative_to(root)
    if directory == root:
        raise ValueError('Container has no separate cgroup')
    direct = directory / 'io.max'
    if not direct.is_file():
        raise ValueError('cgroup-v2 io.max unavailable')
    scopes = []
    current = directory
    while True:
        control = current / 'io.max'
        if control.is_file():
            limits = {}
            for line in control.read_text().splitlines():
                fields = line.split()
                if fields and re.fullmatch(r'\d+:\d+', fields[0]):
                    values = dict(field.split('=', 1) for field in fields[1:] if '=' in field)
                    limits[fields[0]] = values
            scopes.append({'path': str(control), 'limits': limits})
        if current == root:
            break
        current = current.parent
    result = {'scopes': scopes, 'observed_utc': datetime.now(timezone.utc).isoformat()}
    for filename in ('memory.current', 'memory.max', 'memory.swap.current'):
        control = directory / filename
        if control.is_file():
            value = control.read_text().strip()
            result[filename] = int(value) if value.isdecimal() else value
    events = directory / 'memory.events'
    if events.is_file():
        result['memory.events'] = {fields[0]: int(fields[1]) for fields in
                                   (line.split() for line in events.read_text().splitlines())
                                   if len(fields) == 2 and fields[1].isdecimal()}
    cpu = directory / 'cpu.stat'
    if cpu.is_file():
        result['cpu.stat'] = {fields[0]: int(fields[1]) for fields in
                             (line.split() for line in cpu.read_text().splitlines())
                             if len(fields) == 2 and fields[1].isdecimal()}
    return result


def duration_seconds(text):
    parts = re.findall(r'([\d.]+)(ns|µs|μs|us|ms|s|m|h)', text)
    if not parts or ''.join(value + unit for value, unit in parts) != text:
        return None
    scales = {'ns': 1e-9, 'µs': 1e-6, 'μs': 1e-6, 'us': 1e-6,
              'ms': 1e-3, 's': 1, 'm': 60, 'h': 3600}
    try:
        result = sum(float(value) * scales[unit] for value, unit in parts)
        return result if math.isfinite(result) else None
    except ValueError:
        return None


def rpc_caller_fields(message):
    # Consume whole quoted values so text inside err/args cannot impersonate
    # the connection metadata supplied by the RPC logger.
    attributes = {}
    for match in re.finditer(r'\b([A-Za-z_][\w.-]*)=("(?:\\.|[^"\\])*"|\S+)', message):
        try:
            attributes[match[1]] = json.loads(match[2]) if match[2].startswith('"') else match[2]
        except ValueError:
            continue
    result = {}
    peer = attributes.get('conn', '')
    if isinstance(peer, str) and len(peer) <= 80:
        try:
            host, port = peer.rsplit(':', 1)
            bracketed = host.startswith('[') and host.endswith(']')
            if ':' in host and not bracketed:
                raise ValueError('IPv6 connection needs brackets')
            ipaddress.ip_address(host[1:-1] if bracketed else host)
            if port.isascii() and port.isdecimal() and 0 <= int(port) <= 65535:
                result['rpc_peer'] = peer
        except ValueError:
            pass
    request_id = attributes.get('reqid', '')
    if isinstance(request_id, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', request_id):
        result['rpc_request_id'] = request_id
    return result


def log_event(line, slow_seconds=5):
    """Classify the log header, not severity-like strings inside RPC arguments."""
    clean = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
    match = re.match(r'^(\d{4}-\d\d-\d\dT\S+)\s+(.*)', clean)
    if not match:
        return None
    try:
        stamp(match[1])
    except ValueError:
        return None
    body = match[2]
    header = re.match(r'^(TRACE|DEBUG|INFO|WARN|ERROR|CRIT)\s*\[[^]]+\]\s*(.*)', body)
    level, message = (header[1], header[2]) if header else ('', body)
    kinds = []
    if level in ('ERROR', 'CRIT'):
        kinds.append('errors')
    if level == 'CRIT':
        kinds.append('critical')
    if message.startswith(('panic:', 'fatal error:')):
        kinds.append('panic')
    if 'no sequencer appears to want the lockout on redis' in message:
        kinds.append('redis_no_sequencer')
    fields = {}
    rpc = re.match(r'Served\s+([\w]+)\b', message) if header else None
    if rpc:
        fields['rpc_method'] = rpc[1] if re.fullmatch(r'[A-Za-z0-9_]{1,128}', rpc[1]) else 'unavailable'
        fields.update(rpc_caller_fields(message))
        elapsed = re.search(r'\bduration=(\S+)', message)
        seconds = duration_seconds(elapsed[1]) if elapsed else None
        if seconds is not None:
            fields['duration_seconds'] = seconds
            if seconds >= slow_seconds:
                kinds.append('rpc_slow')
        # Error text precedes large argument/return payloads in served-RPC logs.
        error = re.search(r'\berr=("(?:[^"\\]|\\.)*"|\S+)', message)
        error = error[1].lower() if error else ''
        if re.search(r'context cancel(?:ed|led)', error):
            kinds.append('rpc_canceled')
        if re.search(r'deadline(?:\s+has\s+been)?\s+(?:exceeded|expired)', error):
            kinds.append('rpc_deadline')
        if re.search(r'\btimeouts?\b|\btimed[\s-]+out\b', error):
            kinds.append('rpc_timeout')
        if 'execution reverted' in error:
            kinds.append('rpc_reverted')
        if 'required historical state unavailable' in error:
            kinds.append('rpc_historical_state_unavailable')
    for fragment, kind in (
            ('Chain freezer batch appended', 'freezer_batch'),
            ('Slow chain freezer batch', 'freezer_slow_batch'),
            ('BatchPoster: batch sent', 'batch_sent'),
            ('Got successful receipt from batch poster transaction', 'batch_receipt'),
            ('validated execution', 'validated_execution')):
        if header and message.startswith(fragment):
            kinds.append(kind)
    if header and message.startswith(('Error in block freeze operation',
                                      'Failed to flush frozen tables', 'Failed to delete frozen',
                                      'Failed to delete dangling side blocks')):
        kinds.append('freezer_error')
    if header and message.startswith('Data poster transactions confirmed'):
        previous = re.search(r'\bpreviousNonce=([\d,]+)', message)
        kinds.append('poster_nonce_initialized' if previous and int(previous[1].replace(',', '')) == 0
                     else 'poster_confirmed')
    for key in ('blocks', 'maxBatchBlocks', 'first', 'last', 'messageCount',
                'sequenceNumber', 'previousNonce', 'newNonce'):
        value = re.search(r'\b' + key + r'=([\d,]+)(?=\s|$)', message)
        if value:
            digits = value[1].replace(',', '')
            if len(digits) <= 30:
                fields[key] = int(digits)
    if 'freezer_batch' in kinds or 'freezer_slow_batch' in kinds:
        elapsed = re.search(r'\belapsed=(\S+)', message)
        if elapsed:
            fields['elapsed_seconds'] = duration_seconds(elapsed[1])
    if not kinds:
        return None
    # Retain a title, selected numeric fields and validated caller metadata.
    # Request bodies, URLs and keys are not retained.
    title = re.split(r'\s+[A-Za-z_][\w.-]*=', message, maxsplit=1)[0]
    title = re.sub(r'https?://\S+', '[url]', title)[:200].strip()
    return {'utc': match[1], 'kinds': kinds, 'level': level, 'message': title,
            'id': hashlib.sha256(clean.encode()).hexdigest(), **fields}


def scan_logs(container_id, instance, since, until, max_lines=10000, slow_seconds=5):
    """Bounded Docker read, spooled to disk; no raw request payloads are retained."""
    result = {'container_id': container_id, 'instance': instance, 'since': since, 'until': until,
              'id': hashlib.sha256((container_id + instance + since + until).encode()).hexdigest(),
              'counts': dict.fromkeys(LOG_KINDS, 0), 'events': [], 'rpc_events': [], 'lines': 0,
              'rpc_detail_limit': RPC_DETAIL_LIMIT, 'rpc_events_dropped': 0,
              'rpc_slow_threshold_seconds': slow_seconds,
              'max_rpc_seconds': None, 'max_freezer_seconds': None,
              'max_freezer_blocks': None, 'coverage_limited': False}
    with tempfile.TemporaryFile(mode='w+t', encoding='utf-8', errors='replace') as stream:
        try:
            process = subprocess.run(['docker', 'logs', '--timestamps', '--since', since,
                                      '--until', until, '--tail', str(max_lines), container_id],
                                     stdout=stream, stderr=subprocess.STDOUT, timeout=8)
        except (OSError, subprocess.TimeoutExpired) as exc:
            result['error'] = type(exc).__name__ + ': Docker log read unavailable'
            return result
        if process.returncode:
            result['error'] = f'Docker logs exited {process.returncode}'
            return result
        stream.seek(0)
        since_time, until_time = stamp(since), stamp(until)
        while True:
            line = stream.readline(65537)
            if not line:
                break
            if not line.endswith('\n'):
                while True:
                    rest = stream.readline(65537)
                    if not rest or rest.endswith('\n'):
                        break
            result['lines'] += 1
            # A very large RPC payload must not create an unbounded event/journal row.
            event = log_event(line[:65536], slow_seconds)
            if event is None:
                continue
            when = stamp(event['utc'])
            if not since_time <= when < until_time:
                continue  # Half-open windows avoid double-counting shared boundaries.
            for kind in event['kinds']:
                result['counts'][kind] += 1
            if RPC_DETAIL_KINDS.intersection(event['kinds']):
                result['rpc_events'].append(event)
                if len(result['rpc_events']) > RPC_DETAIL_LIMIT:
                    result['rpc_events'].pop(0)
                    result['rpc_events_dropped'] += 1
            if ('freezer_batch' in event['kinds'] or 'freezer_slow_batch' in event['kinds']) and 'blocks' in event:
                result['max_freezer_blocks'] = max(event['blocks'], result['max_freezer_blocks'] or 0)
            for field, maximum in (('duration_seconds', 'max_rpc_seconds'),
                                   ('elapsed_seconds', 'max_freezer_seconds')):
                value = event.get(field)
                if number(value):
                    result[maximum] = max(value, result[maximum] or 0)
            if event['kinds'] != ['rpc_reverted']:
                result['events'].append(event)
                if len(result['events']) > 100:
                    result['events'].pop(0)
        result['coverage_limited'] = result['lines'] >= max_lines
    result['retained_events'] = len(result['events'])
    result['retained_rpc_events'] = len(result['rpc_events'])
    return result


class LogMonitor:
    """Log reads never block the RPC/metrics sampling thread."""

    def __init__(self, output, interval=30, max_lines=10000, slow_seconds=5):
        self.output, self.interval, self.max_lines, self.slow_seconds = output, interval, max_lines, slow_seconds
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.states = {}

    def close(self):
        self.pool.shutdown(wait=True)

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.close()

    def update(self, sample):
        for name, node in sample['nodes'].items():
            identity = node.get('identity', {})
            instance = identity.get('instance')
            if not instance or not identity.get('container_id'):
                continue
            state = self.states.get(name)
            if state is None:
                state = self.states[name] = {'instance': instance, 'cursor': sample['utc'],
                                            'totals': Counter(), 'future': None, 'next': 0,
                                            'latest': None, 'coverage_limited_windows': 0}
            future = state['future']
            if future is not None and future.done():
                try:
                    result = future.result()
                except Exception as exc:
                    result = {'container_id': identity['container_id'], 'instance': state['instance'],
                              'since': state['cursor'], 'until': sample['utc'],
                              'error': type(exc).__name__ + ': log worker failed'}
                result['node'] = name
                with (self.output / ('logs-' + result['until'][:10] + '.jsonl')).open('a') as stream:
                    stream.write(json.dumps(result, allow_nan=False) + '\n')
                state['future'] = None
                # The old instance's completed read is journaled, never attached to the new one.
                if result['instance'] == instance:
                    state['latest'] = result
                    if not result.get('error'):
                        state['totals'].update(result['counts'])
                        state['cursor'] = result['until']
                        state['coverage_limited_windows'] += int(result['coverage_limited'])
            if state['instance'] != instance and state['future'] is None:
                state = self.states[name] = {'instance': instance, 'cursor': sample['utc'],
                                            'totals': Counter(), 'future': None, 'next': 0,
                                            'latest': None, 'coverage_limited_windows': 0}
            latest = state['latest'] if state['instance'] == instance else None
            if latest:
                node['logs'] = {key: value for key, value in latest.items() if key not in ('events', 'rpc_events')}
                recent = {event['id']: event for event in
                          latest.get('events', []) + latest.get('rpc_events', [])}
                node['logs']['recent_events'] = sorted(recent.values(), key=lambda event: stamp(event['utc']))[-3:]
                node['logs']['totals_since_monitor_instance'] = dict(state['totals'])
                node['logs']['coverage_limited_windows'] = state['coverage_limited_windows']
                node['logs']['age_seconds'] = max(0, (stamp(sample['utc']) - stamp(latest['until'])).total_seconds())
            else:
                node['logs'] = {'pending': True, 'coverage_since': state['cursor']}
            if (state['instance'] == instance and state['future'] is None and
                    sample['monotonic'] >= state['next'] and sample['utc'] > state['cursor']):
                state['future'] = self.pool.submit(scan_logs, identity['container_id'], instance,
                                                   state['cursor'], sample['utc'],
                                                   self.max_lines, self.slow_seconds)
                state['next'] = sample['monotonic'] + self.interval


class ProgressTracker:
    def __init__(self, max_gap=20):
        self.states = {}
        self.max_gap = max_gap

    def update(self, sample):
        for name, node in sample['nodes'].items():
            instance = active_instance(node)
            if not instance:
                self.states.pop(name, None)
                continue
            previous = self.states.get(name, {})
            now = sample['monotonic']
            same = (previous.get('instance') == instance and
                    0 < now - previous.get('monotonic', now) <= self.max_gap)
            state = previous if same else {'instance': instance, 'values': {}}
            health = {'baseline_reset': not same}
            metrics = node.get('metrics', {})
            rpc = node.get('rpc', {})
            values = {'head': rpc.get('head'), 'validated': metrics.get('arb_validator_msg_count_validated'),
                      'finalized': metrics.get('chain_head_finalized'),
                      'ancient_write': metrics.get('l2chaindata_ancient_write'),
                      'inbox_batch': metrics.get('arb_inbox_latest_batch')}
            for key, value in values.items():
                if not number(value):
                    state['values'].pop(key, None)
                    continue
                old_value, changed_at = state['values'].get(key, (value, now))
                if value != old_value:
                    changed_at = now
                state['values'][key] = (value, changed_at)
                health[key + '_unchanged_seconds'] = now - changed_at
            health.update(validation_observation(metrics))
            if number(values['head']) and number(values['finalized']):
                health['freezer_eligibility_cutoff'] = max(values['finalized'], max(0, values['head'] - 90000))
            state['monotonic'] = now
            self.states[name] = state
            node['health'] = health


def node_status_lines(name, node, progress):
    identity, metrics = node.get('identity', {}), node.get('metrics', {})
    health, rpc = node.get('health', {}), node.get('rpc', {})
    lines = [f"  Docker: status={identity.get('status', 'unavailable')} restarts={identity.get('restart_count', 'unavailable')} "
             f"oom={identity.get('oom_killed', 'unavailable')} image_id={identity.get('image_id', 'unavailable')}",
             f"  Light RPC sample_ms={round(rpc['rpc_seconds'] * 1000, 1) if number(rpc.get('rpc_seconds')) else 'unavailable'} "
             f"head_step={progress.get('head_delta', 'unavailable')} head_unchanged_s={health.get('head_unchanged_seconds', 'unavailable')}"]
    if health.get('head_unchanged_seconds', 0) >= 30:
        lines.append('  No recent sampled head advance; check offered traffic and upstream input before classifying an outage.')
    for key, title in (('arb_validator_msg_count_validated', 'validated_messages'),
                       ('arb_validator_validations_valid', 'validation_successes'),
                       ('arb_validator_validations_failed', 'validation_failures')):
        if key in metrics:
            lines.append(f"  {title}={metrics[key]} interval_delta={progress.get(key + '_delta', 'unavailable')}")
    if 'arb_validator_msg_count_validated' in metrics:
        validation = validation_observation(metrics)
        gap = validation['validation_message_gap']
        lines.append(f"  validation_activity={validation['validation_activity']} "
                     f"validation_message_gap={gap if gap is not None else 'unavailable'} "
                     f"pending_workers={metrics.get('arb_validator_validations_pending', 'unavailable')} "
                     f"inbox_batch={metrics.get('arb_inbox_latest_batch', 'unavailable')} "
                     f"estimated_batch_backlog={metrics.get('arb_batchposter_estimated_batch_backlog', 'unavailable')}")
        if validation['validation_activity'] == 'not observed':
            lines.append('  Validator activity not observed; unused zero gauges do not establish a backlog or prove the role is enabled.')
    lines.append(f"  finalized={metrics.get('chain_head_finalized', 'unavailable')} "
                 f"freezer_cutoff={health.get('freezer_eligibility_cutoff', 'unavailable')} "
                 f"ancient_write_delta={progress.get('l2chaindata_ancient_write_delta', 'unavailable')}")
    limits = node.get('io_limits', {})
    finite = []
    for scope in limits.get('scopes', []):
        for device, fields in scope['limits'].items():
            for field, value in fields.items():
                if value != 'max':
                    finite.append(f'{device} {field}={value} at {scope["path"]}')
    lines.append('  cgroup I/O: ' + ('; '.join(finite) if finite else
                 'no finite limits in readable container/ancestor scopes' if limits else 'unavailable'))
    if 'memory.current' in limits:
        lines.append(f"  cgroup_memory_bytes_including_cache={limits['memory.current']} "
                     f"memory_max={limits.get('memory.max', 'unavailable')} "
                     f"swap_bytes={limits.get('memory.swap.current', 'unavailable')} "
                     f"oom_kills={limits.get('memory.events', {}).get('oom_kill', 'unavailable')} "
                     f"cpu_percent_one_core_100={progress.get('cpu_percent_one_core_100', 'unavailable')}")
    logs = node.get('logs', {})
    if logs.get('pending') or not logs:
        lines.append('  Logs: waiting for first bounded read; earlier logs not covered.')
    elif logs.get('error'):
        lines.append('  Logs unavailable: ' + logs['error'])
    else:
        counts = logs['counts']
        lines.append(f"  Logs [{logs['since']} .. {logs['until']}): age_s={logs['age_seconds']:.1f} "
                     f"coverage={'LIMITED' if logs['coverage_limited'] else 'retained Docker logs'}")
        lines.append('    ' + ' '.join(f'{key}={counts[key]}' for key in
                     ('errors', 'critical', 'panic', 'redis_no_sequencer', 'rpc_canceled', 'rpc_deadline', 'rpc_timeout', 'rpc_slow',
                      'rpc_historical_state_unavailable', 'freezer_batch',
                      'freezer_slow_batch', 'batch_sent', 'batch_receipt', 'poster_confirmed', 'poster_nonce_initialized')))
        lines.append(f"    max logged RPC seconds={logs.get('max_rpc_seconds')} "
                     f"max freezer seconds={logs.get('max_freezer_seconds')} max freezer blocks={logs.get('max_freezer_blocks')}")
        if 'rpc_detail_limit' in logs:
            lines.append(f"    RPC problem details retained={logs.get('retained_rpc_events', 0)} "
                         f"dropped={logs.get('rpc_events_dropped', 0)} limit={logs['rpc_detail_limit']}; "
                         f"logged slow threshold={logs.get('rpc_slow_threshold_seconds', 'unavailable')}s")
        lines.append('    since monitor/instance reset: ' + ' '.join(
            f'{key}={logs["totals_since_monitor_instance"].get(key, 0)}'
            for key in ('errors', 'rpc_canceled', 'freezer_batch', 'freezer_slow_batch', 'batch_receipt')))
        if logs.get('age_seconds', 0) > 90:
            lines.append('    Log coverage is stale; do not interpret zero counts as a clean current window.')
        for event in logs.get('recent_events', []):
            if set(event['kinds']) & {'errors', 'critical', 'panic', 'rpc_slow',
                                     'rpc_canceled', 'rpc_deadline', 'rpc_timeout'}:
                details = ''.join(f' {label}={event[key]}' for key, label in
                                  (('rpc_peer', 'peer'), ('rpc_request_id', 'reqid'),
                                   ('duration_seconds', 'duration_s')) if key in event)
                lines.append(f"    {event['utc']} {','.join(event['kinds'])}: {event['message']}{details}")
    if progress.get('counter_resets'):
        lines.append('  Counter resets: ' + ', '.join(progress['counter_resets']))
    return lines


def changes(previous, sample):
    """Journal transitions and completed log windows, not repeated cached counts."""
    notices = []
    for name, node in sample['nodes'].items():
        before = (previous or {}).get('nodes', {}).get(name, {})
        identity = node.get('identity', {})
        old_identity = before.get('identity', {})
        events = []
        if identity.get('instance') and old_identity.get('instance') and identity['instance'] != old_identity['instance']:
            events.append('container instance changed; counter baselines reset')
        for field in ('rpc_error', 'metrics_error', 'identity_error'):
            if node.get(field) != before.get(field):
                if node.get(field):
                    events.append(field + ': ' + node[field])
                elif before.get(field):
                    events.append(field + ' recovered')
        if identity.get('running') is False and old_identity.get('running') is not False:
            events.append('container is not running')
        if identity.get('instance') == old_identity.get('instance') and identity.get('instance'):
            current_limits, old_limits = node.get('io_limits', {}), before.get('io_limits', {})
            if 'scopes' in current_limits and 'scopes' in old_limits and current_limits['scopes'] != old_limits['scopes']:
                events.append('cgroup I/O limits changed; read-only observation')
            current_kills = current_limits.get('memory.events', {}).get('oom_kill')
            old_kills = old_limits.get('memory.events', {}).get('oom_kill')
            if number(current_kills) and number(old_kills) and current_kills > old_kills:
                events.append(f'container cgroup OOM-kill counter increased by {current_kills - old_kills}')
        if node.get('health', {}).get('head_unchanged_seconds', 0) >= 30 > before.get('health', {}).get('head_unchanged_seconds', 0):
            events.append('no head advance observed for 30s; inspect offered traffic and upstream input')
        for key in ('arb_validator_validations_failed', 'l2chaindata_compact_writedelay_counter'):
            delta = sample.get('progress', {}).get(name, {}).get(key + '_delta')
            if number(delta) and delta > 0:
                events.append(key + f' increased by {delta:g}')
        logs = node.get('logs', {})
        if logs.get('id') != before.get('logs', {}).get('id') and logs.get('id'):
            counts = logs.get('counts', {})
            if logs.get('coverage_limited') or counts.get('errors', 0) or counts.get('panic', 0) or counts.get('rpc_slow', 0):
                events.append('log window: ' + ' '.join(f'{key}={counts.get(key, 0)}' for key in
                               ('errors', 'panic', 'rpc_canceled', 'rpc_slow', 'redis_no_sequencer')) +
                              ('; coverage limited' if logs.get('coverage_limited') else ''))
        notices.extend({'utc': sample['utc'], 'node': name, 'instance': identity.get('instance'), 'event': event}
                       for event in events)
    return notices
