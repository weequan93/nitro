#!/usr/bin/env python3
"""Read cache configuration sources, memory headroom and recent cache counters."""

import argparse
import csv
import json
import math
from pathlib import Path
import re
import subprocess
import time
import urllib.request


SETTINGS = (
    'execution.caching.trie-clean-cache', 'execution.caching.trie-dirty-cache',
    'execution.caching.database-cache', 'execution.caching.snapshot-cache',
    'execution.caching.archive', 'execution.caching.state-scheme',
    'execution.enable-prefetch-block', 'persistent.pebble.max-concurrent-compactions',
    'persistent.pebble.experimental.compaction-debt-concurrency',
    'persistent.freezer-max-batch-blocks',
)


def selected_settings(document):
    selected = {}
    for key in SETTINGS:
        value = document
        if key in document:
            value = document[key]
        else:
            for part in key.split('.'):
                value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            continue
        if key.endswith('state-scheme'):
            selected[key] = value if value in ('hash', 'path') else '<invalid scheme>'
        elif key.endswith(('archive', 'enable-prefetch-block')):
            selected[key] = str(value).lower() if str(value).lower() in ('true', 'false') else '<invalid boolean>'
        elif re.fullmatch(r'\d{1,20}', str(value)):
            selected[key] = int(value)
        else:
            selected[key] = '<invalid numeric setting>'
    return selected


def flags(arguments):
    selected = {}
    filenames = []
    for index, argument in enumerate(arguments):
        if not argument.startswith('--'):
            continue
        key, separator, value = argument[2:].partition('=')
        if not separator:
            value = arguments[index + 1] if index + 1 < len(arguments) and not arguments[index + 1].startswith('--') else 'true'
        if key in SETTINGS or key in ('conf.string', 'conf.env-prefix'):
            selected[key] = value
        elif key == 'conf.file':
            filenames.extend(next(csv.reader([value])))
        elif key.startswith('conf.s3.'):
            selected['remote_configuration_present'] = True
    return selected, filenames


def inspect_container(container):
    template = ('{"pid":{{.State.Pid}},"started":{{json .State.StartedAt}},'
                '"running":{{.State.Running}},"image":{{json .Config.Image}}}')
    raw = subprocess.check_output(['docker', 'inspect', '-f', template, container], text=True, timeout=5)
    result = json.loads(raw)
    if not result['running'] or result['pid'] <= 0:
        raise ValueError(f'{container} is not running')
    return result


def process_configuration(process):
    arguments = process.joinpath('cmdline').read_bytes().decode(errors='replace').split('\0')
    arguments = [argument for argument in arguments if argument]
    cli, filenames = flags(arguments)
    sources, errors, prefixes = [], [], []
    for filename in filenames:
        target = process / 'root' / filename.lstrip('/') if filename.startswith('/') else process / 'cwd' / filename
        try:
            document = json.loads(target.read_text())
            if not isinstance(document, dict):
                raise ValueError('Configuration is not an object')
            sources.append({'source': filename, 'values': selected_settings(document)})
            prefix = document.get('conf', {}).get('env-prefix')
            if prefix:
                prefixes.append(prefix)
        except (OSError, ValueError, AttributeError):
            errors.append('Could not read/parse configuration source: ' + filename)
    if cli.get('conf.string'):
        try:
            document = json.loads(cli['conf.string'])
            if not isinstance(document, dict):
                raise ValueError('Configuration is not an object')
            sources.append({'source': '--conf.string', 'values': selected_settings(document)})
            prefix = document.get('conf', {}).get('env-prefix')
            if prefix:
                prefixes.append(prefix)
        except (ValueError, AttributeError):
            errors.append('Could not parse --conf.string')
    sources.append({'source': 'process command-line flags', 'values': selected_settings(cli)})
    if cli.get('conf.env-prefix'):
        prefixes.append(cli['conf.env-prefix'])
    try:
        environment = dict(item.split('=', 1) for item in process.joinpath('environ').read_bytes().decode(errors='replace').split('\0') if '=' in item)
        for prefix in dict.fromkeys(value for value in prefixes if isinstance(value, str)):
            mapped = {key[len(prefix) + 1:].lower().replace('__', '-').replace('_', '.'): value
                      for key, value in environment.items() if key.startswith(prefix + '_')}
            values = selected_settings(mapped)
            if values:
                sources.append({'source': 'prefixed process environment', 'values': values})
        go_memory = {key: value if re.fullmatch(r'[A-Za-z0-9.]+', value) else '<unrecognized value>'
                     for key, value in environment.items() if key in ('GOGC', 'GOMEMLIMIT')}
    except OSError:
        errors.append('Process environment unavailable; overrides could not be inspected')
        go_memory = {}
    if cli.get('remote_configuration_present'):
        errors.append('Remote configuration is configured; only locally readable sources are inspected')
    return {'sources': sources, 'go_memory': go_memory, 'errors': errors}


def key_values(filename, kilobytes=False):
    result = {}
    for line in filename.read_text().splitlines():
        fields = line.replace(':', ' ').split()
        if len(fields) >= 2 and fields[1].isdigit():
            value = int(fields[1])
            result[fields[0]] = value * 1024 if kilobytes and len(fields) > 2 and fields[2] == 'kB' else value
    return result


