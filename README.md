<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/deriw/logo_dark.png">
  <img alt="Deriw" src="assets/deriw/logo_light.png" width="180">
</picture>

# Deriw Nitro

Deriw runs an Arbitrum L3 using a fork of [Offchain Labs Nitro](https://github.com/OffchainLabs/nitro).
This repository builds the node used for sequencing, batch posting, RPC and validation.
It also contains the DeriwOS execution rules, precompiles and operator tools.

Start with the [documentation index](docs/README.md) for deployment, diagnostics
and recovery. For a release, use the [environment runbook](docs/deriw-l3-environment-deployment-runbook.md)
and the [release guides](docs/release-guides/README.md).

## Check out the source

```sh
git clone --branch deriw-dev --recurse-submodules https://github.com/weequan93/nitro.git
cd nitro
```

After switching revisions in an existing checkout, inspect any local submodule
edits before updating to the commits recorded by the parent repository.

```sh
git submodule update --init --recursive
git submodule status --recursive
```

A leading `-` means an uninitialized submodule, `+` means a different commit,
and `U` means a merge conflict. For a reproducible build, every line should
start with a space. Avoid `--remote` when reproducing a checkout because it
follows branch tips. See [submodule checks](docs/README.md#submodule-checks)
before updating a pin.

## Build and test

From the repository root, build the standard node image with Docker BuildKit.
The explicit target selects the node image from the multi-stage [Dockerfile](Dockerfile).

```sh
docker build --target nitro-node -t deriw-nitro:local .
docker run --rm --entrypoint /usr/local/bin/nitro deriw-nitro:local --version
```

For native development, the [Makefile](Makefile) generates contract bindings
and builds the libraries required by Go tests. Use Go 1.25, the
[pinned Rust toolchain](rust-toolchain.toml) and the Solidity build tools
from the `contracts-builder` stage of the Dockerfile.

```sh
make build-node-deps
go test -mod=readonly -count=1 ./arbos/... ./arbutil ./precompiles
```

These tests cover DeriwOS policy, gas estimation and precompiles. The
[gasless example](gasless/README.md) has its own Hardhat project.
For a consensus change, follow the release guide to validate the WASM machine
and module root before activation.

## Source map

| Directory | Purpose |
| --- | --- |
| [arbos](arbos) and [precompiles](precompiles) | ArbOS state, DeriwOS rules and EVM precompiles |
| [arbnode](arbnode) and [execution](execution) | Sequencing, batch posting, execution and RPC |
| [go-ethereum](go-ethereum) | Pinned execution client fork |
| [contracts](contracts) and [contracts-local](contracts-local) | Rollup contracts and local interfaces |
| [crates](crates) | Rust libraries, Stylus and validator tooling |
| [scripts](scripts) | Build, diagnostics and recovery utilities |

See the [license](LICENSE.md), [contributing guidelines](CONTRIBUTING.md)
and [Deriw documentation](https://docs.deriw.com/).
