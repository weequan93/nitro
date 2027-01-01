"""Both-node health, log coverage and restart semantics without live Docker."""

from concurrent.futures import Future
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


health = load('health_test', 'nitro_health.py')
lag = load('health_lag_test', 'watch-forwarder-lag.py')
reporter = load('health_report_test', 'summarize-nitro-health.py')
WHEN = datetime(2026, 11, 1, tzinfo=timezone.utc)


def sample(seconds, instance='main-start', validated=100):
    return {'utc': (WHEN + timedelta(seconds=seconds)).isoformat(), 'monotonic': seconds,
            'comparison': {'valid': True, 'blocks': 0, 'timestamp_seconds': 0},
            'nodes': {'main': {'identity': {'instance': instance, 'container_id': 'a' * 64,
                                           'pid': 100, 'running': True, 'status': 'running'},
                               'rpc': {'head': 1000 + seconds},
                               'metrics': {'chain_head_finalized': 900,
                                           'arb_validator_msg_count_validated': validated,
                                           'arb_validator_validations_valid': validated,
                                           'arb_validator_validations_failed': 0,
                                           'arb_inbox_latest_batch_message': 150,
                                           'l2chaindata_ancient_write': 0}},
                      'forwarder': {}}}


def logged(text):
    return '2026-11-01T00:00:03.000000001Z ' + text + '\n'


