#!/usr/bin/env python3
"""Read the worst new lag episode, its saved timeline, CPU profile and stacks."""

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import runpy


def merged_episodes(events, api, since, until):
    merged = {}
    for event in events:
        try:
            observed = api['timestamp'](event.get('ended_utc') or event.get('detected_utc') or event['started_utc'])
            if observed <= until:
                merged.setdefault(event['episode_id'], {}).update(event)
        except (KeyError, TypeError, ValueError):
            continue
    selected = []
    for event in merged.values():
        try:
            if event.get('event') == 'recovered' and since <= api['timestamp'](event['started_utc']) <= until:
                selected.append(event)
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(selected, key=lambda event: event.get('peak_blocks', 0), reverse=True)


def capture_files(output, event):
    if not event.get('folder'):
        return None
    folder = Path(event['folder']).resolve()
    try:
        folder.relative_to(output.resolve())
    except ValueError:
        return None
    reports = sorted(folder.glob('diagnostics/*/report.txt'))
    return reports[-1].parent if reports else None


def describe(event):
    keys = ('episode_id', 'started_utc', 'ended_utc', 'observed_seconds', 'peak_blocks',
            'peak_timestamp_seconds', 'capture_status', 'folder', 'instances')
    return json.dumps({key: event[key] for key in keys if key in event}, sort_keys=True)


def fmt(value):
    return 'n/a' if value is None else f'{value:.2f}'


def timeline(output, event, api):
    begin = api['timestamp'](event['started_utc']) - timedelta(seconds=15)
    end = api['timestamp'](event['ended_utc']) + timedelta(seconds=15)
    rows = []
    malformed = 0
    for filename in sorted(output.glob('samples-*.jsonl')):
        day = filename.name[len('samples-'):-len('.jsonl')]
        if begin.date().isoformat() <= day <= end.date().isoformat():
            selected, errors = api['read_jsonl'](filename, lambda row: row if begin <= api['timestamp'](row['utc']) <= end else None)
            rows.extend(selected)
            malformed += errors
    print('\nWORST EPISODE TIMELINE; UTC; disk/CPU rates cover the preceding sample interval')
    print('UTC        lag inputGap pending mainStep fwdStep comp vdcMB/s readMs queue vdbMB/s iowait% trieDB/s')
    for row in sorted(rows, key=lambda item: api['timestamp'](item['utc'])):
        comp = api['comparison'](row)
        if comp is None:
            print(row['utc'], 'INVALID:', row.get('comparison'))
            continue
        main, forwarder = api['node'](row, 'main'), api['node'](row)
        main_metrics, metrics = main.get('metrics', {}), forwarder.get('metrics', {})
        main_input = main_metrics.get('arb_sequencenumber_latest')
        forwarder_input = metrics.get('arb_sequencenumber_latest')
        host = row.get('host_rates', {})
        disk, main_disk = host.get('vdc', {}), host.get('vdb', {})
        progress = row.get('progress', {})
        values = [comp['blocks'], main_input - forwarder_input if main_input is not None and forwarder_input is not None else None,
                  metrics.get('estimated_pending_execution'), progress.get('main', {}).get('head_delta'),
                  progress.get('forwarder', {}).get('head_delta'), metrics.get('l2chaindata_compact_inprogress'),
                  disk['read_MB_s'] + disk['write_MB_s'] if disk.get('read_MB_s') is not None and disk.get('write_MB_s') is not None else None,
                  disk.get('read_await_ms'), disk.get('avg_queue'),
                  main_disk['read_MB_s'] + main_disk['write_MB_s'] if main_disk.get('read_MB_s') is not None and main_disk.get('write_MB_s') is not None else None,
                  disk.get('cpu_iowait_percent'), progress.get('forwarder', {}).get('hashdb_memcache_clean_miss_per_second')]
        print(row['utc'][11:19], ' '.join(f'{fmt(value):>7}' for value in values))
    print('Malformed timeline records skipped:', malformed)


