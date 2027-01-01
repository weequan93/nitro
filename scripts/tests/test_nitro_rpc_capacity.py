from contextlib import redirect_stdout
import copy
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('rpc_capacity', SCRIPTS / 'inspect-nitro-rpc-capacity.py')
capacity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capacity)


def info(port='6070'):
    return {'pid': 123, 'started': '2026-11-01T00:00:00Z', 'running': True,
            'container_id': 'fixture', 'oom_killed': False, 'restarts': 0,
            'metrics_ports': [{'HostIp': '0.0.0.0', 'HostPort': port}]}


def node(index):
    return {'identity': info(), 'metrics_monotonic': index * 10,
            'resources_monotonic': index * 10,
            'metrics': {'rpc_duration_eth_call_success_count': index * 100,
                        'rpc_duration_eth_call_failure_count': index * 2,
                        'chain_head_block': 1000 + index * 20},
            'resources': {'scopes': [{'path': '/fixture/io.max', 'limits': {}}],
                          'cpu.stat': {'usage_usec': index * 20000000, 'nr_throttled': 0, 'throttled_usec': 0},
                          'memory.events': {'oom': 0, 'oom_kill': 0}, 'memory.current': 5000,
                          'memory.max': 'max'}}


def observation(index):
    return {'utc': str(index), 'disk_monotonic': index * 10,
            'host_memory_bytes': {'MemAvailable': 4000000},
            'disks': {'vdb': {}, 'vdc': {}},
            'nodes': {'main': node(index), 'forwarder': node(index)}}


