// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md
package pathdbmigrate

import (
	"context"
	"fmt"
	"sync"
	"sync/atomic"
	"time"

	"github.com/ethereum/go-ethereum/log"
)

type archivePipelineStage uint8

const (
	archivePipelineTokenWait archivePipelineStage = iota
	archivePipelineOrderedWait
	archivePipelineSourceScan
	archivePipelineMaterialize
	archivePipelineHistoryWrite
	archivePipelineStages
)

// Each stage belongs to one goroutine. Stages may overlap with other stages
// and with workers; their percentages must not be added together.
type archivePipelineSnapshot struct {
	interval       time.Duration
	workerTime     time.Duration
	activeWorkers  int
	completedTasks uint64
	taskTime       time.Duration
	maxTask        time.Duration
	pending        int
	pendingPeak    int
	stageTime      [archivePipelineStages]time.Duration
	stageStarts    [archivePipelineStages]uint64
}

type archivePipelineStats struct {
	mu      sync.Mutex
	clock   func() time.Time
	workers int
	block   atomic.Uint64

	intervalStart time.Time
	updated       time.Time
	activeStages  [archivePipelineStages]bool
	window        archivePipelineSnapshot
}

func newArchivePipelineStats(workers int) *archivePipelineStats {
	return newArchivePipelineStatsWithClock(workers, time.Now)
}

func newArchivePipelineStatsWithClock(workers int, clock func() time.Time) *archivePipelineStats {
	now := clock()
	return &archivePipelineStats{workers: workers, clock: clock, intervalStart: now, updated: now}
}

// Account time while operations are still running. Counting only completed
// operations would miss a stalled worker/scanner/consumer at report time.
func (p *archivePipelineStats) advanceLocked(now time.Time) {
	elapsed := now.Sub(p.updated)
	p.window.workerTime += elapsed * time.Duration(p.window.activeWorkers)
	for stage, active := range p.activeStages {
		if active {
			p.window.stageTime[stage] += elapsed
		}
	}
	p.updated = now
}

func (p *archivePipelineStats) workerStarted() time.Time {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.clock()
	p.advanceLocked(now)
	p.window.activeWorkers++
	return now
}

func (p *archivePipelineStats) workerFinished(started time.Time) {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.clock()
	p.advanceLocked(now)
	p.window.activeWorkers--
	p.window.completedTasks++
	elapsed := now.Sub(started)
	p.window.taskTime += elapsed
	if elapsed > p.window.maxTask {
		p.window.maxTask = elapsed
	}
}

func (p *archivePipelineStats) begin(stage archivePipelineStage) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.advanceLocked(p.clock())
	p.activeStages[stage] = true
	p.window.stageStarts[stage]++
}

func (p *archivePipelineStats) end(stage archivePipelineStage) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.advanceLocked(p.clock())
	p.activeStages[stage] = false
}

func (p *archivePipelineStats) setPending(count int) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.window.pending = count
	if count > p.window.pendingPeak {
		p.window.pendingPeak = count
	}
}

func (p *archivePipelineStats) snapshot() archivePipelineSnapshot {
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.clock()
	p.advanceLocked(now)
	result := p.window
	result.interval = now.Sub(p.intervalStart)
	p.intervalStart = now
	p.window = archivePipelineSnapshot{
		activeWorkers: result.activeWorkers,
		pending:       result.pending,
		pendingPeak:   result.pending,
	}
	return result
}

func (p *archivePipelineStats) acquireToken(ctx context.Context, tokens chan struct{}) bool {
	select {
	case tokens <- struct{}{}:
		return true
	case <-ctx.Done():
		return false
	default:
	}
	p.begin(archivePipelineTokenWait)
	defer p.end(archivePipelineTokenWait)
	select {
	case tokens <- struct{}{}:
		return true
	case <-ctx.Done():
		return false
	}
}

func (p *archivePipelineStats) report(queuedJobs, readyResults, inflight, maxInflight int, final bool) {
	s := p.snapshot()
	if s.interval <= 0 {
		return
	}
	percent := func(duration time.Duration) string {
		return fmt.Sprintf("%.1f%%", 100*float64(duration)/float64(s.interval))
	}
	averageTask := time.Duration(0)
	if s.completedTasks > 0 {
		averageTask = s.taskTime / time.Duration(s.completedTasks)
	}
	log.Info("Parallel archive pipeline",
		"block", p.block.Load(), "interval", s.interval, "final", final,
		"workers", p.workers, "activeWorkers", s.activeWorkers,
		"avgActiveWorkers", fmt.Sprintf("%.2f", float64(s.workerTime)/float64(s.interval)),
		"workerBusy", fmt.Sprintf("%.1f%%", 100*float64(s.workerTime)/(float64(s.interval)*float64(p.workers))),
		"queuedJobs", queuedJobs, "readyResults", readyResults,
		"pendingResults", s.pending, "pendingPeak", s.pendingPeak,
		"inflight", inflight, "maxInFlight", maxInflight,
		"tokenWait", s.stageTime[archivePipelineTokenWait],
		"tokenWaitPct", percent(s.stageTime[archivePipelineTokenWait]),
		"tokenWaits", s.stageStarts[archivePipelineTokenWait],
		"orderedWait", s.stageTime[archivePipelineOrderedWait],
		"orderedWaitPct", percent(s.stageTime[archivePipelineOrderedWait]),
		"sourceScanPct", percent(s.stageTime[archivePipelineSourceScan]),
		"materializePct", percent(s.stageTime[archivePipelineMaterialize]),
		"historyWritePct", percent(s.stageTime[archivePipelineHistoryWrite]),
		"completedTasks", s.completedTasks, "avgTask", averageTask, "maxTask", s.maxTask,
	)
}

// Reports are independent of block progress, so a blocked pipeline still emits
// diagnostics. The returned stop function joins the reporter and logs its tail.
func (p *archivePipelineStats) startReporter(
	ctx context.Context,
	jobs <-chan archiveTransitionJob,
	results <-chan archiveTransitionResult,
	tokens <-chan struct{},
	interval time.Duration,
) func() {
	reportCtx, cancel := context.WithCancel(ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-ticker.C:
				p.report(len(jobs), len(results), len(tokens), cap(tokens), false)
			case <-reportCtx.Done():
				return
			}
		}
	}()
	return func() {
		cancel()
		<-done
		p.report(len(jobs), len(results), len(tokens), cap(tokens), true)
	}
}
