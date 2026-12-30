/* How it works: the measured results, one route's accuracy, and queries on the archive. Every number comes from results.json. */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n) => (n == null ? "–" : n.toLocaleString());
const LIVE_ROUTES = "https://raw.githubusercontent.com/TheRealDeal53/ghost-bus/metrics/routes.json";
const date = (d) => new Date(`${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6)}T12:00`).toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" });
async function getJSON(url, opts) { const r = await fetch(url, opts), d = await r.json().catch(() => ({})); if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Something went wrong. Try again in a moment."); return d; }

function proof(r) {
  const f = r.forecast.at_10_min, v = r.forecast.rider_view, g = r.ghost_check, a = r.alerts, again = Object.entries(r.forecast.prospective).pop();
  $("tested").textContent = `Measured on ${date(r.forecast.test_day)}, a day the model had never seen, about 10 minutes before each bus came.`;
  $("proof").innerHTML = [
    [`${f.improvement_pct}% less error`, "than the official arrival time.", `${f.official_mae_min} min down to ${f.ours_mae_min} min on average, over ${fmt(f.trips)} trips. 95% interval: ${f.improvement_ci.join(" to ")}%.${again ? ` The model now on this site, tested on ${date(again[0])}, gave ${again[1].improvement_pct}%.` : ""}`],
    [`${v.official.bus_came_2min_before_eta_pct}% → ${v.ours.bus_came_2min_before_eta_pct}%`, "chance the bus comes 2+ minutes before the time shown.", "That is the mistake that makes you miss it."],
    [`${g.right.right} of ${g.right.of}`, "trips it called missing never had a bus on GPS.", `It found ${g.caught.pct}% of the ${g.missing} missing buses in ${g.days} days, ${g.before_due.pct}% before they were due. Our old rule found none that early. Each day was judged by a model that never saw it; the true rate could be ${g.right.ci_by_run.join(" to ")}%.`],
    [`${a.right.pct}%`, "of phone alerts were right.", `From replaying ${fmt(a.outcome_known)} pretend commutes, not real riders. When a bus was fine, it stayed quiet ${a.quiet_when_fine.pct}% of the time.`],
  ].map(([n, p, s]) => `<div><b>${esc(n)}</b><p>${esc(p)}</p><small>${esc(s)}</small></div>`).join("");
  const h = r.forecast.by_horizon, top = Math.max(...h.map((x) => x.official_mae_min)), bar = (x, c, name) => `<div title="${name}: ${x.toFixed(2)} min"><i style="width:${(x / top * 78).toFixed(1)}%;background:var(${c})"></i>${x.toFixed(2)}<span class="sr">minutes, ${name}</span></div>`;
  $("bars").innerHTML = h.map((x) => `<span>${x.from}–${x.to} min away</span><div>${bar(x.official_mae_min, "--s2", "official")}${bar(x.ours_mae_min, "--s1", "Ghost Bus")}</div>`).join("");
}

let R = null, LIVE = { routes: {} }, sortBy = "trips";
const byName = (a, b) => a.localeCompare(b, "en", { numeric: true });
function routes(r) {
  R = r.routes; const list = [...R.routes].map((x) => x.route).sort(byName), asked = new URLSearchParams(location.search).get("route") || "";
  $("routesub").textContent = `Ghost Bus was measurably better than the official time on ${R.better} of ${R.routes_listed} routes, and measurably worse on ${R.worse || "none"}. ${R.routes_with_too_few_trips} more had too few buses that day to score.`;
  const known = list.find((x) => x.toLowerCase() === asked.toLowerCase()); if (asked && !known) list.push(asked);
  $("route").innerHTML = list.map((x) => `<option>${esc(x)}</option>`).join(""); $("route").value = known || asked || "44"; if ($("route").selectedIndex < 0) $("route").selectedIndex = 0;
  $("route").onchange = () => { history.replaceState(null, "", `/about?route=${encodeURIComponent($("route").value)}#accuracy`); report(); };
  report(); table(); if (asked) $("accuracy").scrollIntoView();
}
function report() {
  const name = $("route").value, x = R.routes.find((v) => v.route === name), l = LIVE.routes[name], sure = x && (x.ci[0] > 0 || x.ci[1] < 0);
  $("report").innerHTML = !x ? `<p>Fewer than ${R.min_trips} buses on this route could be scored that day, which is too few to publish a number.</p>` : `<p>Ghost Bus was off by <b>${x.ours.toFixed(1)} min</b> on average. The official time was off by <b>${x.official.toFixed(1)} min</b>.${sure ? "" : " That difference is too small to be sure of."}</p>
    <p>${x.in_range_pct}% of its buses came inside the predicted range (the goal is 80%). ${x.late5_pct}% ran 5+ minutes late.</p><p><small>${x.trips} buses scored.${l && l.n >= 20 ? ` Live so far: ${(l.ours_s / l.n / 60).toFixed(2)} min against ${(l.official_s / l.n / 60).toFixed(2)} min, over ${fmt(l.n)} predictions.` : ""}</small></p>`;
}
function table() {
  const by = { trips: (a, b) => b.trips - a.trips, off: (a, b) => b.ours - a.ours, better: (a, b) => b.better_pct - a.better_pct }[sortBy];
  $("table").innerHTML = `<table><thead><tr><th>Route</th><th class="num">Buses</th><th class="num">Official, min off</th><th class="num">Ghost Bus, min off</th></tr></thead><tbody>${[...R.routes].sort(by).map((x) => `<tr><td><b>${esc(x.route)}</b></td><td class="num">${x.trips}</td><td class="num">${x.official.toFixed(2)}</td><td class="num"><b>${x.ours.toFixed(2)}</b></td></tr>`).join("")}</tbody></table>`;
}
document.querySelectorAll("[data-sort]").forEach((b) => (b.onclick = () => { sortBy = b.dataset.sort; document.querySelectorAll("[data-sort]").forEach((x) => x.setAttribute("aria-pressed", String(x === b))); table(); }));

const EXAMPLES = [["Most delayed routes", "SELECT route, count(*), avg(delay) FROM positions WHERE delay > 5m GROUP BY route ORDER BY avg(delay) DESC LIMIT 10"],
  ["Delay through the day", "SELECT bucket(ts, 30m) AS t, count(*), avg(delay) FROM positions GROUP BY t ORDER BY t"],
  ["Buses per route", "SELECT route, count_distinct(vehicle) FROM positions GROUP BY route ORDER BY count_distinct(vehicle) DESC LIMIT 10"],
  ["Show the plan", "EXPLAIN SELECT count(*) FROM positions WHERE delay > 10m AND route = '100001'"]];
let NAMES = {};
const cell = (c, v) => v == null ? "" : c === "route" && NAMES[v] ? esc(NAMES[v]) : c === "t" || c === "ts" ? esc(new Date(v).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })) : typeof v === "number" && /delay/.test(c) && !/count/.test(c) ? `${(v / 60).toFixed(1)} min` : typeof v === "number" ? (Number.isInteger(v) ? v.toLocaleString() : v.toFixed(2)) : esc(v);
async function runQuery() {
  $("qout").innerHTML = '<p class="qstats">Running…</p>';
  try {
    const d = await getJSON("/api/query", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ sql: $("sql").value }) });
    if (d.plan) { $("qout").innerHTML = `<pre class="plan">${esc(d.plan)}</pre>`; return; }
    const s = d.stats;
    $("qout").innerHTML = `<p class="qstats"><b>${s.exec_ms.toFixed(2)} ms</b> in the engine · read ${fmt(s.rows_scanned)} rows · skipped ${s.blocks_skipped} of ${s.blocks_total} blocks</p><div class="scroll"><table><thead><tr>${d.columns.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${d.rows.map((r) => `<tr>${r.map((v, i) => `<td class="num">${cell(d.columns[i], v)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  } catch (e) { $("qout").innerHTML = `<p class="err">${esc(e.message)}</p>`; }
}
$("examples").innerHTML = EXAMPLES.map((e, i) => `<button class="btn" type="button" data-i="${i}">${esc(e[0])}</button>`).join(""); $("sql").value = EXAMPLES[0][1];
$("examples").onclick = (e) => { const b = e.target.closest("button"); if (b) { $("sql").value = EXAMPLES[b.dataset.i][1]; runQuery(); } };
$("run").onclick = runQuery; $("sql").onkeydown = (e) => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") runQuery(); };

$("copy").onclick = async () => { try { await navigator.clipboard.writeText($("mcp").textContent); $("copy").textContent = "Copied"; } catch { getSelection().selectAllChildren($("mcp")); $("copy").textContent = "Selected"; } setTimeout(() => { $("copy").textContent = "Copy"; }, 2000); };
getJSON("/results.json").then((r) => {
  proof(r); routes(r); const b = r.benchmark, l = r.riders;
  $("loadsub").textContent = `We tested it with ${fmt(l.riders)} pretend riders at once, all on one copy of the server, running on a laptop. 95% of requests were answered within ${Math.ceil(l.p95_ms)} ms.`;
  $("dbsub").textContent = `GhostDB answers ${b.queries.length} transit queries ${Math.round(b.geomean_p95_speedup)}× faster than indexed PostgreSQL at the 95th percentile (${Math.round(b.geomean_p95_without_block_sums)}× without the one query it answers from stored totals) and ${b.geomean_p95_vs_duckdb.toFixed(1)}× faster than DuckDB, with identical answers. ${b.rows / 1e6} million positions take ${b.ghostdb_gb} GB instead of ${b.postgres_gb} GB.`;
  const h = r.assistant; if (h) $("helped").textContent = `We put ${fmt(h.after.n)} questions with known answers to a small free model. With these tools it got ${Math.round(h.after.pct)}% right and ${h.after.made_up ? `made up a number ${h.after.made_up === 1 ? "once" : `${h.after.made_up} times`}` : "never made up a number"}; with our first version, it got ${Math.round(h.before.pct)}% right.`;
}).catch((e) => { $("proof").innerHTML = `<p class="err">${esc(e.message)}</p>`; });
getJSON("/api/archive").then((a) => { NAMES = a.routes; $("arch").textContent = `${fmt(a.rows)} real bus positions`; }).catch(() => {});
fetch(LIVE_ROUTES).then((r) => (r.ok ? r.json() : null)).then((l) => { if (l) { LIVE = l; if (R) report(); } }).catch(() => {});
