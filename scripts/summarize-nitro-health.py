#!/usr/bin/env python3
"""Read saved observations for both Nitro containers without contacting the nodes."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import math
from pathlib import Path


_spec = importlib.util.spec_from_file_location('nitro_health', Path(__file__).with_name('nitro_health.py'))
health = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(health)
VERSION = health.VERSION


def fmt(value):
    return 'unavailable' if value is None else f'{value:,.3f}'.rstrip('0').rstrip('.')


def percentile(counts, fraction):
    target = math.ceil(sum(counts.values()) * fraction)
    if not target:
        return None
    cumulative = 0
    for value, count in sorted(counts.items()):
        cumulative += count
        if cumulative >= target:
            return value


def records(folder, pattern, since, until, malformed):
    for filename in sorted(folder.glob(pattern)):
        day = filename.stem.split('-', 1)[1]
        if not since.date().isoformat() <= day <= until.date().isoformat():
            continue
        with filename.open() as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise ValueError('Not an object')
                    yield value
                except (ValueError, TypeError):
                    malformed[0] += 1


def covered_seconds(intervals):
    end = None
    covered = 0
    for start, finish in sorted(intervals):
        if end is None or start > end:
            covered += (finish - start).total_seconds()
        elif finish > end:
            covered += (finish - end).total_seconds()
        end = max(end, finish) if end else finish
    return covered


def report(folder, since, until):
    malformed = [0]
    nodes = {name: {'samples': 0, 'rpc_errors': 0, 'metrics_errors': 0,
                    'stopped_samples': 0, 'initializations': Counter(),
                    'instances': set(), 'groups': {}, 'previous': None,
                    'latest': None, 'intervals': defaultdict(int),
                    'deltas': Counter(), 'resets': Counter(), 'available': Counter()}
             for name in ('main', 'forwarder')}
    lag, gap, sample_times = Counter(), Counter(), []
    for row in records(folder, 'samples-*.jsonl', since, until, malformed):
        try:
            when = health.stamp(row['utc'])
            if not since <= when <= until:
                continue
            sample_times.append(when)
            comparison = row.get('comparison', {})
            if comparison.get('valid') and all(health.number(comparison.get(key)) for key in ('blocks', 'timestamp_seconds')):
                lag[comparison['blocks']] += 1
                gap[comparison['timestamp_seconds']] += 1
            for name, state in nodes.items():
                node = row.get('nodes', {}).get(name, {})
                identity = node.get('identity', {})
                instance = health.active_instance(node)
                state['stopped_samples'] += identity.get('running') is False or identity.get('pid') == 0
                state['samples'] += 1
                state['rpc_errors'] += bool(node.get('rpc_error') or not node.get('rpc'))
                state['metrics_errors'] += bool(node.get('metrics_error') or not node.get('metrics'))
                state['latest'] = node
                metrics = node.get('metrics', {})
                if instance and not node.get('identity_error'):
                    state['instances'].add(instance)
                    group = state['groups'].setdefault(instance, {'metrics': {}, 'head': []})
                    if health.number(node.get('rpc', {}).get('head')):
                        group['head'].append(node['rpc']['head'])
                        group['head'] = [group['head'][0], group['head'][-1]]
                    for key in ('l2chaindata_compact_debt', 'l2chaindata_tables_level0_sublevels',
                                'arb_validator_msg_count_validated', 'arb_validator_validations_failed',
                                'chain_head_finalized', 'arb_inbox_latest_batch',
                                'arb_batchposter_estimated_batch_backlog'):
                        value = metrics.get(key)
                        if health.number(value):
                            values = group['metrics'].setdefault(key, [value, value, value, value, 0])
                            values[1], values[2], values[3] = value, min(values[2], value), max(values[3], value)
                            values[4] += 1
                previous = state['previous']
                if instance and previous and instance == previous[0] and not node.get('identity_error'):
                    elapsed = (when - previous[1]).total_seconds()
                    if 0 < elapsed <= 20:
                        keys = (*health.COUNTERS, 'arb_validator_msg_count_validated', 'chain_head_finalized')
                        for key in keys:
                            current, before = metrics.get(key), previous[2].get(key)
                            if health.number(current) and health.number(before):
                                delta = health.metric_delta(key, before, current)
                                if delta is None:
                                    if before <= 0 < current and key in health.INITIALIZED_GAUGES:
                                        state['initializations'][key] += 1
                                    continue
                                state['available'][key] += 1
                                if delta >= 0:
                                    state['deltas'][key] += delta
                                    state['intervals'][key] += elapsed
                                else:
                                    state['resets'][key] += 1
                state['previous'] = (instance, when, metrics) if instance and not node.get('identity_error') else None
        except (KeyError, TypeError, ValueError):
            malformed[0] += 1
    logs = {name: {'counts': Counter(), 'ids': set(), 'intervals': [], 'limited': 0,
                   'errors': 0, 'edge_windows': 0, 'max_rpc': None, 'max_freezer': None,
                   'max_freezer_blocks': None, 'rpc_events': {}, 'rpc_detail_windows': 0,
                   'rpc_detail_dropped': 0, 'rpc_legacy_windows': 0, 'rpc_thresholds': set()}
            for name in nodes}
    for window in records(folder, 'logs-*.jsonl', since, until, malformed):
        try:
            name = window['node']
            start, finish = health.stamp(window['since']), health.stamp(window['until'])
            if name not in logs or finish <= since or start >= until:
                continue
            state = logs[name]
            if window.get('error'):
                state['errors'] += 1
                continue
            if start < since or finish > until:
                state['edge_windows'] += 1
                continue  # Counts cannot be prorated at a requested boundary.
            if window['id'] in state['ids']:
                continue
            state['ids'].add(window['id'])
            state['intervals'].append((start, finish))
            state['limited'] += bool(window.get('coverage_limited'))
            state['counts'].update(window['counts'])
            if 'rpc_events' in window:
                state['rpc_detail_windows'] += 1
                state['rpc_detail_dropped'] += window.get('rpc_events_dropped', 0)
            else:
                state['rpc_legacy_windows'] += 1
            if health.number(window.get('rpc_slow_threshold_seconds')):
                state['rpc_thresholds'].add(window['rpc_slow_threshold_seconds'])
            for key, target in (('max_rpc_seconds', 'max_rpc'), ('max_freezer_seconds', 'max_freezer'),
                                ('max_freezer_blocks', 'max_freezer_blocks')):
                value = window.get(key)
                if health.number(value):
                    state[target] = max(value, state[target] or 0)
            for event in window.get('rpc_events', window.get('events', [])):
                if (not isinstance(event, dict) or not event.get('id') or
                        not set(event.get('kinds', [])) &
                        {'rpc_slow', 'rpc_canceled', 'rpc_deadline', 'rpc_timeout'}):
                    continue
                try:
                    if start <= health.stamp(event['utc']) < finish:
                        state['rpc_events'][event['id']] = event
                except (KeyError, TypeError, ValueError):
                    continue
            # Retain at most 20 unique problem requests while scanning history.
            state['rpc_events'] = dict(sorted(state['rpc_events'].items(),
                                             key=lambda item: health.stamp(item[1]['utc']))[-20:])
        except (KeyError, TypeError, ValueError):
            malformed[0] += 1
    times = sorted(sample_times)
    lines = [f'Both-node health report {VERSION}; read-only UTC {since.isoformat()} to {until.isoformat()}',
             f'Samples={len(times)}; malformed records skipped={malformed[0]}']
    if times:
        largest_gap = max(((b - a).total_seconds() for a, b in zip(times, times[1:])), default=0)
        lines.append(f'Observed {times[0].isoformat()} to {times[-1].isoformat()}; '
                     f'largest sample gap={largest_gap:.1f}s; last sample age={(until - times[-1]).total_seconds():.1f}s')
    if any(len(state['instances']) > 1 or state['stopped_samples'] or state['rpc_errors'] for state in nodes.values()):
        lines.append('Mixed operational window: container transitions or RPC unavailability occurred; review recovery before assessing steady-state lag.')
    lines.append(f'Valid head comparisons={sum(lag.values())}/{len(times)}; '
                 f'lag blocks p95={fmt(percentile(lag, .95))} p99={fmt(percentile(lag, .99))} max={fmt(max(lag) if lag else None)}; '
                 f'timestamp gap p99={fmt(percentile(gap, .99))}s')
    for name, state in nodes.items():
        lines.extend(['', f'{name}: instances={len(state["instances"])} stopped samples={state["stopped_samples"]} RPC unavailable samples={state["rpc_errors"]} '
                      f'metrics unavailable samples={state["metrics_errors"]}'])
        if state['latest']:
            latest = state['latest']
            identity = latest.get('identity', {})
            lines.append(f'  Last Docker status={identity.get("status", "unavailable")} '
                         f'restarts={identity.get("restart_count", "unavailable")} oom={identity.get("oom_killed", "unavailable")}')
            health_data = latest.get('health', {})
            # Recompute from raw gauges so old .1 journals do not preserve the zero-gauge display bug.
            validation = health.validation_observation(latest.get('metrics', {}))
            lines.append('  Last validation message gap=' + fmt(validation['validation_message_gap']) +
                         '; validation activity=' + validation['validation_activity'] +
                         '; freezer cutoff=' + fmt(health_data.get('freezer_eligibility_cutoff')))
        for key in (*health.COUNTERS, 'arb_validator_msg_count_validated', 'chain_head_finalized'):
            observed = state['available'][key]
            lines.append(f'  {key}: observed increments={fmt(state["deltas"][key] if observed else None)} '
                         f'resets/decreases={state["resets"][key]} paired intervals={observed} '
                         f'zero-baseline initializations excluded={state["initializations"][key]}')
        for instance, group in state['groups'].items():
            lines.append('  Instance ' + instance)
            if group['head']:
                lines.append(f'    head first={group["head"][0]} last={group["head"][-1]}')
            for key, values in group['metrics'].items():
                scale = 2**30 if key == 'l2chaindata_compact_debt' else 1
                suffix = ' GiB' if scale != 1 else ''
                lines.append(f'    {key}{suffix}: first={fmt(values[0] / scale)} last={fmt(values[1] / scale)} '
                             f'min={fmt(values[2] / scale)} max={fmt(values[3] / scale)} samples={values[4]}')
        logged = logs[name]
        lines.append(f'  Docker log windows={len(logged["ids"])}; covered retained-log intervals={covered_seconds(logged["intervals"]):.1f}s; '
                     f'limited windows={logged["limited"]}; read errors={logged["errors"]}; boundary windows excluded={logged["edge_windows"]}')
        lines.append(f'  RPC detail retention: independent windows={logged["rpc_detail_windows"]}; '
                     f'dropped details={logged["rpc_detail_dropped"]}; legacy windows={logged["rpc_legacy_windows"]}; '
                     f'recorded slow thresholds seconds={sorted(logged["rpc_thresholds"])}')
        if logged['ids']:
            for key in health.LOG_KINDS:
                lines.append(f'    {key}={logged["counts"][key]}')
            rpc_duration = fmt(logged['max_rpc']) + ('s' if logged['max_rpc'] is not None else '')
            freezer_duration = fmt(logged['max_freezer']) + ('s' if logged['max_freezer'] is not None else '')
            lines.append(f'    max logged RPC duration={rpc_duration}; max freezer batch duration={freezer_duration}; '
                         f'max freezer batch blocks={fmt(logged["max_freezer_blocks"])}')
            if logged['rpc_events']:
                lines.append('    Recent retained slow/canceled/deadline/timeout RPC events (up to 20; UTC):')
                for event in logged['rpc_events'].values():
                    lines.append(f'      {event["utc"]} {event.get("rpc_method", "unavailable")} '
                                 f'duration_s={fmt(event.get("duration_seconds"))} '
                                 f'peer={event.get("rpc_peer", "unavailable")} '
                                 f'reqid={event.get("rpc_request_id", "unavailable")} '
                                 f'kinds={",".join(event["kinds"])}')
        else:
            lines.append('    Log counts unavailable; older collectors did not journal log windows.')
    lines.extend(['', 'Counter differences exclude changed instances, missing metrics and sample gaps over 20s.',
                  'Stopped Docker states are separate from active instances. Zero-initialized chain-position gauges do not count as completed work; raw values are retained.',
                  'Log categories overlap. Counts cover retained Docker logs, not all requests; rotation and capped reads limit coverage.',
                  'RPC details have an independent bounded buffer in new windows; drops are explicit. Legacy details may have been evicted. Only the latest 20 are displayed here.',
                  'Logged RPC duration is not the maximum across all requests. Nginx timing logs use a separate HTTP selector.',
                  'Startup nonce initialization is separate from later confirmations. Pending workers/backlog zero does not prove full catch-up.',
                  'No ancient writes alone does not prove a freezer stall. Light RPC probes do not establish historical/stateful RPC latency.'])
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--output', type=Path, default=Path('/data/forwarder-lag-captures'), help='Existing collector history directory')
    parser.add_argument('--since', type=health.stamp)
    parser.add_argument('--until', type=health.stamp, default=datetime.now(timezone.utc))
    parser.add_argument('--minutes', type=float, default=60, help='Lookback when --since is omitted')
    args = parser.parse_args()
    if not math.isfinite(args.minutes) or args.minutes <= 0:
        parser.error('minutes must be positive and finite')
    since = args.since or args.until - timedelta(minutes=args.minutes)
    if since >= args.until:
        parser.error('since must precede until')
    if not args.output.is_dir():
        parser.error('Collector history directory does not exist')
    print(report(args.output, since, args.until), end='')


if __name__ == '__main__':
    main()
