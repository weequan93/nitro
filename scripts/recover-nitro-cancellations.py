#!/usr/bin/env python3
"""Recover omitted cancellation details from bounded, immutable-ID Docker log reads."""

import argparse
from pathlib import Path
import re
import runpy


def main():
    directory = Path(__file__).resolve().parent
    try:
        audit = runpy.run_path(str(directory / 'inspect-nitro-cancellations.py'))
        reader = runpy.run_path(str(directory / 'check-nitro-rpc-gaps.py'))['bounded_read']
        parse = runpy.run_path(str(directory / 'nitro_health.py'))['log_event']
    except (OSError, KeyError, ImportError):
        raise SystemExit('Keep this file beside the three existing diagnostic helpers in /data/scripts/.')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--since', type=audit['stamp'], required=True)
    parser.add_argument('--until', type=audit['stamp'], required=True)
    parser.add_argument('--expected', type=int, default=98)
    parser.add_argument('--folder', type=Path, default=Path('/data/forwarder-lag-captures'))
    args = parser.parse_args()
    if not 0 < (args.until - args.since).total_seconds() <= 86400:
        parser.error('Select a positive window of at most 24 hours.')
    notes = []
    windows = list(audit['records'](args.folder, 'logs', args.since, args.until, 64 * 1024**2, notes))
    events, totals, _, _, _, _ = audit['cancellations'](windows, args.since, args.until, ('main', 'forwarder'))
    merged = {(event['node'], event['id']): event for event in events}
    print(f'Expected={args.expected}; journal count={sum(totals.values())}; retained details={len(merged)}', flush=True)
    remaining, tried = 32 * 1024**2, set()
    for window in windows:
        try:
            node = window['node']
            start, end = audit['stamp'](window['since']), audit['stamp'](window['until'])
            if node not in ('main', 'forwarder') or window.get('error'):
                continue
            if start < args.since or end > args.until or end <= start:
                continue
            retained = {event['id'] for event in window.get('rpc_events', window.get('events', []))
                        if isinstance(event, dict) and 'rpc_canceled' in event.get('kinds', [])}
            if len(retained) >= window['counts'].get('rpc_canceled', 0):
                continue
            identity = window['container_id']
            if not re.fullmatch(r'[0-9a-f]{64}', identity):
                notes.append('Missing/invalid immutable container ID; window not reread.')
                continue
            key = (identity, start, end)
            if key in tried:
                continue
            if len(tried) >= 8 or remaining <= 0:
                notes.append('Global Docker read budget reached; remaining windows omitted.')
                break
            tried.add(key)
            print(f'Rereading {node}: {audit["local"](start)} to {audit["local"](end)}; '
                  f'journal details={len(retained)}/{window["counts"].get("rpc_canceled", 0)}', flush=True)
            lines = [0]

            def consume(raw):
                lines[0] += 1
                event = parse(raw.decode(errors='replace'))
                if event and 'rpc_canceled' in event.get('kinds', []) and start <= audit['stamp'](event['utc']) < end:
                    merged[(node, event['id'])] = dict(event, node=node)

            limitations, size = reader([
                'docker', 'logs', '--timestamps', '--since', start.isoformat(),
                '--until', end.isoformat(), '--tail', '100000', identity,
            ], consume, timeout=15, byte_limit=remaining)
            remaining -= size
            notes.extend(limitations)
            if lines[0] >= 100000:
                notes.append('100000-line tail limit reached; raw read incomplete.')
            print(f'Raw lines={lines[0]}; read={size / 1024**2:.2f} MiB; '
                  f'details now={len(merged)}; read notes={limitations or "none"}', flush=True)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            notes.append(f'{type(exc).__name__}: window recovery unavailable.')
    ordered = sorted(merged.values(), key=lambda event: (audit['stamp'](event['utc']), event['node'], event['id']))
    audit['print_events'](ordered)
    print(f'\nExpected={args.expected}; journal count={sum(totals.values())}; recovered details={len(ordered)}')
    if len(ordered) != sum(totals.values()) or len(ordered) != args.expected:
        print('INCOMPLETE/MISMATCH: unavailable or rotated logs may prevent full recovery.')
    for note in dict.fromkeys(notes):
        print('Read note:', note)
    print('32 MiB total Docker budget, at most eight 15-second reads. '
          'Existing files/Docker logs only; no Nginx scan, RPC probes or service/config changes.')


if __name__ == '__main__':
    main()
