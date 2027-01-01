// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	pebbledb "github.com/cockroachdb/pebble"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/ethdb"
	"github.com/ethereum/go-ethereum/rlp"
	"github.com/ethereum/go-ethereum/trie"
	"github.com/ethereum/go-ethereum/triedb"
	"github.com/ethereum/go-ethereum/triedb/pathdb"
)

type codeAudit struct {
	db                     ethdb.KeyValueReader
	seen                   map[common.Hash]struct{}
	prefixed, bare, absent uint64
}

func (a *codeAudit) inspect(hash []byte) error {
	if len(hash) != common.HashLength {
		return fmt.Errorf("invalid code hash length: %d", len(hash))
	}
	h := common.Hash(hash)
	if h == types.EmptyCodeHash {
		return nil
	}
	if _, ok := a.seen[h]; ok {
		return nil
	}
	a.seen[h] = struct{}{}
	key := append(append([]byte{}, rawdb.CodePrefix...), h[:]...)
	for kind, k := range [][]byte{key, h[:]} {
		code, err := a.db.Get(k)
		if errors.Is(err, pebbledb.ErrNotFound) || (err == nil && len(code) == 0) {
			continue
		}
		if err != nil {
			return err
		}
		if crypto.Keccak256Hash(code) != h {
			return fmt.Errorf("stored code has an unexpected hash: %s (key format %d)", h, kind)
		}
		if kind == 0 {
			a.prefixed++
		} else {
			a.bare++
			fmt.Printf("BARE_CODE_DEPENDENCY hash=%s bytes=%d\n", h, len(code))
		}
		return nil
	}
	a.absent++
	fmt.Printf("MISSING_REFERENCED_CODE hash=%s\n", h)
	return nil
}

func (a *codeAudit) slim(blob []byte) error {
	if len(blob) == 0 {
		return nil
	}
	acct, err := types.FullAccount(blob)
	if err != nil {
		return err
	}
	return a.inspect(acct.CodeHash)
}

// The persisted trie walk must not use any buffered state loaded from a journal.
// rawdb.NewDatabase also omits the freezer, which is opened separately read-only.
type diskOnly struct{ ethdb.KeyValueStore }

func (d diskOnly) Get(key []byte) ([]byte, error) {
	if bytes.Equal(key, []byte("TrieJournal")) {
		return nil, pebbledb.ErrNotFound
	}
	return d.KeyValueStore.Get(key)
}

func (a *codeAudit) auditDisk(ctx context.Context, db ethdb.KeyValueStore, root common.Hash) (err error) {
	conf := *pathdb.ReadOnly
	conf.JournalDirectory = ""
	tdb := triedb.NewDatabase(rawdb.NewDatabase(diskOnly{db}), &triedb.Config{PathDB: &conf})
	defer func() { err = errors.Join(err, tdb.Close()) }()
	t, err := trie.New(trie.StateTrieID(root), tdb)
	if err != nil {
		return err
	}
	it, err := t.NodeIterator(nil)
	if err != nil {
		return err
	}
	var n uint64
	for it.Next(true) {
		if err := ctx.Err(); err != nil {
			return err
		}
		if !it.Leaf() {
			continue
		}
		var acct types.StateAccount
		if err := rlp.DecodeBytes(it.LeafBlob(), &acct); err != nil {
			return err
		}
		if err := a.inspect(acct.CodeHash); err != nil {
			return err
		}
		n++
	}
	if err := it.Error(); err != nil {
		return err
	}
	if n == 0 {
		return errors.New("persisted trie yielded no accounts")
	}
	fmt.Printf("PERSISTED_ACCOUNTS scanned=%d distinct_code_hashes=%d\n", n, len(a.seen))
	return nil
}

// journalCursor skips large node and storage lists without decoding them.
type journalCursor []byte

func (j *journalCursor) take(wantList bool) ([]byte, error) {
	kind, body, rest, err := rlp.Split(*j)
	if err != nil {
		return nil, err
	}
	if (kind == rlp.List) != wantList {
		return nil, errors.New("unexpected journal field type")
	}
	*j = rest
	return body, nil
}

func (j *journalCursor) number() (uint64, error) {
	n, rest, err := rlp.SplitUint64(*j)
	if err == nil {
		*j = rest
	}
	return n, err
}

func (j *journalCursor) hash() (common.Hash, error) {
	b, err := j.take(false)
	if err != nil || len(b) != common.HashLength {
		return common.Hash{}, errors.New("invalid journal root field")
	}
	return common.Hash(b), nil
}

func (a *codeAudit) journalAccounts(j *journalCursor, keySize int) error {
	b, err := j.take(true)
	if err != nil {
		return err
	}
	pair := journalCursor(b)
	keys, err := pair.take(true)
	if err != nil {
		return err
	}
	values, err := pair.take(true)
	if err != nil || len(pair) != 0 {
		return errors.New("invalid journal accounts pair")
	}
	k, v := journalCursor(keys), journalCursor(values)
	for len(k) > 0 {
		key, err := k.take(false)
		if err != nil || len(key) != keySize {
			return errors.New("invalid journal account key")
		}
		val, err := v.take(false)
		if err != nil {
			return err
		}
		if err = a.slim(val); err != nil {
			return err
		}
	}
	if len(v) != 0 {
		return errors.New("journal account key/value count mismatch")
	}
	return nil
}

func (a *codeAudit) journalState(j *journalCursor, diff bool) error {
	flag, err := j.number()
	if err != nil || flag > 1 {
		return errors.New("invalid journal raw-storage-key flag")
	}
	if err := a.journalAccounts(j, common.HashLength); err != nil {
		return err
	}
	if _, err := j.take(true); err != nil { // storage
		return err
	}
	if diff {
		if err := a.journalAccounts(j, common.AddressLength); err != nil {
			return err
		}
		_, err = j.take(true) // storage origins
	}
	return err
}

