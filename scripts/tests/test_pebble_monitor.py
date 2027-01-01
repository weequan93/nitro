"""Check monitoring units, restarts, missing data and capture-limit behavior."""
import contextlib
from concurrent.futures import Future
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('collector_monitor_test', Path(__file__).resolve().parents[1] / 'watch-rpc-timeouts.py')
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)


def arguments(folder):
    return SimpleNamespace(output=Path(folder), expected_compactions=2,
                           expected_debt_concurrency=16359738368, monitor_disk='vdb',
                           container='main-nitro-1', container_netns=True,
                           metrics='http://127.0.0.1:6070', monitor_interval=15)


def metrics(debt=10e9, counter=100, active=2):
    return {'l2chaindata_compact_debt': debt, 'l2chaindata_compact_inprogress': active,
            'l2chaindata_compact_input': counter, 'l2chaindata_compact_output': counter,
            'l2chaindata_disk_write': counter, 'l2chaindata_compact_writedelay_counter': 0,
            'l2chaindata_compact_writedelay_duration': 0}


class PebbleMonitorTests(unittest.TestCase):
    def test_prometheus_spacing_nonfinite_and_quantile_units(self):
        values = collector.parse_metrics('''# TYPE l2chaindata_compact_debt gauge
l2chaindata_compact_debt 123
arb_block_execution {quantile="0.99"} 2200000000
l2chaindata_compact_input NaN
l2chaindata_disk_write +Inf
''')
        self.assertEqual(values['l2chaindata_compact_debt'], 123)
        self.assertEqual(values['arb_block_execution{quantile="0.99"}'], 2.2e9)
        self.assertNotIn('l2chaindata_compact_input', values)
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            monitor = collector.PebbleMonitor(arguments(folder))
            record = monitor.record(values, {}, 10, 'instance')
            self.assertIn('Rolling p99 execution: 2.200s', monitor.summary(record))
            self.assertIn('compaction input: unavailable', monitor.summary(record))

    def test_diskstats_rates_do_not_confuse_bytes_sectors_and_milliseconds(self):
        first = dict.fromkeys(('reads', 'read_sectors', 'read_ms', 'writes', 'write_sectors',
                               'write_ms', 'busy_ms', 'weighted_ms'), 0)
        second = dict(zip(first, (10, 200, 100, 5, 400, 50, 100, 500)))
        rates = collector.host_rates({'disk': first, 'cpu_total': 100, 'cpu_iowait': 10},
                                     {'disk': second, 'cpu_total': 1100, 'cpu_iowait': 110}, 10)
        self.assertAlmostEqual(rates['read_MB_s'], 200 * 512 / 10 / 1e6)
        self.assertAlmostEqual(rates['write_MB_s'], 400 * 512 / 10 / 1e6)
        self.assertEqual(rates['read_await_ms'], 10)
        self.assertEqual(rates['write_await_ms'], 10)
        self.assertEqual(rates['cpu_iowait_percent'], 10)
        self.assertEqual(rates['busy_percent'], 1)
        self.assertEqual(rates['avg_queue'], .05)
        self.assertNotIn('read_MB_s', collector.host_rates({'disk': second}, {'disk': first}, 10))
        self.assertNotIn('cpu_iowait_percent', collector.host_rates({}, {}, 10))
        self.assertIsNone(collector.host_rates({'disk': first}, {'disk': first}, 10)['read_await_ms'])

    def test_proc_parsing_device_identity_and_guest_cpu_double_count(self):
        contents = {'/proc/stat': 'cpu 10 20 30 40 50 60 70 80 1000 2000\n',
                    '/proc/diskstats': ' 8 0 vda 999 0 999 999 999 0 999 999 0 999 999\n'
                    ' 8 16 vdb 10 0 200 100 5 0 400 50 0 100 500 0 0 0 0\n',
                    '/proc/pressure/io': 'some avg10=5.00 avg60=0.1 avg300=0.1 total=100\n'
                    'full avg10=2.00 avg60=0.1 avg300=0.1 total=20\n'}
        with patch.object(collector.Path, 'read_text', lambda path: contents[str(path)]):
            counters = collector.read_host_counters('vdb')
            self.assertEqual(counters['disk']['read_sectors'], 200)
            self.assertEqual(counters['disk']['weighted_ms'], 500)
            self.assertEqual(counters['cpu_total'], 360)
            self.assertEqual(counters['io_psi_avg10']['some'], 5)
            self.assertEqual(counters['errors'], [])
            self.assertIn('unavailable', collector.read_host_counters('missing')['errors'][0])

    def test_rates_stalls_and_restarts(self):
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            monitor = collector.PebbleMonitor(arguments(folder))
            first = monitor.record(metrics(), {}, 0, 'pid=1 start=a')
            self.assertEqual(first['rates'], {})
            second_metrics = metrics(counter=15e6 + 100, active=3)
            second_metrics['l2chaindata_stall_count_L0'] = 1
            second_metrics['l2chaindata_compact_writedelay_counter'] = 1
            second_metrics['l2chaindata_compact_writedelay_duration'] = 2e9
            second = monitor.record(second_metrics, {}, 15, 'pid=1 start=a')
            self.assertEqual(second['rates']['l2chaindata_disk_write']['per_second'], 1e6)
            self.assertTrue(any('write stalls' in alert for alert in second['alerts']))
            self.assertTrue(any('cap 2' in alert for alert in second['alerts']))
            self.assertIn('duration=2.000s', monitor.summary(second))
            restarted = monitor.record(metrics(counter=10), {}, 30, 'pid=2 start=b')
            self.assertEqual(restarted['rates'], {})
            self.assertEqual(restarted['debt_trend']['window_seconds'], 0)
            reset = monitor.record(metrics(counter=5), {}, 45, 'pid=2 start=b')
            self.assertIn('l2chaindata_disk_write', reset['counter_resets'])
            self.assertNotIn('l2chaindata_disk_write', reset['rates'])

    def test_debt_threshold_is_not_a_limit_and_trend_needs_full_window(self):
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            monitor = collector.PebbleMonitor(arguments(folder))
            first = monitor.record(metrics(debt=65e9), {}, 0, 'same')
            self.assertEqual(first['alerts'], [])
            early = monitor.record(metrics(debt=67e9), {}, 299, 'same')
            self.assertEqual(early['alerts'], [])
            later = monitor.record(metrics(debt=67e9), {}, 300, 'same')
            self.assertTrue(any('debt grew' in alert for alert in later['alerts']))
            monitor.record({}, {}, 315, 'same', 'fetch failed')
            recovered = monitor.record(metrics(debt=70e9), {}, 330, 'same')
            self.assertEqual(recovered['rates'], {})
            self.assertEqual(recovered['debt_trend']['window_seconds'], 0)
            self.assertEqual(recovered['alerts'], [])
            latest = json.loads((Path(folder) / 'monitor/latest.json').read_text())
            self.assertEqual(latest['metrics']['l2chaindata_compact_debt'], 70e9)
            journal = next((Path(folder) / 'monitor').glob('samples-*.jsonl'))
            self.assertEqual(len(journal.read_text().splitlines()), 5)

    def test_namespace_refresh_and_fetch_errors_never_reuse_old_prometheus(self):
        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            monitor = collector.PebbleMonitor(arguments(folder))
            commands = []
            captures = []

            def inspect(command, **kwargs):
                commands.append(command)
                return SimpleNamespace(stdout=(b'123 start-a' if len(commands) == 1 else b'456 start-b'))

            def fetch(path, name, url, timeout, pid):
                captures.append(pid)
                (path / name).write_text('l2chaindata_compact_debt 65e9\n')
                return name, 0 if len(captures) == 1 else 500

            with patch.object(collector.subprocess, 'run', inspect), \
                    patch.object(collector, 'fetch', fetch), \
                    patch.object(collector, 'read_host_counters', return_value={}):
                monitor.sample()
                monitor.sample()
            latest = json.loads((Path(folder) / 'monitor/latest.json').read_text())
            self.assertIn('Metrics fetch failed', latest['metrics_error'])
            self.assertEqual(latest['metrics'], {})
            self.assertEqual(latest['rates'], {})
            self.assertEqual(captures, [123, 456])

    def test_capture_limit_keeps_draining_logs_and_recording_gap_recovery(self):
        class Pool:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def submit(self, function, *args):
                future = Future()
                future.set_result(function(*args))
                return future

        with TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()) as stdout:
            args = arguments(folder)
            args.submission_gap_seconds, args.cooldown, args.max_captures = 5, 120, 1
            args.keep_monitoring_after_limit = True
            clock = [0]
            proc = SimpleNamespace(stdout=io.BytesIO(), terminate=lambda: None, wait=lambda **_: None)

            def events(proc):
                for now, line in [(0, 'Submitted transaction'), (5, None),
                                  (10, 'Submitted transaction'), (150, None), (155, 'Submitted transaction')]:
                    clock[0] = now
                    yield line
                raise KeyboardInterrupt()

            with patch.object(collector.subprocess, 'Popen', return_value=proc), \
                    patch.object(collector, 'ThreadPoolExecutor', Pool), \
                    patch.object(collector, 'log_events', events), \
                    patch.object(collector.time, 'monotonic', lambda: clock[0]), \
                    patch.object(collector, 'capture') as capture:
                with self.assertRaises(KeyboardInterrupt):
                    collector.watch(args)
            capture.assert_called_once()
            records = [json.loads(line) for line in (Path(folder) / 'submission-gaps.jsonl').read_text().splitlines()]
            self.assertEqual(sum(record['event'] == 'resumed' for record in records), 2)
            self.assertTrue(any(record.get('deferred_reason') == 'capture limit reached' for record in records))
            self.assertIn('metrics and submission-gap logging continue', stdout.getvalue())


if __name__ == '__main__':
    unittest.main()
