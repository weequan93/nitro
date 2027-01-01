#!/usr/bin/env python3
"""Compare range and blockHash log queries for one canonical block; no writes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import time
import urllib.request


VERSION = '2026-11-03.2'
LIMIT = 8 * 1024**2


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Unexpected HTTP redirect')


def rpc(port, timeout, method, params, label):
    identifier = 'nitro-log-path-' + label
    payload = json.dumps({'jsonrpc': '2.0', 'id': identifier, 'method': method, 'params': params}).encode()
    request = urllib.request.Request(f'http://127.0.0.1:{port}', payload,
                                    {'Content-Type': 'application/json', 'User-Agent': 'nitro-log-path-check/1.0'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    start = time.monotonic()
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError('Response exceeded 8 MiB')
        reply = json.loads(data)
        if not isinstance(reply, dict) or reply.get('id') != identifier or reply.get('jsonrpc') != '2.0':
            raise ValueError('Unexpected RPC response identity')
        if 'error' in reply:
            error = reply['error']
            message = re.sub(r'https?://\S+', '[url]', str(error.get('message', 'RPC error')))[:240] if isinstance(error, dict) else 'Malformed RPC error'
            return {'ok': False, 'seconds': time.monotonic() - start, 'error': message}
        if 'result' not in reply:
            raise ValueError('RPC result missing')
        return {'ok': True, 'seconds': time.monotonic() - start, 'value': reply['result']}
    except (OSError, ValueError) as exc:
        return {'ok': False, 'seconds': time.monotonic() - start, 'error': type(exc).__name__ + ': ' + str(exc)[:200]}


def header_number(reply):
    if not reply.get('ok') or not isinstance(reply.get('value'), dict):
        raise ValueError('Block header unavailable')
    number = reply['value'].get('number')
    if not isinstance(number, str) or not re.fullmatch(r'0x[0-9a-fA-F]+', number):
        raise ValueError('Invalid block number')
    return int(number, 16)


def block_hash(reply, block):
    number = header_number(reply)
    value = reply['value']
    result = value.get('hash', '')
    if (not isinstance(result, str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', result)
            or number != block):
        raise ValueError('Invalid block header')
    return result.lower()


def log_summary(reply, expected_hash, block):
    row = {'ok': reply['ok'], 'seconds': round(reply['seconds'], 6)}
    if not reply['ok']:
        return dict(row, error=reply.get('error', 'Query failed'))
    logs = reply.get('value')
    if not isinstance(logs, list) or any(not isinstance(log, dict) or
            not isinstance(log.get('blockHash'), str) or
            log['blockHash'].lower() != expected_hash or
            int(log.get('blockNumber', '-1'), 16) != block for log in logs):
        raise ValueError('Log response does not belong to the requested block')
    digest = hashlib.sha256(json.dumps(logs, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(row, logs=len(logs), result_sha256=digest)


def compare(port, timeout, block, report=None):
    report = report if report is not None else {}
    report.update(utc=utc(), port=port, requested_block=block)
    print('Four read-only RPC requests, one block, no contract execution or raw-log output.', flush=True)
    print('Probe IDs start nitro-log-path-; a timed-out probe may add its own canceled/error entry.', flush=True)
    before = rpc(port, timeout, 'eth_getBlockByNumber',
                 ['latest' if block == 'latest' else hex(block), False], 'header-before')
    if block == 'latest':
        block = header_number(before)
    expected_hash = block_hash(before, block)
    report.update(block=block, block_hash=expected_hash, header_before_seconds=before['seconds'])
    print('Block:', block, 'hash:', expected_hash, flush=True)
    filters = {'range': {'fromBlock': hex(block), 'toBlock': hex(block)},
               'blockHash': {'blockHash': expected_hash}}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {label: pool.submit(rpc, port, timeout, 'eth_getLogs', [criteria], label)
                   for label, criteria in filters.items()}
        results = {}
        for label, future in futures.items():
            reply = future.result()
            try:
                results[label] = log_summary(reply, expected_hash, block)
            except (ValueError, TypeError, KeyError) as exc:
                results[label] = {'ok': False, 'seconds': round(reply['seconds'], 6),
                                  'error': 'Invalid log response: ' + str(exc)[:200]}
    report['results'] = results
    for label, row in results.items():
        print(label + ':', json.dumps(row), flush=True)
    after = rpc(port, timeout, 'eth_getBlockByNumber', [hex(block), False], 'header-after')
    report['header_after_seconds'] = after['seconds']
    if block_hash(after, block) != expected_hash:
        report['state'] = 'canonical_changed'
        print('Canonical block changed during the check; no equivalence verdict.', flush=True)
        return 1
    report['canonical_block_unchanged'] = True
    if all(row['ok'] for row in results.values()):
        equal = results['range']['result_sha256'] == results['blockHash']['result_sha256']
        report.update(state='compared', result_equality=equal)
        print('Canonical block unchanged; result equality:', equal, flush=True)
        print('This is one unfiltered block. A fast result now does not reproduce the intermittent index wait.', flush=True)
        return 0 if equal else 1
    report['state'] = 'query_failed'
    print('At least one query failed; result equivalence remains unverified.', flush=True)
    return 1


def utc():
    return datetime.now(timezone.utc).isoformat()


def save_json(path, value):
    path.write_text(json.dumps(value, indent=2) + '\n')


def disk_context(path, info):
    """Existing sampler context is supplementary, never an assumed pressure trigger."""
    try:
        with path.open('rb') as stream:
            data = stream.read(1024**2 + 1)
        if len(data) > 1024**2:
            raise ValueError('Snapshot exceeds 1 MiB')
        row = json.loads(data)
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(row['utc'].replace('Z', '+00:00'))).total_seconds()
        main = row['nodes']['main']
        identity = main['identity']
        same = (identity.get('pid') == info['pid'] and identity.get('started_utc') == info['started']
                and identity.get('container_id') == info['id'] and identity.get('running') is True)
        return {'utc': row['utc'], 'age_seconds': round(age, 3),
                'fresh_same_instance': same and -2 <= age <= 15,
                'vdb': row.get('host_rates', {}).get('vdb'),
                'compactions': main.get('metrics', {}).get('l2chaindata_compact_inprogress')}
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return {'unavailable': type(exc).__name__ + ': ' + str(exc)[:160]}


def watch(args, helper, reader):
    args.output.mkdir(parents=True, exist_ok=True)
    folder = args.output / ('getlogs-path-check-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                            + '-' + str(os.getpid()))
    folder.mkdir(mode=0o700)
    print('Evidence folder:', folder, flush=True)
    print(f'Waiting up to {args.watch_minutes:g} minutes for main eth_getLogs handlers '
          'observed at SyncLogIndex across snapshots for >=5 seconds; poll every 5 seconds.', flush=True)
    print('One paired RPC comparison at the trigger; selected block resolved then. No CPU profile.', flush=True)
    tracker = helper['Tracker'](5)
    deadline, next_notice, failures, polls = time.monotonic() + args.watch_minutes * 60, 0, 0, 0
    save_json(folder / 'settings.json', {'version': VERSION, 'utc': utc(), 'watch_minutes': args.watch_minutes,
                                        'container': args.container, 'block': args.block, 'timeout': args.timeout})
    while time.monotonic() < deadline:
        started = time.monotonic()
        ready = []
        try:
            info, stacks, size = helper['poll'](args, reader)
            candidates = {key: row for key, row in helper['handlers'](stacks, ('eth_getLogs',)).items()
                          if 'SyncLogIndex(' in row['stack']}
            ready = tracker.observe(info, candidates, time.monotonic(), utc())
            polls += 1
            failures = 0
            status = {'utc': utc(), 'matched_sync_handlers': len(candidates),
                      'persistent_sync_handlers': len(ready), 'read_KiB': round(size / 1024, 1)}
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            tracker.reset()
            failures += 1
            status = {'utc': utc(), 'unavailable': type(exc).__name__ + ': ' + str(exc)[:200]}
        with (folder / 'watch.jsonl').open('a') as stream:
            stream.write(json.dumps(status) + '\n')
        if ready:
            (folder / 'goroutines-trigger.txt').write_text(stacks)
            requests = [{key: value for key, value in row.items() if key not in ('stack', 'first_monotonic')}
                        for row in ready]
            save_json(folder / 'trigger.json', {'utc': utc(), 'identity': info, 'requests': requests})
            report = {'trigger': status, 'identity': info, 'disk_before': disk_context(args.snapshot, info)}
            print('Persistent index wait detected:', json.dumps(status), flush=True)
            print('Disk context:', json.dumps(report['disk_before']), flush=True)
            try:
                # Recheck before issuing probes: a changed process invalidates the trigger.
                if helper['instance'](helper['identity'](args.container)) != helper['instance'](info):
                    raise ValueError('Container changed before comparison')
                code = compare(args.port, args.timeout, args.block, report)
                after, after_stacks, _ = helper['poll'](args, reader)
                (folder / 'goroutines-after.txt').write_text(after_stacks)
                report['sync_stacks_after'] = after_stacks.count('SyncLogIndex(')
                if helper['instance'](after) != helper['instance'](info):
                    raise ValueError('Container changed during comparison; episode verdict unavailable')
                report['same_container_instance'] = True
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                code = 1
                report.update(state='incomplete', error=type(exc).__name__ + ': ' + str(exc)[:200])
                print('Episode check incomplete:', report['error'], flush=True)
            report['disk_after'] = disk_context(args.snapshot, info)
            report['ended_utc'] = utc()
            save_json(folder / 'comparison.json', report)
            print('Saved comparison:', folder / 'comparison.json', flush=True)
            print('This is one sampled episode. If both probes are fast, the wait may have cleared before they ran.', flush=True)
            return code
        if failures >= 3:
            save_json(folder / 'comparison.json', dict(status, state='unavailable', successful_polls=polls))
            print('Three consecutive stack reads failed; no comparison attempted.', flush=True)
            return 1
        if time.monotonic() >= next_notice:
            print('Watching:', json.dumps(status), flush=True)
            next_notice = time.monotonic() + 30
        time.sleep(min(max(0, 5 - (time.monotonic() - started)), max(0, deadline - time.monotonic())))
    save_json(folder / 'comparison.json', {'state': 'not_triggered', 'utc': utc(), 'successful_polls': polls})
    print('Wait ended without a paired comparison; no pressure-performance verdict.', flush=True)
    return 2


def block_argument(value):
    if value == 'latest':
        return value
    try:
        result = int(value, 0)
    except ValueError:
        raise argparse.ArgumentTypeError('Use a positive block number or latest')
    if result <= 0:
        raise argparse.ArgumentTypeError('Require a positive block number')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--block', type=block_argument, required=True, help='Block number (decimal/hex) or latest')
    parser.add_argument('--port', type=int, choices=(4100, 4200), default=4100)
    parser.add_argument('--timeout', type=float, default=5, help='Connection/read timeout seconds per RPC')
    parser.add_argument('--watch-minutes', type=float, default=0,
                        help='Wait for a persistent main SyncLogIndex wait, compare once, exit; at most 240 minutes')
    parser.add_argument('--output', type=Path, default=Path('/data/rpc-timeout-captures'))
    parser.add_argument('--snapshot', type=Path, default=Path('/data/forwarder-lag-captures/latest.json'))
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not 1 <= args.timeout <= 10:
        parser.error('Require finite timeout in 1..10')
    if not math.isfinite(args.watch_minutes) or not 0 <= args.watch_minutes <= 240:
        parser.error('Require watch-minutes in 0..240')
    try:
        if args.watch_minutes:
            if args.port != 4100:
                parser.error('Watch mode observes main and requires port 4100')
            if os.geteuid() != 0:
                parser.exit(2, 'Run watch mode as root on the Nitro host for container-network-namespace reads.\n')
            directory = Path(__file__).resolve().parent
            paths = [directory / name for name in ('capture-slow-nitro-rpc.py', 'check-nitro-rpc-gaps.py')]
            if any(not path.is_file() for path in paths):
                parser.exit(2, 'Existing capture-slow-nitro-rpc.py and check-nitro-rpc-gaps.py must be beside this file.\n')
            helper, base = (runpy.run_path(str(path)) for path in paths)
            args.container = 'main-nitro-1'
            os.umask(0o077)
            return watch(args, helper, base['bounded_read'])
        return compare(args.port, args.timeout, args.block)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print('Comparison unavailable:', str(exc)[:240], flush=True)
        return 1
    except KeyboardInterrupt:
        print('Check interrupted; any recorded evidence remains in the printed folder.', flush=True)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
