# Offline HashDB to PathDB migration

Start with the [archive runbook](RUNBOOK.md) for the ordered commands.
See [migration notes](MIGRATION-NOTES.md) for the measured results and known gaps.

| Standalone program | Purpose |
| --- | --- |
| `pathdb-migrate` | Convert one state into a separate database copy, verify it and generate archive history in a second pass. |
| `pathdb-cleanup` | Audit historical contract code and optionally build a new, filtered Pebble database. |

Neither program runs at Nitro startup. Operate on a consistent, stopped
snapshot. Use the converted archive for a supported non-validator role.

## Build on Linux with Docker

Run these commands in Bash from a clean checkout of the desired revision.
Keep credentials, node data and local operator files out of the build context.

### 1. Initialize pinned submodules

```bash
set -euo pipefail
git rev-parse HEAD
git submodule sync --recursive
git submodule update --init --recursive
git submodule status --recursive
```

Resolve any initial `+`, `-` or `U` markers before continuing. They indicate
a different commit, an uninitialized submodule or an unresolved conflict.

### 2. Build the contract artifacts

The contracts builder installs Foundry under `/root/.foundry/bin`. Explicitly
add that directory to `PATH` because sourcing `.bashrc` in a noninteractive Docker
build may leave `forge` unavailable. This command supplies the adjusted
Dockerfile through stdin without editing the repository's Dockerfile.

```bash
set -o pipefail

sed '/make build-solidity/i ENV PATH="/root/.foundry/bin:${PATH}"' Dockerfile |
docker build \
  --progress=plain \
  --target contracts-builder \
  -t nitro-migration-contracts:local \
  -f - .
```

Wait for this build to succeed before continuing. Rebuild this image after
updating contract sources or submodules so its artifacts match the checkout.

### 3. Generate bindings and build both programs

The following uses `printf` instead of a heredoc so indentation introduced when
pasting commands cannot turn a closing heredoc marker into a Dockerfile
instruction. Keep each quoted string on one line.

```bash
set -o pipefail

printf '%s\n' \
  'FROM nitro-migration-contracts:local AS contracts' \
  'FROM golang:1.25-bookworm AS builder' \
  'WORKDIR /workspace' \
  'COPY . .' \
  'COPY --from=contracts /workspace/ /workspace/' \
  'RUN go run ./solgen/gen.go' \
  'RUN go test -mod=readonly ./cmd/pathdb-migrate/...' \
  'RUN go build -mod=readonly -o /out/pathdb-migrate ./cmd/pathdb-migrate' \
  'RUN go build -mod=readonly -o /out/pathdb-cleanup ./cmd/pathdb-migrate/cleanup' \
  'FROM scratch' \
  'COPY --from=builder /out/ /' |
DOCKER_BUILDKIT=1 docker build \
  --progress=plain \
  --output type=local,dest=./migration-build \
  -f - .
```

If you have Go 1.25 and matching generated Solidity bindings, you can instead
build directly on the target platform.

```bash
mkdir -p migration-build
go test -mod=readonly ./cmd/pathdb-migrate/...
go build -mod=readonly -o migration-build/pathdb-migrate ./cmd/pathdb-migrate
go build -mod=readonly -o migration-build/pathdb-cleanup ./cmd/pathdb-migrate/cleanup
```

### 4. Check the executables

```bash
./migration-build/pathdb-migrate --help
./migration-build/pathdb-cleanup --help
```

Look for `--archive-history.resume` and `-copy-to` respectively. Continue
with the [runbook](RUNBOOK.md). The remaining sections are reference material.

## Mode selection

- The default traversal reads the source only. `--migrate --verify` writes
  path-based account and storage nodes and verifies the selected state. It
  discards inherited snapshot metadata by default. The destination must already
  contain the copied chain and code. A conversion canary guards interrupted work.
- `--archive-history.enable` writes history and root mappings in a separate
  pass. Targeted `--account-history.enable` covers named accounts only.
- `--verify-only` opens the destination for writing and may initialize freezer
  files. Use `--compare-source-destination` for a read-only header comparison.
- Older `--cleanup-legacy-hash-state` and `--strict-cleanup` modes delete
  destination keys in place. Strict mode also clears flat snapshot entries.
  Neither performs the historical code audit. Bare contract code can resemble
  an encoded trie node. Prefer the separate filtered copy for archives.
  Full `--compact` can require substantial extra working space.

## Find a state-root block offline

When a destination was migrated with `--block latest`, the source may later
advance. Use the read-only scanner to recover the canonical block whose header
contains the destination's state root. Set DISK_ROOT to the full hexadecimal root.

```sh
./migration-build/pathdb-migrate \
  --src.chain-data /data/node/l2chaindata \
  --find-state-root "$DISK_ROOT" \
  --find-start-block 0 \
  --find-end-block latest
```

The scanner prints `Found state root` with the block number and block hash.
Confirm the intended end block separately if a root repeats. The scanner opens the source database
read-only. Stop any node that owns the source database before running it.

