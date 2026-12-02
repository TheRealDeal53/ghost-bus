// MSB-first bit writer/reader over 64-bit words. Used by every codec.
#pragma once
#include <cstdint>
#include <cstring>
#include <vector>

namespace ghostdb {

class BitWriter {
 public:
  // Append the low `nbits` bits of v (nbits in [0, 64]).
  inline void write(uint64_t v, unsigned nbits) {
    if (nbits == 0) return;
    if (nbits < 64) v &= (uint64_t(1) << nbits) - 1;
    unsigned used = unsigned(bitpos_ & 63);
    if (used == 0) words_.push_back(0);
    unsigned free = 64 - used;
    if (nbits <= free) {
      words_.back() |= v << (free - nbits);
    } else {
      unsigned rest = nbits - free;
      words_.back() |= v >> rest;
      words_.push_back(v << (64 - rest));
    }
    bitpos_ += nbits;
  }
  inline void write_bit(bool b) { write(b ? 1 : 0, 1); }
  uint64_t bits() const { return bitpos_; }
  size_t byte_size() const { return words_.size() * 8; }
  void append_to(std::vector<uint8_t>& out) const {
    size_t off = out.size();
    out.resize(off + words_.size() * 8);
    if (!words_.empty()) std::memcpy(out.data() + off, words_.data(), words_.size() * 8);
  }

 private:
  std::vector<uint64_t> words_;
  uint64_t bitpos_ = 0;
};

class BitReader {
 public:
  BitReader(const uint8_t* p, size_t nbytes) : p_(p), nwords_(nbytes / 8) {}
  inline uint64_t read(unsigned nbits) {
    if (nbits == 0) return 0;
    size_t wi = size_t(pos_ >> 6);
    unsigned used = unsigned(pos_ & 63);
    unsigned avail = 64 - used;
    uint64_t w = word(wi);
    uint64_t r;
    if (nbits <= avail) {
      r = (w << used) >> (64 - nbits);
    } else {
      unsigned rest = nbits - avail;
      r = ((w << used) >> (64 - nbits)) | (word(wi + 1) >> (64 - rest));
    }
    pos_ += nbits;
    return r;
  }
  inline bool read_bit() { return read(1) != 0; }
  // Count leading 1 bits up to `max` (consumes them plus the terminating 0 if < max).
  inline unsigned read_unary_ones(unsigned max) {
    unsigned k = 0;
    while (k < max && read_bit()) ++k;
    return k;
  }

 private:
  inline uint64_t word(size_t i) const {
    if (i >= nwords_) return 0;  // defensive: corrupt input reads zeros, never OOB
    uint64_t w;
    std::memcpy(&w, p_ + i * 8, 8);
    return w;
  }
  const uint8_t* p_;
  size_t nwords_;
  uint64_t pos_ = 0;
};

inline uint64_t zigzag(int64_t v) { return (uint64_t(v) << 1) ^ uint64_t(v >> 63); }
inline int64_t unzigzag(uint64_t v) { return int64_t(v >> 1) ^ -int64_t(v & 1); }

}  // namespace ghostdb
