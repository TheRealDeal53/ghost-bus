#include <cmath>
#include <cstring>
#include <memory>
#include <string>
#include <thread>

#include "ghostdb/ghostdb.h"
#include "ghostdb/jit.h"
#include "ghostdb/query.h"
#include "ghostdb/simd.h"
#include "ghostdb/table.h"
#include "ghostdb/thread_pool.h"

using namespace ghostdb;

struct gdb_db {
  std::unique_ptr<Table> table;
  std::unique_ptr<ThreadPool> pool;
  JitCompiler jit;
  QueryOptions opts;
};

struct gdb_result {
  ResultSet rs;
};

static void set_err(char* err, size_t len, const std::string& m) {
  if (err && len) {
    std::strncpy(err, m.c_str(), len - 1);
    err[len - 1] = 0;
  }
}

static size_t default_threads() {
  unsigned hc = std::thread::hardware_concurrency();
  return hc > 1 ? hc - 1 : 0;  // pool threads; the caller is one more slot
}

extern "C" {

gdb_db* gdb_open(const char* dir, char* err, size_t errlen) {
  try {
    auto db = std::make_unique<gdb_db>();
    db->table = std::make_unique<Table>(dir);
    db->pool = std::make_unique<ThreadPool>(default_threads());
    return db.release();
  } catch (const std::exception& e) {
    set_err(err, errlen, e.what());
    return nullptr;
  }
}

void gdb_close(gdb_db* db) { delete db; }

int gdb_append(gdb_db* db, const gdb_row* rows, size_t n, char* err, size_t errlen) {
  try {
    std::vector<RowInput> in(n);
    for (size_t i = 0; i < n; ++i) {
      const gdb_row& r = rows[i];
      RowInput& x = in[i];
      x.ts_ms = r.ts_ms;
      x.vehicle = r.vehicle ? r.vehicle : "";
      x.route = r.route ? r.route : "";
      x.trip = r.trip ? r.trip : "";
      x.lat = r.lat;
      x.lon = r.lon;
      x.speed = r.speed;
      x.bearing = r.bearing;
      x.delay = r.delay_s;
      x.stop_seq = r.stop_seq;
    }
    db->table->append(in.data(), n);
    return 0;
  } catch (const std::exception& e) {
    set_err(err, errlen, e.what());
    return -1;
  }
}

int gdb_checkpoint(gdb_db* db, char* err, size_t errlen) {
  try {
    db->table->checkpoint();
    return 0;
  } catch (const std::exception& e) {
    set_err(err, errlen, e.what());
    return -1;
  }
}

void gdb_stats(gdb_db* db, gdb_db_stats* out) {
  TableStats s = db->table->stats();
  std::memset(out, 0, sizeof *out);
  out->rows = s.rows;
  out->sealed_rows = s.sealed_rows;
  out->active_rows = s.active_rows;
  out->blocks = s.blocks;
  out->segments = s.segments;
  out->segment_file_bytes = s.segment_file_bytes;
  out->wal_bytes = s.wal_bytes;
  out->encoded_bytes = s.encoded_bytes;
  out->raw_bytes = s.sealed_rows * kRawRowBytes;
  for (int c = 0; c < kNumCols && c < 10; ++c) out->column_bytes[c] = s.cols[c].bytes;
}

int gdb_set_option(gdb_db* db, const char* key, const char* value) {
  std::string k = key, v = value;
  if (k == "threads") {
    long n = std::strtol(value, nullptr, 10);
    if (n < 1) return -1;
    db->pool = std::make_unique<ThreadPool>(size_t(n - 1));
    return 0;
  }
  if (k == "jit") { db->opts.jit = v == "on" || v == "1" || v == "true"; return 0; }
  if (k == "simd") { set_simd_enabled(v == "on" || v == "1" || v == "true"); return 0; }
  return -1;
}

gdb_result* gdb_query(gdb_db* db, const char* sql, char* err, size_t errlen) {
  try {
    auto r = std::make_unique<gdb_result>();
    r->rs = run_query(sql, *db->table, *db->pool, &db->jit, db->opts);
    return r.release();
  } catch (const std::exception& e) {
    set_err(err, errlen, e.what());
    return nullptr;
  }
}

char* gdb_explain(gdb_db* db, const char* sql, char* err, size_t errlen) {
  try {
    Ast ast = parse_sql(sql);
    Plan p = compile_plan(ast, *db->table, now_ms(), db->opts);
    std::string d = p.describe(*db->table);
    if (db->opts.jit) d += "\n\n" + generate_filter_ir(p);
    char* out = static_cast<char*>(std::malloc(d.size() + 1));
    std::memcpy(out, d.c_str(), d.size() + 1);
    return out;
  } catch (const std::exception& e) {
    set_err(err, errlen, e.what());
    return nullptr;
  }
}

void gdb_free_string(char* s) { std::free(s); }

int64_t gdb_result_nrows(const gdb_result* r) { return int64_t(r->rs.rows.size()); }
int gdb_result_ncols(const gdb_result* r) { return int(r->rs.names.size()); }
const char* gdb_result_colname(const gdb_result* r, int c) { return r->rs.names[size_t(c)].c_str(); }
int gdb_result_coltype(const gdb_result* r, int c) {
  switch (r->rs.types[size_t(c)]) {
    case VType::INT: return GDB_INT;
    case VType::FLOAT: return GDB_FLOAT;
    case VType::STRING: return GDB_STRING;
    case VType::TIME: return GDB_TIME;
    default: return GDB_NULL;
  }
}
int gdb_result_type(const gdb_result* r, int64_t row, int c) {
  switch (r->rs.rows[size_t(row)][size_t(c)].t) {
    case VType::INT: return GDB_INT;
    case VType::FLOAT: return GDB_FLOAT;
    case VType::STRING: return GDB_STRING;
    case VType::TIME: return GDB_TIME;
    default: return GDB_NULL;
  }
}
int64_t gdb_result_int(const gdb_result* r, int64_t row, int c) {
  const Value& v = r->rs.rows[size_t(row)][size_t(c)];
  return v.t == VType::FLOAT ? int64_t(v.f) : v.i;
}
double gdb_result_float(const gdb_result* r, int64_t row, int c) {
  const Value& v = r->rs.rows[size_t(row)][size_t(c)];
  if (v.t == VType::NUL) return NAN;
  return v.t == VType::FLOAT ? v.f : double(v.i);
}
const char* gdb_result_string(const gdb_result* r, int64_t row, int c) {
  return r->rs.rows[size_t(row)][size_t(c)].s.c_str();
}
void gdb_result_column(const gdb_result* r, int c, int64_t* i64, double* f64, uint8_t* type) {
  const auto& rows = r->rs.rows;
  for (size_t i = 0; i < rows.size(); ++i) {
    const Value& v = rows[i][size_t(c)];
    type[i] = uint8_t(gdb_result_type(r, int64_t(i), c));
    i64[i] = v.i;
    f64[i] = v.f;
  }
}
void gdb_result_stats(const gdb_result* r, gdb_query_stats* o) {
  const QueryStats& s = r->rs.stats;
  o->blocks_total = s.blocks_total;
  o->blocks_skipped = s.blocks_skipped;
  o->blocks_full = s.blocks_full;
  o->buffers_scanned = s.buffers_scanned;
  o->rows_scanned = s.rows_scanned;
  o->rows_matched = s.rows_matched;
  o->compile_ms = s.compile_ms;
  o->exec_ms = s.exec_ms;
  o->jit = s.jit ? 1 : 0;
}
void gdb_result_free(gdb_result* r) { delete r; }

const char* gdb_version(void) { return "ghostdb 0.1.0"; }

}  // extern "C"
