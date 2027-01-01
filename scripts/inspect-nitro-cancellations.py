#!/usr/bin/env python3
"""List retained canceled RPCs and correlate bounded local proxy/host evidence."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from pathlib import PurePosixPath
import re
import shlex
import subprocess
import sys


VERSION = '2026-11-03.3'
MIB = 1024 ** 2
SGT = timezone(timedelta(hours=8))


def stamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Timestamp needs a timezone.')
    return result.astimezone(timezone.utc)


def local(value):
    return value.astimezone(SGT).isoformat(timespec='milliseconds')


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fmt(value, scale=1):
    return f'{value * scale:.3f}' if number(value) else 'n/a'


def records(folder, prefix, start, end, maximum, notes):
    used = 0
    day = start.date()
    while day <= end.date():
        path = folder / f'{prefix}-{day.isoformat()}.jsonl'
        day += timedelta(days=1)
        try:
            with path.open('rb') as stream:
                size = stream.seek(0, 2)
                stream.seek(0)
                while stream.tell() < size:
                    remaining = min(size - stream.tell(), maximum - used)
                    if remaining <= 0:
                        notes.append(f'{prefix}: total journal read limit reached ({used / MIB:.1f} MiB).')
                        return
                    line = stream.readline(min(8 * MIB + 1, remaining))
                    used += len(line)
                    if not line.endswith(b'\n'):
                        notes.append(f'{path.name}: incomplete/oversized row or read limit; remainder skipped.')
                        break
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict):
                            raise ValueError('Expected an object')
                        yield row
                    except (ValueError, UnicodeError):
                        notes.append(f'{path.name}: malformed row skipped.')
        except OSError as exc:
            notes.append(f'{path.name}: {type(exc).__name__}; unavailable.')
    notes.append(f'{prefix}: read {used / MIB:.2f} MiB from pinned file sizes.')


def cancellations(rows, start, end, selected):
    windows, events = set(), {}
    totals, limited, errors, discarded = Counter(), Counter(), Counter(), 0
    intervals = defaultdict(list)
    for row in rows:
        try:
            node = row['node']
            if node not in selected:
                continue
            a, b = stamp(row['since']), stamp(row['until'])
            if b <= start or a >= end:
                continue
            if row.get('error'):
                errors[node] += 1
                continue
            # Match the hourly report's exclusion of partially overlapping windows.
            if a < start or b > end:
                continue
            key = (node, row['id'])
            if key in windows:
                continue
            windows.add(key)
            totals[node] += row['counts'].get('rpc_canceled', 0)
            limited[node] += bool(row.get('coverage_limited'))
            intervals[node].append((a, b))
            for event in row.get('rpc_events', row.get('events', [])):
                if not isinstance(event, dict) or 'rpc_canceled' not in event.get('kinds', []):
                    continue
                try:
                    when = stamp(event['utc'])
                    if a <= when < b:
                        events[(node, event['id'])] = dict(event, node=node)
                except (KeyError, TypeError, ValueError):
                    discarded += 1
        except (KeyError, TypeError, ValueError, AttributeError):
            discarded += 1
    ordered = sorted(events.values(), key=lambda e: (stamp(e['utc']), e['node'], e['id']))
    return ordered, totals, limited, errors, discarded, intervals


def covered_seconds(intervals):
    finish, total = None, 0
    for a, b in sorted(intervals):
        total += max(0, (b - max(a, finish)).total_seconds()) if finish else (b - a).total_seconds()
        finish = max(finish, b) if finish else b
    return total


def clusters(events):
    result = []
    for event in events:
        when = stamp(event['utc'])
        if (not result or (when - stamp(result[-1][-1]['utc'])).total_seconds() > 5
                or (when - stamp(result[-1][0]['utc'])).total_seconds() > 30):
            result.append([])
        result[-1].append(event)
    return result


def bounds(group):
    starts = [stamp(e['utc']) - timedelta(seconds=e['duration_seconds'])
              for e in group if number(e.get('duration_seconds')) and 0 <= e['duration_seconds'] <= 3600]
    end = max(stamp(e['utc']) for e in group)
    return (min(starts) if starts else min(stamp(e['utc']) for e in group)), end


def print_events(events):
    print('\nEvery retained cancellation; estimated start = log time minus logged duration:')
    print('No. Node | Start SGT -> End SGT | Seconds | Method | Immediate peer | RPC ID')
    for index, event in enumerate(events, 1):
        elapsed = event.get('duration_seconds')
        when = stamp(event['utc'])
        beginning = (local(when - timedelta(seconds=elapsed))
                     if number(elapsed) and 0 <= elapsed <= 86400 else 'unavailable')
        print(f'{index:3d} {event["node"]} | {beginning} -> {local(when)} | '
              f'{fmt(elapsed)} | {event.get("rpc_method", "unavailable")} | '
              f'{event.get("rpc_peer", "unavailable")} | {event.get("rpc_request_id", "unavailable")}')
    groups = defaultdict(list)
    for event in events:
        peer = event.get('rpc_peer', 'unavailable')
        host = peer.rsplit(':', 1)[0] if ':' in peer else peer
        groups[(event['node'], event.get('rpc_method', 'unavailable'), host)].append(event)
    print('\nGrouped by node, method and immediate peer IP:')
    for (node, method, peer), group in sorted(groups.items(), key=lambda item: -len(item[1])):
        durations = [e['duration_seconds'] for e in group if number(e.get('duration_seconds'))]
        print(json.dumps({'node': node, 'method': method, 'peer_ip': peer, 'count': len(group),
                          'duration_min_s': min(durations) if durations else None,
                          'duration_max_s': max(durations) if durations else None,
                          'first_end_sgt': local(stamp(group[0]['utc'])),
                          'last_end_sgt': local(stamp(group[-1]['utc']))}))


def print_samples(samples, selected_clusters):
    print('\nConcurrent host/node observations; CPU 100%=one core. Rates cover preceding intervals.')
    print('These are correlations, not evidence of which function blocked an RPC.')
    print('SGT mainHeadStep mainCPU% mainComp debtGiB stallDelta RPCms '
          'vdbReadMB/s vdbWriteMB/s readMs writeMs queue hostIOwait% fwdCPU% fwdComp vdcReadMB/s vdcWriteMB/s')
    for group in selected_clusters:
        a, b = bounds(group)
        matches = [(when, row) for when, row in samples if a - timedelta(seconds=5) <= when <= b + timedelta(seconds=5)]
        print(f'Interval {local(a)} to {local(b)}; cancellations={len(group)}; samples={len(matches)}')
        if len(matches) > 16:
            indices = sorted({round(i * (len(matches) - 1) / 15) for i in range(16)})
            matches = [matches[i] for i in indices]
            print('Showing 16 evenly spaced samples; short spikes may be missed.')
        for when, row in matches:
            nodes, progress, disks = row.get('nodes', {}), row.get('progress', {}), row.get('host_rates', {})
            main, forwarder = nodes.get('main', {}), nodes.get('forwarder', {})
            m, f = main.get('metrics', {}), forwarder.get('metrics', {})
            p, q = progress.get('main', {}), progress.get('forwarder', {})
            d, vdc = disks.get('vdb', {}), disks.get('vdc', {})
            values = [p.get('head_delta'), p.get('cpu_percent_one_core_100'),
                      m.get('l2chaindata_compact_inprogress'),
                      m.get('l2chaindata_compact_debt'), p.get('l2chaindata_compact_writedelay_counter_delta'),
                      main.get('rpc', {}).get('rpc_seconds'), d.get('read_MB_s'), d.get('write_MB_s'),
                      d.get('read_await_ms'), d.get('write_await_ms'), d.get('avg_queue'),
                      d.get('cpu_iowait_percent'), q.get('cpu_percent_one_core_100'),
                      f.get('l2chaindata_compact_inprogress'), vdc.get('read_MB_s'), vdc.get('write_MB_s')]
            print(local(when), ' '.join(fmt(value, 1 / 2**30 if i == 3 else 1000 if i == 5 else 1)
                                       for i, value in enumerate(values)))


def proxy_candidates(helper, path, selected_clusters, maximum):
    print('\nNginx HTTP candidates by time; these are NOT request-ID matches.')
    print('One HTTP batch or disconnected connection can cancel multiple RPC calls.')
    if not helper.is_file():
        print('Installed inspect-nginx-rpc-caller.py helper missing; proxy lookup unavailable.')
        return
    for group in selected_clusters:
        first, last = stamp(group[0]['utc']), stamp(group[-1]['utc'])
        center = first + (last - first) / 2
        radius = math.ceil((last - first).total_seconds() / 2) + 2
        print(f'Lookup {local(center)} +/-{radius}s in {path}; byte cap={maximum / MIB:.0f} MiB.', flush=True)
        try:
            run = subprocess.run([sys.executable, str(helper), '--file', str(path), '--at', center.isoformat(),
                                  '--radius-seconds', str(radius), '--max-read-mib', str(maximum / MIB)],
                                 capture_output=True, text=True, timeout=25)
            if not run.stdout.strip():
                print('Lookup unavailable; exit=', run.returncode)
                continue
            report = json.loads(run.stdout)
            print(json.dumps({key: report.get(key) for key in (
                'status', 'file_coverage_utc', 'bytes_read', 'matching_records',
                'unparsed_matching_records', 'groups_omitted')}))
            for candidate in report.get('groups', []):
                print(json.dumps(candidate))
            print('Forwarded-for values are unverified headers; gateway IPs alone do not identify applications.')
            print('HTTP 200 can contain a JSON-RPC timeout error; status 200 alone does not prove RPC success.')
        except subprocess.TimeoutExpired:
            print('25-second lookup limit reached; proxy candidates incomplete.')
        except (OSError, ValueError, TypeError, AttributeError):
            print('Proxy lookup failed or returned unsupported data; candidates unavailable.')


def timeout_settings(selected):
    print('\nSelected saved RPC timeout settings (not a live configuration dump):')
    print('Image source 575c83302 / geth 110025230925: default HTTP write timeout=30s; '
          'RPC timer uses write timeout minus 100ms. 30s therefore gives 29.9s.')
    print('This server timer can produce a Served log with context canceled; client abandonment is not established.')
    for node in selected:
        try:
            template = '{"cmd":{{json .Config.Cmd}},"entrypoint":{{json .Config.Entrypoint}},"mounts":{{json .Mounts}}}'
            run = subprocess.run(['docker', 'inspect', '--format', template, node + '-nitro-1'],
                                 capture_output=True, text=True, timeout=5, check=True)
            info = json.loads(run.stdout)
            raw = (info.get('entrypoint') or []) + (info.get('cmd') or [])
            args = []
            for item in raw:
                args.extend(shlex.split(item) if isinstance(item, str) else [])
            configs, flag_values = [], {}
            for i, arg in enumerate(args):
                flag, equals, value = arg.partition('=')
                if not equals:
                    value = args[i + 1] if i + 1 < len(args) else ''
                if flag == '--conf.file' and value.startswith('/'):
                    configs.append(PurePosixPath(value))
                elif re.fullmatch(r'--http\.server-timeouts\.(read|read-header|write|idle)-timeout', flag):
                    flag_values[flag] = value if re.fullmatch(r'[0-9.a-zµμ-]{1,60}', value) else '[unsupported value]'
            print(node, 'explicit timeout flags:', json.dumps(flag_values))
            configs = configs or [PurePosixPath('/home/user/.arbitrum/nodeConfig.json')]
            found = False
            for config in configs[:4]:
                for mount in sorted(info.get('mounts', []), key=lambda m: -len(m.get('Destination', ''))):
                    try:
                        relative = config.relative_to(PurePosixPath(mount['Destination']))
                    except (ValueError, KeyError):
                        continue
                    path = Path(mount['Source']) / str(relative)
                    try:
                        if not path.is_file() or path.stat().st_size > 2 * MIB:
                            break
                        with path.open('rb') as stream:
                            data = stream.read(2 * MIB + 1)
                        if len(data) > 2 * MIB:
                            break
                        document = json.loads(data)
                        settings = document.get('http', {}).get('server-timeouts', {})
                        filtered = {key: value for key, value in settings.items()
                                    if key in ('write-timeout', 'read-timeout', 'read-header-timeout', 'idle-timeout')
                                    and (number(value) or isinstance(value, str)
                                         and re.fullmatch(r'[0-9.a-zµμ-]{1,60}', value))}
                        print(node, 'bound config:', str(path), 'http.server-timeouts:', json.dumps(filtered))
                        found = True
                    except (OSError, ValueError, TypeError, AttributeError):
                        print(node, 'selected bound configuration unavailable/unsupported.')
                    break
            if not found:
                print(node, 'no selected config values read; effective timeout unverified.')
            print('Defaults/selected files do not resolve every environment, command-line or runtime override.')
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            print(node, 'Docker timeout-settings inspection unavailable.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--since', type=stamp, required=True)
    parser.add_argument('--until', type=stamp, required=True)
    parser.add_argument('--folder', type=Path, default=Path('/data/forwarder-lag-captures'))
    parser.add_argument('--expected', type=int, help='Previously reported cancellation count, e.g. 98')
    parser.add_argument('--node', choices=('main', 'forwarder', 'both'), default='both')
    parser.add_argument('--max-journal-mib', type=int, default=256)
    parser.add_argument('--nginx-helper', type=Path, default=Path('/data/scripts/inspect-nginx-rpc-caller.py'))
    parser.add_argument('--nginx-log', type=Path, default=Path('/var/log/nginx/access.log'))
    parser.add_argument('--nginx-lookups', type=int, default=3, help='Largest cancellation clusters, 0..6')
    parser.add_argument('--max-nginx-mib', type=int, default=32)
    args = parser.parse_args()
    if not 0 < (args.until - args.since).total_seconds() <= 86400:
        parser.error('Select a positive window of at most 24 hours.')
    if not 1 <= args.max_journal_mib <= 1024 or not 1 <= args.max_nginx_mib <= 128 or not 0 <= args.nginx_lookups <= 6:
        parser.error('Invalid read/lookup limits.')
    selected = ('main', 'forwarder') if args.node == 'both' else (args.node,)
    notes = []
    print(f'Cancellation inspection {VERSION}: {local(args.since)} to {local(args.until)}', flush=True)
    events, totals, limited, errors, discarded, intervals = cancellations(
        records(args.folder, 'logs', args.since, args.until, args.max_journal_mib * MIB, notes),
        args.since, args.until, selected)
    for node in selected:
        retained = sum(e['node'] == node for e in events)
        print(f'{node}: reported={totals[node]}; detailed entries retained={retained}; '
              f'covered log intervals={covered_seconds(intervals[node]):.1f}s; '
              f'limited windows={limited[node]}; read errors={errors[node]}')
    if args.expected is not None:
        print(f'Expected={args.expected}; counted={sum(totals.values())}; retained details={len(events)}')
        if args.expected != sum(totals.values()):
            print('COUNT MISMATCH: selected journal does not reproduce the earlier report count.')
    if len(events) != sum(totals.values()):
        print('INCOMPLETE: per-window event retention can omit details even when aggregate counts survive.')
    print(f'Malformed window/event records skipped={discarded}')
    print_events(events)
    timeout_settings(selected)
    all_clusters = clusters(events)
    chosen = sorted(sorted(all_clusters, key=lambda group: -len(group))[:max(1, args.nginx_lookups)],
                    key=lambda group: stamp(group[0]['utc']))
    print(f'Cancellation clusters={len(all_clusters)}; inspecting largest {len(chosen)}.')
    if chosen:
        ranges = [bounds(group) for group in chosen]
        a, b = min(x[0] for x in ranges) - timedelta(seconds=5), max(x[1] for x in ranges) + timedelta(seconds=5)
        samples = []
        for row in records(args.folder, 'samples', a, b, args.max_journal_mib * MIB, notes):
            try:
                when = stamp(row['utc'])
                if a <= when <= b:
                    samples.append((when, row))
            except (KeyError, TypeError, ValueError):
                notes.append('Malformed sample timestamp skipped.')
        print_samples(sorted(samples, key=lambda item: item[0]), chosen)
        if args.nginx_lookups:
            proxy_candidates(args.nginx_helper, args.nginx_log, chosen, args.max_nginx_mib * MIB)
    print('\nRead notes:')
    for note, count in Counter(notes).items():
        print(f'  {note}' + (f' ({count} occurrences)' if count > 1 else ''))
    print('\nWhy slow: durations establish elapsed handler time, not where it was spent. '
          'The saved event schema omits query filters and stack profiles. CPU/disk samples and HTTP candidates '
          'can narrow the investigation; they cannot establish the original caller or a root cause alone. '
          'Only existing files/helper are read. No RPC requests, service restarts or configuration changes.')


if __name__ == '__main__':
    main()
