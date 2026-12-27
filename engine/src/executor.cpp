#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstring>
#include <unordered_map>
#include <unordered_set>

#include "ghostdb/jit.h"
#include "ghostdb/query.h"
#include "ghostdb/simd.h"
#include "ghostdb/table.h"
#include "ghostdb/thread_pool.h"

namespace ghostdb {
namespace {

using Clock = std::chrono::steady_clock;
double ms_since(Clock::time_point t) { return std::chrono::duration<double, std::milli>(Clock::now() - t).count(); }

struct GroupKey {
  int64_t k[3] = {0, 0, 0};
  bool operator==(const GroupKey& o) const { return k[0] == o.k[0] && k[1] == o.k[1] && k[2] == o.k[2]; }
};
struct GroupKeyHash {
  size_t operator()(const GroupKey& g) const {
    uint64_t h = 0x9E3779B97F4A7C15ull;
    for (int64_t v : g.k) { h ^= uint64_t(v) + 0x9E3779B97F4A7C15ull + (h << 6) + (h >> 2); }
    return size_t(h);
  }
};

struct AggState {
  int64_t count = 0;
  double sum = 0;
  double fmin = INFINITY, fmax = -INFINITY;
  int64_t imin = INT64_MAX, imax = INT64_MIN;
  std::unique_ptr<std::unordered_set<int64_t>> distinct;
};

struct AggTable {
  size_t naggs = 0;
  std::unordered_map<GroupKey, size_t, GroupKeyHash> index;
  std::vector<GroupKey> keys;
  std::vector<AggState> states;  // naggs per group
  AggState* group(const GroupKey& k) {
    auto [it, ins] = index.emplace(k, keys.size());
    if (ins) {
      keys.push_back(k);
      states.resize(states.size() + naggs);
    }
    return &states[it->second * naggs];
  }
};

// Column access for one unit of work: a sealed block (decoded lazily into
// per-worker scratch) or an open RowBuffer (read in place).
struct View {
  const Block* blk = nullptr;
  const RowBuffer* buf = nullptr;
  uint32_t n = 0;
  uint32_t decoded = 0;
  std::vector<int64_t>* ts_s;
  std::vector<int32_t>* i32_s;
  std::vector<double>* f64_s;

