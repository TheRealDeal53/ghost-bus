// The `positions` table: one row per GTFS-realtime vehicle position.
#pragma once
#include <cstdint>
#include <limits>
#include <string>
#include <string_view>

namespace ghostdb {

enum Col : int {
  C_TS = 0,   // epoch milliseconds (vehicle report time)
  C_VEHICLE,  // dictionary-encoded vehicle id
  C_ROUTE,    // dictionary-encoded route id (also the block partition key)
  C_TRIP,     // dictionary-encoded trip id
  C_LAT,
  C_LON,
  C_SPEED,    // m/s, NaN = unknown
  C_BEARING,  // degrees, NaN = unknown
  C_DELAY,    // seconds behind schedule, INT32_MIN = unknown
  C_STOPSEQ,  // current stop sequence, INT32_MIN = unknown
  kNumCols
};

enum class ColKind : uint8_t { TS, DICT, F64, I32 };

struct ColumnDef {
  const char* name;
  ColKind kind;
};

inline constexpr ColumnDef kColumns[kNumCols] = {
    {"ts", ColKind::TS},       {"vehicle", ColKind::DICT}, {"route", ColKind::DICT},
    {"trip", ColKind::DICT},   {"lat", ColKind::F64},      {"lon", ColKind::F64},
    {"speed", ColKind::F64},   {"bearing", ColKind::F64},  {"delay", ColKind::I32},
    {"stop_seq", ColKind::I32}};

inline constexpr const char* kTableName = "positions";
inline constexpr int kNumDicts = 3;  // vehicle, route, trip
inline constexpr int32_t kNullI32 = std::numeric_limits<int32_t>::min();
inline constexpr uint32_t kBlockRows = 4096;

inline ColKind kind_of(int c) { return kColumns[c].kind; }
inline bool is_int32_storage(int c) { return kind_of(c) == ColKind::DICT || kind_of(c) == ColKind::I32; }
inline int dict_index(int c) { return c - C_VEHICLE; }

inline int column_index(std::string_view name) {
  for (int i = 0; i < kNumCols; ++i)
    if (name == kColumns[i].name) return i;
  return -1;
}

// One incoming row as handed to Table::append.
struct RowInput {
  int64_t ts_ms = 0;
  std::string_view vehicle, route, trip;
  double lat = 0, lon = 0, speed = 0, bearing = 0;
  int32_t delay = kNullI32, stop_seq = kNullI32;
};

}  // namespace ghostdb
