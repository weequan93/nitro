#!/usr/bin/env python3
"""Inspect saved freezer/RPC stacks and pressure evidence; no live node access."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re


VERSION = '2026-11-04.2'
LIMIT = 8 * 1024**2
READ = re.compile(r'core/rawdb\.\(\*(?:chainFreezer|Freezer)\)\.ReadAncients\(')
WRITE = re.compile(r'core/rawdb\.\(\*(?:chainFreezer|Freezer)\)\.(?:[Mm]odifyAncients|TruncateHead|TruncateTail|Close)\(')
ENTRY_LOCK = re.compile(r'^sync\.\(\*RWMutex\)\.(?:R?Lock)\(')
ANSI = re.compile(r'\x1b\[[0-9;]*m')
FREEZER_LOG = re.compile(
    r'^(?:\S+\s+)?(?:INFO|WARN|ERROR|CRIT)\s*\[[^]]+\]\s+'
    r'(?:Slow chain freezer batch|Chain freezer batch appended|Error in block freeze operation)\b'
)


def read_saved(path):
    with path.open('rb') as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('File exceeds 8 MiB; no counts inferred from a partial dump')
    return data.decode(errors='replace')


def freezer_stage(block):
    """Distinguish entry-lock wait from a callback blocked on another inner lock."""
    frames = [line.strip() for line in block.splitlines()[1:]
              if line and not line[0].isspace() and not line.startswith('created by ')]
    for index, frame in enumerate(frames):
        mode = 'read' if READ.search(frame) else 'mutation' if WRITE.search(frame) else None
        if mode:
            waiting = index > 0 and ENTRY_LOCK.match(frames[index - 1]) is not None
            return mode + ('_entry_wait' if waiting else '_callback_candidate')
    return None


def stacks(text):
    return [block for block in re.split(r'\n\s*\n', text)
            if re.match(r'^goroutine \d+ \[', block)]


def summarize(text):
    blocks = stacks(text)
    counts = Counter({'goroutines': len(blocks), 'read_entry_wait': 0,
                      'mutation_entry_wait': 0, 'read_callback_candidate': 0,
                      'mutation_callback_candidate': 0, 'SyncLogIndex_stacks': 0,
                      'GetLogs_stacks': 0})
    for block in blocks:
        stage = freezer_stage(block)
        if stage:
            counts[stage] += 1
        counts['SyncLogIndex_stacks'] += 'SyncLogIndex(' in block
        counts['GetLogs_stacks'] += 'eth/filters.(*FilterAPI).GetLogs(' in block
    return counts, blocks


def excerpt(text, maximum=5000, lines=64):
    selected = '\n'.join(text.splitlines()[:lines])
    if len(selected) > maximum:
        selected = selected[:maximum]
    print(selected)
    if len(selected) < len(text):
        print('[console excerpt clipped; complete data remains in the saved file]')


def report_stacks(name, text):
    counts, blocks = summarize(text)
    print('Stack counts:', json.dumps(counts, sort_keys=True))
    categories = (
        ('Candidate ancient callbacks (not proof of lock ownership)',
         [b for b in blocks if freezer_stage(b) in ('read_callback_candidate', 'mutation_callback_candidate')], 3),
        ('Representative reader waiting at entry lock',
         [b for b in blocks if freezer_stage(b) == 'read_entry_wait'], 1),
        ('Log-indexer stack', [b for b in blocks if '(*FilterMaps).indexerLoop(' in b], 1),
        ('Background chain-freezer stack', [b for b in blocks if '(*chainFreezer).freeze(' in b], 1),
    )
    printed = set()
    for label, matches, maximum in categories:
        print(f'\n{label}: {len(matches)} matches')
        selected = [b for b in matches if b.splitlines()[0] not in printed]
        for block in selected[:maximum]:
            printed.add(block.splitlines()[0])
            excerpt(block)
        if len(selected) > maximum:
            print(f'[additional candidates retained in {name}: {len(selected) - maximum}]')


def report(folder):
    failed = False
    print('Saved evidence:', folder)
    print('Counts are across each dump, not proven waiters on one mutex. Candidate callbacks are not ownership proof.')
    names = ('slow-rpc-trigger-goroutines.txt', 'goroutines-before.txt', 'goroutines-after.txt',
             'metrics.prom', 'logs-before.txt', 'logs-after.txt', 'iostat.txt', 'cpu-analysis.txt')
    for name in names:
        print('\nFILE:', name)
        try:
            text = read_saved(folder / name)
        except (OSError, ValueError) as exc:
            print('Unavailable:', type(exc).__name__ + ': ' + str(exc)[:220])
            failed = True
            continue
        if 'goroutines' in name:
            if not stacks(text):
                print('No goroutine headers found; stack counts unavailable.')
                failed = True
            else:
                report_stacks(name, text)
        elif name == 'metrics.prom':
            prefixes = ('chain_head_', 'l2chaindata_compact_', 'l2chaindata_ancient_',
                        'l2chaindata_stall_', 'l2chaindata_tables_level0_',
                        'arb_sequencer_queue_length', 'arb_sequencer_backlog')
            selected = [line for line in text.splitlines() if line.startswith(prefixes)]
            print('\n'.join(selected) if selected else 'Selected gauges unavailable.')
        elif name.startswith('logs-'):
            selected = [clean for line in text.splitlines()
                        if FREEZER_LOG.match(clean := ANSI.sub('', line))]
            print('Retained matching freezer log lines:', len(selected))
            for line in selected[-8:]:
                excerpt(line, maximum=1200, lines=1)
        elif name == 'iostat.txt':
            print('The first iostat report can be a since-boot average; use subsequent interval rows.')
            excerpt(text, maximum=22000, lines=180)
        else:
            print('CPU samples measure running work, not time waiting on locks or I/O.')
            excerpt(text, maximum=6000, lines=55)
    print('\nThese are saved-file excerpts. The trigger measures RPC persistence, not the time spent in one stack frame.')
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('folder', type=Path, help='Existing capture directory')
    args = parser.parse_args()
    return report(args.folder)


if __name__ == '__main__':
    raise SystemExit(main())
