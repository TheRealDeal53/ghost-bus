// Column codecs.
//   * Timestamps: Gorilla-style delta-of-delta with variable-length prefix tiers.
//   * Doubles:    Gorilla XOR compression (leading/trailing-zero windows).
//   * Int32:      adaptive — frame-of-reference bit packing, run-length, or
//                 delta + frame-of-reference, whichever is smallest per chunk.
//                 Nulls (INT32_MIN) are remapped to (min_nonnull - 1) so they
//                 do not blow up the bit width.
#pragma once
#include <cstddef>
#include <cstdint>
#include <vector>

namespace ghostdb {

std::vector<uint8_t> encode_ts(const int64_t* v, size_t n);
void decode_ts(const uint8_t* p, size_t sz, size_t n, int64_t* out);

// Doubles: decimal-scaled integers when every value round-trips exactly (e.g.
// speeds stored to 0.01 m/s, whole-degree bearings), Gorilla XOR otherwise.
std::vector<uint8_t> encode_f64(const double* v, size_t n);
void decode_f64(const uint8_t* p, size_t sz, size_t n, double* out);
const char* f64_codec_name(const uint8_t* p, size_t sz);
std::vector<uint8_t> encode_f64_gorilla(const double* v, size_t n);
void decode_f64_gorilla(const uint8_t* p, size_t sz, size_t n, double* out);

enum I32Codec : uint8_t { I32_FOR = 0, I32_RLE = 1, I32_DFOR = 2 };
std::vector<uint8_t> encode_i32(const int32_t* v, size_t n);
// Force a specific codec (tests / benchmarks).
std::vector<uint8_t> encode_i32_with(const int32_t* v, size_t n, I32Codec c);
void decode_i32(const uint8_t* p, size_t sz, size_t n, int32_t* out);
const char* i32_codec_name(const uint8_t* p, size_t sz);

}  // namespace ghostdb
