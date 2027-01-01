#!/usr/bin/env python3
"""Wait for the observed main compaction/disk pattern, take one capture, exit."""

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time


VERSION = '2026-11-03.1'


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def pressure(sample, now):
    """Only the measured main pattern; not an assertion that an RPC is pending."""
    try:
        when = datetime.fromisoformat(sample['utc'].replace('Z', '+00:00'))
        if when.tzinfo is None:
            raise ValueError('Missing timezone')
        age = (now - when).total_seconds()
        main = sample['nodes']['main']
        identity = main['identity']
        disk = sample['host_rates']['vdb']
        active = main['metrics']['l2chaindata_compact_inprogress']
        read, write, latency = disk['read_MB_s'], disk['write_MB_s'], disk['read_await_ms']
        if (identity.get('running') is not True or not finite(identity.get('pid')) or identity['pid'] <= 0
                or not -2 <= age <= 15 or not all(finite(v) and v >= 0 for v in (active, read, write, latency))):
            return False, {'state': 'unavailable/stale/not running'}
        observed = {'utc': sample['utc'], 'age_seconds': round(age, 2), 'main_pid': identity['pid'],
                    'instance': identity.get('instance'), 'active_compactions': active,
                    'vdb_read_plus_write_MB_s': read + write, 'vdb_read_await_ms': latency,
                    'vdb_avg_queue': disk.get('avg_queue')}
        return active >= 2 and read + write >= 150 and latency >= 2, observed
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
        return False, {'state': 'required sample fields unavailable'}


def command(args):
    return [sys.executable, '-u', str(args.collector), '--capture-now',
            '--container', 'main-nitro-1', '--container-netns',
            '--pprof', 'http://127.0.0.1:6071', '--metrics', 'http://127.0.0.1:6070',
            '--seconds', str(args.seconds), '--output', str(args.output)]


def run_capture(args, record, observed, attempt):
    (record / f'trigger-{attempt}.json').write_text(json.dumps({
        'reason': 'Observed main compaction/disk-pressure pattern',
        'thresholds': {'compactions_at_least': 2, 'vdb_MB_s_at_least': 150, 'read_await_ms_at_least': 2},
        'sample': observed,
        'note': 'Pressure condition does not establish an active slow RPC or its cause.'}, indent=2) + '\n')
    log = record / f'collector-{attempt}.txt'
    print('Pressure matched:', json.dumps(observed), flush=True)
    print(f'Taking one {args.seconds}-second CPU profile with before/after stacks; output: {log}', flush=True)
    with log.open('wb') as stream:
        try:
            result = subprocess.run(command(args), stdin=subprocess.DEVNULL, stdout=stream,
                                    stderr=subprocess.STDOUT, timeout=args.seconds + 90)
        except subprocess.TimeoutExpired:
            print('Collector exceeded its bounded execution deadline; partial files retained.', flush=True)
            return 'failed'
        except OSError as exc:
            print(f'Collector could not start: {exc}', flush=True)
            return 'failed'
    with log.open('r', errors='replace') as stream:
        text = stream.read(256 * 1024)
    match = re.search(r'^Capturing: (.+)$', text, re.M)
    if not match:
        print(text[-3000:], flush=True)
        if 'Capture skipped' in text or 'another capture' in text:
            return 'busy'
        print('No capture directory reported; diagnostics unavailable.', flush=True)
        return 'failed'
    folder = Path(match[1]).resolve()
    try:
        folder.relative_to(args.output.resolve())
    except ValueError:
        print('Unexpected capture directory; inspect the collector log.', flush=True)
        return 'failed'
    if folder == args.output.resolve():
        print('Collector reported the output root instead of a capture directory.', flush=True)
        return 'failed'
    print('Capture directory:', folder, flush=True)
    report = folder / 'report.txt'
    if report.is_file():
        with report.open('r', errors='replace') as stream:
            print(stream.read(18000), flush=True)
        print('Results are available above; individual endpoint/tool failures remain explicit.', flush=True)
    else:
        print('Capture report unavailable; partial files may still be useful.', flush=True)
    return 'captured' if result.returncode == 0 and report.is_file() else 'failed'


def wait_and_capture(args):
    args.output.mkdir(parents=True, exist_ok=True)
    record = args.output / ('pressure-trigger-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + str(os.getpid()))
    record.mkdir(mode=0o700)
    print(f'Waiting up to {args.minutes:g} minutes for main compactions>=2, '
          'vdb read+write>=150 MB/s, and read await>=2 ms.', flush=True)
    print('Uses existing latest.json; one diagnostic capture, no extra sampler or setting changes.', flush=True)
    print('Control record:', record, flush=True)
    deadline, next_notice, attempts = time.monotonic() + args.minutes * 60, 0, 0
    while time.monotonic() < deadline:
        try:
            with args.snapshot.open('rb') as stream:
                data = stream.read(2 * 1024**2 + 1)
            if len(data) > 2 * 1024**2:
                raise ValueError('Snapshot too large')
            ready, observed = pressure(json.loads(data), datetime.now(timezone.utc))
        except (OSError, ValueError):
            ready, observed = False, {'state': 'snapshot unavailable'}
        if ready:
            attempts += 1
            state = run_capture(args, record, observed, attempts)
            if state != 'busy' or attempts >= 3:
                return state
            print('Existing capture owns the shared output lock; retrying while the wait deadline remains.', flush=True)
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        elif time.monotonic() >= next_notice:
            print('Waiting:', json.dumps(observed), flush=True)
            next_notice = time.monotonic() + 30
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    print('Wait deadline reached without a capture. This does not establish that RPC latency is healthy.', flush=True)
    return 'not captured'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--minutes', type=float, default=10)
    parser.add_argument('--seconds', type=int, default=20)
    parser.add_argument('--snapshot', type=Path, default=Path('/data/forwarder-lag-captures/latest.json'))
    parser.add_argument('--output', type=Path, default=Path('/data/rpc-timeout-captures'))
    parser.add_argument('--collector', type=Path, default=Path(__file__).resolve().with_name('watch-rpc-timeouts.py'))
    args = parser.parse_args()
    if not math.isfinite(args.minutes) or not 0 < args.minutes <= 30 or not 1 <= args.seconds <= 30:
        parser.error('Require minutes in (0,30] and seconds in 1..30.')
    if os.geteuid() != 0:
        parser.exit(2, 'Run on the Nitro host as root for container-network-namespace diagnostics.\n')
    if not args.collector.is_file():
        parser.exit(2, 'Existing watch-rpc-timeouts.py missing; no capture attempted.\n')
    os.umask(0o077)
    try:
        state = wait_and_capture(args)
        print('Final capture status:', state)
        return 0 if state == 'captured' else 1
    except KeyboardInterrupt:
        print('Diagnostic interrupted. Existing monitors and Nitro were not stopped; partial files retained.')
        return 130


if __name__ == '__main__':
    sys.exit(main())
