"""Check incident timing, deduplication and failure handling without a live node."""
import csv
from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'analyze-rpc-incidents.py'
spec = importlib.util.spec_from_file_location('rpc_incidents', SCRIPT)
analyzer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analyzer)


class IncidentTests(unittest.TestCase):
    def test_go_duration_and_timezone_requirements(self):
        self.assertAlmostEqual(analyzer.duration('1m2.5s'), 62.5)
        self.assertAlmostEqual(analyzer.duration('300µs'), .0003)
        for invalid in ('30', '30sextra', 'NaNs'):
            with self.assertRaises(ValueError):
                analyzer.duration(invalid)
        with self.assertRaises(ValueError):
            analyzer.stamp('2026-10-29T13:00:00')

    def test_handler_window_and_cancellation_classification(self):
        record = analyzer.parse_rpc('2026-10-29T23:17:41.157461907Z WARN Served debug_traceTransaction conn=10.0.2.2:1 reqid=0 duration=5.043616569s err="context canceled"')
        self.assertAlmostEqual((record['end'] - record['start']).total_seconds(), 5.043616569, places=5)
        self.assertEqual(record['peer'], '10.0.2.2')
        self.assertIn('reason for cancellation unknown', analyzer.classify(record))

    def test_overlap_and_adjacent_are_distinct(self):
        start = analyzer.stamp('2026-10-29T23:17:35Z')
        gap = {'start': start, 'end': start + timedelta(seconds=6)}
        trace = {'start': start + timedelta(seconds=1), 'end': start + timedelta(seconds=6.2)}
        later = {'start': start + timedelta(seconds=6.2), 'end': start + timedelta(seconds=16)}
        unrelated = {'start': start + timedelta(seconds=10), 'end': start + timedelta(seconds=20)}
        self.assertEqual(analyzer.relate(gap, trace), 'estimated overlap')
        self.assertEqual(analyzer.relate(gap, later), 'within 1s of boundary')
        self.assertEqual(analyzer.relate(gap, unrelated), '')

    def test_gap_journal_uses_latest_state_and_skips_partial_line(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'gaps.jsonl'
            base = {'gap_id': '2026-10-29T13:54:37Z', 'state': 'open', 'observed_gap_seconds': 5}
            resumed = dict(base, state='resumed', final_gap_seconds=9.111, ended_utc='2026-10-29T13:54:46.111Z')
            path.write_text(json.dumps(base) + '\n' + json.dumps(resumed) + '\n{"partial"')
            gaps, notes = analyzer.read_gaps(path, analyzer.stamp('2026-10-29T13:07:03Z'), analyzer.stamp('2026-10-30T00:00:00Z'))
            self.assertEqual(len(gaps), 1)
            self.assertEqual(gaps[0]['state'], 'resumed')
            self.assertAlmostEqual(gaps[0]['seconds'], 9.111)
            self.assertIn('1', notes[0])

    def test_saved_log_deduplication_and_missing_window(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            logs = root / 'logs.txt'
            line = '2026-10-29T23:17:41Z WARN Served eth_getCode conn=10.0.2.2:1 reqid=5 duration=29.9s err="failed to recreate state: context canceled"\n'
            logs.write_text(line + line)
            journal = root / 'gaps.jsonl'
            journal.write_text(json.dumps({'gap_id': '2026-10-29T13:54:37Z', 'state': 'resumed', 'final_gap_seconds': 9.111, 'ended_utc': '2026-10-29T13:54:46.111Z'}) + '\n')
            result = subprocess.run([sys.executable, str(SCRIPT), '--logs', str(logs),
                                     '--gap-journal', str(journal), '--monitor', str(root / 'absent'),
                                     '--since', '2026-10-29T13:07:03Z', '--until', '2026-10-30T00:00:00Z',
                                     '--output', str(root / 'report')], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Selected unique RPC events: 1', result.stdout)
            self.assertIn('outside supplied log bounds', result.stdout)
            with (root / 'report/rpc-events.csv').open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['overlapping_gap_ids_utc'], '')

    def test_docker_error_does_not_write_a_clean_report(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            docker = root / 'docker'
            docker.write_text('#!/bin/sh\necho "Docker daemon context deadline exceeded" >&2\nexit 1\n')
            docker.chmod(0o700)
            result = subprocess.run([sys.executable, str(SCRIPT), '--gap-journal', str(root / 'missing'),
                                     '--since', '2026-10-29T13:07:03Z', '--until', '2026-10-30T00:00:00Z',
                                     '--output', str(root / 'report')], capture_output=True, text=True,
                                    env=dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH']))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('FAILED', result.stderr)
            self.assertFalse((root / 'report').exists())


if __name__ == '__main__':
    unittest.main()
