// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

// Command pathdb-cleanup audits an offline archive and optionally builds a
// separate filtered Pebble copy. It never installs a copy or deletes the input.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/ethdb/pebble"

	"github.com/offchainlabs/nitro/util/dbutil"
)

type archive struct {
	dir, journal       string
	head, history      uint64
	headRoot, diskRoot common.Hash
}

func main() {
	var a archive
	flag.StringVar(&a.dir, "db", "", "absolute path to offline PathDB l2chaindata with ancient/state")
	flag.Uint64Var(&a.head, "head", 0, "expected canonical head number")
	flag.TextVar(&a.headRoot, "head-root", common.Hash{}, "expected canonical head state root")
	flag.TextVar(&a.diskRoot, "disk-root", common.Hash{}, "expected persisted account trie root")
	flag.Uint64Var(&a.history, "history", 0, "expected number of unpruned state history records")
	flag.StringVar(&a.journal, "journal", "", "explicit merkle.journal path (default sibling triedb, then Pebble)")
	dst := flag.String("copy-to", "", "new directory for verified KV copy (default audit only)")
	reserve := flag.Uint64("reserve-gib", 1024, "minimum free GiB during copy")
	flag.Parse()
	if flag.NArg() != 0 || *reserve == 0 || *reserve >= 1<<34 {
		flag.Usage()
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := a.run(ctx, *dst, *reserve<<30); err != nil {
		fmt.Fprintln(os.Stderr, "CLEANUP_STOP:", err)
		os.Exit(1)
	}
}

func (a archive) run(ctx context.Context, dst string, reserve uint64) error {
	if !filepath.IsAbs(a.dir) || filepath.Clean(a.dir) != a.dir || a.head == 0 || a.history == 0 ||
		a.headRoot == (common.Hash{}) || a.diskRoot == (common.Hash{}) {
		return errors.New("supply an absolute --db, positive --head and --history, and both nonzero roots")
	}
	if dst != "" {
		if err := copyPaths(a.dir, dst); err != nil {
			return err
		}
		if err := copyCapacity(a.dir, filepath.Dir(dst), reserve); err != nil {
			return err
		}
	}
	if err := a.audit(ctx, a.dir); err != nil {
		return fmt.Errorf("source: %w", err)
	}
	if dst == "" {
		fmt.Printf("ARCHIVE_AUDIT_PASS head=%d history=%d\n", a.head, a.history)
		return nil
	}
	if err := copyKV(ctx, a.dir, dst, reserve); err != nil {
		return err
	}
	if err := a.audit(ctx, dst); err != nil {
		return fmt.Errorf("candidate: %w", err)
	}
	fmt.Printf("FILTERED_COPY_READY head=%d history=%d candidate=%s\n", a.head, a.history, dst)
	return nil
}

// The candidate contains only KV data. Both audits use the same offline
// freezer and external journal. A journal stored in Pebble is read from each KV.
func (a archive) audit(ctx context.Context, dir string) (err error) {
	if _, err := os.Stat(filepath.Join(dir, "CURRENT")); err != nil {
		return err
	}
	db, err := pebble.New(dir, 256, 1024, "pathdb-cleanup", true, nil)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, db.Close()) }()
	if err := dbutil.UnfinishedConversionCheck(db); err != nil {
		return err
	}
	chain := rawdb.NewDatabase(db)
	header := rawdb.ReadHeadHeader(chain)
	if header == nil || header.Number == nil || !header.Number.IsUint64() || header.Number.Uint64() != a.head ||
		header.Root != a.headRoot || header.Hash() != rawdb.ReadHeadHeaderHash(db) ||
		header.Hash() != rawdb.ReadCanonicalHash(chain, a.head) {
		return errors.New("expected canonical head not found in Pebble")
	}
	if blob := rawdb.ReadAccountTrieNode(db, nil); len(blob) == 0 || crypto.Keccak256Hash(blob) != a.diskRoot {
		return errors.New("persisted account trie root does not match")
	}
	return auditCode(ctx, db, a.dir, a.journal, a.diskRoot, a.headRoot, a.history)
}

func copyKV(ctx context.Context, src, dst string, reserve uint64) (err error) {
	db, err := openDB(src)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, db.Close()) }()
	protected, err := loadProtectedCode(db)
	if err != nil {
		return err
	}
	return buildAndVerifyCopy(ctx, db, dst, protected, reserve, 64<<20)
}
