package filters

import (
	"context"
	"fmt"
	"math/big"
	"math/rand"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/consensus/ethash"
	"github.com/ethereum/go-ethereum/core"
	"github.com/ethereum/go-ethereum/core/filtermaps"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/ethdb"
	"github.com/ethereum/go-ethereum/params"
	"github.com/ethereum/go-ethereum/triedb"
)

// TestHeadRangeLogsRace stresses eth_getLogs range queries that end exactly at
// the current head while new blocks are continuously appended and the log
// index head is re-rendered, mimicking the Nitro production pattern:
//
//	SetBlockProcessing(true) -> write block -> SetBlockProcessing(false) -> SetTarget
//
// Any query that returns successfully but is missing a known target log is a
// silent miss (the incident class: result:[] instead of an error).
//
// Tunables (env): HEADRACE_BLOCKS, HEADRACE_QUERIERS, HEADRACE_HISTORY,
// HEADRACE_PARAMS=default|range, HEADRACE_NOISE (noise logs per block).
func TestHeadRangeLogsRace(t *testing.T) {
	envInt := func(name string, def int) int {
		if v, err := strconv.Atoi(os.Getenv(name)); err == nil {
			return v
		}
		return def
	}
	var (
		totalBlocks = envInt("HEADRACE_BLOCKS", 3000)
		preload     = 200
		queriers    = envInt("HEADRACE_QUERIERS", 8)
		history     = uint64(envInt("HEADRACE_HISTORY", 0))
		noise       = envInt("HEADRACE_NOISE", 20)
		sleepUs     = envInt("HEADRACE_SLEEP_US", 3000) // average delay between blocks
		maxSpan     = envInt("HEADRACE_SPAN", 4)        // query covers [head-span, head]
		busyUs      = envInt("HEADRACE_BUSY_US", 0)     // block-processing hold per block
		// Nitro's sequencer writes via WriteBlockAndSetHeadWithTime, which never
		// sends blockProcFeed, so the indexer is never paused for block processing.
		nitroMode   = os.Getenv("HEADRACE_NITRO") == "1"
		slowWriteMs = envInt("HEADRACE_SLOWWRITE_MS", 0) // max random delay per log-index batch.Write
		fmParams    = filtermaps.DefaultParams
	)
	if totalBlocks <= preload || queriers < 1 || noise < 0 || maxSpan < 0 {
		t.Fatal("require HEADRACE_BLOCKS > 200, HEADRACE_QUERIERS >= 1 and nonnegative noise and span")
	}
	if os.Getenv("HEADRACE_PARAMS") == "range" {
		fmParams = filtermaps.RangeTestParams
	}

	var (
		db           = rawdb.NewMemoryDatabase()
		backend, sys = newTestFilterSystem(db, Config{})
		target       = common.HexToAddress("0x00000000000000000000000000000000000dead1")
		topic        = common.HexToHash("0x2222")
		gspec        = &core.Genesis{
			BaseFee: big.NewInt(params.InitialBaseFee),
			Config:  params.TestChainConfig,
		}
		// expected[n] = number of target logs in block n
		expected = make([]int, totalBlocks+1)
	)
	defer db.Close()

	rng := rand.New(rand.NewSource(1))
	_, chain, receipts := core.GenerateChainWithGenesis(gspec, ethash.NewFaker(), totalBlocks, func(i int, gen *core.BlockGen) {
		n := i + 1
		addTx := func(r *types.Receipt) {
			r.Bloom = types.CreateBloom(r)
			gen.AddUncheckedReceipt(r)
			gen.AddUncheckedTx(types.NewTransaction(999, common.HexToAddress("0x999"), big.NewInt(999), 999, gen.BaseFee(), nil))
		}
		// noise logs from other contracts so the head map keeps growing
		r := types.NewReceipt(nil, false, 0)
		for j := 0; j < noise; j++ {
			r.Logs = append(r.Logs, &types.Log{
				Address: common.BigToAddress(big.NewInt(int64(rng.Intn(5000) + 1))),
				Topics:  []common.Hash{common.BigToHash(big.NewInt(int64(rng.Intn(1_000_000))))},
			})
		}
		addTx(r)
		// target event in ~1/3 of the blocks
		if rng.Intn(3) == 0 {
			tr := types.NewReceipt(nil, false, 0)
			tr.Logs = []*types.Log{{Address: target, Topics: []common.Hash{topic}}}
			addTx(tr)
			expected[n]++
		}
	})
	gspec.MustCommit(db, triedb.NewDatabase(db, triedb.HashDefaults))

	writeBlock := func(i int) {
		block := chain[i]
		rawdb.WriteBlock(db, block)
		rawdb.WriteReceipts(db, block.Hash(), block.NumberU64(), receipts[i])
		rawdb.WriteCanonicalHash(db, block.Hash(), block.NumberU64())
		rawdb.WriteHeadBlockHash(db, block.Hash())
	}
	for i := 0; i < preload; i++ {
		writeBlock(i)
	}
	if slowWriteMs > 0 {
		// Same chain DB, but log-index batch commits are slowed down to model
		// the multi-second head renders observed in production (Pebble stalls).
		head := backend.CurrentBlock()
		cv := filtermaps.NewChainView(backend, head.Number.Uint64(), head.Hash())
		var err error
		backend.fm, err = filtermaps.NewFilterMaps(&slowWriteDB{Database: db, maxDelay: time.Duration(slowWriteMs) * time.Millisecond}, cv, 0, 0, fmParams, filtermaps.Config{History: history})
		if err != nil {
			t.Fatal(err)
		}
		backend.fm.Start()
		backend.fm.WaitIdle()
	} else {
		backend.startFilterMaps(history, false, fmParams)
	}
	defer backend.stopFilterMaps()

	var (
		stop     atomic.Bool
		queries  atomic.Int64
		errCount atomic.Int64
		misses   atomic.Int64
		slowQ    atomic.Int64 // queries that took >= 10ms (parked behind temp range / pauses)
		maxLatNs atomic.Int64
		wg       sync.WaitGroup
		missMu   sync.Mutex
		missLog  []string
	)

	// producer: Nitro-like block production
	wg.Add(1)
	go func() {
		defer wg.Done()
		defer stop.Store(true)
		for i := preload; i < totalBlocks; i++ {
			if !nitroMode {
				backend.fm.SetBlockProcessing(true)
			}
			if busyUs > 0 {
				// Nitro keeps block processing on for most of the block interval,
				// which suspends head rendering (including mid-write pauses).
				time.Sleep(time.Duration(busyUs) * time.Microsecond)
			}
			writeBlock(i)
			if !nitroMode {
				backend.fm.SetBlockProcessing(false)
			}
			head := chain[i].Header()
			backend.fm.SetTarget(filtermaps.NewChainView(backend, head.Number.Uint64(), head.Hash()), 0, 0)
			if sleepUs > 0 {
				time.Sleep(time.Duration(rng.Intn(2*sleepUs+1)) * time.Microsecond)
			}
		}
	}()

	// queriers: client-like range queries ending at the current head
	for q := 0; q < queriers; q++ {
		wg.Add(1)
		go func(seed int64) {
			defer wg.Done()
			qr := rand.New(rand.NewSource(seed))
			for !stop.Load() {
				head := backend.CurrentBlock().Number.Uint64()
				span := uint64(qr.Intn(maxSpan + 1))
				if span > head {
					span = head
				}
				from := head - span
				filter := sys.NewRangeFilter(int64(from), int64(head), []common.Address{target}, [][]common.Hash{{topic}})
				qStart := time.Now()
				logs, err := filter.Logs(context.Background())
				lat := time.Since(qStart)
				if lat >= 10*time.Millisecond {
					slowQ.Add(1)
				}
				for {
					old := maxLatNs.Load()
					if int64(lat) <= old || maxLatNs.CompareAndSwap(old, int64(lat)) {
						break
					}
				}
				queries.Add(1)
				if err != nil {
					errCount.Add(1)
					continue
				}
				got := make(map[uint64]int)
				for _, l := range logs {
					got[l.BlockNumber]++
				}
				for n := from; n <= head; n++ {
					if got[n] != expected[n] {
						misses.Add(1)
						missMu.Lock()
						if len(missLog) < 20 {
							missLog = append(missLog, fmt.Sprintf("range [%d,%d] block %d: got %d expected %d (total returned %d)", from, head, n, got[n], expected[n], len(logs)))
						}
						missMu.Unlock()
					}
				}
			}
		}(int64(q + 100))
	}
	wg.Wait()

	// Final consistency pass after the indexer is idle: catches index data that
	// was permanently lost (e.g. base rows overwritten) rather than transiently
	// unavailable.
	backend.fm.WaitIdle()
	var finalMisses int
	first := uint64(1)
	if history > 0 && uint64(totalBlocks) > history {
		first = uint64(totalBlocks) - history + 1
	}
	for from := first; from <= uint64(totalBlocks); from += 50 {
		to := min(from+49, uint64(totalBlocks))
		logs, err := sys.NewRangeFilter(int64(from), int64(to), []common.Address{target}, [][]common.Hash{{topic}}).Logs(context.Background())
		if err != nil {
			t.Fatalf("final scan [%d,%d]: %v", from, to, err)
		}
		got := make(map[uint64]int)
		for _, l := range logs {
			got[l.BlockNumber]++
		}
		for n := from; n <= to; n++ {
			if got[n] != expected[n] {
				finalMisses++
				if finalMisses <= 10 {
					t.Logf("final scan block %d: got %d expected %d", n, got[n], expected[n])
				}
			}
		}
	}

	t.Logf("queries=%d errors=%d silent-misses=%d final-misses=%d slow(>=10ms)=%d maxLatency=%v", queries.Load(), errCount.Load(), misses.Load(), finalMisses, slowQ.Load(), time.Duration(maxLatNs.Load()))
	if queries.Load() == errCount.Load() {
		t.Fatal("no successful concurrent queries; check the workload settings")
	}
	if finalMisses > 0 {
		t.Fatalf("%d blocks permanently missing target logs after indexer idle", finalMisses)
	}
	for _, m := range missLog {
		t.Log(m)
	}
	if misses.Load() > 0 {
		t.Fatalf("%d successful eth_getLogs results were missing target logs", misses.Load())
	}
}

// slowWriteDB delays batch commits made by the log indexer. Reads and direct
// writes are untouched.
type slowWriteDB struct {
	ethdb.Database
	maxDelay time.Duration
}

func (d *slowWriteDB) NewBatch() ethdb.Batch {
	return &slowBatch{Batch: d.Database.NewBatch(), maxDelay: d.maxDelay}
}

func (d *slowWriteDB) NewBatchWithSize(size int) ethdb.Batch {
	return &slowBatch{Batch: d.Database.NewBatchWithSize(size), maxDelay: d.maxDelay}
}

type slowBatch struct {
	ethdb.Batch
	maxDelay time.Duration
}

func (b *slowBatch) Write() error {
	time.Sleep(time.Duration(rand.Int63n(int64(b.maxDelay) + 1)))
	return b.Batch.Write()
}
