#include <cctype>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <sstream>

#include "ghostdb/query.h"

namespace ghostdb {

// ------------------------------------------------------------------ values/time
static int64_t days_from_civil(int64_t y, unsigned m, unsigned d) {
  y -= m <= 2;
  const int64_t era = (y >= 0 ? y : y - 399) / 400;
  const unsigned yoe = unsigned(y - era * 400);
  const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
  const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + int64_t(doe) - 719468;
}

bool parse_time(const std::string& s, int64_t* ms) {
  int Y, M, D, h = 0, mi = 0;
  double sec = 0;
  int n = 0;
  if (std::sscanf(s.c_str(), "%4d-%2d-%2d%n", &Y, &M, &D, &n) != 3) return false;
  size_t p = size_t(n);
  if (p < s.size() && (s[p] == 'T' || s[p] == ' ')) {
    int m2 = 0;
    if (std::sscanf(s.c_str() + p + 1, "%2d:%2d%n", &h, &mi, &m2) != 2) return false;
    p += 1 + size_t(m2);
    if (p < s.size() && s[p] == ':') {
      int m3 = 0;
      if (std::sscanf(s.c_str() + p + 1, "%lf%n", &sec, &m3) != 1) return false;
      p += 1 + size_t(m3);
    }
  }
  int64_t off_min = 0;
  if (p < s.size()) {
    if (s[p] == 'Z') {
      p++;
    } else if (s[p] == '+' || s[p] == '-') {
      int oh = 0, om = 0;
      if (std::sscanf(s.c_str() + p + 1, "%2d:%2d", &oh, &om) < 1) return false;
      off_min = (oh * 60 + om) * (s[p] == '-' ? -1 : 1);
      p = s.size();
    }
  }
  if (M < 1 || M > 12 || D < 1 || D > 31) return false;
  int64_t days = days_from_civil(Y, unsigned(M), unsigned(D));
  int64_t total = ((days * 24 + h) * 60 + mi - off_min) * 60;
  *ms = total * 1000 + int64_t(std::llround(sec * 1000));
  return true;
}

std::string format_time(int64_t ms) {
  int64_t secs = ms >= 0 ? ms / 1000 : -((-ms + 999) / 1000);
  int64_t days = secs >= 0 ? secs / 86400 : -((-secs + 86399) / 86400);
  int64_t rem = secs - days * 86400;
  // civil_from_days
  int64_t z = days + 719468;
  int64_t era = (z >= 0 ? z : z - 146096) / 146097;
  unsigned doe = unsigned(z - era * 146097);
  unsigned yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  int64_t y = int64_t(yoe) + era * 400;
  unsigned doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  unsigned mp = (5 * doy + 2) / 153;
  unsigned d = doy - (153 * mp + 2) / 5 + 1;
  unsigned m = mp + (mp < 10 ? 3 : -9);
  y += m <= 2;
  char buf[40];
  std::snprintf(buf, sizeof buf, "%04lld-%02u-%02uT%02lld:%02lld:%02lldZ", (long long)y, m, d,
                (long long)(rem / 3600), (long long)(rem / 60 % 60), (long long)(rem % 60));
  return buf;
}

int64_t now_ms() {
  using namespace std::chrono;
  return duration_cast<milliseconds>(system_clock::now().time_since_epoch()).count();
}

std::string Value::to_string() const {
  char buf[64];
  switch (t) {
    case VType::NUL: return "NULL";
    case VType::INT: return std::to_string(i);
    case VType::FLOAT: std::snprintf(buf, sizeof buf, "%.6g", f); return buf;
    case VType::STRING: return s;
    case VType::TIME: return format_time(i);
  }
  return "";
}

std::string Expr::text() const {
  switch (kind) {
    case COLUMN: return name;
    case STAR: return "*";
    case LITERAL:
      if (duration) return std::to_string(lit.i) + "ms";
      return lit.t == VType::STRING ? "'" + lit.s + "'" : lit.to_string();
    case BINARY: return args[0]->text() + " " + op + " " + args[1]->text();
    case CALL: {
      std::string s = name + "(";
      for (size_t i = 0; i < args.size(); ++i) s += (i ? ", " : "") + args[i]->text();
      return s + ")";
    }
  }
  return "";
}

// ------------------------------------------------------------------ lexer
namespace {

struct Tok {
  enum Kind { END, IDENT, NUMBER, STRING, DURATION, SYM } kind;
  std::string text;  // IDENT lower-cased; SYM symbol
  double num = 0;
  bool is_int = false;
  int64_t dur_ms = 0;
  size_t pos = 0;
};

std::vector<Tok> lex(const std::string& s) {
  std::vector<Tok> out;
  size_t i = 0;
  auto err = [&](const std::string& m) { throw QueryError(m + " at offset " + std::to_string(i)); };
  while (i < s.size()) {
    char c = s[i];
    if (std::isspace(uint8_t(c))) { ++i; continue; }
    if (c == '-' && i + 1 < s.size() && s[i + 1] == '-') {  // comment
      while (i < s.size() && s[i] != '\n') ++i;
      continue;
    }
    Tok t;
    t.pos = i;
    if (std::isalpha(uint8_t(c)) || c == '_') {
      size_t j = i;
      while (j < s.size() && (std::isalnum(uint8_t(s[j])) || s[j] == '_')) ++j;
      t.kind = Tok::IDENT;
      for (size_t k = i; k < j; ++k) t.text += char(std::tolower(uint8_t(s[k])));
      i = j;
    } else if (std::isdigit(uint8_t(c)) || (c == '.' && i + 1 < s.size() && std::isdigit(uint8_t(s[i + 1])))) {
      size_t j = i;
      bool frac = false;
      while (j < s.size() && (std::isdigit(uint8_t(s[j])) || s[j] == '.')) { frac |= s[j] == '.'; ++j; }
      if (j < s.size() && (s[j] == 'e' || s[j] == 'E') && j + 1 < s.size() &&
          (std::isdigit(uint8_t(s[j + 1])) || s[j + 1] == '-' || s[j + 1] == '+')) {
        frac = true;
        j += 2;
        while (j < s.size() && std::isdigit(uint8_t(s[j]))) ++j;
      }
      double v = std::stod(s.substr(i, j - i));
      // duration suffix?
      size_t k = j;
      while (k < s.size() && std::isalpha(uint8_t(s[k]))) ++k;
      std::string unit = s.substr(j, k - j);
      if (!unit.empty()) {
        int64_t mul = 0;
        if (unit == "ms") mul = 1;
        else if (unit == "s") mul = 1000;
        else if (unit == "m" || unit == "min") mul = 60000;
        else if (unit == "h") mul = 3600000;
        else if (unit == "d") mul = 86400000;
        else err("unknown duration unit '" + unit + "'");
        t.kind = Tok::DURATION;
        t.dur_ms = int64_t(std::llround(v * double(mul)));
        j = k;
      } else {
        t.kind = Tok::NUMBER;
        t.num = v;
        t.is_int = !frac;
      }
      t.text = s.substr(i, j - i);
      i = j;
    } else if (c == '\'') {
      size_t j = i + 1;
      std::string v;
      for (;;) {
        if (j >= s.size()) err("unterminated string");
        if (s[j] == '\'') {
          if (j + 1 < s.size() && s[j + 1] == '\'') { v += '\''; j += 2; continue; }
          break;
        }
        v += s[j++];
      }
      t.kind = Tok::STRING;
      t.text = v;
      i = j + 1;
    } else {
      static const char* two[] = {"<=", ">=", "!=", "<>"};
      t.kind = Tok::SYM;
      bool matched = false;
      for (auto* op : two)
        if (s.compare(i, 2, op) == 0) { t.text = op; i += 2; matched = true; break; }
      if (!matched) {
        if (std::string("(),*=<>+-;").find(c) == std::string::npos) err(std::string("unexpected character '") + c + "'");
        t.text = std::string(1, c);
        ++i;
      }
    }
    out.push_back(t);
  }
  Tok e;
  e.kind = Tok::END;
  e.pos = s.size();
  out.push_back(e);
  return out;
}

// ------------------------------------------------------------------ parser
class Parser {
 public:
  explicit Parser(const std::string& s) : toks_(lex(s)) {}