class LogTests(unittest.TestCase):
    def test_rpc_metadata_remains_bounded_for_oversized_method_and_numeric_text(self):
        event = health.log_event(logged('WARN [11-01|00:00:03] Served ' + 'x' * 40000 +
                                       ' duration=10s err="context canceled" blocks=' + '9' * 5000))
        self.assertIn('rpc_canceled', event['kinds'])
        self.assertEqual(event['rpc_method'], 'unavailable')
        self.assertNotIn('blocks', event)
        self.assertLess(len(json.dumps(event)), 4096)

    def test_background_events_cannot_evict_98_rpc_problem_details(self):
        def docker(command, stdout, **kwargs):
            for i in range(98):
                stdout.write(logged(f'WARN [11-01|00:00:03] Served eth_getLogs conn=192.0.2.44:{20000 + i} '
                                    f'reqid={i} duration=29.9s err="context canceled"'))
            for i in range(150):
                stdout.write(logged(f'INFO [11-01|00:00:03] validated execution batch={i}'))
            return SimpleNamespace(returncode=0)
        with patch.object(health.subprocess, 'run', side_effect=docker):
            result = health.scan_logs('id', 'i', WHEN.isoformat(), (WHEN + timedelta(seconds=5)).isoformat())
        self.assertEqual(result['counts']['rpc_canceled'], 98)
        self.assertEqual(len(result['rpc_events']), 98)
        self.assertEqual(result['rpc_events_dropped'], 0)
        self.assertEqual(result['rpc_detail_limit'], 1000)
        self.assertTrue(all('rpc_canceled' not in event['kinds'] for event in result['events']))

    def test_rpc_detail_overflow_is_explicit_and_counts_survive(self):
        def docker(command, stdout, **kwargs):
            for i in range(7):
                stdout.write(logged(f'WARN [11-01|00:00:03] Served eth_getLogs reqid={i} duration=10s err="context canceled"'))
            return SimpleNamespace(returncode=0)
        with patch.object(health.subprocess, 'run', side_effect=docker), patch.object(health, 'RPC_DETAIL_LIMIT', 5):
            result = health.scan_logs('id', 'i', WHEN.isoformat(), (WHEN + timedelta(seconds=5)).isoformat())
        self.assertEqual(result['counts']['rpc_canceled'], 7)
        self.assertEqual(len(result['rpc_events']), 5)
        self.assertEqual(result['rpc_events_dropped'], 2)
        self.assertFalse(result['coverage_limited'])

    def test_large_rpc_detail_arrays_are_not_copied_into_five_second_samples(self):
        with TemporaryDirectory() as temporary:
            monitor = health.LogMonitor(Path(temporary))
            future = Future()
            event = health.log_event(logged('WARN [11-01|00:00:03] Served eth_getLogs duration=10s err="context canceled"'))
            try:
                with patch.object(monitor.pool, 'submit', return_value=future):
                    monitor.update(sample(0))
                    monitor.update(sample(5))
                    future.set_result({'instance': 'main-start', 'container_id': 'a' * 64,
                                       'since': WHEN.isoformat(), 'until': (WHEN + timedelta(seconds=5)).isoformat(),
                                       'id': 'window', 'counts': {'rpc_canceled': 1}, 'events': [],
                                       'rpc_events': [event], 'coverage_limited': False})
                    latest = sample(10)
                    monitor.update(latest)
                    logs = latest['nodes']['main']['logs']
                    self.assertNotIn('rpc_events', logs)
                    self.assertNotIn('events', logs)
                    self.assertEqual(logs['recent_events'], [event])
            finally:
                monitor.close()

    def test_rpc_error_is_not_taken_from_arguments_or_payload(self):
        event = health.log_event(logged('INFO [11-01|00:00:03] rpc response args="ERROR panic: context canceled"'))
        self.assertIsNone(event)
        event = health.log_event(logged('WARN [11-01|00:00:03] Served eth_call duration=2ms err="execution reverted: x" args="context canceled ERROR"'))
        self.assertEqual(event['kinds'], ['rpc_reverted'])
        self.assertNotIn('args', json.dumps(event))

    def test_slow_canceled_historical_requests_are_distinct(self):
        event = health.log_event(logged('WARN [11-01|00:00:03] Served eth_call conn=http://user:secret@x duration=14.84751618s err="context canceled" args="private input"'))
        self.assertEqual(set(event['kinds']), {'rpc_slow', 'rpc_canceled'})
        self.assertEqual(event['duration_seconds'], 14.84751618)
        self.assertEqual(event['message'], 'Served eth_call')
        self.assertNotIn('secret', json.dumps(event))
        event = health.log_event(logged('WARN [11-01|00:00:03] Served debug_traceTransaction duration=188ms err="required historical state unavailable (reexec=128)"'))
        self.assertEqual(event['kinds'], ['rpc_historical_state_unavailable'])
        self.assertIsNone(health.duration_seconds('not-a-duration'))
        self.assertAlmostEqual(health.duration_seconds('2m3.5s'), 123.5)

    def test_rpc_peer_and_request_id_survive_ipv4_ipv6_and_quoted_fields(self):
        for peer, request_id in (('192.0.2.44:51321', '42'),
                                 ('[2001:db8::1]:1234', 'poll-42')):
            with self.subTest(peer=peer):
                event = health.log_event(logged(
                    f'WARN [11-01|00:00:03] Served eth_getLogs conn="{peer}" '
                    f'reqid="{request_id}" duration=9.999s err="context canceled"'))
                self.assertEqual(event['rpc_peer'], peer)
                self.assertEqual(event['rpc_request_id'], request_id)
                self.assertEqual(set(event['kinds']), {'rpc_slow', 'rpc_canceled'})

    def test_rpc_caller_cannot_be_forged_inside_error_or_arguments(self):
        event = health.log_event(logged(
            'WARN [11-01|00:00:03] Served eth_getLogs duration=10s '
            'err="context canceled conn=192.0.2.66:444 reqid=forged" '
            'args="conn=192.0.2.77:555 reqid=forged-args" '
            'conn=192.0.2.44:51321 reqid=42'))
        self.assertEqual(event['rpc_peer'], '192.0.2.44:51321')
        self.assertEqual(event['rpc_request_id'], '42')
        event = health.log_event(logged(
            'WARN [11-01|00:00:03] Served eth_getLogs duration=10s '
            'err="context canceled conn=192.0.2.66:444 reqid=forged"'))
        self.assertNotIn('rpc_peer', event)
        self.assertNotIn('rpc_request_id', event)

    def test_invalid_or_sensitive_caller_fields_are_not_retained(self):
        for peer in ('http://user:secret@host', 'host.example:80', '192.0.2.44:99999',
                     '2001:db8::1:1234', '999.0.0.1:1234'):
            with self.subTest(peer=peer):
                event = health.log_event(logged(
                    f'WARN [11-01|00:00:03] Served eth_getLogs conn={peer} '
                    'reqid="http://user:secret@host" duration=10s err="context canceled"'))
                self.assertNotIn('rpc_peer', event)
                self.assertNotIn('rpc_request_id', event)
                self.assertNotIn('secret', json.dumps(event))
        event = health.log_event(logged(
            'WARN [11-01|00:00:03] Served eth_getLogs reqid=' + 'x' * 81 +
            ' duration=10s err="context canceled"'))
        self.assertNotIn('rpc_request_id', event)

    def test_rpc_caller_is_journaled_and_short_cancellation_is_visible(self):
        def docker(*args, **kwargs):
            kwargs['stdout'].write(logged(
                'WARN [11-01|00:00:03] Served eth_getLogs conn=192.0.2.44:51321 '
                'reqid=42 duration=2ms err="context canceled"'))
            return SimpleNamespace(returncode=0)
        with patch.object(health.subprocess, 'run', side_effect=docker):
            result = health.scan_logs('id', 'i', WHEN.isoformat(), (WHEN + timedelta(seconds=5)).isoformat())
        self.assertEqual(result['counts']['rpc_canceled'], 1)
        self.assertEqual(result['counts']['rpc_slow'], 0)
        self.assertEqual(result['events'][0]['rpc_peer'], '192.0.2.44:51321')
        result.update(age_seconds=0, totals_since_monitor_instance={}, recent_events=result['events'])
        text = '\n'.join(health.node_status_lines('main', {'logs': result}, {}))
        self.assertIn('peer=192.0.2.44:51321 reqid=42 duration_s=0.002', text)

    def test_startup_nonce_is_not_a_new_confirmation(self):
        for previous, expected in ((0, 'poster_nonce_initialized'), (100, 'poster_confirmed')):
            event = health.log_event(logged(f'INFO [11-01|00:00:03] Data poster transactions confirmed previousNonce={previous} newNonce=175,232'))
            self.assertEqual(event['kinds'], [expected])
            self.assertEqual(event['newNonce'], 175232)

    def test_freezer_and_redis_events_preserve_useful_fields(self):
        event = health.log_event(logged('WARN [11-01|00:00:03] Slow chain freezer batch first=175,000 last=175,255 blocks=256 elapsed=1.2s maxBatchBlocks=256'))
        self.assertEqual(event['blocks'], 256)
        self.assertEqual(event['elapsed_seconds'], 1.2)
        event = health.log_event(logged('ERROR[11-01|00:00:03] no sequencer appears to want the lockout on redis priorities=http://secret@x'))
        self.assertEqual(set(event['kinds']), {'errors', 'redis_no_sequencer'})
        self.assertNotIn('secret', json.dumps(event))

    def test_half_open_windows_and_limited_coverage(self):
        def docker(*args, **kwargs):
            kwargs['stdout'].write(logged('ERROR[11-01|00:00:03] example failure'))
            kwargs['stdout'].write('2026-11-01T00:00:05Z ERROR[11-01|00:00:05] next window\n')
            return SimpleNamespace(returncode=0)
        with patch.object(health.subprocess, 'run', side_effect=docker) as command:
            result = health.scan_logs('id', 'instance', WHEN.isoformat(), (WHEN + timedelta(seconds=5)).isoformat(), 2)
        self.assertEqual(result['counts']['errors'], 1)
        self.assertTrue(result['coverage_limited'])
        self.assertEqual(command.call_args.args[0][-1], 'id')
        self.assertIn('--until', command.call_args.args[0])

    def test_log_read_failure_never_claims_clean_coverage(self):
        with patch.object(health.subprocess, 'run', return_value=SimpleNamespace(returncode=1)):
            result = health.scan_logs('id', 'i', WHEN.isoformat(), (WHEN + timedelta(seconds=5)).isoformat())
        self.assertIn('error', result)

    def test_inflight_logs_do_not_block_sampling_or_cross_restart(self):
        with TemporaryDirectory() as temporary:
            monitor = health.LogMonitor(Path(temporary))
            future = Future()
            try:
                with patch.object(monitor.pool, 'submit', return_value=future):
                    monitor.update(sample(0))
                    monitor.update(sample(5))
                    changed = sample(10, 'new-main')
                    monitor.update(changed)
                    self.assertTrue(changed['nodes']['main']['logs']['pending'])
                    future.set_result({'container_id': 'a' * 64, 'instance': 'main-start',
                                       'since': WHEN.isoformat(), 'until': (WHEN + timedelta(seconds=5)).isoformat(),
                                       'id': 'window', 'counts': {'errors': 11}, 'events': [], 'coverage_limited': False})
                    changed = sample(15, 'new-main')
                    monitor.update(changed)
                    self.assertTrue(changed['nodes']['main']['logs']['pending'])
                    self.assertEqual(dict(monitor.states['main']['totals']), {})
                    windows = list(Path(temporary).glob('logs-*.jsonl'))
                    self.assertEqual(json.loads(windows[0].read_text())['counts']['errors'], 11)
            finally:
                monitor.close()

    def test_cached_window_counts_are_not_recounted(self):
        with TemporaryDirectory() as temporary:
            monitor = health.LogMonitor(Path(temporary))
            future = Future()
            try:
                with patch.object(monitor.pool, 'submit', return_value=future):
                    monitor.update(sample(0))
                    monitor.update(sample(5))
                    future.set_result({'instance': 'main-start', 'container_id': 'a' * 64,
                                       'since': WHEN.isoformat(), 'until': (WHEN + timedelta(seconds=5)).isoformat(),
                                       'id': 'window', 'counts': {'errors': 2}, 'events': [], 'coverage_limited': False})
                    a, b = sample(10), sample(15)
                    monitor.update(a)
                    monitor.update(b)
                    self.assertEqual(monitor.states['main']['totals']['errors'], 2)
                    self.assertEqual(len(list(Path(temporary).glob('logs-*.jsonl'))[0].read_text().splitlines()), 1)
                    self.assertEqual(health.changes(a, b), [])
            finally:
                monitor.close()


