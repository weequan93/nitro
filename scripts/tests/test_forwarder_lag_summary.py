"""Check trial boundaries, interrupted sampling and counter reset semantics."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


spec = importlib.util.spec_from_file_location('lag_summary', Path(__file__).resolve().parents[1] / 'summarize-forwarder-lag.py')
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)
SINCE = datetime(2026, 10, 30, 8, 52, tzinfo=timezone.utc)


def sample(seconds, debt=70, lag=0, active=1, stalls=0, instance='new'):
    return {'utc': (SINCE + timedelta(seconds=seconds)).isoformat(),
            'comparison': {'valid': True, 'blocks': lag, 'timestamp_seconds': lag / 6},
            'nodes': {'main': {'identity': {'instance': 'main'}},
                      'forwarder': {'identity': {'instance': instance},
                                    'metrics': {'l2chaindata_compact_debt': debt * 2**30,
                                                'l2chaindata_compact_inprogress': active,
                                                'l2chaindata_compact_writedelay_counter': stalls}}},
            'host_rates': {'vdc': {'read_MB_s': 75, 'write_MB_s': 124,
                                   'read_await_ms': 2, 'avg_queue': 4}}}


def event(start, end=None, peak=100):
    started = (SINCE + timedelta(seconds=start)).isoformat()
    result = {'started_utc': started, 'detected_utc': started,
              'episode_id': started, 'peak_blocks': peak, 'event': 'detected'}
    if end is not None:
        result.update(event='recovered', ended_utc=(SINCE + timedelta(seconds=end)).isoformat())
    return result


class ReportTests(unittest.TestCase):
    def test_post_cleanup_excludes_startup_debt_and_old_episodes(self):
        rows = [sample(-60, debt=100, lag=185, active=2, instance='old'),
                sample(77, debt=77554584738 / 2**30),
                sample(292, debt=69975806474 / 2**30, lag=1, active=0)]
        text = report.summarize(rows, [event(-120), event(-120, -38)], SINCE, SINCE + timedelta(minutes=5))
        self.assertIn('2 samples', text)
        self.assertIn('Episodes overlapping observed window=0', text)
        self.assertIn('change=-7.058', text)
        self.assertIn('max=1.0 blocks', text)
        self.assertNotIn('185', text)
        self.assertIn('increments=0.000', text)

    def test_missing_values_and_invalid_rpc_are_not_zero(self):
        row = sample(0)
        row['nodes']['forwarder']['metrics'] = {}
        row['comparison'] = {'valid': False, 'reason': 'RPC timed out'}
        row['host_rates'] = {}
        text = report.summarize([row], [], SINCE, SINCE + timedelta(minutes=5))
        self.assertIn('Valid head comparisons=0/1', text)
        self.assertIn('Debt GiB: unavailable', text)
        self.assertIn('increments=n/a', text)
        self.assertIn('missing forwarder debt=1', text)
        self.assertNotIn('increments=0.000', text)

    def test_stalls_do_not_cross_restarts_and_decreasing_counter_is_flagged(self):
        rows = [sample(0, stalls=100, instance='old'), sample(5, stalls=102, instance='old'),
                sample(10, stalls=1), sample(15, stalls=2), sample(20, stalls=0), sample(25, stalls=3)]
        total, resets = report.stall_changes(rows)
        self.assertEqual(total, 6)
        self.assertEqual(resets, 1)
        text = report.summarize(rows, [], SINCE, SINCE + timedelta(minutes=5))
        self.assertIn('container identity pairs=2', text)
        self.assertIn('change=n/a', text)
        bin_lines = [line for line in text.splitlines() if line.startswith('08:50')]
        self.assertEqual(len(bin_lines), 2)

    def test_completion_after_window_does_not_leak_into_earlier_report(self):
        counts = report.episode_summary([event(-10), event(-10, 70, peak=200)], SINCE, SINCE + timedelta(seconds=60))
        self.assertEqual(counts[:5], (1, 0, 1, 0, 1))
        counts = report.episode_summary([event(-10), event(-10, 70, peak=200)], SINCE, SINCE + timedelta(seconds=80))
        self.assertEqual(counts[:5], (1, 1, 0, 0, 1))

    def test_interrupted_episode_is_not_recovered(self):
        stopped = event(0, 30)
        stopped['event'] = 'container_changed'
        counts = report.episode_summary([event(0), stopped], SINCE, SINCE + timedelta(seconds=60))
        self.assertEqual(counts[:5], (1, 0, 0, 1, 0))

    def test_partial_json_and_bad_timestamps_are_reported(self):
        with TemporaryDirectory() as temporary:
            filename = Path(temporary) / 'samples.jsonl'
            filename.write_text(json.dumps(sample(0)) + '\n{"utc":')
            rows, malformed = report.read_jsonl(filename)
            rows.append({'utc': 'bad'})
            text = report.summarize(rows, [], SINCE, SINCE + timedelta(minutes=5), malformed)
            self.assertIn('records skipped: 2', text)
            self.assertIn('1 samples', text)

    def test_missing_identity_breaks_counter_baseline(self):
        rows = [sample(0, stalls=100), sample(5, stalls=0), sample(10, stalls=102)]
        rows[1]['nodes']['forwarder'].pop('identity')
        total, resets = report.stall_changes(rows)
        self.assertIsNone(total)
        self.assertEqual(resets, 0)

    def test_naive_window_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'UTC offset'):
            report.timestamp('2026-10-30T08:52:00')

    def test_streaming_reader_filters_window_and_keeps_only_report_fields(self):
        with TemporaryDirectory() as temporary:
            filename = Path(temporary) / 'samples.jsonl'
            current = sample(0)
            current['unneeded_payload'] = 'unused' * 10000
            filename.write_text('\n'.join(json.dumps(row) for row in (sample(-60), current, sample(360))))
            rows, malformed = report.read_jsonl(filename, lambda row: report.compact_sample(row, SINCE, SINCE + timedelta(minutes=5), 'vdc'))
            self.assertEqual(len(rows), 1)
            self.assertEqual(malformed, 0)
            self.assertNotIn('unneeded_payload', rows[0])
            self.assertEqual(report.metric(rows[0], 'l2chaindata_compact_debt'), 70 * 2**30)

    def test_hourly_bins_distinguish_dates_across_midnight(self):
        start = datetime(2026, 10, 30, 23, 59, 50, tzinfo=timezone.utc)
        rows = [sample(0), sample(1)]
        for index, row in enumerate(rows):
            row['utc'] = (start + timedelta(seconds=index * 20)).isoformat()
        text = report.summarize(rows, [], start, start + timedelta(minutes=1), bin_minutes=60)
        self.assertIn('60-minute bins UTC', text)
        self.assertIn('10-30 23:00', text)
        self.assertIn('10-31 00:00', text)

    def test_quantiles_use_nearest_rank_and_missing_values_stay_absent(self):
        self.assertEqual(report.quantile(list(range(100)), .95), 94)
        self.assertEqual(report.quantile(list(range(100)), .99), 98)
        self.assertIsNone(report.quantile([], .99))

    def test_head_rates_exclude_container_boundary(self):
        rows = [sample(0), sample(5), sample(10, instance='restarted')]
        for index, row in enumerate(rows):
            row['nodes']['main']['rpc'] = {'head': 100 + index * 34}
            row['nodes']['forwarder']['rpc'] = {'head': 80 + index * 36}
        pairs = [(report.timestamp(row['utc']), row) for row in rows]
        rates = report.head_rates(pairs)
        self.assertAlmostEqual(rates['main'], 6.8)
        self.assertAlmostEqual(rates['forwarder'], 7.2)
        rows[1]['comparison']['valid'] = False
        self.assertIsNone(report.head_rates(pairs)['main'])

    def test_cache_deltas_are_paired_and_do_not_cross_restart(self):
        rows = [sample(0), sample(5), sample(10, instance='restarted')]
        for row, hits, misses in zip(rows, (100, 180, 1), (20, 30, 1)):
            row['nodes']['forwarder']['metrics'].update(l2chaindata_cache_block_hit=hits, l2chaindata_cache_block_miss=misses)
        self.assertEqual(report.cache_activity(rows), (80, 10))
        self.assertEqual(report.cache_activity([sample(0), sample(5)]), (None, None))


if __name__ == '__main__':
    unittest.main()
