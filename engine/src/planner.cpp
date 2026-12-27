#include <algorithm>
#include <cmath>
#include <set>
#include <sstream>

#include "ghostdb/query.h"
#include "ghostdb/simd.h"
#include "ghostdb/table.h"

namespace ghostdb {
namespace {

struct Lit {
  enum Kind { INT, FLOAT, STRING, TIME, DURATION } kind;
  int64_t i = 0;
  double f = 0;
  std::string s;
  double as_double() const { return kind == FLOAT ? f : double(i); }
};

Lit fold(const ExprP& e, int64_t now) {
  switch (e->kind) {
    case Expr::LITERAL: {
      Lit l;
      if (e->duration) { l.kind = Lit::DURATION; l.i = e->lit.i; }
      else if (e->lit.t == VType::INT) { l.kind = Lit::INT; l.i = e->lit.i; }
      else if (e->lit.t == VType::FLOAT) { l.kind = Lit::FLOAT; l.f = e->lit.f; }
      else { l.kind = Lit::STRING; l.s = e->lit.s; }
      return l;
    }
    case Expr::CALL:
      if (e->name == "now" && e->args.empty()) { Lit l; l.kind = Lit::TIME; l.i = now; return l; }
      if (e->name == "time" && e->args.size() == 1) {
        Lit a = fold(e->args[0], now);
        Lit l;
        l.kind = Lit::TIME;
        if (a.kind == Lit::STRING) {
          if (!parse_time(a.s, &l.i)) throw QueryError("bad timestamp '" + a.s + "'");
        } else if (a.kind == Lit::INT) {
          l.i = a.i;
        } else {
          throw QueryError("time() expects a string or epoch milliseconds");
        }
        return l;
      }
      throw QueryError("'" + e->text() + "' is not a constant expression");
    case Expr::BINARY: {
      Lit a = fold(e->args[0], now), b = fold(e->args[1], now);
      int sign = e->op == '+' ? 1 : -1;
      if (a.kind == Lit::STRING) {  // allow '2026-12-01 08:00' + 1h
        Lit t;
        t.kind = Lit::TIME;
        if (!parse_time(a.s, &t.i)) throw QueryError("bad timestamp '" + a.s + "'");
        a = t;
      }
      Lit r;
      if (a.kind == Lit::TIME && b.kind == Lit::DURATION) { r.kind = Lit::TIME; r.i = a.i + sign * b.i; }
      else if (a.kind == Lit::DURATION && b.kind == Lit::DURATION) { r.kind = Lit::DURATION; r.i = a.i + sign * b.i; }
      else if (a.kind == Lit::TIME && b.kind == Lit::TIME && sign < 0) { r.kind = Lit::DURATION; r.i = a.i - b.i; }
      else if (a.kind == Lit::INT && b.kind == Lit::INT) { r.kind = Lit::INT; r.i = a.i + sign * b.i; }
      else if ((a.kind == Lit::INT || a.kind == Lit::FLOAT) && (b.kind == Lit::INT || b.kind == Lit::FLOAT)) {
        r.kind = Lit::FLOAT;
        r.f = a.as_double() + sign * b.as_double();
      } else {
        throw QueryError("cannot evaluate '" + e->text() + "'");
      }
      return r;
    }
    default:
      throw QueryError("'" + e->text() + "' is not a constant expression");
  }
}

int col_of(const ExprP& e) {
  if (e->kind != Expr::COLUMN) return -1;
  int c = column_index(e->name);
  if (c < 0) throw QueryError("unknown column '" + e->name + "'");
  return c;
}

// Convert a literal to the integer domain of column c (ts in ms, i32 values).
// Returns false if not integral (caller decides how to round).
double numeric_for(int c, const Lit& l) {
  if (kind_of(c) == ColKind::TS) {
    if (l.kind == Lit::TIME || l.kind == Lit::INT) return double(l.i);
    if (l.kind == Lit::STRING) {
      int64_t ms;
      if (!parse_time(l.s, &ms)) throw QueryError("bad timestamp '" + l.s + "'");
      return double(ms);
    }
    throw QueryError("ts must be compared with a time");
  }
  if (l.kind == Lit::INT || l.kind == Lit::FLOAT || l.kind == Lit::DURATION) {
    if (l.kind == Lit::DURATION && kind_of(c) == ColKind::I32) return double(l.i) / 1000.0;  // delay > 5m
    return l.as_double();
  }
  throw QueryError(std::string("column '") + kColumns[c].name + "' must be compared with a number");
}

int64_t ts_exact(int c, const Lit& l) {
  // timestamps need exact int64 (doubles lose ms precision past 2^53, fine here but be exact)
  if (l.kind == Lit::TIME || l.kind == Lit::INT) return l.i;
  return int64_t(numeric_for(c, l));
}

struct Builder {
  const Table& t;
  int64_t now;
  Plan p;
  std::vector<RangePred> range;           // indexed by column
  std::vector<std::set<int32_t>> pos;     // dict positives (nullopt = unconstrained)
  std::vector<bool> has_pos;
  std::vector<std::set<int32_t>> neg;

