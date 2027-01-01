#!/usr/bin/env bash
# Read existing collector .7 history; does not change or restart anything.
set -euo pipefail
python3 - "$@" <<'RPC_DEBT_CHECK_PY'
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

parser = argparse.ArgumentParser(description='Summarize existing Pebble debt history without changing the node.')
parser.add_argument('--minutes', type=int, default=60)
parser.add_argument('--monitor', type=Path, default=Path('/data/rpc-timeout-captures/monitor'))
args = parser.parse_args()
if not 1 <= args.minutes <= 1440:
    parser.error('--minutes must be between 1 and 1440')

now = datetime.now(timezone.utc)
cutoff = now - timedelta(minutes=args.minutes)
prefix = 'l2chaindata_'
debt_key = prefix + 'compact_debt'
active_key = prefix + 'compact_inprogress'
l0_key = prefix + 'tables_level0_sublevels'
stall_key = prefix + 'compact_writedelay_counter'
gib = 1024 ** 3


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def signature(record):
    return record.get('container_instance'), json.dumps(record.get('expected_settings'), sort_keys=True)


def metric(row, key):
    value = row[1]['metrics'].get(key)
    return value if number(value) else None


def debt(row):
    return metric(row, debt_key) / gib


rows = []
malformed = 0
for path in sorted(args.monitor.glob('samples-*.jsonl')):
    day = path.name[len('samples-'):-len('.jsonl')]
    if not cutoff.date().isoformat() <= day <= now.date().isoformat():
        continue
    with path.open() as stream:
        for line in stream:
            try:
                record = json.loads(line)
                stamp = datetime.fromisoformat(record['utc'])
                if not isinstance(record.get('metrics'), dict) or stamp.tzinfo is None:
                    raise ValueError('invalid sample')
                if cutoff <= stamp <= now:
                    rows.append((stamp, record))
            except (ValueError, KeyError, TypeError):
                malformed += 1
rows.sort(key=lambda row: row[0])

# Never combine observations across restarts, config labels, fetch failures,
# counter resets, or a sampling interruption longer than 90 seconds.
segment = []
boundaries = 0
for row in rows:
    record = row[1]
    value = metric(row, debt_key)
    if record.get('metrics_error') or not record.get('container_instance') or value is None or value < 0:
        segment = []
        boundaries += 1
        continue
    if segment and (signature(record) != signature(segment[-1][1])
                    or not 0 < (row[0] - segment[-1][0]).total_seconds() <= 90
                    or record.get('counter_resets')):
        segment = []
        boundaries += 1
    segment.append(row)

print('Read-only Pebble debt check UTC:', now.isoformat(timespec='seconds'))
print(f'History requested: {args.minutes} minutes; interrupted/changed samples: {boundaries}; malformed lines: {malformed}')
if not segment:
    raise SystemExit('No current usable segment. Check collector status and monitor/latest.txt.')
first, last = segment[0], segment[-1]
span = (last[0] - first[0]).total_seconds()
print('Container instance:', last[1]['container_instance'])
print('Expected settings (operator labels, not live verified):',
      json.dumps(last[1].get('expected_settings'), sort_keys=True))
print(f'Observed UTC: {first[0].isoformat()} to {last[0].isoformat()} ({span / 60:.1f} minutes; {len(segment)} samples)')
print(f'Latest sample age: {(now - last[0]).total_seconds():.0f}s')
print(f'Debt GiB: start={debt(first):.3f}; end={debt(last):.3f}; change={debt(last) - debt(first):+.3f}; '
      f'min={min(map(debt, segment)):.3f}; max={max(map(debt, segment)):.3f}')
stall_start, stall_end = metric(first, stall_key), metric(last, stall_key)
stall_delta = (f'{stall_end - stall_start:g}' if stall_start is not None and stall_end is not None
               and stall_end >= stall_start else 'unavailable')
print('New write stalls (compact_writedelay_counter):', stall_delta)

bins = defaultdict(list)
for row in segment:
    bins[int(row[0].timestamp()) // 300].append(row)
print('\nFive-minute bins, UTC; first and last bins may be partial:')
print('Start  N   First GiB   Last GiB    Min GiB    Max GiB   Active max   L0 max')
for index, samples in sorted(bins.items()):
    label = datetime.fromtimestamp(index * 300, timezone.utc).strftime('%H:%M')
    active = [metric(row, active_key) for row in samples if metric(row, active_key) is not None]
    l0 = [metric(row, l0_key) for row in samples if metric(row, l0_key) is not None]
    active_text = f'{max(active):g}' if active else '?'
    l0_text = f'{max(l0):g}' if l0 else '?'
    print(f'{label} {len(samples):3d} {debt(samples[0]):11.3f} {debt(samples[-1]):10.3f} '
          f'{min(map(debt, samples)):10.3f} {max(map(debt, samples)):10.3f} {active_text:>12} {l0_text:>8}')

# Summarize contiguous zero-active observations following observed activity.
# These are sampled idle intervals, not a count of completed compaction jobs.
idle_intervals = []
seen_active = False
idle = []
for row in segment:
    active = metric(row, active_key)
    if active is None:
        if idle:
            idle_intervals.append((idle, 'interrupted'))
        idle, seen_active = [], False
    elif active > 0:
        if idle:
            idle_intervals.append((idle, 'ended'))
            idle = []
        seen_active = True
    elif seen_active:
        idle.append(row)
if idle:
    idle_intervals.append((idle, 'ongoing'))
print('\nLast 10 sampled idle intervals following active compactions:')
for samples, status in idle_intervals[-10:]:
    print(f'  {samples[0][0].strftime("%H:%M:%S")}..{samples[-1][0].strftime("%H:%M:%S")} UTC: '
          f'min debt={min(map(debt, samples)):.3f} GiB; {len(samples)} samples; {status}')
if not idle_intervals:
    print('  None observed in this segment.')
print('\nInterpret with a steady transaction request rate over 30-60 minutes:')
print('  Similar/falling debt lows across repeated periods: the cap can catch up in that workload.')
print('  Rising debt lows across repeated periods: evidence of accumulating backlog; check stalls and L0 too.')
print('  One rising five-minute window or a nonzero debt value does not establish accumulation.')
print('  Sampling can miss short bursts. A comparison with another cap is needed to attribute a difference to cap=2.')
if span < 1800:
    print('  Less than 30 minutes of continuous history available; keep the existing collector running.')
RPC_DEBT_CHECK_PY
