/* GhostDB C API — stable ABI for the Python client (ctypes) and other FFI users. */
#ifndef GHOSTDB_H
#define GHOSTDB_H
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct gdb_db gdb_db;
typedef struct gdb_result gdb_result;

#define GDB_NULL_I32 ((int32_t)0x80000000)

typedef struct gdb_row {
  int64_t ts_ms;
  const char* vehicle;
  const char* route;
  const char* trip; /* NULL or "" = unknown */
  double lat, lon;
  double speed;   /* m/s, NaN = unknown */
  double bearing; /* degrees, NaN = unknown */
  int32_t delay_s;  /* GDB_NULL_I32 = unknown */
  int32_t stop_seq; /* GDB_NULL_I32 = unknown */
} gdb_row;

enum { GDB_NULL = 0, GDB_INT = 1, GDB_FLOAT = 2, GDB_STRING = 3, GDB_TIME = 4 };

typedef struct gdb_query_stats {
  uint64_t blocks_total, blocks_skipped, blocks_full, buffers_scanned;
  uint64_t rows_scanned, rows_matched;
  double compile_ms, exec_ms;
  int jit;
} gdb_query_stats;

typedef struct gdb_db_stats {
  uint64_t rows, sealed_rows, active_rows, blocks, segments;
  uint64_t segment_file_bytes, wal_bytes, encoded_bytes, raw_bytes;
  uint64_t column_bytes[10];
} gdb_db_stats;

/* Returns NULL on error and writes a message into err. */
gdb_db* gdb_open(const char* dir, char* err, size_t errlen);
void gdb_close(gdb_db* db);
int gdb_append(gdb_db* db, const gdb_row* rows, size_t n, char* err, size_t errlen);
int gdb_checkpoint(gdb_db* db, char* err, size_t errlen);
void gdb_stats(gdb_db* db, gdb_db_stats* out);
/* Options: "threads" (int), "jit" ("on"/"off"), "simd" ("on"/"off"). Returns 0 on success. */
int gdb_set_option(gdb_db* db, const char* key, const char* value);

gdb_result* gdb_query(gdb_db* db, const char* sql, char* err, size_t errlen);
/* EXPLAIN text for a query (caller frees with gdb_free_string). */
char* gdb_explain(gdb_db* db, const char* sql, char* err, size_t errlen);
void gdb_free_string(char* s);

int64_t gdb_result_nrows(const gdb_result* r);
int gdb_result_ncols(const gdb_result* r);
const char* gdb_result_colname(const gdb_result* r, int col);
int gdb_result_coltype(const gdb_result* r, int col);
int gdb_result_type(const gdb_result* r, int64_t row, int col); /* GDB_NULL for nulls */
int64_t gdb_result_int(const gdb_result* r, int64_t row, int col); /* INT and TIME (epoch ms) */
double gdb_result_float(const gdb_result* r, int64_t row, int col);
const char* gdb_result_string(const gdb_result* r, int64_t row, int col);
/* One whole column in a single call: type[i] is the cell's type, and i64[i] (INT, TIME) or f64[i] (FLOAT) its value. */
void gdb_result_column(const gdb_result* r, int col, int64_t* i64, double* f64, uint8_t* type);
void gdb_result_stats(const gdb_result* r, gdb_query_stats* out);
void gdb_result_free(gdb_result* r);

const char* gdb_version(void);

#ifdef __cplusplus
}
#endif
#endif
