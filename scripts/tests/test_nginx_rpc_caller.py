"""Bounded log lookup correctness, redaction and incomplete-coverage handling."""

from datetime import datetime, timedelta, timezone
import gzip
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'inspect-nginx-rpc-caller.py'
spec = importlib.util.spec_from_file_location('nginx_caller_test', SCRIPT)
caller = importlib.util.module_from_spec(spec)
spec.loader.exec_module(caller)
WHEN = datetime(2026, 11, 1, tzinfo=timezone.utc)


def record(when, status=200, client='192.0.2.44', agent='example-client/1.0', extra=''):
    local = when.astimezone(caller.SGT).strftime('%d/%b/%Y:%H:%M:%S %z')
    return (f'{client} - - [{local}] "POST /private?api_key=fixture-secret HTTP/1.1" '
            f'{status} 123 "https://example.test/?token=fixture-secret" "{agent}" '
            f'"2001:db8::1, 192.0.2.12"{extra}\n').encode()


class CallerTests(unittest.TestCase):
    def test_large_ordered_log_matches_ground_truth_without_full_scan(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'access.log'
            data = b''.join(record(WHEN + timedelta(seconds=i), 499 if i in (8000, 8001) else 200)
                            for i in range(12000))
            path.write_bytes(data)
            result = caller.inspect(path, WHEN + timedelta(seconds=8000), maximum=caller.MIB)
            self.assertEqual(result['status'], 'bounded_neighborhood_covered')
            self.assertEqual(result['matching_records'], 11)
            self.assertEqual(result['groups'][0]['status'], 499)
            self.assertEqual(result['groups'][0]['count'], 2)
            self.assertEqual(result['groups'][0]['forwarded_for_unverified'], ['2001:db8::1', '192.0.2.12'])
            self.assertLess(result['bytes_read'], len(data) // 2)
            self.assertLessEqual(result['bytes_read'], caller.MIB)
            self.assertNotIn('fixture-secret', json.dumps(result))
            self.assertEqual(path.read_bytes(), data)

    def test_hard_byte_budget_returns_partial_instead_of_clean_result(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'access.log'
            path.write_bytes(b''.join(record(WHEN + timedelta(seconds=i // 100), extra=' ' + 'x' * 800)
                                      for i in range(2000)))
            maximum = 256 * 1024
            result = caller.inspect(path, WHEN + timedelta(seconds=10), maximum=maximum)
            self.assertEqual(result['status'], 'read_limit_reached_partial')
            self.assertLessEqual(result['bytes_read'], maximum)

    def test_neighboring_out_of_order_records_and_incomplete_append(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'access.log'
            offsets = list(range(12000))
            offsets[8000:8004] = [8002, 8000, 8003, 8001]
            path.write_bytes(b''.join(record(WHEN + timedelta(seconds=i)) for i in offsets) + b'partial append')
            result = caller.inspect(path, WHEN + timedelta(seconds=8000))
            self.assertEqual(result['status'], 'bounded_neighborhood_covered')
            self.assertEqual(result['matching_records'], 11)

    def test_wrong_file_coverage_does_not_start_a_history_scan(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'access.log'
            path.write_bytes(record(WHEN) + record(WHEN + timedelta(seconds=30)))
            result = caller.inspect(path, WHEN + timedelta(days=1))
            self.assertEqual(result['status'], 'target_outside_file_coverage')
            self.assertEqual(result['matching_records'], 0)
            self.assertEqual(result['groups'], [])
            self.assertLessEqual(result['bytes_read'], 512 * 1024)

    def test_archives_empty_logs_and_unsupported_formats_are_explicit(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / 'access.log.gz'
            path.write_bytes(gzip.compress(record(WHEN)))
            with self.assertRaisesRegex(ValueError, 'archives are not scanned'):
                caller.inspect(path, WHEN)
            path = root / 'empty.log'
            path.write_bytes(b'')
            with self.assertRaisesRegex(ValueError, 'no complete records'):
                caller.inspect(path, WHEN)
            path = root / 'other.log'
            path.write_bytes(b'{"request":"fixture-secret"}\n')
            with self.assertRaisesRegex(ValueError, 'timestamp format'):
                caller.inspect(path, WHEN)

    def test_cli_timezone_and_selected_fields_do_not_expose_request_urls(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'access.log'
            path.write_bytes(b''.join(record(WHEN + timedelta(seconds=i), 499 if i == 50 else 200,
                                            client='2001:db8::44') for i in range(150)))
            result = subprocess.run([sys.executable, str(SCRIPT), '--file', str(path),
                                     '--at', (WHEN + timedelta(seconds=50)).isoformat()],
                                    capture_output=True, text=True, check=True)
            report = json.loads(result.stdout)
            self.assertEqual(report['groups'][0]['client'], '2001:db8::44')
            self.assertEqual(report['groups'][0]['first_singapore'], '2026-11-01T08:00:50+08:00')
            self.assertNotIn('fixture-secret', result.stdout + result.stderr)
            self.assertNotIn('/private?', result.stdout)
            self.assertEqual(caller.stamp('2026-11-01T11:14:57+08:00'),
                             datetime(2026, 11, 1, 3, 14, 57, tzinfo=timezone.utc))
            with self.assertRaises(ValueError):
                caller.stamp('2026-11-01T11:14:57')


if __name__ == '__main__':
    unittest.main()
