// ghostdb — interactive shell, one-shot queries and CSV bulk loading.
//
//   ghostdb <dir>                      interactive shell (\help for commands)
//   ghostdb <dir> -c "<query>"         run one query
//   ghostdb <dir> --load <file.csv>    bulk load (ts_ms,vehicle,route,trip,lat,lon,speed,bearing,delay,stop_seq)
//   ghostdb <dir> --stats              storage and compression report
#include <chrono>
#include <cmath>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <thread>

#include "ghostdb/jit.h"
#include "ghostdb/query.h"
#include "ghostdb/simd.h"
#include "ghostdb/table.h"
#include "ghostdb/thread_pool.h"

using namespace ghostdb;

static void print_result(const ResultSet& rs, bool timing) {
  std::vector<size_t> w(rs.names.size());
  std::vector<std::vector<std::string>> cells;
  for (size_t c = 0; c < rs.names.size(); ++c) w[c] = rs.names[c].size();
  for (auto& r : rs.rows) {
    std::vector<std::string> row;
    for (size_t c = 0; c < r.size(); ++c) {
      row.push_back(r[c].to_string());
      w[c] = std::max(w[c], row.back().size());
    }
    cells.push_back(std::move(row));
  }
  bool plan = rs.names.size() == 1 && rs.names[0] == "plan";
  if (!plan) {
    for (size_t c = 0; c < rs.names.size(); ++c) std::cout << (c ? " | " : " ") << std::left << std::setw(int(w[c])) << rs.names[c];
    std::cout << "\n";
    for (size_t c = 0; c < rs.names.size(); ++c) std::cout << (c ? "-+-" : "-") << std::string(w[c], '-');
    std::cout << "\n";
  }
  for (auto& r : cells) {
    for (size_t c = 0; c < r.size(); ++c) {
      bool num = rs.types[c] == VType::INT || rs.types[c] == VType::FLOAT;
      std::cout << (c ? " | " : " ") << (num ? std::right : std::left) << std::setw(plan ? 0 : int(w[c])) << r[c];
    }
    std::cout << "\n";
  }
  if (!plan) std::cout << "(" << rs.rows.size() << " row" << (rs.rows.size() == 1 ? "" : "s") << ")\n";
  if (timing && !plan) {
    const QueryStats& s = rs.stats;
    std::cout << std::fixed << std::setprecision(2) << "compile " << s.compile_ms << " ms, exec " << s.exec_ms
              << " ms | blocks " << s.blocks_total << " (skipped " << s.blocks_skipped << ", fully-matched "
              << s.blocks_full << ") + " << s.buffers_scanned << " open buffers | rows scanned " << s.rows_scanned
              << ", matched " << s.rows_matched << (s.jit ? " | JIT" : "") << "\n";
    std::cout.unsetf(std::ios::fixed);
  }
}

static void print_stats(Table& t) {
  TableStats s = t.stats();
  double raw = double(s.sealed_rows * kRawRowBytes);
  std::cout << "rows            " << s.rows << " (" << s.sealed_rows << " sealed, " << s.active_rows << " open)\n"
            << "blocks          " << s.blocks << " in " << s.segments << " segments ("
            << s.segment_file_bytes / 1024 << " KiB on disk), WAL " << s.wal_bytes / 1024 << " KiB\n";
  if (s.sealed_rows) {
    std::cout << std::fixed << std::setprecision(2);
    std::cout << "encoded         " << double(s.encoded_bytes) / double(s.sealed_rows) << " bytes/row vs "
              << kRawRowBytes << " raw fixed-width -> " << raw / double(s.encoded_bytes) << "x\n";
    std::cout << "per column (bytes/row):\n";
    for (int c = 0; c < kNumCols; ++c)
      std::cout << "  " << std::left << std::setw(10) << kColumns[c].name << std::right << std::setw(8)
                << double(s.cols[c].bytes) / double(s.sealed_rows) << "\n";
    std::cout.unsetf(std::ios::fixed);
  }
  for (int c : {C_VEHICLE, C_ROUTE, C_TRIP}) std::cout << "dict " << kColumns[c].name << ": " << t.dict(c).size() << " values\n";
}

