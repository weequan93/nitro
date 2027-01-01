#!/usr/bin/env python3
"""Capture RPC/sequence stalls and optionally monitor Pebble and disk health continuously."""
import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import threading
import time

VERSION = '2026-10-29.8'
TRIGGER = re.compile(
    r'context deadline exceeded|context canceled|execution aborted \(timeout'
    r'|took over 5 seconds to sequence a block', re.I)
SUBMITTED = re.compile(r'\bSubmitted transaction\b', re.I)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class SubmissionGap:
    """Keep a gap's recovery time even when it arrives after its report is done."""

    def __init__(self, output, started, last_utc, last_line, threshold, now):
        self.lock = threading.Lock()
        self.started = started
        self.folder = None
        self.journal = output / 'submission-gaps.jsonl'
        self.data = {'gap_id': last_utc, 'state': 'open', 'threshold_seconds': threshold,
                     'last_submission_observed_utc': last_utc,
                     'last_submission_log': last_line, 'detected_utc': utc_now(),
                     'silence_at_detection_seconds': now - started,
                     'capture_status': 'pending'}
        with self.lock:
            self._save('detected', now)
        print(f'Submission gap detected: {now - started:.3f}s without a Submitted transaction log; '
              f'last observed UTC {last_utc}', flush=True)

    def _snapshot(self, now):
        data = dict(self.data)
        data['observed_gap_seconds'] = data.get('final_gap_seconds', now - self.started)
        return data

    def _save(self, event, now):
        data = self._snapshot(now)
        if self.folder is not None:
            # Atomic replacement allows the user to read this while submissions resume.
            target = self.folder / 'submission-gap.json'
            temp = target.with_suffix('.json.part')
            temp.write_text(json.dumps(data, indent=2) + '\n')
            temp.replace(target)
        with self.journal.open('a') as out:
            out.write(json.dumps(dict(data, event=event, event_utc=utc_now())) + '\n')

    def snapshot(self, now=None):
        with self.lock:
            return self._snapshot(time.monotonic() if now is None else now)

    def attach(self, folder):
        with self.lock:
            self.folder = folder
            self.data.update(capture_status='capturing', capture_folder=str(folder))
            self._save('capture_started', time.monotonic())

    def capture_status(self, status):
        with self.lock:
            self.data['capture_status'] = status
            self._save('capture_status', time.monotonic())

    def defer(self, reason):
        with self.lock:
            if self.data.get('deferred_reason') != reason:
                self.data['deferred_reason'] = reason
                self._save('capture_deferred', time.monotonic())

    def finish(self, state, now, next_line=None):
        with self.lock:
            self.data.update(state=state, ended_utc=utc_now(), final_gap_seconds=now - self.started)
            if next_line is not None:
                self.data['next_submission_log'] = next_line
            self._save(state, now)
        if state == 'resumed':
            print(f'Submissions resumed: observed gap {now - self.started:.3f}s; '
                  f'gap_id={self.data["gap_id"]}', flush=True)

    def trigger(self, now):
        data = self.snapshot(now)
        return (f'Submission gap: {data["observed_gap_seconds"]:.3f}s without a Submitted transaction log '
                f'(threshold={data["threshold_seconds"]:g}s; gap_id={data["gap_id"]})\n'
                f'Last submission log: {data["last_submission_log"]}')

    def report(self):
        data = self.snapshot()
        rows = ['Submission-gap timing (elapsed time measured by this watcher):',
                f'  Last submission observed UTC: {data["last_submission_observed_utc"]}',
                f'  Gap detected UTC: {data["detected_utc"]}',
                f'  Silence at detection: {data["silence_at_detection_seconds"]:.3f}s',
                f'  Status at report creation: {data["state"]}',
                f'  Observed gap so far: {data["observed_gap_seconds"]:.3f}s']
        if data['state'] == 'resumed':
            rows += [f'  Submissions resumed UTC: {data["ended_utc"]}',
                     f'  Full observed gap: {data["final_gap_seconds"]:.3f}s',
                     '  Next submission log: ' + data['next_submission_log']]
        elif data['state'] == 'monitoring_interrupted':
            rows.append('  Log monitoring ended before recovery was observed; gap duration is a lower bound.')
        rows += ['  submission-gap.json is updated if recovery arrives after this report.',
                 '  All detected gaps and recoveries: ' + str(self.journal),
                 '  Timing uses log arrival at the watcher; raw Docker timestamps are retained.',
                 '  This assumes your sender keeps running; log silence alone does not prove request arrival.']
        return rows