  Builder(const Table& tt, int64_t n) : t(tt), now(n), range(kNumCols), pos(kNumCols), has_pos(kNumCols), neg(kNumCols) {
    for (int c = 0; c < kNumCols; ++c) range[c].col = c;
  }

  void empty(const std::string& why) {
    if (!p.always_empty) { p.always_empty = true; p.empty_reason = why; }
  }

  void bound(int c, const std::string& op, const Lit& l) {
    RangePred& r = range[size_t(c)];
    if (kind_of(c) == ColKind::F64) {
      double v = numeric_for(c, l);
      if (op == "=") { r.flo = std::max(r.flo, v); r.fhi = std::min(r.fhi, v); }
      else if (op == ">") r.flo = std::max(r.flo, std::nextafter(v, INFINITY));
      else if (op == ">=") r.flo = std::max(r.flo, v);
      else if (op == "<") r.fhi = std::min(r.fhi, std::nextafter(v, -INFINITY));
      else if (op == "<=") r.fhi = std::min(r.fhi, v);
      else if (op == "!=") p.nes.push_back({c, 0, v});
      return;
    }
    int64_t lo, hi;  // integer interval equivalent to `col op v`
    if (kind_of(c) == ColKind::TS) {
      int64_t v = ts_exact(c, l);
      lo = hi = v;
      if (op == ">") { lo = v + 1; hi = INT64_MAX; }
      else if (op == ">=") { lo = v; hi = INT64_MAX; }
      else if (op == "<") { lo = INT64_MIN; hi = v - 1; }
      else if (op == "<=") { lo = INT64_MIN; hi = v; }
      else if (op == "!=") { p.nes.push_back({c, v, 0}); return; }
    } else {
      double v = numeric_for(c, l);
      if (op == "=") {
        if (v != std::floor(v)) { empty(std::string(kColumns[c].name) + " is an integer column"); return; }
        lo = hi = int64_t(v);
      } else if (op == ">") { lo = int64_t(std::floor(v)) + 1; hi = INT64_MAX; }
      else if (op == ">=") { lo = int64_t(std::ceil(v)); hi = INT64_MAX; }
      else if (op == "<") { lo = INT64_MIN; hi = int64_t(std::ceil(v)) - 1; }
      else if (op == "<=") { lo = INT64_MIN; hi = int64_t(std::floor(v)); }
      else {
        if (v == std::floor(v)) p.nes.push_back({c, int64_t(v), 0});
        r.ilo = std::max<int64_t>(r.ilo, int64_t(kNullI32) + 1);  // NULL != x is not true
        return;
      }
    }
    r.ilo = std::max(r.ilo, lo);
    r.ihi = std::min(r.ihi, hi);
  }

  void dict_cond(int c, const std::vector<Lit>& vals, bool negate) {
    std::set<int32_t> ids;
    for (auto& l : vals) {
      std::string s = l.kind == Lit::STRING ? l.s : (l.kind == Lit::INT ? std::to_string(l.i) : "");
      if (l.kind != Lit::STRING && l.kind != Lit::INT) throw QueryError(std::string(kColumns[c].name) + " values are strings");
      int32_t id;
      if (t.dict(c).lookup(s, &id)) ids.insert(id);
    }
    if (negate) {
      neg[size_t(c)].insert(ids.begin(), ids.end());
    } else if (!has_pos[size_t(c)]) {
      has_pos[size_t(c)] = true;
      pos[size_t(c)] = ids;
    } else {
      std::set<int32_t> both;
      std::set_intersection(pos[size_t(c)].begin(), pos[size_t(c)].end(), ids.begin(), ids.end(),
                            std::inserter(both, both.begin()));
      pos[size_t(c)] = both;
    }
  }

