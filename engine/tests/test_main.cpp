// GhostDB test suite: codec round-trips, block sealing, persistence and crash
// recovery, and a randomized differential test of the query engine against a
// brute-force reference across SIMD/scalar, JIT/interpreted and thread counts.
#include <sys/wait.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <fstream>
#include <functional>
#include <iostream>
#include <map>
#include <random>
#include <set>
#include <sstream>
#include <thread>

#include "ghostdb/bitstream.h"
#include "ghostdb/codecs.h"
#include "ghostdb/jit.h"
#include "ghostdb/query.h"
#include "ghostdb/simd.h"
#include "ghostdb/table.h"
#include "ghostdb/thread_pool.h"

#ifdef GHOSTDB_GTEST
#include <gtest/gtest.h>
#endif

using namespace ghostdb;

static int g_fail = 0, g_checks = 0;
#ifdef GHOSTDB_GTEST
// Under GoogleTest every CHECK is a non-fatal expectation, so one run reports
// all failures with file/line; the standalone build below keeps its own counter.
#define CHECK(cond)                     \
  do {                                  \
    ++g_checks;                         \
    EXPECT_TRUE(cond) << #cond;         \
  } while (0)
#else
#define CHECK(cond)                                                                 \
  do {                                                                              \
    ++g_checks;                                                                     \
    if (!(cond)) {                                                                  \
      ++g_fail;                                                                     \
      std::cerr << __FILE__ << ":" << __LINE__ << ": CHECK failed: " #cond "\n";    \
      if (g_fail > 20) std::exit(1);                                                \
    }                                                                               \
  } while (0)
#endif

static std::string tmpdir(const char* name) {
  std::string d = "/tmp/ghostdb-test-" + std::string(name) + "-" + std::to_string(getpid());
  std::string cmd = "rm -rf '" + d + "'";
  (void)std::system(cmd.c_str());
  return d;
}

static void test_bitstream() {
  std::mt19937_64 rng(1);
  std::vector<std::pair<uint64_t, unsigned>> vals;
  BitWriter w;
  for (int i = 0; i < 20000; ++i) {
    unsigned nb = unsigned(rng() % 65);
    uint64_t v = rng();
    if (nb < 64) v &= (uint64_t(1) << nb) - 1;
    if (nb == 0) v = 0;
    vals.push_back({v, nb});
    w.write(v, nb);
  }
  std::vector<uint8_t> bytes;
  w.append_to(bytes);
  BitReader r(bytes.data(), bytes.size());
  bool ok = true;
  for (auto& [v, nb] : vals) ok &= r.read(nb) == v;
  CHECK(ok);
}

static void test_codecs() {
  std::mt19937_64 rng(2);
  for (int trial = 0; trial < 200; ++trial) {
    size_t n = size_t(rng() % 5000);
    std::vector<int64_t> ts(n);
    int64_t t = int64_t(rng() % 2000000000000ull);
    for (size_t i = 0; i < n; ++i) {
      int mode = int(rng() % 10);
      if (mode == 0) t = int64_t(rng());  // wild jumps incl. sign flips
      else t += 30000 + int64_t(rng() % 3000) - 1500;
      ts[i] = t;
    }
    if (n > 2 && trial % 7 == 0) { ts[1] = INT64_MIN; ts[2] = INT64_MAX; }
    if (trial % 3 == 1)  // whole-second reports: exercises the GCD scaling path
      for (size_t i = 0; i < n; ++i) ts[i] = (int64_t(1796150000) + int64_t(i) * 30 + int64_t(rng() % 7)) * 1000;
    if (trial % 11 == 2)  // descending + repeated values
      for (size_t i = 0; i < n; ++i) ts[i] = int64_t(5000000) - int64_t(i / 3) * 2000;
    auto e = encode_ts(ts.data(), n);
    std::vector<int64_t> o(n);
    decode_ts(e.data(), e.size(), n, o.data());
    CHECK(o == ts);

    std::vector<double> f(n);
    double x = 47.6;
    for (size_t i = 0; i < n; ++i) {
      int mode = int(rng() % 20);
      if (mode == 0) x = NAN;
      else if (mode == 1) x = INFINITY;
      else if (mode == 2) x = -0.0;
      else if (mode == 3) {}  // repeat
      else if (mode == 4) { uint64_t b = rng(); std::memcpy(&x, &b, 8); }
      else x = 47.6 + double(int64_t(rng() % 20000) - 10000) * 1e-7;
      f[i] = x;
    }
    auto ef = encode_f64(f.data(), n);
    std::vector<double> of(n);
    decode_f64(ef.data(), ef.size(), n, of.data());
    CHECK(n == 0 || std::memcmp(of.data(), f.data(), n * 8) == 0);
    // decimal-friendly data (speeds to 0.01, whole degrees, NaN gaps) must pick the decimal codec and round-trip
    std::vector<double> dsp(n);
    for (size_t i = 0; i < n; ++i)
      dsp[i] = (rng() % 7 == 0) ? NAN : double(int64_t(rng() % 3500)) / (trial % 2 ? 100.0 : 1.0);
    auto ed = encode_f64(dsp.data(), n);
    std::vector<double> od(n);
    decode_f64(ed.data(), ed.size(), n, od.data());
    CHECK(n == 0 || std::memcmp(od.data(), dsp.data(), n * 8) == 0);
    CHECK(n == 0 || std::string(f64_codec_name(ed.data(), ed.size())) == "decimal");
    CHECK(n < 100 || ed.size() < n * 3);

    std::vector<int32_t> iv(n);
    int32_t cur = int32_t(rng() % 1000);
    for (size_t i = 0; i < n; ++i) {
      int mode = int(rng() % 12);
      if (mode == 0) iv[i] = kNullI32;
      else if (mode == 1) iv[i] = INT32_MAX;
      else if (mode == 2) iv[i] = INT32_MIN + 1;
      else { cur += int32_t(rng() % 7) - 3; iv[i] = cur; }
    }
    if (trial % 5 == 0) std::fill(iv.begin(), iv.end(), kNullI32);
    if (trial % 6 == 0) std::fill(iv.begin(), iv.end(), 42);
    for (I32Codec c : {I32_FOR, I32_RLE, I32_DFOR}) {
      auto ei = encode_i32_with(iv.data(), n, c);
      std::vector<int32_t> oi(n);
      decode_i32(ei.data(), ei.size(), n, oi.data());
      CHECK(oi == iv);
    }
    auto ea = encode_i32(iv.data(), n);
    std::vector<int32_t> oa(n);
    decode_i32(ea.data(), ea.size(), n, oa.data());
    CHECK(oa == iv);
  }
}

