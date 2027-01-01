from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location('freezer_rpc_wait', Path(__file__).parents[1] / 'inspect-freezer-rpc-wait.py')
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


def block(*frames):
    return 'goroutine 42 [sync.Mutex.Lock]:\n' + '\n'.join(frame + '\n\t/source.go:1' for frame in frames)


READ = 'github.com/ethereum/go-ethereum/core/rawdb.(*chainFreezer).ReadAncients(0x1234, 0x5678)'
WRITE = 'github.com/ethereum/go-ethereum/core/rawdb.(*Freezer).ModifyAncients(0x9999, 0x5678)'


class FreezerRPCWaitTests(unittest.TestCase):
    def test_entry_wait_is_not_labeled_as_a_callback_candidate(self):
        for method, expected in ((READ, 'read_entry_wait'), (WRITE, 'mutation_entry_wait')):
            with self.subTest(method=method):
                text = block('internal/sync.(*Mutex).lockSlow(0xabcd)', 'sync.(*RWMutex).Lock(0xabcd)', method)
                self.assertEqual(check.freezer_stage(text), expected)

    def test_read_callback_waiting_on_an_inner_table_lock_stays_a_candidate(self):
        text = block('sync.(*RWMutex).RLock(0xabcd)',
                     'github.com/ethereum/go-ethereum/core/rawdb.(*freezerTable).Retrieve(0x3333)',
                     'github.com/ethereum/go-ethereum/core/rawdb.ReadHeaderRLP.func1(0x1234)', READ)
        self.assertEqual(check.freezer_stage(text), 'read_callback_candidate')

    def test_mutation_callback_doing_storage_reads_is_retained(self):
        for frame in (WRITE, WRITE.replace('.ModifyAncients(', '.modifyAncients(')):
            with self.subTest(frame=frame):
                text = block('syscall.pread(0x1234)',
                             'github.com/ethereum/go-ethereum/core/rawdb.(*chainFreezer).freezeRange.func1(0x3333)', frame)
                self.assertEqual(check.freezer_stage(text), 'mutation_callback_candidate')

    def test_counts_track_independent_wait_populations(self):
        first = block('sync.(*RWMutex).Lock(0xabcd)', READ,
                      'github.com/ethereum/go-ethereum/eth/filters.(*FilterAPI).GetLogs(0x1)')
        second = block('github.com/ethereum/go-ethereum/core/filtermaps.(*FilterMapsMatcherBackend).SyncLogIndex(0x2)')
        counts, blocks = check.summarize(first + '\n\n' + second)
        self.assertEqual(counts['read_entry_wait'], 1)
        self.assertEqual(counts['read_callback_candidate'], 0)
        self.assertEqual(counts['SyncLogIndex_stacks'], 1)
        self.assertEqual(counts['GetLogs_stacks'], 1)
        self.assertEqual(len(blocks), 2)

    def test_file_limit_rejects_partial_dump_instead_of_reporting_zero(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'dump.txt'
            path.write_bytes(b'x' * 101)
            with patch.object(check, 'LIMIT', 100), self.assertRaises(ValueError):
                check.read_saved(path)

    def test_missing_capture_files_produce_unavailable_status(self):
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check.report(Path(folder)), 1)
        self.assertIn('Unavailable:', output.getvalue())
        self.assertNotIn('"read_entry_wait": 0', output.getvalue())

    def test_freezer_log_title_cannot_be_spoofed_inside_an_rpc_error(self):
        good = '2026-11-03T15:11:38Z WARN [11-03|15:11:38] Slow chain freezer batch first=1 elapsed=2s'
        bad = '2026-11-03T15:11:38Z WARN [11-03|15:11:38] Served eth_call err="Slow chain freezer batch"'
        self.assertIsNotNone(check.FREEZER_LOG.match(good))
        self.assertIsNone(check.FREEZER_LOG.match(bad))


if __name__ == '__main__':
    unittest.main()