class SubmissionGapTracker:
    """Arm after a live submission and trigger once per silence interval."""

    def __init__(self, threshold, output):
        self.threshold, self.output = threshold, output
        self.last_seen = None
        self.last_utc = self.last_line = None
        self.gap = None

    def poll(self, now):
        if self.threshold <= 0 or self.last_seen is None or now - self.last_seen < self.threshold:
            return None
        if self.gap is None:
            self.gap = SubmissionGap(self.output, self.last_seen, self.last_utc,
                                     self.last_line, self.threshold, now)
        return self.gap

    def observe(self, line, now):
        if not SUBMITTED.search(line):
            return None
        gap = self.poll(now)
        if gap is not None:
            gap.finish('resumed', now, line)
        if self.threshold > 0 and self.last_seen is None:
            print(f'Submission-gap monitor armed: threshold={self.threshold:g}s; '
                  'waiting for a gap between live submission logs.', flush=True)
        self.last_seen, self.last_utc, self.last_line = now, utc_now(), line
        self.gap = None
        return gap

    def reset(self, now):
        if self.gap is not None:
            self.gap.finish('monitoring_interrupted', now)
        self.last_seen = self.last_utc = self.last_line = self.gap = None


def log_events(proc, interval=0.25):
    """Yield timer ticks even when Docker is silent or has an incomplete log line."""
    pending = b''
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            if not selector.select(interval):
                yield None
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                if pending:
                    yield pending.decode(errors='replace')
                return
            lines = (pending + chunk).split(b'\n')
            pending = lines.pop()
            for line in lines:
                yield line.decode(errors='replace').rstrip('\r')
            yield None  # Check the timer even if unrelated logs never stop.


def block_timing_summary(metrics_text):
    """These histograms contain the last minute; quantiles are not per-block timings."""
    rows = ['Recent block timings (seconds; rolling one-minute distributions):']
    names = {'arb_sequencer_block_creation': 'sequencing total',
             'arb_block_execution': 'block execution',
             'arb_block_writetodb': 'block database write'}
    matched = False
    p99 = {}
    for line in metrics_text.splitlines():
        match = re.fullmatch(r'(\w+)\s*\{quantile="([\d.]+)"\}\s+(\S+)', line.strip())
        if match and match[1] in names and match[2] in ('0.5', '0.99', '0.9999'):
            try:
                seconds = float(match[3]) / 1e9
                if not math.isfinite(seconds) or seconds < 0:
                    continue
                rows.append(f'  {names[match[1]]}: p{float(match[2]) * 100:g}={seconds:.6f}s')
                if match[2] == '0.99':
                    p99[match[1]] = seconds
                matched = True
            except ValueError:
                pass
        elif re.fullmatch(r'arb_sequencer_(queue_length|backlog)\s+\S+', line.strip()):
            rows.append('  ' + line.strip())
    if not matched:
        rows.append('  Timing metrics unavailable; inspect metrics.prom or its error file.')
    execution = p99.get('arb_block_execution')
    writes = p99.get('arb_block_writetodb')
    if execution is not None and writes is not None:
        if execution >= 1:
            rows.append('  Assessment: execution p99 >=1s; investigate contract execution and state reads.')
        if writes >= 1:
            rows.append('  Assessment: database-write p99 >=1s; investigate commits, compaction and storage latency.')
        if execution < 1 and writes < 1:
            rows.append('  Assessment: no >=1s execution/write p99 in this window; rare stalls can still occur.')
    rows += ['  Quantiles may describe different blocks; do not subtract them.',
             '  Slow execution suggests transaction/state work; slow writes suggest database work.',
             '  Sequencing also includes locks and consensus-message storage, outside these two timers.']
    return rows


def run(folder, name, command, timeout=20):
    try:
        with (folder / name).open('wb') as out:
            result = subprocess.run(command, stdout=out, stderr=subprocess.STDOUT, timeout=timeout)
        return name, result.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        with (folder / name).open('ab') as out:
            out.write(('\nCAPTURE ERROR: ' + str(exc) + '\n').encode())
        return name, -1


def parse_metrics(text):
    """Read scalar samples and quantiles; absent/nonfinite values stay absent."""
    values = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([a-zA-Z_:][\w:]*)(\s*\{[^}]*\})?\s+(\S+)(?:\s+\d+)?', line.strip())
        if match:
            try:
                value = float(match[3])
                if math.isfinite(value):
                    values[match[1] + (match[2] or '').strip()] = value
            except ValueError:
                pass
    return values


def read_host_counters(device):
    """Linux diskstats sectors are 512 bytes, regardless of physical sector size."""
    host = {}
    errors = []
    try:
        cpu = [int(n) for n in Path('/proc/stat').read_text().splitlines()[0].split()[1:]]
        host['cpu_total'] = sum(cpu[:8])  # Guest time is already included in user/nice.
        host['cpu_iowait'] = cpu[4]
    except (OSError, ValueError, IndexError) as exc:
        errors.append('CPU counters: ' + str(exc))
    try:
        fields = next(line.split() for line in Path('/proc/diskstats').read_text().splitlines()
                      if line.split()[2] == device)
        host['disk'] = dict(zip(('reads', 'read_sectors', 'read_ms', 'writes', 'write_sectors',
                                 'write_ms', 'busy_ms', 'weighted_ms'),
                                (int(fields[i]) for i in (3, 5, 6, 7, 9, 10, 12, 13))))
    except (OSError, ValueError, IndexError, StopIteration) as exc:
        errors.append(f'Device {device} counters unavailable: {exc}')
    try:
        host['io_psi_avg10'] = {
            fields[0]: float(fields[1].split('=')[1])
            for fields in (line.split() for line in Path('/proc/pressure/io').read_text().splitlines())}
    except (OSError, ValueError, IndexError) as exc:
        errors.append('I/O pressure: ' + str(exc))
    host['errors'] = errors
    return host


