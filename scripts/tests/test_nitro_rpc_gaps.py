import contextlib
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    'nitro_rpc_gaps', Path(__file__).parents[1] / 'check-nitro-rpc-gaps.py')
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)
START = datetime(2026, 11, 2, tzinfo=timezone.utc)


def entry(seconds, body='INFO [11-02|00:00:00.000] Submitted transaction hash=redacted'):
    return f'{(START + timedelta(seconds=seconds)).isoformat()} {body}'.encode()


class SubmissionTests(unittest.TestCase):
    def test_gaps_use_submission_headers_and_half_open_window(self):
        scan = audit.SubmissionScan(START, START + timedelta(minutes=1))
        for line in (
                entry(-1), entry(0),
                entry(1, 'WARN [11-02|00:00:01.000] Served eth_call err="Submitted transaction"'),
                entry(2), entry(7), entry(60)):
            scan.consume(line)
        self.assertEqual(scan.submissions, 3)
        self.assertEqual(scan.max_gap, 5)
        self.assertEqual(scan.gap_count, 1)
        self.assertEqual(scan.latest_submission, START + timedelta(seconds=7))

    def test_timestamp_regression_is_flagged_and_not_a_positive_gap(self):
        scan = audit.SubmissionScan(START, START + timedelta(minutes=1))
        for seconds in (10, 8, 9):
            scan.consume(entry(seconds))
        self.assertEqual(scan.regressions, 1)
        self.assertEqual(scan.gap_count, 0)
        self.assertEqual(scan.latest_submission, START + timedelta(seconds=10))

    def test_ansi_color_and_nanosecond_docker_timestamp(self):
        scan = audit.SubmissionScan(START, START + timedelta(minutes=1))
        scan.consume(b'2026-11-02T00:00:00.123456789Z \x1b[32mINFO\x1b[0m [11-02|00:00:00.123] Submitted transaction hash=x')
        self.assertEqual(scan.submissions, 1)


class BoundedReaderTests(unittest.TestCase):
    def test_byte_cap_terminates_child_and_labels_incomplete(self):
        notes, count = audit.bounded_read(
            [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"x" * 1000000)'],
            lambda line: None, byte_limit=2048)
        self.assertEqual(count, 2048)
        self.assertIn('byte limit reached', notes)

    def test_silent_child_has_a_time_limit(self):
        notes, count = audit.bounded_read(
            [sys.executable, '-c', 'import time; time.sleep(10)'],
            lambda line: None, timeout=.1)
        self.assertEqual(count, 0)
        self.assertTrue(any('read limit' in note for note in notes))

    def test_oversized_line_skipped_and_following_lines_read(self):
        lines = []
        notes, count = audit.bounded_read(
            [sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"x" * 150000 + bytes([10]) + b"ok" + bytes([10]))'],
            lines.append)
        self.assertEqual(lines, [b'ok'])
        self.assertIn('1 oversized lines skipped', notes)
        self.assertEqual(count, 150004)


class JournalTests(unittest.TestCase):
    def test_overlap_deduplication_and_malformed_records(self):
        rows = [
            {'gap_id': (START - timedelta(seconds=10)).isoformat(), 'state': 'open',
             'observed_gap_seconds': 5},
            {'gap_id': (START - timedelta(seconds=10)).isoformat(), 'state': 'resumed',
             'final_gap_seconds': 15, 'ended_utc': (START + timedelta(seconds=5)).isoformat()},
            {'gap_id': (START - timedelta(seconds=30)).isoformat(), 'state': 'resumed',
             'final_gap_seconds': 10, 'ended_utc': (START - timedelta(seconds=20)).isoformat()},
            {'gap_id': START.isoformat(), 'observed_gap_seconds': float('nan')},
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'gaps.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in rows) + '\npartial\n')
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch.object(audit.subprocess, 'run', side_effect=OSError):
                audit.journal_gaps(path, START, START + timedelta(minutes=1))
        text = output.getvalue()
        self.assertIn('Recorded overlapping gaps=1', text)
        self.assertIn("states={'resumed': 1}", text)
        self.assertIn('malformed/partial records skipped=2', text)
        self.assertIn('15.000s', text)


class ContainerTests(unittest.TestCase):
    def test_checkpoint_uses_same_window_for_health_and_http_timings(self):
        output = io.StringIO()
        with patch.object(audit.sys, 'argv', ['check-nitro-rpc-gaps.py', '--minutes', '15']), \
                patch.object(audit.subprocess, 'run') as commands, \
                patch.object(audit, 'journal_gaps'), patch.object(audit, 'submission_logs'), \
                contextlib.redirect_stdout(output):
            audit.main()
        report_calls = [call.args[0] for call in commands.call_args_list]
        health = next(command for command in report_calls if command[1].endswith('summarize-nitro-health.py'))
        timing = next(command for command in report_calls if command[1].endswith('summarize-nginx-rpc-timing.py'))
        self.assertEqual(health[2:], timing[2:])
        self.assertIn('Selected Nginx HTTP timings', output.getvalue())

    def test_only_current_instance_is_scanned_and_no_entries_is_unavailable(self):
        current = {'id': 'container-id', 'started': (START + timedelta(seconds=20)).isoformat(),
                   'running': True}
        command = []

        def read(args, consume):
            command.extend(args)
            consume(entry(30, 'INFO [11-02|00:00:30.000] unrelated message'))
            return [], 100

        output = io.StringIO()
        with patch.object(audit, 'identity', return_value=current), \
                patch.object(audit, 'bounded_read', side_effect=read), \
                contextlib.redirect_stdout(output):
            audit.submission_logs('forwarder-nitro-1', START, START + timedelta(minutes=1))
        self.assertEqual(command[command.index('--since') + 1], current['started'])
        self.assertEqual(command[-1], 'container-id')
        self.assertIn('measurement unavailable', output.getvalue())
        self.assertNotIn('gaps >=5s=0', output.getvalue())

    def test_changed_instance_is_flagged(self):
        before = {'id': 'old-id', 'started': START.isoformat(), 'running': True}
        after = dict(before, id='new-id')
        output = io.StringIO()
        with patch.object(audit, 'identity', side_effect=[before, after]), \
                patch.object(audit, 'bounded_read', return_value=([], 0)), \
                contextlib.redirect_stdout(output):
            audit.submission_logs('main-nitro-1', START, START + timedelta(minutes=1))
        self.assertIn('recreated during the read', output.getvalue())


if __name__ == '__main__':
    unittest.main()
