#!/usr/bin/env bash
# Continuously record filesystem growth.  This collector does not run du and
# is therefore cheap enough to leave running on a production validator.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: nitro-disk-growth-monitor.sh [--path PATH] [--interval SECONDS] [--output FILE]

Examples:
  nitro-disk-growth-monitor.sh --path /data --output /var/log/nitro-disk/growth.csv
  nitro-disk-growth-monitor.sh --path /data_test --interval 60 --output /var/log/nitro-disk/growth.csv
EOF
}

path=/data
interval=60
output=/var/tmp/nitro-disk/growth.csv
while (($#)); do
  case "$1" in
    --path) path=${2:?missing value for --path}; shift 2 ;;
    --interval) interval=${2:?missing value for --interval}; shift 2 ;;
    --output) output=${2:?missing value for --output}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done
[[ -e "$path" ]] || { echo "path does not exist: $path" >&2; exit 2; }
[[ "$interval" =~ ^[1-9][0-9]*$ ]] || { echo "interval must be a positive integer" >&2; exit 2; }
mkdir -p -- "$(dirname -- "$output")"
if command -v flock >/dev/null 2>&1; then
  exec 9>"$output.lock"
  flock -n 9 || { echo "another growth monitor already owns $output" >&2; exit 1; }
else
  echo "warning: flock is unavailable; do not start a second monitor for $output" >&2
fi

df_row() {
  # -k is available on Linux and macOS; convert 1024-byte blocks to bytes.
  df -P -k -- "$path" | awk 'NR == 2 {gsub(/%/, "", $5); print $2 * 1024, $3 * 1024, $4 * 1024, $5}'
}

if [[ ! -s "$output" ]]; then
  printf 'timestamp_utc,filesystem_bytes,used_bytes,available_bytes,used_percent,delta_used_bytes,used_bytes_per_hour\n' >>"$output"
fi

previous_used=
previous_epoch=
while :; do
  row=$(df_row) || { echo "df failed for $path" >&2; sleep "$interval"; continue; }
  read -r filesystem_bytes used_bytes available_bytes used_percent <<<"$row"
  [[ "$used_bytes" =~ ^[0-9]+$ ]] || { echo "invalid df output: $row" >&2; sleep "$interval"; continue; }
  now_epoch=$(date +%s)
  timestamp=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
  delta=0
  rate=0
  if [[ -n "$previous_used" && "$now_epoch" -gt "$previous_epoch" ]]; then
    delta=$((used_bytes - previous_used))
    rate=$((delta * 3600 / (now_epoch - previous_epoch)))
  fi
  printf '%s,%s,%s,%s,%s,%s,%s\n' \
    "$timestamp" "$filesystem_bytes" "$used_bytes" "$available_bytes" \
    "$used_percent" "$delta" "$rate" >>"$output"
  previous_used=$used_bytes
  previous_epoch=$now_epoch
  sleep "$interval"
done
