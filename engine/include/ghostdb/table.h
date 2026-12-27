// Storage engine for the `positions` table.
//
//   <dir>/dict_{vehicle,route,trip}.txt   string dictionaries (id = line number)
//   <dir>/seg_<n>.gdb                     immutable segments of sealed blocks, mmap'd
//   <dir>/wal.log                         rows not yet in a segment (replayed on open)
//
// Writes: append -> WAL -> per-route RowBuffer -> (full) seal_block -> checkpoint
// writes a segment, remaps it, and rewrites the WAL with only the open rows.
#pragma once
#include <cstdio>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <unordered_map>
#include <vector>

#include "ghostdb/block.h"
#include "ghostdb/schema.h"

namespace ghostdb {

class Dictionary {
 public:
  int32_t intern(std::string_view s);
  bool lookup(std::string_view s, int32_t* id) const;
  std::string get(int32_t id) const;
  size_t size() const;
  void save(const std::string& path) const;
  void load(const std::string& path);

 private:
  mutable std::shared_mutex mu_;
  std::vector<std::string> strs_;
  std::unordered_map<std::string, int32_t> map_;
};

struct BufferRef {
  std::shared_ptr<RowBuffer> buf;
  uint32_t n;
};

// The sealed blocks at one moment, immutable and shared by every query until the next seal.
// The columns nearly all queries prune on sit in flat arrays: testing them touches a few cache
// lines per hundred blocks instead of one or more per block.
struct BlockSet {
  std::vector<std::shared_ptr<const Block>> blocks;
  std::vector<int64_t> ts_min, ts_max;
  std::vector<int32_t> route;
};

struct Snapshot {
  std::shared_ptr<const BlockSet> set;
  const std::vector<std::shared_ptr<const Block>>& blocks() const { return set->blocks; }
  std::vector<BufferRef> active;
};

struct TableOptions {
  bool sync_wal = false;            // fsync the WAL after every append batch
  size_t checkpoint_blocks = 32;    // auto-checkpoint after this many unpersisted blocks
};

struct ColumnStats {
  uint64_t bytes = 0;
};

struct TableStats {
  uint64_t rows = 0, sealed_rows = 0, active_rows = 0;
  uint64_t blocks = 0, segments = 0, segment_file_bytes = 0, wal_bytes = 0;
  ColumnStats cols[kNumCols];
  uint64_t encoded_bytes = 0;  // sum of column payloads in sealed blocks
};

class Table {
 public:
  explicit Table(std::string dir, TableOptions opt = {});
  ~Table();
  Table(const Table&) = delete;
  Table& operator=(const Table&) = delete;

  void append(const RowInput* rows, size_t n);
  void checkpoint();
  Snapshot snapshot() const;
  Dictionary& dict(int col) { return dicts_[dict_index(col)]; }
  const Dictionary& dict(int col) const { return dicts_[dict_index(col)]; }
  TableStats stats() const;
  const std::string& dir() const { return dir_; }

 private:
  void insert_locked(const RowInput& r);
  void seal_locked(std::shared_ptr<RowBuffer>& buf);
  void checkpoint_locked();
  void write_segment_locked();
  void rewrite_wal_locked();
  void replay_wal();
  void open_wal_append();
  void load_segment(const std::string& path, uint32_t id);
  void open_locked();

  std::string dir_;
  TableOptions opt_;
  mutable std::mutex mu_;
  Dictionary dicts_[kNumDicts];
  std::unordered_map<int32_t, std::shared_ptr<RowBuffer>> active_;
  std::vector<std::shared_ptr<const Block>> blocks_;
  mutable std::shared_ptr<const BlockSet> set_;  // built on demand, dropped whenever blocks_ changes
  size_t unpersisted_ = 0;
  FILE* wal_ = nullptr;
  uint64_t wal_bytes_ = 0;
  uint32_t next_segment_ = 0;
  uint64_t segment_file_bytes_ = 0;
  uint32_t segments_ = 0;
  std::vector<uint32_t> live_segments_;
  int lock_fd_ = -1;
};

}  // namespace ghostdb