def host_rates(previous, current, elapsed):
    rates = {'io_psi_avg10': current.get('io_psi_avg10')}
    if previous is None or elapsed <= 0:
        return rates
    total = current.get('cpu_total', 0) - previous.get('cpu_total', 0)
    wait = current.get('cpu_iowait', 0) - previous.get('cpu_iowait', 0)
    if 'cpu_total' in current and 'cpu_total' in previous and total > 0 and 0 <= wait <= total:
        rates['cpu_iowait_percent'] = 100 * wait / total
    if 'disk' in previous and 'disk' in current:
        delta = {key: current['disk'][key] - previous['disk'][key] for key in current['disk']}
        if all(n >= 0 for n in delta.values()):
            rates.update(read_MB_s=delta['read_sectors'] * 512 / elapsed / 1e6,
                         write_MB_s=delta['write_sectors'] * 512 / elapsed / 1e6,
                         read_await_ms=delta['read_ms'] / delta['reads'] if delta['reads'] else None,
                         write_await_ms=delta['write_ms'] / delta['writes'] if delta['writes'] else None,
                         avg_queue=delta['weighted_ms'] / elapsed / 1000,
                         busy_percent=delta['busy_ms'] / elapsed / 10)
    return rates


class PebbleMonitor:
    """Lightweight time series independent of expensive diagnostic captures."""

    def __init__(self, args):
        self.args = args
        self.folder = args.output / 'monitor'
        self.folder.mkdir(exist_ok=True)
        self.previous = None
        self.debt = deque()
        self.last_notice = float('-inf')
        self.alerts = set()

    def sample(self):
        pid = None
        instance = None
        error = None
        values = {}
        try:
            # Refresh on every sample so a container restart cannot leave us in an old namespace.
            result = subprocess.run(['docker', 'inspect', '-f', '{{.State.Pid}} {{.State.StartedAt}}',
                                     self.args.container], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, timeout=5, check=True)
            fields = result.stdout.decode().strip().split()
            pid, instance = int(fields[0]), ' '.join(fields)
            if pid <= 0:
                raise ValueError('Container is not running')
            status = fetch(self.folder, 'metrics-latest.prom',
                           self.args.metrics.rstrip('/') + '/debug/metrics/prometheus',
                           5, pid if self.args.container_netns else None)
            if status[1] != 0:
                raise ValueError('Metrics fetch failed; see metrics-latest.prom.error.txt')
            (self.folder / 'metrics-latest.prom.error.txt').unlink(missing_ok=True)
            values = parse_metrics((self.folder / 'metrics-latest.prom').read_text())
            if 'l2chaindata_compact_debt' not in values:
                raise ValueError('l2chaindata_compact_debt missing; check database backend/metrics')
        except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
            error = str(exc)
        now = time.monotonic()
        self.record(values, read_host_counters(self.args.monitor_disk), now, instance, error)

    def record(self, values, host, now, instance, error=None):
        previous = self.previous
        elapsed = now - previous['time'] if previous else 0
        metrics = {key: value for key, value in values.items()
                   if re.match(r'l2chaindata_(compact_|stall_count_|disk_write$|tables_level0_sublevels$|cache_block_(hit|miss)$)', key)
                   or re.match(r'arb_(block_execution|block_writetodb|sequencer_)', key)}
        record = {'utc': utc_now(), 'container_instance': instance, 'metrics_error': error,
                  'expected_settings': {'max_concurrent_compactions': self.args.expected_compactions,
                                        'compaction_debt_concurrency_bytes': self.args.expected_debt_concurrency,
                                        'source': 'operator-provided; not verified from live configuration'},
                  'device': self.args.monitor_disk, 'metrics': metrics,
                  'host': host_rates(previous['host'] if previous else None, host, elapsed),
                  'host_errors': host.get('errors', []), 'interval_seconds': elapsed or None,
                  'rates': {}, 'counter_resets': []}
        same = previous and instance is not None and instance == previous['instance']
        if not same or error or (previous and previous['error']):
            self.debt.clear()
        if same and not error and not previous['error'] and elapsed > 0:
            for key, value in metrics.items():
                if key in previous['metrics'] and re.match(
                        r'l2chaindata_(compact_(input|output|writedelay_(counter|duration))|disk_write|stall_count_\w+|cache_block_(hit|miss))$', key):
                    delta = value - previous['metrics'][key]
                    if delta < 0:
                        record['counter_resets'].append(key)
                    else:
                        record['rates'][key] = {'delta': delta, 'per_second': delta / elapsed}
        debt = metrics.get('l2chaindata_compact_debt') if not error else None
        if debt is not None:
            self.debt.append((now, debt))
            # Retain the last sample at/before five minutes ago for a full window.
            while len(self.debt) > 1 and self.debt[1][0] <= now - 300:
                self.debt.popleft()
            span = now - self.debt[0][0]
            record['debt_trend'] = {'window_seconds': span, 'delta_bytes': debt - self.debt[0][1],
                                    'bytes_per_second': (debt - self.debt[0][1]) / span if span else None}
        alerts = set()
        if error:
            alerts.add('metrics unavailable: ' + error)
        if host.get('errors'):
            alerts.add('some host counters unavailable; see latest.txt')
        active = metrics.get('l2chaindata_compact_inprogress') if not error else None
        if active is not None and active > self.args.expected_compactions:
            alerts.add(f'active compactions exceed expected cap {self.args.expected_compactions}; verify effective config')
        stalls = sum(value['delta'] for key, value in record['rates'].items()
                     if key == 'l2chaindata_compact_writedelay_counter')
        # Reason gauges can appear for the first time when the first stall happens.
        if same and not error and not previous['error']:
            stalls += sum(max(0, value - previous['metrics'].get(key, 0)) for key, value in metrics.items()
                          if key.startswith('l2chaindata_stall_count_'))
        if stalls:
            alerts.add('new write stalls observed (counts can overlap)')
        trend = record.get('debt_trend', {})
        if trend.get('window_seconds', 0) >= 300 and trend.get('delta_bytes', 0) >= 1e9:
            alerts.add('compaction debt grew at least 1 GB over the five-minute window')
        record['alerts'] = sorted(alerts)
        summary = self.summary(record)
        self._replace('latest.json', json.dumps(record, indent=2) + '\n')
        self._replace('latest.txt', summary + '\n')
        with (self.folder / ('samples-' + record['utc'][:10] + '.jsonl')).open('a') as out:
            out.write(json.dumps(record) + '\n')
        new_alerts = alerts - self.alerts
        for alert in sorted(new_alerts):
            print('MONITOR ALERT: ' + alert, flush=True)
        if self.alerts and not alerts:
            print('MONITOR: previous alerts cleared.', flush=True)
        if now - self.last_notice >= 60 or new_alerts:
            print(summary, flush=True)
            self.last_notice = now
        self.alerts = alerts
        self.previous = {'time': now, 'instance': instance, 'host': host, 'metrics': metrics, 'error': error}
        return record

    def _replace(self, name, text):
        target = self.folder / name
        partial = target.with_suffix(target.suffix + '.part')
        partial.write_text(text)
        partial.replace(target)

    def summary(self, record):
        def fmt(value, divisor=1, suffix=''):
            return 'unavailable' if value is None else f'{value / divisor:.3f}{suffix}'

        metrics, rates, host = record['metrics'], record['rates'], record['host']
        rows = [f'Pebble monitor UTC {record["utc"]}',
                f'  Expected config: max-compactions={self.args.expected_compactions}; '
                f'debt-concurrency={self.args.expected_debt_concurrency} bytes '
                f'({self.args.expected_debt_concurrency / 2**30:.2f} GiB); operator-provided, not live-verified.']
        if record['metrics_error']:
            rows.append('  METRICS UNAVAILABLE: ' + record['metrics_error'])
        else:
            rows += ['  L2 debt=' + fmt(metrics.get('l2chaindata_compact_debt'), 2**30, ' GiB') +
                     '; active compactions=' + fmt(metrics.get('l2chaindata_compact_inprogress')) +
                     '; L0 sublevels=' + fmt(metrics.get('l2chaindata_tables_level0_sublevels'))]
        trend = record.get('debt_trend', {})
        rows.append('  Debt trend: ' + fmt(trend.get('delta_bytes'), 2**30, ' GiB') +
                    ' over ' + fmt(trend.get('window_seconds'), 1, 's') +
                    ' (five-minute target; clears on restart/fetch failure).')
        for key, label in (('compact_input', 'compaction input'), ('compact_output', 'compaction output'),
                           ('disk_write', 'DB writes')):
            rows.append('  ' + label + ': ' + fmt(rates.get('l2chaindata_' + key, {}).get('per_second'), 1e6, ' MB/s'))
        stall_count = rates.get('l2chaindata_compact_writedelay_counter', {}).get('delta')
        stall_ns = rates.get('l2chaindata_compact_writedelay_duration', {}).get('delta')
        rows += ['  Write-stall delta: ' + fmt(stall_count) + '; duration=' + fmt(stall_ns, 1e9, 's'),
                 f'  {self.args.monitor_disk}: read=' + fmt(host.get('read_MB_s'), 1, ' MB/s') +
                 '; write=' + fmt(host.get('write_MB_s'), 1, ' MB/s') +
                 '; read await=' + fmt(host.get('read_await_ms'), 1, 'ms') +
                 '; write await=' + fmt(host.get('write_await_ms'), 1, 'ms'),
                 '  Average disk queue=' + fmt(host.get('avg_queue')) +
                 '; host CPU iowait=' + fmt(host.get('cpu_iowait_percent'), 1, '%')]
        for name, label in (('arb_block_execution', 'execution'), ('arb_block_writetodb', 'DB write'),
                            ('arb_sequencer_block_creation', 'sequencing')):
            rows.append('  Rolling p99 ' + label + ': ' + fmt(metrics.get(name + '{quantile="0.99"}')
                        if not record['metrics_error'] else None, 1e9, 's'))
        rows += ['  Alert: ' + alert for alert in record['alerts']]
        rows += ['  Host counters: ' + error for error in record['host_errors']]
        rows.append('  Debt-concurrency is a scheduling threshold, not a debt limit. Unfinished block stalls may not appear in p99.')
        return '\n'.join(rows)

    def run(self, stop):
        while not stop.is_set():
            try:
                self.sample()
            except Exception as exc:
                # Record unexpected failures visibly; never silently lose the sampler thread.
                text = f'MONITOR ERROR UTC {utc_now()}: {exc}\n'
                print(text, flush=True)
                self._replace('latest.txt', text)
            if stop.wait(self.args.monitor_interval):
                return


