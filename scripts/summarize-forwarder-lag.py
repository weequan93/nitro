#!/usr/bin/env python3
"""Summarize saved lag samples and episodes within an explicit trial window."""

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Expected a timestamp string')
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Include Z or an explicit UTC offset in timestamps')
    return parsed.astimezone(timezone.utc)


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def node(row, name='forwarder'):
    nodes = row.get('nodes')
    result = nodes.get(name) if isinstance(nodes, dict) else None
    return result if isinstance(result, dict) else {}


def identity(row):
    identifiers = []
    for name in ('main', 'forwarder'):
        info = node(row, name).get('identity', {})
        identifiers.append(info.get('instance') if isinstance(info, dict) else None)
    return tuple(identifiers) if all(identifiers) else None


def metric(row, name):
    info = node(row)
    values = info.get('metrics', {})
    if info.get('metrics_error') or not isinstance(values, dict):
        return None
    return number(values.get(name))


def comparison(row):
    value = row.get('comparison')
    if not isinstance(value, dict) or not value.get('valid'):
        return None
    if number(value.get('blocks')) is None or number(value.get('timestamp_seconds')) is None:
        return None
    return value


def compact_sample(row, since, until, device):
    if not since <= timestamp(row['utc']) <= until:
        return None
    nodes = {}
    keys = ('l2chaindata_compact_debt', 'l2chaindata_compact_inprogress',
            'l2chaindata_compact_writedelay_counter', 'l2chaindata_tables_level0_sublevels',
            'l2chaindata_cache_block_hit', 'l2chaindata_cache_block_miss',
            'hashdb_memcache_clean_hit', 'hashdb_memcache_clean_miss')
    for name in ('main', 'forwarder'):
        info = node(row, name)
        nodes[name] = {'identity': info.get('identity'), 'metrics_error': info.get('metrics_error'),
                       'rpc': {'head': info.get('rpc', {}).get('head')} if isinstance(info.get('rpc'), dict) else {},
                       'metrics': {key: metric(row, key) for key in keys} if name == 'forwarder' else {}}
    host = row.get('host_rates')
    return {'utc': row['utc'], 'comparison': row.get('comparison'), 'nodes': nodes,
            'host_rates': {device: host.get(device, {})} if isinstance(host, dict) else {}}


def read_jsonl(filename, transform=None):
    rows, malformed = [], 0
    with filename.open() as stream:
        for line in stream:
            try:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError('Expected a JSON object')
                selected = transform(value) if transform is not None else value
                if selected is not None:
                    rows.append(selected)
            except (KeyError, TypeError, ValueError):
                malformed += 1
    return rows, malformed


def stall_changes(rows):
    total, intervals, resets = 0, 0, 0
    previous = None
    previous_instance = None
    for row in rows:
        instance = identity(row)
        if instance is None or instance != previous_instance:
            previous = None
        previous_instance = instance
        value = metric(row, 'l2chaindata_compact_writedelay_counter')
        if instance is None or value is None:
            continue
        if previous is not None:
            if value < previous:
                resets += 1
            else:
                total += value - previous
                intervals += 1
        previous = value
    return total if intervals else None, resets


def episode_summary(events, since, until):
    episodes = {}
    malformed = 0
    for event in events:
        try:
            if event.get('event') not in ('detected', 'recovered', 'container_changed', 'monitor_stopped; recovery unknown'):
                raise ValueError('Unknown episode event')
            started = timestamp(event['started_utc'])
            observed = timestamp(event.get('ended_utc') or event.get('detected_utc') or event['started_utc'])
            if observed <= until:
                record = episodes.setdefault(event['episode_id'], {})
                record.update(event)
                record['_started'] = started
                record['_observed'] = observed
        except (KeyError, TypeError, ValueError):
            malformed += 1
    selected = [event for event in episodes.values()
                if event['_started'] <= until and
                (event['event'] == 'detected' or event['_observed'] >= since)]
    recovered = sum(event['event'] == 'recovered' for event in selected)
    unresolved = sum(event['event'] == 'detected' for event in selected)
    interrupted = len(selected) - recovered - unresolved
    carry_in = sum(event['_started'] < since for event in selected)
    return len(selected), recovered, unresolved, interrupted, carry_in, malformed


def fmt(value, divisor=1):
    return 'n/a' if value is None else f'{value / divisor:.3f}'


def quantile(values, probability):
    return sorted(values)[max(0, math.ceil(len(values) * probability) - 1)] if values else None


def head_rates(pairs):
    totals = {name: [0, 0] for name in ('main', 'forwarder')}
    for (before_time, before), (after_time, after) in zip(pairs, pairs[1:]):
        if identity(before) is None or identity(before) != identity(after) or comparison(before) is None or comparison(after) is None:
            continue
        elapsed = (after_time - before_time).total_seconds()
        for name in totals:
            old, new = node(before, name).get('rpc', {}), node(after, name).get('rpc', {})
            old = number(old.get('head')) if isinstance(old, dict) else None
            new = number(new.get('head')) if isinstance(new, dict) else None
            if old is not None and new is not None and new >= old and elapsed > 0:
                totals[name][0] += new - old
                totals[name][1] += elapsed
    return {name: blocks / seconds if seconds else None for name, (blocks, seconds) in totals.items()}


