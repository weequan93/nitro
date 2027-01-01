// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

package main

import (
	"bytes"
	"context"
	"path/filepath"
	"testing"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/ethdb/pebble"
	"github.com/ethereum/go-ethereum/rlp"
)

func TestReadOnlyCodeAudit(t *testing.T) {
	dir := t.TempDir()
	w, err := pebble.New(dir, 16, 16, "", false, nil)
	if err != nil {
		t.Fatal(err)
	}
	codes := [][]byte{{1, 2}, {3, 4}, {5, 6}}
	var hashes []common.Hash
	for _, code := range codes {
		hashes = append(hashes, crypto.Keccak256Hash(code))
	}
	rawdb.WriteCode(w, hashes[0], codes[0])
	if err := w.Put(hashes[1][:], codes[1]); err != nil {
		t.Fatal(err)
	}
	account := types.NewEmptyStateAccount()
	account.CodeHash = hashes[0][:]
	leaf := rlpBytes(t, [][]byte{append([]byte{0x20}, make([]byte, 32)...), rlpBytes(t, account)})
	root := crypto.Keccak256Hash(leaf)
	rawdb.WriteAccountTrieNode(w, nil, leaf)
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	r, err := pebble.New(dir, 16, 16, "", true, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	a := codeAudit{db: r, seen: make(map[common.Hash]struct{})}
	if err := a.auditDisk(context.Background(), r, root); err != nil {
		t.Fatal(err)
	}
	if a.prefixed != 1 || len(a.seen) != 1 {
		t.Fatalf("persisted trie audit missed the prefixed code: %+v", a)
	}
	deepState := types.NewEmptyStateAccount()
	deepState.CodeHash = hashes[1][:]
	missingState := types.NewEmptyStateAccount()
	missingState.CodeHash = hashes[2][:]
	type accounts struct {
		Keys []common.Hash
		Vals [][]byte
	}
	type origins struct {
		Keys []common.Address
		Vals [][]byte
	}
	head := common.Hash{0x22}
	var j bytes.Buffer
	for _, field := range []any{
		uint64(3), root, root, uint64(112), [][]byte{}, false, accounts{}, [][]byte{},
		head, uint64(300), [][]byte{}, [][]byte{}, true,
		accounts{[]common.Hash{{1}}, [][]byte{types.SlimAccountRLP(*missingState)}}, [][]byte{},
		origins{[]common.Address{{2}}, [][]byte{types.SlimAccountRLP(*deepState)}}, [][]byte{},
	} {
		if err := rlp.Encode(&j, field); err != nil {
			t.Fatal(err)
		}
	}
	base, err := a.auditJournal(j.Bytes(), root, head)
	if err != nil || base != 112 || a.prefixed != 1 || a.bare != 1 || a.absent != 1 {
		t.Fatalf("wrong journal result: base=%d error=%v audit=%+v", base, err, a)
	}
	if _, err := a.auditJournal(j.Bytes(), root, common.Hash{0x33}); err == nil {
		t.Fatal("accepted a journal that does not reach the expected head")
	}
}

func TestHistoryOnlyCodeDependency(t *testing.T) {
	dir := t.TempDir()
	w, err := pebble.New(dir, 16, 16, "", false, nil)
	if err != nil {
		t.Fatal(err)
	}
	code := []byte{0x60, 0x00, 0xfd}
	hash := crypto.Keccak256Hash(code)
	if err := w.Put(hash[:], code); err != nil {
		t.Fatal(err)
	}
	account := types.NewEmptyStateAccount()
	leaf := rlpBytes(t, [][]byte{append([]byte{0x20}, make([]byte, 32)...), rlpBytes(t, account)})
	root := crypto.Keccak256Hash(leaf)
	rawdb.WriteAccountTrieNode(w, nil, leaf)
	rawdb.WritePersistentStateID(w, 1)
	var j bytes.Buffer
	for _, field := range []any{uint64(3), root, root, uint64(1), [][]byte{}, false,
		struct {
			Keys []common.Hash
			Vals [][]byte
		}{}, [][]byte{}} {
		if err := rlp.Encode(&j, field); err != nil {
			t.Fatal(err)
		}
	}
	rawdb.WriteTrieJournal(w, j.Bytes())
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	f, err := rawdb.NewStateFreezer(filepath.Join(dir, "ancient"), false, false)
	if err != nil {
		t.Fatal(err)
	}
	account.CodeHash = hash[:]
	blob := types.SlimAccountRLP(*account)
	index := make([]byte, 33)
	index[20] = byte(len(blob))
	if err := rawdb.WriteStateHistory(f, 1, make([]byte, 73), index, nil, blob, nil); err != nil {
		t.Fatal(err)
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	r, err := pebble.New(dir, 16, 16, "", true, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	if err := auditCode(context.Background(), r, dir, "", root, root, 1); err == nil || err.Error() != "contract-code issues found; do not run legacy cleanup" {
		t.Fatalf("expected an issue found only in the freezer; got %v", err)
	}
}

func rlpBytes(t *testing.T, value any) []byte {
	t.Helper()
	b, err := rlp.EncodeToBytes(value)
	if err != nil {
		t.Fatal(err)
	}
	return b
}