def capture(args, trigger, submission_gap=None):
    # Coordinate manual captures and watchers sharing an output directory.
    # Hold the lock until every profile and report has finished.
    with (args.output / '.capture.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Capture skipped: another capture is active in ' + str(args.output), flush=True)
            if submission_gap is not None:
                submission_gap.capture_status('skipped: another capture holds the output lock')
            return
        try:
            folder = capture_locked(args, trigger, submission_gap)
            if submission_gap is not None:
                submission_gap.capture_status('completed')
            return folder
        except Exception:
            if submission_gap is not None:
                submission_gap.capture_status('failed')
            raise


def fetch(folder, name, url, timeout, netns_pid=None, payload=None):
    """Preserve HTTP errors separately so failed responses cannot be profiles."""
    partial = folder / (name + '.part')
    code = -1
    details = ''
    try:
        command = ['curl', '-sS', '--connect-timeout', '3', '--max-time', str(timeout),
                   '--output', str(partial), '--write-out', '%{http_code}', url]
        if netns_pid is not None:
            if netns_pid <= 0:
                raise ValueError('Container network namespace unavailable; see network-namespace.error.txt')
            command = ['nsenter', '-t', str(netns_pid), '-n'] + command
        if payload is not None:
            command += ['-H', 'Content-Type: application/json', '--data', json.dumps(payload)]
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout + 2)
        http_code = result.stdout.decode(errors='replace').strip()
        details = f'URL: {url}\nHTTP: {http_code}\nCurl exit: {result.returncode}\n'
        details += result.stderr.decode(errors='replace')
        if result.returncode == 0 and http_code == '200' and partial.stat().st_size:
            partial.replace(folder / name)
            (folder / (name + '.http.txt')).write_text(details)
            return name, 0
        code = result.returncode or int(http_code or '0') or -1
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        details += f'CAPTURE ERROR: {exc}\n'
    if partial.exists():
        details += '\nResponse body:\n' + partial.read_text(errors='replace')
        partial.unlink()
    (folder / (name + '.error.txt')).write_text(details)
    return name, code


