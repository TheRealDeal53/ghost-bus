// The page's own search code, outside a browser. `node search.test.js` runs the checks; with arguments it prints the matches.
const fs = require("fs"), path = require("path"), assert = require("assert");
const PUB = path.join(__dirname, "../../deploy/vercel/public/");
const esc = (x) => String(x ?? ""), getJSON = async (u) => JSON.parse(fs.readFileSync(PUB + u, "utf8"));
const load = new Function("esc", "getJSON", "ctx", `let NET = null, here = null; const S = ctx.S;\n${fs.readFileSync(PUB + "search.js", "utf8")}\nreturn { loadNet, options, tokens, notOurs };`);
const ctx = { S: {} }, { loadNet, options, tokens, notOurs } = load(esc, getJSON, ctx), text = (o) => o.html.replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
module.exports.load = () => loadNet().then((net) => ({ net, options, S: ctx.S }));  // for test_helper.py
if (require.main === module) loadNet().then((net) => {
  const first = (q) => options(net, q).find((o) => !o.head), name = (o) => net.stops[net.byId.get(o.to.stop)][1];
  if (process.argv.length > 2) return process.argv.slice(2).forEach((q) => { console.log(`\n## ${q}`); options(net, q).slice(0, 10).forEach((o) => console.log(o.head ? `  -- ${o.head}` : `  ${JSON.stringify(o.to)} ${text(o).slice(0, 110)}`)); });
  const plain = (x) => tokens(x).join(" ");  // a few stops differ only by a hyphen or by Avenue / Ave
  let n = 0, pairs = 0; const ms = [], ok = (c, m) => { assert(c, m); n++; };
  // Enter takes the stop that was typed, never one that is merely close, whatever the order of words
  for (const q of ["7 3rd and pike", "7 pike and 3rd", "7 at 3rd & pike", "route 7 3rd pike", "7 3rd ave pike st"]) { const o = first(q); ok(o.to.route === "7" && /3rd Ave & Pike St/.test(name(o)), `${q} -> ${text(o)}`); }
  // for every bus and every stop it serves, typing "bus + the stop's name" must put a stop of that name first
  for (const [r, dirs] of Object.entries(net.routes)) for (const i of new Set(dirs.flatMap((d) => d[1]))) { const q = `${r} ${net.stops[i][1]}`, t = performance.now(), o = first(q); ms.push(performance.now() - t); pairs++; ok(o && o.to.route === r && plain(name(o)) === plain(net.stops[i][1]), `${q} -> ${o && text(o)}`); }
  // a stop's number finds that stop
  for (const s of net.stops.filter((_, i) => i % 40 === 0)) { const l = options(net, s[0]); ok(l.some((o) => o.to?.stop === s[0]), `#${s[0]}`); }
  // campus names
  for (const q of ["UW", "uw campus", "u dub", "UW Station", "husky stadium", "red square", "the ave", "u district", "uw medical center", "u village", "uw bothell", "airport", "space needle"]) { const l = options(net, q); ok(l[0]?.head?.startsWith("Stops near") && l[1]?.to.stop, `${q} -> ${l[0]?.head}`); }
  for (const [q, r] of [["44 uw", "44"], ["44 UW Station", "44"], ["271 uw", "271"], ["70 u district", "70"], ["7 westlake", "7"]]) if (net.routes[r]) ok(first(q).to.route === r, `${q} -> ${text(first(q))}`);
  // whole questions, typed or dictated; "to somewhere" puts that way first
  for (const [q, r, at, way] of [["when is the next 7 at third and pike", "7", /3rd Ave & Pike St/], ["is the E line at aurora and 85th coming?", "E Line", /Aurora Ave N & N 85th St/], ["7 from 3rd and pike to rainier beach", "7", /./, /Rainier Beach/],
    ["how long until the 44 at 15th and market to uw", "44", /15th Ave NW/, /University/], ["7 from 3rd and pike to judkins park", "7", /./, /Rainier Beach/], ["7 from 3rd and pike to mount baker", "7", /./, /Rainier Beach/], ["next 7 at 3rd and pike toward downtown please", "7", /3rd Ave & Pike St/, /Downtown/]]) {
    const l = options(net, q), o = l.find((x) => !x.head); ok(o?.to.route === r && at.test(name(o)) && (!way || way.test(l[0].head)), `${q} -> ${l[0]?.head} ${o && text(o)}`);
  }
  for (const [q, r] of [["where is the 44", "44"], ["when does my bus 7 come", "7"]]) ok(first(q)?.to.route === r, q);
  ok(/Westlake/.test(options(net, "next bus at westlake")[0]?.head), "next bus at westlake");
  ok(["1 line", "link light rail", "the ferry"].every(notOurs) && !["1", "E Line", "3rd and pike", "linkwood", "training center"].some(notOurs), "what Metro does not run");
  for (const q of ["zzqx", "when is the zzqx coming", "?", "the"]) ok(options(net, q).length === 0, `nonsense matches nothing: ${q}`);
  ms.sort((a, b) => a - b);
  console.log(`${n} search checks passed, ${pairs} of them every bus at every stop it serves; one search takes ${ms[pairs >> 1].toFixed(1)} ms (p95 ${ms[Math.floor(pairs * .95)].toFixed(1)} ms)`);
}).catch((e) => { console.error(e.message); process.exit(1); });
