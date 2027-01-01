"""Keep episode selection, capture fallback and missing observations distinct."""

import contextlib
from datetime import timedelta
import importlib.util
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('episode_analysis', SCRIPTS / 'analyze-forwarder-episode.py')
analysis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analysis)
spec = importlib.util.spec_from_file_location('summary_fixture', Path(__file__).with_name('test_forwarder_lag_summary.py'))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
api = fixture.report.__dict__
SINCE = fixture.SINCE


def episode(start, end, peak):
    result = fixture.event(start, end, peak)
    result['observed_seconds'] = end - start
    return result


class EpisodeTests(unittest.TestCase):
    def test_merge_preserves_capture_folder_and_excludes_carry_in_and_future(self):
        detected = fixture.event(10, peak=40)
        detected.update(folder='/data/capture', capture_status='started')
        records = [fixture.event(-10), episode(-10, 5, 373), detected,
                   episode(10, 40, 141), fixture.event(100, peak=200), episode(100, 180, 300)]
        result = analysis.merged_episodes(records, api, SINCE, SINCE + timedelta(seconds=120))
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['peak_blocks'], 141)
        self.assertEqual(result[0]['folder'], '/data/capture')
        self.assertEqual(result[0]['capture_status'], 'started')

    def test_capture_requires_completed_report_within_output(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            skipped = root / 'skipped'
            skipped.mkdir()
            self.assertIsNone(analysis.capture_files(root, {'folder': str(skipped)}))
            self.assertIsNone(analysis.capture_files(root, {'folder': str(root.parent)}))
            captured = root / 'captured' / 'diagnostics' / 'stamp'
            captured.mkdir(parents=True)
            (captured / 'report.txt').write_text('Capture results: success\n')
            self.assertEqual(analysis.capture_files(root, {'folder': str(root / 'captured')}), captured.resolve())

    def test_worst_skipped_capture_is_not_mislabeled_as_lower_peak_capture(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            report = root / 'captured' / 'diagnostics' / 'stamp' / 'report.txt'
            report.parent.mkdir(parents=True)
            report.write_text('Capture results: success\n')
            worst = episode(0, 30, 141)
            worst.update(folder=str(root / 'skipped'), capture_status='skipped: capture cooldown')
            captured = episode(60, 90, 66)
            captured.update(folder=str(root / 'captured'), capture_status='started')
            (root / 'episodes.jsonl').write_text('\n'.join(json.dumps(event) for event in (worst, captured)) + '\n')
            output = io.StringIO()
            with patch('sys.argv', ['analyze', '--output', str(root), '--since', SINCE.isoformat(), '--until', (SINCE + timedelta(seconds=120)).isoformat()]), contextlib.redirect_stdout(output):
                analysis.main()
            result = output.getvalue()
            self.assertIn('WORST EPISODE HAS NO COMPLETED CAPTURE', result)
            worst_line = next(line for line in result.splitlines() if line.startswith('WORST NEW EPISODE:'))
            selected_line = next(line for line in result.splitlines() if line.startswith('SELECTED CAPTURE:'))
            self.assertIn('141', worst_line)
            self.assertIn('66', selected_line)

    def test_missing_metrics_and_invalid_head_readings_stay_unavailable(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, failed = fixture.sample(0, lag=50), fixture.sample(5)
            first['nodes']['main']['metrics'] = {}
            first['nodes']['forwarder']['metrics'] = {}
            first['host_rates'] = {}
            failed['comparison'] = {'valid': False, 'reason': 'RPC timeout'}
            (root / 'samples-2026-10-30.jsonl').write_text('\n'.join(json.dumps(row) for row in (first, failed)) + '\n')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                analysis.timeline(root, episode(0, 10, 50), api)
            self.assertIn('n/a', output.getvalue())
            self.assertIn('INVALID:', output.getvalue())
            self.assertIn('RPC timeout', output.getvalue())

    def test_prefetch_read_is_shown_and_idle_prefetcher_is_excluded(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            stack = ('goroutine 1 [select]:\nexample.(*subfetcher).loop(0x1)\n\tfile.go:1\n\n'
                     'goroutine 2 [syscall]:\nsyscall.Pread(...)\n\tfile.go:2\nexample.(*subfetcher).loop(0x2)\n\tfile.go:3\n\n'
                     'goroutine 3 [chan receive]:\nexample.(*StateDB).IntermediateRoot.func4()\n\tfile.go:4\n')
            (root / 'goroutines-before.txt').write_text(stack)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                analysis.stack_excerpt(root)
            result = output.getvalue()
            self.assertIn('prefetch: 1 matching stacks', result)
            self.assertIn('syscall.Pread', result)
            self.assertNotIn('loop(0x1)', result)

    def test_existing_cpu_analyzer_reads_profile_and_preserves_errors(self):
        spec = importlib.util.spec_from_file_location('cpu_fixture', Path(__file__).with_name('test_cpu_pprof_summary.py'))
        cpu = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cpu)
        with TemporaryDirectory() as temporary:
            folder = Path(temporary)
            profile = folder / 'cpu.pprof'
            profile.write_bytes(cpu.fixture())
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                analysis.cpu_excerpt(folder)
            self.assertIn('all threads: 0.10', output.getvalue())
            self.assertIn('0.050s leaf', output.getvalue())
            profile.write_bytes(b'bad profile')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                analysis.cpu_excerpt(folder)
            self.assertIn('CPU analysis unavailable:', output.getvalue())


if __name__ == '__main__':
    unittest.main()