func (a *codeAudit) auditJournal(data []byte, diskRoot, headRoot common.Hash) (uint64, error) {
	j := journalCursor(data)
	version, err := j.number()
	if err != nil || version != 3 {
		return 0, errors.New("unsupported or missing PathDB journal version (expect 3)")
	}
	root, err := j.hash()
	if err != nil || root != diskRoot {
		return 0, errors.New("journal does not match persisted root")
	}
	root, err = j.hash() // disk layer root, including its buffered writes
	if err != nil {
		return 0, err
	}
	id, err := j.number()
	if err != nil {
		return 0, err
	}
	if _, err := j.take(true); err != nil { // disk nodes
		return 0, err
	}
	if err := a.journalState(&j, false); err != nil {
		return 0, err
	}
	var layers uint64
	for len(j) > 0 {
		root, err = j.hash()
		if err != nil {
			return 0, err
		}
		if _, err := j.number(); err != nil { // block number
			return 0, err
		}
		if _, err := j.take(true); err != nil { // diff nodes
			return 0, err
		}
		// Some v3 releases add an optional origin list before the boolean.
		if len(j) > 0 && j[0] >= 0xc0 {
			if _, err := j.take(true); err != nil {
				return 0, err
			}
		}
		if err := a.journalState(&j, true); err != nil {
			return 0, err
		}
		layers++
	}
	if root != headRoot {
		return 0, fmt.Errorf("journal ends at %s, expected stop-time root %s", root, headRoot)
	}
	fmt.Printf("JOURNAL_PASS base_state_id=%d diff_layers=%d\n", id, layers)
	return id, nil
}

func readJournal(db ethdb.KeyValueReader, dir, explicit string) ([]byte, error) {
	path := explicit
	if path == "" {
		path = filepath.Join(filepath.Dir(dir), "triedb", "merkle.journal")
	}
	f, err := os.Open(path)
	if errors.Is(err, os.ErrNotExist) && explicit == "" {
		return db.Get([]byte("TrieJournal"))
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	const limit = 2 << 30
	b, err := io.ReadAll(io.LimitReader(f, limit+1))
	if len(b) > limit {
		return nil, errors.New("journal exceeds 2 GiB audit limit")
	}
	return b, err
}

func auditCode(ctx context.Context, db ethdb.KeyValueStore, dir, journal string, root, head common.Hash, history uint64) (err error) {
	a := codeAudit{db: db, seen: make(map[common.Hash]struct{})}
	persisted := rawdb.ReadPersistentStateID(db)
	data, err := readJournal(db, dir, journal)
	base := persisted
	switch {
	case errors.Is(err, pebbledb.ErrNotFound) && journal == "" && root == head:
		// A fresh, offline migration may have no buffered state at all.
		fmt.Println("No journal, checking the persisted head directly")
	case err != nil:
		return fmt.Errorf("read journal: %w", err)
	default:
		base, err = a.auditJournal(data, root, head)
		if err != nil {
			return fmt.Errorf("journal: %w", err)
		}
	}
	// Buffered writes can put the journal base ahead of the durable trie.
	// The freezer ends at the journal base, before any in-memory diff layers.
	if persisted == 0 || persisted > base || base != history {
		return fmt.Errorf("unexpected state IDs: persisted %d, base %d, expected history %d", persisted, base, history)
	}
	f, err := rawdb.NewStateFreezer(filepath.Join(dir, "ancient"), false, true)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, f.Close()) }()
	tail, err := f.Tail()
	if err != nil {
		return err
	}
	end, err := f.Ancients()
	if err != nil {
		return err
	}
	if tail != 0 || end != base {
		return fmt.Errorf("unexpected freezer span [%d,%d), journal base %d", tail, end, base)
	}
	if err := a.auditDisk(ctx, db, root); err != nil {
		return fmt.Errorf("persisted accounts: %w", err)
	}
	start := time.Now()
	last := start
	for pos := uint64(0); pos < end; {
		if err := ctx.Err(); err != nil {
			return err
		}
		// Each record is a concatenation of slim account RLPs. Empty prior
		// accounts occupy no bytes, so they cannot reference contract code.
		records, err := f.AncientRange("account.data", pos, min(end-pos, 32768), 8<<20)
		if err != nil || len(records) == 0 {
			return fmt.Errorf("can't read history from state ID %d: %v", pos+1, err)
		}
		for _, blob := range records {
			for len(blob) > 0 {
				_, rest, err := rlp.SplitList(blob)
				if err != nil {
					return fmt.Errorf("state ID %d: %w", pos+1, err)
				}
				if err := a.slim(blob[:len(blob)-len(rest)]); err != nil {
					return fmt.Errorf("state ID %d: %w", pos+1, err)
				}
				blob = rest
			}
			pos++
		}
		if time.Since(last) >= 30*time.Second {
			fmt.Printf("HISTORY_PROGRESS scanned=%d/%d distinct_code_hashes=%d elapsed=%s\n", pos, end, len(a.seen), time.Since(start).Round(time.Second))
			last = time.Now()
		}
	}
	fmt.Printf("CODE_AUDIT_COMPLETE history_records=%d prefixed=%d bare_only=%d missing=%d\n", end, a.prefixed, a.bare, a.absent)
	if a.absent != 0 || a.bare != 0 {
		return errors.New("contract-code issues found; do not run legacy cleanup")
	}
	return nil
}