  void where(const Cond& cd) {
    int c = col_of(cd.lhs);
    if (c < 0) throw QueryError("left side of a condition must be a column: " + cd.lhs->text());
    std::vector<Lit> vals;
    for (auto& e : cd.rhs) vals.push_back(fold(e, now));
    if (kind_of(c) == ColKind::DICT) {
      if (cd.kind == Cond::BETWEEN) throw QueryError("BETWEEN is not supported on string columns");
      if (cd.kind == Cond::CMP && cd.op != "=" && cd.op != "!=")
        throw QueryError("only =, !=, IN are supported on " + std::string(kColumns[c].name));
      bool negate = cd.kind == Cond::CMP ? cd.op == "!=" : cd.negate;
      dict_cond(c, vals, negate);
      return;
    }
    switch (cd.kind) {
      case Cond::CMP: bound(c, cd.op, vals[0]); break;
      case Cond::BETWEEN:
        if (cd.negate) throw QueryError("NOT BETWEEN is not supported");
        bound(c, ">=", vals[0]);
        bound(c, "<=", vals[1]);
        break;
      case Cond::IN:
        if (vals.size() == 1 && !cd.negate) { bound(c, "=", vals[0]); break; }
        if (cd.negate) { for (auto& v : vals) bound(c, "!=", v); break; }
        throw QueryError("IN with several values is only supported on string columns");
    }
  }