static void test_simd_kernels() {
  std::mt19937_64 rng(3);
  for (int trial = 0; trial < 50; ++trial) {
    size_t n = size_t(rng() % 300);
    std::vector<int64_t> a(n);
    std::vector<int32_t> b(n);
    std::vector<double> c(n);
    for (size_t i = 0; i < n; ++i) {
      a[i] = int64_t(rng() % 100) - 50;
      b[i] = int32_t(rng() % 100) - 50;
      c[i] = (rng() % 10 == 0) ? NAN : double(int(rng() % 100) - 50) / 3;
    }
    if (n) b[0] = INT32_MIN;
    std::vector<uint8_t> m1(n, 0xFF), m2(n, 0xFF);
    int32_t set[3] = {1, 7, -3};
    for (int pass = 0; pass < 2; ++pass) {
      set_simd_enabled(pass == 1);
      auto& m = pass ? m2 : m1;
      filter_range_i64(a.data(), n, -10, 30, m.data());
      filter_range_i32(b.data(), n, INT32_MIN, 20, m.data());
      filter_range_f64(c.data(), n, -5, 12, m.data());
      filter_in_i32(b.data(), n, set, 3, trial % 2 == 0, m.data());
    }
    set_simd_enabled(true);
    CHECK(m1 == m2);
    std::vector<uint32_t> idx(n);
    size_t k = mask_to_indices(m2.data(), n, idx.data());
    size_t expect = size_t(std::count_if(m2.begin(), m2.end(), [](uint8_t x) { return x != 0; }));
    CHECK(k == expect);
  }
}

// ------------------------------------------------------------------ dataset
struct Row {
  int64_t ts;
  std::string vehicle, route, trip;
  double lat, lon, speed, bearing;
  int32_t delay, stop_seq;
};

static std::vector<Row> make_rows(size_t n, uint64_t seed) {
  std::mt19937_64 rng(seed);
  std::vector<Row> rows;
  int64_t t0 = 1796150000000;
  for (size_t i = 0; i < n; ++i) {
    Row r;
    int route = int(rng() % 23);
    int veh = route * 10 + int(rng() % 8);
    r.ts = t0 + int64_t(i) * 37 + int64_t(rng() % 5000);
    r.vehicle = "v" + std::to_string(veh);
    r.route = std::to_string(100000 + route);
    r.trip = rng() % 15 == 0 ? std::string() : "t" + std::to_string(veh * 100 + int(i / 2000));
    r.lat = 47.5 + double(rng() % 100000) * 1e-6;
    r.lon = -122.4 + double(rng() % 100000) * 1e-6;
    r.speed = rng() % 9 == 0 ? NAN : double(rng() % 200) / 10.0;
    r.bearing = double(rng() % 360);
    r.delay = rng() % 11 == 0 ? kNullI32 : int32_t(rng() % 1800) - 300;
    r.stop_seq = rng() % 13 == 0 ? kNullI32 : int32_t(rng() % 60);
    rows.push_back(r);
  }
  return rows;
}

