import gzip
import importlib.util
import unittest
from pathlib import Path


spec = importlib.util.spec_from_file_location(
    'cpu_pprof_summary', Path(__file__).resolve().parents[1] / 'summarize-cpu-pprof.py')
summary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(summary)


def varint(value):
    encoded = bytearray()
    while value >= 128:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def field(number, value):
    if isinstance(value, int):
        return varint(number << 3) + varint(value)
    if isinstance(value, str):
        value = value.encode()
    return varint((number << 3) | 2) + varint(len(value)) + value


def fixture(packed=True):
    strings = ['', 'samples', 'count', 'cpu', 'nanoseconds',
               'leaf', 'hashdb.Commit', 'parent', 'other', 'inlined']
    result = field(1, field(1, 1) + field(2, 2))
    result += field(1, field(1, 3) + field(2, 4))
    for index, name in enumerate(strings):
        result += field(6, name)
    for fid, name in ((1, 5), (2, 6), (3, 7), (4, 8), (5, 9)):
        result += field(5, field(1, fid) + field(2, name))
    for lid, function_ids in ((1, [1]), (2, [2]), (3, [3]),
                               (4, [4]), (5, [5, 1])):
        body = field(1, lid)
        for fid in function_ids:
            body += field(4, field(1, fid) + field(2, 10))
        result += field(4, body)
    for locations, values in (([1, 2, 2, 3], [5, 50_000_000]),
                              ([4, 3], [3, 30_000_000]),
                              ([5, 2, 3], [2, 20_000_000])):
        if packed:
            body = field(1, b''.join(varint(n) for n in locations))
            body += field(2, b''.join(varint(n) for n in values))
        else:
            body = b''.join(field(1, n) for n in locations)
            body += b''.join(field(2, n) for n in values)
        result += field(2, body)
    result += field(9, 1_791_881_427_080_000_000) + field(10, 15_000_000_000)
    return result


class CpuPprofSummaryTests(unittest.TestCase):
    def test_cpu_units_scope_and_recursive_deduplication(self):
        result = summary.summarize(gzip.compress(fixture()), 'hashdb.Commit')
        self.assertEqual(result['total_cpu_ns'], 100_000_000)
        self.assertEqual(result['focus_cpu_ns'], 70_000_000)
        self.assertEqual(result['duration_ns'], 15_000_000_000)
        self.assertEqual(result['focus_cumulative']['hashdb.Commit'], 70_000_000)
        self.assertNotIn('parent', result['focus_cumulative'])
        self.assertNotIn('other', result['focus_flat'])

    def test_leaf_first_inline_order(self):
        result = summary.summarize(fixture(), 'hashdb.Commit')
        self.assertEqual(result['focus_flat']['inlined'], 20_000_000)
        self.assertEqual(result['focus_flat']['leaf'], 50_000_000)
        self.assertEqual(result['focus_cumulative']['leaf'], 70_000_000)

    def test_unpacked_and_packed_fields_agree(self):
        self.assertEqual(summary.summarize(fixture(True), 'hashdb.Commit'),
                         summary.summarize(fixture(False), 'hashdb.Commit'))

    def test_recursive_commit_counts_without_public_outer_frame(self):
        # Go CPU stacks can end within recursion before the public Commit frame.
        data = fixture().replace(b'hashdb.Commit', b'hashdb.commit')
        result = summary.summarize(data, 'hashdb.Commit')
        self.assertEqual(result['focus_cpu_ns'], 70_000_000)
        self.assertEqual(result['focus_cumulative']['hashdb.commit'], 70_000_000)

    def test_non_cpu_profile_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'CPU profile'):
            summary.summarize(fixture().replace(b'cpu', b'foo'), 'hashdb.Commit')

    def test_truncated_or_invalid_varints_are_rejected(self):
        for data in (b'\x80', b'\x80' * 10, b'\x80' * 9 + b'\x02'):
            with self.subTest(data=data), self.assertRaises(ValueError):
                summary.varint(data, 0)
        with self.assertRaisesRegex(ValueError, 'Truncated protobuf field'):
            summary.message(field(1, b'hello')[:-1])

    def test_unknown_fixed_fields_do_not_change_summary(self):
        original = fixture()
        additions = varint((31 << 3) | 1) + b'\0' * 8
        additions += varint((32 << 3) | 5) + b'\0' * 4
        self.assertEqual(summary.summarize(original, 'hashdb.Commit'),
                         summary.summarize(original + additions, 'hashdb.Commit'))


if __name__ == '__main__':
    unittest.main()
