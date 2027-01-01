import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('cancellations', Path(__file__).parents[1] / 'inspect-nitro-cancellations.py')
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def event(index, utc='2026-11-03T06:23:44.100000Z'):
    return {'id': str(index), 'utc': utc, 'kinds': ['rpc_slow', 'rpc_canceled'],
            'rpc_method': 'eth_getLogs', 'rpc_peer': '172.20.0.1:12345',
            'duration_seconds': 29.9, 'rpc_request_id': str(index)}


def window(events, count=98, identity='window'):
    return {'node': 'main', 'id': identity, 'since': '2026-11-03T06:23:30Z',
            'until': '2026-11-03T06:24:00Z', 'counts': {'rpc_canceled': count}, 'events': events}


class CancellationInspectionTests(unittest.TestCase):
    def setUp(self):
        self.start = audit.stamp('2026-11-03T06:16:23.874397Z')
        self.end = audit.stamp('2026-11-03T07:16:23.874397Z')

    def test_all_98_details_deduped_and_gateway_not_promoted_to_client(self):
        row = window([event(i) for i in range(98)])
        rows, totals, _, _, bad, _ = audit.cancellations([row, row], self.start, self.end, ('main', 'forwarder'))
        self.assertEqual(len(rows), 98)
        self.assertEqual(totals['main'], 98)
        self.assertEqual(bad, 0)
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            audit.print_events(rows)
        output = text.getvalue()
        self.assertIn('2026-11-03T14:23:14.200+08:00', output)
        self.assertIn('29.900', output)
        self.assertIn('Immediate peer', output)
        self.assertNotIn('Blockscout', output)

    def test_partial_window_and_event_retention_are_distinct_from_counts(self):
        partial = window([event(100)], count=1, identity='boundary')
        partial['since'] = '2026-11-03T06:16:00Z'
        partial['until'] = '2026-11-03T06:16:30Z'
        row = window([event(i) for i in range(20)])
        result = audit.cancellations([partial, row], self.start, self.end, ('main',))
        self.assertEqual(len(result[0]), 20)
        self.assertEqual(result[1]['main'], 98)
        self.assertEqual(audit.covered_seconds(result[5]['main']), 30)

    def test_new_rpc_buffer_recovers_details_missing_from_generic_events(self):
        row = window([event(0)])
        row['rpc_events'] = [event(i) for i in range(98)]
        rows, totals, *_ = audit.cancellations([row], self.start, self.end, ('main',))
        self.assertEqual(len(rows), 98)
        self.assertEqual(totals['main'], 98)

    def test_journal_budget_does_not_report_omitted_rows_as_read(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            first = json.dumps(window([event(1)])) + '\n'
            (folder / 'logs-2026-11-03.jsonl').write_text(first * 3)
            notes = []
            rows = list(audit.records(folder, 'logs', self.start, self.end, len(first.encode()) + 5, notes))
            self.assertEqual(len(rows), 1)
            self.assertTrue(any('read limit' in note for note in notes))

    def test_timeout_config_output_omits_unrelated_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'nodeConfig.json').write_text(json.dumps({
                'jwt-secret': 'DO-NOT-PRINT-ME',
                'http': {'server-timeouts': {'write-timeout': '30s', 'unrelated': 'ALSO-SECRET'}}}))
            info = {'cmd': ['nitro', '--conf.file=/home/user/.arbitrum/nodeConfig.json',
                            '--http.server-timeouts.write-timeout', '45s', '--secret=HIDDEN'],
                    'entrypoint': [], 'mounts': [{'Destination': '/home/user/.arbitrum', 'Source': directory}]}
            result = subprocess.CompletedProcess([], 0, stdout=json.dumps(info))
            output = io.StringIO()
            with patch.object(audit.subprocess, 'run', return_value=result), contextlib.redirect_stdout(output):
                audit.timeout_settings(('main',))
            text = output.getvalue()
            self.assertIn('29.9s', text)
            self.assertIn('45s', text)
            self.assertIn('30s', text)
            for secret in ('DO-NOT-PRINT-ME', 'ALSO-SECRET', 'HIDDEN'):
                self.assertNotIn(secret, text)

    def test_http_200_candidates_not_discarded_or_claimed_exact_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory, 'helper.py')
            helper.write_text('')
            result = subprocess.CompletedProcess([], 0, stdout=json.dumps({
                'status': 'bounded_neighborhood_covered', 'groups': [
                    {'client': '192.0.2.1', 'status': 200, 'count': 98}]}))
            output = io.StringIO()
            with patch.object(audit.subprocess, 'run', return_value=result), contextlib.redirect_stdout(output):
                audit.proxy_candidates(helper, Path('/unused/access.log'), [[event(1)]], 32 * audit.MIB)
            text = output.getvalue()
            self.assertIn('192.0.2.1', text)
            self.assertIn('NOT request-ID matches', text)
            self.assertIn('HTTP 200 can contain a JSON-RPC timeout', text)


if __name__ == '__main__':
    unittest.main()
