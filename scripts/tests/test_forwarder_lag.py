"""Exercise advancing-head lag, missing observations and capture isolation."""

from concurrent.futures import Future
import contextlib
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('forwarder_lag', SCRIPTS / 'watch-forwarder-lag.py')
lag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lag)
helper = lag.load_helper(SCRIPTS / 'watch-rpc-timeouts.py')


def sample(index, blocks=0, seconds=0):
    nodes = {}
    for name, height in (('main', 1000 + 34 * index), ('forwarder', 1000 + 34 * index - blocks)):
        nodes[name] = {'identity': {'instance': name + '-start', 'pid': 100 if name == 'main' else 200},
                       'rpc': {'head': height, 'timestamp': 100 + 5 * index - (seconds if name == 'forwarder' else 0),
                               'chain_id': 1, 'hash': '0xabc', 'head_observed_monotonic': index * 5},
                       'metrics': {}}
    result = {'utc': (datetime(2026, 10, 30, 6, tzinfo=timezone.utc) + timedelta(seconds=index * 5)).isoformat(), 'monotonic': index * 5,
              'nodes': nodes, 'host_counters': {}}
    result['comparison'] = lag.compare(result, 1)
    return result


class LagTests(unittest.TestCase):
    def test_recorded_advancing_heads_trigger_and_recover(self):
        tracker = lag.LagTracker(30, 5)
        observations = [sample(index, blocks, seconds) for index, (blocks, seconds) in enumerate(
            ((42, 7), (66, 10), (86, 13), (104, 16), (127, 19), (145, 22),
             (167, 25), (185, 28), (175, 26), (106, 16), (42, 6), (0, 0), (0, 0)))]
        events = [event for observation in observations for event in tracker.update(observation)]
        self.assertEqual([event['event'] for event in events], ['detected', 'recovered'])
        self.assertEqual(events[-1]['peak_blocks'], 185)
        self.assertEqual(events[-1]['peak_timestamp_seconds'], 28)
        self.assertTrue(all(after['nodes']['forwarder']['rpc']['head'] > before['nodes']['forwarder']['rpc']['head']
                            for before, after in zip(observations, observations[1:])))

    def test_rpc_failure_never_counts_as_recovery(self):
        tracker = lag.LagTracker(30, 5)
        tracker.update(sample(0, 30, 5))
        tracker.update(sample(1, 40, 6))
        tracker.update(sample(2))
        failed = sample(3)
        failed['nodes']['forwarder'].pop('rpc')
        failed['nodes']['forwarder']['rpc_error'] = 'timed out'
        failed['comparison'] = lag.compare(failed, 1)
        self.assertEqual(tracker.update(failed), [])
        self.assertEqual(tracker.update(sample(4)), [])
        self.assertEqual(tracker.update(sample(5))[0]['event'], 'recovered')

    def test_peak_and_start_include_first_confirming_sample(self):
        tracker = lag.LagTracker(30, 5)
        first = sample(0, 100, 15)
        tracker.update(first)
        event = tracker.update(sample(1, 40, 6))[0]
        self.assertEqual(event['peak_blocks'], 100)
        self.assertEqual(event['started_utc'], first['utc'])

    def test_restart_ends_old_episode_without_claiming_recovery(self):
        tracker = lag.LagTracker(30, 5)
        tracker.update(sample(0, 30))
        tracker.update(sample(1, 40))
        restarted = sample(2, 50)
        restarted['nodes']['forwarder']['identity']['instance'] = 'new-start'
        events = tracker.update(restarted)
        self.assertEqual([event['event'] for event in events], ['container_changed'])
        self.assertIsNone(tracker.active)
        self.assertEqual(tracker.update(restarted)[0]['event'], 'detected')

    def test_timestamp_threshold_and_invalid_comparisons(self):
        tracker = lag.LagTracker(30, 5)
        tracker.update(sample(0, 10, 5))
        self.assertEqual(tracker.update(sample(1, 12, 6))[0]['event'], 'detected')
        for field, value in (('chain_id', 2), ('head_observed_monotonic', 99), ('hash', '0xdifferent')):
            observation = sample(0)
            observation['nodes']['forwarder']['rpc'][field] = value
            self.assertFalse(lag.compare(observation, 1)['valid'])

    def test_pending_count_off_by_one_and_missing_metrics(self):
        metrics = lag.select_metrics('arb_sequencenumber_latest 100\narb_sequencenumber_inblock 99\n', helper)
        self.assertEqual(metrics['estimated_pending_execution'], 0)
        metrics = lag.select_metrics('arb_sequencenumber_latest 100\narb_sequencenumber_inblock 90\n', helper)
        self.assertEqual(metrics['estimated_pending_execution'], 9)
        for text in ('', 'arb_sequencenumber_latest 100\n', 'arb_sequencenumber_latest NaN\n',
                     'arb_sequencenumber_latest 0\narb_sequencenumber_inblock 0\n',
                     'arb_sequencenumber_latest 174936950\narb_sequencenumber_inblock 0\n'):
            self.assertIsNone(lag.select_metrics(text, helper)['estimated_pending_execution'])

    def test_long_run_metrics_include_l0_cache_and_stall_reasons(self):
        values = lag.select_metrics('l2chaindata_tables_level0_sublevels 2\n'
                                    'l2chaindata_cache_block_hit 100\n'
                                    'l2chaindata_cache_block_miss 20\n'
                                    'hashdb_memcache_clean_hit 70\n'
                                    'l2chaindata_stall_count_memtable 0\n', helper)
        self.assertEqual(values['l2chaindata_tables_level0_sublevels'], 2)
        self.assertEqual(values['hashdb_memcache_clean_hit'], 70)
        self.assertEqual(values['l2chaindata_cache_block_miss'], 20)
        self.assertEqual(values['l2chaindata_stall_count_memtable'], 0)

    def test_aligned_heads_do_not_report_an_unresolved_stage(self):
        self.assertIn('Heads are aligned', lag.stage_hint(sample(0, 1, 1)))

    def test_no_episodes_creates_empty_journal(self):
        with TemporaryDirectory() as temporary:
            args = SimpleNamespace(output=Path(temporary), lag_blocks=30, lag_seconds=5,
                                   cooldown=300, max_captures=20, interval=5)
            stop = threading.Event()
            stop.set()
            lag.monitor(args, helper, stop)
            self.assertEqual((args.output / 'episodes.jsonl').read_text(), '')

    def test_counter_deltas_do_not_cross_restart_or_reset(self):
        before, after = sample(0), sample(1)
        for observation, value in ((before, 100), (after, 150)):
            observation['nodes']['forwarder']['metrics']['l2chaindata_compact_input'] = value
        progress = lag.progress_between(before, after)['forwarder']
        self.assertEqual(progress['head_delta'], 34)
        self.assertEqual(progress['l2chaindata_compact_input_per_second'], 10)
        after['nodes']['forwarder']['metrics']['l2chaindata_compact_input'] = 1
        self.assertNotIn('l2chaindata_compact_input_delta', lag.progress_between(before, after)['forwarder'])
        after['nodes']['forwarder']['identity']['instance'] = 'restarted'
        self.assertNotIn('forwarder', lag.progress_between(before, after))

    def test_capture_gate_blocks_overlap_cooldown_and_limit(self):
        gate = lag.CaptureGate(300, 2)
        future = Future()
        self.assertIsNone(gate.reason(0))
        gate.started(0, future)
        self.assertEqual(gate.reason(500), 'capture in progress')
        future.set_result(None)
        self.assertEqual(gate.reason(100), 'capture cooldown')
        self.assertIsNone(gate.reason(300))
        gate.started(300, future)
        self.assertIn('limit reached', gate.reason(600))

    def test_rpc_batch_reordering_and_error_preservation(self):
        replies = [{'id': 2, 'result': False}, {'id': 0, 'result': '0x1'}, {'id': 1, 'result': '0x64'}]
        block = {'result': {'number': '0x64', 'timestamp': '0x20', 'hash': '0xabc'}}
        with patch.object(lag, 'request', side_effect=[json.dumps(replies), json.dumps(block)]):
            result = lag.probe_rpc('unused')
        self.assertEqual(result['head'], 100)
        replies[2] = {'id': 1, 'error': {'message': 'unavailable'}}
        with patch.object(lag, 'request', return_value=json.dumps(replies)):
            with self.assertRaisesRegex(ValueError, 'eth_blockNumber'):
                lag.probe_rpc('unused')

    def test_monitor_journals_after_capture_limit(self):
        with TemporaryDirectory() as temporary:
            output = Path(temporary)
            args = SimpleNamespace(output=output, lag_blocks=30, lag_seconds=5, cooldown=300,
                                   max_captures=1, interval=5, max_observation_skew=1)
            observations = [sample(index, blocks, 0) for index, blocks in enumerate((40, 50, 0, 0, 40, 50))]
            stop = threading.Event()
            def collect(*unused):
                result = copy.deepcopy(observations.pop(0))
                if not observations:
                    stop.set()
                return result
            def capture(unused_args, unused_helper, folder, unused_sample, finished):
                lag.write_json(folder / 'capture.json', {'state': 'fixture completed'})
                finished.set()
            with patch.object(lag, 'collect_sample', side_effect=collect), patch.object(lag, 'capture_incident', side_effect=capture) as profiler, \
                    patch.object(stop, 'wait', return_value=False), contextlib.redirect_stdout(io.StringIO()):
                lag.monitor(args, helper, stop)
            self.assertEqual(profiler.call_count, 1)
            events = [json.loads(line) for line in (output / 'episodes.jsonl').read_text().splitlines()]
            self.assertEqual([event['event'] for event in events[:3]], ['detected', 'recovered', 'detected'])
            self.assertIn('limit reached', events[2]['capture_status'])
            samples = list(output.glob('samples-*.jsonl'))
            self.assertEqual(len(samples[0].read_text().splitlines()), 6)
            self.assertIn('Captures started: 1/1', (output / 'latest.txt').read_text())
            triggers = list(output.glob('*/trigger.json'))
            self.assertEqual(len(triggers), 2)
            self.assertTrue(all(trigger.with_name('pre-trigger.jsonl').exists() for trigger in triggers))

    def test_capture_targets_forwarder_and_refreshes_main_namespace(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            args = SimpleNamespace(forwarder_container='forwarder', main_container='main',
                                   pprof='http://127.0.0.1:6071', profile_seconds=15,
                                   main_metrics='http://127.0.0.1:6070', forwarder_metrics='http://127.0.0.1:6270')
            fake = SimpleNamespace(capture=Mock(return_value=folder / 'diagnostics' / 'profile'),
                                   fetch=Mock(side_effect=lambda unused_folder, name, *unused: (name, 0)),
                                   run=Mock(side_effect=lambda unused_folder, name, *unused: (name, 0)))
            main_calls = []
            def identity(container):
                if container == 'main':
                    main_calls.append(container)
                    return {'pid': 100 + len(main_calls), 'instance': 'main-start'}
                return {'pid': 200, 'instance': 'forwarder-start'}
            finished = threading.Event()
            with patch.object(lag, 'inspect_container', side_effect=identity):
                lag.capture_incident(args, fake, folder, sample(0, 40, 6), finished)
            options = fake.capture.call_args.args[0]
            self.assertEqual(options.container, 'forwarder')
            self.assertTrue(options.container_netns)
            self.assertIsNone(options.rpc)
            stack_calls = [call.args for call in fake.fetch.call_args_list if 'goroutines' in call.args[1]]
            self.assertEqual([call[-1] for call in stack_calls], [101, 102])
            self.assertTrue(finished.is_set())
            self.assertFalse(json.loads((folder / 'capture.json').read_text())['identity_changed'])

    def test_capture_failure_is_saved_and_releases_sampler(self):
        with TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            args = SimpleNamespace(forwarder_container='forwarder', main_container='main',
                                   pprof='http://127.0.0.1:6071', profile_seconds=15,
                                   main_metrics='unused', forwarder_metrics='unused')
            fake = SimpleNamespace(capture=Mock(side_effect=RuntimeError('profile failed')),
                                   fetch=Mock(return_value=('metrics', 0)), run=Mock(return_value=('logs', 0)))
            finished = threading.Event()
            with patch.object(lag, 'inspect_container', return_value={'pid': 100, 'instance': 'same'}):
                lag.capture_incident(args, fake, Path(temporary), sample(0, 40, 6), finished)
            self.assertTrue(finished.is_set())
            result = json.loads((Path(temporary) / 'capture.json').read_text())
            self.assertEqual(result['state'], 'failed')
            self.assertIn('profile failed', result['error'])


if __name__ == '__main__':
    unittest.main()