def cgroup_memory(process, root=Path('/sys/fs/cgroup')):
    membership = next((line[3:] for line in process.joinpath('cgroup').read_text().splitlines() if line.startswith('0::')), None)
    if membership is None:
        raise ValueError('Unified cgroup memory membership unavailable')
    directory = root / membership.lstrip('/')
    levels = []
    while directory == root or root in directory.parents:
        if directory.joinpath('memory.current').exists():
            level = {'path': str(directory), 'current': int(directory.joinpath('memory.current').read_text()),
                     'max': directory.joinpath('memory.max').read_text().strip()}
            if directory.joinpath('memory.events').exists():
                counters = key_values(directory / 'memory.events')
                level['oom'] = counters.get('oom')
                level['oom_kill'] = counters.get('oom_kill')
            levels.append(level)
        if directory == root:
            break
        directory = directory.parent
    if not levels:
        raise ValueError('No readable memory.current counters in cgroup ancestry')
    return levels


def container_readout(container):
    info = inspect_container(container)
    process = Path('/proc') / str(info['pid'])
    output = dict(info)
    try:
        output['configuration'] = process_configuration(process)
    except OSError as exc:
        output['configuration_error'] = str(exc)
    try:
        status = key_values(process / 'status', True)
        output['native_rss_bytes'] = status.get('VmRSS')
        output['native_swap_bytes'] = status.get('VmSwap')
        output['cgroups'] = cgroup_memory(process)
    except (OSError, ValueError) as exc:
        output['memory_error'] = str(exc)
    return output


def fetch_metrics(url):
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with client.open(url.rstrip('/') + '/debug/metrics/prometheus', timeout=5) as response:
        text = response.read().decode()
    result = {}
    prefixes = ('hashdb_memcache_', 'l2chaindata_cache_', 'l2chaindata_tables_level0_sublevels',
                'l2chaindata_compact_debt', 'l2chaindata_compact_inprogress', 'l2chaindata_compact_writedelay_counter')
    for line in text.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].startswith(prefixes):
            try:
                value = float(fields[1])
                if math.isfinite(value):
                    result[fields[0]] = value
            except ValueError:
                pass
    if not result:
        raise ValueError('No selected metrics returned by the endpoint')
    return result


def counter_deltas(before, after):
    names = ('hashdb_memcache_clean_hit', 'hashdb_memcache_clean_miss',
             'hashdb_memcache_dirty_hit', 'hashdb_memcache_dirty_miss',
             'l2chaindata_cache_block_hit', 'l2chaindata_cache_block_miss')
    return {key: after[key] - before[key] if after[key] >= before[key] else None
            for key in names if key in before and key in after}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--forwarder', default='forwarder-nitro-1')
    parser.add_argument('--main', default='main-nitro-1')
    parser.add_argument('--metrics', default='http://127.0.0.1:6270')
    parser.add_argument('--sample-seconds', type=float, default=15)
    args = parser.parse_args()
    if not math.isfinite(args.sample_seconds) or not 3 <= args.sample_seconds <= 30:
        parser.error('--sample-seconds must be between 3 and 30')
    memory = key_values(Path('/proc/meminfo'), True)
    print('Read-only cache inspection. Configuration sources below are declarations, not a verified merged runtime config.', flush=True)
    print('Host memory GiB:', {key: round(memory[key] / 2**30, 3) for key in ('MemTotal', 'MemAvailable', 'SwapTotal', 'SwapFree') if key in memory}, flush=True)
    forwarder = None
    for name in (args.main, args.forwarder):
        try:
            data = container_readout(name)
            print(name + ': ' + json.dumps(data, sort_keys=True), flush=True)
            if name == args.forwarder:
                forwarder = data
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(name + ': inspection unavailable: ' + str(exc), flush=True)
    if forwarder is None:
        parser.exit(1, 'Forwarder inspection failed.\n')
    print('Sampling forwarder cache counters for ' + str(args.sample_seconds) + ' seconds...', flush=True)
    try:
        before = fetch_metrics(args.metrics)
        start = time.monotonic()
        time.sleep(args.sample_seconds)
        after = fetch_metrics(args.metrics)
        current = inspect_container(args.forwarder)
        if (current['pid'], current['started']) != (forwarder['pid'], forwarder['started']):
            raise ValueError('Forwarder restarted during inspection; counters not compared')
        print('Cache counter interval seconds:', round(time.monotonic() - start, 3))
        print('Counter increments (null means reset):', json.dumps(counter_deltas(before, after), sort_keys=True))
        print('Latest selected forwarder metrics:', json.dumps(after, sort_keys=True))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, 'Cache sampling unavailable: ' + str(exc) + '\n')
    print('Hashdb clean misses count successful database fallbacks; Pebble may satisfy them from its own cache.')
    print('Hashdb counters cover all trie databases in this process; this short interval is not a lag-specific trace.')
    print('Source defaults for reference only: clean trie=600 MiB, dirty trie=1024 MiB, database=2048 MiB, snapshot=400 MiB.')
    print('The database-cache setting is used for both l2chaindata and wasm databases; account for both when changing it.')


if __name__ == '__main__':
    main()