Use the offline comparison to check each canonical block in a range.

```sh
./migration-build/pathdb-migrate \
  --src.chain-data /data/source/l2chaindata \
  --dst.chain-data /data/destination/l2chaindata \
  --compare-source-destination \
  --compare-start-block 0 \
  --compare-end-block latest
```

The command reports the first canonical block-hash or state-root mismatch and
opens both databases read-only. On success it also prints the source and
destination head numbers and roots, the destination PathDB root, and whether
that PathDB root appeared in the compared canonical range. If `pathRootFound`
is false, rerun through `--compare-end-block latest` before treating the PathDB
as corrupt. The PathDB may simply represent a later block than the originally
chosen archive-history end block. It does not compare raw database files.

If an earlier process exited after migration finished but before clean shutdown,
the unfinished-conversion canary can be cleared after a successful verification.

```sh
./migration-build/pathdb-migrate \
  --dst.chain-data /data/node-path/l2chaindata \
  --verify-only \
  --ignore-unfinished-conversion
```

## Repair an orphaned current PathDB root

If the offline comparison reports `pathRootFound=false` through both database
heads, the destination PathDB root is not canonical. After making a full backup
of the destination, the trie layer can be replaced in place from an explicit
canonical source block.

```sh
./migration-build/pathdb-migrate \
  --src.chain-data /data/node/l2chaindata \
  --dst.chain-data /data/node-path/l2chaindata \
  --repair-path-state \
  --block 123600452 \
  --state-workers 4 \
  --state-max-inflight 8
```

This mode requires matching source and destination canonical headers at the
selected block, a hash-scheme source, a PathDB destination, and an empty PathDB
state-history freezer. If the current PathDB root already matches the selected
canonical root, repair first performs a full trie verification and exits without
rewriting when every descendant node is readable. If that verification fails,
repair falls through to the rewrite so missing or corrupt descendant nodes are
restored even though the root metadata matches. It writes an
unfinished-conversion canary before changing trie nodes, rewrites account and
storage nodes from the selected source root, updates PathDB root metadata,
performs another full trie verification, and removes the canary only after
success. It does not repair or preserve existing PathDB state history and
therefore refuses to run when history entries already exist.
Full verification logs account and storage traversal counters every 30 seconds.
These verification counters are distinct from the periodic migration counters.
After a previous full verification has already proved that descendants are
missing or corrupt, add `--force-repair-path-state` to the same repair command
to skip repeating that initial verification and begin the rewrite immediately.
If an interrupted repair left the conversion canary behind, restore the backup
or rerun the same repair with `--ignore-unfinished-conversion`. The canary is
still removed only after full verification succeeds.

Normal migration and PathDB repair can process independent account storage
tries concurrently. Account-trie traversal remains sequential, while each
storage worker uses its own bounded write batch. Start with four workers and an
in-flight limit of eight. Increase one worker at a time only when storage has
spare random-read capacity and RSS remains safely below the host limit. These
flags are separate from `--archive-history.workers`.
The periodic state-copy report includes scheduled, completed and in-flight
storage jobs, active workers, nodes per second and MiB per second. A sustained
active-worker count below the configured worker count means account traversal
or storage latency is limiting scheduling. A full active-worker count with low
throughput usually means the disk is saturated.

## Resuming archive-history migration

Add `--archive-history.resume` to an archive-history command to start or resume
a matching migration. Keep the original `--archive-history.start-block`,
`--archive-history.end-block`, source chain, and `--archive-history.skip-missing-states`
setting. Worker counts, caches, spill settings, and the transition gap limit may
change between attempts. For example, retry with `--archive-history.workers 1`
if parallel processing discovers missing internal trie data.

This build syncs a migration manifest before writing history, even when the
first run omits `--archive-history.resume`. On restart it validates all retained
history metadata against the canonical source headers and the parent/root chain,
repairs root-to-state-ID mappings, and continues after the last retained
transition. This scans metadata but does not recompute completed trie diffs.
Skipped blocks and unchanged roots after that transition may be scanned again.
Progress and coverage counters describe the resumed segment. The state ID
includes previously retained records. Retain logs from earlier segments to
assess total missing-state coverage.

The source and destination must remain offline and unchanged between attempts.
Resume rejects a different range or source, incompatible metadata, and history
created by older builds without a manifest. It cannot be combined with
`--archive-history.reset-history`. Do not reset history merely to bypass a resume
validation error. A completed matching run can also be resumed without appending
duplicate records. Resume validates metadata continuity, not a full replay of
every stored account/storage history payload.

## Archive history tuning

The optional `--archive-history.skip-missing-states` bridges available roots.
Missing intermediate states remain unavailable. The final root must exist.
Repeated roots need no additional history record.

