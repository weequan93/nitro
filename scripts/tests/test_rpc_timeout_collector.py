"""Regression checks for error preservation, event context and namespace handling."""
import contextlib
from concurrent.futures import Future
import fcntl
import gzip
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCRIPTS = Path(__file__).resolve().parents[1]
collector = load('rpc_timeout_collector', SCRIPTS / 'watch-rpc-timeouts.py')
cpu_fixture = load('cpu_fixture', Path(__file__).with_name('test_cpu_pprof_summary.py'))
METRICS = '''arb_block_execution {quantile="0.5"} 14665877.5
arb_block_execution {quantile="0.99"} 2.228e9
arb_block_writetodb {quantile="0.99"} 1.971e7
arb_sequencer_block_creation {quantile="0.99"} 2.238e9
arb_sequencer_queue_length 3
'''


def transaction(count=50):
    signature_offset = 224 + 32 + count * 128
    body = bytearray(signature_offset + 288)
    body[:32] = (224).to_bytes(32, 'big')
    body[128:160] = signature_offset.to_bytes(32, 'big')
    body[160:192] = (signature_offset + 96).to_bytes(32, 'big')
    body[192:224] = (signature_offset + 192).to_bytes(32, 'big')
    body[224:256] = count.to_bytes(32, 'big')
    for offset in (signature_offset, signature_offset + 96, signature_offset + 192):
        body[offset:offset + 32] = (2).to_bytes(32, 'big')
    return {'hash': '0x' + 'a' * 64, 'type': '0x2', 'to': '0x123',
            'gas': hex(60_000_000), 'input': '0x71044186' + body.hex()}


def block_document():
    return {'result': {'number': hex(174_566_773), 'gasUsed': hex(7_161_868),
                       'transactions': [{'type': '0x6a'}, transaction()]}}


