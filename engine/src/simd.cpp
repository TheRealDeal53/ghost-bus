#include "ghostdb/simd.h"

#include <atomic>
#include <cstring>

#if defined(__aarch64__) || defined(__ARM_NEON)
#include <arm_neon.h>
#define GHOSTDB_NEON 1
#elif defined(__AVX2__)
#include <immintrin.h>
#define GHOSTDB_AVX2 1
#endif

namespace ghostdb {

static std::atomic<bool> g_simd{true};
void set_simd_enabled(bool on) { g_simd.store(on); }
bool simd_enabled() { return g_simd.load(std::memory_order_relaxed); }
const char* simd_isa() {
#if GHOSTDB_NEON
  return "neon";
#elif GHOSTDB_AVX2
  return "avx2";
#else
  return "scalar";
#endif
}

// Scalar kernels. `#pragma clang loop vectorize(disable)` keeps them honest
// scalar baselines so the SIMD comparison in the benchmark is meaningful.
#if defined(__clang__)
#define NOVEC _Pragma("clang loop vectorize(disable) interleave(disable)")
#else
#define NOVEC
#endif

static void scalar_i64(const int64_t* v, size_t n, int64_t lo, int64_t hi, uint8_t* m, size_t i0) {
  NOVEC for (size_t i = i0; i < n; ++i) m[i] &= (v[i] >= lo && v[i] <= hi) ? 0xFF : 0;
}
static void scalar_i32(const int32_t* v, size_t n, int32_t lo, int32_t hi, uint8_t* m, size_t i0) {
  NOVEC for (size_t i = i0; i < n; ++i) m[i] &= (v[i] >= lo && v[i] <= hi) ? 0xFF : 0;
}
static void scalar_f64(const double* v, size_t n, double lo, double hi, uint8_t* m, size_t i0) {
  NOVEC for (size_t i = i0; i < n; ++i) m[i] &= (v[i] >= lo && v[i] <= hi) ? 0xFF : 0;
}

void filter_range_i64(const int64_t* v, size_t n, int64_t lo, int64_t hi, uint8_t* mask) {
  size_t i = 0;
  if (simd_enabled()) {
#if GHOSTDB_NEON
    int64x2_t vlo = vdupq_n_s64(lo), vhi = vdupq_n_s64(hi);
    for (; i + 8 <= n; i += 8) {
      uint64x2_t r[4];
      for (int k = 0; k < 4; ++k) {
        int64x2_t x = vld1q_s64(v + i + 2 * k);
        r[k] = vandq_u64(vcgeq_s64(x, vlo), vcleq_s64(x, vhi));
      }
      // narrow 8 x u64 -> 8 x u8
      uint32x4_t a = vcombine_u32(vmovn_u64(r[0]), vmovn_u64(r[1]));
      uint32x4_t b = vcombine_u32(vmovn_u64(r[2]), vmovn_u64(r[3]));
      uint8x8_t bytes = vmovn_u16(vcombine_u16(vmovn_u32(a), vmovn_u32(b)));
      vst1_u8(mask + i, vand_u8(vld1_u8(mask + i), bytes));
    }
#elif GHOSTDB_AVX2
    __m256i vlo = _mm256_set1_epi64x(lo - 1), vhi = _mm256_set1_epi64x(hi);
    for (; i + 4 <= n && lo != INT64_MIN; i += 4) {
      __m256i x = _mm256_loadu_si256((const __m256i*)(v + i));
      __m256i ok = _mm256_andnot_si256(_mm256_cmpgt_epi64(x, vhi), _mm256_cmpgt_epi64(x, vlo));
      int bits = _mm256_movemask_pd(_mm256_castsi256_pd(ok));
      for (int k = 0; k < 4; ++k) mask[i + k] &= (bits >> k & 1) ? 0xFF : 0;
    }
#endif
  }
  scalar_i64(v, n, lo, hi, mask, i);
}

void filter_range_i32(const int32_t* v, size_t n, int32_t lo, int32_t hi, uint8_t* mask) {
  size_t i = 0;
  if (simd_enabled()) {
#if GHOSTDB_NEON
    int32x4_t vlo = vdupq_n_s32(lo), vhi = vdupq_n_s32(hi);
    for (; i + 16 <= n; i += 16) {
      uint32x4_t r[4];
      for (int k = 0; k < 4; ++k) {
        int32x4_t x = vld1q_s32(v + i + 4 * k);
        r[k] = vandq_u32(vcgeq_s32(x, vlo), vcleq_s32(x, vhi));
      }
      uint16x8_t a = vcombine_u16(vmovn_u32(r[0]), vmovn_u32(r[1]));
      uint16x8_t b = vcombine_u16(vmovn_u32(r[2]), vmovn_u32(r[3]));
      uint8x16_t bytes = vcombine_u8(vmovn_u16(a), vmovn_u16(b));
      vst1q_u8(mask + i, vandq_u8(vld1q_u8(mask + i), bytes));
    }
#elif GHOSTDB_AVX2
    if (lo != INT32_MIN) {
      __m256i vlo = _mm256_set1_epi32(lo - 1), vhi = _mm256_set1_epi32(hi);
      for (; i + 8 <= n; i += 8) {
        __m256i x = _mm256_loadu_si256((const __m256i*)(v + i));
        __m256i ok = _mm256_andnot_si256(_mm256_cmpgt_epi32(x, vhi), _mm256_cmpgt_epi32(x, vlo));
        int bits = _mm256_movemask_ps(_mm256_castsi256_ps(ok));
        for (int k = 0; k < 8; ++k) mask[i + k] &= (bits >> k & 1) ? 0xFF : 0;
      }
    }
#endif
  }
  scalar_i32(v, n, lo, hi, mask, i);
}

void filter_range_f64(const double* v, size_t n, double lo, double hi, uint8_t* mask) {
  if (!simd_enabled()) return scalar_f64(v, n, lo, hi, mask, 0);
  // For doubles the compiler's vectorisation of this branch-free loop (2-lane
  // compares, interleaved 4x, narrowed with uzp) measured faster than a
  // hand-written NEON narrowing chain, so the SIMD path is the vectorised loop.
#if defined(__clang__)
#pragma clang loop vectorize(enable) interleave(enable)
#endif
  for (size_t i = 0; i < n; ++i) mask[i] &= uint8_t(-(uint8_t)((v[i] >= lo) & (v[i] <= hi)));
}

void filter_in_i32(const int32_t* v, size_t n, const int32_t* set, size_t k, bool negate, uint8_t* mask) {
  size_t i = 0;
  uint8_t flip = negate ? 0xFF : 0;
  if (simd_enabled()) {
#if GHOSTDB_NEON
    for (; i + 4 <= n; i += 4) {
      int32x4_t x = vld1q_s32(v + i);
      uint32x4_t hit = vdupq_n_u32(0);
      for (size_t j = 0; j < k; ++j) hit = vorrq_u32(hit, vceqq_s32(x, vdupq_n_s32(set[j])));
      uint32_t h[4];
      vst1q_u32(h, hit);
      for (int q = 0; q < 4; ++q) mask[i + q] &= uint8_t(h[q]) ^ flip;
    }
#endif
  }
  for (; i < n; ++i) {
    uint8_t hit = 0;
    for (size_t j = 0; j < k; ++j) hit |= (v[i] == set[j]) ? 0xFF : 0;
    mask[i] &= hit ^ flip;
  }
}

size_t mask_to_indices(const uint8_t* mask, size_t n, uint32_t* idx) {
  size_t c = 0, i = 0;
  for (; i + 8 <= n; i += 8) {
    uint64_t w;
    std::memcpy(&w, mask + i, 8);
    if (w == 0) continue;
    if (w == ~uint64_t(0)) {
      for (int k = 0; k < 8; ++k) idx[c++] = uint32_t(i + k);
      continue;
    }
    for (int k = 0; k < 8; ++k)
      if (mask[i + k]) idx[c++] = uint32_t(i + k);
  }
  for (; i < n; ++i)
    if (mask[i]) idx[c++] = uint32_t(i);
  return c;
}

}  // namespace ghostdb