def block_summary(document, trigger, max_txs):
    if not isinstance(document, dict):
        raise ValueError('Unexpected block RPC response')
    block = document.get('result')
    if 'error' in document:
        raise ValueError('Block RPC error: ' + str(document['error']))
    if not isinstance(block, dict):
        raise ValueError('Block RPC returned no block')
    rows = ['Block details (' + ('from sequencing warning' if re.search(r'\bl2Block=\d[\d,]*', trigger)
                                 else 'latest at capture; may differ from the slow block') + '):',
            f"  Block {int(block['number'], 16)}; total block gas used {int(block['gasUsed'], 16):,}"]
    user_txs = [tx for tx in block.get('transactions', [])
                if isinstance(tx, dict) and tx.get('type') != '0x6a']
    rows.append(f'  Transactions excluding Arbitrum internal type 0x6a: {len(user_txs)}')
    for tx in user_txs[:max_txs]:
        data = bytes.fromhex(tx.get('input', '0x')[2:])
        rows += [f"  Tx {tx['hash']}",
                 f"    to={tx.get('to')} selector=0x{data[:4].hex()} calldata_bytes={len(data)} gas_limit={int(tx['gas'], 16):,}"]
        # Known calldata layout seen in this incident. This is structural
        # inference, not a substitute for decoding with the contract's ABI.
        body = data[4:]
        if data[:4].hex() == '71044186' and len(body) >= 256:
            offset = int.from_bytes(body[:32], 'big')
            next_offset = int.from_bytes(body[128:160], 'big')
            count = int.from_bytes(body[224:256], 'big')
            if offset == 224 and 0 < count <= 4096 and next_offset <= len(body) and next_offset == offset + 32 + count * 128:
                rows.append(f'    first_array_entries={count} (inferred layout; verify against contract ABI)')
    if len(user_txs) > max_txs:
        rows.append(f'  Showing first {max_txs} transactions; full response saved in block.json.')
    rows.append('  Block gas is not per-transaction gas. RPC lookup used eth_getBlockByNumber only.')
    return rows