static void append_rows(Table& t, const std::vector<Row>& rows, size_t from, size_t to) {
  std::vector<RowInput> in;
  for (size_t i = from; i < to; ++i) {
    const Row& r = rows[i];
    RowInput x;
    x.ts_ms = r.ts;
    x.vehicle = r.vehicle;
    x.route = r.route;
    x.trip = r.trip;
    x.lat = r.lat;
    x.lon = r.lon;
    x.speed = r.speed;
    x.bearing = r.bearing;
    x.delay = r.delay;
    x.stop_seq = r.stop_seq;
    in.push_back(x);
  }
  t.append(in.data(), in.size());
}

static int64_t count_rows(Table& t, ThreadPool& p) {
  auto rs = run_query("SELECT count(*) FROM positions", t, p, nullptr, {});
  return rs.rows[0][0].i;
}

// Regression: open rows in the WAL must survive repeated reopen cycles once
// sealed segments exist (the MANIFEST used to be clobbered on every reopen).
static void test_reopen_cycles() {
  std::string dir = tmpdir("reopen");
  auto rows = make_rows(50000, 41);
  for (auto& r : rows) r.route = (r.route < "100012") ? "A" : "B";  // 2 routes -> blocks seal
  ThreadPool pool(1);
  {
    Table t(dir);
    append_rows(t, rows, 0, 50000);
    t.checkpoint();
    CHECK(t.stats().sealed_rows > 0 && t.stats().active_rows > 0);
  }
  for (int cycle = 0; cycle < 3; ++cycle) {
    Table t(dir);
    CHECK(count_rows(t, pool) == 50000);
  }
  {
    Table t(dir);
    append_rows(t, rows, 0, 1000);  // more rows after reopen
  }
  Table t(dir);
  CHECK(count_rows(t, pool) == 51000);
  // single writer: a second open of the same directory is refused while t is open
  bool refused = false;
  try {
    Table t2(dir);
  } catch (const std::exception&) {
    refused = true;
  }
  CHECK(refused);
}

static void test_persistence() {
  std::string dir = tmpdir("persist");
  auto rows = make_rows(60000, 11);
  ThreadPool pool(3);
  {
    Table t(dir);
    append_rows(t, rows, 0, 30000);
    t.checkpoint();
    append_rows(t, rows, 30000, 45000);
  }  // destructor checkpoints
  {
    Table t(dir);
    CHECK(count_rows(t, pool) == 45000);
    CHECK(t.stats().active_rows + t.stats().sealed_rows == 45000);
  }
  // crash: child appends without checkpoint and exits without destructors
  pid_t pid = fork();
  if (pid == 0) {
    Table* t = new Table(dir);
    append_rows(*t, rows, 45000, 60000);
    _exit(0);
  }
  int status = 0;
  waitpid(pid, &status, 0);
  {
    Table t(dir);
    CHECK(count_rows(t, pool) == 60000);
    auto rs = run_query("SELECT count(*), sum(delay), count_distinct(vehicle) FROM positions WHERE route = '100003'", t,
                        pool, nullptr, {});
    int64_t c = 0, s = 0;
    std::set<std::string> v;
    for (auto& r : rows)
      if (r.route == "100003") {
        c++;
        if (r.delay != kNullI32) s += r.delay;
        v.insert(r.vehicle);
      }
    CHECK(rs.rows[0][0].i == c);
    CHECK(std::llround(rs.rows[0][1].f) == s);
    CHECK(rs.rows[0][2].i == int64_t(v.size()));
  }
  // torn WAL tail must be ignored, not crash
  {
    std::string m = dir + "/MANIFEST";
    FILE* f = std::fopen(m.c_str(), "r");
    char buf[256] = {0};
    size_t len = std::fread(buf, 1, sizeof buf - 1, f);
    std::fclose(f);
    std::string s(buf, len);
    std::string walid = s.substr(s.find("wal ") + 4);
    walid = walid.substr(0, walid.find('\n'));
    std::string wp = dir + "/wal_" + walid + ".log";
    FILE* w = std::fopen(wp.c_str(), "ab");
    const char junk[] = "\x40\x00\x00\x00garbage";
    std::fwrite(junk, 1, sizeof junk, w);
    std::fclose(w);
    Table t(dir);
    CHECK(count_rows(t, pool) == 60000);
  }
}

// ------------------------------------------------------------------ differential query test
struct Pred {
  std::string sql;
  std::function<bool(const Row&)> fn;
};

