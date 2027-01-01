#!/usr/bin/env python3
"""Summarize a bounded tail of the existing selected Nginx RPC timing log."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat


VERSION = '2026-11-03.1'
MIB = 1024 ** 2
SGT = timezone(timedelta(hours=8))


def stamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Timestamp needs a timezone.')
    return result.astimezone(timezone.utc)


def local(value):
    return value.astimezone(SGT).isoformat(timespec='milliseconds')


def seconds(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else None
    except (TypeError, ValueError):
        return None


def times(value):
    return [number for part in re.split(r'[, :]+', str(value))
            if (number := seconds(part)) is not None]


def address(value):
    try:
        return str(ipaddress.ip_address(value))
    except (TypeError, ValueError):
        return 'unavailable'


def forwarded(value):
    if not isinstance(value, str) or len(value) > 1600:
        return ()
    parts = [part.strip() for part in value.split(',')]
    if not 1 <= len(parts) <= 16:
        return ()
    valid = [address(part) for part in parts]
    return tuple(valid) if all(part != 'unavailable' for part in valid) else ()


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * fraction) - 1)] if ordered else None


def fmt(value):
    return 'unavailable' if value is None else f'{value:.3f}'


def bounded_tail(path, maximum):
    notes = []
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or path.suffix == '.gz':
            raise ValueError('Select one plain regular timing log; archives are not scanned.')
        size = stream.seek(0, 2)
        offset = size - maximum + 1 if size > maximum else 0
        stream.seek(max(0, offset - 1))
        boundary = stream.read(1) if offset else b'\n'
        if not offset:
            stream.seek(0)
        data = stream.read(min(maximum - bool(offset), size - stream.tell()))
        if offset and boundary != b'\n':
            first_newline = data.find(b'\n')
            data = data[first_newline + 1:] if first_newline >= 0 else b''
        if offset:
            notes.append('Tail byte limit excludes earlier file contents; earlier problem records may be omitted.')
        if data and not data.endswith(b'\n'):
            data = data[:data.rfind(b'\n') + 1]
            notes.append('Incomplete final append excluded.')
        if stream.seek(0, 2) < size:
            notes.append('File was truncated during reading; results incomplete.')
    return data, size, offset, notes


def report(path, since, until, maximum=16 * MIB, limit=20):
    lines = [f'Nginx selected RPC HTTP timings {VERSION}; SGT {local(since)} to {local(until)}',
             'Scope: HTTP errors or requests >=1s through these Nginx virtual hosts; this is not all RPC traffic.']
    try:
        data, size, offset, notes = bounded_tail(path, maximum)
    except (OSError, ValueError) as exc:
        return '\n'.join(lines + [f'Timing log unavailable: {type(exc).__name__}. No request counts inferred.']) + '\n'
    groups, statuses, durations, recent, unique = defaultdict(list), Counter(), [], [], set()
    malformed = missing_ids = duplicates = invalid_durations = 0
    oldest = newest = None
    # Only display virtual hosts explicitly allowed by the operator.
    known_servers = {name.strip() for name in os.environ.get('NITRO_TIMING_SERVERS', '').split(',')
                     if re.fullmatch(r'[a-zA-Z0-9_.-]{1,253}', name.strip())}
    for raw in data.splitlines():
        if len(raw) > 64 * 1024:
            malformed += 1
            continue
        try:
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError('Expected object')
            when = stamp(row['time'])
            millis = seconds(row.get('msec'))
            if millis is not None:
                precise = datetime.fromtimestamp(millis, timezone.utc)
                if abs((precise - when).total_seconds()) <= 2:
                    when = precise
            oldest = min(oldest, when) if oldest else when
            newest = max(newest, when) if newest else when
            if not since <= when < until:
                continue
            identifier = row.get('request_id', '')
            if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{32}', identifier):
                identifier = ''
                missing_ids += 1
            if identifier and identifier in unique:
                duplicates += 1
                continue
            if identifier:
                unique.add(identifier)
            elapsed = seconds(row.get('request_time'))
            if elapsed is None:
                invalid_durations += 1
            status = str(row.get('status', ''))
            if not re.fullmatch(r'[1-5][0-9][0-9]', status):
                status = 'unavailable'
            statuses[status] += 1
            server = row.get('server', '')
            server = server if isinstance(server, str) and server in known_servers else 'other/unavailable'
            upstream = str(row.get('upstream_addr', ''))
            upstream = upstream if len(upstream) <= 200 and re.fullmatch(r'[0-9a-fA-F.\[\]:, -]+', upstream) else 'unavailable'
            agent = row.get('user_agent', '')
            agent = agent[:180] if isinstance(agent, str) else 'unavailable'
            event = {'time_sgt': local(when), 'request_id': identifier or 'unavailable',
                     'server': server, 'client': address(row.get('client')),
                     'forwarded_for_unverified': forwarded(row.get('forwarded_for_unverified')),
                     'status': status, 'request_seconds': elapsed,
                     'upstream': upstream,
                     'upstream_response_max_seconds': max(times(row.get('upstream_response_time')), default=None),
                     'upstream_connect_max_seconds': max(times(row.get('upstream_connect_time')), default=None),
                     'upstream_header_max_seconds': max(times(row.get('upstream_header_time')), default=None),
                     'user_agent': agent}
            key = (server, event['client'], event['forwarded_for_unverified'], upstream, agent)
            groups[key].append(event)
            recent.append(event)
            if elapsed is not None:
                durations.append(elapsed)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            malformed += 1
    total = sum(statuses.values())
    lines.append(f'File={path}; snapshot={size / MIB:.2f} MiB; tail read <= {maximum / MIB:.0f} MiB; '
                 f'earlier bytes excluded={offset}; malformed/oversized records={malformed}; duplicate IDs={duplicates}; '
                 f'missing/invalid IDs={missing_ids}; invalid durations={invalid_durations}')
    if oldest:
        lines.append(f'Problem records seen in read portion: {local(oldest)} to {local(newest)}. '
                     'These bounds do not establish logger uptime or full request coverage.')
    lines.append(f'Selected HTTP records in window={total}; HTTP statuses={dict(sorted(statuses.items()))}')
    lines.append(f'HTTP 499={statuses["499"]}; request duration >=5s={sum(d >= 5 for d in durations)}; '
                 f'near 29.9s (+/-0.1s)={sum(abs(d - 29.9) <= .1 for d in durations)}')
    lines.append('Selected-record durations seconds: p50=' + fmt(percentile(durations, .5)) +
                 ' p95=' + fmt(percentile(durations, .95)) + ' max=' + fmt(max(durations, default=None)))
    lines.append('Caller groups; forwarded-for is unverified; durations apply only to selected HTTP records:')
    ordered = sorted(groups.items(), key=lambda item: (-sum(e['status'] == '499' for e in item[1]),
                     -max((e['request_seconds'] or 0 for e in item[1]), default=0), -len(item[1])))
    for (server, client, headers, upstream, agent), entries in ordered[:limit]:
        elapsed = [e['request_seconds'] for e in entries if e['request_seconds'] is not None]
        lines.append(json.dumps({'server': server, 'client': client, 'forwarded_for_unverified': headers,
                                 'upstream': upstream, 'user_agent': agent, 'count': len(entries),
                                 'http_499': sum(e['status'] == '499' for e in entries),
                                 'max_request_seconds': max(elapsed, default=None),
                                 'max_upstream_response_seconds': max((e['upstream_response_max_seconds'] for e in entries
                                     if e['upstream_response_max_seconds'] is not None), default=None)}))
    if len(ordered) > limit:
        lines.append(f'Caller groups omitted from display={len(ordered) - limit}.')
    lines.append(f'Latest selected HTTP records (up to {limit}):')
    for event in sorted(recent, key=lambda e: e['time_sgt'])[-limit:]:
        lines.append(json.dumps(event))
    lines.extend('Read note: ' + note for note in notes)
    lines.append('No HTTP method-to-JSON-RPC-method or shared Nitro request-ID join is implied. '
                 'HTTP 200 does not establish JSON-RPC success. Near-29.9s duration is a pattern, not proof of cancellation origin.')
    lines.append('Zero means no matching selected records in this file tail, not zero errors across all endpoints. '
                 'Direct RPC ports and rotated files are outside this read. No services or settings changed.')
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--file', type=Path, default=Path('/var/log/nginx/nitro-rpc-timing.jsonl'))
    parser.add_argument('--since', type=stamp)
    parser.add_argument('--until', type=stamp, default=datetime.now(timezone.utc))
    parser.add_argument('--minutes', type=float, default=15)
    parser.add_argument('--max-read-mib', type=int, default=16)
    parser.add_argument('--limit', type=int, default=20)
    args = parser.parse_args()
    if not math.isfinite(args.minutes) or args.minutes <= 0 or not 1 <= args.max_read_mib <= 128 or not 1 <= args.limit <= 1000:
        parser.error('Require positive finite minutes, read limit 1..128 MiB, display limit 1..1000.')
    since = args.since or args.until - timedelta(minutes=args.minutes)
    if since >= args.until:
        parser.error('since must precede until.')
    print(report(args.file, since, args.until, args.max_read_mib * MIB, args.limit), end='')


if __name__ == '__main__':
    main()
