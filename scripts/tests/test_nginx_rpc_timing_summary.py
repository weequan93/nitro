import importlib.util
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('timing_summary_test', Path(__file__).parents[1] / 'summarize-nginx-rpc-timing.py')
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)
WHEN = datetime(2026, 11, 3, 8, 39, 5, tzinfo=timezone.utc)


def row(index, elapsed=2.143, status=200, when=WHEN):
    return {'time': when.isoformat(), 'msec': str(when.timestamp()), 'request_id': f'{index:032x}',
            'server': 'rpc.example.test', 'host': 'rpc.example.test',
            'client': '192.0.2.37', 'forwarded_for_unverified': '198.51.100.180',
            'status': str(status), 'request_time': str(elapsed), 'upstream_addr': '127.0.0.1:1100',
            'upstream_connect_time': '0.001', 'upstream_response_time': str(elapsed),
            'upstream_header_time': str(elapsed), 'user_agent': 'Go-http-client/1.1',
            'request_uri': '/?api_key=DO-NOT-PRINT', 'request_body': 'PRIVATE-PAYLOAD'}


class TimingSummaryTests(unittest.TestCase):
    def test_only_show_explicitly_allowed_servers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            path.write_text(json.dumps(row(1)) + '\n')
            window = (WHEN - timedelta(seconds=1), WHEN + timedelta(seconds=1))
            with patch.dict(summary.os.environ, {'NITRO_TIMING_SERVERS': ''}):
                self.assertNotIn('rpc.example.test', summary.report(path, *window))
            with patch.dict(summary.os.environ, {'NITRO_TIMING_SERVERS': 'other.test, rpc.example.test'}):
                self.assertIn('rpc.example.test', summary.report(path, *window))

    def test_observed_slow_http_200_is_counted_without_assuming_rpc_success(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            records = [row(i, elapsed) for i, elapsed in enumerate((2.143, 1.325, 2.475, 2.408, 1.998))]
            path.write_text(''.join(json.dumps(record) + '\n' for record in records))
            before = path.read_bytes()
            report = summary.report(path, WHEN - timedelta(minutes=1), WHEN + timedelta(minutes=1))
            self.assertIn('Selected HTTP records in window=5', report)
            self.assertIn("HTTP statuses={'200': 5}", report)
            self.assertIn('198.51.100.180', report)
            self.assertIn('max=2.475', report)
            self.assertIn('HTTP 200 does not establish JSON-RPC success', report)
            self.assertNotIn('DO-NOT-PRINT', report)
            self.assertNotIn('PRIVATE-PAYLOAD', report)
            self.assertEqual(path.read_bytes(), before)

    def test_cancellations_duration_pattern_dedup_and_proxy_retry_times(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            server_limit = row(1, 29.9)
            client_closed = row(2, 10, 499)
            client_closed['upstream_response_time'] = '0.01, 9.99'
            path.write_text(''.join(json.dumps(record) + '\n' for record in (server_limit, client_closed, server_limit)))
            report = summary.report(path, WHEN - timedelta(seconds=1), WHEN + timedelta(seconds=1))
            self.assertIn('Selected HTTP records in window=2', report)
            self.assertIn('duplicate IDs=1', report)
            self.assertIn('HTTP 499=1; request duration >=5s=2; near 29.9s (+/-0.1s)=1', report)
            self.assertIn('9.99', report)
            self.assertIn('not proof of cancellation origin', report)

    def test_fractional_window_start_uses_precise_msec(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            record = row(1)
            record['msec'] = str(WHEN.timestamp() + .733)
            at_end = row(2, when=WHEN + timedelta(seconds=1))
            path.write_text(json.dumps(record) + '\n' + json.dumps(at_end) + '\n')
            report = summary.report(path, WHEN + timedelta(seconds=.5), WHEN + timedelta(seconds=1))
            self.assertIn('Selected HTTP records in window=1', report)

    def test_bounded_tail_skips_old_records_and_labels_partial_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            records = [row(i, when=WHEN + timedelta(seconds=i)) for i in range(1000)]
            path.write_text(''.join(json.dumps(record) + '\n' for record in records))
            data, size, offset, notes = summary.bounded_tail(path, 4096)
            self.assertLessEqual(len(data), 4095)
            self.assertGreater(offset, 0)
            self.assertTrue(notes)
            report = summary.report(path, WHEN, WHEN + timedelta(hours=1), maximum=4096)
            self.assertIn('Tail byte limit excludes earlier file contents', report)
            self.assertIn(f'{999:032x}', report)
            self.assertNotIn('Selected HTTP records in window=1000', report)

    def test_partial_append_malformed_row_and_invalid_forwarded_header(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            record = row(1)
            record['forwarded_for_unverified'] = 'https://private.example/?token=SECRET'
            path.write_text('not-json\n' + json.dumps(record) + '\npartial')
            report = summary.report(path, WHEN - timedelta(seconds=1), WHEN + timedelta(seconds=1))
            self.assertIn('malformed/oversized records=1', report)
            self.assertIn('Incomplete final append excluded', report)
            self.assertIn('"forwarded_for_unverified": []', report)
            self.assertNotIn('SECRET', report)

    def test_missing_archived_or_nonregular_file_does_not_claim_zero_problems(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = root / 'timing.gz'
            archive.write_bytes(b'not inspected')
            pipe = root / 'pipe'
            os.mkfifo(pipe)
            for path in (root / 'missing', archive, pipe):
                report = summary.report(path, WHEN, WHEN + timedelta(minutes=1))
                self.assertIn('Timing log unavailable', report)
                self.assertIn('No request counts inferred', report)
                self.assertNotIn('Selected HTTP records in window=0', report)


if __name__ == '__main__':
    unittest.main()
