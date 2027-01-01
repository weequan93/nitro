import importlib.util
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import runpy
import unittest


SCRIPTS = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('rpc_window_test', SCRIPTS / 'inspect-nitro-rpc-window.py')
window = importlib.util.module_from_spec(spec)
spec.loader.exec_module(window)
http = runpy.run_path(str(SCRIPTS / 'summarize-nginx-rpc-timing.py'))
WHEN = datetime(2026, 11, 3, 9, 5, 31, tzinfo=timezone.utc)


def record(identifier, upstream='127.0.0.1:1100', duration=19.024, status='200', when=WHEN):
    return {'request_id': f'{identifier:032x}', 'time': when.isoformat(), 'msec': str(when.timestamp()),
            'upstream_addr': upstream, 'request_time': str(duration), 'status': status,
            'server': 'rpc.example.test', 'client': '192.0.2.34',
            'forwarded_for_unverified': '198.51.100.180', 'upstream_connect_time': '0.001',
            'upstream_header_time': str(duration), 'upstream_response_time': str(duration),
            'request_body': 'DO-NOT-PRINT-THIS'}


class WindowTests(unittest.TestCase):
    def parse(self, records):
        data = ''.join(json.dumps(row) + '\n' for row in records).encode()
        return window.parse_http(data, WHEN - timedelta(minutes=1), WHEN + timedelta(minutes=1), http)

    def test_main_and_forwarder_keep_distinct_upstreams_and_unique_requests(self):
        main, forwarder = record(1), record(2, upstream='127.0.0.1:4200', duration=4.622)
        events, malformed = self.parse([main, forwarder, main])
        self.assertEqual(len(events), 2)
        self.assertEqual(malformed, 0)
        self.assertEqual({event['upstream'] for event in events}, {'127.0.0.1:1100', '127.0.0.1:4200'})
        self.assertNotIn('DO-NOT-PRINT-THIS', json.dumps(events))

    def test_slowest_from_each_endpoint_and_shorter_499_are_selected(self):
        events, _ = self.parse([record(1, duration=19), record(2, duration=18),
                                record(3, duration=10, status='499'),
                                record(4, upstream='127.0.0.1:4200', duration=4)])
        selected = window.select_events(events, maximum=1)
        self.assertEqual({event['request_id'] for event in selected}, {f'{i:032x}' for i in (1, 3, 4)})

    def test_shared_request_intervals_merge_and_long_connections_are_clipped(self):
        events, _ = self.parse([record(1, duration=19), record(2, duration=10)])
        intervals = window.intervals_for(events, http)
        self.assertEqual(intervals, [(WHEN - timedelta(seconds=24), WHEN + timedelta(seconds=5))])
        long_event = dict(events[0], request_seconds=10000)
        intervals = window.intervals_for([long_event], http)
        self.assertEqual((intervals[0][1] - intervals[0][0]).total_seconds(), 70)

    def test_sample_uses_real_avg_queue_and_unavailable_values_stay_unavailable(self):
        sample = {'utc': WHEN.isoformat(), 'host_rates': {'vdb': {'read_MB_s': 60, 'write_MB_s': 139,
                    'read_await_ms': 6.5, 'avg_queue': 12.5, 'cpu_iowait_percent': 27}}}
        text = window.sample_text(sample, http)
        self.assertIn('199.00 6.50 12.50', text)
        self.assertIn('n/a', text)
        sample['progress'] = {'main': {'head_delta': -1}}
        self.assertIn(' -1.00 ', window.sample_text(sample, http))

    def test_fractional_bounds_and_invalid_header_are_handled(self):
        row = record(1)
        row['msec'] = str(WHEN.timestamp() + .7)
        row['forwarded_for_unverified'] = 'https://secret/?token=HIDDEN'
        events, malformed = window.parse_http((json.dumps(row) + '\n').encode(),
                                             WHEN + timedelta(seconds=.5), WHEN + timedelta(seconds=1), http)
        self.assertEqual(malformed, 0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['forwarded_for_unverified'], ())
        self.assertNotIn('HIDDEN', json.dumps(events))


if __name__ == '__main__':
    unittest.main()
