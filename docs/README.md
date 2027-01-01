# Deriw Nitro documentation

## Operator guides

| Task | Start here |
| --- | --- |
| Prepare a network or activate a DeriwOS upgrade | [Deployment and activation](deriw-l3-environment-deployment-runbook.md) and [release guides](release-guides/README.md) |
| Review a node image or configuration change | [Upgrade checks](main-upgrade-checks.md) and [release progress](release-progress/README.md) |
| Diagnose a slow RPC or a long block | [RPC performance](rpc-performance.md), [sequencer diagnostics](sequencer-block-diagnostics.md) and [getLogs load tests](../scripts/nitro-getlogs-load.md) |
| Configure router-only sends | [Router configuration](deriw-router-config.md) |
| Prepare a Safe operation | [Transaction Builder packages](safe-transactions/README.md) and [Safe proposal helper](../scripts/safe-proposals/README.md) |
| Prepare a manual withdrawal | [L3 withdrawal guide](manual-withdrawal/README.md) |
| Investigate stalled validation | [Recovery troubleshooting](validator-recovery/TROUBLESHOOTING.md) and [recovery toolkit](../scripts/validator-recovery/README.md) |

## Development

- [Architecture decisions](decisions/README.md) cover DeriwOS versioning,
  blacklist rules and gas metering.
- [DER-2646 precompile changes](DER-2646-precompile-api-changes.md) document
  the original ABI changes. [DER-3180](release-guides/DER-3180-blacklist-ban-types.md)
  adds flag-aware blacklist operations and [manual checks](release-guides/DER-3180-manual-validation.md).
- [Gasless contracts](../gasless/README.md) include a local test and a separate
  Orbit integration example.

### Updating downstream code

Go callers that used the duplicate `arbutil.IsCustomPriceTxCheck` or
`arbutil.IsCustomPriceTxCheckAddr` helpers can call the corresponding
`IsCustomPriceTxCheck` and `IsCustomPriceTxCheckAddr` methods on
[`*pricer.Pricer`](../arbos/pricer/pricer.go). The static address list
remains in [arbutil](../arbutil/gasless.go). The unused `subAccount.Offset`
type was removed. Its underlying type was `uint64`.

Solidity imports for the standalone example now use
[`gasless/contracts/interfaces`](../gasless/contracts/interfaces),
including [`UserOperation.sol`](../gasless/contracts/interfaces/UserOperation.sol).

### Submodule checks

The parent commit selects the exact source revisions. The four Deriw forks
use `deriw-dev` for branch comparisons. Before recording a new pin, run the
following from the repository root.

```sh
./scripts/check-submodules.sh --strict
git submodule status --recursive
git submodule foreach --recursive 'git status --short'
git diff --submodule=log
```

The first check inspects URL routing and hook setup. Review the next two for
revision differences and uncommitted files. To compare the precompile
interfaces recorded by Nitro and by its pinned contracts checkout, run

```sh
git rev-parse HEAD:contracts-local/src/precompiles
git -C contracts rev-parse HEAD:src/precompiles
```

The two hashes should match. If they differ, review the interface changes
and regenerate the bindings before integration. Publish dependency commits
before distributing a parent revision that references them. Use
`git diff --cached --submodule=log` to review staged pin changes.

## Historical records

These documents describe specific revisions and incidents. Confirm current
chain IDs, deployment addresses and module roots before using a procedure.

- [DER-2646 changelog](DER-2646-v3.10.0-changelog.md), [release precautions](DER-2646-v3.10.0-release-precautions.md),
  [router review](security_best_practices_report.md) and [re-audit](DER-2646-security-reaudit-2026-08-19.md)
- [Validator recovery record](validator-recovery/README.md), [legacy validation integration](integration/legacy-validation-into-deriw-dev-20261001.md)
  and [DER-3180 integration](integration/der3180-into-deriw-dev-20261013.md)
- [DeriwOS bootstrap fix](production-deriwos-bootstrap-fix.md) and [storage cost investigation](../investigations/2026-09-15-storage-cost/README.md)
- [RPC pacing](main-rpc-pacing-20261111.md), [compaction comparison](main-compaction-one-20261112.md)
  and [read concurrency investigation](rpc-read-concurrency-20261113/README.md)
- [Nitro whitepaper](Nitro-whitepaper.pdf)

To check the integrity of the recovery archive and its indexed source
references, run `python3 -B docs/validator-recovery/catalog.py --verify`.
