import argparse
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('slow_rpc_capture', SCRIPTS / 'capture-slow-nitro-rpc.py')
slow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(slow)
INFO = {'id': 'main', 'pid': 2852092, 'started': '2026-11-01T16:54:55Z', 'running': True}


def stack(gid=1234, msg='0xc000123456', method='eth_getLogs'):
    return (f'goroutine {gid} [select]:\n'
            'github.com/ethereum/go-ethereum/core/filtermaps.(*FilterMapsMatcherBackend).SyncLogIndex(0xc000100000)\n'
            '\t/workspace/core/filtermaps/matcher_backend.go:190 +0x1\n'
            'github.com/ethereum/go-ethereum/' + slow.METHODS[method] + '0xc000200000)\n'
            '\t/workspace/eth/filters/api.go:450 +0x1\n'
            'github.com/ethereum/go-ethereum/rpc.(*callback).call(0xc000300000)\n'
            '\t/workspace/rpc/service.go:213 +0x1\n'
            f'github.com/ethereum/go-ethereum/rpc.(*handler).handleCall(0xc000100000, 0xc000200000, {msg})\n'
            '\t/workspace/rpc/handler.go:519 +0x1\n')


class SlowRpcTests(unittest.TestCase):
    def args(self, folder):
        return argparse.Namespace(container='main-nitro-1', methods=('eth_getLogs',),
                                  output=folder, collector=folder / 'collector.py', seconds=1,
                                  minutes=1, poll_seconds=5, pending_seconds=5)

    def candidates(self, **kwargs):
        return slow.handlers(stack(**kwargs), ('eth_getLogs', 'eth_call'))

    def test_only_actual_rpc_handler_is_matched(self):
        noise = ('goroutine 12 [chan receive]:\n'
                 'github.com/ethereum/go-ethereum/internal/ethapi.applyMessageWithEVM.func1()\n\n'
                 'goroutine 13 [select]:\n'
                 'github.com/ethereum/go-ethereum/eth/filters.(*FilterAPI).timeoutLoop(0xc0001)\n')
        found = slow.handlers(noise + '\n\n' + stack(), ('eth_getLogs',))
        self.assertEqual(len(found), 1)
        self.assertEqual(next(iter(found.values()))['method'], 'eth_getLogs')

    def test_same_request_must_persist_for_threshold(self):
        tracker = slow.Tracker(5)
        self.assertEqual(tracker.observe(INFO, self.candidates(), 10, 'start'), [])
        self.assertEqual(tracker.observe(INFO, self.candidates(), 14.9, 'next'), [])
        ready = tracker.observe(INFO, self.candidates(), 15, 'next')
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]['observed_pending_seconds'], 5)
        self.assertEqual(ready[0]['first_utc'], 'start')

    def test_batch_goroutine_reuse_with_new_message_does_not_inherit_age(self):
        tracker = slow.Tracker(5)
        tracker.observe(INFO, self.candidates(), 0, 'first')
        self.assertEqual(tracker.observe(INFO, self.candidates(msg='0xc000999999'), 10, 'second'), [])
        ready = tracker.observe(INFO, self.candidates(msg='0xc000999999'), 15, 'third')
        self.assertEqual(ready[0]['first_utc'], 'second')

    def test_disappearance_restart_or_read_failure_resets_age(self):
        tracker = slow.Tracker(5)
        tracker.observe(INFO, self.candidates(), 0, 'first')
        tracker.observe(INFO, {}, 5, 'absent')
        self.assertEqual(tracker.observe(INFO, self.candidates(), 10, 'returned'), [])
        self.assertEqual(tracker.observe(dict(INFO, pid=123), self.candidates(), 20, 'restart'), [])
        tracker.reset()
        self.assertEqual(tracker.observe(INFO, self.candidates(), 30, 'read recovered'), [])

    def test_uncertain_or_missing_request_pointer_is_not_tracked(self):
        for pointer in ('...', '0xc000123456?', '0x0', '0x1'):
            self.assertFalse(self.candidates(msg=pointer))
        self.assertFalse(slow.handlers(stack().replace('handleCall(', 'other('), ('eth_getLogs',)))
        self.assertFalse(slow.handlers(stack(method='eth_call'), ('eth_getLogs',)))

    def test_poll_uses_bounded_container_namespace_stack_read(self):
        args = self.args(Path('/unused'))
        seen = {}
        def reader(command, consume, **kwargs):
            seen.update(command=command, **kwargs)
            consume(stack().encode())
            return [], 123
        with patch.object(slow, 'identity', return_value=INFO):
            info, text, size = slow.poll(args, reader)
        self.assertEqual(size, 123)
        self.assertEqual(info, INFO)
        self.assertIn('SyncLogIndex', text)
        self.assertEqual(seen['command'][:5], ['nsenter', '-t', '2852092', '-n', 'curl'])
        self.assertEqual(seen['timeout'], 5)
        self.assertEqual(seen['byte_limit'], 8 * 1024**2)
        self.assertNotIn('--data', seen['command'])

    def test_partial_stack_read_and_in_read_restart_are_rejected(self):
        args = self.args(Path('/unused'))
        with patch.object(slow, 'identity', return_value=INFO):
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                slow.poll(args, lambda *a, **kw: (['byte limit reached'], 8))
        with patch.object(slow, 'identity', side_effect=[INFO, dict(INFO, pid=123)]):
            def reader(command, consume, **kwargs):
                consume(stack().encode())
                return [], 10
            with self.assertRaisesRegex(ValueError, 'changed'):
                slow.poll(args, reader)

    def test_capture_command_has_namespace_and_no_rpc_probe_or_sampler(self):
        command = slow.capture_command(self.args(Path('/unused')))
        self.assertIn('--container-netns', command)
        self.assertIn('--capture-now', command)
        self.assertNotIn('--rpc', command)
        self.assertNotIn('--monitor-interval', command)
        self.assertEqual(command[command.index('--pprof') + 1], 'http://127.0.0.1:6071')

    def test_fake_collector_process_produces_one_complete_capture(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()) as output:
            args = self.args(Path(temporary))
            args.collector.write_text('''import argparse
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument('--output', type=Path)
a, _ = p.parse_known_args()
f = a.output / 'fixture-capture'
f.mkdir()
names = ('cpu.pprof', 'goroutines-before.txt', 'goroutines-after.txt')
for name in names: (f / name).write_text('fixture')
(f / 'network-namespace.txt').write_text('Container PID at capture: 2852092\\n')
(f / 'report.txt').write_text('\\n'.join('  ' + name + ': 0' for name in names))
print('Capturing:', f)
''')
            ready = list(self.candidates().values())
            ready[0].update(first_utc='first', first_monotonic=0, observed_pending_seconds=5)
            control = args.output / 'control'
            control.mkdir()
            self.assertEqual(slow.capture(args, control, INFO, ready, stack(), 1), 'captured')
            self.assertTrue((control / 'trigger-1.json').is_file())
            self.assertTrue((control / 'trigger-goroutines-1.txt').is_file())
            self.assertTrue((args.output / 'fixture-capture' / 'slow-rpc-trigger-goroutines.txt').is_file())
            self.assertIn('SyncLogIndex', output.getvalue())

    def test_missing_profile_or_changed_capture_pid_is_partial(self):
        for omit_profile, pid in ((True, 2852092), (False, 123)):
            with self.subTest(omit_profile=omit_profile, pid=pid), tempfile.TemporaryDirectory() as temporary:
                args = self.args(Path(temporary))
                folder = args.output / 'fixture-capture'
                folder.mkdir()
                names = ('cpu.pprof', 'goroutines-before.txt', 'goroutines-after.txt')
                for name in names:
                    if name != 'cpu.pprof' or not omit_profile:
                        (folder / name).write_text('fixture')
                (folder / 'network-namespace.txt').write_text(f'Container PID at capture: {pid}\n')
                (folder / 'report.txt').write_text('\n'.join('  ' + name + ': 0' for name in names))
                def fake_run(command, **kwargs):
                    kwargs['stdout'].write(('Capturing: ' + str(folder) + '\n').encode())
                    return subprocess.CompletedProcess(command, 0)
                with patch.object(slow.subprocess, 'run', side_effect=fake_run), redirect_stdout(io.StringIO()):
                    self.assertTrue(slow.capture(args, args.output, INFO, [], stack(), 1).startswith('partial'))

    def test_collector_cannot_report_output_root_as_capture_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            def fake_run(command, **kwargs):
                kwargs['stdout'].write(('Capturing: ' + str(args.output) + '\n').encode())
                return subprocess.CompletedProcess(command, 0)
            with patch.object(slow.subprocess, 'run', side_effect=fake_run), redirect_stdout(io.StringIO()):
                self.assertEqual(slow.capture(args, args.output, INFO, [], stack(), 1), 'failed')

    def test_existing_lock_busy_does_not_become_success(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            args = self.args(Path(temporary))
            def fake_run(command, **kwargs):
                kwargs['stdout'].write(b'Capture skipped: another capture is active\n')
                return subprocess.CompletedProcess(command, 0)
            with patch.object(slow.subprocess, 'run', side_effect=fake_run):
                self.assertEqual(slow.capture(args, args.output, INFO, [], stack(), 1), 'busy')

    def watch_fixture(self, capture, minutes=1, text=None):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            args = self.args(Path(temporary))
            args.minutes = minutes
            clock = [0]
            def sleep(seconds): clock[0] += seconds
            with patch.object(slow.time, 'monotonic', side_effect=lambda: clock[0]), patch.object(slow.time, 'sleep', side_effect=sleep):
                with patch.object(slow, 'poll', return_value=(INFO, stack() if text is None else text, 100)):
                    with patch.object(slow, 'capture', **capture) as called:
                        result = slow.watch(args, None)
            return result, called.call_count

    def test_watch_captures_once_and_stops(self):
        self.assertEqual(self.watch_fixture({'return_value': 'captured'}), ('captured', 1))

    def test_watch_busy_is_limited_to_three_attempts(self):
        self.assertEqual(self.watch_fixture({'return_value': 'busy'}), ('busy', 3))

    def test_watch_capture_exception_does_not_start_second_profile(self):
        self.assertEqual(self.watch_fixture({'side_effect': OSError('disk full')}), ('failed', 1))

    def test_no_pending_rpc_expires_without_capture(self):
        self.assertEqual(self.watch_fixture({'return_value': 'captured'}, minutes=.1,
                         text='goroutine 1 [select]:\nruntime.idle()\n'), ('not captured', 0))

    def test_historical_audit_preserves_slow_http_and_omits_private_fields(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()) as output:
            args = self.args(Path(temporary))
            args.since, args.until, args.expected = '2026-11-03T07:40:14Z', '2026-11-03T11:40:14Z', 93
            args.http_file = args.output / 'timing.jsonl'
            records = []
            for index, duration, status in ((1, 29.9, '200'), (2, 10, '499'), (3, 4.8, '200')):
                records.append({'time': '2026-11-03T18:26:09+08:00', 'request_id': f'{index:032x}',
                                'request_time': str(duration), 'status': status, 'upstream_addr': '127.0.0.1:1100',
                                'server': 'rpc.example.test', 'client': '192.0.2.34',
                                'forwarded_for_unverified': '198.51.100.180', 'request_body': 'SECRET'})
            args.http_file.write_text(''.join(json.dumps(row) + '\n' for row in records))
            def fake_run(command, **kwargs):
                self.assertEqual(command[command.index('--nginx-lookups') + 1], '0')
                self.assertNotIn('--capture-now', command)
                kwargs['stdout'].write(b'Expected=93; counted=93; retained details=93\n')
                return subprocess.CompletedProcess(command, 0)
            with patch.object(slow.subprocess, 'run', side_effect=fake_run):
                self.assertEqual(slow.historical_audit(args, SCRIPTS), 0)
            folder = next(args.output.glob('rpc-investigation-*'))
            rows = [json.loads(line) for line in (folder / 'slow-or-aborted-http.jsonl').read_text().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual({r['status'] for r in rows}, {'200', '499'})
            self.assertNotIn('SECRET', json.dumps(rows) + output.getvalue())
            self.assertTrue((folder / 'canceled-rpcs.txt').is_file())

    def test_history_options_cannot_accidentally_start_a_watch(self):
        with patch.object(slow.sys, 'argv', ['capture', '--since', '2026-11-03T07:40:14Z']):
            with patch.object(slow, 'watch') as watch, redirect_stdout(io.StringIO()), patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    slow.main()
            self.assertEqual(error.exception.code, 2)
            watch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
