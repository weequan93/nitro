#!/usr/bin/env bash
# Periodically attribute storage growth to Nitro databases, ancients, Docker,
# containerd, and Pebble metrics.  This is read-only.  du is intentionally run
# less often because scanning a multi-terabyte database is expensive.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: nitro-disk-reason-monitor.sh [options]

Options:
  --root PATH             Filesystem root (default: /data)
  --validator-dir PATH    Nitro host directory (auto-discovered if omitted)
  --metrics-url URL       Nitro metrics endpoint (default: http://127.0.0.1:6070)
  --container NAME        Docker container to sample (optional)
  --interval SECONDS      Sampling interval (default: 300)
  --du-interval SECONDS   Full du scan interval (default: 1800)
  --output FILE           CSV output (default: /var/tmp/nitro-disk/reasons.csv)

Run one instance for each validator/filesystem.  The output is append-only.
EOF
}

root=/data
validator_dir=
metrics_url=http://127.0.0.1:6070
container=
interval=300
du_interval=1800
output=/var/tmp/nitro-disk/reasons.csv
while (($#)); do
  case "$1" in
    --root) root=${2:?missing value for --root}; shift 2 ;;
    --validator-dir) validator_dir=${2:?missing value for --validator-dir}; shift 2 ;;
    --metrics-url) metrics_url=${2:?missing value for --metrics-url}; shift 2 ;;
    --container) container=${2:?missing value for --container}; shift 2 ;;
    --interval) interval=${2:?missing value for --interval}; shift 2 ;;
    --du-interval) du_interval=${2:?missing value for --du-interval}; shift 2 ;;
    --output) output=${2:?missing value for --output}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done
for value in "$interval" "$du_interval"; do
  [[ "$value" =~ ^[1-9][0-9]*$ ]] || { echo "intervals must be positive integers" >&2; exit 2; }
done
[[ -d "$root" ]] || { echo "root does not exist: $root" >&2; exit 2; }
if [[ -z "$validator_dir" ]]; then
  for candidate in "$root/validator" "$root/validator_test"; do
    if [[ -d "$candidate" ]]; then validator_dir=$candidate; break; fi
  done
fi
[[ -n "$validator_dir" && -d "$validator_dir" ]] || {
  echo "provide --validator-dir; could not find validator directory below $root" >&2; exit 2;
}
mkdir -p -- "$(dirname -- "$output")"
if command -v flock >/dev/null 2>&1; then
  exec 9>"$output.lock"
  flock -n 9 || { echo "another reason monitor already owns $output" >&2; exit 1; }
else
  echo "warning: flock is unavailable; do not start a second monitor for $output" >&2
fi

find_db() {
  find "$validator_dir" -xdev -type d -name l2chaindata -print -quit 2>/dev/null || true
}
db_dir=$(find_db)
nitro_dir=$(dirname -- "$db_dir")
[[ "$db_dir" != . ]] || db_dir=
[[ -n "$db_dir" ]] && nitro_dir=$(dirname -- "$db_dir")

bytes_for() {
  local target=$1
  [[ -e "$target" ]] || { printf '0'; return; }
  # -k is available on Linux and macOS; convert 1024-byte blocks to bytes.
  du -x -k -s -- "$target" 2>/dev/null | awk 'NR == 1 {print $1 * 1024; found=1} END {if (!found) print 0}'
}

metric() {
  local name=$1
  [[ -n "$metrics_text" ]] || { printf ''; return; }
  awk -v wanted="$name" '$1 == wanted || $1 ~ ("^" wanted "\\{") {print $2; exit}' <<<"$metrics_text"
}

csv_quote() {
  local value=$1
  value=${value//\"/\"\"}
  printf '"%s"' "$value"
}

if [[ ! -s "$output" ]]; then
  printf 'timestamp_utc,filesystem_used_bytes,filesystem_available_bytes,validator_bytes,l2chaindata_bytes,ancients_bytes,arbitrumdata_bytes,docker_bytes,containerd_bytes,l2chaindata_disk_size_bytes,l2chaindata_compact_debt_bytes,l2chaindata_compact_inprogress,l2chaindata_compact_writedelay_counter,validated_messages,inbox_messages,memory_available_bytes,du_seconds,du_status,docker_stats\n' >>"$output"
fi

last_du=0
validator_bytes=0
db_bytes=0
ancients_bytes=0
arbitrumdata_bytes=0
docker_bytes=0
containerd_bytes=0
du_status=not_run
while :; do
  started=$(date +%s)
  df_values=$(df -P -k -- "$root" | awk 'NR == 2 {print $3 * 1024, $4 * 1024}')
  read -r fs_used fs_available <<<"$df_values"
  now=$(date +%s)
  if ((now - last_du >= du_interval)); then
    du_status=ok
    du_started=$(date +%s)
    validator_bytes=$(bytes_for "$validator_dir") || du_status=error
    db_bytes=$(bytes_for "$db_dir") || du_status=error
    ancients_bytes=$(bytes_for "$db_dir/ancients") || du_status=error
    arbitrumdata_bytes=$(bytes_for "$nitro_dir/arbitrumdata") || du_status=error
    docker_bytes=$(bytes_for "$root/docker") || du_status=error
    containerd_bytes=$(bytes_for "$root/containerd") || du_status=error
    du_elapsed=$(( $(date +%s) - du_started ))
    du_status="${du_status}:${du_elapsed}s"
    last_du=$now
  else
    du_elapsed=0
    du_status="cached:${du_status}"
  fi

  memory_available=$(awk '/^MemAvailable:/ {print $2 * 1024; exit}' /proc/meminfo 2>/dev/null || printf '0')
  metrics_text=
  if [[ -n "$metrics_url" ]]; then
    metrics_text=$(curl -fsS --max-time 8 "$metrics_url/debug/metrics/prometheus" 2>/dev/null || true)
  fi
  stats=
  if [[ -n "$container" ]] && command -v docker >/dev/null 2>&1; then
    stats=$(docker stats --no-stream --format '{{.Name}} mem={{.MemUsage}} cpu={{.CPUPerc}}' "$container" 2>/dev/null || true)
  fi
  printf '%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s\n' \
    "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$fs_used" "$fs_available" \
    "$validator_bytes" "$db_bytes" "$ancients_bytes" "$arbitrumdata_bytes" \
    "$docker_bytes" "$containerd_bytes" "$(metric l2chaindata_disk_size)" \
    "$(metric l2chaindata_compact_debt)" "$(metric l2chaindata_compact_inprogress)" \
    "$(metric l2chaindata_compact_writedelay_counter)" \
    "$(metric arb_validator_msg_count_validated)" "$(metric arb_inbox_latest_batch_message)" \
    "$memory_available" "$du_elapsed" "$du_status" "$(csv_quote "$stats")" >>"$output"
  elapsed=$(( $(date +%s) - started ))
  sleep_for=$((interval - elapsed))
  ((sleep_for > 0)) && sleep "$sleep_for"
done
