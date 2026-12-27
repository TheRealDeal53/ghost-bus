#include "ghostdb/block.h"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <numeric>

#include "ghostdb/codecs.h"

namespace ghostdb {

RowBuffer::RowBuffer(int32_t p) : partition(p) {
  ts.reset(new int64_t[kBlockRows]);
  for (int c = 0; c < kNumCols; ++c) {
    if (is_int32_storage(c)) i32[c].reset(new int32_t[kBlockRows]);
    else if (kind_of(c) == ColKind::F64) f64[c].reset(new double[kBlockRows]);
  }
}

std::shared_ptr<Block> seal_block(const RowBuffer& buf, uint32_t n) {
  // Sort permutation by (vehicle, ts).
  std::vector<uint32_t> perm(n);
  std::iota(perm.begin(), perm.end(), 0u);
  const int32_t* veh = buf.i32[C_VEHICLE].get();
  const int64_t* ts = buf.ts.get();
  std::stable_sort(perm.begin(), perm.end(), [&](uint32_t a, uint32_t b) {
    return veh[a] != veh[b] ? veh[a] < veh[b] : ts[a] < ts[b];
  });

  auto blk = std::make_shared<Block>();
  blk->nrows = n;
  blk->partition = buf.partition;
  std::vector<std::vector<uint8_t>> enc(kNumCols);

  std::vector<int64_t> t64(n);
  std::vector<int32_t> t32(n);
  std::vector<double> tf(n);
  for (int c = 0; c < kNumCols; ++c) {
    ZoneMap& z = blk->cols[c].zm;
    z.has_sum = true;
    switch (kind_of(c)) {
      case ColKind::TS:
        for (uint32_t i = 0; i < n; ++i) t64[i] = ts[perm[i]];
        for (uint32_t i = 0; i < n; ++i) { z.imin = std::min(z.imin, t64[i]); z.imax = std::max(z.imax, t64[i]); z.isum += t64[i]; }
        z.nonnull = n;
        enc[c] = encode_ts(t64.data(), n);
        break;
      case ColKind::DICT:
      case ColKind::I32: {
        const int32_t* src = buf.i32[c].get();
        for (uint32_t i = 0; i < n; ++i) t32[i] = src[perm[i]];
        for (uint32_t i = 0; i < n; ++i) {
          if (t32[i] == kNullI32) { z.nulls++; continue; }
          z.nonnull++;
          z.imin = std::min<int64_t>(z.imin, t32[i]);
          z.imax = std::max<int64_t>(z.imax, t32[i]);
          z.isum += t32[i];
          if (kind_of(c) == ColKind::DICT) {
            unsigned bb = bloom_bit(t32[i]);
            z.bloom[bb >> 6] |= 1ull << (bb & 63);
          }
        }
        enc[c] = encode_i32(t32.data(), n);
        break;
      }
      case ColKind::F64: {
        const double* src = buf.f64[c].get();
        for (uint32_t i = 0; i < n; ++i) tf[i] = src[perm[i]];
        bool any = false;
        for (uint32_t i = 0; i < n; ++i) {
          if (std::isnan(tf[i])) { z.nulls++; continue; }
          z.nonnull++;
          if (!any) { z.fmin = z.fmax = tf[i]; any = true; }
          z.fmin = std::min(z.fmin, tf[i]);
          z.fmax = std::max(z.fmax, tf[i]);
          z.fsum += tf[i];
        }
        enc[c] = encode_f64(tf.data(), n);
        break;
      }
    }
  }
  size_t total = 0;
  for (auto& e : enc) total += e.size();
  auto bytes = std::make_shared<std::vector<uint8_t>>();
  bytes->reserve(total);
  std::vector<size_t> offs(kNumCols);
  for (int c = 0; c < kNumCols; ++c) {
    offs[c] = bytes->size();
    bytes->insert(bytes->end(), enc[c].begin(), enc[c].end());
  }
  for (int c = 0; c < kNumCols; ++c) {
    blk->cols[c].data = bytes->data() + offs[c];
    blk->cols[c].size = uint32_t(enc[c].size());
  }
  blk->owner = bytes;
  return blk;
}

void decode_column(const Block& b, int col, int64_t* ts_out, int32_t* i32_out, double* f64_out) {
  const ColumnChunk& ch = b.cols[col];
  switch (kind_of(col)) {
    case ColKind::TS: decode_ts(ch.data, ch.size, b.nrows, ts_out); break;
    case ColKind::DICT:
    case ColKind::I32: decode_i32(ch.data, ch.size, b.nrows, i32_out); break;
    case ColKind::F64: decode_f64(ch.data, ch.size, b.nrows, f64_out); break;
  }
}

}  // namespace ghostdb
