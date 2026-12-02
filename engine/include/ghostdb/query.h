// GhostQL: a small SQL dialect compiled to a block-scan plan.
//
//   [EXPLAIN] SELECT <items> FROM positions
//     [WHERE <cond> AND <cond> ...]          -- conjunctive filters
//     [GROUP BY <col | bucket(ts, 5m)>, ...]
//     [ORDER BY <output> [ASC|DESC], ...] [LIMIT n]
//
//   cond   := col (=|!=|<>|<|<=|>|>=) lit | col [NOT] BETWEEN lit AND lit
//           | col [NOT] IN (lit, ...)
//   lit    := 42 | 3.5 | 'text' | '2026-12-01 08:00' | 15m | now() | now() - 2h
//   items  := * | col | bucket(ts, dur) | count(*) | count|sum|avg|min|max(col)
//           | count_distinct(col)  [AS alias]
//
// The planner folds constants, resolves strings through the column
// dictionaries, merges predicates into one interval / id-set per column, and
// produces a Plan the executor runs block-parallel with zone-map skipping.
#pragma once
#include <cstdint>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "ghostdb/schema.h"

namespace ghostdb {

class Table;
class ThreadPool;
class JitCompiler;

struct QueryError : std::runtime_error {
  using std::runtime_error::runtime_error;
};

enum class VType : uint8_t { NUL, INT, FLOAT, STRING, TIME };

struct Value {
  VType t = VType::NUL;
  int64_t i = 0;
  double f = 0;
  std::string s;
  static Value null() { return {}; }
  static Value integer(int64_t v) { Value x; x.t = VType::INT; x.i = v; return x; }
  static Value real(double v) { Value x; x.t = VType::FLOAT; x.f = v; return x; }
  static Value str(std::string v) { Value x; x.t = VType::STRING; x.s = std::move(v); return x; }
  static Value time(int64_t ms) { Value x; x.t = VType::TIME; x.i = ms; return x; }
  std::string to_string() const;
};

// ---------------------------------------------------------------- AST
struct Expr;
using ExprP = std::shared_ptr<Expr>;
struct Expr {
  enum Kind { COLUMN, LITERAL, CALL, BINARY, STAR } kind = LITERAL;
  std::string name;       // column / function name (lower case)
  Value lit;              // LITERAL
  bool duration = false;  // LITERAL holds a duration in ms (lit.i)
  char op = 0;            // BINARY: '+' or '-'
  std::vector<ExprP> args;
  std::string text() const;
};
struct Cond {
  enum Kind { CMP, BETWEEN, IN } kind = CMP;
  ExprP lhs;
  std::string op;
  std::vector<ExprP> rhs;
  bool negate = false;
};
struct SelectItem {
  ExprP expr;
  std::string alias;
};
struct OrderItem {
  ExprP expr;
  bool desc = false;
};
struct Ast {
  bool explain = false;
  std::vector<SelectItem> select;
  std::string table;
  std::vector<Cond> where;
  std::vector<ExprP> group_by;
  std::vector<OrderItem> order_by;
  int64_t limit = -1;
};

Ast parse_sql(const std::string& sql);

// ---------------------------------------------------------------- plan
struct RangePred {
  int col;
  int64_t ilo = INT64_MIN, ihi = INT64_MAX;  // TS / I32
  double flo = -1.0 / 0.0, fhi = 1.0 / 0.0;  // F64
};
struct SetPred {  // dictionary column membership
  int col;
  std::vector<int32_t> ids;
  bool negate = false;
};
struct NePred {  // numeric !=
  int col;
  int64_t i = 0;
  double f = 0;
};
struct KeySpec {
  int col;
  int64_t bucket_ms = 0;  // ts bucketing; 0 = raw value
};
enum class AggFn { COUNT_STAR, COUNT, SUM, AVG, MIN, MAX, COUNT_DISTINCT };
struct AggSpec {
  AggFn fn;
  int col;  // -1 for count(*)
};
struct OutSpec {
  enum Kind { KEY, AGG, COL } kind;
  int idx;  // key index, agg index or column
  std::string name;
  VType type;
  bool hidden = false;  // ORDER BY-only column, dropped from the result
};
struct Plan {
  bool always_empty = false;
  std::string empty_reason;
  std::vector<RangePred> ranges;
  std::vector<SetPred> sets;
  std::vector<NePred> nes;
  bool aggregate = false;
  std::vector<KeySpec> keys;
  std::vector<AggSpec> aggs;
  std::vector<OutSpec> outs;
  std::vector<std::pair<int, bool>> order;  // (out index, desc)
  int64_t limit = -1;
  bool explain = false;
  bool use_jit = false;
  uint32_t pred_cols = 0;  // bitmask
  uint32_t out_cols = 0;   // bitmask
  std::string describe(const Table& t) const;
};

struct QueryOptions {
  bool jit = false;
};

Plan compile_plan(const Ast& ast, const Table& t, int64_t now_ms, const QueryOptions& opt);

// ---------------------------------------------------------------- results
struct QueryStats {
  uint64_t blocks_total = 0, blocks_skipped = 0, blocks_full = 0, buffers_scanned = 0;
  uint64_t rows_scanned = 0, rows_matched = 0;
  double compile_ms = 0, exec_ms = 0;
  bool jit = false;
};

struct ResultSet {
  std::vector<std::string> names;
  std::vector<VType> types;
  std::vector<std::vector<Value>> rows;
  std::string plan;
  QueryStats stats;
};

ResultSet execute_plan(const Plan& plan, Table& t, ThreadPool& pool, JitCompiler* jit);
ResultSet run_query(const std::string& sql, Table& t, ThreadPool& pool, JitCompiler* jit, const QueryOptions& opt);

// time helpers (UTC unless the literal carries an offset)
bool parse_time(const std::string& s, int64_t* ms);
std::string format_time(int64_t ms);
int64_t now_ms();

}  // namespace ghostdb
