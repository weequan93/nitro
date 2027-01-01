// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

package main

import (
	"bytes"
	"context"
	"errors"
	"math/big"
	"os"
	"path/filepath"
	"testing"

	"github.com/cockroachdb/pebble"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/rlp"
)

// Exercise the full path with both a freshly migrated archive and a stopped
// follower whose journal has advanced beyond the persisted state ID.
func TestArchiveCleanup(t *testing.T) {
	for _, journal := range []bool{false, true} {
		t.Run(map[bool]string{false: "fresh", true: "buffered"}[journal], func(t *testing.T) {
			parent, err := filepath.EvalSymlinks(t.TempDir())
			if err != nil {
				t.Fatal(err)
			}
			src, dst := filepath.Join(parent, "original"), filepath.Join(parent, "candidate")
			db, err := pebble.Open(src, nil)
			if err != nil {
				t.Fatal(err)
			}
			writer := fixtureWriter{db}
			code := []byte{0x60, 0x00}
			codeHash := crypto.Keccak256Hash(code)
			rawdb.WriteCode(writer, codeHash, code)
			acct := types.NewEmptyStateAccount()
			acct.CodeHash = codeHash[:]
			leaf := rlpBytes(t, [][]byte{append([]byte{0x20}, make([]byte, 32)...), rlpBytes(t, acct)})
			root := crypto.Keccak256Hash(leaf)
			rawdb.WriteAccountTrieNode(writer, nil, leaf)
			rawdb.WriteLegacyTrieNode(writer, root, leaf)
			rawdb.WritePersistentStateID(writer, 1)
			rawdb.WriteStateID(writer, root, 1)
			a := archive{dir: src, head: 10, diskRoot: root, headRoot: root, history: 1}
			if journal {
				a.history = 2
				a.headRoot = common.Hash{0x42}
				var j bytes.Buffer
				for _, field := range []any{uint64(3), root, a.headRoot, a.history, [][]byte{}, false, struct {
					Keys []common.Hash
					Vals [][]byte
				}{}, [][]byte{}} {
					if err := rlp.Encode(&j, field); err != nil {
						t.Fatal(err)
					}
				}
				rawdb.WriteTrieJournal(writer, j.Bytes())
			}
			header := &types.Header{Number: new(big.Int).SetUint64(a.head), Root: a.headRoot, Difficulty: new(big.Int)}
			rawdb.WriteHeader(writer, header)
			rawdb.WriteHeadHeaderHash(writer, header.Hash())
			rawdb.WriteCanonicalHash(writer, header.Hash(), a.head)
			if err := db.Flush(); err != nil {
				t.Fatal(err)
			}
			if err := db.Close(); err != nil {
				t.Fatal(err)
			}
			f, err := rawdb.NewStateFreezer(filepath.Join(src, "ancient"), false, false)
			if err != nil {
				t.Fatal(err)
			}
			blob := types.SlimAccountRLP(*acct)
			index := make([]byte, 33)
			index[20] = byte(len(blob))
			for i := uint64(1); i <= a.history; i++ {
				if err := rawdb.WriteStateHistory(f, i, make([]byte, 73), index, nil, blob, nil); err != nil {
					t.Fatal(err)
				}
			}
			if err := f.Close(); err != nil {
				t.Fatal(err)
			}
			ctx := context.Background()
			bad := a
			bad.history++
			if err := bad.run(ctx, dst, 1); err == nil {
				t.Fatal("accepted wrong history span")
			}
			bad = a
			bad.head++
			if err := bad.run(ctx, dst, 1); err == nil {
				t.Fatal("accepted wrong header")
			}
			if _, err := os.Stat(dst); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("failed preflight created a candidate")
			}
			if err := a.run(ctx, dst, 1); err != nil {
				t.Fatal(err)
			}
			if err := a.run(ctx, dst, 1); err == nil {
				t.Fatal("reused candidate")
			}
			if _, err := os.Stat(filepath.Join(dst, "ancient")); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("unexpected candidate freezer")
			}
			check, err := openDB(dst)
			if err != nil {
				t.Fatal(err)
			}
			defer check.Close()
			if _, err := get(check, root[:]); !errors.Is(err, pebble.ErrNotFound) {
				t.Fatalf("legacy root survived: %v", err)
			}
			if id, err := get(check, append([]byte("L"), root[:]...)); err != nil || len(id) != 8 || id[7] != 1 {
				t.Fatal("lost root mapping")
			}
			original, err := openDB(src)
			if err != nil {
				t.Fatal(err)
			}
			defer original.Close()
			if v, err := get(original, root[:]); err != nil || !bytes.Equal(v, leaf) {
				t.Fatal("original was modified")
			}
		})
	}
}

func TestCopyPaths(t *testing.T) {
	parent, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	src := filepath.Join(parent, "source")
	if err := os.Mkdir(src, 0700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(parent, "alias")
	if err := os.Symlink(src, link); err != nil {
		t.Fatal(err)
	}
	for _, dst := range []string{src, parent, "relative", filepath.Join(src, "inside"), filepath.Join(link, "inside")} {
		if err := copyPaths(src, dst); err == nil {
			t.Fatalf("accepted path %q", dst)
		}
	}
}