static void test_queries() {
  std::string dir = tmpdir("query");
  auto rows = make_rows(120000, 21);
  Table t(dir);
  append_rows(t, rows, 0, 100000);
  t.checkpoint();
  append_rows(t, rows, 100000, rows.size());  // some rows stay in open buffers
  std::mt19937_64 rng(5);
  std::vector<std::unique_ptr<ThreadPool>> pools;
  pools.push_back(std::make_unique<ThreadPool>(0));
  pools.push_back(std::make_unique<ThreadPool>(5));
  JitCompiler jit;
  int64_t tmin = rows.front().ts, tmax = rows.back().ts;

  auto gen_pred = [&]() -> Pred {
    switch (rng() % 10) {
      case 0: {
        int64_t a = tmin + int64_t(rng() % uint64_t(tmax - tmin)), b = a + int64_t(rng() % 2000000);
        return {"ts BETWEEN " + std::to_string(a) + " AND " + std::to_string(b), [=](const Row& r) { return r.ts >= a && r.ts <= b; }};
      }
      case 1: {
        std::set<std::string> s;
        int k = 1 + int(rng() % 3);
        for (int i = 0; i < k; ++i) s.insert(std::to_string(100000 + int(rng() % 25)));  // may include unknown routes
        std::string sql = "route IN (";
        bool first = true;
        for (auto& x : s) { sql += (first ? "'" : ", '") + x + "'"; first = false; }
        return {sql + ")", [=](const Row& r) { return s.count(r.route) > 0; }};
      }
      case 2: {
        std::string v = "v" + std::to_string(rng() % 230);
        return {"vehicle = '" + v + "'", [=](const Row& r) { return r.vehicle == v; }};
      }
      case 3: {
        int k = int(rng() % 1800) - 300;
        return {"delay > " + std::to_string(k), [=](const Row& r) { return r.delay != kNullI32 && r.delay > k; }};
      }
      case 4: {
        int k = int(rng() % 1800) - 300;
        return {"delay <= " + std::to_string(k), [=](const Row& r) { return r.delay != kNullI32 && r.delay <= k; }};
      }
      case 5: {
        double k = 47.5 + double(rng() % 100000) * 1e-6;
        std::ostringstream s;
        s.precision(17);
        s << k;
        return {"lat >= " + s.str(), [=](const Row& r) { return r.lat >= k; }};
      }
      case 6: {
        double k = double(rng() % 200) / 10.0;
        std::ostringstream s;
        s.precision(17);
        s << k;
        return {"speed < " + s.str(), [=](const Row& r) { return r.speed < k; }};
      }
      case 7: {
        std::string r0 = std::to_string(100000 + int(rng() % 23));
        return {"route != '" + r0 + "'", [=](const Row& r) { return r.route != r0; }};
      }
      case 8: {
        int k = int(rng() % 60);
        return {"stop_seq = " + std::to_string(k), [=](const Row& r) { return r.stop_seq == k; }};
      }
      default: {
        int k = int(rng() % 60);
        return {"stop_seq != " + std::to_string(k), [=](const Row& r) { return r.stop_seq != kNullI32 && r.stop_seq != k; }};
      }
    }
  };

  int nqueries = 0;
  for (int trial = 0; trial < 150; ++trial) {
    std::vector<Pred> preds;
    int np = int(rng() % 4);
    for (int i = 0; i < np; ++i) preds.push_back(gen_pred());
    std::string where;
    for (size_t i = 0; i < preds.size(); ++i) where += (i ? " AND " : " WHERE ") + preds[i].sql;
    auto match = [&](const Row& r) {
      for (auto& p : preds)
        if (!p.fn(r)) return false;
      return true;
    };
    // reference
    struct Ref { int64_t c = 0, cd = 0; double sd = 0; int64_t tmin = INT64_MAX; double lmax = -INFINITY; std::set<std::string> veh; };
    std::map<std::string, Ref> ref;
    Ref total;
    for (auto& r : rows) {
      if (!match(r)) continue;
      for (Ref* x : {&ref[r.route], &total}) {
        x->c++;
        if (r.delay != kNullI32) { x->cd++; x->sd += r.delay; }
        x->tmin = std::min(x->tmin, r.ts);
        x->lmax = std::max(x->lmax, r.lat);
        x->veh.insert(r.vehicle);
      }
    }
    std::string q1 = "SELECT route, count(*), count(delay), sum(delay), min(ts), max(lat), count_distinct(vehicle) FROM positions" +
                     where + " GROUP BY route ORDER BY route";
    std::string q2 = "SELECT count(*) AS n FROM positions" + where;
    std::string q3 = "SELECT vehicle, ts, delay FROM positions" + where + " ORDER BY ts DESC, vehicle LIMIT 5";
    for (int cfg = 0; cfg < 4; ++cfg) {
      set_simd_enabled(cfg != 1);
      QueryOptions qo;
      qo.jit = cfg == 3;
      ThreadPool& pool = *pools[cfg == 2 ? 0 : 1];
      ResultSet a, b, c;
      try {
        a = run_query(q1, t, pool, &jit, qo);
        b = run_query(q2, t, pool, &jit, qo);
        c = run_query(q3, t, pool, &jit, qo);
      } catch (const std::exception& e) {
        std::cerr << "query failed: " << e.what() << "\n  " << q1 << "\n";
        CHECK(false);
        continue;
      }
      nqueries += 3;
      // Falling back is right for users but would hide a broken backend here.
      static const bool require_jit = std::getenv("GHOSTDB_REQUIRE_JIT") != nullptr;
      if (qo.jit && !where.empty() && require_jit) CHECK(b.stats.jit);
      CHECK(b.rows.size() == 1 && b.rows[0][0].i == total.c);
      size_t nonempty = 0;
      for (auto& [k, v] : ref) nonempty += v.c > 0;
      CHECK(a.rows.size() == nonempty);
      for (auto& row : a.rows) {
        auto it = ref.find(row[0].s);
        if (it == ref.end()) { CHECK(false); continue; }
        const Ref& x = it->second;
        CHECK(row[1].i == x.c);
        CHECK(row[2].i == x.cd);
        CHECK((x.cd == 0 && row[3].t == VType::NUL) || std::fabs(row[3].f - x.sd) < 1e-6);
        CHECK(row[4].i == x.tmin);
        CHECK(row[5].f == x.lmax);
        CHECK(row[6].i == int64_t(x.veh.size()));
      }
      // top-5 by ts desc
      std::vector<const Row*> m;
      for (auto& r : rows)
        if (match(r)) m.push_back(&r);
      std::sort(m.begin(), m.end(), [](const Row* x, const Row* y) { return x->ts != y->ts ? x->ts > y->ts : x->vehicle < y->vehicle; });
      CHECK(c.rows.size() == std::min<size_t>(5, m.size()));
      for (size_t i = 0; i < c.rows.size() && i < m.size(); ++i) CHECK(c.rows[i][1].i == m[i]->ts);
    }
  }
  set_simd_enabled(true);
  std::cout << "  differential: " << nqueries << " query executions compared with the reference\n";

  // a few fixed semantics checks
  ThreadPool& pool = *pools[1];
  {
    setenv("GHOSTDB_CLANG", "/nonexistent/clang", 1);
    JitCompiler broken;
    unsetenv("GHOSTDB_CLANG");
    QueryOptions qo;
    qo.jit = true;
    std::string q = "SELECT count(*) FROM positions WHERE delay > 60";
    ResultSet x = run_query(q, t, pool, &broken, qo), y = run_query(q, t, pool, &broken, qo), ref = run_query(q, t, pool, &jit, {});
    CHECK(!x.stats.jit && x.rows[0][0].i == ref.rows[0][0].i && y.rows[0][0].i == ref.rows[0][0].i);
  }
  auto one = [&](const std::string& q) { return run_query(q, t, pool, &jit, {}); };
  CHECK(one("SELECT count(*) FROM positions WHERE route = 'nope'").rows[0][0].i == 0);
  CHECK(one("SELECT count(*) FROM positions WHERE delay > 5m").rows[0][0].i ==
        int64_t(std::count_if(rows.begin(), rows.end(), [](const Row& r) { return r.delay != kNullI32 && r.delay > 300; })));
  auto bk = one("SELECT bucket(ts, 1h) AS hour, count(*) FROM positions GROUP BY hour ORDER BY hour");
  int64_t sum = 0;
  for (auto& r : bk.rows) { CHECK(r[0].i % 3600000 == 0); sum += r[1].i; }
  CHECK(sum == int64_t(rows.size()));
  auto ex = one("EXPLAIN SELECT route, avg(delay) FROM positions WHERE route IN ('100001') GROUP BY route");
  CHECK(!ex.rows.empty());
  bool threw = false;
  try { one("SELECT nope FROM positions"); } catch (const QueryError&) { threw = true; }
  CHECK(threw);
  threw = false;
  try { one("SELECT route, count(*) FROM positions"); } catch (const QueryError&) { threw = true; }
  CHECK(threw);
  // zone maps actually skip: with dense per-route data, a narrow time window
  // and a route filter should skip almost every sealed block
  {
    std::string d2 = tmpdir("zone");
    Table z(d2);
    auto dense = make_rows(200000, 31);
    for (auto& r : dense) r.route = (r.route < "100012") ? "A" : "B";
    append_rows(z, dense, 0, dense.size());
    auto zr = run_query("SELECT count(*) FROM positions WHERE route = 'A' AND ts BETWEEN " + std::to_string(dense[0].ts) +
                        " AND " + std::to_string(dense[0].ts + 60000), z, pool, &jit, {});
    int64_t expect = std::count_if(dense.begin(), dense.end(), [&](const Row& r) {
      return r.route == "A" && r.ts >= dense[0].ts && r.ts <= dense[0].ts + 60000; });
    CHECK(zr.rows[0][0].i == expect);
    CHECK(zr.stats.blocks_total >= 40);
    CHECK(zr.stats.blocks_skipped >= zr.stats.blocks_total - 2);
  }
  int64_t ms;
  CHECK(parse_time("2026-12-01T08:00:00-08:00", &ms) && format_time(ms) == "2026-12-01T16:00:00Z");
}