class HealthTests(unittest.TestCase):
    def test_chain_gauge_initialization_is_not_work_but_zero_counters_are(self):
        self.assertIsNone(health.metric_delta('chain_head_finalized', 0, 175477546))
        self.assertIsNone(health.metric_delta('arb_validator_msg_count_validated', 0, 175477547))
        self.assertEqual(health.metric_delta('chain_head_finalized', 175477546, 175481786), 4240)
        self.assertEqual(health.metric_delta('arb_validator_validations_valid', 0, 518), 518)
        self.assertEqual(health.metric_delta('l2chaindata_ancient_write', 0, 13302212), 13302212)

    def test_stopped_state_is_not_an_active_counter_baseline(self):
        before, after = sample(0), sample(5)
        before['nodes']['main']['identity'].update(pid=0, running=False)
        self.assertIsNone(health.active_instance(before['nodes']['main']))
        self.assertNotIn('main', lag.progress_between(before, after))
        tracker = health.ProgressTracker()
        tracker.update(before)
        tracker.update(after)
        self.assertTrue(after['nodes']['main']['health']['baseline_reset'])

    def test_unused_validator_gauges_do_not_create_a_chain_sized_backlog(self):
        metrics = {'arb_inbox_latest_batch_message': 175460868,
                   'arb_validator_msg_count_validated': 0,
                   'arb_validator_validations_valid': 0,
                   'arb_validator_validations_failed': 0,
                   'arb_validator_validations_pending': 0}
        observation = health.validation_observation(metrics)
        self.assertEqual(observation['validation_activity'], 'not observed')
        self.assertIsNone(observation['validation_message_gap'])
        node = {'metrics': metrics, 'health': {'validation_message_gap': 175460868}}
        text = '\n'.join(health.node_status_lines('forwarder', node, {}))
        self.assertIn('validation_message_gap=unavailable', text)
        self.assertNotIn('validation_message_gap=175460868', text)

    def test_validation_in_flight_or_failed_is_activity_even_before_first_success(self):
        base = {'arb_inbox_latest_batch_message': 10, 'arb_validator_msg_count_validated': 0}
        for key in ('arb_validator_msg_count_created', 'arb_validator_validations_pending',
                    'arb_validator_validations_failed'):
            observation = health.validation_observation({**base, key: 1})
            self.assertEqual(observation['validation_activity'], 'observed')
            self.assertEqual(observation['validation_message_gap'], 10)
        self.assertEqual(health.validation_observation({})['validation_activity'], 'unavailable')

    def test_uninitialized_inbox_target_does_not_create_a_negative_validation_gap(self):
        for target in (0, -1):
            metrics = {'arb_inbox_latest_batch_message': target,
                       'arb_validator_msg_count_validated': 176498304,
                       'arb_validator_validations_valid': 2792}
            with self.subTest(target=target):
                observed = health.validation_observation(metrics)
                self.assertEqual(observed['validation_activity'], 'observed')
                self.assertIsNone(observed['validation_message_gap'])
                node = {'metrics': metrics, 'health': {'validation_message_gap': -176498304}}
                text = '\n'.join(health.node_status_lines('main', node, {}))
                self.assertIn('validation_message_gap=unavailable', text)
                self.assertNotIn('validation_message_gap=-', text)

    def test_live_validator_progress_and_inbox_gap(self):
        tracker = health.ProgressTracker()
        before, after = sample(0, validated=100), sample(5, validated=110)
        tracker.update(before)
        tracker.update(after)
        progress = lag.progress_between(before, after)['main']
        self.assertEqual(progress['arb_validator_validations_valid_delta'], 10)
        self.assertEqual(after['nodes']['main']['health']['validation_message_gap'], 40)
        self.assertEqual(after['nodes']['main']['health']['finalized_unchanged_seconds'], 5)
        self.assertEqual(after['nodes']['main']['health']['freezer_eligibility_cutoff'], 900)

    def test_baselines_reset_on_restart_gap_missing_values(self):
        tracker = health.ProgressTracker()
        tracker.update(sample(0))
        node = sample(5)
        node['nodes']['main'].pop('rpc')
        tracker.update(node)
        node = sample(10)
        tracker.update(node)
        self.assertEqual(node['nodes']['main']['health']['head_unchanged_seconds'], 0)
        node = sample(15, 'new-main')
        tracker.update(node)
        self.assertTrue(node['nodes']['main']['health']['baseline_reset'])
        node = sample(90, 'new-main')
        tracker.update(node)
        self.assertTrue(node['nodes']['main']['health']['baseline_reset'])

    def test_stopped_container_keeps_status_and_invalidates_comparison(self):
        metadata = {'state': {'Pid': 0, 'StartedAt': 'start', 'Running': False,
                              'Status': 'exited', 'OOMKilled': True},
                    'image': 'candidate', 'container_id': 'a' * 64,
                    'image_id': 'sha256:x', 'restart_count': 2}
        with patch.object(lag.subprocess, 'check_output', return_value=json.dumps(metadata)):
            identity = lag.inspect_container('main')
        self.assertFalse(identity['running'])
        self.assertTrue(identity['oom_killed'])
        self.assertEqual(identity['restart_count'], 2)
        row = sample(0)
        row['nodes']['main']['identity'] = identity
        row['nodes']['forwarder'] = copy.deepcopy(row['nodes']['main'])
        self.assertFalse(lag.compare(row, 1)['valid'])

    def test_io_limits_include_ancestors_without_writing(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc, cgroup = root / 'proc', root / 'cgroup'
            (proc / '100').mkdir(parents=True)
            directory = cgroup / 'system.slice' / 'docker.scope'
            directory.mkdir(parents=True)
            (proc / '100/cgroup').write_text('0::/system.slice/docker.scope\n')
            direct, ancestor = directory / 'io.max', directory.parent / 'io.max'
            direct.write_text('253:32 wbps=67108864 rbps=max\n')
            ancestor.write_text('253:16 rbps=12345\n')
            (directory / 'memory.current').write_text('4096\n')
            (directory / 'memory.events').write_text('oom 0\noom_kill 0\n')
            result = health.io_limits({'running': True, 'pid': 100}, proc, cgroup)
            self.assertEqual(result['scopes'][0]['limits']['253:32']['wbps'], '67108864')
            self.assertEqual(result['scopes'][1]['limits']['253:16']['rbps'], '12345')
            self.assertEqual(result['memory.current'], 4096)
            self.assertEqual(direct.read_text(), '253:32 wbps=67108864 rbps=max\n')
            (proc / '100/cgroup').write_text('0::/../../outside\n')
            with self.assertRaises(ValueError):
                health.io_limits({'running': True, 'pid': 100}, proc, cgroup)

    def test_role_metrics_and_counter_resets_are_retained(self):
        helper = lag.load_helper(SCRIPTS / 'watch-rpc-timeouts.py')
        values = lag.select_metrics('arb_validator_validations_valid 1288\n'
                                    'arb_batchPoster_action_da_failure 0\n'
                                    'l2chaindata_ancient_write 0\n', helper)
        self.assertEqual(values['arb_validator_validations_valid'], 1288)
        self.assertIn('arb_batchPoster_action_da_failure', values)
        before, after = sample(0, validated=100), sample(5, validated=1)
        self.assertIn('arb_validator_validations_valid', lag.progress_between(before, after)['main']['counter_resets'])
        after['nodes']['main']['identity']['instance'] = 'new-main'
        self.assertNotIn('main', lag.progress_between(before, after))

    def test_cap_change_and_child_oom_are_journaled_without_cpu_noise(self):
        before, after = sample(0), sample(5)
        before['nodes']['main']['io_limits'] = {'scopes': [], 'cpu.stat': {'usage_usec': 1},
                                               'memory.events': {'oom_kill': 0}}
        after['nodes']['main']['io_limits'] = {'scopes': [], 'cpu.stat': {'usage_usec': 100},
                                              'memory.events': {'oom_kill': 0}}
        self.assertEqual(health.changes(before, after), [])
        after['nodes']['main']['io_limits']['scopes'] = [{'path': '/private/io.max', 'limits': {'253:32': {'wbps': '67108864'}}}]
        after['nodes']['main']['io_limits']['memory.events']['oom_kill'] = 1
        notices = health.changes(before, after)
        self.assertEqual(len(notices), 2)
        self.assertIn('I/O limits changed', notices[0]['event'])
        self.assertIn('OOM-kill', notices[1]['event'])


class ReportTests(unittest.TestCase):
    def test_independent_rpc_buffer_is_used_and_drops_are_reported(self):
        with TemporaryDirectory() as temporary:
            event = health.log_event(logged('WARN [11-01|00:00:03] Served eth_getLogs '
                                           'conn=192.0.2.44:12345 reqid=42 duration=10s err="context canceled"'))
            window = {'node': 'main', 'id': 'window', 'since': WHEN.isoformat(),
                      'until': (WHEN + timedelta(seconds=10)).isoformat(),
                      'counts': {'rpc_canceled': 3}, 'events': [], 'rpc_events': [event],
                      'rpc_events_dropped': 2, 'rpc_slow_threshold_seconds': 5,
                      'coverage_limited': False}
            (Path(temporary) / 'logs-2026-11-01.jsonl').write_text(json.dumps(window) + '\n')
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(seconds=20))
            self.assertIn('peer=192.0.2.44:12345 reqid=42', text)
            self.assertIn('independent windows=1; dropped details=2; legacy windows=0', text)
            self.assertIn('recorded slow thresholds seconds=[5]', text)

    def test_rpc_caller_report_supports_old_events_and_deduplicates_requests(self):
        with TemporaryDirectory() as temporary:
            old = health.log_event(logged(
                'WARN [11-01|00:00:03] Served eth_getLogs duration=10s err="context canceled"'))
            new = health.log_event(logged(
                'WARN [11-01|00:00:03] Served eth_getLogs conn=192.0.2.44:51321 '
                'reqid=42 duration=10s err="context canceled"'))
            window = {'node': 'main', 'id': 'window', 'since': WHEN.isoformat(),
                      'until': (WHEN + timedelta(seconds=10)).isoformat(),
                      'counts': {'rpc_slow': 2, 'rpc_canceled': 2},
                      'events': [old, new, new], 'coverage_limited': False}
            path = Path(temporary) / 'logs-2026-11-01.jsonl'
            path.write_text(json.dumps(window) + '\n')
            original = path.read_bytes()
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(seconds=20))
            self.assertIn('peer=unavailable reqid=unavailable', text)
            self.assertEqual(text.count('peer=192.0.2.44:51321 reqid=42'), 1)
            self.assertIn('rpc_slow=2', text)
            self.assertIn('rpc_canceled=2', text)
            self.assertEqual(path.read_bytes(), original)

    def test_rpc_details_are_bounded_and_respect_log_window_coverage(self):
        with TemporaryDirectory() as temporary:
            events = [dict(health.log_event(logged(
                f'WARN [11-01|00:00:03] Served eth_getLogs conn=192.0.2.44:{20000 + i} '
                f'reqid={i} duration=10s err="context canceled"')),
                utc=(WHEN + timedelta(seconds=i)).isoformat()) for i in range(25)]
            window = {'node': 'main', 'id': 'window', 'since': WHEN.isoformat(),
                      'until': (WHEN + timedelta(seconds=30)).isoformat(),
                      'counts': {'rpc_slow': 25}, 'events': events, 'coverage_limited': False}
            partial = dict(window, id='partial', since=(WHEN + timedelta(seconds=30)).isoformat(),
                           until=(WHEN + timedelta(seconds=60)).isoformat(),
                           events=[dict(events[0], utc=(WHEN + timedelta(seconds=35)).isoformat(),
                                        rpc_peer='192.0.2.44:30000')])
            path = Path(temporary) / 'logs-2026-11-01.jsonl'
            path.write_text(json.dumps(window) + '\n' + json.dumps(partial) + '\n')
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(seconds=40))
            self.assertIn('rpc_slow=25', text)
            self.assertNotIn('peer=192.0.2.44:20000', text)
            self.assertIn('peer=192.0.2.44:20024', text)
            self.assertNotIn('peer=192.0.2.44:30000', text)
            self.assertIn('boundary windows excluded=1', text)

    def test_restart_finality_loading_is_excluded_and_pid_zero_is_not_third_instance(self):
        with TemporaryDirectory() as temporary:
            rows = [sample(i * 5, 'old' if i < 3 else 'new') for i in range(6)]
            for row, finalized in zip(rows, (175473410, 175477546, 175477546, 0, 175477546, 175481786)):
                row['nodes']['main']['metrics']['chain_head_finalized'] = finalized
            rows[2]['nodes']['main']['identity'].update(pid=0, running=False, instance='0 old-start')
            path = Path(temporary) / 'samples-2026-11-01.jsonl'
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            original = path.read_bytes()
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(minutes=1))
            self.assertIn('main: instances=2 stopped samples=1', text)
            self.assertIn('chain_head_finalized: observed increments=8,376', text)
            self.assertIn('zero-baseline initializations excluded=1', text)
            self.assertNotIn('Instance 0 old-start', text)
            self.assertIn('Mixed operational window', text)
            self.assertEqual(path.read_bytes(), original)

    def test_clean_same_instance_window_is_not_marked_as_restart(self):
        with TemporaryDirectory() as temporary:
            rows = [sample(0), sample(5, validated=110)]
            for row in rows:
                row['nodes']['forwarder'] = copy.deepcopy(row['nodes']['main'])
                row['nodes']['forwarder']['identity']['instance'] = 'forwarder'
            (Path(temporary) / 'samples-2026-11-01.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(minutes=1))
            self.assertNotIn('Mixed operational window', text)

    def test_old_zero_gauge_gap_is_corrected_without_rewriting_history(self):
        with TemporaryDirectory() as temporary:
            row = sample(0)
            row['nodes']['forwarder'] = copy.deepcopy(row['nodes']['main'])
            node = row['nodes']['forwarder']
            node['identity']['instance'] = 'forwarder-start'
            node['metrics'].update(arb_validator_msg_count_validated=0, arb_validator_validations_valid=0,
                                   arb_inbox_latest_batch_message=175460868)
            node['health'] = {'validation_message_gap': 175460868}
            path = Path(temporary) / 'samples-2026-11-01.jsonl'
            path.write_text(json.dumps(row) + '\n')
            before = path.read_bytes()
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(minutes=1))
            self.assertIn('Last validation message gap=unavailable; validation activity=not observed', text)
            self.assertNotIn('Last validation message gap=175,460,868', text)
            self.assertEqual(path.read_bytes(), before)

    def test_missing_old_metrics_are_not_reported_as_zero(self):
        with TemporaryDirectory() as temporary:
            row = sample(0)
            row['nodes']['main']['metrics'] = {}
            (Path(temporary) / 'samples-2026-11-01.jsonl').write_text(json.dumps(row) + '\n')
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(minutes=1))
            self.assertIn('observed increments=unavailable', text)
            self.assertIn('Log counts unavailable', text)

    def test_restart_missing_metrics_and_resets_do_not_inflate_deltas(self):
        with TemporaryDirectory() as temporary:
            rows = [sample(0, validated=100), sample(5, validated=110),
                    sample(10, 'new-main', 1), sample(15, 'new-main', 4),
                    sample(20, 'new-main', 1), sample(25, 'new-main', 9), sample(30, 'new-main', 11)]
            rows[5]['nodes']['main']['metrics'] = {}
            (Path(temporary) / 'samples-2026-11-01.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(minutes=1))
            self.assertIn('arb_validator_validations_valid: observed increments=13 resets/decreases=1', text)
            self.assertIn('main: instances=2', text)

    def test_log_counts_deduplicate_windows_and_exclude_partial_boundaries(self):
        with TemporaryDirectory() as temporary:
            def window(identifier, start, finish, count):
                return {'node': 'main', 'id': identifier, 'since': (WHEN + timedelta(seconds=start)).isoformat(),
                        'until': (WHEN + timedelta(seconds=finish)).isoformat(),
                        'counts': {'errors': count}, 'coverage_limited': False}
            rows = [window('a', 0, 10, 2), window('a', 0, 10, 2), window('b', 10, 30, 9)]
            (Path(temporary) / 'logs-2026-11-01.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
            text = reporter.report(Path(temporary), WHEN, WHEN + timedelta(seconds=20))
            self.assertIn('Docker log windows=1; covered retained-log intervals=10.0s', text)
            self.assertIn('boundary windows excluded=1', text)
            self.assertIn('errors=2', text)


if __name__ == '__main__':
    unittest.main()
