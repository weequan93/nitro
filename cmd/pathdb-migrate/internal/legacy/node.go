// Copyright 2026, Offchain Labs, Inc.
// For license information, see https://github.com/OffchainLabs/nitro/blob/master/LICENSE.md

// Package legacy identifies the structure of legacy trie nodes.
package legacy

import (
	"github.com/ethereum/go-ethereum/common"
	"github.com/ethereum/go-ethereum/rlp"
)

// NodeShape checks a single RLP-encoded trie node, including inline children.
// Callers must separately check the key hash and account for contract code.
func NodeShape(blob []byte) bool {
	fields, rest, err := rlp.SplitList(blob)
	if err != nil || len(rest) != 0 || len(fields) == 0 {
		return false
	}
	n, err := rlp.CountValues(fields)
	if err != nil {
		return false
	}
	switch n {
	case 2:
		path, fields, err := rlp.SplitString(fields)
		if err != nil || len(path) == 0 || len(path) > 33 || path[0]>>4 > 3 || (path[0]&0x10 == 0 && path[0]&0x0f != 0) {
			return false
		}
		if path[0]&0x20 != 0 { // leaf
			value, tail, err := rlp.SplitString(fields)
			return err == nil && len(value) > 0 && len(tail) == 0
		}
		if len(path) == 1 && path[0] == 0 { // empty extension
			return false
		}
		tail, ok := legacyNodeRef(fields, false)
		return ok && len(tail) == 0
	case 17:
		for i := 0; i < 16; i++ {
			var ok bool
			fields, ok = legacyNodeRef(fields, true)
			if !ok {
				return false
			}
		}
		_, tail, err := rlp.SplitString(fields)
		return err == nil && len(tail) == 0
	default:
		return false
	}
}

func legacyNodeRef(fields []byte, allowEmpty bool) ([]byte, bool) {
	kind, val, tail, err := rlp.Split(fields)
	if err != nil {
		return nil, false
	}
	if kind == rlp.List {
		length := len(fields) - len(tail)
		return tail, length <= common.HashLength && NodeShape(fields[:length])
	}
	return tail, kind == rlp.String && (len(val) == common.HashLength || allowEmpty && len(val) == 0)
}
