#include "ghostdb/table.h"

#include <fcntl.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <fstream>
#include <sstream>
#include <stdexcept>

namespace ghostdb {
namespace {

std::runtime_error sys_error(const std::string& what) {
  return std::runtime_error(what + ": " + std::strerror(errno));
}

template <class T>
void put(std::string& s, T v) {
  s.append(reinterpret_cast<const char*>(&v), sizeof(T));
}
void put_str(std::string& s, std::string_view v) {
  uint16_t n = uint16_t(std::min<size_t>(v.size(), 65535));
  put<uint16_t>(s, n);
  s.append(v.data(), n);
}

struct Cursor {
  const uint8_t* p;
  const uint8_t* end;
  template <class T>
  T get() {
    if (size_t(end - p) < sizeof(T)) throw std::runtime_error("truncated record");
    T v;
    std::memcpy(&v, p, sizeof(T));
    p += sizeof(T);
    return v;
  }
  std::string_view str() {
    uint16_t n = get<uint16_t>();
    if (size_t(end - p) < n) throw std::runtime_error("truncated string");
    std::string_view s(reinterpret_cast<const char*>(p), n);
    p += n;
    return s;
  }
};

uint32_t fnv1a(const char* p, size_t n) {
  uint32_t h = 2166136261u;
  for (size_t i = 0; i < n; ++i) { h ^= uint8_t(p[i]); h *= 16777619u; }
  return h;
}

void write_file_atomic(const std::string& path, const std::string& data) {
  std::string tmp = path + ".tmp";
  int fd = ::open(tmp.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0644);
  if (fd < 0) throw sys_error("open " + tmp);
  size_t off = 0;
  while (off < data.size()) {
    ssize_t w = ::write(fd, data.data() + off, data.size() - off);
    if (w < 0) { ::close(fd); throw sys_error("write " + tmp); }
    off += size_t(w);
  }
  ::fsync(fd);
  ::close(fd);
  if (::rename(tmp.c_str(), path.c_str()) != 0) throw sys_error("rename " + tmp);
}

bool file_exists(const std::string& p) {
  struct stat st;
  return ::stat(p.c_str(), &st) == 0;
}

struct MappedFile {
  void* addr = nullptr;
  size_t len = 0;
  explicit MappedFile(const std::string& path) {
    int fd = ::open(path.c_str(), O_RDONLY);
    if (fd < 0) throw sys_error("open " + path);
    struct stat st;
    if (::fstat(fd, &st) != 0) { ::close(fd); throw sys_error("stat " + path); }
    len = size_t(st.st_size);
    if (len > 0) {
      addr = ::mmap(nullptr, len, PROT_READ, MAP_PRIVATE, fd, 0);
      if (addr == MAP_FAILED) { ::close(fd); throw sys_error("mmap " + path); }
      ::madvise(addr, len, MADV_WILLNEED);
    }
    ::close(fd);
  }
  ~MappedFile() {
    if (addr && len) ::munmap(addr, len);
  }
};

constexpr char kSegMagic[8] = {'G', 'H', 'S', 'T', 'S', 'E', 'G', '1'};
constexpr uint32_t kSegVersion = 4;  // v2: tagged float codec; v3: GCD-scaled timestamps; v4: per-block column sums
constexpr uint32_t kOldestSegVersion = 3;
constexpr uint32_t kWalMagic = 0x4C415747;  // "GWAL"
constexpr size_t kColHeaderBytes = 8 + 4 + 8 + 8 + 8 + 8 + 32 + 4 + 4 + 8;
constexpr size_t kBlockHeaderBytes = 4 + 4 + kNumCols * kColHeaderBytes;
const char* kDictNames[kNumDicts] = {"vehicle", "route", "trip"};

std::string seg_path(const std::string& dir, uint32_t id) { return dir + "/seg_" + std::to_string(id) + ".gdb"; }
std::string wal_path(const std::string& dir, uint32_t id) { return dir + "/wal_" + std::to_string(id) + ".log"; }

}  // namespace

// ------------------------------------------------------------------ Dictionary
int32_t Dictionary::intern(std::string_view s) {
  {
    std::shared_lock<std::shared_mutex> r(mu_);
    auto it = map_.find(std::string(s));
    if (it != map_.end()) return it->second;
  }
  std::unique_lock<std::shared_mutex> w(mu_);
  auto [it, inserted] = map_.emplace(std::string(s), int32_t(strs_.size()));
  if (inserted) strs_.emplace_back(s);
  return it->second;
}
bool Dictionary::lookup(std::string_view s, int32_t* id) const {
  std::shared_lock<std::shared_mutex> r(mu_);
  auto it = map_.find(std::string(s));
  if (it == map_.end()) return false;
  *id = it->second;
  return true;
}
std::string Dictionary::get(int32_t id) const {
  std::shared_lock<std::shared_mutex> r(mu_);
  return id >= 0 && size_t(id) < strs_.size() ? strs_[size_t(id)] : std::string();
}
size_t Dictionary::size() const {
  std::shared_lock<std::shared_mutex> r(mu_);
  return strs_.size();
}
void Dictionary::save(const std::string& path) const {
  std::string out;
  {
    std::shared_lock<std::shared_mutex> r(mu_);
    for (auto& s : strs_) { out += s; out += '\n'; }
  }
  write_file_atomic(path, out);
}
void Dictionary::load(const std::string& path) {
  std::ifstream in(path);
  std::string line;
  std::unique_lock<std::shared_mutex> w(mu_);
  strs_.clear();
  map_.clear();
  while (std::getline(in, line)) {
    map_.emplace(line, int32_t(strs_.size()));
    strs_.push_back(line);
  }
}

// ------------------------------------------------------------------ Table
Table::Table(std::string dir, TableOptions opt) : dir_(std::move(dir)), opt_(opt) {
  ::mkdir(dir_.c_str(), 0755);
  // Single-writer engine: take an exclusive advisory lock for the table's lifetime.
  lock_fd_ = ::open((dir_ + "/LOCK").c_str(), O_RDWR | O_CREAT, 0644);
  if (lock_fd_ < 0) throw sys_error("open lock file");
  if (::flock(lock_fd_, LOCK_EX | LOCK_NB) != 0) {
    ::close(lock_fd_);
    throw std::runtime_error("database " + dir_ + " is already open in another process");
  }
  try {
    open_locked();
  } catch (...) {
    ::close(lock_fd_);  // constructor failed: the destructor won't run, so release the lock here
    lock_fd_ = -1;
    throw;
  }
}

void Table::open_locked() {
  for (int d = 0; d < kNumDicts; ++d) {
    std::string p = dir_ + "/dict_" + kDictNames[d] + ".txt";
    if (file_exists(p)) dicts_[d].load(p);
  }
  // MANIFEST is the commit point: "segments <ids...>\nwal <id>\n"
  std::vector<uint32_t> segs;
  uint32_t wal_id = 0;
  std::ifstream mf(dir_ + "/MANIFEST");
  const bool had_manifest = mf.is_open();  // not `if (mf)`: the stream is in fail state after reading to EOF
  if (had_manifest) {
    std::string line;
    while (std::getline(mf, line)) {
      std::istringstream ls(line);
      std::string key;
      ls >> key;
      if (key == "segments") {
        uint32_t id;
        while (ls >> id) segs.push_back(id);
        // never open a partial table silently: an unparsed id means a corrupt MANIFEST (or broken iostreams)
        if (!ls.eof()) throw std::runtime_error("corrupt MANIFEST in " + dir_ + ": " + line);
      }
      else if (key == "wal") ls >> wal_id;
    }
  }
  for (uint32_t id : segs) {
    load_segment(seg_path(dir_, id), id);
    next_segment_ = std::max(next_segment_, id + 1);
  }
  next_segment_ = std::max(next_segment_, wal_id);
  if (!had_manifest) {
    // fresh table: commit an empty manifest
    write_file_atomic(dir_ + "/MANIFEST", "segments\nwal 0\n");
  }
  replay_wal();
  open_wal_append();
}

Table::~Table() {
  try {
    std::lock_guard<std::mutex> g(mu_);
    checkpoint_locked();
  } catch (...) {
  }
  if (wal_) std::fclose(wal_);
  if (lock_fd_ >= 0) ::close(lock_fd_);  // releases the flock
}

void Table::load_segment(const std::string& path, uint32_t id) {
  live_segments_.push_back(id);
  auto mf = std::make_shared<MappedFile>(path);
  const uint8_t* base = static_cast<const uint8_t*>(mf->addr);
  Cursor c{base, base + mf->len};
  if (mf->len < 16 || std::memcmp(base, kSegMagic, 8) != 0) throw std::runtime_error("bad segment " + path);
  c.p += 8;
  uint32_t version = c.get<uint32_t>();
  uint32_t nblocks = c.get<uint32_t>();
  if (version < kOldestSegVersion || version > kSegVersion) throw std::runtime_error("unsupported segment version " + std::to_string(version) + " in " + path);
  for (uint32_t b = 0; b < nblocks; ++b) {
    auto blk = std::make_shared<Block>();
    blk->nrows = c.get<uint32_t>();
    blk->partition = c.get<int32_t>();
    for (int col = 0; col < kNumCols; ++col) {
      uint64_t off = c.get<uint64_t>();
      uint32_t size = c.get<uint32_t>();
      ZoneMap& z = blk->cols[col].zm;
      z.imin = c.get<int64_t>();
      z.imax = c.get<int64_t>();
      z.fmin = c.get<double>();
      z.fmax = c.get<double>();
      for (auto& w : z.bloom) w = c.get<uint64_t>();
      z.nulls = c.get<uint32_t>();
      z.nonnull = c.get<uint32_t>();
      if (version >= 4) {
        z.has_sum = true;
        if (kind_of(col) == ColKind::F64) z.fsum = c.get<double>(); else z.isum = c.get<int64_t>();
      }
      if (off + size > mf->len) throw std::runtime_error("corrupt segment " + path);
      blk->cols[col].data = base + off;
      blk->cols[col].size = size;
    }
    blk->owner = mf;
    blk->persisted = true;
    blocks_.push_back(blk);
  }
  set_.reset();
  segment_file_bytes_ += mf->len;
  segments_++;
}

void Table::replay_wal() {
  std::ifstream mf(dir_ + "/MANIFEST");
  std::string line;
  uint32_t wal_id = 0;
  while (std::getline(mf, line)) {
    if (line.rfind("wal ", 0) == 0) wal_id = uint32_t(std::stoul(line.substr(4)));
  }
  std::string path = wal_path(dir_, wal_id);
  std::ifstream in(path, std::ios::binary);
  if (!in) return;
  std::string data((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
  const uint8_t* p = reinterpret_cast<const uint8_t*>(data.data());
  Cursor c{p, p + data.size()};
  if (data.size() < 4 || c.get<uint32_t>() != kWalMagic) return;
  size_t good = 4;
  std::lock_guard<std::mutex> g(mu_);
  try {
    while (size_t(c.end - c.p) >= 8) {
      uint32_t len = c.get<uint32_t>();
      uint32_t sum = c.get<uint32_t>();
      if (size_t(c.end - c.p) < len) break;  // torn tail
      if (fnv1a(reinterpret_cast<const char*>(c.p), len) != sum) break;
      Cursor r{c.p, c.p + len};
      RowInput row;
      row.ts_ms = r.get<int64_t>();
      row.lat = r.get<double>();
      row.lon = r.get<double>();
      row.speed = r.get<double>();
      row.bearing = r.get<double>();
      row.delay = r.get<int32_t>();
      row.stop_seq = r.get<int32_t>();
      row.vehicle = r.str();
      row.route = r.str();
      row.trip = r.str();
      insert_locked(row);
      c.p += len;
      good = size_t(c.p - p);
    }
  } catch (const std::exception&) {
  }
  // Drop any torn tail so later appends start at a record boundary.
  if (good != data.size()) ::truncate(path.c_str(), off_t(good));
}

void Table::open_wal_append() {
  std::ifstream mf(dir_ + "/MANIFEST");
  std::string line;
  uint32_t wal_id = 0;
  while (std::getline(mf, line))
    if (line.rfind("wal ", 0) == 0) wal_id = uint32_t(std::stoul(line.substr(4)));
  std::string path = wal_path(dir_, wal_id);
  bool fresh = !file_exists(path);
  wal_ = std::fopen(path.c_str(), "ab");
  if (!wal_) throw sys_error("open wal");
  if (fresh) {
    std::fwrite(&kWalMagic, 4, 1, wal_);
    std::fflush(wal_);
  }
  struct stat st;
  ::stat(path.c_str(), &st);
  wal_bytes_ = uint64_t(st.st_size);
}

static void encode_wal_record(std::string& out, const RowInput& r) {
  std::string rec;
  put<int64_t>(rec, r.ts_ms);
  put<double>(rec, r.lat);
  put<double>(rec, r.lon);
  put<double>(rec, r.speed);
  put<double>(rec, r.bearing);
  put<int32_t>(rec, r.delay);
  put<int32_t>(rec, r.stop_seq);
  put_str(rec, r.vehicle);
  put_str(rec, r.route);
  put_str(rec, r.trip);
  put<uint32_t>(out, uint32_t(rec.size()));
  put<uint32_t>(out, fnv1a(rec.data(), rec.size()));
  out += rec;
}

void Table::append(const RowInput* rows, size_t n) {
  if (n == 0) return;
  std::string buf;
  buf.reserve(n * 96);
  for (size_t i = 0; i < n; ++i) encode_wal_record(buf, rows[i]);
  std::lock_guard<std::mutex> g(mu_);
  if (std::fwrite(buf.data(), 1, buf.size(), wal_) != buf.size()) throw sys_error("wal write");
  std::fflush(wal_);
  if (opt_.sync_wal) ::fsync(fileno(wal_));
  wal_bytes_ += buf.size();
  for (size_t i = 0; i < n; ++i) insert_locked(rows[i]);
  if (unpersisted_ >= opt_.checkpoint_blocks) checkpoint_locked();
}

void Table::insert_locked(const RowInput& r) {
  int32_t route = dicts_[dict_index(C_ROUTE)].intern(r.route);
  auto& slot = active_[route];
  if (!slot) slot = std::make_shared<RowBuffer>(route);
  RowBuffer& b = *slot;
  uint32_t i = b.count;
  b.ts[i] = r.ts_ms;
  b.i32[C_VEHICLE][i] = dicts_[dict_index(C_VEHICLE)].intern(r.vehicle);
  b.i32[C_ROUTE][i] = route;
  b.i32[C_TRIP][i] = r.trip.empty() ? kNullI32 : dicts_[dict_index(C_TRIP)].intern(r.trip);
  b.f64[C_LAT][i] = r.lat;
  b.f64[C_LON][i] = r.lon;
  b.f64[C_SPEED][i] = r.speed;
  b.f64[C_BEARING][i] = r.bearing;
  b.i32[C_DELAY][i] = r.delay;
  b.i32[C_STOPSEQ][i] = r.stop_seq;
  b.count = i + 1;
  if (b.count == kBlockRows) seal_locked(slot);
}

void Table::seal_locked(std::shared_ptr<RowBuffer>& buf) {
  blocks_.push_back(seal_block(*buf, buf->count));
  set_.reset();
  unpersisted_++;
  // Readers may still hold the old buffer through a snapshot; swap in a new one.
  buf = std::make_shared<RowBuffer>(buf->partition);
}

void Table::checkpoint() {
  std::lock_guard<std::mutex> g(mu_);
  checkpoint_locked();
}

void Table::checkpoint_locked() {
  // 1. dictionaries (ids referenced by segments/WAL must exist first)
  for (int d = 0; d < kNumDicts; ++d) dicts_[d].save(dir_ + "/dict_" + kDictNames[d] + ".txt");
  // 2. new segment with the unpersisted sealed blocks
  bool wrote_segment = false;
  uint32_t seg_id = next_segment_;
  if (unpersisted_ > 0) {
    write_segment_locked();
    wrote_segment = true;
  }
  // 3. new WAL holding only rows still in open buffers
  uint32_t new_wal = next_segment_;  // unique, monotonically increasing
  {
    std::string out;
    put<uint32_t>(out, kWalMagic);
    const Dictionary& V = dicts_[dict_index(C_VEHICLE)];
    const Dictionary& R = dicts_[dict_index(C_ROUTE)];
    const Dictionary& T = dicts_[dict_index(C_TRIP)];
    for (auto& [route, b] : active_) {
      std::string rname = R.get(route);
      for (uint32_t i = 0; i < b->count; ++i) {
        RowInput r;
        std::string vname = V.get(b->i32[C_VEHICLE][i]);
        int32_t tid = b->i32[C_TRIP][i];
        std::string tname = tid == kNullI32 ? std::string() : T.get(tid);
        r.ts_ms = b->ts[i];
        r.vehicle = vname;
        r.route = rname;
        r.trip = tname;
        r.lat = b->f64[C_LAT][i];
        r.lon = b->f64[C_LON][i];
        r.speed = b->f64[C_SPEED][i];
        r.bearing = b->f64[C_BEARING][i];
        r.delay = b->i32[C_DELAY][i];
        r.stop_seq = b->i32[C_STOPSEQ][i];
        encode_wal_record(out, r);
      }
    }
    write_file_atomic(wal_path(dir_, new_wal), out);
  }
  // 4. commit: MANIFEST lists live segments + current WAL
  std::string manifest = "segments";
  for (uint32_t id : live_segments_) manifest += " " + std::to_string(id);
  if (wrote_segment) manifest += " " + std::to_string(seg_id);
  manifest += "\nwal " + std::to_string(new_wal) + "\n";
  std::string old_manifest;
  {
    std::ifstream in(dir_ + "/MANIFEST");
    std::getline(in, old_manifest);
    std::getline(in, old_manifest);
  }
  write_file_atomic(dir_ + "/MANIFEST", manifest);
  // 5. switch WAL handle, delete old WAL
  if (wal_) std::fclose(wal_);
  if (old_manifest.rfind("wal ", 0) == 0) {
    uint32_t old = uint32_t(std::stoul(old_manifest.substr(4)));
    if (old != new_wal) ::unlink(wal_path(dir_, old).c_str());
  }
  open_wal_append();
  // 6. remap the new segment so sealed blocks are served from mmap, not heap
  if (wrote_segment) {
    size_t first = blocks_.size() - unpersisted_;
    std::vector<std::shared_ptr<const Block>> keep(blocks_.begin(), blocks_.begin() + long(first));
    blocks_.swap(keep);
    load_segment(seg_path(dir_, seg_id), seg_id);
    unpersisted_ = 0;
  }
}

void Table::write_segment_locked() {
  uint32_t id = next_segment_++;
  size_t first = blocks_.size() - unpersisted_;
  size_t nb = unpersisted_;
  std::string out;
  out.append(kSegMagic, 8);
  put<uint32_t>(out, kSegVersion);
  put<uint32_t>(out, uint32_t(nb));
  uint64_t off = 16 + nb * kBlockHeaderBytes;
  for (size_t b = first; b < blocks_.size(); ++b) {
    const Block& blk = *blocks_[b];
    put<uint32_t>(out, blk.nrows);
    put<int32_t>(out, blk.partition);
    for (int c = 0; c < kNumCols; ++c) {
      const ColumnChunk& ch = blk.cols[c];
      put<uint64_t>(out, off);
      put<uint32_t>(out, ch.size);
      put<int64_t>(out, ch.zm.imin);
      put<int64_t>(out, ch.zm.imax);
      put<double>(out, ch.zm.fmin);
      put<double>(out, ch.zm.fmax);
      for (uint64_t w : ch.zm.bloom) put<uint64_t>(out, w);
      put<uint32_t>(out, ch.zm.nulls);
      put<uint32_t>(out, ch.zm.nonnull);
      if (kind_of(c) == ColKind::F64) put<double>(out, ch.zm.fsum); else put<int64_t>(out, ch.zm.isum);
      off += ch.size;
    }
  }
  for (size_t b = first; b < blocks_.size(); ++b)
    for (int c = 0; c < kNumCols; ++c)
      out.append(reinterpret_cast<const char*>(blocks_[b]->cols[c].data), blocks_[b]->cols[c].size);
  write_file_atomic(seg_path(dir_, id), out);
}

Snapshot Table::snapshot() const {
  std::lock_guard<std::mutex> g(mu_);
  Snapshot s;
  if (!set_) {
    auto b = std::make_shared<BlockSet>();
    b->blocks = blocks_;
    for (auto& x : blocks_) {
      const ZoneMap& z = x->cols[C_TS].zm;
      b->ts_min.push_back(z.imin);
      b->ts_max.push_back(z.imax);
      b->route.push_back(x->partition);
    }
    set_ = std::move(b);
  }
  s.set = set_;
  s.active.reserve(active_.size());
  for (auto& [route, b] : active_)
    if (b->count) s.active.push_back({b, b->count});
  return s;
}

TableStats Table::stats() const {
  std::lock_guard<std::mutex> g(mu_);
  TableStats st;
  for (auto& b : blocks_) {
    st.sealed_rows += b->nrows;
    for (int c = 0; c < kNumCols; ++c) {
      st.cols[c].bytes += b->cols[c].size;
      st.encoded_bytes += b->cols[c].size;
    }
  }
  for (auto& [r, b] : active_) st.active_rows += b->count;
  st.rows = st.sealed_rows + st.active_rows;
  st.blocks = blocks_.size();
  st.segments = segments_;
  st.segment_file_bytes = segment_file_bytes_;
  st.wal_bytes = wal_bytes_;
  return st;
}

}  // namespace ghostdb