// Rewrites a v4 segment as v3 (no per-block column sums), the format older databases on disk have.
static void downgrade_segment(const std::string& path) {
  std::string in;
  {
    std::ifstream f(path, std::ios::binary);
    in.assign(std::istreambuf_iterator<char>(f), {});
  }
  auto u32 = [&](size_t at) { uint32_t v; std::memcpy(&v, &in[at], 4); return v; };
  CHECK(u32(8) == 4);
  const uint32_t nb = u32(12);
  const size_t col = 84, dropped = size_t(nb) * kNumCols * 8;
  std::string out = in.substr(0, 16);
  uint32_t v3 = 3;
  std::memcpy(&out[8], &v3, 4);
  size_t p = 16;
  for (uint32_t b = 0; b < nb; ++b) {
    out += in.substr(p, 8);
    p += 8;
    for (int c = 0; c < kNumCols; ++c, p += col + 8) {
      std::string h = in.substr(p, col);
      uint64_t off;
      std::memcpy(&off, h.data(), 8);
      off -= dropped;
      std::memcpy(&h[0], &off, 8);
      out += h;
    }
  }
  out += in.substr(p);
  std::ofstream(path, std::ios::binary | std::ios::trunc) << out;
}

// Grouped aggregates against a reference, on data shaped to reach every aggregation path: whole
// blocks answered from zone maps, one-group blocks, and runs of equal keys. Then the same queries
// on the same table with its segments rewritten in the previous on-disk format.
static void test_aggregation_paths() {
  std::string dir = tmpdir("aggpaths");
  auto rows = make_rows(60000, 77);
  for (size_t i = 0; i < rows.size(); ++i) {
    Row& r = rows[i];
    r.route = i % 3 == 0 ? "A" : i % 3 == 1 ? "B" : "C";
    if (r.route == "A") r.vehicle = "solo";       // one vehicle per block
    if (r.route == "B") { r.delay = kNullI32; r.speed = NAN; }  // all-null columns
    r.ts = 1796150000000 + int64_t(i) * 400;      // a block spans about 80 minutes
  }
  {
    Table t(dir);
    append_rows(t, rows, 0, rows.size());
  }
  ThreadPool serial(0), pool(3);
  struct Ref { int64_t n = 0, nd = 0, ns = 0; double sd = 0, ss = 0, smin = INFINITY, smax = -INFINITY; int64_t dmin = INT64_MAX, dmax = INT64_MIN, tmin = INT64_MAX, tmax = INT64_MIN; std::set<std::string> veh; };
  auto check_all = [&](Table& t) {
    const int64_t mid = rows[30000].ts;
    for (const char* key : {"", "route", "vehicle", "bucket(ts, 1h)", "bucket(ts, 1d)", "route, bucket(ts, 30m)", "vehicle, bucket(ts, 1h)"}) {
      for (int filter = 0; filter < 3; ++filter) {
        std::string k = key, where = filter == 0 ? "" : filter == 1 ? " WHERE ts >= " + std::to_string(mid) : " WHERE delay > 300";
        std::map<std::string, Ref> ref;
        for (auto& r : rows) {
          if (filter == 1 && r.ts < mid) continue;
          if (filter == 2 && (r.delay == kNullI32 || r.delay <= 300)) continue;
          std::string g;
          if (k.find("route") != std::string::npos) g += r.route + "|";
          if (k.find("vehicle") != std::string::npos) g += r.vehicle + "|";
          int64_t w = k.find("30m") != std::string::npos ? 1800000 : k.find("1h") != std::string::npos ? 3600000 : 86400000;
          if (k.find("bucket") != std::string::npos) g += std::to_string(r.ts / w * w) + "|";
          Ref& x = ref[g];
          x.n++;
          if (r.delay != kNullI32) { x.nd++; x.sd += r.delay; x.dmin = std::min<int64_t>(x.dmin, r.delay); x.dmax = std::max<int64_t>(x.dmax, r.delay); }
          if (!std::isnan(r.speed)) { x.ns++; x.ss += r.speed; x.smin = std::min(x.smin, r.speed); x.smax = std::max(x.smax, r.speed); }
          x.tmin = std::min(x.tmin, r.ts); x.tmax = std::max(x.tmax, r.ts); x.veh.insert(r.vehicle);
        }
        std::string aggs = "count(*), count(delay), avg(delay), min(delay), max(delay), avg(speed), min(speed), max(speed), min(ts), max(ts), count_distinct(vehicle)";
        std::string q = "SELECT " + (k.empty() ? "" : k + ", ") + aggs + " FROM positions" + where + (k.empty() ? "" : " GROUP BY " + k);
        for (ThreadPool* p : {&serial, &pool}) {
          ResultSet rs = run_query(q, t, *p, nullptr, {});
          CHECK(rs.rows.size() == ref.size());
          for (auto& row : rs.rows) {
            const size_t nk = row.size() - 11;
            std::string g;
            for (size_t i = 0; i < nk; ++i) g += (row[i].t == VType::STRING ? row[i].s : std::to_string(row[i].i)) + "|";
            auto it = ref.find(g);
            CHECK(it != ref.end());
            if (it == ref.end()) continue;
            const Ref& x = it->second;
            const Value* v = &row[nk];
            CHECK(v[0].i == x.n && v[1].i == x.nd && v[8].i == x.tmin && v[9].i == x.tmax && v[10].i == int64_t(x.veh.size()));
            if (x.nd) CHECK(std::fabs(v[2].f - x.sd / double(x.nd)) < 1e-9 && v[3].i == x.dmin && v[4].i == x.dmax);
            else CHECK(v[2].t == VType::NUL && v[3].t == VType::NUL);
            if (x.ns) CHECK(std::fabs(v[5].f - x.ss / double(x.ns)) < 1e-9 && v[6].f == x.smin && v[7].f == x.smax);
            else CHECK(v[5].t == VType::NUL);
          }
        }
      }
    }
  };
  {
    Table t(dir);
    CHECK(t.stats().sealed_rows > 40000);
    // whole blocks are answered from their headers: no sealed row is read
    auto rs = run_query("SELECT route, avg(delay) FROM positions GROUP BY route", t, pool, nullptr, {});
    CHECK(rs.stats.rows_scanned == t.stats().active_rows);
    check_all(t);
  }
  int converted = 0;
  for (int id = 0; id < 100; ++id) {
    std::string p = dir + "/seg_" + std::to_string(id) + ".gdb";
    if (std::ifstream(p).good()) { downgrade_segment(p); converted++; }
  }
  CHECK(converted > 0);
  {
    Table t(dir);
    auto rs = run_query("SELECT route, avg(delay) FROM positions GROUP BY route", t, pool, nullptr, {});
    CHECK(rs.stats.rows_scanned > t.stats().active_rows);  // no sums there: falls back to the rows
    check_all(t);
  }
}

