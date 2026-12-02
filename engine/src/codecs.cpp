#include "ghostdb/codecs.h"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <limits>

#include "ghostdb/bitstream.h"
#include "ghostdb/schema.h"

namespace ghostdb {
namespace {

template <class T>
void put(std::vector<uint8_t>& out, T v) {
  size_t off = out.size();
  out.resize(off + sizeof(T));
  std::memcpy(out.data() + off, &v, sizeof(T));
}
template <class T>
T get(const uint8_t*& p) {
  T v;
  std::memcpy(&v, p, sizeof(T));
  p += sizeof(T);
  return v;
}
inline unsigned bit_width(uint64_t range) { return range == 0 ? 0u : unsigned(64 - __builtin_clzll(range)); }

}  // namespace

// ---------------------------------------------------------------- timestamps
// Layout: bitstream only. g (64b): GCD of all deltas (e.g. 1000 when reports are
// whole seconds), v0 (64b), zigzag(d0 / g) (64b), then per value a scaled
// delta-of-delta tier: '0' | '10'+7 | '110'+9 | '1110'+12 | '11110'+32 | '11111'+64
static uint64_t gcd_u64(uint64_t a, uint64_t b) {
  while (b) { uint64_t t = a % b; a = b; b = t; }
  return a;
}

std::vector<uint8_t> encode_ts(const int64_t* v, size_t n) {
  BitWriter bw;
  uint64_t g = 0;
  for (size_t i = 1; i < n && g != 1; ++i) {
    uint64_t d = uint64_t(v[i]) - uint64_t(v[i - 1]);
    uint64_t ad = int64_t(d) < 0 ? uint64_t(0) - d : d;  // |delta| in wrap-around arithmetic
    g = gcd_u64(g, ad);
  }
  if (g == 0) g = 1;
  // signed division only when it is exact for every delta (it is, by construction)
  auto sdiv = [g](uint64_t d) { return uint64_t(int64_t(d) < 0 ? -int64_t((uint64_t(0) - d) / g) : int64_t(d / g)); };
  bw.write(g, 64);
  if (n > 0) bw.write(uint64_t(v[0]), 64);
  if (n > 1) bw.write(zigzag(int64_t(sdiv(uint64_t(v[1]) - uint64_t(v[0])))), 64);
  for (size_t i = 2; i < n; ++i) {
    uint64_t d1 = sdiv(uint64_t(v[i]) - uint64_t(v[i - 1]));
    uint64_t d0 = sdiv(uint64_t(v[i - 1]) - uint64_t(v[i - 2]));
    uint64_t zz = zigzag(int64_t(d1 - d0));
    if (zz == 0) {
      bw.write(0b0, 1);
    } else if (zz < (1ull << 7)) {
      bw.write(0b10, 2); bw.write(zz, 7);
    } else if (zz < (1ull << 9)) {
      bw.write(0b110, 3); bw.write(zz, 9);
    } else if (zz < (1ull << 12)) {
      bw.write(0b1110, 4); bw.write(zz, 12);
    } else if (zz < (1ull << 32)) {
      bw.write(0b11110, 5); bw.write(zz, 32);
    } else {
      bw.write(0b11111, 5); bw.write(zz, 64);
    }
  }
  std::vector<uint8_t> out;
  bw.append_to(out);
  return out;
}

void decode_ts(const uint8_t* p, size_t sz, size_t n, int64_t* out) {
  if (n == 0) return;
  BitReader br(p, sz);
  uint64_t g = br.read(64);
  uint64_t prev = br.read(64);
  out[0] = int64_t(prev);
  if (n == 1) return;
  uint64_t delta = uint64_t(unzigzag(br.read(64)));  // scaled by g
  prev += delta * g;
  out[1] = int64_t(prev);
  static constexpr unsigned kWidths[6] = {0, 7, 9, 12, 32, 64};
  for (size_t i = 2; i < n; ++i) {
    unsigned tier = br.read_unary_ones(5);
    uint64_t zz = tier == 0 ? 0 : br.read(kWidths[tier]);
    delta += uint64_t(unzigzag(zz));
    prev += delta * g;
    out[i] = int64_t(prev);
  }
}

// ---------------------------------------------------------------- doubles
// Layout: u8 tag, then
//   tag 0 (gorilla): Gorilla XOR bitstream
//   tag 1 (decimal): u8 digits, then an int32 chunk (encode_i32) of k where v = k / 10^digits.
//                    Chosen only if every value round-trips bit-exactly; canonical NaN -> NULL.
namespace {
constexpr double kPow10[] = {1, 10, 100, 1000, 10000};
enum : uint8_t { F64_GORILLA = 0, F64_DECIMAL = 1 };

bool is_canonical_nan(double x) {
  double q = std::numeric_limits<double>::quiet_NaN();
  return std::memcmp(&x, &q, 8) == 0;
}

bool try_decimal(const double* v, size_t n, std::vector<uint8_t>& out) {
  std::vector<int32_t> k(n);
  for (int digits = 0; digits <= 4; ++digits) {
    double scale = kPow10[digits];
    bool ok = true;
    for (size_t i = 0; i < n && ok; ++i) {
      if (is_canonical_nan(v[i])) { k[i] = kNullI32; continue; }
      double s = v[i] * scale;
      if (!(std::fabs(s) < 2.0e9)) { ok = false; break; }
      int64_t q = std::llround(s);
      double back = double(q) / scale;
      if (std::memcmp(&back, &v[i], 8) != 0) { ok = false; break; }  // also rejects -0.0, NaN payloads
      k[i] = int32_t(q);
    }
    if (ok) {
      out.push_back(F64_DECIMAL);
      out.push_back(uint8_t(digits));
      auto enc = encode_i32(k.data(), n);
      out.insert(out.end(), enc.begin(), enc.end());
      return true;
    }
  }
  return false;
}
}  // namespace

std::vector<uint8_t> encode_f64(const double* v, size_t n) {
  if (n == 0) return {};
  std::vector<uint8_t> dec;
  if (try_decimal(v, n, dec)) return dec;
  std::vector<uint8_t> g = encode_f64_gorilla(v, n);
  g.insert(g.begin(), F64_GORILLA);
  return g;
}

void decode_f64(const uint8_t* p, size_t sz, size_t n, double* out) {
  if (n == 0) return;
  if (p[0] == F64_DECIMAL) {
    double scale = kPow10[p[1]];
    std::vector<int32_t> k(n);
    decode_i32(p + 2, sz - 2, n, k.data());
    const double nan = std::numeric_limits<double>::quiet_NaN();
    for (size_t i = 0; i < n; ++i) out[i] = k[i] == kNullI32 ? nan : double(k[i]) / scale;
    return;
  }
  decode_f64_gorilla(p + 1, sz - 1, n, out);
}

const char* f64_codec_name(const uint8_t* p, size_t sz) {
  if (sz == 0) return "?";
  return p[0] == F64_DECIMAL ? "decimal" : "gorilla";
}

std::vector<uint8_t> encode_f64_gorilla(const double* v, size_t n) {
  BitWriter bw;
  if (n == 0) return {};
  uint64_t prev;
  std::memcpy(&prev, &v[0], 8);
  bw.write(prev, 64);
  unsigned plead = 65, ptrail = 0;  // 65 = no window yet
  for (size_t i = 1; i < n; ++i) {
    uint64_t cur;
    std::memcpy(&cur, &v[i], 8);
    uint64_t x = cur ^ prev;
    prev = cur;
    if (x == 0) {
      bw.write(0, 1);
      continue;
    }
    unsigned lead = unsigned(__builtin_clzll(x));
    unsigned trail = unsigned(__builtin_ctzll(x));
    if (lead > 31) lead = 31;  // 5-bit field
    if (plead != 65 && lead >= plead && trail >= ptrail) {
      bw.write(0b10, 2);
      bw.write(x >> ptrail, 64 - plead - ptrail);
    } else {
      unsigned sig = 64 - lead - trail;  // 1..64
      bw.write(0b11, 2);
      bw.write(lead, 5);
      bw.write(sig - 1, 6);
      bw.write(x >> trail, sig);
      plead = lead;
      ptrail = trail;
    }
  }
  std::vector<uint8_t> out;
  bw.append_to(out);
  return out;
}

void decode_f64_gorilla(const uint8_t* p, size_t sz, size_t n, double* out) {
  if (n == 0) return;
  BitReader br(p, sz);
  uint64_t prev = br.read(64);
  std::memcpy(&out[0], &prev, 8);
  unsigned plead = 0, ptrail = 0;
  for (size_t i = 1; i < n; ++i) {
    if (br.read_bit()) {
      if (br.read_bit()) {
        plead = unsigned(br.read(5));
        unsigned sig = unsigned(br.read(6)) + 1;
        ptrail = 64 - plead - sig;
      }
      unsigned sig = 64 - plead - ptrail;
      prev ^= br.read(sig) << ptrail;
    }
    std::memcpy(&out[i], &prev, 8);
  }
}

// ---------------------------------------------------------------- int32
// Common header: u8 codec, u8 has_null, i32 nullcode
namespace {

struct Mapped {
  std::vector<int64_t> v;
  bool has_null = false;
  int32_t nullcode = 0;
};

Mapped map_nulls(const int32_t* v, size_t n) {
  Mapped m;
  m.v.resize(n);
  int64_t mn = std::numeric_limits<int64_t>::max();
  for (size_t i = 0; i < n; ++i) {
    if (v[i] == kNullI32) m.has_null = true;
    else mn = std::min<int64_t>(mn, v[i]);
  }
  if (m.has_null) m.nullcode = mn == std::numeric_limits<int64_t>::max() ? 0 : int32_t(mn - 1);
  for (size_t i = 0; i < n; ++i) m.v[i] = v[i] == kNullI32 ? m.nullcode : v[i];
  return m;
}

void header(std::vector<uint8_t>& out, I32Codec c, const Mapped& m) {
  put<uint8_t>(out, c);
  put<uint8_t>(out, m.has_null ? 1 : 0);
  put<int32_t>(out, m.nullcode);
}

std::vector<uint8_t> enc_for(const Mapped& m) {
  std::vector<uint8_t> out;
  header(out, I32_FOR, m);
  int64_t mn = 0, mx = 0;
  if (!m.v.empty()) {
    auto [a, b] = std::minmax_element(m.v.begin(), m.v.end());
    mn = *a; mx = *b;
  }
  unsigned w = bit_width(uint64_t(mx - mn));
  put<int64_t>(out, mn);
  put<uint8_t>(out, uint8_t(w));
  BitWriter bw;
  for (int64_t x : m.v) bw.write(uint64_t(x - mn), w);
  bw.append_to(out);
  return out;
}

std::vector<uint8_t> enc_rle(const Mapped& m) {
  std::vector<uint8_t> out;
  header(out, I32_RLE, m);
  std::vector<std::pair<int32_t, uint32_t>> runs;
  for (int64_t x : m.v) {
    if (!runs.empty() && runs.back().first == int32_t(x)) runs.back().second++;
    else runs.emplace_back(int32_t(x), 1);
  }
  put<uint32_t>(out, uint32_t(runs.size()));
  for (auto& r : runs) { put<int32_t>(out, r.first); put<uint32_t>(out, r.second); }
  return out;
}

std::vector<uint8_t> enc_dfor(const Mapped& m) {
  std::vector<uint8_t> out;
  header(out, I32_DFOR, m);
  size_t n = m.v.size();
  put<int32_t>(out, n ? int32_t(m.v[0]) : 0);
  int64_t mn = 0, mx = 0;
  for (size_t i = 1; i < n; ++i) {
    int64_t d = m.v[i] - m.v[i - 1];
    if (i == 1 || d < mn) mn = d;
    if (i == 1 || d > mx) mx = d;
  }
  unsigned w = bit_width(uint64_t(mx - mn));
  put<int64_t>(out, mn);
  put<uint8_t>(out, uint8_t(w));
  BitWriter bw;
  for (size_t i = 1; i < n; ++i) bw.write(uint64_t(m.v[i] - m.v[i - 1] - mn), w);
  bw.append_to(out);
  return out;
}

}  // namespace

std::vector<uint8_t> encode_i32_with(const int32_t* v, size_t n, I32Codec c) {
  Mapped m = map_nulls(v, n);
  switch (c) {
    case I32_RLE: return enc_rle(m);
    case I32_DFOR: return enc_dfor(m);
    default: return enc_for(m);
  }
}

std::vector<uint8_t> encode_i32(const int32_t* v, size_t n) {
  Mapped m = map_nulls(v, n);
  std::vector<uint8_t> best = enc_for(m);
  std::vector<uint8_t> r = enc_rle(m);
  if (r.size() < best.size()) best.swap(r);
  std::vector<uint8_t> d = enc_dfor(m);
  if (d.size() < best.size()) best.swap(d);
  return best;
}

void decode_i32(const uint8_t* p, size_t sz, size_t n, int32_t* out) {
  const uint8_t* end = p + sz;
  uint8_t codec = get<uint8_t>(p);
  bool has_null = get<uint8_t>(p) != 0;
  int32_t nullcode = get<int32_t>(p);
  if (codec == I32_FOR) {
    int64_t base = get<int64_t>(p);
    unsigned w = get<uint8_t>(p);
    if (w == 0) {
      std::fill(out, out + n, int32_t(base));
    } else {
      BitReader br(p, size_t(end - p));
      for (size_t i = 0; i < n; ++i) out[i] = int32_t(base + int64_t(br.read(w)));
    }
  } else if (codec == I32_RLE) {
    uint32_t nruns = get<uint32_t>(p);
    size_t o = 0;
    for (uint32_t r = 0; r < nruns && o < n; ++r) {
      int32_t val = get<int32_t>(p);
      uint32_t len = get<uint32_t>(p);
      size_t e = std::min<size_t>(n, o + len);
      std::fill(out + o, out + e, val);
      o = e;
    }
  } else {
    int64_t cur = get<int32_t>(p);
    int64_t base = get<int64_t>(p);
    unsigned w = get<uint8_t>(p);
    BitReader br(p, size_t(end - p));
    if (n) out[0] = int32_t(cur);
    for (size_t i = 1; i < n; ++i) {
      cur += base + int64_t(br.read(w));
      out[i] = int32_t(cur);
    }
  }
  if (has_null)
    for (size_t i = 0; i < n; ++i)
      if (out[i] == nullcode) out[i] = kNullI32;
}

const char* i32_codec_name(const uint8_t* p, size_t sz) {
  if (sz == 0) return "?";
  switch (p[0]) {
    case I32_FOR: return "for";
    case I32_RLE: return "rle";
    case I32_DFOR: return "delta-for";
  }
  return "?";
}

}  // namespace ghostdb
