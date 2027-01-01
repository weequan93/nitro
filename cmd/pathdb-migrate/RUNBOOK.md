# Migrate and clean an offline archive

Run the blocks in order in one Bash session, from the repository root.
[Build both tools](README.md) first. Use a dedicated database owner and a
fresh output location. The commands stop on errors. Run them in a persistent
terminal or a script so you can inspect failures and preserve the logs.

## 1. Prepare the stopped snapshot

Use a consistent snapshot taken after graceful shutdown. Keep the source
unchanged through acceptance. Prevent automatic restarts and confirm no other
process, container or maintenance job owns the working or candidate database.
A separate reference RPC may run against its own independent data.

This procedure assumes Pebble, a real `l2chaindata/ancient` directory, sibling
`arbitrumdata` and the standard journal location. For external freezers or
symlinked layouts, first prepare a self-contained offline copy. Check disk
capacity for the working copy, archive growth, spills and final candidate.
The candidate may live on another volume.

Edit the paths and heights below. `END` must be the canonical head of the
stopped snapshot. `START` is the earliest *required* historical state. The
example heights come from the [completed run](MIGRATION-NOTES.md).

```bash
set -euo pipefail
umask 077
M="$PWD/migration-build/pathdb-migrate"
C="$PWD/migration-build/pathdb-cleanup"
SOURCE=/mnt/hash-snapshot/nitro
WORK=/mnt/migration/run-01
FINAL=/mnt/path-archive/run-01
START=7032713
END=166149272
SRC="$SOURCE/l2chaindata"
DST="$WORK/l2chaindata"
CLEAN="$FINAL/nitro/l2chaindata"

test -x "$M" && test -x "$C" || exit 1
test -f "$SRC/CURRENT"
test -d "$SRC/ancient/chain"
test -d "$SOURCE/arbitrumdata"
test ! -L "$SRC/ancient"
df -h "$SOURCE" "$(dirname "$WORK")" "$(dirname "$FINAL")"
mkdir "$WORK" "$FINAL"
mkdir "$WORK/spill" "$FINAL/nitro"
cp -a "$SRC" "$DST"
test -f "$DST/CURRENT"
```

Use disjoint absolute paths with existing parent directories. Never use
hard links to clone a writable database. If `WORK` or `FINAL` already exists,
choose a fresh directory. For an interrupted history pass, resume at step 3.

## 2. Convert and verify the head

The first command traverses the source without writing. It can take as long
as a full trie walk. The second writes into the separate execution copy.

```bash
"$M" --src.chain-data "$SRC" --block "$END" 2>&1 | tee "$WORK/traverse.log"
"$M" --src.chain-data "$SRC" --dst.chain-data "$DST" \
  --block "$END" --state-workers 4 --state-max-inflight 8 \
  --migrate --verify 2>&1 | tee "$WORK/convert.log"
```

If conversion fails, preserve the logs and investigate. A new conversion
needs a fresh destination. Never bypass the unfinished-conversion check to
start a node. Keep the destination offline until step 5.

## 3. Build or resume history

Use the same original range on every attempt. Strict mode stops on unavailable
states. For a source with confirmed gaps, deliberately set
`SKIP_MISSING=true` **before the first
attempt** and retain that choice on resume. This was necessary for the
example snapshot. A skipped root remains unavailable to historical RPC.
Missing account preimages must be resolved at the source.

```bash
SKIP_MISSING=false
LOG=$(mktemp "$WORK/history.XXXXXXXX")
"$M" --src.chain-data "$SRC" --dst.chain-data "$DST" \
  --archive-history.enable --archive-history.resume \
  --archive-history.start-block "$START" --archive-history.end-block "$END" \
  --archive-history.workers 4 --archive-history.max-inflight 8 \
  --archive-history.trie-clean-cache 1024 \
  --archive-history.spill-directory "$WORK/spill" \
  --archive-history.skip-missing-states="$SKIP_MISSING" 2>&1 | tee "$LOG"
grep 'Full archive state history finished' "$LOG"
```

On interruption, restore the variables and rerun only the history block.
Resume validates the manifest and retained transition chain and rebuilds
root mappings. Never reset history to bypass a mismatch or resume after
follower sync. Check `skippedBlocks` in **every** segment. The last
`stateID` includes retained records. It can differ from the block count.

