import argparse
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).parents[1] / 'capture-main-rpc-pressure.py'
spec = importlib.util.spec_from_file_location('main_pressure', SCRIPT)
pressure = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pressure)
WHEN = datetime(2026, 11, 3, 9, 5, 32, tzinfo=timezone.utc)


def sample(when=WHEN):
    return {'utc': when.isoformat(), 'nodes': {'main': {
        'identity': {'running': True, 'pid': 2852092, 'instance': '2852092 started'},
        'metrics': {'l2chaindata_compact_inprogress': 2}}},
        'host_rates': {'vdb': {'read_MB_s': 70, 'write_MB_s': 128.85,
                              'read_await_ms': 3.75, 'avg_queue': 14.25}}}


class PressureTests(unittest.TestCase):
    def args(self, folder):
        return argparse.Namespace(snapshot=folder / 'latest.json', output=folder,
                                  collector=folder / 'fake-collector.py', seconds=1, minutes=.1)

    def test_pressure_matches_observed_disk_episode_and_not_baseline(self):
        matched, observed = pressure.pressure(sample(), WHEN)
        self.assertTrue(matched)
        self.assertAlmostEqual(observed['vdb_read_plus_write_MB_s'], 198.85)
        self.assertEqual(observed['vdb_avg_queue'], 14.25)
        for field, value in [('read_await_ms', .24), ('write_MB_s', 0)]:
            row = sample()
            row['host_rates']['vdb'][field] = value
            self.assertFalse(pressure.pressure(row, WHEN)[0])
        row = sample()
        row['nodes']['main']['metrics']['l2chaindata_compact_inprogress'] = 1
        self.assertFalse(pressure.pressure(row, WHEN)[0])

    def test_stale_future_missing_stopped_and_malformed_samples_do_not_trigger(self):
        for row in [sample(WHEN - timedelta(seconds=16)), sample(WHEN + timedelta(seconds=3)),
                    {}, None, {'utc': 1}, {'utc': WHEN.isoformat(), 'nodes': []}]:
            with self.subTest(row=row):
                self.assertFalse(pressure.pressure(row, WHEN)[0])
        for pid, running in [(0, True), (True, True), (12, False), ('12', True)]:
            row = sample()
            row['nodes']['main']['identity'].update(pid=pid, running=running)
            self.assertFalse(pressure.pressure(row, WHEN)[0])
        for value in [None, float('nan'), float('inf'), True, -1]:
            row = sample()
            row['host_rates']['vdb']['read_await_ms'] = value
            self.assertFalse(pressure.pressure(row, WHEN)[0])

    def test_command_enters_main_namespace_and_does_not_submit_rpc_probe(self):
        args = self.args(Path('/unused'))
        cmd = pressure.command(args)
        self.assertIn('--capture-now', cmd)
        self.assertIn('--container-netns', cmd)
        self.assertEqual(cmd[cmd.index('--container') + 1], 'main-nitro-1')
        self.assertEqual(cmd[cmd.index('--pprof') + 1], 'http://127.0.0.1:6071')
        self.assertNotIn('--rpc', cmd)
        self.assertNotIn('--monitor-interval', cmd)

    def fake_collector(self, args, behavior):
        args.collector.write_text('''import argparse
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument('--output', type=Path)
a, rest = p.parse_known_args()
''' + behavior)

    def test_real_fake_collector_process_writes_one_capture_and_preserves_failure_details(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()) as stdout:
            args = self.args(Path(temporary))
            self.fake_collector(args, '''folder = a.output / 'fixture-capture'
folder.mkdir()
(folder / 'report.txt').write_text('cpu.pprof: -1; profiler busy; goroutines-before.txt: 0')
print('Capturing:', folder, flush=True)
''')
            args.snapshot.write_text(json.dumps(sample(datetime.now(timezone.utc))))
            self.assertEqual(pressure.wait_and_capture(args), 'captured')
            records = list(args.output.glob('pressure-trigger-*'))
            self.assertEqual(len(records), 1)
            self.assertEqual(len(list(records[0].glob('trigger-*.json'))), 1)
            self.assertIn('cpu.pprof: -1; profiler busy', stdout.getvalue())
            trigger = json.loads((records[0] / 'trigger-1.json').read_text())
            self.assertEqual(trigger['sample']['active_compactions'], 2)

    def test_busy_and_failed_collector_do_not_report_capture(self):
        for behavior, expected in [
            ("print('Capture skipped: another capture is active')\n", 'busy'),
            ("raise SystemExit(2)\n", 'failed'),
            ("print('Capturing:', a.output)\n", 'failed'),
            ("print('Capturing: /outside-output-root')\n", 'failed'),
            ("print('Capturing:', a.output / 'missing-report')\n", 'failed')]:
            with self.subTest(behavior=behavior), tempfile.TemporaryDirectory() as temporary:
                args = self.args(Path(temporary))
                self.fake_collector(args, behavior)
                record = args.output / 'control'
                record.mkdir()
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(pressure.run_capture(args, record, {}, 1), expected)

    def test_timeout_is_bounded_and_keeps_partial_log(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.args(Path(temporary))
            with patch.object(pressure.subprocess, 'run', side_effect=subprocess.TimeoutExpired('fixture', 91)) as run:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(pressure.run_capture(args, args.output, {}, 1), 'failed')
                self.assertEqual(run.call_args.kwargs['timeout'], 91)
                self.assertTrue((args.output / 'collector-1.txt').exists())

    def test_missing_snapshot_expires_without_invoking_collector(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()) as stdout:
            args = self.args(Path(temporary))
            args.minutes = .0001
            with patch.object(pressure, 'run_capture') as capture:
                self.assertEqual(pressure.wait_and_capture(args), 'not captured')
                capture.assert_not_called()
            self.assertIn('snapshot unavailable', stdout.getvalue())
            self.assertIn('does not establish that RPC latency is healthy', stdout.getvalue())

    def test_busy_lock_has_at_most_three_attempts(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()):
            args = self.args(Path(temporary))
            args.snapshot.write_text(json.dumps(sample(datetime.now(timezone.utc))))
            with patch.object(pressure, 'run_capture', return_value='busy') as capture:
                with patch.object(pressure.time, 'sleep'):
                    self.assertEqual(pressure.wait_and_capture(args), 'busy')
            self.assertEqual(capture.call_count, 3)

    def test_cli_failure_returns_nonzero(self):
        with patch.object(pressure.sys, 'argv', [str(SCRIPT), '--collector', str(SCRIPT)]):
            with patch.object(pressure.os, 'geteuid', return_value=0), patch.object(pressure.os, 'umask'):
                with patch.object(pressure, 'wait_and_capture', return_value='failed'), redirect_stdout(io.StringIO()):
                    self.assertEqual(pressure.main(), 1)


if __name__ == '__main__':
    unittest.main()
