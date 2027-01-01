#!/usr/bin/env python3
"""Read recent two-node RPC health, main's gap journal, and retained submission logs."""

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import selectors
import os
import subprocess
import sys
import time


SGT = timezone(timedelta(hours=8))
VERSION = '2026-11-03.1'
ANSI = re.compile(r'\x1b\[[0-9;]*m')
SUBMITTED = re.compile(r'^INFO\s*\[[^]]+\]\s+Submitted transaction(?:\s|$)')


def stamp(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Timestamp needs a timezone')
    return result.astimezone(timezone.utc)


def local(value):
    return value.astimezone(SGT).isoformat(timespec='milliseconds')


class SubmissionScan:
    def __init__(self, since, until):
        self.since, self.until = since, until
        self.lines = self.submissions = self.regressions = self.gap_count = 0
        self.first = self.last = self.previous = self.latest_submission = None
        self.max_gap = None
        self.gaps = []

    def consume(self, raw):
        self.lines += 1
        line = ANSI.sub('', raw.decode('utf-8', errors='replace')).strip()
        parts = line.split(None, 1)
        if len(parts) != 2:
            return
        try:
            when = stamp(parts[0])
        except ValueError:
            return
        if not self.since <= when < self.until:
            return
        self.first = min(self.first, when) if self.first else when
        self.last = max(self.last, when) if self.last else when
        if not SUBMITTED.match(parts[1]):
            return
        self.submissions += 1
        if self.previous is not None:
            gap = (when - self.previous).total_seconds()
            if gap < 0:
                self.regressions += 1
            else:
                self.max_gap = max(self.max_gap or 0, gap)
                if gap >= 5:
                    self.gap_count += 1
                    self.gaps.append((gap, self.previous, when))
                    self.gaps = sorted(self.gaps, reverse=True)[:20]
        self.previous = when
        self.latest_submission = max(self.latest_submission, when) if self.latest_submission else when


def bounded_read(command, consume, timeout=15, byte_limit=64 * 1024**2):
    """Bound time, bytes and individual line memory; never print raw request data."""
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + timeout
    pending = b''
    discarding = False
    notes = []
    total = oversized = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    notes.append(f'{timeout:g}-second read limit reached')
                    break
                if total >= byte_limit:
                    notes.append('byte limit reached')
                    break
                if not selector.select(min(1, remaining)):
                    continue
                chunk = os.read(proc.stdout.fileno(), min(65536, byte_limit - total))
                if not chunk:
                    if pending and not discarding:
                        consume(pending)
                    break
                total += len(chunk)
                if discarding:
                    boundary = chunk.find(b'\n')
                    if boundary < 0:
                        continue
                    chunk, discarding = chunk[boundary + 1:], False
                parts = (pending + chunk).split(b'\n')
                pending = parts.pop()
                for line in parts:
                    if len(line) > 65536:
                        oversized += 1
                    else:
                        consume(line)
                if len(pending) > 65536:
                    oversized += 1
                    pending, discarding = b'', True
        if not notes:
            try:
                proc.wait(timeout=max(.01, min(1, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                notes.append('Docker did not finish within the read limit')
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)
        proc.stdout.close()
    if oversized:
        notes.append(f'{oversized} oversized lines skipped')
    if proc.returncode:
        notes.append(f'log command exit={proc.returncode}; results incomplete')
    return notes, total


def identity(container):
    template = '{"id":{{json .Id}},"started":{{json .State.StartedAt}},"running":{{json .State.Running}}}'
    result = subprocess.run(['docker', 'inspect', '--format', template, container],
                            capture_output=True, text=True, timeout=5, check=True)
    return json.loads(result.stdout)


def submission_logs(container, since, until):
    print(f'\n{container}: retained Submitted transaction logs', flush=True)
    try:
        before = identity(container)
        if not before['running']:
            print('  Container is stopped; submission-gap assessment unavailable.')
            return
        start = max(since, stamp(before['started']))
        if start >= until:
            print('  Current container start is after the report window; no overlap.')
            return
        scan = SubmissionScan(start, until)
        notes, size = bounded_read([
            'docker', 'logs', '--timestamps', '--since', start.isoformat(),
            '--until', until.isoformat(), '--tail', '100000', before['id'],
        ], scan.consume)
        after = identity(container)
        if (before['id'], before['started']) != (after['id'], after['started']):
            notes.append('container restarted or was recreated during the read')
        if scan.lines >= 100000:
            notes.append('100000-line tail limit reached')
        if scan.regressions:
            notes.append(f'{scan.regressions} submission timestamp regressions')
        print(f'  Current-instance window SGT: {local(start)} to {local(until)}')
        print(f'  Read {size / 1024**2:.2f} MiB; submission entries={scan.submissions}')
        if scan.first:
            print(f'  Available log bounds SGT: {local(scan.first)} to {local(scan.last)}')
        if notes:
            print('  INCOMPLETE: ' + '; '.join(notes))
        if scan.submissions < 2:
            print('  Completed gap measurement unavailable: fewer than two submission entries.')
        else:
            maximum = f'{scan.max_gap:.3f}s' if scan.max_gap is not None else 'unavailable'
            print(f'  Observed consecutive-log gap max={maximum}; gaps >=5s={scan.gap_count}')
            for gap, start_gap, end_gap in scan.gaps:
                print(f'    {local(start_gap)} -> {local(end_gap)}: {gap:.3f}s')
        if scan.latest_submission:
            silence = (until - scan.latest_submission).total_seconds()
            print(f'  Last retained submission SGT: {local(scan.latest_submission)}; '
                  f'no later submission retained before report end ({silence:.3f}s).')
        print('  Covers available logs of this instance only; rotation/tail limits can hide earlier gaps.')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print('  Docker read/identity check failed; submission-gap assessment unavailable.')


def journal_gaps(path, since, until):
    print('\nMain submission-gap watcher journal (>=5s; log-arrival timing):', flush=True)
    try:
        processes = subprocess.run(['pgrep', '-af', '/data/scripts/[w]atch-rpc-timeouts.py'],
                                   capture_output=True, text=True, timeout=5)
        pids = [line.split(None, 1)[0] for line in processes.stdout.splitlines()
                if ' --container main-nitro-1 ' in f' {line} '
                and ' --output /data/rpc-timeout-captures ' in f' {line} ']
        print('  Matching watcher process now: ' + (', '.join(pids) or 'NOT FOUND'))
    except (OSError, subprocess.SubprocessError):
        print('  Watcher process check unavailable.')
    if not path.is_file():
        print('  Journal unavailable.')
        return
    if path.stat().st_size > 32 * 1024**2:
        print('  Journal exceeds 32 MiB; skipped to keep this check bounded.')
        return
    latest, malformed = {}, 0
    with path.open() as stream:
        for line in stream:
            try:
                row = json.loads(line)
                start = stamp(row['gap_id'])
                seconds = float(row.get('final_gap_seconds', row.get('observed_gap_seconds', 0)))
                if not math.isfinite(seconds) or seconds < 0:
                    raise ValueError('Invalid gap duration')
                end = stamp(row['ended_utc']) if row.get('ended_utc') else None
                if end is not None and end < start:
                    raise ValueError('Reversed gap interval')
                latest[row['gap_id']] = (row, start, end, seconds)
            except (ValueError, TypeError, KeyError, AttributeError):
                malformed += 1
    gaps = [item for item in latest.values()
            if item[1] < until and (item[2] is None or item[2] > since)]
    print(f'  Recorded overlapping gaps={len(gaps)}; '
          f'states={dict(Counter(item[0].get("state", "unknown") for item in gaps))}; '
          f'malformed/partial records skipped={malformed}')
    for row, start, end, seconds in sorted(gaps, key=lambda item: item[3], reverse=True)[:20]:
        label = local(end) if end else 'recovery not recorded'
        qualifier = '' if row.get('state') == 'resumed' else '>= (last recorded) '
        print(f'    {local(start)} -> {label}: {qualifier}{seconds:.3f}s; {row.get("state", "unknown")}')
    print('  Zero entries means no recorded gaps; journal presence alone does not verify watcher coverage.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--minutes', type=float, default=60)
    args = parser.parse_args()
    if not math.isfinite(args.minutes) or args.minutes <= 0:
        parser.error('minutes must be positive and finite')
    until = datetime.now(timezone.utc)
    since = until - timedelta(minutes=args.minutes)
    print(f'Read-only check {VERSION} SGT: {local(since)} to {local(until)}', flush=True)
    report = Path(__file__).with_name('summarize-nitro-health.py')
    if report.is_file():
        try:
            subprocess.run([sys.executable, str(report), '--since', since.isoformat(),
                            '--until', until.isoformat()], timeout=45, check=True)
        except (OSError, subprocess.SubprocessError):
            print('Saved health report failed; RPC/deadline history unavailable.', flush=True)
    else:
        print('summarize-nitro-health.py missing beside this file; RPC/deadline history unavailable.')
    try:
        journal_gaps(Path('/data/rpc-timeout-captures/submission-gaps.jsonl'), since, until)
    except OSError:
        print('  Journal read failed; recorded gap history unavailable.')
    for container in ('main-nitro-1', 'forwarder-nitro-1'):
        submission_logs(container, since, until)
    timing = Path(__file__).with_name('summarize-nginx-rpc-timing.py')
    if timing.is_file():
        print('\nSelected Nginx HTTP timings and reported callers:', flush=True)
        try:
            subprocess.run([sys.executable, str(timing), '--since', since.isoformat(),
                            '--until', until.isoformat()], timeout=15, check=True)
        except (OSError, subprocess.SubprocessError):
            print('Nginx timing summary unavailable or exceeded its read deadline.', flush=True)
    print('\nSubmission-log silence alone does not prove stalled requests: incoming traffic may stop. '
          'No matching forwarder submission logs means unavailable, not zero gaps. '
          'RPC cancellations are reported separately from explicit deadline/timeout errors. '
          'No services, limits or configurations were changed.')


if __name__ == '__main__':
    main()
