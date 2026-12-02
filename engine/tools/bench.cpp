// ghostdb_bench
//   ghostdb_bench micro                         codec / SIMD / thread-scaling microbenchmarks (synthetic)
//   ghostdb_bench queries <dir> <file> [runs]   time each query (one per line) -> JSON on stdout
#include <algorithm>
#include <chrono>
#include <cmath>
#include <fstream>
#include <iostream>
#include <random>
#include <sstream>
#include <thread>

#include "ghostdb/codecs.h"
#include "ghostdb/jit.h"
#include "ghostdb/query.h"
#include "ghostdb/simd.h"
#include "ghostdb/table.h"
#include "ghostdb/thread_pool.h"

using namespace ghostdb;
using Clock = std::chrono::steady_clock;

template <class F>
double time_ms(F&& f, int reps) {
  std::vector<double> t;
  for (int r = 0; r < reps; ++r) {
    auto t0 = Clock::now();
    f();
    t.push_back(std::chrono::duration<double, std::milli>(Clock::now() - t0).count());
  }
  std::sort(t.begin(), t.end());
  return t[t.size() / 2];
}

static int micro() {
  const size_t n = 1 << 22;
  std::mt19937_64 rng(7);
  // bus-like series: 30 s cadence with jitter, slowly drifting coordinates
  std::vector<int64_t> ts(n);
  std::vector<double> lat(n);
  std::vector<int32_t> delay(n);
  int64_t t = 1796150000000;
  double la = 47.6;
  int32_t d = 60;
  std::normal_distribution<double> step(0, 0.0002);
  std::uniform_int_distribution<int> jit(-1500, 1500);
  for (size_t i = 0; i < n; ++i) {
    t += 30000 + jit(rng);
    ts[i] = t;
    la += step(rng);
    lat[i] = std::round(la * 1e7) / 1e7;
    d += int32_t(rng() % 21) - 10;
    delay[i] = d;
  }
  std::cout << "== codecs (" << n << " values)\n";
  auto ets = encode_ts(ts.data(), n);
  auto ef = encode_f64(lat.data(), n);
  auto ei = encode_i32(delay.data(), n);
  std::vector<int64_t> ots(n);
  std::vector<double> of(n);
  std::vector<int32_t> oi(n);
  double a = time_ms([&] { decode_ts(ets.data(), ets.size(), n, ots.data()); }, 5);
  double b = time_ms([&] { decode_f64(ef.data(), ef.size(), n, of.data()); }, 5);
  double c = time_ms([&] { decode_i32(ei.data(), ei.size(), n, oi.data()); }, 5);
  std::cout << "  ts  delta-of-delta: " << double(ets.size()) / n << " B/value (raw 8), decode " << n / a / 1e3 << " M values/s\n";
  std::cout << "  lat gorilla xor:    " << double(ef.size()) / n << " B/value (raw 8), decode " << n / b / 1e3 << " M values/s\n";
  std::cout << "  delay adaptive int: " << double(ei.size()) / n << " B/value (raw 4, codec " << i32_codec_name(ei.data(), ei.size())
            << "), decode " << n / c / 1e3 << " M values/s\n";

  std::cout << "== filter kernels (" << simd_isa() << ")\n";
  std::vector<uint8_t> mask(n);
  for (bool simd : {false, true}) {
    set_simd_enabled(simd);
    double r64 = time_ms([&] { std::fill(mask.begin(), mask.end(), 0xFF); filter_range_i64(ts.data(), n, ts[n / 4], ts[n / 2], mask.data()); }, 9);
    double r32 = time_ms([&] { std::fill(mask.begin(), mask.end(), 0xFF); filter_range_i32(delay.data(), n, 0, 300, mask.data()); }, 9);
    double rf = time_ms([&] { std::fill(mask.begin(), mask.end(), 0xFF); filter_range_f64(lat.data(), n, 47.59, 47.61, mask.data()); }, 9);
    std::cout << "  " << (simd ? "simd  " : "scalar") << "  i64 " << n / r64 / 1e3 << "  i32 " << n / r32 / 1e3 << "  f64 "
              << n / rf / 1e3 << "  (M rows/s, incl. mask reset)\n";
  }
  set_simd_enabled(true);
  return 0;
}

static int queries(const std::string& dir, const std::string& file, int runs, bool jit_on, int threads) {
  Table table(dir);
  size_t hc = std::thread::hardware_concurrency();
  ThreadPool pool(threads > 0 ? size_t(threads - 1) : (hc > 1 ? hc - 1 : 0));
  JitCompiler jit;
  QueryOptions qo;
  qo.jit = jit_on;
  std::ifstream in(file);
  std::string q;
  std::cout << "{\"engine\":\"ghostdb\",\"threads\":" << pool.slots() << ",\"jit\":" << (jit_on ? "true" : "false")
            << ",\"simd\":\"" << (simd_enabled() ? simd_isa() : "off") << "\",\"rows\":" << table.stats().rows << ",\"queries\":[";
  bool first = true;
  while (std::getline(in, q)) {
    if (q.empty() || q[0] == '#') continue;
    run_query(q, table, pool, &jit, qo);  // warm-up (page cache, JIT compile)
    QueryStats st;
    size_t nrows = 0;
    double ms = time_ms([&] {
      auto rs = run_query(q, table, pool, &jit, qo);
      st = rs.stats;
      nrows = rs.rows.size();
    }, runs);
    std::string esc;
    for (char ch : q) { if (ch == '"' || ch == '\\') esc += '\\'; esc += ch; }
    std::cout << (first ? "" : ",") << "\n {\"sql\":\"" << esc << "\",\"median_ms\":" << ms << ",\"rows_out\":" << nrows
              << ",\"blocks_total\":" << st.blocks_total << ",\"blocks_skipped\":" << st.blocks_skipped
              << ",\"rows_scanned\":" << st.rows_scanned << ",\"rows_matched\":" << st.rows_matched << "}";
    first = false;
  }
  std::cout << "\n]}\n";
  return 0;
}

int main(int argc, char** argv) {
  std::string mode = argc > 1 ? argv[1] : "micro";
  if (mode == "micro") return micro();
  if (mode == "queries" && argc >= 4) {
    int runs = argc > 4 ? std::atoi(argv[4]) : 7;
    bool jit = false;
    int threads = 0;
    for (int i = 5; i < argc; ++i) {
      std::string a = argv[i];
      if (a == "--jit") jit = true;
      if (a == "--no-simd") set_simd_enabled(false);
      if (a.rfind("--threads=", 0) == 0) threads = std::atoi(a.c_str() + 10);
    }
    return queries(argv[2], argv[3], runs, jit, threads);
  }
  std::cerr << "usage: ghostdb_bench micro | queries <dir> <file> [runs] [--jit] [--no-simd] [--threads=N]\n";
  return 2;
}