// Speed that a slow CI machine cannot hide or fake: how much of the table a query touches. Every fast
// path is a way to read less, so losing one shows up here as a number, not as a noisy timing.
static void test_work_budgets() {
  std::string dir = tmpdir("budget");
  const int routes = 20, minutes = 60 * 24;
  std::vector<Row> rows;  // one day: 20 routes, 5 buses each, a report a minute, like the real feed
  std::mt19937 rng(5);
  for (int m = 0; m < minutes; ++m)
    for (int r = 0; r < routes; ++r)
      for (int b = 0; b < 5; ++b) {
        Row x{};
        x.ts = 1796150000000 + int64_t(m) * 60000 + int64_t(rng() % 20) * 1000;
        x.route = "R" + std::to_string(r);
        x.vehicle = "v" + std::to_string(r * 5 + b);
        x.trip = "t" + std::to_string(r * 1000 + b * 100 + m / 60);
        x.lat = 47.6 + m * 1e-5 + b * 1e-3;
        x.lon = -122.3 - m * 1e-5;
        x.speed = double(rng() % 20);
        x.bearing = double((rng() % 8) * 45);
        x.delay = int32_t(rng() % 600);
        x.stop_seq = m % 60;
        rows.push_back(x);
      }
  ThreadPool pool(3);
  {
    Table t(dir);
    append_rows(t, rows, 0, rows.size());
  }
  Table t(dir);
  const uint64_t n = rows.size(), sealed = t.stats().sealed_rows, open_rows = t.stats().active_rows;
  CHECK(sealed > n / 2 && sealed + open_rows == n);
  auto q = [&](const std::string& s) { return run_query(s, t, pool, nullptr, {}); };
  const std::string last_hour = std::to_string(rows.back().ts - 3600000);

  auto one_route = q("SELECT count(*), max(delay) FROM positions WHERE route = 'R7'");  // other routes are never opened
  CHECK(one_route.rows[0][0].i == 5 * minutes);
  CHECK(one_route.stats.blocks_skipped * routes >= one_route.stats.blocks_total * (routes - 1));
  auto recent = q("SELECT avg(speed) FROM positions WHERE ts >= " + last_hour);  // a day of history does not slow down "now"
  CHECK(recent.stats.rows_scanned <= open_rows + sealed / 4);
  auto totals = q("SELECT route, count(*), avg(delay) FROM positions GROUP BY route");  // answered from block headers
  CHECK(totals.rows.size() == size_t(routes) && totals.stats.rows_scanned == open_rows);
  auto nothing = q("SELECT count(*) FROM positions WHERE route = 'R7' AND delay > 100000");  // zone maps rule out every block
  CHECK(nothing.rows[0][0].i == 0 && nothing.stats.rows_scanned <= open_rows);
  // storage: 10 columns in 80+ raw bytes a row must stay well under a quarter of that
  CHECK(double(t.stats().segment_file_bytes) / double(sealed) < 20.0);
}

