// Optional LLVM backend: compiles a plan's WHERE clause into one fused filter
// kernel. We emit textual LLVM IR (opaque pointers), run it through clang -O3
// (which runs the LLVM optimizer + loop vectorizer), dlopen the result and
// cache it by IR text. The interpreted path applies one SIMD kernel per
// predicate; the JIT path makes a single pass over all predicate columns.
#pragma once
#include <cstdint>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

namespace ghostdb {

struct Plan;
// cols[c] points at the decoded array for column c (int64 ts, int32, double).
using FilterKernel = void (*)(const void* const* cols, uint8_t* mask, int64_t n);

std::string generate_filter_ir(const Plan& plan);

class JitCompiler {
 public:
  JitCompiler();
  ~JitCompiler();
  // Returns nullptr (and sets *err) if compilation fails; the executor then interprets the filter.
  FilterKernel get(const Plan& plan, std::string* err);
  double last_compile_ms() const { return last_compile_ms_; }
  size_t cache_size() const;

 private:
  mutable std::mutex mu_;
  std::unordered_map<std::string, FilterKernel> cache_;
  std::vector<void*> handles_;
  std::string workdir_;
  std::string clang_;
  int counter_ = 0;
  double last_compile_ms_ = 0;
};

}  // namespace ghostdb
