const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n, d = 0) => n == null ? "–" : Number(n).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: d });
const METRICS = "https://raw.githubusercontent.com/TheRealDeal53/ghost-bus/metrics/", HISTORY = `${METRICS}history.jsonl`;
const when = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric" });
const table = (h, rows) => `<table><thead><tr>${h.map((x, i) => `<th${i ? ' class="num"' : ""}>${esc(x)}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((x, i) => `<td${i ? ' class="num"' : ""}>${x}</td>`).join("")}</tr>`).join("")}</tbody></table>`;

/* Line chart: series = [{name, key, color}], one y axis, crosshair + tooltip, legend for 2+ series. */
function chart(el, rows, series, { unit = "", digits = 0, ref = null, zero = true } = {}) {
  rows = rows.filter((r) => series.every((s) => s.get(r) != null));
  if (!rows.length) { el.innerHTML = '<p class="empty">No measurements yet.</p>'; return; }
  const W = 480, H = 200, L = 40, R = 12, T = 10, B = 26, vals = rows.flatMap((r) => series.map((s) => s.get(r))).concat(ref ?? []);
  let lo = zero ? 0 : Math.min(...vals), hi = Math.max(...vals);
  if (!zero) { lo = Math.max(0, lo - (hi - lo || 10) * .3); }
  const raw = (hi - lo || 1) / 4, mag = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 2.5, 5, 10].find((m) => m * mag >= raw) * mag;
  lo = Math.floor(lo / step) * step; hi = Math.ceil(hi * 1.02 / step) * step;
  const t0 = rows[0].t, t1 = rows.at(-1).t, x = (t) => t1 === t0 ? (L + W - R) / 2 : L + (t - t0) / (t1 - t0) * (W - L - R), y = (v) => T + (hi - v) / (hi - lo) * (H - T - B);
  const ticks = []; for (let v = lo; v <= hi + step / 2; v += step) ticks.push(v);
  const td = step < 1 ? (step < .1 ? 2 : 1) : 0;
  el.innerHTML = `${series.length > 1 ? `<div class="key">${series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.name)}</span>`).join("")}</div>` : ""}
  <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(series.map((s) => s.name).join(" and "))} over time">
    ${ticks.map((v) => `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end" font-size="12" fill="var(--muted)">${v.toFixed(td)}</text>`).join("")}
    ${ref != null ? `<line x1="${L}" x2="${W - R}" y1="${y(ref)}" y2="${y(ref)}" stroke="var(--muted)" stroke-dasharray="4 4"/>` : ""}
    <text x="${L}" y="${H - 6}" font-size="12" fill="var(--muted)">${rows.length > 1 ? when(t0) : ""}</text><text x="${rows.length > 1 ? W - R : (L + W - R) / 2}" y="${H - 6}" text-anchor="${rows.length > 1 ? "end" : "middle"}" font-size="12" fill="var(--muted)">${when(t1)}</text>
    ${series.map((s) => `<polyline fill="none" stroke="${s.color}" stroke-width="2" stroke-linejoin="round" points="${rows.map((r) => `${x(r.t)},${y(s.get(r))}`).join(" ")}"/>${rows.length < 40 ? rows.map((r) => `<circle cx="${x(r.t)}" cy="${y(s.get(r))}" r="4" fill="${s.color}" stroke="var(--surface)" stroke-width="2"/>`).join("") : ""}`).join("")}
    <line class="x" y1="${T}" y2="${H - B}" stroke="var(--muted)" opacity="0"/></svg><div class="tip"></div>`;
  const svg = el.querySelector("svg"), tip = el.querySelector(".tip"), cur = el.querySelector(".x");
  svg.addEventListener("pointermove", (e) => {
    const b = svg.getBoundingClientRect(), px = (e.clientX - b.left) / b.width * W, r = rows.reduce((a, c) => Math.abs(x(c.t) - px) < Math.abs(x(a.t) - px) ? c : a);
    cur.setAttribute("x1", x(r.t)); cur.setAttribute("x2", x(r.t)); cur.setAttribute("opacity", .6);
    tip.innerHTML = `${when(r.t)}<br>${series.map((s) => `${esc(s.name)}: <b>${fmt(s.get(r), digits)}${unit}</b>`).join("<br>")}`;
    const left = x(r.t) / W * b.width; tip.style.left = `${left > b.width / 2 ? left - tip.offsetWidth - 10 : left + 10}px`; tip.style.top = `${svg.offsetTop + 8}px`; tip.style.opacity = 1;
  });
  svg.addEventListener("pointerleave", () => { tip.style.opacity = 0; cur.setAttribute("opacity", 0); });
}

async function live() {
  try {
    const t = performance.now(), r = await fetch("/api/health"), d = await r.json(), ms = performance.now() - t, c = d.checks;
    $("state").innerHTML = `<span class="dot ${d.ok ? "live" : "stale"}"></span><span>${d.ok ? "All systems working" : "Degraded: " + esc(Object.keys(c).filter((k) => !c[k].ok).join(", "))}</span>`;
    const n = d.instance.totals, rep = n.ghostbus_position_reports_total;
    $("now").innerHTML = [[c.feed.age_s == null ? "–" : `${c.feed.age_s} s`, "age of the agency's feed"], [d.refresh_ms == null ? "–" : `${fmt(d.refresh_ms)} ms`, `to refresh: ${c.refresh ? `${fmt(c.refresh.fetch_ms)} ms waiting for the agency, ${fmt(c.refresh.process_ms)} ms of work` : "both feeds"}`],
      [`${fmt(ms)} ms`, "this check, from your browser"], [c.schedule ? `${fmt(c.schedule.unmatched_trips_pct, 1)}%` : "–", "trips missing from the schedule"]].map(([a, b]) => `<div class="stat"><div class="n">${a}</div><div class="l">${b}</div></div>`).join("");
    $("inst").innerHTML = table(["", "Value"], [["Instance", `${esc(d.instance.id)}, up ${fmt(d.instance.uptime_s / 60, 1)} min`], ["Version", esc(d.version)], ["Model", `exported ${esc(d.model.exported)}, ${d.model.trees} trees, ${d.model.features} features`],
      ["Trips seen with a bus today", `${fmt(d.memory.trips_seen_today)}${d.memory.shared ? ", shared between instances" : ""}`], ["Requests handled", fmt(Object.values(d.instance.requests).reduce((a, b) => a + b, 0))], ["Feed refreshes", fmt(n.ghostbus_feed_refresh_total ?? 0)], ["Feed fetch errors", fmt(n.ghostbus_feed_fetch_errors_total ?? 0)],
      ["Times the last good data was used instead", fmt(n.ghostbus_feed_fallback_total ?? 0)], ["Repeated GPS reports", rep ? `${fmt(100 * n.ghostbus_position_duplicates_total / rep, 1)}% of ${fmt(rep)}` : "–"], ["Arrivals predicted", fmt(n.ghostbus_predictions_total ?? 0)]]);
  } catch { $("state").innerHTML = '<span class="dot stale"></span><span>Not responding</span>'; }
}
async function errors() {
  try {
    const d = (await (await fetch("/api/errors")).json()).days, rows = Object.values(d).flatMap((x) => x.server).sort((a, b) => b.last - a.last), n = Object.values(d).reduce((a, x) => a + x.browser, 0);
    $("errs").innerHTML = (rows.length ? table(["What", "Where", "Times", "Last"], rows.map((r) => [esc(r.kind), esc(r.where), fmt(r.n), when(r.last)])) : '<p class="empty">No server errors today or yesterday.</p>') + `<p class="empty">${n ? `${fmt(n)} on riders' devices.` : "None on riders' devices."}</p>`;
  } catch { $("errs").innerHTML = '<p class="empty">Could not load the list.</p>'; }
}
async function history() {
  let rows = [], W = null; try { const r = await fetch("/api/commute/stats"), d = await r.json(); if (d.watched != null) W = d; } catch { /* shown as – */ }
  try { const r = await fetch(HISTORY); if (r.ok) rows = (await r.text()).trim().split("\n").map((l) => JSON.parse(l)); } catch { /* shown as no measurements */ }
  const S = "var(--s1)", O = "var(--s2)", scored = rows.filter((r) => r.scored >= 20), n = scored.reduce((a, r) => a + r.scored, 0);
  if (n) {
    const w = (k) => scored.reduce((a, r) => a + r[k] * r.scored, 0) / n, a = w("official_mae_min"), b = w("ours_mae_min");
    const days = Math.max(1, Math.ceil((rows.at(-1).t - rows[0].t) / 86400)), sum = (f) => rows.reduce((t, r) => t + (f(r) || 0), 0), last = rows.at(-1), tot = (o) => Object.values(o || {}).reduce((x, y) => x + y, 0);
    $("mon").textContent = `So far ${fmt(n)} live predictions over ${days} ${days === 1 ? "day" : "days"}: ${b.toFixed(2)} min average error, against ${a.toFixed(2)} for the official feed.`;
    const sent = sum((r) => tot(r.alerts?.sent)), right = sum((r) => tot(r.alerts?.right)), g = sum((r) => r.ghosts?.watched), gn = sum((r) => r.ghosts?.no_bus_came), un = Object.entries(last.unresolved_why || {}).map(([k, v]) => `${v} ${({ "bus lost its GPS": "lost their GPS", "bus stopped reporting on the trip before the stop": "stopped reporting before the stop" })[k] || k}`).join(", ");
    $("extra").innerHTML = table(["Live so far", ""], [["Commute alerts that were right", sent ? `${right} of ${sent}, for ${fmt(sum((r) => r.alerts?.known))} imaginary commuters` : "none sent yet"], ["Likely ghosts where no bus came while we watched", g ? `${gn} of ${g}` : "none seen yet"],
      ["Predictions without a known arrival, last run", `${fmt(last.unresolved_pct, 1)}%${un ? ` (${esc(un)})` : ""}`], ["Commutes people are watching", W ? `${fmt(W.watched)}${W.watched_7_days ? `, ${fmt(W.watched_7_days)} for over a week` : ""}` : "–"], ["Alerts sent in the last 7 days", W ? fmt(Object.values(W.alerts).reduce((t, x) => t + Object.entries(x).reduce((y, [k, v]) => y + (k === "failed" || k === "gone" ? 0 : v), 0), 0)) : "–"]].map(([x, y]) => [esc(x), `<span style="white-space:normal">${y}</span>`]));
  }
  chart($("c-mae"), scored, [{ name: "Ghost Bus", color: S, get: (r) => r.ours_mae_min }, { name: "Official feed", color: O, get: (r) => r.official_mae_min }], { unit: " min", digits: 2 });
  chart($("c-cov"), scored, [{ name: "Inside the range", color: S, get: (r) => r.range_coverage_pct }], { unit: "%", digits: 1, ref: 80 });
  chart($("c-lat"), rows, [{ name: "Median", color: S, get: (r) => r.origin_ms?.p50 }, { name: "95th percentile", color: O, get: (r) => r.origin_ms?.p95 }], { unit: " ms" });
  chart($("c-age"), rows, [{ name: "95th percentile age", color: S, get: (r) => r.feed_age_s?.p95 }], { unit: " s" });
  $("tbl").innerHTML = rows.length ? table(["Run", "Scored", "Ours (min)", "Official (min)", "In range", "p50 / p95 / p99 ms", "Feed age p95", "Repeated reports", "Errors"], [...rows].reverse().slice(0, 60).map((r) =>
    [when(r.t), `${fmt(r.scored)} of ${fmt(r.predictions)}`, fmt(r.ours_mae_min, 2), fmt(r.official_mae_min, 2), r.range_coverage_pct == null ? "–" : `${fmt(r.range_coverage_pct, 1)}%`, `${fmt(r.origin_ms.p50)} / ${fmt(r.origin_ms.p95)} / ${fmt(r.origin_ms.p99)}`, `${fmt(r.feed_age_s.p95)} s`, `${fmt(r.duplicate_pct, 1)}%`, `${r.errors} of ${r.requests}`])) : '<p class="empty">No measurements yet.</p>';
}
async function model() {  // what python/ghostbus/drift.py and refresh.py made of the live checks
  let s; try { const r = await fetch(`${METRICS}state.json`); if (!r.ok) return; s = await r.json(); } catch { return; }
  let last = null; try { const r = await fetch(`${METRICS}retrains.jsonl`); if (r.ok) last = JSON.parse((await r.text()).trim().split("\n").at(-1)); } catch { /* never retrained */ }
  $("holding").textContent = `${s.drift ? `No. Since ${when(s.since)} it has done worse than in its exam, so a new one is being trained.` : s.checks ? "Yes." : "Too early to say: this model has just gone live."} Every 3 hours the model's error is compared with the official feed's on the same buses. Shortfalls add up, and at ${s.alarm_at} a retrain starts. Now: ${s.shortfall}, after ${fmt(s.checks)} ${s.checks === 1 ? "check" : "checks"}.${last ? ` Last retrain, ${when(last.at)}: ${last.keep_new ? `the new model was ${last.better_pct}% better and replaces the old one` : last.better_ci ? "the new model was not clearly better, so the old one stayed" : `not enough recordings yet (${last.recordings})`}.` : ""}`;
  const all = Object.assign({}, ...Object.values(s.where)), rows = [["Morning", "6 to 10 AM"], ["Midday", "10 AM to 3 PM"], ["Afternoon", "3 to 8 PM"], ["Night", "8 PM to 6 AM"], ["Monday to Friday"], ["Weekend"], ["Dry"], ["Rain or snow"]].filter(([k]) => all[k]);
  $("where").innerHTML = table(["When", "Predictions", "Official (min)", "Ghost Bus (min)", "Better by", "In range"], rows.map(([k, note]) => { const v = all[k];
    return [`${k}${note ? ` <span class="muted">${note}</span>` : ""}`, fmt(v.predictions), fmt(v.official_mae_min, 2), fmt(v.ours_mae_min, 2), `${fmt(v.better_pct, 1)}%`, `${fmt(v.in_range_pct, 1)}%`]; }));
  $("weak").textContent = s.weak_routes.length ? `No better than the official time in the last 4 weeks: ${s.weak_routes.map((r) => r.route).join(", ")}.` : "No line with enough checks did worse than the official time in the last 4 weeks.";
  const r = s.riders, part = (x) => `${x.right} of ${x.of}`;
  if (r.reports) $("riders").textContent = `${fmt(r.reports)} ${r.reports === 1 ? "report" : "reports"} about ${fmt(r.trips)} ${r.trips === 1 ? "bus" : "buses"}. When we said "probably not coming", ${part(r.we_said_no)} really did not come. When we said "yes", ${part(r.we_said_yes)} came. Of the buses never seen on GPS, ${part(r.never_on_gps_and_did_not_come)} did not come.`;
}
async function measured() {
  try {
    const r = await (await fetch("/results.json")).json(), f = r.forecast;
    $("offl").textContent = `Offline test on a day the model never saw (${fmt(f.at_10_min.trips)} trips). Average error in minutes.`;
    $("hor").innerHTML = table(["Minutes ahead", "Official", "Ghost Bus", "Better by"], f.by_horizon.map((h) => [`${h.from}–${h.to}`, fmt(h.official_mae_min, 2), fmt(h.ours_mae_min, 2), `${fmt(100 * (1 - h.ours_mae_min / h.official_mae_min), 1)}%`]));
    const L = r.load; $("loadsub").textContent = L ? L.note : "";
    $("load").innerHTML = L ? table(["Scenario", "Offered / s", "Achieved / s", "p50 ms", "p95 ms", "p99 ms", "Errors"], L.rows.map((x) => [esc(x.name), fmt(x.offered), fmt(x.achieved), fmt(x.p50, 1), fmt(x.p95, 1), fmt(x.p99, 1), `${fmt(x.error_pct, 2)}%`])) : '<p class="empty">Not measured yet.</p>';
    const b = r.benchmark, duck = b.queries[0].duckdb_p95_ms != null;
    $("dbsub").textContent = `${fmt(b.rows / 1e6)} million positions take ${fmt(b.ghostdb_gb, 2)} GB in GhostDB (${fmt(b.bytes_per_row, 1)} bytes each) and ${fmt(b.postgres_gb, 2)} GB in PostgreSQL with its indexes. 95th-percentile time per query over ${b.runs} runs, in ms.`;
    $("dbq").innerHTML = table(["Query", "GhostDB", "PostgreSQL", ...(duck ? ["DuckDB"] : []), "vs PostgreSQL", "Blocks skipped"], b.queries.map((q) =>
      [esc(q.query), fmt(q.ghostdb_p95_ms, 1), fmt(q.postgres_p95_ms, 1), ...(duck ? [fmt(q.duckdb_p95_ms, 1)] : []), `${fmt(q.p95_speedup, 1)}×`, esc(q.ghostdb_blocks_skipped)]));
    const e = r.chaos.engine, i = r.chaos.ingest;
    $("chaos").innerHTML = table(["Fault", "What happened"], [
      [`Database killed mid-write ${e.kill_9} times`, `${fmt(e.acknowledged_rows_lost)} of ${fmt(e.rows_written)} acknowledged rows lost; reopened in ${fmt(e.recovery_ms_p50, 1)} ms (median)`],
      [`Write-ahead log cut short or a bit flipped, ${e.damaged_logs.cut + e.damaged_logs.bit_flip} times`, `reopened with a clean prefix every time`],
      [`Stream consumer killed ${i.consumer_kill_9} times, plus a corrupt message and a missing half`, `${fmt(i.rows_after_chaos)} rows, ${i.identical ? "identical to" : "different from"} an undisturbed run; none left unread`],
      ["Agency feed times out, is cut off, or returns an error page", "last good data shown, marked stale; predictions withheld after 3 min; recovers by itself"],
      ["Agency sends NaN or 0,0 coordinates, or an older file", "ignored"]].map(([a, b]) => [esc(a), `<span style="white-space:normal">${esc(b)}</span>`]));
  } catch { $("hor").innerHTML = '<p class="err">Could not load the results. Reload the page to try again.</p>'; }
}
live(); errors(); history(); model(); measured(); setInterval(() => { if (!document.hidden) live(); }, 15000);
