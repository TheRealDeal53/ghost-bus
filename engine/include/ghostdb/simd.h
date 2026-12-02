// Vectorised selection kernels. Masks are byte masks (0x00 / 0xFF).
// Each filter ANDs its result into `mask`. NEON on AArch64, AVX2 on x86-64,
// scalar otherwise; set_simd_enabled(false) forces the scalar path for A/B runs.
#pragma once
#include <cstddef>
#include <cstdint>

namespace ghostdb {

void set_simd_enabled(bool on);
bool simd_enabled();
const char* simd_isa();

void filter_range_i64(const int64_t* v, size_t n, int64_t lo, int64_t hi, uint8_t* mask);
void filter_range_i32(const int32_t* v, size_t n, int32_t lo, int32_t hi, uint8_t* mask);
void filter_range_f64(const double* v, size_t n, double lo, double hi, uint8_t* mask);
// mask &= (v in set) xor negate
void filter_in_i32(const int32_t* v, size_t n, const int32_t* set, size_t k, bool negate, uint8_t* mask);
// Writes indices of non-zero mask bytes; returns count.
size_t mask_to_indices(const uint8_t* mask, size_t n, uint32_t* idx);

}  // namespace ghostdb
