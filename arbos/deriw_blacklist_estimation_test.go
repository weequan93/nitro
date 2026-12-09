// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

package arbos

import (
	"fmt"
	"math/big"
	"testing"

	"github.com/ethereum/go-ethereum/arbitrum/multigas"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/state"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/core/vm"
	"github.com/offchainlabs/nitro/arbos/arbosState"
	"github.com/offchainlabs/nitro/arbos/blacklist"
	"github.com/offchainlabs/nitro/cmd/chaininfo"
	"github.com/stretchr/testify/require"
)

func newDeriwBlacklistEstimationProcessor(t *testing.T, version uint64, retry bool) (*TxProcessor, *arbosState.ArbosState, *state.StateDB) {
	t.Helper()
	config := chaininfo.ArbitrumDevTestChainConfig()
	config.ChainID = new(big.Int).SetUint64(arbosState.DeriwDevChainID)
	state, stateDB := arbosState.NewArbosMemoryBackedArbOSStateWithConfig(config)
	if version > 0 {
		require.NoError(t, state.UpgradeDeriwOSVersion(version))
	}
	// For the retry, the runtime also checks the unaliased parent gateway.
	from := common.HexToAddress("0x594854470664ea3d99fa79ae803e56ca0afe5938")
	to := common.HexToAddress("0x6121117fccecdd6dfa7b3230eacd4f53e12905db")
	msg := &core.Message{
		TxRunContext: core.NewMessageCommitContext(nil),
		From:         from,
		To:           &to,
		Value:        big.NewInt(0),
	}
	if retry {
		msg.Tx = types.NewTx(&types.ArbitrumRetryTx{
			ChainId: big.NewInt(2886), From: from, To: &to, Gas: 100_000,
			GasFeeCap: big.NewInt(0), Value: big.NewInt(0),
			MaxRefund: big.NewInt(0), SubmissionFeeRefund: big.NewInt(0),
		})
	} else {
		msg.Tx = types.NewTx(&types.LegacyTx{To: &to, Gas: 100_000, GasPrice: big.NewInt(0), Value: big.NewInt(0)})
	}
	return &TxProcessor{
		msg: msg, originalFrom: from, state: state,
		evm: &vm.EVM{StateDB: stateDB},
	}, state, stateDB
}

func TestDeriwBlacklistGasEstimationMatchesExecution(t *testing.T) {
	for _, version := range []uint64{0, 1, 6} {
		for _, retry := range []bool{false, true} {
			t.Run(fmt.Sprintf("version_%d/retry_%v", version, retry), func(t *testing.T) {
				processor, _, _ := newDeriwBlacklistEstimationProcessor(t, version, retry)
				committedRemaining := uint64(100_000)
				committedGas, err := processor.RevertedTxHook(&committedRemaining, multigas.ZeroGas())
				require.NoError(t, err)

				processor.msg.TxRunContext = core.NewMessageGasEstimationContext()
				if !retry {
					// This is how eth_estimateGas represents an ordinary RPC call.
					processor.msg.Tx = nil
				}
				estimatedRemaining := uint64(100_000)
				estimatedGas, err := processor.RevertedTxHook(&estimatedRemaining, multigas.ZeroGas())
				require.NoError(t, err)
				require.Equal(t, committedGas, estimatedGas)
				require.Equal(t, committedRemaining, estimatedRemaining)

				if version == 6 && retry {
					// The incident's three addresses each require three 800-gas reads.
					require.Equal(t, uint64(7_200), estimatedGas.SingleGas())
				}
			})
		}
	}
}

func TestDeriwBlacklistGasEstimationDoesNotApplyBanOrNoncePenalty(t *testing.T) {
	for _, retry := range []bool{false, true} {
		for _, insufficient := range []bool{false, true} {
			t.Run(fmt.Sprintf("retry_%v/insufficient_%v", retry, insufficient), func(t *testing.T) {
				processor, state, stateDB := newDeriwBlacklistEstimationProcessor(t, 6, retry)
				require.NoError(t, state.Blacklist().TxToAddrs().Add(*processor.msg.To))
				require.NoError(t, state.Blacklist().SetBanType(*processor.msg.To, blacklist.BanFlagAll))
				processor.msg.TxRunContext = core.NewMessageGasEstimationContext()
				if !retry {
					processor.msg.Tx = nil
				}
				cost := uint64(4_800)
				if retry {
					cost = 7_200
				}
				remaining := cost
				if insufficient {
					remaining--
				}
				available := remaining
				gas, err := processor.RevertedTxHook(&remaining, multigas.ZeroGas())
				if insufficient {
					require.ErrorIs(t, err, vm.ErrOutOfGas)
				} else {
					require.NoError(t, err)
				}
				require.Equal(t, available, gas.SingleGas())
				require.Zero(t, remaining)
				require.Zero(t, stateDB.GetNonce(processor.originalFrom))
				require.Nil(t, processor.deriwBlacklistViolation)
			})
		}
	}
}

func TestDeriwBlacklistGasEstimationSkipsFundingAndInternalTransactions(t *testing.T) {
	processor, _, _ := newDeriwBlacklistEstimationProcessor(t, 6, true)
	transactions := []*types.Transaction{
		types.NewTx(&types.ArbitrumDepositTx{ChainId: big.NewInt(2886), From: processor.msg.From, To: *processor.msg.To, Value: big.NewInt(0)}),
		types.NewTx(&types.ArbitrumSubmitRetryableTx{ChainId: big.NewInt(2886), From: processor.msg.From, RetryTo: processor.msg.To}),
		types.NewTx(&types.ArbitrumInternalTx{ChainId: big.NewInt(2886)}),
	}
	for _, tx := range transactions {
		t.Run(fmt.Sprintf("type_%x", tx.Type()), func(t *testing.T) {
			processor.msg.TxRunContext = core.NewMessageGasEstimationContext()
			processor.msg.Tx = tx
			remaining := uint64(100_000)
			gas, err := processor.RevertedTxHook(&remaining, multigas.ZeroGas())
			require.NoError(t, err)
			require.Zero(t, gas.SingleGas())
			require.Equal(t, uint64(100_000), remaining)
		})
	}
}