// Riders query while positions arrive. A reader must always see whole batches, never fewer rows than before,
// and never a row twice while blocks are sealed and written out. The TSan build in CI looks for races here.
static void test_readers_during_writes() {
  std::string dir = tmpdir("concurrent");
  auto rows = make_rows(60000, 91);
  for (auto& r : rows) r.route = (r.route < "100012") ? "A" : "B";  // few routes, so blocks seal while readers run
  const size_t batch = 500;
  TableOptions opt;
  opt.checkpoint_blocks = 3;  // write segments often
  Table t(dir, opt);
  std::atomic<bool> done{false};
  std::atomic<int> torn{0}, shrank{0}, wrong{0}, reads{0};
  std::vector<std::thread> readers;
  for (int k = 0; k < 3; ++k)
    readers.emplace_back([&, k] {
      ThreadPool pool(k);  // on its own, and with workers
      int64_t before = 0;
      do {
        auto rs = run_query("SELECT count(*), count_distinct(route) FROM positions", t, pool, nullptr, {});
        const int64_t c = rs.rows[0][0].i;
        torn += c % int64_t(batch) != 0;
        shrank += c < before;
        before = c;
        auto g = run_query("SELECT route, count(*) FROM positions GROUP BY route", t, pool, nullptr, {});
        int64_t sum = 0;
        for (auto& r : g.rows) sum += r[1].i;
        wrong += sum < c || sum % int64_t(batch) != 0;
        reads++;
      } while (!done);
    });
  for (size_t i = 0; i < rows.size(); i += batch) append_rows(t, rows, i, i + batch);
  done = true;
  for (auto& r : readers) r.join();
  ThreadPool pool(2);
  CHECK(torn == 0);
  CHECK(shrank == 0);
  CHECK(wrong == 0);
  CHECK(reads >= 3);
  CHECK(count_rows(t, pool) == int64_t(rows.size()));
  CHECK(t.stats().segments > 0);
}

