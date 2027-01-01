// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"math/big"
	"path/filepath"
	"testing"

	"github.com/cockroachdb/pebble"
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/core/types"
	"github.com/ethereum/go-ethereum/crypto"
	"github.com/ethereum/go-ethereum/rlp"
)

type fixtureWriter struct{ *pebble.DB }

func (w fixtureWriter) Put(k, v []byte) error { return w.Set(k, v, pebble.Sync) }
func (w fixtureWriter) Delete(k []byte) error { return w.DB.Delete(k, pebble.Sync) }

func get(db *pebble.DB, k []byte) ([]byte, error) {
	v, closer, err := db.Get(k)
	if err != nil {
		return nil, err
	}
	return bytes.Clone(v), closer.Close()
}

func TestFilteredCopy(t *testing.T) {
	for _, version := range []pebble.FormatMajorVersion{pebble.FormatMostCompatible, pebble.FormatNewest} {
		t.Run(fmt.Sprint(version), func(t *testing.T) {
			base := t.TempDir()
			src, dst := filepath.Join(base, "source"), filepath.Join(base, "candidate")
			w, err := pebble.Open(src, &pebble.Options{FormatMajorVersion: version})
			if err != nil {
				t.Fatal(err)
			}
			put := func(k, v []byte) {
				t.Helper()
				if err := w.Set(k, v, pebble.Sync); err != nil {
					t.Fatal(err)
				}
			}
			pw := fixtureWriter{w}
			trie := []byte("persisted root")
			rawdb.WriteAccountTrieNode(pw, nil, trie)
			rawdb.WritePersistentStateID(pw, 95)
			head := &types.Header{Number: big.NewInt(100), Difficulty: new(big.Int), Root: common.Hash{0xff}}
			rawdb.WriteHeader(pw, head)
			rawdb.WriteHeadHeaderHash(pw, head.Hash())
			rawdb.WriteCanonicalHash(pw, head.Hash(), 100)
			var keys []common.Hash
			var values [][]byte
			for i := 0; len(keys) < 3; i++ {
				v, err := rlp.EncodeToBytes([][]byte{{0x20}, []byte(fmt.Sprintf("leaf-%d", i))})
				if err != nil {
					t.Fatal(err)
				}
				h := crypto.Keccak256Hash(v)
				if h[0] == []byte{0x00, 0x63, 0xff}[len(keys)] {
					keys, values = append(keys, h), append(values, v)
					put(h[:], v)
				}
			}
			rawdb.WriteCode(pw, keys[1], values[1])
			near := append(bytes.Clone(keys[0][:]), 0)
			put(near, []byte("app key adjacent to filtered key"))
			put([]byte("deleted"), []byte("hidden by range tombstone"))
			if err := w.DeleteRange([]byte("deleted"), []byte("deletee"), pebble.Sync); err != nil {
				t.Fatal(err)
			}
			var ambiguous common.Hash
			var ambiguity []byte
			for i := 0; ; i++ {
				ambiguity = []byte(fmt.Sprintf("not a trie node %d", i))
				ambiguous = crypto.Keccak256Hash(ambiguity)
				if ambiguous[0] == 0x63 {
					break
				}
			}
			put(ambiguous[:], ambiguity)
			for i := 0; i < 40; i++ {
				put([]byte(fmt.Sprintf("structured-%02d", i)), bytes.Repeat([]byte{byte(i)}, 123))
			}
			if err := w.Close(); err != nil {
				t.Fatal(err)
			}
			r, err := openDB(src)
			if err != nil {
				t.Fatal(err)
			}
			defer r.Close()
			protected, err := loadProtectedCode(r)
			if err != nil {
				t.Fatal(err)
			}
			if err := buildAndVerifyCopy(context.Background(), r, dst, protected, 0, 100); err != nil {
				t.Fatal(err)
			}
			check, err := openDB(dst)
			if err != nil {
				t.Fatal(err)
			}
			defer check.Close()
			for _, k := range [][]byte{keys[0][:], keys[2][:], []byte("deleted")} {
				if _, err := get(check, k); !errors.Is(err, pebble.ErrNotFound) {
					t.Fatalf("unexpected copied key %x: %v", k, err)
				}
			}
			for _, k := range [][]byte{keys[1][:], append([]byte{'c'}, keys[1][:]...), near, ambiguous[:]} {
				got, err := get(check, k)
				want, sourceErr := get(r, k)
				if err != nil || sourceErr != nil || !bytes.Equal(got, want) {
					t.Fatalf("copy lost a retained key %x: %v / %v", k, err, sourceErr)
				}
			}
			if orig, err := get(r, keys[0][:]); err != nil || !bytes.Equal(orig, values[0]) {
				t.Fatal("original trie key changed")
			}
			if err := copyPaths(src, dst); err == nil {
				t.Fatal("existing destination was accepted")
			}
		})
	}
}