`--archive-history.workers 4` computes four independent block transitions
concurrently while committing freezer records and state IDs in block order.
`--archive-history.max-inflight` bounds
scheduled work and defaults to the worker count. Completed results share the
memory budget set by `--archive-history.result-memory-limit`. Results that do
not fit spill to temporary files before being committed in order. Set the
result memory limit to `0` to spill every completed parallel result.
`--archive-history.trie-clean-cache` creates one shared hash-trie clean-node
cache for all workers, avoiding repeated Pebble lookups for nodes shared by
adjacent state roots. The value is in MiB. Use `0` to disable it.

When Geth provides `NodeIteratorWithRangeHashFirst`, archive diffs compare
child hashes before loading their contents. Equal subtrees can be skipped
without reading them. This saves reads but cannot establish completeness of
the skipped subtrees. Otherwise the tool uses `NodeIteratorWithRange`.
Both iterators produce the same archive format.

For parallel runs, `--archive-history.coalesce-node-reads` is an experimental,
opt-in optimization (default false). Concurrent clean-cache misses for the same
hash share one backend read. Completed results and errors are not retained as a
second cache. Shared results are copied so each trie decoder owns its buffer.
This helps only when workers request the same uncached node simultaneously.
Otherwise its synchronization overhead may outweigh the savings.

Parallel progress also logs `Archive trie backend reads` with cumulative `requests`,
`backendReads`, and `backendBytes`. These count hash-trie backend Get calls after
the clean cache. Physical I/O also depends on filesystem caching.
Compare deltas between progress lines. `(requests - backendReads)` estimates
coalesced calls, and `backendReads / blocks advanced` measures reads per block.
In-flight work can cross interval boundaries. Test with the flag off and on,
keeping other settings unchanged and allowing comparable warmup. Compare
sustained blocks/s as well as read counts. Do not infer speedup from CPU-profile
percentages alone. The flag does not change the history format or resume range.

Parallel runs emit `Parallel archive pipeline` every 30 seconds even when
the current block stalls. Compare several intervals before tuning.

| Fields | What they show |
| --- | --- |
| `avgActiveWorkers`, `workerBusy` | Occupied workers, including I/O waits. Measure CPU separately. |
| `tokenWaitPct`, `inflight` | Time waiting for capacity and the current slot count. |
| `orderedWaitPct`, `pendingPeak`, `maxTask` | Time awaiting the next ordered result, backlog and slow transitions. |
| `sourceScanPct`, `materializePct`, `historyWritePct` | Source lookups, spill reads and freezer writes. Concurrent stages overlap. |

Large transitions use append-only per-worker spool files instead of inserting
every changed slot into a temporary key-value database. Storage tries within
one such transition are processed by `--archive-history.spill-workers`. This is
separate from `--archive-history.workers`, which controls independent block
transitions. Start with four spill workers and increase toward eight only when
the source disk still has random-read capacity. `--archive-history.spill-cache`
is the total buffering budget for the spool writers, capped at 16 MiB per
worker. When possible, put `--archive-history.spill-directory` on local NVMe
separate from the source chain database.

If a single account dominates a disk-backed transition, try
`--archive-history.spill-partitions 16` with `--archive-history.spill-workers 4`.
The default partition count is `1` (disabled). Supported counts are 1, 2, 4, 8,
and 16. Partitions divide the storage key space into disjoint ranges, allowing
multiple workers to process the same account. They share the existing bounded
worker pool and buffer budget. Results are merged
in key order, and overlapping/out-of-order slots are rejected. Partitioning adds
trie seeks and metadata overhead, so measure it on the real source before
increasing concurrency or enabling it for small transitions.

For gaps of at least 100 blocks, use
`--archive-history.spill-gap 100 --archive-history.spill-partitions 16` to select
the disk-backed partitioned path. This does not change the requested history
range. Rebuild the binary and check its help for `spill-partitions` first.

Long traversals log `Archive storage range progress` with account address,
partition, visited iterator positions, skipped identical subtrees, changed slots,
and elapsed time. Account traversal progress is logged separately. Reports are
checked periodically while traversing. An individual blocking database read may
delay them. Worker errors are logged immediately and cancellation is checked
between traversal positions, even when no changed leaf is emitted. These counters
measure work completed. The top-level
block ETA remains unreliable until transitions finish.

`--archive-history.max-transition-gap` rejects a single synthesized history
record spanning more than the configured number of blocks before starting its
trie diff. This prevents a large missing-state gap from consuming days only to
produce a record that the freezer cannot represent. The error reports the exact
block to use as a new `--archive-history.start-block`. Set the limit to `0` only
when the large transition is intentional and known to have a small state diff.

Start with three or four workers and watch RSS. On storage with spare random
read capacity, increase workers one at a time while keeping max-inflight equal
to workers. Every worker still needs memory for its active trie diff, even
though completed-result memory is bounded. If parallel mode reports missing
trie data discovered inside a retained root, retry with one worker so
`--archive-history.skip-missing-states` can recover sequentially.

Reserve space for spool files on a dedicated scratch path. Resume can
remove stale spill directories. Preserve logs across attempts. An oversized
Snappy history section cannot be fixed by adding more workers or disk space.
Review the reported transition and any change to the historical start height.
