// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/cockroachdb/pebble"
	"github.com/cockroachdb/pebble/bloom"
	"github.com/cockroachdb/pebble/objstorage/objstorageprovider"
	"github.com/cockroachdb/pebble/sstable"
	"github.com/cockroachdb/pebble/vfs"
	"golang.org/x/sys/unix"

	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/core/rawdb"
	"github.com/ethereum/go-ethereum/crypto"

	"github.com/offchainlabs/nitro/cmd/pathdb-migrate/internal/legacy"
)

func filesystemFree(dir string) (uint64, error) {
	var s unix.Statfs_t
	if err := unix.Statfs(dir, &s); err != nil {
		return 0, err
	}
	if s.Bavail <= 0 || s.Bsize <= 0 {
		return 0, errors.New("no available filesystem blocks")
	}
	return uint64(s.Bavail) * uint64(s.Bsize), nil
}

func openDB(dir string) (*pebble.DB, error) {
	cache := pebble.NewCache(256 << 20)
	defer cache.Unref()
	return pebble.Open(dir, &pebble.Options{
		Cache: cache, MaxOpenFiles: 1024, ReadOnly: true, ErrorIfNotExists: true,
	})
}

func loadProtectedCode(db *pebble.DB) (protected map[common.Hash]struct{}, err error) {
	if len(rawdb.CodePrefix) != 1 || rawdb.CodePrefix[0] != 'c' {
		return nil, errors.New("unexpected code prefix")
	}
	it, err := db.NewIter(&pebble.IterOptions{LowerBound: []byte{'c'}, UpperBound: []byte{'d'}})
	if err != nil {
		return nil, err
	}
	defer func() { err = errors.Join(err, it.Close()) }()
	protected = make(map[common.Hash]struct{})
	for ok := it.First(); ok; ok = it.Next() {
		if len(it.Key()) == 1+common.HashLength {
			protected[common.Hash(it.Key()[1:])] = struct{}{}
			if len(protected) > 1<<22 {
				return nil, errors.New("too many code-shaped keys in prefix c")
			}
		}
	}
	return protected, it.Error()
}

func copyPaths(src, dst string) error {
	if !filepath.IsAbs(src) || !filepath.IsAbs(dst) || filepath.Clean(src) != src || filepath.Clean(dst) != dst {
		return errors.New("copy paths must be clean and absolute")
	}
	parent := filepath.Dir(dst)
	for _, p := range []string{src, parent} {
		if resolved, err := filepath.EvalSymlinks(p); err != nil || p != resolved {
			return fmt.Errorf("copy path is missing or uses a symlink: %s", p)
		}
	}
	if dst == src || strings.HasPrefix(dst, src+string(filepath.Separator)) || strings.HasPrefix(src, dst+string(filepath.Separator)) {
		return errors.New("candidate and source must be separate directories")
	}
	// SSTs are built and ingested entirely inside dst. A separate volume can
	// provide scratch space without consuming the original archive's reserve.
	if _, err := os.Lstat(dst); !errors.Is(err, os.ErrNotExist) {
		return errors.New("candidate must not exist")
	}
	return nil
}

func copyCapacity(src, parent string, reserve uint64) error {
	items, err := os.ReadDir(src)
	if err != nil {
		return err
	}
	var size uint64
	for _, item := range items {
		name := item.Name()
		if !strings.HasSuffix(name, ".sst") {
			continue
		}
		if _, err := strconv.ParseUint(strings.TrimSuffix(name, ".sst"), 10, 64); err != nil {
			return fmt.Errorf("unrecognized SST name: %s", name)
		}
		st, err := item.Info()
		if err != nil || !st.Mode().IsRegular() || st.Size() <= 0 {
			return fmt.Errorf("invalid source SST: %s", name)
		}
		if uint64(st.Size()) > ^uint64(0)-size {
			return errors.New("SST sizes exceed the capacity counter")
		}
		size += uint64(st.Size())
	}
	free, err := filesystemFree(parent)
	if err != nil {
		return err
	}
	if size == 0 || free < reserve || size > (free-reserve)/2 {
		return fmt.Errorf("copy space screen failed: SST bytes=%d free bytes=%d reserve=%d", size, free, reserve)
	}
	fmt.Printf("COPY_SPACE_PASS sst_bytes=%d free_bytes=%d reserve_bytes=%d\n", size, free, reserve)
	return nil
}

type copyDigest struct {
	hash.Hash
	count, size uint64
}

func (s *copyDigest) add(k, v []byte) {
	var frame [16]byte
	binary.BigEndian.PutUint64(frame[:8], uint64(len(k)))
	binary.BigEndian.PutUint64(frame[8:], uint64(len(v)))
	s.Write(frame[:])
	s.Write(k)
	s.Write(v)
	s.count++
	s.size += uint64(len(k)) + uint64(len(v))
}

func rejectRangeKeys(db *pebble.DB) (err error) {
	if db.FormatMajorVersion() < pebble.FormatRangeKeys {
		return nil
	}
	it, err := db.NewIter(&pebble.IterOptions{KeyTypes: pebble.IterKeyTypeRangesOnly})
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, it.Close()) }()
	if it.First() {
		return errors.New("source contains Pebble range keys; cannot verify a points-only copy")
	}
	return it.Error()
}

type tableCopy struct {
	dst                         *pebble.DB
	root, stage                 string
	options                     sstable.WriterOptions
	writer                      *sstable.Writer
	sequence, size, limit, free uint64
	files                       []string
}

func (s *tableCopy) space() error {
	available, err := filesystemFree(s.root)
	if err != nil {
		return err
	}
	if available < s.free || available-s.free < s.limit {
		return fmt.Errorf("filtered copy disk reserve reached: free=%d reserve=%d", available, s.free)
	}
	return nil
}

