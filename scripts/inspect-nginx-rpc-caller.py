#!/usr/bin/env python3
"""Read a bounded timestamp neighborhood in one plain Nginx access log."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
from pathlib import Path
import re
import stat


VERSION = '2026-11-01.1'
MIB = 1024 ** 2
LINE_LIMIT = 64 * 1024
ALIGNMENT = 64 * 1024
GUARD_SECONDS = 60
SGT = timezone(timedelta(hours=8))
TIME = re.compile(rb'\[(\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2} [+-]\d{4})\]')
QUOTED = re.compile(r'"((?:\\.|[^"\\])*)"')
STATUS = re.compile(r'\]\s+"(?:\\.|[^"\\])*"\s+(\d{3})\s')


def stamp(value):
    when = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if when.tzinfo is None:
        raise ValueError('The target timestamp needs a timezone.')
    return when.astimezone(timezone.utc)


def log_time(line):
    match = TIME.search(line)
    if not match:
        raise ValueError('The selected file does not use the expected Nginx timestamp format.')
    return datetime.strptime(match[1].decode('ascii'), '%d/%b/%Y:%H:%M:%S %z').astimezone(timezone.utc)


class ReadLimit(Exception):
    pass


class Reader:
    def __init__(self, stream, maximum):
        self.stream, self.maximum, self.used = stream, maximum, 0

    def read(self, count, line=False):
        count = min(count, self.maximum - self.used)
        if count <= 0:
            raise ReadLimit()
        data = self.stream.readline(count) if line else self.stream.read(count)
        self.used += len(data)
        return data

    def next_line(self, snapshot_size):
        remaining = snapshot_size - self.stream.tell()
        if remaining <= 0:
            return None
        line = self.read(min(LINE_LIMIT, remaining), line=True)
        if not line:
            return None
        if not line.endswith(b'\n'):
            if self.used >= self.maximum:
                raise ReadLimit()
            if self.stream.tell() >= snapshot_size:
                return None  # Ignore an incomplete append at the snapshot boundary.
            raise ValueError('A log record exceeds the bounded line size.')
        return line

    def at(self, offset, snapshot_size):
        self.stream.seek(max(0, offset - 1))
        if offset and self.read(1) != b'\n':
            self.next_line(snapshot_size)  # Discard only the partial first record.
        position = self.stream.tell()
        line = self.next_line(snapshot_size)
        return (position, line) if line is not None else None


def metadata(line):
    text = line.decode('utf-8', errors='replace')
    quoted, status = QUOTED.findall(text), STATUS.search(text)
    if len(quoted) < 3 or not status:
        return None
    client = text.split(None, 1)[0]
    ipaddress.ip_address(client)
    method = quoted[0].split(' ', 1)[0]
    if not re.fullmatch(r'[A-Z]{1,16}', method):
        method = 'unavailable'
    forwarded = ()
    if len(quoted) > 3 and quoted[3] not in ('', '-'):
        candidates = tuple(part.strip() for part in quoted[3].split(','))
        try:
            if len(candidates) <= 16:
                for address in candidates:
                    ipaddress.ip_address(address)
                forwarded = candidates
        except ValueError:
            pass
    return client, int(status[1]), method, quoted[2][:180], forwarded


def inspect(path, target, radius=5, maximum=32 * MIB):
    if not stat.S_ISREG(path.stat().st_mode) or path.suffix == '.gz':
        raise ValueError('Select one plain regular log file; archives are not scanned.')
    start, finish = target - timedelta(seconds=radius), target + timedelta(seconds=radius)
    result = {'file': str(path), 'window_utc': [start.isoformat(), finish.isoformat()],
              'window_singapore': [start.astimezone(SGT).isoformat(), finish.astimezone(SGT).isoformat()],
              'read_limit_bytes': maximum, 'status': 'partial', 'groups': [],
              'matching_records': 0, 'unparsed_matching_records': 0,
              'scope': 'One bounded neighborhood; assumes approximately ordered log timestamps.'}
    groups, bounds = Counter(), {}
    with path.open('rb') as stream:
        snapshot_size = stream.seek(0, 2)
        reader = Reader(stream, maximum)
        result['snapshot_bytes'] = snapshot_size
        try:
            first = reader.at(0, snapshot_size)
            if first is None:
                raise ValueError('The log has no complete records.')
            first_time = log_time(first[1])
            tail = max(0, snapshot_size - 128 * 1024)
            stream.seek(tail)
            if tail:
                reader.next_line(snapshot_size)
            ending = reader.read(max(1, snapshot_size - stream.tell())).splitlines(keepends=True)
            last_time = next(log_time(line) for line in reversed(ending) if line.endswith(b'\n'))
            result['file_coverage_utc'] = [first_time.isoformat(), last_time.isoformat()]
            if not first_time <= target <= last_time:
                result['status'] = 'target_outside_file_coverage'
            else:
                low, high = 0, snapshot_size
                seek_time = start - timedelta(seconds=GUARD_SECONDS)
                for _ in range(64):
                    if high - low <= ALIGNMENT:
                        break
                    midpoint = (low + high) // 2
                    record = reader.at(midpoint, snapshot_size)
                    if record is None:
                        high = midpoint
                    elif log_time(record[1]) < seek_time:
                        low = min(stream.tell(), high)
                    else:
                        high = midpoint
                record = reader.at(max(0, low - ALIGNMENT), snapshot_size)
                if record is not None:
                    stream.seek(record[0])
                first_seen = last_seen = None
                while record is not None:
                    line = reader.next_line(snapshot_size)
                    if line is None:
                        break
                    when = log_time(line)
                    first_seen = when if first_seen is None else min(first_seen, when)
                    last_seen = when if last_seen is None else max(last_seen, when)
                    if start <= when <= finish:
                        result['matching_records'] += 1
                        try:
                            key = metadata(line)
                        except ValueError:
                            key = None
                        if key is None:
                            result['unparsed_matching_records'] += 1
                        else:
                            groups[key] += 1
                            if key not in bounds:
                                bounds[key] = [when, when]
                            bounds[key] = [min(bounds[key][0], when), max(bounds[key][1], when)]
                    if when > finish + timedelta(seconds=GUARD_SECONDS):
                        break
                result['status'] = ('bounded_neighborhood_covered' if first_seen is not None and
                                    first_seen <= start and last_seen >= finish else 'partial')
                if first_seen is not None:
                    result['scanned_times_utc'] = [first_seen.isoformat(), last_seen.isoformat()]
        except ReadLimit:
            result['status'] = 'read_limit_reached_partial'
        except StopIteration:
            raise ValueError('No complete timestamped record found at the log end.') from None
        finally:
            result['bytes_read'] = reader.used
        if stream.seek(0, 2) < snapshot_size:
            result['status'] = 'log_truncated_during_lookup_partial'
    ordered = sorted(groups, key=lambda key: (key[1] != 499, key[1], key[0], key[3], key[4]))
    for key in ordered[:30]:
        result['groups'].append({'client': key[0], 'status': key[1], 'http_method': key[2],
                                 'user_agent': key[3], 'forwarded_for_unverified': list(key[4]),
                                 'count': groups[key],
                                 'first_singapore': bounds[key][0].astimezone(SGT).isoformat(),
                                 'last_singapore': bounds[key][1].astimezone(SGT).isoformat()})
    result['groups_omitted'] = max(0, len(groups) - len(result['groups']))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--file', type=Path, default=Path('/var/log/nginx/access.log'))
    parser.add_argument('--at', type=stamp, required=True, help='Cancellation time, including timezone')
    parser.add_argument('--radius-seconds', type=float, default=5)
    parser.add_argument('--max-read-mib', type=float, default=32)
    args = parser.parse_args()
    if (not math.isfinite(args.radius_seconds) or not 1 <= args.radius_seconds <= 3600 or
            not math.isfinite(args.max_read_mib) or not 1 <= args.max_read_mib <= 256):
        parser.error('Require radius 1..3600 seconds and read limit 1..256 MiB.')
    try:
        result = inspect(args.file, args.at, args.radius_seconds, int(args.max_read_mib * MIB))
    except (OSError, ValueError) as exc:
        parser.exit(2, str(exc) + '\n')
    print(json.dumps(result, indent=2))
    return 0 if result['status'] == 'bounded_neighborhood_covered' else 2


if __name__ == '__main__':
    raise SystemExit(main())
