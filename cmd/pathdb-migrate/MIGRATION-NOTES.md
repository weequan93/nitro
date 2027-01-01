# Archive migration closeout

The recorded migration on chain `18417507517` converted the head, built history
for available states, removed identified legacy trie data from the working
archive and resumed follower sync. The final sample had one known unavailable
state. The available evidence establishes neither exhaustive state coverage
nor completion of catch-up.

## Code and dependencies

The [runbook](RUNBOOK.md) describes a fresh migration. The original deployment
used machine-specific scripts, a partial sweep and an offline directory swap.
The released cleanup tool instead builds a separate KV candidate across all
prefixes, checks it and leaves promotion to the operator.

| Branch | Base and scope |
| --- | --- |
| `migration` | Continues `dev-migration-tool3` at `eed823549`. Keeps the migration-specific Geth iterator at `627bf61e25`. |
| `codex/migration-review` | Based on `deriw-dev` at `ec1e20ff0`. Only `cmd/pathdb-migrate/` changes. Geth stays at `0ad3a0c203` and uses the standard range iterator. |

Use the review branch for integration. The older migration branch and
`deriw-dev` also differ in their contracts, precompiles and testnode pins.
Replacing the development Geth pin with the migration pin would lose newer
FilterMaps, freezer, gas-estimation and RPC changes. The offline commands do
not require replacing the node runtime.

## Evidence from the original run

| Checkpoint | Observation |
| --- | --- |
| Requested history | Blocks 7,032,713 through 166,149,272, with missing-state skipping enabled |
| Anchor state root | `0xc769cded452a63ac6d8dde59105b57c4d6d58a571996a807225f079d5b08aca9` |
| Initial history index | 159,115,266 records, indexed in 14 h 33 min |
| Before cleanup | 280 comparisons passed, then 1,603 additional comparisons passed across 200 heights, 20 addresses and six transfer events |
| Initial cleanup | 202 of 256 prefixes completed. The other 54 (`0x40` through `0x75`) exceeded the compaction budget. |
| Final offline stop | Head 166,157,592, persisted root at block 166,154,188 |
| History audit | Persisted ID 159,120,182, journal base and freezer count 159,123,458, 128 diff layers. All 1,128 referenced code hashes had prefixed code. |
| Filtered KV | 9,279,354,904 retained keys, 766,484,097,524 logical bytes. The copy excluded another 4,313,742,330 legacy keys. |
| Cutover | Offline comparison, isolated RPC, historical reads and new block checks passed. Retiring the old KV released 2,286,909,325,312 bytes (about 2.08 TiB). |
| After cleanup | 348 heights sampled through 166,169,927. 2,559 passed, zero mismatches and four RPC errors. |

The four errors were storage, balance, nonce and code reads at block
**7,032,714** (`0x6b4f8a`). The operator identified this as a pre-existing
source gap. The retest returned `CHECK_REQUIRED`. Preserve this exception
in the report and investigate any additional missing heights independently.

The verified retained KV stream had SHA-256
`c8e248ae6f0a19d5c0387b64d61f056ed6c641fff6d6fc30ee1c1a97ed23cda9`.
This digest describes that one stopped data set. Neither logical KV bytes
nor reclaimed space measures the total archive size.

## Operational lessons

- A resumed segment can have zero skipped states even when an older segment
  has gaps. Keep every segment log and record the original manifest settings.
- The journal can hold buffered writes ahead of the persisted trie. Compare
  the freezer end to the journal base and verify the final journal root
  against the stop-time head.
- An isolated Nitro process can execute locally queued messages. The trial
  used disposable writable overlays, disabled the parent reader, retained the
  chain's AnyTrust setting and pinned `--node.transaction-streamer.sync-till-block`
  to the stopped head. Remove the cap and restore the parent reader for sync.
- Check nonempty historical values and known state changes, including both
  sides of transfers. Matching block headers alone cannot validate old state.
- Retain a consistent rollback set. After sync advances, an old KV directory
  alone cannot roll back the freezer, journal or consensus database.
