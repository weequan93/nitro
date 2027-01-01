// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md
package pathdbmigrate

import (
	"context"
	"sync"
	"testing"
	"time"
)

func TestArchivePipelineRunningWorkersAcrossIntervals(t *testing.T) {
	now := time.Unix(100, 0)
	p := newArchivePipelineStatsWithClock(2, func() time.Time { return now })
	first := p.workerStarted()
	now = now.Add(2 * time.Second)
	second := p.workerStarted()
	now = now.Add(2 * time.Second)
	s := p.snapshot()
	if s.interval != 4*time.Second || s.workerTime != 6*time.Second || s.activeWorkers != 2 || s.completedTasks != 0 {
		t.Fatalf("running work was not counted: %+v", s)
	}
	now = now.Add(2 * time.Second)
	p.workerFinished(first)
	now = now.Add(2 * time.Second)
	s = p.snapshot()
	if s.interval != 4*time.Second || s.workerTime != 6*time.Second || s.activeWorkers != 1 || s.completedTasks != 1 {
		t.Fatalf("work crossing the report boundary was miscounted: %+v", s)
	}
	if s.taskTime != 6*time.Second || s.maxTask != 6*time.Second {
		t.Fatalf("completed-task duration: %+v", s)
	}
	now = now.Add(time.Second)
	p.workerFinished(second)
	now = now.Add(time.Second)
	s = p.snapshot()
	if s.workerTime != time.Second || s.activeWorkers != 0 || s.completedTasks != 1 || s.taskTime != 7*time.Second {
		t.Fatalf("completed work was counted more than once: %+v", s)
	}
}

func TestArchivePipelineOngoingWaitsAcrossIntervals(t *testing.T) {
	now := time.Unix(100, 0)
	p := newArchivePipelineStatsWithClock(1, func() time.Time { return now })
	p.begin(archivePipelineTokenWait)
	now = now.Add(time.Second)
	p.begin(archivePipelineOrderedWait)
	now = now.Add(3 * time.Second)
	s := p.snapshot()
	if s.stageTime[archivePipelineTokenWait] != 4*time.Second || s.stageTime[archivePipelineOrderedWait] != 3*time.Second {
		t.Fatalf("unfinished waits missing from report: %+v", s)
	}
	now = now.Add(2 * time.Second)
	p.end(archivePipelineTokenWait)
	now = now.Add(time.Second)
	p.end(archivePipelineOrderedWait)
	now = now.Add(time.Second)
	s = p.snapshot()
	if s.stageTime[archivePipelineTokenWait] != 2*time.Second || s.stageTime[archivePipelineOrderedWait] != 3*time.Second {
		t.Fatalf("wait crossing the interval boundary was miscounted: %+v", s)
	}
	if s.stageStarts[archivePipelineTokenWait] != 0 || s.stageStarts[archivePipelineOrderedWait] != 0 {
		t.Fatalf("ongoing waits incorrectly counted as new waits: %+v", s)
	}
}

func TestArchivePipelinePendingPeakRetainsOutstandingResults(t *testing.T) {
	p := newArchivePipelineStats(2)
	p.setPending(3)
	p.setPending(5)
	p.setPending(2)
	s := p.snapshot()
	if s.pending != 2 || s.pendingPeak != 5 {
		t.Fatalf("first interval pending results: %+v", s)
	}
	p.setPending(1)
	s = p.snapshot()
	if s.pending != 1 || s.pendingPeak != 2 {
		t.Fatalf("retained results missing from next interval's peak: %+v", s)
	}
}

func TestArchivePipelineTokenBlocking(t *testing.T) {
	for _, cancelWait := range []bool{false, true} {
		t.Run(map[bool]string{false: "release", true: "cancel"}[cancelWait], func(t *testing.T) {
			p := newArchivePipelineStats(1)
			tokens := make(chan struct{}, 1)
			tokens <- struct{}{}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			done := make(chan bool, 1)
			go func() { done <- p.acquireToken(ctx, tokens) }()
			waitForArchivePipelineCondition(t, func() bool {
				p.mu.Lock()
				defer p.mu.Unlock()
				return p.activeStages[archivePipelineTokenWait]
			})
			if cancelWait {
				cancel()
			} else {
				<-tokens
			}
			select {
			case acquired := <-done:
				if acquired == cancelWait || len(tokens) != 1 {
					t.Fatalf("acquired=%v cancel=%v tokens=%d", acquired, cancelWait, len(tokens))
				}
			case <-time.After(3 * time.Second):
				t.Fatal("token wait failed to stop")
			}
			s := p.snapshot()
			if s.stageStarts[archivePipelineTokenWait] != 1 || s.stageTime[archivePipelineTokenWait] <= 0 {
				t.Fatalf("blocked token wait not recorded: %+v", s)
			}
			p.mu.Lock()
			active := p.activeStages[archivePipelineTokenWait]
			p.mu.Unlock()
			if active {
				t.Fatal("completed token wait remained active")
			}
		})
	}
}

func TestArchivePipelineConcurrentWorkers(t *testing.T) {
	const workers = 16
	p := newArchivePipelineStats(workers)
	started := make(chan struct{}, workers)
	release := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			start := p.workerStarted()
			started <- struct{}{}
			<-release
			p.workerFinished(start)
		}()
	}
	for i := 0; i < workers; i++ {
		<-started
	}
	s := p.snapshot()
	if s.activeWorkers != workers || s.workerTime > s.interval*workers {
		t.Fatalf("invalid concurrent occupancy: %+v", s)
	}
	close(release)
	wg.Wait()
	s = p.snapshot()
	if s.activeWorkers != 0 || s.completedTasks != workers || s.workerTime > s.interval*workers {
		t.Fatalf("workers were lost across a report boundary: %+v", s)
	}
}

func TestArchivePipelineReporterWithoutBlockProgress(t *testing.T) {
	p := newArchivePipelineStats(1)
	p.begin(archivePipelineTokenWait)
	start := p.intervalStart
	jobs := make(chan archiveTransitionJob, 1)
	results := make(chan archiveTransitionResult, 1)
	tokens := make(chan struct{}, 1)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	stop := p.startReporter(ctx, jobs, results, tokens, 2*time.Millisecond)
	defer stop()
	waitForArchivePipelineCondition(t, func() bool {
		p.mu.Lock()
		defer p.mu.Unlock()
		return p.intervalStart.After(start)
	})
	p.end(archivePipelineTokenWait)
	cancel()
	// Reporter shutdown must not close channels owned by scanner and workers.
	jobs <- archiveTransitionJob{}
	results <- archiveTransitionResult{}
	tokens <- struct{}{}
}

func waitForArchivePipelineCondition(t *testing.T, condition func() bool) {
	t.Helper()
	deadline := time.NewTimer(3 * time.Second)
	defer deadline.Stop()
	tick := time.NewTicker(time.Millisecond)
	defer tick.Stop()
	for !condition() {
		select {
		case <-tick.C:
		case <-deadline.C:
			t.Fatal("pipeline condition was not reached")
		}
	}
}