static size_t load_csv(Table& t, const std::string& path) {
  std::ifstream in(path);
  if (!in) throw std::runtime_error("cannot open " + path);
  std::string line;
  std::getline(in, line);  // header
  std::vector<RowInput> batch;
  std::vector<std::string> store;
  size_t total = 0;
  auto flush = [&] {
    t.append(batch.data(), batch.size());
    total += batch.size();
    batch.clear();
    store.clear();
  };
  std::vector<std::string> f(10);
  store.reserve(3 * 8192);
  while (std::getline(in, line)) {
    size_t s = 0;
    for (int k = 0; k < 10; ++k) {
      size_t e = line.find(',', s);
      if (e == std::string::npos) e = line.size();
      f[size_t(k)] = line.substr(s, e - s);
      s = e + 1;
    }
    auto num = [](const std::string& x) { return x.empty() ? NAN : std::strtod(x.c_str(), nullptr); };
    auto i32 = [](const std::string& x) { return x.empty() ? kNullI32 : int32_t(std::strtol(x.c_str(), nullptr, 10)); };
    store.push_back(f[1]);
    store.push_back(f[2]);
    store.push_back(f[3]);
    RowInput r;
    r.ts_ms = std::strtoll(f[0].c_str(), nullptr, 10);
    r.lat = num(f[4]);
    r.lon = num(f[5]);
    r.speed = num(f[6]);
    r.bearing = num(f[7]);
    r.delay = i32(f[8]);
    r.stop_seq = i32(f[9]);
    batch.push_back(r);
    if (batch.size() == 8192) {
      for (size_t i = 0; i < batch.size(); ++i) {
        batch[i].vehicle = store[3 * i];
        batch[i].route = store[3 * i + 1];
        batch[i].trip = store[3 * i + 2];
      }
      flush();
    }
  }
  for (size_t i = 0; i < batch.size(); ++i) {
    batch[i].vehicle = store[3 * i];
    batch[i].route = store[3 * i + 1];
    batch[i].trip = store[3 * i + 2];
  }
  flush();
  t.checkpoint();
  return total;
}

static int shell_main(int argc, char** argv) {
  if (argc < 2) {
    std::cerr << "usage: ghostdb <dir> [-c query | --load file.csv | --stats]\n";
    return 2;
  }
  TableOptions topt;
  topt.checkpoint_blocks = 256;
  Table table(argv[1], topt);
  unsigned hc = std::thread::hardware_concurrency();
  auto pool = std::make_unique<ThreadPool>(hc > 1 ? hc - 1 : 0);
  JitCompiler jit;
  QueryOptions qo;
  bool timing = true;

  auto run = [&](const std::string& q) {
    try {
      print_result(run_query(q, table, *pool, &jit, qo), timing);
    } catch (const std::exception& e) {
      std::cout << "error: " << e.what() << "\n";
      return false;
    }
    return true;
  };

  for (int i = 2; i < argc; ++i) {
    std::string a = argv[i];
    if (a == "-c" && i + 1 < argc) return run(argv[++i]) ? 0 : 1;
    if (a == "--load" && i + 1 < argc) {
      auto t0 = std::chrono::steady_clock::now();
      size_t n = load_csv(table, argv[++i]);
      double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
      std::cout << "loaded " << n << " rows in " << s << " s (" << size_t(double(n) / s) << " rows/s)\n";
      print_stats(table);
      return 0;
    }
    if (a == "--stats") { print_stats(table); return 0; }
    if (a == "--jit") qo.jit = true;
  }

  std::cout << "GhostDB shell — " << table.stats().rows << " rows. \\help for commands.\n";
  std::string buf, line;
  while (true) {
    std::cout << (buf.empty() ? "ghostdb> " : "     ..> ") << std::flush;
    if (!std::getline(std::cin, line)) break;
    if (buf.empty() && !line.empty() && line[0] == '\\') {
      std::istringstream ls(line);
      std::string cmd, arg;
      ls >> cmd >> arg;
      if (cmd == "\\q" || cmd == "\\quit") break;
      else if (cmd == "\\stats") print_stats(table);
      else if (cmd == "\\checkpoint") { table.checkpoint(); std::cout << "ok\n"; }
      else if (cmd == "\\jit") { qo.jit = arg == "on"; std::cout << "jit " << (qo.jit ? "on" : "off") << "\n"; }
      else if (cmd == "\\simd") { set_simd_enabled(arg != "off"); std::cout << "simd " << (simd_enabled() ? simd_isa() : "off") << "\n"; }
      else if (cmd == "\\threads") { pool = std::make_unique<ThreadPool>(size_t(std::max(1, std::atoi(arg.c_str())) - 1)); std::cout << "threads " << pool->slots() << "\n"; }
      else if (cmd == "\\timing") { timing = !timing; std::cout << "timing " << (timing ? "on" : "off") << "\n"; }
      else if (cmd == "\\ir") {
        try {
          std::string q;
          std::getline(ls, q);
          std::cout << generate_filter_ir(compile_plan(parse_sql(arg + q), table, now_ms(), qo));
        } catch (const std::exception& e) { std::cout << "error: " << e.what() << "\n"; }
      } else {
        std::cout << "\\stats  \\checkpoint  \\jit on|off  \\simd on|off  \\threads N  \\timing  \\ir <query>  \\q\n"
                     "queries end with ';'.  Try:  EXPLAIN SELECT route, avg(delay) FROM positions GROUP BY route;\n";
      }
      continue;
    }
    buf += line + "\n";
    if (line.find(';') != std::string::npos) {
      run(buf);
      buf.clear();
    }
  }
  return 0;
}

int main(int argc, char** argv) {
  try {
    return shell_main(argc, argv);
  } catch (const std::exception& e) {  // e.g. the directory is locked by the rider service
    std::cerr << "ghostdb: " << e.what() << "\n";
    return 1;
  }
}
