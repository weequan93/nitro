#!/usr/bin/env python3
"""Summarize a Go CPU pprof with the Python standard library.

Wire schema: https://github.com/google/pprof/blob/main/proto/profile.proto
This reader uses embedded function names and does not symbolize native addresses.
It reports sampled CPU activity, not wall time or I/O wait. Focus matching is
case-insensitive so the hashdb Commit and recursive commit frames both count
when deep recursion clips the outer caller from Go CPU samples.
"""

import argparse
import gzip
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError('Truncated protobuf varint')
        byte = data[offset]
        offset += 1
        if shift == 63 and byte > 1:
            raise ValueError('Protobuf varint exceeds 64 bits')
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, offset
    raise ValueError('Invalid protobuf varint')


def message(data):
    result = defaultdict(list)
    offset = 0
    while offset < len(data):
        tag, offset = varint(data, offset)
        number, wire = tag >> 3, tag & 7
        if not number:
            raise ValueError('Invalid protobuf field number')
        if wire == 0:
            value, offset = varint(data, offset)
        elif wire in (1, 2, 5):
            if wire == 2:
                length, offset = varint(data, offset)
            else:
                length = 8 if wire == 1 else 4
            if offset + length > len(data):
                raise ValueError('Truncated protobuf field')
            value = data[offset:offset + length]
            offset += length
        else:
            raise ValueError('Unsupported protobuf wire type: ' + str(wire))
        result[number].append(value)
    return result


def numbers(values):
    result = []
    for value in values:
        if isinstance(value, int):
            result.append(value)
        else:
            offset = 0
            while offset < len(value):
                number, offset = varint(value, offset)
                result.append(number)
    return result


def one(fields, number, default=0):
    return fields.get(number, [default])[0]


def summarize(data, focus):
    if data.startswith(b'\x1f\x8b'):
        data = gzip.decompress(data)
    profile = message(data)
    strings = [value.decode('utf-8') for value in profile.get(6, [])]
    if not strings or strings[0] != '':
        raise ValueError('Invalid pprof string table')

    def string(index):
        if not isinstance(index, int) or not 0 <= index < len(strings):
            raise ValueError('Invalid pprof string-table index')
        return strings[index]

    types = []
    for value in profile.get(1, []):
        fields = message(value)
        types.append((string(one(fields, 1)), string(one(fields, 2))))
    try:
        cpu_index = types.index(('cpu', 'nanoseconds'))
    except ValueError:
        raise ValueError('Expected a CPU profile with cpu/nanoseconds samples')

    functions = {}
    for value in profile.get(5, []):
        fields = message(value)
        identifier = one(fields, 1)
        if not identifier or identifier in functions:
            raise ValueError('Invalid or duplicate pprof function ID')
        functions[identifier] = (string(one(fields, 2)) or
                                 string(one(fields, 3)) or '[function ' + str(identifier) + ']')

    locations = {}
    for value in profile.get(4, []):
        fields = message(value)
        identifier = one(fields, 1)
        if not identifier or identifier in locations:
            raise ValueError('Invalid or duplicate pprof location ID')
        frames = []
        for line in fields.get(4, []):
            function = one(message(line), 1)
            if function not in functions:
                raise ValueError('Location references a missing function')
            frames.append(functions[function])
        locations[identifier] = frames or ['[address ' + hex(one(fields, 3)) + ']']

    result = {'start_ns': one(profile, 9), 'duration_ns': one(profile, 10),
              'total_cpu_ns': 0, 'focus_cpu_ns': 0, 'samples': 0,
              'all_flat': Counter(), 'focus_flat': Counter(), 'focus_cumulative': Counter()}
    for value in profile.get(2, []):
        fields = message(value)
        values = numbers(fields.get(2, []))
        if len(values) != len(types):
            raise ValueError('Sample value count differs from sample types')
        cpu = values[cpu_index]
        if cpu >= 1 << 63:
            raise ValueError('Negative CPU sample value')
        stack = []
        for location in numbers(fields.get(1, [])):
            if location not in locations:
                raise ValueError('Sample references a missing location')
            stack.extend(locations[location])
        if not stack:
            stack = ['[empty stack]']
        result['samples'] += 1
        result['total_cpu_ns'] += cpu
        result['all_flat'][stack[0]] += cpu
        indices = [i for i, name in enumerate(stack) if focus.casefold() in name.casefold()]
        if indices:
            result['focus_cpu_ns'] += cpu
            result['focus_flat'][stack[0]] += cpu
            # Retain the focused caller and callees; omit its higher callers.
            # Count each recursive function once per sample.
            for name in set(stack[:max(indices) + 1]):
                result['focus_cumulative'][name] += cpu
    return result


def print_table(title, values, total, top):
    print('\n' + title)
    if not total:
        print('(no sampled CPU in this scope)')
        return
    print('  CPU seconds    percent  function')
    for name, value in values.most_common(top):
        print(f'{value / 1e9:13.3f} {value / total * 100:9.2f}%  {name}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profile', type=Path)
    parser.add_argument('--focus', default='triedb/hashdb.(*Database).Commit',
                        help='case-insensitive function-name substring, including recursive commit')
    parser.add_argument('--top', type=int, default=15)
    args = parser.parse_args()
    if args.top < 1:
        parser.error('--top must be positive')
    result = summarize(args.profile.read_bytes(), args.focus)
    print('Profile:', args.profile)
    if result['start_ns']:
        start = datetime.fromtimestamp(result['start_ns'] / 1e9, timezone.utc)
        end = datetime.fromtimestamp((result['start_ns'] + result['duration_ns']) / 1e9, timezone.utc)
        print('Window UTC:', start.isoformat(), 'to', end.isoformat())
    print('Elapsed seconds:', round(result['duration_ns'] / 1e9, 3))
    print('Sampled CPU seconds, all threads:', round(result['total_cpu_ns'] / 1e9, 3))
    print('Focus:', args.focus)
    print('Sampled CPU seconds in focus:', round(result['focus_cpu_ns'] / 1e9, 3))
    print_table('All threads: flat CPU', result['all_flat'], result['total_cpu_ns'], args.top)
    print_table('Focused commit: flat CPU', result['focus_flat'], result['focus_cpu_ns'], args.top)
    print_table('Focused commit: cumulative CPU', result['focus_cumulative'], result['focus_cpu_ns'], args.top)
    print('\nCumulative rows overlap. CPU seconds represent sampled activity, not elapsed time.')
    print('A capture spanning recovery also includes work after the pause.')


if __name__ == '__main__':
    main()
