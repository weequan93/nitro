#!/usr/bin/env python3
"""Correlate retained RPC logs, submission gaps and monitor samples; write analysis reports."""
import argparse
from collections import Counter, defaultdict, deque
import csv
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
from statistics import median
import subprocess

UTC = timezone.utc
SGT = timezone(timedelta(hours=8))
ERROR = re.compile(r'deadline (?:exceeded|expired)|\btimeouts?\b|timed[ -]+out|context cancel(?:ed|led)', re.I)
UNITS = {'h': 3600, 'm': 60, 's': 1, 'ms': 1e-3, 'us': 1e-6, 'µs': 1e-6, 'μs': 1e-6, 'ns': 1e-9}


def stamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Timestamp needs a timezone: ' + value)
    return parsed.astimezone(UTC)


def duration(value):
    parts = list(re.finditer(r'(\d+(?:\.\d+)?)(ms|us|µs|μs|ns|h|m|s)', value))
    if not parts or ''.join(p[0] for p in parts) != value:
        raise ValueError('Invalid Go duration: ' + value)
    result = sum(float(p[1]) * UNITS[p[2]] for p in parts)
    if not math.isfinite(result):
        raise ValueError('Nonfinite duration')
    return result


def parse_rpc(line):
    method = re.search(r'\bServed\s+([\w.]+)', line)
    elapsed = re.search(r'\bduration=(\S+)', line)
    if not method or not elapsed:
        return None
    end = stamp(line.split()[0])
    seconds = duration(elapsed[1])
    error = re.search(r'\berr=("(?:\\.|[^"\\])*"|\S+)', line)
    error = json.loads(error[1]) if error and error[1].startswith('"') else error[1] if error else ''
    def field(name):
        match = re.search(r'\b' + name + r'=(\S+)', line)
        return match[1] if match else ''
    connection = field('conn')
    return {'end': end, 'start': end - timedelta(seconds=seconds), 'seconds': seconds,
            'method': method[1], 'connection': connection, 'peer': connection.rsplit(':', 1)[0],
            'reqid': field('reqid'), 'error': error}


def classify(record):
    error = record['error'].lower()
    if 'context cancel' in error:
        if 'recreate state' in error:
            return 'State reconstruction canceled; target block and caller limit unknown'
        if record['method'] == 'debug_traceTransaction':
            return 'Trace canceled; reason for cancellation unknown'
        return 'Request context canceled; caller/proxy limit possible, not established'
    if 'deadline' in error:
        return 'Explicit deadline error; source of deadline unknown'
    if ERROR.search(error):
        return 'Explicit timeout error; source of timeout unknown'
    return 'Slow logged RPC; inspect error field and matching diagnostics'


def read_gaps(path, since, until):
    records, malformed = {}, 0
    if not path.exists():
        return [], ['Gap journal unavailable: ' + str(path)]
    with path.open() as stream:
        for line in stream:
            try:
                data = json.loads(line)
                start = stamp(data['gap_id'])
                if since <= start <= until:
                    records[data['gap_id']] = data
            except (ValueError, TypeError, KeyError):
                malformed += 1
    result = []
    for data in records.values():
        start = stamp(data['gap_id'])
        seconds = data.get('final_gap_seconds', data.get('observed_gap_seconds', 0))
        end = stamp(data['ended_utc']) if data.get('ended_utc') else start + timedelta(seconds=seconds)
        result.append(dict(data, start=start, end=end, seconds=seconds))
    return sorted(result, key=lambda g: g['start']), [f'Malformed/partial journal lines skipped: {malformed}']


def relate(gap, record):
    # Node handler timestamps and watcher log-arrival timestamps differ. Even
    # strict overlap is temporal association, not proof of a blocking dependency.
    if record['end'] >= gap['start'] and record['start'] <= gap['end']:
        return 'estimated overlap'
    tolerance = timedelta(seconds=max(1, gap.get('timing_precision_seconds', 0)))
    if record['end'] >= gap['start'] - tolerance and record['start'] <= gap['end'] + tolerance:
        return 'within 1s of boundary'
    return ''


def monitor_samples(folder, since, until):
    rows = []
    for path in sorted(folder.glob('samples-*.jsonl')):
        day = path.name[8:-6]
        if not since.date().isoformat() <= day <= until.date().isoformat():
            continue
        with path.open() as stream:
            for line in stream:
                try:
                    data = json.loads(line)
                    time = stamp(data['utc'])
                    if since <= time <= until and not data.get('metrics_error'):
                        rows.append((time, data))
                except (ValueError, TypeError, KeyError):
                    continue
    return sorted(rows, key=lambda row: row[0])