## 4. Audit and filter legacy HashDB keys

Read the full roots from the comparison. For this fresh conversion both heads
must equal `END` and `sourceHeadRoot`, `destinationHeadRoot` and
`destinationPathRoot` must match. Stop on a discrepancy.

```bash
compare_heads() {
  "$M" --src.chain-data "$SRC" --dst.chain-data "$1" \
    --compare-source-destination --compare-start-block "$END" --compare-end-block "$END"
}
compare_heads "$DST" 2>&1 | tee "$WORK/heads.log"
read -r -p 'Verified head root (0x and 64 hex digits) ' ROOT
read -r -p 'Final history stateID (decimal, no commas) ' HISTORY
CHECK=(--head "$END" --head-root "$ROOT" --disk-root "$ROOT" --history "$HISTORY")
"$C" --db "$DST" "${CHECK[@]}" --copy-to "$CLEAN" \
  2>&1 | tee "$WORK/cleanup.log"
grep '^FILTERED_COPY_READY ' "$WORK/cleanup.log"
```

Without `--copy-to` the program only audits. With it, space preflight
requires twice the input SST bytes plus a 1 TiB reserve on the output volume.
Set `--reserve-gib` explicitly if your capacity plan calls for another
positive value. Budget separately for the freezer, consensus and future growth.

The tool checks the canonical head, persisted root, unpruned history span and
referenced code in the persisted trie, journal and all historical account
records. It rejects missing or bare-only code. It filters only bare 32-byte
keys matching the Keccak hash of a structurally valid trie node and protects
hashes with prefixed code. It keeps ambiguous entries. The reopened output
must match the count, byte total and SHA-256 of the ordered retained KV stream.
The candidate must then pass the code audit against the original freezer.
A failed run leaves its candidate for inspection. Never promote or reuse an
incomplete candidate. A KV digest alone cannot certify all RPC reads.

For a **previously synced** archive, stop cleanly and remeasure roots first.
Use the actual stopped head and its root, the separately verified persisted
root for `--disk-root`, and the exact freezer count for `--history`.
The journal base can be ahead of the persisted state ID. Supply `--journal`
for a nonstandard v3 journal file. Skip the fresh-conversion assumptions
about root equality and preserve the matching consensus and freezer snapshot.

## 5. Assemble an independent node directory

The filtered directory contains only KV data. Copy the working archive's
**chain and state** freezer and the matching node data. For a fresh migration
the original stopped snapshot provides the matching consensus and WASM
directories. Use the **same stopped epoch** for all of them. Do not mix an
old snapshot with a later follower. Keep the originals for rollback.

```bash
test ! -e "$CLEAN/ancient"
cp -a "$DST/ancient" "$CLEAN/ancient"
cp -a "$SOURCE/arbitrumdata" "$FINAL/nitro/arbitrumdata"
if [[ -d "$SOURCE/wasm" ]]; then
  cp -a "$SOURCE/wasm" "$FINAL/nitro/wasm"
fi
if [[ -d "$WORK/triedb" ]]; then
  cp -a "$WORK/triedb" "$FINAL/nitro/triedb"
fi
"$C" --db "$CLEAN" "${CHECK[@]}"
compare_heads "$CLEAN"
"$M" --dst.chain-data "$CLEAN" --block "$END" --verify-only
du -sh "$FINAL/nitro" "$WORK" "$SOURCE"
df -h "$FINAL"
```

Require `ARCHIVE_AUDIT_PASS`, matching headers and successful verification.
`--verify-only` opens the candidate for writing. The original stays offline.
Confirm the service UID can traverse and write the candidate, including the
freezer files. Measure final usage with `du` on the assembled node. The
copy's logical KV bytes exclude compression, the freezer and consensus data.

## 6. Start one follower and compare historical RPC

Use an existing chain-specific **follower** configuration with the correct
chain ID, parent RPC, feed and DA reader. Keep keys, posting, validation and
sequencing out of this configuration. Point the persistent chain directory
at `FINAL`, which contains the `nitro` subdirectory. With a native Nitro
installation, run in a separate terminal with the same `FINAL` value.
For AnyTrust, enable the required DA reader in the follower configuration.