  void finish_preds() {
    for (int c = 0; c < kNumCols; ++c) {
      RangePred& r = range[size_t(c)];
      bool constrained = false;
      if (kind_of(c) == ColKind::F64) {
        constrained = r.flo != -INFINITY || r.fhi != INFINITY;
        if (constrained && r.flo > r.fhi) empty(std::string("empty range on ") + kColumns[c].name);
      } else if (kind_of(c) != ColKind::DICT) {
        if (kind_of(c) == ColKind::I32 && (r.ilo != INT64_MIN || r.ihi != INT64_MAX))
          r.ilo = std::max<int64_t>(r.ilo, int64_t(kNullI32) + 1);  // ranges never match NULL
        constrained = r.ilo != INT64_MIN || r.ihi != INT64_MAX;
        if (kind_of(c) == ColKind::I32) {
          r.ilo = std::max<int64_t>(r.ilo, INT32_MIN);
          r.ihi = std::min<int64_t>(r.ihi, INT32_MAX);
        }
        if (constrained && r.ilo > r.ihi) empty(std::string("empty range on ") + kColumns[c].name);
      }
      if (constrained) { p.ranges.push_back(r); p.pred_cols |= 1u << c; }
      if (kind_of(c) == ColKind::DICT) {
        SetPred sp;
        sp.col = c;
        if (has_pos[size_t(c)]) {
          for (int32_t id : pos[size_t(c)])
            if (!neg[size_t(c)].count(id)) sp.ids.push_back(id);
          if (sp.ids.empty()) empty(std::string("no matching ") + kColumns[c].name);
          p.sets.push_back(sp);
          p.pred_cols |= 1u << c;
        } else if (!neg[size_t(c)].empty()) {
          sp.negate = true;
          sp.ids.assign(neg[size_t(c)].begin(), neg[size_t(c)].end());
          p.sets.push_back(sp);
          p.pred_cols |= 1u << c;
        }
      }
    }
    for (auto& n : p.nes) p.pred_cols |= 1u << n.col;
  }
};

bool is_agg(const std::string& n) {
  return n == "count" || n == "sum" || n == "avg" || n == "min" || n == "max" || n == "count_distinct";
}

VType col_vtype(int c) {
  switch (kind_of(c)) {
    case ColKind::TS: return VType::TIME;
    case ColKind::DICT: return VType::STRING;
    case ColKind::F64: return VType::FLOAT;
    case ColKind::I32: return VType::INT;
  }
  return VType::NUL;
}

}  // namespace

Plan compile_plan(const Ast& ast, const Table& t, int64_t now, const QueryOptions& opt) {
  if (ast.table != kTableName) throw QueryError("unknown table '" + ast.table + "' (only 'positions')");
  Builder b(t, now);
  for (auto& c : ast.where) b.where(c);
  b.finish_preds();
  Plan& p = b.p;
  p.explain = ast.explain;
  p.limit = ast.limit;
  p.use_jit = opt.jit;

  // aliases visible to GROUP BY / ORDER BY
  auto resolve_alias = [&](const ExprP& e) -> ExprP {
    if (e->kind == Expr::COLUMN && column_index(e->name) < 0)
      for (auto& s : ast.select)
        if (s.alias == e->name) return s.expr;
    return e;
  };

  bool any_agg = false;
  for (auto& s : ast.select) any_agg |= s.expr->kind == Expr::CALL && is_agg(s.expr->name);
  p.aggregate = any_agg || !ast.group_by.empty();

  auto key_of = [&](const ExprP& e) -> KeySpec {
    if (e->kind == Expr::COLUMN) {
      int c = col_of(e);
      if (kind_of(c) == ColKind::F64) throw QueryError("cannot group by float column " + e->name);
      return {c, 0};
    }
    if (e->kind == Expr::CALL && e->name == "bucket") {
      if (e->args.size() != 2 || col_of(e->args[0]) != C_TS) throw QueryError("usage: bucket(ts, <duration>)");
      Lit d = fold(e->args[1], now);
      if (d.kind != Lit::DURATION || d.i <= 0) throw QueryError("bucket width must be a positive duration");
      return {C_TS, d.i};
    }
    throw QueryError("cannot group by '" + e->text() + "'");
  };
  if (ast.group_by.size() > 3) throw QueryError("at most 3 GROUP BY keys");
  for (auto& g : ast.group_by) {
    p.keys.push_back(key_of(resolve_alias(g)));
    p.out_cols |= 1u << p.keys.back().col;
  }

  auto add_out = [&](const ExprP& e, const std::string& name, bool hidden) -> int {
    OutSpec o{OutSpec::COL, 0, name, VType::NUL, hidden};
    if (e->kind == Expr::CALL && is_agg(e->name)) {
      if (!p.aggregate) throw QueryError("internal: aggregate outside aggregate query");
      AggSpec a{AggFn::COUNT, -1};
      if (e->args.size() != 1) throw QueryError(e->name + "() takes one argument");
      if (e->args[0]->kind == Expr::STAR) {
        if (e->name != "count") throw QueryError("only count(*) accepts *");
        a.fn = AggFn::COUNT_STAR;
      } else {
        a.col = col_of(e->args[0]);
        if (a.col < 0) throw QueryError(e->name + "() needs a column");
        const std::string& f = e->name;
        a.fn = f == "count" ? AggFn::COUNT : f == "sum" ? AggFn::SUM : f == "avg" ? AggFn::AVG
             : f == "min" ? AggFn::MIN : f == "max" ? AggFn::MAX : AggFn::COUNT_DISTINCT;
        bool dict = kind_of(a.col) == ColKind::DICT;
        if (dict && a.fn != AggFn::COUNT && a.fn != AggFn::COUNT_DISTINCT)
          throw QueryError(f + "() is not defined on string column " + kColumns[a.col].name);
        p.out_cols |= 1u << a.col;
      }
      o.kind = OutSpec::AGG;
      o.idx = int(p.aggs.size());
      switch (a.fn) {
        case AggFn::COUNT_STAR: case AggFn::COUNT: case AggFn::COUNT_DISTINCT: o.type = VType::INT; break;
        case AggFn::SUM: case AggFn::AVG: o.type = VType::FLOAT; break;
        default: o.type = col_vtype(a.col);
      }
      p.aggs.push_back(a);
    } else if (p.aggregate) {
      KeySpec k = key_of(e);
      int found = -1;
      for (size_t i = 0; i < p.keys.size(); ++i)
        if (p.keys[i].col == k.col && p.keys[i].bucket_ms == k.bucket_ms) found = int(i);
      if (found < 0) throw QueryError("'" + e->text() + "' must appear in GROUP BY");
      o.kind = OutSpec::KEY;
      o.idx = found;
      o.type = k.bucket_ms ? VType::TIME : col_vtype(k.col);
    } else {
      int c = col_of(e);
      if (c < 0) throw QueryError("cannot select '" + e->text() + "' without GROUP BY");
      o.kind = OutSpec::COL;
      o.idx = c;
      o.type = col_vtype(c);
      p.out_cols |= 1u << c;
    }
    p.outs.push_back(o);
    return int(p.outs.size()) - 1;
  };

  std::vector<std::string> texts;
  for (auto& s : ast.select) {
    add_out(s.expr, s.alias.empty() ? s.expr->text() : s.alias, false);
    texts.push_back(s.expr->text());
  }

  for (auto& o : ast.order_by) {
    int idx = -1;
    if (o.expr->kind == Expr::LITERAL && o.expr->lit.t == VType::INT && !o.expr->duration) {
      idx = int(o.expr->lit.i) - 1;
      if (idx < 0 || size_t(idx) >= ast.select.size()) throw QueryError("ORDER BY position out of range");
    } else {
      std::string txt = o.expr->text();
      for (size_t i = 0; i < p.outs.size() && idx < 0; ++i)
        if (p.outs[i].name == txt || (i < texts.size() && texts[i] == txt)) idx = int(i);
      if (idx < 0) idx = add_out(resolve_alias(o.expr), txt, true);
    }
    p.order.push_back({idx, o.desc});
  }
  return p;
}

std::string Plan::describe(const Table& t) const {
  std::ostringstream o;
  auto dict_list = [&](const SetPred& s) {
    std::string r;
    for (size_t i = 0; i < s.ids.size() && i < 8; ++i) r += (i ? ", '" : "'") + t.dict(s.col).get(s.ids[i]) + "'";
    if (s.ids.size() > 8) r += ", ... (" + std::to_string(s.ids.size()) + " values)";
    return r;
  };
  Snapshot snap = t.snapshot();
  o << "Scan positions: " << snap.blocks().size() << " sealed blocks + " << snap.active.size() << " open buffers\n";
  if (always_empty) o << "  Constant FALSE: " << empty_reason << " (no blocks read)\n";
  for (auto& r : ranges) {
    o << "  Filter " << kColumns[r.col].name << " in [";
    if (kind_of(r.col) == ColKind::TS)
      o << (r.ilo == INT64_MIN ? "-inf" : format_time(r.ilo)) << ", " << (r.ihi == INT64_MAX ? "+inf" : format_time(r.ihi));
    else if (kind_of(r.col) == ColKind::F64)
      o << r.flo << ", " << r.fhi;
    else
      o << (r.ilo <= INT32_MIN + 1 ? std::string("-inf") : std::to_string(r.ilo)) << ", "
        << (r.ihi >= INT32_MAX ? std::string("+inf") : std::to_string(r.ihi));
    o << "]  -> zone-map min/max skip\n";
  }
  for (auto& s : sets) {
    o << "  Filter " << kColumns[s.col].name << (s.negate ? " NOT IN (" : " IN (") << dict_list(s) << ")  -> "
      << (s.col == C_ROUTE ? "partition prune (exact)" : "zone-map + bloom skip") << "\n";
  }
  for (auto& n : nes) o << "  Filter " << kColumns[n.col].name << " != "
                        << (kind_of(n.col) == ColKind::F64 ? std::to_string(n.f) : std::to_string(n.i)) << "\n";
  if (aggregate) {
    o << "Aggregate";
    if (!keys.empty()) {
      o << " by [";
      for (size_t i = 0; i < keys.size(); ++i) {
        o << (i ? ", " : "") << kColumns[keys[i].col].name;
        if (keys[i].bucket_ms) o << "/" << keys[i].bucket_ms / 1000 << "s";
      }
      o << "] (hash, per-thread partials merged)";
    }
    o << "\n";
  }
  std::string cols;
  for (int c = 0; c < kNumCols; ++c)
    if ((pred_cols | out_cols) >> c & 1) cols += std::string(cols.empty() ? "" : ", ") + kColumns[c].name;
  o << "Decode columns: " << (cols.empty() ? "(none)" : cols) << " (lazily, only for blocks that survive skipping)\n";
  if (!order.empty()) {
    o << "Sort by ";
    for (size_t i = 0; i < order.size(); ++i)
      o << (i ? ", " : "") << outs[size_t(order[i].first)].name << (order[i].second ? " DESC" : "");
    o << "\n";
  }
  if (limit >= 0) o << "Limit " << limit << "\n";
  o << "Filter backend: " << (use_jit ? "LLVM JIT (fused kernel)" : std::string("interpreted SIMD kernels (") + simd_isa() + ")");
  return o.str();
}

}  // namespace ghostdb