def cache_activity(samples):
    previous = None
    hits = misses = intervals = 0
    for row in samples:
        instance = identity(row)
        hit = metric(row, 'l2chaindata_cache_block_hit')
        miss = metric(row, 'l2chaindata_cache_block_miss')
        if instance is None:
            previous = None
        elif hit is not None and miss is not None:
            if previous and instance == previous[0] and hit >= previous[1] and miss >= previous[2]:
                hits += hit - previous[1]
                misses += miss - previous[2]
                intervals += 1
            previous = instance, hit, miss
    return (hits, misses) if intervals else (None, None)


def summarize(rows, events, since, until, malformed=0, device='vdc', bin_minutes=5):
    selected = {}
    for row in rows:
        try:
            when = timestamp(row['utc'])
            if since <= when <= until:
                selected[when] = row
        except (KeyError, TypeError, ValueError):
            malformed += 1
    pairs = sorted(selected.items())
    output = [f'Read-only forwarder report; requested UTC {since.isoformat()} to {until.isoformat()}',
              f'Malformed JSON/timestamp records skipped: {malformed}']
    if not pairs:
        return '\n'.join(output + ['No samples in this window.']) + '\n'
    times, samples = zip(*pairs)
    valid = [row for row in samples if comparison(row) is not None]
    gaps = [(right - left).total_seconds() for left, right in zip(times, times[1:])]
    intervals = max(0, (times[-1] - times[0]).total_seconds())
    identifiers = list(dict.fromkeys(identity(row) for row in samples if identity(row) is not None))
    episode_counts = episode_summary(events, times[0], times[-1])
    count, recovered, unresolved, interrupted, carry_in, bad_events = episode_counts
    output += [f'Observed UTC {times[0].isoformat()} to {times[-1].isoformat()}: {intervals / 60:.2f} minutes; {len(samples)} samples',
               f'Last sample precedes requested end by {(until - times[-1]).total_seconds():.1f}s; largest sample gap={max(gaps, default=0):.1f}s',
               f'Valid head comparisons={len(valid)}/{len(samples)}; container identity pairs={len(identifiers)}; missing identities={sum(identity(row) is None for row in samples)}',
               f'Samples missing forwarder debt={sum(metric(row, "l2chaindata_compact_debt") is None for row in samples)}; missing compaction count={sum(metric(row, "l2chaindata_compact_inprogress") is None for row in samples)}',
               f'Episodes overlapping observed window={count}: recovered={recovered}, recovery not recorded={unresolved}, interrupted={interrupted}, started before window={carry_in}',
               f'Malformed episode records skipped: {bad_events}']
    if valid:
        blocks = [comparison(row)['blocks'] for row in valid]
        seconds = [comparison(row)['timestamp_seconds'] for row in valid]
        near = sum(abs(block) <= 1 and abs(second) <= 1 for block, second in zip(blocks, seconds))
        high = sum(block >= 30 or second >= 5 for block, second in zip(blocks, seconds))
        output.append(f'Sampled head lag: median={statistics.median(blocks):.1f}, max={max(blocks):.1f} blocks; max timestamp gap={max(seconds):.1f}s; within 1 block/1s={near}/{len(valid)}; >=30 blocks OR >=5s={high}/{len(valid)}')
        output.append(f'Sampled lag quantiles: p95={fmt(quantile(blocks, .95))}, p99={fmt(quantile(blocks, .99))} blocks; timestamp gap p95={fmt(quantile(seconds, .95))}s, p99={fmt(quantile(seconds, .99))}s (nearest rank)')
    rates = head_rates(pairs)
    output.append(f'Mean observed head advance: main={fmt(rates["main"])} blocks/s; forwarder={fmt(rates["forwarder"])} blocks/s; restart/reorg/error intervals excluded')
    debts = [value for row in samples if (value := metric(row, 'l2chaindata_compact_debt')) is not None]
    if debts:
        delta = debts[-1] - debts[0] if len(identifiers) == 1 and all(identity(row) is not None for row in samples) else None
        output.append(f'Debt GiB: first={fmt(debts[0], 2**30)}, last={fmt(debts[-1], 2**30)}, change={fmt(delta, 2**30)}, min={fmt(min(debts), 2**30)}, max={fmt(max(debts), 2**30)}')
    else:
        output.append('Debt GiB: unavailable')
    stalls, resets = stall_changes(samples)
    output.append(f'Observed write-stall counter increments={fmt(stalls)}; counter resets={resets}; changes across container boundaries excluded')
    l0 = [value for row in samples if (value := metric(row, 'l2chaindata_tables_level0_sublevels')) is not None]
    output.append('L0 sublevels max=' + fmt(max(l0) if l0 else None) + (' (not stored by older lag collectors)' if not l0 else ''))
    hits, misses = cache_activity(samples)
    share = 100 * hits / (hits + misses) if hits is not None and hits + misses else None
    cache_samples = sum(metric(row, 'l2chaindata_cache_block_hit') is not None and metric(row, 'l2chaindata_cache_block_miss') is not None for row in samples)
    output.append(f'Pebble block-cache counter increments: hits={fmt(hits)}, misses={fmt(misses)}, hit share={fmt(share)}%; paired metrics available={cache_samples}/{len(samples)} samples')
    output += ['', f'Samples grouped by instantaneous forwarder compaction count; {device} rates cover the preceding interval:',
               'Group          N  maxLag  debtMinGiB  debtMaxGiB  diskMB/sMedian  readAwaitMedianMs  queueMedian']
    for label, active in (('active', True), ('idle', False)):
        group = [row for row in samples if (value := metric(row, 'l2chaindata_compact_inprogress')) is not None and (value > 0) == active]
        output.append(group_line(label, group, device))
    output += ['', f'{bin_minutes}-minute bins UTC (edge bins may be partial):',
               'Start  Inst     N  maxLag  compMax  debtFirstGiB  debtLastGiB  debtMinGiB  debtMaxGiB']
    bins = defaultdict(list)
    for when, row in pairs:
        bucket = datetime.fromtimestamp(int(when.timestamp()) // (bin_minutes * 60) * (bin_minutes * 60), timezone.utc)
        bins[bucket, identity(row)].append(row)
    for (when, instance), group in bins.items():
        debt = [value for row in group if (value := metric(row, 'l2chaindata_compact_debt')) is not None]
        lag = [comparison(row)['blocks'] for row in group if comparison(row) is not None]
        compactions = [value for row in group if (value := metric(row, 'l2chaindata_compact_inprogress')) is not None]
        instance_label = str(identifiers.index(instance) + 1) if instance is not None else '?'
        debt_values = (debt[0], debt[-1], min(debt), max(debt)) if debt else (None,) * 4
        label = when.strftime('%m-%d %H:%M') if bin_minutes >= 60 or times[-1].date() != times[0].date() else when.strftime('%H:%M')
        output.append(f"{label} {instance_label:>5} {len(group):5d} {fmt(max(lag) if lag else None):>7} {fmt(max(compactions) if compactions else None):>8} " +
                      ' '.join(f'{fmt(value, 2**30):>12}' for value in debt_values))
    output += ['', 'Episode counts use watcher confirmations; sampled threshold counts are individual readings.',
               'Missing data and sample gaps limit coverage. Debt is an estimate; compare repeated lows across cycles.',
               'This reads saved observations and does not verify effective compaction settings or prove a causal speedup.']
    return '\n'.join(output) + '\n'


def group_line(label, rows, device):
    lag = [comparison(row)['blocks'] for row in rows if comparison(row) is not None]
    debt = [value for row in rows if (value := metric(row, 'l2chaindata_compact_debt')) is not None]
    throughput, latency, queue = [], [], []
    for row in rows:
        host = row.get('host_rates', {}).get(device, {})
        if not isinstance(host, dict):
            host = {}
        read, write = number(host.get('read_MB_s')), number(host.get('write_MB_s'))
        if read is not None and write is not None:
            throughput.append(read + write)
        if (value := number(host.get('read_await_ms'))) is not None:
            latency.append(value)
        if (value := number(host.get('avg_queue'))) is not None:
            queue.append(value)
    values = (max(lag) if lag else None, min(debt) / 2**30 if debt else None,
              max(debt) / 2**30 if debt else None,
              statistics.median(throughput) if throughput else None,
              statistics.median(latency) if latency else None,
              statistics.median(queue) if queue else None)
    return f'{label:10} {len(rows):5d} ' + ' '.join(f'{fmt(value):>12}' for value in values)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('/data/forwarder-lag-captures'))
    parser.add_argument('--since', type=timestamp, required=True)
    parser.add_argument('--until', type=timestamp, default=datetime.now(timezone.utc))
    parser.add_argument('--disk', default='vdc')
    parser.add_argument('--bin-minutes', type=int, default=5, help='Use 60 for hourly summaries of a long run')
    args = parser.parse_args()
    if args.until <= args.since:
        parser.error('--until must be after --since')
    if not 1 <= args.bin_minutes <= 1440:
        parser.error('--bin-minutes must be between 1 and 1440')
    if not args.output.is_dir():
        parser.error('Output directory does not exist: ' + str(args.output))
    samples, malformed = [], 0
    for filename in sorted(args.output.glob('samples-*.jsonl')):
        day = filename.name[len('samples-'):-len('.jsonl')]
        if args.since.date().isoformat() <= day <= args.until.date().isoformat():
            rows, errors = read_jsonl(filename, lambda row: compact_sample(row, args.since, args.until, args.disk))
            samples.extend(rows)
            malformed += errors
    journal = args.output / 'episodes.jsonl'
    events, event_errors = read_jsonl(journal) if journal.exists() else ([], 0)
    print(summarize(samples, events, args.since, args.until, malformed, args.disk, args.bin_minutes), end='')
    if event_errors:
        print(f'Malformed episode JSON lines skipped: {event_errors}')


if __name__ == '__main__':
    main()
