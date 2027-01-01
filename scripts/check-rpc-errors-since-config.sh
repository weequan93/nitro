#!/usr/bin/env bash
# Read retained Docker logs; does not change the node or collector.
# Paste this whole file into the terminal, or save it and run with bash.
set -euo pipefail
python3 - "$@" <<'RPC_ERROR_CHECK_PY'
import argparse
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
import re
import subprocess

parser = argparse.ArgumentParser(description='Check retained Docker logs for deadline/timeout errors since a configuration restart.')
parser.add_argument('--container', default='main-nitro-1')
parser.add_argument('--since', help='Explicit timestamp with timezone, e.g. 2026-10-29T13:07:03Z; defaults to the latest container start')
parser.add_argument('--last', type=int, default=20, help='Number of latest matching lines to print (0..100)')
args = parser.parse_args()
if not 0 <= args.last <= 100:
    parser.error('--last must be between 0 and 100')


def stamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('a timezone is required')
    return result.astimezone(timezone.utc)


try:
    started = subprocess.run(['docker', 'inspect', '-f', '{{.State.StartedAt}}', args.container],
                             capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    since = args.since or started
    start = stamp(since)
    end = datetime.now(timezone.utc)
    if start.year < 1970 or start > end:
        raise ValueError('invalid start time')
except (OSError, ValueError, subprocess.SubprocessError) as exc:
    detail = getattr(exc, 'stderr', None) or str(exc)
    if isinstance(detail, bytes):
        detail = detail.decode(errors='replace')
    raise SystemExit('Cannot determine the log window: ' + detail.strip())

print('Container:', args.container)
print('Latest container start:', started)
print('Window UTC:', start.isoformat(), 'to', end.isoformat())
sgt = timezone(timedelta(hours=8))
print('Window Singapore:', start.astimezone(sgt).isoformat(), 'to', end.astimezone(sgt).isoformat())
print('Start source:', 'explicit --since (configuration-change boundary)' if args.since else 'latest container restart; configuration change is not independently verified')
print('Scanning retained stdout and stderr logs...', flush=True)

patterns = {
    'Deadline exceeded/expired': re.compile(r'\bdeadline(?:\s+has\s+been)?\s+(?:exceeded|expired)\b', re.I),
    'Timeout/timed out': re.compile(r'\btimeouts?\b|\btimed[\s-]+out\b', re.I),
    'Context canceled/cancelled': re.compile(r'\bcontext cancel(?:ed|led)\b', re.I),
}
counts, methods = Counter(), Counter()
latest, diagnostics = deque(maxlen=args.last), deque(maxlen=3)
first_match = last_match = first_log = last_log = None
matched = primary = scanned = 0
try:
    proc = subprocess.Popen(['docker', 'logs', '--timestamps', '--since', since,
                             '--until', end.isoformat(), args.container],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors='replace')
except OSError as exc:
    raise SystemExit('Cannot read Docker logs: ' + str(exc))
try:
    for line in proc.stdout:
        text = line.rstrip()
        diagnostics.append(text)
        scanned += 1
        token = text.split(' ', 1)[0]
        try:
            stamp(token)
            first_log = first_log or token
            last_log = token
        except ValueError:
            pass
        found = [name for name, pattern in patterns.items() if pattern.search(text)]
        if not found:
            continue
        counts.update(found)
        matched += 1
        primary += int(any(name != 'Context canceled/cancelled' for name in found))
        first_match = first_match or token
        last_match = token
        method = re.search(r'\bServed\s+([A-Za-z0-9_]+)', text)
        methods[method.group(1) if method else '(non-RPC/unknown method)'] += 1
        latest.append(text)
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
    raise SystemExit('Docker log scan FAILED (exit ' + str(status) + '); result is incomplete.\n' + '\n'.join(diagnostics))

print('\nLog lines scanned:', scanned)
print('First / last returned log UTC:', first_log or 'none', '/', last_log or 'none')
print('Unique deadline/timeout matching lines:', primary)
print('Unique matching lines including context cancellations:', matched)
for name in patterns:
    print(f'  {name}: {counts[name]}')
if matched:
    print('First / last matching log UTC:', first_match, '/', last_match)
    print('\nRPC methods for all matching lines:')
    for method, count in methods.most_common(15):
        print(f'  {method}: {count}')
    print(f'\nLatest {len(latest)} matching lines (Docker timestamps are UTC):')
    for line in latest:
        print(line)
else:
    print('No matching deadline, timeout, or context-cancellation lines found in the retained logs for this window.')
print('\nCategory counts can overlap. Context cancellation alone does not establish a timeout.')
print('Only retained logs were searched; rotated/deleted logs and unlogged errors are outside this result.')
RPC_ERROR_CHECK_PY
