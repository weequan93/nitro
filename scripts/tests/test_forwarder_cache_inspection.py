"""Verify restricted config output, inherited memory limits and counter safety."""

import contextlib
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('cache_inspector', Path(__file__).resolve().parents[1] / 'inspect-forwarder-cache.py')
inspector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inspector)


class CacheInspectionTests(unittest.TestCase):
    def test_outputs_only_selected_settings_and_redacts_invalid_values(self):
        config = {'wallet': {'private-key': 'SECRET'},
                  'execution': {'caching': {'trie-clean-cache': 600, 'archive': False,
                                            'database-cache': 'SECRET', 'state-scheme': 'hash'}}}
        values = inspector.selected_settings(config)
        self.assertEqual(values['execution.caching.trie-clean-cache'], 600)
        self.assertNotIn('SECRET', json.dumps(values))
        self.assertNotIn('private-key', json.dumps(values))
        self.assertIn('invalid numeric', values['execution.caching.database-cache'])

    def test_process_sources_with_spaces_json_and_environment_stay_separate(self):
        with TemporaryDirectory() as temporary:
            process = Path(temporary)
            config = process / 'root' / 'config' / 'My Chain.json'
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps({'execution': {'caching': {'trie-clean-cache': 600}},
                                          'wallet': {'private-key': 'FILE_SECRET'}}))
            inline = json.dumps({'execution': {'caching': {'trie-clean-cache': 900}},
                                 'wallet': {'private-key': 'INLINE_SECRET'}})
            arguments = ['nitro', '--conf.file', '/config/My Chain.json', '--conf.string', inline,
                         '--execution.caching.trie-clean-cache=1536', '--conf.env-prefix', 'NITRO',
                         '--wallet.private-key', 'CLI_SECRET']
            (process / 'cmdline').write_bytes('\0'.join(arguments).encode())
            (process / 'environ').write_bytes(b'NITRO_EXECUTION_CACHING_TRIE__CLEAN__CACHE=2048\0NITRO_WALLET_PRIVATE__KEY=ENV_SECRET\0GOMEMLIMIT=10GiB\0')
            result = inspector.process_configuration(process)
            sizes = [source['values']['execution.caching.trie-clean-cache'] for source in result['sources']]
            self.assertEqual(sizes, [600, 900, 1536, 2048])
            self.assertEqual(result['go_memory']['GOMEMLIMIT'], '10GiB')
            self.assertNotIn('SECRET', json.dumps(result))
            self.assertEqual(result['errors'], [])

    def test_inherited_cgroup_limits_and_oom_counters_are_retained(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary) / 'cgroups'
            leaf = root / 'system.slice' / 'container.scope'
            leaf.mkdir(parents=True)
            process = Path(temporary) / 'proc'
            process.mkdir()
            (process / 'cgroup').write_text('0::/system.slice/container.scope\n')
            for directory, current, limit in ((leaf, 8 * 2**30, 'max'), (leaf.parent, 9 * 2**30, str(10 * 2**30)), (root, 9 * 2**30, 'max')):
                (directory / 'memory.current').write_text(str(current))
                (directory / 'memory.max').write_text(limit)
                (directory / 'memory.events').write_text('oom 2\noom_kill 1\n')
            levels = inspector.cgroup_memory(process, root)
            self.assertEqual(len(levels), 3)
            self.assertEqual(levels[1]['max'], str(10 * 2**30))
            self.assertEqual(levels[0]['oom_kill'], 1)

    def test_counter_reset_and_missing_counter_do_not_become_zero_activity(self):
        before = {'l2chaindata_cache_block_hit': 100, 'l2chaindata_cache_block_miss': 20}
        after = {'l2chaindata_cache_block_hit': 5}
        result = inspector.counter_deltas(before, after)
        self.assertIsNone(result['l2chaindata_cache_block_hit'])
        self.assertNotIn('l2chaindata_cache_block_miss', result)

    def test_metrics_reader_ignores_labels_nonfinite_and_unselected_fields(self):
        response = Mock()
        response.read.return_value = (b'l2chaindata_cache_block_hit 100\n'
                                     b'hashdb_memcache_clean_hit 50\n'
                                     b'hashdb_memcache_clean_miss NaN\n'
                                     b'private_setting 123\n'
                                     b'l2chaindata_cache_block_hit{label="x"} 7\n')
        context = Mock()
        context.__enter__ = Mock(return_value=response)
        context.__exit__ = Mock(return_value=False)
        client = Mock()
        client.open.return_value = context
        with patch.object(inspector.urllib.request, 'build_opener', return_value=client):
            result = inspector.fetch_metrics('http://unused')
        self.assertEqual(result.get('hashdb_memcache_clean_hit'), 50)
        self.assertNotIn('hashdb_memcache_clean_miss', result)
        self.assertNotIn('private_setting', result)
        self.assertEqual(result['l2chaindata_cache_block_hit'], 100)

    def test_restart_during_interval_prevents_counter_comparison(self):
        data = {'pid': 1, 'started': 'first'}
        with patch('sys.argv', ['inspect', '--sample-seconds', '3']), \
                patch.object(inspector, 'key_values', return_value={}), \
                patch.object(inspector, 'container_readout', return_value=data), \
                patch.object(inspector, 'fetch_metrics', side_effect=[{'hashdb_memcache_clean_hit': 100}, {'hashdb_memcache_clean_hit': 1}]), \
                patch.object(inspector, 'inspect_container', return_value={'pid': 2, 'started': 'second'}), \
                patch.object(inspector.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exit_result:
                inspector.main()
        self.assertEqual(exit_result.exception.code, 1)

    def test_proc_memory_units_are_bytes(self):
        with TemporaryDirectory() as temporary:
            filename = Path(temporary) / 'status'
            filename.write_text('VmRSS: 4096 kB\nVmSwap: 0 kB\nThreads: 42\n')
            result = inspector.key_values(filename, True)
            self.assertEqual(result['VmRSS'], 4 * 2**20)
            self.assertEqual(result['VmSwap'], 0)
            self.assertEqual(result['Threads'], 42)


if __name__ == '__main__':
    unittest.main()
