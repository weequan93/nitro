#!/usr/bin/env bash
# Paste this whole file into the server terminal, or save and run it with bash.
# Reads local configuration and existing samples; does not benchmark or change anything.
python3 - <<'RPC_STORAGE_CHECK_PY'
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess

CONTAINER = 'main-nitro-1'
MONITOR = Path('/data/rpc-timeout-captures/monitor')


def command(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=8)
        if result.returncode:
            return None, (result.stderr.strip() or f'exit {result.returncode}')[:250]
        return result.stdout.strip(), None
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)[:250]


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


print('Read-only storage check UTC:', datetime.now(timezone.utc).isoformat())
print('\nPlatform / devices:')
cloud, cloud_error = command(['cloud-id'])
print('cloud-id:', cloud or read('/run/cloud-init/cloud-id') or 'unavailable')
for name in ('sys_vendor', 'product_name'):
    print('DMI ' + name + ':', read('/sys/class/dmi/id/' + name) or 'unavailable')
for argv in (['findmnt', '-T', '/data', '-o', 'SOURCE,FSTYPE,TARGET'],
             ['lsblk', '-d', '-o', 'NAME,MAJ:MIN,SIZE,MODEL,ROTA']):
    output, error = command(argv)
    print(output if output is not None else 'Unavailable: ' + error)

print('\nDocker I/O configuration:')
output, error = command(['docker', 'inspect', CONTAINER])
container = None
try:
    if output:
        container = json.loads(output)[0]
except (ValueError, IndexError, TypeError):
    error = 'Unexpected docker inspect response'
if container:
    config = container.get('HostConfig', {})
    for key in ('BlkioWeight', 'BlkioDeviceReadBps', 'BlkioDeviceWriteBps',
                'BlkioDeviceReadIOps', 'BlkioDeviceWriteIOps', 'BlkioWeightDevice'):
        print(key + ':', json.dumps(config.get(key)))
    pid = container.get('State', {}).get('Pid', 0)
    print('Container PID:', pid)
    print('\nInherited cgroup I/O configuration (container to root):')
    memberships = read(f'/proc/{pid}/cgroup') if pid else None
    if not memberships:
        print('Unavailable: cannot read container cgroup membership')
    mounts = (read('/proc/mounts') or '').splitlines()
    seen = set()
    found_io_files = False
    for entry in (memberships or '').splitlines():
        _, controllers, relative = entry.split(':', 2)
        if controllers and 'blkio' not in controllers.split(','):
            continue
        if not controllers:
            base = Path('/sys/fs/cgroup')
            names = ('io.max', 'io.weight', 'io.latency')
        else:
            candidates = [line.split()[1] for line in mounts
                          if len(line.split()) > 3 and line.split()[2] == 'cgroup'
                          and 'blkio' in line.split()[3].split(',')]
            if not candidates:
                print('Unavailable: blkio mount not found')
                continue
            base = Path(candidates[0])
            names = ('blkio.throttle.read_bps_device', 'blkio.throttle.write_bps_device',
                     'blkio.throttle.read_iops_device', 'blkio.throttle.write_iops_device',
                     'blkio.weight')
        base = base.resolve()
        directory = (base / relative.lstrip('/')).resolve()
        if directory != base and base not in directory.parents:
            print('Unavailable: cgroup path lies outside the host mount')
            continue
        while True:
            for name in names:
                file = directory / name
                if str(file) in seen:
                    continue
                seen.add(str(file))
                value = read(file)
                if value is not None:
                    found_io_files = True
                    print(str(file) + ': ' + (value.replace('\n', '; ') or '(empty)'))
            if directory == base:
                break
            directory = directory.parent
    if memberships and not found_io_files:
        print('No supported cgroup I/O controller files were located.')
else:
    print('Unavailable:', error or 'container not found')

print('\nSaved vdb measurements from the last 20 minutes:')
now = datetime.now(timezone.utc)
cutoff = now - timedelta(minutes=20)
groups = defaultdict(list)
errors = skipped = 0
for day in sorted({now.date(), cutoff.date()}):
    path = MONITOR / ('samples-' + day.isoformat() + '.jsonl')
    if not path.exists():
        continue
    with path.open() as stream:
        for line in stream:
            try:
                record = json.loads(line)
                stamp = datetime.fromisoformat(record['utc'])
                if stamp < cutoff or stamp > now or record.get('device') != 'vdb':
                    continue
                if record.get('metrics_error'):
                    errors += 1
                    continue
                active = record['metrics'].get('l2chaindata_compact_inprogress')
                host = record['host']
                if active is None or host.get('read_MB_s') is None or host.get('write_MB_s') is None:
                    skipped += 1
                    continue
                groups['active compactions' if active > 0 else 'no active compactions'].append(record)
            except (ValueError, KeyError, TypeError):
                skipped += 1


def summary(values):
    return f'{min(values):.2f} / {sum(values) / len(values):.2f} / {max(values):.2f}' if values else 'unavailable'


for label, samples in sorted(groups.items()):
    hosts = [sample['host'] for sample in samples]
    totals = [host['read_MB_s'] + host['write_MB_s'] for host in hosts]
    print(f'{label}: {len(samples)} samples; UTC {samples[0]["utc"]} to {samples[-1]["utc"]}')
    print('  Combined decimal MB/s min / mean / max:', summary(totals))
    print('  Samples in 195..205 MB/s:', sum(195 <= total <= 205 for total in totals))
    for key, label in (('read_await_ms', 'Read await ms'), ('write_await_ms', 'Write await ms'),
                       ('avg_queue', 'Average I/O queue'), ('cpu_iowait_percent', 'Host CPU iowait %')):
        print('  ' + label + ' min / mean / max:', summary([host[key] for host in hosts if host.get(key) is not None]))
if not groups:
    print('No usable recent samples found; keep collector .7 running.')
print(f'Metrics error samples: {errors}; missing/malformed samples: {skipped}')
print('Compaction grouping uses the instantaneous scrape count; host rates average the preceding interval.')
print('\nInterpretation: numeric rbps/wbps or riops/wiops in io.max are local ceilings.')
print('Empty/all-max limits mean no explicit limit in those files; weights set relative priority.')
print('Cloud-volume and VM/storage-path limits may still apply outside the guest OS.')
print('The measured range alone cannot establish the provisioned cloud limit.')
RPC_STORAGE_CHECK_PY
