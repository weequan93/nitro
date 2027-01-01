#!/usr/bin/env bash
# Save every metric exposed by a Nitro node, with a UTC timestamp per scrape.
set -euo pipefail

if [[ "${1:-}" == "--help" || $# -gt 3 ]]; then
  cat <<'EOF'
Usage: capture-sequencer-metrics.sh [metrics-url] [interval-seconds] [output-directory]

Defaults:
  metrics-url       http://127.0.0.1:6070/debug/metrics/prometheus
  interval-seconds  10
  output-directory  ./sequencer-metrics

Writes one metrics-YYYY-MM-DD.prom.log file per UTC day. Each complete scrape
starts with a "# captured_at_utc" line; failed scrapes get a "# scrape_failed"
line. Press Ctrl-C to stop. Run it where the Nitro metrics listener is reachable.
EOF
  exit 0
fi

url="${1:-http://127.0.0.1:6070/debug/metrics/prometheus}"
interval="${2:-10}"
output_dir="${3:-./sequencer-metrics}"
if [[ ! "$interval" =~ ^[1-9][0-9]*$ ]]; then
  echo "interval-seconds must be a positive integer" >&2
  exit 2
fi
command -v curl >/dev/null || { echo "curl is required" >&2; exit 2; }

umask 077
mkdir -p -- "$output_dir"
tmp_file="$(mktemp "$output_dir/.metrics.XXXXXX")"
trap 'rm -f -- "$tmp_file"' EXIT

printf 'Capturing %s every %s seconds in %s\n' "$url" "$interval" "$output_dir"
while true; do
  timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  daily_file="$output_dir/metrics-${timestamp:0:10}.prom.log"
  if curl --fail --silent --show-error --connect-timeout 2 --max-time 5 \
      --output "$tmp_file" "$url" && [[ -s "$tmp_file" ]]; then
    {
      printf '# captured_at_utc %s\n' "$timestamp"
      cat -- "$tmp_file"
      printf '\n'
    } >> "$daily_file"
  else
    printf '# scrape_failed %s\n' "$timestamp" >> "$daily_file"
    printf 'Scrape failed at %s\n' "$timestamp" >&2
  fi
  sleep "$interval"
done
