#!/usr/bin/env python3
"""Take one diagnostic capture when a specific RPC handler persists in stack snapshots."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time


VERSION = '2026-11-03.1'
METHODS = {
    'eth_getLogs': 'eth/filters.(*FilterAPI).GetLogs(',
    'eth_call': 'internal/ethapi.(*BlockChainAPI).Call(',
    'eth_sendRawTransaction': 'internal/ethapi.(*TransactionAPI).SendRawTransaction(',
    'debug_traceTransaction': 'eth/tracers.(*API).TraceTransaction(',
}


def utc():
    return datetime.now(timezone.utc).isoformat()


def historical_audit(args, directory):
    """Reuse installed readers, preserve every retained cancellation and slow HTTP row."""
    modules = ('inspect-nitro-cancellations.py', 'inspect-nitro-rpc-window.py', 'summarize-nginx-rpc-timing.py')
    if any(not (directory / name).is_file() for name in modules):
        raise ValueError('Installed cancellation/window/timing readers must be beside this file')
    http = runpy.run_path(str(directory / modules[2]))
    window = runpy.run_path(str(directory / modules[1]))
    since, until = http['stamp'](args.since), http['stamp'](args.until)
    if not 0 < (until - since).total_seconds() <= 86400:
        raise ValueError('Select a positive history window of at most 24 hours')
    args.output.mkdir(parents=True, exist_ok=True)
    folder = args.output / ('rpc-investigation-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + str(os.getpid()))
    folder.mkdir(mode=0o700)
    print('Historical investigation:', folder, flush=True)
    print('SGT:', http['local'](since), 'to', http['local'](until), flush=True)
    command = [sys.executable, '-u', str(directory / modules[0]), '--since', since.isoformat(),
               '--until', until.isoformat(), '--nginx-lookups', '0', '--max-journal-mib', '512']
    if args.expected is not None:
        command += ['--expected', str(args.expected)]
    details = folder / 'canceled-rpcs.txt'
    with details.open('wb') as stream:
        try:
            process = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=stream,
                                     stderr=subprocess.STDOUT, timeout=90)
            code = process.returncode
        except (OSError, subprocess.TimeoutExpired):
            code = 1
            print('Historical reader failed/exceeded 90 seconds; partial output retained.', flush=True)
    with details.open(errors='replace') as stream:
        text = stream.read(48000)
        truncated = bool(stream.read(1))
    print(text, flush=True)
    if truncated:
        print('Console excerpt clipped; complete cancellation report:', details, flush=True)
    data, size, offset, notes = http['bounded_tail'](args.http_file, 16 * 1024**2)
    events, malformed = window['parse_http'](data, since, until, http)
    selected = [row for row in events if row['request_seconds'] >= 5 or row['status'] == '499']
    destination = folder / 'slow-or-aborted-http.jsonl'
    with destination.open('w') as stream:
        for row in selected:
            stream.write(json.dumps(row) + '\n')
    groups, callers = defaultdict(list), defaultdict(list)
    for row in selected:
        groups[row['upstream']].append(row)
        callers[row['upstream'], tuple(row['forwarded_for_unverified'])].append(row)
    print('Selected HTTP requests >=5s or status499:', len(selected), '; full list:', destination, flush=True)
    print('HTTP tail read MiB:', round(min(size, 16 * 1024**2) / 1024**2, 2),
          '; earlier bytes excluded:', offset, '; malformed rows:', malformed, flush=True)
    for upstream, rows in sorted(groups.items()):
        print(json.dumps({'upstream': upstream, 'count': len(rows),
                          'statuses': dict(Counter(row['status'] for row in rows)),
                          'max_seconds': max(row['request_seconds'] for row in rows),
                          'near_29_9_seconds': sum(abs(row['request_seconds'] - 29.9) <= .1 for row in rows)}), flush=True)
    for (upstream, forwarded), rows in sorted(callers.items(), key=lambda item: -len(item[1]))[:20]:
        print(json.dumps({'upstream': upstream, 'forwarded_for_unverified': forwarded,
                          'count': len(rows), 'http_499': sum(row['status'] == '499' for row in rows)}), flush=True)
    if len(callers) > 20:
        print('Additional caller groups retained in JSONL:', len(callers) - 20, flush=True)
    for note in notes:
        print('HTTP read note:', note, flush=True)
    print('HTTP timings do not identify JSON-RPC methods. Headers/time matches are not shared-ID caller joins.', flush=True)
    print('Durations alone cannot identify a blocked function. Missing or clipped history is not evidence of healthy RPCs.', flush=True)
    print('Saved cancellation report:', details, flush=True)
    counts_match = args.expected is None or f'Expected={args.expected}; counted={args.expected};' in text
    return 0 if (code == 0 and counts_match and 'COUNT MISMATCH' not in text and 'INCOMPLETE:' not in text
                 and 'read limit reached' not in text and not notes and not offset and not malformed) else 1


def identity(container):
    template = '{"id":{{json .Id}},"pid":{{.State.Pid}},"started":{{json .State.StartedAt}},"running":{{.State.Running}}}'
    result = subprocess.run(['docker', 'inspect', '--format', template, container],
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ValueError('Docker identity unavailable')
    row = json.loads(result.stdout)
    if not row.get('running') or row.get('pid', 0) <= 0:
        raise ValueError('Container is not running')
    return row


def instance(row):
    return row['id'], row['pid'], row['started']


def handlers(text, methods):
    """Require RPC callback and message identity, excluding idle helper goroutines."""
    found = {}
    for block in re.split(r'\n\s*\n', text):
        header = re.match(r'^goroutine (\d+) \[', block)
        if not header or 'rpc.(*callback).call(' not in block:
            continue
        boundary = re.search(r'rpc\.\(\*handler\)\.handleCall\(([^)]+)\)', block)
        if not boundary:
            continue
        arguments = [value.strip() for value in boundary[1].split(',')]
        # msg is handleCall's third argument. It distinguishes sequential calls
        # in the same batch goroutine. Uncertain/elided arguments are rejected.
        if len(arguments) != 3 or not re.fullmatch(r'0x[0-9a-f]+', arguments[2]) or int(arguments[2], 16) < 4096:
            continue
        method = next((name for name in methods if METHODS[name] in block), None)
        if method is None:
            continue
        key = (header[1], method, arguments[2])
        found[key] = {'goroutine': int(header[1]), 'method': method,
                      'request_fingerprint': hashlib.sha256('|'.join(key).encode()).hexdigest()[:20],
                      'stack': block}
    return found


class Tracker:
    def __init__(self, seconds):
        self.seconds, self.current_instance, self.pending = seconds, None, {}

    def reset(self):
        self.current_instance, self.pending = None, {}

    def observe(self, info, candidates, now, when):
        if instance(info) != self.current_instance:
            self.current_instance, self.pending = instance(info), {}
        current, ready = {}, []
        for key, candidate in candidates.items():
            first = self.pending.get(key, {'first_monotonic': now, 'first_utc': when})
            row = dict(candidate, first_monotonic=first['first_monotonic'], first_utc=first['first_utc'],
                       observed_pending_seconds=round(now - first['first_monotonic'], 3))
            current[key] = row
            if now - first['first_monotonic'] >= self.seconds:
                ready.append(row)
        self.pending = current
        return ready


def poll(args, reader):
    before = identity(args.container)
    lines = []
    command = ['nsenter', '-t', str(before['pid']), '-n', 'curl', '--noproxy', '*',
               '-fsS', '--connect-timeout', '1', '--max-time', '3',
               'http://127.0.0.1:6071/debug/pprof/goroutine?debug=2']
    notes, size = reader(command, lines.append, timeout=5, byte_limit=8 * 1024**2)
    if notes:
        raise ValueError('Stack read incomplete: ' + '; '.join(notes))
    after = identity(args.container)
    if instance(before) != instance(after):
        raise ValueError('Container changed during stack read')
    text = b'\n'.join(lines).decode(errors='replace')
    if not re.search(r'^goroutine \d+ \[', text, re.M):
        raise ValueError('Response has no goroutine stacks')
    return after, text, size


def capture_command(args):
    return [sys.executable, '-u', str(args.collector), '--capture-now',
            '--container', args.container, '--container-netns',
            '--pprof', 'http://127.0.0.1:6071', '--metrics', 'http://127.0.0.1:6070',
            '--seconds', str(args.seconds), '--output', str(args.output)]


def capture(args, control, info, ready, stacks, attempt):
    selected = sorted(ready, key=lambda r: -r['observed_pending_seconds'])
    document = {'utc': utc(), 'container': args.container, 'identity': info,
                'observed_request_count': len(selected),
                'requests': [{k: value for k, value in row.items() if k not in ('stack', 'first_monotonic')}
                             for row in selected],
                'note': 'Observed persistence is a lower bound; fingerprints are not JSON-RPC request IDs.'}
    (control / f'trigger-{attempt}.json').write_text(json.dumps(document, indent=2) + '\n')
    (control / f'trigger-goroutines-{attempt}.txt').write_text(stacks)
    print(f'Persistent RPC handlers: {len(selected)}; container={args.container}', flush=True)
    for row in selected[:3]:
        print(json.dumps({k: value for k, value in row.items() if k not in ('stack', 'first_monotonic')}), flush=True)
        excerpt = row['stack'].splitlines()
        print('\n'.join(excerpt[:36]), flush=True)
        if len(excerpt) > 36:
            print('[additional frames retained in trigger-goroutines file]', flush=True)
    log = control / f'collector-{attempt}.txt'
    with log.open('wb') as stream:
        try:
            result = subprocess.run(capture_command(args), stdin=subprocess.DEVNULL,
                                    stdout=stream, stderr=subprocess.STDOUT, timeout=args.seconds + 90)
        except (OSError, subprocess.TimeoutExpired):
            print('Collector failed/exceeded its deadline; partial evidence retained:', control, flush=True)
            return 'failed'
    with log.open(errors='replace') as stream:
        output = stream.read(256 * 1024)
    match = re.search(r'^Capturing: (.+)$', output, re.M)
    if not match:
        print(output[-3000:], flush=True)
        return 'busy' if 'Capture skipped: another capture' in output else 'failed'
    folder = Path(match[1]).resolve()
    try:
        folder.relative_to(args.output.resolve())
        if folder == args.output.resolve():
            raise ValueError('Output root is not a capture folder')
    except ValueError:
        print('Unexpected capture folder; see collector log:', log, flush=True)
        return 'failed'
    (folder / 'slow-rpc-trigger.json').write_text(json.dumps(document, indent=2) + '\n')
    (folder / 'slow-rpc-trigger-goroutines.txt').write_text(stacks)
    report = folder / 'report.txt'
    print('Capture folder:', folder, flush=True)
    print('Trigger evidence:', control, flush=True)
    if not report.is_file():
        print('Capture report missing; partial files retained.', flush=True)
        return 'failed'
    with report.open(errors='replace') as stream:
        text = stream.read(20000)
    print(text, flush=True)
    core = ('cpu.pprof', 'goroutines-before.txt', 'goroutines-after.txt')
    same_instance = False
    try:
        with (folder / 'network-namespace.txt').open() as stream:
            namespace = stream.read(1024)
        same_instance = namespace.strip() == f"Container PID at capture: {info['pid']}"
    except OSError:
        pass
    if not same_instance:
        print('Capture PID differs from the trigger or is unavailable; do not join these stacks as one instance.', flush=True)
    success = same_instance and result.returncode == 0 and all(
        re.search(r'^\s+' + re.escape(name) + r': 0\s*$', text, re.M)
        and (folder / name).is_file() and (folder / name).stat().st_size > 0 for name in core)
    return 'captured' if success else 'partial capture; inspect endpoint/tool errors'


def watch(args, reader):
    args.output.mkdir(parents=True, exist_ok=True)
    control = args.output / ('slow-rpc-trigger-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + str(os.getpid()))
    control.mkdir(mode=0o700)
    print('Control folder:', control, flush=True)
    print(f'Waiting up to {args.minutes:g} minutes; methods={args.methods}; '
          f'observed handler persistence>={args.pending_seconds:g}s; poll every {args.poll_seconds:g}s.', flush=True)
    print('Reads pprof stacks; one CPU capture. This measures observed handler persistence, not total request latency.', flush=True)
    tracker = Tracker(args.pending_seconds)
    deadline, next_notice, attempts = time.monotonic() + args.minutes * 60, 0, 0
    while time.monotonic() < deadline:
        started = time.monotonic()
        try:
            info, stacks, size = poll(args, reader)
            candidates = handlers(stacks, args.methods)
            ready = tracker.observe(info, candidates, time.monotonic(), utc())
            state = {'utc': utc(), 'read_KiB': round(size / 1024, 1),
                     'matched_handlers': len(candidates), 'persistent_handlers': len(ready)}
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            tracker.reset()
            ready = []
            state = {'utc': utc(), 'unavailable': type(exc).__name__ + ': ' + str(exc)[:200]}
        if ready:
            attempts += 1
            try:
                outcome = capture(args, control, info, ready, stacks, attempts)
            except (OSError, ValueError, subprocess.SubprocessError):
                print('Capture failed; partial evidence retained:', control, flush=True)
                return 'failed'
            if outcome != 'busy' or attempts >= 3:
                return outcome
            print('Existing collector owns the shared capture lock; waiting for next fresh stack snapshot.', flush=True)
        if time.monotonic() >= next_notice:
            print('Watching:', json.dumps(state), flush=True)
            next_notice = time.monotonic() + 30
        time.sleep(min(max(0, args.poll_seconds - (time.monotonic() - started)), max(0, deadline - time.monotonic())))
    print('Wait deadline reached without a capture; intermittent RPC problems may still exist.', flush=True)
    return 'not captured'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--audit', action='store_true', help='Inspect saved history instead of polling/capturing')
    parser.add_argument('--since', help='Audit start UTC timestamp')
    parser.add_argument('--until', help='Audit end UTC timestamp')
    parser.add_argument('--expected', type=int, help='Previously reported cancellation total for audit comparison')
    parser.add_argument('--http-file', type=Path, default=Path('/var/log/nginx/nitro-rpc-timing.jsonl'))
    parser.add_argument('--container', choices=('main-nitro-1', 'forwarder-nitro-1'), default='main-nitro-1')
    parser.add_argument('--methods', default='eth_getLogs', help='Comma-separated methods: ' + ','.join(METHODS))
    parser.add_argument('--minutes', type=float, default=60)
    parser.add_argument('--pending-seconds', type=float, default=5)
    parser.add_argument('--poll-seconds', type=float, default=5)
    parser.add_argument('--seconds', type=int, default=20, help='CPU profile length')
    parser.add_argument('--output', type=Path, default=Path('/data/rpc-timeout-captures'))
    args = parser.parse_args()
    if args.audit and (not args.since or not args.until):
        parser.error('--audit requires --since and --until')
    if not args.audit and (args.since or args.until or args.expected is not None):
        parser.error('History options require --audit; no live capture was started')
    if args.expected is not None and args.expected < 0:
        parser.error('expected must be nonnegative')
    args.methods = tuple(dict.fromkeys(args.methods.split(',')))
    if not args.methods or any(name not in METHODS for name in args.methods):
        parser.error('Select supported method names from --help.')
    if (not all(math.isfinite(v) for v in (args.minutes, args.pending_seconds, args.poll_seconds))
            or not 0 < args.minutes <= 240 or not 3 <= args.pending_seconds <= 30
            or not 2 <= args.poll_seconds <= 15 or not 1 <= args.seconds <= 30):
        parser.error('Require minutes (0,240], pending-seconds 3..30, poll-seconds 2..15, profile seconds 1..30.')
    if os.geteuid() != 0:
        parser.exit(2, 'Run as root on the Nitro host for container-network-namespace diagnostics.\n')
    os.umask(0o077)
    if args.audit:
        try:
            return historical_audit(args, Path(__file__).resolve().parent)
        except (OSError, ValueError, KeyError, ImportError) as exc:
            parser.exit(2, f'Historical inspection unavailable: {type(exc).__name__}: {exc}\n')
    args.collector = Path(__file__).resolve().with_name('watch-rpc-timeouts.py')
    helper = Path(__file__).resolve().with_name('check-nitro-rpc-gaps.py')
    if not args.collector.is_file() or not helper.is_file():
        parser.exit(2, 'Existing watch-rpc-timeouts.py and check-nitro-rpc-gaps.py must be beside this file.\n')
    reader = runpy.run_path(str(helper))['bounded_read']
    outcome = watch(args, reader)
    print('Final diagnostic status:', outcome, flush=True)
    return 0 if outcome == 'captured' else 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print('Diagnostic stopped; existing monitors and Nitro remain running.', flush=True)
        raise SystemExit(130)