class CapacityTests(unittest.TestCase):
    def test_completed_method_rates_keep_missing_resets_and_zero_distinct(self):
        before, after = node(1)['metrics'], node(2)['metrics']
        rows = {r['method']: r for r in capacity.method_rates(before, after, 10)}
        self.assertEqual(rows['eth_call']['success_per_second'], 10)
        self.assertEqual(rows['eth_call']['failure_completed'], 2)
        self.assertIsNone(rows['eth_getLogs']['success_per_second'])
        after['rpc_duration_eth_call_success_count'] = 0
        self.assertIsNone(capacity.method_rates(before, after, 10)[0]['success_completed'])
        self.assertEqual(capacity.delta(0, 0), 0)
        self.assertIsNone(capacity.delta(True, 10))
        self.assertIsNone(capacity.delta(1, float('inf')))

    def test_inherited_memory_cpu_and_io_scopes_survive_readout(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent, leaf = Path(temporary), Path(temporary) / 'leaf'
            leaf.mkdir()
            for directory, current, maximum, cpu in (
                    (parent, 9 * 2**30, str(10 * 2**30), '150000 100000'),
                    (leaf, 8 * 2**30, 'max', 'max 100000')):
                (directory / 'memory.current').write_text(str(current))
                (directory / 'memory.max').write_text(maximum)
                (directory / 'cpu.max').write_text(cpu)
            scopes = [{'path': str(directory / 'io.max'), 'limits': {'253:32': {'wbps': '67108864'}}}
                      for directory in (leaf, parent)]
            health = {'io_limits': lambda identity: {'scopes': copy.deepcopy(scopes)}}
            row = capacity.resources(info(), health)
            self.assertEqual(row['scopes'][0]['memory.max'], 'max')
            self.assertEqual(row['scopes'][1]['memory.max'], 10 * 2**30)
            self.assertEqual(row['scopes'][1]['cpu.max'], '150000 100000')
            self.assertEqual(row['scopes'][0]['limits']['253:32']['wbps'], '67108864')
            summary = capacity.scope_summary(row['scopes'][1])
            self.assertEqual(summary['shared_memory_margin_GiB'], 1)
            self.assertEqual(summary['cpu_quota_cores'], 1.5)
            self.assertEqual(capacity.scope_summary(row['scopes'][0])['cpu_quota_cores'], 'max')
            self.assertIsNone(capacity.scope_summary(row['scopes'][0])['shared_memory_margin_GiB'])

    def test_unexpected_port_binding_prevents_http_read(self):
        with patch.object(capacity, 'identity', return_value=info('9999')):
            with patch.object(capacity, 'metrics') as metrics:
                row = capacity.node_snapshot('main', {'parse_metrics': lambda text: {}}, {})
            metrics.assert_not_called()
            self.assertIn('error', row)

    def test_restart_during_metrics_read_invalidates_snapshot(self):
        new = dict(info(), pid=456)
        with patch.object(capacity, 'identity', side_effect=[info(), new]):
            with patch.object(capacity, 'metrics', return_value={}), patch.object(capacity, 'resources', return_value={}):
                row = capacity.node_snapshot('main', {'parse_metrics': lambda text: {}}, {})
        self.assertIn('changed during snapshot', row['error'])

    def test_docker_inspect_does_not_request_configuration_or_environment(self):
        result = subprocess.CompletedProcess([], 0, json.dumps(info()), '')
        with patch.object(capacity.subprocess, 'run', return_value=result) as run:
            self.assertEqual(capacity.identity('main-nitro-1')['pid'], 123)
        command = run.call_args.args[0]
        self.assertEqual(command[:3], ['docker', 'inspect', '--format'])
        self.assertNotIn('.Config', command[3])
        self.assertNotIn('.Env', command[3])
        self.assertEqual(run.call_args.kwargs['timeout'], 5)

    def test_metrics_are_bounded_and_only_selected_scalar_names_survive(self):
        response = Mock()
        response.read.return_value = b'fixture'
        context = Mock()
        context.__enter__ = Mock(return_value=response)
        context.__exit__ = Mock(return_value=False)
        client = Mock()
        client.open.return_value = context
        parse = lambda text: {'rpc_duration_eth_call_success_count': 100,
                              'secret_label{token="HIDDEN"}': 1,
                              'chain_head_block': 1000}
        with patch.object(capacity.urllib.request, 'build_opener', return_value=client):
            row = capacity.metrics(6070, parse)
        self.assertNotIn('HIDDEN', json.dumps(row))
        self.assertEqual(response.read.call_args.args[0], 8 * 1024**2 + 1)
        self.assertEqual(client.open.call_args.args[0], 'http://127.0.0.1:6070/debug/metrics/prometheus')
        with self.assertRaises(ValueError):
            capacity.NoRedirect().redirect_request(None)

    def test_report_rejects_restart_and_cgroup_change_without_zero_rates(self):
        helper = {'host_rates': lambda *args: {}}
        before, after = observation(1), observation(2)
        after['nodes']['main']['identity']['pid'] = 456
        after['nodes']['forwarder']['resources']['scopes'][0]['path'] = '/new/io.max'
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(capacity.report(before, after, helper), 1)
        self.assertIn('container restart/replacement', output.getvalue())
        self.assertIn('Cgroup changed', output.getvalue())
        self.assertNotIn('average_cores', output.getvalue())

    def test_complete_report_and_cli_do_not_probe_json_rpc_or_sleep_in_test(self):
        helper = {'host_rates': lambda *args: {'read_MB_s': 100}}
        before, after = observation(1), observation(2)
        with patch.object(capacity.os, 'geteuid', return_value=0), patch.object(capacity.runpy, 'run_path', return_value=helper):
            with patch.object(capacity, 'snapshot', side_effect=[before, after]), patch.object(capacity.time, 'sleep') as sleep:
                with patch('sys.argv', ['inspect', '--sample-seconds', '5']), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(capacity.main(), 0)
        sleep.assert_called_once_with(5)
        self.assertIn('"success_per_second": 10.0', output.getvalue())
        self.assertIn('"average_cores": 2.0', output.getvalue())
        self.assertIn('no synthetic JSON-RPC', output.getvalue())


if __name__ == '__main__':
    unittest.main()
