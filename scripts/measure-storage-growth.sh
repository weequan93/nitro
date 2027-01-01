#!/usr/bin/env bash
# Track used space on the filesystem containing /data on the Docker host.
# Usage: ./scripts/measure-storage-growth.sh [path] [interval_seconds]
# Example: ./scripts/measure-storage-growth.sh /data 60 > /var/tmp/nitro-data-growth.csv
set -euo pipefail

if [[ $# -gt 2 ]]; then
  echo "Usage: $0 [PATH_ON_HOST] [INTERVAL_SECONDS]" >&2
  exit 2
fi

path=${1:-/data}
interval=${2:-60}
if [[ ! -e $path ]]; then
  echo "Path does not exist on this host: $path" >&2
  exit 2
fi
if [[ ! $interval =~ ^[1-9][0-9]*$ ]]; then
  echo "INTERVAL_SECONDS must be a positive integer" >&2
  exit 2
fi

used_kib() {
  # -P keeps the filesystem row on one line; -k reports 1024-byte blocks.
  df -Pk "$path" | awk 'NR == 2 { print $3 }'
}

baseline=$(used_kib)
if [[ ! $baseline =~ ^[0-9]+$ ]]; then
  echo "Could not read filesystem usage for $path" >&2
  exit 1
fi
previous=$baseline
printf 'timestamp_utc,used_kib,change_kib,total_growth_kib\n'
printf '%s,%s,0,0\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$baseline"

while :; do
  sleep "$interval"
  current=$(used_kib)
  if [[ ! $current =~ ^[0-9]+$ ]]; then
    echo "Could not read filesystem usage for $path" >&2
    exit 1
  fi
  printf '%s,%s,%s,%s\n' \
    "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
    "$current" "$((current - previous))" "$((current - baseline))"
  previous=$current
done
