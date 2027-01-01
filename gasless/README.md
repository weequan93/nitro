# Gasless contract example

This standalone Hardhat project contains an EntryPoint, a sample Nitro
paymaster and a counter. It draws on [gasless-contract](https://github.com/godwokenrises/gasless-contract).
The Solidity interfaces live in [contracts/interfaces](contracts/interfaces).

## Local checks

Use Node.js 20 and Yarn Classic 1.22 for this example. The commands below
run from `gasless/`. They require no account keys or running Orbit node.

```sh
yarn install --frozen-lockfile
yarn typecheck
yarn test
```

`yarn typecheck` compiles the contracts, generates TypeChain bindings and
checks TypeScript. `yarn test` checks the counter and the paymaster's caller
and target restrictions on Hardhat's in-memory chain. The EntryPoint
constructor depends on ArbOS precompiles, so the integration test runs
separately.

## Local Orbit integration

The `orbit` network in [hardhat.config.ts](hardhat.config.ts) expects a
local RPC at `http://127.0.0.1:8449` with chain ID `4633305839`.
Only use disposable accounts and test funds. Supply settings through
the process environment. The project does not load a `.env` file.

| Variable | Purpose |
| --- | --- |
| `ORBIT_OWNER_KEY` | Funded local deployer and paymaster owner |
| `ORBIT_USER_KEY` | Second local signer used by the integration test |
| `ORBIT_ENTRYPOINT` | EntryPoint contract address |
| `ORBIT_PAYMASTER` | NitroPaymaster contract address |
| `ORBIT_COUNTER` | Counter contract address |

For a fresh deployment, review the funding amounts and unstake delay in
[scripts/deploy.ts](scripts/deploy.ts). The following command deploys
contracts, deposits test funds, locks a stake and authorizes the counter.
It requires `ORBIT_OWNER_KEY`.

```sh
yarn hardhat run scripts/deploy.ts --network orbit
```

Set the three address variables from the deployment output and supply both
keys. Check that the test node recognizes the deployed EntryPoint for
gasless transactions. The [node's gasless policy](../arbutil/gasless.go)
uses a compiled address. Deploying the sample does not update it.

The integration test sends transactions to the configured contracts and
may add stake or deposit funds. Run it only on the intended local chain.

```sh
yarn test:orbit
```
