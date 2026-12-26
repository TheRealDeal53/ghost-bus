#include "ghostdb/jit.h"

#include <dlfcn.h>
#include <unistd.h>

#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <sstream>

#include "ghostdb/query.h"
#include "ghostdb/schema.h"

namespace ghostdb {

static std::string hex_double(double v) {
  uint64_t bits;
  std::memcpy(&bits, &v, 8);
  char buf[32];
  std::snprintf(buf, sizeof buf, "0x%016llX", (unsigned long long)bits);
  return buf;
}

std::string generate_filter_ir(const Plan& p) {
  std::ostringstream o;
  int tmp = 0;
  auto t = [&] { return "%t" + std::to_string(tmp++); };
  o << "; GhostDB fused filter kernel\n";
  o << "define void @gb_filter(ptr noalias nocapture readonly %cols, ptr noalias nocapture %mask, i64 %n) {\n";
  o << "entry:\n";
  uint32_t used = p.pred_cols;
  for (int c = 0; c < kNumCols; ++c) {
    if (!(used >> c & 1)) continue;
    o << "  %slot" << c << " = getelementptr inbounds ptr, ptr %cols, i64 " << c << "\n";
    o << "  %col" << c << " = load ptr, ptr %slot" << c << "\n";
  }
  o << "  %nonempty = icmp sgt i64 %n, 0\n";
  o << "  br i1 %nonempty, label %loop, label %exit\n";
  o << "loop:\n";
  o << "  %i = phi i64 [ 0, %entry ], [ %inext, %loop ]\n";
  // load each predicate column once
  for (int c = 0; c < kNumCols; ++c) {
    if (!(used >> c & 1)) continue;
    const char* ty = kind_of(c) == ColKind::TS ? "i64" : kind_of(c) == ColKind::F64 ? "double" : "i32";
    o << "  %p" << c << " = getelementptr inbounds " << ty << ", ptr %col" << c << ", i64 %i\n";
    o << "  %v" << c << " = load " << ty << ", ptr %p" << c << "\n";
  }
  std::string acc = "true";
  auto conj = [&](const std::string& b) {
    if (acc == "true") { acc = b; return; }
    std::string r = t();
    o << "  " << r << " = and i1 " << acc << ", " << b << "\n";
    acc = r;
  };
  for (auto& r : p.ranges) {
    std::string v = "%v" + std::to_string(r.col);
    if (kind_of(r.col) == ColKind::F64) {
      std::string a = t(), b = t();
      o << "  " << a << " = fcmp oge double " << v << ", " << hex_double(r.flo) << "\n";
      o << "  " << b << " = fcmp ole double " << v << ", " << hex_double(r.fhi) << "\n";
      conj(a);
      conj(b);
    } else {
      const char* ty = kind_of(r.col) == ColKind::TS ? "i64" : "i32";
      if (r.ilo != INT64_MIN) {
        std::string a = t();
        o << "  " << a << " = icmp sge " << ty << " " << v << ", " << r.ilo << "\n";
        conj(a);
      }
      if (r.ihi != INT64_MAX) {
        std::string b = t();
        o << "  " << b << " = icmp sle " << ty << " " << v << ", " << r.ihi << "\n";
        conj(b);
      }
    }
  }
  for (auto& s : p.sets) {
    std::string v = "%v" + std::to_string(s.col);
    std::string any = "false";
    for (int32_t id : s.ids) {
      std::string e = t();
      o << "  " << e << " = icmp eq i32 " << v << ", " << id << "\n";
      if (any == "false") any = e;
      else {
        std::string r = t();
        o << "  " << r << " = or i1 " << any << ", " << e << "\n";
        any = r;
      }
    }
    if (s.negate) {
      std::string r = t();
      o << "  " << r << " = xor i1 " << any << ", true\n";
      any = r;
    }
    conj(any);
  }
  for (auto& n : p.nes) {
    std::string v = "%v" + std::to_string(n.col), r = t();
    if (kind_of(n.col) == ColKind::F64) o << "  " << r << " = fcmp une double " << v << ", " << hex_double(n.f) << "\n";
    else o << "  " << r << " = icmp ne " << (kind_of(n.col) == ColKind::TS ? "i64" : "i32") << " " << v << ", " << n.i << "\n";
    conj(r);
  }
  o << "  %m = select i1 " << acc << ", i8 -1, i8 0\n";
  o << "  %mp = getelementptr inbounds i8, ptr %mask, i64 %i\n";
  o << "  store i8 %m, ptr %mp\n";
  o << "  %inext = add nuw nsw i64 %i, 1\n";
  o << "  %done = icmp eq i64 %inext, %n\n";
  o << "  br i1 %done, label %exit, label %loop\n";
  o << "exit:\n  ret void\n}\n";
  return o.str();
}

// clang spells "tune for this machine" differently per architecture and rejects the other one.
#if defined(__aarch64__) || defined(__arm64__)
static const char* const kNativeFlag = "-mcpu=native";
#else
static const char* const kNativeFlag = "-march=native";
#endif

JitCompiler::JitCompiler() {
  const char* cc = std::getenv("GHOSTDB_CLANG");
  if (cc && *cc) clang_ = cc;
  else if (access("/opt/homebrew/opt/llvm/bin/clang", X_OK) == 0) clang_ = "/opt/homebrew/opt/llvm/bin/clang";
  else clang_ = "clang";
  char tmpl[] = "/tmp/ghostdb-jit-XXXXXX";
  const char* d = mkdtemp(tmpl);
  workdir_ = d ? d : "/tmp";
}

JitCompiler::~JitCompiler() {
  for (void* h : handles_) dlclose(h);
  std::string cmd = "rm -rf '" + workdir_ + "'";
  if (workdir_.rfind("/tmp/ghostdb-jit-", 0) == 0) (void)std::system(cmd.c_str());
}

size_t JitCompiler::cache_size() const {
  std::lock_guard<std::mutex> g(mu_);
  return cache_.size();
}

FilterKernel JitCompiler::get(const Plan& plan, std::string* err) {
  std::string ir = generate_filter_ir(plan);
  std::lock_guard<std::mutex> g(mu_);
  auto it = cache_.find(ir);
  if (it != cache_.end()) {
    last_compile_ms_ = 0;
    if (!it->second && err) *err = "this filter failed to compile before";
    return it->second;
  }
  auto failed = [&](const std::string& why) -> FilterKernel {
    cache_.emplace(ir, nullptr);  // do not start the compiler again for every query
    if (err) *err = why;
    return nullptr;
  };
  auto t0 = std::chrono::steady_clock::now();
  int id = counter_++;
  std::string ll = workdir_ + "/k" + std::to_string(id) + ".ll";
  std::string so = workdir_ + "/k" + std::to_string(id) + ".so";
  {
    std::ofstream f(ll);
    f << ir;
  }
  std::string cmd = "'" + clang_ + "' -O3 " + kNativeFlag + " -shared -fPIC -Wno-override-module -o '" + so + "' '" + ll + "' 2>'" +
                    workdir_ + "/err.txt'";
  if (std::system(cmd.c_str()) != 0) {
    std::ifstream e(workdir_ + "/err.txt");
    std::stringstream ss;
    ss << e.rdbuf();
    return failed("clang failed: " + ss.str());
  }
  void* h = dlopen(so.c_str(), RTLD_NOW | RTLD_LOCAL);
  if (!h) return failed(dlerror());
  auto fn = reinterpret_cast<FilterKernel>(dlsym(h, "gb_filter"));
  if (!fn) { dlclose(h); return failed("gb_filter not found"); }
  handles_.push_back(h);
  cache_.emplace(ir, fn);
  last_compile_ms_ = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
  return fn;
}

}  // namespace ghostdb