def capture_block(args, folder, trigger, netns_pid):
    match = re.search(r'\bl2Block=(\d[\d,]*)', trigger)
    target = hex(int(match[1].replace(',', ''))) if match else 'latest'
    payload = {'jsonrpc': '2.0', 'id': 1, 'method': 'eth_getBlockByNumber', 'params': [target, True]}
    status = fetch(folder, 'block.json', args.rpc, 5, netns_pid, payload)
    if status[1] != 0:
        return status
    try:
        document = json.loads((folder / 'block.json').read_text())
        rows = block_summary(document, trigger, args.max_block_txs)
        (folder / 'block-summary.txt').write_text('\n'.join(rows) + '\n')
        return status
    except (ValueError, KeyError, TypeError) as exc:
        (folder / 'block.json.error.txt').write_text(str(exc) + '\n')
        return 'block.json', -1


def cpu_summary(folder, helper):
    try:
        spec = importlib.util.spec_from_file_location('cpu_pprof_summary', helper)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        data = (folder / 'cpu.pprof').read_bytes()
        rows = ['Sampled CPU by call stack (groups can overlap; CPU does not measure disk/lock wait):']
        for label, focus in (('sequencing', 'SequenceTransactions'),
                             ('state reconstruction', 'StateAtBlock'),
                             ('log indexing', 'filtermaps')):
            result = module.summarize(data, focus)
            total = result['total_cpu_ns']
            percent = result['focus_cpu_ns'] / total * 100 if total else 0
            rows.append(f"  {label}: {result['focus_cpu_ns'] / 1e9:.3f} CPU seconds ({percent:.2f}% of sampled CPU)")
        (folder / 'cpu-focus.txt').write_text('\n'.join(rows) + '\n')
        return 'cpu-focus.txt', 0
    except Exception as exc:
        (folder / 'cpu-focus.txt.error.txt').write_text(str(exc) + '\n')
        return 'cpu-focus.txt', -1


