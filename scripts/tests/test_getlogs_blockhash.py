from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('log_paths', Path(__file__).parents[1] / 'check-getlogs-blockhash.py')
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
HASH = '0x' + 'a' * 64
WATCHER = runpy.run_path(str(Path(__file__).parents[1] / 'capture-slow-nitro-rpc.py'))
INFO = {'id': 'main-container', 'pid': 42, 'started': '2026-11-01T16:54:55.510295348Z', 'running': True}
STACK = '''goroutine 100 [select]:
github.com/ethereum/go-ethereum/core/filtermaps.(*FilterMapsMatcherBackend).SyncLogIndex(0x10000)
github.com/ethereum/go-ethereum/eth/filters.(*FilterAPI).GetLogs(0x20000)
github.com/ethereum/go-ethereum/rpc.(*callback).call(0x30000)
github.com/ethereum/go-ethereum/rpc.(*handler).handleCall(0x40000, 0x50000, 0x60000)
'''


class LogPathTests(unittest.TestCase):
    def fake(self, port, timeout, method, params, label):
        if method == 'eth_getBlockByNumber':
            return {'ok': True, 'seconds': .01, 'value': {'hash': HASH, 'number': hex(176238755)}}
        return {'ok': True, 'seconds': .1, 'value': []}

    def test_empty_results_are_valid_and_query_forms_exclude_each_other(self):
        calls = []
        def fake(*args):
            calls.append(args)
            return self.fake(*args)
        with patch.object(check, 'rpc', side_effect=fake), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.compare(4100, 5, 176238755), 0)
        self.assertEqual(len(calls), 4)
        queries = [args[3][0] for args in calls if args[2] == 'eth_getLogs']
        self.assertIn({'fromBlock': '0xa8130a3', 'toBlock': '0xa8130a3'}, queries)
        self.assertIn({'blockHash': HASH}, queries)
        self.assertIn('result equality: True', output.getvalue())

    def test_reorg_rejects_equivalence(self):
        def fake(*args):
            value = self.fake(*args)
            if args[-1] == 'header-after':
                value['value']['hash'] = '0x' + 'b' * 64
            return value
        with patch.object(check, 'rpc', side_effect=fake), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.compare(4100, 5, 176238755), 1)
        self.assertIn('Canonical block changed', output.getvalue())

    def test_timeout_does_not_become_empty_success(self):
        def fake(*args):
            return {'ok': False, 'seconds': 5, 'error': 'timeout'} if args[-1] == 'range' else self.fake(*args)
        with patch.object(check, 'rpc', side_effect=fake), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.compare(4100, 5, 176238755), 1)
        self.assertIn('equivalence remains unverified', output.getvalue())

    def test_wrong_block_logs_are_rejected(self):
        for log in ({'blockHash': HASH, 'blockNumber': '0x1'},
                    {'blockHash': None, 'blockNumber': hex(176238755)}):
            with self.subTest(log=log):
                reply = {'ok': True, 'seconds': .01, 'value': [log]}
                with self.assertRaises(ValueError):
                    check.log_summary(reply, HASH, 176238755)

    def test_rpc_read_is_bounded_labeled_and_does_not_print_payload(self):
        response = Mock()
        response.read.return_value = json.dumps({'jsonrpc': '2.0', 'id': 'nitro-log-path-range', 'result': []}).encode()
        context = Mock()
        context.__enter__ = Mock(return_value=response)
        context.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = context
        with patch.object(check.urllib.request, 'build_opener', return_value=opener):
            result = check.rpc(4100, 5, 'eth_getLogs', [{'fromBlock': '0x1', 'toBlock': '0x1'}], 'range')
        self.assertTrue(result['ok'])
        self.assertEqual(response.read.call_args.args[0], 8 * 1024**2 + 1)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'http://127.0.0.1:4100')
        self.assertEqual(json.loads(request.data)['id'], 'nitro-log-path-range')

    def test_latest_resolves_one_numeric_block_for_both_forms_and_recheck(self):
        calls, report = [], {}
        def fake(*args):
            calls.append(args)
            return self.fake(*args)
        with patch.object(check, 'rpc', side_effect=fake), redirect_stdout(io.StringIO()):
            self.assertEqual(check.compare(4100, 5, 'latest', report), 0)
        self.assertEqual(calls[0][3], ['latest', False])
        self.assertEqual(calls[-1][3], ['0xa8130a3', False])
        self.assertEqual(report['block'], 176238755)
        self.assertTrue(report['canonical_block_unchanged'])
        self.assertTrue(report['result_equality'])

    def test_invalid_range_response_preserves_other_result(self):
        def fake(*args):
            reply = self.fake(*args)
            if args[-1] == 'range':
                reply['value'] = [{'blockHash': None, 'blockNumber': hex(176238755)}]
            return reply
        report = {}
        with patch.object(check, 'rpc', side_effect=fake), redirect_stdout(io.StringIO()):
            self.assertEqual(check.compare(4100, 5, 176238755, report), 1)
        self.assertFalse(report['results']['range']['ok'])
        self.assertTrue(report['results']['blockHash']['ok'])
        self.assertNotIn('result_equality', report)

    def run_watch(self, folder, snapshots, minutes=1, identity=INFO):
        elapsed = [0.0]
        def sleep(seconds):
            elapsed[0] += seconds
        helper = dict(WATCHER, poll=Mock(side_effect=snapshots), identity=Mock(return_value=identity))
        args = SimpleNamespace(output=Path(folder), snapshot=Path(folder) / 'missing.json',
                               watch_minutes=minutes, block='latest', port=4100, timeout=5,
                               container='main-nitro-1')
        with patch.object(check.time, 'monotonic', side_effect=lambda: elapsed[0]), \
                patch.object(check.time, 'sleep', side_effect=sleep), \
                patch.object(check, 'rpc', side_effect=self.fake) as requests, redirect_stdout(io.StringIO()):
            code = check.watch(args, helper, Mock())
        record = next(Path(folder).glob('getlogs-path-check-*'))
        report = json.loads((record / 'comparison.json').read_text())
        return code, requests, report, record

    def test_watch_uses_persistent_sync_wait_and_stops_after_one_comparison(self):
        snapshots = [(INFO, STACK, 1000), (INFO, STACK, 1000), (INFO, 'goroutine 101 [select]:\nidle', 100)]
        with TemporaryDirectory() as folder:
            code, requests, report, record = self.run_watch(folder, snapshots)
            self.assertEqual(code, 0)
            self.assertEqual(requests.call_count, 4)
            self.assertEqual(report['trigger']['persistent_sync_handlers'], 1)
            self.assertTrue(report['same_container_instance'])
            self.assertEqual(report['sync_stacks_after'], 0)
            self.assertEqual((record / 'goroutines-trigger.txt').read_text(), STACK)
            self.assertEqual(len((record / 'watch.jsonl').read_text().splitlines()), 2)

    def test_watch_does_not_probe_an_ordinary_getlogs_handler(self):
        ordinary = STACK.replace('SyncLogIndex(', 'OtherFunction(')
        with TemporaryDirectory() as folder:
            code, requests, report, _ = self.run_watch(folder, [(INFO, ordinary, 1000)] * 2, minutes=.1)
            self.assertEqual(code, 2)
            requests.assert_not_called()
            self.assertEqual(report['state'], 'not_triggered')

    def test_watch_failed_read_resets_persistence(self):
        with TemporaryDirectory() as folder:
            code, requests, report, _ = self.run_watch(folder, [
                (INFO, STACK, 1000), ValueError('partial stack read'), (INFO, STACK, 1000)
            ], minutes=.2)
            self.assertEqual(code, 2)
            requests.assert_not_called()
            self.assertEqual(report['successful_polls'], 2)

    def test_watch_restart_resets_persistence(self):
        changed = dict(INFO, pid=43)
        with TemporaryDirectory() as folder:
            code, requests, report, _ = self.run_watch(folder, [
                (INFO, STACK, 1000), (changed, STACK, 1000)
            ], minutes=.1)
            self.assertEqual(code, 2)
            requests.assert_not_called()
            self.assertEqual(report['state'], 'not_triggered')

    def test_watch_container_change_during_comparison_prevents_episode_verdict(self):
        changed = dict(INFO, pid=43)
        with TemporaryDirectory() as folder:
            code, requests, report, _ = self.run_watch(folder, [
                (INFO, STACK, 1000), (INFO, STACK, 1000), (changed, STACK, 1000)
            ])
            self.assertEqual(code, 1)
            self.assertEqual(requests.call_count, 4)
            self.assertEqual(report['state'], 'incomplete')
            self.assertNotIn('same_container_instance', report)

    def test_watch_three_failed_reads_stop_without_probes(self):
        with TemporaryDirectory() as folder:
            code, requests, report, _ = self.run_watch(folder, [ValueError('unavailable')] * 3)
            self.assertEqual(code, 1)
            requests.assert_not_called()
            self.assertEqual(report['state'], 'unavailable')

    def test_watch_changed_identity_before_comparison_prevents_probes(self):
        with TemporaryDirectory() as folder:
            code, requests, report, _ = self.run_watch(folder, [
                (INFO, STACK, 1000), (INFO, STACK, 1000)
            ], identity=dict(INFO, pid=43))
            self.assertEqual(code, 1)
            requests.assert_not_called()
            self.assertEqual(report['state'], 'incomplete')

    def test_oversized_rpc_response_is_an_error(self):
        response = Mock()
        response.read.return_value = b'x' * (check.LIMIT + 1)
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch.object(check.urllib.request, 'build_opener', return_value=opener):
            result = check.rpc(4100, 5, 'eth_getLogs', [{}], 'range')
        self.assertFalse(result['ok'])
        self.assertIn('exceeded', result['error'])

    def test_block_argument_accepts_latest_decimal_and_hex_only(self):
        self.assertEqual(check.block_argument('latest'), 'latest')
        self.assertEqual(check.block_argument('176238755'), 176238755)
        self.assertEqual(check.block_argument('0xa8130a3'), 176238755)
        for value in ('-1', '0', 'pending', 'typo'):
            with self.subTest(value=value), self.assertRaises(check.argparse.ArgumentTypeError):
                check.block_argument(value)


if __name__ == '__main__':
    unittest.main()