  const void* col(int c) {
    if (buf) {
      if (kind_of(c) == ColKind::TS) return buf->ts.get();
      if (kind_of(c) == ColKind::F64) return buf->f64[c].get();
      return buf->i32[c].get();
    }
    if (!(decoded >> c & 1)) {
      if (kind_of(c) == ColKind::TS) ts_s->resize(kBlockRows);
      else if (kind_of(c) == ColKind::F64) f64_s[c].resize(kBlockRows);
      else i32_s[c].resize(kBlockRows);
      decode_column(*blk, c, ts_s->data(), i32_s[c].data(), f64_s[c].data());
      decoded |= 1u << c;
    }
    return kind_of(c) == ColKind::TS ? static_cast<const void*>(ts_s->data())
         : kind_of(c) == ColKind::F64 ? static_cast<const void*>(f64_s[c].data())
                                      : static_cast<const void*>(i32_s[c].data());
  }
  const int64_t* ts() { return static_cast<const int64_t*>(col(C_TS)); }
  const int32_t* i32(int c) { return static_cast<const int32_t*>(col(c)); }
  const double* f64(int c) { return static_cast<const double*>(col(c)); }
};

struct Worker {
  std::vector<int64_t> ts;  // decode scratch, sized the first time a column is needed
  std::vector<int32_t> i32[kNumCols];
  std::vector<double> f64[kNumCols];
  std::vector<uint8_t> mask;
  std::vector<uint32_t> idx;
  AggTable agg;
  std::vector<std::vector<Value>> rows;
  QueryStats st;
};

// Zone-map decision for one predicate: 0 = block can be skipped, 1 = must
// evaluate per row, 2 = every row passes (no need to decode the column).
int prune_range(const RangePred& r, const ZoneMap& z, uint32_t nrows) {
  if (kind_of(r.col) == ColKind::F64) {
    if (z.nonnull == 0) return 0;
    if (z.fmax < r.flo || z.fmin > r.fhi) return 0;
    return (z.nulls == 0 && z.fmin >= r.flo && z.fmax <= r.fhi) ? 2 : 1;
  }
  if (z.nonnull == 0) return 0;
  if (z.imax < r.ilo || z.imin > r.ihi) return 0;
  (void)nrows;
  return (z.nulls == 0 && z.imin >= r.ilo && z.imax <= r.ihi) ? 2 : 1;
}

int prune_set(const SetPred& s, const Block& b) {
  const ZoneMap& z = b.cols[s.col].zm;
  if (s.col == C_ROUTE) {  // partition key: exact
    bool in = std::find(s.ids.begin(), s.ids.end(), b.partition) != s.ids.end();
    return in != s.negate ? 2 : 0;
  }
  bool single = z.nulls == 0 && z.nonnull > 0 && z.imin == z.imax;
  if (single) {
    bool in = std::find(s.ids.begin(), s.ids.end(), int32_t(z.imin)) != s.ids.end();
    return in != s.negate ? 2 : 0;
  }
  if (!s.negate) {
    if (z.nonnull == 0) return 0;
    bool maybe = false;
    for (int32_t id : s.ids)
      if (id >= z.imin && id <= z.imax && bloom_maybe(z, id)) { maybe = true; break; }
    return maybe ? 1 : 0;
  }
  return 1;
}

int64_t floor_bucket(int64_t t, int64_t w) {
  int64_t q = t / w;
  if (t < 0 && q * w != t) --q;
  return q * w;
}

// Raw value of column c at row i as int64 (dict ids stay ids; resolved later).
inline int64_t key_value(const KeySpec& k, View& v, uint32_t i) {
  if (kind_of(k.col) == ColKind::TS) {
    int64_t t = v.ts()[i];
    if (!k.bucket_ms) return t;
    return floor_bucket(t, k.bucket_ms);
  }
  return v.i32(k.col)[i];
}

// Fold rows [from, to) of the selection (all rows when sel is null) into one state.
void agg_run(AggState& s, const AggSpec& a, View& v, const uint32_t* sel, uint32_t from, uint32_t to) {
  if (a.fn == AggFn::COUNT_STAR) { s.count += to - from; return; }
  auto each = [&](auto&& f) {
    if (sel) for (uint32_t j = from; j < to; ++j) f(sel[j]);
    else for (uint32_t i = from; i < to; ++i) f(i);
  };
  const int c = a.col;
  const ColKind kind = kind_of(c);
  if (a.fn == AggFn::COUNT_DISTINCT) {
    if (!s.distinct) s.distinct = std::make_unique<std::unordered_set<int64_t>>();
    int64_t last = 0;
    bool any = false;
    auto add = [&](int64_t k) {  // rows are sorted by vehicle, so repeats come in runs
      s.count++;
      if (any && k == last) return;
      s.distinct->insert(k);
      last = k;
      any = true;
    };
    if (kind == ColKind::F64) {
      const double* x = v.f64(c);
      each([&](uint32_t i) { if (!std::isnan(x[i])) { int64_t k; std::memcpy(&k, &x[i], 8); add(k); } });
    } else if (kind == ColKind::TS) {
      const int64_t* x = v.ts();
      each([&](uint32_t i) { add(x[i]); });
    } else {
      const int32_t* x = v.i32(c);
      each([&](uint32_t i) { if (x[i] != kNullI32) add(x[i]); });
    }
    return;
  }
  // COUNT, SUM, AVG, MIN and MAX share one loop; locals let the compiler keep everything in registers
  if (kind == ColKind::F64) {
    const double* x = v.f64(c);
    int64_t n = 0;
    double sum = 0, lo = s.fmin, hi = s.fmax;
    each([&](uint32_t i) {
      if (std::isnan(x[i])) return;
      ++n; sum += x[i]; lo = std::min(lo, x[i]); hi = std::max(hi, x[i]);
    });
    s.count += n; s.sum += sum; s.fmin = lo; s.fmax = hi;
  } else {
    int64_t n = 0, sum = 0, lo = s.imin, hi = s.imax;  // at most 4096 values: cannot overflow
    if (kind == ColKind::TS) {
      const int64_t* x = v.ts();
      each([&](uint32_t i) { ++n; sum += x[i]; lo = std::min(lo, x[i]); hi = std::max(hi, x[i]); });
    } else {
      const int32_t* x = v.i32(c);
      int32_t l = INT32_MAX, h = INT32_MIN;
      each([&](uint32_t i) {
        const bool ok = x[i] != kNullI32;  // branch-free, so it vectorises
        n += ok; sum += ok ? x[i] : 0; l = std::min(l, ok ? x[i] : INT32_MAX); h = std::max(h, ok ? x[i] : INT32_MIN);
      });
      if (n) { lo = std::min<int64_t>(lo, l); hi = std::max<int64_t>(hi, h); }
    }
    s.count += n; s.sum += double(sum); s.imin = lo; s.imax = hi;
  }
}

// Fold a whole sealed block from its zone map, without decoding. False if this aggregate needs the rows.
bool agg_block(AggState& s, const AggSpec& a, const Block& b) {
  if (a.fn == AggFn::COUNT_STAR) { s.count += b.nrows; return true; }
  const ZoneMap& z = b.cols[a.col].zm;
  if (a.fn == AggFn::COUNT_DISTINCT || ((a.fn == AggFn::SUM || a.fn == AggFn::AVG) && !z.has_sum)) return false;
  if (!z.nonnull) return true;
  s.count += z.nonnull;
  s.sum += kind_of(a.col) == ColKind::F64 ? z.fsum : double(z.isum);
  if (kind_of(a.col) == ColKind::F64) {
    s.fmin = std::min(s.fmin, z.fmin);
    s.fmax = std::max(s.fmax, z.fmax);
  } else {
    s.imin = std::min(s.imin, z.imin);
    s.imax = std::max(s.imax, z.imax);
  }
  return true;
}

// True if every row of the unit has the same value for this key (blocks and buffers hold one route).
bool constant_key(const KeySpec& k, const View& v, int64_t* out) {
  if (v.buf) {
    *out = v.buf->partition;
    return k.col == C_ROUTE;
  }
  const ZoneMap& z = v.blk->cols[k.col].zm;
  if (z.nulls || !z.nonnull) return false;
  if (kind_of(k.col) == ColKind::TS && k.bucket_ms) {
    *out = floor_bucket(z.imin, k.bucket_ms);
    return *out == floor_bucket(z.imax, k.bucket_ms);
  }
  *out = z.imin;
  return z.imin == z.imax;
}

void merge_agg(AggState& d, AggState& s) {
  d.count += s.count;
  d.sum += s.sum;
  d.fmin = std::min(d.fmin, s.fmin);
  d.fmax = std::max(d.fmax, s.fmax);
  d.imin = std::min(d.imin, s.imin);
  d.imax = std::max(d.imax, s.imax);
  if (s.distinct) {
    if (!d.distinct) d.distinct = std::move(s.distinct);
    else d.distinct->insert(s.distinct->begin(), s.distinct->end());
  }
}

Value final_agg(const AggState& s, const AggSpec& a) {
  switch (a.fn) {
    case AggFn::COUNT_STAR:
    case AggFn::COUNT: return Value::integer(s.count);
    case AggFn::COUNT_DISTINCT: return Value::integer(s.distinct ? int64_t(s.distinct->size()) : 0);
    default: break;
  }
  if (s.count == 0) return Value::null();
  bool f = kind_of(a.col) == ColKind::F64;
  switch (a.fn) {
    case AggFn::SUM: return Value::real(s.sum);
    case AggFn::AVG: return Value::real(s.sum / double(s.count));
    case AggFn::MIN:
      if (f) return Value::real(s.fmin);
      return kind_of(a.col) == ColKind::TS ? Value::time(s.imin) : Value::integer(s.imin);
    case AggFn::MAX:
      if (f) return Value::real(s.fmax);
      return kind_of(a.col) == ColKind::TS ? Value::time(s.imax) : Value::integer(s.imax);
    default: return Value::null();
  }
}

// Raw (unresolved) value of column c; dict columns are returned as INT ids.
Value raw_value(int c, View& v, uint32_t i) {
  switch (kind_of(c)) {
    case ColKind::TS: return Value::time(v.ts()[i]);
    case ColKind::F64: {
      double x = v.f64(c)[i];
      return std::isnan(x) ? Value::null() : Value::real(x);
    }
    default: {
      int32_t x = v.i32(c)[i];
      return x == kNullI32 ? Value::null() : Value::integer(x);
    }
  }
}

int cmp_values(const Value& a, const Value& b) {
  if (a.t == VType::NUL || b.t == VType::NUL) return (a.t == VType::NUL) - (b.t == VType::NUL);  // NULLs last
  if (a.t == VType::STRING || b.t == VType::STRING) return a.s.compare(b.s);
  double x = a.t == VType::FLOAT ? a.f : double(a.i);
  double y = b.t == VType::FLOAT ? b.f : double(b.i);
  if (a.t != VType::FLOAT && b.t != VType::FLOAT) return a.i < b.i ? -1 : a.i > b.i;
  return x < y ? -1 : x > y;
}

}  // namespace

ResultSet execute_plan(const Plan& plan, Table& table, ThreadPool& pool, JitCompiler* jit) {
  auto t0 = Clock::now();
  ResultSet rs;
  for (auto& o : plan.outs)
    if (!o.hidden) { rs.names.push_back(o.name); rs.types.push_back(o.type); }

  if (plan.explain) {
    rs.names = {"plan"};
    rs.types = {VType::STRING};
    std::string d = plan.describe(table);
    size_t s = 0;
    while (s <= d.size()) {
      size_t e = d.find('\n', s);
      if (e == std::string::npos) e = d.size();
      rs.rows.push_back({Value::str(d.substr(s, e - s))});
      s = e + 1;
    }
    rs.plan = d;
    return rs;
  }

  Snapshot snap = table.snapshot();
  const auto& blocks = snap.blocks();
  rs.stats.blocks_total = blocks.size();

  FilterKernel kernel = nullptr;
  bool has_preds = !plan.ranges.empty() || !plan.sets.empty() || !plan.nes.empty();
  if (plan.use_jit && jit && has_preds) {
    std::string err;
    kernel = jit->get(plan, &err);  // no compiler, or it failed: the interpreted filter gives the same answer
    rs.stats.jit = kernel != nullptr;
  }

  // Prune on time and route first, over the flat arrays; only what survives is handed to threads.
  std::vector<uint32_t> units;
  if (!plan.always_empty) {
    const BlockSet& set = *snap.set;
    std::vector<uint8_t> keep(blocks.size(), 1);
    for (auto& r : plan.ranges)
      if (r.col == C_TS)
        for (size_t i = 0; i < keep.size(); ++i) keep[i] &= uint8_t(set.ts_max[i] >= r.ilo) & uint8_t(set.ts_min[i] <= r.ihi);
    for (auto& p : plan.sets)
      if (p.col == C_ROUTE)
        for (size_t i = 0; i < keep.size(); ++i)
          if (keep[i]) keep[i] = (std::find(p.ids.begin(), p.ids.end(), set.route[i]) != p.ids.end()) != p.negate;
    for (size_t i = 0; i < keep.size(); ++i)
      if (keep[i]) units.push_back(uint32_t(i));
    rs.stats.blocks_skipped += blocks.size() - units.size();
    for (size_t i = 0; i < snap.active.size(); ++i) units.push_back(uint32_t(blocks.size() + i));
  }
  const size_t nunits = units.size();
  // Waking the pool costs more than a few blocks of work.
  const bool inline_run = nunits <= 8;
  size_t nslots = inline_run ? 1 : pool.slots();
  std::vector<std::unique_ptr<Worker>> workers(nslots);
  for (auto& w : workers) {
    w = std::make_unique<Worker>();
    w->agg.naggs = plan.aggs.size();
  }
  std::atomic<int64_t> produced{0};
  bool early_stop = !plan.aggregate && plan.order.empty() && plan.limit >= 0;

  auto run_unit = [&](size_t slot, size_t at) {
    const size_t u = units[at];
    Worker& w = *workers[slot];
    if (early_stop && produced.load(std::memory_order_relaxed) >= plan.limit) return;
    View v;
    v.ts_s = &w.ts;
    v.i32_s = w.i32;
    v.f64_s = w.f64;
    std::vector<uint8_t> full(plan.ranges.size() + plan.sets.size(), 0);
    if (u < blocks.size()) {
      const Block& b = *blocks[u];
      v.blk = &b;
      v.n = b.nrows;
      for (size_t r = 0; r < plan.ranges.size(); ++r) {
        int d = prune_range(plan.ranges[r], b.cols[plan.ranges[r].col].zm, b.nrows);
        if (d == 0) { w.st.blocks_skipped++; return; }
        full[r] = d == 2;
      }
      for (size_t s = 0; s < plan.sets.size(); ++s) {
        int d = prune_set(plan.sets[s], b);
        if (d == 0) { w.st.blocks_skipped++; return; }
        full[plan.ranges.size() + s] = d == 2;
      }
    } else {
      const BufferRef& br = snap.active[u - blocks.size()];
      v.buf = br.buf.get();
      v.n = br.n;
      w.st.buffers_scanned++;
      for (size_t s = 0; s < plan.sets.size(); ++s) {
        if (plan.sets[s].col != C_ROUTE) continue;
        bool in = std::find(plan.sets[s].ids.begin(), plan.sets[s].ids.end(), br.buf->partition) != plan.sets[s].ids.end();
        if (in == plan.sets[s].negate) return;
        full[plan.ranges.size() + s] = 1;
      }
    }
    uint32_t n = v.n;
    bool all_full = std::all_of(full.begin(), full.end(), [](uint8_t f) { return f != 0; }) && plan.nes.empty();
    if (v.blk && all_full) w.st.blocks_full++;

    // ---- whole block, one group: the zone map already holds the answer
    GroupKey fixed;
    bool one_group = plan.aggregate;
    for (size_t q = 0; one_group && q < plan.keys.size(); ++q) one_group = constant_key(plan.keys[q], v, &fixed.k[q]);
    if (v.blk && all_full && one_group) {
      AggState* s = w.agg.group(fixed);
      bool decoded = false;
      for (size_t a = 0; a < plan.aggs.size(); ++a)
        if (!agg_block(s[a], plan.aggs[a], *v.blk)) { agg_run(s[a], plan.aggs[a], v, nullptr, 0, n); decoded = true; }
      w.st.rows_matched += n;
      if (decoded) w.st.rows_scanned += n;
      return;
    }
    w.st.rows_scanned += n;

    // ---- selection
    uint32_t nsel;
    const uint32_t* sel = nullptr;
    if (all_full) {
      nsel = n;
    } else {
      w.mask.resize(kBlockRows);
      w.idx.resize(kBlockRows);
      uint8_t* m = w.mask.data();
      if (kernel) {
        const void* cols[kNumCols] = {};
        for (int c = 0; c < kNumCols; ++c)
          if (plan.pred_cols >> c & 1) cols[c] = v.col(c);
        kernel(cols, m, n);
      } else {
        std::memset(m, 0xFF, n);
        for (size_t r = 0; r < plan.ranges.size(); ++r) {
          if (full[r]) continue;
          const RangePred& p = plan.ranges[r];
          switch (kind_of(p.col)) {
            case ColKind::TS: filter_range_i64(v.ts(), n, p.ilo, p.ihi, m); break;
            case ColKind::F64: filter_range_f64(v.f64(p.col), n, p.flo, p.fhi, m); break;
            default: filter_range_i32(v.i32(p.col), n, int32_t(p.ilo), int32_t(p.ihi), m); break;
          }
        }
        for (size_t s = 0; s < plan.sets.size(); ++s) {
          if (full[plan.ranges.size() + s]) continue;
          const SetPred& p = plan.sets[s];
          filter_in_i32(v.i32(p.col), n, p.ids.data(), p.ids.size(), p.negate, m);
        }
        for (auto& ne : plan.nes) {
          if (kind_of(ne.col) == ColKind::F64) {
            const double* x = v.f64(ne.col);
            for (uint32_t i = 0; i < n; ++i) m[i] &= x[i] != ne.f ? 0xFF : 0;
          } else if (kind_of(ne.col) == ColKind::TS) {
            const int64_t* x = v.ts();
            for (uint32_t i = 0; i < n; ++i) m[i] &= x[i] != ne.i ? 0xFF : 0;
          } else {
            const int32_t* x = v.i32(ne.col);
            for (uint32_t i = 0; i < n; ++i) m[i] &= (x[i] != ne.i && x[i] != kNullI32) ? 0xFF : 0;
          }
        }
      }
      nsel = uint32_t(mask_to_indices(m, n, w.idx.data()));
      sel = w.idx.data();
      if (nsel == 0) return;
    }
    w.st.rows_matched += nsel;
    auto row_at = [&](uint32_t j) -> uint32_t { return sel ? sel[j] : j; };

    // ---- consume
    if (plan.aggregate) {
      if (one_group) {
        AggState* s = w.agg.group(fixed);
        for (size_t a = 0; a < plan.aggs.size(); ++a) agg_run(s[a], plan.aggs[a], v, sel, 0, nsel);
        return;
      }
      // Rows are sorted by (vehicle, ts), so equal keys come in runs: one hash lookup per run, not per row.
      auto same = [&](const GroupKey& g, uint32_t i) {
        for (size_t q = 0; q < plan.keys.size(); ++q) {
          const KeySpec& k = plan.keys[q];
          if (kind_of(k.col) == ColKind::TS) {
            const int64_t t = v.ts()[i], width = k.bucket_ms ? k.bucket_ms : 1;
            if (t < g.k[q] || t - g.k[q] >= width) return false;
          } else if (v.i32(k.col)[i] != g.k[q]) {
            return false;
          }
        }
        return true;
      };
      for (uint32_t j = 0; j < nsel;) {
        GroupKey k;
        for (size_t q = 0; q < plan.keys.size(); ++q) k.k[q] = key_value(plan.keys[q], v, row_at(j));
        uint32_t e = j + 1;
        while (e < nsel && same(k, row_at(e))) ++e;
        AggState* s = w.agg.group(k);
        for (size_t a = 0; a < plan.aggs.size(); ++a) agg_run(s[a], plan.aggs[a], v, sel, j, e);
        j = e;
      }
      return;
    }
    for (uint32_t j = 0; j < nsel; ++j) {
      if (early_stop && produced.fetch_add(1, std::memory_order_relaxed) >= plan.limit) return;
      uint32_t i = row_at(j);
      std::vector<Value> row;
      row.reserve(plan.outs.size());
      for (auto& o : plan.outs) row.push_back(raw_value(o.idx, v, i));
      w.rows.push_back(std::move(row));
    }
  };
  if (inline_run) for (size_t i = 0; i < nunits; ++i) run_unit(0, i);
  else pool.parallel_for(nunits, run_unit);

  // ---- merge
  std::vector<std::vector<Value>> rows;
  for (auto& w : workers) {
    rs.stats.blocks_skipped += w->st.blocks_skipped;
    rs.stats.blocks_full += w->st.blocks_full;
    rs.stats.buffers_scanned += w->st.buffers_scanned;
    rs.stats.rows_scanned += w->st.rows_scanned;
    rs.stats.rows_matched += w->st.rows_matched;
  }
  if (plan.aggregate) {
    AggTable total;
    total.naggs = plan.aggs.size();
    for (auto& w : workers) {
      for (size_t g = 0; g < w->agg.keys.size(); ++g) {
        AggState* d = total.group(w->agg.keys[g]);
        for (size_t a = 0; a < total.naggs; ++a) merge_agg(d[a], w->agg.states[g * total.naggs + a]);
      }
    }
    if (plan.keys.empty() && total.keys.empty()) total.group(GroupKey{});  // global aggregate over 0 rows
    for (size_t g = 0; g < total.keys.size(); ++g) {
      std::vector<Value> row;
      for (auto& o : plan.outs) {
        if (o.kind == OutSpec::AGG) {
          row.push_back(final_agg(total.states[g * total.naggs + size_t(o.idx)], plan.aggs[size_t(o.idx)]));
        } else {
          const KeySpec& k = plan.keys[size_t(o.idx)];
          int64_t kv = total.keys[g].k[o.idx];
          if (kind_of(k.col) == ColKind::TS) row.push_back(Value::time(kv));
          else if (kv == kNullI32) row.push_back(Value::null());
          else row.push_back(Value::integer(kv));
        }
      }
      rows.push_back(std::move(row));
    }
  } else {
    for (auto& w : workers)
      for (auto& r : w->rows) rows.push_back(std::move(r));
  }

  // dictionary ids -> strings (before sorting so string order is lexical)
  auto resolve = [&](std::vector<Value>& row) {
    for (size_t c = 0; c < plan.outs.size(); ++c) {
      const OutSpec& o = plan.outs[c];
      if (o.type != VType::STRING || row[c].t != VType::INT) continue;
      int col = o.kind == OutSpec::COL ? o.idx : plan.keys[size_t(o.idx)].col;
      row[c] = Value::str(table.dict(col).get(int32_t(row[c].i)));
    }
  };
  bool order_on_string = false;
  for (auto& [i, d] : plan.order) order_on_string |= plan.outs[size_t(i)].type == VType::STRING;
  if (order_on_string) for (auto& r : rows) resolve(r);

  if (!plan.order.empty()) {
    auto less = [&](const std::vector<Value>& a, const std::vector<Value>& b) {
      for (auto& [i, desc] : plan.order) {
        int c = cmp_values(a[size_t(i)], b[size_t(i)]);
        if (a[size_t(i)].t == VType::NUL || b[size_t(i)].t == VType::NUL) { if (c) return c < 0; continue; }
        if (c) return desc ? c > 0 : c < 0;
      }
      return false;
    };
    if (plan.limit >= 0 && size_t(plan.limit) < rows.size()) {
      std::partial_sort(rows.begin(), rows.begin() + plan.limit, rows.end(), less);
      rows.resize(size_t(plan.limit));
    } else {
      std::stable_sort(rows.begin(), rows.end(), less);
    }
  }
  if (plan.limit >= 0 && rows.size() > size_t(plan.limit)) rows.resize(size_t(plan.limit));
  if (!order_on_string) for (auto& r : rows) resolve(r);

  // drop hidden ORDER BY columns
  std::vector<size_t> visible;
  for (size_t c = 0; c < plan.outs.size(); ++c)
    if (!plan.outs[c].hidden) visible.push_back(c);
  if (visible.size() != plan.outs.size())
    for (auto& r : rows) {
      std::vector<Value> v;
      for (size_t c : visible) v.push_back(std::move(r[c]));
      r = std::move(v);
    }
  rs.rows = std::move(rows);
  rs.stats.exec_ms = ms_since(t0);
  return rs;
}

ResultSet run_query(const std::string& sql, Table& t, ThreadPool& pool, JitCompiler* jit, const QueryOptions& opt) {
  auto t0 = Clock::now();
  Ast ast = parse_sql(sql);
  Plan plan = compile_plan(ast, t, now_ms(), opt);
  double compile = ms_since(t0);
  ResultSet rs = execute_plan(plan, t, pool, jit);
  rs.stats.compile_ms = compile;
  return rs;
}

}  // namespace ghostdb
