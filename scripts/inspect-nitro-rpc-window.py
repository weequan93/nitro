#!/usr/bin/env python3
"""Correlate an existing HTTP timing window with node/disk samples and log titles."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import runpy


VERSION = '2026-11-03.2'
MIB = 1024 ** 2


def parse_http(data, since, until, http):
    events, seen, malformed = [], set(), 0
    for line in data.splitlines():
        try:
            if len(line) > 64 * 1024:
                raise ValueError('Oversized record')
            row = json.loads(line)
            when = http['stamp'](row['time'])
            epoch = http['seconds'](row.get('msec'))
            if epoch is not None:
                precise = datetime.fromtimestamp(epoch, timezone.utc)
                if abs((precise - when).total_seconds()) <= 2:
                    when = precise
            if not since <= when < until:
                continue
            elapsed = http['seconds'](row.get('request_time'))
            if elapsed is None:
                raise ValueError('Duration unavailable')
            identifier = row.get('request_id', '')
            identifier = identifier if isinstance(identifier, str) and re.fullmatch('[0-9a-f]{32}', identifier) else ''
            key = identifier or hashlib.sha256(line).hexdigest()
            if key in seen:
                continue
            seen.add(key)
            upstream = str(row.get('upstream_addr', ''))
            if len(upstream) > 200 or not re.fullmatch(r'[0-9a-fA-F.\[\]:, -]+', upstream):
                upstream = 'unavailable'
            server = str(row.get('server', ''))
            if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', server):
                server = 'unavailable'
            status = str(row.get('status', ''))
            if not re.fullmatch('[1-5][0-9][0-9]', status):
                status = 'unavailable'
            events.append({'ended_sgt': http['local'](when), 'request_id': identifier or 'unavailable',
                           'request_seconds': elapsed, 'server': server, 'upstream': upstream,
                           'status': status, 'client': http['address'](row.get('client')),
                           'forwarded_for_unverified': http['forwarded'](row.get('forwarded_for_unverified')),
                           'upstream_connect_max_seconds': max(http['times'](row.get('upstream_connect_time')), default=None),
                           'upstream_header_max_seconds': max(http['times'](row.get('upstream_header_time')), default=None),
                           'upstream_response_max_seconds': max(http['times'](row.get('upstream_response_time')), default=None)})
        except (KeyError, TypeError, ValueError, OverflowError, OSError, AttributeError):
            malformed += 1
    return sorted(events, key=lambda event: event['ended_sgt']), malformed


def select_events(events, maximum=2):
    groups = defaultdict(list)
    for event in events:
        groups[event['upstream']].append(event)
    chosen = {}
    for upstream in sorted(groups)[:8]:
        for event in sorted(groups[upstream], key=lambda event: -event['request_seconds'])[:maximum]:
            chosen[(event['request_id'], event['ended_sgt'])] = event
    for event in [event for event in events if event['status'] == '499'][-10:]:
        chosen[(event['request_id'], event['ended_sgt'])] = event
    return sorted(chosen.values(), key=lambda event: event['ended_sgt'])


def intervals_for(events, http):
    intervals = []
    for event in events:
        end = http['stamp'](event['ended_sgt'])
        # A long-lived connection must not cause an unbounded history request.
        start = end - timedelta(seconds=min(event['request_seconds'], 60))
        intervals.append((start - timedelta(seconds=5), end + timedelta(seconds=5)))
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def sample_text(row, http):
    progress, nodes, disks = row.get('progress', {}), row.get('nodes', {}), row.get('host_rates', {})
    main, forwarder = nodes.get('main', {}), nodes.get('forwarder', {})
    m, f = main.get('metrics', {}), forwarder.get('metrics', {})
    p, q = progress.get('main', {}), progress.get('forwarder', {})
    vdb, vdc = disks.get('vdb', {}), disks.get('vdc', {})

    def combined(disk):
        read = http['seconds'](disk.get('read_MB_s'))
        write = http['seconds'](disk.get('write_MB_s'))
        return read + write if read is not None and write is not None else None

    values = [p.get('head_delta'), q.get('head_delta'), p.get('cpu_percent_one_core_100'),
              q.get('cpu_percent_one_core_100'), m.get('l2chaindata_compact_inprogress'),
              f.get('l2chaindata_compact_inprogress'),
              main.get('rpc', {}).get('rpc_seconds'), forwarder.get('rpc', {}).get('rpc_seconds'),
              combined(vdb), vdb.get('read_await_ms'), vdb.get('avg_queue'),
              combined(vdc), vdc.get('read_await_ms'), vdc.get('avg_queue'), vdb.get('cpu_iowait_percent')]
    result = []
    for index, value in enumerate(values):
        number = http['seconds'](value)
        if index in (0, 1) and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            number = value
        result.append('n/a' if number is None else f'{number * (1000 if index in (6, 7) else 1):.2f}')
    return http['local'](http['stamp'](row['utc'])) + ' ' + ' '.join(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--since', required=True)
    parser.add_argument('--until', required=True)
    parser.add_argument('--folder', type=Path, default=Path('/data/forwarder-lag-captures'))
    parser.add_argument('--http-file', type=Path, default=Path('/var/log/nginx/nitro-rpc-timing.jsonl'))
    parser.add_argument('--max-sample-mib', type=int, default=256,
                        help='Total sample-journal read budget, 1..1024 MiB; increase when the daily journal has grown')
    args = parser.parse_args()
    if not 1 <= args.max_sample_mib <= 1024:
        parser.error('Require max-sample-mib in 1..1024.')
    directory = Path(__file__).resolve().parent
    try:
        http = runpy.run_path(str(directory / 'summarize-nginx-rpc-timing.py'))
        history = runpy.run_path(str(directory / 'inspect-nitro-cancellations.py'))
        since, until = http['stamp'](args.since), http['stamp'](args.until)
        if not 0 < (until - since).total_seconds() <= 86400:
            parser.error('Select a positive window of at most 24 hours.')
        data, size, offset, notes = http['bounded_tail'](args.http_file, 16 * MIB)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f'Existing helpers/data unavailable: {type(exc).__name__}. No services changed.\n')
    events, malformed = parse_http(data, since, until, http)
    groups = defaultdict(list)
    for event in events:
        groups[event['upstream']].append(event)
    print(f'RPC window inspection {VERSION}: {http["local"](since)} to {http["local"](until)}', flush=True)
    print(f'Selected HTTP entries={len(events)}; malformed={malformed}; file={size / MIB:.2f} MiB; earlier bytes excluded={offset}')
    print('Per-upstream counts/durations refer only to selected slow/error HTTP records:')
    for upstream, rows in sorted(groups.items()):
        elapsed = [row['request_seconds'] for row in rows]
        print(json.dumps({'upstream': upstream, 'count': len(rows),
                          'statuses': dict(Counter(row['status'] for row in rows)),
                          'at_least_5_seconds': sum(value >= 5 for value in elapsed),
                          'p95_selected_seconds': http['percentile'](elapsed, .95),
                          'max_seconds': max(elapsed)}))
    callers = defaultdict(list)
    for event in events:
        callers[(event['upstream'], event['forwarded_for_unverified'])].append(event)
    print('\nReported caller headers grouped across immediate proxy IPs (up to 20):')
    for (upstream, headers), rows in sorted(callers.items(), key=lambda item: -len(item[1]))[:20]:
        print(json.dumps({'upstream': upstream, 'forwarded_for_unverified': headers,
                          'count': len(rows), 'http_499': sum(row['status'] == '499' for row in rows),
                          'max_seconds': max(row['request_seconds'] for row in rows)}))
    if len(callers) > 20:
        print(f'Additional caller groups omitted={len(callers) - 20}.')
    chosen = select_events(events)
    print('\nTwo slowest per upstream (up to eight upstreams), plus latest ten HTTP 499s:')
    for event in chosen:
        print(json.dumps(event))
    intervals = intervals_for(chosen, http)
    print('\nNode/disk samples during these request intervals; CPU100%=one core; MB/s=read+write.')
    print(f'Sample-journal read budget={args.max_sample_mib} MiB; a read-limit note means history may be incomplete.')
    print('SGT mainHeadStep fwdHeadStep mainCPU% fwdCPU% mainComp fwdComp mainRPCms fwdRPCms '
          'vdbMB/s vdbReadMs vdbQueue vdcMB/s vdcReadMs vdcQueue hostIOwait%')
    if intervals:
        selected = []
        for row in history['records'](args.folder, 'samples', intervals[0][0], intervals[-1][1], args.max_sample_mib * MIB, notes):
            try:
                when = http['stamp'](row['utc'])
                if any(start <= when <= end for start, end in intervals):
                    selected.append((when, row))
            except (KeyError, TypeError, ValueError):
                notes.append('Malformed sample timestamp skipped.')
        for start, end in intervals:
            rows = [(when, row) for when, row in selected if start <= when <= end]
            rows.sort(key=lambda item: item[0])
            print(f'Interval {http["local"](start)} to {http["local"](end)}; samples={len(rows)}')
            for _, row in rows[:30]:
                print(sample_text(row, http))
            if len(rows) > 30:
                print(f'Additional samples omitted={len(rows) - 30}.')
    titles, cancellations = {}, {}
    for row in history['records'](args.folder, 'logs', since, until, 32 * MIB, notes):
        try:
            if row.get('error') or row.get('node') not in ('main', 'forwarder'):
                continue
            a, b = http['stamp'](row['since']), http['stamp'](row['until'])
            if a < since or b > until or b <= a:
                continue
            for event in row.get('events', []):
                if 'errors' in event.get('kinds', []) and a <= http['stamp'](event['utc']) < b:
                    titles[(row['node'], event['id'])] = {'node': row['node'], 'utc': event['utc'], 'message': event['message']}
            for event in row.get('rpc_events', row.get('events', [])):
                if 'rpc_canceled' in event.get('kinds', []) and a <= http['stamp'](event['utc']) < b:
                    cancellations[(row['node'], event['id'])] = dict(node=row['node'], **{key: event.get(key) for key in
                        ('utc', 'rpc_method', 'rpc_peer', 'rpc_request_id', 'duration_seconds')})
        except (KeyError, TypeError, ValueError):
            notes.append('Malformed log window/event skipped.')
    print('\nRetained Nitro cancellation details (up to 20):')
    for event in sorted(cancellations.values(), key=lambda event: event['utc'])[-20:]:
        print(json.dumps(event))
    print('\nRetained generic ERROR titles (up to 20):')
    for event in sorted(titles.values(), key=lambda event: event['utc'])[-20:]:
        print(json.dumps(event))
    print(f'Retained cancellation details={len(cancellations)}; ERROR titles={len(titles)}. '
          'Boundary windows excluded; event caps and rotation may omit older details.')
    for note in dict.fromkeys(notes):
        print('Read note:', note)
    print('HTTP 200 is not proof of JSON-RPC success. Caller headers are unverified; time matches are not shared-ID joins. '
          'Sample correlation cannot identify the blocking function. Sample intervals use at most the final 60s of each request.')
    print('Existing files only; no RPC probes, profiles, restarts, certificate or configuration changes.')


if __name__ == '__main__':
    main()