def stack_excerpt(folder):
    patterns = (
        ('execution', r'TransactionStreamer.*ExecuteNextMsg|ExecutionEngine.*digestMessageWithBlockMutex'),
        ('storage-root workers', r'StateDB.*IntermediateRoot\.func|stateObject.*update(?:Root|Trie)'),
        ('prefetch', r'subfetcher.*loop'),
        ('freezer', r'chainFreezer.*freeze'),
        ('RPC state reconstruction', r'rpcStateByBlockHash|StateAtBlock|stateAtBlock'),
        ('compaction', r'pebble.*(?:runCompaction|compact1|compactDiskTables|\)\.compact\()'),
    )
    for name in ('goroutines-before.txt', 'goroutines-after.txt'):
        source = folder / name
        print('\nSTACK FILE:', source)
        if not source.exists():
            print('Unavailable')
            continue
        stacks = [block for block in re.split(r'\n\s*\n', source.read_text(errors='replace')) if block.startswith('goroutine ')]
        for label, pattern in patterns:
            matches = [block for block in stacks if re.search(pattern, block)]
            if label in ('prefetch', 'compaction'):
                matches = [block for block in matches if not re.match(r'goroutine \d+ \[select(?:,|\])', block)]
            print(label + ':', len(matches), 'matching stacks; showing at most one')
            if matches:
                lines = matches[0].splitlines()
                frames = [line for line in lines[1:] if line and not line[0].isspace()]
                if len(frames) > 28:
                    frames = frames[:20] + ['... intermediate frames omitted ...'] + frames[-7:]
                print(lines[0])
                print('\n'.join(frames))


def cpu_excerpt(folder):
    profile = folder / 'cpu.pprof'
    helper = Path(__file__).with_name('summarize-cpu-pprof.py')
    print('\nCPU PROFILE:', profile)
    if not profile.exists() or not helper.exists():
        print('Profile or sibling CPU analyzer unavailable')
        return
    try:
        api = runpy.run_path(str(helper))
        result = api['summarize'](profile.read_bytes(), 'digestMessageWithBlockMutex')
        start = datetime.fromtimestamp(result['start_ns'] / 1e9, timezone.utc)
        print('Window UTC:', start.isoformat(), 'elapsed seconds:', fmt(result['duration_ns'] / 1e9))
        print('Forwarder sampled CPU seconds, all threads:', fmt(result['total_cpu_ns'] / 1e9))
        print('Top flat CPU functions:')
        for name, nanoseconds in result['all_flat'].most_common(10):
            print(f'{nanoseconds / 1e9:8.3f}s', name)
        print('CPU samples do not measure I/O/lock wait; asynchronous workers have separate stacks.')
    except Exception as exc:
        print('CPU analysis unavailable:', str(exc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    summary = runpy.run_path(str(Path(__file__).with_name('summarize-forwarder-lag.py')))
    parser.add_argument('--output', type=Path, default=Path('/data/forwarder-lag-captures'))
    parser.add_argument('--since', type=summary['timestamp'], required=True)
    parser.add_argument('--until', type=summary['timestamp'], default=datetime.now(timezone.utc))
    args = parser.parse_args()
    if args.until <= args.since:
        parser.error('--until must be after --since')
    journal = args.output / 'episodes.jsonl'
    if not journal.exists():
        parser.exit(1, 'Episode journal not found.\n')
    events, errors = summary['read_jsonl'](journal)
    episodes = merged_episodes(events, summary, args.since, args.until)
    print('Read-only episode analysis; startup carry-ins excluded; malformed journal lines:', errors)
    if not episodes:
        print('No recovered episodes starting in this window.')
        return
    worst = episodes[0]
    print('WORST NEW EPISODE:', describe(worst))
    timeline(args.output, worst, summary)
    captured = [(event, capture_files(args.output, event)) for event in episodes]
    captured = [(event, folder) for event, folder in captured if folder is not None]
    if not captured:
        print('\nNo completed diagnostic capture for these episodes. Journal skip reasons:')
        for event in episodes[:5]:
            print(describe(event))
        return
    target, folder = captured[0]
    if target['episode_id'] != worst['episode_id']:
        print('\nWORST EPISODE HAS NO COMPLETED CAPTURE. The following diagnostic files belong to a different episode:')
    print('\nSELECTED CAPTURE:', describe(target))
    print('Diagnostic folder:', folder)
    report = folder / 'report.txt'
    print('\n'.join(report.read_text(errors='replace').splitlines()[:24]))
    status = folder.parent.parent / 'capture.json'
    if status.exists():
        record = json.loads(status.read_text())
        print('Outer capture state:', record.get('state'), '; identity changed:', record.get('identity_changed'))
    cpu_excerpt(folder)
    stack_excerpt(folder)
    pidstat = folder / 'pidstat.txt'
    if pidstat.exists():
        print('\nPER-PROCESS I/O AVERAGES FROM THIS CAPTURE:')
        print('\n'.join(line for line in pidstat.read_text(errors='replace').splitlines() if line.startswith('Average:')))


if __name__ == '__main__':
    main()