def capture_locked(args, trigger, submission_gap=None):
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    folder = args.output / stamp
    folder.mkdir(parents=True)
    (folder / 'trigger.txt').write_text(trigger + '\n')
    monitor_snapshot = args.output / 'monitor' / 'latest.json'
    if monitor_snapshot.exists():
        # The sampler replaces this atomically; its UTC timestamp can precede the trigger.
        (folder / 'monitor-before-trigger.json').write_bytes(monitor_snapshot.read_bytes())
    if submission_gap is not None:
        submission_gap.attach(folder)
    base = args.pprof.rstrip('/')
    statuses = []
    netns_pid = None
    if args.container_netns:
        try:
            result = subprocess.run(['docker', 'inspect', '-f', '{{.State.Pid}}', args.container],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, check=True)
            netns_pid = int(result.stdout.strip())
            if netns_pid <= 0:
                raise ValueError('Container is not running')
            (folder / 'network-namespace.txt').write_text(f'Container PID at capture: {netns_pid}\n')
            statuses.append(('network-namespace', 0))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            netns_pid = 0  # Do not accidentally query the host's listeners.
            (folder / 'network-namespace.error.txt').write_text(str(exc) + '\n')
            statuses.append(('network-namespace', -1))
    jobs = [
        ('iostat.txt', ['iostat', '-xz', '1', '10'], 15),
        ('vmstat.txt', ['vmstat', '1', '10'], 15),
        ('pidstat.txt', ['pidstat', '-d', '-C', 'nitro|pathdb', '1', '10'], 15),
        ('memory.txt', ['free', '-h'], 5),
        ('pressure.txt', ['sh', '-c', 'for f in /proc/pressure/*; do echo "$f"; cat "$f"; done'], 5),
        ('docker-stats.txt', ['docker', 'stats', '--no-stream', args.container], 15),
        ('processes.txt', ['docker', 'top', args.container, '-eo', 'pid,comm'], 5),
        ('logs-before.txt', ['docker', 'logs', '--timestamps', '--since', '2m', '--tail', '3000', args.container], 15),
    ]
    print('Capturing:', folder, flush=True)
    with ThreadPoolExecutor(max_workers=len(jobs) + 4) as pool:
        futures = [pool.submit(fetch, folder, 'goroutines-before.txt', base + '/debug/pprof/goroutine?debug=2', 10, netns_pid),
                   pool.submit(fetch, folder, 'cpu.pprof', base + '/debug/pprof/profile?seconds=' + str(args.seconds), args.seconds + 10, netns_pid),
                   pool.submit(fetch, folder, 'metrics.prom', args.metrics.rstrip('/') + '/debug/metrics/prometheus', 5, netns_pid)]
        if args.rpc:
            futures.append(pool.submit(capture_block, args, folder, trigger, netns_pid))
        futures.extend(pool.submit(run, folder, *job) for job in jobs)
        statuses.extend(f.result() for f in futures)
    statuses.append(fetch(folder, 'goroutines-after.txt', base + '/debug/pprof/goroutine?debug=2', 10, netns_pid))
    statuses.append(run(folder, 'logs-after.txt', ['docker', 'logs', '--timestamps', '--since', '2m', '--tail', '3000', args.container], 15))
    helper = Path(__file__).with_name('summarize-cpu-pprof.py')
    if dict(statuses).get('cpu.pprof') == 0 and helper.exists():
        statuses.append(run(folder, 'cpu-analysis.txt', [sys.executable, str(helper), str(folder / 'cpu.pprof'), '--focus', 'SequenceTransactions', '--top', '15']))
        statuses.append(cpu_summary(folder, helper))
    elif dict(statuses).get('cpu.pprof') == 0:
        (folder / 'cpu-focus.txt.error.txt').write_text(f'Missing CPU analyzer: {helper}\n')
        statuses.append(('cpu-focus.txt', -1))
    report = ['RPC/sequencer capture (UTC): ' + stamp, 'Collector version: ' + VERSION,
              '', 'Trigger: ' + trigger, '', 'Capture results (0 = success):']
    report.extend(f'  {name}: {code}' for name, code in statuses)
    for name, code in statuses:
        error_file = folder / (name + '.error.txt')
        if code != 0 and error_file.exists():
            report += ['', name + ' error:', error_file.read_text(errors='replace')[:2000]]
    if submission_gap is not None:
        report += [''] + submission_gap.report()
    if dict(statuses).get('metrics.prom') == 0:
        report += [''] + block_timing_summary((folder / 'metrics.prom').read_text(errors='replace'))
    for name in ('block-summary.txt', 'cpu-focus.txt'):
        if (folder / name).exists():
            report += ['', (folder / name).read_text(errors='replace').rstrip()]
    report += ['', 'Goroutine stack matches (overlapping categories; presence is not proof of cause):']
    groups = {'log indexing': r'filtermaps', 'database/compaction': r'pebble|leveldb|compaction',
              'state/trie': r'triedb|StateAt|stateAt|reexec', 'RPC/log queries': r'ethapi|eth/filters',
              'sequencer/forwarding': r'PublishTransaction|sequencer|forwarder'}
    for filename in ('goroutines-before.txt', 'goroutines-after.txt'):
        report.append(filename + ':')
        if dict(statuses).get(filename) != 0:
            report.append('  Unavailable: capture failed (see error above).')
            continue
        stacks = [s for s in re.split(r'\n\s*\n', (folder / filename).read_text(errors='replace'))
                  if re.match(r'^goroutine \d+ \[', s)]
        if not stacks:
            report.append('  Unavailable: response contains no goroutine stacks.')
            continue
        for label, pattern in groups.items():
            report.append(f'  {label}: {sum(bool(re.search(pattern, s, re.I)) for s in stacks)} stacks')
        states = Counter(re.findall(r'^goroutine \d+ \[([^]]+)\]', '\n'.join(stacks), re.M))
        report.append('  States: ' + str(states.most_common(10)))
    report += ['', 'Interpret alongside iostat, pressure and CPU analysis. CPU profiles do not measure I/O wait.',
               'Profiles start at the trigger (after the silence threshold for gaps); earlier stalls can be missed and recovery included.',
               'Repeated functions in both stack dumps merit inspection; idle workers also appear.',
               'No heap dump or forced GC was requested. Missing tools/endpoints are recorded above.']
    (folder / 'report.txt').write_text('\n'.join(report) + '\n')
    print('\n'.join(report), flush=True)
    return folder


