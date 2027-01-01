#!/usr/bin/env bash
# Launch periodic Nitro metrics collection on the node host in GNU screen.
set -euo pipefail

if [[ $# -gt 1 || "${1:-}" == "--help" ]]; then
  cat <<'EOF'
Usage: bash scripts/start-sync-metrics-screen.sh [output-directory]

Defaults: output=/var/tmp/nitro-sync-evidence, interval=15 seconds,
          RPC=127.0.0.1:8547, metrics=127.0.0.1:6070, pprof=127.0.0.1:6071.

Optional environment variables:
  NITRO_DIAG_RPC, NITRO_DIAG_METRICS, NITRO_DIAG_PPROF
  NITRO_DIAG_REFERENCE_RPC       Healthy peer on the same chain
  NITRO_DIAG_INTERVAL           Seconds between samples (default 15)
  NITRO_DIAG_SCREEN_SESSION     Session name (default nitro-metrics)
  NITRO_DIAG_KEEP_METRIC_FILES  Daily metrics files to keep (default 7)
  NITRO_DIAG_HARDWARE=1         Enable host and container resource collection
  NITRO_DIAG_CONTAINER          Docker container name
  NITRO_DIAG_DISK_PATH          Node data filesystem path
  NITRO_DIAG_PPROF_NETNS=1      Fetch pprof inside container with host nsenter/curl
  NITRO_DIAG_STALL_SECONDS      Unchanged-head trigger (default 120)
  NITRO_DIAG_CAPTURE_ON_IDLE=1  Capture an unchanged head without a reference
  NITRO_DIAG_BASELINE_INTERVAL  Seconds between goroutine dumps (default 0)
  NITRO_DIAG_COMPRESS=1         Compress daily metrics files

Writes collector.log, metrics/metrics-YYYY-MM-DD.jsonl (UTC), and snapshots.
EOF
  exit 0
fi

command -v screen >/dev/null || { echo "GNU screen is required." >&2; exit 1; }
command -v python3 >/dev/null || { echo "Python 3 is required." >&2; exit 1; }
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
collector="$script_dir/collect-sync-diagnostics.py"
if [[ ! -f "$collector" || ! -r "$collector" ]]; then
  printf 'Missing collector: %s\nCopy collect-sync-diagnostics.py into the same directory as this launcher.\n' "$collector" >&2
  exit 1
fi
session="${NITRO_DIAG_SCREEN_SESSION:-nitro-metrics}"
if [[ ! "$session" =~ ^[a-zA-Z0-9_-]+$ ]]; then
  echo "Session name must contain only letters, numbers, underscores or hyphens." >&2
  exit 1
fi

session_exists() {
  local sessions
  sessions="$(screen -ls 2>/dev/null || true)"
  awk -v name="$session" '
    $1 ~ /^[0-9]+\./ {
      entry = $1
      sub(/^[0-9]+\./, "", entry)
      if (entry == name) found = 1
    }
    END { exit !found }
  ' <<< "$sessions"
}

if session_exists; then
  echo "Screen session $session already exists. Inspect it before starting another collector." >&2
  exit 1
fi

output_dir="${1:-/var/tmp/nitro-sync-evidence}"
umask 077
mkdir -p -- "$output_dir"
output_dir="$(cd -- "$output_dir" && pwd)"
export NITRO_DIAG_JOB_LOG="$output_dir/collector.log"

args=(
  --rpc "${NITRO_DIAG_RPC:-http://127.0.0.1:8547}"
  --metrics "${NITRO_DIAG_METRICS:-http://127.0.0.1:6070}"
  --pprof "${NITRO_DIAG_PPROF:-http://127.0.0.1:6071}"
  --out "$output_dir"
  --interval "${NITRO_DIAG_INTERVAL:-15}"
  --metrics-log-dir "$output_dir/metrics"
  --keep-metric-files "${NITRO_DIAG_KEEP_METRIC_FILES:-7}"
)
if [[ -n "${NITRO_DIAG_REFERENCE_RPC:-}" ]]; then
  args+=(--reference-rpc "$NITRO_DIAG_REFERENCE_RPC")
fi
if [[ "${NITRO_DIAG_HARDWARE:-0}" == "1" ]]; then
  args+=(--hardware)
fi
if [[ -n "${NITRO_DIAG_CONTAINER:-}" ]]; then
  args+=(--container "$NITRO_DIAG_CONTAINER")
fi
if [[ -n "${NITRO_DIAG_DISK_PATH:-}" ]]; then
  args+=(--disk-path "$NITRO_DIAG_DISK_PATH")
fi
if [[ "${NITRO_DIAG_PPROF_NETNS:-0}" == "1" ]]; then
  args+=(--pprof-netns)
fi
if [[ "${NITRO_DIAG_CAPTURE_ON_IDLE:-0}" == "1" ]]; then
  args+=(--capture-on-idle --capture-on-rpc-error)
fi
if [[ "${NITRO_DIAG_COMPRESS:-0}" == "1" ]]; then
  args+=(--compress-metrics-log)
fi
args+=(--stall-seconds "${NITRO_DIAG_STALL_SECONDS:-120}"
       --baseline-interval "${NITRO_DIAG_BASELINE_INTERVAL:-0}"
       --cooldown "${NITRO_DIAG_COOLDOWN:-900}"
       --stack-interval "${NITRO_DIAG_STACK_INTERVAL:-10}"
       --cpu-seconds "${NITRO_DIAG_CPU_SECONDS:-30}"
       --keep-samples "${NITRO_DIAG_KEEP_SAMPLES:-5760}")

if [[ "${NITRO_DIAG_PPROF_NETNS:-0}" == "1" ]]; then
  [[ -n "${NITRO_DIAG_CONTAINER:-}" ]] || { echo "Set NITRO_DIAG_CONTAINER for namespace pprof." >&2; exit 1; }
  for program in docker nsenter curl; do
    command -v "$program" >/dev/null || { echo "Host command $program is required." >&2; exit 1; }
  done
fi

# Validate interval/retention before detaching, so bad input is visible.
for value in "${NITRO_DIAG_INTERVAL:-15}" "${NITRO_DIAG_KEEP_METRIC_FILES:-7}"; do
  if [[ ! "$value" =~ ^[0-9]+$ || ! "$value" =~ [1-9] ]]; then
    echo "Interval and retained file count must be positive integers." >&2
    exit 1
  fi
done

# Pass arguments separately; never evaluate endpoint URLs as shell code.
screen -dmS "$session" bash -c 'exec "$@" >> "$NITRO_DIAG_JOB_LOG" 2>&1' \
  bash python3 -u "$collector" "${args[@]}"
sleep 1
if ! session_exists; then
  echo "Collector did not stay running. Check $NITRO_DIAG_JOB_LOG." >&2
  exit 1
fi
printf 'Started screen session: %s\nMetrics files: %s/metrics/metrics-YYYY-MM-DD.jsonl\nJob log: %s\n' \
  "$session" "$output_dir" "$NITRO_DIAG_JOB_LOG"