#ifdef GHOSTDB_GTEST
TEST(Bitstream, RandomWidthRoundTrip) { test_bitstream(); }
TEST(Codecs, TimestampFloatIntegerRoundTrip) { test_codecs(); }
TEST(Simd, VectorMatchesScalar) { test_simd_kernels(); }
TEST(Storage, WalCrashRecoveryAndTornTail) { test_persistence(); }
TEST(Storage, ReopenCyclesKeepManifestAndLock) { test_reopen_cycles(); }
TEST(Query, DifferentialAgainstReference) { test_queries(); }
TEST(Query, AggregationPathsAndOldSegments) { test_aggregation_paths(); }
TEST(Query, WorkBudgets) { test_work_budgets(); }
TEST(Storage, ReadersDuringWrites) { test_readers_during_writes(); }
#else
int main() {
  std::cout << "bitstream\n";
  test_bitstream();
  std::cout << "codecs\n";
  test_codecs();
  std::cout << "simd kernels (" << simd_isa() << ")\n";
  test_simd_kernels();
  std::cout << "persistence + crash recovery\n";
  test_persistence();
  test_reopen_cycles();
  std::cout << "query engine\n";
  test_queries();
  std::cout << "aggregation paths + previous segment format\n";
  test_aggregation_paths();
  std::cout << "work budgets + readers during writes\n";
  test_work_budgets();
  test_readers_during_writes();
  std::cout << (g_fail ? "FAILED " : "OK ") << g_checks - g_fail << "/" << g_checks << " checks passed\n";
  return g_fail ? 1 : 0;
}
#endif