def write_csv(path, rows, columns):
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--container', default='main-nitro-1')
    parser.add_argument('--since', required=True, help='Configuration-change boundary with timezone')
    parser.add_argument('--until', help='Optional end with timezone; defaults to now')
    parser.add_argument('--logs', type=Path, action='append', help='Read saved logs instead of running docker logs; repeatable')
    parser.add_argument('--gap-journal', type=Path, default=Path('/data/rpc-timeout-captures/submission-gaps.jsonl'))
    parser.add_argument('--monitor', type=Path, default=Path('/data/rpc-timeout-captures/monitor'))
    parser.add_argument('--slow-seconds', type=float, default=5)
    parser.add_argument('--output', type=Path, required=True, help='Directory for summary.txt and per-event CSV reports')
    args = parser.parse_args()
    since, until = stamp(args.since), stamp(args.until) if args.until else datetime.now(UTC)
    if since >= until or not math.isfinite(args.slow_seconds) or args.slow_seconds < 0:
        parser.error('Require since < until and finite slow-seconds >=0')
    gaps, notes = read_gaps(args.gap_journal, since, until)
    records, seen = [], set()
    first_log = last_log = None
    malformed = scanned = 0
    def consume(lines):
        nonlocal first_log, last_log, malformed, scanned
        for line in lines:
            scanned += 1
            try:
                time = stamp(line.split()[0])
            except (ValueError, IndexError):
                continue  # Pasted shell prompts are not log entries.
            if not since <= time <= until:
                continue
            first_log = min(first_log, time) if first_log else time
            last_log = max(last_log, time) if last_log else time
            try:
                record = parse_rpc(line)
            except (ValueError, KeyError, TypeError):
                malformed += 1
                continue
            if record is None or (record['seconds'] < args.slow_seconds and not ERROR.search(record['error'])):
                continue
            identity = (time, record['method'], record['connection'], record['reqid'], record['seconds'], record['error'])
            if identity not in seen:
                seen.add(identity)
                records.append(record)
    if args.logs:
        for path in args.logs:
            with path.open() as stream:
                consume(stream)
    else:
        print('Reading retained Docker logs; no node configuration changes...', flush=True)
        proc = subprocess.Popen(['docker', 'logs', '--timestamps', '--since', args.since,
                                 '--until', until.isoformat(), args.container],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace')
        diagnostics = deque(maxlen=3)
        def lines():
            for line in proc.stdout:
                diagnostics.append(line.rstrip())
                yield line
        try:
            consume(lines())
            status = proc.wait()
        except BaseException:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise
        finally:
            proc.stdout.close()
        if status:
            raise SystemExit('Docker log scan FAILED; no analysis written.\n' + '\n'.join(diagnostics))
    records.sort(key=lambda r: r['end'])
    for i, record in enumerate(records, 1):
        record['id'] = f'RPC{i:04d}'
    samples = monitor_samples(args.monitor, since, until)
    request_rows, gap_rows = [], []
    report = ['RPC and submission-pause analysis',
              f'Requested UTC: {since.isoformat()} to {until.isoformat()}',
              f'Lines read: {scanned}; malformed RPC entries skipped: {malformed}', *notes,
              f'Selected unique RPC events: {len(records)} (duration >= {args.slow_seconds:g}s or cancellation/deadline/timeout error)',
              'This is logged-event analysis, not a failure rate; successful requests may not be logged.']
    if first_log:
        report.append(f'Supplied log bounds, Singapore: {first_log.astimezone(SGT).isoformat()} to {last_log.astimezone(SGT).isoformat()}')
    report += ['', 'RPC method counts and handler duration min / median / max:']
    for method in sorted({r['method'] for r in records}):
        group = [r for r in records if r['method'] == method]
        times = [r['seconds'] for r in group]
        intervals = [(b['end'] - a['end']).total_seconds() for a, b in zip(group, group[1:])]
        cadence = (f'; completion interval min/median/max={min(intervals):.3f}/{median(intervals):.3f}/{max(intervals):.3f}s'
                   if intervals else '')
        report.append(f'  {method}: N={len(group)}; {min(times):.3f} / {median(times):.3f} / {max(times):.3f}s{cadence}')
    report += ['Errors: ' + json.dumps(dict(Counter(r['error'] for r in records))),
               'Peers: ' + json.dumps(dict(Counter(r['peer'] for r in records))), '',
               'Per-pause evidence (all times Singapore; RPC start is completion minus logged duration):']
    for gap in gaps:
        related = [(r, relate(gap, r)) for r in records]
        active = [r['id'] for r, relation in related if relation == 'estimated overlap']
        adjacent = [r['id'] for r, relation in related if relation == 'within 1s of boundary']
        within = bool(first_log and first_log <= gap['start'] and gap['end'] <= last_log)
        nearest = [(t, d) for t, d in samples if gap['start'] - timedelta(seconds=30) <= t <= gap['start']]
        context = ''
        if nearest:
            t, data = nearest[-1]
            m, h = data.get('metrics', {}), data.get('host', {})
            context = json.dumps({'sample_age_s': round((gap['start'] - t).total_seconds(), 3),
                                  'container_instance': data.get('container_instance'),
                                  'compactions': m.get('l2chaindata_compact_inprogress'),
                                  'debt_GiB': (m['l2chaindata_compact_debt'] / 1024**3) if 'l2chaindata_compact_debt' in m else None,
                                  'read_await_ms': h.get('read_await_ms'), 'write_await_ms': h.get('write_await_ms'),
                                  'queue': h.get('avg_queue')})
        row = {'gap_id_utc': gap['gap_id'], 'last_submission_sgt': gap['start'].astimezone(SGT).isoformat(),
               'end_observed_sgt': gap['end'].astimezone(SGT).isoformat(), 'seconds': gap['seconds'],
               'state': gap.get('state'), 'within_log_bounds': within,
               'overlapping_rpc_ids': ','.join(active), 'boundary_adjacent_rpc_ids': ','.join(adjacent),
               'capture_status': gap.get('capture_status', 'not supplied'), 'capture_folder': gap.get('capture_folder', ''),
               'pre_gap_monitor': context}
        gap_rows.append(row)
        evidence = ('overlap=' + (','.join(active) or 'none') + '; boundary=' + (','.join(adjacent) or 'none')) if within else 'outside supplied log bounds; cancellation comparison incomplete'
        report.append(f'  {gap["start"].astimezone(SGT):%m-%d %H:%M:%S} -> {gap["end"].astimezone(SGT):%H:%M:%S}: {gap["seconds"]:.3f}s; {gap.get("state")}; {evidence}')
        report.append(f'    Diagnostic capture: {row["capture_status"]}' + ('; ' + row['capture_folder'] if row['capture_folder'] else ''))
        if context:
            report.append('    Closest pre-gap monitor sample (may miss the pause): ' + context)
    for record in records:
        relationships = [(g['gap_id'], relate(g, record)) for g in gaps]
        request_rows.append({'id': record['id'], 'estimated_handler_start_sgt': record['start'].astimezone(SGT).isoformat(),
                             'completion_sgt': record['end'].astimezone(SGT).isoformat(), 'duration_seconds': record['seconds'],
                             'method': record['method'], 'peer': record['peer'], 'connection': record['connection'],
                             'reqid': record['reqid'], 'error': record['error'], 'assessment': classify(record),
                             'overlapping_gap_ids_utc': ','.join(key for key, relation in relationships if relation == 'estimated overlap'),
                             'boundary_adjacent_gap_ids_utc': ','.join(key for key, relation in relationships if relation == 'within 1s of boundary')})
    report += ['', 'RPC events linked to pauses:']
    for row in request_rows:
        if row['overlapping_gap_ids_utc'] or row['boundary_adjacent_gap_ids_utc']:
            report.append(f'  {row["id"]}: {row["method"]}; {row["estimated_handler_start_sgt"]} -> {row["completion_sgt"]}; {row["duration_seconds"]:.3f}s; {row["assessment"]}')
    completed = [g['seconds'] for g in gaps if g.get('state') == 'resumed']
    report += ['', f'Recorded pauses: {len(gaps)}; recovered: {len(completed)}',
               f'Combined recovered gap duration: {sum(completed):.3f}s; longest: {max(completed, default=0):.3f}s',
               'Timing overlap does not prove a request blocked the sequencer. Handler intervals are estimates.',
               'Gap timestamps use watcher log arrival; node timestamps use the node clock. Pasted second-resolution times add uncertainty.',
               'Missing/rotated logs, unlogged requests, missing profiles and monitoring interruptions limit attribution.',
               'Being within supplied log bounds does not establish complete log coverage between those bounds.',
               'Cancellation alone does not establish a timeout, target historical block, CPU saturation, or compaction as the cause.']
    args.output.mkdir(parents=True, exist_ok=True)
    gap_columns = ['gap_id_utc', 'last_submission_sgt', 'end_observed_sgt', 'seconds', 'state', 'within_log_bounds', 'overlapping_rpc_ids', 'boundary_adjacent_rpc_ids', 'capture_status', 'capture_folder', 'pre_gap_monitor']
    rpc_columns = ['id', 'estimated_handler_start_sgt', 'completion_sgt', 'duration_seconds', 'method', 'peer', 'connection', 'reqid', 'error', 'assessment', 'overlapping_gap_ids_utc', 'boundary_adjacent_gap_ids_utc']
    write_csv(args.output / 'pauses.csv', gap_rows, gap_columns)
    write_csv(args.output / 'rpc-events.csv', request_rows, rpc_columns)
    (args.output / 'summary.txt').write_text('\n'.join(report) + '\n')
    print('\n'.join(report))
    print('\nReports written to:', args.output.resolve())


if __name__ == '__main__':
    main()