```bash
: "${NITRO:?set the absolute Nitro executable path}"
: "${FOLLOWER_CONFIG:?set the absolute reader-only nodeConfig.json path}"
: "${FINAL:?set the assembled chain directory from step 1}"
test -f "$FINAL/nitro/l2chaindata/CURRENT" || exit 1
"$NITRO" --conf.file="$FOLLOWER_CONFIG" --persistent.chain="$FINAL" \
  --persistent.db-engine=pebble --execution.caching.state-scheme=path \
  --execution.caching.archive=true --execution.caching.state-history=0 \
  --node.parent-chain-reader.enable=true --node.dangerous.no-l1-listener=false \
  --node.sequencer=false --execution.sequencer.enable=false \
  --node.delayed-sequencer.enable=false --node.batch-poster.enable=false \
  --node.staker.enable=false --node.block-validator.enable=false \
  --node.seq-coordinator.enable=false --node.maintenance.enable=false \
  --node.message-pruner.enable=false --node.feed.output.enable=false \
  --execution.forwarding-target=null --execution.secondary-forwarding-target= \
  --init.force=false --init.prune= \
  --http.addr=127.0.0.1 --http.port=11101 --http.api=eth,net,web3
```

Wait for history indexing and check that the head advances. Run these Bash
checks with `curl` and `jq` against independent endpoints. Choose an account
with known activity in the requested range. Compare at fixed heights already
available on both nodes.

```bash
set -euo pipefail
REF=http://127.0.0.1:1100
TARGET=http://127.0.0.1:11101
: "${ACCOUNT:?set a known active account address}"
rpc() {
  curl --noproxy '*' -fsS --max-time 30 -H 'Content-Type: application/json' \
    --data "$(jq -cn --arg m "$2" --argjson p "$3" \
      '{jsonrpc:"2.0",id:1,method:$m,params:$p}')" "$1" |
    jq -ceS 'if .id == 1 and .error == null and .result != null then .result else error(tostring) end'
}
compare_rpc() {
  local left right
  left=$(rpc "$REF" "$1" "$2" | jq -ceS "$3") || return 1
  right=$(rpc "$TARGET" "$1" "$2" | jq -ceS "$3") || return 1
  [[ "$left" == "$right" ]] || { echo "Mismatch $1 $2" >&2; return 1; }
  echo "PASS $1 $2 $left"
}
compare_rpc eth_chainId '[]' '.'
for block in "$START" "$(((START+END)/2))" "$END"; do
  tag=$(printf '0x%x' "$block")
  compare_rpc eth_getBlockByNumber "[\"$tag\",false]" '[.number,.hash,.stateRoot]'
  compare_rpc eth_getBalance "[\"$ACCOUNT\",\"$tag\"]" '.'
  compare_rpc eth_getTransactionCount "[\"$ACCOUNT\",\"$tag\"]" '.'
done
rpc "$TARGET" eth_blockNumber '[]'
```

Confirm the expected chain ID and nonzero evidence. Repeat with known
contracts, storage slots, receipts and balances before and after transfers.
Check a newly followed block against the reference. Treat unexpected missing
state, mismatches, stalled sync or a growing lag as investigation items.
Sampling never proves that every historical state exists.

## 7. Retire temporary data only after acceptance

Keep the frozen source and full rollback copy until the follower catches up
and passes the agreed observation window. To roll back, gracefully stop the
new follower and restore a complete consistent data set. Reusing older KV
with an advanced freezer or consensus database is unsafe.

The example keeps the working copy in a dedicated scratch directory. After
acceptance, confirm the active service uses `FINAL` and no mount or process
uses `WORK`. Keep the logs. Quarantine only the scratch database before
releasing the temporary volume under your retention policy.

```bash
test -f "$CLEAN/CURRENT"
test -d "$CLEAN/ancient/state"
test -f "$DST/CURRENT"
test ! -e "$WORK/retired-l2chaindata"
mv -T -- "$DST" "$WORK/retired-l2chaindata"
```

The rename is reversible and frees no bytes. Neither tool deletes the original
archive. Never remove individual SSTs, the live freezer or the consensus data.