func (s *tableCopy) add(k, v []byte) error {
	if s.writer == nil {
		if err := s.space(); err != nil {
			return err
		}
		name := filepath.Join(s.stage, fmt.Sprintf("%08d.sst", s.sequence))
		f, err := vfs.Default.Create(name)
		if err != nil {
			return err
		}
		s.files = append(s.files, name)
		s.sequence++
		s.writer = sstable.NewWriter(objstorageprovider.NewFileWritable(f), s.options)
	}
	if err := s.writer.Set(k, v); err != nil {
		return err
	}
	s.size += uint64(len(k)) + uint64(len(v))
	if s.size >= s.limit {
		return s.finish(false)
	}
	return nil
}

func (s *tableCopy) finish(final bool) error {
	if s.writer != nil {
		err := s.writer.Close()
		s.writer, s.size = nil, 0
		if err != nil {
			return err
		}
	}
	if len(s.files) > 0 && (final || len(s.files) >= 16) {
		if err := s.space(); err != nil {
			return err
		}
		if err := s.dst.Ingest(s.files); err != nil {
			return err
		}
		s.files = s.files[:0]
	}
	return nil
}

func scanCopy(ctx context.Context, db *pebble.DB, stage *tableCopy, protected map[common.Hash]struct{}) (digest copyDigest, dropped, ambiguous, savedCode uint64, err error) {
	digest = copyDigest{Hash: sha256.New()}
	it, err := db.NewIter(nil)
	if err != nil {
		return digest, 0, 0, 0, err
	}
	defer func() { err = errors.Join(err, it.Close()) }()
	hasher := crypto.NewKeccakState()
	last := time.Now()
	for ok := it.First(); ok; ok = it.Next() {
		if err = ctx.Err(); err != nil {
			return
		}
		k := it.Key()
		v, valErr := it.ValueAndErr()
		if valErr != nil {
			err = valErr
			return
		}
		skip := false
		if len(k) == common.HashLength {
			if _, keep := protected[common.Hash(k)]; keep {
				savedCode++
			} else if crypto.HashData(hasher, v) == common.Hash(k) {
				if legacy.NodeShape(v) {
					if stage == nil {
						err = fmt.Errorf("unexpected legacy trie key in prefix 0x%02x", k[0])
						return
					}
					dropped++
					skip = true
				} else {
					ambiguous++
				}
			}
		}
		if !skip {
			digest.add(k, v)
			if stage != nil {
				if err = stage.add(k, v); err != nil {
					return
				}
			}
		}
		if (digest.count+dropped)%65536 == 0 && time.Since(last) >= 30*time.Second {
			fmt.Printf("COPY_PROGRESS verify=%t prefix=%x kept=%d kept_bytes=%d filtered=%d\n", stage == nil, k[:min(1, len(k))], digest.count, digest.size, dropped)
			last = time.Now()
		}
	}
	err = it.Error()
	return
}

func buildAndVerifyCopy(ctx context.Context, db *pebble.DB, dst string, protected map[common.Hash]struct{}, reserve, tableBytes uint64) (err error) {
	if err := rejectRangeKeys(db); err != nil {
		return err
	}
	if err := os.Mkdir(dst, 0700); err != nil {
		return err
	}
	staging, err := os.MkdirTemp(dst, ".copy-sst-")
	if err != nil {
		return err
	}
	format := db.FormatMajorVersion()
	options := (&pebble.Options{
		FormatMajorVersion: format, ErrorIfExists: true, MaxOpenFiles: 1024, DisableAutomaticCompactions: true,
		Levels: []pebble.LevelOptions{{FilterPolicy: bloom.FilterPolicy(10), FilterType: pebble.TableFilter}},
	}).EnsureDefaults()
	out, err := pebble.Open(dst, options)
	if err != nil {
		return err
	}
	stage := &tableCopy{dst: out, root: dst, stage: staging, options: options.MakeWriterOptions(0, format.MaxTableFormat()), free: reserve, limit: tableBytes}
	defer func() {
		if stage.writer != nil {
			err = errors.Join(err, stage.writer.Close())
		}
		if out != nil {
			err = errors.Join(err, out.Close())
		}
	}()
	fmt.Printf("COPY_BEGIN candidate=%s protected_code_hashes=%d\n", dst, len(protected))
	first, removed, ambiguous, bareCode, err := scanCopy(ctx, db, stage, protected)
	if err != nil {
		return err
	}
	if first.count == 0 || removed == 0 {
		return errors.New("source retained or filtered zero keys unexpectedly")
	}
	if err := stage.finish(true); err != nil {
		return err
	}
	err = out.Close()
	out = nil
	if err != nil {
		return err
	}
	if err := os.Remove(staging); err != nil { // Only remove our now empty scratch directory.
		return err
	}
	fmt.Printf("COPY_WRITTEN kept=%d filtered=%d ambiguous_kept=%d protected_bare_kept=%d\n", first.count, removed, ambiguous, bareCode)
	r, err := openDB(dst)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, r.Close()) }()
	second, _, dstAmbiguous, dstBareCode, err := scanCopy(ctx, r, nil, protected)
	if err != nil {
		return err
	}
	if first.count != second.count || first.size != second.size || !bytes.Equal(first.Sum(nil), second.Sum(nil)) ||
		ambiguous != dstAmbiguous || bareCode != dstBareCode {
		return errors.New("candidate does not exactly match the retained source KV stream")
	}
	fmt.Printf("COPY_KV_VERIFIED kept=%d kept_bytes=%d filtered=%d sha256=%s\n", second.count, second.size, removed, hex.EncodeToString(second.Sum(nil)))
	return nil
}