  Ast parse() {
    Ast a;
    if (kw("explain")) a.explain = true;
    expect_kw("select");
    if (sym("*")) {
      for (int c = 0; c < kNumCols; ++c) {
        auto e = std::make_shared<Expr>();
        e->kind = Expr::COLUMN;
        e->name = kColumns[c].name;
        a.select.push_back({e, ""});
      }
    } else {
      do {
        SelectItem it;
        it.expr = expr();
        if (kw("as")) it.alias = ident();
        a.select.push_back(it);
      } while (sym(","));
    }
    expect_kw("from");
    a.table = ident();
    if (kw("where")) {
      do a.where.push_back(cond());
      while (kw("and"));
    }
    if (kw("group")) {
      expect_kw("by");
      do a.group_by.push_back(expr());
      while (sym(","));
    }
    if (kw("order")) {
      expect_kw("by");
      do {
        OrderItem o;
        o.expr = expr();
        if (kw("desc")) o.desc = true;
        else kw("asc");
        a.order_by.push_back(o);
      } while (sym(","));
    }
    if (kw("limit")) {
      const Tok& t = next();
      if (t.kind != Tok::NUMBER || !t.is_int || t.num < 0) fail("LIMIT expects a non-negative integer", t);
      a.limit = int64_t(t.num);
    }
    sym(";");
    if (peek().kind != Tok::END) fail("unexpected '" + peek().text + "'", peek());
    return a;
  }

