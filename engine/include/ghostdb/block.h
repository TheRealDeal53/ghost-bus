// Blocks: the unit of storage, compression and skipping.
//
// Rows are partitioned by route at ingest (one open RowBuffer per route), so a
// sealed block holds <= kBlockRows rows of a single route. On seal the rows are
// sorted by (vehicle, ts) so consecutive values come from the same bus, which
// is what makes delta-of-delta timestamps and XOR-compressed coordinates small.
#pragma once
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "ghostdb/schema.h"

namespace ghostdb {

struct ZoneMap {
  int64_t imin = INT64_MAX, imax = INT64_MIN;  // TS / I32 / DICT columns (non-null values)
  double fmin = 0, fmax = 0;                   // F64 columns (non-NaN values)
  uint64_t bloom[4] = {0, 0, 0, 0};            // DICT columns: 256-bit id membership filter
  uint32_t nulls = 0;
  uint32_t nonnull = 0;
  int64_t isum = 0;      // TS / I32 columns: exact sum of non-null values
  double fsum = 0;       // F64 columns
  bool has_sum = false;  // false in segments written before format v4
};

inline unsigned bloom_bit(int32_t id) { return unsigned((uint64_t(uint32_t(id)) * 0x9E3779B97F4A7C15ull) >> 56); }
inline bool bloom_maybe(const ZoneMap& z, int32_t id) {
  unsigned b = bloom_bit(id);
  return (z.bloom[b >> 6] >> (b & 63)) & 1;
}

struct ColumnChunk {
  const uint8_t* data = nullptr;
  uint32_t size = 0;
  ZoneMap zm;
};

struct Block {
  uint32_t nrows = 0;
  int32_t partition = 0;  // route dictionary id
  ColumnChunk cols[kNumCols];
  std::shared_ptr<const void> owner;  // keeps the backing bytes (heap or mmap) alive
  bool persisted = false;
};

// Append-only structure-of-arrays buffer for one route. Capacity is fixed, so
// appends never move existing data and readers can scan [0, n) of a snapshot
// without holding the table lock.
struct RowBuffer {
  explicit RowBuffer(int32_t partition);
  int32_t partition;
  uint32_t count = 0;
  std::unique_ptr<int64_t[]> ts;
  std::unique_ptr<int32_t[]> i32[kNumCols];
  std::unique_ptr<double[]> f64[kNumCols];
};

// Encode the first n rows of buf into a sealed in-memory block.
std::shared_ptr<Block> seal_block(const RowBuffer& buf, uint32_t n);

// Decode one column of a sealed block into caller-provided storage (n rows).
void decode_column(const Block& b, int col, int64_t* ts_out, int32_t* i32_out, double* f64_out);

// Raw (uncompressed fixed-width) bytes per row, used for compression ratios.
inline constexpr size_t kRawRowBytes = 8 + 4 * 3 + 8 * 4 + 4 * 2;

}  // namespace ghostdb