def watch(args):
    count, last = 0, float('-inf')
    limit_announced = False
    capture_triggers = getattr(args, 'capture_triggers', 'all')
    tracker = SubmissionGapTracker(args.submission_gap_seconds, args.output)
    keep_monitoring = getattr(args, 'keep_monitoring_after_limit', False)
    # Drain logs and check the gap timer while a worker captures diagnostics.
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = None

        def schedule(trigger, now, gap=None):
            nonlocal active, count, last
            if gap is not None and gap.snapshot(now)['capture_status'] != 'pending':
                return
            reason = ('another capture is in progress' if active is not None else
                      'capture limit reached' if count >= args.max_captures else
                      f'capture cooldown ({args.cooldown:g}s)' if now - last < args.cooldown else None)
            if reason is not None:
                if gap is not None:
                    gap.defer(reason)
                    if gap.snapshot(now)['state'] != 'open':
                        gap.capture_status('not captured: ' + reason)
                return
            if gap is not None:
                gap.capture_status('scheduled')
            last = now
            count += 1
            active = pool.submit(capture, args, trigger, gap)

        while count < args.max_captures or keep_monitoring:
            proc = subprocess.Popen(['docker', 'logs', '--follow', '--timestamps', '--since', '0s',
                                     '--tail', '0', args.container],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                print(f'Collector {VERSION}: watching {args.container} for RPC timeouts and slow sequencing...', flush=True)
                if capture_triggers == 'submission-gaps':
                    print('Diagnostic captures: submission gaps only; RPC warning logs do not start profiles or consume the capture budget.', flush=True)
                if args.submission_gap_seconds > 0:
                    print(f'Submission gaps enabled: {args.submission_gap_seconds:g}s; '
                          f'capture cooldown={args.cooldown:g}s; arming after the first live submission.', flush=True)
                for line in log_events(proc):
                    now = time.monotonic()
                    if active is not None and active.done():
                        active.result()
                        active = None
                    if count >= args.max_captures and active is None:
                        if not keep_monitoring:
                            break
                        if not limit_announced:
                            print(f'Capture limit reached ({args.max_captures}); metrics and submission-gap logging continue; '
                                  'no further diagnostic profiles this run.', flush=True)
                            limit_announced = True
                    observed_gap = tracker.observe(line, now) if line is not None else None
                    gap = observed_gap or tracker.poll(now)
                    if gap is not None:
                        schedule(gap.trigger(now), now, gap)
                    if capture_triggers == 'all' and line is not None and TRIGGER.search(line):
                        schedule(line.rstrip(), now)
            finally:
                tracker.reset(time.monotonic())
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
            if count < args.max_captures or keep_monitoring:
                time.sleep(5)
        if active:
            active.result()
    print(f'Capture limit reached ({args.max_captures}); watcher stopped.', flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--version', action='version', version='%(prog)s ' + VERSION)
    p.add_argument('--container', default='main-nitro-1')
    p.add_argument('--pprof', required=True, help='Reachable pprof base URL, e.g. http://127.0.0.1:6071')
    p.add_argument('--metrics', default='http://127.0.0.1:6070', help='Metrics base URL')
    p.add_argument('--rpc', help='Optional local HTTP RPC URL for one read-only block lookup per capture')
    p.add_argument('--container-netns', action='store_true', help='Enter the container network namespace for HTTP captures; requires nsenter/root and refreshes the PID each capture')
    p.add_argument('--max-block-txs', type=int, default=8, help='Maximum transaction details printed per block')
    p.add_argument('--output', type=Path, default=Path('/data/rpc-timeout-captures'))
    p.add_argument('--seconds', type=int, default=15, help='CPU sampling duration')
    p.add_argument('--submission-gap-seconds', type=float, default=5, help='Capture after this many seconds without a Submitted transaction log; arm after the first live submission; 0 disables')
    p.add_argument('--capture-triggers', choices=('all', 'submission-gaps'), default='all', help='Automatic diagnostic triggers: all includes RPC/sequencing warnings; submission-gaps reserves profiles and the cooldown for submission gaps; continuous metrics are independent')
    p.add_argument('--cooldown', type=int, default=300, help='Minimum seconds between capture starts; all detected gaps are journaled during cooldown')
    p.add_argument('--max-captures', type=int, default=10, help='Diagnostic capture limit per run; exits unless --keep-monitoring-after-limit is set; never deletes bundles')
    p.add_argument('--capture-now', action='store_true', help='Take one immediate capture and exit')
    p.add_argument('--keep-monitoring-after-limit', action='store_true', help='Continue lightweight monitoring and gap logs after the diagnostic capture limit')
    p.add_argument('--monitor-interval', type=float, default=0, help='Continuous Pebble metrics sampling interval in seconds (>=5); 0 disables')
    p.add_argument('--monitor-disk', default='vdb', help='Linux diskstats device holding the main database')
    p.add_argument('--expected-compactions', type=int, default=2, help='Operator-provided expected compaction cap; does not change Nitro config')
    p.add_argument('--expected-debt-concurrency', type=int, default=16359738368, help='Operator-provided debt concurrency threshold in bytes; does not change Nitro config')
    args = p.parse_args()
    if args.seconds < 1 or args.seconds > 60 or args.cooldown < 60 or args.max_captures < 1 or args.max_block_txs < 1:
        p.error('seconds must be 1..60, cooldown >=60, max-captures/max-block-txs >=1')
    if not math.isfinite(args.submission_gap_seconds) or args.submission_gap_seconds < 0:
        p.error('submission-gap-seconds must be finite and >=0')
    if args.capture_triggers == 'submission-gaps' and args.submission_gap_seconds == 0:
        p.error('submission-gaps capture mode requires submission-gap-seconds >0')
    if not math.isfinite(args.monitor_interval) or (args.monitor_interval != 0 and args.monitor_interval < 5):
        p.error('monitor-interval must be 0 or finite and >=5')
    if args.expected_compactions < 1 or args.expected_debt_concurrency < 1:
        p.error('expected-compactions and expected-debt-concurrency must be >=1')
    os.umask(0o077)
    args.output.mkdir(parents=True, exist_ok=True)
    if args.capture_now:
        capture(args, 'Manual capture')
    else:
        stop = threading.Event()
        sampler = None
        if args.monitor_interval:
            monitor = PebbleMonitor(args)
            sampler = threading.Thread(target=monitor.run, args=(stop,), daemon=True, name='pebble-monitor')
            sampler.start()
            print(f'Continuous monitor enabled: every {args.monitor_interval:g}s; device={args.monitor_disk}; '
                  f'status={monitor.folder / "latest.txt"}', flush=True)
        try:
            watch(args)
        finally:
            stop.set()
            if sampler is not None:
                sampler.join(timeout=15)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        main()
    except KeyboardInterrupt:
        pass
