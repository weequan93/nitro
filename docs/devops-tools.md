# Nitro diagnostics

Use these tools from the repository root on the `devops-tools` branch.
They run separately from Nitro. Keep the files in `scripts/` together because
the collectors load their helpers from the same directory.

Use Python 3.12 and Bash. Host collectors can need Linux, Docker, cgroup
counters, GNU screen or access to local metrics and profiling endpoints.
Check the container name, ports and output directory before collecting.
Some scripts default to `main-nitro-1`, `forwarder-nitro-1` and paths under
`/data`. The screen launchers start background processes.

## Choose a tool

| Question | Start with | What to look for |
| --- | --- | --- |
| Is the follower catching up? | [Block heights](../scripts/monitor-rpc-block-heights.py) or the [sync watch guide](nitro-sync-watch.md) | A shrinking height difference over several samples from the same chain |
| What happened during a stall? | [Sync capture](../scripts/collect-sync-diagnostics.py) and [stall bundle](../scripts/bundle-nitro-stall.py) | Time-aligned RPC, metrics, stack and host samples |
| Did a log query miss events? | [Block-hash comparison](../scripts/check-getlogs-blockhash.py) | A difference between numeric-range and hash-based reads of a stable block |
| Why did an RPC time out? | [Timeout collector](../scripts/watch-rpc-timeouts.py), [incident analysis](../scripts/analyze-rpc-incidents.py) and [freezer waits](../scripts/inspect-freezer-rpc-wait.py) | Request duration, submission gaps, stack traces and storage pressure in the same window |
| Is the forwarder falling behind? | [Lag watcher](../scripts/watch-forwarder-lag.py) and [episode analysis](../scripts/analyze-forwarder-episode.py) | Lag, compaction debt, restarts and cache counters |
| Is the disk growing or busy? | [Growth sampler](../scripts/measure-storage-growth.sh) and [I/O report](../scripts/report-nitro-disk-io.py) | Changes in used space versus sustained I/O |

## Collect a short sample

Replace the example endpoints with two trusted RPC endpoints on the same chain.
Keep output outside Git. Logs and profiles can contain client addresses,
request identifiers and other operational data.

```bash
umask 077
out=$(mktemp -d "${TMPDIR:-/tmp}/nitro-diagnostics.XXXXXXXX")
python3 -B scripts/monitor-rpc-block-heights.py \
  --endpoint reference=http://127.0.0.1:1100 \
  --endpoint follower=http://127.0.0.1:11101 \
  --reference reference --interval 5 --count 6 --output "$out/heights.csv"
cat "$out/heights.csv"
```

For a single log comparison, run `python3 -B scripts/check-getlogs-blockhash.py --port 4100 --block latest`.
The helper accepts local ports 4100 and 4200. Repeat at a fixed height if the
canonical block changes. A timeout leaves the result unknown.

The Nginx timing summary groups server names under `other/unavailable` by
default. To show approved labels, set `NITRO_TIMING_SERVERS` to a
comma-separated list such as `rpc.example.test,peer.example.test`.

## Run the tests

The Python suites use fixtures and temporary directories. They do not need a
running node.

```bash
python3 -B -m unittest discover -s scripts/tests -p 'test_*.py'
```

The [Geth stress test](../scripts/testdata/geth/filter_head_race_test.go)
checks range queries during block production and repeats the scan after
the indexer becomes idle. The Go overlay adds the test to `eth/filters`
for this command only. Run from the initialized, pinned Geth submodule.

```bash
(
  cd go-ethereum || exit 1
  GOWORK=off HEADRACE_NITRO=1 HEADRACE_BLOCKS=350 \
    go test -mod=readonly -overlay=../scripts/testdata/geth/head-race-overlay.json \
    -count=1 -timeout=5m -v -run '^TestHeadRangeLogsRace$' ./eth/filters
)
```

For a longer run, replace `HEADRACE_NITRO=1 HEADRACE_BLOCKS=350` with
`HEADRACE_SLOWWRITE_MS=2`. The default workload builds 3,000 blocks.
Review the error count alongside silent misses during writes and final
misses after indexing. A passing synthetic run covers only that workload.