 private:
  const Tok& peek() const { return toks_[p_]; }
  const Tok& next() { return toks_[p_ < toks_.size() - 1 ? p_++ : p_]; }
  [[noreturn]] void fail(const std::string& m, const Tok& t) {
    throw QueryError(m + " (at offset " + std::to_string(t.pos) + ")");
  }
  bool kw(const char* k) {
    if (peek().kind == Tok::IDENT && peek().text == k) { ++p_; return true; }
    return false;
  }
  void expect_kw(const char* k) {
    if (!kw(k)) fail(std::string("expected ") + k, peek());
  }
  bool sym(const char* s) {
    if (peek().kind == Tok::SYM && peek().text == s) { ++p_; return true; }
    return false;
  }
  void expect_sym(const char* s) {
    if (!sym(s)) fail(std::string("expected '") + s + "'", peek());
  }
  std::string ident() {
    const Tok& t = next();
    if (t.kind != Tok::IDENT) fail("expected identifier", t);
    return t.text;
  }

  Cond cond() {
    Cond c;
    c.lhs = expr();
    bool neg = kw("not");
    if (kw("between")) {
      c.kind = Cond::BETWEEN;
      c.negate = neg;
      c.rhs.push_back(expr());
      expect_kw("and");
      c.rhs.push_back(expr());
      return c;
    }
    if (kw("in")) {
      c.kind = Cond::IN;
      c.negate = neg;
      expect_sym("(");
      do c.rhs.push_back(expr());
      while (sym(","));
      expect_sym(")");
      return c;
    }
    if (neg) fail("expected BETWEEN or IN after NOT", peek());
    const Tok& t = next();
    static const char* ops[] = {"=", "!=", "<>", "<", "<=", ">", ">="};
    bool ok = false;
    for (auto* o : ops) ok |= t.kind == Tok::SYM && t.text == o;
    if (!ok) fail("expected comparison operator", t);
    c.kind = Cond::CMP;
    c.op = t.text == "<>" ? "!=" : t.text;
    c.rhs.push_back(expr());
    return c;
  }

  ExprP expr() {
    ExprP l = primary();
    while (peek().kind == Tok::SYM && (peek().text == "+" || peek().text == "-")) {
      auto b = std::make_shared<Expr>();
      b->kind = Expr::BINARY;
      b->op = next().text[0];
      b->args = {l, primary()};
      l = b;
    }
    return l;
  }

  ExprP primary() {
    const Tok& t = next();
    auto e = std::make_shared<Expr>();
    switch (t.kind) {
      case Tok::NUMBER:
        e->kind = Expr::LITERAL;
        e->lit = t.is_int ? Value::integer(int64_t(t.num)) : Value::real(t.num);
        return e;
      case Tok::DURATION:
        e->kind = Expr::LITERAL;
        e->duration = true;
        e->lit = Value::integer(t.dur_ms);
        return e;
      case Tok::STRING:
        e->kind = Expr::LITERAL;
        e->lit = Value::str(t.text);
        return e;
      case Tok::SYM:
        if (t.text == "(") {
          ExprP in = expr();
          expect_sym(")");
          return in;
        }
        if (t.text == "*") { e->kind = Expr::STAR; return e; }
        if (t.text == "-") {
          ExprP in = primary();
          if (in->kind != Expr::LITERAL || (in->lit.t != VType::INT && in->lit.t != VType::FLOAT))
            fail("unary minus needs a number", t);
          in->lit.i = -in->lit.i;
          in->lit.f = -in->lit.f;
          return in;
        }
        fail("unexpected '" + t.text + "'", t);
      case Tok::IDENT:
        if (sym("(")) {
          e->kind = Expr::CALL;
          e->name = t.text;
          if (!sym(")")) {
            do e->args.push_back(expr());
            while (sym(","));
            expect_sym(")");
          }
          return e;
        }
        e->kind = Expr::COLUMN;
        e->name = t.text;
        return e;
      case Tok::END:
        fail("unexpected end of query", t);
    }
    fail("bad expression", t);
  }

  std::vector<Tok> toks_;
  size_t p_ = 0;
};

}  // namespace

Ast parse_sql(const std::string& sql) { return Parser(sql).parse(); }

}  // namespace ghostdb