class CollectorTests(unittest.TestCase):
    def test_gap_arms_after_submission_and_ignores_other_logs(self):
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            tracker = collector.SubmissionGapTracker(5, Path(temp))
            self.assertIsNone(tracker.poll(1000))
            tracker.observe('INFO validated execution', 1000)
            self.assertIsNone(tracker.poll(2000))
            tracker.observe('2026-10-29T10:00:00Z INFO Submitted transaction hash=0xabc', 2000)
            tracker.observe('INFO validated execution', 2004)
            self.assertIsNone(tracker.poll(2004.999))
            gap = tracker.poll(2005)
            self.assertIsNotNone(gap)
            self.assertEqual(gap.snapshot(2005)['observed_gap_seconds'], 5)
            self.assertIn('hash=0xabc', gap.trigger(2005))
            self.assertIs(tracker.poll(2100), gap)
            records = [json.loads(line) for line in (Path(temp) / 'submission-gaps.jsonl').read_text().splitlines()]
            self.assertEqual([record['event'] for record in records], ['detected'])

    def test_resume_updates_capture_metadata_after_report_and_rearms(self):
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            output = Path(temp)
            tracker = collector.SubmissionGapTracker(5, output)
            tracker.observe('Submitted transaction hash=0xfirst', 100)
            gap = tracker.poll(105)
            folder = output / 'capture'
            folder.mkdir()
            gap.attach(folder)
            gap.capture_status('completed')
            self.assertIn('Status at report creation: open', '\n'.join(gap.report()))
            resumed = tracker.observe('Submitted transaction hash=0xnext', 112.5)
            self.assertIs(resumed, gap)
            data = json.loads((folder / 'submission-gap.json').read_text())
            self.assertEqual(data['state'], 'resumed')
            self.assertEqual(data['final_gap_seconds'], 12.5)
            self.assertEqual(data['capture_status'], 'completed')
            self.assertIn('hash=0xnext', data['next_submission_log'])
            self.assertIn('Full observed gap: 12.500s', '\n'.join(gap.report()))
            self.assertIsNone(tracker.poll(117.499))
            self.assertIsNot(tracker.poll(117.5), gap)

    def test_gap_seen_on_resumption_is_recorded(self):
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            tracker = collector.SubmissionGapTracker(5, Path(temp))
            tracker.observe('Submitted transaction hash=0xa', 100)
            gap = tracker.observe('Submitted transaction hash=0xb', 106)
            self.assertEqual(gap.snapshot()['state'], 'resumed')
            self.assertEqual(gap.snapshot()['final_gap_seconds'], 6)

    def test_disabled_gap_monitor_does_not_capture_idle_time(self):
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            tracker = collector.SubmissionGapTracker(0, Path(temp))
            tracker.observe('Submitted transaction hash=0xa', 1)
            self.assertIsNone(tracker.poll(10000))
            tracker.observe('Submitted transaction hash=0xb', 10000)
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_disconnected_docker_stream_does_not_fake_recovery(self):
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            tracker = collector.SubmissionGapTracker(5, Path(temp))
            tracker.observe('Submitted transaction hash=0xa', 100)
            gap = tracker.poll(105)
            tracker.reset(107)
            self.assertEqual(gap.snapshot()['state'], 'monitoring_interrupted')
            self.assertNotIn('next_submission_log', gap.snapshot())
            self.assertIsNone(tracker.poll(10000))
            tracker.observe('Submitted transaction hash=0xb', 10000)
            self.assertIsNone(tracker.poll(10004.9))

    def test_gap_cooldown_reason_is_recorded_once_per_change(self):
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            tracker = collector.SubmissionGapTracker(5, Path(temp))
            tracker.observe('Submitted transaction hash=0xa', 100)
            gap = tracker.poll(105)
            gap.defer('capture cooldown (120s)')
            gap.defer('capture cooldown (120s)')
            gap.finish('resumed', 110, 'Submitted transaction hash=0xb')
            records = [json.loads(line) for line in (Path(temp) / 'submission-gaps.jsonl').read_text().splitlines()]
            self.assertEqual([r['event'] for r in records], ['detected', 'capture_deferred', 'resumed'])
            self.assertEqual(records[-1]['capture_status'], 'pending')
            self.assertIn('cooldown', records[-1]['deferred_reason'])

    def test_timer_triggers_capture_during_silence_before_next_submission(self):
        # The child emits no further bytes until the capture starts. A blocking
        # `for line in stdout` watcher would never reach the capture callback.
        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            output = Path(temp)
            started = output / 'profile-started'
            child = ('import pathlib, sys, time\n'
                     'print("Submitted transaction hash=0xfirst", flush=True)\n'
                     'deadline = time.monotonic() + 5\n'
                     'while not pathlib.Path(sys.argv[1]).exists() and time.monotonic() < deadline:\n'
                     ' time.sleep(0.01)\n'
                     'print("Submitted transaction hash=0xnext", flush=True)\n'
                     'time.sleep(5)\n')
            proc = subprocess.Popen([sys.executable, '-u', '-c', child, str(started)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            args = SimpleNamespace(output=output, container='test', submission_gap_seconds=0.1,
                                   cooldown=120, max_captures=1)
            resumed = threading.Event()
            original_finish = collector.SubmissionGap.finish
            captured = []

            def finish(gap, state, now, next_line=None):
                original_finish(gap, state, now, next_line)
                if state == 'resumed':
                    resumed.set()

            def take_capture(args, trigger, gap):
                captured.append((trigger, gap.snapshot()))
                folder = output / 'capture'
                folder.mkdir()
                gap.attach(folder)
                started.touch()
                if not resumed.wait(3):
                    raise AssertionError('Watcher did not drain logs while capture was active')
                gap.capture_status('completed')
                return folder

            try:
                with patch.object(collector.subprocess, 'Popen', return_value=proc), \
                        patch.object(collector, 'capture', take_capture), \
                        patch.object(collector.SubmissionGap, 'finish', finish):
                    collector.watch(args)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0][1]['state'], 'open')
            self.assertIn('Submission gap:', captured[0][0])
            data = json.loads((output / 'capture' / 'submission-gap.json').read_text())
            self.assertEqual(data['state'], 'resumed')
            self.assertIn('hash=0xnext', data['next_submission_log'])

    def test_watcher_cooldown_records_skipped_gaps_then_captures_a_later_gap(self):
        class ImmediatePool:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def submit(self, function, *args):
                result = Future()
                result.set_result(function(*args))
                return result

        with TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            output = Path(temp)
            args = SimpleNamespace(output=output, container='test', submission_gap_seconds=5,
                                   cooldown=120, max_captures=2)
            clock = [0]
            timeline = [(0, 'Submitted transaction hash=0xa'), (5, None),
                        (6, 'Submitted transaction hash=0xb'),
                        (7, 'Submitted transaction hash=0xc'), (12, None),
                        (13, 'Submitted transaction hash=0xd'), (130, None), (131, None)]

            def events(proc):
                for now, line in timeline:
                    clock[0] = now
                    yield line

            proc = SimpleNamespace(stdout=io.BytesIO(), terminate=lambda: None, wait=lambda **_: None)
            captured = []

            def take_capture(args, trigger, gap):
                captured.append(gap.snapshot(clock[0]))
                folder = output / str(len(captured))
                folder.mkdir()
                gap.attach(folder)
                gap.capture_status('completed')
                return folder

            with patch.object(collector.subprocess, 'Popen', return_value=proc), \
                    patch.object(collector, 'log_events', events), \
                    patch.object(collector.time, 'monotonic', lambda: clock[0]), \
                    patch.object(collector, 'ThreadPoolExecutor', ImmediatePool), \
                    patch.object(collector, 'capture', take_capture):
                collector.watch(args)
            self.assertEqual(len(captured), 2)
            self.assertIn('hash=0xa', captured[0]['last_submission_log'])
            self.assertIn('hash=0xd', captured[1]['last_submission_log'])
            records = [json.loads(line) for line in (output / 'submission-gaps.jsonl').read_text().splitlines()]
            self.assertEqual(sum(record['event'] == 'detected' for record in records), 3)
            skipped = [r for r in records if r['capture_status'].startswith('not captured:')]
            self.assertTrue(skipped)
            self.assertIn('cooldown', skipped[-1]['capture_status'])

    def test_triggers_include_sequencing_but_exclude_contract_reverts(self):
        for text in ('context canceled', 'context deadline exceeded',
                     'execution aborted (timeout = 15m0s)',
                     'took over 5 seconds to sequence a block elapsed=6.323s'):
            self.assertIsNotNone(collector.TRIGGER.search(text))
        self.assertIsNone(collector.TRIGGER.search('execution reverted: _belongTo err'))

    def test_gap_only_mode_reserves_capture_budget_from_rpc_warnings(self):
        class ImmediatePool:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def submit(self, function, *args):
                result = Future()
                result.set_result(function(*args))
                return result

        # An RPC warning precedes a nine-second submission gap. In shared mode
        # the warning uses the cooldown; focused mode profiles the live gap.
        for mode in ('all', 'submission-gaps'):
            with self.subTest(mode=mode), TemporaryDirectory() as temp, \
                    contextlib.redirect_stdout(io.StringIO()) as stdout:
                output = Path(temp)
                args = SimpleNamespace(output=output, container='test', submission_gap_seconds=5,
                                       cooldown=120, max_captures=2, keep_monitoring_after_limit=True,
                                       capture_triggers=mode)
                clock, captures = [0], []
                proc = SimpleNamespace(stdout=io.BytesIO(), terminate=lambda: None, wait=lambda **_: None)

                def events(proc):
                    for now, line in [(0, 'Submitted transaction hash=0xfirst'),
                                      (1, 'Served eth_getCode context canceled'), (5.1, None),
                                      (9.111, 'Submitted transaction hash=0xnext')]:
                        clock[0] = now
                        yield line
                    raise KeyboardInterrupt()

                def take_capture(args, trigger, gap):
                    captures.append((clock[0], trigger, gap))
                    if gap is not None:
                        folder = output / 'capture'
                        folder.mkdir()
                        gap.attach(folder)
                        gap.capture_status('completed')
                        return folder

                with patch.object(collector.subprocess, 'Popen', return_value=proc), \
                        patch.object(collector, 'log_events', events), \
                        patch.object(collector.time, 'monotonic', lambda: clock[0]), \
                        patch.object(collector, 'ThreadPoolExecutor', ImmediatePool), \
                        patch.object(collector, 'capture', take_capture):
                    with self.assertRaises(KeyboardInterrupt):
                        collector.watch(args)
                self.assertEqual(len(captures), 1)
                journal = [json.loads(line) for line in (output / 'submission-gaps.jsonl').read_text().splitlines()]
                final = journal[-1]
                self.assertEqual(final['state'], 'resumed')
                self.assertAlmostEqual(final['final_gap_seconds'], 9.111)
                if mode == 'submission-gaps':
                    self.assertAlmostEqual(captures[0][0], 5.1)
                    self.assertIsNotNone(captures[0][2])
                    self.assertEqual(final['capture_status'], 'completed')
                    self.assertIn('submission gaps only', stdout.getvalue())
                else:
                    self.assertEqual(captures[0][0], 1)
                    self.assertIsNone(captures[0][2])
                    self.assertIn('cooldown', final['capture_status'])

    def test_gap_only_mode_rejects_disabled_gap_timer(self):
        result = subprocess.run([sys.executable, str(SCRIPTS / 'watch-rpc-timeouts.py'),
                                 '--pprof', 'http://127.0.0.1:6071',
                                 '--capture-triggers', 'submission-gaps', '--submission-gap-seconds', '0'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('requires submission-gap-seconds >0', result.stderr)

    def test_timing_units_and_execution_assessment(self):
        text = '\n'.join(collector.block_timing_summary(METRICS))
        self.assertIn('p99=2.228000s', text)
        self.assertIn('p99=0.019710s', text)
        self.assertIn('investigate contract execution and state reads', text)
        self.assertIn('queue_length 3', text)
        self.assertIn('do not subtract', text)
        writes = METRICS.replace('1.971e7', '2e9')
        self.assertIn('investigate commits', '\n'.join(collector.block_timing_summary(writes)))

    def test_missing_and_nonfinite_metrics_are_unavailable(self):
        for text in ('', 'arb_block_execution {quantile="0.99"} NaN'):
            result = '\n'.join(collector.block_timing_summary(text))
            self.assertIn('unavailable', result)

    def test_slow_execution_is_reported_when_write_p99_is_between_100ms_and_one_second(self):
        metrics = METRICS.replace('2.228e9', '7.754976e9').replace('1.971e7', '1.66409e8')
        result = '\n'.join(collector.block_timing_summary(metrics))
        self.assertIn('p99=7.754976s', result)
        self.assertIn('p99=0.166409s', result)
        self.assertIn('execution p99 >=1s', result)
        self.assertNotIn('no >=1s execution/write', result)

    def test_http_500_preserves_server_body_and_is_not_a_profile(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)

            def response(command, **kwargs):
                Path(command[command.index('--output') + 1]).write_text('cpu profiling already in use')
                return SimpleNamespace(returncode=0, stdout=b'500', stderr=b'')

            with patch.object(collector.subprocess, 'run', response):
                self.assertEqual(collector.fetch(folder, 'cpu.pprof', 'http://local/profile', 2),
                                 ('cpu.pprof', 500))
            self.assertFalse((folder / 'cpu.pprof').exists())
            self.assertIn('cpu profiling already in use', (folder / 'cpu.pprof.error.txt').read_text())

    def test_network_namespace_and_post_payload(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)

            def response(command, **kwargs):
                self.assertEqual(command[:5], ['nsenter', '-t', '1234', '-n', 'curl'])
                payload = json.loads(command[command.index('--data') + 1])
                self.assertEqual(payload['method'], 'eth_getBlockByNumber')
                Path(command[command.index('--output') + 1]).write_text('{}')
                return SimpleNamespace(returncode=0, stdout=b'200', stderr=b'')

            with patch.object(collector.subprocess, 'run', response):
                status = collector.fetch(folder, 'block.json', 'http://local', 2, 1234,
                                         {'method': 'eth_getBlockByNumber'})
            self.assertEqual(status[1], 0)
            with patch.object(collector.subprocess, 'run') as command:
                self.assertNotEqual(collector.fetch(folder, 'failed.txt', 'http://local', 2, 0)[1], 0)
                command.assert_not_called()

    def test_cross_process_lock_skips_overlapping_capture(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            with (folder / '.capture.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch.object(collector, 'capture_locked') as capture, contextlib.redirect_stdout(io.StringIO()):
                    self.assertIsNone(collector.capture(SimpleNamespace(output=folder), 'manual'))
                    capture.assert_not_called()

    def test_slow_block_metadata_and_array_count_are_labeled(self):
        rows = '\n'.join(collector.block_summary(block_document(), 'l2Block=174,566,773', 8))
        self.assertIn('from sequencing warning', rows)
        self.assertIn('Block 174566773', rows)
        self.assertIn('first_array_entries=50', rows)
        self.assertIn('inferred', rows)
        self.assertIn('calldata_bytes=6948', rows)
        self.assertIn('excluding Arbitrum internal type 0x6a: 1', rows)
        self.assertIn('not per-transaction gas', rows)
        manual = '\n'.join(collector.block_summary(block_document(), 'Manual capture', 8))
        self.assertIn('may differ from the slow block', manual)

    def test_rpc_error_is_not_reported_as_an_empty_block(self):
        for document in ({'error': {'code': -32000, 'message': 'unavailable'}},
                         {'result': None}, []):
            with self.assertRaises(ValueError):
                collector.block_summary(document, '', 8)

    def test_warning_block_number_is_used_for_read_only_rpc(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)

            def response(folder, name, url, timeout, netns_pid, payload):
                self.assertEqual(payload['params'], [hex(174_566_773), True])
                self.assertEqual(payload['method'], 'eth_getBlockByNumber')
                (folder / name).write_text(json.dumps(block_document()))
                return name, 0

            with patch.object(collector, 'fetch', response):
                status = collector.capture_block(SimpleNamespace(rpc='http://local', max_block_txs=8),
                                                 folder, 'l2Block=174,566,773', 1234)
            self.assertEqual(status, ('block.json', 0))
            self.assertTrue((folder / 'block-summary.txt').exists())

    def test_cpu_focus_uses_valid_profile_and_records_invalid_profile(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / 'cpu.pprof').write_bytes(gzip.compress(cpu_fixture.fixture()))
            helper = SCRIPTS / 'summarize-cpu-pprof.py'
            self.assertEqual(collector.cpu_summary(folder, helper), ('cpu-focus.txt', 0))
            text = (folder / 'cpu-focus.txt').read_text()
            self.assertIn('state reconstruction:', text)
            self.assertIn('log indexing:', text)
            (folder / 'cpu.pprof').write_bytes(b'HTTP error')
            self.assertNotEqual(collector.cpu_summary(folder, helper)[1], 0)

    def test_complete_capture_generates_terminal_report(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            args = SimpleNamespace(output=folder, pprof='http://local', metrics='http://metrics',
                                   rpc='http://rpc', seconds=1, container='test', container_netns=False,
                                   max_block_txs=8)

            def http(folder, name, *args):
                if name == 'cpu.pprof':
                    (folder / name).write_bytes(gzip.compress(cpu_fixture.fixture()))
                else:
                    (folder / name).write_text(METRICS if name == 'metrics.prom'
                                              else 'goroutine 1 [IO wait]:\nfiltermaps.render()\n')
                return name, 0

            def command(folder, name, *args):
                (folder / name).write_text('diagnostic data')
                return name, 0

            def block(args, folder, trigger, pid):
                (folder / 'block-summary.txt').write_text('Block details: exact warning block')
                return 'block.json', 0

            with patch.object(collector, 'fetch', http), patch.object(collector, 'run', command), \
                    patch.object(collector, 'capture_block', block), contextlib.redirect_stdout(io.StringIO()):
                now = collector.time.monotonic()
                gap = collector.SubmissionGap(folder, now - 5, collector.utc_now(),
                                              'Submitted transaction hash=0xlast', 5, now)
                result = collector.capture(args, gap.trigger(now), gap)
            report = (result / 'report.txt').read_text()
            self.assertIn(collector.VERSION, report)
            self.assertIn('block execution: p99=2.228000s', report)
            self.assertIn('exact warning block', report)
            self.assertIn('Sampled CPU by call stack', report)
            self.assertIn('log indexing: 1 stacks', report)
            self.assertIn('Submission-gap timing', report)
            self.assertIn('Status at report creation: open', report)
            self.assertEqual(json.loads((result / 'submission-gap.json').read_text())['capture_status'], 'completed')

    def test_container_pid_is_refreshed_for_each_capture(self):
        with TemporaryDirectory() as temp:
            args = SimpleNamespace(output=Path(temp), pprof='http://local', metrics='http://metrics',
                                   rpc=None, seconds=1, container='test', container_netns=True)
            seen = []

            def http(folder, name, url, timeout, pid):
                seen.append(pid)
                if name == 'cpu.pprof':
                    (folder / (name + '.error.txt')).write_text('CPU profiler busy')
                    return name, 500
                (folder / name).write_text(METRICS if name == 'metrics.prom'
                                          else 'goroutine 1 [IO wait]:\nfiltermaps.render()\n')
                return name, 0

            def command(folder, name, *args):
                (folder / name).write_text('host data')
                return name, 0

            inspected = [SimpleNamespace(stdout=b'1234\n'), SimpleNamespace(stdout=b'5678\n')]
            with patch.object(collector.subprocess, 'run', side_effect=inspected), \
                    patch.object(collector, 'fetch', http), patch.object(collector, 'run', command), \
                    contextlib.redirect_stdout(io.StringIO()):
                collector.capture(args, 'first event')
                first = len(seen)
                collector.capture(args, 'event after container restart')
            self.assertTrue(all(pid == 1234 for pid in seen[:first]))
            self.assertTrue(all(pid == 5678 for pid in seen[first:]))


if __name__ == '__main__':
    unittest.main()
